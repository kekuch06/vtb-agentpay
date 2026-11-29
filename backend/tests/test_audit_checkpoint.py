"""Сверка подтверждает сохранённый префикс и обнаруживает обрезку корректной цепочки."""
import json

import pytest

from app import audit, audit_checkpoint, db
from conftest import drop_audit_guard


def _export(tmp_path, capsys):
    assert audit_checkpoint.main(["export"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"version", "last_id", "head"}
    assert payload["version"] == 1 and len(payload["head"]) == 64
    path = tmp_path / "checkpoint.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path, payload


def test_checkpoint_matches_after_append(tmp_path, capsys):
    audit.log("test", "trusted", "first")
    checkpoint, record = _export(tmp_path, capsys)
    audit.log("test", "trusted", "second")

    assert audit_checkpoint.main(["verify", str(checkpoint)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] and result["last_id"] > record["last_id"]


def test_export_does_not_emit_checkpoint_for_broken_chain(capsys, monkeypatch):
    monkeypatch.setattr(audit, "verify_chain", lambda checkpoint: {"ok": False, "broken_at": 2, "entries": 1})
    assert audit_checkpoint.main(["export"]) == 1
    captured = capsys.readouterr()
    assert not captured.out
    assert json.loads(captured.err)["broken_at"] == 2


def test_checkpoint_detects_missing_tail(tmp_path, capsys):
    audit.log("test", "trusted", "first")
    audit.log("test", "trusted", "second")
    checkpoint, record = _export(tmp_path, capsys)
    base = db.raw_connect()
    try:
        if base.pg:
            drop_audit_guard(base)  # в PostgreSQL один триггер на UPDATE и DELETE
        else:
            base.execute("DROP TRIGGER audit_no_delete")
        base.execute("DELETE FROM audit WHERE id = ?", (record["last_id"],))
    finally:
        base.close()

    assert audit.verify_chain()["ok"]  # сохранённый префикс сам по себе остаётся валидным
    assert audit_checkpoint.main(["verify", str(checkpoint)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is False and result["checkpoint_missing"] == record["last_id"]


@pytest.mark.parametrize("payload", ['{"version":1}', "[]", '{"version":1,"last_id":true,"head":"' + "0" * 64 + '"}'])
def test_invalid_checkpoint_is_rejected(tmp_path, capsys, payload):
    checkpoint = tmp_path / "broken.json"
    checkpoint.write_text(payload, encoding="utf-8")
    assert audit_checkpoint.main(["verify", str(checkpoint)]) == 2
    captured = capsys.readouterr()
    assert not captured.out and "Контрольная точка" in captured.err
