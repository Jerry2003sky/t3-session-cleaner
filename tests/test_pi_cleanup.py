"""Isolated tests for Pi session cleanup, fail-closed guards, convergent closure, and rollback/restore."""

from __future__ import annotations

import io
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
            thread_id TEXT, provider TEXT, provider_thread_id TEXT, payload_json TEXT
        );
        CREATE TABLE orchestration_v2_projection_run_attempts (
            thread_id TEXT, provider TEXT, payload_json TEXT
        );
        CREATE TABLE orchestration_v2_projection_subagents (
            thread_id TEXT, provider TEXT, payload_json TEXT
        );
        CREATE TABLE orchestration_v2_projection_context_handoffs (
            thread_id TEXT, status TEXT, payload_json TEXT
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
        "nativeThreadRef": {"driver": "pi", "nativeId": pstr},
    }
    if head_id is not None:
        pt_payload["nativeConversationHeadRef"] = {"driver": "pi", "nativeId": head_id}
    conn.execute(
        "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
        (tid, "pi", ptid_v, json.dumps(pt_payload)),
    )
    conn.execute(
        "INSERT INTO orchestration_v2_projection_provider_sessions VALUES (?,?,?,?,?,?)",
        (psid_v, tid, "pi", "pi", session_status, json.dumps({"driver": "pi", "nativeThreadRef": {"driver": "pi", "nativeId": pstr}})),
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

        for bad_la in (["--session-dir", "/tmp/s"], ["--session-dir=/tmp/s"], ["--agent-dir=/tmp/a"], "not-a-list"):
            (ud / "settings.json").write_text(
                json.dumps({"providerInstances": {"pi": {"driver": "pi", "enabled": True, "launchArgs": bad_la}}}),
                encoding="utf-8",
            )
            _, err_la, _ = mod.resolve_pi_home(self.t3_home)
            self.assertIsNotNone(err_la, f"expected fail-closed for launchArgs={bad_la!r}")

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
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-live", "pi", json.dumps({"driver": "pi", "nativeThreadId": str(p_live_sup)})),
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
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-nonexistent-thread", "pi", json.dumps({"driver": "pi", "nativeThreadId": str(p_miss_t)})),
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

            # Step 6 convergence: if A and B are both selected, and B is blocked in Step 6 (e.g. B's cwd busy),
            # reverify loops back to Step 5 and rescues A too!
            # Make B have a distinct cwd from A so we can block only B via active_cwds in Step 6!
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

        # (2) Unconditional 24h cooldown: --min-age 0 --skip-lsof CANNOT bypass recent mtime, recent deleted_at, or fresh st_ctime!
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

        # Notice real files created just now have fresh st_ctime (now) -> MUST be blocked by st_ctime 24h guard!
        with mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)):
            rep_ctime, _ = mod.build_pi_plan(
                self.t3_home, pi_home=self.pi_home, pi_scope="deleted", min_age_hours=0.0, skip_lsof=True,
            )
            assert rep_ctime is not None
            by_ct = {s.uuid: s for s in rep_ctime.sessions}
            self.assertEqual(by_ct[u_old_ok].hard_block_reason, "pi_cooldown_24h")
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
        self.assertEqual(by_ag[u_rec_del].hard_block_reason, "pi_cooldown_24h")
        self.assertFalse(by_ag[u_rec_del].selected)

        # (3) Linux /proc/<pid>/cwd with ' (deleted)' suffix + environ T3CODE_THREAD_ID probe.
        fake_proc = self.tmp / "fake_proc_pi"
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

        # Shift clock +48h so freshly created files pass st_ctime 24h floor in isolated test.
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


if __name__ == "__main__":
    unittest.main()
