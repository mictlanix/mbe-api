"""Fixtures for every test."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from app.core.config import settings


@pytest.fixture(autouse=True)
def _exports_under_tmp(tmp_path: Path) -> Iterator[None]:
    """Every analytics export writes a file (#364), so none lands in the working directory."""
    original = settings.exports_dir
    settings.exports_dir = str(tmp_path / 'exports')
    yield
    settings.exports_dir = original
