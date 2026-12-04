"""Chinese sector tree built from the current effective XML components."""

from __future__ import annotations

from functools import lru_cache
import re
import threading
from pathlib import Path

from lxml import etree

from . import parameter_editor, sector_summary

_CAMEL_BOUNDARY = re.compile(
    r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])"
)
_PART_SPLIT = re.compile(r"[\s_\-/.,;:()\[\]{}]+")


@lru_cache(maxsize=32768)
def _norm(value: str) -> str:
    text = _CAMEL_BOUNDARY.sub(" ", str(value))
    return " ".join(
        part for part in _PART_SPLIT.split(text.casefold()) if part
    )


def _names(record: dict) -> list[str]:
    if isinstance(record, _RuleRecord):
        return record.names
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
    if isinstance(record, _RuleRecord):
        return record.tokens
    return {token for name in _names(record) for token in name.split() if token}


def _top(record: dict) -> list[str]:
    if isinstance(record, _RuleRecord):
        return record.top
    return [
        _norm(record[key])
        for key in ("supplysector", "sector")
        if record.get(key)
    ]


def _top_tokens(record: dict) -> set[str]:
    if isinstance(record, _RuleRecord):
        return record.top_tokens
    return {token for name in _top(record) for token in name.split() if token}


def _has_phrase(record: dict, *phrases: str) -> bool:
    return any(
        f" {phrase} " in f" {name} "
        for name in _names(record)
        for phrase in phrases
    )


def _has_token(record: dict, *words: str) -> bool:
    return not _tokens(record).isdisjoint(words)


def _top_token(record: dict, *words: str) -> bool:
    return not _top_tokens(record).isdisjoint(words)


def _has_prefix(record: dict, *prefixes: str) -> bool:
    return any(
        token.startswith(prefix)
        for token in _tokens(record)
        for prefix in prefixes
    )


def _top_has_prefix(record: dict, *prefixes: str) -> bool:
    return any(
        token.startswith(prefix)
        for token in _top_tokens(record)
        for prefix in prefixes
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
    "intermediate generation",
    "subpeak generation",
    "peak generation",
    "base load",
    "intermediate load",
    "peak load",
}


@lru_cache(maxsize=32768)
def _is_generation_sector(name: str) -> bool:
    if name in _GENERATION_SECTORS or name.endswith("load generation"):
        return True
    tokens = set(name.split())
    if tokens & {"electric", "electricity"}:
        return True
    # water_td_elec_* is water transmission for electricity, not a generation
    # or grid sector; the "elec" token alone must not pull basins into 电力.
    return "elec" in tokens and not tokens & {"water", "td"}


def _is_electricity(record: dict) -> bool:
    return any(_is_generation_sector(name) for name in _top(record))


def _is_transport(record: dict) -> bool:
    return _top_token(record, "trn", "transport", "transportation")


def _is_passenger(record: dict) -> bool:
    return _is_transport(record) and _has_token(
        record, "pass", "passenger", "passengers"
    )


def _is_freight(record: dict) -> bool:
    return _is_transport(record) and _has_token(record, "freight", "goods")


def _is_building(record: dict) -> bool:
    return _top_token(
        record,
        "resid",
        "residential",
        "comm",
        "commercial",
        "building",
        "buildings",
    )


def _has_context(record: dict) -> bool:
    return any(
        record.get(key)
        for key in ("supplysector", "subsector", "resource", "subresource", "sector")
    )


def _is_resource(record: dict) -> bool:
    return bool(record.get("resource") or record.get("subresource")) or _top_token(
        record, "resource", "resources"
    )


def _is_csp(record: dict) -> bool:
    return (
        _has_token(record, "csp", "trough", "tower")
        or _has_prefix(record, "concentrat")
        or (_has_token(record, "solar") and _has_token(record, "thermal"))
    )


_INDUSTRY_TOKENS = (
    "iron",
    "steel",
    "steels",
    "cement",
    "cements",
    "chemical",
    "chemicals",
    "petrochemical",
    "petrochemicals",
    "aluminum",
    "aluminium",
    "alumina",
    "paper",
    "papers",
    "pulp",
    "woodpulp",
    "food",
    "foods",
    "beverage",
    "beverages",
    "tobacco",
    "fertilizer",
    "fertilizers",
    "fertiliser",
    "fertilisers",
    "ammonia",
    "nonroad",
    "offroad",
)
_INDUSTRY_PHRASES = ("non road", "off road")


def _has_industry_word(record: dict) -> bool:
    return _has_token(record, *_INDUSTRY_TOKENS) or _has_phrase(
        record, *_INDUSTRY_PHRASES
    )


def _is_trade(record: dict) -> bool:
    """Trade sectors are neither industry, hydrogen nor a basin resource."""
    return _top_token(
        record, "trade", "traded", "import", "imports", "export", "exports"
    ) and not _top_has_prefix(record, "industr", "manufactur")


def _is_industry(record: dict) -> bool:
    if _is_trade(record):
        return False
    return _top_has_prefix(record, "industr", "manufactur") or (
        _has_context(record) and _has_industry_word(record)
    )


def _industry_rule(*words: str):
    def match(record: dict) -> bool:
        return _is_industry(record) and _has_token(record, *words)

    return match


# GCAM China's Off_road file adds a "mobile" subsector to the agricultural,
# mining and construction energy-use sectors.  That subsector appears nowhere
# else in the model XML, so it is the structural signal for non-road machinery.
_NONROAD_TOPS = ("agricultural", "mining", "construction")


def _nonroad_rule(record: dict) -> bool:
    if _is_industry(record) and (
        _has_token(record, "nonroad", "offroad")
        or _has_phrase(record, *_INDUSTRY_PHRASES)
    ):
        return True
    return (
        _has_context(record)
        and _has_token(record, "mobile")
        and _top_token(record, *_NONROAD_TOPS)
        and not _is_transport(record)
    )


def _other_industry(record: dict) -> bool:
    return (
        _is_industry(record)
        and not _has_industry_word(record)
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
            (
                "oil",
                "油电",
                lambda r: _is_electricity(r)
                and (
                    _has_token(r, "oil")
                    # GCAM China models oil-fired generation as the
                    # "refined liquids" subsector of the load-segment sectors.
                    or _has_phrase(r, "refined liquids", "refined liquid")
                ),
            ),
            ("nuclear", "核电", lambda r: _is_electricity(r) and _has_token(r, "nuclear")),
            (
                "hydro",
                "水电",
                lambda r: _is_electricity(r)
                and _has_token(r, "hydro", "hydroelectric", "hydroelectricity"),
            ),
            ("wind", "风电", lambda r: _is_electricity(r) and _has_token(r, "wind")),
            (
                "solar_pv",
                "光伏",
                lambda r: _is_electricity(r)
                and _has_token(
                    r, "solar", "pv", "photovoltaic", "photovoltaics"
                )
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
                    "batteries",
                    "transmission",
                    "distribution",
                    "grid",
                    "grids",
                    "td",
                ),
            ),
        ),
    ),
    (
        "buildings",
        "建筑",
        (
            (
                "residential",
                "住宅",
                lambda r: _is_building(r)
                and _has_token(
                    r, "resid", "residential", "household", "households", "dwelling", "dwellings"
                ),
            ),
            (
                "commercial",
                "商业",
                lambda r: _is_building(r) and _has_token(r, "comm", "commercial"),
            ),
            (
                "heating",
                "采暖",
                lambda r: _is_building(r) and _has_token(r, "heat", "heating"),
            ),
            (
                "cooling",
                "制冷",
                lambda r: _is_building(r) and _has_token(r, "cool", "cooling"),
            ),
            (
                "hot_water_cooking",
                "热水炊事",
                lambda r: _is_building(r)
                and (
                    _has_phrase(r, "hot water", "water heating")
                    or _has_token(r, "hotwater", "cooking", "cook")
                ),
            ),
            (
                "lighting",
                "照明",
                lambda r: _is_building(r) and _has_token(r, "light", "lighting"),
            ),
            (
                "appliances",
                "电器",
                lambda r: _is_building(r)
                and (
                    _has_token(r, "appliance", "appliances")
                    or _has_phrase(r, "plug load", "electric equipment")
                ),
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
                and (
                    _has_token(r, "ldv", "lightduty", "car", "cars")
                    or _has_phrase(r, "light duty")
                ),
            ),
            ("passenger_bus", "大巴", lambda r: _is_passenger(r) and _has_token(r, "bus", "buses")),
            ("passenger_rail", "铁路", lambda r: _is_passenger(r) and _has_token(r, "rail", "railway", "railways")),
            (
                "passenger_air",
                "航空",
                lambda r: _is_passenger(r) and _has_token(r, "air", "aviation"),
            ),
            (
                "passenger_three_wheel",
                "三轮",
                lambda r: _is_passenger(r)
                and (
                    _has_phrase(r, "three wheel", "3 wheel", "threewheel")
                    or _has_token(r, "3w")
                ),
            ),
            (
                "freight_truck",
                "卡车",
                lambda r: _is_freight(r)
                and (
                    _has_token(r, "truck", "trucks")
                    or _has_phrase(r, "heavy duty", "road freight")
                ),
            ),
            ("freight_rail", "铁路", lambda r: _is_freight(r) and _has_token(r, "rail", "railway", "railways")),
            (
                "freight_ship",
                "船舶",
                lambda r: _is_freight(r)
                and _has_token(r, "ship", "ships", "shipping", "navigation"),
            ),
        ),
    ),
    (
        "industry",
        "工业",
        (
            ("iron_steel", "钢铁", _industry_rule("iron", "steel", "steels")),
            ("cement", "水泥", _industry_rule("cement", "cements")),
            (
                "chemicals",
                "化工",
                _industry_rule(
                    "chemical", "chemicals", "petrochemical", "petrochemicals"
                ),
            ),
            (
                "aluminum",
                "铝",
                _industry_rule("aluminum", "aluminium", "alumina"),
            ),
            ("paper", "造纸", _industry_rule("paper", "papers", "pulp", "woodpulp")),
            (
                "food_processing",
                "食品加工",
                _industry_rule("food", "foods", "beverage", "beverages", "tobacco"),
            ),
            (
                "fertilizer",
                "化肥",
                _industry_rule(
                    "fertilizer",
                    "fertilizers",
                    "fertiliser",
                    "fertilisers",
                    "ammonia",
                ),
            ),
            (
                "other_industry",
                "其他工业",
                _other_industry,
            ),
            ("nonroad", "非道路", _nonroad_rule),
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
                and not _is_trade(r)
                and _has_token(r, "hydrogen", "h2"),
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
                lambda r: _top_has_prefix(r, "refin")
                or _top_token(r, "liquid", "liquids", "biofuel", "biofuels"),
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
                and _has_token(
                    r, "solar", "pv", "photovoltaic", "photovoltaics"
                ),
            ),
            (
                "hydro",
                "水",
                lambda r: _is_resource(r)
                and _has_token(r, "hydro", "hydroelectric", "hydroelectricity"),
            ),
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
                and (
                    _has_token(r, "ccs", "sequestration")
                    or _has_phrase(
                        r, "carbon capture", "carbon storage", "co2 storage"
                    )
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
                    _has_prefix(r, "agricultur")
                    or _has_token(
                        r,
                        "aglu",
                        "forest",
                        "forests",
                        "crop",
                        "crops",
                        "fibercrop",
                        "misccrop",
                        "oilcrop",
                        "sugarcrop",
                        "wheat",
                        "corn",
                        "rice",
                        "soybean",
                        "tuber",
                        "fodder",
                        "foddergrass",
                        "fodderherb",
                        "residue",
                        "residues",
                        "pasture",
                        "pastures",
                        "livestock",
                        "beef",
                        "dairy",
                        "pork",
                        "poultry",
                        "sheep",
                        "goat",
                    )
                    or _has_token(r, "land", "lands")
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
                and not _is_trade(r)
                and _has_token(r, "water", "waters")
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
                    _has_token(
                        r,
                        "emission",
                        "emissions",
                        "nonco2",
                        "methane",
                        "nitrous",
                        "fluorinated",
                        "so2",
                        "nox",
                        "ch4",
                        "n2o",
                    )
                    or _has_phrase(r, "non co2")
                ),
            ),
        ),
    ),
)


# Bump when any rule above changes; persisted per-file metrics are keyed by it.
RULES_VERSION = "b4-sector-rules-v4"
_CONTEXT_KEYS = (
    "supplysector",
    "subsector",
    "technology",
    "resource",
    "subresource",
    "sector",
)


class _RuleRecord(dict):
    """Reuse normalized names across every rule for this context."""

    def __init__(self, values: tuple) -> None:
        super().__init__(zip(_CONTEXT_KEYS, values))
        self.names = [_norm(name) for name in values if name]
        self.top = [_norm(name) for name in (values[0], values[-1]) if name]
        self.tokens = {token for name in self.names for token in name.split()}
        self.top_tokens = {token for name in self.top for token in name.split()}


@lru_cache(maxsize=262144)
def _leaf_matches(values: tuple) -> tuple[str, ...]:
    """Rule results depend only on the six context names, not on rows/fields."""
    record = _RuleRecord(values)
    return tuple(
        f"{group_id}/{leaf_id}"
        for group_id, _, children in TREE
        for leaf_id, _, rule in children
        if rule(record)
    )


def _build_metrics(records: tuple[dict, ...]) -> dict[str, dict]:
    aggregated: dict[str, dict] = {}
    for entry in records:
        # Delete markers and other empty context nodes carry no data.
        rows = entry["rows"]
        if rows <= 0:
            continue
        key = (
            entry["supplysector"],
            entry["subsector"],
            entry["technology"],
            entry["resource"],
            entry["subresource"],
            entry["sector"],
        )
        for node_id in _leaf_matches(key):
            target = aggregated.get(node_id)
            if target is None:
                target = aggregated[node_id] = {
                    "supplysectors": set(),
                    "subsectors": set(),
                    "fields": set(),
                    "technologies": set(),
                    "rows": 0,
                }
            if entry["supplysector"]:
                target["supplysectors"].add(entry["supplysector"])
            if entry["subsector"]:
                target["subsectors"].add(entry["subsector"])
            if entry["technology"]:
                target["technologies"].add(
                    (
                        entry["supplysector"],
                        entry["subsector"],
                        entry["resource"],
                        entry["subresource"],
                        entry["technology"],
                    )
                )
            target["fields"].update(entry["fields"])
            target["rows"] += rows
    return {
        node_id: {
            "supplysectors": tuple(sorted(target["supplysectors"])),
            "subsectors": tuple(sorted(target["subsectors"])),
            "fields": frozenset(target["fields"]),
            "technologies": tuple(sorted(target["technologies"], key=repr)),
            "rows": target["rows"],
        }
        for node_id, target in aggregated.items()
    }


@lru_cache(maxsize=32)
def _scan(path_text: str, size: int, stamp: int) -> tuple[dict, ...]:
    return sector_summary.contexts(Path(path_text))


@lru_cache(maxsize=1024)
def _file_metrics(path_text: str, size: int, stamp: int) -> dict:
    """Per-leaf metrics for one file version, reused across tree requests.

    A disk hit never parses the XML and never touches the parameter row index.
    Failures propagate, so lru_cache does not remember them; the next request
    retries the file.
    """
    return sector_summary.metrics(
        Path(path_text),
        RULES_VERSION,
        lambda: _scan(path_text, size, stamp),
        _build_metrics,
        expected_version=(size, stamp),
    )


class _TreeFlight:
    """One in-progress tree build that simultaneous requests can share."""

    __slots__ = ("event", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: list[dict] | None = None
        self.error: BaseException | None = None


_TREE_LOCK = threading.Lock()
_TREE_FLIGHTS: dict[tuple, _TreeFlight] = {}


def _sources_key(paths) -> tuple:
    snapshot = []
    for key, path in paths.items():
        try:
            stat = path.stat()
            snapshot.append(
                (key, str(path.resolve()), stat.st_size, stat.st_mtime_ns)
            )
        except OSError:
            snapshot.append((key, str(path.resolve()), None, None))
    return (RULES_VERSION, tuple(snapshot))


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
    # Parameter overrides change values only, never sector structure; reading
    # the effective materialized copy would build a separate per-profile index
    # for every edit. Component overlays are still resolved by ``sources``.
    paths = parameter_editor.sources(pid, materialize=False)
    key = _sources_key(paths)
    # Cold concurrent requests must do one aggregation, not one per request.
    # The leader builds; waiters block on its event and share the result.  A
    # failed flight is forgotten, so the next request retries from scratch.
    with _TREE_LOCK:
        flight = _TREE_FLIGHTS.get(key)
        leader = flight is None
        if leader:
            flight = _TREE_FLIGHTS[key] = _TreeFlight()
    if not leader:
        flight.event.wait()
        if flight.error is not None:
            raise flight.error
        assert flight.result is not None
        return flight.result
    try:
        flight.result = _build_tree(paths)
        return flight.result
    except BaseException as error:
        flight.error = error
        raise
    finally:
        with _TREE_LOCK:
            del _TREE_FLIGHTS[key]
            flight.event.set()


def _snapshot_metrics(item):
    _, path_text, size, stamp = item
    if size is None:
        return {}
    try:
        return _file_metrics(path_text, size, stamp)
    except (OSError, etree.XMLSyntaxError, ValueError):
        # An invalid component is retried on the next request.
        return {}


def _build_tree(paths) -> list[dict]:
    aggregated: dict[str, dict] = {}
    _, snapshot = _sources_key(paths)
    # Start the most expensive reads first and collect in deterministic order.
    jobs = {
        item[0]: sector_summary.SUMMARY_POOL.submit(_snapshot_metrics, item)
        for item in sorted(snapshot, key=lambda item: item[2] or 0, reverse=True)
    }
    for key in paths:
        per_leaf = jobs[key].result()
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
