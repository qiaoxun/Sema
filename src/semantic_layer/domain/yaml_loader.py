from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

PathKey = tuple[str | int, ...]

_MERGE_DIRS: tuple[tuple[str, str], ...] = (
    ("entities", "entities"),
    ("metrics", "metrics"),
)
_MERGE_FILES: tuple[tuple[str, str], ...] = (
    ("glossary.yaml", "glossary"),
    ("verified_queries.yaml", "verified_queries"),
)


@dataclass(frozen=True, slots=True)
class SourceLocation:
    """1-indexed YAML source location."""

    file_path: str
    line: int


class LineIndex:
    """Lookup index from YAML path tuples to source file and line numbers."""

    def __init__(self, locations: dict[PathKey, SourceLocation] | None = None) -> None:
        self._locations: dict[PathKey, SourceLocation] = dict(locations or {})

    def set(self, path: PathKey, location: SourceLocation) -> None:
        self._locations[path] = location

    def locate(self, path: PathKey) -> SourceLocation:
        for end in range(len(path), -1, -1):
            prefix = path[:end]
            if prefix in self._locations:
                return self._locations[prefix]
        raise KeyError(path)

    def to_dict(self) -> dict[PathKey, SourceLocation]:
        return dict(self._locations)


class YAMLSyntaxValidationError(Exception):
    """Raised when a YAML file contains invalid syntax or structure."""

    def __init__(self, file_path: str, line: int, message: str) -> None:
        self.file_path = file_path
        self.line = line
        self.message = message
        super().__init__(f"{file_path}:{line}: {message}")


@dataclass(slots=True)
class LoadedYAMLBundle:
    """Merged YAML bundle data with raw file contents and line tracking."""

    data: dict[str, Any]
    raw_files: dict[str, str]
    line_index: LineIndex


class _LineLoader(yaml.SafeLoader):
    """SafeLoader subclass used to compose YAML AST nodes with source marks."""


def _extract_error_line(exc: yaml.YAMLError, text: str) -> int:
    problem_mark = getattr(exc, "problem_mark", None)
    context_mark = getattr(exc, "context_mark", None)
    if (
        problem_mark is not None
        and context_mark is not None
        and not text[problem_mark.index :].strip()
    ):
        mark = context_mark
    else:
        mark = problem_mark or context_mark
    return (mark.line + 1) if mark is not None else 1


def _construct_with_lines(
    loader: _LineLoader,
    node: yaml.Node,
    file_path: str,
    path: PathKey,
    locations: dict[PathKey, SourceLocation],
) -> Any:
    if isinstance(node, yaml.MappingNode):
        loader.flatten_mapping(node)
        locations.setdefault(path, SourceLocation(file_path, node.start_mark.line + 1))
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=True)
            child_path = (*path, key)
            locations[child_path] = SourceLocation(file_path, key_node.start_mark.line + 1)
            mapping[key] = _construct_with_lines(
                loader, value_node, file_path, child_path, locations
            )
        return mapping

    if isinstance(node, yaml.SequenceNode):
        locations.setdefault(path, SourceLocation(file_path, node.start_mark.line + 1))
        items: list[Any] = []
        for idx, item_node in enumerate(node.value):
            item_path = (*path, idx)
            locations[item_path] = SourceLocation(file_path, item_node.start_mark.line + 1)
            items.append(
                _construct_with_lines(loader, item_node, file_path, item_path, locations)
            )
        return items

    locations.setdefault(path, SourceLocation(file_path, node.start_mark.line + 1))
    return loader.construct_object(node, deep=True)


def _parse_yaml_file(file_path: Path) -> tuple[dict[str, Any], str, dict[PathKey, SourceLocation]]:
    text = file_path.read_text(encoding="utf-8")
    file_str = str(file_path)
    locations: dict[PathKey, SourceLocation] = {}

    loader = _LineLoader(text)
    try:
        root_node = loader.get_single_node()
        if root_node is None:
            locations[()] = SourceLocation(file_str, 1)
            return {}, text, locations
        if not isinstance(root_node, yaml.MappingNode):
            raise YAMLSyntaxValidationError(
                file_str,
                root_node.start_mark.line + 1,
                "Top-level YAML document must be a mapping.",
            )
        data = _construct_with_lines(loader, root_node, file_str, (), locations)
        return data, text, locations
    except yaml.YAMLError as exc:
        line = _extract_error_line(exc, text)
        raise YAMLSyntaxValidationError(file_str, line, str(exc)) from exc
    finally:
        loader.dispose()


def _merge_list_section(
    merged: dict[str, Any],
    merged_locations: dict[PathKey, SourceLocation],
    part_data: dict[str, Any],
    part_locations: dict[PathKey, SourceLocation],
    section: str,
) -> None:
    items = part_data.get(section)
    if items is None:
        return
    if not isinstance(items, list):
        raise YAMLSyntaxValidationError(
            part_locations.get((section,), part_locations[()]).file_path,
            part_locations.get((section,), part_locations[()]).line,
            f"Section '{section}' must be a list.",
        )

    existing = merged.setdefault(section, [])
    if not isinstance(existing, list):
        raise YAMLSyntaxValidationError(
            merged_locations.get((section,), merged_locations[()]).file_path,
            merged_locations.get((section,), merged_locations[()]).line,
            f"Section '{section}' must be a list.",
        )

    if (section,) not in merged_locations and (section,) in part_locations:
        merged_locations[(section,)] = part_locations[(section,)]

    offset = len(existing)
    existing.extend(items)

    for loc_path, loc in part_locations.items():
        if len(loc_path) >= 2 and loc_path[0] == section and isinstance(loc_path[1], int):
            rebased: PathKey = (section, offset + loc_path[1], *loc_path[2:])
            merged_locations[rebased] = loc


def load_yaml_bundle(path: Path | str) -> LoadedYAMLBundle:
    """Load a single YAML file or deterministic multi-file domain directory bundle."""
    root = Path(path)
    if not root.exists():
        raise FileNotFoundError(f"YAML path does not exist: {root}")

    if root.is_file():
        data, text, locations = _parse_yaml_file(root)
        return LoadedYAMLBundle(
            data=data,
            raw_files={root.name: text},
            line_index=LineIndex(locations),
        )

    domain_file = root / "domain.yaml"
    if not domain_file.is_file():
        raise FileNotFoundError(f"Missing required domain.yaml in directory: {root}")

    merged_data, domain_text, merged_locations = _parse_yaml_file(domain_file)
    raw_files: dict[str, str] = {"domain.yaml": domain_text}

    for subdir_name, section in _MERGE_DIRS:
        subdir = root / subdir_name
        if not subdir.is_dir():
            continue
        for part_file in sorted(subdir.glob("*.yaml")):
            part_data, part_text, part_locations = _parse_yaml_file(part_file)
            raw_files[part_file.relative_to(root).as_posix()] = part_text
            _merge_list_section(
                merged_data, merged_locations, part_data, part_locations, section
            )

    for filename, section in _MERGE_FILES:
        part_file = root / filename
        if not part_file.is_file():
            continue
        part_data, part_text, part_locations = _parse_yaml_file(part_file)
        raw_files[filename] = part_text
        _merge_list_section(
            merged_data, merged_locations, part_data, part_locations, section
        )

    return LoadedYAMLBundle(
        data=merged_data,
        raw_files=raw_files,
        line_index=LineIndex(merged_locations),
    )


def dump_canonical_yaml(data: dict[str, Any]) -> str:
    """Serialize a domain dictionary into deterministic canonical YAML."""
    return yaml.safe_dump(
        data,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        indent=2,
    )
