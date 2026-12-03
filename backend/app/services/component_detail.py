"""Detail rows for the scenario components shown on the config page.

The configuration keeps its loading order in ``ScenarioComponents``.  Comments
in that element are used by the China templates to temporarily disable a
component without deleting it, so the detail view has to read both real
``Value`` nodes and XML comments.  Only comments that really wrap a ``Value``
node are treated as disabled components; ordinary explanatory comments are
ignored.
"""
from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from lxml import etree

from ..config import PATHS
from . import profiles, scenario_config
from .model_modules import classify_component, module_label

_LEGACY_VALUE_START = re.compile(r"Value(?=\s|>)", re.IGNORECASE)


def _comment_values(text: str | None) -> list[etree._Element]:
    """Parse a comment consisting of Value tags, including GCAM's trimmed markup."""
    markup = (text or "").strip()
    if _LEGACY_VALUE_START.match(markup):
        markup = "<" + markup
    if not markup.startswith("<"):
        return []
    if markup.lower().endswith("</value"):
        markup += ">"
    try:
        group = etree.fromstring(
            f"<Components>{markup}</Components>".encode("utf-8"),
            etree.XMLParser(resolve_entities=False, no_network=True),
        )
    except etree.XMLSyntaxError:
        return []
    # A Value example embedded in prose is still part of an explanation.
    if (group.text or "").strip() or any(
        not isinstance(node.tag, str) or node.tag.lower() != "value"
        or len(node) or (node.tail or "").strip()
        for node in group
    ):
        return []
    return list(group)


def _entry(value_node: etree._Element, commented: bool) -> dict[str, Any] | None:
    name = value_node.get("name", "")
    value = (value_node.text or "").strip()
    if commented:
        name = name.strip()
    if not value or (commented and not name):
        return None
    return {"name": name, "value": value, "commented": commented, "attrs": dict(value_node.attrib)}


def comment_has_component(text: str | None) -> bool:
    """True when an XML comment wraps at least one disabled component."""
    return any(_entry(node, True) for node in _comment_values(text))


def disabled_value_markup(element: etree._Element) -> str:
    """Serialize a Value for use inside a comment, keeping XML entities usable."""
    return etree.tostring(element, encoding="unicode", with_tail=False).replace("--", "&#45;&#45;")


def iter_component_entries(comps: etree._Element) -> Iterator[tuple[etree._Element, dict[str, Any] | None]]:
    """Yield each component in load order, and pass through explanatory nodes."""
    for child in comps:
        if isinstance(child, etree._Comment):
            values = _comment_values(child.text)
            entries = [_entry(node, True) for node in values]
            if not any(entries):
                yield child, None
            elif len(values) == 1:
                yield child, entries[0]
            else:
                # Each row needs its own comment when an explicit edit reorders the group.
                for node, entry in zip(values, entries):
                    yield etree.Comment(disabled_value_markup(node)), entry
        elif isinstance(child.tag, str) and child.tag.rsplit("}", 1)[-1] == "Value":
            entry = _entry(child, False)
            if entry is not None:
                yield child, entry
        else:
            yield child, None


def _component_key(value: str) -> str:
    """Match the normalisation used when comparing against bundled templates."""
    text = (value or "").strip().replace("\\", "/")
    if not text:
        return ""
    folded = "/" + text.casefold()
    if "/input/" in folded:
        return folded.split("/input/", 1)[1]
    return folded.lstrip("/")


def _parse_template(raw: bytes):
    try:
        return scenario_config.parse_config(raw)
    except ValueError:
        try:
            repaired, _ = scenario_config.imported_config(raw)
            return scenario_config.parse_config(repaired)
        except (OSError, ValueError):
            return None


def _selected_template(profile_id: str | None) -> Path | None:
    """Return the template recorded as this Profile's base config, if usable.

    A Profile created from an imported config may not have a meaningful
    template.  In that case we return ``None`` and callers stay conservative
    instead of borrowing another template's component list.
    """
    if not profile_id:
        return None
    try:
        meta = profiles.load_profile(profile_id)
    except (OSError, ValueError, FileNotFoundError):
        return None
    name = str(meta.get("base_config") or "").strip()
    if not name or Path(name).name != name:
        return None
    if not (name.startswith("configuration") and name.endswith(".xml")):
        return None
    path = PATHS.exe_dir / name
    try:
        return path if path.is_file() else None
    except OSError:
        return None


def standard_component_keys(profile_id: str | None = None) -> set[str]:
    """Component paths declared by the Profile's selected configuration template.

    Only the template the Profile was created from is used.  Components from a
    different bundled template must not be reported as baseline.  When there is
    no usable reference template the set is empty, so callers treat active
    components as user additions rather than guessing.
    """
    keys: set[str] = set()
    path = _selected_template(profile_id)
    if path is None:
        return keys
    try:
        root = _parse_template(path.read_bytes())
    except OSError:
        return keys
    if root is None:
        return keys
    for node in root.findall("./ScenarioComponents/Value"):
        value = (node.text or "").strip()
        key = _component_key(value)
        if key:
            keys.add(key)
    return keys


def _editor_path(value: str) -> str:
    """Turn an exe-relative component path (``../input/...``) into model-relative."""
    text = (value or "").replace("\\", "/").strip()
    while text.startswith("../"):
        text = text[3:]
    while text.startswith("./"):
        text = text[2:]
    return text


def _is_overlay(profile_id: str, value: str) -> bool:
    location = profiles.xml_editor_location(_editor_path(value))
    if location is None:
        return False
    kind, rel = location
    try:
        return profiles.resolve_file(profile_id, kind, rel)[1]
    except (OSError, ValueError):
        return False


def _component_kind(value: str, name: str) -> str:
    folded = "/" + (value or "").replace("\\", "/").strip().casefold()
    base = folded.rsplit("/", 1)[-1]
    if "/policy/" in folded:
        return "policy"
    if "/extra/" in folded:
        return "extra"
    if "/solution/" in folded or (name or "").strip().casefold() == "solver":
        return "solver"
    if any(token in base for token in ("hector", "magicc", "climate_model", "no_climate")):
        return "climate"
    return "gcamdata"


def _file_state(profile_id: str, value: str) -> tuple[bool, int | None]:
    """Existence/size of the file that would actually be loaded for this Profile."""
    try:
        location = profiles.xml_editor_location(_editor_path(value))
        if location is not None:
            path, _ = profiles.resolve_file(profile_id, *location)
        else:
            path = scenario_config.resolve_component(value)
        stat = path.stat()
        return path.is_file(), stat.st_size
    except (OSError, ValueError):
        return False, None


def component_details(profile_id: str) -> dict[str, Any]:
    """Return ordered component rows enriched with existence and module state."""
    config_path = profiles.profile_dir(profile_id) / "config.xml"
    root = scenario_config.parse_config(config_path.read_bytes())
    comps = root.find("./ScenarioComponents")
    raw_rows = (
        [row for _, row in iter_component_entries(comps) if row is not None]
        if comps is not None else []
    )
    standard = standard_component_keys(profile_id)

    items: list[dict[str, Any]] = []
    for index, row in enumerate(raw_rows):
        name = row["name"]
        value = row["value"]
        commented = row["commented"]
        exists, size = _file_state(profile_id, value)
        module_id = classify_component(value, name)
        if commented:
            status = "disabled"
        elif _is_overlay(profile_id, value):
            status = "overlay"
        elif _component_key(value) in standard:
            status = "baseline"
        else:
            status = "added"
        items.append({
            "index": index,
            "name": name,
            "file": value,
            "group": module_label(module_id),
            "module_id": module_id,
            "exists": exists,
            "size": size,
            "status": status,
            "duplicate_of": [],
            "commented": commented,
            "kind": _component_kind(value, name),
        })

    by_name: dict[str, list[int]] = defaultdict(list)
    for item in items:
        if item["name"]:
            by_name[item["name"]].append(item["index"])
    for item in items:
        peers = by_name.get(item["name"] or "", [])
        item["duplicate_of"] = [index for index in peers if index != item["index"]]

    return {"items": items}
