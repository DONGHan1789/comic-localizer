from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
import re
from struct import unpack_from

from PIL import Image, ImageOps

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
IMAGE_SIGNATURES = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a", b"BM")


@dataclass(frozen=True)
class Page:
    number: int
    reference: dict
    file: Path
    byte_range: tuple[int, int] | None = None

    def load(self):
        if self.byte_range is None:
            with Image.open(self.file) as image:
                return ImageOps.exif_transpose(image).convert("RGB")
        start, stop = self.byte_range
        with self.file.open("rb") as book:
            book.seek(start)
            data = book.read(stop - start)
        with Image.open(BytesIO(data)) as image:
            return image.convert("RGB")


def mobi_index(path):
    with path.open("rb") as book:
        header = book.read(78)
        if len(header) != 78 or header[60:68] != b"BOOKMOBI":
            raise ValueError(f"Expected a BOOKMOBI file: {path}")
        count = unpack_from(">H", header, 76)[0]
        table = book.read(8 * count)
        if len(table) != 8 * count:
            raise ValueError("Truncated MOBI record table")
        offsets = [unpack_from(">I", table, i * 8)[0] for i in range(count)]
        offsets.append(path.stat().st_size)
        if offsets[0] < 78 + 8 * count or any(a > b for a, b in zip(offsets, offsets[1:])):
            raise ValueError("Invalid MOBI record offsets")
        pages = []
        for record, (start, stop) in enumerate(zip(offsets, offsets[1:])):
            if stop - start < 12:
                continue
            book.seek(start)
            signature = book.read(12)
            if signature.startswith(IMAGE_SIGNATURES) or (
                signature.startswith(b"RIFF") and signature[8:12] == b"WEBP"
            ):
                pages.append(Page(len(pages) + 1, {"mobi_record": record}, path, (start, stop)))
        return pages


def page_index(path):
    if path.is_dir():
        files = (file for file in path.iterdir() if file.is_file() and file.suffix.lower() in IMAGE_SUFFIXES)
        order = lambda file: [int(part) if part.isdigit() else part
                              for part in re.split(r"(\d+)", file.name.casefold())]
        pages = [Page(i, {"image_file": file.name}, file)
                 for i, file in enumerate(sorted(files, key=order), 1)]
    elif path.suffix.lower() == ".mobi":
        pages = mobi_index(path)
    elif path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES:
        pages = [Page(1, {"image_file": path.name}, path)]
    else:
        raise ValueError("Input must be an image, an image directory, or a BOOKMOBI file")
    if not pages:
        raise ValueError(f"No image pages found in {path}")
    return pages
