"""Shared pytest isolation for GCAM-Studio data, paths, settings, and env.

Collection-time imports in ``backend.app`` read environment variables and
create ``data/`` folders or ``settings.json`` immediately when
``backend.app.config`` is first imported.  This module installs an isolated,
explicitly owned temporary Studio root in ``pytest_configure`` before any test
module is collected, gives each test fresh mutable ``SETTINGS``/``PATHS`` state
backed by pytest-owned ``tmp_path_factory`` directories, restores environment
overrides, and tears down only the explicitly owned session temporary root
without ever enumerating or deleting directories in external or user profile
folders.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_MANAGED_ENV_KEYS = (
    "GCAM_STUDIO_DATA_DIR",
    "GCAM_STUDIO_GCAM_ROOT",
    "GCAM_STUDIO_LLM_API_KEY",
)
_SESSION_STATE: dict[str, Any] | None = None


def _reset_settings_in_place(settings_obj: Any, values: dict[str, Any]) -> None:
    for key, value in values.items():
        setattr(settings_obj, key, value)


def _reset_paths_in_place(paths_obj: Any, settings_obj: Any) -> None:
    vars(paths_obj).clear()
    paths_obj.__init__(settings_obj)


def _restore_env_keys(saved: dict[str, str | None]) -> None:
    for key, original in saved.items():
        if original is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = original


def _apply_isolated_state(
    state: dict[str, Any],
    data_dir: Path,
    gcam_root: Path,
) -> None:
    app_config = state["config_module"]
    settings_obj = state["settings_obj"]
    paths_obj = state["paths_obj"]

    os.environ["GCAM_STUDIO_DATA_DIR"] = str(data_dir)
    os.environ["GCAM_STUDIO_GCAM_ROOT"] = str(gcam_root)
    os.environ.pop("GCAM_STUDIO_LLM_API_KEY", None)

    app_config.SETTINGS = settings_obj
    app_config.PATHS = paths_obj

    values = dict(state["baseline_settings"])
    values["data_dir"] = str(data_dir)
    values["gcam_root"] = str(gcam_root)
    _reset_settings_in_place(settings_obj, values)
    _reset_paths_in_place(paths_obj, settings_obj)
    paths_obj.ensure()
    app_config.save_settings(settings_obj)
    app_config.MODEL_ALIAS = Path(os.environ.get("GCAM_STUDIO_MODEL_ALIAS", "R:/"))
    app_config._ALIAS_CACHE.clear()


def pytest_configure(config: pytest.Config) -> None:
    """Initialise an isolated temporary Studio root before test collection."""
    global _SESSION_STATE
    if _SESSION_STATE is not None:
        return

    session_root = Path(tempfile.mkdtemp(prefix="gcam-studio-pytest-"))
    session_data = session_root / "data"
    session_model = session_root / "model"
    saved_env = {key: os.environ.get(key) for key in _MANAGED_ENV_KEYS}

    try:
        session_data.mkdir(parents=True, exist_ok=True)
        os.environ["GCAM_STUDIO_DATA_DIR"] = str(session_data)
        os.environ["GCAM_STUDIO_GCAM_ROOT"] = str(session_model)
        os.environ.pop("GCAM_STUDIO_LLM_API_KEY", None)

        already_imported = "backend.app.config" in sys.modules
        from backend.app import config as app_config

        pre_settings_obj = app_config.SETTINGS
        pre_paths_obj = app_config.PATHS
        pre_settings_dump = pre_settings_obj.model_dump()
        pre_paths_vars = dict(vars(pre_paths_obj))
        pre_model_alias = app_config.MODEL_ALIAS
        pre_alias_cache = dict(app_config._ALIAS_CACHE)

        if already_imported:
            resolved = app_config.AppSettings(
                gcam_root=str(session_model),
                data_dir=str(session_data),
            ).resolved()
            _reset_settings_in_place(pre_settings_obj, resolved.model_dump())
            app_config.save_settings(pre_settings_obj)
            _reset_paths_in_place(pre_paths_obj, pre_settings_obj)
            pre_paths_obj.ensure()

        _SESSION_STATE = {
            "session_root": session_root,
            "session_data": session_data,
            "session_model": session_model,
            "saved_env": saved_env,
            "already_imported": already_imported,
            "config_module": app_config,
            "settings_obj": app_config.SETTINGS,
            "paths_obj": app_config.PATHS,
            "baseline_settings": app_config.SETTINGS.model_dump(),
            "pre_settings_dump": pre_settings_dump,
            "pre_paths_vars": pre_paths_vars,
            "pre_model_alias": pre_model_alias,
            "pre_alias_cache": pre_alias_cache,
        }
    except Exception:
        _restore_env_keys(saved_env)
        shutil.rmtree(session_root, ignore_errors=True)
        raise


def pytest_unconfigure(config: pytest.Config) -> None:
    """Restore pre-pytest state and remove only the owned session temp root."""
    global _SESSION_STATE
    state = _SESSION_STATE
    if state is None:
        return
    _SESSION_STATE = None

    app_config = state["config_module"]
    settings_obj = state["settings_obj"]
    paths_obj = state["paths_obj"]

    app_config.SETTINGS = settings_obj
    app_config.PATHS = paths_obj
    app_config.MODEL_ALIAS = state["pre_model_alias"]
    app_config._ALIAS_CACHE.clear()
    app_config._ALIAS_CACHE.update(state["pre_alias_cache"])

    if state["already_imported"]:
        _reset_settings_in_place(settings_obj, state["pre_settings_dump"])
        vars(paths_obj).clear()
        vars(paths_obj).update(state["pre_paths_vars"])

    _restore_env_keys(state["saved_env"])
    shutil.rmtree(state["session_root"], ignore_errors=True)


@pytest.fixture(autouse=True)
def _isolate_studio_paths(tmp_path_factory: pytest.TempPathFactory):
    """Give each test fresh isolated PATHS/SETTINGS inside pytest-owned tmp."""
    if _SESSION_STATE is None:
        raise RuntimeError("Studio test isolation was not initialised before fixture setup.")

    state = _SESSION_STATE
    test_root = tmp_path_factory.mktemp("studio")
    test_data = test_root / "data"
    test_model = test_root / "model"

    env_before = {k: v for k, v in os.environ.items() if k != "PYTEST_CURRENT_TEST"}
    _apply_isolated_state(state, test_data, test_model)
    try:
        yield
    finally:
        for key in list(os.environ):
            if key == "PYTEST_CURRENT_TEST":
                continue
            if key not in env_before:
                os.environ.pop(key, None)
        for key, value in env_before.items():
            if os.environ.get(key) != value:
                os.environ[key] = value
        _apply_isolated_state(state, state["session_data"], state["session_model"])
