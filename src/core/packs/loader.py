"""Domain Pack discovery, manifest validation and lazy runtime loading."""

from __future__ import annotations

import hashlib
import importlib
import os
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any, Literal

import yaml

from core.contracts.materials import ChecklistRequirement, MaterialReviewRules
from core.errors import PackLoadError, ScopeDeniedError
from core.packs import tree_fs
from core.packs.manifest import (
    TRUSTED_RUNTIME_MODULES,
    TRUSTED_VALIDATOR_MODULES,
    TRUSTED_OUTPUT_SCHEMAS,
    PackManifest,
    SafePackCatalogItem,
    StageSpec,
)
from core.packs.skill_loader import SkillLoader


def project_bidding_checklist_requirements(items: Iterable[Any]) -> list[ChecklistRequirement]:
    # The legacy checklist builder accepts both the Pack DTO and its JSON form.
    schema = importlib.import_module("packs.bidding.schemas").RequirementItem
    return [
        ChecklistRequirement.model_validate(item if isinstance(item, schema) else schema.model_validate(item))
        for item in items
    ]


def default_packs_dir() -> Path:
    override = os.environ.get("GAW_PACKS_DIR")
    if override:
        return Path(override).expanduser().resolve()
    # Editable/source checkout: src/core/packs/loader.py -> project root.
    repo_candidate = Path(__file__).resolve().parents[3] / "packs"
    if repo_candidate.is_dir():
        return repo_candidate
    # Installed wheel: force-include places packs next to the package root.
    installed_candidate = Path(__file__).resolve().parents[2] / "packs"
    if installed_candidate.is_dir():
        return installed_candidate
    return Path.cwd() / "packs"


def _bundled_wheel_files(packs_dir: Path) -> frozenset[Path]:
    """Return paths belonging to the wheel that installed this loader (D026)."""
    if "GAW_PACKS_DIR" in os.environ:
        return frozenset()
    loader_path = Path(__file__).resolve()
    install_dir = loader_path.parents[2]
    if install_dir.name not in {"site-packages", "dist-packages"}:
        return frozenset()
    if packs_dir.absolute() != install_dir / "packs":
        return frozenset()
    for dist in metadata.Distribution.discover(name="general-agent-workflow", path=[str(install_dir)]):
        if not dist.read_text("WHEEL"):
            continue
        files = {Path(entry) for entry in dist.files or ()}
        if loader_path.relative_to(install_dir) in files:
            return frozenset(install_dir / entry for entry in files if entry.is_relative_to("packs"))
    return frozenset()


def _validate_pack_id(pack_id: str) -> None:
    if (
        not isinstance(pack_id, str)
        or not pack_id
        or any(c in pack_id for c in ("/", "\\", "\x00"))
        or pack_id in {".", ".."}
    ):
        raise PackLoadError(f"非法 pack_id: {pack_id}")


@contextmanager
def _open_pack_directory(packs_dir: Path, pack_id: str) -> Iterator[tree_fs.TreeDir]:
    """Open the configured packs root and one pack directory via handle-relative no-follow.

    The yielded ``TreeDir`` is borrowed for the context lifetime; this context owns both
    the root and pack handles and closes them in ``ExitStack``.
    """
    _validate_pack_id(pack_id)
    stack = ExitStack()
    try:
        root_dir = stack.enter_context(closing(tree_fs.open_tree_root(packs_dir)))
        pack_dir = stack.enter_context(closing(root_dir.open_dir(pack_id)))
    except Exception as exc:
        stack.close()
        if isinstance(exc, FileNotFoundError):
            raise PackLoadError(f"未注册的 pack: {pack_id}") from exc
        raise PackLoadError(f"pack.yaml 读取被符号链接或权限拒绝: {pack_id}") from exc
    try:
        yield pack_dir
    finally:
        stack.close()


def _read_manifest_bytes(pack_tree: tree_fs.TreeDir, pack_id: str, *, allow_hardlinks: bool) -> bytes:
    try:
        return pack_tree.read_file("pack.yaml", allow_hardlinks=allow_hardlinks)
    except (tree_fs.TreeHardlinkError, tree_fs.TreeFileTypeError) as exc:
        raise PackLoadError(f"pack.yaml 必须是常规文件且无硬链接: {pack_id}") from exc
    except FileNotFoundError as exc:
        raise PackLoadError(f"未注册的 pack: {pack_id}") from exc
    except OSError as exc:
        raise PackLoadError(f"pack.yaml 读取被符号链接或权限拒绝: {pack_id}") from exc


def _read_prompt_bytes(pack_tree: tree_fs.TreeDir, relative: str) -> bytes:
    try:
        parts = tree_fs.relative_file_parts(relative)
        return tree_fs.read_relative_bytes(pack_tree, parts, allow_hardlinks=True)
    except OSError as exc:
        raise PackLoadError(f"Pack prompt 不存在或越界: {relative}") from exc


def _compute_pack_digest(
    pack_tree: tree_fs.TreeDir,
    pack_root: Path,
    manifest_bytes: bytes,
    manifest: PackManifest,
    skill_sources: dict[Path, str],
) -> str:
    hasher = hashlib.sha256()
    hasher.update(b"pack.yaml\n")
    hasher.update(manifest_bytes)
    for stage in manifest.stages:
        hasher.update(f"\nprompt:{stage.prompt_file}\n".encode())
        hasher.update(_read_prompt_bytes(pack_tree, stage.prompt_file))
    for skill_file, text in sorted(skill_sources.items()):
        rel = skill_file.relative_to(pack_root).as_posix()
        hasher.update(f"\nskill:{rel}\n".encode())
        hasher.update(text.encode("utf-8"))
    return hasher.hexdigest()


@dataclass
class LoadedPack:
    manifest: PackManifest
    root: Path
    skills: SkillLoader
    content_digest: str = ""

    @property
    def pack_id(self) -> str:
        return self.manifest.pack_id

    @property
    def version(self) -> str:
        return self.manifest.version

    def catalog_projection(self) -> SafePackCatalogItem:
        digest = self.content_digest if len(self.content_digest) == 64 else None
        return self.manifest.to_safe_catalog_item(content_digest=digest)

    def prompt_text(self, relative: str) -> str:
        try:
            with closing(tree_fs.open_tree_root(self.root)) as root_tree:
                raw = _read_prompt_bytes(root_tree, relative)
        except (OSError, ScopeDeniedError) as exc:
            raise PackLoadError(f"Pack prompt 不存在或越界: {relative}") from exc
        return raw.decode("utf-8")

    def _module(self, module_name: str) -> Any:
        try:
            return importlib.import_module(module_name)
        except ImportError as exc:
            raise PackLoadError(f"无法加载受信任模块 {module_name}: {exc}") from exc

    def _runtime_target(self) -> str:
        target = self.manifest.runtime_id
        if target is None and self.pack_id in {"bidding", "general"} and self.version == "1.0.0":
            target = self.pack_id  # explicit v1 built-in compatibility only
        if target is None or target not in TRUSTED_RUNTIME_MODULES:
            raise PackLoadError(f"未注册的受信任运行时 ID: {target or '(missing)'}")
        return target

    def _validator_target(self) -> str:
        target = self.manifest.validator_profile_id
        if target is None and self.pack_id in {"bidding", "general"} and self.version == "1.0.0":
            target = self.pack_id
        if target is None or target not in TRUSTED_VALIDATOR_MODULES:
            raise PackLoadError(f"未注册的受信任校验规则集 ID: {target or '(missing)'}")
        return target

    def runtime(self) -> Any:
        return self._module(TRUSTED_RUNTIME_MODULES[self._runtime_target()])

    def validators_module(self) -> Any:
        return self._module(TRUSTED_VALIDATOR_MODULES[self._validator_target()])

    def placeholder_release_rule(self):
        if self._validator_target() != "bidding":
            return None
        return self.validators_module().placeholder_release_findings

    def material_review_rules(self) -> MaterialReviewRules:
        if self._validator_target() != "bidding":
            raise PackLoadError("Pack 未注册材料与审查规则")
        module = self._module("packs.bidding.d18_validators")
        return MaterialReviewRules(
            confirm_owner=module.det_019_vendor_owner_findings,
            reconcile_vendor=module.det_023_vendor_reconciliation_findings,
            review_technical=module.det_024_external_and_whole_bid_qa_findings,
        )

    def checklist_requirements(self, items) -> list[ChecklistRequirement]:
        if self._validator_target() != "bidding":
            raise PackLoadError("Pack 未注册材料清单输入")
        return project_bidding_checklist_requirements(items)

    def resolve_symbol(self, ref: str) -> Any:
        target = TRUSTED_OUTPUT_SCHEMAS.get(ref)
        if target is None:
            raise PackLoadError(f"output_schema_ref 不在受信任白名单: {ref}")
        module_name, symbol = target
        module = self._module(module_name)
        try:
            return getattr(module, symbol)
        except AttributeError as exc:
            raise PackLoadError(f"受信任模块 {module_name} 缺少符号 {symbol}") from exc

    def stage_schema(self, stage: StageSpec) -> Any:
        return self.resolve_symbol(stage.output_schema_ref)


class PackRegistry:
    def __init__(self, packs_dir: Path | None = None) -> None:
        selected_dir = packs_dir if packs_dir is not None else default_packs_dir()
        self._bundled_files = _bundled_wheel_files(selected_dir)
        # Root path discovery/selection (including resolve() for non-bundled roots) is
        # trusted configuration: handle-based no-follow enforcement begins at
        # open_tree_root on the final selected root component (ancestors are trusted) and
        # covers every untrusted child component. Keep the installed root unresolved so
        # the wheel packs/ itself is checked.
        self.packs_dir = selected_dir.absolute() if self._bundled_files else selected_dir.resolve()
        self._loaded: dict[str, LoadedPack] = {}

    def _iter_manifests(self) -> list[Path]:
        """Discover candidate pack ids by pathname listing only; not a trust boundary.

        ``Path.is_dir`` and ``Path.glob("*/pack.yaml")`` only supply candidate pack names
        for ordering. Every security-relevant manifest/prompt/skill read, validation and
        digest computation reopens through handle-relative no-follow
        ``_open_pack_directory`` / ``tree_fs.TreeDir``.
        """
        if not self.packs_dir.is_dir():
            raise PackLoadError(f"Pack 目录不存在: {self.packs_dir}")
        return sorted(self.packs_dir.glob("*/pack.yaml"))

    def load(self, pack_id: str) -> LoadedPack:
        _validate_pack_id(pack_id)
        if pack_id in self._loaded:
            return self._loaded[pack_id]
        pack_dir = self.packs_dir / pack_id
        if pack_dir.is_symlink():
            # Fail-fast hint only; the authoritative no-follow check is in the handle open below.
            raise PackLoadError(f"pack 目录不允许符号链接: {pack_id}")
        path = pack_dir / "pack.yaml"
        skill_sources: dict[Path, str] = {}
        with _open_pack_directory(self.packs_dir, pack_id) as pack_tree:
            manifest_bytes = _read_manifest_bytes(pack_tree, pack_id, allow_hardlinks=path in self._bundled_files)
            try:
                raw = yaml.safe_load(manifest_bytes.decode("utf-8"))
            except (UnicodeDecodeError, yaml.YAMLError) as exc:
                raise PackLoadError(f"pack.yaml 解析失败: {path}") from exc
            try:
                manifest = PackManifest.model_validate(raw)
            except Exception as exc:
                raise PackLoadError(f"pack.yaml 校验失败: {path}: {exc}") from exc
            if manifest.pack_id != pack_id:
                raise PackLoadError(f"pack.yaml pack_id 与目录名不一致: {path}")
            skills = SkillLoader(
                pack_dir,
                pack_id=pack_id,
                mode=manifest.mode,
                _pack_tree=pack_tree,
                _bundled_files=self._bundled_files,
                _record_source=skill_sources.__setitem__,
            )
            digest = _compute_pack_digest(pack_tree, pack_dir, manifest_bytes, manifest, skill_sources)
        if manifest.mode == "workflow":
            for stage in manifest.stages:
                if stage.skill_name not in skills.names():
                    raise PackLoadError(f"阶段 {stage.stage_num} 绑定的技能不存在: {stage.skill_name}")
                entry = skills.get_index(stage.skill_name)
                if entry.stage_num != stage.stage_num:
                    raise PackLoadError(f"技能 {stage.skill_name} 的 stage_num 与 manifest 不一致")
        loaded = LoadedPack(manifest=manifest, root=pack_dir, skills=skills, content_digest=digest)
        for stage in manifest.stages:
            loaded.stage_schema(stage)
        self._loaded[pack_id] = loaded
        return loaded

    def list_packs(self) -> list[LoadedPack]:
        packs = []
        for path in self._iter_manifests():
            packs.append(self.load(path.parent.name))
        return packs

    def ids(self) -> list[str]:
        return [path.parent.name for path in self._iter_manifests()]

    def get_for_mode(self, mode: Literal["free", "workflow"]) -> LoadedPack:
        preferred = "general" if mode == "free" else "bidding"
        packs = self.list_packs()
        for pack in packs:
            if pack.manifest.mode == mode and pack.pack_id == preferred:
                return pack
        for pack in packs:
            if pack.manifest.mode == mode:
                return pack
        raise PackLoadError(f"没有注册 mode={mode} 的 Domain Pack")
