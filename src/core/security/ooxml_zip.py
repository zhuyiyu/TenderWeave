"""Bounded integrity checks for stored and deflated OOXML ZIP members."""

from __future__ import annotations

import zipfile
import zlib
from collections.abc import Iterator
from copy import copy

_BLOCK_SIZE = 64 * 1024


class ZipBudgetExceeded(ValueError):
    """Expanded bytes exceeded the total size or compression-ratio budget."""

    def __init__(self, *, size_limit: bool) -> None:
        self.size_limit = size_limit


def _expanded_blocks(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> Iterator[bytes]:
    if info.flag_bits & 1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise zipfile.BadZipFile("Unsupported OOXML ZIP member")

    # ZipExtFile truncates decompressed output to ZipInfo.file_size. Read the
    # compressed byte span as stored data, preserving ZipFile's local-header
    # and overlap checks, then validate the true output length and CRC ourselves.
    raw = copy(info)
    raw.compress_type = zipfile.ZIP_STORED
    raw.file_size = info.compress_size
    raw.CRC = None
    with archive.open(raw) as stream:
        if info.compress_type == zipfile.ZIP_STORED:
            yield from iter(lambda: stream.read(_BLOCK_SIZE), b"")
            return
        decoder = zlib.decompressobj(-zlib.MAX_WBITS)
        for chunk in iter(lambda: stream.read(_BLOCK_SIZE), b""):
            while chunk:
                if decoder.eof:
                    raise zipfile.BadZipFile("Trailing data after ZIP member")
                yield decoder.decompress(chunk, _BLOCK_SIZE)
                if decoder.unused_data:
                    raise zipfile.BadZipFile("Trailing data after ZIP member")
                chunk = decoder.unconsumed_tail
        while not decoder.eof:
            block = decoder.decompress(b"", _BLOCK_SIZE)
            if not block and not decoder.eof:
                raise zipfile.BadZipFile("Incomplete ZIP member")
            yield block


def verify_members(
    archive: zipfile.ZipFile, infos: list[zipfile.ZipInfo], *, max_bytes: int, max_ratio: int,
) -> None:
    compressed = sum(info.compress_size for info in infos)
    ratio_budget = max(1, compressed) * max_ratio
    expanded = 0
    for info in infos:
        size = 0
        crc = 0
        for block in _expanded_blocks(archive, info):
            size += len(block)
            expanded += len(block)
            if expanded > max_bytes or expanded > ratio_budget:
                raise ZipBudgetExceeded(size_limit=expanded > max_bytes)
            crc = zlib.crc32(block, crc)
        if size != info.file_size or crc != info.CRC:
            raise zipfile.BadZipFile("ZIP member size or checksum mismatch")


def verify_members_streaming(
    archive: zipfile.ZipFile,
    infos: list[zipfile.ZipInfo],
    *,
    max_xml_bytes: int = 128 * 1024 * 1024,
    max_xml_ratio: int = 100,
    max_media_bytes: int = 1024 * 1024 * 1024,
    max_media_ratio: int = 20,
    max_members: int = 4000,
    max_xml_member_bytes: int = 64 * 1024 * 1024,
    max_media_member_bytes: int = 25 * 1024 * 1024,
) -> dict[str, int]:
    """Two-budget streaming OOXML verification with constant peak memory."""
    if len(infos) > max_members:
        raise ZipBudgetExceeded(size_limit=True)
    xml_total = 0
    media_total = 0
    seen: set[str] = set()
    folded: set[str] = set()
    for info in infos:
        name = info.filename
        if name.endswith("/") and info.is_dir():
            continue
        folded_name = name.casefold()
        if name in seen or folded_name in folded:
            raise zipfile.BadZipFile("Duplicate or colliding ZIP member name")
        seen.add(name)
        folded.add(folded_name)
        is_media = name.startswith("word/media/")
        if is_media:
            if info.file_size > max_media_member_bytes:
                raise ZipBudgetExceeded(size_limit=True)
            member_limit = max_media_bytes
            ratio_limit = max_media_ratio
        else:
            if info.file_size > max_xml_member_bytes:
                raise ZipBudgetExceeded(size_limit=True)
            member_limit = max_xml_bytes
            ratio_limit = max_xml_ratio
        size = 0
        crc = 0
        for block in _expanded_blocks(archive, info):
            size += len(block)
            crc = zlib.crc32(block, crc)
            if size > (max_media_member_bytes if is_media else max_xml_member_bytes):
                raise ZipBudgetExceeded(size_limit=True)
            if size > max(1, info.compress_size) * ratio_limit:
                raise ZipBudgetExceeded(size_limit=False)
        if size != info.file_size or crc != info.CRC:
            raise zipfile.BadZipFile("ZIP member size or checksum mismatch")
        if is_media:
            media_total += size
            if media_total > member_limit:
                raise ZipBudgetExceeded(size_limit=True)
        else:
            xml_total += size
            if xml_total > member_limit:
                raise ZipBudgetExceeded(size_limit=True)
    return {"xml_bytes": xml_total, "media_bytes": media_total, "members": len(seen)}
