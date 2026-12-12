"""A whole ledger payload saved where its rows belong is refused, and one already on disk is read.

THE INCIDENT (2026-12-12). The live capability ledger was found as
{capabilities: {capabilities: {57 rows}, schema_version, updated_at}, schema_version, updated_at}.
Every reader saw three junk "rows": the value-chain report failed, and every lane hook printed
"0 assigned" (51 existed). The writer was not found, so the writer refuses the shape and the reader
unwraps it loudly; the next write stores it flat.
"""

from __future__ import annotations

import json
import logging

import pytest

import capabilities as caps


def _rows() -> dict:
    return {"alpha": {"capability_id": "alpha", "status": "observed"}}


def test_the_writer_refuses_a_payload_where_rows_belong(tmp_path):
    path = tmp_path / "capabilities.json"
    caps._write_ledger_unlocked(path, _rows())
    payload = json.loads(path.read_text())
    with pytest.raises(ValueError, match="whole capability ledger payload"):
        caps._write_ledger_unlocked(path, payload)
    assert json.loads(path.read_text())["capabilities"] == _rows(), "the file must be untouched"


def test_a_nested_ledger_on_disk_is_read_as_its_rows_and_named(tmp_path, caplog):
    path = tmp_path / "capabilities.json"
    inner = {"schema_version": caps.SCHEMA_VERSION, "updated_at": 1, "capabilities": _rows()}
    outer = {"schema_version": caps.SCHEMA_VERSION, "updated_at": 2, "capabilities": inner}
    path.write_text(json.dumps({**outer, "capabilities": outer}))  # two levels deep
    with caplog.at_level(logging.WARNING, logger="capabilities"):
        rows = caps.load(path, create=False)
    assert rows == _rows()
    assert "wrapped 2 level(s) deep" in caplog.text
    # The next write through the normal read-modify-write stores it flat.
    with caps._locked(path):
        caps._write_ledger_unlocked(path, caps._read_ledger_unlocked(path)["capabilities"])
    assert json.loads(path.read_text())["capabilities"] == _rows()


def test_a_flat_ledger_is_not_mistaken_for_a_wrapper():
    assert not caps._is_wrapped_payload(_rows())
    assert not caps._is_wrapped_payload({})
    assert caps._is_wrapped_payload(
        {"schema_version": caps.SCHEMA_VERSION, "updated_at": 1, "capabilities": {}}
    )
