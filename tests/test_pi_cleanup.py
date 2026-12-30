"""Isolated tests for Pi session cleanup, fail-closed guards, convergent closure, and rollback/restore."""

from __future__ import annotations

import io
import itertools
import json
import os
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple
from unittest import mock

import test_t3_session_cleaner as base

SCRIPT = base.SCRIPT
mod = base.mod


def _iso_utc(ts: float) -> str:
    import datetime as dt

    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _make_pi_t3_db(t3_home: Path) -> Path:
    ud = t3_home / "userdata"
    ud.mkdir(parents=True, exist_ok=True)
    (ud / "server-owner.sqlite").write_bytes(b"")
    db = ud / "statev2.sqlite"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT, title TEXT, default_provider TEXT,
            provider_instance_id TEXT, archived_at TEXT, deleted_at TEXT, payload_json TEXT
        );
        CREATE TABLE orchestration_v2_projection_provider_threads (
            thread_id TEXT, provider TEXT, provider_thread_id TEXT,
            provider_session_id TEXT, payload_json TEXT
        );
        CREATE TABLE orchestration_v2_projection_run_attempts (
            thread_id TEXT, provider TEXT, provider_thread_id TEXT,
            status TEXT, payload_json TEXT
        );
        CREATE TABLE orchestration_v2_projection_subagents (
            thread_id TEXT, provider TEXT, provider_thread_id TEXT,
            child_thread_id TEXT, status TEXT, payload_json TEXT
        );
        CREATE TABLE orchestration_v2_projection_context_handoffs (
            context_handoff_id TEXT, thread_id TEXT, to_provider_thread_id TEXT,
            status TEXT, payload_json TEXT
        );
        CREATE TABLE orchestration_v2_projection_context_transfers (
            source_thread_id TEXT, target_thread_id TEXT, status TEXT, payload_json TEXT
        );
        CREATE TABLE orchestration_v2_effect_outbox (
            thread_id TEXT, status TEXT, payload_json TEXT
        );
        CREATE TABLE orchestration_v2_projection_provider_turns (
            provider_turn_id TEXT, thread_id TEXT, provider_thread_id TEXT,
            status TEXT, started_at TEXT, completed_at TEXT, payload_json TEXT
        );
        CREATE TABLE orchestration_v2_projection_provider_sessions (
            provider_session_id TEXT, thread_id TEXT, provider TEXT,
            driver TEXT, status TEXT, payload_json TEXT
        );
        CREATE TABLE orchestration_v2_projection_provider_session_bindings (
            provider_session_id TEXT, thread_id TEXT
        );
        CREATE TABLE provider_session_runtime (
            thread_id TEXT, provider_name TEXT, runtime_payload_json TEXT
        );
        """
    )
    conn.commit()
    conn.close()
    return db


def _write_pi_session(
    pi_home: Path,
    slug: str,
    uid: str,
    *,
    ts_prefix: str = "2026-12-20T00-00-00-000Z",
    header_ts: str = "2026-12-20T00:00:00.000Z",
    cwd: str = "/tmp/demo-pi-proj",
    parent_session: Optional[str] = None,
    version: int = 3,
    header_id: Optional[str] = None,
    entries: Sequence[dict] = (),
    mtime: float,
) -> Path:
    sdir = pi_home / "sessions" / slug
    sdir.mkdir(parents=True, exist_ok=True)
    fp = sdir / f"{ts_prefix}_{uid}.jsonl"
    hdr: Dict[str, object] = {
        "type": "session",
        "version": version,
        "id": header_id if header_id is not None else uid,
        "timestamp": header_ts,
        "cwd": cwd,
    }
    if parent_session is not None:
        hdr["parentSession"] = parent_session
    lines = [json.dumps(hdr)]
    for item in entries:
        lines.append(json.dumps(item))
    fp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.utime(fp, (mtime, mtime))
    return fp


def _add_pi_thread(
    db: Path,
    *,
    tid: str,
    title: str,
    jsonl_path: Path,
    head_id: Optional[str],
    deleted_at: Optional[str] = None,
    session_status: str = "stopped",
    turns: Sequence[Tuple[str, str, Optional[str], Optional[str], Optional[str]]] = (),
    thread_payload: Optional[dict] = None,
    ptid: Optional[str] = None,
    psid: Optional[str] = None,
) -> None:
    ptid_v = ptid or f"pt:{tid}"
    psid_v = psid or f"ps:{tid}"
    pstr = str(jsonl_path)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)",
        (tid, title, "pi", "pi", None, deleted_at, json.dumps(thread_payload or {})),
    )
    pt_payload: Dict[str, object] = {
        "driver": "pi",
        "providerInstanceId": "pi",
        "providerSessionId": psid_v,
        "nativeThreadRef": {"driver": "pi", "nativeId": pstr},
    }
    if head_id is not None:
        pt_payload["nativeConversationHeadRef"] = {"driver": "pi", "nativeId": head_id}
    conn.execute(
        "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?,?)",
        (tid, "pi", ptid_v, psid_v, json.dumps(pt_payload)),
    )
    conn.execute(
        "INSERT INTO orchestration_v2_projection_provider_sessions VALUES (?,?,?,?,?,?)",
        (psid_v, tid, "pi", "pi", session_status, json.dumps({"driver": "pi", "id": psid_v, "status": session_status})),
    )
    for turn_id, status, started_at, completed_at, native_turn_id in turns:
        tp: Dict[str, object] = {"nativeThreadRef": {"driver": "pi", "nativeId": pstr}}
        if native_turn_id is not None:
            tp["nativeTurnRef"] = {"driver": "pi", "nativeId": native_turn_id}
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_turns VALUES (?,?,?,?,?,?,?)",
            (turn_id, tid, ptid_v, status, started_at, completed_at, json.dumps(tp)),
        )
    conn.commit()
    conn.close()


class TestPiCleanup(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="t3_pi_test_"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.t3_home = self.tmp / "t3"
        self.pi_home = self.tmp / "pi_agent"
        self.pi_home.mkdir()
        self.cfg_home = self.tmp / "xdg_cfg"
        self.data_home = self.tmp / "xdg_data"
        self.trash_dir = self.tmp / "trash"
        self.mock_trash = base.make_stub_trash(self.tmp / "bin", self.trash_dir)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "XDG_CONFIG_HOME": str(self.cfg_home),
                "XDG_DATA_HOME": str(self.data_home),
                "T3_CLEAN_TRASH_BIN": str(self.mock_trash),
                "T3_CLEAN_SCHEDULER_BIN": str(self.tmp / "no-scheduler"),
            },
            clear=False,
        )
        self._env_patch.start()
        for k in (
            "ANTIGRAVITY_CONVERSATION_ID", "T3CODE_HOME", "T3_CLEAN_PROC_ROOT",
            "CLAUDE_CONFIG_DIR", "PI_CODING_AGENT_DIR", "PI_CODING_AGENT_SESSION_DIR",
        ):
            os.environ.pop(k, None)
        self.addCleanup(self._env_patch.stop)
        self.env = dict(os.environ)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_pi_path_resolution_custom_session_dir_and_implicit_default_conflict(self) -> None:
        db = _make_pi_t3_db(self.t3_home)
        ud = self.t3_home / "userdata"

        # (1) Implicit default pi instance conflicts with custom enabled pi-work pointing elsewhere.
        alt_pi = self.tmp / "alt_pi"
        alt_pi.mkdir()
        (ud / "settings.json").write_text(
            json.dumps({
                "providerInstances": {
                    "pi-work": {
                        "driver": "pi",
                        "enabled": True,
                        "environment": [{"name": "PI_CODING_AGENT_DIR", "value": str(alt_pi)}],
                    }
                }
            }),
            encoding="utf-8",
        )
        _, err_conflict, _ = mod.resolve_pi_home(self.t3_home)
        self.assertIsNotNone(err_conflict)
        self.assertIn("Multiple enabled Pi", err_conflict)

        # Explicitly disabling default 'pi' resolves cleanly to alt_pi.
        (ud / "settings.json").write_text(
            json.dumps({
                "providerInstances": {
                    "pi": {"driver": "pi", "enabled": False},
                    "pi-work": {
                        "driver": "pi",
                        "enabled": True,
                        "environment": [{"name": "PI_CODING_AGENT_DIR", "value": str(alt_pi)}],
                    },
                }
            }),
            encoding="utf-8",
        )
        resolved_alt, err_ok, _ = mod.resolve_pi_home(self.t3_home)
        self.assertIsNone(err_ok)
        self.assertEqual(resolved_alt, alt_pi)

        # (2) Custom sessionDir via env, launchArgs (--session-dir / --agent-dir / malformed), or <pi_home>/settings.json fails closed.
        with mock.patch.dict(os.environ, {"PI_CODING_AGENT_SESSION_DIR": str(self.tmp / "custom_s")}):
            _, err_env, _ = mod.resolve_pi_home(self.t3_home, self.pi_home)
        self.assertIsNotNone(err_env)

        # Valid launchArgs strings (empty "" or "--approve") are accepted; custom dir flags or bad quoting fail closed.
        for ok_la in ("", "--approve", "--model sonnet"):
            (ud / "settings.json").write_text(
                json.dumps({"providerInstances": {"pi": {"driver": "pi", "enabled": True, "config": {"launchArgs": ok_la}}}}),
                encoding="utf-8",
            )
            _, err_ok_la, _ = mod.resolve_pi_home(self.t3_home)
            self.assertIsNone(err_ok_la, f"expected valid launchArgs={ok_la!r}, got {err_ok_la}")

        for bad_la in (
            "--session-dir /tmp/s",
            "--session-dir=/tmp/s",
            "--agent-dir=/tmp/a",
            "--unterminated 'quote",
            ["--session-dir", "/tmp/s"],
            12345,
        ):
            (ud / "settings.json").write_text(
                json.dumps({"providerInstances": {"pi": {"driver": "pi", "enabled": True, "launchArgs": bad_la}}}),
                encoding="utf-8",
            )
            _, err_la, _ = mod.resolve_pi_home(self.t3_home)
            self.assertIsNotNone(err_la, f"expected fail-closed for launchArgs={bad_la!r}")
            # Even when --pi-home is supplied, --agent-dir / --session-dir in launchArgs must still fail closed!
            _, err_la_cli, _ = mod.resolve_pi_home(self.t3_home, self.pi_home)
            self.assertIsNotNone(err_la_cli, f"expected --pi-home still fail-closed for launchArgs={bad_la!r}")

        (ud / "settings.json").unlink()
        (self.pi_home / "settings.json").write_text(json.dumps({"sessionDir": "/tmp/custom"}), encoding="utf-8")
        _, err_sdir, _ = mod.resolve_pi_home(self.t3_home, self.pi_home)
        self.assertIsNotNone(err_sdir)
        (self.pi_home / "settings.json").write_text("{corrupt", encoding="utf-8")
        _, err_corrupt, _ = mod.resolve_pi_home(self.t3_home, self.pi_home)
        self.assertIsNotNone(err_corrupt)
        (self.pi_home / "settings.json").unlink()

        # (3) Missing PI_REQUIRED_SCHEMA disables Pi ONLY, never crashes Antigravity!
        t_agy_only = self.tmp / "t_agy_only"
        base.make_fixture(t_agy_only, del_sizes=(512,))
        old = time.time() - 72 * 3600
        _write_pi_session(self.pi_home, "--tmp-p--", "11111111-1111-4111-8111-000000000001", mtime=old)
        with self.assertRaises(mod.ContractError):
            mod.build_pi_plan(t_agy_only, pi_home=self.pi_home, pi_scope="deleted", strict_circuit_breaker=True)
        rep_ns, _ = mod.build_pi_plan(t_agy_only, pi_home=self.pi_home, pi_scope="deleted", strict_circuit_breaker=False)
        self.assertIsNotNone(rep_ns)
        self.assertIsNotNone(rep_ns.scan_error)
        # Antigravity scan still works cleanly on the exact same DB.
        _, agy_reps = mod.build_plan(t_agy_only, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        self.assertEqual(len(agy_reps), 1)
        self.assertTrue(db.exists())

    def test_pi_narrow_deleted_purity_crash_completed_at_and_import_guards(self) -> None:
        db = _make_pi_t3_db(self.t3_home)
        now = time.time()
        old = now - 72 * 3600
        old_iso = _iso_utc(old)
        t0 = old - 600
        t1 = old - 500
        t2 = old - 400
        t3 = old - 300
        slug = "--tmp-demo-pi-proj--"

        # (1) Pure T3 deleted session (user1 by nativeTurnRef, user2 by exact completed interval).
        u_clean = "11111111-1111-4111-8111-000000000001"
        p_clean = _write_pi_session(
            self.pi_home, slug, u_clean, header_ts=_iso_utc(t0), mtime=old,
            entries=[
                {"type": "message", "id": "u1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "hi"}},
                {"type": "message", "id": "a1", "timestamp": _iso_utc(t1 + 5), "message": {"role": "assistant", "content": "ok"}},
                {"type": "message", "id": "u2", "timestamp": _iso_utc(t2), "message": {"role": "user", "content": "next"}},
                {"type": "message", "id": "a2", "timestamp": _iso_utc(t2 + 5), "message": {"role": "assistant", "content": "done"}},
            ],
        )
        _add_pi_thread(
            db, tid="t-clean", title="Clean Pi", jsonl_path=p_clean, head_id="a2", deleted_at=old_iso,
            turns=[
                ("turn-1", "completed", _iso_utc(t1 - 1), _iso_utc(t1 + 10), "u1"),
                ("turn-2", "completed", _iso_utc(t2 - 5), _iso_utc(t2 + 5), None),
            ],
        )

        # (2) Adversarial: crash-extended 'cancelled' / 'interrupted' turn interval MUST NOT swallow native user message!
        u_crash = "11111111-1111-4111-8111-000000000002"
        p_crash = _write_pi_session(
            self.pi_home, slug, u_crash, header_ts=_iso_utc(t0), mtime=old,
            entries=[
                {"type": "message", "id": "u-native", "timestamp": _iso_utc(t2), "message": {"role": "user", "content": "native cli"}},
                {"type": "message", "id": "a-last", "timestamp": _iso_utc(t3), "message": {"role": "assistant", "content": "end"}},
            ],
        )
        _add_pi_thread(
            db, tid="t-crash", title="Crash Extended", jsonl_path=p_crash, head_id="a-last", deleted_at=old_iso,
            turns=[
                ("turn-c", "cancelled", _iso_utc(t0), _iso_utc(t3 + 100), None),
                ("turn-i", "interrupted", _iso_utc(t0), _iso_utc(t3 + 100), None),
            ],
        )

        # (3) Adversarial: zero-tolerance interval — 1s past completed_at MUST NOT match!
        u_tol = "11111111-1111-4111-8111-000000000003"
        p_tol = _write_pi_session(
            self.pi_home, slug, u_tol, header_ts=_iso_utc(t0), mtime=old,
            entries=[
                {"type": "message", "id": "u-late", "timestamp": _iso_utc(t2 + 1), "message": {"role": "user", "content": "1s late"}},
                {"type": "message", "id": "a-tol", "timestamp": _iso_utc(t2 + 2), "message": {"role": "assistant", "content": "ok"}},
            ],
        )
        _add_pi_thread(
            db, tid="t-tol", title="Zero Tol", jsonl_path=p_tol, head_id="a-tol", deleted_at=old_iso,
            turns=[("turn-t", "completed", _iso_utc(t1), _iso_utc(t2), None)],
        )

        # (4) Adversarial: all 4 import guards protect deleted sessions!
        u_imp1 = "11111111-1111-4111-8111-000000000004"
        p_imp1 = _write_pi_session(
            self.pi_home, slug, u_imp1, header_ts=_iso_utc(t0), mtime=old,
            entries=[{"type": "message", "id": "u1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "x"}}],
        )
        _add_pi_thread(
            db, tid="t-imp-origin", title="Imp1", jsonl_path=p_imp1, head_id="u1", deleted_at=old_iso,
            thread_payload={"historyOrigin": "v1_import"},
            turns=[("ti1", "completed", _iso_utc(t1), _iso_utc(t1), "u1")],
        )

        u_imp2 = "11111111-1111-4111-8111-000000000005"
        p_imp2 = _write_pi_session(
            self.pi_home, slug, u_imp2, header_ts=_iso_utc(t0), mtime=old,
            entries=[{"type": "message", "id": "u1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "x"}}],
        )
        _add_pi_thread(
            db, tid="import:pi-123", title="Imp2", jsonl_path=p_imp2, head_id="u1", deleted_at=old_iso,
            turns=[("ti2", "completed", _iso_utc(t1), _iso_utc(t1), "u1")],
        )

        u_imp3 = "11111111-1111-4111-8111-000000000006"
        p_imp3 = _write_pi_session(
            self.pi_home, slug, u_imp3, header_ts=_iso_utc(t0), mtime=old,
            entries=[{"type": "message", "id": "u1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "x"}}],
        )
        _add_pi_thread(
            db, tid="t-imp-rt", title="Imp3", jsonl_path=p_imp3, head_id="u1", deleted_at=old_iso,
            turns=[("ti3", "completed", _iso_utc(t1), _iso_utc(t1), "u1")],
        )
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO provider_session_runtime VALUES (?,?,?)",
            ("t-imp-rt", "pi", json.dumps({"importedTranscripts": [{"filePath": str(p_imp3)}]})),
        )
        conn.commit()
        conn.close()

        # (5) Adversarial: forked session with MISSING parentSession on disk -> unconditionally protected!
        u_miss_par = "11111111-1111-4111-8111-000000000007"
        p_miss_par = _write_pi_session(
            self.pi_home, slug, u_miss_par, header_ts=_iso_utc(t2), mtime=old,
            parent_session=str(self.pi_home / "sessions" / slug / "2026-12-19T00-00-00-000Z_99999999-1111-4111-8111-000000000001.jsonl"),
            entries=[
                {"type": "message", "id": "u-old", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "old"}},
                {"type": "message", "id": "u-new", "timestamp": _iso_utc(t2 + 10), "message": {"role": "user", "content": "new"}},
            ],
        )
        _add_pi_thread(
            db, tid="t-miss-par", title="MissPar", jsonl_path=p_miss_par, head_id="u-new", deleted_at=old_iso,
            turns=[("tmp1", "completed", _iso_utc(t2 + 5), _iso_utc(t2 + 20), "u-new")],
        )

        # (6) Forked session with EXISTING parent: genuine inherited id passes; fabricated earlier id is protected!
        u_par = "11111111-1111-4111-8111-000000000008"
        p_par = _write_pi_session(
            self.pi_home, slug, u_par, header_ts=_iso_utc(t0), mtime=old,
            entries=[{"type": "message", "id": "par-u1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "from parent"}}],
        )
        u_fork_ok = "11111111-1111-4111-8111-000000000009"
        p_fork_ok = _write_pi_session(
            self.pi_home, slug, u_fork_ok, header_ts=_iso_utc(t2), mtime=old, parent_session=str(p_par),
            entries=[
                {"type": "message", "id": "par-u1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "from parent"}},
                {"type": "message", "id": "child-u2", "timestamp": _iso_utc(t2 + 5), "message": {"role": "user", "content": "child"}},
            ],
        )
        _add_pi_thread(
            db, tid="t-fork-ok", title="ForkOk", jsonl_path=p_fork_ok, head_id="child-u2", deleted_at=old_iso,
            turns=[("tfok", "completed", _iso_utc(t2), _iso_utc(t2 + 10), "child-u2")],
        )
        u_fork_bad = "11111111-1111-4111-8111-000000000010"
        p_fork_bad = _write_pi_session(
            self.pi_home, slug, u_fork_bad, header_ts=_iso_utc(t2), mtime=old, parent_session=str(p_par),
            entries=[
                {"type": "message", "id": "not-in-parent", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "fake"}},
                {"type": "message", "id": "child-b", "timestamp": _iso_utc(t2 + 5), "message": {"role": "user", "content": "child"}},
            ],
        )
        _add_pi_thread(
            db, tid="t-fork-bad", title="ForkBad", jsonl_path=p_fork_bad, head_id="child-b", deleted_at=old_iso,
            turns=[("tfb", "completed", _iso_utc(t2), _iso_utc(t2 + 10), "child-b")],
        )

        # (7) Non-stopped provider_session + Pi SUPERSEDED (rollback target) + appendFileSync fragment warning.
        u_running = "11111111-1111-4111-8111-000000000011"
        p_running = _write_pi_session(
            self.pi_home, slug, u_running, header_ts=_iso_utc(t0), mtime=old,
            entries=[{"type": "message", "id": "ur1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "x"}}],
        )
        _add_pi_thread(
            db, tid="t-running-s", title="RunningSess", jsonl_path=p_running, head_id="ur1",
            deleted_at=old_iso, session_status="running",
            turns=[("trun", "completed", _iso_utc(t1), _iso_utc(t1), "ur1")],
        )

        u_live_head = "11111111-1111-4111-8111-000000000012"
        u_live_sup = "11111111-1111-4111-8111-000000000013"
        p_live_head = _write_pi_session(self.pi_home, slug, u_live_head, header_ts=_iso_utc(t0), mtime=old)
        p_live_sup = _write_pi_session(self.pi_home, slug, u_live_sup, header_ts=_iso_utc(t0), mtime=old)
        _add_pi_thread(db, tid="t-live", title="LivePi", jsonl_path=p_live_head, head_id=None, deleted_at=None)
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?,?,?)",
            ("t-live", "pi", "pt:t-live", "completed", json.dumps({"driver": "pi", "nativeThreadId": str(p_live_sup)})),
        )
        conn.commit()
        conn.close()

        # Fragment (valid JSON, type != "session") warns + protects without breaking rest of scan.
        frag = self.pi_home / "sessions" / slug / "2026-12-20T00-00-00-000Z_11111111-1111-4111-8111-000000000014.jsonl"
        frag.write_text(json.dumps({"type": "message", "id": "frag1"}) + "\n", encoding="utf-8")
        os.utime(frag, (old, old))

        with mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)), \
                mock.patch.object(mod.time, "time", return_value=now + 48 * 3600):
            rep, _ = mod.build_pi_plan(
                self.t3_home, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=24.0,
                skip_lsof=True, strict_circuit_breaker=True, tr=mod.Translator("en"),
            )
        assert rep is not None
        by_u = {s.uuid: s for s in rep.sessions}
        self.assertEqual(by_u[u_clean].category, "DELETED")
        self.assertTrue(by_u[u_clean].selected)
        self.assertEqual(by_u[u_fork_ok].category, "DELETED")
        self.assertTrue(by_u[u_fork_ok].selected)
        for protected_u in (u_crash, u_tol, u_imp1, u_imp2, u_imp3, u_miss_par, u_fork_bad, u_running):
            self.assertEqual(by_u[protected_u].category, "ACTIVE", f"expected {protected_u} protected")
            self.assertFalse(by_u[protected_u].selected)
        # Pi SUPERSEDED is strictly protected as pi_rollback_target.
        self.assertEqual(by_u[u_live_sup].category, "SUPERSEDED")
        self.assertEqual(by_u[u_live_sup].hard_block_reason, "pi_rollback_target")
        self.assertTrue(by_u[u_live_sup].is_protected)
        self.assertFalse(by_u[u_live_sup].selectable_in_tui)
        self.assertTrue(any("fragment" in w.lower() for w in rep.info_warnings))

    def test_pi_complement_whitelist_outbox_reverse_lookup_and_convergent_closure(self) -> None:
        db = _make_pi_t3_db(self.t3_home)
        old = time.time() - 72 * 3600
        old_iso = _iso_utc(old)
        t0, t1 = old - 600, old - 500
        slug = "--tmp-closure--"

        # (1) Missing thread row referencing a deleted Pi file -> complement whitelist blocks deletion!
        u_miss_t = "22222222-1111-4111-8111-000000000001"
        p_miss_t = _write_pi_session(
            self.pi_home, slug, u_miss_t, header_ts=_iso_utc(t0), mtime=old,
            entries=[{"type": "message", "id": "m1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "x"}}],
        )
        _add_pi_thread(
            db, tid="t-mt-del", title="DelMT", jsonl_path=p_miss_t, head_id="m1", deleted_at=old_iso,
            turns=[("tmt1", "completed", _iso_utc(t1), _iso_utc(t1), "m1")],
        )
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?,?,?)",
            ("t-nonexistent-thread", "pi", "pt:nonexistent", "completed", json.dumps({"driver": "pi", "nativeThreadId": str(p_miss_t)})),
        )

        # (2) Failed effect_outbox referencing ONLY providerSessionId (no literal path!) -> ID reverse-lookup protects!
        u_outbox = "22222222-1111-4111-8111-000000000002"
        p_outbox = _write_pi_session(
            self.pi_home, slug, u_outbox, header_ts=_iso_utc(t0), mtime=old,
            entries=[{"type": "message", "id": "o1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "x"}}],
        )
        conn.commit()
        conn.close()
        _add_pi_thread(
            db, tid="t-ob-del", title="DelOB", jsonl_path=p_outbox, head_id="o1", deleted_at=old_iso,
            psid="ps:failed-outbox-target", turns=[("tob1", "completed", _iso_utc(t1), _iso_utc(t1), "o1")],
        )
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO orchestration_v2_effect_outbox VALUES (?,?,?)",
            ("t-unrelated", "failed", json.dumps({"providerSessionId": "ps:failed-outbox-target"})),
        )

        # (3) Live turn without nativeThreadRef (same-dir rollback fallback) protects candidate containing turn id!
        u_orphan_t = "22222222-1111-4111-8111-000000000003"
        p_orphan_t = _write_pi_session(
            self.pi_home, slug, u_orphan_t, header_ts=_iso_utc(t0), mtime=old,
            entries=[{"type": "message", "id": "live-turn-id-99", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "x"}}],
        )
        conn.commit()
        conn.close()
        _add_pi_thread(
            db, tid="t-ot-del", title="DelOT", jsonl_path=p_orphan_t, head_id="live-turn-id-99", deleted_at=old_iso,
            turns=[("tot1", "completed", _iso_utc(t1), _iso_utc(t1), "live-turn-id-99")],
        )
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_turns VALUES (?,?,?,?,?,?,?)",
            ("turn-live-noref", "t-live-other", "pt:other", "completed", _iso_utc(t1), _iso_utc(t1),
             json.dumps({"nativeTurnRef": {"driver": "pi", "nativeId": "live-turn-id-99"}})),
        )
        conn.commit()
        conn.close()

        # (4) Convergent closure: A & B both DELETED, B.parentSession = A.
        #     Both eligible in preview, but selecting ONLY A (retaining B) rescues A in reverify!
        u_a = "22222222-1111-4111-8111-000000000004"
        u_b = "22222222-1111-4111-8111-000000000005"
        p_a = _write_pi_session(
            self.pi_home, slug, u_a, header_ts=_iso_utc(t0), mtime=old,
            entries=[{"type": "message", "id": "a-u1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "a"}}],
        )
        p_b = _write_pi_session(
            self.pi_home, slug, u_b, header_ts=_iso_utc(t1 + 10), mtime=old, parent_session=str(p_a),
            entries=[
                {"type": "message", "id": "a-u1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "a"}},
                {"type": "message", "id": "b-u1", "timestamp": _iso_utc(t1 + 20), "message": {"role": "user", "content": "b"}},
            ],
        )
        _add_pi_thread(db, tid="t-a", title="DelA", jsonl_path=p_a, head_id="a-u1", deleted_at=old_iso, turns=[("ta1", "completed", _iso_utc(t1), _iso_utc(t1), "a-u1")])
        _add_pi_thread(db, tid="t-b", title="DelB", jsonl_path=p_b, head_id="b-u1", deleted_at=old_iso, turns=[("tb1", "completed", _iso_utc(t1 + 20), _iso_utc(t1 + 20), "b-u1")])

        # (5) Structured spillPath from retained file rescues C, while plain-text mention does NOT rescue D!
        u_c = "22222222-1111-4111-8111-000000000006"
        u_d = "22222222-1111-4111-8111-000000000007"
        p_c = _write_pi_session(
            self.pi_home, slug, u_c, header_ts=_iso_utc(t0), mtime=old,
            entries=[{"type": "message", "id": "c-u1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "c"}}],
        )
        c_blobs = p_c.parent / f"{u_c}-blobs"
        c_blobs.mkdir()
        (c_blobs / "part.txt").write_text("spilled", encoding="utf-8")
        os.utime(c_blobs / "part.txt", (old, old))
        p_d = _write_pi_session(
            self.pi_home, slug, u_d, header_ts=_iso_utc(t0), mtime=old,
            entries=[{"type": "message", "id": "d-u1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "d"}}],
        )
        d_blobs = p_d.parent / f"{u_d}-blobs"
        d_blobs.mkdir()
        (d_blobs / "part.txt").write_text("unreferenced", encoding="utf-8")
        os.utime(d_blobs / "part.txt", (old, old))
        _add_pi_thread(db, tid="t-c", title="DelC", jsonl_path=p_c, head_id="c-u1", deleted_at=old_iso, turns=[("tc1", "completed", _iso_utc(t1), _iso_utc(t1), "c-u1")])
        _add_pi_thread(db, tid="t-d", title="DelD", jsonl_path=p_d, head_id="d-u1", deleted_at=old_iso, turns=[("td1", "completed", _iso_utc(t1), _iso_utc(t1), "d-u1")])
        # Retained native file cites c_blobs via structured spillPath, and d_blobs only in plain text.
        _write_pi_session(
            self.pi_home, slug, "22222222-1111-4111-8111-000000000099", header_ts=_iso_utc(t0), mtime=old,
            entries=[
                {"type": "toolResult", "id": "tr1", "details": {"spillPath": str(c_blobs / "part.txt")}},
                {"type": "message", "id": "m2", "message": {"role": "assistant", "content": f"Plain text {d_blobs / 'part.txt'}"}},
            ],
        )

        # (6) Nested pi-subagents file sessions/<slug>/<UUID>/child.jsonl referencing u_e rescues u_e!
        u_e = "22222222-1111-4111-8111-000000000008"
        p_e = _write_pi_session(
            self.pi_home, slug, u_e, header_ts=_iso_utc(t0), mtime=old,
            entries=[{"type": "message", "id": "e-u1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "e"}}],
        )
        _add_pi_thread(db, tid="t-e", title="DelE", jsonl_path=p_e, head_id="e-u1", deleted_at=old_iso, turns=[("te1", "completed", _iso_utc(t1), _iso_utc(t1), "e-u1")])
        nested_dir = self.pi_home / "sessions" / slug / "33333333-1111-4111-8111-000000000001"
        nested_dir.mkdir(parents=True)
        (nested_dir / "sub.jsonl").write_text(
            json.dumps({"type": "session", "version": 3, "id": "33333333-1111-4111-8111-000000000002", "parentSession": str(p_e)}) + "\n",
            encoding="utf-8",
        )

        shifted_now = time.time() + 48 * 3600
        with mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)), \
                mock.patch.object(mod.time, "time", return_value=shifted_now):
            rep, _ = mod.build_pi_plan(
                self.t3_home, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=24.0,
                skip_lsof=True, strict_circuit_breaker=True, tr=mod.Translator("en"),
            )
            assert rep is not None
            by_u = {s.uuid: s for s in rep.sessions}
            # Missing thread, failed outbox, orphan live turn, structured spillPath (C), nested subagent parentSession (E) -> all protected!
            for prot in (u_miss_t, u_outbox, u_orphan_t, u_c, u_e):
                self.assertEqual(by_u[prot].category, "ACTIVE", f"{prot} should be protected")
            # A, B, D are eligible when both A & B are selected.
            for ok_u in (u_a, u_b, u_d):
                self.assertEqual(by_u[ok_u].category, "DELETED")
                self.assertTrue(by_u[ok_u].selected)

            # Selecting ONLY A (retaining B) -> convergent reverify closure rescues A!
            rev_a_only = mod.reverify_pi_before_execute(
                self.t3_home, mod.Translator("en"), [by_u[u_a]], pi_home=self.pi_home, min_age_hours=24.0, skip_lsof=True,
            )
            self.assertEqual(rev_a_only.approved, [])
            self.assertEqual(len(rev_a_only.blocked), 1)
            self.assertIn("parentSession", rev_a_only.blocked[0][1])

            # Step 5 convergence: if A and B are both selected, and B is blocked in Step 5 (e.g. B's cwd busy),
            # reverify re-runs closure and rescues A too!
            # Make B have a distinct cwd from A so we can block only B via active_cwds in Step 4/5!
            p_b_cwd = _write_pi_session(
                self.pi_home, slug, u_b, header_ts=_iso_utc(t1 + 10), mtime=old,
                cwd="/tmp/busy-b-cwd", parent_session=str(p_a),
                entries=[
                    {"type": "message", "id": "a-u1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "a"}},
                    {"type": "message", "id": "b-u1", "timestamp": _iso_utc(t1 + 20), "message": {"role": "user", "content": "b"}},
                ],
            )
            self.assertEqual(p_b_cwd, p_b)
            rep2, _ = mod.build_pi_plan(
                self.t3_home, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=24.0,
                skip_lsof=True, strict_circuit_breaker=True, tr=mod.Translator("en"),
            )
            assert rep2 is not None
            by_u2 = {s.uuid: s for s in rep2.sessions}
        with mock.patch.object(mod, "_detect_active_pi_cwds", return_value=({mod._pi_norm_cwd("/tmp/busy-b-cwd")}, set(), None)), \
                mock.patch.object(mod.time, "time", return_value=shifted_now):
            rev_conv = mod.reverify_pi_before_execute(
                self.t3_home, mod.Translator("en"), [by_u2[u_a], by_u2[u_b]],
                pi_home=self.pi_home, min_age_hours=24.0, skip_lsof=True,
            )
        self.assertEqual(rev_conv.approved, [])
        self.assertEqual({s.uuid for s, _ in rev_conv.blocked}, {u_a, u_b})

    def test_pi_floor_normal_cooldown_and_home_toggle_rescan(self) -> None:
        db = _make_pi_t3_db(self.t3_home)
        real_now = time.time()
        now = real_now + 72 * 3600  # Age st_ctime of the files created below past every window.
        old = real_now - 3600
        slug = "--tmp-pi-toggle--"
        parent, child = ("77777777-1111-4111-8111-000000000001", "77777777-1111-4111-8111-000000000002")
        head = {"type": "message", "id": "u1", "timestamp": _iso_utc(old - 500), "message": {"role": "user", "content": "x"}}
        tail = {"type": "message", "id": "u2", "timestamp": _iso_utc(old - 400), "message": {"role": "user", "content": "y"}}
        p_parent = _write_pi_session(self.pi_home, slug, parent, header_ts=_iso_utc(old - 600), mtime=old, entries=[head])
        p_child = _write_pi_session(
            self.pi_home, slug, child, header_ts=_iso_utc(old - 450), mtime=old, parent_session=str(p_parent), entries=[head, tail],
        )
        _add_pi_thread(db, tid="t-p", title="Parent", jsonl_path=p_parent, head_id="u1", deleted_at=_iso_utc(old),
                       turns=[("tp", "completed", _iso_utc(old - 500), _iso_utc(old - 500), "u1")])
        _add_pi_thread(db, tid="t-c", title="Child", jsonl_path=p_child, head_id="u2", deleted_at=_iso_utc(old),
                       turns=[("tc", "completed", _iso_utc(old - 400), _iso_utc(old - 400), "u2")])

        def delete_child(age_hours: float) -> None:
            conn = sqlite3.connect(db)
            conn.execute("UPDATE orchestration_v2_projection_threads SET deleted_at=? WHERE thread_id='t-c'", (_iso_utc(now - age_hours * 3600),))
            conn.commit()
            conn.close()

        tr = mod.Translator("en")
        real_build = mod.build_pi_plan
        with mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)), \
                mock.patch.object(mod.time, "time", return_value=now):
            for age, min_age, note, hard in (
                (5.9, 0.0, "@note_pi_floor", "pi_cooldown_floor"),
                (6.1, 0.0, None, None),
                (6.1, 12.0, "@note_cooldown", None),
                (12.1, 12.0, None, None),
            ):
                with self.subTest(age=age, min_age=min_age):
                    delete_child(age)
                    rep, _ = real_build(self.t3_home, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=min_age, skip_lsof=True)
                    assert rep is not None
                    by_u = {s.uuid: s for s in rep.sessions}
                    self.assertEqual((by_u[child].skip_reason, by_u[child].hard_block_reason), (note, hard))
                    self.assertEqual(by_u[child].selected, note is None)
                    self.assertEqual(by_u[parent].category, "DELETED" if note is None else "ACTIVE", "held-back child must rescue its parent")

            # A parent past the floor must not look pickable while a hard-blocked child still references it.
            conn = sqlite3.connect(db)
            conn.execute("UPDATE orchestration_v2_projection_threads SET deleted_at=? WHERE thread_id='t-p'", (_iso_utc(now - 8 * 3600),))
            conn.commit()
            conn.close()
            for age, busy, want in ((2.0, set(), "ACTIVE"), (8.0, {mod._pi_norm_cwd("/tmp/demo-pi-proj")}, "DELETED"), (8.0, set(), "DELETED")):
                with self.subTest(child_age=age, busy=bool(busy)), \
                        mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(busy, set(), None)):
                    delete_child(age)
                    rep, _ = real_build(self.t3_home, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=12.0, skip_lsof=True)
                    row = {s.uuid: s for s in rep.sessions}[parent]
                    self.assertEqual(row.category, want)
                    self.assertEqual(row.selectable_in_tui, want == "DELETED" and not busy)
            conn = sqlite3.connect(db)
            conn.execute("UPDATE orchestration_v2_projection_threads SET deleted_at=? WHERE thread_id='t-p'", (_iso_utc(old),))
            conn.commit()
            conn.close()

            # A session previewed outside the window but re-touched into it is held back; an explicit in-cooldown pick is not.
            delete_child(6.1)
            rep, _ = real_build(self.t3_home, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=0.0, skip_lsof=True)
            both = [s for s in rep.sessions if s.category == "DELETED"]
            self.assertEqual({s.uuid for s in both}, {parent, child})
            res = mod.reverify_pi_before_execute(self.t3_home, tr, both, pi_home=self.pi_home, min_age_hours=12.0, skip_lsof=True)
            self.assertIn(tr("rev_cooldown"), [why for s, why in res.blocked if s.uuid == child])
            self.assertEqual(res.approved, [])
            rep, _ = real_build(self.t3_home, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=12.0, skip_lsof=True)
            pick = [s for s in rep.sessions if s.uuid == child]
            self.assertTrue(pick[0].too_recent and pick[0].selectable_in_tui)
            res = mod.reverify_pi_before_execute(self.t3_home, tr, pick, pi_home=self.pi_home, min_age_hours=12.0, skip_lsof=True)
            self.assertEqual([s.uuid for s in res.approved], [child])

            # Home toggle: Pi is rescanned only when a session sits between the floor and the cooldown.
            cfg_file = self.cfg_home / "t3-session-cleaner" / "config.json"
            args = mod.build_arg_parser().parse_args(["--t3-home", str(self.t3_home), "--pi-home", str(self.pi_home), "--skip-lsof", "--lang", "en"])
            prefs = {
                "antigravity": mod.TuiProviderPref(False, {"deleted", "index"}),
                "claude": mod.TuiProviderPref(False, {"deleted"}),
                "pi": mod.TuiProviderPref(True, {"deleted"}),
            }
            for age, remote, scans in ((6.1, False, 2), (6.1, True, 2), (12.1, False, 0)):
                with self.subTest(age=age, remote=remote):
                    cfg_file.unlink(missing_ok=True)
                    delete_child(age)
                    rep, _ = real_build(self.t3_home, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=12.0, skip_lsof=True)
                    frames: List[str] = []
                    keys = iter(["c", "c", "q"])
                    with mock.patch.object(mod, "_REMOTE_SSH_ACTIVE", remote), \
                            mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                            mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                            mock.patch.object(sys.stdin, "isatty", return_value=True), \
                            mock.patch.object(sys.stdout, "isatty", return_value=True), \
                            mock.patch.object(mod, "paint_screen", side_effect=lambda buf, *_a, **_kw: frames.append("\n".join(buf))), \
                            mock.patch.object(mod, "read_key", side_effect=lambda: next(keys)), \
                            mock.patch.object(mod, "build_pi_plan", side_effect=real_build) as build:
                        self.assertEqual(mod.run_interactive_menu(
                            self.t3_home, [rep], args, mod.Style(False), tr, init_provider_prefs=prefs,
                        ), 0)
                    self.assertEqual(build.call_count, scans)
                    first, off, on = [f for f in frames if "Scanning Pi" not in f]
                    self.assertIn("Cooldown off", off)
                    self.assertIn("· 100%", off)
                    for f in (first, on):
                        self.assertIn("Cooldown 12h", f)
                        self.assertEqual("· 100%" in f, scans == 0)
                    self.assertEqual("Remote session: cooldown" in off, remote)
                    self.assertEqual(cfg_file.exists(), not remote)

            # A session that aged past the cooldown (or is only cwd-busy) since the scan must not keep a stale label.
            for age, busy, scans in ((11.999, set(), 1), (8.0, {mod._pi_norm_cwd("/tmp/demo-pi-proj")}, 1), (2.0, set(), 0)):
                with self.subTest(aged=age, busy=bool(busy)), \
                        mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(busy, set(), None)):
                    delete_child(age)
                    rep, _ = real_build(self.t3_home, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=12.0, skip_lsof=True)
                    keys = iter(["c", "q"])
                    snaps: List[mod.MenuSnapshot] = []
                    real_snap = mod.build_menu_snapshot
                    with mock.patch.object(mod.time, "time", return_value=now + 10), \
                            mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                            mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                            mock.patch.object(sys.stdin, "isatty", return_value=True), \
                            mock.patch.object(sys.stdout, "isatty", return_value=True), \
                            mock.patch.object(mod, "paint_screen"), \
                            mock.patch.object(mod, "read_key", side_effect=lambda: next(keys)), \
                            mock.patch.object(mod, "build_menu_snapshot", side_effect=lambda *a, **kw: snaps.append(real_snap(*a, **kw)) or snaps[-1]), \
                            mock.patch.object(mod, "build_pi_plan", side_effect=real_build) as build:
                        self.assertEqual(mod.run_interactive_menu(
                            self.t3_home, [rep], args, mod.Style(False), tr, init_provider_prefs=prefs,
                        ), 0)
                    self.assertEqual(build.call_count, scans)
                    self.assertEqual({s.uuid for s in snaps[-1].clean_targets}, {parent, child} if age > 11 else set())

    def test_pi_preview_only_offers_what_reverify_approves(self) -> None:
        """Three generations linked by parentSession or spillPath: any preview selection must pass reverify whole."""
        db = _make_pi_t3_db(self.t3_home)
        now = time.time() + 72 * 3600  # Age st_ctime of the files created below past every window.
        old = now - 73 * 3600
        uids = [f"88888888-1111-4111-8111-00000000000{i}" for i in range(3)]
        slug = "--tmp-pi-chain--"
        msgs = [
            {"type": "message", "id": f"u{i}", "timestamp": _iso_utc(old - 500 + i * 50), "message": {"role": "user", "content": "x"}}
            for i in range(3)
        ]
        tr = mod.Translator("en")

        def write_chain(links: Tuple[str, ...]) -> List[Path]:
            files: List[Path] = []
            entries: List[dict] = []
            for i, uid in enumerate(uids):
                link = links[i - 1] if i else ""
                entries = [*(entries if link == "parent" else ()), msgs[i]]  # A Pi fork copies its parent's history.
                if link == "spill":
                    cited = files[-1].parent / f"{uids[i - 1]}-blobs" / "part.txt"
                    entries = [{"type": "toolResult", "id": f"r{i}", "details": {"spillPath": str(cited)}}, *entries]
                files.append(_write_pi_session(
                    self.pi_home, slug, uid, header_ts=_iso_utc(old - 510 + i * 50), mtime=old, entries=entries,
                    parent_session=str(files[-1]) if link == "parent" else None,
                ))
                blobs = files[-1].parent / f"{uid}-blobs"
                blobs.mkdir(exist_ok=True)
                (blobs / "part.txt").write_text("spilled", encoding="utf-8")
                os.utime(blobs / "part.txt", (old, old))
                os.utime(blobs, (old, old))
            return files

        for i, fp in enumerate(write_chain(("parent", "parent"))):
            ts = _iso_utc(old - 500 + i * 50)
            _add_pi_thread(db, tid=f"t{i}", title=f"T{i}", jsonl_path=fp, head_id=f"u{i}", deleted_at=_iso_utc(old), turns=[(f"tn{i}", "completed", ts, ts, f"u{i}")])

        with mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)), \
                mock.patch.object(mod.time, "time", return_value=now):
            for links in itertools.product(("parent", "spill"), repeat=2):
                write_chain(links)
                for ages in itertools.product((2.0, 8.0, 18.0), repeat=3):
                    conn = sqlite3.connect(db)
                    for i, age in enumerate(ages):
                        conn.execute("UPDATE orchestration_v2_projection_threads SET deleted_at=? WHERE thread_id=?", (_iso_utc(now - age * 3600), f"t{i}"))
                    conn.commit()
                    conn.close()
                    for min_age in (0.0, 12.0):
                        with self.subTest(links=links, ages=ages, min_age=min_age):
                            rep, _ = mod.build_pi_plan(self.t3_home, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=min_age, skip_lsof=True)
                            assert rep is not None
                            for picked in ([s for s in rep.sessions if s.selectable_in_tui], [s for s in rep.sessions if s.selected]):
                                res = mod.reverify_pi_before_execute(self.t3_home, tr, picked, pi_home=self.pi_home, min_age_hours=min_age, skip_lsof=True)
                                self.assertEqual({s.uuid for s in res.approved}, {s.uuid for s in picked})
                            if min(ages) > 12 or (min_age == 0 and min(ages) > 6):
                                self.assertEqual(sum(s.selected for s in rep.sessions), 3)

    def test_pi_cooldown_ctime_process_cwd_probes_and_cli_matrix(self) -> None:
        db = _make_pi_t3_db(self.t3_home)
        now = time.time()
        old = now - 72 * 3600
        recent = now - 2 * 3600
        old_iso = _iso_utc(old)
        recent_iso = _iso_utc(recent)
        slug = "--tmp-pi-guard--"

        # (1) Exact process matching: never matches pip/pipewire/ping.
        for non_pi in (("pip", "pip install x"), ("pipewire", "/usr/bin/pipewire"), ("ping", "ping 1.1.1.1"), ("python3", "python3 pip.py")):
            self.assertFalse(mod._pi_is_proc_match(*non_pi), f"false positive for {non_pi}")
        for yes_pi in (
            ("pi", "pi"), ("pi-rpc", "pi-rpc --mode rpc"), ("pi-coding-agent", "pi-coding-agent"),
            ("node", "node /opt/node_modules/.bin/pi"), ("node", "node /opt/pi-coding-agent/dist/cli.js"),
        ):
            self.assertTrue(mod._pi_is_proc_match(*yes_pi), f"missed {yes_pi}")

        # (2) Unconditional 6h floor: --min-age 0 --skip-lsof CANNOT bypass recent mtime, recent deleted_at, or fresh st_ctime!
        u_rec_del = "44444444-1111-4111-8111-000000000001"
        u_old_ok = "44444444-1111-4111-8111-000000000002"
        p_rec = _write_pi_session(
            self.pi_home, slug, u_rec_del, header_ts=_iso_utc(old - 600), mtime=old, cwd="/tmp/cwd-rec",
            entries=[{"type": "message", "id": "r1", "timestamp": _iso_utc(old - 500), "message": {"role": "user", "content": "r"}}],
        )
        p_ok = _write_pi_session(
            self.pi_home, slug, u_old_ok, header_ts=_iso_utc(old - 600), mtime=old, cwd="/tmp/cwd-ok",
            entries=[{"type": "message", "id": "k1", "timestamp": _iso_utc(old - 500), "message": {"role": "user", "content": "k"}}],
        )
        _add_pi_thread(db, tid="t-rec", title="RecDel", jsonl_path=p_rec, head_id="r1", deleted_at=recent_iso, turns=[("tr1", "completed", _iso_utc(old - 500), _iso_utc(old - 500), "r1")])
        _add_pi_thread(db, tid="t-ok", title="OldOk", jsonl_path=p_ok, head_id="k1", deleted_at=old_iso, turns=[("tk1", "completed", _iso_utc(old - 500), _iso_utc(old - 500), "k1")])

        # Notice real files created just now have fresh st_ctime (now) -> MUST be blocked by st_ctime 6h guard!
        with mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)):
            rep_ctime, _ = mod.build_pi_plan(
                self.t3_home, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=0.0, skip_lsof=True,
            )
            assert rep_ctime is not None
            by_ct = {s.uuid: s for s in rep_ctime.sessions}
            self.assertEqual(by_ct[u_old_ok].hard_block_reason, "pi_cooldown_floor")
            self.assertFalse(by_ct[u_old_ok].selected)

        # Simulate aged st_ctime via time.time() shifted +48h: old_ok becomes eligible while recent deleted_at stays blocked!
        with mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)), \
                mock.patch.object(mod.time, "time", return_value=now + 48 * 3600):
            # Make rec_del deleted_at 2h before shifted now
            c = sqlite3.connect(db)
            c.execute("UPDATE orchestration_v2_projection_threads SET deleted_at=? WHERE thread_id='t-rec'", (_iso_utc(now + 46 * 3600),))
            c.commit()
            c.close()
            rep_aged, _ = mod.build_pi_plan(
                self.t3_home, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=0.0, skip_lsof=True,
            )
        assert rep_aged is not None
        by_ag = {s.uuid: s for s in rep_aged.sessions}
        self.assertTrue(by_ag[u_old_ok].selected)
        self.assertEqual(by_ag[u_rec_del].hard_block_reason, "pi_cooldown_floor")
        self.assertFalse(by_ag[u_rec_del].selected)

        # (3) Linux /proc/<pid>/cwd with ' (deleted)' suffix + environ T3CODE_THREAD_ID probe.
        fake_proc = self.tmp / "fake_proc_pi"
        (fake_proc / str(os.getpid()) / "fd").mkdir(parents=True)
        p1 = fake_proc / "9001"
        p1.mkdir(parents=True)
        (p1 / "comm").write_text("pi\n", encoding="utf-8")
        (p1 / "cmdline").write_bytes(b"pi\x00")
        os.symlink("/tmp/cwd-ok (deleted)", p1 / "cwd")
        (p1 / "environ").write_bytes(b"FOO=1\x00T3CODE_THREAD_ID=t-env-prot\x00")
        with mock.patch.object(mod, "platform_family", return_value="linux"), \
                mock.patch.dict(os.environ, {"T3_CLEAN_PROC_ROOT": str(fake_proc)}):
            cwds_l, tids_l, err_l = mod._detect_active_pi_cwds()
        self.assertIsNone(err_l)
        self.assertIn(mod._pi_norm_cwd("/tmp/cwd-ok"), cwds_l)
        self.assertIn("t-env-prot", tids_l)

        # (4) macOS lsof rc=1 with dead pid succeeds, while rc=1 with live missing pid fails closed!
        fake_ps = mock.Mock(returncode=0, stdout="9001 pi pi\n9002 pi pi\n")
        fake_lsof_ok = mock.Mock(returncode=1, stdout="p9001\nn/tmp/cwd-ok\n")
        with mock.patch.object(mod, "platform_family", return_value="darwin"), \
                mock.patch.object(mod.subprocess, "run", side_effect=[fake_ps, fake_lsof_ok]), \
                mock.patch.object(mod, "_pid_alive", return_value=False):
            cwds_d, _, err_d = mod._detect_active_pi_cwds()
        self.assertIsNone(err_d)
        self.assertIn(mod._pi_norm_cwd("/tmp/cwd-ok"), cwds_d)

        with mock.patch.object(mod, "platform_family", return_value="darwin"), \
                mock.patch.object(mod.subprocess, "run", side_effect=[fake_ps, fake_lsof_ok]), \
                mock.patch.object(mod, "_pid_alive", return_value=True):
            _, _, err_d_live = mod._detect_active_pi_cwds()
        self.assertIsNotNone(err_d_live)

        # (5) CLI Pi conflict matrix.
        for bad_argv in (
            ["--enable", "pi", "--disable", "pi"],
            ["--enable", "pi", "--pi", "off"],
            ["--pi", "off", "--pi", "deleted"],
            ["--pi", "deleted", "--pi", "off"],
            ["--disable", "pi", "--pi", "deleted"],
        ):
            r = subprocess.run(
                [sys.executable, str(SCRIPT), "--t3-home", str(self.t3_home), "--pi-home", str(self.pi_home), "--no-color", *bad_argv],
                env=self.env, capture_output=True, text=True,
            )
            self.assertEqual(r.returncode, 2, f"expected 2 for {bad_argv}: {r.stderr}")

        # --disable pi --pi off is idempotent and never calls build_pi_plan.
        with mock.patch.object(mod, "build_pi_plan", side_effect=AssertionError("pi must not scan")), \
                redirect_stdout(io.StringIO()):
            rc_p_off = mod.main([
                "--t3-home", str(self.t3_home), "--pi-home", str(self.pi_home),
                "-n", "--no-color", "--disable", "pi", "--pi", "off", "--disable", "antigravity", "--disable", "claude",
            ])
        self.assertEqual(rc_p_off, 0)

    def test_pi_move_order_blobs_atomic_rollback_post_move_post_trash_and_restore(self) -> None:
        db = _make_pi_t3_db(self.t3_home)
        now = time.time()
        old = now - 72 * 3600
        old_iso = _iso_utc(old)
        t0, t1 = old - 600, old - 500
        slug = "--tmp-pi-e2e--"

        # Two cleanable Pi sessions (one with <UUID>-blobs/, plus one orphan *-blobs/ that must NEVER be touched).
        u1 = "55555555-1111-4111-8111-000000000001"
        u2 = "55555555-1111-4111-8111-000000000002"
        p1 = _write_pi_session(
            self.pi_home, slug, u1, header_ts=_iso_utc(t0), mtime=old, cwd="/tmp/e2e-1",
            entries=[{"type": "message", "id": "m1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "hi"}}],
        )
        b1 = p1.parent / f"{u1}-blobs"
        b1.mkdir()
        (b1 / "chunk.txt").write_text("blob-payload", encoding="utf-8")
        os.utime(b1 / "chunk.txt", (old, old))
        orphan_blobs = p1.parent / "66666666-1111-4111-8111-000000000099-blobs"
        orphan_blobs.mkdir()
        (orphan_blobs / "keep.txt").write_text("orphan", encoding="utf-8")

        p2 = _write_pi_session(
            self.pi_home, slug, u2, header_ts=_iso_utc(t0), mtime=old, cwd="/tmp/e2e-2",
            entries=[{"type": "message", "id": "m2", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "hi2"}}],
        )
        _add_pi_thread(db, tid="t-e1", title="E2E1", jsonl_path=p1, head_id="m1", deleted_at=old_iso, turns=[("te1", "completed", _iso_utc(t1), _iso_utc(t1), "m1")])
        _add_pi_thread(db, tid="t-e2", title="E2E2", jsonl_path=p2, head_id="m2", deleted_at=old_iso, turns=[("te2", "completed", _iso_utc(t1), _iso_utc(t1), "m2")])

        # Shift clock +48h so freshly created files pass st_ctime 6h floor in isolated test.
        shifted_now = now + 48 * 3600

        # (1) Post-move appendFileSync fragment reappearance:
        #     after moving p1, b1, p2 to staging, a late fragment is written to p1 ->
        #     p1+b1 stay intact in staging (late fragment untouched!) AND p2 rolls back cleanly!
        with mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)), \
                mock.patch.object(mod.time, "time", return_value=shifted_now):
            rep, _ = mod.build_pi_plan(self.t3_home, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=24.0, skip_lsof=True)
            assert rep is not None
            chosen = [s for s in rep.sessions if s.selected]
            self.assertEqual({s.uuid for s in chosen}, {u1, u2})

            orig_pm = mod._pi_post_move_verify
            def _inject_fragment(root_res, moved_items, **kw):
                p1.write_text(json.dumps({"type": "message", "parentId": "m1", "id": "late1"}) + "\n", encoding="utf-8")
                return orig_pm(root_res, moved_items, **kw)

            patched_spec = mod.ProviderSpec(**{**mod.PI_SPEC.__dict__, "post_move_verify": _inject_fragment})
            with mock.patch.dict(mod.PROVIDER_BY_KEY, {"pi": patched_spec}), \
                    mock.patch.object(mod, "PROVIDER_SPECS", (mod.ANTIGRAVITY_SPEC, mod.CLAUDE_SPEC, patched_spec)):
                out_frag = mod._run_cleanup(
                    self.t3_home, chosen, skip_lsof=True, min_age_hours=24.0,
                    home_overrides={"pi": self.pi_home}, st=mod.Style(False), tr=mod.Translator("en"),
                )
        self.assertEqual(out_frag.exit_code, 1)
        self.assertIn("parentId", "\n".join(out_frag.stderr_lines))
        self.assertIn("late1", p1.read_text(encoding="utf-8"))  # late fragment untouched!
        self.assertTrue(p2.exists())  # unaffected sibling p2 rolled back cleanly!
        # Staging dir is under pi_home (never inside sessions/) and holds u1's original bundle.
        self.assertFalse((self.pi_home / "sessions" / ".t3-clean-staging").exists())
        staged_bundles = list((self.pi_home / ".t3-clean-staging").iterdir())
        self.assertEqual(len(staged_bundles), 1)
        self.assertTrue((staged_bundles[0] / "sessions" / slug / p1.name).exists())
        self.assertTrue((staged_bundles[0] / "sessions" / slug / b1.name / "chunk.txt").exists())

        # Clean up staged bundle & restore p1/b1 for clean move-order + post-trash + restore.sh round-trip test.
        p1.unlink()
        shutil.move(str(staged_bundles[0] / "sessions" / slug / p1.name), str(p1))
        shutil.move(str(staged_bundles[0] / "sessions" / slug / b1.name), str(b1))
        shutil.rmtree(self.pi_home / ".t3-clean-staging")
        os.utime(p1, (old, old))
        os.utime(b1 / "chunk.txt", (old, old))

        # (2) Clean execution: verify explicit rename order [jsonl, blobs], orphan blobs untouched,
        #     post_trash_verify emits warning with bundle name if orig reappears after Trash,
        #     and restore.sh restores blobs-first cleanly!
        rename_log: List[str] = []
        real_rename = os.rename
        def _spy_rename(src, dst):
            rename_log.append(Path(src).name)
            return real_rename(src, dst)

        orig_pt = mod._pi_post_trash_verify
        def _inject_post_trash(root_res, moved_items, bname, *, tr):
            p2.write_text('{"type":"message","id":"after-trash"}\n', encoding="utf-8")
            return orig_pt(root_res, moved_items, bname, tr=tr)

        patched_pt = mod.ProviderSpec(**{**mod.PI_SPEC.__dict__, "post_trash_verify": _inject_post_trash})
        with mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)), \
                mock.patch.object(mod.time, "time", return_value=shifted_now), \
                mock.patch.object(mod.os, "rename", side_effect=_spy_rename), \
                mock.patch.dict(mod.PROVIDER_BY_KEY, {"pi": patched_pt}), \
                mock.patch.object(mod, "PROVIDER_SPECS", (mod.ANTIGRAVITY_SPEC, mod.CLAUDE_SPEC, patched_pt)):
            rep_ok, _ = mod.build_pi_plan(self.t3_home, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=24.0, skip_lsof=True)
            assert rep_ok is not None
            chosen_ok = [s for s in rep_ok.sessions if s.selected]
            out_ok = mod._run_cleanup(
                self.t3_home, chosen_ok, skip_lsof=True, min_age_hours=24.0,
                home_overrides={"pi": self.pi_home}, st=mod.Style(False), tr=mod.Translator("en"),
            )
        self.assertEqual(out_ok.exit_code, 0, out_ok.stderr_lines)
        self.assertEqual(out_ok.cleaned_count, 2)
        self.assertTrue(out_ok.has_warnings)
        self.assertIn("reappeared after moving bundle", "\n".join(out_ok.stdout_lines))
        # Explicit move order: jsonl moved BEFORE blobs!
        self.assertLess(rename_log.index(p1.name), rename_log.index(b1.name))
        # Orphan blobs untouched!
        self.assertTrue((orphan_blobs / "keep.txt").exists())
        self.assertFalse(p1.exists() or b1.exists())

        # Run restore.sh from Trash bundle: u1 restores cleanly (blobs first), u2 skipped because after-trash exists!
        bundles = list(self.trash_dir.iterdir())
        self.assertEqual(len(bundles), 1)
        rsh = bundles[0] / "restore.sh"
        r_res = subprocess.run(["/bin/sh", str(rsh)], capture_output=True, text=True)
        self.assertEqual(r_res.returncode, 0, r_res.stderr)
        self.assertTrue(p1.exists() and (b1 / "chunk.txt").exists())
        self.assertIn("after-trash", p2.read_text(encoding="utf-8"))  # never overwritten!
        self.assertIn("skipped 1 session group", r_res.stdout)

    def test_pi_protection_graph_session_bindings_breaker_and_turn_driver(self) -> None:
        db = _make_pi_t3_db(self.t3_home)
        now = time.time()
        old = now - 72 * 3600
        old_iso = _iso_utc(old)
        t0, t1 = old - 600, old - 500
        slug = "--tmp-graph--"
        shifted_now = now + 48 * 3600

        def make_del(idx: int, tid: str) -> Tuple[str, Path]:
            uid = f"77777777-1111-4111-8111-{idx:012d}"
            p = _write_pi_session(
                self.pi_home, slug, uid, header_ts=_iso_utc(t0), mtime=old, cwd=f"/tmp/g-{idx}",
                entries=[{"type": "message", "id": f"m{idx}", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "x"}}],
            )
            _add_pi_thread(
                db, tid=tid, title=f"Del{idx}", jsonl_path=p, head_id=f"m{idx}", deleted_at=old_iso,
                turns=[(f"turn-{idx}", "completed", _iso_utc(t1 - 5), _iso_utc(t1 + 5), f"m{idx}")],
            )
            return uid, p

        # (1) Live pending provider_threads with nativeThreadRef=null and forkedFrom.providerThreadId -> protects D1!
        u1, _p1 = make_del(1, "t-d1")
        # (2) Ready handoff referenced by live provider_threads.handoffIds + failed handoff -> protect D2 & D3!
        u2, _p2 = make_del(2, "t-d2")
        u3, _p3 = make_del(3, "t-d3")
        # (3) Waiting subagent referencing D4 via provider_thread_id / child_thread_id -> protects D4!
        u4, _p4 = make_del(4, "t-d4")
        # (4) Session bindings: D5's provider_session S2 is missing; D6's S2 is running & bound via bindings to live L!
        u5, p5 = make_del(5, "t-d5")
        u6, _p6 = make_del(6, "t-d6")
        # (5) D7 has a second deleted thread bound via provider_session_bindings with a RECENT deleted_at -> blocked by the 6h floor!
        u7, _p7 = make_del(7, "t-d7")
        # (6) D8 has ONLY a codex-attributed turn (no Pi turn) -> MUST NOT reconcile user message!
        u8 = "77777777-1111-4111-8111-000000000008"
        p8 = _write_pi_session(
            self.pi_home, slug, u8, header_ts=_iso_utc(t0), mtime=old, cwd="/tmp/g-8",
            entries=[{"type": "message", "id": "m8", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "x"}}],
        )
        _add_pi_thread(db, tid="t-d8", title="Del8", jsonl_path=p8, head_id="m8", deleted_at=old_iso, turns=[])
        # (7) D9 is protected via orchestration_v2_legacy_imports (4th import guard)!
        u9, _p9 = make_del(9, "t-d9")
        # (8) D10 has a missing parentSession AND all user messages reconciled by turns -> directly hits rev_pi_parent!
        u10 = "77777777-1111-4111-8111-000000000010"
        p10 = _write_pi_session(
            self.pi_home, slug, u10, header_ts=_iso_utc(t0), mtime=old, cwd="/tmp/g-10",
            parent_session=str(self.pi_home / "sessions" / slug / "2026-12-19T00-00-00-000Z_88888888-1111-4111-8111-000000000001.jsonl"),
            entries=[{"type": "message", "id": "m10", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "x"}}],
        )
        _add_pi_thread(
            db, tid="t-d10", title="Del10", jsonl_path=p10, head_id="m10", deleted_at=old_iso,
            turns=[("turn-10", "completed", _iso_utc(t1 - 5), _iso_utc(t1 + 5), "m10")],
        )
        # (9) Control clean session D11 -> stays DELETED & selected!
        u11, _p11 = make_del(11, "t-d11")

        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)",
            ("t-live-g", "LiveG", "pi", "pi", None, None, json.dumps({})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?,?)",
            ("t-live-g", "pi", "pt:live-fork", "ps:live-g", json.dumps({
                "driver": "pi", "nativeThreadRef": None,
                "forkedFrom": {"providerThreadId": "pt:t-d1"},
                "handoffIds": ["ho:ready-d2"],
            })),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_context_handoffs VALUES (?,?,?,?,?)",
            ("ho:ready-d2", "t-d2", "pt:live-fork", "ready", json.dumps({
                "id": "ho:ready-d2", "fromProviderThreadIds": ["pt:t-d2"], "toProviderThreadId": "pt:live-fork",
            })),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_context_handoffs VALUES (?,?,?,?,?)",
            ("ho:failed-d3", "t-d3", "pt:other", "failed", json.dumps({
                "id": "ho:failed-d3", "fromProviderThreadIds": ["pt:t-d3"],
            })),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?,?,?,?)",
            ("t-d4", "pi", "pt:t-d4", "t-d4", "waiting", json.dumps({"providerThreadId": "pt:t-d4", "childThreadId": "t-d4"})),
        )
        # Break D5 session (missing ps:t-d5) and bind D6 to a running session owned by t-live-g!
        conn.execute("DELETE FROM orchestration_v2_projection_provider_sessions WHERE provider_session_id='ps:t-d5'")
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_sessions VALUES (?,?,?,?,?,?)",
            ("ps:shared-run", "t-live-g", "pi", "pi", "running", json.dumps({"driver": "pi", "status": "running"})),
        )
        conn.execute("INSERT INTO orchestration_v2_projection_provider_session_bindings VALUES (?,?)", ("ps:shared-run", "t-d6"))
        # Bind D7's session to a second deleted thread deleted only 1h before shifted_now!
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)",
            ("t-d7-rec", "Del7Rec", "pi", "pi", None, _iso_utc(shifted_now - 3600), json.dumps({})),
        )
        conn.execute("INSERT INTO orchestration_v2_projection_provider_session_bindings VALUES (?,?)", ("ps:t-d7", "t-d7-rec"))
        # Insert codex turn for D8 (must not grant Pi reconciliation!).
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_turns VALUES (?,?,?,?,?,?,?)",
            ("turn-8-codex", "t-d8", "pt:t-d8", "completed", _iso_utc(t1 - 5), _iso_utc(t1 + 5),
             json.dumps({"nativeThreadRef": {"driver": "codex", "nativeId": str(p8)}})),
        )
        # Legacy imports table for D9.
        conn.execute("CREATE TABLE orchestration_v2_legacy_imports (thread_id TEXT)")
        conn.execute("INSERT INTO orchestration_v2_legacy_imports VALUES ('t-d9')")
        conn.commit()
        conn.close()

        with mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)), \
                mock.patch.object(mod.time, "time", return_value=shifted_now):
            rep, pi_st = mod.build_pi_plan(
                self.t3_home, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=24.0,
                skip_lsof=True, strict_circuit_breaker=True, tr=mod.Translator("en"),
            )
            assert rep is not None and pi_st is not None
            by_u = {s.uuid: s for s in rep.sessions}
            self.assertEqual(by_u[u11].category, "DELETED")
            self.assertTrue(by_u[u11].selected)
            for prot_u in (u1, u2, u3, u4, u5, u6, u8, u9, u10):
                self.assertEqual(by_u[prot_u].category, "ACTIVE", f"expected {prot_u} protected")
                self.assertFalse(by_u[prot_u].selected)
            self.assertEqual(by_u[u7].hard_block_reason, "pi_cooldown_floor")
            self.assertFalse(by_u[u7].selected)
            # Directly verify D10 fails specifically on rev_pi_parent (not unreconciled message!).
            _, _, entries_d, _, _, _, _ = mod._scan_pi_disk(self.pi_home)
            err_10, _, _ = mod._verify_pi_candidate_full(entries_d[(p10.parent.resolve(), p10.name)], pi_st, {}, tr=mod.Translator("en"))
            self.assertEqual(err_10, mod.Translator("en")("rev_pi_parent"))

            # Active 0-match circuit breaker: live Pi thread with non-absolute bare UUID nativeId MUST trip breaker!
            conn = sqlite3.connect(db)
            conn.execute(
                "UPDATE orchestration_v2_projection_provider_threads SET payload_json=? WHERE provider_thread_id='pt:live-fork'",
                (json.dumps({"driver": "pi", "nativeThreadRef": {"driver": "pi", "nativeId": u11}}),),
            )
            conn.commit()
            conn.close()
            with self.assertRaises(mod.ContractError):
                mod.build_pi_plan(self.t3_home, pi_home=self.pi_home, pi_scope="deleted", skip_lsof=True, strict_circuit_breaker=True)

            # Live Pi thread with unmatched absolute .jsonl path ALSO trips active 0-match circuit breaker!
            conn = sqlite3.connect(db)
            conn.execute(
                "UPDATE orchestration_v2_projection_provider_threads SET payload_json=? WHERE provider_thread_id='pt:live-fork'",
                (json.dumps({"driver": "pi", "nativeThreadRef": {"driver": "pi", "nativeId": "/nonexistent/2026-12-20T00-00-00-000Z_99999999-1111-4111-8111-000000000099.jsonl"}}),),
            )
            conn.commit()
            conn.close()
            with self.assertRaises(mod.ContractError):
                mod.build_pi_plan(self.t3_home, pi_home=self.pi_home, pi_scope="deleted", skip_lsof=True, strict_circuit_breaker=True)

            # Whitespace-only JSON in effect_outbox MUST fail closed with ContractError!
            conn = sqlite3.connect(db)
            conn.execute("DELETE FROM orchestration_v2_projection_provider_threads WHERE provider_thread_id='pt:live-fork'")
            conn.execute("INSERT INTO orchestration_v2_effect_outbox VALUES ('t-x', 'failed', '   ')")
            conn.commit()
            conn.close()
            with self.assertRaises(mod.ContractError):
                mod.build_pi_plan(self.t3_home, pi_home=self.pi_home, pi_scope="deleted", skip_lsof=True, strict_circuit_breaker=True)
            self.assertTrue(p5.exists())

    def test_pi_purity_escapes_subagent_dirs_blobs_ctime_and_reverify_drift(self) -> None:
        db = _make_pi_t3_db(self.t3_home)
        now = time.time()
        old = now - 72 * 3600
        old_iso = _iso_utc(old)
        t0, t1 = old - 600, old - 500
        slug = "--tmp-drift--"
        shifted_now = now + 48 * 3600

        # (1) Corrupt user timestamp (even with exact turn id), trailing record without id, self-referential parentSession.
        u_bad_ts = "88888888-1111-4111-8111-000000000001"
        p_bad_ts = _write_pi_session(
            self.pi_home, slug, u_bad_ts, header_ts=_iso_utc(t0), mtime=old,
            entries=[{"type": "message", "id": "bt1", "timestamp": "not-a-date", "message": {"role": "user", "content": "x"}}],
        )
        _add_pi_thread(db, tid="t-bt", title="BT", jsonl_path=p_bad_ts, head_id="bt1", deleted_at=old_iso, turns=[("tbt", "completed", _iso_utc(t1), _iso_utc(t1), "bt1")])

        u_no_id = "88888888-1111-4111-8111-000000000002"
        p_no_id = _write_pi_session(
            self.pi_home, slug, u_no_id, header_ts=_iso_utc(t0), mtime=old,
            entries=[
                {"type": "message", "id": "ni1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "x"}},
                {"type": "message", "timestamp": _iso_utc(t1 + 1), "message": {"role": "assistant", "content": "no id tail"}},
            ],
        )
        _add_pi_thread(db, tid="t-ni", title="NI", jsonl_path=p_no_id, head_id="ni1", deleted_at=old_iso, turns=[("tni", "completed", _iso_utc(t1), _iso_utc(t1), "ni1")])

        u_self_p = "88888888-1111-4111-8111-000000000003"
        p_self_p = self.pi_home / "sessions" / slug / f"2026-12-20T00-00-00-000Z_{u_self_p}.jsonl"
        _write_pi_session(
            self.pi_home, slug, u_self_p, header_ts=_iso_utc(t1 + 10), mtime=old, parent_session=str(p_self_p),
            entries=[{"type": "message", "id": "sp1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "x"}}],
        )
        _add_pi_thread(db, tid="t-sp", title="SP", jsonl_path=p_self_p, head_id="sp1", deleted_at=old_iso, turns=[])

        # (2) Sibling <TS>_<UUID>/ (pi-subagents) AND <UUID>/ directories both protect!
        u_sub_stem = "88888888-1111-4111-8111-000000000004"
        p_sub_stem = _write_pi_session(
            self.pi_home, slug, u_sub_stem, header_ts=_iso_utc(t0), mtime=old,
            entries=[{"type": "message", "id": "ss1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "x"}}],
        )
        _add_pi_thread(db, tid="t-ss", title="SS", jsonl_path=p_sub_stem, head_id="ss1", deleted_at=old_iso, turns=[("tss", "completed", _iso_utc(t1), _iso_utc(t1), "ss1")])
        (p_sub_stem.parent / p_sub_stem.stem).mkdir()

        # (3) Unicode-escaped "spill\u0050ath" + symlinked external blobs dir rescues candidate!
        u_esc = "88888888-1111-4111-8111-000000000005"
        p_esc = _write_pi_session(
            self.pi_home, slug, u_esc, header_ts=_iso_utc(t0), mtime=old,
            entries=[{"type": "message", "id": "es1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "x"}}],
        )
        esc_blobs = p_esc.parent / f"{u_esc}-blobs"
        esc_blobs.mkdir()
        (esc_blobs / "out.txt").write_text("hi", encoding="utf-8")
        os.utime(esc_blobs / "out.txt", (old, old))
        ext_link = self.tmp / "blobs_alias"
        os.symlink(esc_blobs, ext_link)
        _add_pi_thread(db, tid="t-es", title="ES", jsonl_path=p_esc, head_id="es1", deleted_at=old_iso, turns=[("tes", "completed", _iso_utc(t1), _iso_utc(t1), "es1")])
        # Retained file cites ext_link/out.txt with JSON-escaped key "spill\u0050ath"!
        p_ret = _write_pi_session(self.pi_home, slug, "88888888-1111-4111-8111-000000000090", header_ts=_iso_utc(t0), mtime=old)
        with p_ret.open("a", encoding="utf-8") as fh:
            fh.write('{"type":"toolResult","id":"tr-esc","details":{"spill\\u0050ath":' + json.dumps(str(ext_link / "out.txt")) + '}}\n')

        # (4) Blobs dir self recent mtime blocks candidate via 6h floor!
        u_bdir_rec = "88888888-1111-4111-8111-000000000006"
        p_bdir_rec = _write_pi_session(
            self.pi_home, slug, u_bdir_rec, header_ts=_iso_utc(t0), mtime=old,
            entries=[{"type": "message", "id": "bd1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "x"}}],
        )
        bd_rec = p_bdir_rec.parent / f"{u_bdir_rec}-blobs"
        bd_rec.mkdir()
        os.utime(bd_rec, (shifted_now - 60, shifted_now - 60))
        _add_pi_thread(db, tid="t-bdr", title="BDR", jsonl_path=p_bdir_rec, head_id="bd1", deleted_at=old_iso, turns=[("tbdr", "completed", _iso_utc(t1), _iso_utc(t1), "bd1")])

        # (5) Preview closure ordering: child B is in cooldown -> parent A is already rescued in preview!
        u_pa = "88888888-1111-4111-8111-000000000007"
        u_cb = "88888888-1111-4111-8111-000000000008"
        p_pa = _write_pi_session(
            self.pi_home, slug, u_pa, header_ts=_iso_utc(t0), mtime=old,
            entries=[{"type": "message", "id": "pa1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "a"}}],
        )
        p_cb = _write_pi_session(
            self.pi_home, slug, u_cb, header_ts=_iso_utc(t1 + 10), mtime=old, parent_session=str(p_pa),
            entries=[
                {"type": "message", "id": "pa1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "a"}},
                {"type": "message", "id": "cb1", "timestamp": _iso_utc(t1 + 20), "message": {"role": "user", "content": "b"}},
            ],
        )
        _add_pi_thread(db, tid="t-pa", title="PA", jsonl_path=p_pa, head_id="pa1", deleted_at=old_iso, turns=[("tpa", "completed", _iso_utc(t1), _iso_utc(t1), "pa1")])
        _add_pi_thread(db, tid="t-cb", title="CB", jsonl_path=p_cb, head_id="cb1", deleted_at=_iso_utc(shifted_now - 3600), turns=[("tcb", "completed", _iso_utc(t1 + 20), _iso_utc(t1 + 20), "cb1")])

        # (6) Clean candidate for Step 4/5 retained-file drift tests!
        u_drift = "88888888-1111-4111-8111-000000000009"
        p_drift = _write_pi_session(
            self.pi_home, slug, u_drift, header_ts=_iso_utc(t0), mtime=old,
            entries=[{"type": "message", "id": "dr1", "timestamp": _iso_utc(t1), "message": {"role": "user", "content": "d"}}],
        )
        drift_blobs = p_drift.parent / f"{u_drift}-blobs"
        drift_blobs.mkdir()
        (drift_blobs / "b.txt").write_text("data", encoding="utf-8")
        os.utime(drift_blobs / "b.txt", (old, old))
        os.utime(drift_blobs, (old, old))
        _add_pi_thread(db, tid="t-dr", title="DR", jsonl_path=p_drift, head_id="dr1", deleted_at=old_iso, turns=[("tdr", "completed", _iso_utc(t1), _iso_utc(t1), "dr1")])

        with mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)), \
                mock.patch.object(mod.time, "time", return_value=shifted_now):
            rep, _ = mod.build_pi_plan(
                self.t3_home, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=24.0,
                skip_lsof=True, strict_circuit_breaker=True, tr=mod.Translator("en"),
            )
            assert rep is not None
            by_u = {s.uuid: s for s in rep.sessions}
            for prot_u in (u_bad_ts, u_no_id, u_self_p, u_sub_stem, u_esc, u_pa):
                self.assertEqual(by_u[prot_u].category, "ACTIVE", f"expected {prot_u} protected in preview")
            self.assertEqual(by_u[u_bdir_rec].hard_block_reason, "pi_cooldown_floor")
            self.assertFalse(by_u[u_bdir_rec].selected)
            self.assertTrue(by_u[u_drift].selected)

            # Inject Step 4 retained-file append of spillPath pointing to drift_blobs -> Step 5 delta check rescues u_drift!
            p_ret_orig = p_ret.read_text(encoding="utf-8")
            injected = [False]
            def _inject_spill_in_step4():
                if not injected[0]:
                    injected[0] = True
                    with p_ret.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"type": "toolResult", "id": "tr-late", "details": {"spillPath": str(drift_blobs / "b.txt")}}) + "\n")
                return (set(), set(), None)
            with mock.patch.object(mod, "_detect_active_pi_cwds", side_effect=_inject_spill_in_step4):
                rev_sp = mod.reverify_pi_before_execute(
                    self.t3_home, mod.Translator("en"), [by_u[u_drift]], pi_home=self.pi_home, min_age_hours=24.0, skip_lsof=True,
                )
            self.assertEqual(rev_sp.approved, [])
            self.assertEqual(len(rev_sp.blocked), 1)
            self.assertIn("spillPath", rev_sp.blocked[0][1])

            # Restore p_ret: an unrelated corrupt trailing line must NOT brick Pi cleanup (C1),
            # while a corrupt line mentioning spillPath/blobs MUST conservatively rescue u_drift!
            p_ret.write_text(p_ret_orig, encoding="utf-8")
            with p_ret.open("a", encoding="utf-8") as fh:
                fh.write("{corrupt-json\n")
            rev_unrel_corrupt = mod.reverify_pi_before_execute(
                self.t3_home, mod.Translator("en"), [by_u[u_drift]], pi_home=self.pi_home, min_age_hours=24.0, skip_lsof=True,
            )
            self.assertEqual([s.uuid for s in rev_unrel_corrupt.approved], [u_drift])
            self.assertEqual(rev_unrel_corrupt.blocked, [])

            # Corrupt line mentioning spillPath rescues blob-bearing candidate without raising ContractError!
            p_ret.write_text(p_ret_orig, encoding="utf-8")
            with p_ret.open("a", encoding="utf-8") as fh:
                fh.write('{"type":"toolResult","details":{"spillPath":"' + str(drift_blobs / "b.txt") + '"\n')
            rev_sp_corrupt = mod.reverify_pi_before_execute(
                self.t3_home, mod.Translator("en"), [by_u[u_drift]], pi_home=self.pi_home, min_age_hours=24.0, skip_lsof=True,
            )
            self.assertEqual(rev_sp_corrupt.approved, [])
            self.assertEqual(len(rev_sp_corrupt.blocked), 1)
            p_ret.write_text(p_ret_orig, encoding="utf-8")

            # Unrelated active retained session appending normal lines between disk scan 1 and delta scan 2
            # must NOT cause false rejection (C2 incremental delta check)!
            orig_scan_pi = mod._scan_pi_disk
            scan_cnt = [0]
            def _append_unrelated_on_delta(*a, **kw):
                scan_cnt[0] += 1
                if scan_cnt[0] == 2:
                    with p_ret.open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({"type": "message", "id": "live-chat", "message": {"role": "assistant", "content": "ok"}}) + "\n")
                return orig_scan_pi(*a, **kw)
            with mock.patch.object(mod, "_scan_pi_disk", side_effect=_append_unrelated_on_delta):
                rev_live_chat = mod.reverify_pi_before_execute(
                    self.t3_home, mod.Translator("en"), [by_u[u_drift]], pi_home=self.pi_home, min_age_hours=24.0, skip_lsof=True,
                )
            self.assertEqual([s.uuid for s in rev_live_chat.approved], [u_drift])
            self.assertEqual(rev_live_chat.blocked, [])
            p_ret.write_text(p_ret_orig, encoding="utf-8")

            # Inject late orphan_live_turn_ids matching candidate message id 'dr1' AFTER Step 2 purity check -> Step 5 catches it!
            orig_verify_full = mod._verify_pi_candidate_full
            verify_calls = [0]
            def _inject_orphan_after_step2(*a, **kw):
                res = orig_verify_full(*a, **kw)
                verify_calls[0] += 1
                if verify_calls[0] == 1:
                    c = sqlite3.connect(db)
                    c.execute(
                        "INSERT INTO orchestration_v2_projection_threads (thread_id, title, archived_at, deleted_at, payload_json) VALUES (?, ?, ?, ?, ?)",
                        ("t-live-orp", "LiveOrp", None, None, json.dumps({"driver": "pi"})),
                    )
                    c.execute(
                        "INSERT INTO orchestration_v2_projection_provider_turns (provider_turn_id, thread_id, provider_thread_id, status, started_at, completed_at, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        ("turn-orp", "t-live-orp", "pt-orp", "running", _iso_utc(t1), None, json.dumps({"driver": "pi", "nativeTurnRef": {"driver": "pi", "nativeId": "dr1"}})),
                    )
                    c.commit()
                    c.close()
                return res
            with mock.patch.object(mod, "_verify_pi_candidate_full", side_effect=_inject_orphan_after_step2), \
                    mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)):
                rev_orp = mod.reverify_pi_before_execute(
                    self.t3_home, mod.Translator("en"), [by_u[u_drift]], pi_home=self.pi_home, min_age_hours=24.0, skip_lsof=True,
                )
            self.assertEqual(rev_orp.approved, [])
            self.assertEqual(len(rev_orp.blocked), 1)
            self.assertGreaterEqual(verify_calls[0], 2)
            c = sqlite3.connect(db)
            c.execute("DELETE FROM orchestration_v2_projection_provider_turns WHERE provider_turn_id='turn-orp'")
            c.execute("DELETE FROM orchestration_v2_projection_threads WHERE thread_id='t-live-orp'")
            c.commit()
            c.close()

            # Inject turns_by_path mutation (delete completed turn + insert NULL started_at turn) in Step 4 -> Step 5 blocks without TypeError!
            c = sqlite3.connect(db)
            orig_turn_rows = c.execute(
                "SELECT provider_turn_id, thread_id, provider_thread_id, status, started_at, completed_at, payload_json "
                "FROM orchestration_v2_projection_provider_turns WHERE thread_id='t-dr'"
            ).fetchall()
            c.close()
            injected_turn = [False]
            def _mutate_turn_in_step4():
                if not injected_turn[0]:
                    injected_turn[0] = True
                    c = sqlite3.connect(db)
                    c.execute("DELETE FROM orchestration_v2_projection_provider_turns WHERE thread_id='t-dr'")
                    c.execute(
                        "INSERT INTO orchestration_v2_projection_provider_turns (provider_turn_id, thread_id, provider_thread_id, status, started_at, completed_at, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        ("turn-dr-null", "t-dr", "pt:t-dr", "failed", None, None, json.dumps({"driver": "pi", "nativeTurnRef": {"driver": "pi", "nativeId": "x"}})),
                    )
                    c.commit()
                    c.close()
                return (set(), set(), None)
            with mock.patch.object(mod, "_detect_active_pi_cwds", side_effect=_mutate_turn_in_step4):
                rev_turn_drift = mod.reverify_pi_before_execute(
                    self.t3_home, mod.Translator("en"), [by_u[u_drift]], pi_home=self.pi_home, min_age_hours=24.0, skip_lsof=True,
                )
            self.assertEqual(rev_turn_drift.approved, [])
            self.assertEqual(len(rev_turn_drift.blocked), 1)
            c = sqlite3.connect(db)
            c.execute("DELETE FROM orchestration_v2_projection_provider_turns WHERE thread_id='t-dr'")
            for row in orig_turn_rows:
                c.execute(
                    "INSERT INTO orchestration_v2_projection_provider_turns (provider_turn_id, thread_id, provider_thread_id, status, started_at, completed_at, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    row,
                )
            c.commit()
            c.close()

            # Inject DB head mutation in Step 4 -> Step 5 PRAGMA data_version catches head mismatch and blocks u_drift!
            injected3 = [False]
            def _inject_head_change_in_step4():
                if not injected3[0]:
                    injected3[0] = True
                    c = sqlite3.connect(db)
                    c.execute(
                        "UPDATE orchestration_v2_projection_provider_threads SET payload_json=? WHERE thread_id='t-dr'",
                        (json.dumps({"driver": "pi", "providerSessionId": "ps:t-dr", "nativeThreadRef": {"driver": "pi", "nativeId": str(p_drift)}, "nativeConversationHeadRef": {"driver": "pi", "nativeId": "other-head"}}),),
                    )
                    c.commit()
                    c.close()
                return (set(), set(), None)
            with mock.patch.object(mod, "_detect_active_pi_cwds", side_effect=_inject_head_change_in_step4):
                rev_hd = mod.reverify_pi_before_execute(
                    self.t3_home, mod.Translator("en"), [by_u[u_drift]], pi_home=self.pi_home, min_age_hours=24.0, skip_lsof=True,
                )
            self.assertEqual(rev_hd.approved, [])
            self.assertEqual(len(rev_hd.blocked), 1)

    def test_pi_env_redacted_restore_failures_probes_and_cli_isolation(self) -> None:
        db = _make_pi_t3_db(self.t3_home)
        ud = self.t3_home / "userdata"

        # (1) Instance-level PI_CODING_AGENT_SESSION_DIR & redacted/sensitive env vars fail closed even with --pi-home!
        for env_cfg in (
            [{"name": "PI_CODING_AGENT_SESSION_DIR", "value": "/tmp/custom-s"}],
            [{"name": "PI_CODING_AGENT_DIR", "value": "", "valueRedacted": True}],
            [{"name": "HOME", "value": "", "sensitive": True}],
        ):
            (ud / "settings.json").write_text(
                json.dumps({"providerInstances": {"pi": {"driver": "pi", "enabled": True, "environment": env_cfg}}}),
                encoding="utf-8",
            )
            _, err_env, _ = mod.resolve_pi_home(self.t3_home, self.pi_home)
            self.assertIsNotNone(err_env, f"expected fail-closed for env={env_cfg!r}")
        (ud / "settings.json").unlink()

        # (2) Linux _detect_active_pi_cwds on empty/unreadable /proc fails closed!
        empty_proc = self.tmp / "empty_proc"
        empty_proc.mkdir()
        with mock.patch.object(mod, "platform_family", return_value="linux"), \
                mock.patch.dict(os.environ, {"T3_CLEAN_PROC_ROOT": str(empty_proc)}):
            _, _, err_proc = mod._detect_active_pi_cwds()
        self.assertIsNotNone(err_proc)

        # (3) Suffix-anchored _pi_extract_all_uuids matches explicit expected set across edge cases,
        #     and header-only closure skips body I/O completely when no surviving candidate owns -blobs/!
        u_lo = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        u_hi = "11111111-2222-4333-8444-555555555555"
        u_end = "22222222-3333-4444-8555-666666666666"
        sample_txt = (
            f"/sessions/2026-12-20T00-00-00Z_{u_lo.upper()}.jsonl "
            f"\"{u_hi}-blobs/part.txt\" "
            f"f{u_lo}.jsonl {u_lo}.jsonl2 {u_hi}-blobsX plain-{u_lo}-text "
            f"prefix/{u_end}-blobs"
        )
        self.assertEqual(mod._pi_extract_all_uuids(sample_txt), {u_lo, u_hi, u_end})
        self.assertEqual(mod._pi_extract_all_uuids(f"/tmp/{u_end.upper()}.jsonl"), {u_end})
        self.assertEqual(mod._pi_extract_all_uuids("no matching suffixes here"), set())

        # Header-only closure (with_blobs=0) must NOT invoke _scan_pi_jsonl_spill_refs at all!
        p_nob = self.tmp / "nob.jsonl"
        p_nob.write_text('{"type":"session","version":3}\n', encoding="utf-8")
        st_nob = p_nob.lstat()
        c_nob = (p_nob.parent.resolve(), p_nob.name)
        fake_entries = {
            c_nob: {
                "path": p_nob, "canon": c_nob, "filename_uuid": u_lo, "is_fragment": False,
                "parent_session": "", "dev": st_nob.st_dev, "ino": st_nob.st_ino,
                "size": st_nob.st_size, "mtime_ns": st_nob.st_mtime_ns, "ctime_ns": st_nob.st_ctime_ns,
            }
        }
        with mock.patch.object(mod, "_scan_pi_jsonl_spill_refs", side_effect=AssertionError("must not read body when with_blobs=0")):
            surv_nob, err_nob = mod._compute_pi_retained_closure(fake_entries, {c_nob}, {}, {})
        self.assertIsNone(err_nob)
        self.assertEqual(surv_nob, {c_nob})

        # (4) restore.sh: blobs mv+cp failure does NOT report success or restore jsonl!
        u1 = "99999999-1111-4111-8111-000000000001"
        p_orig = self.pi_home / "sessions" / "--s--" / f"2026-12-20T00-00-00-000Z_{u1}.jsonl"
        b_orig = self.pi_home / "sessions" / "--s--" / f"{u1}-blobs"
        bdir = self.tmp / "bundle_fail"
        (bdir / "sessions" / "--s--" / f"{u1}-blobs").mkdir(parents=True)
        (bdir / "sessions" / "--s--" / f"{u1}-blobs" / "a.txt").write_text("blob", encoding="utf-8")
        (bdir / "sessions" / "--s--" / p_orig.name).write_text("{}\n", encoding="utf-8")
        manifest = {
            "files": [
                {"uuid": u1, "bundle_relpath": f"sessions/--s--/{p_orig.name}", "original_path": str(p_orig)},
                {"uuid": u1, "bundle_relpath": f"sessions/--s--/{u1}-blobs", "original_path": str(b_orig)},
            ]
        }
        rsh = bdir / "restore.sh"
        rsh.write_text(mod.build_restore_script(manifest["files"], self.pi_home, provider="pi"), encoding="utf-8")
        os.chmod(rsh, 0o755)
        # Stub mv & cp in PATH to fail -> blobs restore MUST fail, skip group, and leave jsonl un-restored!
        fail_bin = self.tmp / "fail_bin"
        fail_bin.mkdir()
        for cmd_name in ("mv", "cp"):
            s = fail_bin / cmd_name
            s.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            os.chmod(s, 0o755)
        r_fail = subprocess.run(
            ["/bin/sh", str(rsh)],
            env={**self.env, "PATH": f"{fail_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}"},
            capture_output=True, text=True,
        )
        self.assertIn("Restored 0 item(s), skipped 1 session group(s)", r_fail.stdout)
        self.assertFalse(p_orig.exists())
        self.assertTrue((bdir / "sessions" / "--s--" / p_orig.name).exists())

        # (5) CLI: --schedule accepts --pi-home (refuses only git checkout with rc=1, not arg error rc=2);
        #     mixed Pi schema refusal preserves Antigravity report & exits 1;
        #     Pi-only refusal exits 2; Pi-only --apply with probe failure exits 2 (not 0 "Nothing to clean")!
        r_sched = subprocess.run(
            [sys.executable, str(SCRIPT), "--schedule", "on", "--t3-home", str(self.t3_home), "--pi-home", str(self.pi_home)],
            env=self.env, capture_output=True, text=True,
        )
        self.assertNotEqual(r_sched.returncode, 2, r_sched.stderr)
        self.assertIn("Git", r_sched.stdout + r_sched.stderr)

        t_mix = self.tmp / "t_mix"
        base.make_fixture(t_mix, del_sizes=(512,))
        old = time.time() - 72 * 3600
        _write_pi_session(self.pi_home, "--mix--", "99999999-1111-4111-8111-000000000002", mtime=old)
        buf_mix = io.StringIO()
        with redirect_stdout(buf_mix):
            rc_mix = mod.main([
                "--t3-home", str(t_mix), "--pi-home", str(self.pi_home),
                "-n", "--no-color", "--lang", "en", "--pi", "deleted", "--skip-lsof",
            ])
        self.assertEqual(rc_mix, 1, buf_mix.getvalue())
        self.assertIn("Antigravity · ", buf_mix.getvalue())  # Antigravity report still rendered!
        self.assertIn("Pi", buf_mix.getvalue())

        buf_pi_only = io.StringIO()
        with redirect_stdout(buf_pi_only):
            rc_pi_only = mod.main([
                "--t3-home", str(t_mix), "--pi-home", str(self.pi_home),
                "-n", "--no-color", "--lang", "en", "--disable", "antigravity", "--pi", "deleted", "--skip-lsof",
            ])
        self.assertEqual(rc_pi_only, 2, buf_pi_only.getvalue())

        # Pi-only --apply with process probe failure MUST exit 2 (not 0 "Nothing to clean")!
        now = time.time()
        p_pf = _write_pi_session(
            self.pi_home, "--pf--", "99999999-1111-4111-8111-000000000003",
            header_ts=_iso_utc(old - 600), mtime=old,
            entries=[{"type": "message", "id": "pf1", "timestamp": _iso_utc(old - 500), "message": {"role": "user", "content": "x"}}],
        )
        _add_pi_thread(db, tid="t-pf", title="PF", jsonl_path=p_pf, head_id="pf1", deleted_at=_iso_utc(old), turns=[("tpf", "completed", _iso_utc(old - 500), _iso_utc(old - 500), "pf1")])
        buf_pf_out, buf_pf_err = io.StringIO(), io.StringIO()
        with mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), "ps failed")), \
                mock.patch.object(mod.time, "time", return_value=now + 48 * 3600), \
                redirect_stdout(buf_pf_out), mock.patch.object(sys, "stderr", buf_pf_err):
            rc_pf = mod.main([
                "--t3-home", str(self.t3_home), "--pi-home", str(self.pi_home),
                "--apply", "-y", "--no-color", "--lang", "en", "--disable", "antigravity", "--pi", "deleted", "--skip-lsof",
            ])
        self.assertEqual(rc_pf, 2, buf_pf_out.getvalue() + buf_pf_err.getvalue())

        # Pi preview hint syncs --min-age when non-default!
        buf_hint = io.StringIO()
        with mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)), \
                mock.patch.object(mod.time, "time", return_value=now + 72 * 3600), \
                redirect_stdout(buf_hint):
            rc_hint = mod.main([
                "--t3-home", str(self.t3_home), "--pi-home", str(self.pi_home),
                "-n", "--no-color", "--lang", "en", "--disable", "antigravity", "--min-age", "48", "--skip-lsof",
            ])
        self.assertEqual(rc_hint, 0, buf_hint.getvalue())
        self.assertIn("--pi deleted --min-age 48", buf_hint.getvalue())

    def test_phase3_parallel_tui_providers_drawer_persistence_ssh_and_pi_clean(self):
        """Verify parallel 3-provider Home card at 74x20/80x24/100x36, Scope Drawer, lazy scan, persistence, SSH top bar, and Pi cleanup."""
        t3 = self.tmp / "t3_p3"
        pi_h = self.tmp / "pi_p3"
        cl_h = self.tmp / "cl_p3"
        pi_h.mkdir()
        cl_h.mkdir()
        db = _make_pi_t3_db(t3)

        # Antigravity profile with 1 active + 1 old deleted session
        prof = "aaaa1111bbbb2222"
        acp = t3 / "userdata" / "providers" / "antigravity" / prof / "antigravity-acp"
        (acp / "conversations").mkdir(parents=True)
        u_ag_act = "11111111-1111-4111-8111-000000000001"
        u_ag_del = "22222222-2222-4222-8222-000000000001"
        old_ts = time.time() - 72 * 3600
        for uid, sz in ((u_ag_act, 1024), (u_ag_del, 2048)):
            p = acp / "conversations" / f"{uid}.db"
            p.write_bytes(b"a" * sz)
            os.utime(p, (old_ts, old_ts))
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)",
            ("t-ag-act", "AG Active", "antigravity", "antigravity", None, None, json.dumps({})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?,?)",
            ("t-ag-act", "antigravity", "pt:ag-act", None, json.dumps({"driver": "antigravity", "nativeThreadRef": {"driver": "antigravity", "nativeId": u_ag_act}})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)",
            ("t-ag-del", "AG Deleted", "antigravity", "antigravity", None, _iso_utc(old_ts), json.dumps({})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?,?)",
            ("t-ag-del", "antigravity", "pt:ag-del", None, json.dumps({"driver": "antigravity", "nativeThreadRef": {"driver": "antigravity", "nativeId": u_ag_del}})),
        )

        # Claude sessions: 1 active + 1 old deleted (pure t3-code entrypoint)
        u_cl_act = "33333333-3333-4333-8333-000000000001"
        u_cl_del = "44444444-4444-4444-8444-000000000001"
        cl_proj = cl_h / "projects" / "-tmp-demo"
        cl_proj.mkdir(parents=True)
        for uid in (u_cl_act, u_cl_del):
            fp = cl_proj / f"{uid}.jsonl"
            fp.write_text(json.dumps({"entrypoint": "t3-code", "sessionId": uid, "type": "user", "message": {"role": "user", "content": "hi"}}) + "\n", encoding="utf-8")
            os.utime(fp, (old_ts, old_ts))
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)",
            ("t-cl-act", "CL Active", "claudeAgent", "claudeAgent", None, None, json.dumps({})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?,?)",
            ("t-cl-act", "claudeAgent", "pt:cl-act", None, json.dumps({"driver": "claudeAgent", "nativeThreadRef": {"driver": "claudeAgent", "nativeId": u_cl_act}})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)",
            ("t-cl-del", "CL Deleted", "claudeAgent", "claudeAgent", None, _iso_utc(old_ts), json.dumps({})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?,?)",
            ("t-cl-del", "claudeAgent", "pt:cl-del", None, json.dumps({"driver": "claudeAgent", "nativeThreadRef": {"driver": "claudeAgent", "nativeId": u_cl_del}})),
        )
        conn.commit()
        conn.close()

        # Pi sessions: 1 active + 1 old deleted + 1 superseded rollback target
        u_pi_act = "55555555-5555-4555-8555-000000000001"
        u_pi_del = "66666666-6666-4666-8666-000000000001"
        u_pi_sup = "77777777-7777-4777-8777-000000000001"
        p_act = _write_pi_session(pi_h, "--p3--", u_pi_act, header_ts=_iso_utc(old_ts - 600), mtime=old_ts, entries=[{"type": "message", "id": "a1", "timestamp": _iso_utc(old_ts - 500), "message": {"role": "user", "content": "act"}}])
        p_del = _write_pi_session(pi_h, "--p3--", u_pi_del, header_ts=_iso_utc(old_ts - 600), mtime=old_ts, entries=[{"type": "message", "id": "d1", "timestamp": _iso_utc(old_ts - 500), "message": {"role": "user", "content": "del" * 200}}])
        p_sup = _write_pi_session(pi_h, "--p3--", u_pi_sup, header_ts=_iso_utc(old_ts - 600), mtime=old_ts, entries=[{"type": "message", "id": "s1", "timestamp": _iso_utc(old_ts - 500), "message": {"role": "user", "content": "sup"}}])
        _add_pi_thread(db, tid="t-pi-act", title="Pi Active", jsonl_path=p_act, head_id="a1", turns=[("ta", "completed", _iso_utc(old_ts - 500), _iso_utc(old_ts - 500), "a1")])
        _add_pi_thread(db, tid="t-pi-del", title="Pi Deleted", jsonl_path=p_del, head_id="d1", deleted_at=_iso_utc(old_ts), turns=[("td", "completed", _iso_utc(old_ts - 500), _iso_utc(old_ts - 500), "d1")])
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?,?,?)",
            ("t-pi-act", "pi", "pt:t-pi-act", "completed", json.dumps({"driver": "pi", "nativeThreadRef": {"driver": "pi", "nativeId": str(p_sup)}})),
        )
        conn.commit()
        conn.close()

        def assert_aligned(cap: str, max_cols: int, max_rows: int, label: str) -> List[str]:
            frame = cap.split("\x1b[H")[-1]
            lines = [base.strip_ansi(ln.replace("\r", "")) for ln in frame.split("\n")]
            while lines and not lines[-1].strip():
                lines.pop()
            box_lines = [ln for ln in lines if ln.strip().startswith(("╭", "│", "╰"))]
            self.assertTrue(box_lines, f"[{label}] No box lines")
            widths = {base.disp_w(ln) for ln in box_lines}
            self.assertEqual(len(widths), 1, f"[{label}] Misaligned widths {widths}:\n" + "\n".join(box_lines))
            self.assertLessEqual(next(iter(widths)), max_cols, f"[{label}] Exceeds {max_cols}")
            self.assertLessEqual(len(lines), max_rows, f"[{label}] Exceeds {max_rows} rows ({len(lines)})")
            for ln in lines:
                if ln.strip():
                    self.assertLessEqual(base.disp_w(ln), max_cols, f"[{label}] Overflow: {ln!r}")
            return lines

        # (1) Bilingual 74x20, 80x24, 100x36: parallel Provider rows, divider preservation, Space lazy-scan, Scope Drawer
        for lang, clean_lbl, pi_note, off_lbl, pi_total_hint, cl_total_hint in (
            ("zh", "立即清理", "旧版为 T3 回滚目标永久受保护", "未启用 · Space 启用", "5 个会话", "7 个会话"),
            ("en", "Clean now", "rollback targets", "Off · Space to enable", "5 sessions", "7 sessions"),
        ):
            for cols, rows in ((74, 20), (80, 24), (100, 36)):
                cfg_file = self.cfg_home / "t3-session-cleaner" / "config.json"
                if cfg_file.exists():
                    cfg_file.unlink()
                rc, caps = base.run_pty(
                    [
                        str(SCRIPT), "--t3-home", str(t3), "--claude-home", str(cl_h),
                        "--pi-home", str(pi_h), "--skip-lsof", "--lang", lang,
                    ],
                    self.env,
                    cols=cols,
                    rows=rows,
                    steps=[
                        # Default cursor is Clean now (slot 3); move up 1 to Pi (slot 2) and Space to lazy-scan Pi (total 2 -> 5)!
                        (b"k ", pi_total_hint),
                        # Enter on Pi -> Scope Drawer shows rollback note; unchecking Deleted + Enter disables Pi (grey Off, total 5 -> 2)
                        (b"\r", pi_note),
                        (b" \r", off_lbl),
                        # Re-open disabled Pi drawer (starts 0/1 unchecked), check Deleted + Enter re-enables Pi (total 2 -> 5)!
                        (b"\r", pi_note),
                        (b" \r", pi_total_hint),
                        # Move up to Claude (slot 1), Space to enable (total 5 -> 7), Enter -> Scope Drawer, Esc cancels cleanly
                        (b"k ", cl_total_hint),
                        (b"\r", "Claude Code"),
                        (b"\x1b", clean_lbl),
                        # Move up to Antigravity (slot 0), Enter -> Scope Drawer with 4 scopes, Esc returns
                        (b"k\r", "Antigravity"),
                        (b"\x1b", clean_lbl),
                        b"q",
                    ],
                )
                self.assertEqual(rc, 0, f"[{lang}-{cols}x{rows}]")
                home_lines = assert_aligned(caps[0], cols, rows, f"home-{lang}-{cols}x{rows}")
                self.assertTrue(any(("─" in ln and "━" in ln) or "  ───" in ln for ln in home_lines), f"[{lang}-{cols}x{rows}] missing two-segment bar")
                self.assertIn("Antigravity", "\n".join(home_lines))
                self.assertIn("Claude Code", "\n".join(home_lines))
                self.assertIn("Pi", "\n".join(home_lines))
                # Verify Pi & Claude Scope Drawers also fit cleanly
                assert_aligned(caps[2], cols, rows, f"pi-drawer-{lang}-{cols}x{rows}")
                assert_aligned(caps[3], cols, rows, f"pi-disabled-home-{lang}-{cols}x{rows}")
                assert_aligned(caps[4], cols, rows, f"pi-off-drawer-{lang}-{cols}x{rows}")
                assert_aligned(caps[7], cols, rows, f"cl-drawer-{lang}-{cols}x{rows}")
                assert_aligned(caps[9], cols, rows, f"ag-drawer-{lang}-{cols}x{rows}")
                saved = json.loads(cfg_file.read_text(encoding="utf-8"))
                self.assertEqual(saved["tui_providers"]["pi"], {"enabled": True, "deleted": True})
                self.assertTrue(saved["tui_providers"]["claude"]["enabled"])

        # (2) Per-provider corrupt fallback in config.json (valid sibling preserved, corrupt/extra-key sibling dropped)
        cfg_file = self.cfg_home / "t3-session-cleaner" / "config.json"
        cfg_file.write_text(json.dumps({
            "lang": "en",
            "tui_providers": {
                "antigravity": "corrupted-value",
                "claude": {"enabled": True, "deleted": True, "superseded": False},
                "pi": {"enabled": True, "deleted": True, "superseded": True},
            },
        }), encoding="utf-8")
        loaded = mod.load_saved_tui_providers()
        self.assertNotIn("antigravity", loaded)
        self.assertNotIn("pi", loaded)
        self.assertTrue(loaded["claude"].enabled)
        self.assertEqual(loaded["claude"].scopes, {"deleted"})

        # (3) SSH mode at 74x20: [SSH: user@box · ...] merged into box_top (zero extra rows) & Space does NOT persist config.json
        cfg_file.unlink()
        ssh_painted: List[str] = []
        ssh_keys = iter(["up", "space", "q"])
        args_ssh = mod.build_arg_parser().parse_args(["--t3-home", str(t3), "--pi-home", str(pi_h), "--skip-lsof", "--lang", "en"])
        with mock.patch.object(mod, "_REMOTE_SSH_ACTIVE", True), \
                mock.patch.object(mod, "_REMOTE_SSH_TARGET", "user@gpu-box"), \
                mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)), \
                mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda buf, *_a, **_kw: ssh_painted.append("\n".join(buf))), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(ssh_keys)):
            _, ag_reps_ssh = mod.build_plan(t3, include_superseded=False, include_unknown=False, min_age_hours=24.0, skip_lsof=True)
            rc_ssh = mod.run_interactive_menu(
                t3, ag_reps_ssh, args_ssh, mod.Style(False), mod.Translator("en"),
            )
        self.assertEqual(rc_ssh, 0)
        ssh_lines = assert_aligned(ssh_painted[0], 74, 20, "ssh-74x20")
        top_line = next(ln for ln in ssh_lines if ln.strip().startswith("╭"))
        self.assertIn("SSH: user@gpu-box", top_line)
        self.assertNotIn("Auto clean", "\n".join(ssh_lines))
        self.assertIn("Remote session: provider changes apply to this run only.", ssh_painted[-1])
        self.assertFalse(cfg_file.exists(), "SSH session must not persist local config.json")

        # (4) TUI Clean eligible executes Pi cleanup end-to-end (leaving Antigravity & Pi active/superseded untouched)
        cfg_file.unlink(missing_ok=True)
        future_now = time.time() + 72 * 3600
        # Keys: cursor starts on Clean eligible (slot 3) -> up*3 to Antigravity (0), Space off -> down*2 to Pi (2), Space on
        # -> down to Clean eligible (3), Enter -> Confirm -> y -> Clean -> q
        keys = iter(["up", "up", "up", "space", "down", "down", "space", "down", "enter", "y", "q"])
        painted: List[str] = []
        args_clean = mod.build_arg_parser().parse_args(["--t3-home", str(t3), "--pi-home", str(pi_h), "--skip-lsof", "--lang", "en"])
        with mock.patch.object(mod.time, "time", return_value=future_now), \
                mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)), \
                mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda buf, *_a, **_kw: painted.append("\n".join(buf))), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(keys)):
            _, ag_reps = mod.build_plan(t3, include_superseded=False, include_unknown=False, min_age_hours=24.0, skip_lsof=True)
            rc_clean = mod.run_interactive_menu(
                t3, ag_reps, args_clean, mod.Style(False), mod.Translator("en"),
            )
        self.assertEqual(rc_clean, 0)
        self.assertFalse(p_del.exists(), "Deleted Pi session must be moved to Trash")
        self.assertTrue(p_act.exists(), "Active Pi session must remain untouched")
        self.assertTrue(p_sup.exists(), "Superseded Pi rollback target must remain untouched")
        self.assertTrue((acp / "conversations" / f"{u_ag_del}.db").exists(), "Disabled Antigravity session must remain untouched")

        # (5) Review #3 regressions:
        #     (a) Mixed 3-provider env with --disable antigravity --pi deleted MUST NOT auto-enable or scan Claude!
        cfg_file.unlink(missing_ok=True)
        q_keys = iter(["q"])
        with mock.patch.object(mod, "build_claude_plan", side_effect=AssertionError("Claude must not be scanned")), \
                mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)), \
                mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda *_a, **_kw: None), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(q_keys)):
            rc_no_cl = mod.main([
                "-i", "--t3-home", str(t3), "--claude-home", str(cl_h), "--pi-home", str(pi_h),
                "--disable", "antigravity", "--pi", "deleted", "--skip-lsof", "--lang", "en",
            ])
        self.assertEqual(rc_no_cl, 0)

        #     (b) Scope Drawer Esc discards edits without mutating pref.scopes!
        pref_esc = mod.TuiProviderPref(True, {"deleted", "index"})
        esc_keys = iter(["down", "space", "esc"])
        with mock.patch.object(mod, "paint_screen", side_effect=lambda *_a, **_kw: None), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(esc_keys)):
            changed_esc = mod.tui_provider_scope_drawer(
                mod.ANTIGRAVITY_SPEC, pref_esc, auto_mode=False, st=mod.Style(False), tr=mod.Translator("en"),
            )
        self.assertFalse(changed_esc)
        self.assertEqual(pref_esc.scopes, {"deleted", "index"})

        #     (c) Corrupt tui_providers["claude"] MUST NOT reactivate legacy tui_claude="all"!
        cfg_file.write_text(json.dumps({
            "lang": "en",
            "tui_claude": "all",
            "tui_providers": {
                "antigravity": {"enabled": True, "deleted": True, "superseded": False, "unknown": False, "index": True},
                "claude": {"enabled": False, "deleted": 0, "superseded": True},
                "pi": {"enabled": False, "deleted": True},
            },
        }), encoding="utf-8")
        loaded_corrupt_cl = mod.load_saved_tui_providers(allow_legacy_claude=True)
        self.assertNotIn("claude", loaded_corrupt_cl)

        #     (d) 74x20 worst-case 3-provider + SSH confirm page MUST fit <= 20 rows without scrolling!
        worst_sessions = [
            mod.SessionRecord("antigravity", prof, acp, u_ag_del, u_ag_del, "DELETED", "@note_deleted_on:12-20", "AG 1", [acp / "conversations" / f"{u_ag_del}.db"], 2048, old_ts, too_recent=True, selected=True),
            mod.SessionRecord("antigravity", prof, acp, u_ag_act, u_ag_act, "DELETED", "@note_deleted_on:12-20", "AG 2", [acp / "conversations" / f"{u_ag_act}.db"], 2048, old_ts, selected=True),
            mod.SessionRecord("claude", "Claude Code", cl_h, u_cl_del, u_cl_del, "DELETED", "@note_deleted_on:12-20", "CL Del", [cl_proj / f"{u_cl_del}.jsonl"], 1024, old_ts, selected=True),
            mod.SessionRecord("claude", "Claude Code", cl_h, u_cl_act, u_cl_act, "SUPERSEDED", "@note_claude_fork", "CL Fork", [cl_proj / f"{u_cl_act}.jsonl"], 1024, old_ts, selected=True),
            mod.SessionRecord("pi", "Pi", pi_h, str(p_del), u_pi_del, "DELETED", "@note_deleted_on:12-20", "Pi Del", [p_del], 1024, old_ts, selected=True),
        ]
        for lang_w in ("zh", "en"):
            worst_painted: List[List[str]] = []
            with mock.patch.object(mod, "_REMOTE_SSH_ACTIVE", True), \
                    mock.patch.object(mod, "_REMOTE_SSH_TARGET", "very-long-user@very-long-remote-gpu-server.example.internal"), \
                    mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                    mock.patch.object(mod, "paint_screen", side_effect=lambda buf, *_a, **_kw: worst_painted.append(list(buf))), \
                    mock.patch.object(mod, "read_key", return_value="esc"):
                mod.tui_confirm_cleanup(
                    worst_sessions, prune_summaries=True, orphan_summary_count=3, extra_orphan_count=2,
                    can_toggle_prune=True, skipped_busy_summaries=4,
                    t3_home=Path("/very/long/nested/remote/workspace/path/t3-code-home-dir"),
                    min_age_hours=24.0, show_profile=True, st=mod.Style(False), tr=mod.Translator(lang_w),
                )
            self.assertLessEqual(len(worst_painted[-1]), 20, f"[{lang_w}] confirm overflowed 20 rows: {len(worst_painted[-1])}")
            assert_aligned("\n".join(worst_painted[-1]), 74, 20, f"worst-confirm-{lang_w}-74x20")

        # (6) Unified Provider drawer <-> enable state contract (ZH & EN, zero vertical jitter, rollback, persistence, legacy CLI):
        #     (a) Unchecking all scopes in drawer + Enter disables provider, preserves remembered scopes, keeps zero vertical jitter
        for lang_d, dis_warn, dis_key, off_hint, en_hint, en_key in (
            ("zh", "按 Enter 将停用此 Provider", "停用", "当前未启用；勾选后按 Enter 启用", "按 Enter 启用此 Provider", "启用"),
            ("en", "press Enter to disable this provider", "Disable", "Off: pick scopes + Enter", "Press Enter to enable this provider", "Enable"),
        ):
            pref_dis = mod.TuiProviderPref(True, {"deleted", "superseded"})
            dis_frames: List[str] = []
            dis_keys = iter(["space", "down", "space", "enter"])
            with mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                    mock.patch.object(mod, "paint_screen", side_effect=lambda buf, *_a, **_kw: dis_frames.append("\n".join(buf))), \
                    mock.patch.object(mod, "read_key", side_effect=lambda: next(dis_keys)):
                changed_dis = mod.tui_provider_scope_drawer(
                    mod.CLAUDE_SPEC, pref_dis, auto_mode=False, st=mod.Style(False), tr=mod.Translator(lang_d),
                )
            self.assertTrue(changed_dis)
            self.assertFalse(pref_dis.enabled)
            self.assertEqual(pref_dis.scopes, {"deleted", "superseded"})
            self.assertIn(dis_warn, dis_frames[-1])
            self.assertIn(dis_key, dis_frames[-1])
            # Zero vertical jitter between enabled (2/2, 1/2) and empty-warning (0/2) frames!
            self.assertEqual(
                len(assert_aligned(dis_frames[0], 74, 20, f"drawer-on-{lang_d}")),
                len(assert_aligned(dis_frames[-1], 74, 20, f"drawer-disable-{lang_d}")),
                f"[{lang_d}] drawer height jumped when unchecking last scope",
            )

            # Opening a disabled provider starts at 0/N; unchanged Enter keeps disabled; checking scope + Enter enables
            pref_off = mod.TuiProviderPref(False, {"superseded"})
            off_frames: List[str] = []
            with mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                    mock.patch.object(mod, "paint_screen", side_effect=lambda buf, *_a, **_kw: off_frames.append("\n".join(buf))), \
                    mock.patch.object(mod, "read_key", return_value="enter"):
                changed_noop = mod.tui_provider_scope_drawer(
                    mod.CLAUDE_SPEC, pref_off, auto_mode=False, st=mod.Style(False), tr=mod.Translator(lang_d),
                )
            self.assertFalse(changed_noop)
            self.assertFalse(pref_off.enabled)
            self.assertEqual(pref_off.scopes, {"superseded"})
            self.assertIn(off_hint, off_frames[0])
            off_h = len(assert_aligned(off_frames[0], 74, 20, f"drawer-off-noop-{lang_d}"))

            en_frames: List[str] = []
            en_keys = iter(["space", "enter"])
            with mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                    mock.patch.object(mod, "paint_screen", side_effect=lambda buf, *_a, **_kw: en_frames.append("\n".join(buf))), \
                    mock.patch.object(mod, "read_key", side_effect=lambda: next(en_keys)):
                changed_en = mod.tui_provider_scope_drawer(
                    mod.CLAUDE_SPEC, pref_off, auto_mode=False, st=mod.Style(False), tr=mod.Translator(lang_d),
                )
            self.assertTrue(changed_en)
            self.assertTrue(pref_off.enabled)
            self.assertEqual(pref_off.scopes, {"deleted"})
            self.assertIn(en_hint, en_frames[-1])
            self.assertIn(en_key, en_frames[-1])
            self.assertEqual(off_h, len(assert_aligned(en_frames[-1], 74, 20, f"drawer-enable-{lang_d}")))

        #     (b) Drawer-driven disable on Home persists enabled=False with remembered scopes to config.json immediately!
        cfg_file.unlink(missing_ok=True)
        # Cursor starts at slot 3 (Clean now) -> up*3 to Antigravity (0, enabled with deleted+index)
        # -> Enter -> Space (off deleted) -> down*3 -> Space (off index) -> Enter (disables AG!) -> q
        dis_persist_keys = iter(["up", "up", "up", "enter", "space", "down", "down", "down", "space", "enter", "q"])
        args_dp = mod.build_arg_parser().parse_args(["--t3-home", str(t3), "--pi-home", str(pi_h), "--skip-lsof", "--lang", "en"])
        with mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda *_a, **_kw: None), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(dis_persist_keys)):
            _, ag_reps_dp = mod.build_plan(t3, include_superseded=False, include_unknown=False, min_age_hours=24.0, skip_lsof=True)
            rc_dp = mod.run_interactive_menu(t3, ag_reps_dp, args_dp, mod.Style(False), mod.Translator("en"))
        self.assertEqual(rc_dp, 0)
        persisted_dis = json.loads(cfg_file.read_text(encoding="utf-8"))["tui_providers"]["antigravity"]
        self.assertEqual(persisted_dis, {"enabled": False, "deleted": True, "superseded": False, "unknown": False, "index": True})

        #     (c) Failed drawer-enable rolls back BOTH enabled AND prev_scopes (generic error + KeyboardInterrupt + Antigravity ContractError)
        cfg_file.write_text(json.dumps({
            "lang": "en",
            "tui_providers": {
                "antigravity": {"enabled": True, "deleted": True, "superseded": False, "unknown": False, "index": True},
                "claude": {"enabled": False, "deleted": True, "superseded": True},
                "pi": {"enabled": False, "deleted": True},
            },
        }), encoding="utf-8")
        _, ag_reps_rb = mod.build_plan(t3, include_superseded=False, include_unknown=False, min_age_hours=24.0, skip_lsof=True)
        real_open_state = mod._open_verified_t3_state
        scan_calls = {"n": 0}

        def _fail_once_open_state(*a, **kw):
            scan_calls["n"] += 1
            if scan_calls["n"] == 1:
                raise RuntimeError("boom-claude-drawer")
            return real_open_state(*a, **kw)

        # Move to Claude (slot 1, disabled with remembered {deleted, superseded})
        # -> Enter (0/2) -> Enter (no-op, MUST NOT scan) -> Enter -> Space (checks deleted only) -> Enter (fails -> rolls back in-memory & disk)
        # -> Space (2nd scan succeeds and MUST restore remembered {deleted, superseded}, NOT failed {deleted}!) -> q
        rb_frames: List[str] = []
        rb_keys = iter(["up", "up", "enter", "enter", "enter", "space", "enter", "space", "q"])
        args_rb = mod.build_arg_parser().parse_args(["--t3-home", str(t3), "--claude-home", str(cl_h), "--skip-lsof", "--lang", "en"])
        with mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda buf, *_a, **_kw: rb_frames.append("\n".join(buf))), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(rb_keys)), \
                mock.patch.object(mod, "_open_verified_t3_state", side_effect=_fail_once_open_state):
            rc_rb = mod.run_interactive_menu(t3, ag_reps_rb, args_rb, mod.Style(False), mod.Translator("en"))
        self.assertEqual(rc_rb, 0)
        self.assertEqual(scan_calls["n"], 2, "unchanged Enter must not scan; failed Enter scans once, subsequent Space scans once")
        self.assertTrue(any("boom-claude-drawer" in f and "○ Claude Code" in f for f in rb_frames))
        self.assertIn("● Claude Code  Deleted · Superseded", rb_frames[-1], "failed drawer-enable must roll back in-memory prev_scopes")
        self.assertEqual(mod.load_saved_tui_providers()["claude"], mod.TuiProviderPref(True, {"deleted", "superseded"}))

        # Reset Claude to disabled before KeyboardInterrupt test
        cfg_file.write_text(json.dumps({
            "lang": "en",
            "tui_providers": {
                "antigravity": {"enabled": True, "deleted": True, "superseded": False, "unknown": False, "index": True},
                "claude": {"enabled": False, "deleted": True, "superseded": True},
                "pi": {"enabled": False, "deleted": True},
            },
        }), encoding="utf-8")

        # KeyboardInterrupt during drawer-enable exits 130 without persisting enabled=True
        ki_keys = iter(["up", "up", "enter", "space", "enter"])
        with mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda *_a, **_kw: None), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(ki_keys)), \
                mock.patch.object(mod, "_open_verified_t3_state", side_effect=KeyboardInterrupt):
            rc_ki = mod.run_interactive_menu(t3, ag_reps_rb, args_rb, mod.Style(False), mod.Translator("en"))
        self.assertEqual(rc_ki, 130)
        self.assertFalse(mod.load_saved_tui_providers()["claude"].enabled)

        # Antigravity scanner ContractError (whitelist circuit breaker) propagates -> exits 2 and MUST NOT persist enabled=True!
        cfg_file.write_text(json.dumps({
            "lang": "en",
            "tui_providers": {
                "antigravity": {"enabled": False, "deleted": True, "superseded": False, "unknown": False, "index": True},
                "claude": {"enabled": False, "deleted": False, "superseded": True},
                "pi": {"enabled": False, "deleted": True},
            },
        }), encoding="utf-8")
        # All 3 providers start disabled -> default_cursor lands directly on slot 0 (Antigravity)!
        cb_keys = iter(["enter", "space", "enter"])
        with mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda *_a, **_kw: None), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(cb_keys)), \
                mock.patch.object(mod, "build_plan", side_effect=mod.ContractError("circuit-breaker-tripped")):
            rc_cb = mod.run_interactive_menu(
                t3, [], args_rb, mod.Style(False), mod.Translator("en"),
                init_provider_prefs={
                    "antigravity": mod.TuiProviderPref(False, {"deleted", "index"}),
                    "claude": mod.TuiProviderPref(False, {"superseded"}),
                    "pi": mod.TuiProviderPref(False, {"deleted"}),
                },
            )
        self.assertEqual(rc_cb, 2)
        self.assertFalse(mod.load_saved_tui_providers()["antigravity"].enabled, "ContractError must not persist enabled=True")

        #     (d) Empty-message RuntimeError() in scanner must still show Blocked and NEVER be cached as Clean!
        cfg_file.unlink(missing_ok=True)
        empty_err_calls = {"n": 0}

        def _empty_msg_boom(*_a, **_kw):
            empty_err_calls["n"] += 1
            raise RuntimeError()

        em_frames: List[str] = []
        # Slot 3 (Clean now) -> up to Pi (2) -> Space (fails empty RuntimeError -> Blocked, NOT cached)
        # -> Space (off) -> Space (must call scanner AGAIN, not reuse cache!) -> q
        em_keys = iter(["up", "space", "space", "space", "q"])
        with mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda buf, *_a, **_kw: em_frames.append("\n".join(buf))), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(em_keys)), \
                mock.patch.object(mod, "build_pi_plan", side_effect=_empty_msg_boom):
            rc_em = mod.run_interactive_menu(t3, ag_reps_rb, args_dp, mod.Style(False), mod.Translator("en"))
        self.assertEqual(rc_em, 0)
        self.assertEqual(empty_err_calls["n"], 2, "empty-message exception report must never be cached")
        self.assertIn("Blocked", em_frames[-1])

        #     (e) Legacy config.json with all-False scopes normalizes enabled->False WITHOUT fabricating scopes,
        #         so -i --prune-summaries / --include-superseded / --include-unknown do NOT silently add deleted!
        cfg_file.write_text(json.dumps({
            "lang": "en",
            "tui_providers": {
                "antigravity": {"enabled": True, "deleted": False, "superseded": False, "unknown": False, "index": False},
                "claude": {"enabled": False, "deleted": False, "superseded": False},
                "pi": {"enabled": True, "deleted": False},
            },
        }), encoding="utf-8")
        norm = mod.load_saved_tui_providers()
        self.assertFalse(norm["antigravity"].enabled)
        self.assertEqual(norm["antigravity"].scopes, set())
        self.assertFalse(norm["claude"].enabled)
        self.assertEqual(norm["claude"].scopes, set())
        self.assertFalse(norm["pi"].enabled)
        self.assertEqual(norm["pi"].scopes, set())

        for extra_flag, exp_scopes in (
            (["--prune-summaries"], {"index"}),
            (["--include-superseded"], {"superseded"}),
            (["--include-unknown"], {"unknown"}),
            (["--enable", "antigravity"], {"deleted", "index"}),
        ):
            captured_prefs: List[Dict[str, mod.TuiProviderPref]] = []

            def _capture_menu(_t3, _reps, _args, _st, _tr, **kw):
                captured_prefs.append(kw["init_provider_prefs"])
                return 0

            with mock.patch.object(mod, "run_interactive_menu", side_effect=_capture_menu):
                rc_leg = mod.main(["-i", "--t3-home", str(t3), "--skip-lsof", "--lang", "en", *extra_flag])
            self.assertEqual(rc_leg, 0, f"failed for {extra_flag}")
            self.assertTrue(captured_prefs[0]["antigravity"].enabled, f"AG should be enabled for {extra_flag}")
            self.assertEqual(
                captured_prefs[0]["antigravity"].scopes, exp_scopes,
                f"legacy empty scopes broadened under {extra_flag}: {captured_prefs[0]['antigravity'].scopes}",
            )

        #     (f) Failed Space-enable on legacy all-false Antigravity must roll back in-memory empty scopes,
        #         so toggling another provider afterward MUST NOT persist Antigravity default scopes!
        space_fail_calls = {"n": 0}

        def _fail_ag_once(*a, **kw):
            space_fail_calls["n"] += 1
            if space_fail_calls["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return real_open_state(*a, **kw)

        # All 3 providers start disabled (legacy all-false in cfg_file) -> default_cursor lands on slot 0 (AG):
        # Space (fails with OperationalError -> must revert AG scopes to set()) -> down to Claude (1), Space (succeeds & saves config.json) -> q
        sp_rb_keys = iter(["space", "down", "space", "q"])
        with mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda *_a, **_kw: None), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(sp_rb_keys)), \
                mock.patch.object(mod, "_open_verified_t3_state", side_effect=_fail_ag_once):
            rc_sp_rb = mod.run_interactive_menu(t3, [], args_rb, mod.Style(False), mod.Translator("en"))
        self.assertEqual(rc_sp_rb, 0)
        saved_after_sp = json.loads(cfg_file.read_text(encoding="utf-8"))["tui_providers"]
        self.assertEqual(
            saved_after_sp["antigravity"],
            {"enabled": False, "deleted": False, "superseded": False, "unknown": False, "index": False},
            "failed Space-enable must not leak default scopes into subsequent cross-provider config save",
        )
        self.assertTrue(saved_after_sp["claude"]["enabled"])
        # Subsequent -i --prune-summaries MUST still keep only {"index"} (never broadened with deleted!)
        recheck_prefs: List[Dict[str, mod.TuiProviderPref]] = []
        with mock.patch.object(mod, "run_interactive_menu", side_effect=lambda _t3, _r, _a, _s, _tr, **kw: (recheck_prefs.append(kw["init_provider_prefs"]), 0)[1]):
            self.assertEqual(mod.main(["-i", "--t3-home", str(t3), "--skip-lsof", "--lang", "en", "--prune-summaries"]), 0)
        self.assertEqual(recheck_prefs[0]["antigravity"].scopes, {"index"})

        #     (e) All-disabled -n prints empty-provider message (not Antigravity missing), and 74-col header keeps meta!
        buf_all_off = io.StringIO()
        with mock.patch.object(mod, "_term_size", return_value=(74, 24)), redirect_stdout(buf_all_off):
            rc_off = mod.main([
                "--t3-home", str(t3), "-n", "--no-color", "--lang", "en",
                "--disable", "antigravity", "--disable", "claude", "--disable", "pi",
            ])
        self.assertEqual(rc_off, 0)
        self.assertIn("No providers enabled.", buf_all_off.getvalue())
        self.assertIn("Cooldown 12h", buf_all_off.getvalue())
        self.assertNotIn("No Antigravity profiles found", buf_all_off.getvalue())

    def test_perf_space_cache_partial_refresh_and_claude_preview_split(self) -> None:
        """Verify Space toggle cache reuse, partial post-clean refresh, and Claude preview/reverify mid-file split."""
        import sys
        from unittest import mock

        t3 = self.t3_home
        db = _make_pi_t3_db(t3)
        now = time.time()
        old_ts = now - 72 * 3600
        shifted_now = now + 48 * 3600
        old_iso = _iso_utc(old_ts)

        # Antigravity profile with 1 active session (no deleted AG sessions)
        prof = "perf_ag"
        acp = t3 / "userdata" / "providers" / "antigravity" / prof / "antigravity-acp"
        (acp / "conversations").mkdir(parents=True, exist_ok=True)
        u_ag = "aaaa0000-1111-4111-8111-000000000001"
        (acp / "conversations" / f"{u_ag}.db").write_bytes(b"a" * 512)
        c = sqlite3.connect(db)
        c.execute(
            "INSERT INTO orchestration_v2_projection_threads (thread_id, title, archived_at, deleted_at, payload_json) VALUES (?, ?, ?, ?, ?)",
            ("t-ag", "AG Active", None, None, json.dumps({"driver": "antigravity"})),
        )
        c.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads (provider_thread_id, thread_id, provider, provider_session_id, payload_json) VALUES (?, ?, ?, ?, ?)",
            ("pt-ag", "t-ag", "antigravity", "ps-ag", json.dumps({"driver": "antigravity", "nativeThreadRef": {"driver": "antigravity", "nativeId": u_ag}})),
        )
        c.commit()
        c.close()

        # Pi with 1 active + 1 cleanable deleted session
        slug = "--tmp-perf-tui--"
        u_pi_act = "bbbb0000-1111-4111-8111-000000000001"
        u_pi_del = "bbbb0000-1111-4111-8111-000000000002"
        p_act = _write_pi_session(self.pi_home, slug, u_pi_act, header_ts=_iso_utc(old_ts - 20), mtime=old_ts)
        p_del = _write_pi_session(
            self.pi_home, slug, u_pi_del, header_ts=_iso_utc(old_ts - 10), mtime=old_ts,
            entries=[{"type": "message", "id": "m1", "timestamp": _iso_utc(old_ts - 5), "message": {"role": "user", "content": "hi"}}],
        )
        _add_pi_thread(db, tid="t-pi-a", title="Pi Act", jsonl_path=p_act, head_id="h0", deleted_at=None)
        _add_pi_thread(db, tid="t-pi-d", title="Pi Del", jsonl_path=p_del, head_id="m1", deleted_at=old_iso, turns=[("t1", "completed", _iso_utc(old_ts - 5), _iso_utc(old_ts - 5), "m1")])

        # 1) Space off -> Space on reuses in-memory cache (0 extra Pi scans); pressing 'r' invalidates cache & rescans;
        #    cleaning ONLY Pi refreshes ONLY Pi (0 extra Antigravity scans during post-clean refresh)!
        pi_scan_cnt = [0]
        ag_scan_cnt = [0]
        orig_pi_plan = mod.build_pi_plan
        orig_ag_plan = mod.build_plan

        def _count_pi(*a, **kw):
            pi_scan_cnt[0] += 1
            return orig_pi_plan(*a, **kw)

        def _count_ag(*a, **kw):
            ag_scan_cnt[0] += 1
            return orig_ag_plan(*a, **kw)

        # Start with AG+Pi enabled -> cursor defaults to "Clean now" (slot 3).
        # Move up to Pi row (slot 2), Space OFF, Space ON (cached!), press 'r' (rescan both),
        # move down to "Clean now" (slot 3), Enter, confirm 'y' (cleans Pi -> refreshes ONLY Pi!), then 'q'.
        keys = iter(["up", "space", "space", "r", "down", "enter", "y", "q"])
        with mock.patch.object(mod, "build_pi_plan", side_effect=_count_pi), \
                mock.patch.object(mod, "build_plan", side_effect=_count_ag), \
                mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)), \
                mock.patch.object(mod.time, "time", return_value=shifted_now), \
                mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda *_a, **_kw: None), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(keys)):
            rc = mod.main([
                "-i", "--t3-home", str(t3), "--pi-home", str(self.pi_home),
                "--pi", "deleted", "--disable", "claude", "--skip-lsof", "--lang", "en",
            ])
        self.assertEqual(rc, 0)
        self.assertFalse(p_del.exists())
        # AG scanned on init (1) + 'r' (1) = 2; NOT rescanned after Pi-only cleanup!
        self.assertEqual(ag_scan_cnt[0], 2, f"unexpected AG rescans: {ag_scan_cnt[0]}")
        # Pi scanned on init (1) + 'r' (1) + post-clean refresh (1) = 3; Space off/on used cache (0)!
        self.assertEqual(pi_scan_cnt[0], 3, f"unexpected Pi scans: {pi_scan_cnt[0]}")

        # 2) Claude C3 split + straddling tail_start line + unicode-escaped forkedFrom (tail & gap):
        #    preview (_claude_scan) skips mid-file gap scan while reverify enforces it and blocks u_cd as K=1 rollback buffer!
        cl_h = self.tmp / "claude_c3"
        cl_proj = cl_h / "projects" / "-tmp-c3"
        cl_proj.mkdir(parents=True)
        u_ch = "cccc0000-1111-4111-8111-000000000001"
        u_cd = "cccc0000-1111-4111-8111-000000000002"
        u_cr = "cccc0000-1111-4111-8111-000000000003"
        # Place forkedFrom AFTER tail_start inside a line that starts BEFORE tail_start!
        head_ln = json.dumps({"type": "user", "entrypoint": "t3-code", "sessionId": u_ch, "content": "A" * 70000}) + "\n"
        tail_pad = json.dumps({"type": "assistant", "entrypoint": "t3-code", "sessionId": u_ch, "content": "B" * 130700}) + "\n"
        straddle_ln = json.dumps({
            "type": "user", "entrypoint": "t3-code", "sessionId": u_ch,
            "pad": "P" * 500, "forkedFrom": {"sessionId": u_cd},
        }) + "\n"
        ch_path = cl_proj / f"{u_ch}.jsonl"
        ch_bytes = (head_ln + straddle_ln + tail_pad).encode("utf-8")
        ch_path.write_bytes(ch_bytes)
        _ep, _fp, _t, _cw, _me, gap_chk = mod._read_claude_jsonl_meta(ch_path)
        self.assertIsNotNone(gap_chk)
        self.assertEqual(_fp, set(), "straddling line must be dropped by tail parser")
        # Verify forkedFrom itself starts strictly AFTER tail_start (gap_chk[1]), while the line starts BEFORE tail_start!
        ff_off = ch_bytes.index(b'"forkedFrom"')
        self.assertGreater(ff_off, gap_chk[1], f"forkedFrom at {ff_off} must lie after tail_start={gap_chk[1]}")
        (cl_proj / f"{u_cd}.jsonl").write_text(
            json.dumps({"type": "user", "entrypoint": "t3-code", "sessionId": u_cd, "forkedFrom": {"sessionId": u_cr}}) + "\n",
            encoding="utf-8",
        )
        (cl_proj / f"{u_cr}.jsonl").write_text(
            json.dumps({"type": "user", "entrypoint": "t3-code", "sessionId": u_cr}) + "\n",
            encoding="utf-8",
        )
        for p_cl in (ch_path, cl_proj / f"{u_cd}.jsonl", cl_proj / f"{u_cr}.jsonl"):
            os.utime(p_cl, (old_ts, old_ts))
        c = sqlite3.connect(db)
        c.execute("INSERT INTO orchestration_v2_projection_threads (thread_id, title, archived_at, deleted_at, payload_json) VALUES (?, ?, ?, ?, ?)", ("t-cl-a", "CL A", None, None, json.dumps({"driver": "claude"})))
        c.execute("INSERT INTO orchestration_v2_projection_provider_threads (provider_thread_id, thread_id, provider, provider_session_id, payload_json) VALUES (?, ?, ?, ?, ?)", ("pt-cl-a", "t-cl-a", "claudeAgent", "ps-cl-a", json.dumps({"driver": "claude", "nativeThreadRef": {"driver": "claude", "nativeId": u_ch}})))
        c.execute("INSERT INTO orchestration_v2_projection_threads (thread_id, title, archived_at, deleted_at, payload_json) VALUES (?, ?, ?, ?, ?)", ("t-cl-d", "CL D", None, old_iso, json.dumps({"driver": "claude"})))
        c.execute("INSERT INTO orchestration_v2_projection_provider_threads (provider_thread_id, thread_id, provider, provider_session_id, payload_json) VALUES (?, ?, ?, ?, ?)", ("pt-cl-d", "t-cl-d", "claudeAgent", "ps-cl-d", json.dumps({"driver": "claude", "nativeThreadRef": {"driver": "claude", "nativeId": u_cd}})))
        c.commit()
        c.close()

        tr_en = mod.Translator("en")
        state_db, st_obj = mod._open_verified_t3_state(t3 / "userdata")
        cl_acc = mod.ProviderAccess(scan=True, apply=False, explicit_disable=False, scopes=frozenset({"deleted", "superseded"}), home_override=cl_h)
        with mock.patch.object(mod, "_scan_claude_jsonl_fork_parents", side_effect=AssertionError("preview must skip mid-file fork scan")):
            cl_reps = mod.CLAUDE_SPEC.scan(t3, st_obj, state_db, cl_acc, min_age_hours=24.0, skip_lsof=True, probe_index=False, tr=tr_en)
        self.assertEqual(len(cl_reps), 1)
        cand_cd = next(s for s in cl_reps[0].sessions if s.uuid == u_cd)
        self.assertFalse(cand_cd.rollback_buffer)
        app_cl, blk_cl, _ = mod.reverify_claude_before_execute(t3, tr_en, [cand_cd], claude_home=cl_h, min_age_hours=24.0)
        self.assertEqual(app_cl, [])
        self.assertEqual(len(blk_cl), 1)
        self.assertEqual(blk_cl[0][1], tr_en("rev_claude_buf"))

        # Unicode-escaped "forked\u0046rom" in mid-gap AND in tail must BOTH block u_cd as rollback buffer!
        esc_line = straddle_ln.replace('"forkedFrom"', '"forked\\u0046rom"')
        ch_path.write_text(head_ln + esc_line + tail_pad, encoding="utf-8")
        os.utime(ch_path, (old_ts, old_ts))
        app_esc_gap, blk_esc_gap, _ = mod.reverify_claude_before_execute(t3, tr_en, [cand_cd], claude_home=cl_h, min_age_hours=24.0)
        self.assertEqual(app_esc_gap, [])
        self.assertEqual(blk_esc_gap[0][1], tr_en("rev_claude_buf"))

        ch_path.write_text(head_ln + tail_pad + esc_line, encoding="utf-8")
        os.utime(ch_path, (old_ts, old_ts))
        _ep2, fp_tail, *_ = mod._read_claude_jsonl_meta(ch_path)
        self.assertEqual(fp_tail, {u_cd})
        app_esc_tail, blk_esc_tail, _ = mod.reverify_claude_before_execute(t3, tr_en, [cand_cd], claude_home=cl_h, min_age_hours=24.0)
        self.assertEqual(app_esc_tail, [])
        self.assertEqual(blk_esc_tail[0][1], tr_en("rev_claude_buf"))

        # 3) _load_pi_state outbox/handoff path extraction: test EACH payload shape independently!
        ob_cases = [
            ("argv", lambda p: {"argv": ["--session", str(p)]}),
            ("ptid", lambda p: {"providerThreadId": f"provider-thread:pi:{p}"}),
            ("multiline", lambda p: {"text": f"Resume from\n{p}\nplease"}),
            ("long", lambda p: {"text": "X" * 5000 + f" {p}"}),
            ("dict_key", lambda p: {"files": {str(p): 1}}),
            ("nested_hids", lambda p: {"handoffIds": [{"filePath": str(p)}]}),
        ]
        for idx_ob, (label, mk_payload) in enumerate(ob_cases, 1):
            u_ob = f"dddd0000-1111-4111-8111-0000000000{idx_ob:02d}"
            p_ob = _write_pi_session(self.pi_home, slug, u_ob, header_ts=_iso_utc(old_ts - 10), mtime=old_ts)
            _add_pi_thread(db, tid=f"t-ob-{idx_ob}", title=f"OB {label}", jsonl_path=p_ob, head_id="h0", deleted_at=old_iso)
            c = sqlite3.connect(db)
            c.execute("DELETE FROM orchestration_v2_effect_outbox")
            c.execute(
                "INSERT INTO orchestration_v2_effect_outbox (thread_id, status, payload_json) VALUES (?, ?, ?)",
                ("t-live-ob", "pending", json.dumps(mk_payload(p_ob))),
            )
            c.commit()
            c.close()
            conn_ob = mod.open_readonly_sqlite(db)
            try:
                conn_ob.execute("BEGIN")
                ps_ob = mod._load_pi_state(conn_ob, db, t3 / "userdata")
            finally:
                conn_ob.close()
            self.assertIn(u_ob, ps_ob.protected_uuids, f"outbox shape {label!r} failed to protect {u_ob}")

        # Multiline summaryText in a live context_handoff must also protect the referenced Pi session,
        # even when a subsequent handoff row h2 references h1 via handoffIds (no cache overwrite)!
        u_ho = "dddd0000-1111-4111-8111-000000000099"
        p_ho = _write_pi_session(self.pi_home, slug, u_ho, header_ts=_iso_utc(old_ts - 10), mtime=old_ts)
        _add_pi_thread(db, tid="t-ob-ho", title="OB Handoff", jsonl_path=p_ho, head_id="h0", deleted_at=old_iso)
        c = sqlite3.connect(db)
        c.execute("DELETE FROM orchestration_v2_effect_outbox")
        c.execute(
            "INSERT INTO orchestration_v2_projection_context_handoffs (context_handoff_id, thread_id, to_provider_thread_id, status, payload_json) VALUES (?, ?, ?, ?, ?)",
            ("ho-ml-1", "t-live-ho", None, "pending", json.dumps({"summaryText": f"Prior session:\n{p_ho}\ncontinue"})),
        )
        c.execute(
            "INSERT INTO orchestration_v2_projection_context_handoffs (context_handoff_id, thread_id, to_provider_thread_id, status, payload_json) VALUES (?, ?, ?, ?, ?)",
            ("ho-ml-2", "t-live-ho2", None, "pending", json.dumps({"handoffIds": ["ho-ml-1"], "summaryText": "empty"})),
        )
        c.commit()
        c.close()
        conn_ho = mod.open_readonly_sqlite(db)
        try:
            conn_ho.execute("BEGIN")
            ps_ho = mod._load_pi_state(conn_ho, db, t3 / "userdata")
        finally:
            conn_ho.close()
        self.assertIn(u_ho, ps_ho.protected_uuids)

    def test_round2_safety_and_cache_regressions(self) -> None:
        """Cover Round 2 edge regressions: corrupt/oversize Pi headers, Step 5 parent/symlink/settings drift, canon '..', companion-only live check, AG symlink swap, TUI error cache."""
        t3 = self.t3_home
        db = _make_pi_t3_db(t3)
        slug = "--tmp-r2--"
        now = time.time()
        old_ts = now - 72 * 3600
        old_iso = _iso_utc(old_ts)
        tr_en = mod.Translator("en")

        # 1) _pi_canon_path resolves symlink BEFORE '..' and handles trailing '/.'
        elsewhere = self.tmp / "elsewhere"
        nested = elsewhere / "nested"
        nested.mkdir(parents=True)
        (elsewhere / "sessions" / "s1").mkdir(parents=True)
        alias_link = self.tmp / "pi_alias"
        alias_link.symlink_to(nested)
        cp_dotdot = mod._pi_canon_path(f"{alias_link}/../sessions/s1/a.jsonl")
        self.assertEqual(cp_dotdot, ((elsewhere / "sessions" / "s1").resolve(), "a.jsonl"))
        cp_dot = mod._pi_canon_path(f"{elsewhere}/sessions/s1/.")
        self.assertEqual(cp_dot, ((elsewhere / "sessions").resolve(), "s1"))

        # 2) _load_pi_parent_user_msgs handles unicode-escaped "role":"us\u0065r"
        p_esc_role = self.tmp / "esc_role.jsonl"
        p_esc_role.write_text(
            '{"type":"message","id":"m-esc","timestamp":"' + _iso_utc(old_ts) + '","message":{"role":"us\\u0065r","content":"hi"}}\n',
            encoding="utf-8",
        )
        self.assertIn("m-esc", mod._load_pi_parent_user_msgs(p_esc_role) or {})

        # 3) _pi_turns_sig sorts None vs float started_at without TypeError
        st_sig = mod.PiState()
        k_sig = (Path("/tmp"), "x.jsonl")
        st_sig.turns_by_path[k_sig] = [
            mod.PiTurnInfo("t1", "completed", 1.0, 2.0, "n1"),
            mod.PiTurnInfo("t1", "completed", None, None, None),
        ]
        self.assertEqual(len(mod._pi_turns_sig(st_sig, k_sig)), 2)

        # 4) Pi corrupt retained headers (truncated '}', stray 0xff, UTF-8 BOM, deeply nested) rescue referenced parent,
        #    while >1 MiB header fails closed with scan_err!
        u_live = "eeee0000-1111-4111-8111-000000000001"
        p_live = _write_pi_session(self.pi_home, slug, u_live, header_ts=_iso_utc(old_ts), mtime=old_ts)
        _add_pi_thread(db, tid="t-r2-live", title="Live", jsonl_path=p_live, head_id="h0", deleted_at=None)

        u_par = "eeee0000-1111-4111-8111-000000000002"
        p_par = _write_pi_session(
            self.pi_home, slug, u_par, header_ts=_iso_utc(old_ts - 20), mtime=old_ts,
            entries=[{"type": "message", "id": "pm1", "timestamp": _iso_utc(old_ts - 15), "message": {"role": "user", "content": "hi"}}],
        )
        _add_pi_thread(
            db, tid="t-r2-par", title="Par", jsonl_path=p_par, head_id="pm1", deleted_at=old_iso,
            turns=[("turn-p1", "completed", _iso_utc(old_ts - 18), _iso_utc(old_ts - 10), "pm1")],
        )
        corrupt_hdr_path = self.pi_home / "sessions" / slug / "2026-04-01T00-00-00-000Z_eeee0000-1111-4111-8111-000000000009.jsonl"
        for label, raw_hdr in (
            ("truncated", f'{{"type":"session","version":3,"parentSession":"{p_par}"\n'.encode("utf-8")),
            ("bad_utf8", f'{{"type":"session","cwd":"\xff","parentSession":"{p_par}"}}\n'.encode("latin-1")),
            ("bom", b"\xef\xbb\xbf" + json.dumps({"type": "session", "version": 3, "parentSession": str(p_par)}).encode("utf-8") + b"\n"),
            ("deep_nest", (f'{{"parentSession":"{p_par}","x":' + "[" * 1500 + "]" * 1500 + "}\n").encode("utf-8")),
            ("esc_trunc", b'{"\\u0070arentSession":"/x/\\u002ejsonl"\n'),
            ("blank_line0", f'\n{{"type":"session","version":3,"parentSession":"{p_par}"}}\n'.encode("utf-8")),
        ):
            corrupt_hdr_path.write_bytes(raw_hdr)
            os.utime(corrupt_hdr_path, (old_ts, old_ts))
            rep_ch, _ = mod.build_pi_plan(t3, pi_home=self.pi_home, min_age_hours=24.0, tr=tr_en)
            by_u_ch = {s.uuid: s for s in rep_ch.sessions}
            self.assertEqual(by_u_ch[u_par].category, "ACTIVE", f"corrupt header {label!r} failed to rescue parent")

        # >1 MiB header must fail closed with ContractError!
        corrupt_hdr_path.write_bytes(b'{"type":"session","pad":"' + b"A" * (mod.PI_FIRST_LINE_MAX_BYTES + 32) + b'"}\n')
        with self.assertRaises(mod.ContractError):
            mod.build_pi_plan(t3, pi_home=self.pi_home, min_age_hours=24.0, tr=tr_en)
        corrupt_hdr_path.unlink()

        # 5) Pi Step 5: parentSession disappears during Step 4 -> blocks inherited-turn child!
        shifted_now = now + 72 * 3600
        u_child = "eeee0000-1111-4111-8111-000000000003"
        p_child = _write_pi_session(
            self.pi_home, slug, u_child, header_ts=_iso_utc(old_ts - 10), mtime=old_ts,
            parent_session=str(p_par),
            entries=[{"type": "message", "id": "pm1", "timestamp": _iso_utc(old_ts - 15), "message": {"role": "user", "content": "hi"}}],
        )
        _add_pi_thread(db, tid="t-r2-child", title="Child", jsonl_path=p_child, head_id="pm1", deleted_at=old_iso)
        with mock.patch.object(mod.time, "time", return_value=shifted_now):
            rep_c, _ = mod.build_pi_plan(t3, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=24.0, tr=tr_en)
            cand_child = next(s for s in rep_c.sessions if s.uuid == u_child)
            self.assertTrue(cand_child.selected)
            p_par_bak = p_par.read_bytes()
            def _unlink_parent_in_step4():
                if p_par.exists():
                    p_par.unlink()
                return (set(), set(), None)
            with mock.patch.object(mod, "_detect_active_pi_cwds", side_effect=_unlink_parent_in_step4):
                rev_par_gone = mod.reverify_pi_before_execute(t3, tr_en, [cand_child], pi_home=self.pi_home, min_age_hours=24.0)
            self.assertEqual(rev_par_gone.approved, [])
            self.assertEqual(len(rev_par_gone.blocked), 1)
            p_par.write_bytes(p_par_bak)
            os.utime(p_par, (old_ts, old_ts))

            # 6) Pi Step 5: spillPath symlink retargeted during Step 4 rescues blob-bearing candidate!
            u_sp = "eeee0000-1111-4111-8111-000000000004"
            p_sp = _write_pi_session(
                self.pi_home, slug, u_sp, header_ts=_iso_utc(old_ts - 20), mtime=old_ts,
                entries=[{"type": "message", "id": "sp1", "timestamp": _iso_utc(old_ts - 15), "message": {"role": "user", "content": "hi"}}],
            )
            sp_blobs = p_sp.parent / f"{u_sp}-blobs"
            sp_blobs.mkdir()
            (sp_blobs / "out.txt").write_text("blob", encoding="utf-8")
            os.utime(sp_blobs / "out.txt", (old_ts, old_ts))
            os.utime(sp_blobs, (old_ts, old_ts))
            _add_pi_thread(
                db, tid="t-r2-sp", title="Spill", jsonl_path=p_sp, head_id="sp1", deleted_at=old_iso,
                turns=[("turn-sp1", "completed", _iso_utc(old_ts - 18), _iso_utc(old_ts - 10), "sp1")],
            )
            other_dir = self.tmp / "other_blobs"
            other_dir.mkdir()
            sym_alias = self.tmp / "spill_alias"
            sym_alias.symlink_to(other_dir)
            with p_live.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"type": "toolResult", "id": "tr-sym", "details": {"spillPath": str(sym_alias / "out.txt")}}) + "\n")
            os.utime(p_live, (old_ts, old_ts))
            rep_sp, _ = mod.build_pi_plan(t3, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=24.0, tr=tr_en)
            cand_sp = next(s for s in rep_sp.sessions if s.uuid == u_sp)
            self.assertTrue(cand_sp.selected)
            def _retarget_symlink_in_step4():
                sym_alias.unlink()
                sym_alias.symlink_to(sp_blobs)
                return (set(), set(), None)
            with mock.patch.object(mod, "_detect_active_pi_cwds", side_effect=_retarget_symlink_in_step4):
                rev_sym = mod.reverify_pi_before_execute(t3, tr_en, [cand_sp], pi_home=self.pi_home, min_age_hours=24.0)
            self.assertEqual(rev_sym.approved, [])
            self.assertEqual(len(rev_sym.blocked), 1)
            sym_alias.unlink()
            sym_alias.symlink_to(other_dir)

            # 7) Pi Step 5: settings.json driver mapping drift during Step 4 reloads authority and blocks!
            c = sqlite3.connect(db)
            c.execute(
                "UPDATE orchestration_v2_projection_provider_threads SET provider='pi-custom' WHERE thread_id='t-r2-sp'"
            )
            c.commit()
            c.close()
            ud = t3 / "userdata"
            (ud / "settings.json").write_text(
                json.dumps({"providerInstances": {"pi-custom": {"driver": "pi", "enabled": True}}}),
                encoding="utf-8",
            )
            rep_set, _ = mod.build_pi_plan(t3, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=24.0, tr=tr_en)
            cand_set = next(s for s in rep_set.sessions if s.uuid == u_sp)
            self.assertTrue(cand_set.selected)
            def _flip_settings_in_step4():
                (ud / "settings.json").write_text(
                    json.dumps({"providerInstances": {"pi-custom": {"driver": "claudeAgent", "enabled": True}}}),
                    encoding="utf-8",
                )
                return (set(), set(), None)
            with mock.patch.object(mod, "_detect_active_pi_cwds", side_effect=_flip_settings_in_step4):
                rev_set = mod.reverify_pi_before_execute(t3, tr_en, [cand_set], pi_home=self.pi_home, min_age_hours=24.0)
            self.assertEqual(rev_set.approved, [])
            self.assertEqual(len(rev_set.blocked), 1)
            (ud / "settings.json").unlink()

            # 7b) T3 settings.json mutated during first _scan_pi_disk (adding --session-dir) OR Pi settings.json mutated in Step 4 -> ContractError!
            orig_scan_pi_r3 = mod._scan_pi_disk
            scan_r3_cnt = [0]
            def _mutate_t3_settings_on_scan1(*a, **kw):
                scan_r3_cnt[0] += 1
                res = orig_scan_pi_r3(*a, **kw)
                if scan_r3_cnt[0] == 1:
                    (ud / "settings.json").write_text(
                        json.dumps({"providerInstances": {"pi": {"driver": "pi", "enabled": True, "config": {"launchArgs": ["--session-dir", "/tmp/custom-s"]}}}}),
                        encoding="utf-8",
                    )
                return res
            c = sqlite3.connect(db)
            c.execute("UPDATE orchestration_v2_projection_provider_threads SET provider='pi' WHERE thread_id='t-r2-sp'")
            c.commit()
            c.close()
            rep_s2, _ = mod.build_pi_plan(t3, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=24.0, tr=tr_en)
            cand_s2 = next(s for s in rep_s2.sessions if s.uuid == u_sp)
            with mock.patch.object(mod, "_scan_pi_disk", side_effect=_mutate_t3_settings_on_scan1), \
                    mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)):
                with self.assertRaises(mod.ContractError):
                    mod.reverify_pi_before_execute(t3, tr_en, [cand_s2], pi_home=self.pi_home, min_age_hours=24.0)
            (ud / "settings.json").unlink()

            def _mutate_pi_settings_in_step4():
                (self.pi_home / "settings.json").write_text(json.dumps({"sessionDir": "/tmp/custom-pi-s"}), encoding="utf-8")
                return (set(), set(), None)
            with mock.patch.object(mod, "_detect_active_pi_cwds", side_effect=_mutate_pi_settings_in_step4):
                with self.assertRaises(mod.ContractError):
                    mod.reverify_pi_before_execute(t3, tr_en, [cand_s2], pi_home=self.pi_home, min_age_hours=24.0)
            (self.pi_home / "settings.json").unlink()

            # 7c) Parent modified between _load_pi_parent_user_msgs and post-read lstat -> blocked immediately!
            orig_load_pmsgs = mod._load_pi_parent_user_msgs
            def _mutate_parent_after_read(path):
                res = orig_load_pmsgs(path)
                if path == p_par.resolve():
                    path.write_text(json.dumps({"type": "session", "version": 3, "id": u_par, "timestamp": _iso_utc(old_ts - 20)}) + "\n", encoding="utf-8")
                return res
            with mock.patch.object(mod, "_load_pi_parent_user_msgs", side_effect=_mutate_parent_after_read), \
                    mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)):
                rev_pmut = mod.reverify_pi_before_execute(t3, tr_en, [cand_child], pi_home=self.pi_home, min_age_hours=24.0)
            self.assertEqual(rev_pmut.approved, [])
            self.assertEqual(len(rev_pmut.blocked), 1)
            p_par.write_bytes(p_par_bak)
            os.utime(p_par, (old_ts, old_ts))

            # 7d) Parent symlink switches from A to already-cached B right after _verify_pi_candidate_full -> blocked!
            dir_a = self.tmp / "pdir_a"
            dir_b = self.tmp / "pdir_b"
            dir_a.mkdir()
            dir_b.mkdir()
            pa_file = dir_a / "parent.jsonl"
            pb_file = dir_b / "parent.jsonl"
            pa_file.write_text(
                json.dumps({"type": "session", "version": 3, "id": u_par, "timestamp": _iso_utc(old_ts - 20)}) + "\n"
                + json.dumps({"type": "message", "id": "pm-sym", "timestamp": _iso_utc(old_ts - 15), "message": {"role": "user", "content": "a"}}) + "\n",
                encoding="utf-8",
            )
            pb_file.write_text(
                json.dumps({"type": "session", "version": 3, "id": u_par, "timestamp": _iso_utc(old_ts - 20)}) + "\n",
                encoding="utf-8",
            )
            os.utime(pa_file, (old_ts, old_ts))
            os.utime(pb_file, (old_ts, old_ts))
            pdir_link = self.tmp / "pdir_link"
            pdir_link.symlink_to(dir_a)
            u_c_b = "eeee0000-1111-4111-8111-000000000005"
            u_c_a = "eeee0000-1111-4111-8111-000000000006"
            p_c_b = _write_pi_session(
                self.pi_home, slug, u_c_b, header_ts=_iso_utc(old_ts - 10), mtime=old_ts,
                parent_session=str(pb_file),
                entries=[{"type": "message", "id": "cb-m1", "timestamp": _iso_utc(old_ts - 12), "message": {"role": "assistant", "content": "ok"}}],
            )
            p_c_a = _write_pi_session(
                self.pi_home, slug, u_c_a, header_ts=_iso_utc(old_ts - 10), mtime=old_ts,
                parent_session=str(pdir_link / "parent.jsonl"),
                entries=[{"type": "message", "id": "pm-sym", "timestamp": _iso_utc(old_ts - 15), "message": {"role": "user", "content": "a"}}],
            )
            _add_pi_thread(db, tid="t-r2-cb", title="CB", jsonl_path=p_c_b, head_id="cb-m1", deleted_at=old_iso)
            _add_pi_thread(db, tid="t-r2-ca", title="CA", jsonl_path=p_c_a, head_id="pm-sym", deleted_at=old_iso)
            rep_ab, _ = mod.build_pi_plan(t3, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=24.0, tr=tr_en)
            cand_b = next(s for s in rep_ab.sessions if s.uuid == u_c_b)
            cand_a = next(s for s in rep_ab.sessions if s.uuid == u_c_a)
            orig_vf = mod._verify_pi_candidate_full
            def _switch_symlink_after_ca(info_arg, *a, **kw):
                res = orig_vf(info_arg, *a, **kw)
                if info_arg["filename_uuid"] == u_c_a:
                    pdir_link.unlink()
                    pdir_link.symlink_to(dir_b)
                return res
            with mock.patch.object(mod, "_verify_pi_candidate_full", side_effect=_switch_symlink_after_ca), \
                    mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)):
                rev_ab = mod.reverify_pi_before_execute(t3, tr_en, [cand_b, cand_a], pi_home=self.pi_home, min_age_hours=24.0)
            self.assertEqual([s.uuid for s in rev_ab.approved], [u_c_b])
            self.assertEqual([s.uuid for s, _ in rev_ab.blocked], [u_c_a])

        # 8) Claude companion-only (session-env/ only) post-check catches live session resume during purity check!
        cl_h = self.tmp / "claude_comp"
        cl_proj = cl_h / "projects" / "-tmp-comp"
        cl_proj.mkdir(parents=True)
        u_comp = "ffff0000-1111-4111-8111-000000000001"
        (cl_proj / f"{u_comp}.jsonl").write_text(
            json.dumps({"type": "user", "entrypoint": "t3-code", "sessionId": u_comp}) + "\n",
            encoding="utf-8",
        )
        senv = cl_h / "session-env" / u_comp
        senv.mkdir(parents=True)
        (senv / "env.json").write_text("{}", encoding="utf-8")
        for p_x in (cl_proj / f"{u_comp}.jsonl", senv / "env.json", senv):
            os.utime(p_x, (old_ts, old_ts))
        c = sqlite3.connect(db)
        c.execute("INSERT INTO orchestration_v2_projection_threads (thread_id, title, archived_at, deleted_at, payload_json) VALUES (?, ?, ?, ?, ?)", ("t-cl-comp", "CL Comp", None, old_iso, json.dumps({"driver": "claude"})))
        c.execute("INSERT INTO orchestration_v2_projection_provider_threads (provider_thread_id, thread_id, provider, provider_session_id, payload_json) VALUES (?, ?, ?, ?, ?)", ("pt-cl-comp", "t-cl-comp", "claudeAgent", "ps-cl-comp", json.dumps({"driver": "claude", "nativeThreadRef": {"driver": "claude", "nativeId": u_comp}})))
        c.commit()
        c.close()
        st_db_c, st_c = mod._open_verified_t3_state(ud)
        cl_rep_c, _ = mod.build_claude_plan(t3, claude_home=cl_h, min_age_hours=24.0, state=st_c, state_db=st_db_c, tr=tr_en)
        cand_comp = next(s for s in cl_rep_c.sessions if s.uuid == u_comp)
        live_calls = [0]
        def _live_on_second_call(_root, **_kw):
            live_calls[0] += 1
            return ({u_comp} if live_calls[0] >= 2 else set()), None
        with mock.patch.object(mod, "_detect_live_claude_sessions", side_effect=_live_on_second_call):
            app_comp, blk_comp, _ = mod.reverify_claude_before_execute(t3, tr_en, [cand_comp], claude_home=cl_h, min_age_hours=24.0)
        self.assertEqual(app_comp, [])
        self.assertEqual(len(blk_comp), 1)
        self.assertEqual(live_calls[0], 2)

        # 9) Antigravity _probe_profiles_idle_for_agy rejects profile when antigravity-acp is swapped to symlink during probe!
        ag_prof = ud / "providers" / "antigravity" / "prof-swap"
        ag_acp = ag_prof / "antigravity-acp"
        ag_acp.mkdir(parents=True)
        alt_dir = self.tmp / "alt_acp"
        alt_dir.mkdir()
        def _swap_acp_during_probe(*_a, **_kw):
            ag_acp.rmdir()
            ag_acp.symlink_to(alt_dir)
            return (False, None, {ag_acp: (set(), False, None)}, {ag_prof: (False, None)})
        with mock.patch.object(mod, "inspect_plan_probes", side_effect=_swap_acp_during_probe):
            idle_set = mod._probe_profiles_idle_for_agy(t3, {ag_acp})
        self.assertEqual(idle_set, set())
        ag_acp.unlink()
        ag_prof.rmdir()

        # 10) TUI Space off/on must NOT cache Antigravity reports that had lsof_error!
        ag_prof2 = ud / "providers" / "antigravity" / "prof-err"
        ag_acp2 = ag_prof2 / "antigravity-acp"
        ag_acp2.mkdir(parents=True)
        ag_calls = [0]
        def _ag_lsof_err_then_ok(*_a, **_kw):
            ag_calls[0] += 1
            err = "lsof temporary failure" if ag_calls[0] == 1 else None
            return None, [mod.ProfileReport("antigravity", "prof-err", ag_acp2, [], lsof_error=err)]
        keys = iter(["space", "space", "q"])  # cursor starts on AG row (0) when no clean/custom items; Space OFF then ON retries!
        with mock.patch.object(mod, "build_plan", side_effect=_ag_lsof_err_then_ok), \
                mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda *_a, **_kw: None), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(keys)):
            rc_tui = mod.main([
                "-i", "--t3-home", str(t3), "--disable", "claude", "--disable", "pi", "--lang", "en",
            ])
        self.assertEqual(rc_tui, 0)
        self.assertEqual(ag_calls[0], 2, "AG report with lsof_error must not be reused from cache on Space toggle")


if __name__ == "__main__":
    unittest.main()
