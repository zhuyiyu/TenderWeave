"""Bounded preflight for the directory and Word FIB of a legacy .doc file."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from struct import unpack_from

MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")
_FREE = 0xFFFFFFFF
_END = 0xFFFFFFFE
_FAT = 0xFFFFFFFD
_DIFAT = 0xFFFFFFFC
_MAX_DIRECTORY_BYTES = 512 * 1024
_ACTIVE_NAMES = {"vba", "macros", "project", "projectwm", "_vba_project", "objectpool",
                 "ole10native", "package", "activex"}


class InvalidCfbHeader(ValueError):
    """The bytes do not identify a supported compound file."""


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("ACTIVE_CONTENT_REJECTED")


def _chain(start: int, links: Sequence[int], size: int, limit: int) -> Iterator[int]:
    seen: set[int] = set()
    current = start
    while current != _END:
        _require(0 <= current < size and current not in seen and len(seen) < limit)
        seen.add(current)
        yield current
        current = links[current]


def validate_word_cfb(data: bytes) -> None:
    if len(data) < 512 or not data.startswith(MAGIC):
        raise InvalidCfbHeader
    major, order, shift, mini_shift = unpack_from("<HHHH", data, 26)
    if (major, shift) not in {(3, 9), (4, 12)} or order != 0xFFFE or mini_shift != 6:
        raise InvalidCfbHeader
    sector_size = 1 << shift
    words_per_sector = sector_size // 4
    _require(len(data) >= 3 * sector_size and len(data) % sector_size == 0)
    sector_count = len(data) // sector_size - 1
    max_directory_sectors = _MAX_DIRECTORY_BYTES // sector_size

    def sector(index: int) -> memoryview:
        _require(0 <= index < sector_count)
        offset = (index + 1) * sector_size
        return memoryview(data)[offset:offset + sector_size]

    directory_count, fat_count, directory_start, _, mini_cutoff, mini_start, mini_count, difat, difat_count = (
        unpack_from("<9I", data, 40)
    )
    _require(mini_cutoff == 4096 and 0 < fat_count <= (sector_count + words_per_sector - 1) // words_per_sector)
    _require((major == 3 and directory_count == 0) or 0 < directory_count <= max_directory_sectors)
    _require(mini_count <= sector_count and difat_count <= sector_count)
    fat_sectors = [number for number in unpack_from("<109I", data, 76) if number != _FREE]
    difat_sectors: set[int] = set()
    for _ in range(difat_count):
        _require(difat not in difat_sectors and len(fat_sectors) <= fat_count)
        difat_sectors.add(difat)
        words = unpack_from(f"<{words_per_sector}I", sector(difat))
        fat_sectors.extend(number for number in words[:-1] if number != _FREE)
        difat = words[-1]
    _require(difat in {_FREE, _END} and len(fat_sectors) == len(set(fat_sectors)) == fat_count)
    fat = [entry for index in fat_sectors for entry in unpack_from(f"<{words_per_sector}I", sector(index))]
    _require(len(fat) >= sector_count and all(fat[index] == _FAT for index in fat_sectors))
    _require(all(fat[index] == _DIFAT for index in difat_sectors))

    directories = list(_chain(directory_start, fat, sector_count, max_directory_sectors))
    _require(bool(directories) and (major == 3 or len(directories) == directory_count))
    streams: dict[str, tuple[int, int]] = {}
    root: tuple[int, int] | None = None
    for index in directories:
        view = sector(index)
        for offset in range(0, sector_size, 128):
            size, kind = unpack_from("<HB", view, offset + 64)
            if kind == 0:
                continue
            _require(kind in {2, 5} and 4 <= size <= 64 and size % 2 == 0)
            name_field = bytes(view[offset:offset + size])
            _require(name_field.endswith(b"\0\0"))
            try:
                name = name_field[:-2].decode("utf-16-le").casefold()
            except UnicodeError:
                raise ValueError("ACTIVE_CONTENT_REJECTED") from None
            # V1.1: active streams are allowed through structural preflight;
            # the sandbox disables macros/active content and the derived DOCX
            # is sanitized before indexing.  Names still cannot duplicate or
            # contain NULs (which could confuse stream lookup).
            _require("\0" not in name and name not in streams)
            start, length = unpack_from("<IQ", view, offset + 116)
            if major == 3:
                length &= 0xFFFFFFFF
            _require(length <= len(data))
            if kind == 5:
                _require(index == directories[0] and offset == 0 and name == "root entry")
                root = start, length
            else:
                streams[name] = (start, length)
    if root is None:
        raise ValueError("ACTIVE_CONTENT_REJECTED")

    used_sectors = set(directories) | set(fat_sectors) | difat_sectors
    used_mini_sectors: set[int] = set()

    def checked_chain(start: int, links: Sequence[int], available: int, count: int, used: set[int]) -> list[int]:
        _require(count <= available)
        if not count:
            return []
        indices = list(_chain(start, links, available, count))
        _require(len(indices) == count and used.isdisjoint(indices))
        used.update(indices)
        return indices

    root_start, root_size = root
    root_count = (root_size + sector_size - 1) // sector_size
    root_sectors = checked_chain(root_start, fat, sector_count, root_count, used_sectors)
    mini_sectors = checked_chain(mini_start, fat, sector_count, mini_count, used_sectors)
    mini_fat = [link for index in mini_sectors for link in unpack_from(f"<{words_per_sector}I", sector(index))]

    def stream_head(start: int, length: int) -> memoryview:
        if length >= mini_cutoff:
            count = (length + sector_size - 1) // sector_size
            indices = checked_chain(start, fat, sector_count, count, used_sectors)
            return sector(indices[0])
        count = (length + 63) // 64
        available = min(len(mini_fat), root_size // 64)
        indices = checked_chain(start, mini_fat, available, count, used_mini_sectors)
        root_index, within = divmod(indices[0] * 64, sector_size)
        return sector(root_sectors[root_index])[within:within + 64]

    heads = {name: stream_head(start, length) for name, (start, length) in streams.items() if length}
    fib = heads.get("worddocument")
    if fib is None or streams["worddocument"][1] < 32:
        raise ValueError("ACTIVE_CONTENT_REJECTED")
    _require(unpack_from("<H", fib)[0] == 0xA5EC)
    flags = unpack_from("<H", fib, 10)[0]
    _require(flags & 0x8100 == 0)  # Encrypted or obfuscated documents require manual conversion.
    _require(("1table" if flags & 0x0200 else "0table") in heads)
