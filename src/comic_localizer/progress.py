from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone

from filelock import FileLock

from . import archive
from .engine import CJK, MIN_OCR_SCORE

STAGES = ("extract", "locate", "ocr", "machine", "ai", "render")


class Progress:
    def __init__(self, job):
        self.job = job
        self.path = job.with_name(job.name + ".progress.json")
        self.lock = FileLock(str(self.path) + ".lock", timeout=10)

    def snapshot(self):
        if self.path.is_file():
            return archive.read_json(self.path)
        return {"job": self.job.name, "pages": [], "stages": {stage: {} for stage in STAGES},
                "pdf": "pending", "prepare": "pending", "updated_at": None}

    def save(self, data):
        data["updated_at"] = datetime.now(timezone.utc).isoformat()
        archive.write_json(self.path, data)

    def begin(self, source, pages):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock:
            self.save({"job": self.job.name, "source": source.name, "pages": list(pages),
                       "stages": {stage: {} for stage in STAGES}, "pdf": "pending", "prepare": "running"})

    def update(self, stage, numbers, state, preserve_done=False):
        with self.lock:
            data = self.snapshot()
            entries = data["stages"][stage]
            for number in numbers:
                key = str(number)
                if not preserve_done or entries.get(key) not in ("done", "skipped"):
                    entries[key] = state
            self.save(data)

    @contextmanager
    def step(self, stage, number):
        self.update(stage, [number], "running")
        try:
            yield
        except BaseException:
            self.update(stage, [number], "failed")
            raise
        else:
            self.update(stage, [number], "done")

    def sync_text(self, archive_data, modified_ids=()):
        with self.lock:
            data = self.snapshot()
            if not data["pages"]:
                data["source"] = archive_data["source"]
                data["pages"] = [page["number"] for page in archive_data["pages"]]
                for stage in ("extract", "locate", "ocr"):
                    data["stages"][stage] = {str(number): "done" for number in data["pages"]}
            modified_ids = set(modified_ids)
            for page in archive_data["pages"]:
                key = str(page["number"])
                for version in ("machine", "ai"):
                    entries = data["stages"][version]
                    eligible = [
                        r for r in page["regions"]
                        if r["texts"][version] is not None or (
                            CJK.search(r["texts"]["ocr"])
                            and (version == "ai" or r["ocr_confidence"] >= MIN_OCR_SCORE)
                        )
                    ]
                    count = sum(r["texts"][version] is not None for r in eligible)
                    if not eligible:
                        entries[key] = "skipped"
                    elif count == len(eligible):
                        entries[key] = "done"
                    elif count:
                        entries[key] = "partial"
                    elif entries.get(key) not in ("running", "failed"):
                        entries[key] = "pending"
                if any(r["id"] in modified_ids for r in page["regions"]):
                    data["stages"]["render"][key] = "pending"
                    if data["pdf"] in ("done", "partial"):
                        data["pdf"] = "outdated"
            self.save(data)

    def outcome(self, operation, state):
        with self.lock:
            data = self.snapshot()
            data[operation] = state
            self.save(data)
