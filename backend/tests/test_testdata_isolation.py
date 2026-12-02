"""Regression tests for pytest Studio data, settings, and profile isolation."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from backend.app import config, db

ROOT = Path(__file__).resolve().parents[2]


def test_studio_paths_and_settings_start_isolated_from_repo_data() -> None:
    repo_data = (ROOT / "data").resolve()
    active_data = config.PATHS.data.resolve()

    assert config.HOME.resolve() == ROOT.resolve()
    assert (config.HOME / "tools" / "backend-python.cjs").is_file()
    assert active_data != repo_data
    assert not active_data.is_relative_to(repo_data)
    assert config.PATHS.profiles.resolve() == (active_data / "profiles").resolve()
    assert Path(config.SETTINGS.data_dir).resolve() == active_data
    assert Path(os.environ["GCAM_STUDIO_DATA_DIR"]).resolve() == active_data
    assert config.settings_path().resolve() == (active_data / "settings.json").resolve()

    db.init_db()
    marker = config.PATHS.profiles / "isolated-smoke-profile" / "profile.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text('{"id": "isolated-smoke-profile"}', encoding="utf-8")

    assert db.db_path().resolve() == (active_data / "studio.db").resolve()
    assert marker.is_file()


def test_intentional_paths_settings_and_env_overrides_are_compatible(tmp_path: Path) -> None:
    custom_data = tmp_path / "custom-data"
    custom_model = tmp_path / "custom-model"
    custom_settings = config.AppSettings(
        gcam_root=str(custom_model),
        data_dir=str(custom_data),
        llm_model="custom-test-model",
    )

    os.environ["GCAM_STUDIO_DATA_DIR"] = str(custom_data)
    config.SETTINGS = custom_settings
    config.PATHS = config.Paths(custom_settings)
    config.PATHS.ensure()
    config.save_settings(config.SETTINGS)

    assert config.PATHS.data == custom_data
    assert config.PATHS.root == custom_model
    assert config.SETTINGS.llm_model == "custom-test-model"
    assert json.loads((custom_data / "settings.json").read_text(encoding="utf-8"))["data_dir"] == str(custom_data)


def test_external_profile_created_after_setup_survives_and_collection_isolated(tmp_path: Path) -> None:
    external_data = tmp_path / "external-studio-data"
    external_model = tmp_path / "external-gcam-root"
    existing_profile = external_data / "profiles" / "existing-gui-profile" / "profile.json"
    existing_profile.parent.mkdir(parents=True, exist_ok=True)
    existing_profile.write_text('{"id": "existing-gui-profile"}', encoding="utf-8")

    child_basetemp = tmp_path / "child-basetemp"
    child_cache = tmp_path / "child-cache"
    target_test = ROOT / "backend" / "tests" / "test_data_chat.py"

    child_script = """
import json
import os
import sys
from pathlib import Path
import pytest

external_data = Path(sys.argv[1])
external_model = Path(sys.argv[2])
target_test = sys.argv[3]
child_basetemp = sys.argv[4]
child_cache = sys.argv[5]
repo_data = (Path.cwd() / "data").resolve()

class ProbePlugin:
    def __init__(self) -> None:
        self.session_root = None
        self.test_data_dirs = []
        self.call_index = 0

    def pytest_collection_modifyitems(self, session, config, items) -> None:
        from backend.app import config as app_config

        tests_conftest = config.pluginmanager.get_plugin(
            str(Path(target_test).resolve().parent / "conftest.py")
        )
        assert tests_conftest is not None and tests_conftest._SESSION_STATE is not None
        self.session_root = tests_conftest._SESSION_STATE["session_root"]
        session_data = app_config.PATHS.data.resolve()
        assert session_data.parent == self.session_root.resolve()
        assert session_data != external_data.resolve()
        assert session_data != repo_data
        assert not session_data.is_relative_to(repo_data)
        assert not (external_data / "settings.json").exists()
        assert not (external_data / "cache").exists()
        assert not (external_data / "logs").exists()
        assert not (external_data / "studio.db").exists()

        # Simulate a GUI user creating a profile after pytest setup began.
        concurrent = external_data / "profiles" / "concurrent-gui-profile" / "profile.json"
        concurrent.parent.mkdir(parents=True, exist_ok=True)
        concurrent.write_text('{"id": "concurrent-gui-profile"}', encoding="utf-8")

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_call(self, item):
        from backend.app import config as app_config

        idx = self.call_index
        self.call_index += 1
        current_data = app_config.PATHS.data.resolve()
        assert current_data != external_data.resolve()
        assert current_data != repo_data
        assert current_data.is_relative_to(Path(child_basetemp).resolve())
        self.test_data_dirs.append(current_data)

        if idx == 1:
            # Verify prior test's un-monkeypatched mutations were fully reset.
            assert "GCAM_STUDIO_PROBE_DIRTY" not in os.environ
            assert len(set(self.test_data_dirs)) == 2
            assert app_config.SETTINGS.llm_model != "mutated-probe-model"

        yield

        # Exercise isolated writes plus un-monkeypatched mutations of PATHS/SETTINGS/env.
        test_profile = app_config.PATHS.profiles / f"test-created-{idx}" / "profile.json"
        test_profile.parent.mkdir(parents=True, exist_ok=True)
        test_profile.write_text(json.dumps({"idx": idx}), encoding="utf-8")

        if idx == 0:
            os.environ["GCAM_STUDIO_PROBE_DIRTY"] = "1"
            app_config.SETTINGS = app_config.AppSettings(
                gcam_root=str(external_model),
                data_dir=str(external_data),
                llm_model="mutated-probe-model",
            )
            app_config.PATHS = app_config.Paths(app_config.SETTINGS)
        else:
            # Also exercise in-place PATHS.profiles mutation right before teardown.
            app_config.PATHS.profiles = external_data / "profiles"

plugin = ProbePlugin()
exit_code = pytest.main(
    [
        target_test,
        "-k",
        "test_chat_requires_local_console or test_docx_template_roundtrip",
        "-q",
        f"--basetemp={child_basetemp}",
        "-o",
        f"cache_dir={child_cache}",
    ],
    plugins=[plugin],
)
assert exit_code == 0, f"child pytest failed with exit code {exit_code}"
assert plugin.call_index == 2
assert plugin.session_root is not None and not plugin.session_root.exists()
assert os.environ["GCAM_STUDIO_DATA_DIR"] == str(external_data)
assert os.environ["GCAM_STUDIO_GCAM_ROOT"] == str(external_model)
assert os.environ["GCAM_STUDIO_LLM_API_KEY"] == "external-user-key"
assert "GCAM_STUDIO_PROBE_DIRTY" not in os.environ
"""

    child_env = os.environ.copy()
    child_env["GCAM_STUDIO_DATA_DIR"] = str(external_data)
    child_env["GCAM_STUDIO_GCAM_ROOT"] = str(external_model)
    child_env["GCAM_STUDIO_LLM_API_KEY"] = "external-user-key"

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            child_script,
            str(external_data),
            str(external_model),
            str(target_test),
            str(child_basetemp),
            str(child_cache),
        ],
        cwd=ROOT,
        env=child_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    concurrent_profile = external_data / "profiles" / "concurrent-gui-profile" / "profile.json"
    assert existing_profile.read_text(encoding="utf-8") == '{"id": "existing-gui-profile"}'
    assert concurrent_profile.read_text(encoding="utf-8") == '{"id": "concurrent-gui-profile"}'
    assert sorted(p.name for p in (external_data / "profiles").iterdir()) == [
        "concurrent-gui-profile",
        "existing-gui-profile",
    ]
    assert sorted(p.name for p in external_data.iterdir()) == ["profiles"]
    assert not external_model.exists()
