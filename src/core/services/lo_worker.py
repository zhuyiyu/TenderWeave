"""LibreOffice conversion in a private mount, process, IPC and network namespace."""

from __future__ import annotations

import io
import os
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from core.security.linux_seccomp import socket_filter
from core.security.word_cfb import MAGIC, InvalidCfbHeader, validate_word_cfb

# The launcher handles the first-run profile restart inside the same sandbox.
LIBREOFFICE = "/usr/lib/libreoffice/program/oosplash"
BWRAP = "/usr/bin/bwrap"
PRLIMIT = "/usr/bin/prlimit"
TIMEOUT_SECONDS = 90
MAX_AS_BYTES = 4 * 1024 * 1024 * 1024
MAX_CPU_SECONDS = 45
# V1.4 REQ-02: 300 MiB legacy uploads; the derived copy is capped separately.
MAX_FSIZE_BYTES = 300 * 1024 * 1024
MAX_DERIVED_BYTES = 200 * 1024 * 1024
_DERIVED_ENV = "GAW_LO_MAX_DERIVED_BYTES"

# extension -> (derived suffix, LibreOffice infilter or "", convert target)
LEGACY_ROUTES: dict[str, tuple[str, str, str]] = {
    ".doc": (".docx", "MS Word 97", "docx:Office Open XML Text"),
    ".wps": (".docx", "", "docx:Office Open XML Text"),
    ".rtf": (".docx", "", "docx:Office Open XML Text"),
    ".xls": (".xlsx", "MS Excel 97", "xlsx:Calc MS Excel 2007 XML"),
}


def max_derived_bytes() -> int:
    """Derived-file cap, configurable through ``GAW_LO_MAX_DERIVED_BYTES``.

    L-4: the environment override may never exceed the 300 MiB upload/file
    ceiling (``MAX_FSIZE_BYTES``); otherwise a 900 MiB derived copy would
    bypass both the upload budget and the parser's address-space limit.
    """
    raw = (os.environ.get(_DERIVED_ENV) or "").strip()
    if not raw:
        return MAX_DERIVED_BYTES
    try:
        value = int(raw)
    except ValueError:
        return MAX_DERIVED_BYTES
    if value <= 0:
        return MAX_DERIVED_BYTES
    return min(MAX_FSIZE_BYTES, max(1024 * 1024, value))



def _write_profile_config(profile_home: Path) -> None:
    user_dir = profile_home / "user-profile" / "user"
    user_dir.mkdir(parents=True, exist_ok=True)
    config = user_dir / "registrymodifications.xcu"
    config.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry"
 xmlns:xs="http://www.w3.org/2001/XMLSchema">
 <item oor:path="/org.openoffice.Office.Common/Security/Scripting">
  <prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop>
  <prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop>
  <prop oor:name="DisableActiveContent" oor:op="fuse"><value>true</value></prop>
  <prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop>
 </item>
 <item oor:path="/org.openoffice.Office.Writer/Content/Update">
  <prop oor:name="Link" oor:op="fuse"><value>0</value></prop>
  <prop oor:name="Field" oor:op="fuse"><value>false</value></prop>
  <prop oor:name="Chart" oor:op="fuse"><value>false</value></prop>
 </item>
</oor:items>
""",
        encoding="utf-8",
    )


def _run_sandbox(
    source: Path, outdir: Path, profile_home: Path, command: list[str],
    *, timeout: float | int = TIMEOUT_SECONDS, input_name: str = "/input.doc",
) -> subprocess.CompletedProcess[bytes]:
    filters = socket_filter(allow_unix=True)
    if filters is None or not all(Path(tool).is_file() for tool in (BWRAP, PRLIMIT, command[0])):
        raise OSError("document conversion isolation unavailable")
    with tempfile.TemporaryFile() as seccomp, tempfile.TemporaryFile() as errors:
        seccomp.write(filters)
        seccomp.seek(0)
        argv = [
            BWRAP, "--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL",
            "--ro-bind", "/usr/lib", "/usr/lib", "--ro-bind-try", "/lib", "/lib",
            "--ro-bind-try", "/lib64", "/lib64", "--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache",
            "--ro-bind-try", "/usr/share/fonts", "/usr/share/fonts",
            "--ro-bind-try", "/usr/share/fontconfig", "/usr/share/fontconfig",
            "--ro-bind-try", "/usr/share/liblangtag", "/usr/share/liblangtag",
            "--ro-bind-try", "/etc/libreoffice/registry", "/etc/libreoffice/registry",
            "--ro-bind-try", "/etc/fonts", "/etc/fonts", "--ro-bind", PRLIMIT, PRLIMIT,
            "--ro-bind", command[0], command[0], "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--ro-bind", str(source), input_name, "--bind", str(outdir), "/out",
            "--bind", str(profile_home), "/profile", "--chdir", "/profile", "--clearenv",
            "--setenv", "HOME", "/profile", "--setenv", "TMPDIR", "/tmp",
            "--setenv", "LANG", "C.UTF-8", "--setenv", "SAL_USE_VCLPLUGIN", "svp",
            "--setenv", "SAL_DISABLE_OPENCL", "1", "--seccomp", str(seccomp.fileno()),
            PRLIMIT, f"--as={MAX_AS_BYTES}", f"--cpu={MAX_CPU_SECONDS}",
            f"--fsize={MAX_FSIZE_BYTES}", "--nofile=64", "--", *command,
        ]
        effective_timeout = float(timeout)
        if effective_timeout <= 0:
            raise subprocess.TimeoutExpired(command, effective_timeout)
        result = subprocess.run(
            argv, env={}, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=errors,
            timeout=effective_timeout, close_fds=True, pass_fds=(seccomp.fileno(),), check=False,
        )
        errors.seek(0)
        result.stderr = errors.read(4096)
        return result


def _validate_cfb_container(data: bytes, *, require_workbook: bool = False) -> None:
    """Structural CFB check for non-Word OLE2 uploads (``.xls`` / ``.wps``).

    L-3: the header check is now followed by the same bounded directory/FAT
    traversal used for Word CFB files, so duplicated or NUL stream names, bad
    sector chains and oversized stream declarations fail closed before
    LibreOffice sees the bytes.
    """
    from core.security.media_sandbox import InvalidCfbDirectory, validate_cfb_directory

    if len(data) < 512 or not data.startswith(MAGIC):
        raise InvalidCfbHeader
    try:
        validate_cfb_directory(
            data, required_any=("Workbook", "Book") if require_workbook else ())
    except InvalidCfbDirectory as exc:
        raise ValueError("ACTIVE_CONTENT_REJECTED") from exc


def _preflight_legacy(data: bytes, ext: str) -> None:
    """Reject bytes whose magic/payload never belongs in the legacy route."""
    if ext == ".doc":
        if not data.startswith(MAGIC):
            raise InvalidCfbHeader
        validate_word_cfb(data)
        return
    if ext == ".xls":
        _validate_cfb_container(data, require_workbook=True)
        return
    if ext == ".wps":
        if data.startswith(b"PK\x03\x04"):
            raise ValueError("OOXML_WPS_PASSTHROUGH")
        _validate_cfb_container(data)
        return
    if ext == ".rtf":
        if data[:64].lstrip()[:5] != b"{\\rtf":
            raise InvalidCfbHeader
        lowered = data.lower()
        if b"\\objdata" in lowered or b"\\object" in lowered:
            raise ValueError("ACTIVE_CONTENT_REJECTED")
        return
    raise InvalidCfbHeader


def _worker_main(argv: list[str]) -> int:
    if len(argv) not in {4, 5}:
        return 2
    input_path, outdir, profile_home = map(Path, argv[1:4])
    ext = str(argv[4]).lower() if len(argv) == 5 else ".doc"
    if ext not in LEGACY_ROUTES:
        return 8
    try:
        _preflight_legacy(input_path.read_bytes(), ext)
    except InvalidCfbHeader:
        return 6  # Retain the conversion error for bytes without a recognizable CFB header.
    except ValueError:
        return 8
    except OSError:
        return 5
    _write_profile_config(profile_home)
    target_ext, infilter, convert_to = LEGACY_ROUTES[ext]
    command = [
        LIBREOFFICE, "--headless", "--norestore", "--nolockcheck", "--nodefault", "--nofirststartwizard",
        "-env:UserInstallation=file:///profile/user-profile",
    ]
    if infilter:
        command.append(f"--infilter={infilter}")
    command += ["--convert-to", convert_to, "--outdir", "/out", f"/input{ext}"]
    raw_timeout = os.environ.get("GAW_LO_TIMEOUT", "")
    try:
        effective_timeout = (
            min(float(TIMEOUT_SECONDS), float(raw_timeout)) if raw_timeout else float(TIMEOUT_SECONDS)
        )
    except ValueError:
        effective_timeout = float(TIMEOUT_SECONDS)
    if effective_timeout <= 0:
        return 4
    try:
        result = _run_sandbox(input_path, outdir, profile_home, command,
                              timeout=effective_timeout, input_name=f"/input{ext}")
    except subprocess.TimeoutExpired:
        return 4
    except OSError:
        return 3
    if result.returncode != 0:
        return 3 if result.stderr.startswith(b"bwrap:") else 6
    if not (outdir / f"input{target_ext}").is_file():
        return 6
    return 0


def _read_output(path: Path, *, limit: int | None = None) -> bytes:
    cap = max_derived_bytes() if limit is None else limit
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > cap:
                raise RuntimeError("CONVERT_FAILED")
            data = stream.read(cap + 1)
            if not data or len(data) > cap:
                raise RuntimeError("CONVERT_FAILED")
            return data
    except OSError as exc:
        raise RuntimeError("CONVERT_FAILED") from exc


def convert_legacy_office(
    data: bytes, ext: str, *, timeout: float | int = 90.0,
) -> tuple[bytes, str]:
    """Convert a preflighted legacy Office upload into a bounded OOXML copy.

    Supports ``.doc`` / ``.wps`` / ``.rtf`` / ``.xls``.  The original bytes are
    never modified; the derived package is returned together with its suffix
    (``.docx`` or ``.xlsx``) and is re-validated by the caller.  ZIP-based
    ``.wps`` files are already OOXML and are returned for normal sanitization.
    """
    suffix = str(ext or "").lower()
    if not suffix.startswith("."):
        suffix = f".{suffix}"
    if suffix not in LEGACY_ROUTES:
        raise ValueError("TYPE_MISMATCH")
    if len(data) > MAX_FSIZE_BYTES:
        raise ValueError("ACTIVE_CONTENT_REJECTED")
    if suffix == ".wps" and data.startswith(b"PK\x03\x04"):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                if "word/document.xml" not in archive.namelist():
                    raise ValueError("TYPE_MISMATCH") from None
        except (zipfile.BadZipFile, OSError):
            raise ValueError("TYPE_MISMATCH") from None
        return data, ".docx"
    if sys.platform != "linux" or not all(Path(tool).is_file() for tool in (BWRAP, PRLIMIT, LIBREOFFICE)):
        raise RuntimeError("CONVERTER_UNAVAILABLE")
    if float(timeout) <= 0:
        raise TimeoutError("TIMEOUT")
    try:
        _preflight_legacy(data, suffix)
    except InvalidCfbHeader:
        raise ValueError("TYPE_MISMATCH") from None
    target_ext = LEGACY_ROUTES[suffix][0]
    effective_timeout = min(float(TIMEOUT_SECONDS), float(timeout))
    with tempfile.TemporaryDirectory(prefix="gaw-lo-") as root:
        base = Path(root)
        input_path, outdir, profile = base / f"input{suffix}", base / "out", base / "profile"
        outdir.mkdir(mode=0o700)
        profile.mkdir(mode=0o700)
        with os.fdopen(os.open(input_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
            stream.write(data)
        command = [sys.executable]
        command += ["--lo-worker"] if getattr(sys, "frozen", False) else ["-m", "core.services.lo_worker"]
        command += [str(input_path), str(outdir), str(profile), suffix]
        env = {
            "PYTHONPATH": os.environ.get("PYTHONPATH", ""),
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "GAW_LO_TIMEOUT": str(effective_timeout),
            _DERIVED_ENV: str(max_derived_bytes()),
        }
        try:
            process = subprocess.run(
                command, cwd=base, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=effective_timeout, close_fds=True, check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("TIMEOUT") from exc
        except OSError as exc:
            raise RuntimeError("CONVERTER_UNAVAILABLE") from exc
        if process.returncode == 8:
            raise ValueError("ACTIVE_CONTENT_REJECTED")
        if process.returncode == 4:
            raise TimeoutError("TIMEOUT")
        if process.returncode == 3:
            raise RuntimeError("CONVERTER_UNAVAILABLE")
        if process.returncode != 0:
            raise RuntimeError("CONVERT_FAILED")
        return _read_output(outdir / f"input{target_ext}"), target_ext


def convert_doc_to_docx(data: bytes, *, timeout: float | int = TIMEOUT_SECONDS) -> bytes:
    """Backward-compatible ``.doc`` → ``.docx`` entry point."""
    return convert_legacy_office(data, ".doc", timeout=timeout)[0]


if __name__ == "__main__":
    raise SystemExit(_worker_main(sys.argv))


def render_docx_to_pdf(data: bytes, *, timeout: float | int = TIMEOUT_SECONDS) -> bytes:
    """Render a DOCX to PDF in the same restricted LibreOffice profile.

    The derived PDF is only used for readback (page geometry, repeated table
    headers and visual pagination); original bytes are never modified.
    """
    if not data.startswith(b"PK\x03\x04"):
        raise RuntimeError("CONVERT_FAILED")
    if len(data) > MAX_FSIZE_BYTES:
        raise RuntimeError("CONVERT_FAILED")
    if sys.platform != "linux" or not all(Path(tool).is_file() for tool in (BWRAP, PRLIMIT, LIBREOFFICE)):
        raise RuntimeError("CONVERTER_UNAVAILABLE")
    # Defense in depth: the caller may hand us a sanitized but still complex
    # package; run the shared ZIP/relationship preflight before LibreOffice.
    try:
        import io
        import zipfile
        from core.services.parser import SourceParser

        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            issue = SourceParser.validate_ooxml_archive(archive)
            if issue is not None:
                raise RuntimeError("CONVERT_FAILED")
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError("CONVERT_FAILED") from exc
    with tempfile.TemporaryDirectory(prefix="gaw-pdf-") as root:
        base = Path(root)
        source = base / "input.docx"
        outdir = base / "out"
        profile = base / "profile"
        outdir.mkdir(mode=0o700)
        profile.mkdir(mode=0o700)
        source.write_bytes(data)
        source.chmod(0o600)
        _write_profile_config(profile)
        command = [
            LIBREOFFICE, "--headless", "--norestore", "--nolockcheck", "--nodefault",
            "--nofirststartwizard", "-env:UserInstallation=file:///profile/user-profile",
            "--convert-to", "pdf:writer_pdf_Export", "--outdir", "/out", "/input.doc",
        ]
        if float(timeout) <= 0:
            raise TimeoutError("PDF 渲染超时")
        effective_timeout = min(float(TIMEOUT_SECONDS), float(timeout))
        try:
            result = _run_sandbox(source, outdir, profile, command, timeout=effective_timeout)
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("PDF 渲染超时") from exc
        except OSError as exc:
            raise RuntimeError("CONVERTER_UNAVAILABLE") from exc
        if result.returncode != 0:
            raise RuntimeError("PDF_CONVERT_FAILED")
        candidates = list(outdir.glob("*.pdf"))
        if len(candidates) != 1:
            raise RuntimeError("PDF_CONVERT_FAILED")
        return _read_output(candidates[0]) if candidates[0].stat().st_size <= max_derived_bytes() else b""
