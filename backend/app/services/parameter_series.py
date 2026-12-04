"""Turn one parameter row into the matching cross-year series."""

from __future__ import annotations

import re

from . import parameter_editor

_DIM_KEYS = (
    "region",
    "supplysector",
    "subsector",
    "technology",
    "input",
    "market",
    "policy",
    "resource",
    "subresource",
)
_ROW_CHANGED = "参数行不存在或文件已变化，请刷新后重试。"
_INT_RE = re.compile(r"[+-]?\d+")
_NUMBER_RE = re.compile(r"[+-]?(?:(?:\d+(?:\.\d*)?)|(?:\.\d+))(?:[eE][+-]?\d+)?")


def _number(text):
    if text is None:
        return None
    value = str(text).strip()
    if not value:
        return None
    if _INT_RE.fullmatch(value):
        return int(value)
    if _NUMBER_RE.fullmatch(value):
        return float(value)
    return value


def _year(text):
    if text is None:
        return None
    value = str(text).strip()
    if not value:
        return None
    return int(value) if _INT_RE.fullmatch(value) else value


def _sort_key(year):
    if isinstance(year, int):
        return (0, year)
    if year is None:
        return (2, 0)
    return (1, str(year))


def clear_series_cache() -> None:
    parameter_editor.clear_row_cache("series")


def _collect_series(path, row_id):
    from . import parameter_index

    collected = parameter_index.collection(path, row_id)
    if collected is None:
        raise ValueError(_ROW_CHANGED)
    target, points, _identity = collected
    normalised = [(key, _year(year), value) for key, year, value in points]
    normalised.sort(key=lambda point: _sort_key(point[1]))
    return target, tuple(normalised)


def series(pid: str, source: str, row_id: str) -> dict:
    path = parameter_editor.source_for(pid, source)
    overrides = parameter_editor.edits(pid).get(source, {})
    version = parameter_editor._file_version(path)
    cache_key = (*version, "series", row_id)
    result = parameter_editor._cached_rows(cache_key)
    if result is None:
        result = _collect_series(version[0], row_id)
        # Do not combine a target from one source version with another's points.
        if not parameter_editor._version_matches(version):
            raise ValueError(_ROW_CHANGED)
        parameter_editor._cache_rows(cache_key, result, 1 + len(result[1]))
    target, raw_points = result
    return {
        "field": target["field"],
        "label": target["label"],
        "unit": target.get("unit"),
        "dims": {name: target[name] for name in _DIM_KEYS if target.get(name)},
        "points": [
            {
                "year": year,
                "value": _number(overrides.get(key, original)),
                "original": _number(original),
                "specified": key in overrides,
            }
            for key, year, original in raw_points
        ],
    }
