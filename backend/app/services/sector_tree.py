"""Chinese sector tree built from the current effective XML components."""

from __future__ import annotations

from functools import lru_cache
import re
from pathlib import Path

from lxml import etree

from . import parameter_editor

_FIELD_SET = set(parameter_editor.PARAMETER_FIELDS)
_SCAN_TAGS = (
    "supplysector",
    "pass-through-sector",
    "subsector",
    "stub-technology",
    "technology",
    "resource",
    "subresource",
    *parameter_editor.PARAMETER_FIELDS,
)


def _norm(value: str) -> str:
    return re.sub(r"[\s_\-/]+", " ", str(value).casefold()).strip()


def _names(record: dict) -> list[str]:
    return [
        _norm(record[key])
        for key in (
            "supplysector",
            "subsector",
            "technology",
            "resource",
            "subresource",
            "sector",
        )
        if record.get(key)
    ]


def _tokens(record: dict) -> set[str]:
    return {token for name in _names(record) for token in name.split() if token}


def _top(record: dict) -> list[str]:
    return [
        _norm(record[key])
        for key in ("supplysector", "sector")
        if record.get(key)
    ]


def _has_part(record: dict, *parts: str) -> bool:
    return any(part in name for name in _names(record) for part in parts)


def _has_token(record: dict, *words: str) -> bool:
    return any(word in _tokens(record) for word in words)


def _top_part(record: dict, *parts: str) -> bool:
    return any(part in name for name in _top(record) for part in parts)


def _top_token(record: dict, *words: str) -> bool:
    return any(
        word in token
        for name in _top(record)
        for token in name.split()
        for word in words
    )


# GCAM China splits electricity into load-segment supply sectors. A sector
# literally named "coal" is a fuel/resource, not necessarily coal power, so the
# sector type has to carry the electricity context.
_GENERATION_SECTORS = {
    "electricity",
    "electricity generation",
    "electric power",
    "elec",
    "base load generation",
    "intermediate load generation",
    "peak load generation",
    "base load",
    "intermediate load",
    "peak load",
}


def _is_generation_sector(name: str) -> bool:
    return (
        name in _GENERATION_SECTORS
        or "electric" in name
        or "elec" in name
        or name.endswith("load generation")
    )


def _is_electricity(record: dict) -> bool:
    return any(_is_generation_sector(name) for name in _top(record))


def _is_transport(record: dict) -> bool:
    return _top_part(record, "trn", "transport")


def _is_passenger(record: dict) -> bool:
    return _is_transport(record) and _has_part(record, "pass")


def _is_freight(record: dict) -> bool:
    return _is_transport(record) and _has_part(record, "freight", "goods")


def _is_building(record: dict) -> bool:
    return _top_part(record, "resid", "comm", "building")


def _has_context(record: dict) -> bool:
    return any(
        record.get(key)
        for key in ("supplysector", "subsector", "resource", "subresource", "sector")
    )


def _is_resource(record: dict) -> bool:
    return bool(record.get("resource") or record.get("subresource")) or _top_part(
        record, "resource"
    )


def _is_csp(record: dict) -> bool:
    return (
        _has_token(record, "csp", "trough", "tower")
        or _has_part(record, "concentrat")
        or (_has_token(record, "solar") and _has_token(record, "thermal"))
    )


_INDUSTRY_WORDS = (
    "iron",
    "steel",
    "cement",
    "chemical",
    "petrochemical",
    "alumin",
    "paper",
    "pulp",
    "food",
    "beverage",
    "tobacco",
    "fertilizer",
    "ammonia",
    "nonroad",
    "non road",
    "off road",
    "offroad",
)


def _is_industry(record: dict) -> bool:
    return _top_part(record, "industr", "manufactur") or (
        _has_context(record) and _has_part(record, *_INDUSTRY_WORDS)
    )


def _industry_rule(*parts: str):
    def match(record: dict) -> bool:
        return _is_industry(record) and _has_part(record, *parts)

    return match


def _other_industry(record: dict) -> bool:
    return (
        _is_industry(record)
        and not _has_part(record, *_INDUSTRY_WORDS)
        and bool(record.get("sector") or record.get("subsector") or record.get("technology"))
    )


TREE = (
    (
        "electricity",
        "电力",
        (
            ("coal", "煤电", lambda r: _is_electricity(r) and _has_token(r, "coal")),
            (
                "gas",
                "气电",
                lambda r: _is_electricity(r)
                and _has_token(r, "gas", "ngcc")
                and not _has_token(r, "coal", "oil"),
            ),
            ("oil", "油电", lambda r: _is_electricity(r) and _has_token(r, "oil")),
            ("nuclear", "核电", lambda r: _is_electricity(r) and _has_token(r, "nuclear")),
            ("hydro", "水电", lambda r: _is_electricity(r) and _has_token(r, "hydro")),
            ("wind", "风电", lambda r: _is_electricity(r) and _has_token(r, "wind")),
            (
                "solar_pv",
                "光伏",
                lambda r: _is_electricity(r)
                and _has_token(r, "solar", "pv", "photovoltaic")
                and not _is_csp(r),
            ),
            ("solar_csp", "光热", lambda r: _is_electricity(r) and _is_csp(r)),
            (
                "biomass",
                "生物质",
                lambda r: _is_electricity(r)
                and _has_token(r, "biomass", "bioenergy", "bio"),
            ),
            (
                "geothermal",
                "地热",
                lambda r: _is_electricity(r) and _has_token(r, "geothermal", "geo"),
            ),
            (
                "storage_grid",
                "储能与输配",
                lambda r: _is_electricity(r)
                and _has_token(
                    r,
                    "storage",
                    "battery",
                    "transmission",
                    "distribution",
                    "grid",
                    "td",
                ),
            ),
        ),
    ),
    (
        "buildings",
        "建筑",
        (
            ("residential", "住宅", lambda r: _is_building(r) and _has_part(r, "resid", "household", "dwelling")),
            ("commercial", "商业", lambda r: _is_building(r) and _has_part(r, "comm")),
            ("heating", "采暖", lambda r: _is_building(r) and _has_part(r, "heat")),
            ("cooling", "制冷", lambda r: _is_building(r) and _has_part(r, "cool")),
            (
                "hot_water_cooking",
                "热水炊事",
                lambda r: _is_building(r)
                and (
                    _has_part(r, "hot water", "hotwater", "water heating")
                    or _has_token(r, "cooking", "cook")
                ),
            ),
            ("lighting", "照明", lambda r: _is_building(r) and _has_part(r, "light")),
            (
                "appliances",
                "电器",
                lambda r: _is_building(r)
                and _has_part(r, "appliance", "plug load", "electric equipment"),
            ),
        ),
    ),
    (
        "transport",
        "交通",
        (
            ("passenger", "客运", _is_passenger),
            ("freight", "货运", _is_freight),
            (
                "passenger_light_duty",
                "轻型车",
                lambda r: _is_passenger(r)
                and _has_part(r, "ldv", "light duty", "lightduty", "car"),
            ),
            ("passenger_bus", "大巴", lambda r: _is_passenger(r) and _has_token(r, "bus")),
            ("passenger_rail", "铁路", lambda r: _is_passenger(r) and _has_token(r, "rail")),
            (
                "passenger_air",
                "航空",
                lambda r: _is_passenger(r) and _has_part(r, "air", "aviation"),
            ),
            (
                "passenger_three_wheel",
                "三轮",
                lambda r: _is_passenger(r)
                and _has_part(r, "three wheel", "threewheel", "3 wheel")
                or _is_passenger(r) and _has_token(r, "3w"),
            ),
            (
                "freight_truck",
                "卡车",
                lambda r: _is_freight(r)
                and _has_part(r, "truck", "heavy duty", "road freight"),
            ),
            ("freight_rail", "铁路", lambda r: _is_freight(r) and _has_token(r, "rail")),
            (
                "freight_ship",
                "船舶",
                lambda r: _is_freight(r)
                and _has_part(r, "ship", "navigation"),
            ),
        ),
    ),
    (
        "industry",
        "工业",
        (
            ("iron_steel", "钢铁", _industry_rule("iron", "steel")),
            ("cement", "水泥", _industry_rule("cement")),
            ("chemicals", "化工", _industry_rule("chemical", "petrochemical")),
            ("aluminum", "铝", _industry_rule("alumin")),
            ("paper", "造纸", _industry_rule("paper", "pulp")),
            ("food_processing", "食品加工", _industry_rule("food", "beverage", "tobacco")),
            ("fertilizer", "化肥", _industry_rule("fertilizer", "ammonia")),
            (
                "other_industry",
                "其他工业",
                _other_industry,
            ),
            (
                "nonroad",
                "非道路",
                _industry_rule("nonroad", "non road", "off road", "offroad"),
            ),
        ),
    ),
    (
        "hydrogen",
        "氢能",
        (
            (
                "hydrogen",
                "氢能",
                lambda r: _has_context(r)
                and (_has_part(r, "hydrogen") or _has_token(r, "h2")),
            ),
        ),
    ),
    (
        "liquid_fuels",
        "液体燃料与炼油",
        (
            (
                "refining",
                "液体燃料与炼油",
                lambda r: _top_part(r, "refin", "liquid", "biofuel"),
            ),
        ),
    ),
    (
        "gas",
        "燃气",
        (
            (
                "gas",
                "燃气",
                lambda r: _top_token(r, "gas") and not _is_electricity(r),
            ),
        ),
    ),
    (
        "heat",
        "热力",
        (
            (
                "heat",
                "热力",
                lambda r: _top_token(r, "heat") and not _is_building(r),
            ),
        ),
    ),
    (
        "primary_energy",
        "一次能源资源",
        (
            ("coal", "煤", lambda r: _is_resource(r) and _has_token(r, "coal")),
            ("oil", "油", lambda r: _is_resource(r) and _has_token(r, "oil", "crude")),
            ("gas", "气", lambda r: _is_resource(r) and _has_token(r, "gas")),
            ("uranium", "铀", lambda r: _is_resource(r) and _has_token(r, "uranium")),
            ("wind", "风", lambda r: _is_resource(r) and _has_token(r, "wind")),
            (
                "solar",
                "光",
                lambda r: _is_resource(r)
                and _has_token(r, "solar", "pv", "photovoltaic"),
            ),
            ("hydro", "水", lambda r: _is_resource(r) and _has_token(r, "hydro")),
            (
                "biomass",
                "生物质",
                lambda r: _is_resource(r)
                and _has_token(r, "biomass", "bioenergy", "bio"),
            ),
        ),
    ),
    (
        "ccs",
        "碳捕集与封存",
        (
            (
                "ccs",
                "碳捕集与封存",
                lambda r: _has_context(r)
                and _has_part(
                    r,
                    "ccs",
                    "carbon capture",
                    "carbon storage",
                    "co2 storage",
                    "sequestration",
                ),
            ),
        ),
    ),
    (
        "agriculture_land",
        "农业与土地",
        (
            (
                "agriculture_land",
                "农业与土地",
                lambda r: _has_context(r)
                and (
                    _has_part(
                        r, "agricultur", "aglu", "forest", "crop", "pasture", "livestock"
                    )
                    or _has_token(r, "land")
                ),
            ),
        ),
    ),
    (
        "water",
        "水资源",
        (
            (
                "water",
                "水资源",
                lambda r: _has_context(r)
                and _has_part(r, "water")
                and not _is_electricity(r),
            ),
        ),
    ),
    (
        "nonco2_emissions",
        "非 CO2 排放",
        (
            (
                "nonco2_emissions",
                "非 CO2 排放",
                lambda r: _has_context(r)
                and (
                    _has_part(
                        r,
                        "emission",
                        "nonco2",
                        "non co2",
                        "methane",
                        "nitrous",
                        "fluorinated",
                        "so2",
                        "nox",
                    )
                    or _has_token(r, "ch4", "n2o")
                ),
            ),
        ),
    ),
)


def _context_field(tag: str) -> str:
    local = tag.rsplit("}", 1)[-1]
    if "supplysector" in local or local.endswith("pass-through-sector"):
        return "supplysector"
    if "subsector" in local:
        return "subsector"
    if "technology" in local:
        return "technology"
    if "resource" in local:
        return "subresource" if "subresource" in local else "resource"
    if "sector" in local:
        return "sector"
    return ""


@lru_cache(maxsize=8192)
def _may_contain_sector(path_text: str, size: int, stamp: int) -> bool:
    import mmap

    if not size:
        return False
    with (
        Path(path_text).open("rb") as stream,
        mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data,
    ):
        return any(data.find(b"<" + tag.encode()) >= 0 for tag in _SCAN_TAGS)


@lru_cache(maxsize=1024)
def _scan(path_text: str, size: int, stamp: int) -> tuple[dict, ...]:
    records: dict[tuple, dict] = {}
    context: dict[str, str] = {}
    undo: list = []

    def record() -> dict:
        key = tuple(
            context.get(name)
            for name in (
                "supplysector",
                "subsector",
                "technology",
                "resource",
                "subresource",
                "sector",
            )
        )
        entry = records.get(key)
        if entry is None:
            entry = {"fields": set(), "rows": 0}
            records[key] = entry
        return entry

    parser = etree.iterparse(
        path_text,
        events=("start", "end"),
        no_network=True,
        resolve_entities=False,
        huge_tree=True,
    )
    for event, element in parser:
        tag = element.tag
        if not isinstance(tag, str):
            continue
        if event == "start":
            undo.append(None)
            name = element.get("name")
            if name:
                field_name = _context_field(tag)
                if field_name:
                    undo.append((field_name, context.get(field_name)))
                    context[field_name] = name
                    record()
            continue
        value = (element.text or "").strip()
        has_element_child = any(
            isinstance(child.tag, str) for child in element
        )
        if value and not has_element_child:
            entry = record()
            entry["rows"] += 1
            if tag in _FIELD_SET:
                entry["fields"].add(tag)
        while undo and undo[-1] is not None:
            field_name, old = undo.pop()
            if old is None:
                context.pop(field_name, None)
            else:
                context[field_name] = old
        if undo:
            undo.pop()
        element.clear()
        parent = element.getparent()
        if parent is not None:
            while element.getprevious() is not None:
                del parent[0]

    return tuple(
        {
            "supplysector": key[0],
            "subsector": key[1],
            "technology": key[2],
            "resource": key[3],
            "subresource": key[4],
            "sector": key[5],
            "fields": frozenset(entry["fields"]),
            "rows": entry["rows"],
        }
        for key, entry in records.items()
    )


@lru_cache(maxsize=1024)
def _file_metrics(path_text: str, size: int, stamp: int) -> dict:
    """Per-leaf metrics for one file version, reused across tree requests."""
    try:
        if not _may_contain_sector(path_text, size, stamp):
            return {}
        records = _scan(path_text, size, stamp)
    except (etree.XMLSyntaxError, OSError, ValueError):
        return {}
    result: dict[str, dict] = {}
    for group_id, _, children in TREE:
        for leaf_id, _, rule in children:
            supplysectors: set[str] = set()
            subsectors: set[str] = set()
            fields: set[str] = set()
            technologies: set[tuple] = set()
            rows = 0
            matched = False
            for entry in records:
                # Delete markers and other empty context nodes carry no data.
                if entry["rows"] <= 0 or not rule(entry):
                    continue
                matched = True
                if entry["supplysector"]:
                    supplysectors.add(entry["supplysector"])
                if entry["subsector"]:
                    subsectors.add(entry["subsector"])
                if entry["technology"]:
                    technologies.add(
                        (
                            entry["supplysector"],
                            entry["subsector"],
                            entry["resource"],
                            entry["subresource"],
                            entry["technology"],
                        )
                    )
                fields.update(entry["fields"])
                rows += entry["rows"]
            if matched:
                result[f"{group_id}/{leaf_id}"] = {
                    "supplysectors": tuple(sorted(supplysectors)),
                    "subsectors": tuple(sorted(subsectors)),
                    "fields": frozenset(fields),
                    "technologies": tuple(sorted(technologies, key=repr)),
                    "rows": rows,
                }
    return result


def _empty_metrics() -> dict:
    return {
        "supplysectors": [],
        "subsectors": [],
        "sources": [],
        "fields": [],
        "technologies": 0,
        "rows": 0,
    }


def sectors(pid: str) -> list[dict]:
    paths = parameter_editor.sources(pid)
    aggregated: dict[str, dict] = {}
    for key, path in paths.items():
        if not path.is_file():
            continue
        try:
            stat = path.stat()
            per_leaf = _file_metrics(str(path), stat.st_size, stat.st_mtime_ns)
        except OSError:
            continue
        for node_id, metrics in per_leaf.items():
            entry = aggregated.setdefault(
                node_id,
                {
                    "supplysectors": set(),
                    "subsectors": set(),
                    "fields": set(),
                    "technologies": set(),
                    "rows": 0,
                    "sources": set(),
                },
            )
            entry["supplysectors"].update(metrics["supplysectors"])
            entry["subsectors"].update(metrics["subsectors"])
            entry["fields"].update(metrics["fields"])
            entry["technologies"].update(metrics["technologies"])
            entry["rows"] += metrics["rows"]
            entry["sources"].add(key)

    nodes = []
    for group_id, group_label, children in TREE:
        leaf_nodes = []
        for leaf_id, leaf_label, _rule in children:
            node_id = f"{group_id}/{leaf_id}"
            entry = aggregated.get(node_id)
            if entry is None:
                metrics = _empty_metrics()
            else:
                metrics = {
                    "supplysectors": sorted(entry["supplysectors"]),
                    "subsectors": sorted(entry["subsectors"]),
                    "sources": sorted(entry["sources"]),
                    "fields": [
                        field
                        for field in parameter_editor.PARAMETER_FIELDS
                        if field in entry["fields"]
                    ],
                    "technologies": len(entry["technologies"]),
                    "rows": entry["rows"],
                }
            leaf_nodes.append(
                {"id": node_id, "label": leaf_label, **metrics}
            )
        nodes.append(
            {"id": group_id, "label": group_label, "children": leaf_nodes}
        )
    return nodes
