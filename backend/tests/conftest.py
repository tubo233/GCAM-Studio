"""Shared pytest fixtures.

The suite must never write into the real data directory. Some modules mutate
the global ``config.PATHS`` object, so the real location is restored after
every test and any profile directory created during the test is removed.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app import config  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_studio_paths():
    """Restore the real PATHS and remove profiles created during the test.

    Without this, a test that leaves ``config.PATHS`` pointing at a temporary
    directory can make a later test create profiles inside the user's real
    ``data/profiles`` folder.
    """
    real = dict(vars(config.PATHS))
    real_profiles = Path(real["profiles"])

    def snapshot():
        if not real_profiles.is_dir():
            return set()
        return {p.name for p in real_profiles.iterdir() if p.is_dir()}

    before = snapshot()
    yield
    vars(config.PATHS).clear()
    vars(config.PATHS).update(real)
    if real_profiles.is_dir():
        for directory in real_profiles.iterdir():
            if directory.is_dir() and directory.name not in before:
                shutil.rmtree(directory, ignore_errors=True)
