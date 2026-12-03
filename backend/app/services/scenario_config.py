"""Inspect the inputs selected by a GCAM configuration before launching the model."""
from __future__ import annotations

import hashlib
import re
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath

from lxml import etree

from ..config import PATHS

# Severity levels used by preflight findings.
BLOCKER = "blocker"
WARNING = "warning"
INFO = "info"


@dataclass
class Finding:
    """A single preflight observation about the current configuration."""

    level: str
    code: str
    message: str
    hint: str = ""
    components: list[str] = field(default_factory=list)
    fixes: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "level": self.level,
            "code": self.code,
            "message": self.message,
            "hint": self.hint,
            "components": self.components,
            "fixes": self.fixes,
        }


def read_xml(path: Path):
    try:
        return etree.parse(str(path), etree.XMLParser(resolve_entities=False, no_network=True))
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"{path.name} 第 {exc.lineno} 行 XML 无法解析：{exc.msg}") from exc


def resolve_component(path_text: str) -> Path:
    """Expand a component path from a configuration file into a real file.

    Configurations store paths relative to the model's exe directory, e.g.
    ``../input/gcamdata/xml/hector.xml``. Absolute paths are kept as they are.
    """
    raw = (path_text or "").strip()
    if not raw:
        return Path(raw)
    path = Path(raw)
    if path.is_absolute():
        return path
    return (PATHS.exe_dir / path).resolve()


def parse_config(raw: bytes):
    try:
        return etree.fromstring(raw, etree.XMLParser(resolve_entities=False, no_network=True))
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"主配置第 {exc.lineno} 行 XML 无法解析：{exc.msg}。可导入手工主配置修复当前 Profile。") from exc


def imported_config(raw: bytes):
    """Repair only the two unambiguous standalone typos found in China templates."""
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    try:
        root = etree.fromstring(raw, parser)
        repairs = 0
    except etree.XMLSyntaxError:
        raw, n = re.subn(rb'(?m)^([ \t]*)<--(Value\b[^<\r\n]*>[^<\r\n]*</Value-->)', rb'\1<!--\2', raw)
        raw, m = re.subn(rb'(?m)^([ \t]*<Value\s+name\s*=\s*"bio_elec_w_feed_limit"\s*>[^<\r\n]*/water_elec_liquids_limits\.xml)</Value-->', rb'\1</Value>', raw)
        repairs = n + m
        try:
            root = etree.fromstring(raw, parser)
        except etree.XMLSyntaxError as exc:
            raise ValueError(f"主配置第 {exc.lineno} 行 XML 无法解析：{exc.msg}") from exc
    if root.tag != "Configuration" or root.getroottree().docinfo.doctype:
        raise ValueError("请选择 GCAM 主配置 XML（Configuration 根节点，不支持 DTD）。")
    return raw, repairs


def portable_import(raw: bytes, model_root: Path):
    """Rebase only input paths belonging to the same missing installation as modeltime."""
    root = parse_config(raw)
    modeltime = PureWindowsPath(root.findtext("./Files/Value[@name='xmlInputFileName']", "").strip())
    if not modeltime.is_absolute() or tuple(p.lower() for p in modeltime.parts[-4:-1]) != ("input", "gcamdata", "xml"):
        return raw, 0
    old_root = modeltime.parents[3]
    if Path(old_root).is_dir():
        return raw, 0
    updated = 0
    for node in root.findall("Files/Value") + root.findall("ScenarioComponents/Value"):
        path = PureWindowsPath((node.text or "").strip())
        if path.is_relative_to(old_root / "input"):
            rel = path.relative_to(old_root)
            if ".." not in rel.parts and model_root.joinpath(*rel.parts).is_file():
                node.text = "../" + rel.as_posix()
                updated += 1
    return (etree.tostring(root.getroottree(), encoding="UTF-8", xml_declaration=True) if updated else raw), updated


_write_lock = threading.Lock()


class ConfigChanged(ValueError):
    pass


def write_config(path: Path, raw: bytes, expected_revision: str | None = None):
    tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_bytes(raw)
        with _write_lock:
            if expected_revision and revision(path.read_bytes()) != expected_revision:
                raise ConfigChanged("此配置已更新，请重新加载后再保存。")
            tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def summary(root):
    components = [v.text.strip() for v in root.findall("./ScenarioComponents/Value") if v.text and v.text.strip()]
    def filename(value):
        return value.replace("\\", "/").rsplit("/", 1)[-1]
    def policies(values):
        return [filename(p) for p in values if "/policy/" in ("/" + p.replace("\\", "/")).lower()]
    disabled = []
    for comment in root.xpath("./ScenarioComponents/comment()"):
        disabled.extend(re.findall(r'>\s*([^<>]*?\.xml)\s*</Value\b', comment.text or "", re.I))
    enabled = {v.get("name") for v in root.findall("./Bools/Value") if (v.text or "").strip().lower() in {"1", "true"}}
    active_policies = policies(components)
    return {
        "socioeconomics": [filename(p) for p in components if filename(p).lower().startswith("socioeconomics")],
        "policies": active_policies, "commented_policies": [p for p in policies(disabled) if p not in active_policies],
        "component_count": len(components), "find_path": "find-path" in enabled and "BatchMode" not in enabled,
        "target_file": filename(root.findtext("./Files/Value[@name='policy-target-file']", "").strip()),
        "scenario_name": root.findtext("./Strings/Value[@name='scenarioName']", "").strip(),
        "stop_year": root.findtext("./Ints/Value[@name='stop-year']", "").strip(),
    }


def apply_template(exe_dir: Path, filename: str, current: list[dict]) -> list[dict]:
    """Replace bundled model components, retaining custom additions near their original anchors."""
    if Path(filename).name != filename or not filename.startswith("configuration") or not filename.endswith(".xml"):
        raise ValueError("请选择模型目录中的配置模板。")
    selected = exe_dir / filename
    if not selected.is_file():
        raise ValueError("模板文件不存在。")

    def key(value):
        name = "/" + value.replace("\\", "/").casefold()
        return name.split("/input/", 1)[-1]

    def rows(path):
        raw, _ = imported_config(path.read_bytes())
        return [{"name": el.get("name", ""), "value": (el.text or "").strip()}
                for el in parse_config(raw).findall("./ScenarioComponents/Value")]

    desired = rows(selected)
    standard = set()
    for path in exe_dir.glob("configuration*.xml"):
        if not re.fullmatch(r"configuration(?:_china(?:_ssp[1-5])?)?\.xml", path.name, re.I):
            continue
        try:
            standard.update(key(row["value"]) for row in rows(path))
        except ValueError:
            continue
    # Policies belong to the user's experiment; keep active entries including repeated loads.
    active_keys = {key(row["value"]) for row in current}
    desired = [r for r in desired if not (key(r["value"]).startswith("policy/") and key(r["value"]) in active_keys)]
    anchors = {key(row["value"]): i for i, row in enumerate(desired)}
    insert_at = len(desired)
    retained = [[] for _ in range(len(desired) + 1)]
    for row in reversed(current):
        k = key(row["value"])
        if k in anchors:
            insert_at = min(insert_at, anchors[k])
        elif k not in standard or k.startswith("policy/"):
            retained[insert_at].append(row)
    result = []
    for index, bucket in enumerate(retained):
        result.extend(reversed(bucket))
        if index < len(desired):
            result.append(desired[index])
    return result


def revision(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def validate_inputs(tree, info, *, fast_mode: bool):
    """Legacy wrapper around the unified preflight report.

    New callers should use ``services.preflight`` so they can present errors,
    warnings and uncertainty separately.
    """
    from . import preflight as unified_preflight

    report = unified_preflight.evaluate_tree(tree, info, fast_mode=fast_mode)
    if report["errors"]:
        raise RuntimeError("\n".join(report["error_messages"]))
    return report["warning_messages"]


def preflight(tree, info, *, fast_mode: bool, editor_profile_id: str | None = None) -> list[Finding]:
    """Expose the configuration-only check in the /preflight findings format."""
    from . import preflight as unified_preflight

    report = unified_preflight.evaluate_tree(
        tree, info, fast_mode=fast_mode, editor_profile_id=editor_profile_id,
    )
    return preflight_findings(report)


def preflight_findings(report: dict) -> list[Finding]:
    codes = {
        "input_file_missing": "missing_input",
        "carbon_price_missing": "target_price_unused",
        "policy_root_unexpected": "policy_root",
        "policy_xml_invalid": "policy_parse",
    }
    findings = [
        Finding(
            BLOCKER if issue["severity"] == "error" else WARNING,
            codes.get(issue["code"], issue["code"]),
            issue["message"],
            ("请启用与目标文件配套的区域碳市场组件，或关闭「全球气候目标搜索」。"
             if issue["code"] == "carbon_price_missing" else issue.get("detail", "")),
            [issue["file"]] if issue.get("file") else [],
            list(issue.get("fixes") or []),
        )
        for issue in report["issues"]
    ]
    consumption = report["policy_consumption"]
    if consumption["status"] == "consumed":
        files = list(dict.fromkeys(item["file"] for item in consumption["evidence"] if item.get("file")))
        names = "、".join(Path(path).name for path in files)
        findings.append(Finding(
            INFO, "target_price_ok",
            f"目标碳价市场 {consumption['target']} 已有价格连接。" + (f"生效组件：{names}。" if names else ""),
            components=files,
        ))
    return findings
