"""Tests for A1 Java/R runtime readiness, PE inspection, normalization, and lockfile checks."""
from __future__ import annotations

import json
import os
import struct
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend.app import api, config
from backend.app.services import diagnostics, runtime_probe


def _make_pe(
    path: Path,
    *,
    machine: int = runtime_probe.IMAGE_FILE_MACHINE_AMD64,
    magic: int | None = runtime_probe.PE32_PLUS_MAGIC,
    size_of_optional_header: int | None = None,
    e_lfanew: int = 0x80,
) -> Path:
    """Create a minimal valid or intentionally skewed Windows PE binary on disk."""
    path.parent.mkdir(parents=True, exist_ok=True)
    opt_size = (0xF0 if magic == runtime_probe.PE32_PLUS_MAGIC else 0xE0) if size_of_optional_header is None else size_of_optional_header
    total = max(e_lfanew + 0x40, 0x100)
    buf = bytearray(total)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, e_lfanew)
    buf[e_lfanew : e_lfanew + 4] = b"PE\x00\x00"
    struct.pack_into("<HHIIIHH", buf, e_lfanew + 4, machine, 1, 0, 0, 0, opt_size, 0x0022)
    if opt_size >= 2 and magic is not None:
        struct.pack_into("<H", buf, e_lfanew + 24, magic)
    path.write_bytes(bytes(buf))
    return path


def _make_java_tree(
    root: Path,
    *,
    layout: str = "modern",  # "modern", "jdk8", "jre", "missing_dll"
    java_machine: int = runtime_probe.IMAGE_FILE_MACHINE_AMD64,
    java_magic: int | None = runtime_probe.PE32_PLUS_MAGIC,
    dll_machine: int = runtime_probe.IMAGE_FILE_MACHINE_AMD64,
    dll_magic: int | None = runtime_probe.PE32_PLUS_MAGIC,
    release_implementor: str | None = None,
) -> tuple[Path, Path | None]:
    if layout == "jdk8":
        java_exe = _make_pe(root / "bin" / "java.exe", machine=java_machine, magic=java_magic)
        _make_pe(root / "jre" / "bin" / "java.exe", machine=java_machine, magic=java_magic)
        jvm_dll = _make_pe(root / "jre" / "bin" / "server" / "jvm.dll", machine=dll_machine, magic=dll_magic)
    elif layout == "jre":
        java_exe = _make_pe(root / "bin" / "java.exe", machine=java_machine, magic=java_magic)
        jvm_dll = _make_pe(root / "bin" / "server" / "jvm.dll", machine=dll_machine, magic=dll_magic)
    elif layout == "missing_dll":
        java_exe = _make_pe(root / "bin" / "java.exe", machine=java_machine, magic=java_magic)
        jvm_dll = None
    else:
        java_exe = _make_pe(root / "bin" / "java.exe", machine=java_machine, magic=java_magic)
        jvm_dll = _make_pe(root / "bin" / "server" / "jvm.dll", machine=dll_machine, magic=dll_magic)

    if release_implementor:
        (root / "release").write_text(f'IMPLEMENTOR="{release_implementor}"\n', encoding="utf-8")
    return java_exe, jvm_dll


def _write_renv_lock(gcam_root: Path, r_version: str | None, *, packages: dict | None = None, raw: str | None = None) -> Path:
    lock = gcam_root / "input" / "gcamdata" / "renv.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    if raw is not None:
        lock.write_text(raw, encoding="utf-8")
        return lock
    payload: dict = {}
    if r_version is not None:
        payload["R"] = {"Version": r_version}
    if packages is not None:
        payload["Packages"] = packages
    lock.write_text(json.dumps(payload), encoding="utf-8")
    return lock


@pytest.fixture(autouse=True)
def _reset_diag_cache():
    diagnostics.clear_cache()
    yield
    diagnostics.clear_cache()


# --------------------------------------------------------------------------- PE inspection tests

def test_inspect_pe_accepts_x64_pe32_plus_and_minimal_coff(tmp_path: Path):
    x64 = _make_pe(tmp_path / "x64.exe")
    info = runtime_probe.inspect_pe(x64)
    assert info["valid"] is True
    assert info["is_x64"] is True
    assert info["arch"] == "x64"
    assert info["bits"] == 64
    assert info["pe_format"] == "PE32+"
    assert info["machine"] == runtime_probe.IMAGE_FILE_MACHINE_AMD64

    minimal = _make_pe(tmp_path / "minimal.exe", magic=None, size_of_optional_header=0)
    info_min = runtime_probe.inspect_pe(minimal)
    assert info_min["valid"] is True
    assert info_min["is_x64"] is True
    assert info_min["bits"] == 64
    assert info_min["pe_format"] is None


def test_inspect_pe_distinguishes_32bit_arm64_and_invalid_pe(tmp_path: Path):
    x86 = _make_pe(
        tmp_path / "x86.exe",
        machine=runtime_probe.IMAGE_FILE_MACHINE_I386,
        magic=runtime_probe.PE32_MAGIC,
    )
    info_x86 = runtime_probe.inspect_pe(x86)
    assert info_x86["valid"] is True
    assert info_x86["is_x64"] is False
    assert info_x86["arch"] == "x86"
    assert info_x86["bits"] == 32
    assert info_x86["pe_format"] == "PE32"

    arm64 = _make_pe(
        tmp_path / "arm64.exe",
        machine=runtime_probe.IMAGE_FILE_MACHINE_ARM64,
        magic=runtime_probe.PE32_PLUS_MAGIC,
    )
    info_arm64 = runtime_probe.inspect_pe(arm64)
    assert info_arm64["valid"] is True
    assert info_arm64["is_x64"] is False
    assert info_arm64["arch"] == "arm64"
    assert info_arm64["bits"] == 64

    # Invalid cases
    empty = tmp_path / "empty.exe"
    empty.write_bytes(b"")
    assert runtime_probe.inspect_pe(empty)["valid"] is False

    non_mz = tmp_path / "text.exe"
    non_mz.write_bytes(b"not a binary executable" * 10)
    assert runtime_probe.inspect_pe(non_mz)["valid"] is False

    bad_offset = tmp_path / "bad_offset.exe"
    buf = bytearray(128)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, 0x4000)
    bad_offset.write_bytes(bytes(buf))
    assert runtime_probe.inspect_pe(bad_offset)["valid"] is False

    bad_sig = tmp_path / "bad_sig.exe"
    buf = bytearray(256)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 0x3C, 0x80)
    buf[0x80:0x84] = b"NE\x00\x00"
    bad_sig.write_bytes(bytes(buf))
    assert runtime_probe.inspect_pe(bad_sig)["valid"] is False

    mismatch = _make_pe(
        tmp_path / "mismatch.exe",
        machine=runtime_probe.IMAGE_FILE_MACHINE_AMD64,
        magic=runtime_probe.PE32_MAGIC,
    )
    assert runtime_probe.inspect_pe(mismatch)["valid"] is False

    unknown_mach = _make_pe(tmp_path / "unknown_mach.exe", machine=0x9999)
    assert runtime_probe.inspect_pe(unknown_mach)["valid"] is False


# --------------------------------------------------------------------------- Java path normalization & child env

def test_java_normalization_handles_quotes_spaces_jdk8_jre_bin_home(tmp_path: Path, monkeypatch):
    jdk21_root = tmp_path / "jdk-21"
    java21, dll21 = _make_java_tree(jdk21_root, layout="modern")

    jdk8_root = tmp_path / "jdk-8"
    java8, dll8 = _make_java_tree(jdk8_root, layout="jdk8")

    # Quoted home, bin dir, javaw, trailing whitespace
    assert config.normalize_java_path(f'  "{jdk21_root}"  ') == str(java21)
    assert config.normalize_java_path(f" '{jdk21_root / 'bin'}' ") == str(java21)
    javaw21 = jdk21_root / "bin" / "javaw.exe"
    javaw21.write_bytes(java21.read_bytes())
    assert config.normalize_java_path(javaw21) == str(java21)

    # JDK8 home -> top-level bin/java.exe, layout finds jre/bin/server/jvm.dll
    assert config.normalize_java_path(f'"{jdk8_root}"') == str(java8)
    layout8 = config.resolve_java_layout(f' "{jdk8_root}" ')
    assert layout8["home"] == jdk8_root.resolve()
    assert layout8["jvm_dll"] == dll8.resolve()
    assert layout8["layout"] == "jre_bin_server"
    assert layout8["path_entries"] == [
        str((jdk8_root / "bin").resolve()),
        str((jdk8_root / "jre" / "bin").resolve()),
        str((jdk8_root / "jre" / "bin" / "server").resolve()),
    ]

    # JRE home inside JDK8 -> jre/bin/java.exe and jre/bin/server/jvm.dll
    jre_home = jdk8_root / "jre"
    assert config.normalize_java_path(f'"{jre_home}"') == str(jre_home / "bin" / "java.exe")
    layout_jre = config.resolve_java_layout(jre_home)
    assert layout_jre["home"] == jre_home.resolve()
    assert layout_jre["jvm_dll"] == dll8.resolve()
    assert layout_jre["layout"] == "bin_server"

    # JDK root containing only jre/bin/java.exe (no top-level bin/java.exe)
    jre_only_root = tmp_path / "jre-only-wrapper"
    jre_only_exe = _make_pe(jre_only_root / "jre" / "bin" / "java.exe")
    _make_pe(jre_only_root / "jre" / "bin" / "server" / "jvm.dll")
    assert config.normalize_java_path(jre_only_root) == str(jre_only_exe)

    # AppSettings.resolved() preserves normalized quoted home instead of falling back
    monkeypatch.setenv("GCAM_STUDIO_JAVA", str(java21))
    resolved = config.AppSettings(java=f' "{jdk8_root}" ').resolved()
    assert resolved.java == str(java8)

    # detect_java() honors quoted GCAM_STUDIO_JAVA / JAVA_HOME
    monkeypatch.setenv("GCAM_STUDIO_JAVA", f' "{jdk8_root / "bin"}" ')
    assert config.detect_java() == str(java8)
    monkeypatch.delenv("GCAM_STUDIO_JAVA")
    monkeypatch.setenv("JAVA_HOME", f' "{jdk21_root}" ')
    assert config.detect_java() == str(java21)

    # Child env sets JAVA_HOME and actual DLL/dep bin PATH entries for both layouts
    monkeypatch.setenv("PATH", r"C:\Windows\System32")
    env21 = config.env_for_tools(config.AppSettings(java=f' "{jdk21_root}" '))
    assert env21["JAVA_HOME"] == str(jdk21_root.resolve())
    path21 = env21["PATH"].split(os.pathsep)
    assert path21[:2] == [str((jdk21_root / "bin").resolve()), str((jdk21_root / "bin" / "server").resolve())]

    env8 = config.env_for_tools(config.AppSettings(java=f' "{jdk8_root}" '))
    assert env8["JAVA_HOME"] == str(jdk8_root.resolve())
    path8 = env8["PATH"].split(os.pathsep)
    assert path8[:3] == [
        str((jdk8_root / "bin").resolve()),
        str((jdk8_root / "jre" / "bin").resolve()),
        str((jdk8_root / "jre" / "bin" / "server").resolve()),
    ]
    # Keep existing LC_ALL behavior on Windows
    if os.name == "nt":
        assert env8["LC_ALL"] == "English_United States.utf8"


# --------------------------------------------------------------------------- Version parsing tests

@pytest.mark.parametrize(
    "text,expected_ver,expected_major,expected_ea,expected_vendor",
    [
        (
            'openjdk version "21.0.13" 2026-10-20 LTS\n'
            'OpenJDK Runtime Environment Microsoft-10376524 (build 21.0.13+7-LTS)\n'
            'OpenJDK 64-Bit Server VM Microsoft-10376524 (build 21.0.13+7-LTS, mixed mode)',
            "21.0.13",
            21,
            False,
            "Microsoft",
        ),
        (
            'java version "1.8.0_401"\n'
            'Java(TM) SE Runtime Environment (build 1.8.0_401-b10)\n'
            'Java HotSpot(TM) 64-Bit Server VM (build 25.401-b10, mixed mode)',
            "1.8.0_401",
            8,
            False,
            "Oracle",
        ),
        (
            'Picked up _JAVA_OPTIONS: "-Xmx2g"\n'
            'openjdk 版本 "17.0.10" 2024-01-16\n'
            'OpenJDK 运行环境 Temurin-17.0.10+7 (build 17.0.10+7)\n'
            'OpenJDK 64 位服务器 VM Temurin-17.0.10+7',
            "17.0.10",
            17,
            False,
            "Eclipse Temurin",
        ),
        (
            'openjdk バージョン "24-ea+12" 2025-03-18\nOpenJDK 64-Bit Server VM',
            "24-ea+12",
            24,
            True,
            "OpenJDK",
        ),
        (
            '版本 "1.8.0_412-temurin"\n64 位 VM',
            "1.8.0_412-temurin",
            8,
            False,
            "Eclipse Temurin",
        ),
        (
            'openjdk version "21.0.4-microsoft"\nOpenJDK Server VM',
            "21.0.4-microsoft",
            21,
            False,
            "Microsoft",
        ),
        (
            'java version "1.7.0_80"\nJava HotSpot(TM) 64-Bit Server VM',
            "1.7.0_80",
            7,
            False,
            "Oracle",
        ),
    ],
)
def test_parse_java_version_output_variants(text, expected_ver, expected_major, expected_ea, expected_vendor):
    parsed = runtime_probe.parse_java_version_output(text)
    assert parsed["version"] == expected_ver
    assert parsed["major"] == expected_major
    assert parsed["early_access"] is expected_ea
    assert parsed["vendor"] == expected_vendor


def test_parse_java_version_output_unparseable():
    parsed = runtime_probe.parse_java_version_output("unexpected wrapper output\nno version here")
    assert parsed["version"] is None
    assert parsed["major"] is None


@pytest.mark.parametrize(
    "text,expected",
    [
        ("Rscript (R) version 4.4.2 (2024-10-31)", "4.4.2"),
        ("R scripting front-end version 4.3.3 (2024-02-29 ucrt)", "4.3.3"),
        ("R 版本 4.4.0 (2024-04-24)", "4.4.0"),
        ("4.4.1", "4.4.1"),
        ("unparseable banner (2024-10-31)", None),
        ("", None),
    ],
)
def test_parse_r_version_output(text, expected):
    assert runtime_probe.parse_r_version_output(text) == expected


# --------------------------------------------------------------------------- Reusable candidate probes & diagnostics

@pytest.mark.parametrize("stream_name", ["stdout", "stderr"])
def test_probe_java_candidate_accepts_both_streams_jdk8_and_child_env(tmp_path: Path, stream_name: str):
    jdk8_root = tmp_path / "jdk8"
    java8, _ = _make_java_tree(jdk8_root, layout="jdk8", release_implementor="Eclipse Adoptium")
    seen_calls: list[dict] = []

    def fake_run(cmd, **kwargs):
        seen_calls.append({"cmd": cmd, "env": dict(kwargs["env"])})
        out = 'openjdk 版本 "1.8.0_412-ea"\nOpenJDK 64 位服务器 VM'
        return SimpleNamespace(
            returncode=0,
            stdout=out if stream_name == "stdout" else "",
            stderr=out if stream_name == "stderr" else "",
        )

    probe = runtime_probe.probe_java_candidate(
        f' "{jdk8_root}" ',
        sources=["java_home", "path"],
        selected=True,
        base_env={"PATH": r"C:\Windows\System32", "JAVA_HOME": r"C:\Wrong"},
        runner=fake_run,
    )
    assert probe["usable"] is True
    assert probe["status"] == "ok"
    assert probe["version"] == "1.8.0_412-ea"
    assert probe["major"] == 8
    assert probe["early_access"] is True
    assert probe["bits"] == 64
    assert probe["arch"] == "x64"
    assert probe["vendor"] == "Eclipse Temurin"
    assert probe["home"] == str(jdk8_root.resolve())
    assert probe["path"] == str(java8.resolve())
    assert probe["sources"] == ["java_home", "path"]
    assert probe["selected"] is True
    assert probe["layout"] == "jre_bin_server"
    assert len(seen_calls) == 1
    child_env = seen_calls[0]["env"]
    assert child_env["JAVA_HOME"] == str(jdk8_root.resolve())
    assert child_env["PATH"].split(os.pathsep)[:3] == [
        str((jdk8_root / "bin").resolve()),
        str((jdk8_root / "jre" / "bin").resolve()),
        str((jdk8_root / "jre" / "bin" / "server").resolve()),
    ]


def test_probe_java_rejects_32bit_arm64_invalid_pe_missing_dll_java7_and_parse_failure(tmp_path: Path):
    # 32-bit java.exe
    j32 = tmp_path / "j32"
    _make_java_tree(
        j32,
        java_machine=runtime_probe.IMAGE_FILE_MACHINE_I386,
        java_magic=runtime_probe.PE32_MAGIC,
        dll_machine=runtime_probe.IMAGE_FILE_MACHINE_I386,
        dll_magic=runtime_probe.PE32_MAGIC,
    )
    res_32 = runtime_probe.probe_java_candidate(
        j32,
        runner=lambda *a, **kw: pytest.fail("32-bit PE must fail before spawning subprocess"),
    )
    assert res_32["usable"] is False
    assert res_32["status"] == "error"
    assert res_32["bits"] == 32
    assert "32" in res_32["message"]

    # ARM64 java.exe
    jarm = tmp_path / "jarm"
    _make_java_tree(
        jarm,
        java_machine=runtime_probe.IMAGE_FILE_MACHINE_ARM64,
        java_magic=runtime_probe.PE32_PLUS_MAGIC,
    )
    res_arm = runtime_probe.probe_java_candidate(
        jarm,
        runner=lambda *a, **kw: pytest.fail("ARM64 PE must fail before spawning subprocess"),
    )
    assert res_arm["usable"] is False
    assert res_arm["arch"] == "arm64"

    # Invalid PE java.exe
    jbad = tmp_path / "jbad"
    (jbad / "bin" / "server").mkdir(parents=True)
    (jbad / "bin" / "java.exe").write_bytes(b"not-a-pe")
    (jbad / "bin" / "server" / "jvm.dll").write_bytes(b"not-a-pe")
    res_bad = runtime_probe.probe_java_candidate(
        jbad,
        runner=lambda *a, **kw: pytest.fail("invalid PE must fail before spawning subprocess"),
    )
    assert res_bad["usable"] is False
    assert res_bad["status"] == "error"

    # x64 java.exe with 32-bit jvm.dll
    jmix = tmp_path / "jmix"
    _make_java_tree(
        jmix,
        dll_machine=runtime_probe.IMAGE_FILE_MACHINE_I386,
        dll_magic=runtime_probe.PE32_MAGIC,
    )
    res_mix = runtime_probe.probe_java_candidate(
        jmix,
        runner=lambda *a, **kw: pytest.fail("32-bit jvm.dll must fail before spawning subprocess"),
    )
    assert res_mix["usable"] is False
    assert "jvm.dll" in res_mix["message"]

    # Missing jvm.dll
    jnodll = tmp_path / "jnodll"
    _make_java_tree(jnodll, layout="missing_dll")
    res_nodll = runtime_probe.probe_java_candidate(
        jnodll,
        runner=lambda *a, **kw: pytest.fail("missing jvm.dll must fail before spawning subprocess"),
    )
    assert res_nodll["usable"] is False
    assert "jvm.dll" in res_nodll["message"]

    # Java 7 rejected
    j7 = tmp_path / "j7"
    _make_java_tree(j7, layout="jdk8")
    res_7 = runtime_probe.probe_java_candidate(
        j7,
        runner=lambda *a, **kw: SimpleNamespace(returncode=0, stdout="", stderr='java version "1.7.0_80"\n'),
    )
    assert res_7["usable"] is False
    assert res_7["major"] == 7

    # Unparseable output rejected
    res_unparsed = runtime_probe.probe_java_candidate(
        j7,
        runner=lambda *a, **kw: SimpleNamespace(returncode=0, stdout="gibberish", stderr=""),
    )
    assert res_unparsed["usable"] is False


# --------------------------------------------------------------------------- R lockfile, recommendation & diagnostics

def test_read_r_recommendation_and_fallbacks(tmp_path: Path):
    # Missing model root / missing lockfile -> 4.4.0 fallback
    assert runtime_probe.read_r_recommendation(None)["recommended"] == "4.4.0"
    missing_root = tmp_path / "missing-model"
    rec_missing = runtime_probe.read_r_recommendation(missing_root)
    assert rec_missing["recommended"] == "4.4.0"
    assert rec_missing["source"] == "default"
    assert rec_missing["lock_status"] == "missing"

    # Valid lockfile
    m1 = tmp_path / "model1"
    _write_renv_lock(m1, "4.3.2", packages={"dplyr": {}, "tidyr": {}})
    rec1 = runtime_probe.read_r_recommendation(m1)
    assert rec1["recommended"] == "4.3.2"
    assert rec1["source"] == "renv.lock"
    assert rec1["lock_status"] == "ok"
    assert rec1["packages_locked"] == 2

    # Corrupt JSON / non-dict / missing Version / unparseable Version -> 4.4.0 fallback
    for raw in ("{not json", "[]", "{}", '{"R": {"Version": "bad"}}'):
        m_bad = tmp_path / f"bad_{abs(hash(raw))}"
        _write_renv_lock(m_bad, None, raw=raw)
        rec_bad = runtime_probe.read_r_recommendation(m_bad)
        assert rec_bad["recommended"] == "4.4.0"
        assert rec_bad["source"] == "default"
        assert rec_bad["lock_status"] == "invalid"


def test_diagnostics_health_fields_r_mismatch_packages_and_api_health(tmp_path: Path, monkeypatch):
    jdk_root = tmp_path / "jdk21"
    java_exe, _ = _make_java_tree(jdk_root, layout="modern")
    r_exe = _make_pe(tmp_path / "R-4.3.3" / "bin" / "x64" / "Rscript.exe")

    _write_renv_lock(config.PATHS.root, "4.4.0")
    config.SETTINGS.java = f' "{jdk_root}" '
    config.SETTINGS.rscript = str(r_exe)

    seen_cmds: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        seen_cmds.append(list(cmd))
        if cmd[0].lower().endswith("java.exe"):
            assert kwargs["env"]["JAVA_HOME"] == str(jdk_root.resolve())
            return SimpleNamespace(
                returncode=0,
                stdout="",
                stderr='openjdk version "21.0.13" 2026-10-20\nOpenJDK 64-Bit Server VM Microsoft-1\n',
            )
        if "--version" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="Rscript (R) version 4.3.3 (2024-02-29 ucrt)\n")
        assert "--vanilla" in cmd and "-e" in cmd
        for pkg in runtime_probe.R_REQUIRED_PACKAGES:
            assert pkg in cmd[-1]
        return SimpleNamespace(returncode=0, stdout="R packages OK", stderr="")

    monkeypatch.setattr(diagnostics.subprocess, "run", fake_run)

    res = diagnostics.tool_checks()
    assert res["java_ok"] is True
    assert "Java 21 x64" in res["java_message"]
    # Major/minor mismatch warns, does NOT fail R when packages pass!
    assert res["rscript_ok"] is True
    assert res["r_version"] == "4.3.3"
    assert res["r_recommended"] == "4.4.0"
    assert res["r_version_status"] == "warning"
    assert "4.3.3" in res["rscript_message"] and "4.4.0" in res["rscript_message"]

    # /api/health emits all new fields alongside existing ones
    client = TestClient(api.app, client=("127.0.0.1", 50000))
    health_resp = client.get("/api/health")
    assert health_resp.status_code == 200
    body = health_resp.json()["data"]
    assert body["java_ok"] is True
    assert body["rscript_ok"] is True
    assert body["r_version"] == "4.3.3"
    assert body["r_recommended"] == "4.4.0"
    assert body["r_version_status"] == "warning"
    assert body["can_edit_settings"] is True

    # Now fail package check while version is compatible (4.4.2 vs 4.4.0)
    _write_renv_lock(config.PATHS.root, "4.4.0")
    diagnostics.clear_cache()

    def fake_run_pkg_fail(cmd, **kwargs):
        if cmd[0].lower().endswith("java.exe"):
            return SimpleNamespace(returncode=0, stdout="", stderr='openjdk version "21.0.13"\n')
        if "--version" in cmd:
            return SimpleNamespace(returncode=0, stdout="Rscript (R) version 4.4.2 (2024-10-31)\n", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="Error in loadNamespace(p) : there is no package called 'dplyr'")

    monkeypatch.setattr(diagnostics.subprocess, "run", fake_run_pkg_fail)
    res_pkg_fail = diagnostics.tool_checks()
    assert res_pkg_fail["rscript_ok"] is False
    assert "dplyr" in res_pkg_fail["rscript_message"]
    assert res_pkg_fail["r_version"] == "4.4.2"
    assert res_pkg_fail["r_recommended"] == "4.4.0"
    assert res_pkg_fail["r_version_status"] == "compatible"

    # Rscript --version unparseable output still runs package check and reports unknown version status
    diagnostics.clear_cache()

    def fake_run_unparseable_r(cmd, **kwargs):
        if cmd[0].lower().endswith("java.exe"):
            return SimpleNamespace(returncode=0, stdout="", stderr='openjdk version "21.0.13"\n')
        if "--version" in cmd:
            return SimpleNamespace(returncode=0, stdout="custom R wrapper", stderr="")
        return SimpleNamespace(returncode=0, stdout="R packages OK", stderr="")

    monkeypatch.setattr(diagnostics.subprocess, "run", fake_run_unparseable_r)
    res_unk = diagnostics.tool_checks()
    assert res_unk["rscript_ok"] is True
    assert res_unk["r_version"] is None
    assert res_unk["r_version_status"] == "unknown"


def test_diagnostics_cache_hits_and_invalidates_on_settings_model_lock_and_rlib(tmp_path: Path, monkeypatch):
    jdk_root = tmp_path / "jdk21"
    _make_java_tree(jdk_root, layout="modern")
    r_exe = _make_pe(tmp_path / "R-4.4.2" / "bin" / "Rscript.exe")
    r_exe_alt = _make_pe(tmp_path / "R-4.3.3" / "bin" / "Rscript.exe")

    model_a = tmp_path / "model_a"
    model_b = tmp_path / "model_b"
    lock_a = _write_renv_lock(model_a, "4.4.0")
    _write_renv_lock(model_b, "4.3.0")

    config.SETTINGS.gcam_root = str(model_a)
    config.PATHS = config.Paths(config.SETTINGS)
    config.PATHS.ensure()
    config.SETTINGS.java = str(jdk_root / "bin" / "java.exe")
    config.SETTINGS.rscript = str(r_exe)

    call_count = 0

    def fake_run(cmd, **kwargs):
        nonlocal call_count
        call_count += 1
        if cmd[0].lower().endswith("java.exe"):
            return SimpleNamespace(returncode=0, stdout="", stderr='openjdk version "21.0.13"\n')
        if "--version" in cmd:
            ver = "4.3.3" if "R-4.3.3" in cmd[0] else "4.4.2"
            return SimpleNamespace(returncode=0, stdout="", stderr=f"Rscript (R) version {ver} (2024-10-31)\n")
        return SimpleNamespace(returncode=0, stdout="R packages OK", stderr="")

    monkeypatch.setattr(diagnostics.subprocess, "run", fake_run)

    # First run populates cache (3 subprocess calls: java -version, R --version, R packages)
    r1 = diagnostics.tool_checks()
    assert r1["r_recommended"] == "4.4.0"
    assert r1["r_version_status"] == "compatible"
    assert call_count == 3

    # Second call with unchanged state hits cache
    r2 = diagnostics.tool_checks()
    assert r2 == r1
    assert call_count == 3

    # Edit renv.lock in place (exact same byte length: 4.4.0 -> 4.3.0) -> invalidates cache
    _write_renv_lock(model_a, "4.3.0")
    r3 = diagnostics.tool_checks()
    assert r3["r_recommended"] == "4.3.0"
    assert r3["r_version_status"] == "warning"
    assert call_count == 6

    # Delete renv.lock -> falls back to 4.4.0 and invalidates cache
    lock_a.unlink()
    r4 = diagnostics.tool_checks()
    assert r4["r_recommended"] == "4.4.0"
    assert r4["r_version_status"] == "compatible"
    assert call_count == 9

    # Switch active model root -> invalidates cache
    config.SETTINGS.gcam_root = str(model_b)
    config.PATHS = config.Paths(config.SETTINGS)
    r5 = diagnostics.tool_checks()
    assert r5["r_recommended"] == "4.3.0"
    assert r5["r_version_status"] == "warning"
    assert call_count == 12

    # Switch SETTINGS.rscript -> invalidates cache
    config.SETTINGS.rscript = str(r_exe_alt)
    r6 = diagnostics.tool_checks()
    assert r6["r_version"] == "4.3.3"
    assert r6["r_version_status"] == "compatible"
    assert call_count == 15

    # Change r_lib directory -> invalidates cache (using isolated HOME inside tmp_path)
    monkeypatch.setattr(config, "HOME", tmp_path / "isolated-home")
    (config.PATHS.r_lib / "marker.txt").parent.mkdir(parents=True, exist_ok=True)
    (config.PATHS.r_lib / "marker.txt").write_text("installed", encoding="utf-8")
    r7 = diagnostics.tool_checks()
    assert r7["rscript_ok"] is True
    assert call_count == 18


def test_probe_r_candidate_is_reusable_without_package_check_for_b1(tmp_path: Path):
    r_exe = _make_pe(tmp_path / "R-4.4.0" / "bin" / "x64" / "Rscript.exe")
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="Rscript (R) version 4.4.0 (2024-04-24)\n", stderr="")

    probe = runtime_probe.probe_r_candidate(
        r_exe,
        recommended="4.4.0",
        check_packages=False,
        sources=["registry", "path"],
        selected=False,
        runner=fake_run,
    )
    assert len(calls) == 1
    assert probe["usable"] is True
    assert probe["status"] == "ok"
    assert probe["version"] == "4.4.0"
    assert probe["bits"] == 64
    assert probe["home"] == str((tmp_path / "R-4.4.0").resolve())
    assert probe["sources"] == ["registry", "path"]
    assert probe["packages_ok"] is None
    assert probe["version_status"] == "compatible"


def test_health_probe_failure_returns_http_200_with_status(tmp_path: Path, monkeypatch):
    config.SETTINGS.java = str(tmp_path / "missing" / "java.exe")
    config.SETTINGS.rscript = str(tmp_path / "missing" / "Rscript.exe")
    client = TestClient(api.app, client=("203.0.113.10", 50000))
    resp = client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["java_ok"] is False
    assert data["rscript_ok"] is False
    assert data["r_version"] is None
    assert data["r_recommended"] == "4.4.0"
    assert data["r_version_status"] == "unknown"
    assert data["can_edit_settings"] is False


def test_java_normalization_trailing_slash_fallback_and_load_settings(tmp_path: Path, monkeypatch):
    jdk8_root = tmp_path / "jdk8"
    java8, _ = _make_java_tree(jdk8_root, layout="jdk8")

    # Trailing backslash inside quotes
    assert config.normalize_java_path(f'"{jdk8_root}\\"') == str(java8)
    assert config.normalize_java_path(f'"{jdk8_root / "bin"}\\"') == str(java8)

    # Bad JAVA_HOME falls through to PATH via shutil.which
    monkeypatch.delenv("GCAM_STUDIO_JAVA", raising=False)
    monkeypatch.setenv("JAVA_HOME", str(tmp_path / "does-not-exist"))
    monkeypatch.setattr(config.shutil, "which", lambda name: str(java8) if name == "java" else None)
    # Only verify fallback if hardcoded F:/C: Microsoft JDK isn't overriding on host
    detected = config.detect_java()
    assert Path(detected).is_file()

    # load_settings normalizes saved quoted JDK8 home and replaces missing colleague path
    data_dir = tmp_path / "studio-data"
    data_dir.mkdir(parents=True)
    monkeypatch.setenv("GCAM_STUDIO_DATA_DIR", str(data_dir))
    settings_file = data_dir / "settings.json"
    settings_file.write_text(
        json.dumps({"java": f' "{jdk8_root}" ', "gcam_root": str(tmp_path / "model")}),
        encoding="utf-8",
    )
    loaded = config.load_settings()
    assert loaded.java == str(java8)

    settings_file.write_text(
        json.dumps({"java": r"Z:\colleague\jdk\bin\java.exe", "gcam_root": str(tmp_path / "model")}),
        encoding="utf-8",
    )
    monkeypatch.setenv("GCAM_STUDIO_JAVA", str(java8))
    loaded_fallback = config.load_settings()
    assert loaded_fallback.java == str(java8)


@pytest.mark.parametrize(
    "text,expected_ver,expected_major,expected_ea,expected_vendor",
    [
        ('openjdk version "8u412"\nOpenJDK 64-Bit Server VM', "8u412", 8, False, "OpenJDK"),
        ('openjdk version "1.8.0_402-ea"\nOpenJDK 64-Bit Server VM', "1.8.0_402-ea", 8, True, "OpenJDK"),
        ('openjdk version "17.0.10+7-LTS"\nOpenJDK Server VM', "17.0.10+7-LTS", 17, False, "OpenJDK"),
        ('openjdk version "11.0.22-internal"\nOpenJDK Server VM', "11.0.22-internal", 11, False, "OpenJDK"),
        ('openjdk version "21.0.1.1-corretto"\nOpenJDK Server VM', "21.0.1.1-corretto", 21, False, "Amazon Corretto"),
        ("openjdk 21.0.13 2026-10-20", "21.0.13", 21, False, "OpenJDK"),
    ],
)
def test_parse_java_version_output_additional_suffixes(text, expected_ver, expected_major, expected_ea, expected_vendor):
    parsed = runtime_probe.parse_java_version_output(text)
    assert parsed["version"] == expected_ver
    assert parsed["major"] == expected_major
    assert parsed["early_access"] is expected_ea
    assert parsed["vendor"] == expected_vendor


def test_probe_timeouts_nonzero_exit_and_oserror(tmp_path: Path, monkeypatch):
    jdk_root = tmp_path / "jdk21"
    _make_java_tree(jdk_root, layout="modern")
    r_exe = _make_pe(tmp_path / "R-4.4.0" / "bin" / "Rscript.exe")

    config.SETTINGS.java = str(jdk_root / "bin" / "java.exe")
    config.SETTINGS.rscript = str(r_exe)

    def timeout_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"])

    monkeypatch.setattr(diagnostics.subprocess, "run", timeout_run)
    res_to = diagnostics.tool_checks()
    assert res_to["java_ok"] is False and "超时" in res_to["java_message"]
    assert res_to["rscript_ok"] is False and "超时" in res_to["rscript_message"]
    assert res_to["r_version"] is None
    assert res_to["r_version_status"] == "unknown"

    diagnostics.clear_cache()

    def oserror_run(cmd, **kwargs):
        raise OSError("access denied")

    monkeypatch.setattr(diagnostics.subprocess, "run", oserror_run)
    res_os = diagnostics.tool_checks()
    assert res_os["java_ok"] is False and "access denied" in res_os["java_message"]
    assert res_os["rscript_ok"] is False and "access denied" in res_os["rscript_message"]

    diagnostics.clear_cache()

    def nonzero_run(cmd, **kwargs):
        return SimpleNamespace(returncode=2, stdout="", stderr="fatal init error")

    monkeypatch.setattr(diagnostics.subprocess, "run", nonzero_run)
    res_nz = diagnostics.tool_checks()
    assert res_nz["java_ok"] is False and "fatal init error" in res_nz["java_message"]
    assert res_nz["rscript_ok"] is False and "fatal init error" in res_nz["rscript_message"]
