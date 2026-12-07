"""Pytest tests for the shared atomic JSON I/O helpers in atomic_io.py.

Covers: atomic_write_json round-trip and temp-file cleanup, and
read_json_or_none's missing-vs-corrupt distinction.
"""
from __future__ import annotations

import json

import pytest

from atomic_io import CorruptJsonError, atomic_write_json, read_json_or_none


def test_atomic_write_json_round_trips(tmp_path):
    target = tmp_path / "target.json"
    payload = {"schema_version": 1, "name": "fixture", "values": [1, 2, 3]}

    atomic_write_json(target, payload)

    assert json.loads(target.read_text(encoding="utf-8")) == payload


def test_atomic_write_json_leaves_no_temp_file(tmp_path):
    target = tmp_path / "target.json"

    atomic_write_json(target, {"ok": True})

    entries = sorted(p.name for p in tmp_path.iterdir())
    assert entries == ["target.json"]


def test_atomic_write_json_overwrites_existing_file(tmp_path):
    target = tmp_path / "target.json"

    atomic_write_json(target, {"version": 1})
    atomic_write_json(target, {"version": 2})

    assert json.loads(target.read_text(encoding="utf-8")) == {"version": 2}
    entries = sorted(p.name for p in tmp_path.iterdir())
    assert entries == ["target.json"]


def test_atomic_write_json_creates_parent_dirs(tmp_path):
    target = tmp_path / "nested" / "dir" / "target.json"

    atomic_write_json(target, {"ok": True})

    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}


def test_atomic_write_json_preserves_non_ascii_literally(tmp_path):
    target = tmp_path / "target.json"

    atomic_write_json(target, {"name": "Zoë Ñandú éè"})

    raw = target.read_text(encoding="utf-8")
    assert "\\u" not in raw
    assert json.loads(raw) == {"name": "Zoë Ñandú éè"}


def test_atomic_write_json_cleans_up_temp_file_on_failure(tmp_path, monkeypatch):
    target = tmp_path / "target.json"

    def boom(self, *args, **kwargs):
        raise OSError("simulated replace failure")

    monkeypatch.setattr("pathlib.Path.replace", boom)

    with pytest.raises(OSError):
        atomic_write_json(target, {"ok": True})

    entries = list(tmp_path.iterdir())
    assert entries == []


def test_read_json_or_none_returns_none_for_missing(tmp_path):
    missing = tmp_path / "does-not-exist.json"
    assert read_json_or_none(missing) is None


def test_read_json_or_none_returns_data_for_valid_file(tmp_path):
    target = tmp_path / "valid.json"
    target.write_text(json.dumps({"a": 1}), encoding="utf-8")

    assert read_json_or_none(target) == {"a": 1}


def test_read_json_or_none_raises_corrupt_json_error_for_truncated_json(tmp_path):
    target = tmp_path / "broken.json"
    target.write_text('{"a": 1, "b": [1, 2,', encoding="utf-8")

    with pytest.raises(CorruptJsonError) as excinfo:
        read_json_or_none(target)

    assert excinfo.value.path == target
    assert excinfo.value.error is not None
