"""Page images of an upload, for the agent's model to read (docs/spec/intake.md §6.3).

``part``: ``whole`` (long edge 2000 px), ``top`` or ``bottom`` (the upper or lower 55 % of
the page rendered at a long edge of 3000 px, for small print). PDF pages are rendered with
``pdftoppm``; JPEG and PNG uploads are EXIF-rotated and scaled; a Markdown upload has no
image. Output: PNG bytes. Untrusted bytes are parsed only in a child process with the
limits of the extraction (``extract.isolated``), and the result is checked to be a PNG.
"""

from __future__ import annotations

import io
import subprocess
import sys
import tempfile
import warnings
from pathlib import Path

from . import extract

PARTS = ("whole", "top", "bottom")
WHOLE_EDGE = 2000
PART_EDGE = 3000
PART_SHARE = 0.55
MAX_OUTPUT = 12 * 1024 * 1024


class RenderFailed(Exception):
    pass


def _open_image(path: Path):
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = extract.MAX_IMAGE_PIXELS
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        image = Image.open(path)
        if image.width * image.height > extract.MAX_IMAGE_PIXELS or getattr(image, "n_frames", 1) != 1:
            raise RenderFailed("unsupported image")
        image = ImageOps.exif_transpose(image)
        return image.convert("L" if image.mode in ("1", "L", "LA", "I;16") else "RGB")


def render(data: bytes, media: str, page: int, part: str) -> bytes:
    """PNG bytes of one page (1-based) or part of it. Raises RenderFailed."""
    from PIL import Image

    if part not in PARTS or media not in ("application/pdf", "image/jpeg", "image/png") or not 1 <= page <= 30:
        raise RenderFailed("nothing to render")
    edge = WHOLE_EDGE if part == "whole" else PART_EDGE
    with tempfile.TemporaryDirectory(prefix="intake-render-") as directory:
        work = Path(directory)
        source = work / "original"
        source.write_bytes(data)
        if media == "application/pdf":
            try:
                subprocess.run(["pdftoppm", "-q", "-f", str(page), "-l", str(page), "-singlefile", "-scale-to", str(edge),
                                "-gray", "-png", str(source), str(work / "page")],
                               check=True, capture_output=True, timeout=extract.STEP_TIMEOUT)
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
                raise RenderFailed("the page could not be rendered") from None
            image = _open_image(work / "page.png")
        else:
            if page != 1:
                raise RenderFailed("an image has one page")
            image = _open_image(source)
            image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        if part != "whole":
            height = round(image.height * PART_SHARE)
            box = (0, 0, image.width, height) if part == "top" else (0, image.height - height, image.width, image.height)
            image = image.crop(box)
        buffer = io.BytesIO()
        image.save(buffer, format="PNG", optimize=True)
        return buffer.getvalue()


def isolated_render(data: bytes, media: str, page: int, part: str) -> bytes:
    """``render`` in a child process (``python -I -m health_assist.intake.render``)."""
    try:
        result = subprocess.run([sys.executable, "-I", "-m", "health_assist.intake.render", media, str(page), part],
                                input=data, capture_output=True, timeout=extract.STEP_TIMEOUT + 30,
                                preexec_fn=extract._limit_child, env=extract._child_env())
    except (subprocess.TimeoutExpired, OSError):
        raise RenderFailed("the page could not be rendered") from None
    if result.returncode != 0 or not result.stdout.startswith(b"\x89PNG\r\n\x1a\n") or len(result.stdout) > MAX_OUTPUT:
        raise RenderFailed("the page could not be rendered")
    return result.stdout


def _main() -> int:  # pragma: no cover - exercised through isolated_render
    try:
        media, page, part = sys.argv[1], int(sys.argv[2]), sys.argv[3]
        sys.stdout.buffer.write(render(sys.stdin.buffer.read(extract.MAX_BYTES + 1), media, page, part))
        return 0
    except Exception:  # noqa: BLE001 - never echo content
        return 1


if __name__ == "__main__":
    sys.exit(_main())
