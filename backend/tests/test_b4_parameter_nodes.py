"""Sector leaves are exact, pageable sets of editable source rows."""

from __future__ import annotations

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from backend.app import api, config
from backend.app.services import (
    parameter_editor, parameter_index, parameter_node_index, profiles,
    sector_summary, sector_tree,
)
from backend.tests.test_b4_polish_index import _install_model


A = "input/gcamdata/xml/a.xml"
Z = "input/gcamdata/xml/z.xml"
NO_SECTOR = "input/gcamdata/xml/no-sector.xml"
WIND = "electricity/wind"
PASSENGER = "transport/passenger"
BUS = "transport/passenger_bus"
WATER = "water/water"

A_XML = """<scenario xmlns:g="urn:b4">
 <world><region name="SC"><totalPop>99</totalPop>
  <supplysector name="base load generation">
   <subsector name="shared">
    <technology name="wind CCS">
     <period year="2020"><efficiency> 4 </efficiency><efficiency> 4 </efficiency></period>
     <period year="2030"><efficiency> 4 </efficiency><lifetime><![CDATA[30]]></lifetime></period>
     <g:metadata>wind note</g:metadata>
    </technology>
    <technology name="neutral"><efficiency>4</efficiency></technology>
   </subsector>
   <subsector name="hydro"><technology name="dam"><coefficient>7</coefficient></technology></subsector>
  </supplysector>
  <supplysector name="other generation">
   <subsector name="wind"><technology name="wind CCS"><efficiency>4</efficiency></technology></subsector>
  </supplysector>
  <supplysector name="trn_pass_road">
   <subsector name="road"><technology name="bus"><coefficient>1</coefficient></technology>
                          <technology name="shared"><share-weight>2</share-weight></technology></subsector>
  </supplysector>
  <supplysector name="trn_freight"><subsector name="road">
   <technology name="bus"><coefficient>1</coefficient></technology></subsector></supplysector>
  <renewresource name="water"><sub-renewable-resource name="runoff">
    <availability>4</availability><coefficient>1</coefficient>
  </sub-renewable-resource></renewresource>
  <renewresource name="wind"><sub-renewable-resource name="common">
    <availability>4</availability>
  </sub-renewable-resource></renewresource>
  <AgSupplySector name="water_td_elec_Yellow River"><share-weight>1</share-weight></AgSupplySector>
  <technology name="wind bus water"><efficiency>4</efficiency></technology>
 </region></world>
</scenario>
"""
Z_XML = """<scenario><world><region name="CQ">
  <pass-through-sector name="trn_pass_road"><subsector name="bus"><share-weight>3</share-weight></subsector></pass-through-sector>
  <supplysector name="electricity"><subsector name="wind"><efficiency>6</efficiency><lifetime>25</lifetime></subsector></supplysector>
</region></world></scenario>"""


@pytest.fixture
def model(tmp_path):
    # Configure XML order opposite to lexical source order to make the API
    # order explicit, as well as distinct from the XML order within a file.
    _install_model(tmp_path, {"z.xml": Z_XML, "a.xml": A_XML,
                              "no-sector.xml": "<scenario><GDP>44</GDP></scenario>"})
    path = config.PATHS.baseline_xml / "a.xml"
    path.write_bytes(b"\xef\xbb\xbf" + A_XML.replace("\n", "\r\n").encode("utf-8"))
    return profiles.create_profile("b4-node")["id"]


@pytest.fixture
def client():
    with TestClient(api.app, client=("127.0.0.1", 50000)) as client:
        yield client


def _url(pid, endpoint="parameter-rows"):
    return f"/api/profiles/{pid}/{endpoint}"


def _page(client, model, **params):
    return client.get(_url(model), params=params).raise_for_status().json()["data"]


def _nodes(client, model):
    return client.get(_url(model, "sectors")).raise_for_status().json()["data"]["nodes"]


def _base(model, source=A):
    path = parameter_editor.source_for(model, source)
    return parameter_index._cache_path(parameter_index._file_identity(path))


def test_all_53_leaves_match_per_source_rows_and_reference_members(client, model):
    leaves = {leaf["id"]: leaf for group in _nodes(client, model) for leaf in group["children"]}
    assert len(leaves) == 53
    explicit_counts = {
        WIND: {A: 5, Z: 2}, PASSENGER: {A: 2, Z: 1}, BUS: {A: 1, Z: 1},
        WATER: {A: 3}, "ccs/ccs": {A: 6}, "primary_energy/wind": {A: 1},
        "electricity/hydro": {A: 1}, "transport/freight": {A: 1},
    }
    for node, leaf in leaves.items():
        aggregate = _page(client, model, node=node, limit=250)
        by_source = {}
        expected_combined = []
        for name in (A, Z, NO_SECTOR):
            page = _page(client, model, node=node, source=name, limit=250)
            assert page["total"] == len(page["rows"])
            assert all(row["source"] == name for row in page["rows"])
            if page["total"]:
                by_source[name] = page["total"]
                expected_combined.extend(page["rows"])
        assert by_source == explicit_counts.get(node, {}), node
        assert sorted(by_source) == leaf["sources"]
        assert aggregate["total"] == leaf["rows"] == sum(by_source.values())
        assert aggregate["rows"] == expected_combined
        assert not aggregate["more"]
    water = _page(client, model, node=WATER, source=A)["rows"]
    assert [(r.get("resource"), r.get("subresource"), r.get("supplysector")) for r in water] == [
        ("water", "runoff", None), ("water", "runoff", None),
        (None, None, "water_td_elec_Yellow River"),
    ]
    wind = _page(client, model, node=WIND, source=A)["rows"]
    assert {r["technology"] for r in wind} == {"wind CCS"}
    assert {r["supplysector"] for r in wind} == {"base load generation"}
    passenger = _page(client, model, node=PASSENGER, source=A)["rows"]
    assert [r["technology"] for r in passenger] == ["bus", "shared"]


def test_validation_empty_source_and_deep_cross_source_pagination(client, model):
    group_ids = [group["id"] for group in _nodes(client, model)]
    for invalid in ["", " ", "transport/absent", "electricity/wind ", *group_ids]:
        response = client.get(_url(model), params={"node": invalid})
        assert response.status_code == 400
        assert response.json() == {"code": "invalid_node", "detail": "无效的部门树叶节点。"}
    response = client.get(_url(model))
    assert response.status_code == 422
    assert response.json()["detail"] == [{
        "type": "missing", "loc": ["query", "source"], "msg": "Field required", "input": None,
    }]
    assert client.get(_url(model), params={"source": ""}).status_code == 400
    assert client.get(_url(model), params={"node": WIND, "limit": 251}).status_code == 422
    assert client.get(_url(model), params={"node": WIND, "offset": -1}).status_code == 422
    for params in ({"node": "electricity/geothermal"}, {"node": WIND, "source": NO_SECTOR}):
        empty = _page(client, model, **params)
        assert (empty["rows"], empty["total"], empty["more"]) == ([], 0, False)

    wind = _page(client, model, node=WIND)["rows"]
    for offset, limit in [(0, 1), (2, 1), (4, 2), (5, 2), (6, 250), (7, 4), (2**70, 4)]:
        page = _page(client, model, node=WIND, offset=offset, limit=limit)
        assert page["rows"] == wind[offset:offset + limit]
        assert page["total"] == 7
        assert page["more"] == (offset + limit < 7)
    assert [row["source"] for row in wind] == [A] * 5 + [Z] * 2
    assert all("source" not in row for row in _page(client, model, source=A)["rows"])


def test_intersection_and_original_row_identity_keep_put_byte_exact(client, model, tmp_path):
    filters = dict(fields="efficiency", region="SC", supplysector="base load generation",
                   subsector="shared", technology="wind CCS", query="四川 efficiency")
    old = _page(client, model, source=A, **filters)
    same = _page(client, model, node=WIND, **filters)
    assert old["total"] == same["total"] == 3
    assert old["rows"] == [{k: v for k, v in row.items() if k != "source"} for row in same["rows"]]
    assert _page(client, model, node=BUS, **filters)["total"] == 0
    assert _page(client, model, node=WIND, region="sc")["total"] == 0
    assert _page(client, model, node=WIND, query="z.xml 6")["rows"][0]["source"] == Z
    target = _page(client, model, node=WIND, offset=1, limit=1, **filters)["rows"][0]
    assert target["id"] != old["rows"][0]["id"]
    path = parameter_editor.source_for(model, A)
    original = path.read_bytes()
    client.put(_url(model), json={"source": target["source"], "updates": [
        {"id": target["id"], "before": target["value"], "value": "17.531"}
    ]}).raise_for_status()
    rows = _page(client, model, node=WIND, query="17.531 true")["rows"]
    assert [(r["id"], r["specified"], r["original"]) for r in rows] == [(target["id"], True, "4")]
    assert _page(client, model, node=WIND, source=A, query="4 false", fields="efficiency")["total"] == 2
    assert _page(client, model, node=WIND, query="4 true", fields="efficiency")["total"] == 1
    assert _page(client, model, node=WIND)["total"] == 7
    assert path.read_bytes() == original
    edited = parameter_editor.effective_file(model, A, path, parameter_editor.edits(model), tmp_path)
    pattern = b"<efficiency> 4 </efficiency>"
    start = original.index(pattern, original.index(pattern) + len(pattern))
    i = original.index(b"4", start)
    assert edited.read_bytes() == original[:i] + b"17.531" + original[i + 1:]


def test_legacy_index_upgrade_concurrently_and_restart_without_source_scan(client, model, monkeypatch):
    path = parameter_editor.source_for(model, A)
    assert _page(client, model, source=A)["total"] > 5
    base = _base(model)
    base_stamp = base.stat().st_mtime_ns
    membership = parameter_node_index._sidecar_path(base)
    assert not membership.exists()
    other = profiles.create_profile("different profile, same source")['id']
    assert parameter_editor.source_for(other, A) == path
    target = _page(client, model, source=A, fields="efficiency")["rows"][0]
    parameter_editor.save_rows(model, A, [{"id": target["id"], "before": "4", "value": "private"}])

    def forbidden(*_args, **_kwargs):
        pytest.fail("an indexed read opened or reparsed source XML")

    monkeypatch.setattr(parameter_editor, "file_rows", forbidden)
    monkeypatch.setattr(sector_tree, "_scan", forbidden)
    barrier = Barrier(6)

    def read(index):
        pid = other if index % 2 else model
        barrier.wait(timeout=10)
        return _page(client, pid, source=A, node=WIND, query="private")["total"]

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert list(pool.map(read, range(6))) == [1, 0, 1, 0, 1, 0]
    assert membership.is_file()
    assert base.stat().st_mtime_ns == base_stamp
    stamp = membership.stat().st_mtime_ns
    code = f"""
from backend.app import config
from backend.app.services import parameter_editor, parameter_node_index, sector_tree
config.PATHS.__init__(config.AppSettings(
    gcam_root={str(config.PATHS.root)!r}, data_dir={str(config.PATHS.data)!r},
))

def forbid(*args, **kwargs):
    raise AssertionError('unexpected cold read')

parameter_editor.file_rows = forbid
parameter_node_index._build = forbid
sector_tree._scan = forbid
result = parameter_editor.search_rows({model!r}, {A!r}, node={WIND!r})
assert result['total'] == 5
assert result['rows'][0]['value'] == 'private'
"""
    subprocess.run([sys.executable, "-B", "-c", code], check=True,
                   cwd=Path(__file__).resolve().parents[2], timeout=30, env={
                       **os.environ, "GCAM_STUDIO_DATA_DIR": str(config.PATHS.data),
                       "GCAM_STUDIO_GCAM_ROOT": str(config.PATHS.root),
                   })
    assert membership.stat().st_mtime_ns == stamp


@pytest.mark.parametrize("encoding", ["utf-16-be", "utf-16-le"])
def test_utf16_without_bom_shares_summary_and_row_membership(client, model, encoding):
    path = parameter_editor.source_for(model, Z)
    path.write_bytes(('<?xml version="1.0"?>' + Z_XML).encode(encoding))
    tree = {leaf["id"]: leaf for group in _nodes(client, model) for leaf in group["children"]}
    for leaf_id, count in [(WIND, 2), (BUS, 1)]:
        assert Z in tree[leaf_id]["sources"]
        page = _page(client, model, node=leaf_id, source=Z)
        assert page["total"] == count
        assert _page(client, model, node=leaf_id)["total"] == tree[leaf_id]["rows"]


def test_sidecar_invalidation_on_rule_and_source_changes(client, model, monkeypatch):
    assert _page(client, model, node=WIND, source=Z)["total"] == 2
    sidecar = parameter_node_index._sidecar_path(_base(model, Z))
    stamp = sidecar.stat().st_mtime_ns
    monkeypatch.setattr(sector_tree, "RULES_VERSION", "test-changed-rules")
    assert _page(client, model, node=WIND, source=Z)["total"] == 2
    assert sidecar.stat().st_mtime_ns != stamp
    path = parameter_editor.source_for(model, Z)
    path.write_text(Z_XML.replace("<lifetime>25</lifetime>", "<lifetime>25</lifetime><coefficient>9</coefficient>"),
                    encoding="utf-8")
    assert _page(client, model, node=WIND, source=Z)["total"] == 3


def test_row_id_collisions_across_sources_remain_independently_editable(client, model):
    # The row ID intentionally depends on the XML path, not the filename.
    xml = b'<scenario><supplysector name="electricity"><subsector name="wind"><efficiency>44</efficiency></subsector></supplysector></scenario>'
    parameter_editor.source_for(model, A).write_bytes(xml)
    parameter_editor.source_for(model, Z).write_bytes(xml)
    first, second = _page(client, model, node=WIND, limit=2)["rows"]
    assert (first["source"], second["source"]) == (A, Z)
    assert first["id"] == second["id"]
    client.put(_url(model), json={"source": second["source"], "updates": [
        {"id": second["id"], "before": "44", "value": "convert"}
    ]}).raise_for_status()
    rows = _page(client, model, node=WIND, limit=2)["rows"]
    assert [(r["source"], r["value"], r["specified"]) for r in rows] == [
        (A, "44", False), (Z, "convert", True),
    ]
    assert [r["source"] for r in _page(client, model, node=WIND, query="convert")["rows"]] == [Z]
