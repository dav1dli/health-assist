"""Page text of an uploaded original (the worker's ``intake_extract`` job).

| Media type | Method |
|---|---|
| ``text/markdown`` | UTF-8 text in sections of at most 30 000 characters (``markdown_text``) |
| ``application/pdf`` | per page: the text layer (``pdftotext``); a page without text is rendered (``pdftoppm``) and recognized with ``tesseract -l deu+eng`` (``pdf_text``, ``local_ocr`` or ``pdf_text_and_local_ocr``) |
| ``image/jpeg``, ``image/png`` | one page, ``tesseract -l deu+eng`` after normalization (EXIF rotation, RGB, at most 2500 px) |

At most 30 pages; encrypted PDFs, animated or oversized images are refused. Untrusted
bytes are parsed only in a child process (``isolated_extract``) with memory, CPU and time
limits, so a hostile file cannot take the worker down. Failures carry a code
(``ExtractionFailed.code``), never content.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import warnings
from pathlib import Path

MAX_BYTES = 10 * 1024 * 1024
MAX_PAGES = 30
MAX_PAGE_CHARACTERS = 30000
MAX_IMAGE_PIXELS = 20_000_000
OCR_LANGUAGES = "deu+eng"
STEP_TIMEOUT = 60          # seconds per external tool call
DOCUMENT_BUDGET = 600      # seconds per document (all pages)
CHILD_MEMORY = 1536 << 20  # address space of the extraction process
MEDIA_TYPES = ("application/pdf", "image/jpeg", "image/png", "text/markdown")
FAILURE_CODES = ("unsupported_file", "encrypted_pdf", "too_many_pages", "unreadable", "too_much_text",
                 "extraction_error")


class ExtractionFailed(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code if code in FAILURE_CODES else "extraction_error"


# ---- Media type ---------------------------------------------------------------------------

def markdown_text(data: bytes) -> str:
    if data.startswith((b"%PDF-", b"PK\x03\x04", b"\x89PNG", b"\xff\xd8\xff")):
        raise ExtractionFailed("unsupported_file")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ExtractionFailed("unsupported_file") from None
    if not text.strip() or any((ord(c) < 32 and c not in "\t\r\n") or ord(c) == 127 for c in text):
        raise ExtractionFailed("unreadable")
    if len(text) > MAX_PAGES * MAX_PAGE_CHARACTERS:
        raise ExtractionFailed("too_much_text")
    return text


def media_type(data: bytes, filename: str) -> str:
    """The media type from the content (Markdown only by its ``.md`` name); raises
    ``ExtractionFailed('unsupported_file')`` for anything else."""
    if not 0 < len(data) <= MAX_BYTES:
        raise ExtractionFailed("unsupported_file")
    if Path(filename).suffix.lower() == ".md":
        markdown_text(data)
        return "text/markdown"
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    raise ExtractionFailed("unsupported_file")


def safe_filename(filename: str) -> str:
    """The base name, without control characters or path separators, at most 255 characters."""
    name = re.sub(r"[\x00-\x1f\x7f/\\]", "_", Path(str(filename).replace("\\", "/")).name).strip()
    return (name or "upload")[:255]


# ---- Extraction (runs in the child process) -----------------------------------------------

def _run(args: list[str], deadline: float) -> bytes:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ExtractionFailed("extraction_error")
    try:
        result = subprocess.run(args, check=True, capture_output=True, timeout=min(STEP_TIMEOUT, remaining))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        raise ExtractionFailed("extraction_error") from None
    return result.stdout


def _image_for_ocr(source: Path, destination: Path) -> None:
    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(source) as image:
                if image.width * image.height > MAX_IMAGE_PIXELS or getattr(image, "n_frames", 1) != 1:
                    raise ExtractionFailed("unsupported_file")
                image = ImageOps.exif_transpose(image).convert("RGB")
                image.thumbnail((2500, 2500))
                image.save(destination, format="PNG")
    except ExtractionFailed:
        raise
    except Exception:  # noqa: BLE001 - any decoder failure is an unreadable image
        raise ExtractionFailed("unreadable") from None


def _ocr(image: Path, deadline: float) -> str:
    return _run(["tesseract", str(image), "stdout", "-l", OCR_LANGUAGES], deadline).decode("utf-8", "replace").strip()


def _pdf_pages(path: Path, deadline: float) -> tuple[int, bool]:
    info = _run(["pdfinfo", str(path)], deadline).decode("utf-8", "replace")
    pages = re.search(r"^Pages:\s+(\d+)\s*$", info, re.M)
    encrypted = re.search(r"^Encrypted:\s+yes", info, re.M) is not None
    if pages is None:
        raise ExtractionFailed("unreadable")
    return int(pages.group(1)), encrypted


def extract(data: bytes, media: str) -> dict:
    """``{pages: [str], method}``; raises ``ExtractionFailed``."""
    if media not in MEDIA_TYPES or not 0 < len(data) <= MAX_BYTES:
        raise ExtractionFailed("unsupported_file")
    if media == "text/markdown":
        text = markdown_text(data)
        pages = [text[i:i + MAX_PAGE_CHARACTERS] for i in range(0, len(text), MAX_PAGE_CHARACTERS)]
        return {"pages": pages, "method": "markdown_text"}
    deadline = time.monotonic() + DOCUMENT_BUDGET
    pages: list[str] = []
    methods: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="intake-extract-") as directory:
        work = Path(directory)
        original = work / "original"
        original.write_bytes(data)
        normalized = work / "normalized.png"
        if media == "application/pdf":
            count, encrypted = _pdf_pages(original, deadline)
            if encrypted:
                raise ExtractionFailed("encrypted_pdf")
            if not 1 <= count <= MAX_PAGES:
                raise ExtractionFailed("too_many_pages")
            for number in range(1, count + 1):
                text = _run(["pdftotext", "-q", "-enc", "UTF-8", "-f", str(number), "-l", str(number), str(original), "-"],
                            deadline).decode("utf-8", "replace").strip()
                if text:
                    methods.add("pdf_text")
                else:
                    prefix = work / "rendered"
                    _run(["pdftoppm", "-q", "-f", str(number), "-l", str(number), "-singlefile", "-scale-to", "2500",
                          "-png", str(original), str(prefix)], deadline)
                    _image_for_ocr(prefix.with_suffix(".png"), normalized)
                    text = _ocr(normalized, deadline)
                    methods.add("local_ocr")
                pages.append(text)
        else:
            _image_for_ocr(original, normalized)
            pages.append(_ocr(normalized, deadline))
            methods.add("local_ocr")
    if not any(page.strip() for page in pages):
        raise ExtractionFailed("unreadable")
    if any(len(page) > MAX_PAGE_CHARACTERS for page in pages):
        raise ExtractionFailed("too_much_text")
    method = "pdf_text_and_local_ocr" if len(methods) > 1 else methods.pop()
    return {"pages": pages, "method": method}


# ---- Isolation ----------------------------------------------------------------------------

def _limit_child() -> None:  # pragma: no cover - runs in the child before exec
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (CHILD_MEMORY, CHILD_MEMORY))
    resource.setrlimit(resource.RLIMIT_CPU, (DOCUMENT_BUDGET, DOCUMENT_BUDGET + 5))
    resource.setrlimit(resource.RLIMIT_FSIZE, (64 << 20, 64 << 20))


def isolated_extract(data: bytes, media: str) -> dict:
    """``extract`` in a child process (``python -I -m health_assist.intake.extract``) with
    memory, CPU, file size and wall-clock limits. The child reports a failure code only."""
    try:
        result = subprocess.run([sys.executable, "-I", "-m", "health_assist.intake.extract", media],
                                input=data, capture_output=True, timeout=DOCUMENT_BUDGET + 30,
                                preexec_fn=_limit_child, env=_child_env())
    except (subprocess.TimeoutExpired, OSError):
        raise ExtractionFailed("extraction_error") from None
    try:
        reply = json.loads(result.stdout)
    except ValueError:
        raise ExtractionFailed("extraction_error") from None
    if result.returncode != 0 or not isinstance(reply, dict) or "failure" in reply:
        raise ExtractionFailed(reply.get("failure", "extraction_error") if isinstance(reply, dict) else "extraction_error")
    pages, method = reply.get("pages"), reply.get("method")
    if (not isinstance(pages, list) or not 1 <= len(pages) <= MAX_PAGES
            or not all(isinstance(page, str) for page in pages)
            or method not in ("pdf_text", "local_ocr", "pdf_text_and_local_ocr", "markdown_text")):
        raise ExtractionFailed("extraction_error")
    return {"pages": pages, "method": method}


def _child_env() -> dict[str, str]:
    """Only what the tools need: PATH and a writable TMPDIR/HOME; no settings or secrets.
    ``-I`` makes the child import the installed package, never the working directory."""
    return {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "TMPDIR": tempfile.gettempdir(), "HOME": tempfile.gettempdir(), "OMP_THREAD_LIMIT": "1",
            "PYTHONDONTWRITEBYTECODE": "1"}


def _main() -> int:  # pragma: no cover - exercised through isolated_extract
    try:
        if len(sys.argv) != 2:
            raise ExtractionFailed("extraction_error")
        reply = extract(sys.stdin.buffer.read(MAX_BYTES + 1), sys.argv[1])
        code = 0
    except ExtractionFailed as exc:
        reply, code = {"failure": exc.code}, 1
    except Exception:  # noqa: BLE001 - never echo content
        reply, code = {"failure": "extraction_error"}, 1
    sys.stdout.write(json.dumps(reply, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(_main())
