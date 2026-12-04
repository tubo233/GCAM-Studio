"""B4-polish: shared persistent index, exact totals and cache governance."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app import config, db
from backend.app.services import parameter_editor, parameter_index, parameter_series, profiles, sector_summary, sector_tree

SRC = "input/gcamdata/xml/sample.xml"
OTHER = "input/gcamdata/xml/other.xml"

SAMPLE = """<?xml version="1.0" encoding="UTF-8"?>
<scenario><world><region name="SC">
  <supplysector name="electricity">
    <subsector name="coal">
      <technology name="coal_pp">
        <period year="2015"><efficiency>0.35</efficiency><lifetime>30</lifetime></period>
        <period year="2025"><efficiency>0.36</efficiency></period>
      </technology>
    </subsector>
    <subsector name="gas">
      <technology name="ngcc"><period year="2015"><efficiency>0.48</efficiency></period></technology>
    </subsector>
  </supplysector>
  <supplysector name="industry">
    <subsector name="cement">
      <technology name="cement_tech"><period year="2015"><efficiency>0.31</efficiency></period></technology>
    </subsector>
  </supplysector>
</region></world></scenario>
"""

OTHER_XML = """<?xml version="1.0" encoding="UTF-8"?>
<scenario><world><region name="SC">
  <supplysector name="electricity">
    <subsector name="coal">
      <technology name="coal_pp"><period year="2015"><efficiency>0.11</efficiency></period></technology>
    </subsector>
  </supplysector>
</region></world></scenario>
"""


def _install_model(tmp_path: Path, files: dict[str, str]) -> None:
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
    for name, text in files.items():
        (config.PATHS.baseline_xml / name).write_text(text, encoding="utf-8")
    (root / "input" / "solution").mkdir()
    (root / "input" / "solution" / "cal_broyden_config.xml").write_text(
        "<scenario><max-model-calcs>15000</max-model-calcs></scenario>"
    )
    components = "".join(
        f'<Value name="{Path(name).stem}">../input/gcamdata/xml/{name}</Value>'
        for name in files
    )
    (root / "exe" / "configuration_china.xml").write_text(
        "<Configuration><Files>"
        '<Value name="xmlInputFileName">../input/gcamdata/xml/modeltime.xml</Value>'
        '<Value name="xmldb-location">database_basexdb</Value></Files>'
        f"<ScenarioComponents>{components}"
        '<Value name="solver">../input/solution/cal_broyden_config.xml</Value>'
        "</ScenarioComponents><Strings/><Ints/><Bools/></Configuration>"
    )
    db.init_db()


@pytest.fixture
def model(tmp_path):
    old = dict(vars(config.PATHS))
    _install_model(tmp_path, {"sample.xml": SAMPLE, "other.xml": OTHER_XML})
    parameter_editor.clear_row_cache()
    parameter_series.clear_series_cache()
    pid = profiles.create_profile("b4-polish")["id"]
    yield pid
    parameter_editor.clear_row_cache()
    parameter_series.clear_series_cache()
    sector_tree._scan.cache_clear()
    sector_tree._file_metrics.cache_clear()
    sector_summary.clear_caches()
    vars(config.PATHS).clear()
    vars(config.PATHS).update(old)


def _path(pid: str, source: str = SRC) -> Path:
    return parameter_editor.source_for(pid, source)


def _count_builds(monkeypatch) -> list[Path]:
    calls: list[Path] = []
    real = parameter_index._build

    def counted(source, identity, dest):
        calls.append(Path(source))
        return real(source, identity, dest)

    monkeypatch.setattr(parameter_index, "_build", counted)
    return calls


def _stream_ids(path: Path) -> list[str]:
    return [key for key, _, _ in parameter_editor.file_rows(path, include_path=True)]


def _reset_process_caches() -> None:
    parameter_editor.clear_row_cache()
    parameter_series.clear_series_cache()
    sector_tree._scan.cache_clear()
    sector_tree._file_metrics.cache_clear()
    sector_summary.clear_caches()


def test_index_row_ids_match_streaming_reader_and_pagination_total(model):
    path = _path(model)
    page = parameter_editor.search_rows(model, SRC, limit=2)
    assert [row["id"] for row in page["rows"]] == _stream_ids(path)[:2]
    assert page["total"] == 5
    assert page["more"] is True

    second = parameter_editor.search_rows(model, SRC, offset=2, limit=2)
    third = parameter_editor.search_rows(model, SRC, offset=4, limit=2)
    empty = parameter_editor.search_rows(model, SRC, offset=99, limit=2)
    assert second["total"] == third["total"] == empty["total"] == 5
    assert [row["id"] for row in second["rows"]] == _stream_ids(path)[2:4]
    assert len(third["rows"]) == 1 and third["more"] is False
    assert empty["rows"] == [] and empty["total"] == 5 and empty["more"] is False


def test_total_counts_after_filters_and_query_before_pagination(model):
    result = parameter_editor.search_rows(
        model, SRC, fields="efficiency", region="SC", supplysector="electricity", limit=1
    )
    assert result["total"] == 3
    assert result["more"] is True
    assert result["rows"][0]["supplysector"] == "electricity"

    assert parameter_editor.search_rows(model, SRC, technology="coal")["total"] == 0
    assert parameter_editor.search_rows(model, SRC, subsector="gas")["total"] == 1
    queried = parameter_editor.search_rows(model, SRC, query="0.36", fields="efficiency")
    assert queried["total"] == 1
    assert queried["rows"][0]["value"] == "0.36"
    assert parameter_editor.search_rows(model, SRC, query="missing")["total"] == 0


def test_restart_reuses_index_without_rebuilding(model, monkeypatch):
    calls = _count_builds(monkeypatch)
    first = parameter_editor.search_rows(model, SRC, limit=2)
    assert len(calls) == 1
    cache_file = parameter_index._cache_path(
        parameter_index._file_identity(_path(model))
    )
    stamp = cache_file.stat().st_mtime_ns

    _reset_process_caches()
    again = parameter_editor.search_rows(model, SRC, limit=2)
    assert again == first
    assert len(calls) == 1
    assert cache_file.stat().st_mtime_ns == stamp


def test_a_second_process_reuses_the_published_index(model):
    source = _path(model)
    assert parameter_editor.search_rows(model, SRC, limit=2)["total"] == 5
    cache_file = parameter_index._cache_path(
        parameter_index._file_identity(source)
    )
    stamp = cache_file.stat().st_mtime_ns
    code = "\n".join(
        [
            "import sys",
            "from pathlib import Path",
            f"sys.path.insert(0, {str(ROOT)!r})",
            "from backend.app import config",
            "config.PATHS.__init__(config.AppSettings("
            f"gcam_root={str(config.PATHS.root)!r}, "
            f"data_dir={str(config.PATHS.data)!r}))",
            "from backend.app.services import parameter_index",
            "found, total, more = parameter_index.query_page("
            f"Path({str(source)!r}), source_key={SRC!r}, words=[], "
            "fields=None, filters=[], offset=0, limit=2, overrides={})",
            "print(total, len(found), more)",
        ]
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "5 2 True"
    assert cache_file.stat().st_mtime_ns == stamp


def test_release_renewable_subresources_upgrade_both_caches_and_keep_old_ids(
    model, monkeypatch
):
    from fastapi.testclient import TestClient

    from backend.app import api

    basin_a = "AfrCstNE_water withdrawals"
    basin_b = "AdrBlkSea_water withdrawals"
    available = b'<available year="2015">0.35</available>'
    xml = (
        b'<?xml version="1.0" encoding="UTF-8"?>\r\n'
        b'<scenario><world><region name="SC">\r\n'
        b'<resource name="AfrCstNE_water withdrawals">'
        b'<sub-renewable-resource name="runoff">'
        + available
        + b'<coefficient year="2015">0.10</coefficient>'
        b'</sub-renewable-resource></resource>\r\n'
        b'<resource name="AdrBlkSea_water withdrawals">'
        b'<sub-renewable-resource name="runoff">'
        + available
        + b'<share-weight year="2020">1</share-weight>'
        b'</sub-renewable-resource></resource>\r\n'
        b'<supplysector name="water trade"><coefficient>9</coefficient></supplysector>'
        b'<renewresource name="hydro"><sub-renewable-resource name="reservoir">'
        b'<coefficient>2</coefficient></sub-renewable-resource></renewresource>'
        b'<supplysector name="electricity"><subsector name="hydro">'
        b'<efficiency>0.5</efficiency></subsector></supplysector>'
        b'</region></world></scenario>\r\n'
    )
    source = _path(model)
    source.write_bytes(xml)
    tree_url = f"/api/profiles/{model}/sectors"
    rows_url = f"/api/profiles/{model}/parameter-rows"
    with TestClient(api.app, client=("127.0.0.1", 50000)) as client:
        def leaves():
            response = client.get(tree_url)
            return {
                leaf["id"]: leaf
                for group in response.raise_for_status().json()["data"]["nodes"]
                for leaf in group["children"]
            }

        def page(**params):
            response = client.get(rows_url, params={"source": SRC, **params})
            return response.raise_for_status().json()["data"]

        def put(row_id, value):
            response = client.put(
                rows_url,
                json={
                    "source": SRC,
                    "updates": [{"id": row_id, "before": "0.35", "value": value}],
                },
            )
            response.raise_for_status()

        # Publish genuine old-semantics caches and an override addressed by an old ID.
        context_keys = parameter_editor._structural_context_keys
        with monkeypatch.context() as legacy:
            def legacy_keys(tag):
                if tag == "sub-renewable-resource":
                    return ("resource",)
                return context_keys(tag)

            legacy.setattr(parameter_editor, "_structural_context_keys", legacy_keys)
            legacy.setattr(parameter_index, "INDEX_VERSION", "b4-parameter-index-v1")
            legacy.setattr(sector_summary, "METRICS_VERSION", "b4-sector-metrics-v3")
            assert leaves()["water/water"]["rows"] == 0
            old = page(fields="available")
            assert old["total"] == 2
            assert all(
                row["resource"] == "runoff" and "subresource" not in row
                for row in old["rows"]
            )
            old_a, old_b = (row["id"] for row in old["rows"])
            assert old_a != old_b
            put(old_a, "0.55")
        _reset_process_caches()

        index = parameter_index._cache_path(parameter_index._file_identity(source))
        metrics = sector_summary._cache_path(source.resolve(), "metrics")

        def versions():
            with closing(sqlite3.connect(index)) as conn:
                (index_version,) = conn.execute(
                    "SELECT value FROM meta WHERE key='version'"
                ).fetchone()
            return index_version, json.loads(metrics.read_bytes())["version"]

        assert versions() == ("b4-parameter-index-v1", "b4-sector-metrics-v3")
        code = f"""
from fastapi.testclient import TestClient
from backend.app import api, config
config.PATHS.__init__(config.AppSettings(
    gcam_root={str(config.PATHS.root)!r}, data_dir={str(config.PATHS.data)!r},
))
client = TestClient(api.app, client=('127.0.0.1', 50001))
client.get({tree_url!r}).raise_for_status()
client.get({rows_url!r}, params={{'source': {SRC!r}}}).raise_for_status()
"""
        completed = subprocess.run(
            [sys.executable, "-B", "-c", code],
            cwd=ROOT,
            env={
                **os.environ,
                "GCAM_STUDIO_DATA_DIR": str(config.PATHS.data),
                "GCAM_STUDIO_GCAM_ROOT": str(config.PATHS.root),
            },
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert completed.returncode == 0, completed.stdout + completed.stderr
        assert versions() == (
            parameter_index.INDEX_VERSION, sector_summary.METRICS_VERSION
        )

        # A reader with empty process caches must reuse the upgraded artifacts.
        def unexpected_rebuild(*_args):
            pytest.fail("Upgraded cache should survive a fresh reader")

        monkeypatch.setattr(parameter_index, "_build", unexpected_rebuild)
        monkeypatch.setattr(sector_tree, "_scan", unexpected_rebuild)
        tree = leaves()
        water = tree["water/water"]
        assert water["rows"] == 4
        assert water["sources"] == [SRC]
        assert set(water["fields"]) == {"coefficient", "share-weight"}
        assert tree["primary_energy/hydro"]["rows"] == 1
        assert tree["electricity/hydro"]["rows"] == 1
        assert page()["total"] == 7
        assert page(query="runoff", limit=1)["total"] == water["rows"]
        for basin in (basin_a, basin_b):
            matching = page(query=f"{basin} runoff")
            assert matching["total"] == 2
            assert {(row["resource"], row["subresource"]) for row in matching["rows"]} == {
                (basin, "runoff")
            }
        for offset, basin, old_id, value in (
            (0, basin_a, old_a, "0.55"), (1, basin_b, old_b, "0.35")
        ):
            result = page(fields="available", limit=1, offset=offset)
            assert result["total"] == 2 and result["more"] is (offset == 0)
            (row,) = result["rows"]
            assert (row["resource"], row["subresource"], row["year"]) == (
                basin, "runoff", "2015"
            )
            assert (row["id"], row["original"], row["value"]) == (
                old_id, "0.35", value
            )
            assert row["specified"] is (offset == 0)

        before = parameter_editor.source_for(model, SRC, materialize=True).read_bytes()
        assert before == xml.replace(available, available.replace(b"0.35", b"0.55"), 1)
        assert before.count(available) == 1
        put(old_b, "0.75")
        after = parameter_editor.source_for(model, SRC, materialize=True).read_bytes()
        assert after == before.replace(available, available.replace(b"0.35", b"0.75"), 1)
        assert source.read_bytes() == xml
        assert parameter_editor.edits(model) == {SRC: {old_a: "0.55", old_b: "0.75"}}
        saved = page(query=f"{basin_b} runoff", fields="available")
        assert saved["total"] == 1
        assert (saved["rows"][0]["id"], saved["rows"][0]["value"]) == (old_b, "0.75")


def test_profiles_share_the_index_but_not_overrides(model, monkeypatch):
    calls = _count_builds(monkeypatch)
    first = parameter_editor.search_rows(model, SRC, fields="efficiency", limit=1)
    assert len(calls) == 1
    other = profiles.create_profile("b4-polish-second")["id"]
    row_id = first["rows"][0]["id"]
    parameter_editor.edit_file(other).parent.mkdir(parents=True, exist_ok=True)
    parameter_editor.edit_file(other).write_text(
        json.dumps({SRC: {row_id: "0.99"}}, ensure_ascii=False), encoding="utf-8"
    )

    shared = parameter_editor.search_rows(other, SRC, fields="efficiency", limit=1)
    assert len(calls) == 1
    assert shared["rows"][0]["id"] == row_id
    assert shared["rows"][0]["value"] == "0.99"
    original = parameter_editor.search_rows(model, SRC, fields="efficiency", limit=1)
    assert original["rows"][0]["value"] == "0.35"
    assert original["overrides"] == 0


def test_component_overlay_gets_a_separate_index(model, monkeypatch):
    calls = _count_builds(monkeypatch)
    parameter_editor.search_rows(model, SRC, limit=1)
    assert len(calls) == 1

    overlay = profiles.overlay_path(model, "xml", "sample.xml")
    overlay.parent.mkdir(parents=True, exist_ok=True)
    overlay.write_text(SAMPLE.replace("0.48", "0.55"), encoding="utf-8")
    _reset_process_caches()
    rows = parameter_editor.search_rows(model, SRC, fields="efficiency", limit=20)["rows"]
    values = {(row["subsector"], row["year"]): row["value"] for row in rows}
    assert values[("gas", "2015")] == "0.55"
    assert len(calls) == 2


def test_source_edit_invalidates_the_index(model, monkeypatch):
    path = _path(model)
    assert parameter_editor.search_rows(model, SRC, query="0.48")["total"] == 1
    path.write_text(SAMPLE.replace("0.48", "0.58"), encoding="utf-8")
    _reset_process_caches()
    assert parameter_editor.search_rows(model, SRC, query="0.48")["total"] == 0
    changed = parameter_editor.search_rows(model, SRC, query="0.58")
    assert changed["total"] == 1
    assert changed["rows"][0]["value"] == "0.58"


def test_corrupt_and_old_index_files_are_rebuilt(model, monkeypatch):
    identity = parameter_index._file_identity(_path(model))
    cache_file = parameter_index._cache_path(identity)
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_bytes(b"not a sqlite database")
    calls = _count_builds(monkeypatch)
    assert parameter_editor.search_rows(model, SRC, limit=1)["total"] == 5
    assert len(calls) == 1
    assert cache_file.read_bytes().startswith(b"SQLite format 3")


def test_previous_index_version_is_rebuilt(model, monkeypatch):
    identity = parameter_index._file_identity(_path(model))
    cache_file = parameter_index._cache_path(identity)
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(cache_file))
    try:
        connection.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        connection.executemany(
            "INSERT INTO meta(key, value) VALUES(?, ?)",
            [
                ("version", "b4-parameter-index-v0"),
                ("source", str(identity[0])),
                ("size", str(identity[1])),
                ("mtime_ns", str(identity[2])),
                ("complete", "1"),
            ],
        )
        connection.commit()
    finally:
        connection.close()
    calls = _count_builds(monkeypatch)
    assert parameter_editor.search_rows(model, SRC, limit=1)["total"] == 5
    assert len(calls) == 1


def test_parallel_readers_build_one_index(model, monkeypatch):
    calls = _count_builds(monkeypatch)
    parameter_editor.clear_row_cache()

    def read():
        return parameter_editor.search_rows(model, SRC, limit=2)["total"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        totals = list(pool.map(lambda _index: read(), range(8)))
    assert totals == [5] * 8
    assert len(calls) == 1


def test_simultaneous_source_builds_are_serialized(model, monkeypatch):
    _reset_process_caches()
    parameter_index.reset_stats()
    active = 0
    peak = 0
    lock = threading.Lock()
    real = parameter_index._build

    def slow(source, identity, dest):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            time.sleep(0.05)
            return real(source, identity, dest)
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(parameter_index, "_build", slow)

    def read(source):
        return parameter_editor.search_rows(model, source, limit=1)["total"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        totals = list(pool.map(read, [SRC, OTHER]))
    assert totals == [5, 1]
    assert peak == 1
    counts = parameter_index.stats()
    assert counts["builds"] == 2
    assert counts["build_waits"] >= 1


def test_index_build_yields_while_a_model_runs(model, monkeypatch):
    from backend.app.services import policy_market_index

    _reset_process_caches()
    parameter_index.reset_stats()
    sleeps: list[float] = []
    monkeypatch.setattr(parameter_index.time, "sleep", sleeps.append)
    monkeypatch.setattr(policy_market_index, "model_running", lambda: True)
    assert parameter_editor.search_rows(model, SRC, limit=1)["total"] == 5
    assert parameter_index.stats()["model_yields"] == 1
    assert sleeps == [0.002]

    monkeypatch.setattr(policy_market_index, "model_running", lambda: False)
    parameter_editor.search_rows(model, OTHER, limit=1)
    assert parameter_index.stats()["model_yields"] == 1
    assert sleeps == [0.002]


def test_failed_index_build_is_retried(model, monkeypatch):
    _reset_process_caches()
    attempts: list[int] = []
    real = parameter_index._build

    def flaky(source, identity, dest):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("simulated index failure")
        return real(source, identity, dest)

    monkeypatch.setattr(parameter_index, "_build", flaky)
    with pytest.raises(OSError, match="simulated"):
        parameter_editor.search_rows(model, SRC, limit=1)
    assert parameter_editor.search_rows(model, SRC, limit=1)["total"] == 5
    assert len(attempts) == 2


def test_source_changing_during_build_is_retried(model, monkeypatch):
    path = _path(model)
    real = parameter_editor.file_rows
    state = {"changed": False}

    def changing(source, *args, **kwargs):
        stream = real(source, *args, **kwargs)
        for item in stream:
            if not state["changed"]:
                state["changed"] = True
                stat = Path(source).stat()
                os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
            yield item

    monkeypatch.setattr(parameter_editor, "file_rows", changing)
    assert parameter_editor.search_rows(model, SRC, limit=5)["total"] == 5
    assert state["changed"] is True


def test_source_changing_on_every_attempt_never_returns_a_stale_index(model, monkeypatch):
    real = parameter_editor.file_rows

    def changing(source, *args, **kwargs):
        stream = real(source, *args, **kwargs)
        for item in stream:
            stat = Path(source).stat()
            os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
            yield item

    monkeypatch.setattr(parameter_editor, "file_rows", changing)
    with pytest.raises(parameter_index.SourceChanged, match="持续变化"):
        parameter_editor.search_rows(model, SRC, limit=5)


def test_series_keeps_exact_grouping_and_survives_restart(model, monkeypatch):
    calls = _count_builds(monkeypatch)
    rows = parameter_editor.search_rows(model, SRC, fields="efficiency", limit=20)["rows"]
    target = next(
        row
        for row in rows
        if row["subsector"] == "coal" and row["year"] == "2015"
    )
    series = parameter_series.series(model, SRC, target["id"])
    assert series["dims"] == {
        "region": "SC",
        "supplysector": "electricity",
        "subsector": "coal",
        "technology": "coal_pp",
    }
    assert [point["year"] for point in series["points"]] == [2015, 2025]
    assert [point["value"] for point in series["points"]] == [0.35, 0.36]

    _reset_process_caches()
    assert parameter_series.series(model, SRC, target["id"]) == series
    assert len(calls) == 1
    with pytest.raises(ValueError, match="参数行不存在"):
        parameter_series.series(model, SRC, "not-a-real-row")


def test_sectors_do_not_build_the_row_index(model, monkeypatch):
    calls = _count_builds(monkeypatch)
    tree = {node["id"]: node for node in sector_tree.sectors(model)}
    # The sector tree has its own compact summary; the row index is untouched.
    assert calls == []
    cement = next(
        child for child in tree["industry"]["children"] if child["id"] == "industry/cement"
    )
    assert cement["rows"] == 1
    assert cement["fields"] == ["efficiency"]
    assert cement["sources"] == [SRC]
    coal = next(
        child
        for child in tree["electricity"]["children"]
        if child["id"] == "electricity/coal"
    )
    assert coal["rows"] == 4
    assert coal["sources"] == [OTHER, SRC]

    # The row view still builds exactly the one row index it needs.
    parameter_editor.search_rows(model, SRC, limit=1)
    assert len(calls) == 1
    sector_tree.sectors(model)
    assert len(calls) == 1


def test_cold_sectors_route_creates_no_parameter_row_index(model, monkeypatch):
    from backend.app import api
    from fastapi.testclient import TestClient

    calls = _count_builds(monkeypatch)
    client = TestClient(api.app, client=("127.0.0.1", 50000))
    response = client.get(f"/api/profiles/{model}/sectors")
    assert response.status_code == 200
    assert calls == []
    row_cache = config.PATHS.cache / parameter_index.CACHE_DIRNAME
    assert not row_cache.exists() or not any(row_cache.glob("*.sqlite3"))
    summary_cache = config.PATHS.cache / "sector-summary"
    assert list(summary_cache.glob("*.metrics.json"))


def test_simultaneous_cold_sectors_requests_build_once_at_the_route(model, monkeypatch):
    from backend.app import api
    from fastapi.testclient import TestClient

    _reset_process_caches()
    sector_summary.reset_stats()
    attempts: list[int] = []
    real = sector_tree._build_tree

    def counted(paths):
        attempts.append(1)
        return real(paths)

    monkeypatch.setattr(sector_tree, "_build_tree", counted)
    client = TestClient(api.app, client=("127.0.0.1", 50000))
    barrier = threading.Barrier(3)

    def get():
        barrier.wait()
        response = client.get(f"/api/profiles/{model}/sectors")
        assert response.status_code == 200
        return response.json()

    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _index: get(), range(3)))
    assert results == [results[0]] * 3
    assert attempts == [1]
    # The two inputs and the solver each get one summary.
    assert sector_summary.stats()["builds"] == 3


def test_sector_summaries_survive_restart_without_reparsing(model, monkeypatch):
    first = {node["id"]: node for node in sector_tree.sectors(model)}
    parsed: list[Path] = []
    real = sector_summary.contexts

    def counted(path):
        parsed.append(Path(path))
        return real(path)

    monkeypatch.setattr(sector_summary, "contexts", counted)
    _reset_process_caches()
    assert {node["id"]: node for node in sector_tree.sectors(model)} == first
    # A new process reads the persisted per-file summary; it neither parses the
    # XML.
    assert parsed == []


def test_source_with_only_other_parameter_file_still_indexes(model):
    rows = parameter_editor.search_rows(model, OTHER, limit=20)
    assert rows["total"] == 1
    assert rows["rows"][0]["supplysector"] == "electricity"
