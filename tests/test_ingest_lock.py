"""Tests for the cross-process ingest singleton lock."""

from __future__ import annotations

import pytest

from taskhub.services.ingest_lock import IngestBusyError, ingest_lock, run_ingest_once


def test_second_acquisition_is_busy(tmp_path) -> None:
    """A lock already held (same process, second fd) makes the next one fail."""

    path = tmp_path / "ingest.lock"

    with ingest_lock(path), pytest.raises(IngestBusyError), ingest_lock(path):
        pass


def test_lock_is_released_on_exit(tmp_path) -> None:
    """Once the holder leaves, a fresh acquisition succeeds."""

    path = tmp_path / "ingest.lock"
    with ingest_lock(path):
        pass

    with ingest_lock(path):
        pass


async def test_run_ingest_once_skips_when_lock_is_held(monkeypatch, tmp_path) -> None:
    """The singleton answers ``skipped`` instead of scanning a second time."""

    monkeypatch.setenv("TASKHUB_HOME", str(tmp_path))
    with ingest_lock(tmp_path / "ingest.lock"):
        result = await run_ingest_once()

    assert result["status"] == "skipped"
