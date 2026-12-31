"""Bounded, network-isolated decoding of registered PDF and image media."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from struct import unpack_from

from core.services import pdf_raster
from core.services.pdf_raster import PdfRasterError

_MIB = 1024**2


def _env_bytes(names: tuple[str, ...], default: int, *, minimum: int, maximum: int) -> int:
    """Read a bounded byte limit from the environment (V1.4 large uploads)."""
    for name in names:
        raw = (os.environ.get(name) or "").strip()
        if not raw:
            continue
        try:
            value = int(raw)
        except ValueError:
            continue
        if value <= 0:
            continue
        return min(maximum, max(minimum, value))
    return default


# V1.4 REQ-02: a 200–600 MiB tender/check upload must be rasterizable and the
# per-image sandbox budget must cover the parser's 25 MiB embedded-image cap.
_MAX_PDF_BYTES = _env_bytes(
    ("GAW_MEDIA_MAX_PDF_BYTES", "GAW_MAX_LARGE_UPLOAD_BYTES"),
    200 * _MIB, minimum=10 * _MIB, maximum=600 * _MIB,
)
_MAX_IMAGE_BYTES = _env_bytes(
    ("GAW_MEDIA_MAX_IMAGE_BYTES",),
    10 * _MIB, minimum=10 * _MIB, maximum=25 * _MIB,
)
# RGB plus at most one filter byte per pixel, with room for PNG and zlib framing.
_MAX_NORMALIZED_BYTES = 4 * pdf_raster.MAX_PIXELS + 1024**2
_MAX_INFO_BYTES = 64 * 1024
_MAX_JOB_SECONDS = 360
_MAX_TOOL_SECONDS = 60
_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8\xff"
_CFB_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")
_CFB_FREE = 0xFFFFFFFF
_CFB_END = 0xFFFFFFFE
_CFB_FAT = 0xFFFFFFFD
_CFB_DIFAT = 0xFFFFFFFC
_CFB_MAX_DIRECTORY_BYTES = 512 * 1024


class InvalidCfbDirectory(ValueError):
    """A compound file whose directory cannot be walked safely."""


def validate_cfb_directory(data: bytes, *, required_any: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Walk a compound-file directory with the same bounds as Word preflight.

    L-3: ``.xls`` and CFB ``.wps`` uploads used to validate only the 8-byte
    magic.  This reuses the Word CFB rules — sector/FAT/DIFAT consistency, a
    bounded directory chain, duplicate-free UTF-16 names without NULs, stream
    lengths inside the file — so a malformed container cannot reach
    LibreOffice.  Returns the case-folded stream names.
    """
    if len(data) < 512 or not data.startswith(_CFB_MAGIC):
        raise InvalidCfbDirectory("CFB header missing")
    major, order, shift, mini_shift = unpack_from("<HHHH", data, 26)
    if (major, shift) not in {(3, 9), (4, 12)} or order != 0xFFFE or mini_shift != 6:
        raise InvalidCfbDirectory("CFB header invalid")
    sector_size = 1 << shift
    words_per_sector = sector_size // 4
    if len(data) < 3 * sector_size or len(data) % sector_size != 0:
        raise InvalidCfbDirectory("CFB sector layout invalid")
    sector_count = len(data) // sector_size - 1
    max_directory_sectors = _CFB_MAX_DIRECTORY_BYTES // sector_size

    def sector(index: int) -> memoryview:
        if not 0 <= index < sector_count:
            raise InvalidCfbDirectory("CFB sector index out of range")
        offset = (index + 1) * sector_size
        return memoryview(data)[offset:offset + sector_size]

    (directory_count, fat_count, directory_start, _, mini_cutoff, _mini_start,
     mini_count, difat, difat_count) = unpack_from("<9I", data, 40)
    if mini_cutoff != 4096 or not fat_count or not (
            fat_count <= (sector_count + words_per_sector - 1) // words_per_sector):
        raise InvalidCfbDirectory("CFB FAT header invalid")
    if not ((major == 3 and directory_count == 0)
            or 0 < directory_count <= max_directory_sectors):
        raise InvalidCfbDirectory("CFB directory count invalid")
    if mini_count > sector_count or difat_count > sector_count:
        raise InvalidCfbDirectory("CFB chain counts invalid")
    fat_sectors = [number for number in unpack_from("<109I", data, 76) if number != _CFB_FREE]
    difat_sectors: set[int] = set()
    for _ in range(difat_count):
        if difat in difat_sectors or len(fat_sectors) > fat_count or difat >= sector_count:
            raise InvalidCfbDirectory("CFB DIFAT chain invalid")
        difat_sectors.add(difat)
        words = unpack_from(f"<{words_per_sector}I", sector(difat))
        fat_sectors.extend(number for number in words[:-1] if number != _CFB_FREE)
        difat = words[-1]
    if (difat not in {_CFB_FREE, _CFB_END}
            or not fat_sectors
            or len(fat_sectors) != len(set(fat_sectors))
            or len(fat_sectors) != fat_count):
        raise InvalidCfbDirectory("CFB FAT sector list invalid")
    fat = [entry for index in fat_sectors for entry in unpack_from(f"<{words_per_sector}I", sector(index))]
    if len(fat) < sector_count or any(fat[index] != _CFB_FAT for index in fat_sectors):
        raise InvalidCfbDirectory("CFB FAT invalid")
    if any(fat[index] != _CFB_DIFAT for index in difat_sectors):
        raise InvalidCfbDirectory("CFB DIFAT markers invalid")

    directories: list[int] = []
    seen: set[int] = set()
    current = directory_start
    while current != _CFB_END:
        if (not 0 <= current < sector_count or current in seen
                or len(seen) >= max_directory_sectors):
            raise InvalidCfbDirectory("CFB directory chain invalid")
        seen.add(current)
        directories.append(current)
        current = fat[current]
    if not directories or (major == 4 and len(directories) != directory_count):
        raise InvalidCfbDirectory("CFB directory chain empty")

    streams: dict[str, int] = {}
    root_found = False
    for index in directories:
        view = sector(index)
        for offset in range(0, sector_size, 128):
            size, kind = unpack_from("<HB", view, offset + 64)
            if kind == 0:
                continue
            if kind not in {2, 5} or not 4 <= size <= 64 or size % 2:
                raise InvalidCfbDirectory("CFB directory entry invalid")
            name_field = bytes(view[offset:offset + size])
            if not name_field.endswith(b"\0\0"):
                raise InvalidCfbDirectory("CFB entry name unterminated")
            try:
                name = name_field[:-2].decode("utf-16-le").casefold()
            except UnicodeError:
                raise InvalidCfbDirectory("CFB entry name invalid") from None
            if "\0" in name or name in streams:
                raise InvalidCfbDirectory("CFB entry name duplicated or NUL")
            _start, length = unpack_from("<IQ", view, offset + 116)
            if major == 3:
                length &= 0xFFFFFFFF
            if length > len(data):
                raise InvalidCfbDirectory("CFB stream length exceeds file")
            if kind == 5:
                if index != directories[0] or offset != 0 or name != "root entry":
                    raise InvalidCfbDirectory("CFB root entry invalid")
                root_found = True
            else:
                streams[name] = length
    if not root_found:
        raise InvalidCfbDirectory("CFB root entry missing")
    if required_any and not any(name.casefold() in streams for name in required_any):
        raise InvalidCfbDirectory("CFB required stream missing")
    return tuple(streams)



class SandboxedPng(bytes):
    """An image produced or checked by the sandbox for document composition."""

    @property
    def size(self) -> tuple[int, int]:
        return unpack_from(">II", self, 16)


_IMAGE_WORKER = """
import sys
import warnings
sys.path.insert(0, '/image-modules')
from PIL import Image, ImageOps, PngImagePlugin

operation = sys.argv[1]
limit = int(sys.argv[2])
formats = tuple(sys.argv[3:])
Image.MAX_IMAGE_PIXELS = limit
PngImagePlugin.MAX_TEXT_CHUNK = 1024 * 1024
PngImagePlugin.MAX_TEXT_MEMORY = 4 * 1024 * 1024
warnings.simplefilter('error', Image.DecompressionBombWarning)
try:
    with Image.open('/input', formats=formats) as image:
        width, height = image.size
        if width < 1 or height < 1 or width * height > limit:
            raise Image.DecompressionBombError('pixel limit')
        if getattr(image, 'n_frames', 1) != 1:
            raise ValueError('multiple frames')
        image.verify()
    with Image.open('/input', formats=formats) as image:
        image.load()
        if operation == 'normalize':
            with ImageOps.exif_transpose(image) as oriented, oriented.convert('RGBA') as rgba:
                clean = Image.new('RGB', rgba.size, 'white')
                with rgba.getchannel('A') as alpha:
                    clean.paste(rgba, mask=alpha)
except (Image.DecompressionBombError, Image.DecompressionBombWarning):
    print('LIMIT_PIXELS')
except Exception:
    print('IMAGE_CORRUPT')
else:
    if operation == 'normalize':
        # A fresh canvas carries only composited pixels into the encoder.
        with clean:
            clean.save(sys.stdout.buffer, 'PNG')
    else:
        print(width, height)
"""


def _deadline(deadline: float | None) -> float:
    limit = time.monotonic() + _MAX_JOB_SECONDS
    return limit if deadline is None else min(limit, deadline)


def _run(
    source: Path, command: list[str], *, deadline: float, output_limit: int,
    failure: str, bindings: tuple[str, ...] = (),
) -> bytes:
    timeout = min(_MAX_TOOL_SECONDS, deadline - time.monotonic())
    if timeout <= 0:
        raise PdfRasterError("TIMEOUT")
    tools = (pdf_raster.BWRAP, pdf_raster.PRLIMIT, command[0])
    if not all(Path(tool).is_file() for tool in tools):
        raise PdfRasterError("RASTERIZER_UNAVAILABLE")
    argv = [
        pdf_raster.BWRAP, "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL",
        "--ro-bind", "/usr", "/usr", "--ro-bind-try", "/lib", "/lib",
        "--ro-bind-try", "/lib64", "/lib64", "--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache",
        "--ro-bind-try", "/etc/fonts", "/etc/fonts", "--dev", "/dev", "--tmpfs", "/tmp",
        *bindings, "--ro-bind", str(source), "/input", "--chdir", "/tmp", "--clearenv",
        "--setenv", "LANG", "C", "--setenv", "HOME", "/tmp",
        pdf_raster.PRLIMIT, "--as=2147483648", "--cpu=60", f"--fsize={output_limit}", "--nofile=64",
        "--", *command,
    ]
    # stdout is a bounded file descriptor. The tool has no writable mount on the host.
    with tempfile.TemporaryFile(dir=source.parent) as output:
        try:
            process = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                                     timeout=timeout, close_fds=True, check=False, env={})
        except subprocess.TimeoutExpired:
            raise PdfRasterError("TIMEOUT") from None
        except (OSError, ValueError):
            raise PdfRasterError("RASTERIZER_UNAVAILABLE") from None
        output.seek(0)
        data = output.read(output_limit + 1)
        if process.returncode != 0 or len(data) > output_limit:
            raise PdfRasterError(failure)
        return data


def _image_runtime() -> tuple[str, tuple[str, ...]]:
    if getattr(sys, "frozen", False):
        python = Path("/usr/bin/python3")
        pillow = Path("/usr/lib/python3/dist-packages/PIL")
    else:
        from PIL import Image

        python = Path(getattr(sys, "_base_executable", sys.executable)).resolve()
        pillow = Path(Image.__file__).resolve().parent
    if not pillow.is_dir():
        raise PdfRasterError("RASTERIZER_UNAVAILABLE")
    bindings = ["--ro-bind", str(pillow), "/image-modules/PIL"]
    wheels = pillow.with_name("pillow.libs")
    if wheels.is_dir():
        bindings.extend(("--ro-bind", str(wheels), "/image-modules/pillow.libs"))
    if not python.is_relative_to("/usr"):
        # A standalone Python distribution needs its own stdlib and dynamic libraries.
        prefix = str(Path(sys.base_prefix).resolve())
        bindings.extend(("--ro-bind", prefix, prefix))
    return str(python), tuple(bindings)


def _run_image(
    source: Path, *, deadline: float, formats: tuple[str, ...], normalize: bool = False,
) -> bytes:
    python, bindings = _image_runtime()
    operation = "normalize" if normalize else "validate"
    reply = _run(
        source, [python, "-I", "-B", "-S", "-c", _IMAGE_WORKER, operation, str(pdf_raster.MAX_PIXELS), *formats],
        deadline=deadline, output_limit=_MAX_NORMALIZED_BYTES if normalize else 1024,
        failure="IMAGE_CORRUPT", bindings=bindings,
    )
    if reply == b"LIMIT_PIXELS\n":
        raise PdfRasterError("LIMIT_PIXELS")
    return reply


def _validate_image(source: Path, *, deadline: float, formats: tuple[str, ...]) -> tuple[int, int]:
    return _image_size(_run_image(source, deadline=deadline, formats=formats))


def _image_size(reply: bytes) -> tuple[int, int]:
    match = re.fullmatch(rb"([0-9]{1,8}) ([0-9]{1,8})\n", reply)
    if match is None:
        raise PdfRasterError("IMAGE_CORRUPT")
    width, height = int(match[1]), int(match[2])
    if width < 1 or height < 1 or width * height > pdf_raster.MAX_PIXELS:
        raise PdfRasterError("LIMIT_PIXELS")
    return width, height


def _process_image(data: bytes, *, normalize: bool = False, png_only: bool = False) -> bytes:
    if not data.startswith((_PNG,) if png_only else (_PNG, _JPEG)):
        raise PdfRasterError("TYPE_MISMATCH")
    if len(data) > _MAX_IMAGE_BYTES:
        raise PdfRasterError("IMAGE_CORRUPT")
    with tempfile.TemporaryDirectory(prefix="gaw-image-") as root:
        source = Path(root, "image")
        source.write_bytes(data)
        return _run_image(source, deadline=_deadline(None), formats=("PNG",) if png_only else ("PNG", "JPEG"),
                          normalize=normalize)


def validate_image(data: bytes) -> tuple[int, int]:
    return _image_size(_process_image(data))


def validate_rendered_png(data: bytes) -> SandboxedPng:
    """Validate a previously rendered Poppler PNG from the page cache."""
    _image_size(_process_image(data, png_only=True))
    return SandboxedPng(data)


def normalize_image(data: bytes) -> SandboxedPng:
    """Apply orientation, composite on white and encode a metadata-free RGB PNG."""
    reply = _process_image(data, normalize=True)
    if not reply.startswith(_PNG) or not reply.endswith(b"\x00\x00\x00\x00IEND\xaeB`\x82"):
        raise PdfRasterError("IMAGE_CORRUPT")
    return SandboxedPng(reply)


def pdf_page_count(data: bytes, *, deadline: float | None = None) -> int:
    """Return the PDF page count inside the same hardened sandbox.

    Reuses the PDF magic/size limits and ``pdfinfo`` output limits; callers
    still must not pass an out-of-range explicit page spec to
    :func:`iter_pdf_pages`.
    """
    if not data.startswith(b"%PDF-"):
        raise PdfRasterError("TYPE_MISMATCH")
    if len(data) > _MAX_PDF_BYTES:
        raise PdfRasterError("PAYLOAD_TOO_LARGE")
    deadline = _deadline(deadline)
    with tempfile.TemporaryDirectory(prefix="gaw-pdf-") as root:
        source = Path(root, "document")
        source.write_bytes(data)
        info = _run(source, [pdf_raster.PDFINFO, "/input"], deadline=deadline,
                    output_limit=_MAX_INFO_BYTES, failure="RASTER_FAILED")
        counts = re.findall(rb"^Pages:[ \t]+([0-9]{1,9})[ \t]*$", info, re.MULTILINE)
        if len(counts) != 1:
            raise PdfRasterError("RASTER_FAILED")
        count = int(counts[0])
        if count < 1:
            raise PdfRasterError("RASTER_FAILED")
        return count


def iter_pdf_pages(
    data: bytes, spec: str, *, dpi: int, max_pages: int = pdf_raster.MAX_PAGES_PER_TASK,
    deadline: float | None = None,
) -> Iterator[dict[str, int | bytes]]:
    if not data.startswith(b"%PDF-"):
        raise PdfRasterError("TYPE_MISMATCH")
    if len(data) > _MAX_PDF_BYTES:
        raise PdfRasterError("PAYLOAD_TOO_LARGE")
    if not pdf_raster.MIN_DPI <= dpi <= pdf_raster.MAX_DPI:
        raise PdfRasterError("PAGE_RANGE_INVALID")
    deadline = _deadline(deadline)
    with tempfile.TemporaryDirectory(prefix="gaw-pdf-") as root:
        source = Path(root, "document")
        source.write_bytes(data)
        info = _run(source, [pdf_raster.PDFINFO, "/input"], deadline=deadline,
                    output_limit=_MAX_INFO_BYTES, failure="RASTER_FAILED")
        counts = re.findall(rb"^Pages:[ \t]+([0-9]{1,9})[ \t]*$", info, re.MULTILINE)
        if len(counts) != 1:
            raise PdfRasterError("RASTER_FAILED")
        count = int(counts[0])
        for page in pdf_raster.parse_page_ranges(spec, count, max_pages=max_pages):
            raw = _run(source, [pdf_raster.PDFTOPPM, "-f", str(page), "-l", str(page),
                                "-singlefile", "-r", str(dpi), "-png", '/input'],
                       deadline=deadline, output_limit=_MAX_IMAGE_BYTES, failure="RASTER_FAILED")
            if not raw.startswith(_PNG):
                raise PdfRasterError("IMAGE_CORRUPT")
            image = Path(root, "page")
            image.write_bytes(raw)
            width, height = _validate_image(image, deadline=deadline, formats=("PNG",))
            yield {"physical_page_no": page, "page_count": count, "dpi": dpi,
                   "width": width, "height": height, "content": raw}
