"""Turn a lecture PDF into one PNG per slide, in a child process with hard limits.

A crafted PDF can make a renderer use a lot of memory or time, so pages are never rendered in the
web or worker process. The child sets its own address-space and CPU limits before it loads the PDF
library, the parent kills it after a timeout, and both sides enforce the page and pixel caps.
The PDF itself is never stored: it lives in a temporary directory for the length of the render.

    render_pdf(data) -> [RenderedSlide]           (parent side)
    python -m src.decks.pdf_render ...     (child side; see _child)
"""

import io
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from src.decks.slides import DeckError


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def limits() -> dict:
    """Read per call so tests and deployments can change them without a restart."""
    return {
        "max_bytes": _int_env("DECK_MAX_BYTES", 20 * 1024 * 1024),
        "max_pages": _int_env("DECK_MAX_PAGES", 100),
        "width": _int_env("DECK_SLIDE_WIDTH", 1600),
        "max_height": _int_env("DECK_SLIDE_MAX_HEIGHT", 2400),
        "memory_mb": _int_env("DECK_RENDER_MEMORY_MB", 1024),
        "timeout_s": _int_env("DECK_RENDER_TIMEOUT_S", 180),
    }


@dataclass
class RenderedSlide:
    page: int  # 1-based
    png: bytes
    width: int
    height: int
    hash: str
    dhash: str
    text: str = ""  # the PDF's own text layer, if it has one
    image_boxes: tuple = ()  # embedded pictures, [x0, y0, x1, y1] in 0..1000


_ROOT = Path(__file__).resolve().parents[2]  # the directory that holds the `backend` package
MAX_PNG_BYTES = 12 * 1024 * 1024
MAX_TEXT = 6000
MAX_IMAGE_BOXES = 40
KNOWN_ERROR_EXIT = 3


def render_pdf(data: bytes) -> list[RenderedSlide]:
    lim = limits()
    if len(data) > lim["max_bytes"]:
        raise DeckError(f"The PDF is larger than {lim['max_bytes'] // (1024 * 1024)} MB.")
    if data[:5] != b"%PDF-":
        raise DeckError("That file is not a PDF. Export the slides as a PDF and upload that.")

    with tempfile.TemporaryDirectory(prefix="deck-") as tmp:
        src = Path(tmp) / "deck.pdf"
        src.write_bytes(data)
        args = [
            sys.executable, "-m", "src.decks.pdf_render", tmp,
            str(lim["width"]), str(lim["max_height"]), str(lim["max_pages"]), str(lim["memory_mb"]),
            str(lim["timeout_s"]),
        ]
        # Only what the child needs to start Python: it never sees API keys or DATABASE_URL.
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONPATH": str(_ROOT)}
        try:
            proc = subprocess.run(args, cwd=tmp, env=env, capture_output=True, timeout=lim["timeout_s"] + 5)
        except subprocess.TimeoutExpired as e:
            raise DeckError("The PDF took too long to render. Try a smaller deck or fewer pages.") from e

        if proc.returncode == KNOWN_ERROR_EXIT:
            try:
                message = json.loads(proc.stdout.decode("utf-8"))["error"]
            except (ValueError, KeyError):
                message = "The PDF could not be read."
            raise DeckError(message)
        if proc.returncode != 0:
            # Killed by a signal (CPU limit), out of memory, or a crash inside the PDF library.
            raise DeckError(
                "The PDF needed too much memory or time to render. Export the slides again, "
                "or upload fewer pages."
            )
        try:
            manifest = json.loads(proc.stdout.decode("utf-8"))["pages"]
        except (ValueError, KeyError) as e:
            raise DeckError("The PDF could not be read.") from e

        slides = []
        for i, p in enumerate(manifest[: lim["max_pages"]], start=1):
            path = Path(tmp) / f"page-{i}.png"
            if not path.is_file() or path.stat().st_size > MAX_PNG_BYTES:
                raise DeckError("A slide could not be rendered.")
            w, h = int(p["width"]), int(p["height"])
            if w > lim["width"] or h > lim["max_height"]:
                raise DeckError("A slide rendered larger than allowed.")
            slides.append(RenderedSlide(i, path.read_bytes(), w, h, str(p["hash"]), str(p["dhash"]),
                                        _clean_text(p.get("text")), _clean_boxes(p.get("image_boxes"))))
        if not slides:
            raise DeckError("The PDF has no pages.")
        return slides


def _clean_text(value) -> str:
    return " ".join(value.split())[:MAX_TEXT] if isinstance(value, str) else ""


def _clean_boxes(value) -> tuple:
    """Boxes from the child, checked again here: the parent never trusts what the child printed."""
    out = []
    for b in value if isinstance(value, list) else []:
        try:
            x0, y0, x1, y1 = (float(v) for v in b)
        except (TypeError, ValueError):
            continue
        if 0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000:
            out.append((x0, y0, x1, y1))
        if len(out) >= MAX_IMAGE_BOXES:
            break
    return tuple(out)


# --- child ----------------------------------------------------------------------------------


def _embedded_image_boxes(page, pdfium):
    """Where the page's own pictures are, as [x0, y0, x1, y1] in 0..1000 from the top left.

    Only for a plain page: a rotated or cropped one needs more transforms than are worth the risk, and
    the model's boxes are kept there. Tiny pictures (decoration) and a picture that is the whole slide
    (a background) are left out, as are pictures nested inside another object. Idea from PR #5.
    """
    width, height = page.get_size()
    if page.get_rotation() or tuple(page.get_bbox()) != (0, 0, width, height):
        return []
    boxes = []
    for obj in page.get_objects(filter=[pdfium.raw.FPDF_PAGEOBJ_IMAGE]):
        if obj.level:
            continue
        left, bottom, right, top = obj.get_bounds()
        box = [max(0, left / width * 1000), max(0, (height - top) / height * 1000),
               min(1000, right / width * 1000), min(1000, (height - bottom) / height * 1000)]
        area = (box[2] - box[0]) * (box[3] - box[1])
        if box[0] < box[2] and box[1] < box[3] and 10000 < area < 900000:
            boxes.append([round(v, 1) for v in box])
    return boxes


def _page_text(page) -> str:
    textpage = page.get_textpage()
    try:
        return " ".join(textpage.get_text_range().split())[:MAX_TEXT]
    finally:
        textpage.close()


def _fail(message: str):
    sys.stdout.write(json.dumps({"error": message}))
    sys.stdout.flush()
    sys.exit(KNOWN_ERROR_EXIT)


def _child(argv: list[str]) -> None:
    tmp, width, max_height, max_pages, memory_mb, timeout_s = argv
    width, max_height, max_pages, memory_mb, timeout_s = map(int, (width, max_height, max_pages, memory_mb, timeout_s))

    # Limits first, before the PDF library or the file are loaded. Hard limits too, so nothing in
    # this process can raise them again.
    try:
        import resource

        mem = memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
        resource.setrlimit(resource.RLIMIT_CPU, (timeout_s, timeout_s))
        resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_PNG_BYTES, MAX_PNG_BYTES))
    except (ImportError, ValueError, OSError):
        pass  # not on Linux: the parent's timeout still applies

    import pypdfium2 as pdfium
    from PIL import Image

    from src.decks.slides import content_hash, difference_hash

    Image.MAX_IMAGE_PIXELS = width * max_height + 1

    try:
        pdf = pdfium.PdfDocument(str(Path(tmp) / "deck.pdf"))
    except pdfium.PdfiumError:
        _fail("The PDF could not be opened. It may be damaged or password protected.")
    if len(pdf) == 0:
        _fail("The PDF has no pages.")
    if len(pdf) > max_pages:
        _fail(f"The deck has {len(pdf)} pages; the limit is {max_pages}. Upload the part with the circuits.")

    pages = []
    for i in range(len(pdf)):
        page = pdf[i]
        pw, ph = page.get_width(), page.get_height()
        if pw <= 0 or ph <= 0:
            _fail(f"Page {i + 1} has no size.")
        # Extras only: a page whose text or pictures cannot be read still renders.
        try:
            text = _page_text(page)
        except Exception:
            text = ""
        try:
            image_boxes = _embedded_image_boxes(page, pdfium)
        except Exception:
            image_boxes = []
        # Render at the slide width, unless that would make a very tall page taller than allowed.
        scale = min(width / pw, max_height / ph)
        img = page.render(scale=scale).to_pil().convert("RGB")
        page.close()
        if img.width > width or img.height > max_height:
            img.thumbnail((width, max_height))
        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        (Path(tmp) / f"page-{i + 1}.png").write_bytes(buf.getvalue())
        pages.append({"width": img.width, "height": img.height,
                      "hash": content_hash(img), "dhash": difference_hash(img),
                      "text": text, "image_boxes": image_boxes})
    pdf.close()
    sys.stdout.write(json.dumps({"pages": pages}))


if __name__ == "__main__":
    _child(sys.argv[1:])
