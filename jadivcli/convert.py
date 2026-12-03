"""File-conversion helpers used by the merge commands.

These functions funnel arbitrary input files through PDF as a common
intermediate so that any mix of formats can be combined:

* office/text documents are converted to PDF with LibreOffice (``soffice``);
* images are converted to PDF with Pillow;
* PDFs are used as-is.

The heavy third-party libraries (``pypdf``, ``Pillow``, ``pymupdf``) are
optional — they are imported lazily so the rest of the tool keeps working when
they are absent. The merge commands check availability up front and print a
clear install hint instead of failing with a traceback.
"""

from __future__ import annotations

import errno
import importlib
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from types import ModuleType
from typing import List, Optional

# Extensions handled directly as images (everything else that is not a PDF is
# treated as a document and converted with LibreOffice).
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".webp"}


class ConversionError(RuntimeError):
    """Raised when a file cannot be converted to the requested format."""


def optional_import(name: str) -> Optional[ModuleType]:
    """Import ``name`` and return the module, or ``None`` if it is unavailable.

    Catches not just :class:`ImportError` but any failure raised while importing
    (a broken optional dependency can fail in other ways), so a missing or
    misconfigured library degrades to a clean "install it" hint rather than
    crashing the shell.
    """
    try:
        return importlib.import_module(name)
    except BaseException:  # noqa: BLE001 - an optional import must never crash us.
        return None


def file_kind(path: Path) -> str:
    """Classify a path as ``"pdf"``, ``"image"`` or ``"document"`` by extension."""
    ext = path.suffix.lower()
    if ext == ".pdf":
        return "pdf"
    if ext in IMAGE_EXTS:
        return "image"
    return "document"


def _to_rgb_on_white(img, Image, ImageOps):
    """Apply EXIF orientation and composite transparency onto white."""
    oriented = ImageOps.exif_transpose(img)
    if "A" in oriented.getbands() or "transparency" in oriented.info:
        rgba = oriented.convert("RGBA")
        background = Image.new("RGB", rgba.size, "white")
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return oriented.convert("RGB")


def _image_to_pdf(path: Path, tmpdir: Path) -> Path:
    Image = optional_import("PIL.Image")
    ImageOps = optional_import("PIL.ImageOps")
    if Image is None or ImageOps is None:
        raise ConversionError("Pillow is required for image inputs")
    out = tmpdir / (path.stem + ".pdf")
    try:
        with Image.open(path) as img:
            _to_rgb_on_white(img, Image, ImageOps).save(out, "PDF")
    except Exception as exc:  # noqa: BLE001 - surface any Pillow failure cleanly.
        raise ConversionError(f"could not convert image '{path.name}': {exc}") from exc
    return out


def _document_to_pdf(path: Path, tmpdir: Path) -> Path:
    if shutil.which("soffice") is None:
        raise ConversionError("LibreOffice (soffice) is required for document inputs")
    # A throwaway user profile lets soffice run even if a desktop instance is open.
    profile = (tmpdir / "loprofile").as_uri()
    try:
        subprocess.run(
            [
                "soffice", "--headless", f"-env:UserInstallation={profile}",
                "--convert-to", "pdf", "--outdir", str(tmpdir), str(path),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        raise ConversionError(f"LibreOffice timed out converting '{path.name}'") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or b"").decode(errors="replace").strip()
        raise ConversionError(f"LibreOffice failed to convert '{path.name}': {detail}") from exc
    out = tmpdir / (path.stem + ".pdf")
    if not out.exists():
        raise ConversionError(f"LibreOffice produced no PDF for '{path.name}'")
    return out


def to_pdf(path: Path, tmpdir: Path) -> Path:
    """Convert ``path`` to a PDF inside ``tmpdir`` and return the PDF path.

    PDFs are returned unchanged. Raises :class:`ConversionError` on failure.
    """
    kind = file_kind(path)
    if kind == "pdf":
        return path
    # A unique subdirectory per input avoids collisions when two inputs share a
    # filename stem (e.g. a/report.docx and b/report.odt both -> report.pdf).
    workdir = Path(tempfile.mkdtemp(dir=tmpdir))
    if kind == "image":
        return _image_to_pdf(path, workdir)
    return _document_to_pdf(path, workdir)


def _temporary_output_path(output: Path) -> Path:
    """Reserve a temporary file beside output so replacement stays on one filesystem."""
    fd, name = tempfile.mkstemp(prefix=f".{output.name}.", suffix=".tmp", dir=output.parent)
    os.close(fd)
    return Path(name)


def _replace_output(temp_path: Path, output: Path) -> None:
    try:
        try:
            output_mode = stat.S_IMODE(output.stat().st_mode)
        except FileNotFoundError:
            output_mode = None
        if output_mode is not None and not output_mode & 0o222:
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(output))
        if output_mode is None:
            # Match open(..., "wb") for a new file: 0666 filtered by umask.
            current_umask = os.umask(0)
            os.umask(current_umask)
            output_mode = 0o666 & ~current_umask
        temp_path.chmod(output_mode)
        os.replace(temp_path, output)
    finally:
        temp_path.unlink(missing_ok=True)


def merge_pdfs(pdf_paths: List[Path], output: Path) -> None:
    """Concatenate PDF inputs into output without truncating an existing file on failure."""
    pypdf = optional_import("pypdf")
    if pypdf is None:
        raise ConversionError("pypdf is required to merge PDFs")
    output = output.resolve()
    writer = pypdf.PdfWriter()
    temp_path = _temporary_output_path(output)
    try:
        for pdf in pdf_paths:
            try:
                writer.append(str(pdf))
            except Exception as exc:  # noqa: BLE001 - normalize library errors per input.
                raise ConversionError(f"could not merge PDF '{pdf.name}': {exc}") from exc
        try:
            with open(temp_path, "wb") as fh:
                writer.write(fh)
        except Exception as exc:  # noqa: BLE001 - keep library-specific errors friendly.
            raise ConversionError(f"could not write merged PDF: {exc}") from exc
        _replace_output(temp_path, output)
    finally:
        writer.close()
        temp_path.unlink(missing_ok=True)

def pdf_to_images(pdf_path: Path, dpi: int = 150) -> list:
    """Render every page of a PDF to a list of Pillow images."""
    fitz = optional_import("fitz")  # provided by the pymupdf package
    Image = optional_import("PIL.Image")
    if fitz is None or Image is None:
        raise ConversionError("pymupdf and Pillow are required to rasterise PDFs")
    images = []
    try:
        with fitz.open(pdf_path) as doc:
            for page in doc:
                pix = page.get_pixmap(dpi=dpi)
                images.append(Image.frombytes("RGB", (pix.width, pix.height), pix.samples))
    except Exception as exc:  # noqa: BLE001 - include the offending PDF in diagnostics.
        raise ConversionError(f"could not render PDF '{pdf_path.name}': {exc}") from exc
    return images

def stitch_vertical(images: list, output: Path) -> None:
    """Stack images top-to-bottom into a single PNG saved atomically at output."""
    Image = optional_import("PIL.Image")
    if Image is None:
        raise ConversionError("Pillow is required to stitch images")
    if not images:
        raise ConversionError("there is nothing to stitch")
    width = max(img.width for img in images)
    height = sum(img.height for img in images)
    canvas = Image.new("RGB", (width, height), "white")
    output = output.resolve()
    temp_path = _temporary_output_path(output)
    try:
        y = 0
        for img in images:
            rgb = img.convert("RGB")
            canvas.paste(rgb, (0, y))
            y += rgb.height
        canvas.save(temp_path, "PNG")
        _replace_output(temp_path, output)
    except Exception as exc:  # noqa: BLE001 - normalize Pillow errors.
        raise ConversionError(f"could not stitch PNG: {exc}") from exc
    finally:
        temp_path.unlink(missing_ok=True)

def load_image(path: Path):
    """Open an image file as an RGB Pillow image (used by the all-images fast path)."""
    Image = optional_import("PIL.Image")
    ImageOps = optional_import("PIL.ImageOps")
    if Image is None or ImageOps is None:
        raise ConversionError("Pillow is required for image inputs")
    try:
        with Image.open(path) as img:
            return _to_rgb_on_white(img, Image, ImageOps)
    except Exception as exc:  # noqa: BLE001 - surface any Pillow failure cleanly.
        raise ConversionError(f"could not open image '{path.name}': {exc}") from exc
