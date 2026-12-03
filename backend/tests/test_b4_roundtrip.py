from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from lxml import etree

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app import api, config, db, hostnet
from backend.app.services import gcam_run, jobs, parameter_editor, profiles

SRC = "input/gcamdata/xml/sample.xml"

SOURCE = (
    b'\xef\xbb\xbf<?xml version="1.0" encoding="UTF-8"?>\r\n'
    b"<!-- keep this comment -->\r\n"
    b'<scenario xmlns:g="urn:gcam">\r\n'
    b"  <world>\r\n"
    b'    <region name="SC">\r\n'
    b"      <supplysector name='electricity' note=\"keep-order\">\r\n"
    b'        <subsector name="coal">\r\n'
    b'          <technology name="coal_pp">\r\n'
    b'            <period year="2015">\r\n'
    b'              <efficiency unit="ratio"> 0.35 </efficiency>\r\n'
    b"              <lifetime><![CDATA[30]]></lifetime>\r\n"
    b"              <g:note>keep &amp; this</g:note>\r\n"
    b"            </period>\r\n"
    b'            <period year="2025">\r\n'
    b"              <efficiency> 0.35 </efficiency>\r\n"
    b"            </period>\r\n"
    b"          </technology>\r\n"
    b"        </subsector>\r\n"
    b"      </supplysector>\r\n"
    b"    </region>\r\n"
    b'    <region name="CQ">\r\n'
    b'      <supplysector name="electricity">\r\n'
    b'        <subsector name="coal">\r\n'
    b'          <technology name="coal_pp">\r\n'
    b'            <period year="2015">\r\n'
    b"              <efficiency> 0.35 </efficiency>\r\n"
    b"            </period>\r\n"
    b"          </technology>\r\n"
    b"        </subsector>\r\n"
    b"      </supplysector>\r\n"
    b"    </region>\r\n"
    b"  </world>\r\n"
    b"</scenario>\r\n"
)


@pytest.fixture
def model(tmp_path):
    old = dict(vars(config.PATHS))
    settings = config.AppSettings(
        gcam_root=str(tmp_path / "model"), data_dir=str(tmp_path / "data")
    )
    config.PATHS.__init__(settings)
    config.PATHS.ensure()
    root = config.PATHS.root
    (root / "exe").mkdir(parents=True)
    (root / "exe" / "gcam.exe").write_bytes(b"fake executable, never launched")
    (root / "exe" / "log_conf.xml").write_text(
        "<LoggerFactory><Logger><FileName>logs/main_log.txt</FileName></Logger></LoggerFactory>"
    )
    config.PATHS.baseline_xml.mkdir(parents=True)
    (config.PATHS.baseline_xml / "modeltime.xml").write_text(
        "<scenario/>", encoding="utf-8"
    )
    (config.PATHS.baseline_xml / "sample.xml").write_bytes(SOURCE)
    (root / "input" / "solution").mkdir()
    (root / "input" / "solution" / "cal_broyden_config.xml").write_text(
        "<scenario><max-model-calcs>15000</max-model-calcs></scenario>"
    )
    (root / "exe" / "configuration_china.xml").write_text(
        """<Configuration><Files>
      <Value name="xmlInputFileName">../input/gcamdata/xml/modeltime.xml</Value>
      <Value name="xmldb-location">database_basexdb</Value></Files><ScenarioComponents>
      <Value name="data">../input/gcamdata/xml/sample.xml</Value>
      <Value name="solver">../input/solution/cal_broyden_config.xml</Value>
      </ScenarioComponents><Strings/><Ints/><Bools/></Configuration>"""
    )
    db.init_db()
    pid = profiles.create_profile("b4-roundtrip")["id"]
    yield pid
    vars(config.PATHS).clear()
    vars(config.PATHS).update(old)


def test_byte_edit_changes_only_the_target_value(tmp_path):
    source = tmp_path / "source.xml"
    dest = tmp_path / "edited.xml"
    source.write_bytes(SOURCE)
    original = source.read_bytes()
    key = next(
        key
        for key, _, row in parameter_editor.file_rows(source, {"efficiency"})
        if row.get("region") == "SC" and row.get("year") == "2015"
    )

    missing = parameter_editor.apply_edits(source, {key: "0.40"}, dest)
    assert missing == 0
    assert source.read_bytes() == original

    output = dest.read_bytes()
    start = original.index(b'<region name="SC">')
    position = original.index(b"0.35", start)
    assert output == original[:position] + b"0.40" + original[position + 4 :]
    assert output.startswith(b"\xef\xbb\xbf")
    assert output.count(b"\r\n") == original.count(b"\r\n")
    assert b"<!-- keep this comment -->" in output
    assert b"name='electricity' note=\"keep-order\"" in output
    assert b'xmlns:g="urn:gcam"' in output
    assert b"<g:note>keep &amp; this</g:note>" in output


def test_same_value_nodes_in_other_years_and_regions_stay_untouched(tmp_path):
    source = tmp_path / "source.xml"
    dest = tmp_path / "edited.xml"
    source.write_bytes(SOURCE)
    original = source.read_bytes()
    keys = _keys_for_source(source)
    missing = parameter_editor.apply_edits(source, {keys[("SC", "2025")]: "0.41"}, dest)
    assert missing == 0
    output = dest.read_bytes()

    start = original.index(b'<region name="SC">')
    first = original.index(b"0.35", start)
    second = original.index(b"0.35", first + 1)
    assert output == original[:second] + b"0.41" + original[second + 4 :]
    tree = etree.fromstring(output)
    assert tree.xpath("string((//region[@name='SC']//efficiency)[1])").strip() == "0.35"
    assert tree.xpath("string((//region[@name='SC']//efficiency)[2])").strip() == "0.41"
    assert tree.xpath("string((//region[@name='CQ']//efficiency)[1])").strip() == "0.35"


def test_cdata_value_is_left_unmatched_instead_of_rewriting_xml(tmp_path):
    source = tmp_path / "source.xml"
    dest = tmp_path / "edited.xml"
    source.write_bytes(SOURCE)
    original = source.read_bytes()
    key = next(
        key
        for key, _, row in parameter_editor.file_rows(source, {"lifetime"})
    )
    missing = parameter_editor.apply_edits(source, {key: "31"}, dest)
    assert missing == 1
    assert dest.read_bytes() == original


def test_multiple_edits_and_one_unmatched_change(tmp_path):
    source = tmp_path / "source.xml"
    dest = tmp_path / "edited.xml"
    source.write_bytes(SOURCE)
    original = source.read_bytes()
    keys = _keys_for_source(source)
    missing = parameter_editor.apply_edits(
        source,
        {
            keys[("SC", "2015")]: "0.40",
            keys[("CQ", "2015")]: "0.42",
            "missing-row": "9",
        },
        dest,
    )
    assert missing == 1
    sc_position = original.index(b"0.35", original.index(b'<region name="SC">'))
    cq_position = original.index(b"0.35", original.index(b'<region name="CQ">'))
    expected = bytearray(original)
    expected[cq_position : cq_position + 4] = b"0.42"
    expected[sc_position : sc_position + 4] = b"0.40"
    assert dest.read_bytes() == bytes(expected)
    assert source.read_bytes() == original


def test_default_namespace_is_preserved(tmp_path):
    raw = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<scenario xmlns="urn:gcam"><efficiency>1</efficiency></scenario>'
    )
    source = tmp_path / "namespaced.xml"
    dest = tmp_path / "namespaced-edited.xml"
    source.write_bytes(raw)
    key = next(key for key, _, _ in parameter_editor.file_rows(source))
    missing = parameter_editor.apply_edits(source, {key: "2"}, dest)
    assert missing == 0
    position = raw.index(b">1<") + 1
    assert dest.read_bytes() == raw[:position] + b"2" + raw[position + 1 :]
    assert b'xmlns="urn:gcam"' in dest.read_bytes()


def _keys_for_source(source: Path) -> dict[tuple[str, str], str]:
    result = {}
    for key, _, row in parameter_editor.file_rows(source, {"efficiency"}):
        result[(row.get("region"), row.get("year"))] = key
    return result


def test_parameter_api_write_flows_into_effective_and_run_input(model):
    source = config.PATHS.baseline_xml / "sample.xml"
    original = source.read_bytes()
    client = TestClient(api.app, client=("127.0.0.1", 50000))
    rows = client.get(
        f"/api/profiles/{model}/parameter-rows",
        params={"source": SRC, "fields": "efficiency", "region": "SC"},
    ).json()["data"]["rows"]
    target = next(
        row for row in rows if row["year"] == "2015" and row["technology"] == "coal_pp"
    )
    response = client.put(
        f"/api/profiles/{model}/parameter-rows",
        json={
            "source": SRC,
            "updates": [
                {"id": target["id"], "before": target["value"], "value": "0.40"}
            ],
        },
    )
    assert response.status_code == 200
    assert source.read_bytes() == original

    overrides = parameter_editor.edits(model)
    effective = parameter_editor.effective_file(model, SRC, source, overrides)
    start = original.index(b'<region name="SC">')
    position = original.index(b"0.35", start)
    expected = original[:position] + b"0.40" + original[position + 4 :]
    assert effective.read_bytes() == expected
    assert effective.read_bytes().startswith(b"\xef\xbb\xbf")
    assert source.read_bytes() == original

    trial = gcam_run.run_gcam(model, dry_run=True)
    tree = etree.parse(trial["config"])
    run_input = Path(tree.findtext("ScenarioComponents/Value[@name='data']"))
    assert run_input.read_bytes() == expected
    assert source.read_bytes() == original
    assert trial["input_warnings"] == []

    cached = parameter_editor.effective_file(model, SRC, source, overrides)
    assert cached == effective
    assert cached.read_bytes() == expected

    response = client.put(
        f"/api/profiles/{model}/parameter-rows", json={"source": SRC, "clear": True}
    )
    assert response.status_code == 200
    cleared = parameter_editor.effective_file(
        model, SRC, source, parameter_editor.edits(model)
    )
    assert cleared == source
    assert cleared.read_bytes() == original
    second_trial = gcam_run.run_gcam(model, dry_run=True)
    second_tree = etree.parse(second_trial["config"])
    second_input = Path(
        second_tree.findtext("ScenarioComponents/Value[@name='data']")
    )
    assert second_input.read_bytes() == original
    assert source.read_bytes() == original


def test_parameter_api_write_requires_local_and_idle_profile(model, monkeypatch):
    monkeypatch.setattr(hostnet, "local_ip_addresses", lambda: set())
    local = TestClient(api.app, client=("127.0.0.1", 50000))
    lan = TestClient(api.app, client=("192.168.10.20", 50000))
    url = f"/api/profiles/{model}/parameter-rows"
    source = config.PATHS.baseline_xml / "sample.xml"
    row_id = _keys_for_source(source)[("SC", "2015")]
    override_file = parameter_editor.edit_file(model)
    initial = {"source": SRC, "updates": [{"id": row_id, "before": "0.35", "value": "0.40"}]}

    assert lan.put(url, json=initial).status_code == 403
    assert not override_file.exists()
    assert local.put(url, json=initial).status_code == 200
    assert parameter_editor.edits(model) == {SRC: {row_id: "0.40"}}
    saved = override_file.read_bytes()

    update = {"source": SRC, "updates": [{"id": row_id, "before": "0.40", "value": "0.45"}]}
    clear = {"source": SRC, "clear": True}
    for payload in (update, clear):
        assert lan.put(url, json=payload).status_code == 403
        assert override_file.read_bytes() == saved

    job = jobs.Job(id="parameter-save-test", kind="run", title="test", profile_id=model)
    monkeypatch.setattr(jobs.MANAGER, "jobs", {job.id: job})
    for status in ("queued", "running"):
        job.status = status
        for payload in (update, clear):
            assert local.put(url, json=payload).status_code == 409
            assert override_file.read_bytes() == saved
    assert source.read_bytes() == SOURCE


def test_unmatched_edits_keep_source_intact_and_warn(model):
    source = config.PATHS.baseline_xml / "sample.xml"
    original = source.read_bytes()
    warnings: list[str] = []
    effective = parameter_editor.effective_file(
        model,
        SRC,
        source,
        {SRC: {"missing-row-key": "9"}},
        warnings=warnings,
    )
    assert effective.read_bytes() == original
    assert source.read_bytes() == original
    assert len(warnings) == 1
    assert "找不到对应参数" in warnings[0]


INPUT_SOURCE = (
    b'\xef\xbb\xbf<?xml version="1.0" encoding="UTF-8"?>\r\n'
    b'<scenario><world><region name="AH">'
    b'<pass-through-sector name="base load generation">'
    b'<subsector name="coal"><stub-technology name="coal_base_conv pul">'
    b'<period year="2025"><minicam-energy-input name="regional coal">'
    b"<market-name>Market A</market-name>"
    b"<efficiency> 0.2641 </efficiency>"
    b"</minicam-energy-input><share-weight>1</share-weight></period>"
    b'<period year="2030"><minicam-energy-input name="regional coal">'
    b"<efficiency> 0.2641 </efficiency>"
    b"<market-name>Market B</market-name>"
    b"</minicam-energy-input><share-weight>1</share-weight></period>"
    b"</stub-technology></subsector></pass-through-sector></region>"
    b'<region name="CQ"><pass-through-sector name="base load generation">'
    b'<subsector name="coal"><stub-technology name="coal_base_conv pul">'
    b'<period year="2025"><minicam-energy-input name="regional coal">'
    b"<market-name>Market A</market-name>"
    b"<efficiency> 0.2641 </efficiency>"
    b"</minicam-energy-input></period>"
    b"</stub-technology></subsector></pass-through-sector></region>"
    b"</world></scenario>\r\n"
)


def test_minicam_market_rows_edit_only_the_exact_target_bytes(tmp_path):
    source = tmp_path / "inputs.xml"
    dest = tmp_path / "inputs-edited.xml"
    source.write_bytes(INPUT_SOURCE)
    original = source.read_bytes()
    keys = {
        (row.get("region"), row.get("year"), row.get("market")): key
        for key, _, row in parameter_editor.file_rows(source, {"efficiency"})
    }
    assert set(keys) == {
        ("AH", "2025", "Market A"),
        ("AH", "2030", "Market B"),
        ("CQ", "2025", "Market A"),
    }

    missing = parameter_editor.apply_edits(
        source, {keys[("AH", "2030", "Market B")]: "0.2700"}, dest
    )
    assert missing == 0
    assert source.read_bytes() == original
    output = dest.read_bytes()

    first = original.index(b"0.2641")
    second = original.index(b"0.2641", first + 1)
    assert output == (
        original[:second] + b"0.2700" + original[second + 6 :]
    )
    assert output.startswith(b"\xef\xbb\xbf")
    assert output.count(b"<market-name>Market A</market-name>") == 2
    assert output.count(b"<market-name>Market B</market-name>") == 1
    tree = etree.fromstring(output)
    values = tree.xpath("//efficiency/text()")
    assert [value.strip() for value in values] == ["0.2641", "0.2700", "0.2641"]


@pytest.mark.parametrize("encoding", ["UTF-8", "ISO-8859-1"])
def test_large_materialize_scans_only_to_match_then_copies_original_bytes(tmp_path, monkeypatch, encoding):
    from backend.app.services import parameter_xml_edit

    source = tmp_path / "source.xml"
    dest = tmp_path / "effective.xml"
    raw = (
        f'<?xml version="1.0" encoding="{encoding}"?>\r\n<scenario>'
        '<minicam-energy-input name="fioul"><efficiency> 0.35 </efficiency>'
        '<market-name>Marché A</market-name></minicam-energy-input>'
        + '<!-- préservé -->\r\n<efficiency>99</efficiency>' * 5000
        + '</scenario>'
    ).encode(encoding)
    if encoding == "UTF-8":
        raw = b"\xef\xbb\xbf" + raw
    source.write_bytes(raw)
    monkeypatch.setattr(parameter_editor, "_TREE_MAX_BYTES", 512)
    monkeypatch.setattr(parameter_xml_edit, "_COPY_CHUNK", 97)
    key = next(key for key, _, _ in parameter_editor.file_rows(source, {"efficiency"}))
    read_bytes = Path.read_bytes

    def reject_full_source_read(path):
        assert path != source
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", reject_full_source_read)
    parsed = []
    scanned = []
    row_context = parameter_editor._row_context
    scan_rows = parameter_xml_edit.scan_rows

    def count_element(node, *args, **kwargs):
        parsed.append(node.tag)
        return row_context(node, *args, **kwargs)

    def count_span(data, codec):
        for span in scan_rows(data, codec):
            scanned.append(span.tag)
            yield span

    monkeypatch.setattr(parameter_editor, "_row_context", count_element)
    monkeypatch.setattr(parameter_xml_edit, "scan_rows", count_span)
    assert parameter_editor.apply_edits(source, {key: "0.4"}, dest) == 0
    assert parsed == ["scenario", "minicam-energy-input", "efficiency"]
    assert scanned == ["efficiency"]
    assert read_bytes(dest) == raw.replace(b" 0.35 ", b" 0.4 ", 1)
    assert read_bytes(source) == raw
