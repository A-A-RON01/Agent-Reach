"""Release acceptance recorder must only print release_ready=True for manifests the gate accepts."""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from agent_reach.runtime.cli import unified_channels
from scripts import record_release_acceptance as recorder
from scripts.check_release_acceptance import source_digest, validate


def _required() -> set[tuple[str, str]]:
    return {(c.name, a.name) for c in unified_channels() for a in c.actions}


def _row(channel: str, action: str, digest: str, **overrides) -> dict:
    row = {
        "channel": channel,
        "action": action,
        "method": "real-cli",
        "backend": "test-backend",
        "item_count": 2,
        "at": datetime.now(timezone.utc).isoformat(),
        "os": "Linux",
        "source_sha256": digest,
        "passed": True,
        "error": None,
    }
    row.update(overrides)
    return row


def _seed_manifest(out: Path, rows: list[dict], *, pending=None, waived=None, source_sha256=None) -> str:
    digest = source_sha256 if source_sha256 is not None else source_digest()
    out.write_text(json.dumps({
        "source_sha256": digest,
        "release_ready": False,
        "pending": pending if pending is not None else [],
        "waived": waived if waived is not None else [],
        "results": rows,
    }), encoding="utf-8")
    return digest


def _run_main(monkeypatch, out: Path, *extra: str, run_ok: bool = True) -> tuple[int, dict]:
    monkeypatch.setattr(sys, "argv", ["record_release_acceptance.py", "--out", str(out), *extra])
    fake = {"ok": run_ok, "items": [{"url": "https://example.com/item"}], "backend": "test-backend"} if run_ok else {
        "ok": False, "items": [], "error": {"code": "UPSTREAM_BROKEN"},
    }
    monkeypatch.setattr(recorder, "_run", lambda args: fake)
    monkeypatch.setattr("agent_reach.runtime.manage.is_added", lambda ch, data: True)
    rc = recorder.main()
    return rc, json.loads(out.read_text(encoding="utf-8"))


def test_only_recheck_does_not_count_expired_kept_rows_as_passed(monkeypatch, tmp_path):
    out = tmp_path / "acc.json"
    stale_at = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
    rows = [_row(c.name, a.name, source_digest(), at=stale_at) for c in unified_channels() for a in c.actions]
    digest = _seed_manifest(out, rows)

    rc, written = _run_main(monkeypatch, out, "--only", "bilibili")

    fresh_bilibili = {(r["channel"], r["action"]) for r in written["results"] if r["channel"] == "bilibili"}
    assert fresh_bilibili == {(c.name, a.name) for c in unified_channels() if c.name == "bilibili" for a in c.actions}
    gate_errors = validate(written, _required(), digest)
    # Every freshly rechecked bilibili action passes the gate; only retained stale rows are missing.
    assert gate_errors
    assert all("bilibili/" not in err for err in gate_errors)
    assert rc == 1 and written["release_ready"] is False
    pending_keys = {(p["channel"], p["action"]) for p in written["pending"]}
    assert pending_keys == {(c.name, a.name) for c in unified_channels() if c.name != "bilibili" for a in c.actions}


def test_only_recheck_keeps_valid_recent_rows_and_passes_gate(monkeypatch, tmp_path):
    out = tmp_path / "acc.json"
    recent_at = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    rows = [_row(c.name, a.name, source_digest(), at=recent_at) for c in unified_channels() for a in c.actions]
    digest = _seed_manifest(out, rows)

    rc, written = _run_main(monkeypatch, out, "--only", "bilibili")

    assert rc == 0 and written["release_ready"] is True and written["pending"] == []
    assert validate(written, _required(), digest) == []


def test_valid_waiver_survives_only_recheck_and_clears_pending(monkeypatch, tmp_path):
    out = tmp_path / "acc.json"
    required = _required()
    target = ("facebook", "search")
    assert target in required
    other_rows = [_row(c.name, a.name, source_digest()) for c in unified_channels() for a in c.actions
                  if (c.name, a.name) != target]
    waiver = {"channel": "facebook", "action": "search", "reason": "OpenCLI returns no data from exit"}
    stale_pending = [{"channel": "facebook", "action": "search", "reason": "UPSTREAM_BROKEN"}]
    digest = _seed_manifest(out, other_rows, pending=stale_pending, waived=[waiver])

    rc, written = _run_main(monkeypatch, out, "--only", "bilibili")

    assert rc == 0 and written["release_ready"] is True
    assert waiver in written["waived"] and written["pending"] == []
    assert validate(written, _required(), digest) == []


def test_invalid_waivers_are_not_counted_and_not_copied_into_manifest(monkeypatch, tmp_path):
    out = tmp_path / "acc.json"
    required = _required()
    skipped = {("bilibili", "hot"), ("bilibili", "search")}
    rows = [_row(c.name, a.name, source_digest()) for c in unified_channels() for a in c.actions
            if (c.name, a.name) not in skipped]
    bad_waivers = [
        {"channel": "bilibili", "action": "hot", "reason": "   "},
        {"channel": "bilibili", "action": "search"},  # missing reason
        {"channel": "bilibili", "action": "no-such-action", "reason": "stale action name"},
    ]
    digest = _seed_manifest(out, rows, waived=bad_waivers)

    rc, written = _run_main(monkeypatch, out, "--only", "boss")

    assert rc == 1 and written["release_ready"] is False
    assert written["waived"] == []
    assert not any("Invalid waiver" in e for e in validate(written, required, digest))
    pending_keys = {(p["channel"], p["action"]) for p in written["pending"]}
    assert skipped <= pending_keys


def test_retained_non_real_cli_or_unverified_rows_do_not_count(monkeypatch, tmp_path):
    out = tmp_path / "acc.json"
    all_rows = {(c.name, a.name): _row(c.name, a.name, source_digest())
                for c in unified_channels() for a in c.actions}
    # Three rows look passed to a truthiness check, but the release gate rejects each of them.
    all_rows[("github", "search")] = _row("github", "search", source_digest(), method="doctor")
    all_rows[("github", "read")] = _row("github", "read", source_digest(), item_count=0)
    all_rows[("youtube", "search")] = _row("youtube", "search", source_digest(), passed=1)
    digest = _seed_manifest(out, list(all_rows.values()))

    rc, written = _run_main(monkeypatch, out, "--only", "bilibili")

    assert rc == 1 and written["release_ready"] is False
    assert not any("bilibili/" in e for e in validate(written, _required(), digest))
    pending_keys = {(p["channel"], p["action"]) for p in written["pending"]}
    assert {("github", "search"), ("github", "read"), ("youtube", "search")} <= pending_keys


def test_legacy_string_pending_and_non_object_manifest_do_not_crash(monkeypatch, tmp_path):
    out = tmp_path / "acc.json"
    digest = _seed_manifest(out, [], pending=["bilibili/hot"])

    rc, written = _run_main(monkeypatch, out, "--only", "boss")
    assert rc == 1 and written["release_ready"] is False
    assert all(isinstance(p, dict) for p in written["pending"])
    assert not any("Unknown acceptance action" in e for e in validate(written, _required(), digest))

    # JSON root is a list, not an object.
    out.write_text("[]", encoding="utf-8")
    rc2, written2 = _run_main(monkeypatch, out, "--only", "boss")
    assert rc2 == 1 and written2["release_ready"] is False
    assert source_digest() == digest


def test_full_run_ready_manifest_passes_release_gate_validate(monkeypatch, tmp_path):
    out = tmp_path / "acc.json"
    rc, written = _run_main(monkeypatch, out, "--episode", "https://www.xiaoyuzhoufm.com/episode/test")

    assert rc == 0 and written["release_ready"] is True and written["pending"] == []
    assert validate(written, _required(), source_digest()) == []
