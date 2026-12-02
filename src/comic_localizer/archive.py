from __future__ import annotations

from collections import Counter
from hashlib import sha256
from io import BytesIO
from importlib.resources import files
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import sleep
from uuid import uuid4

import cv2
from filelock import FileLock
from fontTools.ttLib import TTFont, TTLibError
import numpy as np
from PIL import Image

from . import engine

SCHEMA_VERSION = 1
VERSIONS = ("machine", "ai", "corrected")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_text(path, content):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(content)
        except BaseException:
            file.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        for attempt in range(6):
            try:
                temporary.replace(path)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                sleep(0.03)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(path, value):
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def load(job):
    data = read_json(job / "archive.json")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"Unsupported archive schema in {job}")
    return data


def check_target(source, target):
    if source.is_dir() and target.resolve().is_relative_to(source.resolve()):
        raise ValueError("Use a job directory outside the source image directory")


def region_data(balloon, region_id, root):
    mask_name = f"masks/{region_id}.png"
    Image.fromarray(balloon.mask * 255).save(root / mask_name)
    return {
        "id": region_id,
        "bbox": balloon.bounds,
        "mask_origin": balloon.origin,
        "mask": mask_name,
        "ocr_confidence": round(engine.ocr_score(balloon), 4),
        "lines": [{"bbox": line.box, "text": line.text, "confidence": round(line.confidence, 4)}
                  for line in balloon.lines],
        "texts": {"ocr": engine.source_text(balloon), "machine": None, "ai": None, "corrected": None},
    }


def build_job(source, pages, target, tracker, rec_model=None, progress=None):
    check_target(source, target)
    if target.exists():
        raise FileExistsError(f"Job already exists: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    cv2.setNumThreads(4)
    recognizer = engine.make_ocr(rec_model)
    data = {"schema_version": SCHEMA_VERSION, "job_id": uuid4().hex,
            "revision": 0, "source": source.name, "pages": []}
    with TemporaryDirectory(dir=target.parent, prefix=".comic-localizer-") as staging:
        root = Path(staging) / "job"
        (root / "pages").mkdir(parents=True)
        (root / "masks").mkdir()
        for page in pages:
            prefix = f"p{page.number:04d}"
            image_name = f"pages/{prefix}.png"
            saved = root / image_name
            with tracker.step("extract", page.number):
                image = page.load()
                rgb = np.asarray(image)
                image.save(saved, compress_level=2)
                image_hash = sha256(saved.read_bytes()).hexdigest()
            with tracker.step("locate", page.number):
                balloons, _, rejected = engine.detect_balloons(rgb, recognizer)
            with tracker.step("ocr", page.number):
                engine.recognize(rgb, balloons, recognizer)
                regions = [region_data(balloon, f"{prefix}-b{i:03d}", root)
                           for i, balloon in enumerate(balloons, 1)]
            data["pages"].append({
                "number": page.number, "source_ref": page.reference, "image": image_name,
                "width": image.width, "height": image.height,
                "image_sha256": image_hash,
                "rejected_bboxes": rejected, "regions": regions,
            })
            if progress is not None:
                progress(page.number, len(regions))
        write_json(root / "archive.json", data)
        write_review(root, data)
        root.rename(target)
    return data


def write_review(job, data):
    template = files(__package__).joinpath("review.html").read_text(encoding="utf-8")
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    write_text(job / "review.html", template.replace("<!-- ARCHIVE_JSON -->", payload, 1))


def regions(data):
    return [region for page in data["pages"] for region in page["regions"]]


def make_patch(data, version, changes):
    return {"schema_version": SCHEMA_VERSION, "job_id": data["job_id"],
            "base_revision": data["revision"], "version": version, "changes": changes}


def apply_patch(job, patch, on_commit=None):
    if (not isinstance(patch, dict) or patch.get("schema_version") != SCHEMA_VERSION
            or patch.get("version") not in VERSIONS
            or not isinstance(patch.get("changes"), dict)):
        raise ValueError("Invalid translation patch")
    with FileLock(str(job / ".archive.lock"), timeout=10):
        data = load(job)
        if patch.get("job_id") != data["job_id"]:
            raise ValueError("This patch belongs to a different job")
        if patch.get("base_revision") != data["revision"]:
            raise ValueError(f"Patch was based on revision {patch.get('base_revision')}, "
                             f"but this job is at revision {data['revision']}; reload the current review")
        index = {region["id"]: region for region in regions(data)}
        field = patch["version"]
        modified = []
        for region_id, text in patch["changes"].items():
            if region_id not in index:
                raise ValueError(f"Unknown region ID: {region_id}")
            if text is not None and (not isinstance(text, str) or not text.strip()):
                raise ValueError(f"Use text or null for {region_id}")
            entry = index[region_id]["texts"]
            if entry[field] != text:
                entry[field] = text
                modified.append(region_id)
        if modified:
            data["revision"] += 1
            write_json(job / "archive.json", data)
        if on_commit is not None:
            on_commit(data, modified)
        write_review(job, data)
    return len(modified), data["revision"]


def machine_translate(job, tracker):
    data = load(job)
    pages = data["pages"]
    updates = 0
    requests = 0
    tracker.sync_text(data)
    for start in range(0, len(pages), 8):
        data = load(job)
        pending = []
        numbers = []
        for page in data["pages"][start:start+8]:
            entries = [r for r in page["regions"] if r["texts"]["machine"] is None
                       and r["ocr_confidence"] >= engine.MIN_OCR_SCORE and engine.CJK.search(r["texts"]["ocr"])]
            if entries:
                pending.extend(entries)
                numbers.append(page["number"])
        if not pending:
            continue
        tracker.update("machine", numbers, "running")
        try:
            values, calls = engine.translate_batch([r["texts"]["ocr"] for r in pending])
            patch = make_patch(data, "machine", {r["id"]: value for r, value in zip(pending, values, strict=True)})
            count, _ = apply_patch(job, patch, tracker.sync_text)
        except BaseException:
            tracker.update("machine", numbers, "failed")
            raise
        updates += count
        requests += calls
    return updates, load(job)["revision"], requests


def job_file(job, name):
    path = (job / name).resolve()
    if not path.is_relative_to(job.resolve()):
        raise ValueError(f"Asset is outside this job: {name}")
    return path


def get_image(job, page):
    raw = job_file(job, page["image"]).read_bytes()
    if sha256(raw).hexdigest() != page["image_sha256"]:
        raise ValueError(f"Original page image changed for page {page['number']}")
    with Image.open(BytesIO(raw)) as image:
        if image.size != (page["width"], page["height"]):
            raise ValueError(f"Original page size changed for page {page['number']}")
        return np.asarray(image.convert("RGB"))


def get_balloon(job, region, width, height):
    with Image.open(job_file(job, region["mask"])) as image:
        mask = (np.asarray(image.convert("L")) > 127).astype(np.uint8)
    h, w = mask.shape
    x, y = region["mask_origin"]
    if not (0 <= x < x+w <= width and 0 <= y < y+h <= height):
        raise ValueError(f"Mask is outside the page for {region['id']}")
    boxes = [region["bbox"], *(line["bbox"] for line in region["lines"])]
    if any(not (x <= l < r <= x+w and y <= t < b <= y+h) for l, t, r, b in boxes):
        raise ValueError(f"Invalid text bounds for {region['id']}")
    lines = [engine.Line(tuple(line["bbox"]), line["text"], line["confidence"]) for line in region["lines"]]
    return engine.Balloon(lines, mask, tuple(region["bbox"]), (x, y))


def font_covers(path, required):
    try:
        with TTFont(path, fontNumber=0, lazy=True) as font:
            return required <= (font.getBestCmap() or {}).keys()
    except (OSError, TTLibError):
        return False


def select_font(path, required):
    if path is not None:
        if not font_covers(path, required):
            raise ValueError(f"Font does not cover all translation characters: {path}")
        return path
    candidates = []
    windows = os.environ.get("WINDIR")
    if windows:
        candidates.extend(Path(windows) / "Fonts" / name for name in ("simhei.ttf", "msyh.ttc", "simsun.ttc"))
    candidates.extend(Path(name) for name in (
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Supplemental/Songti.ttc",
    ))
    if shutil.which("fc-match"):
        match = subprocess.run(["fc-match", "-f", "%{file}", ":lang=zh-cn"],
                               capture_output=True, text=True, check=False)
        if match.returncode == 0 and match.stdout:
            candidates.append(Path(match.stdout.strip()))
    for candidate in candidates:
        if font_covers(candidate, required):
            return candidate
    raise ValueError("Pass --font with a font covering the translated text, such as Noto Sans CJK SC")


def select_text(entry, version):
    if version != "effective":
        return entry[version]
    return entry["corrected"] or entry["ai"] or entry["machine"]


def render_pdf(job, pages, output, version, font, tracker):
    rendered = []
    required = {
        ord(char) for page in pages for r in page["regions"]
        for char in (select_text(r["texts"], version) or "") if not char.isspace()
    }
    font_path = select_font(font, required) if required else None

    def images():
        for page in pages:
            number = page["number"]
            with tracker.step("render", number):
                rgb = get_image(job, page)
                balloons = []
                for r in page["regions"]:
                    balloon = get_balloon(job, r, page["width"], page["height"])
                    balloon.translation = select_text(r["texts"], version) or ""
                    balloon.status = "original"
                    balloons.append(balloon)
                image = engine.render(rgb, balloons, font_path)
                needs_layout = [r["id"] for r, b in zip(page["regions"], balloons, strict=True)
                                if b.status == "review_layout"]
                rendered.append({"number": number, "status": dict(Counter(b.status for b in balloons)),
                                 "needs_layout": needs_layout})
                yield image
            if needs_layout:
                tracker.update("render", [number], "partial")

    engine.export_pdf(images(), output)
    return rendered
