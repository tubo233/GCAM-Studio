"""Disk-backed per-source-file index for policy, market and CCS-gate scans.

The B5 endpoints inspect the same XML files from several angles (catalogue
metadata, provincial policy events, market tombstones/standards, direct
consumer regions), and the B11 preflight asks whether any enabled component
carries a carbon policy.  Re-reading multi-GB inputs for each request, process
restart or sibling scenario is not acceptable.  This module stores only the
compact, JSON-like result of one scan per source file and section.

Keys and invalidation
---------------------
Every record carries a format version and the exact key used to produce it:
the canonical absolute path, ``st_size`` and ``st_mtime_ns``.  A changed file
therefore gets a new key and the stale record is rewritten on the next scan.
The record path is derived from the canonical path alone, so an edited file
reuses the same slot instead of accumulating dead entries.

The cache lives under ``<current data dir>/cache/policy-market-index/v<n>``.
It is computed lazily from the active ``PATHS`` singleton, so two data
directories never share records and a profile overlay is keyed by its real
physical file.

Failure and concurrency behavior
--------------------------------
* Reads of truncated/corrupt/older-version JSON are treated as misses and are
  rebuilt; a failed write only degrades to the in-process cache.
* Writes go to a uniquely named temporary file in the same directory and are
  published with :func:`os.replace`, so readers never see a half-written
  record.
* Section computation and publishing are serialized by ``_SCAN_LOCK``.
  Concurrent requests for the same file and section can reuse the published
  result. Market inventory may prepare a bounded set of independent XML
  inputs while the solver is idle. During a model job it scans synchronously
  and yields briefly between files.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import stat as stat_module
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable

FileKey = tuple[str, int, int]

# v4 added the B11 ``carbon_gate`` section and the B5-polish type/unit
# semantics.  v5 fills the verified MtC cap unit for the exact linked aliases
# ``CO2_CN`` / ``CO2_RW``; v4 records stored null there and must not be reused.
# v5 also invalidates the committed v3 cache.
FORMAT_VERSION = 5
_MEMORY_LIMIT = 1536

_MEMORY: "OrderedDict[tuple[str, str, int, int, str], Any]" = OrderedDict()
_RECORDS: "OrderedDict[tuple[str, str, int, int], dict[str, Any]]" = OrderedDict()
_RECORD_LIMIT = 512
_LOCK = threading.RLock()
_SCAN_LOCK = threading.RLock()
_STATS: dict[str, int] = {
    "disk_hits": 0,
    "disk_misses": 0,
    "computes": 0,
    "writes": 0,
    "write_errors": 0,
    "model_yields": 0,
}


class _Missing:
    pass


MISSING = _Missing()


# ---------------------------------------------------------------------------
# Section shape validation
#
# A record header can stay intact while one section is truncated to a list or
# otherwise damaged (for example an interrupted migration).  Every consumer
# calls ``.get`` on the values, so an unchecked list would crash the whole
# endpoint instead of rebuilding that one section.  These checks accept only
# the exact compact structures this module writes; anything else is a miss.
# ---------------------------------------------------------------------------

def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _is_identity_path(value: Any) -> bool:
    return (
        isinstance(value, list)
        and all(
            isinstance(part, (list, tuple))
            and len(part) == 3
            and all(isinstance(field, str) for field in part)
            for part in value
        )
    )


def _valid_catalogue(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    required = {
        "root": str, "type": str, "regions": list, "markets": list,
        "series": list, "declarations": list, "links": list, "years": list,
        "target_market": str, "target_type": str,
    }
    for name, kind in required.items():
        if not isinstance(value.get(name), kind):
            return False
    if value.get("first_tax_year") is not None and not isinstance(value["first_tax_year"], int):
        return False
    for market in value["markets"]:
        if not isinstance(market, dict) or not isinstance(market.get("name"), str):
            return False
    for group in value["series"]:
        if not isinstance(group, dict) or not isinstance(group.get("points"), list):
            return False
    return True


def _valid_probe(value: Any) -> bool:
    return (isinstance(value, dict) and isinstance(value.get("present"), bool)
            and _is_str_list(value.get("standards")))


def _valid_province(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    return (
        (value.get("socio") is None or isinstance(value.get("socio"), dict))
        and (value.get("target_tax_name") is None or isinstance(value.get("target_tax_name"), str))
        and isinstance(value.get("events"), list)
        and isinstance(value.get("kinds"), list)
        and isinstance(value.get("error"), str)
    )


def _valid_market_facts(value: Any) -> bool:
    if not isinstance(value, dict) or not _is_str_list(value.get("markets")):
        return False
    for field in ("deletes", "standards", "blocked"):
        paths = value.get(field)
        if not isinstance(paths, list) or not all(_is_identity_path(p) and p for p in paths):
            return False
    witnesses = value.get("witnesses")
    return isinstance(witnesses, dict) and all(
        name in value["markets"] and isinstance(entries, list) and all(
            isinstance(row, list) and len(row) == 3 and isinstance(row[0], str)
            and row[1] in ("CO2", "Non-CO2", "ctax-input") and _is_identity_path(row[2]) and row[2]
            for row in entries
        ) for name, entries in witnesses.items()
    )


# The B11 gate stores exactly one compact verdict per source file: a B5 policy
# type, ``absent`` (no policy element can exist), or ``uncertain`` (the file
# could not be screened/parsed).  Anything else is a damaged record and must be
# recomputed rather than interpreted.
_CARBON_GATE_STATES = frozenset({
    "absent", "uncertain", "other",
    "carbon_tax", "emission_cap", "net_zero", "target_finder",
    "uct", "ffict", "forcing_target", "linked_ghg", "provincial",
    "renewable_standard", "negative_emissions_budget",
})


def _valid_carbon_gate(value: Any) -> bool:
    return isinstance(value, str) and value in _CARBON_GATE_STATES


_SECTION_VALIDATORS: dict[str, Callable[[Any], bool]] = {
    "catalogue": _valid_catalogue,
    "policy_probe": _valid_probe,
    "province": _valid_province,
    "market_facts": _valid_market_facts,
    "carbon_gate": _valid_carbon_gate,
}


def section_is_valid(section: str, value: Any) -> bool:
    """Validate one persisted section; unknown sections are shape-checked only."""
    if value is MISSING:
        return False
    validator = _SECTION_VALIDATORS.get(section)
    if validator is not None:
        return validator(value)
    return True


# ---------------------------------------------------------------------------
# Paths and keys
# ---------------------------------------------------------------------------


def index_root() -> Path:
    # Imported lazily so tests and long-lived processes that swap the active
    # settings immediately use the new data directory.
    from ..config import PATHS

    return Path(PATHS.data) / "cache" / "policy-market-index" / f"v{FORMAT_VERSION}"


def canonical_path(path: str | Path) -> str:
    candidate = Path(path)
    try:
        candidate = candidate.resolve()
    except OSError:
        candidate = Path(os.path.abspath(str(candidate)))
    return os.path.normcase(os.path.abspath(str(candidate)))


def file_key(path: str | Path) -> FileKey | None:
    """Return ``(canonical path, size, st_mtime_ns)`` for a regular file."""
    candidate = Path(path)
    try:
        info = os.stat(candidate)
    except OSError:
        return None
    if not stat_module.S_ISREG(info.st_mode):
        return None
    return (canonical_path(candidate), info.st_size, info.st_mtime_ns)


def index_file(path: str | Path, canonical: str | None = None) -> Path:
    text = canonical or canonical_path(path)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:40]
    return index_root() / digest[:2] / f"{digest}.json"


# ---------------------------------------------------------------------------
# In-process shortcuts
# ---------------------------------------------------------------------------


def _memory_key(key: FileKey, section: str) -> tuple[str, str, int, int, str]:
    return (str(index_root()), key[0], key[1], key[2], section)


def _memory_get(key: FileKey, section: str) -> Any:
    with _LOCK:
        memory_key = _memory_key(key, section)
        value = _MEMORY.get(memory_key, MISSING)
        if value is not MISSING:
            _MEMORY.move_to_end(memory_key)
        return value


def _memory_put(key: FileKey, section: str, value: Any) -> None:
    with _LOCK:
        memory_key = _memory_key(key, section)
        _MEMORY[memory_key] = value
        _MEMORY.move_to_end(memory_key)
        while len(_MEMORY) > _MEMORY_LIMIT:
            _MEMORY.popitem(last=False)


def clear_memory_cache() -> None:
    with _LOCK:
        _MEMORY.clear()
        _RECORDS.clear()


def clear_memory_section(section: str) -> None:
    """Drop one section from the in-process shortcuts; disk records stay."""
    with _LOCK:
        for key in [key for key in _MEMORY if key[4] == section]:
            del _MEMORY[key]
        for key in [key for key in _RECORDS if section in (_RECORDS[key].get("sections") or {})]:
            del _RECORDS[key]


def stats() -> dict[str, int]:
    with _LOCK:
        return dict(_STATS)


def reset_stats() -> None:
    with _LOCK:
        for name in _STATS:
            _STATS[name] = 0


# ---------------------------------------------------------------------------
# Model-aware scanning cadence
# ---------------------------------------------------------------------------


def model_running() -> bool:
    """True when a GCAM run job is queued/running; failures mean "no"."""
    try:
        from . import jobs

        manager = getattr(jobs, "MANAGER", None)
        active = manager.active_job() if manager is not None else None
        if active is None or active.status not in ("queued", "running"):
            return False
        kind = str(getattr(active, "kind", "") or "").casefold()
        title = str(getattr(active, "title", "") or "")
        return kind == "run" or kind.startswith("target") or "GCAM" in title or "运行" in title
    except Exception:
        return False


def _yield_to_model() -> None:
    """Give the solver a short pause between file scans; never lower priority."""
    if not model_running():
        return
    with _LOCK:
        _STATS["model_yields"] += 1
    time.sleep(0.002)


# ---------------------------------------------------------------------------
# Record I/O
# ---------------------------------------------------------------------------


def _record_key(key: FileKey) -> tuple[str, str, int, int]:
    return (str(index_root()), key[0], key[1], key[2])


def _record_memory_get(key: FileKey) -> dict[str, Any] | None:
    with _LOCK:
        record_key = _record_key(key)
        record = _RECORDS.get(record_key)
        if record is not None:
            _RECORDS.move_to_end(record_key)
        return record


def _record_memory_put(key: FileKey, record: dict[str, Any]) -> None:
    with _LOCK:
        _RECORDS[_record_key(key)] = record
        _RECORDS.move_to_end(_record_key(key))
        while len(_RECORDS) > _RECORD_LIMIT:
            _RECORDS.popitem(last=False)


def _read_record(path: Path, key: FileKey) -> dict[str, Any]:
    cached = _record_memory_get(key)
    if cached is not None:
        return cached
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        with _LOCK:
            _STATS["disk_misses"] += 1
        return {}
    if (
        not isinstance(data, dict)
        or data.get("version") != FORMAT_VERSION
        or data.get("path") != key[0]
        or data.get("size") != key[1]
        or data.get("mtime_ns") != key[2]
        or not isinstance(data.get("sections"), dict)
    ):
        with _LOCK:
            _STATS["disk_misses"] += 1
        return {}
    with _LOCK:
        _STATS["disk_hits"] += 1
    _record_memory_put(key, data)
    return data


def _publish(tmp: Path, path: Path) -> None:
    """Publish an atomically renamed record, tolerating a briefly open reader."""
    last: Exception | None = None
    for _attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:  # Windows: destination is being read
            last = exc
            time.sleep(0.02)
    assert last is not None
    raise last


def _write_record(path: Path, key: FileKey, sections: dict[str, Any]) -> None:
    payload = {
        "version": FORMAT_VERSION,
        "path": key[0],
        "size": key[1],
        "mtime_ns": key[2],
        "sections": sections,
    }
    tmp: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        with tmp.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
            stream.flush()
        _publish(tmp, path)
        with _LOCK:
            _STATS["writes"] += 1
        _record_memory_put(key, payload)
    except (OSError, TypeError, ValueError):
        with _LOCK:
            _STATS["write_errors"] += 1
    finally:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def has_section(path: Path, section: str, key: FileKey) -> bool:
    """Check availability before scheduling independent preparation work."""
    if _memory_get(key, section) is not MISSING:
        return True
    record = _read_record(index_file(path, key[0]), key)
    value = record.get("sections", {}).get(section, MISSING)
    if not section_is_valid(section, value):
        return False
    _memory_put(key, section, value)
    return True


def get_section(path: str | Path, section: str, compute: Callable[[Path], Any], *,
                accept: Callable[[Any], bool] | None = None,
                key: FileKey | None = None, copy_result: bool = True) -> Any:
    """Return a section, optionally checking scenario-dependent evidence.

    Callers using ``copy_result=False`` must keep the returned value read-only.
    """
    source = Path(path)
    key = key or file_key(source)
    if key is None:
        with _SCAN_LOCK:
            value = compute(source)
        _yield_to_model()
        return value

    def usable(value):
        return value is not MISSING and (accept is None or accept(value))

    def result(value):
        return copy.deepcopy(value) if copy_result else value

    cached = _memory_get(key, section)
    if usable(cached):
        return result(cached)

    # A cache miss reads each file record once. This lock also bounds actual
    # scanning to one source at a time across simultaneous endpoint requests.
    record_path = index_file(source, key[0])
    with _SCAN_LOCK:
        cached = _memory_get(key, section)
        if usable(cached):
            return result(cached)
        record = _read_record(record_path, key)
        sections = dict(record.get("sections") or {})
        value = sections.get(section, MISSING)
        if not section_is_valid(section, value) or not usable(value):
            with _LOCK:
                _STATS["computes"] += 1
            value = compute(source)
            sections[section] = value
            _write_record(record_path, key, sections)
            scanned = True
        else:
            scanned = False
        _memory_put(key, section, value)
    if scanned:
        _yield_to_model()
    return result(value)
