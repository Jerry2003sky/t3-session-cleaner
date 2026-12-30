"""Isolated unit and PTY integration tests for T3 Claude Code session cleanup."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple
from unittest import mock

import test_t3_session_cleaner as base

SCRIPT = base.SCRIPT
mod = base.mod


def _write_jsonl(
    path: Path,
    *,
    sid: str,
    entrypoint: str = "t3-code",
    forked_from: Optional[str] = None,
    title: str = "Test Thread",
    cwd: str = "/tmp/demo-repo",
    extra_lines: Iterable[dict] = (),
    mtime: Optional[float] = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows: List[dict] = []
    first: dict = {
        "type": "user",
        "sessionId": sid,
        "uuid": f"10000000-0000-4000-8000-{sid[-12:]}",
        "cwd": cwd,
        "entrypoint": entrypoint,
        "message": {"role": "user", "content": "hello"},
    }
    if forked_from is not None:
        first["forkedFrom"] = {"sessionId": forked_from, "messageUuid": f"20000000-0000-4000-8000-{forked_from[-12:]}"}
    rows.append(first)
    rows.extend(extra_lines)
    if title:
        rows.append({"type": "custom-title", "sessionId": sid, "customTitle": title})
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _make_empty_t3_db(t3_home: Path) -> Path:
    ud = t3_home / "userdata"
    ud.mkdir(parents=True, exist_ok=True)
    db = ud / "statev2.sqlite"
    conn = sqlite3.connect(str(db))
    conn.executescript(
        """
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT, title TEXT, default_provider TEXT,
            provider_instance_id TEXT, archived_at TEXT, deleted_at TEXT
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
        """
    )
    conn.commit()
    conn.close()
    return db


def _add_claude_thread(
    db: Path,
    *,
    tid: str,
    title: str,
    head_uid: str,
    attempts: Iterable[str] = (),
    deleted_at: Optional[str] = None,
    archived_at: Optional[str] = None,
    native_title: Optional[str] = None,
) -> None:
    conn = sqlite3.connect(str(db))
    conn.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
        (tid, title, "claudeAgent", "claudeAgent", archived_at, deleted_at),
    )
    pt_payload: dict = {
        "driver": "claudeAgent",
        "nativeThreadRef": {"driver": "claudeAgent", "nativeId": head_uid, "strength": "strong"},
    }
    if native_title is not None:
        pt_payload["nativeMetadata"] = {"title": native_title}
    conn.execute(
        "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
        (tid, "claudeAgent", f"provider-thread:{tid}", json.dumps(pt_payload)),
    )
    for idx, att_uid in enumerate(attempts):
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            (tid, "claudeAgent", json.dumps({"driver": "claudeAgent", "runId": f"run:{tid}:{idx}", "nativeThreadId": att_uid})),
        )
    conn.commit()
    conn.close()


class TestClaudeCleanup(unittest.TestCase):
    def setUp(self) -> None:
        from unittest import mock

        self.tmp = Path(tempfile.mkdtemp(prefix="t3_claude_test_")).resolve()
        self.home = self.tmp / "home"
        self.t3_home = self.tmp / "t3"
        self.claude_home = self.tmp / "claude"
        self.trash_dir = self.tmp / "trash"
        self.cfg_home = self.tmp / "xdg_config"
        self.data_home = self.tmp / "xdg_data"
        self.home.mkdir(parents=True, exist_ok=True)
        self.trash_dir.mkdir(parents=True, exist_ok=True)
        self.cfg_home.mkdir(parents=True, exist_ok=True)
        self.data_home.mkdir(parents=True, exist_ok=True)
        self.mock_trash = self.tmp / "mock_trash.sh"
        self.mock_trash.write_text(
            "#!/bin/sh\nset -eu\n"
            'for arg in "$@"; do\n'
            '  case "$arg" in --*) continue ;; esac\n'
            '  base=$(basename "$arg")\n'
            f'  dst="{self.trash_dir}/$base"\n'
            '  n=1\n'
            '  while [ -e "$dst" ]; do dst="' + str(self.trash_dir) + '/${base}-$n"; n=$((n + 1)); done\n'
            '  mv "$arg" "$dst"\n'
            "done\n",
            encoding="utf-8",
        )
        self.mock_trash.chmod(0o755)
        self._env_overrides = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.cfg_home),
            "XDG_DATA_HOME": str(self.data_home),
            "T3_CLEAN_TRASH_BIN": str(self.mock_trash),
            "T3_CLEAN_SCHEDULER_BIN": str(self.tmp / "no-scheduler"),
            "CLAUDE_CONFIG_DIR": str(self.claude_home),
        }
        self._env_patch = mock.patch.dict(os.environ, self._env_overrides, clear=False)
        self._env_patch.start()
        for k in ("ANTIGRAVITY_CONVERSATION_ID", "T3CODE_HOME", "T3_CLEAN_PROC_ROOT", "PI_CODING_AGENT_DIR", "PI_CODING_AGENT_SESSION_DIR"):
            os.environ.pop(k, None)
        self.addCleanup(self._env_patch.stop)
        self.env = dict(os.environ)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_claude_dag_k1_root_exemption_and_shared_ancestors(self) -> None:
        db = _make_empty_t3_db(self.t3_home)
        old = time.time() - 72 * 3600
        proj = self.claude_home / "projects" / "-tmp-demo-repo"

        # 4-gen active chain: s0(root) -> s1 -> s2(depth=1 buf) -> s3(head)
        s0 = "aaaaaaaa-0000-4000-8000-000000000000"
        s1 = "aaaaaaaa-0000-4000-8000-000000000001"
        s2 = "aaaaaaaa-0000-4000-8000-000000000002"
        s3 = "aaaaaaaa-0000-4000-8000-000000000003"
        _add_claude_thread(db, tid="thread-main", title="Long Chain", head_uid=s3, attempts=[s0, s1, s2, s3])
        _write_jsonl(proj / f"{s0}.jsonl", sid=s0, forked_from=None, title="Long Chain", mtime=old)
        _write_jsonl(proj / f"{s1}.jsonl", sid=s1, forked_from=s0, title="Long Chain", mtime=old)
        _write_jsonl(proj / f"{s2}.jsonl", sid=s2, forked_from=s1, title="Long Chain", mtime=old)
        _write_jsonl(proj / f"{s3}.jsonl", sid=s3, forked_from=s2, title="Long Chain", mtime=old)

        # Deleted branch forked from s2: MUST NOT pull s2/s1/s0 into DELETED!
        d_branch = "bbbbbbbb-0000-4000-8000-000000000001"
        _add_claude_thread(
            db, tid="thread-del-branch", title="Deleted thread", head_uid=d_branch,
            attempts=[d_branch], deleted_at="2026-12-20T00:00:00.000Z", native_title="Deleted Branch",
        )
        _write_jsonl(proj / f"{d_branch}.jsonl", sid=d_branch, forked_from=s2, title="Deleted Branch", mtime=old)

        # 2-gen chain: r0(root, no forkedFrom) -> r1(head): r0 is exempt from K=1 buffer!
        r0 = "cccccccc-0000-4000-8000-000000000000"
        r1 = "cccccccc-0000-4000-8000-000000000001"
        _add_claude_thread(db, tid="thread-2gen", title="Two Gen", head_uid=r1, attempts=[r0, r1])
        _write_jsonl(proj / f"{r0}.jsonl", sid=r0, forked_from=None, title="Two Gen", mtime=old)
        _write_jsonl(proj / f"{r1}.jsonl", sid=r1, forked_from=r0, title="Two Gen", mtime=old)

        # Active branch depending on a DELETED thread's session (d_mid has parent d_root -> d_mid must stay K=1 buffer!)
        d_root = "dddddddd-0000-4000-8000-000000000000"
        d_mid = "dddddddd-0000-4000-8000-000000000001"
        a_leaf = "dddddddd-0000-4000-8000-000000000002"
        _add_claude_thread(
            db, tid="thread-del-parent", title="Old Parent", head_uid=d_mid,
            attempts=[d_root, d_mid], deleted_at="2026-12-20T00:00:00.000Z",
        )
        _add_claude_thread(db, tid="thread-live-child", title="Live Child", head_uid=a_leaf, attempts=[a_leaf])
        _write_jsonl(proj / f"{d_root}.jsonl", sid=d_root, forked_from=None, title="Old Parent", mtime=old)
        _write_jsonl(proj / f"{d_mid}.jsonl", sid=d_mid, forked_from=d_root, title="Old Parent", mtime=old)
        _write_jsonl(proj / f"{a_leaf}.jsonl", sid=a_leaf, forked_from=d_mid, title="Live Child", mtime=old)

        # Cycle protection: cyc_a <-> cyc_b should not hang and both become ACTIVE protected
        cyc_a = "eeeeeeee-0000-4000-8000-000000000001"
        cyc_b = "eeeeeeee-0000-4000-8000-000000000002"
        _add_claude_thread(db, tid="thread-cyc", title="Cycle", head_uid=cyc_a, attempts=[cyc_b, cyc_a])
        _write_jsonl(proj / f"{cyc_a}.jsonl", sid=cyc_a, forked_from=cyc_b, title="Cycle", mtime=old)
        _write_jsonl(proj / f"{cyc_b}.jsonl", sid=cyc_b, forked_from=cyc_a, title="Cycle", mtime=old)

        rep, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=24.0,
        )
        assert rep is not None
        by_uid = {s.uuid: s for s in rep.sessions}

        self.assertEqual(by_uid[s3].category, "ACTIVE")
        self.assertEqual(by_uid[s2].category, "SUPERSEDED")
        self.assertTrue(by_uid[s2].rollback_buffer)
        self.assertFalse(by_uid[s2].selected)
        self.assertTrue(by_uid[s2].selectable_in_tui)

        for uid in (s0, s1, r0):
            self.assertEqual(by_uid[uid].category, "SUPERSEDED", uid)
            self.assertFalse(by_uid[uid].rollback_buffer, uid)
            self.assertTrue(by_uid[uid].selected, uid)

        # Deleted branch: only d_branch is DELETED & selected; s2 stays SUPERSEDED buffer!
        self.assertEqual(by_uid[d_branch].category, "DELETED")
        self.assertTrue(by_uid[d_branch].selected)
        self.assertEqual(by_uid[d_branch].display_title, "[demo-repo] Deleted Branch")

        # Deleted thread whose session is depth=1 of a live child: protected as K=1 buffer, not selected!
        self.assertEqual(by_uid[d_mid].category, "DELETED")
        self.assertTrue(by_uid[d_mid].rollback_buffer)
        self.assertFalse(by_uid[d_mid].selected)
        self.assertEqual(by_uid[d_root].category, "DELETED")
        self.assertTrue(by_uid[d_root].selected)

        # Cycle nodes must both be ACTIVE
        self.assertEqual(by_uid[cyc_a].category, "ACTIVE")
        self.assertEqual(by_uid[cyc_b].category, "ACTIVE")

        # MenuSnapshot deep_targets must exclude K=1 rollback buffers (s2, d_mid)
        snap = mod.build_menu_snapshot([rep], claude_scope="all")
        deep_uids = {s.uuid for s in snap.deep_targets}
        self.assertNotIn(s2, deep_uids)
        self.assertNotIn(d_mid, deep_uids)
        self.assertIn(s0, deep_uids)
        self.assertIn(r0, deep_uids)

        # Regression: after s0 and s1 are deleted from disk, s2 STILL has forkedFrom=s1 in its file,
        # so s2 must STILL be kept as K=1 rollback buffer (NOT misclassified as a root file!).
        (proj / f"{s0}.jsonl").unlink()
        (proj / f"{s1}.jsonl").unlink()
        rep2, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=24.0,
        )
        assert rep2 is not None
        by_uid2 = {s.uuid: s for s in rep2.sessions}
        self.assertTrue(by_uid2[s2].rollback_buffer)
        self.assertFalse(by_uid2[s2].selected)

    def test_claude_structured_protection_and_native_isolation(self) -> None:
        db = _make_empty_t3_db(self.t3_home)
        old = time.time() - 72 * 3600
        proj = self.claude_home / "projects" / "-tmp-demo-repo"

        s0 = "11111111-0000-4000-8000-000000000000"
        s1 = "11111111-0000-4000-8000-000000000001"
        s2 = "11111111-0000-4000-8000-000000000002"
        non_fork_old = "11111111-0000-4000-8000-000000000009"
        sub_child = "11111111-0000-4000-8000-00000000000a"
        native_cli = "11111111-0000-4000-8000-00000000000b"
        inflight_bg = "11111111-0000-4000-8000-00000000000c"
        running_del = "11111111-0000-4000-8000-00000000000d"

        _add_claude_thread(db, tid="t-live", title="Live", head_uid=s2, attempts=[s0, s1, s2, non_fork_old])
        _add_claude_thread(
            db, tid="t-del-run", title="Deleted Running", head_uid=running_del,
            attempts=[running_del], deleted_at="2026-12-20T00:00:00.000Z",
        )
        # Subagent row mentions s0 inside prompt prose, and has real childSessionId=sub_child
        conn = sqlite3.connect(str(db))
        conn.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?)",
            (
                "t-live",
                "claudeAgent",
                json.dumps({"driver": "claudeAgent", "childSessionId": sub_child, "prompt": f"Inspect {s0} please"}),
            ),
        )
        conn.commit()
        conn.close()

        _write_jsonl(proj / f"{s0}.jsonl", sid=s0, forked_from=None, title="Live", mtime=old)
        _write_jsonl(proj / f"{s1}.jsonl", sid=s1, forked_from=s0, title="Live", mtime=old)
        _write_jsonl(proj / f"{s2}.jsonl", sid=s2, forked_from=s1, title="Live", mtime=old)
        # Non-fork attempt (e.g. from provider switch): NOT reachable via s2.forkedFrom -> must NOT be SUPERSEDED
        _write_jsonl(proj / f"{non_fork_old}.jsonl", sid=non_fork_old, forked_from=None, title="Old Prov", mtime=old)
        _write_jsonl(proj / f"{sub_child}.jsonl", sid=sub_child, forked_from=None, title="Sub", mtime=old)
        _write_jsonl(proj / f"{native_cli}.jsonl", sid=native_cli, entrypoint="claude-desktop", title="Native", mtime=old)
        _write_jsonl(proj / f"{inflight_bg}.jsonl", sid=inflight_bg, forked_from=s2, title="T3 Code (background compaction)", mtime=time.time())
        _write_jsonl(proj / f"{running_del}.jsonl", sid=running_del, forked_from=None, title="DelRun", mtime=old)

        # Mark running_del active in <claude_home>/sessions/<my_pid>.json
        sdir = self.claude_home / "sessions"
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / f"{os.getpid()}.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": running_del}), encoding="utf-8")

        rep, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=24.0,
        )
        assert rep is not None
        by_uid = {s.uuid: s for s in rep.sessions}

        # s0 must NOT be blocked by subagent prose regex!
        self.assertEqual(by_uid[s0].category, "SUPERSEDED")
        self.assertTrue(by_uid[s0].selected)
        # Real structured subagent childSessionId IS protected
        self.assertEqual(by_uid[sub_child].category, "ACTIVE")
        # Non-fork old attempt, native CLI session, and in-flight bg copy do NOT appear as cleanable
        self.assertNotIn(non_fork_old, by_uid)
        self.assertNotIn(native_cli, by_uid)
        self.assertNotIn(inflight_bg, by_uid)
        # Running session from sessions/<pid>.json is locked in DELETED (not selectable, blocked as live)
        self.assertEqual(by_uid[running_del].category, "DELETED")
        self.assertTrue(by_uid[running_del].locked)
        self.assertFalse(by_uid[running_del].selected)
        self.assertFalse(by_uid[running_del].selectable_in_tui)
        self.assertEqual(by_uid[running_del].skip_reason, "@note_claude_live")
        approved_live, blocked_live, _ = mod.reverify_claude_before_execute(
            self.t3_home, mod.Translator("en"), [by_uid[running_del]], claude_home=self.claude_home, min_age_hours=0.0,
        )
        self.assertEqual(approved_live, [])
        self.assertEqual(len(blocked_live), 1)
        self.assertIn("running", blocked_live[0][1].lower())

    def test_claude_6h_floor_manual_resume_and_circuit_breaker(self) -> None:
        db = _make_empty_t3_db(self.t3_home)
        old = time.time() - 72 * 3600
        recent = time.time() - 2 * 3600
        proj = self.claude_home / "projects" / "-tmp-demo-repo"

        s0 = "22222222-0000-4000-8000-000000000000"
        s1 = "22222222-0000-4000-8000-000000000001"
        s2 = "22222222-0000-4000-8000-000000000002"
        s3 = "22222222-0000-4000-8000-000000000003"
        _add_claude_thread(db, tid="t-guard", title="Guard", head_uid=s3, attempts=[s0, s1, s2, s3])

        # s0 is old (>6h), but has a mid-file manual resume record (entrypoint="cli") hidden beyond 64KB head!
        pad = {"type": "assistant", "sessionId": s0, "message": {"role": "assistant", "content": "x" * 70000}}
        resumed = {"type": "user", "sessionId": s0, "entrypoint": "cli", "message": {"role": "user", "content": "manual"}}
        pad2 = {"type": "assistant", "sessionId": s0, "message": {"role": "assistant", "content": "y" * 140000}}
        _write_jsonl(proj / f"{s0}.jsonl", sid=s0, title="Guard", extra_lines=[pad, resumed, pad2], mtime=old)
        # s1 is depth=2 but modified only 2h ago -> must be blocked even with --min-age 0!
        _write_jsonl(proj / f"{s1}.jsonl", sid=s1, forked_from=s0, title="Guard", mtime=recent)
        _write_jsonl(proj / f"{s2}.jsonl", sid=s2, forked_from=s1, title="Guard", mtime=old)
        _write_jsonl(proj / f"{s3}.jsonl", sid=s3, forked_from=s2, title="Guard", mtime=old)

        rep, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=0.0,
        )
        assert rep is not None
        by_uid = {s.uuid: s for s in rep.sessions}
        self.assertEqual(by_uid[s1].hard_block_reason, "claude_cooldown")
        self.assertFalse(by_uid[s1].selected)
        self.assertFalse(by_uid[s1].selectable_in_tui)
        self.assertNotIn(s1, {s.uuid for s in mod.build_menu_snapshot([rep], claude_scope="all").deep_targets})

        # s0 passed head+tail scan, but reverify full-file scan MUST catch mid-file entrypoint="cli" and block it!
        self.assertTrue(by_uid[s0].selected)
        approved, blocked, _ = mod.reverify_claude_before_execute(
            self.t3_home, mod.Translator("en"), [by_uid[s0]], claude_home=self.claude_home, min_age_hours=0.0,
        )
        self.assertEqual(approved, [])
        self.assertEqual(len(blocked), 1)
        self.assertIn("non-T3 entrypoint", blocked[0][1])

        # Independent circuit breaker: remove s3 head so 0 active heads match while t3-code files exist on disk
        (proj / f"{s3}.jsonl").unlink()
        with self.assertRaises(mod.ContractError):
            mod.build_claude_plan(
                self.t3_home, claude_home=self.claude_home, claude_scope="all",
                strict_circuit_breaker=True,
            )
        # Non-strict preview mode surfaces scan error without crashing
        warn_rep, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="off",
            strict_circuit_breaker=False,
        )
        assert warn_rep is not None
        self.assertIsNotNone(warn_rep.scan_error)

    def test_claude_guard_boundary_and_cooldown_toggle_match_a_fresh_scan(self) -> None:
        db = _make_empty_t3_db(self.t3_home)
        proj = self.claude_home / "projects" / "-tmp-demo-repo"
        now = time.time()
        forks = [f"55555555-0000-4000-8000-00000000000{i}" for i in range(5)]
        ages = (12.1, 6.1, 5.9, 72.0, 72.0)  # the last two are the rollback buffer and the live head
        _add_claude_thread(db, tid="t-live", title="Live", head_uid=forks[-1], attempts=forks)
        for i, (uid, age) in enumerate(zip(forks, ages)):
            _write_jsonl(proj / f"{uid}.jsonl", sid=uid, forked_from=forks[i - 1] if i else None, title="Live", mtime=now - age * 3600)
        dels = {h: f"66666666-0000-4000-8000-{int(h * 10):012d}" for h in (1.0, 6.1, 12.1)}
        for age, uid in dels.items():
            stamp = datetime.fromtimestamp(now - age * 3600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            _add_claude_thread(db, tid=f"t-del-{age}", title="Del", head_uid=uid, attempts=[uid], deleted_at=stamp)
            _write_jsonl(proj / f"{uid}.jsonl", sid=uid, title="Del", mtime=now - 72 * 3600)

        def plan(min_age: float) -> mod.ProfileReport:
            rep, _ = mod.build_claude_plan(self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=min_age)
            assert rep is not None
            return rep

        def rows(rep: mod.ProfileReport) -> dict:
            return {
                s.uuid: (s.too_recent, s.selected, s.skip_reason, s.hard_block_reason, s.selectable_in_tui)
                for s in rep.sessions if s.category != "ACTIVE"
            }

        for probe_err, off_sel, on_sel in (
            (None, {forks[0], forks[1], *dels.values()}, {forks[0], dels[12.1]}),
            ("ps failed", {forks[0], forks[1], dels[6.1], dels[12.1]}, {forks[0], dels[12.1]}),
        ):
            with self.subTest(probe_err=probe_err), \
                    mock.patch.object(mod, "_detect_live_claude_sessions", return_value=(set(), probe_err)):
                on, off = plan(mod.DEFAULT_MIN_AGE_HOURS), plan(0.0)
                want_on, want_off = rows(on), rows(off)
                self.assertEqual({s.uuid for s in off.sessions if s.selected}, off_sel)
                self.assertEqual({s.uuid for s in on.sessions if s.selected}, on_sel)
                self.assertEqual(want_off[forks[2]][3], "claude_cooldown")
                mod._reapply_reports_cooldown([on], 0.0, time.time())
                mod._reapply_reports_cooldown([off], mod.DEFAULT_MIN_AGE_HOURS, time.time())
                self.assertEqual((rows(on), rows(off)), (want_off, want_on))

    def test_probe_failure_keeps_deleted_session_whose_deletion_time_is_unknown(self) -> None:
        db = _make_empty_t3_db(self.t3_home)
        proj = self.claude_home / "projects" / "-tmp-demo-repo"
        live, gone = (f"77777777-0000-4000-8000-00000000000{i}" for i in range(2))
        old = time.time() - 72 * 3600
        _add_claude_thread(db, tid="t-live", title="Live", head_uid=live, attempts=[live])
        _add_claude_thread(db, tid="t-gone", title="Gone", head_uid=gone, attempts=[gone], deleted_at="not-a-time")
        for uid in (live, gone):
            _write_jsonl(proj / f"{uid}.jsonl", sid=uid, title="T", mtime=old)
        companion = proj / gone
        companion.mkdir()
        os.utime(companion, (old, old))

        def scan(probe_err: "str | None") -> mod.SessionRecord:
            with mock.patch.object(mod, "_detect_live_claude_sessions", return_value=(set(), probe_err)):
                rep, _ = mod.build_claude_plan(self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=0.0)
            assert rep is not None
            return next(s for s in rep.sessions if s.uuid == gone)

        blocked_rec = scan("ps failed")
        self.assertEqual((blocked_rec.hard_block_reason, blocked_rec.selected), ("claude_cooldown", False))

        # The probe can also start failing after the preview, at either of the two checks before the move.
        for probes in ([(set(), "ps failed")] * 2, [(set(), None), (set(), "ps failed")], [(set(), None)] * 2):
            with self.subTest(probes=probes):
                rec = scan(None)
                self.assertTrue(rec.selected)
                with mock.patch.object(mod, "_detect_live_claude_sessions", side_effect=probes):
                    approved, blocked, _ = mod.reverify_claude_before_execute(
                        self.t3_home, mod.Translator("en"), [rec], claude_home=self.claude_home, min_age_hours=0.0,
                    )
                probe_ok = probes[-1][1] is None
                self.assertEqual((len(approved), len(blocked)), (1, 0) if probe_ok else (0, 1))

    def test_t3_state_changed_during_reverify_needs_a_fresh_preview(self) -> None:
        proj = self.claude_home / "projects" / "-tmp-demo-repo"
        db = _make_empty_t3_db(self.t3_home)
        chain = [f"88888888-0000-4000-8000-00000000000{i}" for i in range(3)]
        gone = "88888888-0000-4000-8000-00000000000a"
        old = time.time() - 72 * 3600
        just_now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        _add_claude_thread(db, tid="t-live", title="Live", head_uid=chain[-1], attempts=chain)
        _add_claude_thread(db, tid="t-other", title="Other", head_uid="88888888-0000-4000-8000-00000000000b", attempts=[])
        _write_jsonl(proj / "88888888-0000-4000-8000-00000000000b.jsonl", sid="88888888-0000-4000-8000-00000000000b", title="O", mtime=old)
        _add_claude_thread(db, tid="t-gone", title="Gone", head_uid=gone, attempts=[gone], deleted_at="2026-01-01T00:00:00.000Z")
        for i, uid in enumerate(chain):
            _write_jsonl(proj / f"{uid}.jsonl", sid=uid, forked_from=chain[i - 1] if i else None, title="Live", mtime=old)
        _write_jsonl(proj / f"{gone}.jsonl", sid=gone, title="Gone", mtime=old)
        (proj / gone).mkdir()
        os.utime(proj / gone, (old, old))
        real_scan = mod._find_referenced_claude_companions
        pristine = db.read_bytes()
        set_deleted = "UPDATE orchestration_v2_projection_threads SET deleted_at = '{}' WHERE thread_id = '{}'"
        roll_back_head = (
            f"UPDATE orchestration_v2_projection_provider_threads SET payload_json = replace(payload_json, '{chain[2]}', '{chain[1]}')"
        )

        for has_companion in (True, False):
            if not has_companion:
                (proj / gone).rmdir()
            for sql, kept in (
                ("SELECT 1", set()),
                (set_deleted.format(just_now, "t-live"), {chain[0]}),
                (set_deleted.format("bad", "t-live"), {chain[0]}),
                (roll_back_head, {chain[0]}),
                (set_deleted.format(just_now, "t-gone"), {gone}),
                (set_deleted.format("bad", "t-gone"), {gone}),
            ):
                with self.subTest(has_companion=has_companion, sql=sql), \
                        mock.patch.object(mod, "_detect_live_claude_sessions", return_value=(set(), None)):
                    db.write_bytes(pristine)
                    rep, _ = mod.build_claude_plan(self.t3_home, claude_home=self.claude_home, claude_scope="all")
                    assert rep is not None
                    chosen = [s for s in rep.sessions if s.selected]
                    self.assertEqual({s.uuid for s in chosen}, {chain[0], gone})

                    def scan_while_t3_changes(*args: object) -> object:
                        with sqlite3.connect(db) as conn:
                            conn.execute(sql)
                        return real_scan(*args)

                    with mock.patch.object(mod, "_find_referenced_claude_companions", side_effect=scan_while_t3_changes):
                        approved, blocked, _ = mod.reverify_claude_before_execute(
                            self.t3_home, mod.Translator("en"), chosen, claude_home=self.claude_home,
                        )
                    self.assertEqual({s.uuid for s, _why in blocked}, kept)
                    self.assertEqual({s.uuid for s in approved}, {chain[0], gone} - kept)

    def test_claude_companions_trash_bundle_symlink_and_restore(self) -> None:
        db = _make_empty_t3_db(self.t3_home)
        old = time.time() - 72 * 3600
        proj = self.claude_home / "projects" / "-tmp-my-proj"

        s0 = "33333333-0000-4000-8000-000000000000"
        s1 = "33333333-0000-4000-8000-000000000001"
        s2 = "33333333-0000-4000-8000-000000000002"
        del_ref = "33333333-0000-4000-8000-00000000000a"
        del_free = "33333333-0000-4000-8000-00000000000b"
        native = "33333333-0000-4000-8000-00000000000c"

        _add_claude_thread(db, tid="t-s", title="Chain", head_uid=s2, attempts=[s0, s1, s2])
        _add_claude_thread(db, tid="t-d1", title="DelRef", head_uid=del_ref, attempts=[del_ref], deleted_at="2026-12-20T00:00:00.000Z")
        _add_claude_thread(db, tid="t-d2", title="DelFree", head_uid=del_free, attempts=[del_free], deleted_at="2026-12-20T00:00:00.000Z")

        _write_jsonl(proj / f"{s0}.jsonl", sid=s0, title="Chain", cwd="/tmp/my-proj", mtime=old)
        _write_jsonl(proj / f"{s1}.jsonl", sid=s1, forked_from=s0, title="Chain", cwd="/tmp/my-proj", mtime=old)
        _write_jsonl(proj / f"{s2}.jsonl", sid=s2, forked_from=s1, title="Chain", cwd="/tmp/my-proj", mtime=old)
        _write_jsonl(proj / f"{del_ref}.jsonl", sid=del_ref, title="DelRef", cwd="/tmp/my-proj", mtime=old)
        _write_jsonl(proj / f"{del_free}.jsonl", sid=del_free, title="DelFree", cwd="/tmp/my-proj", mtime=old)
        # Retained native transcript cites /projects/-tmp-my-proj/<del_ref>/ AND mentions unrelated scratchpad/<del_free>/
        _write_jsonl(
            proj / f"{native}.jsonl",
            sid=native,
            entrypoint="claude-desktop",
            title="Native",
            extra_lines=[
                {"type": "assistant", "content": f"Read /tmp/x/.claude/projects/-tmp-my-proj/{del_ref}/tool-results/a.txt"},
                {"type": "assistant", "content": f"Temp /tmp/scratchpad/{del_free}/notes.txt"},
            ],
            mtime=old,
        )

        # Create companion dirs for s0, del_ref, del_free (aged past the cooldown)
        for uid in (s0, del_ref, del_free):
            tr_dir = proj / uid / "tool-results"
            tr_dir.mkdir(parents=True, exist_ok=True)
            tr_file = tr_dir / "out.txt"
            tr_file.write_text("tool output", encoding="utf-8")
            se_dir = self.claude_home / "session-env" / uid
            se_dir.mkdir(parents=True, exist_ok=True)
            se_file = se_dir / "env"
            se_file.write_text("k=v", encoding="utf-8")
            fh_dir = self.claude_home / "file-history" / uid
            fh_dir.mkdir(parents=True, exist_ok=True)
            fh_file = fh_dir / "v1"
            fh_file.write_text("bak", encoding="utf-8")
            for p_age in (tr_file, tr_dir, proj / uid, se_file, se_dir, fh_file, fh_dir):
                os.utime(p_age, (old, old))

        # Execute CLI --apply --claude all -y (decoupled from --include-superseded!)
        res = subprocess.run(
            [
                sys.executable, str(SCRIPT),
                "--t3-home", str(self.t3_home), "--claude-home", str(self.claude_home),
                "--apply", "--claude", "all", "-y", "--lang", "en",
            ],
            env=self.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)

        # All 3 .jsonl files moved to Trash
        self.assertFalse((proj / f"{s0}.jsonl").exists())
        self.assertFalse((proj / f"{del_ref}.jsonl").exists())
        self.assertFalse((proj / f"{del_free}.jsonl").exists())
        # SUPERSEDED s0 companion dirs MUST remain untouched!
        self.assertTrue((proj / s0 / "tool-results" / "out.txt").exists())
        self.assertTrue((self.claude_home / "session-env" / s0 / "env").exists())
        # DELETED del_ref companion dirs MUST remain because native .jsonl cited /projects/-tmp-my-proj/<del_ref>/!
        self.assertTrue((proj / del_ref / "tool-results" / "out.txt").exists())
        # DELETED del_free companion dirs ARE moved (scratchpad path does not count as a companion ref)
        self.assertFalse((proj / del_free).exists())
        self.assertFalse((self.claude_home / "session-env" / del_free).exists())
        self.assertFalse((self.claude_home / "file-history" / del_free).exists())

        # Staging directory must NEVER be created under claude_home.parent!
        self.assertFalse((self.claude_home.parent / ".t3-clean-staging").exists())
        self.assertFalse((self.claude_home / ".t3-clean-staging").exists())

        # Trash bundle must have -claude suffix and working POSIX restore.sh
        bundles = sorted(self.trash_dir.iterdir())
        self.assertEqual(len(bundles), 1)
        self.assertTrue(bundles[0].name.endswith("-claude"))
        restore_sh = bundles[0] / "restore.sh"
        self.assertIn("cleanupPeriodDays", restore_sh.read_text(encoding="utf-8"))
        rr = subprocess.run(["/bin/sh", str(restore_sh)], capture_output=True, text=True, check=False)
        self.assertEqual(rr.returncode, 0, rr.stderr + rr.stdout)
        self.assertTrue((proj / f"{s0}.jsonl").exists())
        self.assertTrue((proj / f"{del_ref}.jsonl").exists())
        self.assertTrue((proj / f"{del_free}.jsonl").exists())
        self.assertTrue((proj / del_free / "tool-results" / "out.txt").exists())
        self.assertTrue((self.claude_home / "file-history" / del_free / "v1").exists())

        # Symlink attack: replace projects with symlink -> fail-closed exit 2
        real_proj = self.tmp / "outside_proj"
        shutil.move(str(self.claude_home / "projects"), str(real_proj))
        (self.claude_home / "projects").symlink_to(real_proj)
        res_sym = subprocess.run(
            [
                sys.executable, str(SCRIPT),
                "--t3-home", str(self.t3_home), "--claude-home", str(self.claude_home),
                "--apply", "--claude", "all", "-y", "--lang", "en",
            ],
            env=self.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(res_sym.returncode, 2, res_sym.stderr + res_sym.stdout)

    def test_claude_cli_auth_tui_pure_claude_and_auto_compat(self) -> None:
        db = _make_empty_t3_db(self.t3_home)
        old = time.time() - 72 * 3600
        proj = self.claude_home / "projects" / "-tmp-app"

        s0 = "44444444-0000-4000-8000-000000000000"
        s1 = "44444444-0000-4000-8000-000000000001"
        s2 = "44444444-0000-4000-8000-000000000002"
        d0 = "44444444-0000-4000-8000-00000000000a"
        _add_claude_thread(db, tid="t-1", title="Forked", head_uid=s2, attempts=[s0, s1, s2])
        _add_claude_thread(db, tid="t-2", title="Gone", head_uid=d0, attempts=[d0], deleted_at="2026-12-20T00:00:00.000Z")
        _write_jsonl(proj / f"{s0}.jsonl", sid=s0, title="Forked", cwd="/tmp/app", mtime=old)
        _write_jsonl(proj / f"{s1}.jsonl", sid=s1, forked_from=s0, title="Forked", cwd="/tmp/app", mtime=old)
        _write_jsonl(proj / f"{s2}.jsonl", sid=s2, forked_from=s1, title="Forked", cwd="/tmp/app", mtime=old)
        _write_jsonl(proj / f"{d0}.jsonl", sid=d0, title="Gone", cwd="/tmp/app", mtime=old)

        # (1) -n without --claude shows Claude report + exact --claude all hint, cleans nothing
        r_dry = subprocess.run(
            [sys.executable, str(SCRIPT), "--t3-home", str(self.t3_home), "--claude-home", str(self.claude_home), "-n", "--no-color", "--lang", "en"],
            env=self.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        self.assertIn("Claude Code", r_dry.stdout)
        self.assertIn("--claude all", r_dry.stdout)

        # (2) --apply WITHOUT --claude does not touch ~/.claude at all
        r_no_claude = subprocess.run(
            [sys.executable, str(SCRIPT), "--t3-home", str(self.t3_home), "--claude-home", str(self.claude_home), "--apply", "-y", "--no-color", "--lang", "en"],
            env=self.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_no_claude.returncode, 0, r_no_claude.stderr)
        self.assertTrue((proj / f"{d0}.jsonl").exists())
        self.assertTrue((proj / f"{s0}.jsonl").exists())

        # (3) TUI on pure-Claude machine: starts with Claude Code enabled (Superseded);
        #     opening Claude Scope Drawer enables Deleted alongside Superseded, showing both risk notices on Confirm!
        rc_tui, caps = base.run_pty(
            [sys.executable, str(SCRIPT), "--t3-home", str(self.t3_home), "--claude-home", str(self.claude_home), "-i", "--lang", "en"],
            env=self.env, cols=100, rows=28,
            steps=[
                (b"kk\r", "Claude Code · Scope"),  # default cursor is Clean eligible (slot 3) -> kk lands on Claude Code (slot 1)
                (b" \r", "Deleted · Superseded"),  # toggle Deleted ON and return to Home
                (b"jj\r", "Confirm Cleanup"),      # move back to Clean eligible (slot 3) and confirm
                (b"n", None),
                (b"q", None),
            ],
        )
        self.assertEqual(rc_tui, 0)
        home_txt = base.strip_ansi(caps[0])
        self.assertNotIn("Prune index", home_txt)
        self.assertIn("Superseded", home_txt)
        confirm_joined = " ".join(
            line.strip().strip("│").strip() for line in base.strip_ansi(caps[3]).splitlines() if "│" in line
        )
        self.assertIn("no longer resumable in Claude Code", confirm_joined)
        self.assertIn("restore.sh before rolling back", confirm_joined)

        # (3b) TUI custom selector launched with --claude all MUST NOT pre-select Claude superseded forks
        rc_sel, caps_sel = base.run_pty(
            [sys.executable, str(SCRIPT), "--t3-home", str(self.t3_home), "--claude-home", str(self.claude_home), "--claude", "all", "-i", "--lang", "en"],
            env=self.env, cols=100, rows=28,
            steps=[(b"j\r", "Select Sessions"), (b"q", None), (b"q", None)],
        )
        self.assertEqual(rc_sel, 0)
        sel_txt = base.strip_ansi(caps_sel[1])
        # Only the 1 deleted session (d0) is pre-selected, NOT superseded s0
        self.assertIn("Pre-selected 1", sel_txt)

        # (4) AutoSettings backwards compatibility: legacy 7-field schedule.json loads with claude="off",
        #     and unreleased bool claude=True is rejected as invalid settings!
        sched_dir = self.cfg_home / "t3-session-cleaner"
        sched_dir.mkdir(parents=True, exist_ok=True)
        legacy = {
            "mode": "daily", "time": "12:00", "every": 6,
            "ignore_cooldown": True, "superseded": True, "unknown": False, "index": True,
        }
        (sched_dir / "schedule.json").write_text(json.dumps(legacy), encoding="utf-8")
        loaded = mod.load_auto_settings(sched_dir)
        self.assertEqual(loaded.claude, "off")
        (sched_dir / "schedule.json").write_text(json.dumps({**legacy, "claude": True}), encoding="utf-8")
        with self.assertRaises(ValueError):
            mod.load_auto_settings(sched_dir)
        (sched_dir / "schedule.json").write_text(json.dumps(legacy), encoding="utf-8")

        # Running scheduled cleanup with legacy config (claude="off", even with superseded=True!) MUST NOT touch Claude!
        r_auto_off = subprocess.run(
            [sys.executable, str(SCRIPT), "--schedule", "run", "--t3-home", str(self.t3_home), "--claude-home", str(self.claude_home), "--lang", "en"],
            env=self.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_auto_off.returncode, 0, r_auto_off.stderr)
        self.assertTrue((proj / f"{d0}.jsonl").exists())
        self.assertTrue((proj / f"{s0}.jsonl").exists())

        # Enabling claude="forks" with superseded=False cleans ONLY s0 (keeps d0, s1, s2)!
        (sched_dir / "schedule.json").write_text(json.dumps({**legacy, "superseded": False, "claude": "forks"}), encoding="utf-8")
        r_auto_forks = subprocess.run(
            [sys.executable, str(SCRIPT), "--schedule", "run", "--t3-home", str(self.t3_home), "--claude-home", str(self.claude_home), "--lang", "en"],
            env=self.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_auto_forks.returncode, 0, r_auto_forks.stderr + r_auto_forks.stdout)
        self.assertTrue((proj / f"{d0}.jsonl").exists())
        self.assertFalse((proj / f"{s0}.jsonl").exists())
        self.assertTrue((proj / f"{s1}.jsonl").exists())
        self.assertTrue((proj / f"{s2}.jsonl").exists())

        # Enabling claude="deleted" cleans d0 while keeping s1 and s2
        (sched_dir / "schedule.json").write_text(json.dumps({**legacy, "superseded": False, "claude": "deleted"}), encoding="utf-8")
        r_auto_del = subprocess.run(
            [sys.executable, str(SCRIPT), "--schedule", "run", "--t3-home", str(self.t3_home), "--claude-home", str(self.claude_home), "--lang", "en"],
            env=self.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_auto_del.returncode, 0, r_auto_del.stderr + r_auto_del.stdout)
        self.assertFalse((proj / f"{d0}.jsonl").exists())
        self.assertTrue((proj / f"{s1}.jsonl").exists())
        self.assertTrue((proj / f"{s2}.jsonl").exists())

    def test_claude_long_first_line_unicode_and_nested_subagent_companion_refs(self) -> None:
        db = _make_empty_t3_db(self.t3_home)
        old = time.time() - 72 * 3600
        proj = self.claude_home / "projects" / "-tmp-long"

        # (1) First line > 64 KiB (70 KiB) with U+2028 inside JSON string must still parse forkedFrom & protect K=1!
        big_prompt = "A" * 70000 + "\u2028" + "B" * 100
        s0 = "55555555-0000-4000-8000-000000000000"
        s1 = "55555555-0000-4000-8000-000000000001"
        s2 = "55555555-0000-4000-8000-000000000002"
        _add_claude_thread(db, tid="t-big", title="BigLine", head_uid=s2, attempts=[s0, s1, s2])
        for sid, parent in ((s0, None), (s1, s0), (s2, s1)):
            p = proj / f"{sid}.jsonl"
            p.parent.mkdir(parents=True, exist_ok=True)
            rec = {
                "type": "user", "sessionId": sid, "uuid": f"10000000-0000-4000-8000-{sid[-12:]}",
                "cwd": "/tmp/long", "entrypoint": "t3-code",
                "message": {"role": "user", "content": big_prompt},
            }
            if parent:
                rec["forkedFrom"] = {"sessionId": parent, "messageUuid": f"20000000-0000-4000-8000-{parent[-12:]}"}
            p.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
            os.utime(p, (old, old))

        rep, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=24.0,
        )
        assert rep is not None
        by_uid = {s.uuid: s for s in rep.sessions}
        self.assertTrue(by_uid[s1].rollback_buffer)
        self.assertFalse(by_uid[s1].selected)
        self.assertTrue(by_uid[s0].selected)

        # (2) Active head whose first line exceeds 4 MiB limit -> corrupt_head_threads protects the whole thread!
        c0 = "55555555-0000-4000-8000-000000000010"
        c1 = "55555555-0000-4000-8000-000000000011"
        _add_claude_thread(db, tid="t-huge", title="HugeHead", head_uid=c1, attempts=[c0, c1])
        _write_jsonl(proj / f"{c0}.jsonl", sid=c0, title="HugeHead", mtime=old)
        huge_p = proj / f"{c1}.jsonl"
        huge_p.write_bytes(b'{"type":"user","entrypoint":"t3-code","x":"' + b"z" * (4 * 1024 * 1024 + 128) + b'"}\n')
        os.utime(huge_p, (old, old))
        rep_h, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=24.0,
        )
        assert rep_h is not None
        by_h = {s.uuid: s for s in rep_h.sessions}
        self.assertEqual(by_h[c0].category, "ACTIVE")
        self.assertFalse(by_h[c0].selected)

        # Restore c1 so subsequent subtests evaluate d_sub cleanly as DELETED (not protected by corrupt_head_threads).
        _write_jsonl(huge_p, sid=c1, forked_from=c0, title="HugeHead", mtime=old)

        # (3) Nested subagents/agent-1.jsonl referencing a deleted session's companion dir MUST preserve it at reverify!
        d_sub = "55555555-0000-4000-8000-000000000020"
        _add_claude_thread(db, tid="t-dsub", title="DelSub", head_uid=d_sub, attempts=[d_sub], deleted_at="2026-12-20T00:00:00.000Z")
        _write_jsonl(proj / f"{d_sub}.jsonl", sid=d_sub, title="DelSub", cwd="/tmp/long", mtime=old)
        comp_f = proj / d_sub / "tool-results" / "r.txt"
        comp_f.parent.mkdir(parents=True, exist_ok=True)
        comp_f.write_text("important", encoding="utf-8")
        for pp in (comp_f, comp_f.parent, proj / d_sub):
            os.utime(pp, (old, old))
        sub_agent_jsonl = proj / s2 / "subagents" / "agent-1.jsonl"
        sub_agent_jsonl.parent.mkdir(parents=True, exist_ok=True)
        sub_agent_jsonl.write_text(
            json.dumps({"type": "assistant", "content": f"Read /x/.claude/projects/-tmp-long/{d_sub}/tool-results/r.txt"}) + "\n",
            encoding="utf-8",
        )
        rep_sub, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=24.0,
        )
        assert rep_sub is not None
        rec_dsub = next(s for s in rep_sub.sessions if s.uuid == d_sub)
        self.assertEqual(rec_dsub.category, "DELETED")
        appr_sub, blk_sub, _ = mod.reverify_claude_before_execute(
            self.t3_home, mod.Translator("en"), [rec_dsub],
            claude_home=self.claude_home, min_age_hours=24.0,
        )
        self.assertEqual(blk_sub, [])
        self.assertEqual(len(appr_sub), 1)
        self.assertEqual(appr_sub[0].paths, [proj / f"{d_sub}.jsonl"])

        # (4) Symlink project dir causes incomplete reference scan -> conservatively keeps ALL deleted companion dirs!
        sub_agent_jsonl.unlink()
        ext_dir = self.tmp / "ext_proj"
        ext_dir.mkdir()
        (self.claude_home / "projects" / "sym-proj").symlink_to(ext_dir)
        rep_sym, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=24.0,
        )
        assert rep_sym is not None
        rec_dsub2 = next(s for s in rep_sym.sessions if s.uuid == d_sub)
        self.assertEqual(rec_dsub2.category, "DELETED")
        appr_sym, blk_sym, _ = mod.reverify_claude_before_execute(
            self.t3_home, mod.Translator("en"), [rec_dsub2],
            claude_home=self.claude_home, min_age_hours=24.0,
        )
        self.assertEqual(blk_sym, [])
        self.assertEqual(len(appr_sym), 1)
        self.assertEqual(appr_sym[0].paths, [proj / f"{d_sub}.jsonl"])

    def test_claude_probe_failure_overflow_pid_isolation_and_multi_home(self) -> None:
        from unittest import mock

        # (1) Root symlink for ~/.claude works consistently; multi-home detects default + custom homePath!
        real_claude = self.tmp / "real_claude"
        real_claude.mkdir()
        sym_claude = self.tmp / "sym_claude"
        sym_claude.symlink_to(real_claude)

        acps, agy_dels = base.make_fixture(self.t3_home, del_sizes=(2048,))
        db = self.t3_home / "userdata" / "statev2.sqlite"
        old = time.time() - 72 * 3600
        recent = time.time() - 2 * 3600
        proj = real_claude / "projects" / "-tmp-app"

        # Configure default Claude instance + custom homePath instance in settings.json -> triggers multi-home warning
        (self.t3_home / "userdata" / "settings.json").write_text(
            json.dumps({
                "providerInstances": {
                    "claudeDefault": {"driver": "claudeAgent", "enabled": True},
                    "claudeCustom": {"driver": "claudeAgent", "enabled": True, "config": {"homePath": str(self.tmp / "other_claude")}},
                }
            }),
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(sym_claude)}):
            rh, mwarn = mod.resolve_claude_home(self.t3_home)
        self.assertEqual(rh, sym_claude)
        self.assertIsNotNone(mwarn)

        # (2) Huge PID in sessions/*.json does not raise OverflowError; failed probe blocks <6h deleted sessions!
        d_recent = "66666666-0000-4000-8000-000000000001"
        _add_claude_thread(db, tid="t-drec", title="RecentDel", head_uid=d_recent, attempts=[d_recent], deleted_at="2026-12-20T00:00:00.000Z")
        _write_jsonl(proj / f"{d_recent}.jsonl", sid=d_recent, title="RecentDel", mtime=recent)
        sdir = real_claude / "sessions"
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "huge.json").write_text(json.dumps({"pid": 1 << 100, "sessionId": d_recent}), encoding="utf-8")

        self.assertFalse(mod._pid_alive(1 << 100))
        _, huge_err = mod._detect_live_claude_sessions(real_claude)
        self.assertIsNotNone(huge_err)
        res = subprocess.run(
            [sys.executable, str(SCRIPT), "--t3-home", str(self.t3_home), "--claude-home", str(real_claude), "--disable", "antigravity", "--claude", "all",
             "--apply", "-y", "--no-color", "--lang", "en"],
            env=self.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 2, res.stdout)
        self.assertIn("Claude Code live-process probe failed; none of its sessions were cleaned", res.stderr)
        self.assertTrue((proj / f"{d_recent}.jsonl").exists())
        rc, _ = base.run_pty(
            [sys.executable, str(SCRIPT), "--t3-home", str(self.t3_home), "--claude-home", str(real_claude), "--claude", "all", "--lang", "en"],
            self.env, cols=100, rows=30, steps=[(b"r", "Claude live-session probe failed (claude)"), b"q"],
        )
        self.assertEqual(rc, 0)
        (sdir / "huge.json").unlink()
        with mock.patch.object(mod, "_detect_live_claude_sessions", return_value=(set(), "ps exit 1")):
            rep, _ = mod.build_claude_plan(
                self.t3_home, claude_home=sym_claude, claude_scope="all",
                min_age_hours=0.0, tr=mod.Translator("en"),
            )
        assert rep is not None
        rec = next(s for s in rep.sessions if s.uuid == d_recent)
        self.assertEqual(rec.hard_block_reason, "claude_cooldown")
        self.assertFalse(rec.selected)
        self.assertTrue(any("probe failed" in w for w in rep.info_warnings))

        # (3) Claude exception during scheduled run does NOT break Antigravity cleanup (reports attention)
        sched_dir = self.cfg_home / "t3-session-cleaner"
        sched_dir.mkdir(parents=True, exist_ok=True)
        cfg = {
            "mode": "daily", "time": "12:00", "every": 6,
            "ignore_cooldown": True, "superseded": False, "unknown": False, "index": False, "claude": "all",
        }
        (sched_dir / "schedule.json").write_text(json.dumps(cfg), encoding="utf-8")
        with mock.patch.dict(os.environ, self.env), \
                mock.patch.object(mod, "build_claude_plan", side_effect=RuntimeError("claude boom")):
            rc = mod.run_auto_clean(self.t3_home, mod.Style(False), mod.Translator("en"), claude_home=sym_claude)
        self.assertEqual(rc, 0)
        # Antigravity deleted session WAS cleaned despite Claude error!
        self.assertFalse((acps[0] / "conversations" / f"{agy_dels[0]}.db").exists())
        last = json.loads((sched_dir / "schedule-last.json").read_text(encoding="utf-8"))
        self.assertEqual(last["state"], "attention")
        self.assertEqual(last["sessions"], 1)

        # (4) Pre-move stat guard catches file modified between reverify and os.rename!
        d_old = "66666666-0000-4000-8000-000000000002"
        _add_claude_thread(db, tid="t-dold", title="OldDel", head_uid=d_old, attempts=[d_old], deleted_at="2026-12-20T00:00:00.000Z")
        jp = _write_jsonl(proj / f"{d_old}.jsonl", sid=d_old, title="OldDel", mtime=old)
        rep2, _ = mod.build_claude_plan(
            self.t3_home, claude_home=sym_claude, claude_scope="all", min_age_hours=24.0,
        )
        assert rep2 is not None
        s_old = next(s for s in rep2.sessions if s.uuid == d_old)
        approved, blocked, exp_stats = mod.reverify_claude_before_execute(
            self.t3_home, mod.Translator("en"), [s_old], claude_home=sym_claude, min_age_hours=24.0,
        )
        self.assertEqual(len(approved), 1)
        self.assertEqual(blocked, [])
        # Mutate the file right before trash_profile_bundle moves it!
        with jp.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "user", "entrypoint": "cli"}) + "\n")
        with self.assertRaises(RuntimeError) as ctx:
            mod.trash_profile_bundle(
                approved[0].root, approved, mod.Translator("en"),
                ts="2026-12-26_000000", multi_profile=False, provider="claude",
                state_db=db, expected_stats=exp_stats,
            )
        self.assertIn("changed right before move", str(ctx.exception))
        self.assertTrue(jp.exists())

        # (5) -n --min-age 0 hint includes --min-age 0
        r_hint = subprocess.run(
            [
                sys.executable, str(SCRIPT), "--t3-home", str(self.t3_home),
                "--claude-home", str(sym_claude), "-n", "--min-age", "0", "--no-color", "--lang", "en",
            ],
            env=self.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_hint.returncode, 0, r_hint.stderr)
        self.assertIn("--min-age 0", r_hint.stdout)

    def test_claude_edge_guards_dup_chunk_live_priority_linux_proc_and_index_order(self) -> None:
        from unittest import mock

        acps, agy_dels = base.make_fixture(
            self.t3_home, del_sizes=(2048,),
            orphan_ids=("44444444-4444-4444-4444-000000000001", "44444444-4444-4444-4444-000000000002"),
        )
        db = self.t3_home / "userdata" / "statev2.sqlite"
        old = time.time() - 72 * 3600
        recent = time.time() - 2 * 3600
        proj_a = self.claude_home / "projects" / "-tmp-alpha"
        proj_b = self.claude_home / "projects" / "-tmp-beta"

        # (1) Duplicate UUID across two project dirs -> both protected (never deleted)
        dup_uid = "77777777-0000-4000-8000-000000000001"
        _add_claude_thread(db, tid="t-dup", title="Dup", head_uid=dup_uid, attempts=[dup_uid], deleted_at="2026-12-20T00:00:00.000Z")
        _write_jsonl(proj_a / f"{dup_uid}.jsonl", sid=dup_uid, title="Dup", mtime=old)
        _write_jsonl(proj_b / f"{dup_uid}.jsonl", sid=dup_uid, title="Dup", mtime=old)

        # (2) Same UUID in both live attempt and deleted thread -> live thread wins (6h floor + companion kept)
        shared_u = "77777777-0000-4000-8000-000000000010"
        live_mid = "77777777-0000-4000-8000-000000000011"
        live_hd = "77777777-0000-4000-8000-000000000012"
        _add_claude_thread(db, tid="t-live-pri", title="LivePri", head_uid=live_hd, attempts=[shared_u, live_mid, live_hd])
        _add_claude_thread(db, tid="t-del-pri", title="DelPri", head_uid=shared_u, attempts=[shared_u], deleted_at="2026-12-20T00:00:00.000Z")
        _write_jsonl(proj_a / f"{shared_u}.jsonl", sid=shared_u, title="LivePri", mtime=recent)
        _write_jsonl(proj_a / f"{live_mid}.jsonl", sid=live_mid, forked_from=shared_u, title="LivePri", mtime=old)
        _write_jsonl(proj_a / f"{live_hd}.jsonl", sid=live_hd, forked_from=live_mid, title="LivePri", mtime=old)
        shared_comp = proj_a / shared_u / "tool-results" / "keep.txt"
        shared_comp.parent.mkdir(parents=True, exist_ok=True)
        shared_comp.write_text("keep", encoding="utf-8")

        # (3) Companion ref crossing 1 MiB chunk boundary preserves companion dir
        del_chunk = "77777777-0000-4000-8000-000000000020"
        _add_claude_thread(db, tid="t-dchk", title="DelChunk", head_uid=del_chunk, attempts=[del_chunk], deleted_at="2026-12-20T00:00:00.000Z")
        _write_jsonl(proj_a / f"{del_chunk}.jsonl", sid=del_chunk, title="DelChunk", mtime=old)
        dc_file = proj_a / del_chunk / "tool-results" / "boundary.txt"
        dc_file.parent.mkdir(parents=True, exist_ok=True)
        dc_file.write_text("cross-chunk", encoding="utf-8")
        for pp in (dc_file, dc_file.parent, proj_a / del_chunk):
            os.utime(pp, (old, old))
        ref_str = f"/projects/-tmp-alpha/{del_chunk}/tool-results/boundary.txt"
        # Place ref_str right across the 1 MiB (1048576) byte boundary in live_hd
        with (proj_a / f"{live_hd}.jsonl").open("ab") as fh:
            cur_sz = fh.tell()
            pad_len = max(1, (1024 * 1024) - cur_sz - 12)
            fh.write(b'{"type":"assistant","content":"' + (b"x" * pad_len) + ref_str.encode("utf-8") + b'"}\n')
        os.utime(proj_a / f"{live_hd}.jsonl", (old, old))

        # (4) Linux /proc --session-id live detection
        del_linux = "77777777-0000-4000-8000-000000000030"
        _add_claude_thread(db, tid="t-dlin", title="DelLin", head_uid=del_linux, attempts=[del_linux], deleted_at="2026-12-20T00:00:00.000Z")
        _write_jsonl(proj_a / f"{del_linux}.jsonl", sid=del_linux, title="DelLin", mtime=old)
        fake_proc = self.tmp / "fake_proc"
        (fake_proc / str(os.getpid()) / "fd").mkdir(parents=True)
        (fake_proc / str(os.getpid()) / "cmdline").write_bytes(b"python3\x00")
        (fake_proc / "4242").mkdir(parents=True)
        (fake_proc / "4242" / "cmdline").write_bytes(
            b"/usr/local/bin/claude\x00--session-id\x00" + del_linux.encode("ascii") + b"\x00"
        )
        with mock.patch.object(mod, "platform_family", return_value="linux"), \
                mock.patch.object(mod, "_proc_root", return_value=fake_proc):
            live_ids, probe_err = mod._detect_live_claude_sessions(self.claude_home)
        self.assertIsNone(probe_err)
        self.assertIn(del_linux, live_ids)

        rep, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=0.0,
        )
        assert rep is not None
        by_uid = {s.uuid: s for s in rep.sessions}
        self.assertEqual(by_uid[dup_uid].category, "ACTIVE")
        self.assertFalse(by_uid[dup_uid].selected)
        self.assertEqual(by_uid[shared_u].category, "SUPERSEDED")
        self.assertEqual(by_uid[shared_u].hard_block_reason, "claude_cooldown")
        self.assertEqual(by_uid[shared_u].paths, [proj_a / f"{shared_u}.jsonl"])
        appr_chk, blk_chk, _ = mod.reverify_claude_before_execute(
            self.t3_home, mod.Translator("en"), [by_uid[del_chunk]],
            claude_home=self.claude_home, min_age_hours=0.0,
        )
        self.assertEqual(blk_chk, [])
        self.assertEqual(len(appr_chk), 1)
        self.assertEqual(appr_chk[0].paths, [proj_a / f"{del_chunk}.jsonl"])

        # (5) Cross-filesystem (st_dev mismatch): protected during plan AND caught as rev_claude_dev on late mount swap
        real_lstat = Path.lstat
        fake_dev_path = proj_a / f"{del_linux}.jsonl"
        calls = {"n": 0}

        def _fake_lstat_late(p: Path):
            st = real_lstat(p)
            if p == fake_dev_path:
                calls["n"] += 1
                if calls["n"] >= 3:
                    lst = list(st)
                    lst[2] = st.st_dev + 999
                    return os.stat_result(lst)
            return st

        with mock.patch.object(Path, "lstat", _fake_lstat_late):
            appr_dev, blk_dev, _ = mod.reverify_claude_before_execute(
                self.t3_home, mod.Translator("en"), [by_uid[del_linux]],
                claude_home=self.claude_home, min_age_hours=0.0,
            )
        self.assertEqual(appr_dev, [])
        self.assertEqual(len(blk_dev), 1)
        self.assertIn("filesystem", blk_dev[0][1].lower())

        # (6) --apply --claude --prune-summaries runs Antigravity + index BEFORE Claude; Claude error does not block index!
        with mock.patch.dict(os.environ, self.env), \
                mock.patch.object(mod, "reverify_claude_before_execute", side_effect=RuntimeError("claude trash fail")):
            _, agy_reps = mod.build_plan(self.t3_home, include_superseded=False, include_unknown=False, min_age_hours=0.0, skip_lsof=True)
            chosen_all = [s for r in agy_reps for s in r.sessions if s.selected] + [by_uid[del_linux]]
            out = mod._run_cleanup(
                self.t3_home, chosen_all, prune_summaries=True, skip_lsof=True,
                st=mod.Style(False), tr=mod.Translator("en"), min_age_hours=0.0, claude_home=self.claude_home,
            )
        # Antigravity session & stale summaries WERE cleaned before Claude failed!
        self.assertFalse((acps[0] / "conversations" / f"{agy_dels[0]}.db").exists())
        self.assertEqual(out.pruned_rows, 3)
        self.assertEqual(out.exit_code, 1)
        self.assertTrue((proj_a / f"{del_linux}.jsonl").exists())

    def test_claude_schedule_pin_status_mismatch_and_tui_custom_preselect(self) -> None:
        import io
        import contextlib
        from unittest import mock

        acps, _ = base.make_fixture(self.t3_home, del_sizes=(1024,))
        db = self.t3_home / "userdata" / "statev2.sqlite"
        old = time.time() - 72 * 3600
        proj = self.claude_home / "projects" / "-tmp-sched"
        s0 = "88888888-0000-4000-8000-000000000000"
        s1 = "88888888-0000-4000-8000-000000000001"
        s2 = "88888888-0000-4000-8000-000000000002"
        _add_claude_thread(db, tid="t-sc", title="Sched", head_uid=s2, attempts=[s0, s1, s2])
        _write_jsonl(proj / f"{s0}.jsonl", sid=s0, title="Sched", mtime=old)
        _write_jsonl(proj / f"{s1}.jsonl", sid=s1, forked_from=s0, title="Sched", mtime=old)
        _write_jsonl(proj / f"{s2}.jsonl", sid=s2, forked_from=s1, title="Sched", mtime=old)

        # (1) TUI custom selector default must NOT pre-select Claude SUPERSEDED (even under claude_scope="forks")
        rep_tui, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=24.0,
        )
        assert rep_tui is not None
        by_tui = {s.uuid: s for s in rep_tui.sessions}
        self.assertTrue(by_tui[s0].selectable_in_tui)
        # Deep targets under scope="forks" include s0 (depth>=2), excluding s1 (K=1 rollback buffer); under "off" empty!
        self.assertEqual([s.uuid for s in mod.build_menu_snapshot([rep_tui], claude_scope="forks").deep_targets], [s0])
        self.assertEqual(mod.build_menu_snapshot([rep_tui], claude_scope="off").deep_targets, [])

        # (2) Scheduled job pins --claude-home and warns when status is checked against another claude_home
        sched_stub_dir = self.tmp / "sched_stub"
        sched_stub_dir.mkdir()
        stub = sched_stub_dir / "stub"
        stub.write_text(
            f"#!/bin/sh\ndir={sched_stub_dir}\n"
            'case "$*" in print*) [ -e "$dir/active" ] || exit 113 ;; '
            '*is-active*) [ -e "$dir/active" ] || { echo inactive; exit 3; } ;; '
            'bootout*|*" stop "*) rm -f "$dir/active" ;; '
            'bootstrap*|*" start "*) touch "$dir/active" ;; esac\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
        fake_home = self.tmp / "fake_home"
        fake_home.mkdir()
        fake_bin = fake_home / "bin" / "t3-session-cleaner"
        fake_bin.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(SCRIPT, fake_bin)
        env2 = {**self.env, "HOME": str(fake_home), "T3_CLEAN_SCHEDULER_BIN": str(stub)}
        tr = mod.Translator("en")
        with mock.patch.dict(os.environ, env2), mock.patch.object(mod, "__file__", str(fake_bin)):
            for family in ("darwin", "linux"):
                with self.subTest(family=family), mock.patch.object(mod, "platform_family", return_value=family):
                    mod.enable_auto_clean(
                        mod.AutoSettings(claude="forks", superseded=False), self.t3_home, tr,
                        claude_home=self.claude_home,
                    )
                    job = mod.read_auto_job()
                    self.assertIn("--claude-home", job.command)
                    self.assertIn(str(self.claude_home.resolve()), job.command)
                    other_ch = self.tmp / "other_claude_home"
                    other_ch.mkdir(exist_ok=True)
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        mod.run_schedule_command("status", self.t3_home, mod.Style(False), tr, claude_home=other_ch)
                    out_txt = buf.getvalue()
                    self.assertIn("Claude Code: Forks", out_txt)
                    self.assertIn("another Claude dir", out_txt)
                    mod.disable_auto_clean()

        # (3) 74x20 PTY check: mixed env starts with Claude Code off; Space on Claude row enables it lazily,
        #     custom selector does NOT pre-select Claude SUPERSEDED, View all sessions reflects enabled providers,
        #     and Auto Clean page renders parallel Provider rows without overflow!
        rc, caps = base.run_pty(
            [
                sys.executable, str(SCRIPT), "--t3-home", str(self.t3_home),
                "--claude-home", str(self.claude_home), "--lang", "zh",
            ],
            self.env, cols=74, rows=20,
            steps=[
                (b"kk ", "● Claude Code"),  # default Clean (3) -> kk Claude (1) -> Space enables Claude!
                (b"jjj", "❯ 自定义勾选"),   # slot 1 -> 2 -> 3 -> 4 (Custom)
                (b"\r", "Space 勾选"),
                (b"\x1b", "自动清理"),
                (b"j", "❯ 查看全部会话"),
                (b"\r", "本地会话"),
                (b"\x1b", "自动清理"),
                (b"j", "❯ 自动清理"),
                (b"\r", "Claude Code"),
                b"\x1b",
                b"\x1b",
            ],
        )
        self.assertEqual(rc, 0)
        self.assertIn("○ Claude Code  未启用", base.strip_ansi(caps[0]))
        plain_custom = base.strip_ansi(caps[3])
        self.assertIn("○ 旧版", plain_custom)
        self.assertNotIn("◉ 旧版", plain_custom)
        plain_details = base.strip_ansi(caps[6])
        self.assertIn("旧版", plain_details)
        plain_auto = base.strip_ansi(caps[9].split("\x1b[H")[-1])
        self.assertIn("Claude Code", plain_auto)
        self.assertLessEqual(len(plain_auto.split("\n")), 20)

    def test_claude_round2_regressions_n2_n3_n4_n5_overlap_and_empty_home(self) -> None:
        from unittest import mock

        acps, _ = base.make_fixture(self.t3_home, del_sizes=(2048,))
        db = self.t3_home / "userdata" / "statev2.sqlite"
        old = time.time() - 72 * 3600

        # (1) N2: A & B both deleted & selected; A cites B's companion dir, A has mid-file entrypoint="cli" ->
        #     reverify MUST reject A AND preserve B's companion dir!
        long_slug = "-tmp-" + ("p" * 215)  # 220-byte slug to also verify >256-byte overlap across 1 MiB chunk!
        proj = self.claude_home / "projects" / long_slug
        del_a = "99999999-0000-4000-8000-000000000001"
        del_b = "99999999-0000-4000-8000-000000000002"
        _add_claude_thread(db, tid="t-da", title="DelA", head_uid=del_a, attempts=[del_a], deleted_at="2026-12-20T00:00:00.000Z")
        _add_claude_thread(db, tid="t-db", title="DelB", head_uid=del_b, attempts=[del_b], deleted_at="2026-12-20T00:00:00.000Z")
        b_ref = f"/projects/{long_slug}/{del_b}/tool-results/out.txt"
        _write_jsonl(proj / f"{del_b}.jsonl", sid=del_b, title="DelB", mtime=old)
        b_comp = proj / del_b / "tool-results" / "out.txt"
        b_comp.parent.mkdir(parents=True, exist_ok=True)
        b_comp.write_text("from-b", encoding="utf-8")
        for pp in (b_comp, b_comp.parent, proj / del_b):
            os.utime(pp, (old, old))
        # A has mid-file entrypoint="cli" (hidden from fast head+tail) AND cites b_ref crossing the 1 MiB chunk boundary!
        ap = _write_jsonl(proj / f"{del_a}.jsonl", sid=del_a, title="DelA", mtime=old)
        with ap.open("ab") as fh:
            fh.write(json.dumps({"type": "assistant", "content": "a" * 70000}).encode("utf-8") + b"\n")
            fh.write(json.dumps({"type": "user", "entrypoint": "cli", "content": "manual"}).encode("utf-8") + b"\n")
            cur_sz = fh.tell()
            # Put /projects/<220-byte-slug>/<uuid>/ (268 B total) 262 bytes before 1 MiB so it straddles the boundary
            # (fails overlap=256, passes overlap=1024)!
            pfx = b'{"type":"assistant","content":"'
            pad_len = max(1, (1024 * 1024) - cur_sz - len(pfx) - 262)
            fh.write(pfx + (b"x" * pad_len) + b_ref.encode("utf-8") + b'"}\n')
            fh.write(json.dumps({"type": "assistant", "content": "z" * 140000}).encode("utf-8") + b"\n")
        os.utime(ap, (old, old))

        rep, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=0.0,
        )
        assert rep is not None
        by_u = {s.uuid: s for s in rep.sessions}
        approved, blocked, _ = mod.reverify_claude_before_execute(
            self.t3_home, mod.Translator("en"), [by_u[del_a], by_u[del_b]],
            claude_home=self.claude_home, min_age_hours=0.0,
        )
        self.assertEqual([s.uuid for s, _ in blocked], [del_a])
        self.assertEqual([s.uuid for s in approved], [del_b])
        # B's companion dir MUST be kept because retained A cites it (crossing 1 MiB with a 220-byte slug)!
        self.assertEqual(approved[0].paths, [proj / f"{del_b}.jsonl"])

        # (2) N3(a): Active head with small line 1 (no forkedFrom) + >64 KiB line 2 WITH forkedFrom
        #     pointing to a deleted thread's K=1 buffer MUST protect that buffer!
        d_root = "99999999-0000-4000-8000-000000000010"
        d_mid = "99999999-0000-4000-8000-000000000011"
        a_hd = "99999999-0000-4000-8000-000000000012"
        _add_claude_thread(db, tid="t-dline2", title="DelMid", head_uid=d_mid, attempts=[d_root, d_mid], deleted_at="2026-12-20T00:00:00.000Z")
        _add_claude_thread(db, tid="t-aline2", title="ActLine2", head_uid=a_hd, attempts=[a_hd])
        _write_jsonl(proj / f"{d_root}.jsonl", sid=d_root, title="DelMid", mtime=old)
        _write_jsonl(proj / f"{d_mid}.jsonl", sid=d_mid, forked_from=d_root, title="DelMid", mtime=old)
        ahp = proj / f"{a_hd}.jsonl"
        ahp.write_text(
            json.dumps({"type": "file-history-snapshot", "entrypoint": "t3-code", "sessionId": a_hd}) + "\n"
            + json.dumps({
                "type": "user", "entrypoint": "t3-code", "sessionId": a_hd,
                "forkedFrom": {"sessionId": d_mid, "messageUuid": "11111111-1111-4111-8111-111111111111"},
                "message": {"role": "user", "content": "Q" * 70000},
            }) + "\n",
            encoding="utf-8",
        )
        os.utime(ahp, (old, old))
        rep_n3, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=0.0,
        )
        assert rep_n3 is not None
        by_n3 = {s.uuid: s for s in rep_n3.sessions}
        self.assertTrue(by_n3[d_mid].rollback_buffer)
        self.assertFalse(by_n3[d_mid].selected)

        # (3) R1: Active head with >64 KiB line 1 (no forkedFrom) + line 2 WITH forkedFrom + >200 KiB tail
        #     MUST still find mid-file forkedFrom and protect deleted thread's K=1 buffer d_mid!
        ahp.write_text(
            json.dumps({"type": "user", "entrypoint": "t3-code", "sessionId": a_hd, "content": "H" * 70000}) + "\n"
            + json.dumps({
                "type": "user", "entrypoint": "t3-code", "sessionId": a_hd,
                "forkedFrom": {"sessionId": d_mid, "messageUuid": "11111111-1111-4111-8111-111111111111"},
            }) + "\n"
            + json.dumps({"type": "assistant", "entrypoint": "t3-code", "sessionId": a_hd, "content": "T" * 200000}) + "\n",
            encoding="utf-8",
        )
        os.utime(ahp, (old, old))
        rep_r1, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=0.0,
        )
        assert rep_r1 is not None
        by_r1 = {s.uuid: s for s in rep_r1.sessions}
        self.assertTrue(by_r1[d_mid].rollback_buffer)
        self.assertFalse(by_r1[d_mid].selected)

        # (4) N3(b): Corrupt >4 MiB active head ALSO protects deleted candidates (not just same-thread attempts)
        ahp.write_bytes(b'{"type":"user","entrypoint":"t3-code","x":"' + b"z" * (4 * 1024 * 1024 + 64) + b'"}\n')
        os.utime(ahp, (old, old))
        rep_n3b, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=0.0,
        )
        assert rep_n3b is not None
        by_n3b = {s.uuid: s for s in rep_n3b.sessions}
        self.assertEqual(by_n3b[del_b].category, "ACTIVE")
        self.assertFalse(by_n3b[del_b].selected)
        # Restore ahp for subsequent sub-checks
        _write_jsonl(ahp, sid=a_hd, title="ActLine2", mtime=old)

        # (5) N4 + R2 + Flash #5: Corrupt or invalid-typed sessions/<pid>.json triggers probe_err, enforces 6h floor
        #     using max(mtime, deleted_at), and MenuSnapshot.deep_targets MUST exclude that blocked deleted session!
        self.assertIsNotNone(mod.CLAUDE_CMDLINE_UUID_RE.search(f"claude -r {del_b}"))
        d_just_del = "99999999-0000-4000-8000-000000000020"
        recent_iso = mod.dt.datetime.now(mod.dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        _add_claude_thread(db, tid="t-justdel", title="JustDel", head_uid=d_just_del, attempts=[d_just_del], deleted_at=recent_iso)
        _write_jsonl(proj / f"{d_just_del}.jsonl", sid=d_just_del, title="JustDel", mtime=old)
        sdir = self.claude_home / "sessions"
        sdir.mkdir(parents=True, exist_ok=True)
        for bad_name, bad_body in (
            ("broken.json", "{truncated"),
            ("str_pid.json", json.dumps({"pid": "123", "sessionId": del_b})),
            ("no_sid.json", json.dumps({"pid": 123})),
            ("int_sid.json", json.dumps({"pid": 123, "sessionId": 456})),
        ):
            bf = sdir / bad_name
            bf.write_text(bad_body, encoding="utf-8")
            _, perr = mod._detect_live_claude_sessions(self.claude_home)
            self.assertIsNotNone(perr, f"expected probe_err for {bad_name}")
            if bad_name == "broken.json":
                rep_n4, _ = mod.build_claude_plan(
                    self.t3_home, claude_home=self.claude_home, claude_scope="all",
                    min_age_hours=0.0, tr=mod.Translator("en"),
                )
                assert rep_n4 is not None
                by_n4 = {s.uuid: s for s in rep_n4.sessions}
                self.assertEqual(by_n4[d_just_del].hard_block_reason, "claude_cooldown")
                self.assertFalse(by_n4[d_just_del].selected)
                self.assertNotIn(d_just_del, {s.uuid for s in mod.build_menu_snapshot([rep_n4], claude_scope="all").deep_targets})
            bf.unlink()

        # (5) N5: Claude-only owner_mismatch_error must NOT disable Antigravity in MenuSnapshot!
        _, agy_reps = mod.build_plan(self.t3_home, include_superseded=False, include_unknown=False, min_age_hours=24.0, skip_lsof=True)
        rep_n4.owner_mismatch_error = "owned by root"
        snap_mixed = mod.build_menu_snapshot(agy_reps + [rep_n4], claude_scope="all")
        self.assertIsNone(snap_mixed.owner_mismatch_error)
        self.assertEqual(snap_mixed.claude_owner_mismatch_error, "owned by root")
        self.assertTrue(any(s.provider != "claude" for s in snap_mixed.std_targets))
        self.assertFalse(any(s.provider == "claude" for s in snap_mixed.std_targets))
        self.assertFalse(any(s.provider == "claude" for s in snap_mixed.deep_targets))

        # (6) Flash #6: Empty default Claude home with multi-home config still surfaces multi-home warning!
        empty_claude = self.tmp / "empty_claude"
        empty_claude.mkdir()
        (self.t3_home / "userdata" / "settings.json").write_text(
            json.dumps({
                "providerInstances": {
                    "c1": {"driver": "claudeAgent", "enabled": True},
                    "c2": {"driver": "claudeAgent", "enabled": True, "config": {"homePath": str(self.claude_home)}},
                }
            }),
            encoding="utf-8",
        )
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(empty_claude)}):
            rep_empty, _ = mod.build_claude_plan(
                self.t3_home, claude_scope="off",
                strict_circuit_breaker=False, tr=mod.Translator("en"),
            )
        self.assertIsNotNone(rep_empty)
        self.assertTrue(any("Multiple Claude" in w for w in rep_empty.info_warnings))

    def test_claude_four_state_decoupling_matrix_cli_auto_ssh_and_tui(self) -> None:
        from unittest import mock

        # Build mixed fixture: Antigravity (deleted + superseded) AND Claude (deleted + old fork + recent <6h fork)
        acps, agy_dels = base.make_fixture(self.t3_home, del_sizes=(2048,))
        db = self.t3_home / "userdata" / "statev2.sqlite"
        old = time.time() - 72 * 3600
        recent = time.time() - 2 * 3600
        agy_sup = "aaaaaaaa-1111-4111-8111-000000000099"
        conn = sqlite3.connect(db)
        live_tid = conn.execute(
            "SELECT thread_id FROM orchestration_v2_projection_threads WHERE deleted_at IS NULL LIMIT 1"
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts (thread_id, provider, payload_json) VALUES (?, ?, ?)",
            (live_tid, "antigravity", json.dumps({"nativeThreadId": agy_sup})),
        )
        conn.commit()
        conn.close()
        sup_db = acps[0] / "conversations" / f"{agy_sup}.db"
        sup_db.write_bytes(b"S" * 1024)
        os.utime(sup_db, (old, old))

        proj = self.claude_home / "projects" / "-tmp-matrix"
        c_old_fork = "bbbbbbbb-1111-4111-8111-000000000000"
        c_new_fork = "bbbbbbbb-1111-4111-8111-000000000001"
        c_buf = "bbbbbbbb-1111-4111-8111-000000000002"
        c_head = "bbbbbbbb-1111-4111-8111-000000000003"
        c_del = "bbbbbbbb-1111-4111-8111-00000000000a"
        _add_claude_thread(db, tid="t-mat-live", title="MatLive", head_uid=c_head, attempts=[c_old_fork, c_new_fork, c_buf, c_head])
        _add_claude_thread(db, tid="t-mat-del", title="MatDel", head_uid=c_del, attempts=[c_del], deleted_at="2026-12-20T00:00:00.000Z")
        _write_jsonl(proj / f"{c_old_fork}.jsonl", sid=c_old_fork, title="MatLive", mtime=old)
        _write_jsonl(proj / f"{c_new_fork}.jsonl", sid=c_new_fork, forked_from=c_old_fork, title="MatLive", mtime=recent)
        _write_jsonl(proj / f"{c_buf}.jsonl", sid=c_buf, forked_from=c_new_fork, title="MatLive", mtime=old)
        _write_jsonl(proj / f"{c_head}.jsonl", sid=c_head, forked_from=c_buf, title="MatLive", mtime=old)
        _write_jsonl(proj / f"{c_del}.jsonl", sid=c_del, title="MatDel", mtime=old)

        # (1) 4-state x Antigravity-superseded orthogonality matrix (plan & CLI -n + --min-age 0 still enforces 6h fork floor)
        for c_scope, agy_sup_flag, exp_claude_sel in (
            ("off", False, set()),
            ("off", True, set()),
            ("forks", False, {c_old_fork}),
            ("forks", True, {c_old_fork}),
            ("deleted", False, {c_del}),
            ("deleted", True, {c_del}),
            ("all", False, {c_old_fork, c_del}),
            ("all", True, {c_old_fork, c_del}),
        ):
            with self.subTest(c_scope=c_scope, agy_sup=agy_sup_flag):
                state, agy_reps = mod.build_plan(
                    self.t3_home, include_superseded=agy_sup_flag, include_unknown=False,
                    min_age_hours=0.0, skip_lsof=True,
                )
                c_rep, _ = mod.build_claude_plan(
                    self.t3_home, state=state, state_db=db, claude_home=self.claude_home,
                    claude_scope=c_scope, min_age_hours=0.0, strict_circuit_breaker=True,
                )
                assert c_rep is not None
                got_c = {s.uuid for s in c_rep.sessions if s.selected}
                self.assertEqual(got_c, exp_claude_sel)
                # c_new_fork (<6h) is NEVER selected even under --min-age 0!
                self.assertNotIn(c_new_fork, got_c)
                got_agy_sup = any(s.uuid == agy_sup and s.selected for r in agy_reps for s in r.sessions)
                self.assertEqual(got_agy_sup, agy_sup_flag)

        # (2) CLI validation: bare --claude fails (required value); --schedule + --claude forks rejected; SSH forwards --claude forks & --claude=forks
        import contextlib
        import io
        parser = mod.build_arg_parser()
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["--claude"])
        r_sched_err = subprocess.run(
            [sys.executable, str(SCRIPT), "--schedule", "status", "--claude", "forks"],
            env=self.env, capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(r_sched_err.returncode, 0)
        for ssh_argv, exp_tokens in (
            (["--ssh", "gpu-box", "--claude", "forks", "-n"], ["--claude", "forks", "-n"]),
            (["--ssh", "gpu-box", "--claude=forks", "-n"], ["--claude=forks", "-n"]),
        ):
            target, _rpy, fwd = mod._strip_ssh_argv(ssh_argv, parser)
            self.assertEqual(target, "gpu-box")
            self.assertEqual(fwd[: len(exp_tokens)], exp_tokens)

        # (3) CLI -n hints: explicit --claude forks does not nag; forks-only/deleted-only emit exact flag;
        #     owner mismatch on Antigravity suppresses Claude hint!
        r_forks_n = subprocess.run(
            [
                sys.executable, str(SCRIPT), "--t3-home", str(self.t3_home),
                "--claude-home", str(self.claude_home), "-n", "--claude", "forks", "--no-color", "--lang", "en",
            ],
            env=self.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_forks_n.returncode, 0, r_forks_n.stderr)
        self.assertIn("Claude Code · Forks", r_forks_n.stdout)
        self.assertNotIn("pass --claude", r_forks_n.stdout)
        # Verify forks-only hint, deleted-only hint, and owner-mismatch hint suppression via print_report
        state_h, agy_h = mod.build_plan(self.t3_home, include_superseded=False, include_unknown=False, min_age_hours=24.0, skip_lsof=True)
        c_rep_h, _ = mod.build_claude_plan(self.t3_home, state=state_h, state_db=db, claude_home=self.claude_home, claude_scope="off", min_age_hours=24.0)
        assert c_rep_h is not None
        args_n = parser.parse_args(["-n", "--no-color", "--lang", "en"])
        for subset_kind, exp_flag in (("SUPERSEDED", "--claude forks"), ("DELETED", "--claude deleted")):
            sub_rep = mod.ProfileReport(
                "claude", c_rep_h.profile_name, c_rep_h.root,
                [s for s in c_rep_h.sessions if s.category in ("ACTIVE", subset_kind)],
            )
            buf_h = io.StringIO()
            with contextlib.redirect_stdout(buf_h):
                mod.print_report([sub_rep], args_n, mod.Style(False), mod.Translator("en"), self.t3_home)
            self.assertIn(exp_flag, buf_h.getvalue())
        agy_h[0].owner_mismatch_error = "owned by root"
        buf_own = io.StringIO()
        with contextlib.redirect_stdout(buf_own):
            mod.print_report(agy_h + [c_rep_h], args_n, mod.Style(False), mod.Translator("en"), self.t3_home)
        self.assertNotIn("pass --claude", buf_own.getvalue())

        # (4) Auto Clean parallel Provider rows + Scope Drawer fit <= 20 rows on 74x20 in both zh & en!
        for lang in ("zh", "en"):
            tr = mod.Translator(lang)
            rc_clamp, caps_clamp = base.run_pty(
                [
                    sys.executable, str(SCRIPT), "--t3-home", str(self.t3_home),
                    "--claude-home", str(self.claude_home), "--lang", lang,
                ],
                self.env, cols=74, rows=20,
                steps=[
                    (b"jjj", tr("act_auto")),
                    (b"\r", tr("auto_claude")),
                    (b"jjjj ", "● Claude Code"),  # slot 4 = Claude Code -> Space enables
                    (b"\r", tr("drawer_title", name="Claude Code")),  # Enter opens shared Scope Drawer
                    (b" \r", tr("m_del_old")),  # toggle Deleted ON and return
                    b"\x1b",
                    b"\x1b",
                ],
            )
            self.assertEqual(rc_clamp, 0)
            for idx in range(2, 6):
                frame = base.strip_ansi(caps_clamp[idx].split("\x1b[H")[-1])
                self.assertLessEqual(len(frame.split("\n")), 20)
            # Mixed env initial home frame shows Claude Off without scanning ~/.claude at startup!
            if lang == "en":
                self.assertIn("○ Claude Code  Off", base.strip_ansi(caps_clamp[0]))

        # (5) TUI --claude forks launches with Claude enabled (Superseded), 'r' preserves user's scope,
        #     Space toggles Claude off/on cleanly, custom selector groups providers and does NOT pre-select forks,
        #     and 's' + PgDn shows active Claude head!
        rc_cyc, caps_cyc = base.run_pty(
            [
                sys.executable, str(SCRIPT), "--t3-home", str(self.t3_home),
                "--claude-home", str(self.claude_home), "--claude", "forks", "--lang", "en",
            ],
            self.env, cols=74, rows=20,
            steps=[
                (b"r", "Rescanned"),         # 'r' refresh MUST preserve Claude Superseded scope
                (b"kk ", "Off · Space"),     # Claude row -> Space turns off
                (b" ", "Superseded"),        # Space turns back on lazily
                (b"jjj\r", "Select Sessions"),  # slot 1 -> 4 (Custom)
                (b"s", "Active"),            # 's' Show active MUST include active Claude head too
                (b"\x1b[6~", c_head[:8]),    # PgDn on 20-row screen reveals active Claude head row
                b"\x1b",
                b"\x1b",
            ],
        )
        self.assertEqual(rc_cyc, 0)
        self.assertIn("Superseded", base.strip_ansi(caps_cyc[0]))
        self.assertIn("Superseded", base.strip_ansi(caps_cyc[1]))
        sel_forks = base.strip_ansi(caps_cyc[4])
        self.assertIn("── Antigravity", sel_forks)
        self.assertIn("── Claude Code", sel_forks)
        self.assertIn("○ Superseded", sel_forks)
        self.assertNotIn("◉ Superseded", sel_forks)
        # Only the 1 Antigravity deleted session (22222222) is pre-selected!
        self.assertIn("Pre-selected 1", sel_forks)
        # After pressing 's' + PgDn, active Claude head (c_head) IS shown!
        sel_with_act = base.strip_ansi(caps_cyc[6])
        self.assertTrue(any("Active" in ln and c_head[:8] in ln for ln in sel_with_act.splitlines()))

        # (5b) Disabling Claude on Home card when Clean eligible becomes empty keeps 74x20 warnings + 'r' refresh notice visible in <=20 rows!
        (acps[0] / "conversations" / f"{agy_dels[0]}.db").unlink()
        (proj / f"{c_old_fork}.jsonl").unlink()
        (proj / f"{c_new_fork}.jsonl").unlink()
        (proj / f"{c_buf}.jsonl").unlink()
        st_dir = acps[0].parent / ".t3-clean-staging"
        st_dir.mkdir(exist_ok=True)
        for i in range(4):
            (st_dir / f"leftover-{i}").mkdir()
        rc_c2, caps_c2 = base.run_pty(
            [
                sys.executable, str(SCRIPT), "--t3-home", str(self.t3_home),
                "--claude-home", str(self.claude_home), "--claude", "all", "--lang", "en",
            ],
            self.env, cols=74, rows=20,
            steps=[
                (b"kk ", "Off · Space"),
                (b"r", "Rescanned"),
                b"\x1b",
            ],
        )
        self.assertEqual(rc_c2, 0)
        refreshed_home = base.strip_ansi(caps_c2[2].split("\x1b[H")[-1])
        self.assertIn("Rescanned", refreshed_home)
        self.assertLessEqual(len(refreshed_home.split("\n")), 20)
        shutil.rmtree(st_dir)

        # (6) Worst-case 74x20 confirm page overflow guard across ALL pages (first, middle PgDn, last PgDn, PgUp),
        #     BOTH zh & en, 2-line remote identity, 195-char SSH root path, and 3-line unverified index note!
        long_root = self.tmp / ("r" * 70) / ("s" * 70)
        long_root.mkdir(parents=True, exist_ok=True)
        fake_chosen = [
            mod.SessionRecord(
                "claude", mod.CLAUDE_PROFILE_LABEL, self.claude_home,
                f"cccccccc-0000-4000-8000-{i:012d}", f"cccccccc-0000-4000-8000-{i:012d}",
                "DELETED" if i == 0 else "SUPERSEDED", "@note_super", f"Item {i}",
                [proj / f"{c_del}.jsonl"], 1024, recent, too_recent=(i == 0),
            )
            for i in range(9)
        ]
        for lang in ("zh", "en"):
            painted: List[List[str]] = []
            # 9 items across 3+ pages -> initial, pgdn (middle page), pgdn/pgdn (last page), pgup (middle page)
            keys_iter = iter(["pgdn", "pgdn", "pgdn", "pgdn", "pgup", "esc"])
            with mock.patch.object(mod, "is_remote_ssh_session", return_value=True), \
                    mock.patch.object(mod, "_remote_identity", return_value=("longusername", "very-long-remote-gpu-worker-hostname.internal.example.com")), \
                    mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                    mock.patch.object(mod, "paint_screen", side_effect=lambda lines, *a, **kw: painted.append(list(lines))), \
                    mock.patch.object(mod, "read_key", side_effect=lambda: next(keys_iter)):
                ok, _ = mod.tui_confirm_cleanup(
                    fake_chosen, prune_summaries=False, can_toggle_prune=False,
                    orphan_summary_count=3, prune_block_reason="unverified",
                    prune_unverified_reason="process probe failed with unexpected long error details " * 3,
                    min_age_hours=24.0,
                    st=mod.Style(False), tr=mod.Translator(lang), t3_home=long_root,
                )
            self.assertFalse(ok)
            for idx_f, frame in enumerate(painted):
                self.assertLessEqual(len(frame), 20, f"lang={lang} frame={idx_f} had {len(frame)} lines")
            # Middle page (frame 1) shows both ↑ + and ↓ +, last page (frame -2) reaches ↑ + with no ↓ +, constant height!
            self.assertTrue(any("↑ +" in ln for ln in painted[1]) and any("↓ +" in ln for ln in painted[1]))
            self.assertTrue(any("↑ +" in ln for ln in painted[-2]) and not any("↓ +" in ln for ln in painted[-2]))
            self.assertEqual(len({len(f) for f in painted}), 1)
        # Also verify compact_pager single-line merged marker ('↑ +…  ·  ↓ +…') when room()==2 (multi-provider + SSH + partial busy)
        cp_chosen = [
            mod.SessionRecord(
                "antigravity", "prof0001", self.t3_home,
                "aaaaaaaa-0000-4000-8000-000000000001", "aaaaaaaa-0000-4000-8000-000000000001",
                "DELETED", "@note_deleted_on:12-20", "AG Item",
                [self.t3_home / "a.db"], 1024, recent,
            ),
            *fake_chosen,
        ]
        painted_cp: List[List[str]] = []
        keys_cp = iter(["pgdn", "esc"])
        with mock.patch.object(mod, "is_remote_ssh_session", return_value=True), \
                mock.patch.object(mod, "_remote_identity", return_value=("longusername", "very-long-remote-gpu-worker-hostname.internal.example.com")), \
                mock.patch.object(mod, "_term_size", return_value=(74, 17)), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda lines, *a, **kw: painted_cp.append(list(lines))), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(keys_cp)):
            mod.tui_confirm_cleanup(
                cp_chosen, prune_summaries=True, can_toggle_prune=True,
                orphan_summary_count=3, skipped_busy_summaries=1,
                min_age_hours=24.0, st=mod.Style(False), tr=mod.Translator("en"), t3_home=long_root,
            )
        self.assertTrue(all(len(f) <= 17 for f in painted_cp))
        self.assertTrue(any("↑ +" in ln and "↓ +" in ln for ln in painted_cp[1]))

    def test_claude_perf_lazy_load_dynamic_stats_and_config_persistence(self) -> None:
        from unittest import mock

        acps, agy_dels = base.make_fixture(self.t3_home, del_sizes=(2048,))
        db = self.t3_home / "userdata" / "statev2.sqlite"
        old = time.time() - 72 * 3600
        proj = self.claude_home / "projects" / "-tmp-perf"

        # (1) On-demand unknown-node parsing: cycle H -> P -> D -> X -> D where X is NOT in T3 DB
        #     AND X's back-edge forkedFrom sits in the middle gap (>64 KiB head, >128 KiB tail)
        #     MUST still protect D as ACTIVE (no over-deletion!), AND circuit breaker still fires on unparsed t3-code files!
        u_h = "dddddddd-0000-4000-8000-000000000001"
        u_p = "dddddddd-0000-4000-8000-000000000002"
        u_d = "dddddddd-0000-4000-8000-000000000003"
        u_x = "dddddddd-0000-4000-8000-000000000004"  # intentionally absent from T3 DB!
        u_native = "dddddddd-0000-4000-8000-000000000005"
        _add_claude_thread(db, tid="t-cyc", title="CycleUnknown", head_uid=u_h, attempts=[u_h, u_p, u_d])
        _write_jsonl(proj / f"{u_h}.jsonl", sid=u_h, forked_from=u_p, title="CycleUnknown", mtime=old)
        _write_jsonl(proj / f"{u_p}.jsonl", sid=u_p, forked_from=u_d, title="CycleUnknown", mtime=old)
        _write_jsonl(proj / f"{u_d}.jsonl", sid=u_d, forked_from=u_x, title="CycleUnknown", mtime=old)
        # Put X's back-edge forkedFrom to D strictly inside the unread middle gap (70 KiB head, 140 KiB tail)
        xp = proj / f"{u_x}.jsonl"
        xp.parent.mkdir(parents=True, exist_ok=True)
        xp.write_text(
            json.dumps({"type": "user", "entrypoint": "t3-code", "sessionId": u_x, "content": "H" * 70000}) + "\n"
            + json.dumps({
                "type": "user", "entrypoint": "t3-code", "sessionId": u_x,
                "forkedFrom": {"sessionId": u_d, "messageUuid": "11111111-1111-4111-8111-111111111111"},
            }) + "\n"
            + json.dumps({"type": "assistant", "entrypoint": "t3-code", "sessionId": u_x, "content": "T" * 140000}) + "\n",
            encoding="utf-8",
        )
        os.utime(xp, (old, old))
        _write_jsonl(proj / f"{u_native}.jsonl", sid=u_native, entrypoint="claude-desktop", title="NativeSkip", mtime=old)

        read_calls: List[Path] = []
        orig_read_meta = mod._read_claude_jsonl_meta

        def _track_read_meta(p: Path):
            read_calls.append(p)
            return orig_read_meta(p)

        with mock.patch.object(mod, "_read_claude_jsonl_meta", side_effect=_track_read_meta):
            rep_cyc, _ = mod.build_claude_plan(
                self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=0.0,
            )
        assert rep_cyc is not None
        by_cyc = {s.uuid: s for s in rep_cyc.sessions}
        self.assertEqual(by_cyc[u_d].category, "ACTIVE")
        self.assertFalse(by_cyc[u_d].selected)
        # Native unrelated file was NOT parsed upfront, while unknown cycle node u_x WAS parsed on demand!
        self.assertIn(proj / f"{u_x}.jsonl", read_calls)
        self.assertNotIn(proj / f"{u_native}.jsonl", read_calls)

        # Circuit breaker with 0 matched heads must still parse unknown t3-code files on disk and trip!
        t3_cb = self.tmp / "t3_cb"
        db_cb = _make_empty_t3_db(t3_cb)
        missing_hd = "dddddddd-0000-4000-8000-000000000099"
        _add_claude_thread(db_cb, tid="t-cb", title="MissingHead", head_uid=missing_hd, attempts=[missing_hd])
        with self.assertRaises(mod.ContractError) as cb_ctx:
            mod.build_claude_plan(
                t3_cb, claude_home=self.claude_home, claude_scope="all",
                min_age_hours=0.0, strict_circuit_breaker=True,
            )
        self.assertIn("circuit breaker", str(cb_ctx.exception).lower())

        # (2) Chunked b'"forkedFrom"' pre-check in _scan_claude_jsonl_fork_parents:
        #     straddling 1 MiB boundary, absent token, corrupt JSON, multi-parent, and OSError.
        f_bound = self.tmp / "bound.jsonl"
        tok_prefix = b'{"type":"user","pad":"'
        tok_mid = b'","forkedFrom":{"sessionId":"' + u_p.encode("ascii") + b'"}}\n'
        pad_n = (1024 * 1024) - len(tok_prefix) - 5 - 2
        f_bound.write_bytes(tok_prefix + (b"a" * pad_n) + tok_mid)
        self.assertEqual(mod._scan_claude_jsonl_fork_parents(f_bound), ({u_p}, False))

        f_none = self.tmp / "none.jsonl"
        f_none.write_bytes(b'{"type":"user","x":"' + (b"b" * (1024 * 1024 + 100)) + b'"}\n')
        self.assertEqual(mod._scan_claude_jsonl_fork_parents(f_none), (set(), False))

        f_corrupt = self.tmp / "corrupt.jsonl"
        f_corrupt.write_bytes(b'{"forkedFrom": broken\n')
        self.assertEqual(mod._scan_claude_jsonl_fork_parents(f_corrupt)[1], True)

        f_multi = self.tmp / "multi.jsonl"
        f_multi.write_text(
            json.dumps({"forkedFrom": {"sessionId": u_p}}) + "\n"
            + json.dumps({"forkedFrom": {"sessionId": u_d}}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(mod._scan_claude_jsonl_fork_parents(f_multi)[1], True)
        self.assertEqual(mod._scan_claude_jsonl_fork_parents(self.tmp / "does_not_exist.jsonl")[1], True)

        # (3) Preview with real DELETED companion dirs MUST NOT invoke _find_referenced_claude_companions;
        #     reverify protects a deleted companion dir cited by a verified SUPERSEDED fork in the same batch,
        #     catches JSONL edits even when a companion dir has a newer mtime, AND rejects post-preview path expansion!
        f_old = "f01df01d-0000-4000-8000-000000000010"
        f_buf = "dddddddd-0000-4000-8000-000000000011"
        f_hd = "dddddddd-0000-4000-8000-000000000012"
        d_cited = "de1c17ed-0000-4000-8000-00000000001a"
        _add_claude_thread(db, tid="t-sup-ref", title="SupRef", head_uid=f_hd, attempts=[f_old, f_buf, f_hd])
        _add_claude_thread(db, tid="t-del-cited", title="DelCited", head_uid=d_cited, attempts=[d_cited], deleted_at="2026-12-20T00:00:00.000Z")
        _write_jsonl(
            proj / f"{f_old}.jsonl", sid=f_old, title="SupRef",
            extra_lines=[{"type": "assistant", "content": f"Read /tmp/x/.claude/projects/-tmp-perf/{d_cited}/tool-results/z.txt"}],
            mtime=old,
        )
        _write_jsonl(proj / f"{f_buf}.jsonl", sid=f_buf, forked_from=f_old, title="SupRef", mtime=old)
        _write_jsonl(proj / f"{f_hd}.jsonl", sid=f_hd, forked_from=f_buf, title="SupRef", mtime=old)
        d_cited_jp = _write_jsonl(proj / f"{d_cited}.jsonl", sid=d_cited, title="DelCited", mtime=old)
        dc_f = proj / d_cited / "tool-results" / "z.txt"
        dc_f.parent.mkdir(parents=True, exist_ok=True)
        dc_f.write_text("from-superseded-ref", encoding="utf-8")
        comp_newer = old + 300
        for pp in (dc_f, dc_f.parent, proj / d_cited):
            os.utime(pp, (comp_newer, comp_newer))

        with mock.patch.object(mod, "_find_referenced_claude_companions", side_effect=AssertionError("preview must not scan companions")):
            rep_all, _ = mod.build_claude_plan(
                self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=0.0,
            )
        assert rep_all is not None
        by_all = {s.uuid: s for s in rep_all.sessions}
        # Test TOCTOU: edit JSONL after preview with mtime between old and comp_newer -> MUST be rejected as rev_modified!
        orig_bytes = d_cited_jp.read_bytes()
        d_cited_jp.write_bytes(orig_bytes + json.dumps({"type": "assistant", "entrypoint": "t3-code", "content": "edit"}).encode("utf-8") + b"\n")
        os.utime(d_cited_jp, (old + 100, old + 100))
        appr_mod, blk_mod, _ = mod.reverify_claude_before_execute(
            self.t3_home, mod.Translator("en"), [by_all[d_cited]],
            claude_home=self.claude_home, min_age_hours=0.0,
        )
        self.assertEqual(appr_mod, [])
        self.assertEqual(len(blk_mod), 1)
        self.assertIn("modified after preview", blk_mod[0][1].lower())
        # Restore exact bytes/mtime and re-plan cleanly for batch companion check & path-expansion guard
        d_cited_jp.write_bytes(orig_bytes)
        os.utime(d_cited_jp, (old, old))
        rep_all, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=0.0,
        )
        assert rep_all is not None
        by_all = {s.uuid: s for s in rep_all.sessions}
        # New companion dir created AFTER preview MUST NOT expand cleaned paths (rejected as rev_modified)
        late_env = self.claude_home / "session-env" / d_cited
        late_env.mkdir(parents=True, exist_ok=True)
        (late_env / "env").write_text("late=1", encoding="utf-8")
        for pp in (late_env / "env", late_env):
            os.utime(pp, (old, old))
        appr_exp, blk_exp, _ = mod.reverify_claude_before_execute(
            self.t3_home, mod.Translator("en"), [by_all[d_cited]],
            claude_home=self.claude_home, min_age_hours=0.0,
        )
        self.assertEqual(appr_exp, [])
        self.assertEqual(len(blk_exp), 1)
        self.assertIn("modified after preview", blk_exp[0][1].lower())
        shutil.rmtree(late_env)

        # Dual-thread shared corrupt ancestor: regardless of which thread visits corrupt X first, D is protected!
        sh_x = "cccccccc-0000-4000-8000-000000000090"
        sh_d = "cccccccc-0000-4000-8000-000000000091"
        sh_p = "cccccccc-0000-4000-8000-000000000092"
        sh_h1 = "cccccccc-0000-4000-8000-000000000093"
        sh_h2 = "cccccccc-0000-4000-8000-000000000094"
        t3_sh = self.tmp / "t3_shared_corrupt"
        db_sh = _make_empty_t3_db(t3_sh)
        _add_claude_thread(db_sh, tid="t-a-first", title="First", head_uid=sh_h1, attempts=[sh_h1])
        _add_claude_thread(db_sh, tid="t-b-second", title="Second", head_uid=sh_h2, attempts=[sh_d, sh_p, sh_h2])
        proj_sh = self.tmp / "claude_shared_corrupt" / "projects" / "-tmp-sh"
        _write_jsonl(proj_sh / f"{sh_h1}.jsonl", sid=sh_h1, forked_from=sh_x, title="First", mtime=old)
        _write_jsonl(proj_sh / f"{sh_h2}.jsonl", sid=sh_h2, forked_from=sh_p, title="Second", mtime=old)
        _write_jsonl(proj_sh / f"{sh_p}.jsonl", sid=sh_p, forked_from=sh_d, title="Second", mtime=old)
        _write_jsonl(proj_sh / f"{sh_d}.jsonl", sid=sh_d, forked_from=sh_x, title="Second", mtime=old)
        sx = proj_sh / f"{sh_x}.jsonl"
        sx.parent.mkdir(parents=True, exist_ok=True)
        sx.write_bytes(
            json.dumps({"type": "user", "entrypoint": "t3-code", "sessionId": sh_x, "content": "H" * 70000}).encode("utf-8") + b"\n"
            + b'{"forkedFrom": corrupt\n'
            + json.dumps({"type": "assistant", "entrypoint": "t3-code", "sessionId": sh_x, "content": "T" * 140000}).encode("utf-8") + b"\n"
        )
        os.utime(sx, (old, old))
        rep_sh, _ = mod.build_claude_plan(
            t3_sh, claude_home=self.tmp / "claude_shared_corrupt", claude_scope="all", min_age_hours=0.0,
        )
        assert rep_sh is not None
        by_sh = {s.uuid: s for s in rep_sh.sessions}
        self.assertEqual(by_sh[sh_d].category, "ACTIVE")
        self.assertFalse(by_sh[sh_d].selected)

        appr_pair, blk_pair, _ = mod.reverify_claude_before_execute(
            self.t3_home, mod.Translator("en"), [by_all[f_old], by_all[d_cited]],
            claude_home=self.claude_home, min_age_hours=0.0,
        )
        self.assertEqual(blk_pair, [])
        appr_by_u = {s.uuid: s for s in appr_pair}
        self.assertEqual(appr_by_u[d_cited].paths, [d_cited_jp])

        # (4) Dynamic MenuSnapshot scoping (sessions, totals, warnings, staging, owner_mismatch) + tui_view_all_sessions
        _, agy_reps = mod.build_plan(
            self.t3_home, include_superseded=False, include_unknown=False, min_age_hours=24.0, skip_lsof=True,
        )
        agy_bytes = sum(s.size_bytes for r in agy_reps for s in r.sessions)
        agy_cnt = sum(len(r.sessions) for r in agy_reps)
        rep_noisy = mod.ProfileReport(
            "claude", rep_all.profile_name, rep_all.root, list(rep_all.sessions),
            staging_leftovers=[self.claude_home / ".t3-clean-staging" / "x"],
            staging_error="staging err",
            scan_error="scan err",
            info_warnings=["multi home warn"],
        )
        snap_off = mod.build_menu_snapshot(agy_reps + [rep_noisy], claude_scope="off", has_claude_hint=True)
        snap_forks = mod.build_menu_snapshot(agy_reps + [rep_all], claude_scope="forks", has_claude_hint=True)
        snap_del = mod.build_menu_snapshot(agy_reps + [rep_all], claude_scope="deleted", has_claude_hint=True)
        snap_all = mod.build_menu_snapshot(agy_reps + [rep_all], claude_scope="all", has_claude_hint=True)
        self.assertEqual(snap_off.total_bytes, agy_bytes)
        self.assertEqual(len(snap_off.all_sessions), agy_cnt)
        self.assertEqual(snap_off.staging_leftovers, [])
        self.assertEqual(snap_off.staging_errors, [])
        self.assertEqual(snap_off.claude_scan_errors, [])
        self.assertEqual(snap_off.claude_warnings, [])
        self.assertFalse(any(s.provider == "claude" for s in snap_off.all_sessions))
        self.assertTrue(any(s.uuid == f_old for s in snap_forks.all_sessions))
        self.assertFalse(any(s.uuid == d_cited for s in snap_forks.all_sessions))
        self.assertTrue(any(s.uuid == d_cited for s in snap_del.all_sessions))
        self.assertFalse(any(s.uuid == f_old for s in snap_del.all_sessions))
        self.assertTrue(any(s.uuid == f_old for s in snap_all.all_sessions) and any(s.uuid == d_cited for s in snap_all.all_sessions))
        self.assertGreater(snap_all.total_bytes, snap_forks.total_bytes)
        self.assertGreater(snap_forks.total_bytes, snap_off.total_bytes)
        # Owner mismatch excludes Claude sessions even when scope="forks", while showing warning
        rep_own = mod.ProfileReport(
            "claude", rep_all.profile_name, rep_all.root, list(rep_all.sessions),
            owner_mismatch_error="owned by root",
        )
        snap_own = mod.build_menu_snapshot(agy_reps + [rep_own], claude_scope="forks", has_claude_hint=True)
        self.assertEqual(snap_own.total_bytes, agy_bytes)
        self.assertEqual(snap_own.claude_owner_mismatch_error, "owned by root")
        # tui_view_all_sessions respects snap scoping (excludes d_cited under forks, excludes all Claude under off)
        for test_snap, must_have, must_not_have in (
            (snap_off, [], [f_old[:8], d_cited[:8]]),
            (snap_forks, [f_old[:8]], [d_cited[:8]]),
        ):
            det_frames: List[str] = []
            with mock.patch.object(mod, "_term_size", return_value=(100, 28)), \
                    mock.patch.object(mod, "paint_screen", side_effect=lambda lines, *a, **kw: det_frames.append("\n".join(lines))), \
                    mock.patch.object(mod, "read_key", return_value="esc"):
                mod.tui_view_all_sessions(agy_reps + [rep_all], mod.Style(False), mod.Translator("en"), test_snap)
            joined = base.strip_ansi("\n".join(det_frames))
            for tok in must_have:
                self.assertIn(tok, joined)
            for tok in must_not_have:
                self.assertNotIn(tok, joined)

        # (5) Pure Antigravity + failed outbox UUID MUST NOT trigger Claude UI; saved tui_claude="all" on pure-Agy DB
        #     makes 0 Claude scans and does NOT overwrite config.json!
        t3_pure_agy = self.tmp / "t3_pure_agy"
        base.make_fixture(t3_pure_agy, del_sizes=(1024,))
        conn_pa = sqlite3.connect(t3_pure_agy / "userdata" / "statev2.sqlite")
        conn_pa.execute(
            "INSERT INTO orchestration_v2_effect_outbox (thread_id, status, payload_json) VALUES (?, ?, ?)",
            ("t-outbox", "failed", json.dumps({"someId": "eeeeeeee-0000-4000-8000-000000000001"})),
        )
        conn_pa.commit()
        conn_pa.close()
        st_pa, _ = mod.build_plan(t3_pure_agy, include_superseded=False, include_unknown=False, min_age_hours=24.0, skip_lsof=True)
        self.assertFalse(mod._state_has_claude(st_pa))

        cfg_file = mod.config_file_path()
        mod.save_tui_claude_scope("all")
        pa_scans = {"n": 0}
        pa_frames: List[str] = []
        pa_keys = iter(["r", "c", "esc"])
        with mock.patch.object(mod, "_scan_claude_disk", side_effect=lambda *a, **kw: pa_scans.__setitem__("n", pa_scans["n"] + 1)), \
                mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(mod, "_term_size", return_value=(100, 28)), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda lines, *a, **kw: pa_frames.append("\n".join(lines))), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(pa_keys)):
            rc_pa = mod.main(["--t3-home", str(t3_pure_agy), "-i", "--lang", "en"])
        self.assertEqual(rc_pa, 0)
        self.assertEqual(pa_scans["n"], 0)
        self.assertNotIn("Claude scope", base.strip_ansi("\n".join(pa_frames)))
        self.assertEqual(mod.load_saved_tui_claude_scope(), "all")

        # (6) config.json locking/merge/corrupt/RecursionError + SSH end-to-end isolation + CLI --apply isolation
        cfg_file.unlink()
        mod.save_lang("zh")
        mod.save_tui_claude_scope("forks")
        mod.save_lang("en")
        self.assertEqual(json.loads(cfg_file.read_text(encoding="utf-8")), {"lang": "en", "tui_claude": "forks"})
        cfg_file.write_text('{"tui_claude": "bogus", "lang": "zh"}\n', encoding="utf-8")
        self.assertIsNone(mod.load_saved_tui_claude_scope())
        self.assertEqual(mod.load_saved_lang(), "zh")
        cfg_file.write_text("[" * 5000 + "]" * 5000, encoding="utf-8")
        self.assertEqual(mod._load_config_dict(), {})

        # CLI --apply (without --lang too!) ignores saved tui_claude="all"
        cfg_file.write_text('{"tui_claude": "all", "lang": "en"}\n', encoding="utf-8")
        r_cli_ign = subprocess.run(
            [sys.executable, str(SCRIPT), "--t3-home", str(self.t3_home), "--claude-home", str(self.claude_home), "--apply", "-y"],
            env=self.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_cli_ign.returncode, 0, r_cli_ign.stderr)
        self.assertTrue((proj / f"{f_old}.jsonl").exists())
        self.assertTrue((proj / f"{d_cited}.jsonl").exists())

        # End-to-end SSH TUI: toggling Claude under _REMOTE_SSH_ACTIVE=True never reads/writes config.json and shows transient notice!
        ssh_keys = iter(["k", "k", "space", "esc"])
        ssh_frames: List[str] = []
        with mock.patch.object(mod, "_REMOTE_SSH_ACTIVE", True), \
                mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(mod, "_term_size", return_value=(100, 28)), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda lines, *a, **kw: ssh_frames.append("\n".join(lines))), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(ssh_keys)):
            rc_ssh_tui = mod.main(["--t3-home", str(self.t3_home), "-i", "--lang", "en"])
        self.assertEqual(rc_ssh_tui, 0)
        # Started at 'Off' (did NOT load saved "all"), toggled on with Space, showed remote notice, and left config.json untouched!
        self.assertIn("○ Claude Code  Off", base.strip_ansi(ssh_frames[0]))
        self.assertIn("● Claude Code", base.strip_ansi(ssh_frames[-1]))
        self.assertIn("this run only", base.strip_ansi(ssh_frames[-1]))
        self.assertEqual(json.loads(cfg_file.read_text(encoding="utf-8"))["tui_claude"], "all")

        # (7) Per-key scan count assertions (NO --claude-home -> exercises lazy Space scan & disable drop!):
        #     startup=0, r=0, k/k to Claude=0, Space(enable)=1, Enter/Space/Enter(drawer scope)=1, Space(disable)=1, r(at off)=1, Space(re-enable)=2!
        cfg_file.unlink()
        scan_hits = {"n": 0}
        scan_before_key: List[int] = []
        stages_painted: List[str] = []
        flush_calls = {"n": 0}
        orig_scan = mod._scan_claude_disk

        def _count_scan(*a, **kw):
            scan_hits["n"] += 1
            return orig_scan(*a, **kw)

        key_seq = ["r", "k", "k", "space", "enter", "space", "enter", "space", "r", "space", "esc"]
        key_it = iter(key_seq)

        def _next_key() -> str:
            scan_before_key.append(scan_hits["n"])
            return next(key_it)

        with mock.patch.object(mod, "_scan_claude_disk", side_effect=_count_scan), \
                mock.patch.object(mod, "_flush_tty_input", side_effect=lambda: flush_calls.__setitem__("n", flush_calls["n"] + 1)), \
                mock.patch.object(mod, "tui_paint_progress", side_effect=lambda msg, **kw: stages_painted.append(msg)), \
                mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(mod, "_term_size", return_value=(100, 28)), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda lines, stage="": stages_painted.append(stage) if stage else None), \
                mock.patch.object(mod, "read_key", side_effect=_next_key):
            rc_lazy = mod.main(["--t3-home", str(self.t3_home), "-i", "--lang", "en"])
        self.assertEqual(rc_lazy, 0)
        self.assertEqual(scan_before_key, [0, 0, 0, 0, 1, 1, 1, 1, 1, 1, 2])
        self.assertIn("Scanning Claude Code sessions…", stages_painted)
        self.assertGreaterEqual(flush_calls["n"], 4)
        saved_p = mod.load_saved_tui_providers()
        self.assertTrue(saved_p["claude"].enabled)
        self.assertEqual(saved_p["claude"].scopes, {"deleted", "superseded"})

        # (8) Explicit --claude deleted launches with Deleted scope, AND editing inside that session does NOT overwrite config.json!
        one_frames: List[str] = []
        keys_one = iter(["k", "k", "enter", "j", "space", "enter", "esc"])
        with mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(mod, "_term_size", return_value=(100, 28)), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda lines, *a, **kw: one_frames.append("\n".join(lines))), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(keys_one)):
            rc_one = mod.main([
                "--t3-home", str(self.t3_home), "--claude", "deleted", "-i", "--lang", "en",
            ])
        self.assertEqual(rc_one, 0)
        self.assertIn("● Claude Code", base.strip_ansi(one_frames[0]))
        self.assertIn("Deleted · Superseded", base.strip_ansi(one_frames[-1]))
        self.assertEqual(mod.load_saved_tui_providers()["claude"].scopes, {"deleted", "superseded"})

        # (9) Unresolvable ~nonexistent homePath in settings.json MUST NOT crash TUI on lazy load!
        cfg_file.unlink()
        (self.t3_home / "userdata" / "settings.json").write_text(
            json.dumps({
                "providerInstances": {
                    "bad": {"driver": "claudeAgent", "enabled": True, "config": {"homePath": "~nonexistent_t3_user_xyz/c"}},
                }
            }),
            encoding="utf-8",
        )
        bad_frames: List[str] = []
        keys_bad = iter(["k", "k", "space", "space", "esc"])
        with mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(mod, "_term_size", return_value=(100, 28)), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda lines, *a, **kw: bad_frames.append("\n".join(lines))), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(keys_bad)):
            rc_bad = mod.main(["--t3-home", str(self.t3_home), "-i", "--lang", "en"])
        self.assertEqual(rc_bad, 0)
        self.assertTrue(any("Scanning Claude Code sessions…" in base.strip_ansi(f) for f in bad_frames))
        self.assertTrue(any("Claude scan failed" in base.strip_ansi(f) for f in bad_frames))
        self.assertIn("○ Claude Code  Off · Space to enable", base.strip_ansi(bad_frames[-1]))
        # Also verify startup-time fallback in main() when saved tui_providers already enables Claude and homePath is unresolvable!
        cfg_file.unlink()
        mod.save_tui_claude_scope("forks")
        bad_start_frames: List[str] = []
        with mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(mod, "_term_size", return_value=(100, 28)), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda lines, *a, **kw: bad_start_frames.append("\n".join(lines))), \
                mock.patch.object(mod, "read_key", return_value="esc"):
            rc_bad_start = mod.main(["--t3-home", str(self.t3_home), "-i", "--lang", "en"])
        self.assertEqual(rc_bad_start, 0)
        self.assertIn("Claude scan failed", base.strip_ansi(bad_start_frames[0]))
        (self.t3_home / "userdata" / "settings.json").unlink()

        # (10) Next PTY run without --claude restores legacy saved tui_claude="deleted" and Space toggles it off into tui_providers!
        cfg_file.unlink()
        mod.save_tui_claude_scope("deleted")
        rc_restore, caps_restore = base.run_pty(
            [
                sys.executable, str(SCRIPT), "--t3-home", str(self.t3_home),
                "--claude-home", str(self.claude_home), "-i", "--lang", "en",
            ],
            env=self.env, cols=100, rows=28,
            steps=[(b"kk ", "Off · Space to enable"), (b"q", None)],
        )
        self.assertEqual(rc_restore, 0)
        self.assertIn("● Claude Code", base.strip_ansi(caps_restore[0]))
        self.assertFalse(mod.load_saved_tui_providers()["claude"].enabled)

    def test_claude_rollback_buffer_protected_b_toggle_and_chain_guard(self) -> None:
        import contextlib
        import io
        from unittest import mock

        db = _make_empty_t3_db(self.t3_home)
        old = time.time() - 72 * 3600
        recent = time.time() - 2 * 3600
        proj = self.claude_home / "projects" / "-tmp-bufux"

        # 4-gen live chain: s0 -> s1 -> s2 (SUPERSEDED buffer) -> s3 (ACTIVE head)
        s0 = "e0000000-0000-4000-8000-000000000000"
        s1 = "e1111111-0000-4000-8000-000000000001"
        s2 = "e2222222-0000-4000-8000-000000000002"
        s3 = "e3333333-0000-4000-8000-000000000003"
        # Cross-thread shared ancestor: deleted d0 -> d1 (DELETED buffer, shared by live branch b_hd)
        d0 = "ed000000-0000-4000-8000-000000000000"
        d1 = "ed111111-0000-4000-8000-000000000001"
        b_hd = "eb222222-0000-4000-8000-000000000002"
        # Second live chain whose buffer is <6h (blocked by fixed 6h guard even under 'b')
        y0 = "ef000000-0000-4000-8000-000000000000"
        y1 = "ef111111-0000-4000-8000-000000000001"
        y2 = "ef222222-0000-4000-8000-000000000002"

        _add_claude_thread(db, tid="t-chain", title="Chain", head_uid=s3, attempts=[s0, s1, s2, s3])
        _add_claude_thread(db, tid="t-delbr", title="DelBranch", head_uid=d1, attempts=[d0, d1], deleted_at="2026-12-20T00:00:00.000Z")
        _add_claude_thread(db, tid="t-livebr", title="LiveBranch", head_uid=b_hd, attempts=[b_hd])
        _add_claude_thread(db, tid="t-young", title="YoungBuf", head_uid=y2, attempts=[y0, y1, y2])

        _write_jsonl(proj / f"{s0}.jsonl", sid=s0, title="Chain", mtime=old)
        _write_jsonl(proj / f"{s1}.jsonl", sid=s1, forked_from=s0, title="Chain", mtime=old)
        _write_jsonl(proj / f"{s2}.jsonl", sid=s2, forked_from=s1, title="Chain", mtime=old)
        _write_jsonl(proj / f"{s3}.jsonl", sid=s3, forked_from=s2, title="Chain", mtime=old)
        _write_jsonl(proj / f"{d0}.jsonl", sid=d0, title="DelBranch", mtime=old)
        _write_jsonl(proj / f"{d1}.jsonl", sid=d1, forked_from=d0, title="DelBranch", mtime=old)
        _write_jsonl(proj / f"{b_hd}.jsonl", sid=b_hd, forked_from=d1, title="LiveBranch", mtime=old)
        _write_jsonl(proj / f"{y0}.jsonl", sid=y0, title="YoungBuf", mtime=old)
        _write_jsonl(proj / f"{y1}.jsonl", sid=y1, forked_from=y0, title="YoungBuf", mtime=recent)
        _write_jsonl(proj / f"{y2}.jsonl", sid=y2, forked_from=y1, title="YoungBuf", mtime=recent)

        # (1) MenuSnapshot: both SUPERSEDED and DELETED buffers count under active (Protected), NOT superseded/del_old/del_locked
        rep, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=24.0,
        )
        assert rep is not None
        by_u = {s.uuid: s for s in rep.sessions}
        self.assertTrue(by_u[s2].rollback_buffer and by_u[s2].is_protected)
        self.assertTrue(by_u[d1].rollback_buffer and by_u[d1].is_protected)
        self.assertTrue(by_u[y1].rollback_buffer and by_u[y1].hard_block_reason == "claude_cooldown")
        # Badge is Buffer/cyan even if locked
        self.assertEqual(mod.session_badge(by_u[s2], mod.Translator("en")), ("Buffer", "cyan"))
        self.assertEqual(mod.session_badge(by_u[d1], mod.Translator("zh")), ("缓冲", "cyan"))
        by_u[s2].locked = True
        self.assertEqual(mod.session_badge(by_u[s2], mod.Translator("en")), ("Buffer", "cyan"))
        snap_all = mod.build_menu_snapshot([rep], claude_scope="all", has_claude_hint=True)
        self.assertIn(s2, {s.uuid for s in snap_all.active})
        self.assertIn(d1, {s.uuid for s in snap_all.active})
        self.assertNotIn(s2, {s.uuid for s in snap_all.superseded})
        self.assertNotIn(s2, {s.uuid for s in snap_all.del_locked})
        self.assertNotIn(d1, {s.uuid for s in snap_all.del_old})
        self.assertNotIn(d1, {s.uuid for s in snap_all.del_recent})
        by_u[s2].locked = False

        # (2) CLI -n counts buffers under Protected with buffer count suffix (NOT in Report only); -v shows Buffer badge
        parser = mod.build_arg_parser()
        for lang, exp_cnt, exp_badge in (("en", "3 buffer(s)", "Buffer"), ("zh", "回滚缓冲 3", "缓冲")):
            buf_n = io.StringIO()
            with contextlib.redirect_stdout(buf_n):
                mod.print_report([rep], parser.parse_args(["-n", "--no-color", "--lang", lang]), mod.Style(False), mod.Translator(lang), self.t3_home)
            out_n = buf_n.getvalue()
            self.assertIn(exp_cnt, out_n)
            self.assertNotIn(mod.Translator(lang)("sec_report"), out_n)
            self.assertNotIn(s2[:8], out_n)
            buf_v = io.StringIO()
            with contextlib.redirect_stdout(buf_v):
                mod.print_report([rep], parser.parse_args(["-n", "-v", "--no-color", "--lang", lang]), mod.Style(False), mod.Translator(lang), self.t3_home)
            self.assertIn(exp_badge, buf_v.getvalue())

        # Also verify <6h DELETED + rollback_buffer is excluded from del_recent
        by_u[d1].too_recent = True
        snap_rec_buf = mod.build_menu_snapshot([rep], claude_scope="all", has_claude_hint=True)
        self.assertNotIn(d1, {s.uuid for s in snap_rec_buf.del_recent})
        by_u[d1].too_recent = False

        # (3) Chain-break guard in reverify_claude_before_execute:
        #     (a) buffer alone -> blocked + expected_stats cleaned; (b) middle fork alone -> blocked;
        #     (c) s1+s2 without s0 -> blocks both; (d) s0+s1+s2 when s0 has cli entrypoint -> blocks all 3;
        #     (e) whole clean chain + partial mixed batch (d0 approved, s2 blocked -> expected_stats keeps ONLY d0);
        #     (f) DELETED buffer d1 alone (parent d0 is DELETED) -> approved;
        #     (g) invisible intermediate (cli head/tail OR unrecorded) & mixed DELETED->SUPERSEDED chains -> ALL blocked!
        appr_a, blk_a, exp_a = mod.reverify_claude_before_execute(
            self.t3_home, mod.Translator("en"), [by_u[s2]], claude_home=self.claude_home, min_age_hours=24.0,
        )
        self.assertEqual(appr_a, [])
        self.assertEqual(exp_a, {})
        self.assertEqual(len(blk_a), 1)
        self.assertIn("earlier superseded", blk_a[0][1].lower())

        appr_b, blk_b, _ = mod.reverify_claude_before_execute(
            self.t3_home, mod.Translator("en"), [by_u[s1]], claude_home=self.claude_home, min_age_hours=24.0,
        )
        self.assertEqual(appr_b, [])
        self.assertIn("earlier superseded", blk_b[0][1].lower())

        appr_c, blk_c, exp_c = mod.reverify_claude_before_execute(
            self.t3_home, mod.Translator("en"), [by_u[s1], by_u[s2], by_u[d0]],
            claude_home=self.claude_home, min_age_hours=24.0,
        )
        self.assertEqual([s.uuid for s in appr_c], [d0])
        self.assertEqual({s.uuid for s, _ in blk_c}, {s1, s2})
        self.assertEqual(set(exp_c.keys()), {(proj / f"{d0}.jsonl").resolve()})

        # Corrupt s0 mid-file entrypoint -> blocks s0 (entrypoint) and cascades to s1 & s2 (chain guard)!
        s0_orig = (proj / f"{s0}.jsonl").read_bytes()
        with (proj / f"{s0}.jsonl").open("ab") as fh:
            fh.write(b'{"type":"assistant","content":"' + b"x" * 70000 + b'"}\n')
            fh.write(b'{"type":"user","entrypoint":"cli","content":"resume"}\n')
            fh.write(b'{"type":"assistant","content":"' + b"y" * 140000 + b'"}\n')
        os.utime(proj / f"{s0}.jsonl", (old, old))
        rep_cli_s0, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=24.0,
        )
        assert rep_cli_s0 is not None
        by_cli_s0 = {s.uuid: s for s in rep_cli_s0.sessions}
        appr_d, blk_d, exp_d = mod.reverify_claude_before_execute(
            self.t3_home, mod.Translator("en"), [by_cli_s0[s0], by_cli_s0[s1], by_cli_s0[s2]],
            claude_home=self.claude_home, min_age_hours=24.0,
        )
        self.assertEqual(appr_d, [])
        self.assertEqual(exp_d, {})
        blk_d_map = {s.uuid: r.lower() for s, r in blk_d}
        self.assertIn("non-t3", blk_d_map[s0])
        self.assertIn("earlier superseded", blk_d_map[s1])
        self.assertIn("earlier superseded", blk_d_map[s2])
        # Restore s0 cleanly -> full chain s0+s1+s2 approved, and DELETED buffer d1 alone approved!
        (proj / f"{s0}.jsonl").write_bytes(s0_orig)
        os.utime(proj / f"{s0}.jsonl", (old, old))
        rep_ok, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=24.0,
        )
        assert rep_ok is not None
        by_ok = {s.uuid: s for s in rep_ok.sessions}
        appr_e, blk_e, _ = mod.reverify_claude_before_execute(
            self.t3_home, mod.Translator("en"), [by_ok[s0], by_ok[s1], by_ok[s2]],
            claude_home=self.claude_home, min_age_hours=24.0,
        )
        self.assertEqual(blk_e, [])
        self.assertEqual({s.uuid for s in appr_e}, {s0, s1, s2})

        appr_f, blk_f, _ = mod.reverify_claude_before_execute(
            self.t3_home, mod.Translator("en"), [by_ok[d1]], claude_home=self.claude_home, min_age_hours=24.0,
        )
        self.assertEqual(blk_f, [])
        self.assertEqual([s.uuid for s in appr_f], [d1])

        # (3g) Invisible intermediate (cli head/tail OR unrecorded) & mixed DELETED->SUPERSEDED chains MUST ALL be blocked!
        t3_mix = self.tmp / "t3_chain_mix"
        db_mix = _make_empty_t3_db(t3_mix)
        cl_mix = self.tmp / "cl_chain_mix"
        pm = cl_mix / "projects" / "-tmp-mix"
        # Chain 1: m0 (SUPERSEDED) <- m1 (cli entrypoint, invisible) <- m2 (buffer) <- m3 (head)
        m0, m1, m2, m3 = (f"fa000000-0000-4000-8000-00000000000{i}" for i in range(4))
        _add_claude_thread(db_mix, tid="t-m-cli", title="MidCli", head_uid=m3, attempts=[m0, m1, m2, m3])
        _write_jsonl(pm / f"{m0}.jsonl", sid=m0, title="MidCli", mtime=old)
        _write_jsonl(pm / f"{m1}.jsonl", sid=m1, forked_from=m0, entrypoint="cli", title="MidCli", mtime=old)
        _write_jsonl(pm / f"{m2}.jsonl", sid=m2, forked_from=m1, title="MidCli", mtime=old)
        _write_jsonl(pm / f"{m3}.jsonl", sid=m3, forked_from=m2, title="MidCli", mtime=old)
        # Chain 2: n0 (SUPERSEDED) <- n1 (unrecorded in run_attempts) <- n2 (buffer) <- n3 (head)
        n0, n1, n2, n3 = (f"fb000000-0000-4000-8000-00000000000{i}" for i in range(4))
        _add_claude_thread(db_mix, tid="t-m-unrec", title="MidUnrec", head_uid=n3, attempts=[n0, n2, n3])
        _write_jsonl(pm / f"{n0}.jsonl", sid=n0, title="MidUnrec", mtime=old)
        _write_jsonl(pm / f"{n1}.jsonl", sid=n1, forked_from=n0, title="MidUnrec", mtime=old)
        _write_jsonl(pm / f"{n2}.jsonl", sid=n2, forked_from=n1, title="MidUnrec", mtime=old)
        _write_jsonl(pm / f"{n3}.jsonl", sid=n3, forked_from=n2, title="MidUnrec", mtime=old)
        # Chain 3: g0 (SUPERSEDED) <- g1 (DELETED) <- g2 (DELETED buffer) <- g3 (head)
        g0, g1, g2, g3 = (f"fc000000-0000-4000-8000-00000000000{i}" for i in range(4))
        _add_claude_thread(db_mix, tid="t-m-live", title="MixLive", head_uid=g3, attempts=[g0, g3])
        _add_claude_thread(db_mix, tid="t-m-del", title="MixDel", head_uid=g2, attempts=[g1, g2], deleted_at="2026-12-20T00:00:00.000Z")
        _write_jsonl(pm / f"{g0}.jsonl", sid=g0, title="MixLive", mtime=old)
        _write_jsonl(pm / f"{g1}.jsonl", sid=g1, forked_from=g0, title="MixDel", mtime=old)
        _write_jsonl(pm / f"{g2}.jsonl", sid=g2, forked_from=g1, title="MixDel", mtime=old)
        _write_jsonl(pm / f"{g3}.jsonl", sid=g3, forked_from=g2, title="MixLive", mtime=old)
        rep_mix, _ = mod.build_claude_plan(t3_mix, claude_home=cl_mix, claude_scope="all", min_age_hours=24.0)
        assert rep_mix is not None
        by_mix = {s.uuid: s for s in rep_mix.sessions}
        for target_uids in ([m2], [n2], [g1], [g2], [g1, g2]):
            appr_m, blk_m, exp_m = mod.reverify_claude_before_execute(
                t3_mix, mod.Translator("en"), [by_mix[u] for u in target_uids],
                claude_home=cl_mix, min_age_hours=24.0,
            )
            self.assertEqual(appr_m, [], f"expected block for {target_uids}")
            self.assertEqual(exp_m, {})
            self.assertEqual({s.uuid for s, _ in blk_m}, set(target_uids))

        # (3h) Deleted leaf branches forked off an active head OR off a rollback buffer are NOT on any live chain
        #      and MUST remain cleanable under both 'deleted' and 'all' scopes (never falsely blocked by chain guard)!
        x_hd = "fd000000-0000-4000-8000-000000000001"
        x_buf = "fd000000-0000-4000-8000-000000000002"
        _add_claude_thread(db, tid="t-leaf-hd", title="LeafHd", head_uid=x_hd, attempts=[x_hd], deleted_at="2026-12-20T00:00:00.000Z")
        _add_claude_thread(db, tid="t-leaf-buf", title="LeafBuf", head_uid=x_buf, attempts=[x_buf], deleted_at="2026-12-20T00:00:00.000Z")
        _write_jsonl(proj / f"{x_hd}.jsonl", sid=x_hd, forked_from=s3, title="LeafHd", mtime=old)
        _write_jsonl(proj / f"{x_buf}.jsonl", sid=x_buf, forked_from=s2, title="LeafBuf", mtime=old)
        for leaf_scope in ("deleted", "all"):
            rep_leaf, _ = mod.build_claude_plan(
                self.t3_home, claude_home=self.claude_home, claude_scope=leaf_scope, min_age_hours=24.0,
            )
            assert rep_leaf is not None
            sel_leaf = [s for s in rep_leaf.sessions if s.selected]
            appr_leaf, blk_leaf, _ = mod.reverify_claude_before_execute(
                self.t3_home, mod.Translator("en"), sel_leaf, claude_home=self.claude_home, min_age_hours=24.0,
            )
            self.assertEqual(blk_leaf, [], f"scope={leaf_scope} unexpectedly blocked {blk_leaf}")
            appr_ids = {s.uuid for s in appr_leaf}
            self.assertIn(x_hd, appr_ids)
            self.assertIn(x_buf, appr_ids)
        (proj / f"{x_hd}.jsonl").unlink()
        (proj / f"{x_buf}.jsonl").unlink()

        # (4) TUI selector 'b' contract WITH regular candidates (d0 DELETED, s0/s1 SUPERSEDED) AND buffers (d1, s2, y1):
        #     - '-v' (verbose=True) shows Active but MUST NOT auto-open buffers!
        #     - Pressing 'b' appends buffers AFTER regular rows, toggles footer to 'Hide buffers', jumps cursor to FIRST buffer (d1)!
        #     - Pressing 'a' WHILE buffers are visible MUST NOT select DELETED buffer d1 (only regular DELETED d0)!
        #     - Pressing 's' while 'b' is on shows Active + Buffer together; closing 'b' clears checked buffer!
        #     - Cancelling confirm & re-entering with sel_state preserves show_buffers=True and checked buffer!
        #     - Pure-regular snapshot with 0 buffers MUST NOT show 'b' in footer!
        rep_no_buf = mod.ProfileReport(
            "claude", rep_ok.profile_name, rep_ok.root, [s for s in rep_ok.sessions if not s.rollback_buffer],
        )
        snap_nb = mod.build_menu_snapshot([rep_no_buf], claude_scope="all", has_claude_hint=True)
        nb_frames: List[str] = []
        with mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda lines, *a, **kw: nb_frames.append("\n".join(lines))), \
                mock.patch.object(mod, "read_key", return_value="esc"):
            mod.tui_per_session_selector([rep_no_buf], snap_nb, parser.parse_args(["--lang", "en"]), mod.Style(False), mod.Translator("en"), {})
        self.assertNotIn("Show buffers", base.strip_ansi(nb_frames[0]))

        snap_mix = mod.build_menu_snapshot([rep_ok], claude_scope="all", has_claude_hint=True)
        # Note: d0 is pre-selected; start with -v (verbose=True) -> Active shown, Buffer STILL hidden!
        # Sequence: b (show buffers, jump to d1!) -> n (clear all) -> a (all deleted while buffers visible -> ONLY d0, NOT d1!)
        #           -> space (check d1!) -> b (hide buffers -> clears d1, keeps d0!) -> b (re-show, jump to d1)
        #           -> n -> space (check ONLY d1) -> enter (returns [d1] with show_buffers=True in sel_state!)
        mix_frames: List[str] = []
        mix_keys = iter(["b", "n", "a", "space", "b", "b", "n", "space", "enter"])
        mix_state: dict = {}
        with mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda lines, *a, **kw: mix_frames.append("\n".join(lines))), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(mix_keys)):
            res_mix = mod.tui_per_session_selector(
                [rep_ok], snap_mix, parser.parse_args(["-v", "--lang", "en"]), mod.Style(False), mod.Translator("en"), mix_state,
            )
        assert res_mix is not None
        chosen_mix, _ = res_mix
        self.assertEqual([s.uuid for s in chosen_mix], [d1])
        self.assertTrue(mix_state["show_buffers"])
        # Frame 0 (-v): Active shown, Show buffers in footer, NO Buffer rows!
        f0 = base.strip_ansi(mix_frames[0])
        self.assertIn("Active", f0)
        self.assertIn("Show buffers", f0)
        self.assertNotIn("Buffer", f0)
        # Frame 1 (after 'b'): Hide buffers in footer, cursor jumped straight to first buffer d1, Active + Buffer both visible!
        f1 = base.strip_ansi(mix_frames[1])
        self.assertIn("Hide buffers", f1)
        self.assertIn(f"ID {d1}", f1)
        self.assertIn("○ Buffer", f1)
        self.assertIn("· Buffer", f1)
        # Frame 3 (after 'n' then 'a' WHILE buffers are visible): Selected 1 (only regular d0, NOT DELETED buffer d1!)
        f3 = base.strip_ansi(mix_frames[3])
        self.assertIn("Pre-selected 1", f3)
        self.assertFalse(any("◉ Buffer" in ln for ln in f3.splitlines()))
        # Frame 5 (after checking d1 then hiding 'b'): Selected back to 1 (d1 cleared, d0 kept!)
        f5 = base.strip_ansi(mix_frames[5])
        self.assertIn("Pre-selected 1", f5)
        self.assertNotIn("Buffer", f5)
        # Re-entering picker with preserved mix_state keeps show_buffers=True and d1 still checked!
        re_frames: List[str] = []
        with mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda lines, *a, **kw: re_frames.append("\n".join(lines))), \
                mock.patch.object(mod, "read_key", return_value="esc"):
            mod.tui_per_session_selector([rep_ok], snap_mix, parser.parse_args(["--lang", "en"]), mod.Style(False), mod.Translator("en"), mix_state)
        self.assertIn("Hide buffers", base.strip_ansi(re_frames[0]))
        self.assertIn("◉ Buffer", base.strip_ansi(re_frames[0]))

        # (5) Remove s0, s1, y0, d0 so ONLY buffers (d1, s2, y1) and actives remain ->
        #     Home card shows "100% protected" (0 Superseded / 0 Deleted); empty picker hints 'b'; s2 alone passes reverify!
        for u in (s0, s1, y0, d0):
            (proj / f"{u}.jsonl").unlink()
        rep_only_buf, _ = mod.build_claude_plan(
            self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=24.0,
        )
        assert rep_only_buf is not None
        by_ob = {s.uuid: s for s in rep_only_buf.sessions}
        snap_ob = mod.build_menu_snapshot([rep_only_buf], claude_scope="all", has_claude_hint=True)
        self.assertEqual(snap_ob.superseded, [])
        self.assertEqual(snap_ob.del_old, [])
        card_ob = "\n".join(mod._render_home_card(snap_ob, 68, mod.Style(False), mod.Translator("en")))
        self.assertIn("100% protected", card_ob)
        appr_s2_only, blk_s2_only, _ = mod.reverify_claude_before_execute(
            self.t3_home, mod.Translator("en"), [by_ob[s2]], claude_home=self.claude_home, min_age_hours=24.0,
        )
        self.assertEqual(blk_s2_only, [])
        self.assertEqual([s.uuid for s in appr_s2_only], [s2])

        for lang, exp_hint in (
            ("en", "Press b to show 3 rollback buffer(s)"),
            ("zh", "按 b 可显示 3 个回滚缓冲"),
        ):
            eb_frames: List[str] = []
            eb_keys = iter(["b", "space", "b", "enter", "esc"])
            with mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                    mock.patch.object(mod, "paint_screen", side_effect=lambda lines, *a, **kw: eb_frames.append("\n".join(lines))), \
                    mock.patch.object(mod, "read_key", side_effect=lambda: next(eb_keys)):
                mod.tui_per_session_selector(
                    [rep_only_buf], snap_ob, parser.parse_args(["--lang", lang]), mod.Style(False), mod.Translator(lang), {},
                )
            self.assertIn(exp_hint, base.strip_ansi(eb_frames[0]))
            for idx_f, fr in enumerate(eb_frames):
                lines = base.strip_ansi(fr).splitlines()
                self.assertLessEqual(len(lines), 20, f"lang={lang} frame={idx_f} exceeded 20 lines")
                self.assertLessEqual(max(mod.display_width(ln) for ln in lines), 74)

        # (6) Worst-case 74x20 SSH confirm screen with rollback buffer + DELETED + cooldown + 2-line root + partial busy
        #     replaces confirm_claude_super with confirm_claude_buf, KEEPS confirm_claude_del, fits <=20 rows & <=74 cols across ALL pages!
        long_root = self.tmp / ("r" * 70) / ("s" * 70)
        long_root.mkdir(parents=True, exist_ok=True)
        by_ob[d1].too_recent = True
        for lang, exp_buf_msg, exp_del_msg, exp_badge in (
            ("en", "rollback buffer(s)", "no longer resumable", "Buffer"),
            ("zh", "回滚缓冲", "无法再用", "缓冲"),
        ):
            c_frames: List[List[str]] = []
            c_keys = iter(["pgdn", "pgdn", "pgup", "esc"])
            with mock.patch.object(mod, "is_remote_ssh_session", return_value=True), \
                    mock.patch.object(mod, "_remote_identity", return_value=("longusername", "very-long-remote-gpu-worker-hostname.internal.example.com")), \
                    mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                    mock.patch.object(mod, "paint_screen", side_effect=lambda lines, *a, **kw: c_frames.append(list(lines))), \
                    mock.patch.object(mod, "read_key", side_effect=lambda: next(c_keys)):
                ok_c, _ = mod.tui_confirm_cleanup(
                    [by_ob[d1], by_ob[s2], by_ob[y1]], prune_summaries=True, can_toggle_prune=True,
                    orphan_summary_count=3, skipped_busy_summaries=1,
                    min_age_hours=24.0, st=mod.Style(False), tr=mod.Translator(lang), t3_home=long_root,
                )
            self.assertFalse(ok_c)
            joined_c = "\n".join(c_frames[0])
            self.assertIn(exp_buf_msg, joined_c)
            self.assertIn(exp_del_msg, joined_c)
            self.assertIn(exp_badge, joined_c)
            self.assertNotIn("past 2 compactions", joined_c)
            self.assertNotIn("两次压缩之前", joined_c)
            for idx_f, fr in enumerate(c_frames):
                self.assertLessEqual(len(fr), 20, f"confirm lang={lang} frame={idx_f} had {len(fr)} lines")
                self.assertLessEqual(max(mod.display_width(base.strip_ansi(ln)) for ln in fr), 74)

    def test_cross_feature_audit_surrogates_toctou_diag_and_auto_clean(self) -> None:
        import contextlib
        import io
        from unittest import mock

        db = _make_empty_t3_db(self.t3_home)
        old = time.time() - 72 * 3600
        recent = time.time() - 3600
        proj = self.claude_home / "projects" / "-tmp-audit"

        # (1) Lone UTF-16 surrogate in Claude customTitle (e.g. JS-truncated emoji) MUST NOT crash -n, TUI, or --apply!
        sur_u = "a1000000-0000-4000-8000-000000000001"
        _add_claude_thread(db, tid="t-sur", title="Deleted thread", head_uid=sur_u, attempts=[sur_u], deleted_at="2026-12-20T00:00:00.000Z")
        sur_p = proj / f"{sur_u}.jsonl"
        sur_p.parent.mkdir(parents=True, exist_ok=True)
        sur_p.write_text(
            json.dumps({"type": "user", "sessionId": sur_u, "entrypoint": "t3-code", "cwd": "/tmp/audit"}) + "\n"
            + '{"type":"custom-title","customTitle":"ab\\ud83d"}\n',
            encoding="utf-8",
        )
        os.utime(sur_p, (old, old))
        self.assertEqual(mod.sanitize_display_text("ab\ud83dcd"), "abcd")
        r_sur_n = subprocess.run(
            [sys.executable, str(SCRIPT), "--t3-home", str(self.t3_home), "--claude-home", str(self.claude_home), "-n", "--no-color", "--lang", "en"],
            env=self.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_sur_n.returncode, 0, r_sur_n.stderr)
        self.assertIn("ab", r_sur_n.stdout)
        r_sur_apply = subprocess.run(
            [sys.executable, str(SCRIPT), "--t3-home", str(self.t3_home), "--claude-home", str(self.claude_home), "--apply", "--claude", "all", "-y", "--lang", "en"],
            env=self.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_sur_apply.returncode, 0, r_sur_apply.stderr)
        self.assertFalse(sur_p.exists())

        # (2) Post-ref-scan TOCTOU re-check blocks sessions revived / started / companion-modified during ref scan,
        #     and vanished expected_stats JSONL raises RuntimeError instead of creating an empty Trash bundle!
        d_live = "a2000000-0000-4000-8000-000000000001"
        d_rest = "a2000000-0000-4000-8000-000000000002"
        d_cmod = "a2000000-0000-4000-8000-000000000003"
        d_van = "a2000000-0000-4000-8000-000000000004"
        for i, uid in enumerate((d_live, d_rest, d_cmod, d_van)):
            _add_claude_thread(db, tid=f"t-toc-{i}", title=f"Toc{i}", head_uid=uid, attempts=[uid], deleted_at="2026-12-20T00:00:00.000Z")
            _write_jsonl(proj / f"{uid}.jsonl", sid=uid, title=f"Toc{i}", mtime=old)
            cf = proj / uid / "tool-results" / "out.txt"
            cf.parent.mkdir(parents=True, exist_ok=True)
            cf.write_text("ok", encoding="utf-8")
            for pp in (cf, cf.parent, proj / uid):
                os.utime(pp, (old, old))

        rep_toc, _ = mod.build_claude_plan(self.t3_home, claude_home=self.claude_home, claude_scope="all", min_age_hours=24.0)
        assert rep_toc is not None
        by_toc = {s.uuid: s for s in rep_toc.sessions}
        orig_find_ref = mod._find_referenced_claude_companions
        sdir = self.claude_home / "sessions"
        sdir.mkdir(parents=True, exist_ok=True)

        def _inject_during_ref(*a, **kw):
            res = orig_find_ref(*a, **kw)
            # (a) d_live becomes live via sessions/<pid>.json with our live PID
            (sdir / "live.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": d_live}), encoding="utf-8")
            # (b) d_rest has deleted_at restored to NULL in T3 DB
            c = sqlite3.connect(db)
            c.execute("UPDATE orchestration_v2_projection_threads SET deleted_at = NULL WHERE thread_id = 't-toc-1'")
            c.commit()
            c.close()
            # (c) d_cmod gets a new file written inside its companion directory
            (proj / d_cmod / "tool-results" / "new.txt").write_text("fresh", encoding="utf-8")
            return res

        with mock.patch.object(mod, "_find_referenced_claude_companions", side_effect=_inject_during_ref):
            appr_t, blk_t, exp_t = mod.reverify_claude_before_execute(
                self.t3_home, mod.Translator("en"), [by_toc[d_live], by_toc[d_rest], by_toc[d_cmod], by_toc[d_van]],
                claude_home=self.claude_home, min_age_hours=24.0,
            )
        self.assertEqual([s.uuid for s in appr_t], [d_van])
        # Because siblings were retained during post-scan check, d_van conservatively keeps its companion dir!
        self.assertEqual(appr_t[0].paths, [proj / f"{d_van}.jsonl"])
        self.assertEqual({s.uuid for s, _ in blk_t}, {d_live, d_rest, d_cmod})
        # Vanishing d_van's JSONL right before trash_profile_bundle MUST raise (no empty bundle!)
        (proj / f"{d_van}.jsonl").unlink()
        with self.assertRaises(RuntimeError) as van_ctx:
            mod.trash_profile_bundle(
                appr_t[0].root, appr_t, mod.Translator("en"), ts="2026-12-27_000000",
                multi_profile=False, provider="claude", state_db=db, expected_stats=exp_t,
            )
        self.assertIn("vanished", str(van_ctx.exception))
        self.assertTrue((proj / d_van / "tool-results" / "out.txt").exists())
        (sdir / "live.json").unlink()

        # (3) Non-strict Claude scan/breaker emits Report code in CLI -n & TUI; invalid PID (0/-1/huge) triggers probe_err
        #     and run_auto_clean records state="attention" with | claude_probe!
        for bad_pid in (0, -5, 1 << 100):
            pf = sdir / "badpid.json"
            pf.write_text(json.dumps({"pid": bad_pid, "sessionId": d_live}), encoding="utf-8")
            _, perr = mod._detect_live_claude_sessions(self.claude_home)
            self.assertIsNotNone(perr, f"expected probe_err for pid={bad_pid}")
            pf.unlink()
        # Deeply nested sessions/*.json triggers probe_err instead of RecursionError
        (sdir / "deep.json").write_text("[" * 4000 + "]" * 4000, encoding="utf-8")
        _, perr_deep = mod._detect_live_claude_sessions(self.claude_home)
        self.assertIsNotNone(perr_deep)

        sched_dir = self.cfg_home / "t3-session-cleaner"
        sched_dir.mkdir(parents=True, exist_ok=True)
        (sched_dir / "schedule.json").write_text(
            json.dumps({"mode": "daily", "time": "12:00", "every": 6, "ignore_cooldown": True, "superseded": False, "unknown": False, "index": False, "claude": "all"}),
            encoding="utf-8",
        )
        # Put a recent deleted Claude session so probe_err blocks it -> run_auto_clean MUST report attention + claude_probe!
        d_rec_p = "a2000000-0000-4000-8000-000000000099"
        _add_claude_thread(db, tid="t-rec-p", title="RecP", head_uid=d_rec_p, attempts=[d_rec_p], deleted_at="2026-12-20T00:00:00.000Z")
        _write_jsonl(proj / f"{d_rec_p}.jsonl", sid=d_rec_p, title="RecP", mtime=recent)
        with mock.patch.dict(os.environ, self.env):
            rc_p = mod.run_auto_clean(self.t3_home, mod.Style(False), mod.Translator("en"), claude_home=self.claude_home)
        self.assertEqual(rc_p, 0)
        last_p = json.loads((sched_dir / "schedule-last.json").read_text(encoding="utf-8"))
        self.assertEqual(last_p["state"], "attention")
        self.assertIn(" | claude_probe", last_p["err_diag"])
        (sdir / "deep.json").unlink()

        # Non-strict breaker in CLI -n prints Report code with | claude_breaker
        t3_brk = self.tmp / "t3_brk_diag"
        db_brk = _make_empty_t3_db(t3_brk)
        _add_claude_thread(db_brk, tid="t-brk", title="Brk", head_uid="a3000000-0000-4000-8000-000000000001", attempts=["a3000000-0000-4000-8000-000000000001"])
        r_brk = subprocess.run(
            [sys.executable, str(SCRIPT), "--t3-home", str(t3_brk), "--claude-home", str(self.claude_home), "-n", "--no-color", "--lang", "en"],
            env=self.env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_brk.returncode, 0, r_brk.stderr)
        self.assertIn("Report code:", r_brk.stdout)
        self.assertIn(" | claude_breaker", r_brk.stdout)

        # (4) Deeply nested schedule.json & schedule-last.json never crash with RecursionError;
        #     English 74x20 tui_auto_clean with long contract diag + warning stays <= 20 lines!
        (sched_dir / "schedule.json").write_text("[" * 4000 + "]" * 4000, encoding="utf-8")
        (sched_dir / "schedule-last.json").write_text("[" * 4000 + "]" * 4000, encoding="utf-8")
        self.assertIsNone(mod._auto_settings_or_none(sched_dir))
        self.assertIn("none yet", mod._auto_last_line(sched_dir, mod.Translator("en")))

        # Render worst-case English 74x20 tui_auto_clean with long contract diag + Claude dir mismatch warning
        (sched_dir / "schedule.json").write_text(
            json.dumps({"mode": "daily", "time": "12:00", "every": 6, "ignore_cooldown": False, "superseded": True, "unknown": False, "index": True, "claude": "forks"}),
            encoding="utf-8",
        )
        (sched_dir / "schedule-last.json").write_text(
            json.dumps({
                "started": time.time() - 600, "state": "contract", "sessions": 12, "bytes": 98765432, "rows": 35,
                "err_at": time.time() - 600,
                "err_diag": "0.7.1 | darwin 27.3.0 arm64 | py 3.12.7 | sqlite 3.45.3 | ContractError | tables=conversation_summaries_v5_meta | _run_cleanup_locked:7612 > prune_summaries_db:4050 > verify_summaries_contract:3555",
            }),
            encoding="utf-8",
        )
        fake_job = mod.AutoJob(
            state="on",
            command=[sys.executable, str(SCRIPT), "--schedule", "run", "--t3-home", str(self.t3_home.resolve()), "--claude-home", "/tmp/other-claude-dir"],
            config_dir=sched_dir,
        )
        auto_frames: List[List[str]] = []
        with mock.patch.object(mod, "read_auto_job", return_value=fake_job), \
                mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda lines, *a, **kw: auto_frames.append(list(lines))), \
                mock.patch.object(mod, "read_key", return_value="esc"):
            mod.tui_auto_clean(self.t3_home, mod.Style(False), mod.Translator("en"), claude_home=self.claude_home)
        self.assertEqual(len(auto_frames), 1)
        self.assertLessEqual(len(auto_frames[0]), 20, f"tui_auto_clean rendered {len(auto_frames[0])} lines")
        self.assertTrue(any("⚠" in ln for ln in auto_frames[0]))

        # (5) Corrupt statev2.sqlite on --schedule on is caught cleanly (no raw traceback)
        t3_bad_db = self.tmp / "t3_bad_db"
        (t3_bad_db / "userdata").mkdir(parents=True)
        (t3_bad_db / "userdata" / "statev2.sqlite").write_bytes(b"not a sqlite file")
        fake_bin = self.tmp / "installed" / "t3-session-cleaner"
        fake_bin.parent.mkdir(parents=True)
        shutil.copy2(SCRIPT, fake_bin)
        err_buf = io.StringIO()
        with mock.patch.object(mod, "__file__", str(fake_bin)), contextlib.redirect_stderr(err_buf):
            rc_bdb = mod.run_schedule_command("on", t3_bad_db, mod.Style(False), mod.Translator("en"))
        self.assertEqual(rc_bdb, 1)
        self.assertIn("Report code:", err_buf.getvalue())
        self.assertNotIn("Traceback", err_buf.getvalue())

        # (6) Idle job rollback on interrupted/failed enable stops any newly started job, removes new Linux wants link,
        #     AND preserves the original idle job files byte-for-byte!
        sched_stub_dir = self.tmp / "idle_rb_stub"
        sched_stub_dir.mkdir()
        stub = sched_stub_dir / "stub"
        stub.write_text(
            f"#!/bin/sh\ndir={sched_stub_dir}\n"
            'case "$*" in '
            'print*) [ -e "$dir/active" ] || exit 113 ;; '
            '*is-active*) [ -e "$dir/active" ] || { echo inactive; exit 3; } ;; '
            'bootout*|*" stop "*) rm -f "$dir/active" ;; '
            'bootstrap*|*" start "*) touch "$dir/active"; [ ! -e "$dir/fail_start" ] || exit 1 ;; '
            '*" enable "*) mkdir -p "$HOME/.config/systemd/user/timers.target.wants"; '
            'ln -sf "../t3-session-cleaner-auto.timer" "$HOME/.config/systemd/user/timers.target.wants/t3-session-cleaner-auto.timer" ;; '
            'esac\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
        for family in ("darwin", "linux"):
            fh = self.tmp / f"idle_home_{family}"
            fh.mkdir()
            (sched_stub_dir / "active").unlink() if (sched_stub_dir / "active").exists() else None
            (sched_stub_dir / "fail_start").unlink() if (sched_stub_dir / "fail_start").exists() else None
            env_i = {**self.env, "HOME": str(fh), "XDG_CONFIG_HOME": str(fh / ".config"), "T3_CLEAN_SCHEDULER_BIN": str(stub)}
            with mock.patch.dict(os.environ, env_i), mock.patch.object(mod, "__file__", str(fake_bin)), \
                    mock.patch.object(mod, "platform_family", return_value=family):
                mod.enable_auto_clean(mod.AutoSettings(time="09:00"), self.t3_home, mod.Translator("en"))
                # Transition to idle (files kept, active flag removed, wants link removed on Linux)
                (sched_stub_dir / "active").unlink()
                wants_p = fh / ".config" / "systemd" / "user" / "timers.target.wants" / "t3-session-cleaner-auto.timer"
                if wants_p.exists() or wants_p.is_symlink():
                    wants_p.unlink()
                orig_files = {p: p.read_bytes() for p in mod._auto_job_files()}
                self.assertEqual(mod.read_auto_job().state, "idle")
                # Fail right after start marks job active (simulates interrupt/failure after start or enable)
                (sched_stub_dir / "fail_start").write_text("1", encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    mod.enable_auto_clean(mod.AutoSettings(time="15:30"), self.t3_home, mod.Translator("en"))
                self.assertEqual(mod.read_auto_job().state, "idle")
                self.assertFalse((sched_stub_dir / "active").exists())
                for p, content in orig_files.items():
                    self.assertEqual(p.read_bytes(), content)
                if family == "linux":
                    self.assertFalse(os.path.lexists(wants_p))

        # (7) Post-scan TOCTOU: active head change or sibling block re-runs chain guard so child fork is also blocked!
        t3_pc = self.tmp / "t3_post_chain"
        db_pc = _make_empty_t3_db(t3_pc)
        cl_pc = self.tmp / "cl_post_chain"
        pp_pc = cl_pc / "projects" / "-tmp-pc"
        pc0, pc1, pc2, pc3 = (f"b0000000-0000-4000-8000-00000000000{i}" for i in range(4))
        pc_del = "b1000000-0000-4000-8000-000000000001"
        _add_claude_thread(db_pc, tid="t-pc", title="PC", head_uid=pc3, attempts=[pc0, pc1, pc2, pc3])
        _add_claude_thread(db_pc, tid="t-pc-del", title="PCDel", head_uid=pc_del, attempts=[pc_del], deleted_at="2026-12-20T00:00:00.000Z")
        _write_jsonl(pp_pc / f"{pc0}.jsonl", sid=pc0, title="PC", mtime=old)
        _write_jsonl(pp_pc / f"{pc1}.jsonl", sid=pc1, forked_from=pc0, title="PC", mtime=old)
        _write_jsonl(pp_pc / f"{pc2}.jsonl", sid=pc2, forked_from=pc1, title="PC", mtime=old)
        _write_jsonl(pp_pc / f"{pc3}.jsonl", sid=pc3, forked_from=pc2, title="PC", mtime=old)
        _write_jsonl(pp_pc / f"{pc_del}.jsonl", sid=pc_del, title="PCDel", mtime=old)
        pc_cf = pp_pc / pc_del / "tool-results" / "t.txt"
        pc_cf.parent.mkdir(parents=True, exist_ok=True)
        pc_cf.write_text("x", encoding="utf-8")
        for x in (pc_cf, pc_cf.parent, pp_pc / pc_del):
            os.utime(x, (old, old))
        rep_pc, _ = mod.build_claude_plan(t3_pc, claude_home=cl_pc, claude_scope="all", min_age_hours=24.0)
        assert rep_pc is not None
        by_pc = {s.uuid: s for s in rep_pc.sessions}
        sdir_pc = cl_pc / "sessions"
        sdir_pc.mkdir(parents=True, exist_ok=True)

        def _revive_pc0_during_ref(*a, **kw):
            r = orig_find_ref(*a, **kw)
            (sdir_pc / "pc0.json").write_text(json.dumps({"pid": os.getpid(), "sessionId": pc0}), encoding="utf-8")
            return r

        with mock.patch.object(mod, "_find_referenced_claude_companions", side_effect=_revive_pc0_during_ref):
            appr_pc, blk_pc, exp_pc = mod.reverify_claude_before_execute(
                t3_pc, mod.Translator("en"), [by_pc[pc0], by_pc[pc1], by_pc[pc_del]],
                claude_home=cl_pc, min_age_hours=24.0,
            )
        # pc0 became live -> blocked, AND re-running chain guard cascades to block pc1 too!
        self.assertEqual([s.uuid for s in appr_pc], [pc_del])
        self.assertEqual({s.uuid for s, _ in blk_pc}, {pc0, pc1})
        self.assertEqual(set(exp_pc.keys()), {(pp_pc / f"{pc_del}.jsonl").resolve()})
        (sdir_pc / "pc0.json").unlink()

        # (8) Missing-on-disk active head MUST NOT false-block unchanged batches;
        #     rolling back active head pc3 -> pc2 during ref scan blocks newly promoted buffer pc1 (rev_claude_buf);
        #     inserting a brand-new unparsed active head during ref scan blocks the batch (rev_modified)!
        _add_claude_thread(
            db_pc, tid="t-missing-hd", title="MissingOnDisk",
            head_uid="b2000000-0000-4000-8000-000000000099", attempts=["b2000000-0000-4000-8000-000000000099"],
        )
        rep_miss, _ = mod.build_claude_plan(t3_pc, claude_home=cl_pc, claude_scope="all", min_age_hours=24.0)
        assert rep_miss is not None
        by_miss = {s.uuid: s for s in rep_miss.sessions}
        appr_ok, blk_ok, _ = mod.reverify_claude_before_execute(
            t3_pc, mod.Translator("en"), [by_miss[pc0], by_miss[pc1], by_miss[pc_del]],
            claude_home=cl_pc, min_age_hours=24.0,
        )
        self.assertEqual(blk_ok, [])
        self.assertEqual({s.uuid for s in appr_ok}, {pc0, pc1, pc_del})

        def _rollback_head_to_pc2(*a, **kw):
            r = orig_find_ref(*a, **kw)
            c = sqlite3.connect(db_pc)
            c.execute(
                "UPDATE orchestration_v2_projection_provider_threads SET provider_thread_id = ?, payload_json = ? WHERE thread_id = 't-pc'",
                (pc2, json.dumps({"nativeThreadRef": {"nativeId": pc2}})),
            )
            c.commit()
            c.close()
            return r

        with mock.patch.object(mod, "_find_referenced_claude_companions", side_effect=_rollback_head_to_pc2):
            appr_rb, blk_rb, _ = mod.reverify_claude_before_execute(
                t3_pc, mod.Translator("en"), [by_miss[pc0], by_miss[pc1], by_miss[pc_del]],
                claude_home=cl_pc, min_age_hours=24.0,
            )
        blk_rb_map = {s.uuid: reason.lower() for s, reason in blk_rb}
        self.assertIn("rollback buffer", blk_rb_map.get(pc1, ""))
        self.assertIn(pc_del, {s.uuid for s in appr_rb})

        # Restore head to pc3, then inject brand-new unparsed active head during ref scan -> blocks all with rev_modified
        c_rst = sqlite3.connect(db_pc)
        c_rst.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET provider_thread_id = ?, payload_json = ? WHERE thread_id = 't-pc'",
            (pc3, json.dumps({"nativeThreadRef": {"nativeId": pc3}})),
        )
        c_rst.commit()
        c_rst.close()
        rep_unp, _ = mod.build_claude_plan(t3_pc, claude_home=cl_pc, claude_scope="all", min_age_hours=24.0)
        assert rep_unp is not None
        by_unp = {s.uuid: s for s in rep_unp.sessions}

        def _inject_unparsed_head(*a, **kw):
            r = orig_find_ref(*a, **kw)
            _add_claude_thread(
                db_pc, tid="t-brand-new", title="BrandNew",
                head_uid="b3000000-0000-4000-8000-000000000088", attempts=["b3000000-0000-4000-8000-000000000088"],
            )
            return r

        with mock.patch.object(mod, "_find_referenced_claude_companions", side_effect=_inject_unparsed_head):
            appr_unp, blk_unp, exp_unp = mod.reverify_claude_before_execute(
                t3_pc, mod.Translator("en"), [by_unp[pc0], by_unp[pc1], by_unp[pc_del]],
                claude_home=cl_pc, min_age_hours=24.0,
            )
        self.assertEqual(appr_unp, [])
        self.assertEqual(exp_unp, {})
        self.assertEqual({s.uuid for s, _ in blk_unp}, {pc0, pc1, pc_del})


if __name__ == "__main__":
    unittest.main()
