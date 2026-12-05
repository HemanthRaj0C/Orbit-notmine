"""
Shared pytest fixtures for the Orbit test suite.

The project root is put on sys.path by `pythonpath = ["."]` in pyproject.toml,
and again here so `pytest tests/test_x.py` also works from other directories.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
def db_path(tmp_path) -> Path:
    """Path of a not-yet-created SQLite DB inside the test's tmp dir."""
    return tmp_path / "orbit-test.db"


@pytest.fixture
def db_conn(db_path):
    """Connection to a fresh temp DB with the full Orbit schema applied."""
    from storage.db import get_connection

    conn = get_connection(db_path)
    yield conn
    conn.close()
