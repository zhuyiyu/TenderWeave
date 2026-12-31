"""Versioned V1.4 style prompt asset loader (Wave 3 REQ-05).

The style pack is a directory of fully desensitized markdown modules plus a
``manifest.json`` that pins every file digest.  Loading is cached with an LRU
cache and any missing/inconsistent asset raises :class:`PackAssetError` — the
caller must never fall back to an empty prompt.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

PACK_DIR = Path(__file__).resolve().parent / "style_v14"
MANIFEST_NAME = "manifest.json"
SCHEMA_VERSION = "gaw_style_pack_v1"

CHAPTER_VARIANTS: dict[str, str] = {
    "standard_prose": "chapter_draft_standard_prose.md",
    "clause_by_clause": "chapter_draft_clause_by_clause.md",
}
REVIEW_RULES_FILE = "review_semantic_rules.md"
SLOT_FILES: dict[str, tuple[str, ...]] = {
    "outline_gen": ("outline_gen.md",),
    "chapter_draft": ("chapter_draft_standard_prose.md", "chapter_draft_clause_by_clause.md"),
    "deviation_draft": ("deviation_draft.md",),
    "commercial_draft": ("commercial_draft.md",),
    "inline_rewrite": ("inline_rewrite.md",),
}
REQUIRED_FILES: tuple[str, ...] = tuple(
    sorted({name for names in SLOT_FILES.values() for name in names} | {REVIEW_RULES_FILE})
)
WRITING_MODES: tuple[str, ...] = ("standard_prose", "clause_by_clause", "commercial_draft")


class PackAssetError(RuntimeError):
    """Raised when the versioned style pack is missing or inconsistent."""


@dataclass(frozen=True)
class StylePackAsset:
    style_version: str
    combined_sha12: str
    slots: dict[str, str]
    slot_sha12: dict[str, str]
    sub_slots: dict[str, str]
    review_semantic_rules: str
    review_rules_sha8: str
    manifest: dict[str, object] = field(default_factory=dict, repr=False)

    def slot_text(self, slot: str) -> str:
        try:
            return self.slots[slot]
        except KeyError:
            raise PackAssetError(f"unknown style slot: {slot}") from None

    def writing_mode_text(self, mode: str) -> str:
        """Return the sub-block for one ``writing_mode`` (token-saving injection)."""
        if mode in {"standard_prose", "clause_by_clause"}:
            key = f"chapter_draft:{mode}"
        elif mode == "commercial_draft":
            key = "commercial_draft"
        else:
            raise PackAssetError(f"unknown writing mode: {mode}")
        try:
            return self.sub_slots[key]
        except KeyError:
            raise PackAssetError(f"style pack has no sub-block for mode: {mode}") from None

    def slot_sha12_for(self, slot: str) -> str:
        try:
            return self.slot_sha12[slot]
        except KeyError:
            raise PackAssetError(f"unknown style slot: {slot}") from None


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read_asset(base: Path, name: str) -> str:
    path = base / name
    if not path.is_file():
        raise PackAssetError(f"style pack asset missing: {name}")
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PackAssetError(f"style pack asset unreadable: {name}") from exc


def _parse_manifest(base: Path) -> dict[str, object]:
    manifest_path = base / MANIFEST_NAME
    if not manifest_path.is_file():
        raise PackAssetError(f"style pack manifest missing: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PackAssetError("style pack manifest is invalid") from exc
    if not isinstance(manifest, dict):
        raise PackAssetError("style pack manifest must be a JSON object")
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise PackAssetError("style pack schema mismatch")
    if manifest.get("desensitized") is not True:
        raise PackAssetError("style pack is not marked desensitized")
    style_version = str(manifest.get("style_version") or "").strip()
    if not style_version:
        raise PackAssetError("style pack style_version missing")
    files = manifest.get("files")
    if not isinstance(files, dict) or set(files) != set(REQUIRED_FILES):
        raise PackAssetError("style pack file manifest does not match the required modules")
    if not all(isinstance(value, str) and len(value) == 64 for value in files.values()):
        raise PackAssetError("style pack file digests must be 64-hex sha256 values")
    review_rules_sha8 = str(manifest.get("review_rules_sha8") or "")
    if len(review_rules_sha8) != 8:
        raise PackAssetError("style pack review_rules_sha8 missing")
    combined = str(manifest.get("combined_sha12") or "")
    if len(combined) != 12:
        raise PackAssetError("style pack combined_sha12 missing")
    return manifest


def combined_sha12(files: dict[str, str]) -> str:
    """Deterministic combined digest over sorted ``name:sha256`` pairs."""
    rows = "\n".join(f"{name}:{files[name]}" for name in sorted(files))
    return _sha256_text(rows)[:12]


@lru_cache(maxsize=8)
def load_style_pack(pack_dir: str | None = None) -> StylePackAsset:
    """Load and validate the versioned style pack (LRU cached, fail-closed)."""
    base = Path(pack_dir).expanduser().resolve() if pack_dir else PACK_DIR
    manifest = _parse_manifest(base)
    raw_files = manifest["files"]
    if not isinstance(raw_files, dict):  # defensive: _parse_manifest validated it
        raise PackAssetError("style pack file manifest is invalid")
    files = {str(name): str(digest) for name, digest in raw_files.items()}
    texts: dict[str, str] = {}
    for name, expected in files.items():
        text = _read_asset(base, name)
        actual = _sha256_text(text)
        if actual != expected:
            raise PackAssetError(f"style pack asset digest mismatch: {name}")
        texts[name] = text
    if combined_sha12(files) != manifest["combined_sha12"]:
        raise PackAssetError("style pack combined digest mismatch")
    review_rules = texts[REVIEW_RULES_FILE]
    review_rules_sha8 = _sha256_text(review_rules)[:8]
    if review_rules_sha8 != manifest["review_rules_sha8"]:
        raise PackAssetError("style pack review rules digest mismatch")

    slots: dict[str, str] = {}
    slot_sha12: dict[str, str] = {}
    for slot, names in SLOT_FILES.items():
        if slot == "chapter_draft":
            composed = "\n\n".join(
                f'<STYLE_BLOCK name="chapter_draft:{variant}">\n{texts[name]}\n</STYLE_BLOCK>'
                for variant, name in CHAPTER_VARIANTS.items()
            )
        else:
            composed = "\n\n".join(texts[name] for name in names)
        slots[slot] = composed
        slot_sha12[slot] = _sha256_text(composed)[:12]
    sub_slots = {
        f"chapter_draft:{variant}": texts[name] for variant, name in CHAPTER_VARIANTS.items()
    }
    sub_slots["commercial_draft"] = texts["commercial_draft.md"]
    return StylePackAsset(
        style_version=str(manifest["style_version"]),
        combined_sha12=str(manifest["combined_sha12"]),
        slots=slots,
        slot_sha12=slot_sha12,
        sub_slots=sub_slots,
        review_semantic_rules=review_rules,
        review_rules_sha8=review_rules_sha8,
        manifest=manifest,
    )


def clear_style_pack_cache() -> None:
    """Drop the LRU cache (tests and hot-reload paths only)."""
    load_style_pack.cache_clear()


def writing_mode_text(mode: str) -> str:
    """Token-saving sub-block for one writing mode (``standard_prose``/...)."""
    return load_style_pack().writing_mode_text(mode)


def review_slice_prompt_version() -> str:
    """L2 cache ``prompt_version`` bound to the review rules digest."""
    return f"review-slice-v2+{load_style_pack().review_rules_sha8}"


__all__ = [
    "CHAPTER_VARIANTS", "MANIFEST_NAME", "PACK_DIR", "PackAssetError", "REQUIRED_FILES",
    "REVIEW_RULES_FILE", "SCHEMA_VERSION", "SLOT_FILES", "WRITING_MODES", "StylePackAsset",
    "clear_style_pack_cache", "combined_sha12", "load_style_pack",
    "review_slice_prompt_version", "writing_mode_text",
]
