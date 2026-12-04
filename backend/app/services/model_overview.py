"""B3 model overview: one read-only payload for the 2.2 model-atlas page.

All counts come from the effective configuration plus the files that are
actually on disk.  Missing inputs fall back to GCAM-China v8 defaults and are
explicitly marked ``estimated``; example values are never reported as measured
facts.  Parsed modeltime files are cached by path + mtime + size, and the
finished payload is cached per profile/config revision so one scenario cannot
serve the previous scenario's numbers.
"""
from __future__ import annotations

import copy
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lxml import etree

from ..config import PATHS
from . import catalog as catalog_svc
from . import csv_engine, model_modules, profiles, run_progress, scenario_config

# GCAM-China v8 defaults used only when the model inputs cannot be read.
DEFAULT_REGIONS = {"provinces": 31, "grids": 6, "basins_china": 22, "global_regions": 32}
DEFAULT_PERIOD_YEARS = [
    1975, 1990, 2005, 2010, 2015, 2021, 2025, 2030, 2035, 2040, 2045,
    2050, 2055, 2060, 2065, 2070, 2075, 2080, 2085, 2090, 2095, 2100,
]
DEFAULT_BASE_YEAR = 1975
DEFAULT_FINAL_CALIBRATION_YEAR = 2021

REGION_DATA_FILES = (
    "gcam-china/province_names_mappings.csv",
    "gcam-china/province_and_basin.csv",
    "common/GCAM_region_names.csv",
)

_MODELTIME_CACHE: dict[tuple[str, int, int], dict[str, int | None] | None] = {}
_MODELTIME_LOCK = threading.Lock()
_OVERVIEW_CACHE: dict[str, tuple[tuple, dict[str, Any]]] = {}
_OVERVIEW_LOCK = threading.Lock()


@dataclass
class _Context:
    profile_id: str | None
    revision: str
    tree: Any
    modeltime_path: Path | None


def _strict_int(value: Any) -> int | None:
    text = str(value).strip() if value is not None else ""
    if not text:
        return None
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def _config_file(profile_id: str | None) -> Path | None:
    if profile_id:
        return profiles.profile_dir(profile_id) / "config.xml"
    for name in ("configuration_china.xml", "configuration.xml"):
        candidate = PATHS.exe_dir / name
        if candidate.is_file():
            return candidate
    return None


def _effective_model_file(profile_id: str | None, path_text: str) -> Path | None:
    try:
        resolved = scenario_config.resolve_component(path_text)
    except (OSError, ValueError):
        return None
    for base, kind in (
        (PATHS.baseline_xml, "xml"),
        (PATHS.policy_dir, "policy"),
        (PATHS.extra_dir, "extra"),
    ):
        try:
            base_resolved = base.resolve()
            if resolved.resolve().is_relative_to(base_resolved):
                rel = resolved.resolve().relative_to(base_resolved).as_posix()
                overlay = profiles.overlay_path(profile_id, kind, rel) if profile_id else None
                if overlay is not None and overlay.is_file():
                    return overlay
                return resolved
        except (OSError, ValueError):
            continue
    return resolved


def _modeltime_from_tree(profile_id: str | None, tree: Any) -> Path | None:
    if tree is not None:
        text = (tree.findtext("./Files/Value[@name='xmlInputFileName']") or "").strip()
        if text:
            path = _effective_model_file(profile_id, text)
            if path is not None:
                return path
    fallback = PATHS.baseline_xml / "modeltime.xml"
    if profile_id:
        try:
            overlay = profiles.overlay_path(profile_id, "xml", "modeltime.xml")
            if overlay.is_file():
                return overlay
        except (OSError, ValueError):
            pass
    return fallback if fallback.is_file() else None


def _load_context(profile_id: str | None) -> _Context:
    config_path = _config_file(profile_id)
    revision = ""
    tree = None
    if config_path is not None and config_path.is_file():
        try:
            raw = config_path.read_bytes()
            revision = scenario_config.revision(raw)
            tree = scenario_config.parse_config(raw)
        except (OSError, ValueError):
            tree = None
    return _Context(profile_id, revision, tree, _modeltime_from_tree(profile_id, tree))


def _parse_modeltime(path: Path | None) -> dict[str, int | None] | None:
    if path is None:
        return None
    try:
        stat = path.stat()
    except OSError:
        return None
    key = (str(path.resolve()), stat.st_mtime_ns, stat.st_size)
    with _MODELTIME_LOCK:
        if key in _MODELTIME_CACHE:
            return _MODELTIME_CACHE[key]
    info: dict[str, int | None] | None = None
    try:
        root = etree.parse(str(path), etree.XMLParser(resolve_entities=False, no_network=True)).getroot()
        mt = root if root.tag == "modeltime" else root.find(".//modeltime")
        if mt is not None:
            info = {
                "start_year": _strict_int(mt.findtext("start-year")),
                "final_calibration_year": _strict_int(mt.findtext("final-calibration-year")),
                "end_year": _strict_int(mt.findtext("end-year")),
            }
    except (OSError, etree.XMLSyntaxError):
        info = None
    with _MODELTIME_LOCK:
        if len(_MODELTIME_CACHE) > 64:
            _MODELTIME_CACHE.clear()
        _MODELTIME_CACHE[key] = info
    return info


def _strict_stop_int(value: str) -> int | None:
    text = str(value).strip()
    if not re.fullmatch(r"[+-]?\d+", text):
        return None
    return int(text)


def _apply_stop_limits(tree: Any, years: list[int]) -> list[int]:
    """Apply the scenario's stop-year/stop-period to the default-year horizon.

    This mirrors ``run_progress.derive_period_years`` for the case where the
    modeltime file cannot be read: a target search still uses the full horizon,
    while an ordinary scenario is truncated by its effective stop settings.  An
    invalid or empty effective window yields ``[]`` rather than the full list.
    """
    root = tree.getroot() if hasattr(tree, "getroot") else tree
    if root is None or scenario_config.summary(root).get("find_path"):
        return list(years)

    eff_stop_year: int | None = None
    raw_stop_year = (root.findtext("./Ints/Value[@name='stop-year']") or "").strip()
    if raw_stop_year:
        parsed_year = _strict_stop_int(raw_stop_year)
        if parsed_year is None:
            return []
        if parsed_year > 0:
            eff_stop_year = parsed_year

    eff_stop_period: int | None = None
    raw_stop_period = (root.findtext("./Ints/Value[@name='stop-period']") or "").strip()
    if raw_stop_period:
        parsed_period = _strict_stop_int(raw_stop_period)
        if parsed_period is None:
            return []
        if parsed_period >= 0:
            eff_stop_period = parsed_period

    limited = list(years)
    if eff_stop_period is not None:
        limited = limited[: eff_stop_period + 1]
    if eff_stop_year is not None:
        limited = [year for year in limited if year <= eff_stop_year]
    return limited


def _time_info(context: _Context) -> dict[str, Any]:
    estimated = False
    metadata = _parse_modeltime(context.modeltime_path)
    full_years = run_progress.derive_modeltime_years(context.modeltime_path)

    if full_years:
        if context.tree is not None:
            years = run_progress.derive_period_years(
                context.tree,
                modeltime_path=context.modeltime_path,
                exe_dir=PATHS.exe_dir,
            )
        else:
            years = list(full_years)
            if context.profile_id:
                estimated = True
    else:
        # modeltime missing or unreadable: estimate the horizon, but still
        # honour this scenario's effective stop-year / stop-period.
        estimated = True
        if context.tree is not None:
            years = _apply_stop_limits(context.tree, list(DEFAULT_PERIOD_YEARS))
        else:
            years = list(DEFAULT_PERIOD_YEARS)

    if metadata is None:
        estimated = True

    base_year = (metadata or {}).get("start_year")
    if base_year is None:
        base_year = years[0] if years else DEFAULT_BASE_YEAR
        estimated = True
    calibration_year = (metadata or {}).get("final_calibration_year")
    if calibration_year is None:
        calibration_year = DEFAULT_FINAL_CALIBRATION_YEAR
        estimated = True
    final_year = (metadata or {}).get("end_year")
    if final_year is None:
        final_year = full_years[-1] if full_years else DEFAULT_PERIOD_YEARS[-1]

    step = None
    if len(years) >= 2:
        diffs = {b - a for a, b in zip(years, years[1:])}
        if len(diffs) == 1:
            step = diffs.pop()

    result: dict[str, Any] = {
        "base_year": base_year,
        "final_calibration_year": calibration_year,
        "final_year": final_year,
        "periods": len(years),
        "step": step,
        "period_years": list(years),
    }
    if estimated:
        result["estimated"] = True
    return result


def _data_path(profile_id: str | None, relative: str) -> Path:
    if profile_id:
        try:
            overlay = profiles.overlay_path(profile_id, "data", relative)
            if overlay.is_file():
                return overlay
        except (OSError, ValueError):
            pass
    return PATHS.extdata / relative


def _read_columns(profile_id: str | None, relative: str) -> dict[str, list[str]] | None:
    path = _data_path(profile_id, relative)
    if not path.is_file():
        return None
    try:
        header = csv_engine.read_header(path)
        frame = csv_engine.read_dataframe(path, header)
    except Exception:
        return None
    return {str(column): [str(value) for value in frame[column].tolist()] for column in frame.columns}


def _column(columns: dict[str, list[str]] | None, *names: str) -> list[str] | None:
    if not columns:
        return None
    lowered = {str(key).strip().casefold(): key for key in columns}
    for name in names:
        key = lowered.get(name.casefold())
        if key is not None:
            return columns[key]
    return None


def _unique_count(values: list[str]) -> int:
    seen: set[str] = set()
    for value in values:
        text = str(value).strip()
        if text:
            seen.add(text.casefold())
    return len(seen)


def _regions(profile_id: str | None) -> dict[str, Any]:
    estimated = False
    result = dict(DEFAULT_REGIONS)

    province_rows = _read_columns(profile_id, "gcam-china/province_names_mappings.csv")
    provinces = _column(province_rows, "province")
    if provinces:
        subregions = _column(province_rows, "subregion") or [""] * len(provinces)
        kept = [
            province
            for index, province in enumerate(provinces)
            if str(province).strip().casefold() not in {"hk", "mc", "hong kong", "macau"}
            and not any(token in (subregions[index] if index < len(subregions) else "").casefold()
                        for token in ("hong kong", "macau"))
        ]
        count = _unique_count(kept)
        if count:
            result["provinces"] = count
        else:
            estimated = True
        grids = _column(province_rows, "grid.region")
        grid_count = _unique_count(grids or [])
        if grid_count:
            result["grids"] = grid_count
        else:
            estimated = True
    else:
        estimated = True

    basin_rows = _read_columns(profile_id, "gcam-china/province_and_basin.csv")
    basin_values = _column(basin_rows, "GCAM_basin_ID", "basin_name")
    basin_count = _unique_count(basin_values or [])
    if basin_count:
        result["basins_china"] = basin_count
    else:
        estimated = True

    region_rows = _read_columns(profile_id, "common/GCAM_region_names.csv")
    region_values = _column(region_rows, "region")
    region_count = _unique_count(region_values or [])
    if region_count:
        result["global_regions"] = region_count
    else:
        estimated = True

    if estimated:
        result["estimated"] = True
    return result


def _effective_component_path(profile_id: str | None, value: str) -> str:
    if not profile_id:
        return value
    try:
        path = scenario_config.resolve_component(value)
    except (OSError, ValueError):
        return value
    for base, kind in (
        (PATHS.baseline_xml, "xml"),
        (PATHS.policy_dir, "policy"),
        (PATHS.extra_dir, "extra"),
    ):
        try:
            resolved = path.resolve()
            base_resolved = base.resolve()
            if resolved.is_relative_to(base_resolved):
                rel = resolved.relative_to(base_resolved).as_posix()
                overlay = profiles.overlay_path(profile_id, kind, rel)
                if overlay.is_file():
                    return str(overlay)
        except (OSError, ValueError):
            continue
    return str(path)


def _components(context: _Context) -> tuple[dict[str, Any], dict[str, int]]:
    root = context.tree
    if root is None:
        return {"total": 0, "by_group": [], "disabled": 0}, {}
    entries = [
        (node.get("name", ""), (node.text or "").strip())
        for node in root.findall("./ScenarioComponents/Value")
        if (node.text or "").strip()
    ]
    disabled = 0
    for comment in root.xpath("./ScenarioComponents/comment()"):
        disabled += len(re.findall(r">\s*([^<>]*?\.xml)\s*</Value\b", comment.text or "", re.I))

    counts: dict[str, int] = {}
    for name, value in entries:
        module = model_modules.classify_component(
            _effective_component_path(context.profile_id, value), name,
        )
        key = module or ""
        counts[key] = counts.get(key, 0) + 1

    by_group = [
        {"group": model_modules.MODULE_LABELS[module], "count": counts[module]}
        for module in model_modules.MODULE_IDS
        if counts.get(module)
    ]
    if counts.get(""):
        by_group.append({"group": "其他", "count": counts[""]})
    return (
        {"total": len(entries), "by_group": by_group, "disabled": disabled},
        {module: count for module, count in counts.items() if module},
    )


def _xml_inventory(profile_id: str | None) -> tuple[dict[str, Any], dict[str, int], int]:
    files: dict[str, Path] = {}
    if PATHS.baseline_xml.is_dir():
        for path in sorted(PATHS.baseline_xml.glob("*.xml")):
            files[path.name] = path
    if profile_id:
        try:
            for item in profiles.list_overlay(profile_id):
                if item.get("kind") != "xml" or not str(item.get("path", "")).lower().endswith(".xml"):
                    continue
                try:
                    overlay = profiles.overlay_path(profile_id, "xml", item["path"])
                except (OSError, ValueError):
                    continue
                if overlay.is_file():
                    files[Path(item["path"]).name] = overlay
        except OSError:
            pass

    total_bytes = 0
    latest_mtime = 0
    per_module: dict[str, int] = {}
    for name, path in files.items():
        try:
            stat = path.stat()
        except OSError:
            continue
        total_bytes += stat.st_size
        latest_mtime = max(latest_mtime, stat.st_mtime_ns)
        module = model_modules.classify_component(name)
        if module:
            per_module[module] = per_module.get(module, 0) + 1
    return {"total": len(files), "bytes": total_bytes}, per_module, latest_mtime


def _policy_inventory(profile_id: str | None) -> tuple[int, int, int]:
    files: dict[str, Path] = {}
    if PATHS.policy_dir.is_dir():
        for path in PATHS.policy_dir.rglob("*.xml"):
            try:
                relative = path.relative_to(PATHS.policy_dir).as_posix()
            except ValueError:
                continue
            files[relative] = path
    if profile_id:
        try:
            for item in profiles.list_overlay(profile_id):
                if item.get("kind") != "policy" or not str(item.get("path", "")).lower().endswith(".xml"):
                    continue
                try:
                    overlay = profiles.overlay_path(profile_id, "policy", item["path"])
                except (OSError, ValueError):
                    continue
                if overlay.is_file():
                    files[str(item["path"]).replace("\\", "/")] = overlay
        except OSError:
            pass
    total_bytes = 0
    latest_mtime = 0
    for path in files.values():
        try:
            stat = path.stat()
        except OSError:
            continue
        total_bytes += stat.st_size
        latest_mtime = max(latest_mtime, stat.st_mtime_ns)
    return len(files), latest_mtime, total_bytes


def _source_data(catalog: dict[str, Any]) -> dict[str, Any]:
    files = [item for item in catalog.get("files") or [] if item.get("file_type") == "csv"]
    groups: dict[str, dict[str, Any]] = {}
    statuses: dict[str, int] = {}
    total_files = 0
    total_rows = 0
    for item in files:
        status, _ = model_modules.source_classification(str(item.get("path") or ""))
        statuses[status] = statuses.get(status, 0) + 1
        # gcam-usa/tests are reported separately as diagnostics; every other
        # CSV (including an empty-m key or an unmapped path) stays in the
        # China-scope totals so files/rows/by_module always reconcile.
        if status == "excluded":
            continue
        try:
            rows = int(item.get("rows") or 0)
        except (TypeError, ValueError):
            rows = 0
        total_files += 1
        total_rows += rows
        module = str(item.get("module") or "common")
        group = groups.setdefault(
            module,
            {
                "module": module,
                "label": catalog_svc.MODULE_LABELS.get(module, module),
                "files": 0,
                "rows": 0,
            },
        )
        group["files"] += 1
        group["rows"] += rows

    order = {module: index for index, module in enumerate(catalog_svc.MODULE_ORDER)}
    by_module = sorted(
        groups.values(),
        key=lambda group: (order.get(group["module"], len(order)), group["module"].casefold()),
    )
    return {
        "files": total_files,
        "rows": total_rows,
        "by_module": by_module,
        "classification": {
            "keys": model_modules.csv_classification_key_count(),
            "matched": statuses.get("mapped", 0),
            "empty": statuses.get("empty", 0),
            "excluded": statuses.get("excluded", 0),
            "unmapped": statuses.get("unmapped", 0),
        },
    }


def _modules(
    catalog: dict[str, Any],
    component_counts: dict[str, int],
    xml_counts: dict[str, int],
    policy_files: int,
) -> list[dict[str, Any]]:
    per_file: dict[str, dict[str, int]] = {}
    for item in catalog.get("files") or []:
        module = model_modules.classify_source_file(str(item.get("path") or ""))
        if not module:
            continue
        entry = per_file.setdefault(module, {"files": 0, "rows": 0})
        entry["files"] += 1
        try:
            entry["rows"] += int(item.get("rows") or 0)
        except (TypeError, ValueError):
            pass
    modules = []
    for module in model_modules.MODULE_IDS:
        entry = per_file.get(module, {"files": 0, "rows": 0})
        modules.append(
            {
                "id": module,
                "files": entry["files"],
                "rows": entry["rows"],
                "components": component_counts.get(module, 0),
                "xml": policy_files if module == "policy" else xml_counts.get(module, 0),
            }
        )
    return modules


def _stat_signature(path: Path | None) -> tuple:
    if path is None:
        return ("", 0, 0)
    try:
        stat = path.stat()
        return (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return (str(path), 0, 0)


def build_overview(profile_id: str | None = None) -> dict[str, Any]:
    """Return the 2.2 overview payload for a profile (or the baseline config)."""
    pid = profile_id or None
    catalog = catalog_svc.build_catalog()
    context = _load_context(pid)
    xml_info, xml_counts, xml_mtime = _xml_inventory(pid)
    policy_files, policy_mtime, policy_bytes = _policy_inventory(pid)

    signature = (
        pid or "",
        context.revision,
        str(PATHS.root),
        str(catalog.get("schema")),
        str(catalog.get("generated_at")),
        len(catalog.get("files") or []),
        str(catalog.get("stats") or {}),
        _stat_signature(context.modeltime_path),
        tuple(_stat_signature(_data_path(pid, relative)) for relative in REGION_DATA_FILES),
        xml_info["total"],
        xml_info["bytes"],
        xml_mtime,
        policy_files,
        policy_mtime,
        policy_bytes,
    )
    cache_key = pid or ""
    with _OVERVIEW_LOCK:
        cached = _OVERVIEW_CACHE.get(cache_key)
        if cached is not None and cached[0] == signature:
            return copy.deepcopy(cached[1])

    components, component_counts = _components(context)
    payload = {
        "regions": _regions(pid),
        "time": _time_info(context),
        "components": components,
        "xml": xml_info,
        "policy_files": policy_files,
        "source_data": _source_data(catalog),
        "queries": len(catalog.get("queries") or []),
        "modules": _modules(catalog, component_counts, xml_counts, policy_files),
    }
    with _OVERVIEW_LOCK:
        _OVERVIEW_CACHE[cache_key] = (signature, copy.deepcopy(payload))
    return payload
