"""Versioned Jinja2 sandboxed prompt registry with YAML frontmatter validation and composite SHA-256 partial hashing (Invariant I9)."""

from __future__ import annotations

import contextvars
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, NamedTuple

import yaml
from jinja2 import (
    Environment,
    FileSystemLoader,
    StrictUndefined,
    Template,
    TemplateError,
    UndefinedError,
)
from jinja2 import (
    meta as jinja_meta,
)
from jinja2.exceptions import SecurityError
from jinja2.sandbox import SandboxedEnvironment

_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n(.*)\Z", re.DOTALL)
_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\}\}")
_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+)?$")

_ACTIVE_INCLUDED_PARTIALS: contextvars.ContextVar[set[str] | None] = contextvars.ContextVar(
    "_ACTIVE_INCLUDED_PARTIALS",
    default=None,
)


class PromptRegistryError(ValueError):
    """Raised when prompt files are missing, malformed, or fail variable rendering."""


class RenderedPrompt(NamedTuple):
    """Immutable rendered prompt tuple `(rendered_text, prompt_id, version, sha256)`."""

    rendered_text: str
    prompt_id: str
    version: str
    sha256: str

    @property
    def version_tag(self) -> str:
        return f"{self.prompt_id}@{self.version}"


@dataclass(frozen=True, slots=True)
class PromptTemplate:
    """Validated prompt definition loaded from a versioned markdown file."""

    id: str
    version: str
    task: str
    body: str
    sha256: str
    source_path: Path
    placeholders: frozenset[str]
    normalized_source: str = ""
    referenced_partials: frozenset[str] = frozenset()

    @property
    def version_tag(self) -> str:
        return f"{self.id}@{self.version}"


def _stringify_variable(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, Enum):
        return str(value.value)
    if isinstance(value, str):
        return value
    if isinstance(value, int | float):
        return str(value)
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


class _TrackingFileSystemLoader(FileSystemLoader):
    """FileSystemLoader tracking every included partial accessed during a render call."""

    @staticmethod
    def _record_access(template: str) -> None:
        active = _ACTIVE_INCLUDED_PARTIALS.get()
        if active is not None:
            active.add(template)

    def get_source(
        self,
        environment: Environment,
        template: str,
    ) -> tuple[str, str, Callable[[], bool]]:
        source, filename, orig_uptodate = super().get_source(environment, template)
        self._record_access(template)

        def _tracked_uptodate() -> bool:
            self._record_access(template)
            return orig_uptodate() if orig_uptodate is not None else True

        return source, filename, _tracked_uptodate


def _compute_composite_sha256(
    normalized_root: str,
    partial_paths: set[str] | frozenset[str],
    prompts_dir: Path,
) -> str:
    if not partial_paths:
        return hashlib.sha256(normalized_root.encode("utf-8")).hexdigest()

    resolved_root = prompts_dir.resolve()
    hasher = hashlib.sha256(normalized_root.encode("utf-8"))
    for rel_name in sorted(partial_paths):
        candidate = (prompts_dir / rel_name).resolve()
        try:
            candidate.relative_to(resolved_root)
        except ValueError as exc:
            raise PromptRegistryError(
                f"Included partial escapes prompts directory: '{rel_name}'"
            ) from exc
        if not candidate.is_file():
            raise PromptRegistryError(f"Included partial template does not exist: '{rel_name}'")
        partial_norm = candidate.read_text(encoding="utf-8").replace("\r\n", "\n")
        hasher.update(b"\x00PARTIAL:")
        hasher.update(rel_name.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(partial_norm.encode("utf-8"))
    return hasher.hexdigest()


def _collect_referenced_partials(
    env: SandboxedEnvironment,
    body: str,
    prompts_dir: Path,
) -> frozenset[str]:
    resolved_root = prompts_dir.resolve()
    visited: set[str] = set()

    def _walk(template_source: str, source_label: str) -> None:
        try:
            ast = env.parse(template_source)
        except TemplateError as exc:
            raise PromptRegistryError(
                f"Invalid Jinja2 syntax in prompt '{source_label}': {exc}"
            ) from exc

        for ref in jinja_meta.find_referenced_templates(ast):
            if not isinstance(ref, str) or not ref or ref in visited:
                continue
            candidate = (prompts_dir / ref).resolve()
            try:
                candidate.relative_to(resolved_root)
            except ValueError as exc:
                raise PromptRegistryError(
                    f"Included partial escapes prompts directory: '{ref}'"
                ) from exc
            if not candidate.is_file():
                raise PromptRegistryError(
                    f"Prompt '{source_label}' includes missing partial '{ref}'"
                )
            visited.add(ref)
            sub_source = candidate.read_text(encoding="utf-8").replace("\r\n", "\n")
            _walk(sub_source, ref)

    _walk(body, "<root>")
    return frozenset(visited)


def parse_prompt_markdown(raw_text: str, *, source_path: Path) -> PromptTemplate:
    normalized = raw_text.replace("\r\n", "\n")
    match = _FRONTMATTER_RE.match(normalized)
    if match is None:
        raise PromptRegistryError(
            f"Prompt file {source_path.name} is missing valid YAML frontmatter delimited by '---'"
        )

    frontmatter_raw, body_raw = match.group(1), match.group(2)
    try:
        meta = yaml.safe_load(frontmatter_raw)
    except yaml.YAMLError as exc:
        raise PromptRegistryError(
            f"Prompt file {source_path.name} has invalid YAML frontmatter"
        ) from exc

    if not isinstance(meta, dict):
        raise PromptRegistryError(
            f"Prompt file {source_path.name} frontmatter must be a YAML mapping"
        )

    prompt_id = meta.get("id")
    version = meta.get("version")
    task = meta.get("task")

    if not isinstance(prompt_id, str) or not prompt_id.strip():
        raise PromptRegistryError(
            f"Prompt file {source_path.name} frontmatter requires non-empty string 'id'"
        )
    if not isinstance(version, str) or not _SEMVER_RE.match(version.strip()):
        raise PromptRegistryError(
            f"Prompt file {source_path.name} frontmatter requires semver 'version' (e.g. '1.1.0')"
        )
    if not isinstance(task, str) or not task.strip():
        raise PromptRegistryError(
            f"Prompt file {source_path.name} frontmatter requires non-empty string 'task'"
        )

    body = body_raw.strip()
    if not body:
        raise PromptRegistryError(f"Prompt file {source_path.name} has an empty prompt body")

    sha256_hex = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    placeholders = frozenset(_PLACEHOLDER_RE.findall(body))

    return PromptTemplate(
        id=prompt_id.strip(),
        version=version.strip(),
        task=task.strip(),
        body=body,
        sha256=sha256_hex,
        source_path=source_path,
        placeholders=placeholders,
        normalized_source=normalized,
    )


class PromptRegistry:
    """Loads, validates, hashes, and renders versioned `.md` prompts in a Jinja2 SandboxedEnvironment."""

    def __init__(self, prompts_dir: Path | None = None) -> None:
        default_dir = Path(__file__).resolve().parents[4] / "prompts"
        self._prompts_dir = prompts_dir or default_dir
        self._env = self._build_environment(self._prompts_dir)
        self._by_id: dict[str, PromptTemplate] = {}
        self._compiled: dict[str, Template] = {}
        self.reload()

    @staticmethod
    def _build_environment(prompts_dir: Path) -> SandboxedEnvironment:
        return SandboxedEnvironment(
            loader=_TrackingFileSystemLoader(str(prompts_dir)),
            undefined=StrictUndefined,
            autoescape=False,
            trim_blocks=True,
            lstrip_blocks=True,
            finalize=_stringify_variable,
        )

    @property
    def prompts_dir(self) -> Path:
        return self._prompts_dir

    def reload(self) -> None:
        if not self._prompts_dir.exists() or not self._prompts_dir.is_dir():
            raise PromptRegistryError(f"Prompts directory does not exist: {self._prompts_dir}")

        self._env = self._build_environment(self._prompts_dir)
        loaded: dict[str, PromptTemplate] = {}
        compiled: dict[str, Template] = {}

        for md_path in sorted(self._prompts_dir.glob("*.md")):
            raw = md_path.read_text(encoding="utf-8")
            base_tpl = parse_prompt_markdown(raw, source_path=md_path)
            if base_tpl.id in loaded:
                raise PromptRegistryError(
                    f"Duplicate prompt id '{base_tpl.id}' in {md_path.name} and "
                    f"{loaded[base_tpl.id].source_path.name}"
                )

            ref_partials = _collect_referenced_partials(
                self._env,
                base_tpl.body,
                self._prompts_dir,
            )
            ast = self._env.parse(base_tpl.body)
            undeclared = frozenset(jinja_meta.find_undeclared_variables(ast))
            composite_sha = _compute_composite_sha256(
                base_tpl.normalized_source,
                ref_partials,
                self._prompts_dir,
            )
            try:
                compiled_tpl = self._env.from_string(base_tpl.body)
            except TemplateError as exc:
                raise PromptRegistryError(
                    f"Prompt file {md_path.name} failed Jinja2 compilation: {exc}"
                ) from exc

            tpl = PromptTemplate(
                id=base_tpl.id,
                version=base_tpl.version,
                task=base_tpl.task,
                body=base_tpl.body,
                sha256=composite_sha,
                source_path=base_tpl.source_path,
                placeholders=undeclared or base_tpl.placeholders,
                normalized_source=base_tpl.normalized_source,
                referenced_partials=ref_partials,
            )
            loaded[tpl.id] = tpl
            compiled[tpl.id] = compiled_tpl

        if not loaded:
            raise PromptRegistryError(f"No .md prompt files found in {self._prompts_dir}")

        self._by_id = loaded
        self._compiled = compiled

    def list_ids(self) -> list[str]:
        return sorted(self._by_id.keys())

    def get(self, prompt_id: str) -> PromptTemplate:
        tpl = self._by_id.get(prompt_id)
        if tpl is None:
            raise PromptRegistryError(f"Unknown prompt id: '{prompt_id}'")
        return tpl

    def render(self, prompt_id: str, **variables: Any) -> RenderedPrompt:
        """Render `prompt_id` inside Jinja2 SandboxedEnvironment and return composite-hashed `RenderedPrompt`."""
        tpl = self.get(prompt_id)
        compiled_tpl = self._compiled[prompt_id]
        accessed_partials: set[str] = set()
        token = _ACTIVE_INCLUDED_PARTIALS.set(accessed_partials)
        try:
            rendered = compiled_tpl.render(**variables)
        except UndefinedError as exc:
            raise PromptRegistryError(
                f"Missing required variables for prompt '{prompt_id}': {exc}"
            ) from exc
        except (SecurityError, TemplateError) as exc:
            raise PromptRegistryError(f"Failed to render prompt '{prompt_id}': {exc}") from exc
        finally:
            _ACTIVE_INCLUDED_PARTIALS.reset(token)

        all_partials = set(tpl.referenced_partials) | accessed_partials
        effective_sha = (
            _compute_composite_sha256(
                tpl.normalized_source or tpl.body,
                all_partials,
                self._prompts_dir,
            )
            if all_partials
            else tpl.sha256
        )
        return RenderedPrompt(
            rendered_text=rendered,
            prompt_id=tpl.id,
            version=tpl.version,
            sha256=effective_sha,
        )
