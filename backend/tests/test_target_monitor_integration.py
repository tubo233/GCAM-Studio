"""Run-level integration for target-progress reminders in ``gcam_run.run_gcam``."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from lxml import etree

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.tests.test_run_pipeline import model  # noqa: F401  pytest fixture
from backend.app import config
from backend.app.services import gcam_run, profiles, target_progress

TARGET_LOG = "target_finder_log.txt"


def _set_value(tree, group: str, name: str, value: str) -> None:
    parent = tree.find(group)
    if parent is None:
        parent = etree.SubElement(tree.getroot(), group)
    node = next((item for item in parent.findall("Value") if item.get("name") == name), None)
    if node is None:
        node = etree.SubElement(parent, "Value", name=name)
    node.text = value


def _setup_find_path(profile_id: str, *, tax_name: str = "CO2_LTG") -> Path:
    config_path = profiles.profile_dir(profile_id) / "config.xml"
    tree = etree.parse(str(config_path))
    policy = config.PATHS.policy_dir
    policy.mkdir(parents=True, exist_ok=True)
    target = policy / "target.xml"
    target.write_text(
        f"<policy-target-runner><tax-name>{tax_name}</tax-name></policy-target-runner>",
        encoding="utf-8",
    )
    _set_value(tree, "Bools", "find-path", "1")
    _set_value(tree, "Ints", "stop-year", "2100")
    _set_value(tree, "Files", "policy-target-file", str(target))
    link = policy / "link.xml"
    link.write_text(
        f"<scenario><world><region name='China'><linked-ghg-policy name='link'>"
        f"<linked-policy>{tax_name}</linked-policy>"
        f"</linked-ghg-policy></region></world></scenario>",
        encoding="utf-8",
    )
    etree.SubElement(tree.find("ScenarioComponents"), "Value", name="carbon-link").text = str(link)
    tree.write(str(config_path), encoding="UTF-8", xml_declaration=True, pretty_print=True)
    (config.PATHS.baseline_xml / "modeltime.xml").write_text(
        "<scenario><modeltime><end-year>2100</end-year></modeltime></scenario>",
        encoding="utf-8",
    )
    return target


def _target_log(status: int) -> tuple[str, str, str]:
    """Return log chunks around the two on_tick calls that expose a plateau."""
    prefix = (
        "Starting new scenario: Integration\n\n"
        "Setting up scenario: name= Integration\n"
        "target type: forcing\n"
        "tax name: CO2_LTG\n"
        "target value: 4.5\n\n"
        "Solving for the initial target. Performing the baseline run.\n"
        "Policy Target Runner:  scenario dispatch #0\n\n"
        "Current: 5.91294 Target: 4.5 In year: 2061\n"
        "Attempting to solve target. Iteration: 1 "
        "The current trial is: (5, -1); (1, 31.3987)\n"
        "Iteration 1 trial value = 5\n"
        "Policy Target Runner:  scenario dispatch #1\n\n"
        "Scenario run complete.  Return status = 0\n"
        "Current: 6.5556 Target: 4.5 In year: 2100\n"
    )
    plateau = (
        "Attempting to solve target. Iteration: 2 "
        "The current trial is: (0.0290576, -1); (5, 45.6801)\n"
        "Iteration 2 trial value = 0.0290576\n"
        "Policy Target Runner:  scenario dispatch #2\n\n"
        "Scenario run complete.  Return status = 0\n"
        "Current: 6.5556 Target: 4.5 In year: 2100\n"
    )
    suffix = f"Target finding for all years completed with status {status}.\n"
    return prefix, plateau, suffix


def _streaming_stub(record: dict, *, status: int = 1, messages: list[str] | None = None):
    def process(cmd, **kwargs):
        run_dir = kwargs["log_path"].parent
        record["run_dir"] = run_dir
        record["on_tick"] = kwargs.get("on_tick")
        database = run_dir / "database_basexdb"
        database.mkdir()
        (database / "tbl.basex").touch()
        report = run_dir / "logs" / TARGET_LOG
        report.parent.mkdir(parents=True, exist_ok=True)
        prefix, plateau, suffix = _target_log(status)
        report.write_text(prefix, encoding="utf-8")
        tick = kwargs.get("on_tick")
        if tick is not None:
            tick()
        with report.open("a", encoding="utf-8") as handle:
            handle.write(plateau)
        if tick is not None:
            tick()
        if messages is not None:
            record["warnings_at_second_tick"] = [
                message for message in messages if "政策目标搜索提醒" in message
            ]
        with report.open("a", encoding="utf-8") as handle:
            handle.write(suffix)
        if tick is not None:
            tick()
        kwargs["log_fn"]("All model periods solved correctly.")
        return 0

    return process


def _plain_streaming_stub(record: dict):
    def process(cmd, **kwargs):
        record["on_tick_present"] = "on_tick" in kwargs
        database = kwargs["log_path"].parent / "database_basexdb"
        database.mkdir()
        (database / "tbl.basex").touch()
        kwargs["log_fn"]("All model periods solved correctly.")
        return 0

    return process


def test_find_path_plateau_warns_once_but_run_still_succeeds(model, monkeypatch):
    _setup_find_path(model)
    record: dict = {}
    messages: list[str] = []
    monkeypatch.setattr(
        gcam_run, "run_streaming", _streaming_stub(record, status=1, messages=messages)
    )

    result = gcam_run.run_gcam(model, log_fn=messages.append)

    assert result["status"] == "success"
    assert result["target_status"] == "1"
    assert callable(record["on_tick"])
    assert Path(result["run_dir"]) == record["run_dir"]
    assert len(record["warnings_at_second_tick"]) == 1
    warnings = result["target_progress_warnings"]
    assert len(warnings) == 1
    assert "政策目标搜索提醒" in warnings[0]
    assert "2100" in warnings[0] and "6.5556" in warnings[0]
    assert "不会终止进程" in warnings[0]
    assert warnings[0] in messages
    assert sum("政策目标搜索提醒" in message for message in messages) == 1
    saved = gcam_run.list_runs(model)[0]
    assert saved["target_progress_warnings"] == warnings


def test_warning_does_not_mask_a_failed_target_status(model, monkeypatch):
    _setup_find_path(model)
    record: dict = {}
    monkeypatch.setattr(gcam_run, "run_streaming", _streaming_stub(record, status=0))

    with pytest.raises(RuntimeError, match="未达标"):
        gcam_run.run_gcam(model)

    saved = gcam_run.list_runs(model)[0]
    assert saved["status"] == "failed"
    assert len(saved["target_progress_warnings"]) == 1
    assert "不会终止进程" in saved["target_progress_warnings"][0]


def test_monitor_exception_never_blocks_the_model_run(model, monkeypatch):
    _setup_find_path(model)
    record: dict = {}

    def explode(self, *, final=False):
        raise RuntimeError("monitor exploded")

    monkeypatch.setattr(target_progress.TargetProgressMonitor, "poll", explode)
    monkeypatch.setattr(gcam_run, "run_streaming", _streaming_stub(record, status=1))

    result = gcam_run.run_gcam(model)

    assert result["status"] == "success"
    assert result["target_status"] == "1"
    assert result.get("target_progress_warnings", []) == []


def test_monitor_setup_exception_never_blocks_the_model_run(model, monkeypatch):
    _setup_find_path(model)
    record: dict = {}

    def broken_factory(*args, **kwargs):
        raise RuntimeError("monitor setup exploded")

    monkeypatch.setattr(target_progress, "target_progress_monitor", broken_factory)
    monkeypatch.setattr(gcam_run, "run_streaming", _streaming_stub(record, status=1))

    result = gcam_run.run_gcam(model)

    assert result["status"] == "success"
    assert result["target_status"] == "1"
    assert result["target_progress_warnings"] == []


def test_non_target_run_keeps_the_original_run_streaming_call(model, monkeypatch):
    record: dict = {}
    monkeypatch.setattr(gcam_run, "run_streaming", _plain_streaming_stub(record))

    result = gcam_run.run_gcam(model)

    assert result["status"] == "success"
    assert record["on_tick_present"] is False
    assert result["target_progress_warnings"] == []
