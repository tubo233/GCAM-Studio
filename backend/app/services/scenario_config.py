"""Inspect the inputs selected by a GCAM configuration before launching the model."""
from __future__ import annotations

import hashlib
import mmap
import re
import threading
import uuid
from dataclasses import dataclass, field
from functools import lru_cache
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

    def as_dict(self) -> dict:
        return {
            "level": self.level,
            "code": self.code,
            "message": self.message,
            "hint": self.hint,
            "components": self.components,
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


@lru_cache(maxsize=1024)
def _uses_ltg_price(path: Path, size: int, modified_ns: int) -> bool:
    # Most GCAM inputs are large sector files with no mention of the target market.
    with path.open("rb") as stream:
        if not size:
            return False
        with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as data:
            encoded = data[:4].startswith((b"\xff\xfe", b"\xfe\xff", b"\0<", b"<\0"))
            if not encoded and data.find(b"CO2_LTG") == -1 and data.find(b"&#") == -1:
                return False
        for _, node in etree.iterparse(stream, events=("end",), resolve_entities=False, no_network=True, huge_tree=True):
            # A ghgpolicy declares a trial price. A link, emission or other input must consume it.
            if (node.tag != "ghgpolicy" and
                    (node.get("name") == "CO2_LTG" or (node.text or "").strip() == "CO2_LTG")):
                return True
            node.clear()
            while node.getprevious() is not None:
                del node.getparent()[0]
    return False


def target_price_link(tree) -> dict:
    """Describe how the policy target search reaches the carbon market.

    A target runner searches for a trial price on a market (CO2_LTG for the
    long-term targets). That price only moves the model when some enabled
    component actually consumes it, for example through a
    ``<linked-policy>`` entry. Without such a consumer the objective function
    is constant, the secant solver has no slope to work with and it aborts
    with an invalid trial price.
    """
    components = [resolve_component((node.text or "").strip())
                  for node in tree.findall("./ScenarioComponents/Value")]
    target_text = tree.findtext("./Files/Value[@name='policy-target-file']", "").strip()
    target = resolve_component(target_text) if target_text else None
    result: dict = {
        "enabled": False,
        "target_file": target.name if target else "",
        "target_path": str(target) if target else "",
        "tax_name": "",
        "consumer_found": False,
        "consumer_files": [],
        "target_exists": bool(target and target.is_file()),
        "reason": "",
    }
    if not target or not target.is_file():
        result["reason"] = "目标文件不存在"
        return result
    try:
        runner = read_xml(target).getroot()
    except ValueError as exc:
        result["reason"] = str(exc)
        return result
    if runner.tag != "policy-target-runner":
        result["reason"] = f"根节点是 {runner.tag}，不是 policy-target-runner"
        return result
    tax_name = (runner.findtext("tax-name") or "CO2").strip()
    result["tax_name"] = tax_name
    if tax_name != "CO2_LTG":
        result["consumer_found"] = True
        result["reason"] = "目标文件不使用长期碳价市场"
        return result
    # Look through the enabled components for anything that consumes the trial price.
    candidates = sorted(((p, p.stat()) for p in components if p.is_file()), key=lambda item: item[1].st_size)
    consumers: list[str] = []
    for path, stat in candidates:
        try:
            if _uses_ltg_price(path, stat.st_size, stat.st_mtime_ns):
                consumers.append(path.name)
        except (OSError, etree.XMLSyntaxError):
            continue
    result["consumer_files"] = consumers
    result["consumer_found"] = bool(consumers)
    if not consumers:
        result["reason"] = "已启用的组件中没有任何文件消费该碳价"
    return result


def preflight(tree, info, *, fast_mode: bool) -> list[Finding]:
    """Run every pre-run check and return structured findings.

    Findings do not stop the model on their own; the caller decides how to
    present them. Hard problems (a missing input file) still raise.
    """
    findings: list[Finding] = []
    components = [resolve_component((node.text or "").strip())
                  for node in tree.findall("./ScenarioComponents/Value")]
    modeltime_text = tree.findtext("./Files/Value[@name='xmlInputFileName']", "").strip()
    modeltime = resolve_component(modeltime_text) if modeltime_text else None
    for path in components + ([modeltime] if modeltime else []):
        if not path.is_file():
            raise RuntimeError(f"找不到启用的模型输入：{path}。请核对当前 Profile 的配置。")
        if path in components and "policy" in [part.lower() for part in path.parts]:
            try:
                if read_xml(path).getroot().tag != "scenario":
                    findings.append(Finding(
                        WARNING, "policy_root",
                        f"{path.name} 的根节点不是 scenario。请核对文件用途。",
                    ))
            except ValueError as exc:
                findings.append(Finding(WARNING, "policy_parse", str(exc)))

    if not info["find_path"]:
        return findings

    link = target_price_link(tree)
    if not link["target_exists"]:
        raise RuntimeError(f"找不到政策目标文件：{link['target_path']}。请检查当前 Profile 的模型配置。")
    if link["reason"] and not link["consumer_found"] and link["tax_name"] == "CO2_LTG":
        # The target runner is fine, but nothing in the scenario reacts to its price.
        findings.append(Finding(
            BLOCKER, "target_price_unused",
            f"目标搜索要求为 {link['tax_name']} 市场求解碳价，但当前启用的组件中没有任何文件消费这个碳价。",
            "模型无法对该碳价作出响应，目标函数是一个常数，求解器拿不到斜率，"
            "通常在第 6 次迭代算出 nan 而中止。可行做法：关闭「全球气候目标搜索」，"
            "或启用与目标文件配套的碳市场组件（2025_target_finder.xml / 2040_target_finder.xml），"
            "让该碳价真正连接到区域的 CO2 市场。",
        ))
    elif link["reason"] and link["tax_name"] != "CO2_LTG":
        findings.append(Finding(WARNING, "target_file", f"{link['target_file']}：{link['reason']}。"))
    elif link["tax_name"] == "CO2_LTG" and link["consumer_found"]:
        findings.append(Finding(
            INFO, "target_price_ok",
            f"碳价由以下组件消费：{'、'.join(link['consumer_files'])}。",
        ))

    stop = info["stop_year"]
    period = tree.findtext("./Ints/Value[@name='stop-period']", "").strip()
    end_year = read_xml(modeltime).findtext(".//modeltime/end-year") if modeltime else None
    if fast_mode or period.isdecimal() or (stop.isdecimal() and stop != end_year):
        findings.append(Finding(
            WARNING, "target_horizon",
            f"目标搜索按模型完整时段运行至 {end_year or '模型末年'}。短期试跑可关闭政策目标搜索。",
        ))
    return findings


def validate_inputs(tree, info, *, fast_mode: bool):
    """Backwards-compatible wrapper around preflight() returning plain strings."""
    return [f.message for f in preflight(tree, info, fast_mode=fast_mode)
            if f.level != INFO]
