"""B4-polish: compact sector summaries, XML row parity and persistence."""

from __future__ import annotations

import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app import config, db
from backend.app.services import (
    parameter_editor,
    parameter_series,
    profiles,
    sector_summary,
    sector_tree,
)

SRC = "input/gcamdata/xml/sample.xml"

TRICKY = """<?xml version="1.0" encoding="UTF-8"?>
<scenario><world><region name="SC">
  <supplysector name="base load generation &amp; more">
    <subsector name="refined liquids">
      <stub-technology name="raw &gt; oil's steam">
        <period year="2015">
          <efficiency>0.35</efficiency>
          <lifetime>30</lifetime>
        </period>
        <period year="2020"><efficiency> </efficiency></period>
        <share-weight/>
        <share-weight>   </share-weight>
        <share-weight>&#32;</share-weight>
        <input-cost>2</input-cost>
      </stub-technology>
    </subsector>
    <tranSubsector name="Bus">
      <technology name="bus_tech"><efficiency>1</efficiency></technology>
    </tranSubsector>
  </supplysector>
  <pass-through-sector name="peak generation">
    <subsector name="gas">
      <technology name="gas_tech"><coefficient>1</coefficient></technology>
    </subsector>
  </pass-through-sector>
  <resource name="conventional oil"><input-cost>1</input-cost></resource>
  <subresource name="sub"><share-weight>1</share-weight></subresource>
  <supplysector delete="1" name="deleted sector"/>
</region></world></scenario>
"""


def _as_rows(records):
    rows = [
        (
            record["supplysector"],
            record["subsector"],
            record["technology"],
            record["resource"],
            record["subresource"],
            record["sector"],
            tuple(sorted(record["fields"])),
            record["rows"],
        )
        for record in records
    ]
    return sorted(rows, key=repr)


def test_summary_and_rows_agree_on_tricky_xml(tmp_path):
    path = tmp_path / "tricky.xml"
    path.write_text(TRICKY, encoding="utf-8")
    records = sector_summary.contexts(path)
    by_name = {
        (r["supplysector"], r["subsector"], r["technology"]): r for r in records
    }
    oil = by_name[("base load generation & more", "refined liquids", "raw > oil's steam")]
    assert oil["rows"] == 3
    assert oil["fields"] == frozenset({"efficiency", "lifetime", "input-cost"})
    assert ("base load generation & more", "Bus", "bus_tech") in by_name
    assert ("peak generation", "gas", "gas_tech") in by_name
    assert ("deleted sector", None, None) not in by_name
    assert sum(r["rows"] for r in records) == len(list(parameter_editor.file_rows(path)))


SAMPLE = """<?xml version="1.0" encoding="UTF-8"?>
<scenario><world><region name="SC">
  <supplysector name="electricity">
    <subsector name="refined liquids">
      <stub-technology name="refined liquids_base_steam/CT">
        <period year="2015"><efficiency>0.35</efficiency></period>
      </stub-technology>
    </subsector>
  </supplysector>
</region></world></scenario>
"""


def _install(tmp_path: Path) -> None:
    settings = config.AppSettings(
        gcam_root=str(tmp_path / "model"), data_dir=str(tmp_path / "data")
    )
    config.PATHS.__init__(settings)
    config.PATHS.ensure()
    root = config.PATHS.root
    (root / "exe").mkdir(parents=True)
    (root / "exe" / "gcam.exe").write_bytes(b"fake executable, never launched")
    config.PATHS.baseline_xml.mkdir(parents=True)
    (config.PATHS.baseline_xml / "modeltime.xml").write_text("<scenario/>")
    (config.PATHS.baseline_xml / "sample.xml").write_text(SAMPLE, encoding="utf-8")
    (root / "input" / "solution").mkdir()
    (root / "input" / "solution" / "cal_broyden_config.xml").write_text(
        "<scenario><max-model-calcs>15000</max-model-calcs></scenario>"
    )
    (root / "exe" / "configuration_china.xml").write_text(
        "<Configuration><Files>"
        '<Value name="xmlInputFileName">../input/gcamdata/xml/modeltime.xml</Value>'
        '<Value name="xmldb-location">database_basexdb</Value></Files>'
        "<ScenarioComponents>"
        '<Value name="data">../input/gcamdata/xml/sample.xml</Value>'
        '<Value name="solver">../input/solution/cal_broyden_config.xml</Value>'
        "</ScenarioComponents><Strings/><Ints/><Bools/></Configuration>"
    )
    db.init_db()


@pytest.fixture
def model(tmp_path):
    old = dict(vars(config.PATHS))
    _install(tmp_path)
    sector_tree._scan.cache_clear()
    sector_tree._file_metrics.cache_clear()
    sector_summary.clear_caches()
    pid = profiles.create_profile("b4-summary")["id"]
    yield pid
    sector_tree._scan.cache_clear()
    sector_tree._file_metrics.cache_clear()
    sector_summary.clear_caches()
    vars(config.PATHS).clear()
    vars(config.PATHS).update(old)


def _leaf(pid: str, node_id: str) -> dict:
    group, _ = node_id.split("/", 1)
    tree = {node["id"]: node for node in sector_tree.sectors(pid)}
    return next(
        child for child in tree[group]["children"] if child["id"] == node_id
    )


def _metrics_file(pid: str) -> Path:
    source = parameter_editor.source_for(pid, SRC)
    return sector_summary._cache_path(Path(source).resolve(), "metrics")


def test_metrics_cache_is_atomic_reused_and_invalidated(model):
    oil = _leaf(model, "electricity/oil")
    assert oil["rows"] == 1
    assert oil["sources"] == [SRC]
    cache_file = _metrics_file(model)
    assert cache_file.is_file()
    stamp = cache_file.stat().st_mtime_ns

    sector_tree._scan.cache_clear()
    sector_tree._file_metrics.cache_clear()
    sector_summary.clear_caches()
    assert _leaf(model, "electricity/oil") == oil
    assert cache_file.stat().st_mtime_ns == stamp

    source = parameter_editor.source_for(model, SRC)
    source.write_text(SAMPLE.replace("0.35", "0.45"), encoding="utf-8")
    sector_tree._scan.cache_clear()
    sector_tree._file_metrics.cache_clear()
    sector_summary.clear_caches()
    assert _leaf(model, "electricity/oil")["rows"] == 1
    assert cache_file.stat().st_mtime_ns != stamp


def test_corrupt_or_stale_metrics_are_rebuilt(model):
    assert _leaf(model, "electricity/oil")["rows"] == 1
    cache_file = _metrics_file(model)
    cache_file.write_text("{not json", encoding="utf-8")
    sector_tree._scan.cache_clear()
    sector_tree._file_metrics.cache_clear()
    sector_summary.clear_caches()
    assert _leaf(model, "electricity/oil")["rows"] == 1
    payload = json.loads(cache_file.read_text("utf-8"))
    assert payload["complete"] == 1

    payload["rules"] = "different-rules"
    cache_file.write_text(json.dumps(payload), encoding="utf-8")
    sector_tree._scan.cache_clear()
    sector_tree._file_metrics.cache_clear()
    sector_summary.clear_caches()
    assert _leaf(model, "electricity/oil")["rows"] == 1
    assert json.loads(cache_file.read_text("utf-8"))["rules"] == sector_tree.RULES_VERSION


def test_parallel_sector_readers_share_one_summary(model):
    sector_tree._scan.cache_clear()
    sector_tree._file_metrics.cache_clear()
    sector_summary.clear_caches()

    def read():
        return _leaf(model, "electricity/oil")

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _index: read(), range(8)))
    assert results == [results[0]] * 8
    payload = json.loads(_metrics_file(model).read_text("utf-8"))
    assert payload["body"]["electricity/oil"]["rows"] == 1


def test_concurrent_cold_sector_requests_build_the_tree_once(model, monkeypatch):
    sector_tree._scan.cache_clear()
    sector_tree._file_metrics.cache_clear()
    sector_summary.clear_caches()
    sector_summary.reset_stats()
    calls: list[str] = []
    lock = threading.Lock()
    real = sector_tree._build_metrics

    def counted(records):
        with lock:
            calls.append("build")
        return real(records)

    monkeypatch.setattr(sector_tree, "_build_metrics", counted)
    barrier = threading.Barrier(3)

    def read():
        barrier.wait()
        return sector_tree.sectors(model)

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _index: read(), range(3)))
    assert results == [results[0]] * 3
    # Barrier-released simultaneous cold requests share one leader's result.
    assert calls == ["build", "build"]  # component and solver
    assert sector_summary.stats()["builds"] == 2


def test_first_failed_tree_build_is_retried(model, monkeypatch):
    sector_tree._scan.cache_clear()
    sector_tree._file_metrics.cache_clear()
    sector_summary.clear_caches()
    attempts: list[int] = []
    real = sector_tree._build_tree

    def failing(paths):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("simulated transient read failure")
        return real(paths)

    monkeypatch.setattr(sector_tree, "_build_tree", failing)
    with pytest.raises(OSError, match="transient"):
        sector_tree.sectors(model)
    tree = {node["id"]: node for node in sector_tree.sectors(model)}
    assert tree["electricity"]["children"]
    # The failed flight was removed, so the second request really built again.
    assert len(attempts) == 2


def test_cold_summary_and_parameter_builds_share_active_model_limit(model, tmp_path, monkeypatch):
    from backend.app.services import parameter_index, policy_market_index

    monkeypatch.setattr(policy_market_index, "model_running", lambda: True)
    sources = []
    for name in ("first.xml", "second.xml"):
        path = tmp_path / name
        path.write_text("<scenario/>", encoding="utf-8")
        sources.append(path)

    active = 0
    peak = 0
    lock = threading.Lock()

    def build(_contexts):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return {}

    sector_summary.reset_stats()

    parameter_index.reset_stats()
    barrier = threading.Barrier(3)
    real_index = parameter_index._build

    def observed_index(*args):
        build(())
        return real_index(*args)

    monkeypatch.setattr(parameter_index, "_build", observed_index)

    def run(path):
        barrier.wait(timeout=5)
        if path is None:
            return parameter_editor.search_rows(model, SRC, limit=1)["total"]
        return sector_summary.metrics(path, "b4-test-rules", lambda: (), build)

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(run, [*sources, None]))
    assert results == [{}, {}, 1]
    assert peak == 1
    summaries = sector_summary.stats()
    rows = parameter_index.stats()
    assert summaries["builds"] == 2 and rows["builds"] == 1
    assert summaries["build_waits"] + rows["build_waits"] == 2


def test_summary_yields_only_while_a_model_runs(model, tmp_path, monkeypatch):
    from backend.app.services import policy_market_index

    path = tmp_path / "yield.xml"
    path.write_text("<scenario/>", encoding="utf-8")
    sleeps: list[float] = []
    monkeypatch.setattr(sector_summary.time, "sleep", sleeps.append)
    sector_summary.reset_stats()

    monkeypatch.setattr(policy_market_index, "model_running", lambda: True)
    sector_summary.metrics(path, "b4-test-yield", lambda: (), lambda _contexts: {})
    assert sector_summary.stats()["model_yields"] == 1
    assert sleeps == [0.002]

    path.write_text("<scenario><world/></scenario>", encoding="utf-8")
    monkeypatch.setattr(policy_market_index, "model_running", lambda: False)
    sector_summary.metrics(path, "b4-test-yield", lambda: (), lambda _contexts: {})
    assert sector_summary.stats()["model_yields"] == 1
    assert sleeps == [0.002]


@pytest.mark.parametrize("encoding,decorated", [("utf-8", False), ("utf-16", True)])
def test_extensions_at_public_endpoints(model, encoding, decorated):
    from fastapi.testclient import TestClient
    from backend.app import api

    extension = """<document xmlns:g="urn:gcam">
      <other name="wheat">
        <g:AgSupplySector name="wheat"><g:AgSupplySubsector name="FodderHerb">
          <g:AgProductionTechnology name="wheat tech">
            <coefficient>1</coefficient><g:coefficient>2</g:coefficient>
            <lifetime>SPACE</lifetime>
          </g:AgProductionTechnology>
        </g:AgSupplySubsector></g:AgSupplySector>
      </other>
      <g:customSupplySector name="electricity">
        <g:intermittent-technology name="wind">
          <efficiency>3</efficiency><OM-fixed>4</OM-fixed>
          <g:extension-resource name="wind"><share-weight>5</share-weight></g:extension-resource>
        </g:intermittent-technology>
        <g:extension-technology name="coal">6</g:extension-technology>
      </g:customSupplySector>
      <renewresource name="uranium"><subresource name="ore"><lifetime>7</lifetime></subresource></renewresource>
      <g:extensionReſource name="gas"><input-cost>8</input-cost></g:extensionReſource>
    </document>"""
    extension = extension.replace("SPACE", "<!--blank-->&#32;" if decorated else "&#x2001;")
    if decorated:
        extension = extension.replace(
            "<OM-fixed>4</OM-fixed>", "<OM-fixed><![CDATA[4]]><!--tail-->later</OM-fixed>"
        )
    source = parameter_editor.source_for(model, SRC)
    source.write_bytes((f'<?xml version="1.0" encoding="{encoding}"?>' + extension).encode(encoding))
    client = TestClient(api.app, client=("127.0.0.1", 50000))
    tree_response = client.get(f"/api/profiles/{model}/sectors")
    tree_response.raise_for_status()
    leaves = {leaf["id"]: leaf for group in tree_response.json()["data"]["nodes"] for leaf in group["children"]}
    expected = {
        "electricity/wind": (3, ["OM-fixed", "efficiency", "share-weight"]),
        "electricity/coal": (1, []),
        "primary_energy/uranium": (1, ["lifetime"]),
        "primary_energy/gas": (1, ["input-cost"]),
        "agriculture_land/agriculture_land": (2, ["coefficient"]),
        "heat/heat": (0, []),
        "buildings/residential": (0, []),
    }
    for leaf_id, (count, fields) in expected.items():
        assert (leaves[leaf_id]["rows"], leaves[leaf_id]["fields"]) == (count, fields)
    assert leaves["agriculture_land/agriculture_land"]["supplysectors"] == ["wheat"]
    assert leaves["agriculture_land/agriculture_land"]["subsectors"] == ["FodderHerb"]

    def page(**filters):
        response = client.get(f"/api/profiles/{model}/parameter-rows", params={"source": SRC, **filters})
        response.raise_for_status()
        return response.json()["data"]

    wind = page(supplysector="electricity", technology="wind")
    assert wind["total"] == 3
    assert [r["field"] for r in wind["rows"]] == ["efficiency", "OM-fixed", "share-weight"]
    wheat = page(supplysector="wheat", subsector="FodderHerb", technology="wheat tech")
    assert wheat["total"] == 2
    assert page(supplysector="wheat", fields="coefficient")["total"] == 1
    assert page()["total"] == 8
    assert _as_rows(sector_summary.contexts(source)) == _as_rows(
        sector_summary._records(sector_summary._scan_exact(source))
    )


def test_ascii_batches_keep_scope_and_count_named_scalar_leaves(tmp_path, monkeypatch):
    # Force small batches to split the scope across reads with a leaf close at
    # the tentative boundary. Extra suffixes and attribute text are intentional.
    path = tmp_path / "batches.xml"
    padding = b"   " * 70
    path.write_bytes(
        b"""<scenario><AgSupplySector name="electricity" note='name="gas"'>"""
        b'<alternATE-technologyExt name="wind\r\nsteam">'
        + (padding + b'<efficiency>3</efficiency><share-weight />tail') * 4
        + b'<OM-fixed>  </OM-fixed></alternATE-technologyExt>'
        b'<custom-technology name="coal">5</custom-technology>'
        b'<note name="resource">6</note></AgSupplySector></scenario>'
    )
    monkeypatch.setattr(sector_summary, "_BATCH_SIZE", 240)
    batches = sector_summary._scan_ascii(path)
    wind = ("electricity", None, "wind steam", None, None, "electricity")
    coal = ("electricity", None, "coal", None, None, "electricity")
    outer = ("electricity", None, None, None, None, "electricity")
    assert batches == {wind: [sector_summary._FIELD_BITS["efficiency"], 4], coal: [0, 1], outer: [0, 1]}
    assert len(list(parameter_editor.file_rows(path))) == 6
    assert batches == sector_summary._scan_native(path)


def test_legacy_metrics_version_is_rebuilt(model):
    oil = _leaf(model, "electricity/oil")
    cache_file = _metrics_file(model)
    payload = json.loads(cache_file.read_text("utf-8"))
    payload.update(version="b4-sector-metrics-v1", body={})
    cache_file.write_text(json.dumps(payload), encoding="utf-8")
    sector_tree._scan.cache_clear()
    sector_tree._file_metrics.cache_clear()
    sector_summary.clear_caches()
    assert _leaf(model, "electricity/oil") == oil
    assert json.loads(cache_file.read_text("utf-8"))["version"] == sector_summary.METRICS_VERSION


def test_sector_rules_keep_refined_liquids_as_oil_power():
    record = {
        "supplysector": "base load generation",
        "subsector": "refined liquids",
        "technology": "refined liquids_base_steam/CT",
    }
    rule = next(
        rule
        for group, _label, children in sector_tree.TREE
        if group == "electricity"
        for leaf, _leaf_label, rule in children
        if leaf == "oil"
    )
    assert rule(record) is True
    assert rule({**record, "supplysector": "industry"}) is False
    assert rule({**record, "technology": "refined liquids"}) is True


def test_off_road_mobile_sectors_are_nonroad():
    rule = next(
        rule
        for group, _label, children in sector_tree.TREE
        if group == "industry"
        for leaf, _leaf_label, rule in children
        if leaf == "nonroad"
    )
    assert rule(
        {
            "supplysector": "agricultural energy use",
            "subsector": "mobile",
            "technology": "refined liquids",
        }
    )
    assert rule(
        {
            "supplysector": "construction energy use",
            "subsector": "mobile",
            "technology": "electricity",
        }
    )
    assert not rule(
        {
            "supplysector": "trn_pass_road",
            "subsector": "mobile",
            "technology": "BusTech",
        }
    )
