"""Two-phase SKILL.md loader: startup index only, body on demand.

Security rules:
* no shell/code execution and no `exec`/`shell`/`command` frontmatter keys;
* references must stay under `<skill_dir>/references` with no symlink escape;
* the startup index contains name + description only, never body text.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from core.errors import PackLoadError, ScopeDeniedError, SkillSecurityViolationError
from core.packs import tree_fs

FORBIDDEN_FRONTMATTER_KEYS = {"exec", "shell", "command", "run", "script", "code"}


@dataclass(frozen=True)
class SkillIndexEntry:
    name: str
    description: str
    pack_id: str
    stage_num: int | None
    disable_model_invocation: bool
    path: Path

    def public(self) -> dict[str, str]:
        return {"name": self.name, "description": self.description}


@dataclass(frozen=True)
class SkillBody:
    name: str
    body: str
    references: list[str]


def _split_frontmatter(text: str, path: Path) -> tuple[dict[str, Any], str]:
    if not text.startswith("---"):
        raise PackLoadError(f"SKILL.md 缺少 YAML frontmatter: {path}")
    parts = text.split("---", 2)
    if len(parts) < 3:
        raise PackLoadError(f"SKILL.md frontmatter 未闭合: {path}")
    try:
        meta = yaml.safe_load(parts[1])
    except yaml.YAMLError as exc:
        raise PackLoadError(f"SKILL.md frontmatter YAML 解析失败: {path}: {exc}") from exc
    if not isinstance(meta, dict):
        raise PackLoadError(f"SKILL.md frontmatter 必须是映射: {path}")
    return meta, parts[2].lstrip("\n")


def _read_regular_file_at(directory: tree_fs.TreeDir, name: str, display: Path, *, allow_hardlinks: bool) -> str:
    try:
        data = directory.read_file(name, allow_hardlinks=allow_hardlinks)
    except (tree_fs.TreeHardlinkError, tree_fs.TreeFileTypeError) as exc:
        raise SkillSecurityViolationError(f"技能文件必须是常规文件且无硬链接: {display}") from exc
    except OSError as exc:
        raise SkillSecurityViolationError(f"技能文件不允许符号链接或不可读: {display}") from exc
    return data.decode("utf-8")


def _validate_references_at(
    skill_tree: tree_fs.TreeDir, references: list[Any], skill_root: Path, bundled_files: frozenset[Path]
) -> list[str]:
    if not references:
        return []
    try:
        ref_root = skill_tree.open_dir("references")
    except OSError as exc:
        raise SkillSecurityViolationError("references/ 目录不允许符号链接或不存在") from exc
    resolved: list[str] = []
    try:
        for raw in references:
            raw_text = str(raw)
            rel = PurePosixPath(raw_text)
            if (
                rel.is_absolute()
                or ".." in rel.parts
                or len(rel.parts) < 2
                or rel.parts[0] != "references"
                or "\\" in raw_text
                or "\x00" in raw_text
            ):
                raise SkillSecurityViolationError(f"非法引用路径: {raw}")
            ref_path = skill_root.joinpath(*rel.parts)
            try:
                with tree_fs.walk_dirs(ref_root, list(rel.parts[1:-1])) as current_dir:
                    _read_regular_file_at(
                        current_dir, rel.parts[-1], ref_path, allow_hardlinks=ref_path in bundled_files
                    )
            except OSError as exc:
                raise SkillSecurityViolationError(f"引用路径包含符号链接或不存在: {raw}") from exc
            resolved.append(str(rel))
    finally:
        ref_root.close()
    return resolved


class SkillLoader:
    def __init__(
        self,
        pack_root: Path,
        *,
        pack_id: str,
        mode: str,
        _pack_tree: tree_fs.TreeDir | None = None,
        _bundled_files: frozenset[Path] = frozenset(),
        _record_source: Callable[[Path, str], None] | None = None,
    ) -> None:
        self.pack_root = pack_root
        self.pack_id = pack_id
        self.mode = mode
        self.skills_dir = pack_root / "skills"
        self._index: dict[str, SkillIndexEntry] = {}
        self._by_stage: dict[int, SkillIndexEntry] = {}
        self._bodies: dict[str, SkillBody] = {}
        self._loaded_body_names: set[str] = set()
        self._scan(_pack_tree, _bundled_files, _record_source)

    def _scan(
        self,
        root_tree: tree_fs.TreeDir | None,
        bundled_files: frozenset[Path],
        record_source: Callable[[Path, str], None] | None,
    ) -> None:
        """Index skills via handle-relative reads; ``root_tree`` is borrowed when provided.

        Without ``root_tree`` this method opens and owns the pack root; child directory
        handles are always owned and closed locally with ``closing``.
        """
        owns_root = root_tree is None
        if root_tree is None:
            if self.pack_root.is_symlink():
                raise SkillSecurityViolationError(f"pack 根目录不允许符号链接: {self.pack_root}")
            try:
                root_tree = tree_fs.open_tree_root(self.pack_root)
            except (OSError, ScopeDeniedError) as exc:
                raise PackLoadError(f"无法打开 pack 根目录: {self.pack_root}") from exc
        try:
            try:
                skills_tree = root_tree.open_dir("skills")
            except FileNotFoundError:
                return
            except OSError as exc:
                raise SkillSecurityViolationError("skills/ 目录不允许符号链接或不可打开") from exc
            with closing(skills_tree):
                try:
                    skill_dirs = sorted((entry.name, entry.is_link) for entry in skills_tree.iter_entries())
                except OSError as exc:
                    raise SkillSecurityViolationError("skills/ 目录枚举被重解析点或权限拒绝") from exc
                for name, is_link in skill_dirs:
                    if is_link:
                        raise SkillSecurityViolationError(f"技能目录不允许符号链接: {name}")
                    try:
                        skill_tree = skills_tree.open_dir(name)
                    except (NotADirectoryError, FileNotFoundError):
                        continue
                    except OSError as exc:
                        raise SkillSecurityViolationError(f"技能目录不允许符号链接: {name}") from exc
                    with closing(skill_tree):
                        self._index_skill(skill_tree, name, bundled_files, record_source)
        finally:
            if owns_root:
                root_tree.close()

    def _index_skill(
        self,
        skill_tree: tree_fs.TreeDir,
        name: str,
        bundled_files: frozenset[Path],
        record_source: Callable[[Path, str], None] | None,
    ) -> None:
        skill_file = self.skills_dir / name / "SKILL.md"
        text = _read_regular_file_at(skill_tree, "SKILL.md", skill_file, allow_hardlinks=skill_file in bundled_files)
        meta, body = _split_frontmatter(text, skill_file)
        for key in FORBIDDEN_FRONTMATTER_KEYS:
            if key in meta:
                raise SkillSecurityViolationError(f"SKILL.md 试图声明可执行字段 `{key}`: {skill_file}")
        skill_name = str(meta.get("name", "")).strip()
        if not skill_name or skill_name != name:
            raise SkillSecurityViolationError(f"SKILL.md name 必须与父目录一致: {skill_file} name={skill_name!r}")
        description = str(meta.get("description", "")).strip()
        if not description or len(description) > 1024:
            raise PackLoadError(f"SKILL.md description 非法: {skill_file}")
        pack_id = str(meta.get("pack_id", "")).strip()
        if pack_id != self.pack_id:
            raise PackLoadError(f"SKILL.md pack_id 不匹配: {skill_file}")
        stage_raw = meta.get("stage_num")
        stage_num = int(stage_raw) if stage_raw is not None else None
        disable = bool(meta.get("disable_model_invocation", False))
        if self.mode == "workflow" and not disable:
            raise SkillSecurityViolationError(
                f"workflow 模式的 SKILL.md 必须 disable_model_invocation=true: {skill_file}"
            )
        references = meta.get("references") or []
        if not isinstance(references, list):
            raise PackLoadError(f"SKILL.md references 必须是列表: {skill_file}")
        resolved_refs = _validate_references_at(skill_tree, references, skill_file.parent, bundled_files)
        if record_source is not None:
            record_source(skill_file, text)
        entry = SkillIndexEntry(
            name=skill_name,
            description=description,
            pack_id=pack_id,
            stage_num=stage_num,
            disable_model_invocation=disable,
            path=skill_file,
        )
        self._index[skill_name] = entry
        if stage_num is not None:
            self._by_stage[stage_num] = entry
        self._bodies[skill_name] = SkillBody(name=skill_name, body=body, references=resolved_refs)

    def public_index(self) -> list[dict[str, str]]:
        return [entry.public() for entry in self._index.values()]

    def index_for_prompt(self) -> str:
        lines = ["<available_skills>"]
        for entry in self._index.values():
            lines.append(f'  <skill name="{entry.name}">{entry.description}</skill>')
        lines.append("</available_skills>")
        return "\n".join(lines)

    def names(self) -> list[str]:
        return sorted(self._index)

    def get_index(self, name: str) -> SkillIndexEntry:
        entry = self._index.get(name)
        if entry is None:
            raise PackLoadError(f"未注册的技能: {name}")
        return entry

    def load_body(self, name: str) -> SkillBody:
        entry = self.get_index(name)
        if entry.disable_model_invocation and self.mode == "workflow":
            raise SkillSecurityViolationError("workflow 技能只能由阶段状态机确定性加载")
        self._loaded_body_names.add(name)
        return self._bodies[name]

    def stage_skill(self, stage_num: int) -> SkillBody:
        entry = self._by_stage.get(stage_num)
        if entry is None:
            raise PackLoadError(f"阶段 {stage_num} 未绑定 SKILL.md")
        self._loaded_body_names.add(entry.name)
        return self._bodies[entry.name]

    def loaded_names(self) -> list[str]:
        return sorted(self._loaded_body_names)
