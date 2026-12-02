from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import lru_cache
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import cv2
import numpy as np
from opencc import OpenCC
from PIL import Image, ImageDraw, ImageFont
from reportlab import rl_config
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas


@dataclass
class Line:
    box: tuple[int, int, int, int]
    text: str = ""
    confidence: float = 0.0


@dataclass
class Balloon:
    lines: list[Line]
    mask: np.ndarray
    bounds: tuple[int, int, int, int]
    origin: tuple[int, int]
    translation: str = ""
    status: str = ""


def box_bounds(box, width, height):
    corners = np.asarray(box)
    left, top = np.floor(corners.min(axis=0)).astype(int)
    right, bottom = np.ceil(corners.max(axis=0)).astype(int)
    return max(0, int(left)), max(0, int(top)), min(width, int(right)), min(height, int(bottom))


def nearby_groups(lines):
    pending = lines.copy()
    while pending:
        group = [pending.pop()]
        for line in group:
            left, top, right, bottom = line.box
            for other in pending.copy():
                x, y, r, b = other.box
                dx = max(0, max(x, left) - min(r, right))
                dy = max(0, max(y, top) - min(b, bottom))
                glyph = max(min(right-left, bottom-top), min(r-x, b-y))
                if dx <= max(18, glyph * 1.4) and dy <= max(16, glyph * 1.35):
                    pending.remove(other)
                    group.append(other)
        yield group


def text_columns(gray, lines, mask, bounds, origin):
    left, top, right, bottom = bounds
    x, y = origin
    height, width = mask.shape
    glyph = float(np.median([min(r-l, b-t) for l,t,r,b in (line.box for line in lines)]))
    xpad = max(9, min(30, round(glyph * 0.8)))
    ypad = max(4, min(14, round(glyph * 0.35)))
    left, top = max(x, left-xpad), max(y, top-ypad)
    right, bottom = min(x+width, right+xpad), min(y+height, bottom+ypad)
    safe = mask[top-y:bottom-y, left-x:right-x]
    ink = (gray[top:bottom, left:right] < 160) & (safe != 0)
    if not ink.any():
        return []
    x_counts = ink.sum(axis=0)
    active = x_counts >= 2
    spans = np.flatnonzero(np.diff(np.r_[False, active, False])).reshape(-1, 2)
    merged = []
    for start, stop in spans:
        if merged and start - merged[-1][1] <= 2:
            merged[-1][1] = stop
        else:
            merged.append([start, stop])
    columns = []
    for a, b in reversed(merged):
        iy, _ = np.nonzero(ink[:, a:b])
        if len(iy) < 12:
            continue
        top_ink, bottom_ink = int(iy.min()), int(iy.max()) + 1
        if bottom_ink - top_ink < 7 or b - a < 2:
            continue
        columns.append(Line((
            max(left, left + int(a) - 2), max(top, top + top_ink - 3),
            min(right, left + int(b) + 2), min(bottom, top + bottom_ink + 3)
        )))
    return columns


def detect_balloons(rgb, ocr):
    height, width = rgb.shape[:2]
    bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
    result = ocr(bgr, use_det=True, use_cls=False, use_rec=False)
    boxes = [] if result.boxes is None else [
        box_bounds(box, width, height) for box in result.boxes
    ]
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    near_white = (rgb.min(axis=2) >= 213) & (np.ptp(rgb, axis=2) < 32)
    _, labels, stats, _ = cv2.connectedComponentsWithStats(
        near_white.astype(np.uint8), connectivity=4
    )
    grouped = defaultdict(list)
    rejected = []
    for box in boxes:
        left, top, right, bottom = box
        w, h = right - left, bottom - top
        if min(w, h) < 9:
            rejected.append(box)
            continue
        pad = min(12, max(4, round(min(w, h) * 0.26)))
        x0, y0 = max(0, left - pad), max(0, top - pad)
        x1, y1 = min(width, right + pad), min(height, bottom + pad)
        local_labels = labels[y0:y1, x0:x1]
        inner = labels[top:bottom, left:right]
        counts = Counter(local_labels[local_labels > 0].ravel().tolist())
        if not counts:
            rejected.append(box)
            continue
        label, _ = counts.most_common(1)[0]
        inside = np.count_nonzero(inner == label) / inner.size
        area = stats[label, cv2.CC_STAT_AREA]
        if inside < 0.42 or area < w * h * 0.40:
            rejected.append(box)
            continue
        grouped[label].append(Line(box))

    balloons = []
    for label, all_lines in grouped.items():
        for lines in nearby_groups(all_lines):
            x, y, w, h, _ = map(int, stats[label])
            left = min(line.box[0] for line in lines)
            top = min(line.box[1] for line in lines)
            right = max(line.box[2] for line in lines)
            bottom = max(line.box[3] for line in lines)
            # Constrain regions connected to a gutter to the vicinity of detected text.
            if len(all_lines) > len(lines) or x == 0 or y == 0 or x + w == width or y + h == height or w * h > height * width * 0.13:
                margin = 30
                x, y = max(x, left - margin), max(y, top - margin)
                w = min(width, right + margin) - x
                h = min(height, bottom + margin) - y
            component = (labels[y:y + h, x:x + w] == label).astype(np.uint8)
            contours, _ = cv2.findContours(component, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
            mask = np.zeros((h, w), dtype=np.uint8)
            cv2.drawContours(mask, contours, -1, 1, cv2.FILLED)
            mask = cv2.erode(mask, np.ones((5, 5), np.uint8))
            if top > height * 0.965 and width * 0.38 < (left + right) / 2 < width * 0.62:
                rejected.extend(line.box for line in lines)
                continue
            refined = text_columns(gray, lines, mask, (left, top, right, bottom), (x, y))
            if refined:
                left = min(line.box[0] for line in refined)
                top = min(line.box[1] for line in refined)
                right = max(line.box[2] for line in refined)
                bottom = max(line.box[3] for line in refined)
                balloons.append(Balloon(refined, mask, (left, top, right, bottom), (x, y)))
            else:
                rejected.extend(line.box for line in lines)

    balloons.sort(key=lambda b: (b.bounds[1] // 100, -b.bounds[0], b.bounds[1]))
    return balloons, boxes, rejected


def strip_for_ocr(gray, box):
    left, top, right, bottom = box
    crop = gray[top:bottom, left:right]
    if crop.size == 0:
        return None
    # The recognition model reads vertical Chinese after a counterclockwise turn.
    crop = cv2.rotate(crop, cv2.ROTATE_90_COUNTERCLOCKWISE)
    crop = cv2.copyMakeBorder(crop, 4, 4, 5, 5, cv2.BORDER_CONSTANT, value=255)
    return cv2.cvtColor(crop, cv2.COLOR_GRAY2BGR)


def recognize(rgb, balloons, engine):
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    active = [line for balloon in balloons for line in balloon.lines]
    prepared = [(line, strip_for_ocr(gray, line.box)) for line in active]
    prepared = [(line, strip) for line, strip in prepared if strip is not None]
    if not prepared:
        return
    result = engine.recognize_txt([strip for _, strip in prepared])
    for (line, _), text, confidence in zip(prepared, result.txts, result.scores, strict=True):
        line.text = re.sub(r"\s+", "", text)
        line.confidence = float(confidence)


def make_ocr(rec_model: Path | None = None):
    from rapidocr import ModelType, OCRVersion, RapidOCR

    params = {
        "Global.max_side_len": 1920,
        "Det.limit_side_len": 1920,
        "Det.limit_type": "max",
        "Det.box_thresh": 0.40,
        "Det.unclip_ratio": 1.45,
        "Rec.ocr_version": OCRVersion.PPOCRV5,
        "Rec.model_type": ModelType.MOBILE,
        "EngineConfig.onnxruntime.intra_op_num_threads": 4,
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
    }
    if rec_model is not None:
        params["Rec.model_path"] = str(rec_model.resolve(strict=True))
    return RapidOCR(params=params)


MIN_OCR_SCORE = 0.68
CJK = re.compile(r"[\u3400-\u9fff]")
NO_COLUMN_START = "，、。！？；：…‥」』）》,!?;:."
PUNCT_AT_CORNER = "，、。,"
TO_SIMPLIFIED = OpenCC("t2s")
GOOGLE_URL = "https://translate.googleapis.com/translate_a/t"


def source_text(balloon):
    return "".join(line.text for line in balloon.lines)


def ocr_score(balloon):
    weights = [max(1, len(line.text)) for line in balloon.lines]
    return sum(weight * line.confidence for weight, line in zip(weights, balloon.lines)) / sum(weights)


def translate_batch(texts):
    output = []
    batch = []
    base = [("client", "dict-chrome-ex"), ("sl", "yue"), ("tl", "zh-TW")]
    for text in texts:
        query = urlencode([*base, *(("q", item) for item in [*batch, text])])
        if batch and len(query) > 6000:
            output.append(batch)
            batch = []
        batch.append(text)
    if batch:
        output.append(batch)
    translations = []
    for batch in output:
        query = urlencode([*base, *(("q", item) for item in batch)])
        request = Request(f"{GOOGLE_URL}?{query}", headers={"User-Agent": "Mozilla/5.0"})
        with urlopen(request, timeout=30) as response:
            values = json.load(response)
        if not isinstance(values, list) or len(values) != len(batch) or any(
            not isinstance(value, str) or not value.strip() for value in values
        ):
            raise ValueError("Google Translate returned an incomplete batch")
        for original, value in zip(batch, values, strict=True):
            value = TO_SIMPLIFIED.convert(value).strip()
            if len(original) <= 6 and CJK.fullmatch(original[0]) and all(CJK.fullmatch(c) for c in original):
                for opening, closing in (("“", "”"), ("「", "」"), ('"', '"')):
                    if value.startswith(opening) and value.endswith(closing):
                        value = value[1:-1]
                        break
            translations.append(value)
    return translations, len(output)


def vertical_columns(text, capacity):
    result = []
    start = 0
    while start < len(text):
        end = min(len(text), start + capacity)
        if end < len(text) and end > start + 1 and text[end] in NO_COLUMN_START:
            end -= 1
        result.append(text[start:end])
        start = end
    return result


def vertical_layout(balloon, text, font_size):
    x, y = balloon.origin
    left, top, right, bottom = balloon.bounds
    height, width = balloon.mask.shape
    integral = cv2.integral(balloon.mask)
    offsets = (0, -0.2, 0.2, -0.4, 0.4)
    for size in range(font_size, max(11, round(font_size * 0.58)) - 1, -1):
        pitch = max(size + 2, round(size * 1.1))
        candidates = []
        for capacity in range(1, min(len(text), height // pitch) + 1):
            columns = vertical_columns(text, capacity)
            block_width = len(columns) * pitch
            block_height = capacity * pitch
            if block_width > width:
                continue
            preferred_left = (left + right - block_width) / 2 - x
            preferred_top = (top + bottom - block_height) / 2 - y
            for dx in offsets:
                ox = max(0, min(width - block_width, round(preferred_left + dx * (right - left))))
                for dy in offsets:
                    oy = max(0, min(height - block_height, round(preferred_top + dy * (bottom - top))))
                    count = (
                        integral[oy + block_height, ox + block_width]
                        - integral[oy, ox + block_width]
                        - integral[oy + block_height, ox]
                        + integral[oy, ox]
                    )
                    if count != block_width * block_height:
                        continue
                    score = (
                        abs(ox - preferred_left) + abs(oy - preferred_top)
                        + pitch * abs(len(columns) - len(balloon.lines))
                    )
                    candidates.append((score, x + ox, y + oy, columns, pitch, size))
        if candidates:
            return min(candidates)[1:]
    return None


@lru_cache(maxsize=128)
def load_font(path, size):
    return ImageFont.truetype(str(path), size)


def draw_vertical(draw, layout, font_path):
    x, y, columns, pitch, size = layout
    font = load_font(font_path, size)
    for col, text in enumerate(columns):
        for row, char in enumerate(text):
            center = x + (len(columns) - col - 0.5) * pitch
            middle = y + (row + 0.5) * pitch
            if char in PUNCT_AT_CORNER:
                center += size * 0.19
                middle -= size * 0.19
            left, top, right, bottom = font.getbbox(char)
            draw.text((center - (left + right) / 2, middle - (top + bottom) / 2),
                      char, font=font, fill=(20, 20, 20))


def exclude_heading(balloon, text):
    if len(balloon.lines) < 3:
        return balloon, text
    first, *body = balloon.lines
    first_width = first.box[2] - first.box[0]
    body_width = np.median([line.box[2] - line.box[0] for line in body])
    if first_width < body_width * 1.7 or not first.text or not text.startswith(first.text):
        return balloon, text
    rest = text[len(first.text):].strip()
    x, y = balloon.origin
    limit = first.box[0] - x - 2
    if not rest or limit <= 0 or any(line.box[2] > x + limit for line in body):
        return balloon, text
    l, t, r, b = balloon.bounds
    mask = balloon.mask[:, :limit].copy()
    bounds = (l, t, min(r, x + limit), b)
    return Balloon(body, mask, bounds, (x, y)), rest


def erase_original(output, gray, balloon):
    x, y = balloon.origin
    h, w = balloon.mask.shape
    keep = np.zeros_like(balloon.mask)
    for line in balloon.lines:
        l, t, r, b = line.box
        keep[max(0, t-y-5):max(0, b-y+8), max(0, l-x-5):max(0, r-x+5)] = 1
    local = gray[y:y+h, x:x+w]
    ink = (local < 185).astype(np.uint8) & keep
    ink = cv2.dilate(ink, np.ones((5, 5), np.uint8)) & keep & balloon.mask
    destination = output[y:y+h, x:x+w]
    white = destination[(balloon.mask != 0) & (local >= 225)]
    if white.size:
        destination[ink != 0] = np.median(white, axis=0).astype(np.uint8)


def render(rgb, balloons, font_path):
    draw_jobs = []
    output = rgb.copy()
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    for balloon in balloons:
        if not balloon.translation:
            continue
        text = re.sub(r"\s+", "", balloon.translation)
        if not text or text == re.sub(r"\s+", "", source_text(balloon)):
            balloon.status = "identical"
            continue
        body, text = exclude_heading(balloon, text)
        line_widths = [r - l for l, _, r, _ in (line.box for line in body.lines)]
        size = max(12, min(60, round(np.median(line_widths) * 0.9)))
        layout = vertical_layout(body, text, size)
        if layout is None:
            balloon.status = "review_layout"
            continue
        erase_original(output, gray, body)
        draw_jobs.append(layout)
        balloon.status = "replaced"
    picture = Image.fromarray(output)
    draw = ImageDraw.Draw(picture)
    for layout in draw_jobs:
        draw_vertical(draw, layout, font_path)
    return picture


def export_pdf(pages, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, suffix=".pdf", delete=False) as file:
        temporary = Path(file.name)
    try:
        save_pdf(pages, temporary, target.stem)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def save_pdf(pages, path, title):
    rl_config.useA85 = 0
    pdf = Canvas(str(path), pageCompression=1)
    pdf.setTitle(title)
    for page in pages:
        width, height = page.size
        pw, ph = width * 72 / 180, height * 72 / 180
        pdf.setPageSize((pw, ph))
        pdf.drawImage(ImageReader(page), 0, 0, pw, ph)
        pdf.showPage()
    pdf.save()
