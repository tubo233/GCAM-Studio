"""Parameter-page write guards: host-only edits, CSRF, busy and conflicts.

These tests pin the split between the read-only parameter views (still open to
LAN clients) and the two save routes (host only), while keeping maintenance
busy at the top-level ``code=busy`` and active scenario tasks as real 409s.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app import api, config, db
from backend.app.services import jobs, parameter_editor, profiles

SRC = "input/gcamdata/xml/sample.xml"
LOCAL_CLIENT = ("127.0.0.1", 50000)
LAN_CLIENT = ("192.168.10.20", 50000)

HOST_ONLY_DETAIL = "只有运行模型的电脑可以修改模型参数。"
PROFILE_BUSY_DETAIL = "当前方案有任务正在排队或运行，请在任务结束后保存参数。"
ORIGIN_REJECTED = {
    "detail": "此操作只能在运行模型的电脑上进行。",
    "code": "local_only",
}
MAINTENANCE_BUSY = {
    "detail": "环境维护中，请结束后再提交任务。",
    "code": "busy",
}

SAMPLE = """<?xml version="1.0" encoding="UTF-8"?>
<scenario><world><region name="SC">
  <supplysector name="electricity">
    <subsector name="coal">
      <technology name="coal_pp">
        <period year="2025">
          <efficiency>0.35</efficiency>
          <share-weight>1</share-weight>
        </period>
      </technology>
    </subsector>
  </supplysector>
</region></world></scenario>
"""

CONFIG = """<Configuration><Files>
  <Value name="xmlInputFileName">../input/gcamdata/xml/modeltime.xml</Value>
</Files><ScenarioComponents>
  <Value name="sample">../input/gcamdata/xml/sample.xml</Value>
</ScenarioComponents><Strings/><Ints/><Bools/></Configuration>"""


@pytest.fixture
def profile(tmp_path):
    old = dict(vars(config.PATHS))
    settings = config.AppSettings(
        gcam_root=str(tmp_path / "model"), data_dir=str(tmp_path / "data")
    )
    config.PATHS.__init__(settings)
    config.PATHS.ensure()
    config.PATHS.baseline_xml.mkdir(parents=True)
    (config.PATHS.baseline_xml / "sample.xml").write_text(SAMPLE, encoding="utf-8")
    config.PATHS.exe_dir.mkdir(parents=True)
    (config.PATHS.exe_dir / "configuration_china.xml").write_text(CONFIG, encoding="utf-8")
    db.init_db()
    parameter_editor.clear_row_cache()
    pid = profiles.create_profile("b4-parameter-errors")["id"]
    try:
        yield pid
    finally:
        parameter_editor.clear_row_cache()
        vars(config.PATHS).clear()
        vars(config.PATHS).update(old)


def _client(host=LOCAL_CLIENT, base_url="http://127.0.0.1") -> TestClient:
    return TestClient(api.app, base_url=base_url, client=host)


def _rows_url(pid: str) -> str:
    return f"/api/profiles/{pid}/parameter-rows"


def _source_url(pid: str) -> str:
    return f"/api/profiles/{pid}/parameter-source"


def _first_row(client: TestClient, pid: str) -> dict:
    response = client.get(_rows_url(pid), params={"source": SRC, "limit": 1})
    assert response.status_code == 200, response.text
    rows = response.json()["data"]["rows"]
    assert rows
    return rows[0]


def _row_body(row: dict, value: str) -> dict:
    return {
        "source": SRC,
        "updates": [{"id": row["id"], "before": row["value"], "value": value}],
    }


def _source_body(text: str | None = None) -> dict:
    return {
        "source": SRC,
        "text": SAMPLE if text is None else text,
    }


def _assert_no_parameter_writes(pid: str) -> None:
    assert not parameter_editor.edit_file(pid).is_file()
    assert not parameter_editor.raw_overlay(pid, SRC).is_file()


def test_parameter_reads_stay_open_to_lan_clients(profile):
    row = _first_row(_client(), profile)
    lan = _client(LAN_CLIENT, base_url="http://192.168.10.20:8765")
    # Read-only views keep working for LAN clients even when a browser marks
    # the request as cross-site; only the save routes are host-only.
    headers = {"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"}

    listed = lan.get(
        f"/api/profiles/{profile}/parameter-sources", params={"fields": "efficiency"},
        headers=headers,
    )
    assert listed.status_code == 200, listed.text
    assert SRC in listed.json()["data"]

    rows = lan.get(
        _rows_url(profile), params={"source": SRC, "fields": "efficiency"},
        headers=headers,
    )
    assert rows.status_code == 200, rows.text
    assert any(item["id"] == row["id"] for item in rows.json()["data"]["rows"])

    source = lan.get(
        _source_url(profile), params={"source": SRC}, headers=headers,
    )
    assert source.status_code == 200, source.text
    data = source.json()["data"]
    assert data["kind"] == "xml"
    assert "<efficiency>0.35</efficiency>" in data["text"]

    assert not parameter_editor.edit_file(profile).is_file()


def test_parameter_saves_are_host_only(profile):
    row = _first_row(_client(), profile)
    lan = _client(LAN_CLIENT, base_url="http://192.168.10.20:8765")

    for url, body in (
        (_rows_url(profile), _row_body(row, "0.36")),
        (_source_url(profile), _source_body()),
    ):
        response = lan.put(url, json=body)
        assert response.status_code == 403, response.text
        assert response.json() == {"detail": HOST_ONLY_DETAIL}

    _assert_no_parameter_writes(profile)


@pytest.mark.parametrize(
    "headers",
    [
        {"Sec-Fetch-Site": "cross-site"},
        {"Origin": "https://untrusted.example"},
        {"Origin": "null"},
        {"Referer": "https://untrusted.example/page"},
    ],
)
def test_parameter_saves_reject_cross_site_browser_requests(profile, headers):
    row = _first_row(_client(), profile)
    client = _client()

    for url, body in (
        (_rows_url(profile), _row_body(row, "0.36")),
        (_source_url(profile), _source_body()),
    ):
        response = client.put(url, json=body, headers=headers)
        assert response.status_code == 403, (url, headers, response.text)
        assert response.json() == ORIGIN_REJECTED

    _assert_no_parameter_writes(profile)


def test_parameter_saves_reject_untrusted_host_header(profile):
    row = _first_row(_client(), profile)
    rebound = _client(base_url="http://untrusted.example")

    for url, body in (
        (_rows_url(profile), _row_body(row, "0.36")),
        (_source_url(profile), _source_body()),
    ):
        response = rebound.put(url, json=body)
        assert response.status_code == 403, response.text
        assert response.json() == ORIGIN_REJECTED

    _assert_no_parameter_writes(profile)


def test_host_same_origin_can_save_parameters(profile):
    client = _client()
    row = _first_row(client, profile)
    assert row["value"] == "0.35"
    headers = {"Origin": "http://127.0.0.1:5173", "Sec-Fetch-Site": "same-site"}

    saved = client.put(_rows_url(profile), json=_row_body(row, "0.36"), headers=headers)
    assert saved.status_code == 200, saved.text
    assert saved.json() == {"ok": True}

    updated = _first_row(client, profile)
    assert updated["value"] == "0.36"
    assert updated["original"] == "0.35"
    assert updated["specified"] is True

    # The exact-write contract is unchanged: a stale "before" is rejected.
    stale = client.put(_rows_url(profile), json=_row_body({"id": row["id"], "value": "0.35"}, "0.40"))
    assert stale.status_code == 400, stale.text
    assert "已被修改" in stale.json()["detail"]

    edited = SAMPLE.replace("<efficiency>0.35</efficiency>", "<efficiency>0.37</efficiency>")
    raw_saved = client.put(_source_url(profile), json=_source_body(edited), headers=headers)
    assert raw_saved.status_code == 200, raw_saved.text
    overlay = parameter_editor.raw_overlay(profile, SRC)
    assert overlay.is_file()
    assert "<efficiency>0.37</efficiency>" in overlay.read_text("utf-8")


@pytest.mark.parametrize("status", ["queued", "running"])
def test_active_scenario_task_is_a_real_conflict_not_busy(profile, status):
    row = _first_row(_client(), profile)
    client = _client()
    job = jobs.Job(
        id=f"b4-parameter-errors-{status}",
        kind="run",
        title="B4 parameter conflict fixture",
        status=status,
        profile_id=profile,
    )
    jobs.MANAGER.jobs[job.id] = job
    try:
        for url, body in (
            (_rows_url(profile), _row_body(row, "0.36")),
            (_source_url(profile), _source_body()),
        ):
            response = client.put(url, json=body)
            assert response.status_code == 409, response.text
            payload = response.json()
            assert payload == {"detail": PROFILE_BUSY_DETAIL}
            assert "code" not in payload
    finally:
        jobs.MANAGER.jobs.pop(job.id, None)

    _assert_no_parameter_writes(profile)


def test_maintenance_busy_stays_top_level_busy(profile):
    row = _first_row(_client(), profile)
    client = _client()
    with jobs.MANAGER.maintenance_gate("b4-parameter-errors", "B4 parameter maintenance"):
        for url, body in (
            (_rows_url(profile), _row_body(row, "0.36")),
            (_source_url(profile), _source_body()),
        ):
            response = client.put(url, json=body)
            assert response.status_code == 409, response.text
            assert response.json() == MAINTENANCE_BUSY

    _assert_no_parameter_writes(profile)
