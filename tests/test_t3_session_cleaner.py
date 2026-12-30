"""Isolated unit and PTY integration tests for t3-session-cleaner.

All tests run inside tempfile.TemporaryDirectory() with isolated XDG_CONFIG_HOME
and T3_CLEAN_TRASH_BIN — never touching ~/.t3, ~/.config, or system Trash.
"""

from __future__ import annotations

import base64
import datetime as dt
import dataclasses
import errno
import fcntl
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import pty
import random
import re
import select
import shlex
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unicodedata
import unittest
import uuid
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "t3-session-cleaner"
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def load_module():
    loader = importlib.machinery.SourceFileLoader("t3_session_cleaner_mod", str(SCRIPT))
    spec = importlib.util.spec_from_loader("t3_session_cleaner_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["t3_session_cleaner_mod"] = mod
    loader.exec_module(mod)
    return mod


mod = load_module()


def strip_ansi(s: str) -> str:
    return ANSI_RE.sub("", s)


def disp_w(s: str) -> int:
    return sum(
        0 if unicodedata.combining(c) else (2 if unicodedata.east_asian_width(c) in ("F", "W") else 1)
        for c in strip_ansi(s)
    )


def iso_utc_ago(hours: float) -> str:
    t = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    return t.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def make_stub_trash(bin_dir: Path, trash_dir: Path, *, fail: bool = False, name: str = "") -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    trash_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / (name or ("trash_fail" if fail else "trash_stub"))
    if fail:
        stub.write_text("#!/usr/bin/env python3\nimport sys\nsys.stderr.write('simulated failure\\n')\nsys.exit(1)\n")
    else:
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import shutil, sys\n"
            "from pathlib import Path\n"
            f"dst_root = Path({str(trash_dir)!r})\n"
            "for a in sys.argv[1:]:\n"
            "    if a.startswith('-'): continue\n"
            "    p = Path(a)\n"
            "    dst = dst_root / p.name\n"
            "    i = 1\n"
            "    while dst.exists():\n"
            "        dst = dst_root / f'{p.name}-{i}'\n"
            "        i += 1\n"
            "    shutil.move(str(p), str(dst))\n"
        )
    stub.chmod(0o755)
    return stub


def profile_name(prefix: str) -> str:
    # Process probes also match the logical profile name across independent test roots.
    return prefix + os.urandom(4).hex()


def make_fixture(
    root: Path,
    *,
    active_sz: int = 2048,
    del_sizes: tuple[int, ...] = (4096, 2048),
    del_age_hours: float = 72.0,
    del_deleted_at: str | None = None,
    orphan_ids: tuple[str, ...] = (),
    leftover_staging: bool = False,
    multi_profile: bool = False,
    with_subagent: bool = False,
    with_owner_lock: bool = True,
):
    userdata = root / "userdata"
    userdata.mkdir(parents=True, exist_ok=True)
    if with_owner_lock:
        (userdata / "server-owner.sqlite").write_bytes(b"")
    db = userdata / "statev2.sqlite"
    conn = sqlite3.connect(db)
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
    u_act = "11111111-1111-1111-1111-111111111111"
    u_sub = "11111111-1111-1111-1111-222222222222"
    conn.execute(
        "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
        ("t-act", "Active Thread", "antigravity", "antigravity", None, None),
    )
    conn.execute(
        "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
        ("t-act", "antigravity", f"native-thread:{u_act}", json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": u_act}})),
    )

    del_ts_str = del_deleted_at if del_deleted_at is not None else iso_utc_ago(del_age_hours)
    del_uuids = []
    for idx, sz in enumerate(del_sizes):
        u = f"22222222-2222-2222-2222-{idx + 1:012d}"
        del_uuids.append((u, sz))
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            (f"t-del-{idx}", f"Deleted {idx + 1}", "antigravity", "antigravity", None, del_ts_str),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            (f"t-del-{idx}", "antigravity", f"native-thread:{u}", json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": u}})),
        )
    conn.commit()
    conn.close()

    profiles = [profile_name("aaaa1111")] + ([profile_name("cccc3333")] if multi_profile else [])
    old_ts = time.time() - del_age_hours * 3600
    acp_dirs = []
    for p_idx, pname in enumerate(profiles):
        acp = userdata / "providers" / "antigravity" / pname / "antigravity-acp"
        (acp / "conversations").mkdir(parents=True)
        (acp / "brain").mkdir(parents=True)
        acp_dirs.append(acp)

        (acp / "conversations" / f"{u_act}.db").write_bytes(b"A" * active_sz)
        if with_subagent and p_idx == 0:
            (acp / "conversations" / f"{u_sub}.db").write_bytes(b"S" * 1024)
            sub_meta = acp / "brain" / u_act / ".system_generated" / "subagents"
            sub_meta.mkdir(parents=True)
            (sub_meta / f"{u_sub}.json").write_text(json.dumps({"conversationId": u_sub}))

        sconn = sqlite3.connect(acp / "conversation_summaries.db")
        sconn.execute("PRAGMA journal_mode=WAL")
        sconn.execute(
            "CREATE TABLE conversation_summaries "
            "(conversation_id TEXT PRIMARY KEY, title TEXT, step_count INT, last_modified_time TEXT, parent_conversation_id TEXT)"
        )
        sconn.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?)", (u_act, "Active", 5, "2026-11-25", ""))
        if with_subagent and p_idx == 0:
            sconn.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?)", (u_sub, "Subagent", 2, "2026-11-25", u_act))
        if p_idx == 0:
            for u, sz in del_uuids:
                df = acp / "conversations" / f"{u}.db"
                df.write_bytes(b"D" * sz)
                os.utime(df, (old_ts, old_ts))
                sconn.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?)", (u, f"Del {u[-2:]}", 3, "2026-11-20", ""))
        for oi in orphan_ids:
            # 0-step empty shell row
            sconn.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?)", (oi, "", 0, "0001-01-01 00:00:00", ""))
        sconn.commit()
        sconn.close()

        if leftover_staging and p_idx == 0:
            st_dir = acp.parent / ".t3-clean-staging" / "interrupted-bundle"
            st_dir.mkdir(parents=True)
            (st_dir / "marker").write_text("x")

    return acp_dirs, [u for u, _ in del_uuids]


# conversation_summaries.db as created by agy before summary schema v4, and the v4 upgrade that agy 1.6.4 applies.
AGY_SUMMARIES_DDL = """
CREATE TABLE conversation_summaries (
    conversation_id text, title text NOT NULL DEFAULT '', preview text NOT NULL DEFAULT '',
    step_count integer NOT NULL DEFAULT 0, last_modified_time datetime NOT NULL, workspace_uris text NOT NULL,
    status text NOT NULL DEFAULT '', source text NOT NULL DEFAULT '', project_id text NOT NULL DEFAULT '',
    agent_name text NOT NULL DEFAULT '', parent_conversation_id text NOT NULL DEFAULT '',
    nesting_depth integer NOT NULL DEFAULT 0, battle_id text NOT NULL DEFAULT '',
    winning_conversation_id text NOT NULL DEFAULT '', not_fully_idle numeric NOT NULL DEFAULT 0,
    killed numeric NOT NULL DEFAULT 0, last_user_input_time datetime NOT NULL,
    last_user_input_step_index integer NOT NULL DEFAULT -1, app_data_dir text NOT NULL DEFAULT '',
    raw_summary blob, group_id text NOT NULL DEFAULT '', PRIMARY KEY (conversation_id)
);
CREATE INDEX idx_conversation_summaries_last_user_input_time ON conversation_summaries (last_user_input_time);
"""
AGY_SUMMARIES_V4_UPGRADE = """
ALTER TABLE conversation_summaries ADD COLUMN non_top_level NUMERIC NOT NULL DEFAULT 0;
ALTER TABLE conversation_summaries ADD COLUMN pinned NUMERIC NOT NULL DEFAULT 0;
ALTER TABLE conversation_summaries ADD COLUMN coordinator NUMERIC NOT NULL DEFAULT 0;
ALTER TABLE conversation_summaries ADD COLUMN has_waiting_steps NUMERIC NOT NULL DEFAULT 0;
ALTER TABLE conversation_summaries ADD COLUMN spawner_conversation_id TEXT NOT NULL DEFAULT '';
CREATE INDEX idx_conversation_summaries_recency
    ON conversation_summaries (last_modified_time DESC, conversation_id ASC);
CREATE INDEX idx_conversation_summaries_top_level_recency
    ON conversation_summaries (last_modified_time DESC, conversation_id ASC) WHERE non_top_level = 0;
CREATE INDEX idx_conversation_summaries_spawner_recency
    ON conversation_summaries (spawner_conversation_id, last_modified_time DESC, conversation_id ASC)
    WHERE spawner_conversation_id != '';
CREATE INDEX idx_conversation_summaries_exempt_recency
    ON conversation_summaries (last_modified_time DESC, conversation_id ASC, non_top_level)
    WHERE (pinned = 1 OR coordinator = 1 OR (has_waiting_steps = 1 OR (killed = 0 AND (not_fully_idle = 1
    OR status IN ('CASCADE_RUN_STATUS_RUNNING', 'CASCADE_RUN_STATUS_BUSY', 'CASCADE_RUN_STATUS_CANCELING')))));
CREATE TABLE summarystore_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT INTO summarystore_meta VALUES ('v4_backfill_pending', '1'), ('schema_version', '4');
"""


def is_loading_line(out):
    """True while only the start-up scan notice has been printed, not the dashboard."""
    return ("正在扫描会话" in out or "Scanning sessions" in out) and "\x1b[?1049h" not in out


def run_pty(cmd, env, cols=92, rows=26, steps=(), exit_timeout=5.0):
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    proc = subprocess.Popen(cmd, stdin=slave, stdout=slave, stderr=slave, env=env, close_fds=True)
    os.close(slave)

    def drain(wait=0.25, expect=None, wrapped=False, timeout=5.0):
        out = bytearray()
        deadline = time.time() + (timeout if expect else wait)
        matched = False
        while time.time() < deadline:
            if not select.select([master], [], [], max(0.02, deadline - time.time()))[0]:
                break
            try:
                chunk = os.read(master, 65536)
                if not chunk:
                    break
                out.extend(chunk)
                if expect:
                    text = strip_ansi(out.decode("utf-8", errors="replace"))
                    if wrapped:
                        text = "".join(text.split())
                    if not matched and expect in text:
                        matched = True
                        deadline = min(deadline, time.time() + 0.12)
                    elif matched:
                        deadline = min(deadline, time.time() + 0.06)
                else:
                    deadline = min(deadline, time.time() + 0.08)
            except OSError:
                break
        return out.decode("utf-8", errors="replace"), matched

    captures = [drain(3.0)[0]] if steps else []
    dashboard_by = time.time() + 10
    while steps and is_loading_line(captures[0]) and time.time() < dashboard_by and proc.poll() is None:
        captures[0] += drain(1.0)[0]
    failure = None
    for step, action in enumerate(steps, 1):
        expect = None
        wrapped = False
        if callable(action):
            action(proc, master)
        else:
            if isinstance(action, tuple):
                data, expect = action[:2]
                wrapped = len(action) == 3 and action[2]
            else:
                data = action
            try:
                os.write(master, data)
            except OSError as exc:
                failure = f"PTY step {step}: write failed ({exc}), expected {expect!r}"
                break
        needle = "".join(expect.split()) if wrapped else expect
        capture, matched = drain(0.45, expect=needle, wrapped=wrapped)
        captures.append(capture)
        if needle and not matched:
            failure = f"PTY step {step}: expected {expect!r}, tail={strip_ansi(capture)[-400:]!r}"
            break

    if failure and proc.poll() is None:
        proc.kill()
    tail = bytearray()
    exit_deadline = time.monotonic() + exit_timeout
    eof = False
    while time.monotonic() < exit_deadline:
        rem = exit_deadline - time.monotonic()
        ready = select.select([master], [], [], min(0.05, max(0.0, rem)))[0] if not eof else []
        if ready:
            try:
                chunk = os.read(master, 65536)
                if not chunk:
                    eof = True
                else:
                    tail.extend(chunk)
                    continue
            except OSError:
                eof = True
        if proc.poll() is not None:
            break
        if eof:
            try:
                proc.wait(timeout=max(0.05, exit_deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                pass
            break
    if proc.poll() is None:
        proc.kill()
        proc.wait()
    if not eof:
        flush_deadline = time.monotonic() + 0.15
        while time.monotonic() < flush_deadline:
            if not select.select([master], [], [], max(0.01, flush_deadline - time.monotonic()))[0]:
                break
            try:
                chunk = os.read(master, 65536)
                if not chunk:
                    break
                tail.extend(chunk)
            except OSError:
                break
    captures.append(tail.decode("utf-8", errors="replace"))
    os.close(master)
    if failure:
        raise AssertionError(failure)
    return proc.returncode, captures


class TestT3SessionCleaner(unittest.TestCase):
    def setUp(self):
        # Running inside an Antigravity agent terminal must not leak its session into the fixtures.
        env_patch = mock.patch.dict(os.environ)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
        os.environ.pop("T3CODE_HOME", None)
        os.environ.pop("T3_CLEAN_PROC_ROOT", None)
        os.environ.pop("T3_CLEAN_SSH_BIN", None)
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
        os.environ.pop("PI_CODING_AGENT_DIR", None)
        os.environ.pop("PI_CODING_AGENT_SESSION_DIR", None)
        os.environ.pop("NO_COLOR", None)
        os.environ.pop("LC_ALL", None)
        os.environ.pop("LC_MESSAGES", None)
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "home dir"  # the space must survive quoting
        self.home.mkdir()
        self.trash_dir = self.root / "trash"
        self.trash_stub = make_stub_trash(self.root / "bin", self.trash_dir)
        self.cfg_dir = self.root / "xdg_cfg"
        self.xdg_data_dir = self.root / "xdg_data_default"
        env_patcher = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "XDG_CONFIG_HOME": str(self.cfg_dir),
                "XDG_DATA_HOME": str(self.xdg_data_dir),
                "XDG_CACHE_HOME": str(self.xdg_data_dir.parent / "xdg_cache"),
                "T3_CLEAN_TRASH_BIN": str(self.trash_stub),
                "T3_CLEAN_SCHEDULER_BIN": str(self.root / "no-scheduler"),
            },
            clear=False,
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        # SCRIPT starts through "env python3"; make that the interpreter running this suite.
        py_dir = self.root / "py_bin"
        py_dir.mkdir()
        (py_dir / "python3").write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
        (py_dir / "python3").chmod(0o755)
        os.environ["PATH"] = f"{py_dir}{os.pathsep}{os.environ['PATH']}"
        self.env = {
            **os.environ,
            "XDG_CONFIG_HOME": str(self.cfg_dir),
            "XDG_DATA_HOME": str(self.xdg_data_dir),
            "XDG_CACHE_HOME": str(self.xdg_data_dir.parent / "xdg_cache"),
            "T3_CLEAN_TRASH_BIN": str(self.trash_stub),
            "LANG": "en_US.UTF-8",
        }
        self.env.pop("LC_ALL", None)
        self.env.pop("LC_MESSAGES", None)

    def tearDown(self):
        self.tmp.cleanup()

    def assertBoxAligned(self, screen_text: str, max_cols: int, label: str = ""):
        frame = screen_text.split("\x1b[H")[-1]
        lines = [strip_ansi(l.replace("\r", "")) for l in frame.split("\n")]
        box_lines = [l for l in lines if l.strip().startswith(("╭", "│", "╰"))]
        self.assertTrue(box_lines, f"[{label}] No box lines found")
        widths = {disp_w(l) for l in box_lines}
        self.assertEqual(len(widths), 1, f"[{label}] Misaligned widths {widths}:\n" + "\n".join(box_lines))
        self.assertLessEqual(next(iter(widths)), max_cols, f"[{label}] Box exceeds {max_cols}")
        for l in lines:
            if l.strip():
                self.assertLessEqual(disp_w(l), max_cols, f"[{label}] Overflow line: {l!r}")

    def test_version_and_auto_locale_detection(self):
        res = subprocess.run([str(SCRIPT), "--version"], env=self.env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0)
        self.assertIn(mod.__version__, res.stdout)

        t = self.root / "t_lang"
        make_fixture(t, del_sizes=())
        en_run = subprocess.run([str(SCRIPT), "--t3-home", str(t), "-n", "--skip-lsof"], env=self.env, capture_output=True, text=True)
        self.assertIn("Dry-run", en_run.stdout)

        zh_env = {**self.env, "LANG": "zh_CN.UTF-8"}
        zh_run = subprocess.run([str(SCRIPT), "--t3-home", str(t), "-n", "--skip-lsof"], env=zh_env, capture_output=True, text=True)
        self.assertIn("预览模式", zh_run.stdout)

    def test_fail_closed_contracts_and_circuit_breaker(self):
        t = self.root / "t_contract"
        make_fixture(t)
        (t / "userdata" / "statev3.sqlite").write_bytes(b"")
        res = subprocess.run([str(SCRIPT), "--t3-home", str(t), "-n", "--skip-lsof"], env=self.env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 2)
        (t / "userdata" / "statev3.sqlite").unlink()

        _, reps = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        (t / "userdata" / "statev3.sqlite").write_bytes(b"")
        rc = mod.execute_cleanup(t, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en"))
        self.assertEqual(rc, 2)
        (t / "userdata" / "statev3.sqlite").unlink()

        t_cb = self.root / "t_cb"
        acps_cb, _ = make_fixture(t_cb, del_sizes=(4096,))
        (acps_cb[0] / "conversations" / "11111111-1111-1111-1111-111111111111.db").unlink()
        with self.assertRaises(mod.ContractError):
            mod.build_plan(t_cb, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)

        # Run by an agent inside T3: the env session stays protected but must not satisfy the breaker on its own.
        t_env = self.root / "t_cb_env"
        u_act = "11111111-1111-1111-1111-111111111111"
        make_fixture(t_env, del_sizes=(4096,))
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": u_act}):
            _, reps_env = mod.build_plan(t_env, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
            self.assertEqual({s.uuid: s.category for s in reps_env[0].sessions}[u_act], "ACTIVE")
            drift = "99999999-9999-9999-9999-999999999999"
            c_env = sqlite3.connect(t_env / "userdata" / "statev2.sqlite")
            c_env.execute(
                "UPDATE orchestration_v2_projection_provider_threads SET provider_thread_id=?, payload_json=? WHERE thread_id='t-act'",
                (f"native-thread:{drift}", json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": drift}})),
            )
            c_env.commit()
            c_env.close()
            with self.assertRaises(mod.ContractError):
                mod.build_plan(t_env, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)

    def test_subagent_protection_and_orphan_counts(self):
        t = self.root / "t_sub"
        orphans = (
            "33333333-3333-3333-3333-000000000001",
            "33333333-3333-3333-3333-000000000002",
        )
        make_fixture(t, del_sizes=(4096, 2048), orphan_ids=orphans, leftover_staging=False, with_subagent=True)
        _, reps = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        by_id = {s.uuid: s for s in reps[0].sessions}
        self.assertEqual(by_id["11111111-1111-1111-1111-222222222222"].category, "ACTIVE")
        self.assertEqual(len(reps[0].index.orphan_summary_ids), 2)
        chosen = [s for s in reps[0].sessions if s.selected]
        self.assertEqual(len(chosen), 2)
        self.assertEqual(mod.estimate_pruned_summaries(reps, []), 2)
        self.assertEqual(mod.estimate_pruned_summaries(reps, chosen), 4)
        self.assertEqual(mod.estimate_pruned_summaries(reps, chosen, only_cleaned=True), 2)
        self.assertEqual(mod.estimate_pruned_summaries(reps, [], only_cleaned=True), 0)

    def test_bundled_trash_restore_and_atomic_rollback(self):
        t = self.root / "t_trash"
        acps, del_ids = make_fixture(t, del_sizes=(4096,))
        target_db = acps[0] / "conversations" / f"{del_ids[0]}.db"
        # Real sessions also own brain/<uuid>/ and annotations/<uuid>.pbtxt; they must leave and return together.
        brain_file = acps[0] / "brain" / del_ids[0] / "task.md"
        brain_file.parent.mkdir(parents=True)
        brain_file.write_text("notes")
        ann_file = acps[0] / "annotations" / f"{del_ids[0]}.pbtxt"
        ann_file.parent.mkdir(parents=True)
        ann_file.write_text("ann")
        old = time.time() - 48 * 3600
        for p in (brain_file, brain_file.parent, ann_file):
            os.utime(p, (old, old))

        fail_stub = make_stub_trash(self.root / "bin", self.trash_dir, fail=True)
        fail_env = {**self.env, "T3_CLEAN_TRASH_BIN": str(fail_stub)}
        r_fail = subprocess.run([str(SCRIPT), "--t3-home", str(t), "--apply", "-y", "--skip-lsof"], env=fail_env, capture_output=True, text=True)
        self.assertEqual(r_fail.returncode, 1)
        self.assertTrue(target_db.exists(), "Failed trash must restore original file")

        r_ok = subprocess.run([str(SCRIPT), "--t3-home", str(t), "--apply", "-y"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        self.assertFalse(target_db.exists())
        self.assertFalse(brain_file.parent.exists())
        self.assertFalse(ann_file.exists())
        bundles = list(self.trash_dir.glob("t3-session-cleaner-2*"))
        self.assertEqual(len(bundles), 1)
        self.assertTrue((bundles[0] / "manifest.json").is_file())
        r_rest = subprocess.run(["/bin/sh", str(bundles[0] / "restore.sh")], capture_output=True, text=True)
        self.assertEqual(r_rest.returncode, 0)
        self.assertTrue(target_db.exists())
        self.assertEqual(brain_file.read_text(), "notes")
        self.assertEqual(ann_file.read_text(), "ann")

    def test_summaries_contract_wal_backup_and_multiprofile(self):
        t = self.root / "t_sum"
        orphans = ("33333333-3333-3333-3333-000000000001",)
        acps, _ = make_fixture(t, del_sizes=(), orphan_ids=orphans, multi_profile=True)

        conn = sqlite3.connect(acps[1] / "conversation_summaries.db")
        conn.execute("CREATE TABLE unknown_future_table (id INT)")
        conn.commit()
        conn.close()

        r_idx = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t), "--apply", "-y", "--prune-summaries", "--skip-lsof"],
            env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(r_idx.returncode, 0, r_idx.stdout + r_idx.stderr)
        self.assertIn("unexpected tables", r_idx.stdout)
        self.assertNotIn("0 session(s)", r_idx.stdout)

        backups = list(self.trash_dir.glob("t3-session-cleaner-summaries-backup-*-aaaa1111"))
        self.assertEqual(len(backups), 1)
        c0 = sqlite3.connect(acps[0] / "conversation_summaries.db")
        self.assertEqual(c0.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0], 1)
        c0.close()
        r_rest = subprocess.run(["/bin/sh", str(backups[0] / "restore.sh")], capture_output=True, text=True)
        self.assertEqual(r_rest.returncode, 0, r_rest.stdout + r_rest.stderr)
        c0 = sqlite3.connect(acps[0] / "conversation_summaries.db")
        self.assertEqual(c0.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0], 2)
        c0.close()

    def test_agy_v4_summaries_prune_backup_and_restore(self):
        active, orphan = "11111111-1111-1111-1111-111111111111", "33333333-3333-3333-3333-000000000001"
        meta = {"v4_backfill_pending": "1", "schema_version": "4"}

        def query(db, sql):
            with closing(sqlite3.connect(db)) as conn:
                return conn.execute(sql).fetchall()

        for backed_up_before_upgrade in (False, True):
            with self.subTest(backed_up_before_upgrade=backed_up_before_upgrade):
                shutil.rmtree(self.trash_dir, ignore_errors=True)
                self.trash_dir.mkdir()
                t = self.root / f"t_v4_{backed_up_before_upgrade}"
                acps, _ = make_fixture(t, del_sizes=())
                sdb = acps[0] / "conversation_summaries.db"
                with closing(sqlite3.connect(sdb)) as conn:
                    conn.executescript("DROP TABLE conversation_summaries;" + AGY_SUMMARIES_DDL)
                    conn.executemany(
                        "INSERT INTO conversation_summaries (conversation_id, title, step_count, last_modified_time, "
                        "workspace_uris, last_user_input_time) VALUES (?, ?, ?, '2026-11-25', '[]', '2026-11-25')",
                        [(active, "Active", 5), (orphan, "", 0)],
                    )
                    conn.commit()
                    if not backed_up_before_upgrade:
                        conn.executescript(AGY_SUMMARIES_V4_UPGRADE)
                        conn.execute("UPDATE conversation_summaries SET non_top_level = 1 WHERE conversation_id = ?", (orphan,))
                        conn.commit()

                r = subprocess.run(
                    [str(SCRIPT), "--t3-home", str(t), "--apply", "-y", "--prune-summaries", "--skip-lsof"],
                    env=self.env, capture_output=True, text=True,
                )
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(query(sdb, "SELECT conversation_id FROM conversation_summaries"), [(active,)], r.stdout)
                (backup,) = self.trash_dir.glob("t3-session-cleaner-summaries-backup-*")
                self.assertEqual(len(query(backup / "conversation_summaries.db", "SELECT 1 FROM conversation_summaries")), 2)
                if backed_up_before_upgrade:
                    with closing(sqlite3.connect(sdb)) as conn:
                        conn.executescript(AGY_SUMMARIES_V4_UPGRADE)
                else:
                    for db in (sdb, backup / "conversation_summaries.db"):
                        self.assertEqual(dict(query(db, "SELECT key, value FROM summarystore_meta")), meta)

                r = subprocess.run(["/bin/sh", str(backup / "restore.sh")], env=self.env, capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertEqual(
                    dict(query(sdb, "SELECT conversation_id, non_top_level FROM conversation_summaries")),
                    {active: 0, orphan: 0 if backed_up_before_upgrade else 1},
                )
                self.assertEqual(dict(query(sdb, "SELECT key, value FROM summarystore_meta")), meta)
                self.assertEqual(query(sdb, "PRAGMA integrity_check"), [("ok",)])

    def test_summaries_contract_accepts_only_known_meta_table(self):
        main = "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY);"
        meta = "CREATE TABLE summarystore_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
        cases = (
            (main, None),
            (main + meta, None),
            (main + "CREATE TABLE summarystore_meta (key TEXT PRIMARY KEY NOT NULL, value TEXT);", None),
            (meta, "unexpected tables"),
            (main + meta + "CREATE TABLE conversation_parents (conversation_id TEXT);", "unexpected tables"),
            (main + "CREATE TABLE summarystore_meta (key TEXT PRIMARY KEY, value TEXT, conversation_id TEXT);", "summarystore_meta columns"),
            (main + "CREATE TABLE summarystore_meta (key TEXT, value TEXT);", "summarystore_meta columns"),
            (main + "CREATE TABLE summarystore_meta (key TEXT PRIMARY KEY, value BLOB);", "summarystore_meta columns"),
            (
                "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, parent TEXT REFERENCES conversation_summaries);" + meta,
                "foreign key",
            ),
            (
                main + "CREATE TABLE summarystore_meta (key TEXT PRIMARY KEY REFERENCES conversation_summaries ON DELETE CASCADE, value TEXT);",
                "foreign key",
            ),
            (main + meta + "CREATE TRIGGER trg AFTER DELETE ON summarystore_meta BEGIN SELECT 1; END;", "trigger"),
        )
        for ddl, error in cases:
            with self.subTest(ddl=ddl), closing(sqlite3.connect(":memory:")) as conn:
                conn.executescript(ddl)
                if error is None:
                    mod.verify_summaries_contract(conn)
                else:
                    with self.assertRaisesRegex(mod.ContractError, error):
                        mod.verify_summaries_contract(conn)

    def test_tui_csi_immunity_sigwinch_refresh_and_alignment(self):
        t = self.root / "t_tui"
        orphans = ("33333333-3333-3333-3333-000000000001",)
        make_fixture(t, active_sz=10 * 1024 * 1024, del_sizes=(10 * 1024,), orphan_ids=orphans)

        def resize_to_74(proc, master):
            fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 74, 0, 0))
            os.kill(proc.pid, signal.SIGWINCH)

        rc, caps = run_pty(
            [str(SCRIPT), "--t3-home", str(t), "--skip-lsof", "--lang", "zh"],
            self.env,
            cols=100,
            rows=26,
            steps=[
                resize_to_74,
                b"\x1b[B\r",
                b"n",
                b"\x1b[1;5A\x1b[3~\x1b[<64;5;5M\xe4\xbd\xa0",
                b"\x1b",
                b"\x1b[A\r",
                b"l",
                b"\x1b",
                (b"r", "Rescanned"),
                b"q",
            ],
        )
        self.assertEqual(rc, 0)
        s0 = strip_ansi(caps[0])
        self.assertIn("<1%", s0)
        self.assertEqual(mod.fmt_pct(9999, 10000), ">99%")
        self.assertBoxAligned(caps[0], 100, "init-100-zh")
        self.assertBoxAligned(caps[1], 74, "winch-74-zh")
        s_csi = strip_ansi(caps[4].split("\x1b[H")[-1])
        self.assertIn("自定义勾选", s_csi)
        self.assertIn("已选 0 项", s_csi)
        self.assertBoxAligned(caps[6], 74, "confirm-74-zh")
        self.assertBoxAligned(caps[7], 74, "confirm-74-en")
        self.assertIn("Confirm Cleanup", strip_ansi(caps[7].split("\x1b[H")[-1]))
        self.assertIn("Rescanned", strip_ansi(caps[9].split("\x1b[H")[-1]))

    def test_r01_rollback_failure_preserves_staging_and_restores(self):
        # Case (a): target recreated before trash fails
        t_a = self.root / "t_r01a"
        acps_a, del_a = make_fixture(t_a, del_sizes=(4096,))
        orig_a = acps_a[0] / "conversations" / f"{del_a[0]}.db"
        orig_a.write_bytes(b"ORIGINAL_DATA_A")
        old_ts = time.time() - 72 * 3600
        os.utime(orig_a, (old_ts, old_ts))

        stub_a = self.root / "bin" / "trash_recreate"
        stub_a.parent.mkdir(parents=True, exist_ok=True)
        stub_a.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "from pathlib import Path\n"
            f"Path({str(orig_a)!r}).write_bytes(b'NEW_CONFLICT')\n"
            "sys.exit(1)\n"
        )
        stub_a.chmod(0o755)
        r_a = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t_a), "--apply", "-y", "--skip-lsof"],
            env={**self.env, "T3_CLEAN_TRASH_BIN": str(stub_a)},
            capture_output=True, text=True,
        )
        self.assertEqual(r_a.returncode, 1)
        combined_a = r_a.stdout + r_a.stderr
        self.assertNotIn("rolled back", combined_a.lower())
        staging_a = acps_a[0].parent / ".t3-clean-staging"
        self.assertIn(str(staging_a), combined_a)
        staged_bundles_a = list(staging_a.glob("t3-session-cleaner-*"))
        self.assertEqual(len(staged_bundles_a), 1)
        preserved_a = staged_bundles_a[0] / "conversations" / f"{del_a[0]}.db"
        self.assertTrue(preserved_a.is_file())
        self.assertEqual(preserved_a.read_bytes(), b"ORIGINAL_DATA_A")

        # Case (b): conversations/ becomes read-only before trash fails
        t_b = self.root / "t_r01b"
        acps_b, del_b = make_fixture(t_b, del_sizes=(4096,))
        conv_dir = acps_b[0] / "conversations"
        orig_b = conv_dir / f"{del_b[0]}.db"
        orig_b.write_bytes(b"ORIGINAL_DATA_B")
        os.utime(orig_b, (old_ts, old_ts))

        stub_b = self.root / "bin" / "trash_readonly"
        stub_b.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            f"os.chmod({str(conv_dir)!r}, 0o555)\n"
            "sys.exit(1)\n"
        )
        stub_b.chmod(0o755)
        try:
            r_b = subprocess.run(
                [str(SCRIPT), "--t3-home", str(t_b), "--apply", "-y", "--skip-lsof"],
                env={**self.env, "T3_CLEAN_TRASH_BIN": str(stub_b)},
                capture_output=True, text=True,
            )
            self.assertEqual(r_b.returncode, 1)
            combined_b = r_b.stdout + r_b.stderr
            self.assertNotIn("rolled back", combined_b.lower())
            staging_b = acps_b[0].parent / ".t3-clean-staging"
            self.assertIn(str(staging_b), combined_b)
            bundles_b = list(staging_b.glob("t3-session-cleaner-*"))
            self.assertEqual(len(bundles_b), 1)
            preserved_b = bundles_b[0] / "conversations" / f"{del_b[0]}.db"
            self.assertTrue(preserved_b.is_file())
            self.assertEqual(preserved_b.read_bytes(), b"ORIGINAL_DATA_B")
        finally:
            os.chmod(conv_dir, 0o755)

        r_rest = subprocess.run(["/bin/sh", str(bundles_b[0] / "restore.sh")], capture_output=True, text=True)
        self.assertEqual(r_rest.returncode, 0, r_rest.stdout + r_rest.stderr)
        self.assertTrue(orig_b.is_file())
        self.assertEqual(orig_b.read_bytes(), b"ORIGINAL_DATA_B")

    def test_r02_dry_run_conflicts_with_apply_and_interactive(self):
        t = self.root / "t_r02"
        acps, del_ids = make_fixture(t, del_sizes=(4096,))
        target = acps[0] / "conversations" / f"{del_ids[0]}.db"

        r1 = subprocess.run([str(SCRIPT), "--t3-home", str(t), "-n", "--apply", "-y", "--skip-lsof"], env=self.env, capture_output=True, text=True)
        self.assertNotEqual(r1.returncode, 0)
        self.assertTrue(target.exists())

        r2 = subprocess.run([str(SCRIPT), "--t3-home", str(t), "-i", "-n", "--skip-lsof"], env=self.env, capture_output=True, text=True)
        self.assertNotEqual(r2.returncode, 0)
        self.assertTrue(target.exists())

    def test_r03_cooldown_uses_deleted_at_and_latest_for_multi_parent(self):
        t = self.root / "t_r03"
        acps, _ = make_fixture(t, del_sizes=())
        acp = acps[0]
        db = t / "userdata" / "statev2.sqlite"
        (t / "userdata" / "settings.json").write_text(
            json.dumps({"providerInstances": {"work-gemini": {"driver": "antigravity", "enabled": True}}}),
            encoding="utf-8",
        )
        conn = sqlite3.connect(db)

        now_iso = iso_utc_ago(0.1)
        old_iso = iso_utc_ago(72.0)
        old_mtime = time.time() - 72 * 3600
        new_mtime = time.time() - 60

        u_recent_del = "22222222-2222-2222-2222-000000000011"  # old mtime, just deleted -> cooldown
        u_recent_mt = "22222222-2222-2222-2222-000000000012"   # old deleted_at, new mtime -> cooldown
        u_both_old = "22222222-2222-2222-2222-000000000013"    # both old -> cleanable
        u_bad_date = "22222222-2222-2222-2222-000000000014"    # unparseable deleted_at -> cooldown unless min-age 0
        u_multi_thr = "22222222-2222-2222-2222-000000000015"   # referenced by old & new deleted threads -> latest wins
        u_sub_shared = "22222222-2222-2222-2222-000000000016"  # subagent reachable from both old & new deleted parents -> latest wins
        u_sub_old = "22222222-2222-2222-2222-000000000017"     # subagent of old deleted parent only -> cleanable

        rows = [
            ("td-1", "Recent Del", now_iso, u_recent_del),
            ("td-2", "Recent Mtime", old_iso, u_recent_mt),
            ("td-3", "Both Old", old_iso, u_both_old),
            ("td-4", "Bad Date", "not-a-timestamp", u_bad_date),
            ("td-5a", "Multi Old", old_iso, u_multi_thr),
            ("td-5b", "Multi New", now_iso, u_multi_thr),
        ]
        for tid, title, d_at, uid in rows:
            conn.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)", (tid, title, "antigravity", "antigravity", None, d_at))
            conn.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)", (tid, "antigravity", f"native-thread:{uid}", json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": uid}})))
        conn.commit()
        conn.close()

        for uid, mt in (
            (u_recent_del, old_mtime),
            (u_recent_mt, new_mtime),
            (u_both_old, old_mtime),
            (u_bad_date, old_mtime),
            (u_multi_thr, old_mtime),
            (u_sub_shared, old_mtime),
            (u_sub_old, old_mtime),
        ):
            f = acp / "conversations" / f"{uid}.db"
            f.write_bytes(b"X" * 1024)
            os.utime(f, (mt, mt))

        # Wire u_sub_shared under BOTH u_both_old (old) and u_recent_del (recent); u_sub_old under u_both_old only
        for parent, child in ((u_both_old, u_sub_shared), (u_recent_del, u_sub_shared), (u_both_old, u_sub_old)):
            sdir = acp / "brain" / parent / ".system_generated" / "subagents"
            sdir.mkdir(parents=True, exist_ok=True)
            jfile = sdir / f"{child}.json"
            jfile.write_text(json.dumps({"conversationId": child}))
        for parent in (u_both_old, u_recent_del):
            bdir = acp / "brain" / parent
            for root_d, dirs, files in os.walk(bdir, topdown=False):
                for fn in files:
                    os.utime(os.path.join(root_d, fn), (old_mtime, old_mtime))
                os.utime(root_d, (old_mtime, old_mtime))

        _, reps = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        by_id = {s.uuid: s for s in reps[0].sessions}
        self.assertTrue(by_id[u_recent_del].too_recent)
        self.assertFalse(by_id[u_recent_del].selected)
        self.assertTrue(by_id[u_recent_mt].too_recent)
        self.assertFalse(by_id[u_both_old].too_recent)
        self.assertTrue(by_id[u_both_old].selected)
        self.assertTrue(by_id[u_bad_date].too_recent)
        self.assertTrue(by_id[u_multi_thr].too_recent)
        self.assertTrue(by_id[u_sub_shared].too_recent)
        self.assertFalse(by_id[u_sub_old].too_recent)
        self.assertTrue(by_id[u_sub_old].selected)

        # --min-age 0 disables cooldown even when deleted_at is unparseable
        _, reps0 = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=0, skip_lsof=True)
        by_id0 = {s.uuid: s for s in reps0[0].sessions}
        self.assertFalse(by_id0[u_bad_date].too_recent)
        self.assertTrue(by_id0[u_bad_date].selected)
        self.assertFalse(by_id0[u_recent_del].too_recent)
        self.assertTrue(by_id0[u_recent_del].selected)

    def test_r04_reverify_blocks_mtime_change_cooldown_and_category_change(self):
        t = self.root / "t_r04"
        acps, del_ids = make_fixture(t, del_sizes=(4096, 4096))
        acp = acps[0]
        # Make a 3rd deleted session that is ALREADY in cooldown at preview time
        u_cd = "22222222-2222-2222-2222-000000000099"
        conn = sqlite3.connect(t / "userdata" / "statev2.sqlite")
        conn.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)", ("t-cd", "Cooldown", "antigravity", "antigravity", None, iso_utc_ago(1.0)))
        conn.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)", ("t-cd", "antigravity", f"native-thread:{u_cd}", json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": u_cd}})))
        conn.commit()
        conn.close()
        f_cd = acp / "conversations" / f"{u_cd}.db"
        f_cd.write_bytes(b"C" * 1024)
        cd_mt = time.time() - 3600
        os.utime(f_cd, (cd_mt, cd_mt))

        _, reps = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        by_id = {s.uuid: s for s in reps[0].sessions}
        s_mt = by_id[del_ids[0]]
        s_cat = by_id[del_ids[1]]
        s_cd = by_id[u_cd]
        self.assertTrue(s_cd.too_recent)

        # (1) Cooldown session with NO change -> still approved (e.g. Deep Clean / Custom)
        approved0, blocked0 = mod.reverify_before_execute(t, mod.Translator("en"), [s_cd], skip_lsof=True, min_age_hours=24.0)
        self.assertEqual([s.uuid for s in approved0], [u_cd])
        self.assertEqual(blocked0, [])

        # (2) Mutate: update mtime on s_mt AND on s_cd; turn s_cat from DELETED into UNKNOWN
        os.utime(acp / "conversations" / f"{del_ids[0]}.db", (time.time(), time.time()))
        os.utime(f_cd, (time.time(), time.time()))
        conn = sqlite3.connect(t / "userdata" / "statev2.sqlite")
        conn.execute("DELETE FROM orchestration_v2_projection_provider_threads WHERE thread_id = 't-del-1'")
        conn.commit()
        conn.close()

        approved, blocked = mod.reverify_before_execute(
            t, mod.Translator("en"), [s_mt, s_cat, s_cd], skip_lsof=True, min_age_hours=24.0
        )
        self.assertEqual(approved, [])
        blocked_map = {s.uuid: reason for s, reason in blocked}
        self.assertIn(del_ids[0], blocked_map)
        self.assertIn(del_ids[1], blocked_map)
        self.assertIn(u_cd, blocked_map)

    def test_r05_restore_script_uuid_conflict_and_interrupted_resume(self):
        t = self.root / "t_r05"
        acp = t / "acp"
        conv = acp / "conversations"
        conv.mkdir(parents=True)
        u1 = "55555555-5555-5555-5555-000000000001"
        u2 = "55555555-5555-5555-5555-000000000002"
        u3 = "55555555-5555-5555-5555-000000000003"

        bundle = t / "bundle"
        (bundle / "conversations").mkdir(parents=True)
        # u1: both .db and .db-wal in bundle, but NEW .db already exists at target -> skip ENTIRE u1 group!
        (bundle / "conversations" / f"{u1}.db").write_bytes(b"OLD_DB")
        (bundle / "conversations" / f"{u1}.db-wal").write_bytes(b"OLD_WAL")
        (conv / f"{u1}.db").write_bytes(b"NEW_DB")

        # u2: normal restore -> succeeds
        (bundle / "conversations" / f"{u2}.db").write_bytes(b"U2_DB")

        # u3: unlisted .db-wal already exists at target while bundle has .db -> skip ENTIRE u3 group!
        (bundle / "conversations" / f"{u3}.db").write_bytes(b"U3_DB")
        (conv / f"{u3}.db-wal").write_bytes(b"UNLISTED_WAL")

        entries = [
            {"uuid": u1, "bundle_relpath": f"conversations/{u1}.db", "original_path": str((conv / f"{u1}.db").resolve())},
            {"uuid": u1, "bundle_relpath": f"conversations/{u1}.db-wal", "original_path": str((conv / f"{u1}.db-wal").resolve())},
            {"uuid": u2, "bundle_relpath": f"conversations/{u2}.db", "original_path": str((conv / f"{u2}.db").resolve())},
            {"uuid": u3, "bundle_relpath": f"conversations/{u3}.db", "original_path": str((conv / f"{u3}.db").resolve())},
        ]
        rsh = bundle / "restore.sh"
        rsh.write_text(mod.build_restore_script(entries, acp.resolve()))
        rsh.chmod(0o755)
        res = subprocess.run(["/bin/sh", str(rsh)], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual((conv / f"{u1}.db").read_bytes(), b"NEW_DB")
        self.assertFalse((conv / f"{u1}.db-wal").exists(), "Old WAL must NOT be placed next to new DB")
        self.assertTrue((conv / f"{u2}.db").exists())
        self.assertFalse((conv / f"{u3}.db").exists(), "Unlisted sidecar at target must block group")

        # Interrupted move / interrupted restore resume: u4 has .db in bundle, .db-wal in manifest & at target (not in bundle) -> NOT a conflict!
        u4 = "55555555-5555-5555-5555-000000000004"
        b2 = t / "bundle2"
        (b2 / "conversations").mkdir(parents=True)
        (b2 / "conversations" / f"{u4}.db").write_bytes(b"U4_DB")
        (conv / f"{u4}.db-wal").write_bytes(b"U4_WAL_STILL_AT_TARGET")
        e2 = [
            {"uuid": u4, "bundle_relpath": f"conversations/{u4}.db", "original_path": str((conv / f"{u4}.db").resolve())},
            {"uuid": u4, "bundle_relpath": f"conversations/{u4}.db-wal", "original_path": str((conv / f"{u4}.db-wal").resolve())},
        ]
        rsh2 = b2 / "restore.sh"
        rsh2.write_text(mod.build_restore_script(e2, acp.resolve()))
        rsh2.chmod(0o755)
        res2 = subprocess.run(["/bin/sh", str(rsh2)], capture_output=True, text=True)
        self.assertEqual(res2.returncode, 0, res2.stdout + res2.stderr)
        self.assertTrue((conv / f"{u4}.db").exists())
        self.assertEqual((conv / f"{u4}.db-wal").read_bytes(), b"U4_WAL_STILL_AT_TARGET")

    def test_r06_summaries_restore_merges_rows_and_checks_lsof(self):
        t = self.root / "t_r06"
        orphans = ("33333333-3333-3333-3333-000000000001",)
        acps, _ = make_fixture(t, del_sizes=(), orphan_ids=orphans)
        sdb = acps[0] / "conversation_summaries.db"

        r = subprocess.run([str(SCRIPT), "--t3-home", str(t), "--apply", "-y", "--prune-summaries", "--skip-lsof"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        backup = next(self.trash_dir.glob("t3-session-cleaner-summaries-backup-*"))
        restore_sh = backup / "restore.sh"

        # Add a NEW row after backup; restore must keep new row AND bring back pruned row
        u_new = "66666666-6666-6666-6666-000000000001"
        conn = sqlite3.connect(sdb)
        conn.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?)", (u_new, "Post-backup", 7, "2026-11-25", ""))
        # A NULL id in the live table must not make the restore silently skip every row.
        conn.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?)", (None, "Null id", 1, "2026-11-25", ""))
        conn.commit()
        conn.close()

        # (1) Missing/failing open-file check -> refused (lsof on macOS, /proc on Linux)
        if sys.platform == "darwin":
            no_lsof_env = {**self.env, "PATH": "/nonexistent_dir_xyz"}
            r_nolsof = subprocess.run(["/bin/sh", str(restore_sh)], env=no_lsof_env, capture_output=True, text=True)
            self.assertNotEqual(r_nolsof.returncode, 0)

            bad_lsof_dir = self.root / "bad_lsof_bin"
            bad_lsof_dir.mkdir()
            bad_lsof = bad_lsof_dir / "lsof"
            bad_lsof.write_text("#!/bin/sh\necho 'permission denied' >&2\nexit 2\n")
            bad_lsof.chmod(0o755)
            r_badlsof = subprocess.run(["/bin/sh", str(restore_sh)], env={**self.env, "PATH": f"{bad_lsof_dir}:{os.environ['PATH']}"}, capture_output=True, text=True)
            self.assertNotEqual(r_badlsof.returncode, 0)
        else:
            r_noproc = subprocess.run(
                ["/bin/sh", str(restore_sh)],
                env={**self.env, "T3_CLEAN_PROC_ROOT": str(self.root / "missing_proc")},
                capture_output=True, text=True,
            )
            self.assertNotEqual(r_noproc.returncode, 0)

        # (2b) T3 still running (statev2.sqlite open) even though nobody holds the index -> refused
        hold = sqlite3.connect(t / "userdata" / "statev2.sqlite")
        hold.execute("SELECT count(*) FROM orchestration_v2_projection_threads").fetchone()
        try:
            r_t3 = subprocess.run(["/bin/sh", str(restore_sh)], env=self.env, capture_output=True, text=True)
        finally:
            hold.close()
        self.assertNotEqual(r_t3.returncode, 0)
        self.assertIn("may still be running", r_t3.stderr)

        # (3) Normal merge restore -> restores orphan row AND keeps u_new
        r_merge = subprocess.run(["/bin/sh", str(restore_sh)], env=self.env, capture_output=True, text=True)
        self.assertEqual(r_merge.returncode, 0, r_merge.stdout + r_merge.stderr)
        self.assertIn("1", r_merge.stdout)
        conn = sqlite3.connect(sdb)
        ids = {row[0] for row in conn.execute("SELECT conversation_id FROM conversation_summaries").fetchall()}
        conn.close()
        self.assertIn(orphans[0], ids)
        self.assertIn(u_new, ids)

        # (4) Constraint violation (e.g. CHECK) must roll back transaction and leave target DB unchanged
        t_chk = self.root / "t_r06_chk"
        trash_chk = self.root / "trash_r06_chk"
        stub_chk = make_stub_trash(self.root / "bin", trash_chk, name="trash_r06_chk")
        u_del_valid = "33333333-3333-3333-3333-000000000099"
        acps_c, _ = make_fixture(t_chk, del_sizes=(), orphan_ids=orphans)
        # Add a deleted thread row (step_count=3) so backup has BOTH a valid row (3) and a CHECK-failing row (0)
        c_t3 = sqlite3.connect(t_chk / "userdata" / "statev2.sqlite")
        c_t3.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)", ("t-chk-del", "Chk", "antigravity", "antigravity", None, iso_utc_ago(72)))
        c_t3.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)", ("t-chk-del", "antigravity", f"native-thread:{u_del_valid}", json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": u_del_valid}})))
        c_t3.commit()
        c_t3.close()
        sdb_c = acps_c[0] / "conversation_summaries.db"
        cc0 = sqlite3.connect(sdb_c)
        cc0.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?)", (u_del_valid, "Valid", 3, "2026-11-20", ""))
        cc0.commit()
        cc0.close()

        r_c = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t_chk), "--apply", "-y", "--prune-summaries", "--skip-lsof"],
            env={**self.env, "T3_CLEAN_TRASH_BIN": str(stub_chk)},
            capture_output=True, text=True,
        )
        self.assertEqual(r_c.returncode, 0, r_c.stdout + r_c.stderr)
        b_c = next(trash_chk.glob("t3-session-cleaner-summaries-backup-*"))
        # Recreate target table with strict CHECK(step_count > 0) so restoring 0-step orphan fails transaction
        sdb_c.unlink()
        for suf in ("-wal", "-shm", "-journal"):
            p = Path(str(sdb_c) + suf)
            if p.exists():
                p.unlink()
        cc = sqlite3.connect(sdb_c)
        cc.execute(
            "CREATE TABLE conversation_summaries "
            "(conversation_id TEXT PRIMARY KEY, title TEXT, step_count INT CHECK(step_count > 0), last_modified_time TEXT, parent_conversation_id TEXT)"
        )
        cc.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?)", ("11111111-1111-1111-1111-111111111111", "Active", 5, "2026-11-25", ""))
        cc.commit()
        cc.close()
        r_chk_fail = subprocess.run(["/bin/sh", str(b_c / "restore.sh")], env=self.env, capture_output=True, text=True)
        self.assertNotEqual(r_chk_fail.returncode, 0)
        cc = sqlite3.connect(sdb_c)
        self.assertEqual(cc.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0], 1)
        cc.close()

        # (5) Target DB with extra column still restores via explicit column mapping; missing backup column is refused.
        conn = sqlite3.connect(sdb)
        conn.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?", (orphans[0],))
        conn.execute("ALTER TABLE conversation_summaries ADD COLUMN extra_col TEXT")
        conn.commit()
        conn.close()
        r_addcol = subprocess.run(["/bin/sh", str(restore_sh)], env=self.env, capture_output=True, text=True)
        self.assertEqual(r_addcol.returncode, 0, r_addcol.stdout + r_addcol.stderr)
        conn = sqlite3.connect(sdb)
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM conversation_summaries WHERE conversation_id = ?", (orphans[0],)).fetchone()[0],
            1,
        )
        conn.execute("DROP TABLE conversation_summaries")
        conn.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT)")
        conn.commit()
        conn.close()
        r_mismatch = subprocess.run(["/bin/sh", str(restore_sh)], env=self.env, capture_output=True, text=True)
        self.assertNotEqual(r_mismatch.returncode, 0)

        # (6) Target DB missing -> refused, never recreated
        for suf in ("", "-wal", "-shm", "-journal"):
            p = Path(str(sdb) + suf)
            if p.exists():
                p.unlink()
        r_missing = subprocess.run(["/bin/sh", str(restore_sh)], env=self.env, capture_output=True, text=True)
        self.assertNotEqual(r_missing.returncode, 0)
        self.assertFalse(sdb.exists())

    def test_r07_agy_handle_and_probe_error_block_index_prune_while_statev2_open_allows_it(self):
        t = self.root / "t_r07"
        orphans = ("33333333-3333-3333-3333-000000000001",)
        acps, _ = make_fixture(t, del_sizes=(), orphan_ids=orphans)
        state_db = t / "userdata" / "statev2.sqlite"
        sdb = acps[0] / "conversation_summaries.db"

        # (1) Holding ONLY statev2.sqlite open (no agy, no index handles) no longer marks Antigravity busy.
        state_holder = subprocess.Popen(
            [sys.executable, "-c", f"import sys, time; f = open({str(state_db)!r}, 'rb'); print('READY', flush=True); time.sleep(30)"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(state_holder.stdout.readline().strip(), "READY")
            _, reps_s = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=False)
            snap_s = mod.build_menu_snapshot(reps_s)
            self.assertFalse(snap_s.profiles_busy, "Open statev2.sqlite alone must not block index prune")
        finally:
            state_holder.terminate()
            state_holder.wait(timeout=3)
            state_holder.stdout.close()
            state_holder.stderr.close()

        # (2) Holding conversation_summaries.db open blocks index prune without touching the DB.
        holder = subprocess.Popen(
            [sys.executable, "-c", f"import sys, time; f = open({str(sdb)!r}, 'rb'); print('READY', flush=True); time.sleep(30)"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), "READY")
            _, reps = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=False)
            snap = mod.build_menu_snapshot(reps)
            self.assertTrue(snap.profiles_busy, "Open conversation_summaries.db must mark profile busy")

            r_skip = subprocess.run([str(SCRIPT), "--t3-home", str(t), "--apply", "-y", "--prune-summaries"], env=self.env, capture_output=True, text=True)
            self.assertEqual(r_skip.returncode, 0)
            self.assertIn("Antigravity (agy)", r_skip.stdout)
            c = sqlite3.connect(sdb)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0], 2)
            c.close()
        finally:
            holder.terminate()
            holder.wait(timeout=3)
            holder.stdout.close()
            holder.stderr.close()

        # Failing open-file check must also refuse index prune (lsof on macOS, /proc on Linux)
        if sys.platform == "darwin":
            bad_lsof_dir = self.root / "r07_bad_lsof"
            bad_lsof_dir.mkdir()
            bad_lsof = bad_lsof_dir / "lsof"
            bad_lsof.write_text("#!/bin/sh\necho 'lsof error' >&2\nexit 2\n")
            bad_lsof.chmod(0o755)
            bad_env = {**self.env, "PATH": f"{bad_lsof_dir}:{os.environ['PATH']}"}
        else:
            bad_env = {**self.env, "T3_CLEAN_PROC_ROOT": str(self.root / "missing_proc")}
        r_bad = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t), "--apply", "-y", "--prune-summaries"],
            env=bad_env,
            capture_output=True, text=True,
        )
        self.assertEqual(r_bad.returncode, 2)
        c = sqlite3.connect(sdb)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0], 2)
        c.close()

        # Review #3 regression: allowed_orphan_ids strictly bounds _index_jobs so newly appearing orphans are NEVER pruned!
        t_bnd = self.root / "t_idx_bound"
        u_conf = "33333333-3333-3333-3333-0000000000a1"
        u_new = "33333333-3333-3333-3333-0000000000a2"
        acps_b, _ = make_fixture(t_bnd, del_sizes=(), orphan_ids=(u_conf, u_new))
        jobs_b = list(
            mod._index_jobs(
                t_bnd, {}, mod.Translator("en"),
                only_cleaned=False, min_age_hours=24.0,
                allowed_orphan_ids={acps_b[0].resolve(): {u_conf}},
            )
        )
        self.assertEqual(len(jobs_b), 1)
        self.assertEqual(jobs_b[0][1], [u_conf], "Unconfirmed newly appearing orphan must be excluded")

        # Once holder exits, tool's own read-only connections must NOT trigger false positive
        r_ok = subprocess.run([str(SCRIPT), "--t3-home", str(t), "--apply", "-y", "--prune-summaries"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        c = sqlite3.connect(sdb)
        self.assertEqual(c.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0], 1)
        c.close()

    def test_r08_process_check_does_not_ignore_t3_session_cleaner_in_other_pid(self):
        prof = self.root / "fake_profile_hash"
        prof.mkdir()
        self.assertEqual(mod.is_profile_in_use_by_process(prof), (False, None))
        holder = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)", str(prof.resolve()), "/tmp/t3-session-cleaner"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            time.sleep(0.15)
            self.assertEqual(mod.is_profile_in_use_by_process(prof), (True, None))
        finally:
            holder.terminate()
            holder.wait(timeout=3)

    def test_r09_yes_flag_does_not_bypass_tui_confirmation(self):
        t = self.root / "t_r09"
        acps, del_ids = make_fixture(t, del_sizes=(4096,))
        target = acps[0] / "conversations" / f"{del_ids[0]}.db"

        rc, caps = run_pty(
            [str(SCRIPT), "--t3-home", str(t), "-i", "-y", "--skip-lsof", "--lang", "en"],
            self.env,
            cols=92,
            rows=26,
            steps=[
                (b"\r", "Confirm Cleanup"),
                (b"n", "Cancelled."),
                b"q",
            ],
        )
        self.assertEqual(rc, 0)
        self.assertIn("Confirm Cleanup", strip_ansi(caps[1]))
        self.assertIn("Cancelled.", strip_ansi(caps[2]))
        self.assertTrue(target.exists(), "-y must not bypass TUI confirmation")

    def test_r10_staging_manifest_and_restore_written_before_move_and_warning_has_path(self):
        t = self.root / "t_r10"
        acps, del_ids = make_fixture(t, del_sizes=(4096,))
        acp = acps[0]
        f1 = acp / "conversations" / f"{del_ids[0]}.db"
        f2 = acp / "conversations" / f"{del_ids[0]}.db-wal"
        f2.write_bytes(b"WAL_PART")
        old_ts = time.time() - 72 * 3600
        os.utime(f2, (old_ts, old_ts))

        _, reps = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen = [s for s in reps[0].sessions if s.selected]

        real_rename = os.rename
        calls = {"n": 0}

        def abort_on_second(src, dst):
            calls["n"] += 1
            if calls["n"] == 2:
                raise SystemExit(99)
            return real_rename(src, dst)

        with mock.patch.dict(os.environ, {"T3_CLEAN_TRASH_BIN": str(self.trash_stub)}):
            with mock.patch("os.rename", side_effect=abort_on_second):
                with self.assertRaises(SystemExit):
                    mod.trash_profile_bundle(acp, chosen, mod.Translator("en"), ts="2026-11-25_000000", multi_profile=False)

        staging = acp.parent / ".t3-clean-staging"
        bundles = list(staging.glob("t3-session-cleaner-*"))
        self.assertEqual(len(bundles), 1)
        bundle_with = bundles[0]
        self.assertTrue((bundle_with / "manifest.json").is_file())
        self.assertTrue((bundle_with / "restore.sh").is_file())

        # Mixed staging dir: one bundle WITH restore.sh + one bundle WITHOUT restore.sh
        bundle_without = staging / "manual-leftover-bundle"
        bundle_without.mkdir()
        (bundle_without / "orphan.db").write_bytes(b"KEEP")

        r_warn = subprocess.run([str(SCRIPT), "--t3-home", str(t), "-n", "--skip-lsof"], env=self.env, capture_output=True, text=True)
        lines_warn = r_warn.stdout.splitlines()
        with_lines = [l for l in lines_warn if str(bundle_with) in l]
        without_lines = [l for l in lines_warn if str(bundle_without) in l]
        self.assertEqual(len(with_lines), 1, f"Expected dedicated warning for bundle_with:\n{r_warn.stdout}")
        self.assertIn("restore.sh", with_lines[0])
        self.assertEqual(len(without_lines), 1, f"Expected dedicated warning for bundle_without:\n{r_warn.stdout}")
        self.assertNotIn("restore.sh", without_lines[0])
        self.assertIn("do not delete", without_lines[0].lower())

        r_rest = subprocess.run(["/bin/sh", str(bundle_with / "restore.sh")], capture_output=True, text=True)
        self.assertEqual(r_rest.returncode, 0, r_rest.stdout + r_rest.stderr)
        self.assertTrue(f1.exists() and f2.exists())

        # Conflicting restore skips group, exits 0, and warns not to delete bundle dir
        conflict_bundle = self.root / "r10_conflict_bundle"
        (conflict_bundle / "conversations").mkdir(parents=True)
        (conflict_bundle / "conversations" / f"{del_ids[0]}.db").write_bytes(b"OLD_COPY")
        crsh = conflict_bundle / "restore.sh"
        crsh.write_text(mod.build_restore_script([
            {"uuid": del_ids[0], "bundle_relpath": f"conversations/{del_ids[0]}.db", "original_path": str(f1.resolve())},
        ], acps[0].resolve()))
        crsh.chmod(0o755)
        r_skip = subprocess.run(["/bin/sh", str(crsh)], capture_output=True, text=True)
        self.assertEqual(r_skip.returncode, 0, r_skip.stdout + r_skip.stderr)
        self.assertIn("do not delete", r_skip.stdout.lower())
        m_bundle = re.search(r"remain only in (.+?) — do not delete", r_skip.stdout)
        self.assertIsNotNone(m_bundle, f"Expected bundle path in warning:\n{r_skip.stdout}")
        self.assertEqual(Path(m_bundle.group(1)).resolve(), conflict_bundle.resolve())

    def test_r11_execute_cleanup_catches_contract_error_returns_2(self):
        # Case 1: statev3 appears before reverify -> returns 2, no traceback, files untouched
        t1 = self.root / "t_r11a"
        acps1, del1 = make_fixture(t1, del_sizes=(4096,))
        _, reps1 = mod.build_plan(t1, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen1 = [s for s in reps1[0].sessions if s.selected]
        (t1 / "userdata" / "statev3.sqlite").write_bytes(b"")
        err_buf, out_buf = io.StringIO(), io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            rc1 = mod.execute_cleanup(t1, chosen1, prune_summaries=False, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en"))
        self.assertEqual(rc1, 2)
        self.assertNotIn("Traceback", err_buf.getvalue())
        self.assertTrue((acps1[0] / "conversations" / f"{del1[0]}.db").exists())

        # Case 2: files already trashed, then statev3 appears before index prune -> reports bundle & freed bytes AND returns 2
        t2 = self.root / "t_r11b"
        acps2, del2 = make_fixture(t2, del_sizes=(4096,), orphan_ids=("33333333-3333-3333-3333-000000000001",))
        _, reps2 = mod.build_plan(t2, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen2 = [s for s in reps2[0].sessions if s.selected]

        stub_drop_v3 = self.root / "bin" / "trash_drop_v3"
        stub_drop_v3.write_text(
            "#!/usr/bin/env python3\n"
            "import shutil, sys\n"
            "from pathlib import Path\n"
            f"dst_root = Path({str(self.trash_dir)!r})\n"
            "for a in sys.argv[1:]:\n"
            "    if a.startswith('-'): continue\n"
            "    shutil.move(a, str(dst_root / Path(a).name))\n"
            f"Path({str(t2 / 'userdata' / 'statev3.sqlite')!r}).write_bytes(b'')\n"
        )
        stub_drop_v3.chmod(0o755)
        err2, out2 = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"T3_CLEAN_TRASH_BIN": str(stub_drop_v3)}):
            with redirect_stdout(out2), redirect_stderr(err2):
                rc2 = mod.execute_cleanup(t2, chosen2, prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en"))
        self.assertEqual(rc2, 2)
        self.assertIn("Moved bundle to Trash", out2.getvalue())
        self.assertIn("4.0 KB", out2.getvalue())

        # Case 3: index-only prune (no files chosen) still trips the circuit breaker if T3 data drifts after preview
        t3 = self.root / "t_r11c"
        orphan = "33333333-3333-3333-3333-000000000001"
        acps3, _ = make_fixture(t3, del_sizes=(), orphan_ids=(orphan,))
        _, reps3 = mod.build_plan(t3, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        drift = "99999999-9999-9999-9999-999999999999"
        c3 = sqlite3.connect(t3 / "userdata" / "statev2.sqlite")
        c3.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET provider_thread_id=?, payload_json=? WHERE thread_id='t-act'",
            (f"native-thread:{drift}", json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": drift}})),
        )
        c3.commit()
        c3.close()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err3:
            rc3 = mod.execute_cleanup(t3, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en"))
        self.assertEqual(rc3, 2)
        self.assertIn("circuit breaker", err3.getvalue())
        c3 = sqlite3.connect(acps3[0] / "conversation_summaries.db")
        self.assertEqual(c3.execute("SELECT count(*) FROM conversation_summaries WHERE conversation_id=?", (orphan,)).fetchone()[0], 1)
        c3.close()

    def test_r12_multiprofile_partial_failure_reports_separately_and_skips_index(self):
        t = self.root / "t_r12"
        orphans = ("33333333-3333-3333-3333-000000000001",)
        acps, del_ids = make_fixture(t, del_sizes=(4096,), orphan_ids=orphans, multi_profile=True)
        # Put a deleted session on profile 2 as well
        f_p2 = acps[1] / "conversations" / f"{del_ids[0]}.db"
        f_p2.write_bytes(b"P" * 2048)
        old_ts = time.time() - 72 * 3600
        os.utime(f_p2, (old_ts, old_ts))

        # Stub trash succeeds for aaaa1111, fails for cccc3333
        stub_partial = self.root / "bin" / "trash_partial"
        stub_partial.write_text(
            "#!/usr/bin/env python3\n"
            "import shutil, sys\n"
            "from pathlib import Path\n"
            f"dst_root = Path({str(self.trash_dir)!r})\n"
            "for a in sys.argv[1:]:\n"
            "    if a.startswith('-'): continue\n"
            "    if 'cccc3333' in a:\n"
            "        sys.stderr.write('disk full on profile 2\\n')\n"
            "        sys.exit(1)\n"
            "    shutil.move(a, str(dst_root / Path(a).name))\n"
        )
        stub_partial.chmod(0o755)
        r = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t), "--apply", "-y", "--prune-summaries", "--skip-lsof"],
            env={**self.env, "T3_CLEAN_TRASH_BIN": str(stub_partial)},
            capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 1)
        self.assertIn("aaaa1111", r.stdout)
        self.assertIn("cccc3333", r.stderr)
        self.assertIn("moved 1 session(s) (4.0 KB) to Trash; empty Trash to free space.", r.stdout)
        self.assertNotIn("moved 2 session(s)", r.stdout)
        for acp in acps:
            c = sqlite3.connect(acp / "conversation_summaries.db")
            ids = {row[0] for row in c.execute("SELECT conversation_id FROM conversation_summaries").fetchall()}
            c.close()
            self.assertIn(orphans[0], ids)

    def test_r13_noninteractive_apply_without_yes_exits_1(self):
        t = self.root / "t_r13"
        make_fixture(t, del_sizes=(4096,))
        r = subprocess.run([str(SCRIPT), "--t3-home", str(t), "--apply", "--skip-lsof"], env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)

        rc_tty, _ = run_pty(
            [str(SCRIPT), "--t3-home", str(t), "--apply", "--skip-lsof"],
            self.env,
            steps=[b"n\r"],
        )
        self.assertEqual(rc_tty, 0)

    def test_r14_delete_failure_reports_backup_name(self):
        orphans = ("33333333-3333-3333-3333-000000000001",)
        real_connect = sqlite3.connect

        t2 = self.root / "t_r14b"
        make_fixture(t2, del_sizes=(), orphan_ids=orphans)
        _, reps2 = mod.build_plan(t2, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)

        class DeleteFailConn:
            def __init__(self, inner):
                self._inner = inner

            def cursor(self):
                inner_cur = self._inner.cursor()

                class Cur:
                    def __getattr__(self, k):
                        return getattr(inner_cur, k)

                    def execute(self, sql, *a, **kw):
                        if sql.strip().upper().startswith("DELETE"):
                            raise sqlite3.OperationalError("simulated delete lock")
                        return inner_cur.execute(sql, *a, **kw)

                return Cur()

            def __getattr__(self, k):
                return getattr(self._inner, k)

        def connect_del_fail(path, *a, **kw):
            c = real_connect(path, *a, **kw)
            if "mode=rw" in str(path) and "conversation_summaries.db" in str(path) and ".t3-clean-staging" not in str(path):
                return DeleteFailConn(c)
            return c

        out2, err2 = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"T3_CLEAN_TRASH_BIN": str(self.trash_stub)}):
            with mock.patch("sqlite3.connect", side_effect=connect_del_fail):
                with redirect_stdout(out2), redirect_stderr(err2):
                    rc2 = mod.execute_cleanup(t2, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en"))
        self.assertEqual(rc2, 1)
        self.assertIn("t3-session-cleaner-summaries-backup-", out2.getvalue() + err2.getvalue())

    def test_r15_min_age_rejects_nan_inf_and_negative(self):
        t = self.root / "t_r15"
        acps, del_ids = make_fixture(t, del_sizes=(4096,), del_age_hours=1.0)
        target = acps[0] / "conversations" / f"{del_ids[0]}.db"
        for bad in ("nan", "inf", "-inf", "-1"):
            r = subprocess.run([str(SCRIPT), "--t3-home", str(t), "--min-age", bad, "--apply", "-y", "--skip-lsof"], env=self.env, capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0, f"--min-age {bad} must fail")
            self.assertTrue(target.exists())
        for good in ("0", "0.5"):
            r = subprocess.run([str(SCRIPT), "--t3-home", str(t), "--min-age", good, "-n", "--skip-lsof"], env=self.env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, f"--min-age {good} must succeed")

    def test_r16_restore_mkdir_failure_exits_nonzero(self):
        t = self.root / "t_r16"
        bundle = t / "bundle"
        u = "77777777-7777-7777-7777-000000000001"
        (bundle / "conversations").mkdir(parents=True)
        src = bundle / "conversations" / f"{u}.db"
        src.write_bytes(b"KEEP_ME")
        # Make target parent a regular file so mkdir -p fails
        blocker = t / "not_a_dir"
        blocker.write_text("file")
        dst = blocker / "conversations" / f"{u}.db"

        rsh = bundle / "restore.sh"
        rsh.write_text(mod.build_restore_script([{"uuid": u, "bundle_relpath": f"conversations/{u}.db", "original_path": str(dst)}], blocker))
        rsh.chmod(0o755)
        res = subprocess.run(["/bin/sh", str(rsh)], capture_output=True, text=True)
        self.assertNotEqual(res.returncode, 0)
        self.assertTrue(src.exists())

    def test_r18_title_strips_terminal_control_chars(self):
        t = self.root / "t_r18"
        acps, del_ids = make_fixture(t, del_sizes=(4096,))
        evil_title = "\x1b[2J\x1b[H\x07\x7f\x9b2J测试🚀"
        conn = sqlite3.connect(t / "userdata" / "statev2.sqlite")
        conn.execute("UPDATE orchestration_v2_projection_threads SET title = ? WHERE thread_id = 't-del-0'", (evil_title,))
        conn.commit()
        conn.close()

        r = subprocess.run([str(SCRIPT), "--t3-home", str(t), "-n", "--no-color", "--skip-lsof"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        for ctrl in ("\x1b", "\x07", "\x7f", "\x9b"):
            self.assertNotIn(ctrl, r.stdout)
        self.assertIn("测试🚀", r.stdout)

        # Confirm page in TUI also strips control chars from title
        rc_tui, caps_tui = run_pty(
            [str(SCRIPT), "--t3-home", str(t), "--no-color", "--skip-lsof", "--lang", "en"],
            self.env, cols=92, rows=26,
            steps=[b"\r", b"\x1b", b"q"],
        )
        self.assertEqual(rc_tui, 0)
        conf_frame = strip_ansi(caps_tui[1].split("\x1b[H")[-1])
        for ctrl in ("\x07", "\x7f", "\x9b"):
            self.assertNotIn(ctrl, conf_frame)
        self.assertNotIn("[2J", conf_frame)
        self.assertIn("测试🚀", conf_frame)

    def test_q01_narrowed_index_prune_rules_and_staging_skip(self):
        t = self.root / "t_q01"
        acps, _ = make_fixture(t, del_sizes=(), multi_profile=True)
        acp = acps[0]

        u_del = "88888888-8888-8888-8888-000000000001"       # deleted in T3, no disk -> prune
        u_del_sub = "88888888-8888-8888-8888-000000000002"   # subagent of u_del, no disk -> prune
        u_sup = "88888888-8888-8888-8888-000000000003"       # superseded in T3, no disk -> prune
        u_shell = "88888888-8888-8888-8888-000000000004"     # 0-step empty title, no T3 evidence -> prune
        u_keep_steps = "88888888-8888-8888-8888-000000000005"  # steps=5, empty title, no T3 -> KEEP
        u_keep_title = "88888888-8888-8888-8888-000000000006"  # steps=0, has title, no T3 -> KEEP
        u_unk_disk = "88888888-8888-8888-8888-000000000007"    # UNKNOWN on disk (steps=4, title="Unk") -> prunable ONLY if cleaned this run

        conn = sqlite3.connect(t / "userdata" / "statev2.sqlite")
        conn.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)", ("t-q-del", "Q Del", "antigravity", "antigravity", None, iso_utc_ago(72)))
        conn.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)", ("t-q-del", "antigravity", f"native-thread:{u_del}", json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": u_del}})))
        conn.execute("INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)", ("t-act", "antigravity", json.dumps({"nativeThreadId": u_sup})))
        conn.commit()
        conn.close()

        f_unk = acp / "conversations" / f"{u_unk_disk}.db"
        f_unk.write_bytes(b"U" * 1024)
        old_ts = time.time() - 72 * 3600
        os.utime(f_unk, (old_ts, old_ts))

        sconn = sqlite3.connect(acp / "conversation_summaries.db")
        for cid, title, steps, parent in (
            (u_del, "Deleted", 10, ""),
            (u_del_sub, "Del Sub", 3, u_del),
            (u_sup, "Superseded", 8, ""),
            (u_shell, "", 0, ""),
            (u_keep_steps, "", 5, ""),
            (u_keep_title, "Important", 0, ""),
            (u_unk_disk, "Unk", 4, ""),
        ):
            sconn.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?)", (cid, title, steps, "2026-11-20", parent))
        sconn.commit()
        sconn.close()

        # Profile 1 has a staging leftover + 1 empty shell row -> must be skipped during prune with reason
        st_p2 = acps[1].parent / ".t3-clean-staging" / "leftover-bundle"
        st_p2.mkdir(parents=True)
        (st_p2 / "marker").write_text("x")
        sconn2 = sqlite3.connect(acps[1] / "conversation_summaries.db")
        sconn2.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?)", (u_shell, "", 0, "", ""))
        sconn2.commit()
        sconn2.close()

        _, reps = mod.build_plan(t, include_superseded=False, include_unknown=True, min_age_hours=24, skip_lsof=True)
        self.assertEqual(set(reps[0].index.orphan_summary_ids), {u_del, u_del_sub, u_sup, u_shell})
        chosen = [s for s in reps[0].sessions if s.selected]
        self.assertEqual([s.uuid for s in chosen], [u_unk_disk])
        self.assertEqual(mod.estimate_pruned_summaries(reps, chosen), 5)

        r = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t), "--apply", "-y", "--include-unknown", "--prune-summaries", "--skip-lsof"],
            env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(".t3-clean-staging", r.stdout)

        sconn = sqlite3.connect(acp / "conversation_summaries.db")
        rem0 = {row[0] for row in sconn.execute("SELECT conversation_id FROM conversation_summaries").fetchall()}
        sconn.close()
        self.assertEqual(rem0, {"11111111-1111-1111-1111-111111111111", u_keep_steps, u_keep_title})

        sconn2 = sqlite3.connect(acps[1] / "conversation_summaries.db")
        rem1 = {row[0] for row in sconn2.execute("SELECT conversation_id FROM conversation_summaries").fetchall()}
        sconn2.close()
        self.assertIn(u_shell, rem1)

        # Missing step_count or title column must NEVER be treated as empty shell
        t_nocol = self.root / "t_q01_nocol"
        acps_nc, _ = make_fixture(t_nocol, del_sizes=())
        sdb_nc = acps_nc[0] / "conversation_summaries.db"
        sdb_nc.unlink()
        c_nc = sqlite3.connect(sdb_nc)
        c_nc.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY)")
        c_nc.execute("INSERT INTO conversation_summaries VALUES (?)", (u_shell,))
        c_nc.commit()
        c_nc.close()
        _, reps_nc = mod.build_plan(t_nocol, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        self.assertEqual(reps_nc[0].index.orphan_summary_ids, [])

    def test_r19_rollback_skips_conflicting_uuid_group_preserving_wal(self):
        t = self.root / "t_r19"
        acps, del_ids = make_fixture(t, del_sizes=(4096, 2048))
        acp = acps[0]
        conv = acp / "conversations"
        u1, u2 = del_ids[0], del_ids[1]
        u1_db = conv / f"{u1}.db"
        u1_wal = conv / f"{u1}.db-wal"
        u2_db = conv / f"{u2}.db"

        # Create a genuine uncheckpointed SQLite WAL file reliably across Python 3.9 and 3.12
        u1_db.unlink()
        wal_src = self.root / "r19_wal_src.db"
        c_old = sqlite3.connect(wal_src)
        c_old.execute("PRAGMA journal_mode=WAL")
        c_old.execute("PRAGMA wal_autocheckpoint=0")
        c_old.execute("CREATE TABLE old_tbl (x INT)")
        c_old.execute("INSERT INTO old_tbl VALUES (42)")
        c_old.commit()
        u1_db.write_bytes(wal_src.read_bytes())
        u1_wal.write_bytes(Path(str(wal_src) + "-wal").read_bytes())
        c_old.close()
        old_ts = time.time() - 72 * 3600
        for p in conv.iterdir():
            os.utime(p, (old_ts, old_ts))

        stub_recreate = self.root / "bin" / "trash_r19"
        stub_recreate.write_text(
            "#!/usr/bin/env python3\n"
            "import sqlite3, sys\n"
            f"c = sqlite3.connect({str(u1_db)!r})\n"
            "c.execute('CREATE TABLE new_tbl (y INT)')\n"
            "c.execute('INSERT INTO new_tbl VALUES (99)')\n"
            "c.commit()\n"
            "c.close()\n"
            "sys.stderr.write('simulated trash fail\\n')\n"
            "sys.exit(1)\n"
        )
        stub_recreate.chmod(0o755)
        r = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t), "--apply", "-y", "--skip-lsof"],
            env={**self.env, "T3_CLEAN_TRASH_BIN": str(stub_recreate)},
            capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 1)
        self.assertFalse(u1_wal.exists(), "Old WAL must NOT be rolled back next to recreated u1.db")
        c_new = sqlite3.connect(u1_db)
        tables = {row[0] for row in c_new.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        c_new.close()
        self.assertEqual(tables, {"new_tbl"})
        self.assertTrue(u2_db.exists(), "Non-conflicting u2 must still roll back normally")

        staging = acp.parent / ".t3-clean-staging"
        bundles = list(staging.glob("t3-session-cleaner-*"))
        self.assertEqual(len(bundles), 1)
        self.assertTrue((bundles[0] / "conversations" / f"{u1}.db").is_file())
        self.assertTrue((bundles[0] / "conversations" / f"{u1}.db-wal").is_file())
        self.assertIn(str(bundles[0]), r.stdout + r.stderr)

        # Also test unlisted sidecar conflict during rollback: u_only had only .db moved,
        # during trash failure an unlisted .db-wal appears at target -> u_only.db must stay in staging
        t2 = self.root / "t_r19b"
        acps2, del2 = make_fixture(t2, del_sizes=(4096,))
        u_only = del2[0]
        unlisted_wal = acps2[0] / "conversations" / f"{u_only}.db-wal"
        stub_unlisted = self.root / "bin" / "trash_r19_unlisted"
        stub_unlisted.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "from pathlib import Path\n"
            f"Path({str(unlisted_wal)!r}).write_bytes(b'UNLISTED_WAL')\n"
            "sys.exit(1)\n"
        )
        stub_unlisted.chmod(0o755)
        r2 = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t2), "--apply", "-y", "--skip-lsof"],
            env={**self.env, "T3_CLEAN_TRASH_BIN": str(stub_unlisted)},
            capture_output=True, text=True,
        )
        self.assertEqual(r2.returncode, 1)
        self.assertFalse((acps2[0] / "conversations" / f"{u_only}.db").exists())
        bundles2 = list((acps2[0].parent / ".t3-clean-staging").glob("t3-session-cleaner-*"))
        self.assertEqual(len(bundles2), 1)
        self.assertTrue((bundles2[0] / "conversations" / f"{u_only}.db").is_file())

    def test_r20_rollback_reports_uncertain_when_trash_moved_bundle_but_exited_nonzero(self):
        t = self.root / "t_r20"
        orphans = ("33333333-3333-3333-3333-000000000001",)
        acps, _ = make_fixture(t, del_sizes=(4096,), orphan_ids=orphans)

        stub_move_and_fail = self.root / "bin" / "trash_move_fail"
        stub_move_and_fail.write_text(
            "#!/usr/bin/env python3\n"
            "import shutil, sys\n"
            "from pathlib import Path\n"
            f"dst_root = Path({str(self.trash_dir)!r})\n"
            "for a in sys.argv[1:]:\n"
            "    if a.startswith('-'): continue\n"
            "    p = Path(a)\n"
            "    dst = dst_root / p.name\n"
            "    i = 1\n"
            "    while dst.exists():\n"
            "        dst = dst_root / f'{p.name}-{i}'\n"
            "        i += 1\n"
            "    shutil.move(str(p), str(dst))\n"
            "sys.stderr.write('trash exited 1 after move\\n')\n"
            "sys.exit(1)\n"
        )
        stub_move_and_fail.chmod(0o755)
        r = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t), "--apply", "-y", "--prune-summaries", "--skip-lsof"],
            env={**self.env, "T3_CLEAN_TRASH_BIN": str(stub_move_and_fail)},
            capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 1)
        combined = r.stdout + r.stderr
        self.assertNotIn("rolled back", combined.lower())
        self.assertIn("trash", combined.lower())
        trashed = list(self.trash_dir.glob("t3-session-cleaner-*"))
        self.assertEqual(len(trashed), 1)
        self.assertIn(trashed[0].name, combined)
        c = sqlite3.connect(acps[0] / "conversation_summaries.db")
        ids = {row[0] for row in c.execute("SELECT conversation_id FROM conversation_summaries").fetchall()}
        c.close()
        self.assertIn(orphans[0], ids)

    def test_r21_pre_move_write_error_cleans_up_empty_staging_dir(self):
        t = self.root / "t_r21"
        acps, del_ids = make_fixture(t, del_sizes=(4096,))
        acp = acps[0]
        target = acp / "conversations" / f"{del_ids[0]}.db"
        _, reps = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen = [s for s in reps[0].sessions if s.selected]

        real_write_text = Path.write_text

        def fail_manifest(self_p, *a, **kw):
            if self_p.name == "manifest.json":
                raise OSError("No space left on device")
            return real_write_text(self_p, *a, **kw)

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"T3_CLEAN_TRASH_BIN": str(self.trash_stub)}):
            with mock.patch.object(Path, "write_text", fail_manifest):
                with redirect_stdout(out), redirect_stderr(err):
                    rc = mod.execute_cleanup(t, chosen, prune_summaries=False, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en"))
        self.assertEqual(rc, 1)
        self.assertTrue(target.exists())
        self.assertFalse((acp.parent / ".t3-clean-staging").exists(), "Empty staging dir must be removed on pre-move failure")

    def test_r22_mutation_guards_and_no_unused_trash_sessions_bundled(self):
        self.assertFalse(hasattr(mod, "trash_sessions_bundled"))

        # (1) Real TTY: -i -n must fail with argument conflict, not TTY error
        t_r02 = self.root / "t_r22_r02"
        make_fixture(t_r02, del_sizes=(4096,))
        rc_tty, caps_tty = run_pty([str(SCRIPT), "--t3-home", str(t_r02), "-i", "-n", "--skip-lsof"], self.env, steps=())
        self.assertEqual(rc_tty, 2)
        tty_out = strip_ansi("".join(caps_tty))
        self.assertIn("--dry-run", tty_out)
        self.assertNotIn("requires a TTY", tty_out)

        # (2) Multi-parent subagent with old parent inserted before new parent
        t_r03 = self.root / "t_r22_r03"
        acps3, _ = make_fixture(t_r03, del_sizes=())
        acp3 = acps3[0]
        u_old_p = "99999999-9999-9999-9999-000000000001"
        u_new_p = "99999999-9999-9999-9999-000000000002"
        u_child = "99999999-9999-9999-9999-000000000003"
        c3 = sqlite3.connect(t_r03 / "userdata" / "statev2.sqlite")
        # Insert old parent first so FIFO without relaxation would pick old
        c3.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)", ("t-p-old", "OldP", "antigravity", "antigravity", None, iso_utc_ago(72.0)))
        c3.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)", ("t-p-old", "antigravity", f"native-thread:{u_old_p}", json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": u_old_p}})))
        c3.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)", ("t-p-new", "NewP", "antigravity", "antigravity", None, iso_utc_ago(0.2)))
        c3.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)", ("t-p-new", "antigravity", f"native-thread:{u_new_p}", json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": u_new_p}})))
        c3.commit()
        c3.close()
        old_ts = time.time() - 72 * 3600
        for uid in (u_old_p, u_new_p, u_child):
            f = acp3 / "conversations" / f"{uid}.db"
            f.write_bytes(b"Z" * 512)
            os.utime(f, (old_ts, old_ts))
        for p_uid in (u_old_p, u_new_p):
            sd = acp3 / "brain" / p_uid / ".system_generated" / "subagents"
            sd.mkdir(parents=True)
            (sd / f"{u_child}.json").write_text(json.dumps({"conversationId": u_child}))
            for rd, _ds, fs in os.walk(acp3 / "brain" / p_uid, topdown=False):
                for fn in fs:
                    os.utime(os.path.join(rd, fn), (old_ts, old_ts))
                os.utime(rd, (old_ts, old_ts))
        _, reps3 = mod.build_plan(t_r03, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        by3 = {s.uuid: s for s in reps3[0].sessions}
        self.assertTrue(by3[u_child].too_recent, "Subagent reachable from old parent first & new parent second must use newer deletion time")

        # (3) Recent deleted_at after preview blocks reverify even when mtime is unchanged
        t_r04a = self.root / "t_r22_r04a"
        _, del4a = make_fixture(t_r04a, del_sizes=(4096,), del_age_hours=72.0)
        _, reps4a = mod.build_plan(t_r04a, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        s4a = next(s for s in reps4a[0].sessions if s.uuid == del4a[0])
        self.assertFalse(s4a.too_recent)
        c4a = sqlite3.connect(t_r04a / "userdata" / "statev2.sqlite")
        c4a.execute("UPDATE orchestration_v2_projection_threads SET deleted_at = ? WHERE thread_id = 't-del-0'", (iso_utc_ago(0.1),))
        c4a.commit()
        c4a.close()
        app4a, blk4a = mod.reverify_before_execute(t_r04a, mod.Translator("en"), [s4a], skip_lsof=True, min_age_hours=24.0)
        self.assertEqual(app4a, [])
        self.assertEqual(len(blk4a), 1)
        self.assertIn("cooldown", blk4a[0][1].lower())

        # (4) CLI --min-age flows through to execute_cleanup
        t_r04b = self.root / "t_r22_r04b"
        acps4b, del4b = make_fixture(t_r04b, del_sizes=(4096,), del_age_hours=10.0)
        r4b = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t_r04b), "--apply", "-y", "--min-age", "1", "--skip-lsof"],
            env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(r4b.returncode, 0, r4b.stdout + r4b.stderr)
        self.assertFalse((acps4b[0] / "conversations" / f"{del4b[0]}.db").exists())

        # (5) Visibility probe error on locked server-owner.sqlite skips index prune even if acp_dir lsof succeeds
        t_r07 = self.root / "t_r22_r07"
        orphans = ("33333333-3333-3333-3333-000000000001",)
        acps7, _ = make_fixture(t_r07, del_sizes=(), orphan_ids=orphans)
        _, reps7 = mod.build_plan(t_r07, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        out7, err7 = io.StringIO(), io.StringIO()
        def _fake_vis_err_probes(_db, *, profile_inodes, **_kw):
            return False, "simulated visibility lsof error", {acp: (set(), False, None) for acp in profile_inodes}, {}

        with mock.patch.object(mod, "inspect_t3_owner_lock", return_value=(True, None)), mock.patch.object(
            mod, "inspect_plan_probes", side_effect=_fake_vis_err_probes
        ):
            with redirect_stdout(out7), redirect_stderr(err7):
                mod.execute_cleanup(t_r07, [], prune_summaries=True, skip_lsof=False, st=mod.Style(False), tr=mod.Translator("en"))
        c7 = sqlite3.connect(acps7[0] / "conversation_summaries.db")
        self.assertEqual(c7.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0], 2)
        c7.close()

        # (6) build_menu_snapshot treats index_visibility_error as busy/unverified
        rep_lsof_err = mod.ProfileReport(
            provider="antigravity", profile_name="aaaa", root=acps7[0],
            index=mod.AntigravityIndexState(index_visibility_error="lsof failed", proc_checked=True),
        )
        self.assertTrue(mod.build_menu_snapshot([rep_lsof_err]).profiles_busy)

        # (7) General Exception during reverify returns 1 without traceback
        out11, err11 = io.StringIO(), io.StringIO()
        dummy_s = mod.SessionRecord(
            provider="antigravity", profile_name="aaaa", root=acps7[0],
            native_id="22222222-2222-2222-2222-222222222222",
            uuid="22222222-2222-2222-2222-222222222222", category="DELETED",
            detail="demo", display_title="demo", paths=[], size_bytes=1024, latest_mtime=0.0,
        )
        with mock.patch.object(mod, "reverify_before_execute", side_effect=RuntimeError("boom")):
            with redirect_stdout(out11), redirect_stderr(err11):
                rc11 = mod.execute_cleanup(t_r07, [dummy_s], prune_summaries=False, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en"))
        self.assertEqual(rc11, 1)
        self.assertNotIn("Traceback", err11.getvalue())
        self.assertIn("boom", err11.getvalue())

    def test_r24_staging_ignores_ds_store_only(self):
        t = self.root / "t_r24"
        orphans = ("33333333-3333-3333-3333-000000000001",)
        acps, _ = make_fixture(t, del_sizes=(), orphan_ids=orphans)
        staging = acps[0].parent / ".t3-clean-staging"
        staging.mkdir()
        (staging / ".DS_Store").write_bytes(b"\x00\x00\x00\x01Bud1")

        # (1) Only .DS_Store regular file -> no warning, does not block index pruning
        _, reps = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        self.assertEqual(reps[0].staging_leftovers, [])
        r_dry = subprocess.run([str(SCRIPT), "--t3-home", str(t), "-n", "--skip-lsof"], env=self.env, capture_output=True, text=True)
        self.assertNotIn(".DS_Store", r_dry.stdout)
        self.assertNotIn(".t3-clean-staging", r_dry.stdout)

        r_prune = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t), "--apply", "-y", "--prune-summaries", "--skip-lsof"],
            env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(r_prune.returncode, 0, r_prune.stdout + r_prune.stderr)
        c = sqlite3.connect(acps[0] / "conversation_summaries.db")
        self.assertEqual(c.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0], 1)
        c.close()

        # (2) .DS_Store + leftover bundle & unknown file -> warns ONLY on real leftovers and blocks index pruning
        c = sqlite3.connect(acps[0] / "conversation_summaries.db")
        c.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?)", (orphans[0], "", 0, "0001-01-01 00:00:00", ""))
        c.commit()
        c.close()
        bundle = staging / "t3-session-cleaner-leftover"
        bundle.mkdir()
        (bundle / "restore.sh").write_text("#!/bin/sh\n")
        other = staging / "unknown.dat"
        other.write_bytes(b"data")
        _, reps2 = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        self.assertEqual(reps2[0].staging_leftovers, sorted([bundle, other]))
        r_dry2 = subprocess.run([str(SCRIPT), "--t3-home", str(t), "-n", "--skip-lsof"], env=self.env, capture_output=True, text=True)
        self.assertIn(str(bundle), r_dry2.stdout)
        self.assertIn(str(other), r_dry2.stdout)
        self.assertNotIn(".DS_Store", r_dry2.stdout)
        r_skip = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t), "--apply", "-y", "--prune-summaries", "--skip-lsof"],
            env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(r_skip.returncode, 0)
        c = sqlite3.connect(acps[0] / "conversation_summaries.db")
        self.assertEqual(c.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0], 2)
        c.close()

        # (3) Directory named .DS_Store is NOT a regular file -> still treated as leftover
        other.unlink()
        (bundle / "restore.sh").unlink()
        bundle.rmdir()
        (staging / ".DS_Store").unlink()
        (staging / ".DS_Store").mkdir()
        _, reps3 = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        self.assertEqual(reps3[0].staging_leftovers, [staging / ".DS_Store"])

        # (4) Symlink named .DS_Store pointing to a file -> still treated as leftover
        (staging / ".DS_Store").rmdir()
        target_file = self.root / "ds_target.bin"
        target_file.write_bytes(b"payload")
        (staging / ".DS_Store").symlink_to(target_file)
        _, reps4 = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        self.assertEqual(reps4[0].staging_leftovers, [staging / ".DS_Store"])

    def test_tui_deep_clean_syncs_summaries_and_returns_to_refreshed_menu(self):
        t = self.root / "t_tui_deep_sync"
        pre_orphans = (
            "33333333-3333-3333-3333-000000000001",
            "33333333-3333-3333-3333-000000000002",
        )
        acps, del_ids = make_fixture(t, del_sizes=(4096,), del_age_hours=2.0, orphan_ids=pre_orphans)
        target_db = acps[0] / "conversations" / f"{del_ids[0]}.db"

        # Cooldown session is picked manually in Custom (syncing ONLY its 1 row), then Clean eligible prunes the 2 pre-existing orphans!
        rc, caps = run_pty(
            [str(SCRIPT), "--t3-home", str(t), "--skip-lsof", "--lang", "zh"],
            self.env,
            cols=92,
            rows=26,
            steps=[
                (b"j\r", "自定义勾选"),
                (b" \r", "同步清理对应的 1 条 summaries.db 索引"),
                (b"y", "2 条索引"),
                (b"k\r", "备份后清理 summaries.db 约 2 条失效索引"),
                (b"y", "已干净"),
                b"q",
            ],
        )
        self.assertEqual(rc, 0)
        home0 = strip_ansi(caps[0].split("\x1b[H")[-1])
        self.assertIn("立即清理", home0)
        self.assertBoxAligned(caps[0], 92, "deep-home-zh")

        conf = strip_ansi(caps[2].split("\x1b[H")[-1])
        self.assertIn("同步清理对应的 1 条 summaries.db 索引", conf)
        self.assertBoxAligned(caps[2], 92, "deep-confirm-zh")

        home_mid = strip_ansi(caps[3].split("\x1b[H")[-1])
        self.assertIn("无残留文件", home_mid)
        self.assertIn("2 条索引", home_mid)
        self.assertIn("清理 1 条索引", home_mid)
        self.assertBoxAligned(caps[3], 92, "deep-mid-zh")

        home_end = strip_ansi(caps[5].split("\x1b[H")[-1])
        self.assertIn("已干净", home_end)
        self.assertBoxAligned(caps[5], 92, "deep-end-zh")

        exit_out = strip_ansi(caps[6] + caps[7])
        self.assertIn("t3-session-cleaner-2", exit_out)
        self.assertIn("t3-session-cleaner-summaries-backup-", exit_out)

        self.assertFalse(target_db.exists())
        c = sqlite3.connect(acps[0] / "conversation_summaries.db")
        rows = [r[0] for r in c.execute("SELECT conversation_id FROM conversation_summaries").fetchall()]
        c.close()
        self.assertEqual(rows, ["11111111-1111-1111-1111-111111111111"])
        self.assertEqual(len(list(self.trash_dir.glob("t3-session-cleaner-2*"))), 1)
        self.assertEqual(len(list(self.trash_dir.glob("t3-session-cleaner-summaries-backup-*"))), 2)

    def test_tui_confirm_p_toggle_and_multi_step_cleanup_in_one_session(self):
        t = self.root / "t_tui_multistep"
        acps, del_old = make_fixture(t, del_sizes=(4096,), del_age_hours=72.0)
        acp = acps[0]
        u_cd = "22222222-2222-2222-2222-000000000099"
        c_t3 = sqlite3.connect(t / "userdata" / "statev2.sqlite")
        c_t3.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)", ("t-cd", "Cooldown", "antigravity", "antigravity", None, iso_utc_ago(1.0)))
        c_t3.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)", ("t-cd", "antigravity", f"native-thread:{u_cd}", json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": u_cd}})))
        c_t3.commit()
        c_t3.close()
        f_cd = acp / "conversations" / f"{u_cd}.db"
        f_cd.write_bytes(b"C" * 2048)
        sc = sqlite3.connect(acp / "conversation_summaries.db")
        sc.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?)", (u_cd, "Cooldown", 2, "2026-11-26", ""))
        sc.commit()
        sc.close()

        rc, caps = run_pty(
            [str(SCRIPT), "--t3-home", str(t), "--skip-lsof", "--lang", "en"],
            self.env,
            cols=92,
            rows=26,
            steps=[
                (b"\r", "Also remove 1 matching summaries.db"),
                (b"p", "Skip 1 matching summaries.db"),
                (b"y", "1 idx"),
                (b"j\r", "Select Sessions"),
                (b" \r", "Also remove 1 matching summaries.db"),
                (b"y", "pruned 1 index"),
                (b"k\r", "Back up and prune ~1 stale index"),
                (b"y", "Pruned 1 stale index"),
                b"q",
            ],
        )
        self.assertEqual(rc, 0)
        self.assertIn("Also remove 1 matching summaries.db", strip_ansi(caps[1].split("\x1b[H")[-1]))
        self.assertIn("Skip 1 matching summaries.db", strip_ansi(caps[2].split("\x1b[H")[-1]))
        self.assertIn("1 idx", strip_ansi(caps[3].split("\x1b[H")[-1]))
        self.assertIn("Also remove 1 matching summaries.db", strip_ansi(caps[5].split("\x1b[H")[-1]))
        home_after_custom = strip_ansi(caps[6].split("\x1b[H")[-1])
        self.assertIn("1 idx", home_after_custom)
        self.assertIn("pruned 1 index", home_after_custom)
        self.assertIn("Pruned 1 stale index", strip_ansi(caps[8].split("\x1b[H")[-1]))

        self.assertFalse((acp / "conversations" / f"{del_old[0]}.db").exists())
        self.assertFalse(f_cd.exists())
        sc = sqlite3.connect(acp / "conversation_summaries.db")
        self.assertEqual(sc.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0], 1)
        sc.close()

    def test_tui_busy_skips_summaries_then_refresh_and_error_result_screen(self):
        # Part A: T3 busy skips index sync; pressing 'r' after T3 exits unlocks Clean eligible (index-only)
        t = self.root / "t_tui_busy"
        acps, del_ids = make_fixture(t, del_sizes=(4096,), del_age_hours=2.0)
        sdb = acps[0] / "conversation_summaries.db"

        holder = subprocess.Popen(
            [sys.executable, "-c", f"import sys, time; f = open({str(sdb)!r}, 'rb'); print('READY', flush=True); time.sleep(30)"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), "READY")

            def stop_holder(_proc, _master):
                holder.terminate()
                holder.wait(timeout=3)

            rc, caps = run_pty(
                [str(SCRIPT), "--t3-home", str(t), "--lang", "en"],
                self.env,
                cols=92,
                rows=26,
                steps=[
                    # Default cursor starts on Select manually (slot 4) because session is in cooldown & index is busy
                    (b"\r", "Select Sessions"),
                    (b" \r", "agy running: 1 matching index row(s) kept"),
                    (b"y", "agy running"),
                    stop_holder,
                    (b"r", "1 idx"),
                    (b"k\r", "Back up and prune ~1 stale index"),
                    (b"y", "Pruned 1 stale index"),
                    b"q",
                ],
            )
        finally:
            if holder.poll() is None:
                holder.terminate()
                holder.wait(timeout=3)
            holder.stdout.close()
            holder.stderr.close()

        self.assertEqual(rc, 0)
        self.assertIn("agy running: 1 matching index row(s) kept", strip_ansi(caps[2].split("\x1b[H")[-1]))
        self.assertIn("agy running", strip_ansi(caps[3].split("\x1b[H")[-1]))
        self.assertIn("1 idx", strip_ansi(caps[5].split("\x1b[H")[-1]))
        self.assertIn("Pruned 1 stale index", strip_ansi(caps[7].split("\x1b[H")[-1]))
        self.assertFalse((acps[0] / "conversations" / f"{del_ids[0]}.db").exists())
        sc = sqlite3.connect(acps[0] / "conversation_summaries.db")
        self.assertEqual(sc.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0], 1)
        sc.close()

        # Part B: Runtime failure renders result screen, returns to menu, and exits 1 on quit
        t_err = self.root / "t_tui_err"
        acps_e, del_e = make_fixture(t_err, del_sizes=(4096,), del_age_hours=72.0)
        fail_stub = make_stub_trash(self.root / "bin", self.trash_dir, fail=True)
        rc_e, caps_e = run_pty(
            [str(SCRIPT), "--t3-home", str(t_err), "--skip-lsof", "--lang", "en"],
            {**self.env, "T3_CLEAN_TRASH_BIN": str(fail_stub)},
            cols=74,
            rows=24,
            steps=[
                (b"\r", "Confirm Cleanup"),
                (b"y", "Cleanup Failed"),
                (b"\r", "encountered error"),
                b"q",
            ],
        )
        self.assertEqual(rc_e, 1)
        self.assertIn("Cleanup Failed", strip_ansi(caps_e[2].split("\x1b[H")[-1]))
        self.assertBoxAligned(caps_e[2], 74, "result-err-74-en")
        self.assertIn("encountered error", strip_ansi(caps_e[3].split("\x1b[H")[-1]))
        self.assertTrue((acps_e[0] / "conversations" / f"{del_e[0]}.db").exists())

    def test_superseded_transfer_and_handoff_are_terminal_while_active_ones_protect(self):
        t = self.root / "t_transfer_superseded"
        acps, del_ids = make_fixture(t, del_sizes=(4096, 4096, 4096, 4096, 4096), del_age_hours=72.0)
        u_sup_xfer, u_sup_ho, u_pend_xfer, u_pend_ho, u_pend_out = del_ids

        conn = sqlite3.connect(t / "userdata" / "statev2.sqlite")
        conn.execute(
            "INSERT INTO orchestration_v2_projection_context_transfers VALUES (?,?,?,?)",
            ("t-del-0", "t-act", "superseded", json.dumps({"sourcePoint": {"providerThreadRef": {"nativeId": u_sup_xfer}}})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_context_handoffs VALUES (?,?,?)",
            ("t-act", "superseded", json.dumps({"summaryText": f"old handoff {u_sup_ho}"})),
        )
        # Insert superseded before pending so iteration must skip superseded and still protect via pending
        conn.execute(
            "INSERT INTO orchestration_v2_projection_context_transfers VALUES (?,?,?,?)",
            ("t-del-2", "t-act", "superseded", json.dumps({"sourcePoint": {"providerThreadRef": {"nativeId": u_pend_xfer}}})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_context_transfers VALUES (?,?,?,?)",
            ("t-del-2", "t-act", "pending", json.dumps({"sourcePoint": {"providerThreadRef": {"nativeId": u_pend_xfer}}})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_context_handoffs VALUES (?,?,?)",
            ("t-act", "pending", json.dumps({"summaryText": f"active handoff {u_pend_ho}"})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_effect_outbox VALUES (?,?,?)",
            ("t-act", "pending", json.dumps({"nativeThreadId": u_pend_out})),
        )
        conn.commit()
        conn.close()

        _, reps = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        by_id = {s.uuid: s for s in reps[0].sessions}

        self.assertEqual(by_id[u_sup_xfer].category, "DELETED")
        self.assertTrue(by_id[u_sup_xfer].selected)
        self.assertEqual(by_id[u_sup_ho].category, "DELETED")
        self.assertTrue(by_id[u_sup_ho].selected)

        tr_zh, tr_en = mod.Translator("zh"), mod.Translator("en")
        self.assertEqual(by_id[u_pend_xfer].category, "ACTIVE")
        self.assertEqual(mod.session_note(by_id[u_pend_xfer], tr_zh), "上下文待传")
        self.assertEqual(mod.session_note(by_id[u_pend_xfer], tr_en), "Transfer")

        self.assertEqual(by_id[u_pend_ho].category, "ACTIVE")
        self.assertEqual(mod.session_note(by_id[u_pend_ho], tr_zh), "上下文交接")
        self.assertEqual(mod.session_note(by_id[u_pend_ho], tr_en), "Handoff")

        self.assertEqual(by_id[u_pend_out].category, "ACTIVE")
        self.assertEqual(mod.session_note(by_id[u_pend_out], tr_zh), "待执行任务")
        self.assertEqual(mod.session_note(by_id[u_pend_out], tr_en), "Queued task")

        # Also verify resolved_native stays protected (non-terminal until consumed)
        conn = sqlite3.connect(t / "userdata" / "statev2.sqlite")
        conn.execute(
            "INSERT INTO orchestration_v2_projection_context_transfers VALUES (?,?,?,?)",
            ("t-del-0", "t-act", "resolved_native", json.dumps({"sourcePoint": {"providerThreadRef": {"nativeId": u_sup_xfer}}})),
        )
        conn.commit()
        conn.close()
        _, reps2 = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        by_id2 = {s.uuid: s for s in reps2[0].sessions}
        self.assertEqual(by_id2[u_sup_xfer].category, "ACTIVE")
        self.assertEqual(mod.session_note(by_id2[u_sup_xfer], tr_zh), "上下文待传")

    def test_ctrl_c_exits_without_traceback(self):
        t = self.root / "t_ctrl_c"
        make_fixture(t)

        def ctrl_c(proc, _master):
            proc.send_signal(signal.SIGINT)

        rc, caps = run_pty(
            [str(SCRIPT), "--t3-home", str(t), "-i", "--skip-lsof", "--lang", "en"],
            self.env,
            cols=92,
            rows=26,
            steps=[
                (b"\x1b[B\x1b[B\r", "All Local Sessions"),
                ctrl_c,  # Sub-page: back to Main Menu
                ctrl_c,  # Main Menu: quit
            ],
        )
        self.assertEqual(rc, 0)
        self.assertIn("All Local Sessions", strip_ansi(caps[1]))
        self.assertIn("Clean now", strip_ansi(caps[2].split("\x1b[H")[-1]))
        self.assertIn("Exited without changing any files.", strip_ansi("".join(caps)))
        self.assertNotIn("Traceback", "".join(caps))

        # Interrupted outside the TUI key loop (slow lsof on macOS, slow curl --update on Linux).
        started = self.root / "interrupt_started"
        slow_dir = self.root / "slow_bin"
        slow_dir.mkdir()
        if sys.platform == "darwin":
            slow_lsof = slow_dir / "lsof"
            slow_lsof.write_text(f"#!/bin/sh\n: > {str(started)!r}\nexec sleep 30\n")
            slow_lsof.chmod(0o755)
            cli_cmd = [sys.executable, str(SCRIPT), "--t3-home", str(t), "-n"]
            cli_env = {**self.env, "PATH": f"{slow_dir}:{self.env['PATH']}"}
        else:
            slow_curl = slow_dir / "curl"
            slow_curl.write_text(f"#!/bin/sh\n: > {str(started)!r}\nexec sleep 30\n")
            slow_curl.chmod(0o755)
            installed_copy = slow_dir / "t3-session-cleaner"
            installed_copy.write_bytes(SCRIPT.read_bytes())
            installed_copy.chmod(0o755)
            cli_cmd = [sys.executable, str(installed_copy), "--update"]
            cli_env = {**self.env, "T3_CLEAN_CURL_BIN": str(slow_curl)}
        proc = subprocess.Popen(
            cli_cmd,
            env=cli_env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        deadline = time.time() + 10
        while not started.exists() and time.time() < deadline:
            time.sleep(0.05)
        proc.send_signal(signal.SIGINT)
        _, err = proc.communicate(timeout=10)
        self.assertEqual(proc.returncode, 130)
        self.assertNotIn("Traceback", err)

    def test_cli_report_colon_matches_language(self):
        t = self.root / "t_colon"
        make_fixture(t)
        for lang, label in (("en", "Storage: "), ("zh", "空间变化：")):
            res = subprocess.run(
                [str(SCRIPT), "--t3-home", str(t), "-n", "--skip-lsof", "--lang", lang],
                env=self.env, capture_output=True, text=True,
            )
            self.assertIn(label, res.stdout)
            if lang == "en":
                self.assertNotIn("：", res.stdout)

    def test_purged_deleted_thread_title_falls_back_to_native_metadata_and_summaries(self):
        t = self.root / "t_purged_title"
        acp_dirs, del_uuids = make_fixture(t, del_sizes=(4096, 2048, 1024))
        acp = acp_dirs[0]
        u_meta, u_sum, u_empty = del_uuids
        u_act = "11111111-1111-1111-1111-111111111111"

        conn = sqlite3.connect(t / "userdata" / "statev2.sqlite")
        # Live thread literally titled "Deleted thread" must keep its title.
        conn.execute("UPDATE orchestration_v2_projection_threads SET title=? WHERE thread_id='t-act'", ("Deleted thread",))
        # All 3 deleted threads have T3's purgeDeletedThread placeholder.
        conn.execute("UPDATE orchestration_v2_projection_threads SET title='Deleted thread' WHERE deleted_at IS NOT NULL")
        # Case 1: provider_threads retains nativeMetadata.title.
        conn.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET payload_json=? WHERE thread_id='t-del-0'",
            (json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": u_meta}, "nativeMetadata": {"title": "From Native Meta"}}),),
        )
        conn.commit()
        conn.close()

        # Case 2: nativeMetadata missing -> fall back to conversation_summaries.db title.
        # Case 3: both missing -> empty display_title (rendered as untitled).
        sconn = sqlite3.connect(acp / "conversation_summaries.db")
        sconn.execute("UPDATE conversation_summaries SET title='' WHERE conversation_id=?", (u_meta,))
        sconn.execute("UPDATE conversation_summaries SET title='From Summaries DB' WHERE conversation_id=?", (u_sum,))
        sconn.execute("UPDATE conversation_summaries SET title='' WHERE conversation_id=?", (u_empty,))
        sconn.commit()
        sconn.close()

        _, reps = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        by_id = {s.uuid: s for s in reps[0].sessions}
        self.assertEqual(by_id[u_act].display_title, "Deleted thread")
        self.assertEqual(by_id[u_meta].display_title, "From Native Meta")
        self.assertEqual(by_id[u_sum].display_title, "From Summaries DB")
        self.assertEqual(by_id[u_empty].display_title, "")

    def test_swarm_members_json_protects_active_and_cascades_deleted_workers(self):
        t = self.root / "t_swarm"
        acp_dirs, del_uuids = make_fixture(t, del_sizes=(4096,))
        acp = acp_dirs[0]
        u_act = "11111111-1111-1111-1111-111111111111"
        u_del = del_uuids[0]
        u_act_worker = "33333333-3333-3333-3333-000000000001"
        u_del_worker = "33333333-3333-3333-3333-000000000002"
        u_sym_worker = "33333333-3333-3333-3333-000000000003"

        old_ts = time.time() - 72 * 3600
        for uid in (u_act_worker, u_del_worker, u_sym_worker):
            p = acp / "conversations" / f"{uid}.db"
            p.write_bytes(b"W" * 1024)
            os.utime(p, (old_ts, old_ts))

        # Active coordinator's swarm/members.json (no parent_conversation_id in summaries.db).
        act_swarm = acp / "brain" / u_act / ".system_generated" / "swarm"
        act_swarm.mkdir(parents=True)
        (act_swarm / "members.json").write_text(json.dumps({
            "members": {
                "coordinator": {"conversation_id": u_act, "role": "coordinator"},
                "worker-1": {"conversation_id": u_act_worker, "role": "worker", "killed": True},
            }
        }))

        # Deleted coordinator's swarm/members.json.
        del_swarm = acp / "brain" / u_del / ".system_generated" / "swarm"
        del_swarm.mkdir(parents=True)
        (del_swarm / "members.json").write_text(json.dumps({
            "members": {
                "coordinator": {"conversation_id": u_del, "role": "coordinator"},
                "worker-1": {"conversation_id": u_del_worker, "role": "worker"},
            }
        }))

        # Symlinked members.json must be ignored.
        outside = self.root / "outside_members.json"
        outside.write_text(json.dumps({"members": {"w": {"conversation_id": u_sym_worker}}}))
        sym_swarm = acp / "brain" / u_act_worker / ".system_generated" / "swarm"
        sym_swarm.mkdir(parents=True)
        (sym_swarm / "members.json").symlink_to(outside)

        _, reps = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        by_id = {s.uuid: s for s in reps[0].sessions}
        self.assertEqual(by_id[u_act_worker].category, "ACTIVE")
        self.assertEqual(by_id[u_act_worker].detail, "@note_subagent")
        self.assertEqual(by_id[u_del_worker].category, "DELETED")
        self.assertEqual(by_id[u_del_worker].detail, "@note_del_subagent")
        self.assertTrue(by_id[u_del_worker].selected)
        self.assertEqual(by_id[u_sym_worker].category, "UNKNOWN")

    def test_spawner_conversation_id_graph_protection(self):
        t = self.root / "spawner_edge"
        acp_dirs, del_uuids = make_fixture(t, del_sizes=(4096,))
        acp = acp_dirs[0]
        u_act = "11111111-1111-1111-1111-111111111111"
        u_del = del_uuids[0]
        u_act_child = "33333333-3333-3333-3333-100000000001"
        u_act_grand = "33333333-3333-3333-3333-100000000002"
        u_del_child = "33333333-3333-3333-3333-100000000003"
        u_conflict = "33333333-3333-3333-3333-100000000004"
        u_self_loop = "33333333-3333-3333-3333-100000000005"

        old_ts = time.time() - 72 * 3600
        for uid in (u_act_child, u_act_grand, u_del_child, u_conflict, u_self_loop):
            p = acp / "conversations" / f"{uid}.db"
            p.write_bytes(b"S" * 1024)
            os.utime(p, (old_ts, old_ts))

        sdb = acp / "conversation_summaries.db"
        with sqlite3.connect(str(sdb)) as conn:
            conn.execute("ALTER TABLE conversation_summaries ADD COLUMN spawner_conversation_id TEXT NOT NULL DEFAULT ''")
            now_s = "2026-01-01T00:00:00Z"
            conn.executemany(
                "INSERT INTO conversation_summaries (conversation_id, title, step_count, last_modified_time, "
                "parent_conversation_id, spawner_conversation_id) VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (u_act_child, "Spawned by active", 3, now_s, "", u_act),
                    (u_act_grand, "Grandchild via spawner", 2, now_s, "", u_act_child),
                    (u_del_child, "Spawned by deleted", 3, now_s, "", u_del),
                    (u_conflict, "Deleted parent active spawner", 3, now_s, u_del, u_act),
                    (u_self_loop, "Self spawner", 3, now_s, "", u_self_loop),
                ],
            )
            conn.commit()

        _, reps = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        by_id = {s.uuid: s for s in reps[0].sessions}
        self.assertEqual(by_id[u_act_child].category, "ACTIVE")
        self.assertEqual(by_id[u_act_child].detail, "@note_subagent")
        self.assertEqual(by_id[u_act_grand].category, "ACTIVE")
        self.assertEqual(by_id[u_act_grand].detail, "@note_subagent")
        self.assertEqual(by_id[u_conflict].category, "ACTIVE")
        self.assertEqual(by_id[u_conflict].detail, "@note_subagent")
        self.assertEqual(by_id[u_del_child].category, "DELETED")
        self.assertEqual(by_id[u_del_child].detail, "@note_del_subagent")
        self.assertTrue(by_id[u_del_child].selected)
        self.assertEqual(by_id[u_self_loop].category, "UNKNOWN")

    @staticmethod
    def _pb_varint(val: int) -> bytes:
        out = bytearray()
        while True:
            b = val & 0x7F
            val >>= 7
            if val:
                out.append(b | 0x80)
            else:
                out.append(b)
                return bytes(out)

    @classmethod
    def _pb_ld(cls, field_num: int, payload: bytes) -> bytes:
        return cls._pb_varint((field_num << 3) | 2) + cls._pb_varint(len(payload)) + payload

    @classmethod
    def _pb_summary_entry(cls, key: str, raw_summary: bytes) -> bytes:
        entry = cls._pb_ld(1, key.encode("utf-8")) + cls._pb_ld(2, raw_summary)
        return cls._pb_ld(1, entry)

    @classmethod
    def _pb_modtime_entry(cls, key: str, mtime_ns: int) -> bytes:
        entry = cls._pb_ld(1, key.encode("utf-8")) + cls._pb_varint((2 << 3) | 0) + cls._pb_varint(mtime_ns)
        return cls._pb_ld(2, entry)

    def test_jetbox_summaries_proto_synced_prune_lsof_and_merge_restore(self):
        t = self.root / "t_jetbox"
        u_act = "11111111-1111-1111-1111-111111111111"
        u_orph1 = "33333333-3333-3333-3333-000000000001"
        u_orph2 = "33333333-3333-3333-3333-000000000002"
        u_new = "66666666-6666-6666-6666-000000000001"
        acps, _ = make_fixture(t, del_sizes=(), orphan_ids=(u_orph1, u_orph2))
        acp = acps[0]
        jpb = acp / "jetbox_summaries_proto.pb"

        # Active entry carries arbitrary opaque bytes (e.g. future CascadeTrajectorySummary fields)
        # that must survive pruning bit-for-bit untouched.
        act_entry = self._pb_summary_entry(u_act, b"\x0a\x06Active\xf8\x06\x2a\xfe\x07\x03xyz")
        act_mt = self._pb_modtime_entry(u_act, 1700000000)
        orph1_entry = self._pb_summary_entry(u_orph1, b"\x22\x24" + u_orph1.encode("ascii"))
        orph1_mt = self._pb_modtime_entry(u_orph1, 1600000001)
        orph2_entry = self._pb_summary_entry(u_orph2, b"\x22\x24" + u_orph2.encode("ascii"))
        jpb.write_bytes(act_entry + orph1_entry + orph2_entry + act_mt + orph1_mt)

        # (1) Holding jetbox_summaries_proto.pb open must block index pruning via lsof.
        holder = subprocess.Popen(
            [sys.executable, "-c", f"import time; f = open({str(jpb)!r}, 'rb'); print('READY', flush=True); time.sleep(30)"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), "READY")
            r_busy = subprocess.run(
                [str(SCRIPT), "--t3-home", str(t), "--apply", "-y", "--prune-summaries"],
                env=self.env, capture_output=True, text=True,
            )
            self.assertEqual(r_busy.returncode, 0, r_busy.stdout + r_busy.stderr)
            self.assertIn("in use", r_busy.stdout)
            self.assertEqual(jpb.read_bytes(), act_entry + orph1_entry + orph2_entry + act_mt + orph1_mt)
        finally:
            holder.terminate()
            holder.wait(timeout=3)
            holder.stdout.close()
            holder.stderr.close()

        # (2) With T3 & agy closed, prune removes orphans from BOTH summaries.db and jetbox_summaries_proto.pb.
        r_ok = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t), "--apply", "-y", "--prune-summaries", "--skip-lsof"],
            env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        self.assertIn("2 cached entry(ies) from jetbox_summaries_proto.pb", r_ok.stdout)
        self.assertEqual(jpb.read_bytes(), act_entry + act_mt)
        conn = sqlite3.connect(acp / "conversation_summaries.db")
        self.assertEqual([r[0] for r in conn.execute("SELECT conversation_id FROM conversation_summaries").fetchall()], [u_act])
        conn.close()

        backup = next(self.trash_dir.glob("t3-session-cleaner-summaries-backup-*"))
        self.assertTrue((backup / "jetbox_summaries_proto.pb").is_file())
        restore_sh = backup / "restore.sh"

        # (3) Simulate a new session added after pruning in BOTH DB and .pb.
        new_entry = self._pb_summary_entry(u_new, b"\x0a\x03New")
        jpb.write_bytes(jpb.read_bytes() + new_entry)
        conn = sqlite3.connect(acp / "conversation_summaries.db")
        conn.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?)", (u_new, "New", 4, "2026-12-10", ""))
        conn.commit()
        conn.close()

        # (4) restore.sh must refuse while jetbox_summaries_proto.pb is open.
        holder2 = subprocess.Popen(
            [sys.executable, "-c", f"import time; f = open({str(jpb)!r}, 'rb'); print('READY', flush=True); time.sleep(30)"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(holder2.stdout.readline().strip(), "READY")
            r_rbusy = subprocess.run(["/bin/sh", str(restore_sh)], env=self.env, capture_output=True, text=True)
            self.assertNotEqual(r_rbusy.returncode, 0)
            self.assertIn("may still be running", r_rbusy.stderr)
        finally:
            holder2.terminate()
            holder2.wait(timeout=3)
            holder2.stdout.close()
            holder2.stderr.close()

        # (5) Normal restore merges missing entries into .pb and .db while preserving u_new; repeat is idempotent.
        r_rest1 = subprocess.run(["/bin/sh", str(restore_sh)], env=self.env, capture_output=True, text=True)
        self.assertEqual(r_rest1.returncode, 0, r_rest1.stdout + r_rest1.stderr)
        self.assertIn("Restored 2 missing jetbox_summaries_proto.pb entry(ies).", r_rest1.stdout)
        self.assertIn("Restored 2 missing row(s).", r_rest1.stdout)
        parsed = mod._parse_jetbox_summaries_pb_bytes(jpb.read_bytes())
        self.assertEqual({(fn, k) for fn, k, _ in parsed}, {(1, u_act), (1, u_new), (1, u_orph1), (1, u_orph2), (2, u_act), (2, u_orph1)})
        raw_by_key = {(fn, k): raw for fn, k, raw in parsed}
        self.assertEqual(raw_by_key[(1, u_act)], act_entry)
        self.assertEqual(raw_by_key[(1, u_new)], new_entry)
        conn = sqlite3.connect(acp / "conversation_summaries.db")
        self.assertEqual({r[0] for r in conn.execute("SELECT conversation_id FROM conversation_summaries").fetchall()}, {u_act, u_new, u_orph1, u_orph2})
        conn.close()

        after_first = jpb.read_bytes()
        r_rest2 = subprocess.run(["/bin/sh", str(restore_sh)], env=self.env, capture_output=True, text=True)
        self.assertEqual(r_rest2.returncode, 0, r_rest2.stdout + r_rest2.stderr)
        self.assertIn("Restored 0 missing jetbox_summaries_proto.pb entry(ies).", r_rest2.stdout)
        self.assertIn("Restored 0 missing row(s).", r_rest2.stdout)
        self.assertEqual(jpb.read_bytes(), after_first)

    def test_jetbox_summaries_proto_fail_closed_on_unknown_field_corrupt_or_symlink(self):
        u_orph = "33333333-3333-3333-3333-000000000001"
        valid = self._pb_summary_entry(u_orph, b"\x22\x24" + u_orph.encode("ascii"))

        cases = [
            ("unknown_top_field", valid + self._pb_ld(3, b"future-checksum"), "unexpected top-level field"),
            ("truncated_wire", valid[:-3], "overflows EOF"),
        ]
        for label, payload, expected_msg in cases:
            t = self.root / f"t_jb_fc_{label}"
            acps, _ = make_fixture(t, del_sizes=(), orphan_ids=(u_orph,))
            jpb = acps[0] / "jetbox_summaries_proto.pb"
            jpb.write_bytes(payload)

            res = subprocess.run(
                [str(SCRIPT), "--t3-home", str(t), "--apply", "-y", "--prune-summaries", "--skip-lsof"],
                env=self.env, capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn(expected_msg, res.stdout)
            self.assertEqual(jpb.read_bytes(), payload, f"[{label}] .pb must remain untouched")
            conn = sqlite3.connect(acps[0] / "conversation_summaries.db")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0], 2, f"[{label}] .db must remain untouched")
            conn.close()

        # Symlinked jetbox_summaries_proto.pb must also be rejected fail-closed without touching target or DB.
        t_sym = self.root / "t_jb_fc_symlink"
        acps_s, _ = make_fixture(t_sym, del_sizes=(), orphan_ids=(u_orph,))
        outside = self.root / "outside_jetbox.pb"
        outside.write_bytes(valid)
        (acps_s[0] / "jetbox_summaries_proto.pb").symlink_to(outside)

        res_s = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t_sym), "--apply", "-y", "--prune-summaries", "--skip-lsof"],
            env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(res_s.returncode, 0, res_s.stdout + res_s.stderr)
        self.assertIn("not a regular file", res_s.stdout)
        self.assertEqual(outside.read_bytes(), valid)
        conn = sqlite3.connect(acps_s[0] / "conversation_summaries.db")
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0], 2)
        conn.close()

    def _make_stub_curl(self, name: str, *, redirect_url: str, sums_text: str = "", script_bytes: bytes = b"") -> Path:
        stub_dir = self.root / "curl_stubs"
        stub_dir.mkdir(parents=True, exist_ok=True)
        payload_dir = stub_dir / f"{name}_data"
        payload_dir.mkdir(parents=True, exist_ok=True)
        sums_file = payload_dir / "SHA256SUMS.txt"
        script_file = payload_dir / "script"
        sums_file.write_text(sums_text, encoding="utf-8")
        script_file.write_bytes(script_bytes)
        log_file = payload_dir / "urls.log"
        stub = stub_dir / name
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "from pathlib import Path\n"
            "url = sys.argv[-1]\n"
            f"with open({str(log_file)!r}, 'a', encoding='utf-8') as lf:\n"
            "    lf.write(url + '\\n')\n"
            "if url.endswith('/releases/latest'):\n"
            f"    sys.stdout.write({redirect_url!r})\n"
            "elif url.endswith('/SHA256SUMS.txt'):\n"
            f"    sys.stdout.buffer.write(Path({str(sums_file)!r}).read_bytes())\n"
            "elif url.endswith('/t3-session-cleaner'):\n"
            f"    sys.stdout.buffer.write(Path({str(script_file)!r}).read_bytes())\n"
            "else:\n"
            "    sys.stderr.write('unexpected url: ' + url + '\\n')\n"
            "    sys.exit(22)\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        return stub

    def test_self_update_up_to_date_no_downgrade_and_verified_upgrade(self):
        install_dir = self.root / "local_bin"
        install_dir.mkdir()
        installed = install_dir / "t3-session-cleaner"
        orig_bytes = SCRIPT.read_bytes()
        installed.write_bytes(orig_bytes)
        installed.chmod(0o755)

        # (1) Already up to date -> no asset download, exit 0.
        curl_same = self._make_stub_curl(
            "curl_same",
            redirect_url=f"https://github.com/Jerry2003sky/t3-session-cleaner/releases/tag/v{mod.__version__}",
        )
        r_same = subprocess.run(
            [str(installed), "--update"],
            env={**self.env, "T3_CLEAN_CURL_BIN": str(curl_same)},
            capture_output=True, text=True,
        )
        self.assertEqual(r_same.returncode, 0, r_same.stdout + r_same.stderr)
        self.assertIn("Already up to date", r_same.stdout)
        urls_same = (self.root / "curl_stubs" / "curl_same_data" / "urls.log").read_text().splitlines()
        self.assertEqual(len(urls_same), 1)

        # (2) Older remote tag -> never downgrades, exit 0.
        curl_old = self._make_stub_curl(
            "curl_old",
            redirect_url="https://github.com/Jerry2003sky/t3-session-cleaner/releases/tag/v0.1.0",
        )
        r_old = subprocess.run(
            [str(installed), "--update"],
            env={**self.env, "T3_CLEAN_CURL_BIN": str(curl_old)},
            capture_output=True, text=True,
        )
        self.assertEqual(r_old.returncode, 0, r_old.stdout + r_old.stderr)
        self.assertEqual(installed.read_bytes(), orig_bytes)

        # (3) Newer verified release -> upgrades atomically even if T3 has unsupported statev3.sqlite!
        t_v3 = self.root / "t_v3"
        (t_v3 / "userdata").mkdir(parents=True)
        (t_v3 / "userdata" / "statev3.sqlite").write_bytes(b"")
        new_script = (
            "#!/bin/sh\n"  # the launcher lines may change between releases
            "''':'\n"
            'exec python3 "$0" "$@"\n'
            "'''\n"
            '__version__ = "9.9.9"\n'
            "import sys\n"
            "if '-V' in sys.argv or '--version' in sys.argv:\n"
            "    print('t3-session-cleaner ' + __version__)\n"
        ).encode("utf-8")
        new_sha = hashlib.sha256(new_script).hexdigest()
        curl_up = self._make_stub_curl(
            "curl_up",
            redirect_url="https://github.com/Jerry2003sky/t3-session-cleaner/releases/tag/v9.9.9",
            sums_text=f"{new_sha}  t3-session-cleaner\n",
            script_bytes=new_script,
        )
        r_up = subprocess.run(
            [str(installed), "--update", "--t3-home", str(t_v3)],
            env={**self.env, "T3_CLEAN_CURL_BIN": str(curl_up)},
            capture_output=True, text=True,
        )
        self.assertEqual(r_up.returncode, 0, r_up.stdout + r_up.stderr)
        self.assertIn("Updated to v9.9.9", r_up.stdout)
        self.assertEqual(installed.read_bytes(), new_script)
        self.assertEqual(installed.stat().st_mode & 0o777, 0o755)
        r_ver = subprocess.run([str(installed), "-V"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r_ver.returncode, 0)
        self.assertIn("9.9.9", r_ver.stdout)

    def test_self_update_rejects_bad_sha_bad_script_git_repo_symlink_and_flag_conflicts(self):
        install_dir = self.root / "upd_fail_bin"
        install_dir.mkdir()
        installed = install_dir / "t3-session-cleaner"
        orig_bytes = SCRIPT.read_bytes()
        installed.write_bytes(orig_bytes)
        installed.chmod(0o755)

        good_v9 = b'#!/usr/bin/env python3\n__version__ = "9.9.9"\n'
        wrong_ver = b'#!/usr/bin/env python3\n__version__ = "8.8.8"\n'
        bad_syntax = b'#!/usr/bin/env python3\n__version__ = "9.9.9"\ndef broken(:\n'

        fail_cases = [
            ("bad_sha", "0" * 64 + "  t3-session-cleaner\n", good_v9, "SHA-256 mismatch"),
            ("wrong_ver", hashlib.sha256(wrong_ver).hexdigest() + "  t3-session-cleaner\n", wrong_ver, "version mismatch"),
            ("bad_syntax", hashlib.sha256(bad_syntax).hexdigest() + "  t3-session-cleaner\n", bad_syntax, "syntax error"),
        ]
        for label, sums, payload, expected in fail_cases:
            stub = self._make_stub_curl(
                f"curl_{label}",
                redirect_url="https://github.com/Jerry2003sky/t3-session-cleaner/releases/tag/v9.9.9",
                sums_text=sums,
                script_bytes=payload,
            )
            res = subprocess.run(
                [str(installed), "--update"],
                env={**self.env, "T3_CLEAN_CURL_BIN": str(stub)},
                capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 1, f"[{label}] expected exit 1")
            self.assertIn(expected, res.stderr, f"[{label}] unexpected stderr: {res.stderr}")
            self.assertEqual(installed.read_bytes(), orig_bytes, f"[{label}] original script must remain unchanged")

        # Refuses to overwrite a Git checkout (running directly from repo).
        r_git = subprocess.run([str(SCRIPT), "--update"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r_git.returncode, 1)
        self.assertIn("git pull", r_git.stderr)

        # Refuses to overwrite a symlinked installation.
        sym = self.root / "t3-session-cleaner-link"
        sym.symlink_to(installed)
        r_sym = subprocess.run([str(sym), "--update"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r_sym.returncode, 1)
        self.assertIn("symlink", r_sym.stderr)

        # --update conflicts with -n / --apply / -i.
        for conflict in ("-n", "--apply", "-i"):
            r_c = subprocess.run([str(installed), "--update", conflict], env=self.env, capture_output=True, text=True)
            self.assertEqual(r_c.returncode, 2)

    def _make_fake_proc(self, name: str) -> Path:
        proc = self.root / name
        (proc / "self" / "fd").mkdir(parents=True)
        return proc

    def _spawn_owner_lock_holder(self, owner_db: Path) -> subprocess.Popen:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import sqlite3, sys, time; "
                    "c = sqlite3.connect(sys.argv[1], isolation_level=None); "
                    "c.execute('BEGIN EXCLUSIVE'); "
                    "print('LOCKED', flush=True); "
                    "time.sleep(30)"
                ),
                str(owner_db),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        if line != "LOCKED":
            err = proc.stderr.read() if proc.stderr else ""
            proc.terminate()
            proc.wait(timeout=5)
            self.fail(f"lock holder failed to start: {line!r} {err!r}")
        return proc

    def _stop_holder(self, proc: subprocess.Popen) -> None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        finally:
            if proc.stdout is not None:
                proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()

    def test_linux_proc_inspection_handles_cwd_aliases_deleted_suffix_and_fail_closed(self):
        t = self.root / "t_linux_proc"
        acps, _ = make_fixture(t, del_sizes=(512, 512))
        acp = acps[0]
        state_db = t / "userdata" / "statev2.sqlite"
        u_open = "22222222-2222-2222-2222-000000000001"
        u_cwd = "22222222-2222-2222-2222-000000000002"
        u_del_fd = "22222222-2222-2222-2222-000000000099"
        conv_db = acp / "conversations" / f"{u_open}.db"
        cwd_subdir = acp / "brain" / u_cwd / ".system_generated" / "logs"
        cwd_subdir.mkdir(parents=True)
        old_ts = time.time() - 72 * 3600
        for p_dir in (cwd_subdir, cwd_subdir.parent, acp / "brain" / u_cwd):
            os.utime(p_dir, (old_ts, old_ts))
        jpb = acp / mod.JETBOX_SUMMARIES_FILENAME
        jpb.write_bytes(b"")

        # Hardlink aliases outside acp_dir to verify device/inode matching for sessions and indexes.
        alias_dir = self.root / "ext_aliases"
        alias_dir.mkdir()
        conv_alias = alias_dir / "session_alias.db"
        os.link(conv_db, conv_alias)
        sdb_alias = alias_dir / "summaries_alias.db"
        os.link(acp / "conversation_summaries.db", sdb_alias)

        fake_proc = self._make_fake_proc("fake_proc_ok")
        other_pid = str(os.getpid() + 50000)
        other_fd = fake_proc / other_pid / "fd"
        other_fd.mkdir(parents=True)
        (other_fd / "3").symlink_to(conv_alias.resolve())
        (other_fd / "4").symlink_to(f"{(acp / 'brain' / u_del_fd / 'notes.md').resolve()} (deleted)")
        (other_fd / "5").symlink_to(sdb_alias.resolve())
        (other_fd / "6").symlink_to(state_db.resolve())
        (fake_proc / other_pid / "cmdline").write_bytes(b"agy\x00--profile\x00" + str(acp.parent.resolve()).encode() + b"\x00")

        # Separate PID whose only reference is cwd inside brain/<uuid>/... (no fd handles).
        cwd_pid = str(os.getpid() + 50001)
        (fake_proc / cwd_pid).mkdir(parents=True)
        (fake_proc / cwd_pid / "cwd").symlink_to(cwd_subdir.resolve())

        # Self PID entries must be ignored even if pointing at targets.
        my_fd = fake_proc / str(os.getpid()) / "fd"
        my_fd.mkdir(parents=True)
        (my_fd / "3").symlink_to(state_db.resolve())
        (fake_proc / str(os.getpid()) / "cmdline").write_bytes(str(acp.parent.resolve()).encode())

        def _linux_probe(db_path: Path, proc_dir: Path):
            sess_inodes = {}
            for uid, paths in mod.scan_disk_sessions(acp).items():
                keys = set()
                mod.measure_paths(paths, inode_sink=keys)
                for k in keys:
                    sess_inodes.setdefault(k, set()).add(uid)
            return mod._linux_inspect_plan_probes(
                db_path,
                check_owner_open=True,
                profile_inodes={acp: sess_inodes},
                need_summaries=True,
                need_session_handles=True,
                check_procs=True,
                proc_root=proc_dir,
            )

        is_open, f_err, per_p, procs = _linux_probe(state_db, fake_proc)
        open_uuids, summaries_open, err = per_p[acp]
        self.assertIsNone(err)
        self.assertTrue(summaries_open)
        self.assertEqual(open_uuids, {u_open, u_cwd, u_del_fd})
        self.assertEqual((is_open, f_err), (True, None))
        self.assertEqual(procs[acp.parent], (True, None))

        # Verify build_plan and live re-verification both protect alias-held and cwd-held sessions.
        with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(
            os.environ,
            {"T3_CLEAN_PROC_ROOT": str(fake_proc), "T3_CLEAN_TRASH_BIN": str(self.trash_stub)},
            clear=False,
        ):
            _, reps_locked = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=False)
            locked_ids = {s.uuid for s in reps_locked[0].sessions if s.locked}
            self.assertEqual(locked_ids, {u_open, u_cwd})
            self.assertTrue(reps_locked[0].index.summaries_open)
            self.assertEqual([s for s in reps_locked[0].sessions if s.selected], [])

        # Removing other PIDs clears busy state while self PID still exists; session becomes selectable again.
        shutil.rmtree(fake_proc / other_pid)
        shutil.rmtree(fake_proc / cwd_pid)
        is_open2, f_err2, per_p2, procs2 = _linux_probe(state_db, fake_proc)
        open_uuids2, summaries_open2, err2 = per_p2[acp]
        self.assertIsNone(err2)
        self.assertFalse(summaries_open2)
        self.assertEqual(open_uuids2, set())
        self.assertEqual((is_open2, f_err2), (False, None))
        self.assertEqual(procs2[acp.parent], (False, None))
        is_open_miss, f_err_miss, _, _ = _linux_probe(t / "userdata" / "missing.sqlite", fake_proc)
        self.assertEqual((is_open_miss, f_err_miss), (False, None))

        # Opening alias after preview is caught by live reverify_before_execute.
        with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(
            os.environ,
            {"T3_CLEAN_PROC_ROOT": str(fake_proc), "T3_CLEAN_TRASH_BIN": str(self.trash_stub)},
            clear=False,
        ):
            _, reps_free = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=False)
            chosen_free = [s for s in reps_free[0].sessions if s.selected]
            self.assertEqual({s.uuid for s in chosen_free}, {u_open, u_cwd})
            (fake_proc / other_pid / "fd").mkdir(parents=True)
            (fake_proc / other_pid / "fd" / "3").symlink_to(conv_alias.resolve())
            approved, blocked = mod.reverify_before_execute(t, mod.Translator("en"), chosen_free, skip_lsof=False)
            self.assertEqual([s.uuid for s in approved], [u_cwd])
            self.assertEqual([s.uuid for s, _ in blocked], [u_open])

        # Missing /proc fails closed across visibility, handles, and process probes.
        missing_proc = self.root / "no_such_proc"
        is_open_m, f_err_m, per_p_m, procs_m = _linux_probe(state_db, missing_proc)
        _, s_open_m, err_m = per_p_m[acp]
        self.assertTrue(s_open_m)
        self.assertIsNotNone(err_m)
        self.assertFalse(is_open_m)
        self.assertIsNotNone(f_err_m)
        proc_m, proc_err_m = procs_m[acp.parent]
        self.assertTrue(proc_m)
        self.assertIsNotNone(proc_err_m)

    def test_linux_freedesktop_trash_private_same_fs_and_cross_fs_gio_only(self):
        t = self.root / "t_linux_trash"
        acps, _ = make_fixture(t, del_sizes=(512,))
        acp = acps[0]
        xdg_data = self.root / "xdg_data_umask"
        _, reps = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen = [s for s in reps[0].sessions if s.selected]
        self.assertEqual(len(chosen), 1)

        # (1) First-time creation under umask 002 creates 0700 Trash/files/info and handles collisions.
        old_umask = os.umask(0o002)
        try:
            with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(
                os.environ, {"XDG_DATA_HOME": str(xdg_data), "T3_CLEAN_TRASH_BIN": ""}, clear=False
            ):
                bname0 = mod.trash_profile_bundle(acp, chosen, mod.Translator("en"), ts="2026-12-10_115959", multi_profile=False)
                trash_root = xdg_data / "Trash"
                for d in (trash_root, trash_root / "files", trash_root / "info"):
                    self.assertEqual(d.lstat().st_mode & 0o777, 0o700, f"expected 0700 for {d}")
                r_rest0 = subprocess.run(["/bin/sh", str(trash_root / "files" / bname0 / "restore.sh")], capture_output=True, text=True)
                self.assertEqual(r_rest0.returncode, 0, r_rest0.stdout + r_rest0.stderr)

                # Pre-occupy base name in info/ and -1 in files/ to exercise collision loop.
                ts = "2026-12-10_120000"
                base_name = f"t3-session-cleaner-{ts}"
                (trash_root / "info" / f"{base_name}.trashinfo").write_text("[Trash Info]\nPath=/existing\n", encoding="utf-8")
                (trash_root / "files" / f"{base_name}-1").mkdir()

                _, reps_c = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
                chosen_c = [s for s in reps_c[0].sessions if s.selected]
                bname = mod.trash_profile_bundle(acp, chosen_c, mod.Translator("en"), ts=ts, multi_profile=False)
                self.assertEqual(bname, f"{base_name}-2")
                trashed = trash_root / "files" / bname
                self.assertTrue((trashed / "manifest.json").is_file())
                self.assertTrue((trashed / "restore.sh").is_file())
                info_txt = (trash_root / "info" / f"{bname}.trashinfo").read_text(encoding="utf-8")
                self.assertTrue(info_txt.startswith("[Trash Info]\nPath="))
                self.assertIn("\nDeletionDate=", info_txt)
                self.assertFalse((trash_root / "info" / f"{base_name}-1.trashinfo").exists())

                r_rest = subprocess.run(["/bin/sh", str(trashed / "restore.sh")], capture_output=True, text=True)
                self.assertEqual(r_rest.returncode, 0, r_rest.stdout + r_rest.stderr)
                self.assertTrue((acp / "conversations" / f"{chosen[0].uuid}.db").exists())
        finally:
            os.umask(old_umask)

        # (2) Unsafe same-fs home Trash (wrong owner, wide permissions, or symlink) must fail directly without calling gio.
        gio_dir = self.root / "gio_bin"
        gio_dir.mkdir()
        gio_dst = self.root / "gio_trash"
        gio_dst.mkdir()
        gio_called = self.root / "gio_called.flag"
        gio_stub = gio_dir / "gio"
        gio_stub.write_text(
            "#!/usr/bin/env python3\n"
            "import shutil, sys\n"
            "from pathlib import Path\n"
            f"Path({str(gio_called)!r}).write_text('called')\n"
            "assert sys.argv[1:3] == ['trash', '--'], sys.argv\n"
            "src = Path(sys.argv[3])\n"
            f"shutil.move(str(src), str(Path({str(gio_dst)!r}) / src.name))\n",
            encoding="utf-8",
        )
        gio_stub.chmod(0o755)

        wide_xdg = self.root / "xdg_wide"
        (wide_xdg / "Trash" / "files").mkdir(parents=True)
        (wide_xdg / "Trash" / "info").mkdir(parents=True)
        (wide_xdg / "Trash").chmod(0o777)
        with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(
            os.environ, {"XDG_DATA_HOME": str(wide_xdg), "T3_CLEAN_TRASH_BIN": "", "PATH": f"{gio_dir}:{os.environ['PATH']}"}, clear=False
        ):
            _, reps_w = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
            chosen_w = [s for s in reps_w[0].sessions if s.selected]
            with self.assertRaises(RuntimeError) as ctx_w:
                mod.trash_profile_bundle(acp, chosen_w, mod.Translator("en"), ts="2026-12-10_120001", multi_profile=False)
            self.assertIn("chmod 700", str(ctx_w.exception))
            self.assertFalse(gio_called.exists())
            self.assertTrue((acp / "conversations" / f"{chosen[0].uuid}.db").exists())

            # Wrong owner: report ownership problem (not chmod 700), never call gio.
            (wide_xdg / "Trash").chmod(0o700)
            (wide_xdg / "Trash" / "files").chmod(0o700)
            (wide_xdg / "Trash" / "info").chmod(0o700)
            with mock.patch("os.getuid", return_value=os.getuid() + 1):
                with self.assertRaises(RuntimeError) as ctx_o:
                    mod.trash_profile_bundle(acp, chosen_w, mod.Translator("en"), ts="2026-12-10_120002", multi_profile=False)
            self.assertIn("not owned", str(ctx_o.exception).lower())
            self.assertNotIn("chmod 700", str(ctx_o.exception))
            self.assertFalse(gio_called.exists())
            self.assertTrue((acp / "conversations" / f"{chosen[0].uuid}.db").exists())

        # Consecutive spaces in XDG_DATA_HOME must be preserved verbatim so chmod does not hit a sibling directory.
        dbl_xdg = self.root / "double  space"
        sgl_xdg = self.root / "double space"
        for base in (dbl_xdg, sgl_xdg):
            (base / "Trash" / "files").mkdir(parents=True)
            (base / "Trash" / "info").mkdir(parents=True)
            (base / "Trash").chmod(0o755)
        with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(
            os.environ, {"XDG_DATA_HOME": str(dbl_xdg), "T3_CLEAN_TRASH_BIN": ""}, clear=False
        ):
            with self.assertRaises(RuntimeError) as ctx_dbl_en:
                mod.trash_profile_bundle(acp, chosen_w, mod.Translator("en"), ts="2026-12-10_120003", multi_profile=False)
            with self.assertRaises(RuntimeError) as ctx_dbl_zh:
                mod.trash_profile_bundle(acp, chosen_w, mod.Translator("zh"), ts="2026-12-10_120003", multi_profile=False)
        msg_dbl_en = str(ctx_dbl_en.exception)
        expected_cmd = f"chmod 700 {shlex.quote(str(dbl_xdg / 'Trash'))}"
        self.assertIn(expected_cmd, msg_dbl_en)
        self.assertIn(expected_cmd, str(ctx_dbl_zh.exception))
        # Executing the exact suggested command fixes only double  space/Trash, leaving double space/Trash untouched.
        cmd_run = msg_dbl_en.split("Run: ", 1)[1].strip()
        r_chmod = subprocess.run(["sh", "-c", cmd_run], capture_output=True, text=True)
        self.assertEqual(r_chmod.returncode, 0, r_chmod.stdout + r_chmod.stderr)
        self.assertEqual((dbl_xdg / "Trash").lstat().st_mode & 0o777, 0o700)
        self.assertEqual((sgl_xdg / "Trash").lstat().st_mode & 0o777, 0o755)

        # Control/ANSI/invisible chars in XDG_DATA_HOME must be escaped and must NOT emit a rewritten chmod command.
        for folder_name, raw_ch, esc_tok in (
            ("xdg_\x1b[31mred", "\x1b", "\\x1b"),
            ("xdg_\u202ebidi", "\u202e", "\\u202e"),
            ("xdg_\u200bzwsp", "\u200b", "\\u200b"),
        ):
            unsafe_xdg = self.root / folder_name
            (unsafe_xdg / "Trash" / "files").mkdir(parents=True)
            (unsafe_xdg / "Trash" / "info").mkdir(parents=True)
            (unsafe_xdg / "Trash").chmod(0o755)
            with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(
                os.environ, {"XDG_DATA_HOME": str(unsafe_xdg), "T3_CLEAN_TRASH_BIN": ""}, clear=False
            ):
                for lang, kw in (("en", "manually"), ("zh", "手动")):
                    with self.assertRaises(RuntimeError) as ctx_unsafe:
                        mod.trash_profile_bundle(acp, chosen_w, mod.Translator(lang), ts="2026-12-10_120003", multi_profile=False)
                    msg_unsafe = str(ctx_unsafe.exception)
                    self.assertNotIn(raw_ch, msg_unsafe)
                    self.assertIn(esc_tok, msg_unsafe)
                    self.assertNotIn("chmod 700", msg_unsafe)
                    self.assertIn("0700", msg_unsafe)
                    self.assertIn(kw, msg_unsafe)

        sym_xdg = self.root / "xdg_sym"
        sym_xdg.mkdir()
        (sym_xdg / "Trash").symlink_to(wide_xdg / "Trash")
        with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(
            os.environ, {"XDG_DATA_HOME": str(sym_xdg), "T3_CLEAN_TRASH_BIN": "", "PATH": f"{gio_dir}:{os.environ['PATH']}"}, clear=False
        ):
            with self.assertRaises(RuntimeError):
                mod.trash_profile_bundle(acp, chosen_w, mod.Translator("en"), ts="2026-12-10_120003", multi_profile=False)
            self.assertFalse(gio_called.exists())

        # (3) Cross-filesystem uses gio only; restore.sh brings files back cleanly.
        with mock.patch.object(sys, "platform", "linux"), mock.patch.object(
            mod, "_linux_trash_route", return_value=("cross", None)
        ), mock.patch.dict(
            os.environ, {"T3_CLEAN_TRASH_BIN": "", "PATH": f"{gio_dir}:{os.environ['PATH']}"}, clear=False
        ):
            _, reps2 = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
            chosen2 = [s for s in reps2[0].sessions if s.selected]
            bname2 = mod.trash_profile_bundle(acp, chosen2, mod.Translator("en"), ts="2026-12-10_120004", multi_profile=False)
            self.assertTrue(gio_called.exists())
            self.assertTrue((gio_dst / bname2 / "restore.sh").is_file())
            r_rest2 = subprocess.run(["/bin/sh", str(gio_dst / bname2 / "restore.sh")], capture_output=True, text=True)
            self.assertEqual(r_rest2.returncode, 0, r_rest2.stdout + r_rest2.stderr)

        # (4) Cross-filesystem without gio -> fail closed before moving originals with both remedies (zh & en).
        for lang in ("en", "zh"):
            with mock.patch.object(sys, "platform", "linux"), mock.patch.object(
                mod, "_linux_trash_route", return_value=("cross", None)
            ), mock.patch.object(mod.shutil, "which", return_value=None), mock.patch.dict(
                os.environ, {"T3_CLEAN_TRASH_BIN": ""}, clear=False
            ):
                _, reps3 = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
                chosen3 = [s for s in reps3[0].sessions if s.selected]
                with self.assertRaises(RuntimeError) as ctx3:
                    mod.trash_profile_bundle(acp, chosen3, mod.Translator(lang), ts="2026-12-10_120005", multi_profile=False)
                msg3 = str(ctx3.exception)
                self.assertIn("libglib2.0-bin", msg3)
                self.assertIn("XDG_DATA_HOME", msg3)
                self.assertTrue((acp / "conversations" / f"{chosen3[0].uuid}.db").exists())

        # (5) Cross-filesystem where gio rejects mount -> rollback preserves originals and error gives both remedies.
        gio_fail_dir = self.root / "gio_fail_bin"
        gio_fail_dir.mkdir()
        gio_fail = gio_fail_dir / "gio"
        gio_fail.write_text("#!/usr/bin/env python3\nimport sys\nsys.stderr.write('Trashing on system internal mounts is not supported\\n')\nsys.exit(1)\n", encoding="utf-8")
        gio_fail.chmod(0o755)
        for lang in ("en", "zh"):
            with mock.patch.object(sys, "platform", "linux"), mock.patch.object(
                mod, "_linux_trash_route", return_value=("cross", None)
            ), mock.patch.dict(
                os.environ, {"T3_CLEAN_TRASH_BIN": "", "PATH": f"{gio_fail_dir}:{os.environ['PATH']}"}, clear=False
            ):
                _, reps4 = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
                chosen4 = [s for s in reps4[0].sessions if s.selected]
                with self.assertRaises(RuntimeError) as ctx4:
                    mod.trash_profile_bundle(acp, chosen4, mod.Translator(lang), ts="2026-12-10_120006", multi_profile=False)
                msg4 = str(ctx4.exception)
                self.assertIn("libglib2.0-bin", msg4)
                self.assertIn("XDG_DATA_HOME", msg4)
                self.assertTrue((acp / "conversations" / f"{chosen4[0].uuid}.db").exists())

    def test_linux_summaries_restore_uses_proc_and_python_sqlite(self):
        t = self.root / "t_linux_restore"
        u_active = "11111111-1111-1111-1111-111111111111"
        u_orphan = "33333333-3333-3333-3333-000000000001"
        acps, _ = make_fixture(t, del_sizes=(), orphan_ids=(u_orphan,))
        acp = acps[0]
        sdb = acp / "conversation_summaries.db"
        jpb = acp / mod.JETBOX_SUMMARIES_FILENAME
        jpb.write_bytes(
            self._pb_summary_entry(u_active, b"act")
            + self._pb_modtime_entry(u_active, 100)
            + self._pb_summary_entry(u_orphan, b"orp")
            + self._pb_modtime_entry(u_orphan, 50)
        )
        xdg_data = self.root / "xdg_data_restore"
        fake_proc = self._make_fake_proc("fake_proc_restore")

        with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(
            os.environ,
            {"XDG_DATA_HOME": str(xdg_data), "T3_CLEAN_TRASH_BIN": "", "T3_CLEAN_PROC_ROOT": str(fake_proc)},
            clear=False,
        ):
            deleted, removed_pb, backup_name = mod.prune_summaries_db(acp, [u_orphan])
        self.assertEqual((deleted, removed_pb), (1, 1))
        restore_sh = xdg_data / "Trash" / "files" / backup_name / "restore.sh"
        script_body = restore_sh.read_text(encoding="utf-8")
        self.assertNotIn("/usr/bin/sqlite3", script_body)
        self.assertNotIn("lsof ", script_body)

        # (1) Unavailable /proc refuses restore.
        r_noproc = subprocess.run(
            ["/bin/sh", str(restore_sh)],
            env={**self.env, "T3_CLEAN_PROC_ROOT": str(self.root / "missing_proc_r")},
            capture_output=True, text=True,
        )
        self.assertNotEqual(r_noproc.returncode, 0)
        self.assertIn("may still be running", r_noproc.stderr)

        # (2) Another PID holding statev2.sqlite in fake /proc refuses restore.
        holder_pid = str(os.getpid() + 50001)
        (fake_proc / holder_pid / "fd").mkdir(parents=True)
        (fake_proc / holder_pid / "fd" / "3").symlink_to((t / "userdata" / "statev2.sqlite").resolve())
        r_busy = subprocess.run(
            ["/bin/sh", str(restore_sh)],
            env={**self.env, "T3_CLEAN_PROC_ROOT": str(fake_proc)},
            capture_output=True, text=True,
        )
        self.assertNotEqual(r_busy.returncode, 0)
        self.assertIn("may still be running", r_busy.stderr)

        # (3) Free fake /proc restores both SQLite row and jetbox .pb entry, idempotently.
        shutil.rmtree(fake_proc / holder_pid)
        r_ok = subprocess.run(
            ["/bin/sh", str(restore_sh)],
            env={**self.env, "T3_CLEAN_PROC_ROOT": str(fake_proc)},
            capture_output=True, text=True,
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        self.assertIn("Restored 1 missing row(s).", r_ok.stdout)
        self.assertIn("Restored 1 missing jetbox_summaries_proto.pb entry(ies).", r_ok.stdout)
        conn = sqlite3.connect(sdb)
        ids = {row[0] for row in conn.execute("SELECT conversation_id FROM conversation_summaries").fetchall()}
        conn.close()
        self.assertEqual(ids, {u_active, u_orphan})
        pb_keys = {k for fn, k, _ in mod._parse_jetbox_summaries_pb_bytes(jpb.read_bytes()) if fn == 1}
        self.assertEqual(pb_keys, {u_active, u_orphan})

        r_idem = subprocess.run(
            ["/bin/sh", str(restore_sh)],
            env={**self.env, "T3_CLEAN_PROC_ROOT": str(fake_proc)},
            capture_output=True, text=True,
        )
        self.assertEqual(r_idem.returncode, 0, r_idem.stdout + r_idem.stderr)
        self.assertIn("Restored 0 missing row(s).", r_idem.stdout)

    def test_platform_fail_closed_t3code_home_env_and_linux_curl_resolution(self):
        # Unsupported platform fails closed with exit code 2.
        with mock.patch.object(sys, "platform", "win32"):
            with self.assertRaises(mod.ContractError):
                mod.platform_family()
            rc = mod.main(["-n", "--skip-lsof"])
            self.assertEqual(rc, 2)

        # T3CODE_HOME sets default --t3-home when flag is omitted; --t3-home still overrides it.
        t_env = self.root / "t_env_home"
        t_cli = self.root / "t_cli_home"
        make_fixture(t_env, del_sizes=(512,))
        make_fixture(t_cli, del_sizes=())
        res_env = subprocess.run(
            [str(SCRIPT), "-n", "--skip-lsof", "--no-color"],
            env={**self.env, "T3CODE_HOME": str(t_env)},
            capture_output=True, text=True,
        )
        self.assertEqual(res_env.returncode, 0, res_env.stdout + res_env.stderr)
        self.assertIn("Deleted 1", res_env.stdout)
        res_override = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t_cli), "-n", "--skip-lsof", "--no-color"],
            env={**self.env, "T3CODE_HOME": str(t_env)},
            capture_output=True, text=True,
        )
        self.assertEqual(res_override.returncode, 0, res_override.stdout + res_override.stderr)
        self.assertNotIn("Deleted 1", res_override.stdout)

        # Linux curl_bin_path falls back to PATH when /usr/bin/curl is absent.
        custom_curl = self.root / "nix_curl"
        custom_curl.write_text("#!/bin/sh\n", encoding="utf-8")
        custom_curl.chmod(0o755)
        with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(
            os.environ, {"T3_CLEAN_CURL_BIN": ""}, clear=False
        ), mock.patch.object(Path, "is_file", return_value=False), mock.patch.object(
            mod.shutil, "which", return_value=str(custom_curl)
        ):
            self.assertEqual(mod.curl_bin_path(), custom_curl)

    def test_owner_lock_guards_index_prune_backup_window_and_restore(self):
        # (1) Locked server-owner.sqlite held by an invisible process (empty fake /proc) blocks index prune even with --skip-lsof.
        t = self.root / "t_owner_lock"
        u_active = "11111111-1111-1111-1111-111111111111"
        u_orphan = "33333333-3333-3333-3333-000000000001"
        acps, _ = make_fixture(t, del_sizes=(512,), orphan_ids=(u_orphan,))
        acp = acps[0]
        owner_db = t / "userdata" / "server-owner.sqlite"
        sdb = acp / "conversation_summaries.db"
        jpb = acp / mod.JETBOX_SUMMARIES_FILENAME
        jpb_orig = (
            self._pb_summary_entry(u_active, b"act")
            + self._pb_summary_entry(u_orphan, b"orp")
        )
        jpb.write_bytes(jpb_orig)
        fake_proc = self._make_fake_proc("fake_proc_empty_owner")

        holder = self._spawn_owner_lock_holder(owner_db)
        try:
            with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(
                os.environ, {"T3_CLEAN_PROC_ROOT": str(fake_proc)}, clear=False
            ):
                _, reps = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
                self.assertIn("invisible process", reps[0].index.index_visibility_error or "")
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = mod.execute_cleanup(
                        t, [], prune_summaries=True, skip_lsof=True,
                        st=mod.make_style(True), tr=mod.Translator("en"),
                    )
                self.assertEqual(rc, 0)
                self.assertIn("cannot verify Antigravity is idle", buf.getvalue())
                conn = sqlite3.connect(sdb)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0], 3)
                conn.close()
        finally:
            self._stop_holder(holder)

        # (2) After release, prune succeeds; locking again blocks restore.sh (restore remains strict).
        xdg_data = self.root / "xdg_owner_restore"
        with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(
            os.environ,
            {"XDG_DATA_HOME": str(xdg_data), "T3_CLEAN_TRASH_BIN": "", "T3_CLEAN_PROC_ROOT": str(fake_proc)},
            clear=False,
        ):
            deleted, removed_pb, backup_name = mod.prune_summaries_db(acp, [u_orphan])
        self.assertEqual((deleted, removed_pb), (1, 1))
        restore_linux = xdg_data / "Trash" / "files" / backup_name / "restore.sh"

        holder2 = self._spawn_owner_lock_holder(owner_db)
        try:
            r_locked = subprocess.run(
                ["/bin/sh", str(restore_linux)],
                env={**self.env, "T3_CLEAN_PROC_ROOT": str(fake_proc)},
                capture_output=True, text=True,
            )
            self.assertNotEqual(r_locked.returncode, 0)
            self.assertIn("server-owner.sqlite is locked", r_locked.stderr)
        finally:
            self._stop_holder(holder2)

        r_ok = subprocess.run(
            ["/bin/sh", str(restore_linux)],
            env={**self.env, "T3_CLEAN_PROC_ROOT": str(fake_proc)},
            capture_output=True, text=True,
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)

        # (3) Missing server-owner.sqlite: Linux blocks index prune & restore (file cleanup still works); macOS uses lsof.
        t_nolock = self.root / "t_nolock"
        acps_nl, _ = make_fixture(t_nolock, del_sizes=(512,), orphan_ids=(u_orphan,), with_owner_lock=False)
        acp_nl = acps_nl[0]
        with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(
            os.environ,
            {"T3_CLEAN_PROC_ROOT": str(fake_proc), "T3_CLEAN_TRASH_BIN": str(self.trash_stub)},
            clear=False,
        ):
            _, reps_nl = mod.build_plan(t_nolock, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=False)
            self.assertIsNotNone(reps_nl[0].index.index_visibility_error)
            self.assertIsNone(reps_nl[0].lsof_error)
            chosen_nl = [s for s in reps_nl[0].sessions if s.selected]
            self.assertEqual(len(chosen_nl), 1)
            out_nl = mod._run_cleanup(
                t_nolock, chosen_nl, prune_summaries=True, skip_lsof=False,
                st=mod.make_style(True), tr=mod.Translator("en"),
            )
            self.assertEqual(out_nl.cleaned_count, 1)
            self.assertEqual(out_nl.pruned_rows, 0)
            self.assertTrue(any("cannot verify Antigravity is idle" in line for line in out_nl.stdout_lines))

        # Removing or symlinking server-owner.sqlite blocks probe and generated Linux restore.sh.
        owner_db.unlink()
        r_missing = subprocess.run(
            ["/bin/sh", str(restore_linux)],
            env={**self.env, "T3_CLEAN_PROC_ROOT": str(fake_proc)},
            capture_output=True, text=True,
        )
        self.assertNotEqual(r_missing.returncode, 0)
        self.assertIn("not found", r_missing.stderr)

        real_dummy = self.root / "dummy_owner.sqlite"
        real_dummy.write_bytes(b"")
        owner_db.symlink_to(real_dummy)
        busy_sym, err_sym = mod.inspect_t3_owner_lock(t / "userdata")
        self.assertFalse(busy_sym)
        self.assertIn("symlink", err_sym or "")
        r_sym = subprocess.run(
            ["/bin/sh", str(restore_linux)],
            env={**self.env, "T3_CLEAN_PROC_ROOT": str(fake_proc)},
            capture_output=True, text=True,
        )
        self.assertNotEqual(r_sym.returncode, 0)
        self.assertIn("symlink", r_sym.stderr)

        # On macOS without server-owner.sqlite, fallback to lsof allows prune when files are not open.
        with mock.patch.object(sys, "platform", "darwin"):
            self.assertEqual(mod.inspect_t3_owner_lock(t_nolock / "userdata"), (False, None))

        # (4) Invisible owner lock acquired DURING backup blocks write on both macOS and Linux, preserving backup & DB/pb.
        for plat in ("darwin", "linux"):
            t_win = self.root / f"t_backup_win_{plat}"
            win_trash = self.root / f"trash_win_{plat}"
            win_stub = make_stub_trash(self.root / f"bin_win_{plat}", win_trash)
            acps_w, _ = make_fixture(t_win, del_sizes=(), orphan_ids=(u_orphan,))
            acp_w = acps_w[0]
            owner_w = t_win / "userdata" / "server-owner.sqlite"
            sdb_w = acp_w / "conversation_summaries.db"
            jpb_w = acp_w / mod.JETBOX_SUMMARIES_FILENAME
            jpb_w.write_bytes(jpb_orig)
            holder_box: list[subprocess.Popen] = []
            orig_send = mod.send_bundle_to_trash

            def send_then_start_t3(bundle_dir: Path, label: str = "trash", tr=None) -> str:
                bname = orig_send(bundle_dir, label=label, tr=tr)
                holder_box.append(self._spawn_owner_lock_holder(owner_w))
                return bname

            def fake_invisible_probes(_db, *, profile_inodes, check_procs=False, **_kw):
                per_p = {acp: (set(), False, None) for acp in profile_inodes}
                procs = {acp.parent: (False, None) for acp in profile_inodes} if check_procs else {}
                return False, None, per_p, procs

            try:
                with mock.patch.object(sys, "platform", plat), mock.patch.dict(
                    os.environ, {"T3_CLEAN_TRASH_BIN": str(win_stub)}, clear=False
                ), mock.patch.object(
                    mod, "send_bundle_to_trash", side_effect=send_then_start_t3
                ), mock.patch.object(
                    mod, "inspect_plan_probes", side_effect=fake_invisible_probes
                ):
                    with self.assertRaises(mod.SummariesPruneError) as ctx_w:
                        mod.prune_summaries_db(acp_w, [u_orphan], tr=mod.Translator("zh"))
                self.assertIn("备份后无法确认 Antigravity 是否已空闲", ctx_w.exception.reason)
                self.assertIn("invisible process", ctx_w.exception.reason)
                self.assertTrue(ctx_w.exception.backup_name.startswith("t3-session-cleaner-summaries-backup-"))
                self.assertTrue((win_trash / ctx_w.exception.backup_name).is_dir())
                conn_w = sqlite3.connect(sdb_w)
                self.assertEqual(conn_w.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0], 2)
                conn_w.close()
                self.assertEqual(jpb_w.read_bytes(), jpb_orig)
            finally:
                for p in holder_box:
                    self._stop_holder(p)

    def test_restore_script_validates_pb_before_mutating_sqlite(self):
        u_active = "11111111-1111-1111-1111-111111111111"
        u_orphan = "33333333-3333-3333-3333-000000000001"
        fake_proc = self._make_fake_proc("fake_proc_pb_guard")
        platforms = ("linux", "darwin") if sys.platform == "darwin" else ("linux",)

        for plat in platforms:
            t = self.root / f"t_pb_guard_{plat}"
            plat_trash = self.root / f"trash_pb_guard_{plat}"
            plat_stub = make_stub_trash(self.root / f"bin_pb_guard_{plat}", plat_trash)
            acps, _ = make_fixture(t, del_sizes=(), orphan_ids=(u_orphan,))
            acp = acps[0]
            sdb = acp / "conversation_summaries.db"
            jpb = acp / mod.JETBOX_SUMMARIES_FILENAME
            jpb.write_bytes(
                self._pb_summary_entry(u_active, b"act")
                + self._pb_summary_entry(u_orphan, b"orp")
            )
            with mock.patch.object(sys, "platform", plat), mock.patch.dict(
                os.environ,
                {"T3_CLEAN_TRASH_BIN": str(plat_stub), "T3_CLEAN_PROC_ROOT": str(fake_proc)},
                clear=False,
            ):
                deleted, removed_pb, backup_name = mod.prune_summaries_db(acp, [u_orphan])
            self.assertEqual((deleted, removed_pb), (1, 1))
            bdir = plat_trash / backup_name
            restore_sh = bdir / "restore.sh"
            bak_jpb = bdir / mod.JETBOX_SUMMARIES_FILENAME
            good_active_pb = jpb.read_bytes()
            good_backup_pb = bak_jpb.read_bytes()
            run_env = {**self.env, "T3_CLEAN_PROC_ROOT": str(fake_proc)}

            # (1) Corrupt active .pb -> restore fails before touching SQLite.
            jpb.write_bytes(b"\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff")
            r_bad_dst = subprocess.run(["/bin/sh", str(restore_sh)], env=run_env, capture_output=True, text=True)
            self.assertNotEqual(r_bad_dst.returncode, 0)
            conn = sqlite3.connect(sdb)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0], 1)
            conn.close()

            # (2) Restore active .pb, corrupt backup .pb -> restore still fails before touching SQLite.
            jpb.write_bytes(good_active_pb)
            bak_jpb.write_bytes(b"\x99\x01")
            r_bad_bak = subprocess.run(["/bin/sh", str(restore_sh)], env=run_env, capture_output=True, text=True)
            self.assertNotEqual(r_bad_bak.returncode, 0)
            conn = sqlite3.connect(sdb)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0], 1)
            conn.close()

            # (3) Repairing both .pb files allows restore to succeed cleanly.
            bak_jpb.write_bytes(good_backup_pb)
            r_good = subprocess.run(["/bin/sh", str(restore_sh)], env=run_env, capture_output=True, text=True)
            self.assertEqual(r_good.returncode, 0, r_good.stdout + r_good.stderr)
            conn = sqlite3.connect(sdb)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0], 2)
            conn.close()

    def test_bilingual_open_file_check_and_no_profiles_path(self):
        # (1) --lang zh must localize open-file check warnings, --apply refusal, and reverify reason.
        t = self.root / "t_i18n_check"
        make_fixture(t, del_sizes=(512,))
        def _fake_sim_err_probes(_db, *, profile_inodes, **_kw):
            return False, None, {acp: (set(), True, "simulated err") for acp in profile_inodes}, {}

        with mock.patch.object(mod, "inspect_plan_probes", side_effect=_fake_sim_err_probes):
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = mod.main(["--t3-home", str(t), "--apply", "-y", "--lang", "zh", "--no-color"])
            self.assertEqual(rc, 2)
            combined = out_buf.getvalue() + err_buf.getvalue()
            self.assertIn("文件占用检测", combined)
            self.assertNotIn("open-file check", combined)

            _, reps_ok = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
            chosen = [s for s in reps_ok[0].sessions if s.selected]
            approved, blocked = mod.reverify_before_execute(t, mod.Translator("zh"), chosen, skip_lsof=False)
            self.assertEqual(approved, [])
            self.assertEqual(len(blocked), 1)
            self.assertIn("文件占用检测失败", blocked[0][1])
            self.assertNotIn("open-file check", blocked[0][1])

        # (2) Empty T3CODE_HOME with no profiles prints the actual scanned path instead of hardcoded ~/.t3.
        t_empty = self.root / "custom_t3_empty"
        make_fixture(t_empty, del_sizes=())
        shutil.rmtree(t_empty / "userdata" / "providers")
        expected_dir = str(t_empty / "userdata" / "providers" / "antigravity")
        for lang in ("zh", "en"):
            res = subprocess.run(
                [str(SCRIPT), "-n", "--skip-lsof", "--no-color", "--lang", lang],
                env={**self.env, "T3CODE_HOME": str(t_empty)},
                capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn(expected_dir, res.stdout)
            self.assertNotIn("~/.t3", res.stdout)

        # (3) Linux missing server-owner.sqlite distinguishes unverified from running in Chinese TUI.
        t_nl = self.root / "t_tui_unverified"
        u_orphan = "33333333-3333-3333-3333-000000000001"
        make_fixture(t_nl, del_sizes=(), orphan_ids=(u_orphan,), with_owner_lock=False)
        fake_proc = self._make_fake_proc("fake_proc_tui_unv")
        with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(
            os.environ, {"T3_CLEAN_PROC_ROOT": str(fake_proc)}, clear=False
        ):
            _, reps_nl = mod.build_plan(t_nl, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=False)
            snap_nl = mod.build_menu_snapshot(reps_nl)
        self.assertFalse(snap_nl.profiles_in_use)
        self.assertEqual(snap_nl.profiles_unverified_reason, "server-owner.sqlite not found")
        self.assertTrue(snap_nl.profiles_busy)
        zh_tr = mod.Translator("zh")
        card_txt = "\n".join(mod._render_home_card(snap_nl, 84, mod.make_style(True), zh_tr))
        self.assertIn("无法确认状态", card_txt)
        self.assertNotIn("运行中", card_txt)
        can_p, est_p, blk_p = mod.can_prune_summaries_now(reps_nl, snap_nl, [], only_cleaned=False)
        self.assertEqual((can_p, est_p, blk_p), (False, 1, "unverified"))
        notice_txt = zh_tr("notice_idx_unverified", err=snap_nl.profiles_unverified_reason)
        self.assertIn("无法确认", notice_txt)
        self.assertIn("server-owner.sqlite not found", notice_txt)
        self.assertNotIn("正在运行", notice_txt)

        if sys.platform.startswith("linux"):
            rc_pty, caps = run_pty(
                [str(SCRIPT), "--t3-home", str(t_nl), "--lang", "zh", "--no-color", "-i"],
                env={**self.env, "T3_CLEAN_PROC_ROOT": str(fake_proc)},
                steps=[(b"\x1b[A\r", "无法确认"), (b"q", None)],
            )
            self.assertEqual(rc_pty, 0)
            full_tui = "\n".join(strip_ansi(c) for c in caps)
            self.assertIn("无法确认状态", full_tui)
            self.assertIn("server-owner.sqlite not found", full_tui)
            self.assertNotIn("正在运行", full_tui)
            self.assertNotIn("需结束 agy", full_tui)

    def test_probe_failures_report_unverified_not_running(self):
        u_active = "11111111-1111-1111-1111-111111111111"
        u_orphan = "33333333-3333-3333-3333-000000000001"
        jpb_orig = self._pb_summary_entry(u_active, b"act") + self._pb_summary_entry(u_orphan, b"orp")

        # (1) Linux idle server-owner.sqlite + unreadable /proc: TUI & CLI report unverified (not running), no DB write.
        t_proc = self.root / "t_proc_unv"
        acps_p, _ = make_fixture(t_proc, del_sizes=(), orphan_ids=(u_orphan,), with_owner_lock=True)
        sdb_p = acps_p[0] / "conversation_summaries.db"
        sdb_p_hash = hashlib.sha256(sdb_p.read_bytes()).hexdigest()
        missing_proc = self.root / "missing_proc_unv"

        with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(
            os.environ, {"T3_CLEAN_PROC_ROOT": str(missing_proc)}, clear=False
        ):
            _, reps_p = mod.build_plan(t_proc, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=False)
            self.assertFalse(reps_p[0].index.summaries_open)
            self.assertIsNotNone(reps_p[0].lsof_error)
            snap_p = mod.build_menu_snapshot(reps_p)
            self.assertFalse(snap_p.profiles_in_use)
            self.assertIsNotNone(snap_p.profiles_unverified_reason)
            self.assertTrue(snap_p.profiles_busy)
            for lang, exp_unv, bad_run in (("zh", "无法确认状态", "运行中"), ("en", "Unverified", "agy running")):
                card = "\n".join(mod._render_home_card(snap_p, 84, mod.make_style(True), mod.Translator(lang)))
                self.assertIn(exp_unv, card)
                self.assertNotIn(bad_run, card)
            self.assertEqual(mod.can_prune_summaries_now(reps_p, snap_p, [], only_cleaned=False), (False, 1, "unverified"))

            # Contrast: holding owner lock with unreadable /proc still reports unverified (cannot prove visibility).
            holder = self._spawn_owner_lock_holder(t_proc / "userdata" / "server-owner.sqlite")
            try:
                _, reps_unv_lock = mod.build_plan(t_proc, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=False)
                snap_unv_lock = mod.build_menu_snapshot(reps_unv_lock)
                self.assertFalse(snap_unv_lock.profiles_in_use)
                self.assertIsNotNone(reps_unv_lock[0].index.index_visibility_error)
                self.assertEqual(mod.can_prune_summaries_now(reps_unv_lock, snap_unv_lock, [], only_cleaned=False), (False, 1, "unverified"))
            finally:
                self._stop_holder(holder)

        if sys.platform.startswith("linux"):
            for lang, exp_notice, bad_txt in (("zh", "无法确认", "需结束 agy"), ("en", "Cannot verify", "Stop agy")):
                rc_pty, caps = run_pty(
                    [str(SCRIPT), "--t3-home", str(t_proc), "--lang", lang, "--no-color", "-i"],
                    env={**self.env, "T3_CLEAN_PROC_ROOT": str(missing_proc)},
                    steps=[(b"\x1b[A\r", exp_notice), (b"q", None)],
                )
                self.assertEqual(rc_pty, 0)
                full = "\n".join(strip_ansi(c) for c in caps)
                self.assertIn(exp_notice, full)
                self.assertNotIn(bad_txt, full)
            self.assertEqual(hashlib.sha256(sdb_p.read_bytes()).hexdigest(), sdb_p_hash)

        # (2) macOS without owner lock: lsof failing after backup reports unverified; actual index handle open reports started/open.
        for lang, exp_err_sub, exp_open_sub in (
            ("zh", "备份后无法确认 Antigravity 是否已空闲", "备份期间检测到 Antigravity 已启动或索引文件被占用"),
            ("en", "cannot verify Antigravity is idle after backup", "Antigravity started or index files opened during backup"),
        ):
            t_mac = self.root / f"t_mac_post_{lang}"
            mac_trash = self.root / f"trash_mac_post_{lang}"
            mac_stub = make_stub_trash(self.root / f"bin_mac_post_{lang}", mac_trash)
            acps_m, _ = make_fixture(t_mac, del_sizes=(), orphan_ids=(u_orphan,), with_owner_lock=False)
            acp_m = acps_m[0]
            sdb_m = acp_m / "conversation_summaries.db"
            jpb_m = acp_m / mod.JETBOX_SUMMARIES_FILENAME
            jpb_m.write_bytes(jpb_orig)
            sdb_m_hash = hashlib.sha256(sdb_m.read_bytes()).hexdigest()
            jpb_m_hash = hashlib.sha256(jpb_m.read_bytes()).hexdigest()

            def fake_lsof_fail_after_backup(_db, *, profile_inodes, check_procs=False, **_kw):
                # Succeed during preview and re-scan; fail once the backup bundle has landed in Trash.
                if any(mac_trash.iterdir()):
                    per_p = {acp: (set(), True, "lsof exited with code 2") for acp in profile_inodes}
                    procs = {acp.parent: (False, None) for acp in profile_inodes} if check_procs else {}
                    return False, "lsof exited with code 2", per_p, procs
                per_p = {acp: (set(), False, None) for acp in profile_inodes}
                procs = {acp.parent: (False, None) for acp in profile_inodes} if check_procs else {}
                return False, None, per_p, procs

            with mock.patch.object(sys, "platform", "darwin"), mock.patch.dict(
                os.environ, {"T3_CLEAN_TRASH_BIN": str(mac_stub)}, clear=False
            ), mock.patch.object(
                mod, "inspect_plan_probes", side_effect=fake_lsof_fail_after_backup
            ), mock.patch.object(
                mod, "is_profile_in_use_by_process", return_value=(False, None)
            ):
                _, reps_m = mod.build_plan(t_mac, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=False)
                out_buf, err_buf = io.StringIO(), io.StringIO()
                with redirect_stdout(out_buf), redirect_stderr(err_buf):
                    rc_m = mod.execute_cleanup(
                        t_mac, [], prune_summaries=True, skip_lsof=False,
                        st=mod.make_style(True), tr=mod.Translator(lang),
                    )
            self.assertEqual(rc_m, 1)
            combined_m = out_buf.getvalue() + err_buf.getvalue()
            self.assertIn(exp_err_sub, err_buf.getvalue())
            self.assertIn("lsof exited with code 2", err_buf.getvalue())
            self.assertNotIn(exp_open_sub, combined_m)
            self.assertEqual(hashlib.sha256(sdb_m.read_bytes()).hexdigest(), sdb_m_hash)
            self.assertEqual(hashlib.sha256(jpb_m.read_bytes()).hexdigest(), jpb_m_hash)
            self.assertEqual(len(list(mac_trash.iterdir())), 1)

            # Contrast: conversation_summaries.db actually open after backup reports started/open.
            def fake_summary_open_probes(_db, *, profile_inodes, **_kw):
                return False, None, {acp: (set(), True, None) for acp in profile_inodes}, {}

            with mock.patch.object(sys, "platform", "darwin"), mock.patch.dict(
                os.environ, {"T3_CLEAN_TRASH_BIN": str(mac_stub)}, clear=False
            ), mock.patch.object(mod, "inspect_plan_probes", side_effect=fake_summary_open_probes):
                with self.assertRaises(mod.SummariesPruneError) as ctx_open:
                    mod.prune_summaries_db(acp_m, [u_orphan], tr=mod.Translator(lang))
            self.assertIn(exp_open_sub, ctx_open.exception.reason)
            self.assertEqual(hashlib.sha256(sdb_m.read_bytes()).hexdigest(), sdb_m_hash)

        # (3) ps returning non-zero OR failing to start (OSError) still blocks CLI & TUI cleanly without crashing.
        t_ps = self.root / "t_ps_fail"
        acps_ps, _ = make_fixture(t_ps, del_sizes=(), orphan_ids=(u_orphan,), with_owner_lock=True)
        sdb_ps = acps_ps[0] / "conversation_summaries.db"
        sdb_ps_hash = hashlib.sha256(sdb_ps.read_bytes()).hexdigest()

        ps_cases = (
            ("bad_ps_bin", "#!/bin/sh\necho 'ps failed' >&2\nexit 1\n", "ps failed"),
            ("broken_ps_bin", "#!/nonexistent-interpreter-for-test\n", None),
        )
        for dirname, script_body, exact_err in ps_cases:
            ps_bin_dir = self.root / dirname
            ps_bin_dir.mkdir()
            stub_ps = ps_bin_dir / "ps"
            stub_ps.write_text(script_body, encoding="utf-8")
            stub_ps.chmod(0o755)

            def fake_clean_lsof_only(_db, *, profile_inodes, check_procs=False, **_kw):
                per_p = {acp: (set(), False, None) for acp in profile_inodes}
                procs = mod.inspect_profiles_in_use_by_process([acp.parent for acp in profile_inodes]) if check_procs else {}
                return False, None, per_p, procs

            with mock.patch.object(sys, "platform", "darwin"), mock.patch.dict(
                os.environ, {"PATH": f"{ps_bin_dir}:{os.environ['PATH']}"}, clear=False
            ), mock.patch.object(
                mod, "inspect_plan_probes", side_effect=fake_clean_lsof_only
            ):
                in_use_ps, err_ps = mod.is_profile_in_use_by_process(acps_ps[0].parent)
                self.assertTrue(in_use_ps)
                self.assertTrue(err_ps)
                if exact_err is not None:
                    self.assertEqual(err_ps, exact_err)
                _, reps_ps = mod.build_plan(t_ps, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=False)
                snap_ps = mod.build_menu_snapshot(reps_ps)
                self.assertFalse(snap_ps.profiles_in_use)
                self.assertTrue(snap_ps.profiles_unverified_reason)
                self.assertTrue(snap_ps.profiles_busy)
                self.assertEqual(mod.can_prune_summaries_now(reps_ps, snap_ps, [], only_cleaned=False), (False, 1, "unverified"))

                for lang, exp_unv, bad_busy in (("zh", "无法确认 Antigravity 是否已空闲", "正被运行中的"), ("en", "cannot verify Antigravity is idle", "in use by Antigravity")):
                    out_ps = mod._run_cleanup(
                        t_ps, [], prune_summaries=True, skip_lsof=False,
                        st=mod.make_style(True), tr=mod.Translator(lang),
                    )
                    joined_ps = "\n".join(out_ps.stdout_lines)
                    self.assertEqual(out_ps.pruned_rows, 0)
                    self.assertIn(exp_unv, joined_ps)
                    self.assertNotIn(bad_busy, joined_ps)

        if sys.platform == "darwin":
            broken_dir = self.root / "broken_ps_bin"
            # Open summaries DB handle with broken ps still reports explicit Antigravity running without crashing.
            sdb_holder = subprocess.Popen(
                [sys.executable, "-c", f"import sys, time; f = open({str(sdb_ps)!r}, 'rb'); print('READY', flush=True); time.sleep(30)"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(sdb_holder.stdout.readline().strip(), "READY")
                rc_pty, caps = run_pty(
                    [str(SCRIPT), "--t3-home", str(t_ps), "--lang", "en", "--no-color", "-i"],
                    env={**self.env, "PATH": f"{broken_dir}:{self.env['PATH']}"},
                    steps=[(b"q", None)],
                )
                self.assertEqual(rc_pty, 0)
                self.assertIn("agy running", "\n".join(strip_ansi(c) for c in caps))
            finally:
                sdb_holder.terminate()
                sdb_holder.wait(timeout=3)
                sdb_holder.stdout.close()
                sdb_holder.stderr.close()
        self.assertEqual(hashlib.sha256(sdb_ps.read_bytes()).hexdigest(), sdb_ps_hash)

    def test_prune_summaries_guards_symlink_identity_pb_drift_and_agy_after_backup(self):
        u_active = "11111111-1111-1111-1111-111111111111"
        u_orphan = "33333333-3333-3333-3333-000000000001"
        u_new = "33333333-3333-3333-3333-000000000002"

        # (1) Entry-time symlink on conversation_summaries.db raises ContractError without touching external DB.
        t_sym = self.root / "t_sdb_sym"
        acps_sym, _ = make_fixture(t_sym, del_sizes=(), orphan_ids=(u_orphan,))
        acp_sym = acps_sym[0]
        sdb_sym = acp_sym / "conversation_summaries.db"
        ext_db = self.root / "external_summaries.db"
        shutil.copy2(sdb_sym, ext_db)
        for suf in ("", "-wal", "-shm", "-journal"):
            p = Path(str(sdb_sym) + suf)
            if p.exists():
                p.unlink()
        sdb_sym.symlink_to(ext_db)
        ext_hash = hashlib.sha256(ext_db.read_bytes()).hexdigest()
        with self.assertRaises(mod.ContractError):
            mod.prune_summaries_db(acp_sym, [u_orphan])
        self.assertEqual(hashlib.sha256(ext_db.read_bytes()).hexdigest(), ext_hash)

        # (2) Post-backup drift: .pb modified, agy started, sdb removed/replaced/symlinked, or connect failure.
        for scenario in ("pb_modified", "agy_started", "sdb_removed", "sdb_replaced", "sdb_symlinked", "connect_fail"):
            t = self.root / f"t_post_bak_{scenario}"
            acps, _ = make_fixture(t, del_sizes=(), orphan_ids=(u_orphan,))
            acp = acps[0]
            sdb = acp / "conversation_summaries.db"
            jpb = acp / mod.JETBOX_SUMMARIES_FILENAME
            jpb_orig = self._pb_summary_entry(u_active, b"act") + self._pb_summary_entry(u_orphan, b"orp")
            jpb.write_bytes(jpb_orig)
            sdb_orig_hash = hashlib.sha256(sdb.read_bytes()).hexdigest()
            other_db = self.root / f"other_{scenario}.db"
            shutil.copy2(sdb, other_db)
            other_hash = hashlib.sha256(other_db.read_bytes()).hexdigest()
            real_backup = mod.backup_summaries_to_trash
            real_connect = sqlite3.connect
            agy_procs: list = []

            def backup_and_mutate(*a, **kw):
                bname = real_backup(*a, **kw)
                if scenario == "pb_modified":
                    jpb.write_bytes(jpb_orig + self._pb_summary_entry(u_new, b"new"))
                elif scenario == "agy_started":
                    p = subprocess.Popen(
                        [sys.executable, "-c", "import sys, time; print('READY', flush=True); time.sleep(30)",
                         "--gemini-dir", str(acp.parent.resolve())],
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    )
                    agy_procs.append(p)
                    self.assertEqual(p.stdout.readline().strip(), "READY")
                elif scenario == "sdb_removed":
                    for suf in ("", "-wal", "-shm", "-journal"):
                        p = Path(str(sdb) + suf)
                        if p.exists():
                            p.unlink()
                elif scenario == "sdb_replaced":
                    # Move original aside first so the replacement gets a distinct inode.
                    moved_orig = acp / "orig_moved_aside.db"
                    sdb.rename(moved_orig)
                    shutil.copy2(other_db, sdb)
                elif scenario == "sdb_symlinked":
                    moved_orig = acp / "orig_moved_aside.db"
                    sdb.rename(moved_orig)
                    sdb.symlink_to(other_db)
                return bname

            def fake_connect(path, *a, **kw):
                if scenario == "connect_fail" and "mode=rw" in str(path):
                    raise sqlite3.OperationalError("simulated connect failure")
                return real_connect(path, *a, **kw)

            try:
                with mock.patch.object(mod, "backup_summaries_to_trash", side_effect=backup_and_mutate), mock.patch(
                    "sqlite3.connect", side_effect=fake_connect
                ):
                    with self.assertRaises(mod.SummariesPruneError) as ctx:
                        mod.prune_summaries_db(acp, [u_orphan], tr=mod.Translator("en"))
            finally:
                for p in agy_procs:
                    if p.poll() is None:
                        p.terminate()
                        p.wait(timeout=3)
                    p.stdout.close()
                    p.stderr.close()

            self.assertTrue(ctx.exception.backup_name.startswith("t3-session-cleaner-summaries-backup-"))
            if scenario == "pb_modified":
                self.assertEqual(jpb.read_bytes(), jpb_orig + self._pb_summary_entry(u_new, b"new"))
                self.assertEqual(hashlib.sha256(sdb.read_bytes()).hexdigest(), sdb_orig_hash)
            elif scenario == "sdb_removed":
                self.assertFalse(sdb.exists())
                self.assertEqual(jpb.read_bytes(), jpb_orig)
            elif scenario == "sdb_replaced":
                self.assertEqual(hashlib.sha256(sdb.read_bytes()).hexdigest(), other_hash)
                self.assertEqual(jpb.read_bytes(), jpb_orig)
            elif scenario == "sdb_symlinked":
                self.assertEqual(hashlib.sha256(other_db.read_bytes()).hexdigest(), other_hash)
                self.assertEqual(jpb.read_bytes(), jpb_orig)
            else:
                self.assertEqual(hashlib.sha256(sdb.read_bytes()).hexdigest(), sdb_orig_hash)
                self.assertEqual(jpb.read_bytes(), jpb_orig)

        # (3) .pb absent before backup but appearing (file or symlink) during backup stops write; absent throughout succeeds.
        for appear_kind in ("file", "symlink"):
            t_app = self.root / f"t_pb_appear_{appear_kind}"
            acps_a, _ = make_fixture(t_app, del_sizes=(), orphan_ids=(u_orphan,))
            acp_a = acps_a[0]
            sdb_a = acp_a / "conversation_summaries.db"
            jpb_a = acp_a / mod.JETBOX_SUMMARIES_FILENAME
            self.assertFalse(jpb_a.exists())
            sdb_a_hash = hashlib.sha256(sdb_a.read_bytes()).hexdigest()
            new_pb_bytes = self._pb_summary_entry(u_active, b"act") + self._pb_summary_entry(u_orphan, b"orp")
            real_backup_a = mod.backup_summaries_to_trash

            def backup_then_appear(*a, **kw):
                bname = real_backup_a(*a, **kw)
                if appear_kind == "file":
                    jpb_a.write_bytes(new_pb_bytes)
                else:
                    jpb_a.symlink_to(self.root / "dangling_pb_target")
                return bname

            with mock.patch.object(mod, "backup_summaries_to_trash", side_effect=backup_then_appear):
                with self.assertRaises(mod.SummariesPruneError) as ctx_app:
                    mod.prune_summaries_db(acp_a, [u_orphan], tr=mod.Translator("en"))
            self.assertTrue(ctx_app.exception.backup_name.startswith("t3-session-cleaner-summaries-backup-"))
            self.assertIn("changed during backup", ctx_app.exception.reason)
            self.assertEqual(hashlib.sha256(sdb_a.read_bytes()).hexdigest(), sdb_a_hash)
            if appear_kind == "file":
                self.assertEqual(jpb_a.read_bytes(), new_pb_bytes)
            else:
                self.assertTrue(jpb_a.is_symlink())

        t_no_pb = self.root / "t_no_pb_ok"
        acps_np, _ = make_fixture(t_no_pb, del_sizes=(), orphan_ids=(u_orphan,))
        deleted_np, removed_pb_np, bname_np = mod.prune_summaries_db(acps_np[0], [u_orphan])
        self.assertEqual((deleted_np, removed_pb_np), (1, 0))
        self.assertTrue(bname_np.startswith("t3-session-cleaner-summaries-backup-"))

    def test_managed_dir_symlinks_and_reverify_new_path_blocked(self):
        u_active = "11111111-1111-1111-1111-111111111111"
        u_orphan = "33333333-3333-3333-3333-000000000001"

        # (1) Scan-time symlink on conversations/ (internal implicit/, external, dangling) with multi-profile fails closed (exit 2).
        for kind in ("implicit", "external", "dangling"):
            t = self.root / f"t_sym_scan_{kind}"
            acps, del_ids = make_fixture(t, del_sizes=(512,), orphan_ids=(u_orphan,), multi_profile=True)
            acp0, acp1 = acps
            conv0 = acp0 / "conversations"
            if kind == "implicit":
                target_dir = acp0 / "implicit"
                target_dir.mkdir()
                shutil.copy2(conv0 / f"{u_active}.db", target_dir / f"{u_active}.db")
                shutil.copy2(conv0 / f"{del_ids[0]}.db", target_dir / f"{del_ids[0]}.db")
                target_file = target_dir / f"{del_ids[0]}.db"
            elif kind == "external":
                target_dir = self.root / f"ext_conv_{kind}"
                target_dir.mkdir()
                shutil.copy2(conv0 / f"{u_active}.db", target_dir / f"{u_active}.db")
                shutil.copy2(conv0 / f"{del_ids[0]}.db", target_dir / f"{del_ids[0]}.db")
                target_file = target_dir / f"{del_ids[0]}.db"
            else:
                target_dir = self.root / f"missing_target_{kind}"
                target_file = None
            shutil.rmtree(conv0)
            conv0.symlink_to(target_dir)
            sdb0_hash = hashlib.sha256((acp0 / "conversation_summaries.db").read_bytes()).hexdigest()
            sdb1_hash = hashlib.sha256((acp1 / "conversation_summaries.db").read_bytes()).hexdigest()

            res = subprocess.run(
                [str(SCRIPT), "--t3-home", str(t), "--apply", "-y", "--prune-summaries", "--skip-lsof", "--no-color"],
                env=self.env, capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertEqual(hashlib.sha256((acp0 / "conversation_summaries.db").read_bytes()).hexdigest(), sdb0_hash)
            self.assertEqual(hashlib.sha256((acp1 / "conversation_summaries.db").read_bytes()).hexdigest(), sdb1_hash)
            if target_file is not None:
                self.assertTrue(target_file.exists())

        # Scan-time symlink on brain/ and annotations/ (internal implicit/ or dangling) also fails closed (exit 2).
        for sub_name in ("brain", "annotations"):
            for link_kind in ("implicit", "dangling"):
                t_sub = self.root / f"t_sym_scan_{sub_name}_{link_kind}"
                acps_sub, _ = make_fixture(t_sub, del_sizes=(512,), orphan_ids=(u_orphan,))
                acp_sub = acps_sub[0]
                sub_dir = acp_sub / sub_name
                if sub_dir.exists():
                    shutil.rmtree(sub_dir)
                if link_kind == "implicit":
                    tgt = acp_sub / "implicit"
                    tgt.mkdir(exist_ok=True)
                else:
                    tgt = self.root / f"missing_{sub_name}_{link_kind}"
                sub_dir.symlink_to(tgt)
                sdb_sub_hash = hashlib.sha256((acp_sub / "conversation_summaries.db").read_bytes()).hexdigest()
                res_sub = subprocess.run(
                    [str(SCRIPT), "--t3-home", str(t_sub), "--apply", "-y", "--prune-summaries", "--skip-lsof", "--no-color"],
                    env=self.env, capture_output=True, text=True,
                )
                self.assertEqual(res_sub.returncode, 2, res_sub.stdout + res_sub.stderr)
                self.assertEqual(hashlib.sha256((acp_sub / "conversation_summaries.db").read_bytes()).hexdigest(), sdb_sub_hash)

        # (2) Preview-then-swap (with active session inside target so breaker does not mask symlink check) fails closed (exit 2).
        t_prev = self.root / "t_sym_after_preview"
        acps_p, del_p = make_fixture(t_prev, del_sizes=(512,), orphan_ids=(u_orphan,))
        acp_p = acps_p[0]
        _, reps_p = mod.build_plan(t_prev, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen_p = [s for s in reps_p[0].sessions if s.selected]
        imp_p = acp_p / "implicit"
        imp_p.mkdir()
        shutil.copy2(acp_p / "conversations" / f"{u_active}.db", imp_p / f"{u_active}.db")
        shutil.copy2(acp_p / "conversations" / f"{del_p[0]}.db", imp_p / f"{del_p[0]}.db")
        shutil.rmtree(acp_p / "conversations")
        (acp_p / "conversations").symlink_to(imp_p)
        out_p = mod._run_cleanup(
            t_prev, chosen_p, prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en")
        )
        self.assertEqual(out_p.exit_code, 2)
        self.assertTrue((imp_p / f"{del_p[0]}.db").exists())

        # (3) Pre-manifest swap, post-manifest swap (empty & same-name), and mid-move swap (empty & same-name) never write into implicit/.
        for swap_mode in ("pre_manifest", "post_manifest_empty", "post_manifest_same", "mid_move", "mid_move_empty"):
            t_s = self.root / f"t_swap_{swap_mode}"
            acps_s, del_s = make_fixture(t_s, del_sizes=(512, 512), orphan_ids=(u_orphan,))
            acp_s = acps_s[0]
            conv_s = acp_s / "conversations"
            imp_s = acp_s / "implicit"
            imp_s.mkdir()
            if swap_mode in ("post_manifest_same", "mid_move"):
                shutil.copy2(conv_s / f"{del_s[0]}.db", imp_s / f"{del_s[0]}.db")
                shutil.copy2(conv_s / f"{del_s[1]}.db", imp_s / f"{del_s[1]}.db")
            _, reps_s = mod.build_plan(t_s, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
            chosen_s = [s for s in reps_s[0].sessions if s.selected]
            self.assertEqual(len(chosen_s), 2)
            orig_bak_dir = self.root / f"orig_conv_{swap_mode}"

            def swap_conv_to_implicit():
                if not conv_s.is_symlink():
                    conv_s.rename(orig_bak_dir)
                    conv_s.symlink_to(imp_s)

            if swap_mode == "pre_manifest":
                swap_conv_to_implicit()
                with self.assertRaises(RuntimeError):
                    mod.trash_profile_bundle(acp_s, chosen_s, mod.Translator("en"), ts="2026-12-10_000001", multi_profile=False)
                self.assertEqual(len(list(orig_bak_dir.glob("22222222-*.db"))), 2)
            elif swap_mode in ("post_manifest_empty", "post_manifest_same"):
                real_build_restore = mod.build_restore_script

                def build_then_swap(*a, **kw):
                    script = real_build_restore(*a, **kw)
                    swap_conv_to_implicit()
                    return script

                with mock.patch.object(mod, "build_restore_script", side_effect=build_then_swap):
                    with self.assertRaises(RuntimeError):
                        mod.trash_profile_bundle(acp_s, chosen_s, mod.Translator("en"), ts="2026-12-10_000002", multi_profile=False)
                if swap_mode == "post_manifest_same":
                    self.assertTrue((imp_s / f"{del_s[0]}.db").exists())
                    self.assertTrue((imp_s / f"{del_s[1]}.db").exists())
                self.assertEqual(len(list(orig_bak_dir.glob("22222222-*.db"))), 2)
            else:
                real_rename = os.rename
                move_count = {"n": 0}

                def rename_then_swap(src, dst):
                    real_rename(src, dst)
                    move_count["n"] += 1
                    if move_count["n"] == 1:
                        swap_conv_to_implicit()

                with mock.patch.object(os, "rename", side_effect=rename_then_swap):
                    with self.assertRaises(mod.PartialRollbackError) as ctx_rb:
                        mod.trash_profile_bundle(acp_s, chosen_s, mod.Translator("en"), ts="2026-12-10_000003", multi_profile=False)
                self.assertTrue(ctx_rb.exception.bundle_dir.exists())
                self.assertTrue((ctx_rb.exception.bundle_dir / "restore.sh").is_file())
                # First moved session stayed in staging rather than rolling back into implicit/.
                self.assertEqual(len(list((ctx_rb.exception.bundle_dir / "conversations").glob("*.db"))), 1)
                expected_imp_count = 0 if swap_mode == "mid_move_empty" else 2
                self.assertEqual(len(list(imp_s.glob("*.db"))), expected_imp_count)

        # (4) New sidecar introduced with preserved old mtime after preview is blocked by reverify.
        t_rev = self.root / "t_rev_new_path"
        acps_r, del_r = make_fixture(t_rev, del_sizes=(512,))
        acp_r = acps_r[0]
        _, reps_r = mod.build_plan(t_rev, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen_r = [s for s in reps_r[0].sessions if s.selected]
        orig_db = acp_r / "conversations" / f"{del_r[0]}.db"
        old_st = orig_db.stat()
        wal = acp_r / "conversations" / f"{del_r[0]}.db-wal"
        wal.write_bytes(b"WAL")
        os.utime(wal, (old_st.st_atime, old_st.st_mtime - 60))
        approved, blocked = mod.reverify_before_execute(t_rev, mod.Translator("en"), chosen_r, skip_lsof=True)
        self.assertEqual(approved, [])
        self.assertEqual(len(blocked), 1)
        self.assertIn("modified", blocked[0][1])

    def test_process_probe_symlink_locale_boundary_and_bad_utf8_ps(self):
        # (1) Symlinked data root, symlinked providers/antigravity, and shared-prefix sibling profiles.
        real_root = self.root / "real_storage_中文_🚀"
        acps_real, _ = make_fixture(real_root, del_sizes=())
        link_root = self.root / "linked_t3_home"
        link_root.symlink_to(real_root)
        pdir_via_link = link_root / "userdata" / "providers" / "antigravity" / acps_real[0].parent.name
        pdir_real = acps_real[0].parent

        # Direct symlinked providers/antigravity pointing to external storage directory.
        t_p_sym = self.root / "t_prov_sym"
        (t_p_sym / "userdata" / "providers").mkdir(parents=True)
        ext_agy_root = self.root / "ext_agy_中文"
        ext_prof = ext_agy_root / profile_name("aaaa1111") / "antigravity-acp"
        ext_prof.mkdir(parents=True)
        (t_p_sym / "userdata" / "providers" / "antigravity").symlink_to(ext_agy_root)
        pdir_prov_sym = t_p_sym / "userdata" / "providers" / "antigravity" / ext_prof.parent.name

        # Linux /proc fixture: symlinked path, resolved path under symlinked providers/, and prefix boundary.
        fake_proc = self._make_fake_proc("fake_proc_proc_boundary")
        p_prefix = fake_proc / str(os.getpid() + 61001)
        p_prefix.mkdir()
        (p_prefix / "cmdline").write_bytes(
            b"agy\x00--gemini-dir\x00" + str(pdir_via_link).encode("utf-8") + b"extra\x00"
        )
        p_prefix2 = fake_proc / str(os.getpid() + 61002)
        p_prefix2.mkdir()
        (p_prefix2 / "cmdline").write_bytes(
            b"agy\x00--gemini-dir\x00" + str(pdir_via_link).encode("utf-8") + b"_2\x00"
        )
        with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(
            os.environ, {"T3_CLEAN_PROC_ROOT": str(fake_proc)}, clear=False
        ):
            self.assertEqual(mod.is_profile_in_use_by_process(pdir_via_link), (False, None))
            p_hit_link = fake_proc / str(os.getpid() + 61003)
            p_hit_link.mkdir()
            (p_hit_link / "cmdline").write_bytes(
                b"agy\x00--gemini-dir\x00" + str(pdir_via_link).encode("utf-8") + b"\x00"
            )
            self.assertEqual(mod.is_profile_in_use_by_process(pdir_real), (True, None))
            shutil.rmtree(p_hit_link)

            p_hit_ext = fake_proc / str(os.getpid() + 61004)
            p_hit_ext.mkdir()
            (p_hit_ext / "cmdline").write_bytes(
                b"agy\x00--gemini-dir\x00" + str(ext_prof.parent.resolve()).encode("utf-8") + b"\x00"
            )
            self.assertEqual(mod.is_profile_in_use_by_process(pdir_prov_sym), (True, None))

        # (2) macOS real ps under LC_ALL=C detects non-ASCII resolved paths and symlinked roots without prefix false positives.
        if sys.platform == "darwin":
            dummy_prefix = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(10)", f"--gemini-dir={pdir_prov_sym.resolve()}extra"]
            )
            try:
                with mock.patch.dict(os.environ, {"LC_ALL": "C"}, clear=False):
                    self.assertEqual(mod.is_profile_in_use_by_process(pdir_prov_sym), (False, None))
            finally:
                self._stop_holder(dummy_prefix)

            dummy_real = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(10)", f"--gemini-dir={pdir_prov_sym.resolve()}"]
            )
            try:
                with mock.patch.dict(os.environ, {"LC_ALL": "C"}, clear=False):
                    self.assertEqual(mod.is_profile_in_use_by_process(pdir_prov_sym), (True, None))
            finally:
                self._stop_holder(dummy_real)

            dummy_link = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(10)", f"--gemini-dir={pdir_via_link}"]
            )
            try:
                with mock.patch.dict(os.environ, {"LC_ALL": "C"}, clear=False):
                    self.assertEqual(mod.is_profile_in_use_by_process(pdir_real), (True, None))
            finally:
                self._stop_holder(dummy_link)

        # (3) macOS ps emitting invalid UTF-8 bytes does not crash and still detects valid agy lines.
        ps_bad_dir = self.root / "ps_bad_utf8"
        ps_bad_dir.mkdir()
        stub_ps = ps_bad_dir / "ps"
        stub_ps.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "sys.stdout.buffer.write(b'  99998 unrelated \\xff\\xfe arg\\n')\n"
            "hit = os.environ.get('TEST_PS_HIT', '')\n"
            "if hit:\n"
            "    sys.stdout.buffer.write(f'  99999 agy --gemini-dir {hit}\\n'.encode('utf-8'))\n",
            encoding="utf-8",
        )
        stub_ps.chmod(0o755)
        with mock.patch.object(sys, "platform", "darwin"), mock.patch.dict(
            os.environ, {"PATH": f"{ps_bad_dir}:{os.environ['PATH']}", "TEST_PS_HIT": ""}, clear=False
        ):
            self.assertEqual(mod.is_profile_in_use_by_process(pdir_real), (False, None))
        with mock.patch.object(sys, "platform", "darwin"), mock.patch.dict(
            os.environ, {"PATH": f"{ps_bad_dir}:{os.environ['PATH']}", "TEST_PS_HIT": str(pdir_via_link)}, clear=False
        ):
            self.assertEqual(mod.is_profile_in_use_by_process(pdir_real), (True, None))

    def test_probe_oserror_trash_still_exists_and_self_update_keeps_0700(self):
        # (1) Broken/missing lsof, missing ps, and broken gio return structured fail-closed errors on the production path.
        t = self.root / "t_oserr_bins"
        acps, del_ids = make_fixture(t, del_sizes=(512,))
        acp = acps[0]
        owner_db = t / "userdata" / "server-owner.sqlite"
        bad_bin_dir = self.root / "bad_bins_oserr"
        bad_bin_dir.mkdir()
        for name in ("lsof", "gio"):
            b = bad_bin_dir / name
            b.write_text("#!/nonexistent-interpreter-for-test\n", encoding="utf-8")
            b.chmod(0o755)

        with mock.patch.object(sys, "platform", "darwin"), mock.patch.dict(
            os.environ, {"PATH": f"{bad_bin_dir}:{os.environ['PATH']}"}, clear=False
        ):
            s_open, s_err, per_p, _ = mod.inspect_plan_probes(
                owner_db, mode="full", check_owner_open=True, profile_inodes={acp: {}},
                need_summaries=True, need_session_handles=True, check_procs=False,
            )
            self.assertFalse(s_open)
            self.assertTrue(s_err)
            uuids, sum_open, p_err = per_p[acp]
            self.assertEqual(uuids, set())
            self.assertTrue(sum_open)
            self.assertTrue(p_err)

        empty_path_dir = self.root / "empty_bin_dir"
        empty_path_dir.mkdir()
        with mock.patch.object(sys, "platform", "darwin"), mock.patch.dict(
            os.environ, {"PATH": str(empty_path_dir)}, clear=False
        ):
            _, reps_missing = mod.build_plan(
                t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=False
            )
            self.assertIn("lsof not found", reps_missing[0].lsof_error or "")
            self.assertTrue(reps_missing[0].index.proc_checked)
            self.assertIn("ps not found", reps_missing[0].index.proc_error or "")
            self.assertTrue(mod.build_menu_snapshot(reps_missing).profiles_busy)

        with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(
            os.environ, {"PATH": f"{bad_bin_dir}:{os.environ['PATH']}"}, clear=False
        ):
            with self.assertRaises(RuntimeError) as ctx_gio:
                mod._linux_run_gio_trash(self.root / "nonexistent_bundle", mod.Translator("zh"))
            self.assertIn("跨分区调用 gio trash 失败", str(ctx_gio.exception))

        # (2) macOS/override trash exiting 0 without moving bundle fails and rolls back originals.
        noop_trash = self.root / "noop_trash"
        noop_trash.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        noop_trash.chmod(0o755)
        _, reps = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen = [s for s in reps[0].sessions if s.selected]
        with mock.patch.dict(os.environ, {"T3_CLEAN_TRASH_BIN": str(noop_trash)}, clear=False):
            with self.assertRaises(RuntimeError) as ctx_noop:
                mod.trash_profile_bundle(acp, chosen, mod.Translator("en"), ts="2026-12-10_000010", multi_profile=False)
        self.assertIn("still exists", str(ctx_noop.exception))
        self.assertTrue((acp / "conversations" / f"{del_ids[0]}.db").exists())

        # (3) --update preserves 0700 and 0755 permissions without broadening 0700 to 0755.
        for initial_mode in (0o700, 0o755):
            upd_dir = self.root / f"upd_mode_{initial_mode:o}"
            upd_dir.mkdir()
            target = upd_dir / "t3-session-cleaner"
            target.write_text('#!/usr/bin/env python3\n__version__ = "0.2.3"\n', encoding="utf-8")
            target.chmod(initial_mode)
            new_bytes = b'#!/usr/bin/env python3\n__version__ = "9.9.9"\nprint("ok")\n'
            sha = hashlib.sha256(new_bytes).hexdigest()
            curl_stub = self._make_stub_curl(
                f"curl_mode_{initial_mode:o}",
                redirect_url="https://github.com/Jerry2003sky/t3-session-cleaner/releases/tag/v9.9.9",
                sums_text=f"{sha}  t3-session-cleaner\n",
                script_bytes=new_bytes,
            )
            with mock.patch.dict(os.environ, {"T3_CLEAN_CURL_BIN": str(curl_stub)}, clear=False):
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    rc = mod.run_self_update(mod.Style(False), mod.Translator("en"), target_path=target)
            self.assertEqual(rc, 0)
            self.assertEqual(target.stat().st_mode & 0o777, initial_mode)

    def test_summaries_restore_explicit_columns_and_shared_bad_pb_corpus(self):
        u_active = "11111111-1111-1111-1111-111111111111"
        u_orphan = "33333333-3333-3333-3333-000000000001"
        t = self.root / "t_restore_cols"
        acps, _ = make_fixture(t, del_sizes=(), orphan_ids=(u_orphan,))
        acp = acps[0]
        sdb = acp / "conversation_summaries.db"
        jpb = acp / mod.JETBOX_SUMMARIES_FILENAME
        jpb.write_bytes(self._pb_summary_entry(u_active, b"act") + self._pb_summary_entry(u_orphan, b"orp"))

        # Give orphan a distinct title and timestamp so column transposition is observable.
        conn = sqlite3.connect(sdb)
        conn.execute(
            "UPDATE conversation_summaries SET title = ?, last_modified_time = ? WHERE conversation_id = ?",
            ("Orphan Title", "2026-11-19", u_orphan),
        )
        conn.commit()
        conn.close()

        trash_dir = self.root / "trash_restore_cols"
        stub = make_stub_trash(self.root / "bin_restore_cols", trash_dir)
        fake_proc = self._make_fake_proc("fake_proc_restore_cols")
        with mock.patch.dict(os.environ, {"T3_CLEAN_TRASH_BIN": str(stub), "T3_CLEAN_PROC_ROOT": str(fake_proc)}, clear=False):
            deleted, removed_pb, bname = mod.prune_summaries_db(acp, [u_orphan], cleaned_ids={u_orphan})
        self.assertEqual((deleted, removed_pb), (1, 1))
        restore_sh = trash_dir / bname / "restore.sh"
        run_env = {**self.env, "T3_CLEAN_PROC_ROOT": str(fake_proc)}

        # (1) Reordered columns in target table restore into matching columns rather than swapping title/time.
        sdb.unlink()
        for suf in ("-wal", "-shm", "-journal"):
            p = Path(str(sdb) + suf)
            if p.exists():
                p.unlink()
        conn = sqlite3.connect(sdb)
        conn.execute(
            "CREATE TABLE conversation_summaries "
            "(conversation_id TEXT PRIMARY KEY, last_modified_time TEXT, title TEXT, parent_conversation_id TEXT, step_count INT, extra_col TEXT)"
        )
        conn.execute(
            "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?)",
            (u_active, "2026-11-25", "Active", "", 5, "keep"),
        )
        conn.commit()
        conn.close()
        r_ok = subprocess.run(["/bin/sh", str(restore_sh)], env=run_env, capture_output=True, text=True)
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        conn = sqlite3.connect(sdb)
        row = conn.execute(
            "SELECT title, last_modified_time, step_count FROM conversation_summaries WHERE conversation_id = ?",
            (u_orphan,),
        ).fetchone()
        conn.close()
        self.assertEqual(row, ("Orphan Title", "2026-11-19", 0))

        # (2) Both main parser and restore.sh embedded parser reject the same invalid .pb corpus.
        bad_corpus = [
            b"\x08\x01",  # unexpected top-level wire type
            b"\x1a\x02ab",  # unexpected top-level field 3
            b"\x0a\x10abc",  # truncated length-delimited entry
            b"\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\x01",  # unterminated varint
            b"\x0a\x04\x0a\x02\xff\xfe",  # non-UTF-8 map key
            b"\x0a\x04\x18\x01\x0a\x00",  # unexpected field 3 inside map entry
        ]
        good_pb = jpb.read_bytes()
        for idx, bad_bytes in enumerate(bad_corpus):
            jpb.write_bytes(bad_bytes)
            with self.assertRaises(mod.ContractError, msg=f"main parser accepted bad corpus #{idx}"):
                mod._parse_jetbox_summaries_pb_bytes(jpb.read_bytes())
            r_bad = subprocess.run(["/bin/sh", str(restore_sh)], env=run_env, capture_output=True, text=True)
            self.assertNotEqual(r_bad.returncode, 0, f"restore.sh accepted bad corpus #{idx}")
        jpb.write_bytes(good_pb)

    def test_display_sanitization_bidi_zwj_paths_and_contract_errors(self):
        # (1) sanitize_display_text strips bidi overrides/isolates/marks and zero-width spaces while preserving ZWJ emoji.
        zwj_emoji = "👨‍👩‍👧‍👦"
        raw_title = f"Hi\u061c\u202eBad\u2066Iso\u200bZW\ufeff {zwj_emoji}"
        cleaned = mod.sanitize_display_text(raw_title)
        self.assertEqual(cleaned, f"HiBadIsoZW {zwj_emoji}")
        for ch in ("\u061c", "\u202e", "\u2066", "\u200b", "\ufeff"):
            self.assertNotIn(ch, cleaned)
        self.assertIn("\u200d", cleaned)

        # (2) Staging paths keep literal consecutive spaces and escape ANSI/newlines cleanly.
        sp_path = self.root / "two  spaces" / ".t3-clean-staging" / "item\x1b[31m\nend"
        warns = mod.format_staging_warnings([sp_path], mod.Translator("en"))
        self.assertIn("two  spaces", warns[0])
        self.assertNotIn("\x1b", warns[0])
        self.assertNotIn("\n", warns[0])
        self.assertIn("\\x1b", warns[0])

        # (3) verify_summaries_contract sanitizes malicious SQLite table/trigger names.
        conn = sqlite3.connect(":memory:")
        conn.execute('CREATE TABLE "bad\x1b[31mname" (id INT)')
        with self.assertRaises(mod.ContractError) as ctx_tbl:
            mod.verify_summaries_contract(conn)
        conn.close()
        self.assertNotIn("\x1b", str(ctx_tbl.exception))
        self.assertIn("badname", str(ctx_tbl.exception))

        # (4) Bidi title in TUI stays box-aligned without raw bidi characters.
        t_tui = self.root / "t_bidi_tui"
        make_fixture(t_tui, del_sizes=(512,))
        conn = sqlite3.connect(t_tui / "userdata" / "statev2.sqlite")
        conn.execute(
            "UPDATE orchestration_v2_projection_threads SET title = ? WHERE thread_id = 't-del-0'",
            ("Safe\u202eEvil\u2066Title\u200b",),
        )
        conn.commit()
        conn.close()
        rc, caps = run_pty(
            [str(SCRIPT), "--t3-home", str(t_tui), "--skip-lsof", "--lang", "en", "-i"],
            env=self.env,
            steps=[(b"jj\r", "All Local Sessions"), (b"q", None), (b"q", None)],
        )
        self.assertEqual(rc, 0)
        details_frame = caps[1]
        self.assertBoxAligned(details_frame, 92, "bidi details")
        self.assertNotIn("\u202e", details_frame)
        self.assertNotIn("\u2066", details_frame)
        self.assertIn("SafeEvilTitle", strip_ansi(details_frame))

        # (5) Multi-profile backup names escape newline/ANSI/bidi while keeping consecutive spaces in both success and failure outputs.
        u_orphan = "33333333-3333-3333-3333-000000000001"
        for fail_prune in (False, True):
            t_mp = self.root / f"t_bak_esc_{'fail' if fail_prune else 'ok'}"
            acps_mp, _ = make_fixture(t_mp, del_sizes=(), orphan_ids=(u_orphan,), multi_profile=True)
            prof_root = t_mp / "userdata" / "providers" / "antigravity"
            ctrl_name = profile_name("p\n\x1b[1m\u202e")
            space_name = profile_name("a  b1234")
            acps_mp[0].parent.rename(prof_root / ctrl_name)
            acps_mp[1].parent.rename(prof_root / space_name)
            real_connect = sqlite3.connect

            def maybe_fail_connect(path, *a, **kw):
                if fail_prune and "mode=rw" in str(path) and "conversation_summaries.db" in str(path):
                    raise sqlite3.OperationalError("simulated post-backup write fail")
                return real_connect(path, *a, **kw)

            with mock.patch("sqlite3.connect", side_effect=maybe_fail_connect):
                out_mp = mod._run_cleanup(
                    t_mp, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en")
                )
            bak_stdout = [line for line in out_mp.stdout_lines if "Pre-prune DB backup" in line]
            bak_items = [msg for kind, msg in out_mp.display_items if kind == "info" and "Pre-prune DB backup" in msg]
            self.assertEqual(len(bak_stdout), 2)
            self.assertEqual(len(bak_items), 2)
            for line in bak_stdout + bak_items:
                self.assertNotIn("\n", line)
                self.assertNotIn("\x1b", line)
                self.assertNotIn("\u202e", line)
            self.assertTrue(any("\\n" in line and "\\x1b" in line and "\\u202e" in line for line in bak_stdout))
            self.assertTrue(any("\\n" in msg and "\\x1b" in msg and "\\u202e" in msg for msg in bak_items))
            self.assertTrue(any("a  b1234" in line for line in bak_stdout))
            self.assertTrue(any("a  b1234" in msg for msg in bak_items))

    def test_deleted_title_deferred_backfill_and_superseded_subagent_expansion(self):
        # (1) Deferred backfill keeps distinct titles on sibling provider_threads while filling subagent/run_attempt titles.
        t_tit = self.root / "t_del_backfill"
        acps_t, _ = make_fixture(t_tit, del_sizes=())
        acp_t = acps_t[0]
        u_first = "22222222-2222-2222-2222-100000000001"
        u_second = "22222222-2222-2222-2222-100000000002"
        u_sub_del = "22222222-2222-2222-2222-100000000003"
        u_att_del = "22222222-2222-2222-2222-100000000004"
        del_ts = iso_utc_ago(72.0)
        conn = sqlite3.connect(t_tit / "userdata" / "statev2.sqlite")
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            ("t-purged-multi", mod.PURGED_THREAD_TITLE, "antigravity", "antigravity", None, del_ts),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            (
                "t-purged-multi", "antigravity", f"native-thread:{u_first}",
                json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": u_first}, "nativeMetadata": {"title": "First Title"}}),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            (
                "t-purged-multi", "antigravity", f"native-thread:{u_second}",
                json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": u_second}, "nativeMetadata": {"title": "Second Title"}}),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?)",
            ("t-purged-multi", "antigravity", json.dumps({"childSessionId": u_sub_del})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-purged-multi", "antigravity", json.dumps({"nativeThreadId": u_att_del})),
        )
        conn.commit()
        conn.close()
        for uid in (u_first, u_second, u_sub_del, u_att_del):
            (acp_t / "conversations" / f"{uid}.db").write_bytes(b"X" * 512)
        _, reps_t = mod.build_plan(t_tit, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        by_uid_t = {s.uuid: s for s in reps_t[0].sessions}
        self.assertEqual(by_uid_t[u_first].display_title, "First Title")
        self.assertEqual(by_uid_t[u_second].display_title, "Second Title")
        self.assertEqual(by_uid_t[u_sub_del].display_title, "First Title")
        self.assertEqual(by_uid_t[u_att_del].display_title, "First Title")

        # (2) Superseded subagents, nested subagents, and /swarm workers expand with priority ACTIVE > DELETED > SUPERSEDED > UNKNOWN.
        t_sup = self.root / "t_sup_expand"
        acps_s, del_s = make_fixture(t_sup, del_sizes=(512,))
        acp_s = acps_s[0]
        u_active = "11111111-1111-1111-1111-111111111111"
        u_del = del_s[0]
        u_sup = "44444444-4444-4444-4444-000000000001"
        u_sup_sub_idx = "44444444-4444-4444-4444-000000000002"
        u_sup_sub_json = "44444444-4444-4444-4444-000000000003"
        u_sup_nested = "44444444-4444-4444-4444-000000000004"
        u_sup_swarm = "44444444-4444-4444-4444-000000000005"
        u_shared_act = "44444444-4444-4444-4444-000000000006"
        u_shared_del = "44444444-4444-4444-4444-000000000007"
        u_unknown = "55555555-5555-5555-5555-000000000001"
        u_sup_orphan_idx = "44444444-4444-4444-4444-000000000099"

        conn = sqlite3.connect(t_sup / "userdata" / "statev2.sqlite")
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-act", "antigravity", json.dumps({"nativeThreadId": u_sup})),
        )
        conn.commit()
        conn.close()

        old_ts = time.time() - 72 * 3600
        for uid in (u_sup, u_sup_sub_idx, u_sup_sub_json, u_sup_nested, u_sup_swarm, u_shared_act, u_shared_del, u_unknown):
            f = acp_s / "conversations" / f"{uid}.db"
            f.write_bytes(b"S" * 512)
            os.utime(f, (old_ts, old_ts))

        # Wire subagent graph via summaries parent, subagents/*.json, nested subagents/*.json, and swarm/members.json.
        sconn = sqlite3.connect(acp_s / "conversation_summaries.db")
        for uid, parent, title in (
            (u_sup, "", "Old Seg"),
            (u_sup_sub_idx, u_sup, ""),
            (u_sup_sub_json, "", ""),
            (u_sup_nested, "", ""),
            (u_sup_swarm, "", ""),
            (u_shared_act, u_sup, ""),
            (u_shared_del, u_sup, ""),
            (u_sup_orphan_idx, u_sup, "Orphan Sub"),
        ):
            sconn.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?)", (uid, title, 2, "2026-11-20", parent))
        sconn.commit()
        sconn.close()

        sub_dir = acp_s / "brain" / u_sup / ".system_generated" / "subagents"
        sub_dir.mkdir(parents=True)
        (sub_dir / f"{u_sup_sub_json}.json").write_text(json.dumps({"conversationId": u_sup_sub_json}))
        nested_dir = acp_s / "brain" / u_sup_sub_json / ".system_generated" / "subagents"
        nested_dir.mkdir(parents=True)
        (nested_dir / f"{u_sup_nested}.json").write_text(json.dumps({"conversationId": u_sup_nested}))
        swarm_dir = acp_s / "brain" / u_sup / ".system_generated" / "swarm"
        swarm_dir.mkdir(parents=True)
        (swarm_dir / "members.json").write_text(json.dumps({"members": {"w1": {"conversation_id": u_sup_swarm}}}))
        act_sub = acp_s / "brain" / u_active / ".system_generated" / "subagents"
        act_sub.mkdir(parents=True)
        (act_sub / f"{u_shared_act}.json").write_text(json.dumps({"conversationId": u_shared_act}))
        del_sub = acp_s / "brain" / u_del / ".system_generated" / "subagents"
        del_sub.mkdir(parents=True)
        (del_sub / f"{u_shared_del}.json").write_text(json.dumps({"conversationId": u_shared_del}))

        _, reps_s = mod.build_plan(t_sup, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        by_uid_s = {s.uuid: s for s in reps_s[0].sessions}
        self.assertEqual(by_uid_s[u_sup].category, "SUPERSEDED")
        self.assertEqual(by_uid_s[u_sup].detail, "@note_super")
        for sub_uid in (u_sup_sub_idx, u_sup_sub_json, u_sup_nested, u_sup_swarm):
            self.assertEqual(by_uid_s[sub_uid].category, "SUPERSEDED")
            self.assertEqual(by_uid_s[sub_uid].detail, "@note_super_subagent")
            self.assertEqual(by_uid_s[sub_uid].display_title, "Active Thread")
            self.assertFalse(by_uid_s[sub_uid].selected)
        self.assertEqual(by_uid_s[u_shared_act].category, "ACTIVE")
        self.assertEqual(by_uid_s[u_shared_del].category, "DELETED")
        self.assertEqual(by_uid_s[u_unknown].category, "UNKNOWN")
        self.assertIn(u_sup_orphan_idx, reps_s[0].index.orphan_summary_ids)

        # Recent superseded subagent respects cooldown on --include-superseded unless --min-age 0 is passed.
        now_ts = time.time()
        os.utime(acp_s / "conversations" / f"{u_sup_nested}.db", (now_ts, now_ts))
        _, reps_cd = mod.build_plan(t_sup, include_superseded=True, include_unknown=False, min_age_hours=24, skip_lsof=True)
        by_cd = {s.uuid: s for s in reps_cd[0].sessions}
        self.assertFalse(by_cd[u_sup_nested].selected)
        self.assertTrue(by_cd[u_sup_nested].too_recent)
        _, reps_zero = mod.build_plan(t_sup, include_superseded=True, include_unknown=False, min_age_hours=0, skip_lsof=True)
        by_zero = {s.uuid: s for s in reps_zero[0].sessions}
        self.assertTrue(by_zero[u_sup_nested].selected)

        # If a superseded subagent becomes ACTIVE after preview, reverify blocks it.
        conn = sqlite3.connect(t_sup / "userdata" / "statev2.sqlite")
        conn.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?)",
            ("t-act", "antigravity", json.dumps({"childSessionId": u_sup_swarm})),
        )
        conn.commit()
        conn.close()
        approved, blocked = mod.reverify_before_execute(
            t_sup, mod.Translator("en"), [by_zero[u_sup_swarm]], skip_lsof=True, min_age_hours=0
        )
        self.assertEqual(approved, [])
        self.assertEqual(len(blocked), 1)
        self.assertIn("active", blocked[0][1])

        # Revert that active promotion and verify TUI Scope Drawer (Superseded ON, Index OFF) moves superseded + its subagents & syncs only cleaned rows.
        conn = sqlite3.connect(t_sup / "userdata" / "statev2.sqlite")
        conn.execute("DELETE FROM orchestration_v2_projection_subagents")
        conn.commit()
        conn.close()
        rc_tui, caps_tui = run_pty(
            [str(SCRIPT), "--t3-home", str(t_sup), "--skip-lsof", "--min-age", "0", "--lang", "en", "-i"],
            env=self.env,
            steps=[
                (b"kkk\r", "Antigravity · Scope"),  # open Antigravity drawer
                (b"j jj \r", "Clean now"),          # Superseded ON (j space), Stale index OFF (jj space), return
                (b"jjj\r", "Confirm Cleanup"),      # move to Clean now and confirm
                (b"y", "Clean now"),
                (b"q", None),
            ],
        )
        self.assertEqual(rc_tui, 0, "\n".join(strip_ansi(c) for c in caps_tui))
        for moved_uid in (u_del, u_shared_del, u_sup, u_sup_sub_idx, u_sup_sub_json, u_sup_nested, u_sup_swarm):
            self.assertFalse((acp_s / "conversations" / f"{moved_uid}.db").exists())
        self.assertTrue((acp_s / "conversations" / f"{u_shared_act}.db").exists())
        self.assertTrue((acp_s / "conversations" / f"{u_unknown}.db").exists())
        sconn = sqlite3.connect(acp_s / "conversation_summaries.db")
        rem_ids = {r[0] for r in sconn.execute("SELECT conversation_id FROM conversation_summaries").fetchall()}
        sconn.close()
        self.assertIn(u_active, rem_ids)
        self.assertIn(u_shared_act, rem_ids)
        # Pre-existing unbacked orphan row is preserved during TUI Deep clean (only cleaned sessions synced).
        self.assertIn(u_sup_orphan_idx, rem_ids)
        self.assertNotIn(u_sup_sub_idx, rem_ids)

    def test_tui_refresh_contract_error_no_db_badge_and_cli_prune_prompt(self):
        # (1) Pressing 'r' in TUI after a newer statev3.sqlite appears exits fail-closed with code 2.
        t_ref = self.root / "t_tui_r_contract"
        make_fixture(t_ref, del_sizes=(512,))

        def drop_statev3(_proc, _master):
            (t_ref / "userdata" / "statev3.sqlite").write_bytes(b"")

        rc_ref, caps_ref = run_pty(
            [str(SCRIPT), "--t3-home", str(t_ref), "--skip-lsof", "--lang", "en", "-i"],
            env=self.env,
            steps=[drop_statev3, (b"r", None)],
        )
        self.assertEqual(rc_ref, 2, "\n".join(strip_ansi(c) for c in caps_ref))
        self.assertIn("statev3.sqlite", "\n".join(strip_ansi(c) for c in caps_ref))

        # (2) Custom selector hides index badge when no conversation_summaries.db exists.
        t_nodb = self.root / "t_tui_nodb"
        acps_nodb, _ = make_fixture(t_nodb, del_sizes=(512,))
        for suf in ("", "-wal", "-shm", "-journal"):
            p = Path(str(acps_nodb[0] / "conversation_summaries.db") + suf)
            if p.exists():
                p.unlink()
        rc_nodb, caps_nodb = run_pty(
            [str(SCRIPT), "--t3-home", str(t_nodb), "--skip-lsof", "--lang", "en", "-i"],
            env=self.env,
            steps=[(b"j\r", "Select Sessions"), (b"q", None), (b"q", None)],
        )
        self.assertEqual(rc_nodb, 0)
        sel_text = strip_ansi(caps_nodb[1])
        self.assertIn("Select Sessions", sel_text)
        self.assertNotIn("Sync index:", sel_text)

        # (3) CLI index-only confirmation uses dedicated index prompt instead of Trash bundle prompt.
        for lang, expected_prompt, bad_prompt in (
            ("en", "Back up and prune stale index entries?", "Move bundled folder to Trash?"),
            ("zh", "确认备份后清理失效索引？", "确认打包移入废纸篓？"),
        ):
            prompts: list[str] = []

            def fake_input(prompt=""):
                prompts.append(prompt)
                return "n"

            with mock.patch.object(sys.stdin, "isatty", return_value=True), mock.patch(
                "builtins.input", side_effect=fake_input
            ), redirect_stdout(io.StringIO()):
                ans = mod.confirm_execution(
                    [], prune_summaries=True, orphan_summary_count=2,
                    assume_yes=False, st=mod.Style(False), tr=mod.Translator(lang),
                )
            self.assertEqual(ans, "no")
            self.assertEqual(len(prompts), 1)
            self.assertIn(expected_prompt, prompts[0])
            self.assertNotIn(bad_prompt, prompts[0])

    def test_interrupt_rollback_rename_before_and_after_and_slow_trash_sigint(self):
        # (1) KeyboardInterrupt before first rename AND right after real rename both roll back cleanly and keep sole copy intact.
        for after_real_rename in (False, True):
            t_ren = self.root / f"t_int_ren_{'after' if after_real_rename else 'before'}"
            acps, del_ids = make_fixture(t_ren, del_sizes=(4096, 2048))
            acp = acps[0]
            f1 = acp / "conversations" / f"{del_ids[0]}.db"
            f2 = acp / "conversations" / f"{del_ids[1]}.db"
            f1_bytes, f2_bytes = f1.read_bytes(), f2.read_bytes()
            _, reps = mod.build_plan(t_ren, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
            chosen = [s for s in reps[0].sessions if s.selected]
            real_rename = os.rename
            calls = {"n": 0}

            def flaky_rename(src, dst):
                calls["n"] += 1
                if calls["n"] == 1:
                    if after_real_rename:
                        real_rename(src, dst)
                    raise KeyboardInterrupt()
                return real_rename(src, dst)

            with mock.patch.dict(os.environ, {"T3_CLEAN_TRASH_BIN": str(self.trash_stub)}), mock.patch(
                "os.rename", side_effect=flaky_rename
            ):
                out = mod._run_cleanup(
                    t_ren, chosen, prune_summaries=False, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en")
                )
            self.assertEqual(out.exit_code, 130)
            self.assertTrue(f1.exists() and f1.read_bytes() == f1_bytes)
            self.assertTrue(f2.exists() and f2.read_bytes() == f2_bytes)
            self.assertFalse((acp.parent / ".t3-clean-staging").exists())

        # (2) Real process-group SIGINT during slow trash rolls back profile 1, exits 130, and skips profile 2 & summaries.
        t_slow = self.root / "t_int_slow"
        u_orph = "33333333-3333-3333-3333-000000000001"
        acps_s, del_s = make_fixture(t_slow, del_sizes=(2048,), orphan_ids=(u_orph,), multi_profile=True)
        # Add a deleted session to profile 2 as well so we can prove profile 2 is never touched after SIGINT.
        p1_db = acps_s[0] / "conversations" / f"{del_s[0]}.db"
        p1_orig = p1_db.read_bytes()
        p2_db = acps_s[1] / "conversations" / f"{del_s[0]}.db"
        p2_db.write_bytes(b"P2_SESSION")
        old_ts = time.time() - 72 * 3600
        os.utime(p2_db, (old_ts, old_ts))

        started_flag = self.root / "slow_trash_started.flag"
        slow_trash = self.root / "bin_slow" / "trash_slow"
        slow_trash.parent.mkdir(parents=True, exist_ok=True)
        slow_trash.write_text(
            "#!/usr/bin/env python3\n"
            "import time\n"
            "from pathlib import Path\n"
            f"Path({str(started_flag)!r}).write_text('started')\n"
            "time.sleep(10)\n",
            encoding="utf-8",
        )
        slow_trash.chmod(0o755)
        proc = subprocess.Popen(
            [str(SCRIPT), "--t3-home", str(t_slow), "--apply", "-y", "--prune-summaries", "--skip-lsof", "--lang", "en"],
            env={**self.env, "T3_CLEAN_TRASH_BIN": str(slow_trash)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            deadline = time.time() + 5.0
            while not started_flag.exists() and time.time() < deadline:
                time.sleep(0.02)
            self.assertTrue(started_flag.exists(), "slow trash never started")
            os.killpg(proc.pid, signal.SIGINT)
            stdout_s, stderr_s = proc.communicate(timeout=5)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        self.assertEqual(proc.returncode, 130, stdout_s + stderr_s)
        self.assertTrue(p1_db.exists() and p1_db.read_bytes() == p1_orig)
        self.assertTrue(p2_db.exists() and p2_db.read_bytes() == b"P2_SESSION")
        self.assertFalse((acps_s[0].parent / ".t3-clean-staging").exists())
        c_chk = sqlite3.connect(acps_s[0] / "conversation_summaries.db")
        try:
            rem_ids = {r[0] for r in c_chk.execute("SELECT conversation_id FROM conversation_summaries").fetchall()}
        finally:
            c_chk.close()
        self.assertIn(u_orph, rem_ids)

        # (3) Second KeyboardInterrupt during rollback preserves staging bundle + restore.sh and reports recovery path with exit 130.
        t_rb2 = self.root / "t_int_rb2"
        acps_r, del_r = make_fixture(t_rb2, del_sizes=(2048, 1024))
        acp_r = acps_r[0]
        r_f1 = acp_r / "conversations" / f"{del_r[0]}.db"
        r_f1_bytes = r_f1.read_bytes()
        _, reps_r = mod.build_plan(t_rb2, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen_r = [s for s in reps_r[0].sessions if s.selected]
        real_rename = os.rename
        rb_calls = {"n": 0}

        def interrupt_move_then_rollback(src, dst):
            rb_calls["n"] += 1
            if rb_calls["n"] == 1:
                return real_rename(src, dst)
            if rb_calls["n"] == 2:
                raise KeyboardInterrupt("first ctrl-c")
            raise KeyboardInterrupt("second ctrl-c during rollback")

        with mock.patch.dict(os.environ, {"T3_CLEAN_TRASH_BIN": str(self.trash_stub)}), mock.patch(
            "os.rename", side_effect=interrupt_move_then_rollback
        ):
            out_rb = mod._run_cleanup(
                t_rb2, chosen_r, prune_summaries=False, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en")
            )
        self.assertEqual(out_rb.exit_code, 130)
        stderr_rb = "\n".join(out_rb.stderr_lines)
        self.assertIn(".t3-clean-staging", stderr_rb)
        self.assertIn("restore.sh", stderr_rb)
        staging_bundles = list((acp_r.parent / ".t3-clean-staging").glob("t3-session-cleaner-*"))
        self.assertEqual(len(staging_bundles), 1)
        self.assertTrue((staging_bundles[0] / "restore.sh").is_file())
        r_rest = subprocess.run(["/bin/sh", str(staging_bundles[0] / "restore.sh")], capture_output=True, text=True)
        self.assertEqual(r_rest.returncode, 0, r_rest.stdout + r_rest.stderr)
        self.assertTrue(r_f1.exists() and r_f1.read_bytes() == r_f1_bytes)

    def test_interrupt_after_trash_move_external_and_native_freedesktop_breakpoints(self):
        # (1) External mock trash moves bundle FIRST then sleeps; SIGINT yields exit 130, reports bundle name, keeps 1 copy in Trash.
        t_ext = self.root / "t_int_after_move"
        acps_e, del_e = make_fixture(t_ext, del_sizes=(2048,))
        ext_trash_dir = self.root / "ext_trash_after"
        ext_trash_dir.mkdir()
        moved_flag = self.root / "ext_moved.flag"
        after_trash = self.root / "bin_after" / "trash_after_move"
        after_trash.parent.mkdir(parents=True, exist_ok=True)
        after_trash.write_text(
            "#!/usr/bin/env python3\n"
            "import shutil, sys, time\n"
            "from pathlib import Path\n"
            f"dst_root = Path({str(ext_trash_dir)!r})\n"
            "for a in sys.argv[1:]:\n"
            "    if a.startswith('-'): continue\n"
            "    p = Path(a)\n"
            "    shutil.move(str(p), str(dst_root / p.name))\n"
            f"Path({str(moved_flag)!r}).write_text('moved')\n"
            "time.sleep(10)\n",
            encoding="utf-8",
        )
        after_trash.chmod(0o755)
        proc = subprocess.Popen(
            [str(SCRIPT), "--t3-home", str(t_ext), "--apply", "-y", "--skip-lsof", "--lang", "en"],
            env={**self.env, "T3_CLEAN_TRASH_BIN": str(after_trash)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            deadline = time.time() + 5.0
            while not moved_flag.exists() and time.time() < deadline:
                time.sleep(0.02)
            self.assertTrue(moved_flag.exists(), "mock trash did not move bundle in time")
            os.killpg(proc.pid, signal.SIGINT)
            out_e, err_e = proc.communicate(timeout=5)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        self.assertEqual(proc.returncode, 130, out_e + err_e)
        trashed = list(ext_trash_dir.glob("t3-session-cleaner-*"))
        self.assertEqual(len(trashed), 1)
        self.assertIn(trashed[0].name, err_e)
        self.assertTrue((trashed[0] / "conversations" / f"{del_e[0]}.db").is_file())

        # (2) Native FreeDesktop Trash breakpoints: (a) interrupt after .trashinfo fsync before rename removes ONLY new .trashinfo;
        # (b) interrupt right after real rename with collision keeps -1 .trashinfo and reports actual -1 bundle name.
        for post_rename in (False, True):
            t_nat = self.root / f"t_int_nat_{'post' if post_rename else 'pre'}"
            acps_n, del_n = make_fixture(t_nat, del_sizes=(1024,))
            acp_n = acps_n[0]
            orig_db = acp_n / "conversations" / f"{del_n[0]}.db"
            orig_bytes = orig_db.read_bytes()
            xdg_data = self.root / f"xdg_int_{'post' if post_rename else 'pre'}"
            trash_root = xdg_data / "Trash"
            for d in (trash_root, trash_root / "files", trash_root / "info"):
                d.mkdir(parents=True, exist_ok=True)
                d.chmod(0o700)

            ts = "2026-12-11_120000"
            base_name = f"t3-session-cleaner-{ts}"
            pre_info = trash_root / "info" / f"{base_name}.trashinfo"
            pre_info.write_text("[Trash Info]\nPath=/existing/other\n", encoding="utf-8")
            (trash_root / "files" / base_name).mkdir()

            _, reps_n = mod.build_plan(t_nat, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
            chosen_n = [s for s in reps_n[0].sessions if s.selected]
            real_rename = os.rename

            def hooked_rename(src, dst):
                if Path(dst).parent == trash_root / "files":
                    if post_rename:
                        real_rename(src, dst)
                    raise KeyboardInterrupt()
                return real_rename(src, dst)

            with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(
                os.environ, {"XDG_DATA_HOME": str(xdg_data), "T3_CLEAN_TRASH_BIN": ""}, clear=False
            ), mock.patch("os.rename", side_effect=hooked_rename):
                if post_rename:
                    with self.assertRaises(mod.UncertainTrashError) as ctx_u:
                        mod.trash_profile_bundle(acp_n, chosen_n, mod.Translator("en"), ts=ts, multi_profile=False)
                    self.assertTrue(ctx_u.exception.interrupted)
                    self.assertEqual(ctx_u.exception.bundle_name, f"{base_name}-1")
                    self.assertTrue((trash_root / "files" / f"{base_name}-1" / "conversations" / f"{del_n[0]}.db").is_file())
                    self.assertTrue((trash_root / "info" / f"{base_name}-1.trashinfo").is_file())
                    self.assertTrue(pre_info.is_file())
                else:
                    with self.assertRaises(KeyboardInterrupt):
                        mod.trash_profile_bundle(acp_n, chosen_n, mod.Translator("en"), ts=ts, multi_profile=False)
                    self.assertTrue(orig_db.exists() and orig_db.read_bytes() == orig_bytes)
                    self.assertFalse((trash_root / "info" / f"{base_name}-1.trashinfo").exists())
                    self.assertTrue(pre_info.is_file(), "pre-existing .trashinfo must never be deleted")

        # (3) When files vanish without a confirmed Trash bundle name, stderr reports unknown bundle name instead of staging name.
        t_unk = self.root / "t_int_unk_name"
        acps_u, _ = make_fixture(t_unk, del_sizes=(1024,))
        _, reps_u = mod.build_plan(t_unk, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen_u = [s for s in reps_u[0].sessions if s.selected]
        mystery_dir = self.root / "mystery_trash_dest"
        mystery_dir.mkdir()

        def vanish_without_name(bundle_dir, label="trash", tr=None, *, trash_name_sink=None):
            shutil.move(str(bundle_dir), str(mystery_dir / "opaque-name"))
            raise KeyboardInterrupt()

        with mock.patch.object(mod, "send_bundle_to_trash", side_effect=vanish_without_name):
            out_u = mod._run_cleanup(
                t_unk, chosen_u, prune_summaries=False, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en")
            )
        self.assertEqual(out_u.exit_code, 130)
        err_u = "\n".join(out_u.stderr_lines)
        self.assertIn("unknown", err_u.lower())
        self.assertNotIn("t3-session-cleaner-", err_u)

        # (4) Interrupt inside finally cleanup_empty_staging after Trash succeeded uses neutral notice instead of claiming rollback.
        t_fin = self.root / "t_int_after_finally"
        acps_f, del_f = make_fixture(t_fin, del_sizes=(1024,))
        _, reps_f = mod.build_plan(t_fin, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen_f = [s for s in reps_f[0].sessions if s.selected]
        fin_trash_dir = self.root / "fin_trash_dir"
        fin_trash_stub = make_stub_trash(self.root / "bin_fin", fin_trash_dir)
        with mock.patch.dict(os.environ, {"T3_CLEAN_TRASH_BIN": str(fin_trash_stub)}), mock.patch.object(
            mod, "cleanup_empty_staging", side_effect=KeyboardInterrupt()
        ):
            out_f = mod._run_cleanup(
                t_fin, chosen_f, prune_summaries=False, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en")
            )
        self.assertEqual(out_f.exit_code, 130)
        err_f = "\n".join(out_f.stderr_lines)
        self.assertNotIn("rolled back cleanly", err_f)
        self.assertIn("check original location, staging directory, or Trash", err_f)
        self.assertEqual(len(list(fin_trash_dir.glob("t3-session-cleaner-*"))), 1)
        self.assertFalse((acps_f[0] / "conversations" / f"{del_f[0]}.db").exists())

    def test_interrupt_summaries_commit_close_pb_window_and_tui_130_log_flush(self):
        u_orph = "33333333-3333-3333-3333-000000000001"
        for stage in ("commit", "close", "pb_stage"):
            t_idx = self.root / f"t_int_idx_{stage}"
            acps_i, _ = make_fixture(t_idx, del_sizes=(), orphan_ids=(u_orph,), multi_profile=True)
            for acp_i in acps_i:
                (acp_i / mod.JETBOX_SUMMARIES_FILENAME).write_bytes(self._pb_summary_entry(u_orph, b"\x0a\x03old"))
            p2_sdb_before = (acps_i[1] / "conversation_summaries.db").read_bytes()

            real_connect = sqlite3.connect

            class InterruptWriteConn:
                def __init__(self, inner):
                    self._inner = inner

                def __getattr__(self, key):
                    return getattr(self._inner, key)

                def commit(self):
                    self._inner.commit()
                    if stage == "commit":
                        os.kill(os.getpid(), signal.SIGINT)

                def close(self):
                    self._inner.close()
                    if stage == "close":
                        raise KeyboardInterrupt()

            def patched_connect(db_target, *a, **kw):
                conn = real_connect(db_target, *a, **kw)
                if "mode=rw" in str(db_target) and "conversation_summaries.db" in str(db_target):
                    return InterruptWriteConn(conn)
                return conn

            patch_pb = mock.patch.object(
                mod, "_stage_pb_temp_file", side_effect=KeyboardInterrupt()
            ) if stage == "pb_stage" else mock.patch.object(mod, "_stage_pb_temp_file", wraps=mod._stage_pb_temp_file)
            with mock.patch("sqlite3.connect", side_effect=patched_connect), patch_pb:
                out_i = mod._run_cleanup(
                    t_idx, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en")
                )
            self.assertEqual(out_i.exit_code, 130, f"[{stage}] expected 130, stderr={out_i.stderr_lines}")
            self.assertNotIn(signal.SIGINT, signal.pthread_sigmask(signal.SIG_BLOCK, []))
            err_i = "\n".join(out_i.stderr_lines)
            if stage == "pb_stage":
                # Interrupted while staging temp .pb before DB write: zero rows committed, DB untouched.
                self.assertEqual(out_i.pruned_rows, 0)
                self.assertIn(u_orph, mod.read_summary_index(acps_i[0])[1])
            else:
                # Both .pb replace and DB commit completed before SIGINT delivery: report committed rows, not pb_only.
                self.assertEqual(out_i.pruned_rows, 1)
                self.assertIn("Committed deletion of 1 row(s)", err_i)
                self.assertNotIn("commit failed", err_i)
                self.assertNotIn(u_orph, mod.read_summary_index(acps_i[0])[1])
                self.assertEqual((acps_i[0] / mod.JETBOX_SUMMARIES_FILENAME).read_bytes(), b"")
            self.assertIn("t3-session-cleaner-summaries-backup-", err_i, f"[{stage}] stderr missing backup name: {err_i}")
            # Profile 2 must not be touched after profile 1 was interrupted.
            self.assertEqual((acps_i[1] / "conversation_summaries.db").read_bytes(), p2_sdb_before)

        # (2) TUI PTY: 1st cleanup succeeds, 2nd cleanup interrupted mid-trash -> exits 130 and flushes BOTH runs' logs.
        t_tui = self.root / "t_tui_int130"
        acps_t, del_old = make_fixture(t_tui, del_sizes=(2048,))
        acp_t = acps_t[0]
        # Add a recent deleted session (<12h) so Standard clean handles del_old[0], then Deep clean handles u_recent.
        u_recent = "22222222-2222-2222-2222-000000000099"
        conn = sqlite3.connect(t_tui / "userdata" / "statev2.sqlite")
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            ("t-del-rec", "Recent Deleted", "antigravity", "antigravity", None, iso_utc_ago(1.0)),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            ("t-del-rec", "antigravity", f"native-thread:{u_recent}", json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": u_recent}})),
        )
        conn.commit()
        conn.close()
        rec_db = acp_t / "conversations" / f"{u_recent}.db"
        rec_db.write_bytes(b"RECENT_KEEP_ON_SIGINT")
        old_db = acp_t / "conversations" / f"{del_old[0]}.db"

        tui_trash_dir = self.root / "tui_130_trash"
        tui_trash_dir.mkdir()
        call_file = self.root / "tui_trash_calls.txt"
        second_started = self.root / "tui_trash2_started.flag"
        two_phase_trash = self.root / "bin_tui130" / "trash_two_phase"
        two_phase_trash.parent.mkdir(parents=True, exist_ok=True)
        two_phase_trash.write_text(
            "#!/usr/bin/env python3\n"
            "import shutil, sys, time\n"
            "from pathlib import Path\n"
            f"cf = Path({str(call_file)!r})\n"
            "targets = [Path(a) for a in sys.argv[1:] if not a.startswith('-')]\n"
            "is_session_bundle = any('summaries-backup' not in p.name for p in targets)\n"
            "if is_session_bundle:\n"
            "    n = int(cf.read_text()) + 1 if cf.exists() else 1\n"
            "    cf.write_text(str(n))\n"
            "    if n >= 2:\n"
            f"        Path({str(second_started)!r}).write_text('started')\n"
            "        time.sleep(10)\n"
            "        sys.exit(1)\n"
            f"dst_root = Path({str(tui_trash_dir)!r})\n"
            "for p in targets:\n"
            "    shutil.move(str(p), str(dst_root / p.name))\n",
            encoding="utf-8",
        )
        two_phase_trash.chmod(0o755)

        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 26, 96, 0, 0))
        proc = subprocess.Popen(
            [str(SCRIPT), "--t3-home", str(t_tui), "--skip-lsof", "--lang", "en", "-i"],
            stdin=slave,
            stdout=slave,
            stderr=slave,
            env={**self.env, "T3_CLEAN_TRASH_BIN": str(two_phase_trash)},
            close_fds=True,
            start_new_session=True,
        )
        os.close(slave)

        def pty_drain(expect=None, timeout=4.0):
            buf = bytearray()
            deadline = time.time() + timeout
            matched = False
            while time.time() < deadline:
                if not select.select([master], [], [], max(0.02, deadline - time.time()))[0]:
                    break
                try:
                    chunk = os.read(master, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                if expect and not matched and expect in strip_ansi(buf.decode("utf-8", errors="replace")):
                    matched = True
                    deadline = min(deadline, time.time() + 0.15)
                elif not expect:
                    deadline = min(deadline, time.time() + 0.08)
            return strip_ansi(buf.decode("utf-8", errors="replace"))

        try:
            pty_drain(expect="Clean now", timeout=5.0)
            os.write(master, b"\r")
            pty_drain(expect="Confirm Cleanup", timeout=4.0)
            os.write(master, b"y")
            pty_drain(expect="Moved 1 session(s)", timeout=5.0)
            # After Clean eligible finishes, cursor lands on Select manually (slot 4); pick cooldown session and SIGINT during 2nd trash.
            os.write(master, b"\r")
            pty_drain(expect="Select Sessions", timeout=4.0)
            os.write(master, b" \r")
            pty_drain(expect="Confirm Cleanup", timeout=4.0)
            os.write(master, b"y")
            deadline = time.time() + 5.0
            while not second_started.exists() and time.time() < deadline:
                if select.select([master], [], [], 0.02)[0]:
                    try:
                        if not os.read(master, 65536):
                            break
                    except OSError:
                        break
            self.assertTrue(second_started.exists(), "2nd TUI trash call never started")
            os.killpg(proc.pid, signal.SIGINT)
            final_out = pty_drain(timeout=3.0)
            proc.wait(timeout=5)
            final_out += pty_drain(timeout=0.3)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            os.close(master)

        self.assertEqual(proc.returncode, 130, final_out)
        self.assertIn("Moved bundle to Trash:", final_out)
        self.assertIn("rolled back cleanly", final_out)
        self.assertFalse(old_db.exists())
        self.assertTrue(rec_db.exists() and rec_db.read_bytes() == b"RECENT_KEEP_ON_SIGINT")
        self.assertFalse((acp_t.parent / ".t3-clean-staging").exists())

    def test_owner_mismatch_refuses_writes_including_root_skip_lsof_staging_and_reverify(self):
        t = self.root / "t_owner"
        u_orph = "33333333-3333-3333-3333-000000000001"
        acps, del_ids = make_fixture(t, del_sizes=(2048,), orphan_ids=(u_orph,))
        acp = acps[0]
        state_db = t / "userdata" / "statev2.sqlite"
        target_db = acp / "conversations" / f"{del_ids[0]}.db"
        jpb = acp / mod.JETBOX_SUMMARIES_FILENAME
        jpb.write_bytes(self._pb_summary_entry(u_orph, b"\x0a\x03old"))
        sdb_orig = (acp / "conversation_summaries.db").read_bytes()
        jpb_orig = jpb.read_bytes()

        # (1) Both non-root mismatch AND root (euid=0 against non-root data) show warning on -n and refuse --apply even with --skip-lsof.
        real_uid = os.geteuid()
        for fake_euid in (0, real_uid + 1000):
            if fake_euid == real_uid:
                continue
            with mock.patch("os.geteuid", return_value=fake_euid):
                out_n, err_n = io.StringIO(), io.StringIO()
                with redirect_stdout(out_n), redirect_stderr(err_n):
                    rc_n = mod.main(["--t3-home", str(t), "-n", "--no-color", "--lang", "en"])
                self.assertEqual(rc_n, 0)
                self.assertIn("Data ownership mismatch", out_n.getvalue())
                self.assertIn("sudo", out_n.getvalue())

                for extra_flags in (
                    ["--apply", "-y"],
                    ["--apply", "-y", "--skip-lsof"],
                    ["--apply", "-y", "--prune-summaries", "--skip-lsof"],
                ):
                    out_a, err_a = io.StringIO(), io.StringIO()
                    with redirect_stdout(out_a), redirect_stderr(err_a):
                        rc_a = mod.main(["--t3-home", str(t), "--no-color", "--lang", "en", *extra_flags])
                    self.assertEqual(rc_a, 2, f"euid={fake_euid} flags={extra_flags}: {err_a.getvalue()}")
                    self.assertIn("ownership", err_a.getvalue().lower())
                    self.assertTrue(target_db.exists())
                    self.assertEqual((acp / "conversation_summaries.db").read_bytes(), sdb_orig)
                    self.assertEqual(jpb.read_bytes(), jpb_orig)

        # (2) Same-owner (including euid==0 owning root data) passes inspect_owner_mismatch cleanly.
        self.assertIsNone(mod.inspect_owner_mismatch(state_db, acp))
        real_lstat = Path.lstat

        def root_owned_lstat(path_self, *a, **kw):
            st = real_lstat(path_self, *a, **kw)
            return mock.Mock(st_mode=st.st_mode, st_uid=0, st_dev=st.st_dev, st_ino=st.st_ino)

        with mock.patch("os.geteuid", return_value=0), mock.patch.object(Path, "lstat", root_owned_lstat):
            self.assertIsNone(mod.inspect_owner_mismatch(state_db, acp))

        # (3) Mixed ownership catches mismatches on EVERY managed write target including acp_dir.parent, .t3-clean-staging, and SQLite sidecars.
        staging_dir = acp.parent / ".t3-clean-staging"
        staging_dir.mkdir()
        sdb_wal = acp / "conversation_summaries.db-wal"
        created_wal = not sdb_wal.exists()
        if created_wal:
            sdb_wal.write_bytes(b"")
        try:
            checked_paths = (
                state_db,
                acp.parent,
                staging_dir,
                acp,
                acp / "conversations",
                acp / "conversation_summaries.db",
                sdb_wal,
                jpb,
            )
            for bad_path in checked_paths:
                bad_resolved = bad_path.resolve()

                def mixed_lstat(path_self, *a, _bad=bad_resolved, **kw):
                    st = real_lstat(path_self, *a, **kw)
                    uid = (real_uid + 777) if path_self.resolve() == _bad else real_uid
                    return mock.Mock(st_mode=st.st_mode, st_uid=uid, st_dev=st.st_dev, st_ino=st.st_ino)

                with mock.patch.object(Path, "lstat", mixed_lstat):
                    err_mix = mod.inspect_owner_mismatch(state_db, acp)
                self.assertIsNotNone(err_mix, f"expected mismatch for {bad_path}")
                self.assertIn(str(real_uid + 777), err_mix)

            # Symlink owned by current euid pointing to a target owned by another UID is also rejected.
            sym_target = self.root / "other_user_target.db"
            sym_target.write_bytes(b"")
            orig_state_bytes = state_db.read_bytes()
            state_db.unlink()
            state_db.symlink_to(sym_target)
            real_stat = Path.stat
            try:
                def sym_target_other_stat(path_self, *a, **kw):
                    st = real_stat(path_self, *a, **kw)
                    uid = (real_uid + 888) if path_self == state_db else real_uid
                    return mock.Mock(st_mode=st.st_mode, st_uid=uid, st_dev=st.st_dev, st_ino=st.st_ino)

                with mock.patch.object(Path, "stat", sym_target_other_stat):
                    err_sym_t = mod.inspect_owner_mismatch(state_db, acp)
                self.assertIsNotNone(err_sym_t)
                self.assertIn(str(real_uid + 888), err_sym_t)
            finally:
                state_db.unlink()
                state_db.write_bytes(orig_state_bytes)
        finally:
            if created_wal:
                sdb_wal.unlink(missing_ok=True)
            staging_dir.rmdir()

        # (4) Preview passes, then ownership changes before execution -> reverify, index rescan, and post-backup prune all refuse.
        _, reps_ok = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen_ok = [s for s in reps_ok[0].sessions if s.selected]
        self.assertEqual(len(chosen_ok), 1)
        with mock.patch("os.geteuid", return_value=real_uid + 1000):
            out_rev = mod._run_cleanup(
                t, chosen_ok, prune_summaries=False, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en")
            )
            self.assertEqual(out_rev.exit_code, 2)
            self.assertTrue(target_db.exists())

            out_idx_rev = mod._run_cleanup(
                t, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en")
            )
            self.assertEqual(out_idx_rev.exit_code, 2)
            self.assertEqual((acp / "conversation_summaries.db").read_bytes(), sdb_orig)

        # Ownership flip during backup_summaries_to_trash raises fail-closed SummariesPruneError (exit 2) preserving backup name and original DB.
        euid_state = {"val": real_uid}
        real_backup = mod.backup_summaries_to_trash

        def backup_then_flip_owner(*a, **kw):
            bname = real_backup(*a, **kw)
            euid_state["val"] = real_uid + 1000
            return bname

        with mock.patch("os.geteuid", side_effect=lambda: euid_state["val"]), mock.patch.object(
            mod, "backup_summaries_to_trash", side_effect=backup_then_flip_owner
        ), mock.patch.dict(os.environ, {"T3_CLEAN_TRASH_BIN": str(self.trash_stub)}):
            out_flip = mod._run_cleanup(
                t, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en")
            )
        self.assertEqual(out_flip.exit_code, 2)
        err_flip = "\n".join(out_flip.stderr_lines)
        self.assertIn("ownership changed", err_flip.lower())
        self.assertIn("t3-session-cleaner-summaries-backup-", err_flip)
        self.assertEqual((acp / "conversation_summaries.db").read_bytes(), sdb_orig)
        self.assertEqual(jpb.read_bytes(), jpb_orig)

        # (5) TUI under ownership mismatch displays warning and blocks all cleanup actions (std/deep/summaries/custom).
        tui_runner = (
            "import importlib.machinery, importlib.util, os, sys; "
            f"loader = importlib.machinery.SourceFileLoader('m', {str(SCRIPT)!r}); "
            "spec = importlib.util.spec_from_loader('m', loader); "
            "m = importlib.util.module_from_spec(spec); sys.modules['m'] = m; loader.exec_module(m); "
            f"os.geteuid = lambda: {real_uid + 1000}; "
            f"sys.exit(m.main(['--t3-home', {str(t)!r}, '--skip-lsof', '--lang', 'en', '-i']))"
        )
        disabled = "cleanup and index pruning disabled"
        rc_tui, caps_tui = run_pty(
            [sys.executable, "-c", tui_runner],
            env=self.env,
            cols=100,
            rows=26,
            steps=[
                # Cursor starts on Antigravity Provider row (slot 0) when Clean & Custom are disabled; move down 3 to Clean eligible (slot 3) -> blocked!
                (b"jjj\r", disabled, True),
                # Move down 1 to Select manually (slot 4) and press Enter -> blocked!
                (b"j\r", disabled, True),
                (b"q", None),
            ],
        )
        self.assertEqual(rc_tui, 0, "\n".join(strip_ansi(c) for c in caps_tui))
        for index, label in enumerate(("Clean now", "Select manually"), 1):
            frame = strip_ansi(caps_tui[index].split("\x1b[H")[-1])
            self.assertIn("❯ " + label, frame)
            self.assertIn("".join(disabled.split()), "".join(frame.split()))
        home_frame = strip_ansi(caps_tui[0])
        self.assertIn("Data ownership mismatch", home_frame)
        self.assertIn("Owner mismatch", home_frame)
        self.assertTrue(target_db.exists())
        self.assertEqual((acp / "conversation_summaries.db").read_bytes(), sdb_orig)

    def _make_mock_ssh(self, name: str = "mock_ssh", *, mode: str = "exec", fixed_rc: int = 0) -> Tuple[Path, Path]:
        """Create an isolated mock ssh executable that emulates -T pipes and -t inner cooked PTY forwarding."""
        log_file = self.root / f"{name}.argv.json"
        bin_dir = self.root / "ssh_stubs"
        bin_dir.mkdir(exist_ok=True)
        stub = bin_dir / name
        stub.write_text(
            f"#!{sys.executable}\n"
            "import errno, fcntl, json, os, pty, select, signal, struct, subprocess, sys, termios, time, tty\n"
            f"log_path = {str(log_file)!r}\n"
            "with open(log_path, 'w', encoding='utf-8') as f:\n"
            "    json.dump({'argv': sys.argv[1:], 'stdin_tty': sys.stdin.isatty(), 'stdout_tty': sys.stdout.isatty()}, f)\n"
            f"mode = {mode!r}\n"
            "if mode == 'fixed':\n"
            f"    sys.exit({fixed_rc})\n"
            "if '--' not in sys.argv[1:]:\n"
            "    sys.stderr.write('missing -- separator\\n')\n"
            "    sys.exit(255)\n"
            "idx = sys.argv[1:].index('--')\n"
            "ssh_flags = sys.argv[1:][:idx]\n"
            "remote_cmd = sys.argv[1:][idx + 2]\n"
            "if mode == 'exec_no_pty':\n"
            "    res = subprocess.run(['/bin/sh', '-c', remote_cmd], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)\n"
            "    sys.stdout.buffer.write(res.stdout)\n"
            "    sys.stderr.buffer.write(res.stderr)\n"
            "    sys.exit(res.returncode)\n"
            "if os.environ.get('TEST_MOCK_SSH_NO_PTY_255') == '1' and '-t' in ssh_flags:\n"
            "    sys.stderr.write('PTY allocation request failed on channel 0\\n')\n"
            "    sys.exit(255)\n"
            "if os.environ.get('TEST_MOCK_SSH_ECHO_80') == '1':\n"
            "    sys.stdout.write(remote_cmd + '\\n')\n"
            "    sys.stdout.flush()\n"
            "    sys.exit(80)\n"
            "pre_noise = os.environ.get('TEST_MOCK_SSH_PRE_NOISE', '')\n"
            "if pre_noise:\n"
            "    sys.stdout.buffer.write(pre_noise.encode('utf-8'))\n"
            "    sys.stdout.buffer.flush()\n"
            "if os.environ.get('TEST_MOCK_SSH_HOLD_PIPE') == '1':\n"
            "    subprocess.Popen(['/bin/sh', '-c', 'sleep 3'], stdin=subprocess.DEVNULL, stdout=1, stderr=subprocess.DEVNULL, close_fds=False)\n"
            "if '-t' in ssh_flags and sys.stdin.isatty():\n"
            "    orig_in = termios.tcgetattr(0)\n"
            "    try:\n"
            "        winsz = fcntl.ioctl(0, termios.TIOCGWINSZ, b'\\x00' * 8)\n"
            "    except OSError:\n"
            "        winsz = struct.pack('HHHH', 24, 80, 0, 0)\n"
            "    im, islv = pty.openpty()\n"
            "    termios.tcsetattr(islv, termios.TCSANOW, orig_in)\n"
            "    try:\n"
            "        fcntl.ioctl(islv, termios.TIOCSWINSZ, winsz)\n"
            "    except OSError:\n"
            "        pass\n"
            "    delay_raw = float(os.environ.get('TEST_MOCK_SSH_DELAY_RAW', '0') or '0')\n"
            "    if delay_raw <= 0:\n"
            "        tty.setraw(0, termios.TCSANOW)\n"
            "    def _child_ctty():\n"
            "        os.setsid()\n"
            "        try:\n"
            "            fcntl.ioctl(0, termios.TIOCSCTTY, 0)\n"
            "        except OSError:\n"
            "            pass\n"
            "    child = subprocess.Popen(['/bin/sh', '-c', remote_cmd], stdin=islv, stdout=islv, stderr=islv, preexec_fn=_child_ctty)\n"
            "    os.close(islv)\n"
            "    os.set_blocking(im, False)\n"
            "    os.set_blocking(0, False)\n"
            "    raw_at = (time.monotonic() + delay_raw) if delay_raw > 0 else 0.0\n"
            "    winch_flag = [False]\n"
            "    def _on_winch(_s, _f):\n"
            "        winch_flag[0] = True\n"
            "    signal.signal(signal.SIGWINCH, _on_winch)\n"
            "    to_child = bytearray()\n"
            "    to_out = bytearray()\n"
            "    in_open = True\n"
            "    im_open = True\n"
            "    try:\n"
            "        while True:\n"
            "            if raw_at and time.monotonic() >= raw_at:\n"
            "                tty.setraw(0, termios.TCSANOW)\n"
            "                raw_at = 0.0\n"
            "            if winch_flag[0]:\n"
            "                winch_flag[0] = False\n"
            "                try:\n"
            "                    ws = fcntl.ioctl(0, termios.TIOCGWINSZ, b'\\x00' * 8)\n"
            "                    fcntl.ioctl(im, termios.TIOCSWINSZ, ws)\n"
            "                    os.killpg(child.pid, signal.SIGWINCH)\n"
            "                except OSError:\n"
            "                    pass\n"
            "            if child.poll() is not None and not im_open and not to_out:\n"
            "                break\n"
            "            rl, wl = [], []\n"
            "            if in_open and not raw_at and len(to_child) < 65536: rl.append(0)\n"
            "            if im_open and len(to_out) < 65536: rl.append(im)\n"
            "            if to_child and im_open: wl.append(im)\n"
            "            if to_out: wl.append(1)\n"
            "            if not rl and not wl:\n"
            "                if child.poll() is not None:\n"
            "                    break\n"
            "                time.sleep(0.01)\n"
            "                continue\n"
            "            try:\n"
            "                rdy, wrdy, _ = select.select(rl, wl, [], 0.05)\n"
            "            except InterruptedError:\n"
            "                continue\n"
            "            if 0 in rdy:\n"
            "                try:\n"
            "                    c = os.read(0, 16384)\n"
            "                    if not c: in_open = False\n"
            "                    else: to_child.extend(c)\n"
            "                except BlockingIOError:\n"
            "                    pass\n"
            "                except OSError:\n"
            "                    in_open = False\n"
            "            if im in rdy:\n"
            "                try:\n"
            "                    c = os.read(im, 16384)\n"
            "                    if not c: im_open = False\n"
            "                    else: to_out.extend(c)\n"
            "                except BlockingIOError:\n"
            "                    pass\n"
            "                except OSError:\n"
            "                    im_open = False\n"
            "            if im in wrdy and to_child:\n"
            "                try:\n"
            "                    w = os.write(im, memoryview(to_child)[:4096])\n"
            "                    if w > 0: del to_child[:w]\n"
            "                except BlockingIOError:\n"
            "                    pass\n"
            "                except OSError:\n"
            "                    to_child.clear()\n"
            "            if 1 in wrdy and to_out:\n"
            "                try:\n"
            "                    w = os.write(1, memoryview(to_out)[:512])\n"
            "                    if w > 0: del to_out[:w]\n"
            "                except BlockingIOError:\n"
            "                    pass\n"
            "                except OSError:\n"
            "                    to_out.clear()\n"
            "                    break\n"
            "        rc = child.wait()\n"
            "    finally:\n"
            "        if child.poll() is None:\n"
            "            try: child.terminate(); child.wait(timeout=1.0)\n"
            "            except Exception:\n"
            "                try: child.kill(); child.wait(timeout=1.0)\n"
            "                except Exception: pass\n"
            "        try: termios.tcsetattr(0, termios.TCSANOW, orig_in)\n"
            "        except Exception: pass\n"
            "        try: os.close(im)\n"
            "        except OSError: pass\n"
            "    sys.exit(rc)\n"
            "res = subprocess.run(['/bin/sh', '-c', remote_cmd])\n"
            "sys.exit(res.returncode)\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        return stub, log_file

    def test_ssh_target_and_remote_python_validation(self):
        # Valid aliases, IPv4, IPv6, user@host, and ssh:// URIs.
        valid_targets = (
            "gpu-box",
            "my_host-1.example.com",
            "192.168.1.10",
            "::1",
            "alice@gpu-box",
            "alice_1@192.168.1.10",
            "alice@::1",
            "alice@2001:db8::1",
            "ssh://alice@gpu-box",
            "ssh://alice@gpu-box:2222",
            "ssh://alice@[::1]:2222",
            "ssh://alice@[2001:db8::1]",
            "ssh://gpu-box:22",
            "ssh://[::1]:65535",
        )
        for target in valid_targets:
            self.assertEqual(mod._validate_ssh_target(target), target)

        invalid_targets = (
            "",
            "-oProxyCommand=id",
            "-box",
            "user@-host",
            "-user@host",
            "host;id",
            "host$(id)",
            "host`id`",
            "host name",
            "host\nid",
            "host%20name",
            "%h",
            "a@b@c",
            "user@host:22",
            "http://user@host",
            "SSH://user@host",
            "ssh://",
            "ssh://user:pass@host",
            "ssh://user@host/path",
            "ssh://user@host?k=v",
            "ssh://user@host#frag",
            "ssh://user@host%20x",
            "ssh://user@[::1%25en0]",
            "ssh://user@::1",
            "ssh://user@host:0",
            "ssh://user@host:65536",
            "ssh://user@host:22abc",
            "ssh://user@[not-ipv6]:22",
            "ssh://user@host]",
        )
        for bad in invalid_targets:
            with self.assertRaises(ValueError, msg=f"expected invalid ssh target: {bad!r}"):
                mod._validate_ssh_target(bad)

        for good_py in ("python3", "/usr/bin/python3", "/opt/py-3.12/bin/python3.12", "./python+3"):
            self.assertEqual(mod._validate_remote_python(good_py), good_py)

        for bad_py in ("", "-c", "/opt/my python/python3", "python3'x", 'python3"x', "$PYTHON", "python3;id", "py\n3", "python3\n", "/usr/bin/python3\n"):
            with self.assertRaises(ValueError, msg=f"expected invalid remote-python: {bad_py!r}"):
                mod._validate_remote_python(bad_py)

    def test_ssh_argv_stripping_abbreviations_and_env_forwarding(self):
        t = self.root / "t_argv"
        make_fixture(t, del_sizes=(1024,))

        # Mutual exclusion: --ssh with --update, and --remote-python without --ssh.
        for bad_cli, expected in (
            (["--ssh", "gpu-box", "--update"], "--ssh cannot be combined with --update"),
            (["--remote-python", "/usr/bin/python3", "-n"], "--remote-python can only be used with --ssh"),
            (["--ss", "gpu-box", "-n"], "write --ssh and --remote-python in full"),
            (["--ss=gpu-box", "-n"], "write --ssh and --remote-python in full"),
            (["--ss", "other", "--ssh", "gpu-box", "-n"], "write --ssh and --remote-python in full"),
            (["--ss=gpu-box", "--ssh=gpu-box", "-n"], "write --ssh and --remote-python in full"),
            (["--ssh", "gpu-box", "--remote-py", "/usr/bin/python3", "-n"], "write --ssh and --remote-python in full"),
            (["--ssh", "bad;host", "-n"], "Invalid --ssh target"),
            (["--ssh", "gpu-box", "--remote-python", "bad py", "-n"], "Invalid --remote-python path"),
            (["--ssh", "gpu-box", "--remote-python", "python3\n", "-n"], "Invalid --remote-python path"),
            (["--ssh", "gpu-box", "--remote-python", "/usr/bin/python3\n", "-n"], "Invalid --remote-python path"),
        ):
            ssh_never, log_never = self._make_mock_ssh("ssh_never_called", mode="fixed", fixed_rc=80)
            err = io.StringIO()
            with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(ssh_never)}), redirect_stderr(err), self.assertRaises(SystemExit) as cm:
                mod.main(bad_cli)
            self.assertEqual(cm.exception.code, 2, f"{bad_cli}: {err.getvalue()}")
            self.assertIn(expected, err.getvalue(), f"{bad_cli}: {err.getvalue()}")
            self.assertFalse(log_never.exists(), f"ssh must not start for invalid cli: {bad_cli}")

        # Special-character --t3-home (including '~', spaces, single quotes, '$') forwards untouched without local expanduser.
        parser = mod.build_arg_parser()
        special_home = "~/dir with 'quotes' and $HOME"
        with mock.patch.dict(os.environ, {"LANG": "zh_CN.UTF-8"}, clear=False):
            os.environ.pop("NO_COLOR", None)
            os.environ["TERM"] = "xterm-256color"
            target, py, fwd = mod._strip_ssh_argv(
                ["--ssh", "gpu-box", "--remote-python", "/opt/bin/python3", "--t3-home", special_home, "-n", "--min-age", "12"],
                parser,
            )
        self.assertEqual(target, "gpu-box")
        self.assertEqual(py, "/opt/bin/python3")
        self.assertEqual(fwd, ["--t3-home", special_home, "-n", "--min-age", "12", "--lang", "zh"])

        # NO_COLOR empty string, NO_COLOR=1, and TERM=dumb append --no-color once; explicit --lang is preserved.
        for env_extra in ({"NO_COLOR": ""}, {"NO_COLOR": "1"}, {"TERM": "dumb"}):
            with mock.patch.dict(os.environ, env_extra, clear=False):
                _, _, fwd_nc = mod._strip_ssh_argv(["--ssh", "gpu-box", "--lang", "en", "-n"], parser)
                self.assertIn("--no-color", fwd_nc, f"env={env_extra}")
                self.assertEqual(fwd_nc.count("--lang"), 1)
                _, _, fwd_dup = mod._strip_ssh_argv(["--ssh", "gpu-box", "--no-color", "--lang", "en", "-n"], parser)
                self.assertEqual(fwd_dup.count("--no-color"), 1)

        # Pure local invocations keep argparse long-option abbreviations intact.
        out_local = io.StringIO()
        with redirect_stdout(out_local):
            rc_local = mod.main(["--t3-home", str(t), "--dry", "--no-col", "--lang", "en"])
        self.assertEqual(rc_local, 0)
        self.assertIn("Dry-run · Read-only", out_local.getvalue())

        # Inside a remote SSH context, nested --ssh / --remote-python / --update are refused fail-closed (exit 2).
        with mock.patch.object(mod, "_REMOTE_SSH_ACTIVE", True), mock.patch.object(mod, "_REMOTE_SSH_TARGET", "gpu-box"):
            for nested_argv in (
                ["--ssh", "other-box", "-n"],
                ["--remote-python", "/usr/bin/python3", "-n"],
                ["--update"],
            ):
                err_n = io.StringIO()
                with redirect_stderr(err_n):
                    rc_n = mod.main(nested_argv)
                self.assertEqual(rc_n, 2, f"{nested_argv}: {err_n.getvalue()}")

    def test_ssh_transport_delivery_size_limit_tty_and_asymmetric_redirection(self):
        t = self.root / "t_ssh_run"
        acps, del_ids = make_fixture(t, del_sizes=(2048,))
        target_db = acps[0] / "conversations" / f"{del_ids[0]}.db"

        # (0) ssh_bin_path resolves T3_CLEAN_SSH_BIN override -> first executable ssh on PATH -> /usr/bin/ssh fallback.
        path_bin_dir = self.root / "path_ssh_bin"
        path_bin_dir.mkdir()
        path_ssh = path_bin_dir / "ssh"
        path_ssh.write_text("#!/bin/sh\nexit 80\n", encoding="utf-8")
        path_ssh.chmod(0o755)
        override_ssh = self.root / "override_ssh"
        override_ssh.write_text("#!/bin/sh\nexit 80\n", encoding="utf-8")
        override_ssh.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(path_bin_dir), "T3_CLEAN_SSH_BIN": str(override_ssh)}, clear=False):
            self.assertEqual(mod.ssh_bin_path(), override_ssh)
        with mock.patch.dict(os.environ, {"PATH": str(path_bin_dir)}, clear=False):
            os.environ.pop("T3_CLEAN_SSH_BIN", None)
            self.assertEqual(mod.ssh_bin_path().resolve(), path_ssh.resolve())
        empty_bin = self.root / "empty_path_dir"
        empty_bin.mkdir()
        with mock.patch.dict(os.environ, {"PATH": str(empty_bin)}, clear=False):
            os.environ.pop("T3_CLEAN_SSH_BIN", None)
            self.assertEqual(mod.ssh_bin_path(), Path("/usr/bin/ssh"))

        # (1) Normal non-TTY delivery uses -T -o BatchMode=yes, outputs [SSH: target · host], and has no ANSI colors.
        ssh_exec, log_exec = self._make_mock_ssh("ssh_exec", mode="exec")
        run_env = {**self.env, "T3_CLEAN_SSH_BIN": str(ssh_exec)}
        res = subprocess.run(
            [sys.executable, str(SCRIPT), "--ssh", "gpu-box", "--remote-python", sys.executable, "--t3-home", str(t), "-n", "--lang", "en"],
            env=run_env, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("[SSH: gpu-box · ", res.stdout)
        self.assertNotIn("\x1b[", res.stdout)
        rec = json.loads(log_exec.read_text(encoding="utf-8"))
        self.assertEqual(rec["argv"][:5], ["-T", "-o", "BatchMode=yes", "--", "gpu-box"])

        # (2) Dual TTY (-n) passes -t, keeps ANSI colors, and TUI language toggle writes zero remote config.json.
        remote_cfg = self.root / "remote_cfg_zero"
        pty_env = {**run_env, "XDG_CONFIG_HOME": str(remote_cfg), "TERM": "xterm-256color"}
        pty_env.pop("NO_COLOR", None)
        rc_n_pty, caps_n = run_pty(
            [sys.executable, str(SCRIPT), "--ssh", "gpu-box", "--remote-python", sys.executable, "--t3-home", str(t), "-n", "--lang", "en"],
            env=pty_env, cols=96, rows=24, steps=[],
        )
        self.assertEqual(rc_n_pty, 0)
        joined_n = "".join(caps_n)
        self.assertIn("\x1b[", joined_n)
        self.assertIn("[SSH: gpu-box · ", strip_ansi(joined_n))
        rec_pty = json.loads(log_exec.read_text(encoding="utf-8"))
        self.assertEqual(rec_pty["argv"][:5], ["-t", "-e", "none", "--", "gpu-box"])
        self.assertNotIn("\x1eT3", joined_n)

        rc_tui, caps_tui = run_pty(
            [sys.executable, str(SCRIPT), "--ssh", "gpu-box", "--remote-python", sys.executable, "--t3-home", str(t), "--lang", "en", "-i"],
            env=pty_env, cols=96, rows=24,
            steps=[(b"l", "T3 会话残留清理"), (b"q", None)],
        )
        self.assertEqual(rc_tui, 0, "".join(strip_ansi(c) for c in caps_tui))
        self.assertIn("[SSH: gpu-box · ", strip_ansi(caps_tui[0]))
        self.assertNotIn("\x1eT3", "".join(caps_tui))
        self.assertFalse((remote_cfg / "t3-session-cleaner" / "config.json").exists())

        # (3) Asymmetric redirections: both pass -T, while BatchMode=yes is only added when stdin is not a TTY.
        # A ForceCommand/stub exiting 80 without completing handshake is rejected (exit 1, not 0).
        ssh_fix, log_fix = self._make_mock_ssh("ssh_fix80", mode="fixed", fixed_rc=80)
        with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(ssh_fix)}):
            for stdin_tty, stdout_tty, exp_prefix in (
                (True, False, ["-T", "--", "gpu-box"]),
                (False, True, ["-T", "-o", "BatchMode=yes", "--", "gpu-box"]),
            ):
                err_a = io.StringIO()
                with mock.patch.object(sys.stdin, "isatty", return_value=stdin_tty), mock.patch.object(
                    sys.stdout, "isatty", return_value=stdout_tty
                ), redirect_stderr(err_a):
                    rc_asym = mod.run_remote_ssh(
                        "gpu-box", sys.executable, ["--t3-home", str(t), "-n", "--lang", "en"],
                        mod.Style(False), mod.Translator("en"),
                    )
                self.assertEqual(rc_asym, 1)
                self.assertIn("before completing handshake", err_a.getvalue().lower())
                rec_a = json.loads(log_fix.read_text(encoding="utf-8"))
                self.assertEqual(rec_a["argv"][: len(exp_prefix)], exp_prefix)

        # (4) expect_pty=True when remote lacks a PTY aborts with 85 before any scan/write -> local returns 1, data untouched.
        ssh_nopty, _ = self._make_mock_ssh("ssh_nopty", mode="exec_no_pty")
        nopty_env = {**self.env, "T3_CLEAN_SSH_BIN": str(ssh_nopty)}
        rc_nopty, caps_nopty = run_pty(
            [sys.executable, str(SCRIPT), "--ssh", "gpu-box", "--remote-python", sys.executable, "--t3-home", str(t), "--apply", "-y", "--lang", "en"],
            env=nopty_env, cols=96, rows=24, steps=[],
        )
        self.assertEqual(rc_nopty, 1)
        self.assertIn("refused PTY", strip_ansi("".join(caps_nopty)))
        self.assertTrue(target_db.exists())

        # (5) Large source (>1 MiB low-compressibility) streams cleanly over a tiny fixed bootstrap command.
        huge_source = (
            "".join(f"x_{i} = '{hashlib.sha256(str(i).encode()).hexdigest()}'\n" for i in range(18000))
            + "import sys\nprint('HUGE_OK')\nsys.exit(0)\n"
        )
        launch_big = mod._build_remote_ssh_launch("gpu-box", sys.executable, ["-n"], expect_pty=False, script_source=huge_source)
        self.assertLess(len(launch_big.command.encode("utf-8")) + 1, mod.SSH_BOOTSTRAP_CMD_MAX_BYTES)
        out_big_r, out_big_w = os.pipe()
        try:
            with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(ssh_exec)}), mock.patch.object(
                sys.stdin, "isatty", return_value=False
            ), mock.patch.object(sys.stdout, "isatty", return_value=False):
                saved_stdout_fd = os.dup(1)
                try:
                    os.dup2(out_big_w, 1)
                    os.close(out_big_w)
                    out_big_w = -1
                    rc_big = mod.run_remote_ssh(
                        "gpu-box", sys.executable, ["-n"], mod.Style(False), mod.Translator("en"), script_source=huge_source
                    )
                finally:
                    os.dup2(saved_stdout_fd, 1)
                    os.close(saved_stdout_fd)
            big_output = b""
            while True:
                chunk = os.read(out_big_r, 4096)
                if not chunk:
                    break
                big_output += chunk
        finally:
            os.close(out_big_r)
            if out_big_w >= 0:
                os.close(out_big_w)
        self.assertEqual(rc_big, 0)
        self.assertIn(b"HUGE_OK", big_output)

    def test_ssh_completion_codes_and_legacy_python_bootstrap(self):
        # Pre-GO exit codes: 80..83 without handshake are never trusted; 86 is retired (unknown).
        pre_go_cases = (
            (80, 1, "before completing handshake"),
            (81, 1, "before completing handshake"),
            (82, 1, "before completing handshake"),
            (83, 1, "before completing handshake"),
            (84, 2, "older than 3.8"),
            (85, 1, "refused pty"),
            (86, 1, "before completing handshake"),
            (87, 2, "handshake or integrity"),
            (127, 1, "unavailable"),
            (255, 255, "no cleanup was executed"),
            (0, 1, "before completing handshake"),
            (42, 1, "before completing handshake"),
        )
        stub = self.root / "ssh_exit"
        stub.write_text('#!/bin/sh\nprintf "%s\\000" "$@" > "$0.argv"\nexit "$TEST_SSH_RC"\n')
        stub.chmod(0o755)
        for remote_rc, expected_rc, expected_err in pre_go_cases:
            err = io.StringIO()
            env = {"T3_CLEAN_SSH_BIN": str(stub), "TEST_SSH_RC": str(remote_rc)}
            with mock.patch.dict(os.environ, env), mock.patch.object(
                sys.stdin, "isatty", return_value=False
            ), mock.patch.object(sys.stdout, "isatty", return_value=False), redirect_stderr(err):
                got_rc = mod.run_remote_ssh(
                    "gpu-box", "python3", ["-n"], mod.Style(False), mod.Translator("en")
                )
            self.assertEqual(got_rc, expected_rc, f"pre_go remote_rc={remote_rc}: {err.getvalue()}")
            self.assertIn(expected_err, err.getvalue().lower(), f"pre_go remote_rc={remote_rc}: {err.getvalue()}")

        # Post-GO + saw_run exit mapping via real stage1 execution.
        ssh_exec, _ = self._make_mock_ssh("ssh_rc_exec", mode="exec")
        for app_rc, expected_rc in ((0, 0), (1, 1), (2, 2), (130, 130)):
            err_p = io.StringIO()
            with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(ssh_exec)}), mock.patch.object(
                sys.stdin, "isatty", return_value=False
            ), mock.patch.object(sys.stdout, "isatty", return_value=False), redirect_stderr(err_p):
                got_rc = mod.run_remote_ssh(
                    "gpu-box", sys.executable, ["-n"], mod.Style(False), mod.Translator("en"),
                    script_source=f"import sys\nsys.exit({app_rc})\n",
                )
            self.assertEqual(got_rc, expected_rc, f"post_go app_rc={app_rc}: {err_p.getvalue()}")
            self.assertEqual(err_p.getvalue(), "")

        # Execute the exact outer bootstrap under mocked Python 3.7 version_info and confirm exit 84.
        launch = mod._build_remote_ssh_launch("gpu-box", "python3", ["-n"], expect_pty=False, script_source="import sys\nsys.exit(0)\n")
        outer = launch.command[len("python3 -B -c '") : -1]
        legacy_probe = (
            "import sys; sys.version_info = (3, 7, 9, 'final', 0); "
            f"exec({outer!r}, {{'__name__': '__main__'}})"
        )
        res_old = subprocess.run([sys.executable, "-c", legacy_probe], capture_output=True, text=True, check=False)
        self.assertEqual(res_old.returncode, 84, res_old.stderr)

        # Remote without zlib negotiates READY.N (uncompressed fallback) and succeeds cleanly.
        no_zlib_probe = (
            "import sys; sys.modules['zlib'] = None; "
            f"exec({outer!r}, {{'__name__': '__main__'}})"
        )
        with subprocess.Popen(
            [sys.executable, "-c", no_zlib_probe],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as p_nz:
            assert p_nz.stdin is not None and p_nz.stdout is not None and p_nz.stderr is not None
            self.assertEqual(p_nz.stdout.read(len(launch.ready_n_token)), launch.ready_n_token)
            p_nz.stdin.write(launch.n_wire)
            p_nz.stdin.flush()
            self.assertEqual(p_nz.stdout.read(len(launch.loaded_token)), launch.loaded_token)
            p_nz.stdin.write(launch.go_frame)
            p_nz.stdin.close()
            self.assertEqual(p_nz.stdout.read(len(launch.run_token)), launch.run_token)
            self.assertEqual(p_nz.wait(), mod.SSH_EXIT_OK, p_nz.stderr.read().decode("utf-8", errors="replace"))

    def test_ssh_streaming_protocol_integrity_compression_and_sanitizer(self):
        # (1) _TokenScanner handles 1-byte fragmentation and flushes non-prefix bytes immediately.
        tok_a = mod._ssh_token_bytes("a" * 32, "ready_z")
        tok_b = mod._ssh_token_bytes("a" * 32, "ready_n")
        sc = mod._TokenScanner([tok_a, tok_b])
        emitted = bytearray()
        matched = None
        rest_all = b""
        stream = b"MOTD banner\n" + tok_b + b"TAIL"
        for i in range(len(stream)):
            em, m, rest = sc.feed(stream[i : i + 1])
            emitted.extend(em)
            if m is not None:
                matched = m
                rest_all = rest + stream[i + 1 :]
                break
        self.assertEqual(bytes(emitted), b"MOTD banner\n")
        self.assertEqual(matched, tok_b)
        self.assertEqual(rest_all, b"TAIL")

        # (2) _LineSanitizer bounds pending memory on huge non-newline streams and flushes trailing lines on final=True.
        san = mod._LineSanitizer(max_bytes=16384, max_line_chars=1024)
        total_emitted = 0
        for _ in range(32):
            out = san.feed(b"X" * 65536)
            total_emitted += len(out)
            self.assertLessEqual(len(san._pending), 1024)
        self.assertLessEqual(total_emitted, 16384)
        san2 = mod._LineSanitizer()
        self.assertEqual(san2.feed(b"\x1b[31mAccount locked"), b"")
        self.assertEqual(san2.feed(b"", final=True), b"Account locked")
        # Truncating across an ANSI sequence must not leave visible CSI parameter fragments on either path.
        san3 = mod._LineSanitizer(max_bytes=16384, max_line_chars=16)
        self.assertEqual(san3.feed(b"A" * 13 + b"\x1b[38;5;196mTAIL\n"), b"A" * 13 + b"\n")
        san4 = mod._LineSanitizer(max_bytes=16384, max_line_chars=16)
        self.assertEqual(san4.feed(b"B" * 13 + b"\x1b[38;5;196mTAIL"), b"B" * 13 + b"\n")

        # (3) All 4 zlib combinations (local/remote present or absent) succeed cleanly.
        marker_file = self.root / "zlib_matrix.txt"
        tiny_src = (
            "import sys\n"
            "leaked = [k for k in globals() if k.startswith('_t3_s1_')]\n"
            "assert not leaked, f'leaked globals: {leaked}'\n"
            f"open({str(marker_file)!r}, 'a').write('OK\\n')\n"
            "sys.exit(0)\n"
        )
        for local_has_zlib in (True, False):
            for remote_has_zlib in (True, False):
                with mock.patch.dict(sys.modules, {} if local_has_zlib else {"zlib": None}):
                    launch = mod._build_remote_ssh_launch(
                        "gpu-box", "python3", ["-n"], expect_pty=False, script_source=tiny_src, idle_timeout=5
                    )
                if not local_has_zlib:
                    self.assertIsNone(launch.z_wire)
                outer = launch.command[len("python3 -B -c '") : -1]
                probe = ("" if remote_has_zlib else "import sys; sys.modules['zlib'] = None; ") + f"exec({outer!r}, {{'__name__': '__main__'}})"
                with subprocess.Popen(
                    [sys.executable, "-B", "-c", probe],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                ) as p:
                    assert p.stdin is not None and p.stdout is not None and p.stderr is not None
                    rdy = p.stdout.read(len(launch.ready_z_token))
                    exp_rdy = launch.ready_z_token if (local_has_zlib and remote_has_zlib) else launch.ready_n_token
                    self.assertEqual(rdy, exp_rdy)
                    wire = launch.z_wire if rdy == launch.ready_z_token else launch.n_wire
                    assert wire is not None
                    p.stdin.write(wire)
                    p.stdin.flush()
                    self.assertEqual(p.stdout.read(len(launch.loaded_token)), launch.loaded_token)
                    p.stdin.write(launch.go_frame)
                    p.stdin.close()
                    self.assertEqual(p.stdout.read(len(launch.run_token)), launch.run_token)
                    self.assertEqual(p.wait(timeout=10), mod.SSH_EXIT_OK, p.stderr.read().decode("utf-8", errors="replace"))
        self.assertEqual(marker_file.read_text(encoding="utf-8").splitlines(), ["OK"] * 4)

        # (4) Integrity & stage1 fail-closed checks: truncated, head/tail byte tamper, invalid b64, bad/missing GO, idle timeout, EIO, RUN write OSError -> exit 87, zero side effect.
        guard_marker = self.root / "must_not_run.txt"
        guard_src = f"open({str(guard_marker)!r}, 'w').write('RAN')\n"
        launch_g = mod._build_remote_ssh_launch("gpu-box", "python3", ["-n"], expect_pty=False, script_source=guard_src, idle_timeout=1)
        outer_g = launch_g.command[len("python3 -B -c '") : -1]
        assert launch_g.z_wire is not None
        flipped_head = bytes([launch_g.z_wire[0] ^ 1]) + launch_g.z_wire[1:]
        flipped_tail = launch_g.z_wire[:-1] + bytes([launch_g.z_wire[-1] ^ 1])
        for bad_name, wire_to_send, go_to_send in (
            ("truncated", launch_g.z_wire[:-10], None),
            ("flipped_head", flipped_head, None),
            ("flipped_tail", flipped_tail, None),
            ("bad_go", launch_g.z_wire, b"X" * 17),
            ("missing_go", launch_g.z_wire, b""),
        ):
            with subprocess.Popen(
                [sys.executable, "-B", "-c", outer_g],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as p:
                assert p.stdin is not None and p.stdout is not None
                self.assertEqual(p.stdout.read(len(launch_g.ready_z_token)), launch_g.ready_z_token)
                p.stdin.write(wire_to_send)
                p.stdin.flush()
                if go_to_send is not None:
                    self.assertEqual(p.stdout.read(len(launch_g.loaded_token)), launch_g.loaded_token)
                    if go_to_send:
                        p.stdin.write(go_to_send)
                p.stdin.close()
                self.assertEqual(p.wait(timeout=5), mod.SSH_EXIT_HANDSHAKE, bad_name)

        # Invalid base64 with matching SHA-256 still fails closed with exit 87.
        bad_b64_wire = b"!!!!" * 8
        bad_b64_s1 = mod._build_stage1_source(
            "b" * 32, expect_pty=False, z_len=0, z_sha="",
            n_len=len(bad_b64_wire), n_sha=hashlib.sha256(bad_b64_wire).hexdigest(), idle_timeout=2,
        )
        bad_b64_outer = (
            "import base64,sys;"
            f'exec(base64.b64decode("{base64.b64encode(bad_b64_s1.encode("ascii")).decode("ascii")}"),globals())'
        )
        with subprocess.Popen(
            [sys.executable, "-B", "-c", bad_b64_outer],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as p_b64:
            assert p_b64.stdin is not None and p_b64.stdout is not None
            self.assertEqual(p_b64.stdout.read(36), mod._ssh_token_bytes("b" * 32, "ready_n"))
            p_b64.stdin.write(bad_b64_wire)
            p_b64.stdin.flush()
            p_b64.stdin.close()
            self.assertEqual(p_b64.wait(timeout=5), mod.SSH_EXIT_HANDSHAKE)

        # Stage1 idle SIGALRM timeout (keep stdin open without completing payload) exits 87.
        with subprocess.Popen(
            [sys.executable, "-B", "-c", outer_g],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as p_to:
            assert p_to.stdin is not None and p_to.stdout is not None
            self.assertEqual(p_to.stdout.read(len(launch_g.ready_z_token)), launch_g.ready_z_token)
            p_to.stdin.write(launch_g.z_wire[:8])
            p_to.stdin.flush()
            self.assertEqual(p_to.wait(timeout=4), mod.SSH_EXIT_HANDSHAKE)

        # Stage1 os.read EIO exits 87; stage1 RUN token write OSError exits exact 87 (not mapped to 81).
        eio_probe = (
            "import errno, os\n"
            "_orig_rd = os.read\n"
            "def _eio_rd(fd, n):\n"
            "    if fd == 0: raise OSError(errno.EIO, 'sim eio')\n"
            "    return _orig_rd(fd, n)\n"
            "os.read = _eio_rd\n"
            f"exec({outer_g!r}, {{'__name__': '__main__'}})\n"
        )
        with subprocess.Popen(
            [sys.executable, "-B", "-c", eio_probe],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as p_eio:
            assert p_eio.stdout is not None
            self.assertEqual(p_eio.stdout.read(len(launch_g.ready_z_token)), launch_g.ready_z_token)
            self.assertEqual(p_eio.wait(timeout=5), mod.SSH_EXIT_HANDSHAKE)

        run_err_probe = (
            "import errno, os\n"
            "_orig_wr = os.write\n"
            "_n = [0]\n"
            "def _fail_run_wr(fd, data):\n"
            "    if fd == 1:\n"
            "        _n[0] += 1\n"
            "        if _n[0] >= 3: raise OSError(errno.EPIPE, 'broken pipe on RUN')\n"
            "    return _orig_wr(fd, data)\n"
            "os.write = _fail_run_wr\n"
            f"exec({outer_g!r}, {{'__name__': '__main__'}})\n"
        )
        with subprocess.Popen(
            [sys.executable, "-B", "-c", run_err_probe],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        ) as p_rw:
            assert p_rw.stdin is not None and p_rw.stdout is not None
            self.assertEqual(p_rw.stdout.read(len(launch_g.ready_z_token)), launch_g.ready_z_token)
            p_rw.stdin.write(launch_g.z_wire)
            p_rw.stdin.flush()
            self.assertEqual(p_rw.stdout.read(len(launch_g.loaded_token)), launch_g.loaded_token)
            p_rw.stdin.write(launch_g.go_frame)
            p_rw.stdin.close()
            self.assertEqual(p_rw.wait(timeout=5), mod.SSH_EXIT_HANDSHAKE)
        self.assertFalse(guard_marker.exists())

        # Local timeout integration: pre-GO timeout -> exit 2 (not-run), post-GO WAIT_RUN timeout -> exit 1 (unknown).
        stall_stub = self.root / "ssh_stall_timeout"
        stall_stub.write_text(
            f"#!{sys.executable}\n"
            "import base64, hashlib, os, re, sys, time\n"
            "cmd = sys.argv[-1]\n"
            "m = re.search(r'b64decode\\(\"([A-Za-z0-9+/=]+)\"\\)', cmd)\n"
            "s1 = base64.b64decode(m.group(1)).decode('ascii')\n"
            "n = re.search(r\"_t3_s1_n='([0-9a-f]{32})'\", s1).group(1)\n"
            "zl = int(re.search(r\"_t3_s1_zl=int\\('([0-9]+)'\\)\", s1).group(1))\n"
            "tok = lambda k: b'\\x1eT3' + hashlib.sha256((n + ':' + k).encode()).hexdigest()[:32].encode() + b'\\x1e'\n"
            "mode = os.environ.get('TEST_STALL_MODE', 'pre_go')\n"
            "os.write(1, tok('ready_z'))\n"
            "if mode == 'pre_go':\n"
            "    time.sleep(10)\n"
            "    sys.exit(0)\n"
            "got = 0\n"
            "while got < zl:\n"
            "    c = os.read(0, min(16384, zl - got))\n"
            "    if not c: sys.exit(87)\n"
            "    got += len(c)\n"
            "os.write(1, tok('loaded'))\n"
            "go = b''\n"
            "while len(go) < 17:\n"
            "    c = os.read(0, 17 - len(go))\n"
            "    if not c: sys.exit(87)\n"
            "    go += c\n"
            "time.sleep(10)\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        stall_stub.chmod(0o755)
        real_mono = time.monotonic
        for stall_mode, exp_rc, exp_phrase in (
            ("pre_go", 2, "no cleanup was executed"),
            ("post_go", 1, "outcome is unknown"),
        ):
            t_base = real_mono()
            ticks = [0]
            def _fast_mono(_b=t_base, _t=ticks):
                _t[0] += 1
                # Let handshake reach stalled state for ~15 ticks, then advance past phase_deadline.
                return _b + (_t[0] * 0.01 if _t[0] < 15 else 200.0 + _t[0] * 0.01)
            err_to = io.StringIO()
            with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(stall_stub), "TEST_STALL_MODE": stall_mode}), mock.patch.object(
                sys.stdin, "isatty", return_value=False
            ), mock.patch.object(sys.stdout, "isatty", return_value=False), mock.patch(
                "time.monotonic", side_effect=_fast_mono
            ), redirect_stderr(err_to):
                rc_to = mod.run_remote_ssh(
                    "gpu-box", sys.executable, ["-n"], mod.Style(False), mod.Translator("en"),
                    script_source=guard_src, idle_timeout=1,
                )
            self.assertEqual(rc_to, exp_rc, f"{stall_mode}: {err_to.getvalue()}")
            self.assertIn(exp_phrase, err_to.getvalue().lower())
        self.assertFalse(guard_marker.exists())

        # Remote idle alarm cancels before business exec: script sleeping > idle_timeout (1s) succeeds.
        sleep_src = "import sys, time\ntime.sleep(1.3)\nsys.exit(0)\n"
        ssh_exec, _ = self._make_mock_ssh("ssh_proto_exec", mode="exec")
        with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(ssh_exec)}), mock.patch.object(
            sys.stdin, "isatty", return_value=False
        ), mock.patch.object(sys.stdout, "isatty", return_value=False):
            self.assertEqual(
                mod.run_remote_ssh("gpu-box", sys.executable, ["-n"], mod.Style(False), mod.Translator("en"), script_source=sleep_src, idle_timeout=1),
                0,
            )

        # (5) ForceCommand echoing entire command and exiting 80 is rejected (exit 1, not 0).
        err_echo = io.StringIO()
        devnull_fd = os.open(os.devnull, os.O_WRONLY)
        saved_fd2 = os.dup(2)
        try:
            os.dup2(devnull_fd, 2)
            with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(ssh_exec), "TEST_MOCK_SSH_ECHO_80": "1"}), mock.patch.object(
                sys.stdin, "isatty", return_value=False
            ), mock.patch.object(sys.stdout, "isatty", return_value=False), redirect_stderr(err_echo):
                rc_echo = mod.run_remote_ssh("gpu-box", sys.executable, ["-n"], mod.Style(False), mod.Translator("en"), script_source=guard_src)
        finally:
            os.dup2(saved_fd2, 2)
            os.close(saved_fd2)
            os.close(devnull_fd)
        self.assertEqual(rc_echo, 1)
        self.assertIn("before completing handshake", err_echo.getvalue().lower())
        self.assertFalse(guard_marker.exists())

        # (6) Out-of-order READY + LOADED + RUN burst before payload sent fails handshake (exit 2).
        ooo_stub = self.root / "ssh_ooo"
        ooo_stub.write_text(
            f"#!{sys.executable}\n"
            "import base64, hashlib, re, sys\n"
            "cmd = sys.argv[-1]\n"
            "m = re.search(r'b64decode\\(\"([A-Za-z0-9+/=]+)\"\\)', cmd)\n"
            "s1 = base64.b64decode(m.group(1)).decode('ascii')\n"
            "n = re.search(r\"_t3_s1_n='([0-9a-f]{32})'\", s1).group(1)\n"
            "tok = lambda k: b'\\x1eT3' + hashlib.sha256((n + ':' + k).encode()).hexdigest()[:32].encode() + b'\\x1e'\n"
            "sys.stdout.buffer.write(tok('ready_z') + tok('loaded') + tok('run'))\n"
            "sys.stdout.buffer.flush()\n"
            "sys.exit(80)\n",
            encoding="utf-8",
        )
        ooo_stub.chmod(0o755)
        err_ooo = io.StringIO()
        with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(ooo_stub)}), mock.patch.object(
            sys.stdin, "isatty", return_value=False
        ), mock.patch.object(sys.stdout, "isatty", return_value=False), redirect_stderr(err_ooo):
            rc_ooo = mod.run_remote_ssh("gpu-box", sys.executable, ["-n"], mod.Style(False), mod.Translator("en"), script_source=guard_src)
        self.assertEqual(rc_ooo, 2)
        self.assertIn("handshake", err_ooo.getvalue().lower())

        # (6b) Premature RUN arriving in SEND_GO turn (split across two 36-byte reads) must fail handshake BEFORE writing GO (0 bytes sent).
        early_run_stub = self.root / "ssh_early_run"
        early_run_stub.write_text(
            f"#!{sys.executable}\n"
            "import base64, hashlib, os, re, select, sys, time\n"
            "cmd = sys.argv[-1]\n"
            "m = re.search(r'b64decode\\(\"([A-Za-z0-9+/=]+)\"\\)', cmd)\n"
            "s1 = base64.b64decode(m.group(1)).decode('ascii')\n"
            "n = re.search(r\"_t3_s1_n='([0-9a-f]{32})'\", s1).group(1)\n"
            "zl = int(re.search(r\"_t3_s1_zl=int\\('([0-9]+)'\\)\", s1).group(1))\n"
            "tok = lambda k: b'\\x1eT3' + hashlib.sha256((n + ':' + k).encode()).hexdigest()[:32].encode() + b'\\x1e'\n"
            "os.write(1, tok('ready_z'))\n"
            "got = 0\n"
            "while got < zl:\n"
            "    c = os.read(0, min(16384, zl - got))\n"
            "    if not c: sys.exit(87)\n"
            "    got += len(c)\n"
            "os.write(1, tok('loaded') + tok('run'))\n"
            "time.sleep(0.3)\n"
            "sys.exit(80)\n",
            encoding="utf-8",
        )
        early_run_stub.chmod(0o755)
        err_er = io.StringIO()
        real_rd_er = os.read
        real_wr_er = os.write
        go_bytes_written = [0]
        def _split_token_read(fd, n):
            if n == 16384:
                return real_rd_er(fd, 36)
            return real_rd_er(fd, n)
        def _track_go_write(fd, data):
            if fd > 2 and len(data) == 17 and bytes(data).startswith(b"G"):
                go_bytes_written[0] += len(data)
            return real_wr_er(fd, data)
        with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(early_run_stub)}), mock.patch.object(
            sys.stdin, "isatty", return_value=False
        ), mock.patch.object(sys.stdout, "isatty", return_value=False), mock.patch(
            "os.read", side_effect=_split_token_read
        ), mock.patch("os.write", side_effect=_track_go_write), redirect_stderr(err_er):
            rc_er = mod.run_remote_ssh("gpu-box", sys.executable, ["-n"], mod.Style(False), mod.Translator("en"), script_source=guard_src)
        self.assertEqual(rc_er, 2, err_er.getvalue())
        self.assertEqual(go_bytes_written[0], 0)
        self.assertIn("handshake", err_er.getvalue().lower())

        # (7) Non-UTF-8 surrogateescape --t3-home round-trips through ensure_ascii JSON header, and >1024 remote-python is rejected.
        surrogate_home = "/tmp/dir_\udcff_end"
        surr_check_out = self.root / "surr_argv.txt"
        surr_src = f"import sys\nopen({str(surr_check_out)!r}, 'wb').write(sys.argv[2].encode('utf-8', 'surrogateescape'))\n"
        with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(ssh_exec)}), mock.patch.object(
            sys.stdin, "isatty", return_value=False
        ), mock.patch.object(sys.stdout, "isatty", return_value=False):
            rc_surr = mod.run_remote_ssh(
                "gpu-box", sys.executable, ["--t3-home", surrogate_home], mod.Style(False), mod.Translator("en"), script_source=surr_src
            )
        self.assertEqual(rc_surr, 0)
        self.assertEqual(surr_check_out.read_bytes(), b"/tmp/dir_\xff_end")

        with self.assertRaises(ValueError):
            mod._validate_remote_python("/" + ("p" * mod.SSH_REMOTE_PYTHON_MAX_LEN))

    def test_ssh_streaming_pty_edge_cases_signals_backpressure_and_typeahead(self):
        t = self.root / "t_ssh_edge"
        acps, del_ids = make_fixture(t, del_sizes=(2048,))
        target_db = acps[0] / "conversations" / f"{del_ids[0]}.db"
        ssh_exec, _ = self._make_mock_ssh("ssh_edge_exec", mode="exec")

        # (1) Delayed proxy raw transition (proxy stays cooked 0.25s after READY) pauses writes and completes cleanly.
        delay_env = {**self.env, "T3_CLEAN_SSH_BIN": str(ssh_exec), "TEST_MOCK_SSH_DELAY_RAW": "0.25"}
        t0 = time.monotonic()
        rc_delay, caps_delay = run_pty(
            [sys.executable, str(SCRIPT), "--ssh", "gpu-box", "--remote-python", sys.executable, "--t3-home", str(t), "-n", "--lang", "en"],
            env=delay_env, cols=96, rows=24, steps=[],
        )
        self.assertEqual(rc_delay, 0, strip_ansi("".join(caps_delay)))
        self.assertLess(time.monotonic() - t0, 8.0)
        self.assertIn("[SSH: gpu-box · ", strip_ansi("".join(caps_delay)))

        # (2) no-pty server returning 255 pre-GO reports no cleanup executed with exit 255.
        nopty255_env = {**self.env, "T3_CLEAN_SSH_BIN": str(ssh_exec), "TEST_MOCK_SSH_NO_PTY_255": "1"}
        rc_255, caps_255 = run_pty(
            [sys.executable, str(SCRIPT), "--ssh", "gpu-box", "--remote-python", sys.executable, "--t3-home", str(t), "--apply", "-y", "--lang", "en"],
            env=nopty255_env, cols=96, rows=24, steps=[],
        )
        self.assertEqual(rc_255, 255)
        self.assertIn("no cleanup was executed", strip_ansi("".join(caps_255)).lower())
        self.assertTrue(target_db.exists())

        # (3) ControlPersist-style held stdout pipe exits promptly via bounded post-exit drain, and PRE noise goes to stderr in -T.
        res_hold = subprocess.run(
            [sys.executable, str(SCRIPT), "--ssh", "gpu-box", "--remote-python", sys.executable, "--t3-home", str(t), "-n", "--lang", "en"],
            env={**self.env, "T3_CLEAN_SSH_BIN": str(ssh_exec), "TEST_MOCK_SSH_HOLD_PIPE": "1", "TEST_MOCK_SSH_PRE_NOISE": "\x1b[33mBannerNoNL"},
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=6, check=False,
        )
        self.assertEqual(res_hold.returncode, 0, res_hold.stderr)
        self.assertNotIn("BannerNoNL", res_hold.stdout)
        self.assertIn("BannerNoNL", res_hold.stderr)

        # (4) EPIPE (| head) on stdout drains remote cleanly and returns 0; ENOSPC on stdout returns 1.
        orig_write = os.write
        def _write_epipe(fd, data):
            if fd == 1:
                raise BrokenPipeError(errno.EPIPE, "Broken pipe")
            return orig_write(fd, data)
        with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(ssh_exec)}), mock.patch.object(
            sys.stdin, "isatty", return_value=False
        ), mock.patch.object(sys.stdout, "isatty", return_value=False), mock.patch("os.write", side_effect=_write_epipe):
            rc_epipe = mod.run_remote_ssh(
                "gpu-box", sys.executable, ["-n"], mod.Style(False), mod.Translator("en"),
                script_source="print('hello' * 50)\n",
            )
        self.assertEqual(rc_epipe, 0)

        def _write_enospc(fd, data):
            if fd == 1:
                raise OSError(errno.ENOSPC, "No space left on device")
            return orig_write(fd, data)
        err_nospc = io.StringIO()
        with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(ssh_exec)}), mock.patch.object(
            sys.stdin, "isatty", return_value=False
        ), mock.patch.object(sys.stdout, "isatty", return_value=False), mock.patch("os.write", side_effect=_write_enospc), redirect_stderr(err_nospc):
            rc_nospc = mod.run_remote_ssh(
                "gpu-box", sys.executable, ["-n"], mod.Style(False), mod.Translator("en"),
                script_source="print('hello' * 50)\n",
            )
        self.assertEqual(rc_nospc, 1)
        self.assertIn("failed to write local stdout", err_nospc.getvalue().lower())
        self.assertIn("no space", err_nospc.getvalue().lower())

        # (4b) Real O_NONBLOCK fd 1 + 2>&1 shared pipe + sustained backpressure (>high_water) delivers all 128 KiB intact.
        r_bp, w_bp = os.pipe()
        os.set_blocking(w_bp, False)
        bp_got = bytearray()
        def _slow_consumer():
            time.sleep(0.2)
            while True:
                try:
                    c = os.read(r_bp, 4096)
                except OSError:
                    break
                if not c:
                    break
                bp_got.extend(c)
                time.sleep(0.002)
        t_bp = threading.Thread(target=_slow_consumer, daemon=True)
        t_bp.start()
        bp_payload = "A" * 131072
        saved_1, saved_2 = os.dup(1), os.dup(2)
        try:
            os.dup2(w_bp, 1)
            os.dup2(w_bp, 2)
            with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(ssh_exec)}), mock.patch.object(
                sys.stdin, "isatty", return_value=False
            ), mock.patch.object(sys.stdout, "isatty", return_value=False):
                rc_bp = mod.run_remote_ssh(
                    "gpu-box", sys.executable, ["-n"], mod.Style(False), mod.Translator("en"),
                    script_source=f"import sys\nsys.stdout.write({bp_payload!r})\nsys.stdout.flush()\n",
                )
        finally:
            os.dup2(saved_1, 1)
            os.dup2(saved_2, 2)
            os.close(saved_1)
            os.close(saved_2)
            os.close(w_bp)
            t_bp.join(timeout=5.0)
            os.close(r_bp)
        self.assertEqual(rc_bp, 0)
        self.assertEqual(bp_got.decode("ascii"), bp_payload)

        # (5) SEND_GO partial writes (1 byte and 3 bytes per write) succeed cleanly.
        real_write = os.write
        for step_b in (1, 3):
            def _write_nb(fd, data, _step=step_b):
                if fd > 2 and len(data) <= 17:
                    return real_write(fd, bytes(data[:_step]))
                return real_write(fd, data)
            with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(ssh_exec)}), mock.patch.object(
                sys.stdin, "isatty", return_value=False
            ), mock.patch.object(sys.stdout, "isatty", return_value=False), mock.patch("os.write", side_effect=_write_nb):
                rc_nb = mod.run_remote_ssh(
                    "gpu-box", sys.executable, ["-n"], mod.Style(False), mod.Translator("en"),
                    script_source="import sys\nsys.exit(0)\n",
                )
            self.assertEqual(rc_nb, 0, f"step={step_b}")

        # (6) Typeahead y\r injected during upload/handshake in PTY --apply is flushed and does NOT confirm deletion.
        m_fd, s_fd = pty.openpty()
        try:
            fcntl.ioctl(s_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 96, 0, 0))
            p_ta = subprocess.Popen(
                [sys.executable, str(SCRIPT), "--ssh", "gpu-box", "--remote-python", sys.executable, "--t3-home", str(t), "--skip-lsof", "--apply", "--lang", "en"],
                stdin=s_fd, stdout=s_fd, stderr=s_fd,
                env={**self.env, "T3_CLEAN_SSH_BIN": str(ssh_exec), "TEST_MOCK_SSH_DELAY_RAW": "0.15"},
                close_fds=True,
            )
            os.close(s_fd)
            s_fd = -1
            # Spam y\r immediately during PRE/SEND/WAIT_RUN before prompt appears.
            os.write(m_fd, b"y\ry\r")
            captured = bytearray()
            deadline = time.monotonic() + 8.0
            prompt_seen = False
            while time.monotonic() < deadline:
                r, _, _ = select.select([m_fd], [], [], 0.1)
                if r:
                    try:
                        c = os.read(m_fd, 4096)
                    except OSError:
                        break
                    if not c:
                        break
                    captured.extend(c)
                    if b"[y/N]" in captured:
                        prompt_seen = True
                        break
                if p_ta.poll() is not None:
                    break
            self.assertTrue(prompt_seen, strip_ansi(captured.decode("utf-8", errors="replace")))
            # Trash must still be untouched before explicit confirmation after prompt!
            self.assertTrue(target_db.exists())
            os.write(m_fd, b"n\r")
            p_ta.wait(timeout=5)
            self.assertEqual(p_ta.returncode, 0)
            self.assertTrue(target_db.exists())
        finally:
            if s_fd >= 0:
                os.close(s_fd)
            os.close(m_fd)

        # (6b) Explicit WAIT_RUN typeahead (injected strictly AFTER GO and BEFORE delayed RUN) is discarded by RUN's TCIFLUSH.
        wr_go_flag = self.root / "wr_go_received.txt"
        wr_ta_out = self.root / "wr_ta_seen.txt"
        wr_ta_stub = self.root / "ssh_wait_run_ta"
        wr_ta_stub.write_text(
            f"#!{sys.executable}\n"
            "import base64, hashlib, os, re, select, sys, termios, time, tty\n"
            "cmd = sys.argv[-1]\n"
            "m = re.search(r'b64decode\\(\"([A-Za-z0-9+/=]+)\"\\)', cmd)\n"
            "s1 = base64.b64decode(m.group(1)).decode('ascii')\n"
            "n = re.search(r\"_t3_s1_n='([0-9a-f]{32})'\", s1).group(1)\n"
            "zl = int(re.search(r\"_t3_s1_zl=int\\('([0-9]+)'\\)\", s1).group(1))\n"
            "tok = lambda k: b'\\x1eT3' + hashlib.sha256((n + ':' + k).encode()).hexdigest()[:32].encode() + b'\\x1e'\n"
            "orig = termios.tcgetattr(0)\n"
            "tty.setraw(0, termios.TCSANOW)\n"
            "try:\n"
            " os.write(1, tok('ready_z'))\n"
            " got = 0\n"
            " while got < zl:\n"
            "  c = os.read(0, min(16384, zl - got))\n"
            "  if not c: sys.exit(87)\n"
            "  got += len(c)\n"
            " os.write(1, tok('loaded'))\n"
            " go = b''\n"
            " while len(go) < 17:\n"
            "  c = os.read(0, 17 - len(go))\n"
            "  if not c: sys.exit(87)\n"
            "  go += c\n"
            f" open({str(wr_go_flag)!r}, 'w').write('GO')\n"
            " time.sleep(0.35)\n"
            " os.write(1, tok('run'))\n"
            " seen = bytearray()\n"
            " dl = time.monotonic() + 0.25\n"
            " while time.monotonic() < dl:\n"
            "  r, _, _ = select.select([0], [], [], 0.05)\n"
            "  if r:\n"
            "   c = os.read(0, 64)\n"
            "   if not c: break\n"
            "   seen.extend(c)\n"
            f" open({str(wr_ta_out)!r}, 'wb').write(bytes(seen))\n"
            " sys.exit(80)\n"
            "finally:\n"
            " termios.tcsetattr(0, termios.TCSANOW, orig)\n",
            encoding="utf-8",
        )
        wr_ta_stub.chmod(0o755)
        m_wta, s_wta = pty.openpty()
        try:
            fcntl.ioctl(s_wta, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 96, 0, 0))
            wr_ta_drv = self.root / "wr_ta_drv.py"
            wr_ta_drv.write_text(
                "import importlib.machinery, importlib.util, sys\n"
                f"ldr = importlib.machinery.SourceFileLoader('t3m', {str(SCRIPT)!r})\n"
                "sp = importlib.util.spec_from_loader('t3m', ldr)\n"
                "m = importlib.util.module_from_spec(sp)\n"
                "sys.modules['t3m'] = m\n"
                "ldr.exec_module(m)\n"
                f"sys.exit(m.run_remote_ssh('gpu-box', {sys.executable!r}, ['-n'], m.Style(False), m.Translator('en'), script_source='print(1)\\n'))\n",
                encoding="utf-8",
            )
            p_wta = subprocess.Popen(
                [sys.executable, str(wr_ta_drv)],
                stdin=s_wta, stdout=s_wta, stderr=s_wta,
                env={**self.env, "T3_CLEAN_SSH_BIN": str(wr_ta_stub)},
                close_fds=True,
            )
            os.close(s_wta)
            s_wta = -1
            dl_wta = time.monotonic() + 5.0
            while time.monotonic() < dl_wta and not wr_go_flag.exists():
                time.sleep(0.02)
            self.assertTrue(wr_go_flag.exists())
            # Inject y\r strictly during WAIT_RUN before delayed RUN arrives.
            os.write(m_wta, b"y\r")
            self.assertEqual(p_wta.wait(timeout=5), 0)
            self.assertEqual(wr_ta_out.read_bytes(), b"")
        finally:
            if s_wta >= 0:
                os.close(s_wta)
            os.close(m_wta)

        # (6c) Direct scan-period typeahead flush tests on confirm_execution() and RawTerminalSession.__enter__().
        m_cf, s_cf = pty.openpty()
        stop_cf = threading.Event()
        def _drain_cf():
            while not stop_cf.is_set():
                try:
                    r_c, _, _ = select.select([m_cf], [], [], 0.05)
                except OSError:
                    break
                if r_c:
                    try:
                        if not os.read(m_cf, 4096):
                            break
                    except OSError:
                        break
        t_cf_rd = threading.Thread(target=_drain_cf, daemon=True)
        t_cf_rd.start()
        try:
            os.write(m_cf, b"y\r")
            time.sleep(0.05)
            def _send_n():
                time.sleep(0.15)
                os.write(m_cf, b"n\r")
            t_cf = threading.Thread(target=_send_n, daemon=True)
            t_cf.start()
            sys.stdout.flush()
            s0, s1 = os.dup(0), os.dup(1)
            try:
                os.dup2(s_cf, 0)
                os.dup2(s_cf, 1)
                fake_sess = mod.SessionRecord(
                    provider="antigravity", profile_name="p0", root=t,
                    native_id="22222222-2222-2222-2222-222222222222",
                    uuid="22222222-2222-2222-2222-222222222222", category="DELETED",
                    detail="demo", display_title="demo", paths=[], size_bytes=1024, latest_mtime=0.0,
                )
                ans = mod.confirm_execution(
                    [fake_sess], prune_summaries=False, orphan_summary_count=0,
                    assume_yes=False, st=mod.Style(False), tr=mod.Translator("en"), t3_home=t,
                )
                sys.stdout.flush()
            finally:
                os.dup2(s0, 0)
                os.dup2(s1, 1)
                os.close(s0)
                os.close(s1)
                t_cf.join(timeout=2.0)
            self.assertEqual(ans, "no")

            # RawTerminalSession.__enter__ flushes queued pre-TUI keystrokes.
            m_rt, s_rt = pty.openpty()
            try:
                os.write(m_rt, b"\ry")
                time.sleep(0.05)
                # Drain echo on m_rt before setcbreak(TCSAFLUSH) so in-process tcsetattr never blocks holding the GIL.
                while select.select([m_rt], [], [], 0.02)[0]:
                    os.read(m_rt, 4096)
                sys.stdout.flush()
                s0, s1 = os.dup(0), os.dup(1)
                try:
                    os.dup2(s_rt, 0)
                    os.dup2(s_rt, 1)
                    with mod.RawTerminalSession(mod.Translator("en")):
                        r_rem, _, _ = select.select([0], [], [], 0.05)
                        self.assertEqual(r_rem, [])
                        while select.select([m_rt], [], [], 0.02)[0]:
                            os.read(m_rt, 4096)
                    sys.stdout.flush()
                finally:
                    os.dup2(s0, 0)
                    os.dup2(s1, 1)
                    os.close(s0)
                    os.close(s1)
            finally:
                os.close(s_rt)
                os.close(m_rt)
        finally:
            stop_cf.set()
            t_cf_rd.join(timeout=1.0)
            os.close(s_cf)
            os.close(m_cf)

        # (7) Persistent proxy probe failure strictly during RUN terminates child cleanly in bounded time with rc=1 (unknown).
        orig_probe = mod._probe_proxy_icanon
        in_run_flag = [False]
        def _probe_fail_in_run(fd):
            if in_run_flag[0]:
                return None
            return orig_probe(fd)
        orig_write_p7 = os.write
        def _watch_run_marker(fd, data):
            if fd == 1 and b"IN_RUN_NOW" in bytes(data):
                in_run_flag[0] = True
            return orig_write_p7(fd, data)
        m2, s2 = pty.openpty()
        try:
            fcntl.ioctl(s2, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 96, 0, 0))
            orig_attrs_2 = termios.tcgetattr(s2)
            t_start = time.monotonic()
            saved_0, saved_1 = os.dup(0), os.dup(1)
            try:
                os.dup2(s2, 0)
                os.dup2(s2, 1)
                err_probe = io.StringIO()
                with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(ssh_exec)}), mock.patch.object(
                    mod, "_probe_proxy_icanon", side_effect=_probe_fail_in_run
                ), mock.patch("os.write", side_effect=_watch_run_marker), redirect_stderr(err_probe):
                    rc_probe = mod.run_remote_ssh(
                        "gpu-box", sys.executable, ["-n"], mod.Style(False), mod.Translator("en"),
                        script_source="import time\nprint('IN_RUN_NOW', flush=True)\ntime.sleep(10)\n", idle_timeout=2,
                    )
            finally:
                os.dup2(saved_0, 0)
                os.dup2(saved_1, 1)
                os.close(saved_0)
                os.close(saved_1)
            self.assertTrue(in_run_flag[0])
            self.assertEqual(rc_probe, 1, err_probe.getvalue())
            self.assertIn("outcome is unknown", err_probe.getvalue().lower())
            self.assertLess(time.monotonic() - t_start, 5.0)
            after_attrs_2 = termios.tcgetattr(s2)
            self.assertEqual(bool(after_attrs_2[3] & termios.ICANON), bool(orig_attrs_2[3] & termios.ICANON))
        finally:
            os.close(s2)
            os.close(m2)

        # (7b) RUN-phase proxy raw -> cooked (with None->True probe) -> raw mirrors outer ICANON/ISIG and master_fd drain prevents TCSADRAIN stall.
        cook_flag = self.root / "proxy_in_cooked.txt"
        resume_flag = self.root / "proxy_resume_raw.txt"
        mode_stub = self.root / "ssh_mode_toggle"
        mode_stub.write_text(
            f"#!{sys.executable}\n"
            "import base64, hashlib, os, re, sys, termios, time, tty\n"
            "cmd = sys.argv[-1]\n"
            "m = re.search(r'b64decode\\(\"([A-Za-z0-9+/=]+)\"\\)', cmd)\n"
            "s1 = base64.b64decode(m.group(1)).decode('ascii')\n"
            "n = re.search(r\"_t3_s1_n='([0-9a-f]{32})'\", s1).group(1)\n"
            "zl = int(re.search(r\"_t3_s1_zl=int\\('([0-9]+)'\\)\", s1).group(1))\n"
            "tok = lambda k: b'\\x1eT3' + hashlib.sha256((n + ':' + k).encode()).hexdigest()[:32].encode() + b'\\x1e'\n"
            "orig = termios.tcgetattr(0)\n"
            "tty.setraw(0, termios.TCSANOW)\n"
            "try:\n"
            " os.write(1, b'MOTD_TTY_OK\\r\\n' + tok('ready_z'))\n"
            " got = 0\n"
            " while got < zl:\n"
            "  c = os.read(0, min(16384, zl - got))\n"
            "  if not c: sys.exit(87)\n"
            "  got += len(c)\n"
            " os.write(1, tok('loaded'))\n"
            " go = b''\n"
            " while len(go) < 17:\n"
            "  c = os.read(0, 17 - len(go))\n"
            "  if not c: sys.exit(87)\n"
            "  go += c\n"
            " os.write(1, tok('run') + b'MODE_RUNNING\\r\\n')\n"
            " time.sleep(0.1)\n"
            " # Switch proxy slave back to cooked and emit output to slave (must be drained by master_fd!).\n"
            " termios.tcsetattr(0, termios.TCSANOW, orig)\n"
            " os.write(0, b'echo_drain_check\\r\\n' * 16)\n"
            f" open({str(cook_flag)!r}, 'w').write('COOKED')\n"
            " dl = time.monotonic() + 4.0\n"
            f" while time.monotonic() < dl and not os.path.exists({str(resume_flag)!r}):\n"
            "  time.sleep(0.02)\n"
            " # TCSADRAIN would deadlock if parent failed to drain master_fd!\n"
            " tty.setraw(0, termios.TCSADRAIN)\n"
            " os.write(1, b'MODE_RESUMED\\r\\n')\n"
            " time.sleep(0.2)\n"
            " sys.exit(80)\n"
            "finally:\n"
            " termios.tcsetattr(0, termios.TCSANOW, orig)\n",
            encoding="utf-8",
        )
        mode_stub.chmod(0o755)
        m_mt, s_mt = pty.openpty()
        observed_outer_cooked = [False]
        observed_outer_raw_noisig = [False]
        injected_none_once = [False]
        def _probe_with_one_none(fd):
            res = orig_probe(fd)
            if res is True and not injected_none_once[0]:
                injected_none_once[0] = True
                return None
            return res
        def _watch_outer_mode():
            dl = time.monotonic() + 5.0
            while time.monotonic() < dl and not cook_flag.exists():
                time.sleep(0.02)
            # Wait for parent to observe None -> True and restore outer PTY to cooked.
            dl2 = time.monotonic() + 2.0
            while time.monotonic() < dl2:
                if termios.tcgetattr(m_mt)[3] & termios.ICANON:
                    observed_outer_cooked[0] = True
                    break
                time.sleep(0.02)
            resume_flag.write_text("GO", encoding="utf-8")
            dl3 = time.monotonic() + 2.0
            while time.monotonic() < dl3:
                lflag = termios.tcgetattr(m_mt)[3]
                if not (lflag & termios.ICANON) and not (lflag & termios.ISIG):
                    observed_outer_raw_noisig[0] = True
                    break
                time.sleep(0.02)
        t_mt = threading.Thread(target=_watch_outer_mode, daemon=True)
        t_mt.start()
        mt_buf = bytearray()
        def _drain_mt():
            while True:
                try:
                    r_m, _, _ = select.select([m_mt], [], [], 0.1)
                except OSError:
                    break
                if r_m:
                    try:
                        c = os.read(m_mt, 4096)
                    except OSError:
                        break
                    if not c:
                        break
                    mt_buf.extend(c)
                elif not t_mt.is_alive() and b"MODE_RESUMED" in mt_buf:
                    break
        t_mt_rd = threading.Thread(target=_drain_mt, daemon=True)
        t_mt_rd.start()
        try:
            fcntl.ioctl(s_mt, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 96, 0, 0))
            s0, s1 = os.dup(0), os.dup(1)
            try:
                os.dup2(s_mt, 0)
                os.dup2(s_mt, 1)
                with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(mode_stub)}), mock.patch.object(
                    mod, "_probe_proxy_icanon", side_effect=_probe_with_one_none
                ):
                    rc_mt = mod.run_remote_ssh(
                        "gpu-box", sys.executable, ["-n"], mod.Style(False), mod.Translator("en"),
                        script_source="print(1)\n",
                    )
            finally:
                os.dup2(s0, 0)
                os.dup2(s1, 1)
                os.close(s0)
                os.close(s1)
            self.assertEqual(rc_mt, 0)
            self.assertTrue(injected_none_once[0])
            self.assertTrue(observed_outer_cooked[0])
            self.assertTrue(observed_outer_raw_noisig[0])
            self.assertIn(b"MOTD_TTY_OK", mt_buf)
        finally:
            t_mt.join(timeout=2.0)
            os.close(s_mt)
            os.close(m_mt)
            t_mt_rd.join(timeout=1.0)

        # (7c) Permanent master_fd write error (EIO) during RUN while ssh is alive triggers bounded termination (no hang).
        m_eio, s_eio = pty.openpty()
        eio_fired = [False]
        orig_wr_eio = os.write
        def _eio_on_key_write(fd, data):
            if fd > 2 and fd != m_eio and bytes(data) == b"x" and not eio_fired[0]:
                eio_fired[0] = True
                raise OSError(errno.EIO, "Input/output error")
            return orig_wr_eio(fd, data)
        stop_eio = threading.Event()
        def _feed_x():
            buf = bytearray()
            dl = time.monotonic() + 5.0
            sent = False
            while not stop_eio.is_set() and time.monotonic() < dl:
                try:
                    r, _, _ = select.select([m_eio], [], [], 0.05)
                except OSError:
                    break
                if r:
                    try:
                        c = os.read(m_eio, 4096)
                    except OSError:
                        break
                    if not c:
                        break
                    buf.extend(c)
                    if (not sent) and b"WAIT_FOR_X" in buf:
                        sent = True
                        orig_wr_eio(m_eio, b"x")
        t_eio = threading.Thread(target=_feed_x, daemon=True)
        t_eio.start()
        try:
            fcntl.ioctl(s_eio, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 96, 0, 0))
            t0_eio = time.monotonic()
            s0, s1 = os.dup(0), os.dup(1)
            try:
                os.dup2(s_eio, 0)
                os.dup2(s_eio, 1)
                err_eio = io.StringIO()
                with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(ssh_exec)}), mock.patch(
                    "os.write", side_effect=_eio_on_key_write
                ), redirect_stderr(err_eio):
                    rc_eio = mod.run_remote_ssh(
                        "gpu-box", sys.executable, ["-n"], mod.Style(False), mod.Translator("en"),
                        script_source="import time\nprint('WAIT_FOR_X', flush=True)\ntime.sleep(10)\n",
                    )
            finally:
                os.dup2(s0, 0)
                os.dup2(s1, 1)
                os.close(s0)
                os.close(s1)
            self.assertTrue(eio_fired[0])
            self.assertEqual(rc_eio, 1, err_eio.getvalue())
            self.assertLess(time.monotonic() - t0_eio, 5.0)
        finally:
            stop_eio.set()
            t_eio.join(timeout=1.0)
            os.close(s_eio)
            os.close(m_eio)

        # (8) BlockingIOError on stdin during RUN must NOT close stdin_open; subsequent 'q' still quits cleanly.
        orig_read = os.read
        injected_eagain = [False]
        def _read_with_eagain(fd, n):
            if fd == 0 and not injected_eagain[0]:
                injected_eagain[0] = True
                raise BlockingIOError(errno.EAGAIN, "temporarily unavailable")
            return orig_read(fd, n)
        m3, s3 = pty.openpty()
        stop_q = threading.Event()
        t_in = None
        try:
            fcntl.ioctl(s3, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 96, 0, 0))
            def _feed_q():
                buf = bytearray()
                dl = time.monotonic() + 8.0
                sent_q = False
                while (not stop_q.is_set()) and time.monotonic() < dl:
                    try:
                        r, _, _ = select.select([m3], [], [], 0.05)
                    except OSError:
                        break
                    if r:
                        try:
                            c = orig_read(m3, 4096)
                        except OSError:
                            break
                        if not c:
                            break
                        buf.extend(c)
                        if (not sent_q) and b"READY_FOR_Q" in buf:
                            sent_q = True
                            try:
                                os.write(m3, b"q\n")
                            except OSError:
                                break
            t_in = threading.Thread(target=_feed_q, daemon=True)
            t_in.start()
            saved_0, saved_1 = os.dup(0), os.dup(1)
            try:
                os.dup2(s3, 0)
                os.dup2(s3, 1)
                with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(ssh_exec)}), mock.patch(
                    "os.read", side_effect=_read_with_eagain
                ):
                    rc_eagain = mod.run_remote_ssh(
                        "gpu-box", sys.executable, ["-n"], mod.Style(False), mod.Translator("en"),
                        script_source="import sys\nprint('READY_FOR_Q', flush=True)\nch = sys.stdin.read(1)\nsys.exit(0 if ch == 'q' else 1)\n",
                    )
            finally:
                os.dup2(saved_0, 0)
                os.dup2(saved_1, 1)
                os.close(saved_0)
                os.close(saved_1)
            self.assertEqual(rc_eagain, 0)
            self.assertTrue(injected_eagain[0])
        finally:
            stop_q.set()
            if t_in is not None:
                t_in.join(timeout=1.0)
            os.close(s3)
            os.close(m3)

        # (9) SIGTERM during RUN restores real terminal termios, terminates ssh child, and returns 143.
        m4, s4 = pty.openpty()
        try:
            fcntl.ioctl(s4, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 96, 0, 0))
            orig_attrs = termios.tcgetattr(s4)
            p_term = subprocess.Popen(
                [sys.executable, str(SCRIPT), "--ssh", "gpu-box", "--remote-python", sys.executable, "--t3-home", str(t), "--lang", "en", "-i"],
                stdin=s4, stdout=s4, stderr=s4,
                env={**self.env, "T3_CLEAN_SSH_BIN": str(ssh_exec)},
                close_fds=True,
            )
            os.close(s4)
            s4 = -1
            buf4 = bytearray()
            dl4 = time.monotonic() + 8.0
            while time.monotonic() < dl4 and b"t3-session-cleaner" not in buf4:
                r4, _, _ = select.select([m4], [], [], 0.1)
                if r4:
                    try:
                        c4 = os.read(m4, 4096)
                    except OSError:
                        break
                    if not c4:
                        break
                    buf4.extend(c4)
            self.assertIn(b"t3-session-cleaner", buf4)
            p_term.send_signal(signal.SIGTERM)
            rc_term = p_term.wait(timeout=5)
            self.assertEqual(rc_term, 143)
            restored_attrs = termios.tcgetattr(m4)
            self.assertEqual(bool(restored_attrs[3] & termios.ICANON), bool(orig_attrs[3] & termios.ICANON))
            self.assertEqual(bool(restored_attrs[3] & termios.ECHO), bool(orig_attrs[3] & termios.ECHO))
        finally:
            if s4 >= 0:
                os.close(s4)
            os.close(m4)

        # (9b) PRE SIGINT -> 130 (not-run), RUN SIGHUP -> 129 (unknown), RUN SIGCONT -> clean 0; signal handlers & wakeup_fd restored; full stderr pipe never blocks exit.
        pre_sig_stub = self.root / "ssh_pre_sigint"
        pre_sig_stub.write_text(
            f"#!{sys.executable}\n"
            "import os, signal, time\n"
            "os.kill(os.getppid(), signal.SIGINT)\n"
            "time.sleep(5)\n",
            encoding="utf-8",
        )
        pre_sig_stub.chmod(0o755)
        prev_sigint = signal.getsignal(signal.SIGINT)
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        prev_sighup = signal.getsignal(signal.SIGHUP)
        err_pre_int = io.StringIO()
        with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(pre_sig_stub)}), mock.patch.object(
            sys.stdin, "isatty", return_value=False
        ), mock.patch.object(sys.stdout, "isatty", return_value=False), redirect_stderr(err_pre_int):
            rc_pre_int = mod.run_remote_ssh(
                "gpu-box", sys.executable, ["-n"], mod.Style(False), mod.Translator("en"), script_source="print(1)\n"
            )
        self.assertEqual(rc_pre_int, 130)
        self.assertIn("no cleanup was executed", err_pre_int.getvalue().lower())
        self.assertEqual(signal.getsignal(signal.SIGINT), prev_sigint)
        self.assertEqual(signal.getsignal(signal.SIGTERM), prev_sigterm)
        self.assertEqual(signal.getsignal(signal.SIGHUP), prev_sighup)
        old_wfd = signal.set_wakeup_fd(-1)
        self.assertEqual(old_wfd, -1)

        # SIGHUP during RUN returns 129 with unknown outcome and restores terminal (reset SIGHUP to SIG_DFL in case test runner runs under SIG_IGN).
        m_hup, s_hup = pty.openpty()
        p_hup = None
        try:
            fcntl.ioctl(s_hup, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 96, 0, 0))
            orig_hup = termios.tcgetattr(s_hup)
            p_hup = subprocess.Popen(
                [sys.executable, str(SCRIPT), "--ssh", "gpu-box", "--remote-python", sys.executable, "--t3-home", str(t), "--lang", "en", "-i"],
                stdin=s_hup, stdout=s_hup, stderr=s_hup,
                env={**self.env, "T3_CLEAN_SSH_BIN": str(ssh_exec)},
                preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_DFL),
                close_fds=True,
            )
            os.close(s_hup)
            s_hup = -1
            buf_h = bytearray()
            dl_h = time.monotonic() + 8.0
            while time.monotonic() < dl_h and b"t3-session-cleaner" not in buf_h:
                rh, _, _ = select.select([m_hup], [], [], 0.1)
                if rh:
                    try:
                        ch = os.read(m_hup, 4096)
                    except OSError:
                        break
                    if not ch:
                        break
                    buf_h.extend(ch)
            self.assertIn(b"t3-session-cleaner", buf_h)
            p_hup.send_signal(signal.SIGHUP)
            self.assertEqual(p_hup.wait(timeout=5), 129)
            rest_hup = termios.tcgetattr(m_hup)
            self.assertEqual(bool(rest_hup[3] & termios.ICANON), bool(orig_hup[3] & termios.ICANON))
        finally:
            if p_hup is not None and p_hup.poll() is None:
                p_hup.kill()
                p_hup.wait(timeout=2)
            if s_hup >= 0:
                os.close(s_hup)
            os.close(m_hup)

        # SIGCONT during RUN actively restores raw (non-ICANON, non-ISIG) mode after external cooked reset and exits 0.
        m_cnt, s_cnt = pty.openpty()
        p_cnt = None
        try:
            fcntl.ioctl(s_cnt, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 96, 0, 0))
            orig_cnt = termios.tcgetattr(s_cnt)
            p_cnt = subprocess.Popen(
                [sys.executable, str(SCRIPT), "--ssh", "gpu-box", "--remote-python", sys.executable, "--t3-home", str(t), "--lang", "en", "-i"],
                stdin=s_cnt, stdout=s_cnt, stderr=s_cnt,
                env={**self.env, "T3_CLEAN_SSH_BIN": str(ssh_exec)},
                close_fds=True,
            )
            os.close(s_cnt)
            s_cnt = -1
            buf_c = bytearray()
            dl_c = time.monotonic() + 8.0
            while time.monotonic() < dl_c and b"Quit" not in buf_c:
                rc_s, _, _ = select.select([m_cnt], [], [], 0.1)
                if rc_s:
                    try:
                        cc = os.read(m_cnt, 4096)
                    except OSError:
                        break
                    if not cc:
                        break
                    buf_c.extend(cc)
            self.assertIn(b"Quit", buf_c)
            # Simulate shell restoring cooked mode during job suspend, then verify SIGCONT re-applies raw + no-ISIG.
            termios.tcsetattr(m_cnt, termios.TCSANOW, orig_cnt)
            self.assertTrue(bool(termios.tcgetattr(m_cnt)[3] & termios.ICANON))
            p_cnt.send_signal(signal.SIGCONT)
            resynced = False
            dl_rs = time.monotonic() + 2.0
            while time.monotonic() < dl_rs:
                lf = termios.tcgetattr(m_cnt)[3]
                if not (lf & termios.ICANON) and not (lf & termios.ISIG):
                    resynced = True
                    break
                time.sleep(0.02)
            self.assertTrue(resynced, "SIGCONT did not re-apply raw non-ISIG mode")
            os.write(m_cnt, b"q")
            dl_q = time.monotonic() + 5.0
            while time.monotonic() < dl_q and p_cnt.poll() is None:
                rc_s, _, _ = select.select([m_cnt], [], [], 0.05)
                if rc_s:
                    try:
                        if not os.read(m_cnt, 4096):
                            break
                    except OSError:
                        break
            self.assertEqual(p_cnt.wait(timeout=2), 0)
        finally:
            if p_cnt is not None and p_cnt.poll() is None:
                p_cnt.kill()
                p_cnt.wait(timeout=2)
            if s_cnt >= 0:
                os.close(s_cnt)
            os.close(m_cnt)

        # Final drain with held stdout pipe still flushes trailing non-newline PRE diagnostic to stderr, and full stderr pipe never blocks exit.
        hold_fail_stub = self.root / "ssh_hold_pre_fail"
        hold_fail_stub.write_text(
            f"#!{sys.executable}\n"
            "import os, subprocess, sys\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(2)'], stdout=1, stderr=2, close_fds=False)\n"
            "os.write(1, b'Account locked no-nl')\n"
            "sys.exit(255)\n",
            encoding="utf-8",
        )
        hold_fail_stub.chmod(0o755)
        res_hf = subprocess.run(
            [sys.executable, str(SCRIPT), "--ssh", "gpu-box", "--remote-python", sys.executable, "--t3-home", str(t), "-n", "--lang", "en"],
            env={**self.env, "T3_CLEAN_SSH_BIN": str(hold_fail_stub)},
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=6, check=False,
        )
        self.assertEqual(res_hf.returncode, 255)
        self.assertIn("Account locked no-nl", res_hf.stderr)

        r_full, w_full = os.pipe()
        os.set_blocking(w_full, False)
        try:
            while True:
                try:
                    os.write(w_full, b"Z" * 4096)
                except BlockingIOError:
                    break
            os.set_blocking(w_full, True)
            t0_fe = time.monotonic()
            s2_save = os.dup(2)
            try:
                os.dup2(w_full, 2)
                with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(hold_fail_stub)}), mock.patch.object(
                    sys.stdin, "isatty", return_value=False
                ), mock.patch.object(sys.stdout, "isatty", return_value=False):
                    rc_fe = mod.run_remote_ssh(
                        "gpu-box", sys.executable, ["-n"], mod.Style(False), mod.Translator("en"), script_source="print(1)\n"
                    )
            finally:
                os.dup2(s2_save, 2)
                os.close(s2_save)
            self.assertEqual(rc_fe, 255)
            self.assertLess(time.monotonic() - t0_fe, 1.5)
        finally:
            os.close(r_full)
            os.close(w_full)

        # (10) SIGWINCH propagates updated window size through local proxy PTY into remote PTY.
        ws_out = self.root / "remote_winsize.txt"
        ws_src = (
            "import fcntl, signal, struct, sys, termios, time\n"
            "got = [False]\n"
            "signal.signal(signal.SIGWINCH, lambda *_: got.__setitem__(0, True))\n"
            "print('WS_READY', flush=True)\n"
            "dl = time.monotonic() + 4.0\n"
            "while time.monotonic() < dl and not got[0]:\n"
            "    time.sleep(0.02)\n"
            "r, c = struct.unpack('HHHH', fcntl.ioctl(0, termios.TIOCGWINSZ, b'\\x00'*8))[:2]\n"
            f"open({str(ws_out)!r}, 'w').write(f'{{r}}x{{c}}')\n"
            "sys.exit(0)\n"
        )
        m5, s5 = pty.openpty()
        try:
            fcntl.ioctl(s5, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
            ws_driver = self.root / "ws_driver.py"
            ws_driver.write_text(
                "import importlib.machinery, importlib.util, sys\n"
                f"ldr = importlib.machinery.SourceFileLoader('t3m', {str(SCRIPT)!r})\n"
                "sp = importlib.util.spec_from_loader('t3m', ldr)\n"
                "m = importlib.util.module_from_spec(sp)\n"
                "sys.modules['t3m'] = m\n"
                "ldr.exec_module(m)\n"
                f"rc = m.run_remote_ssh('gpu-box', {sys.executable!r}, ['-n'], m.Style(False), m.Translator('en'), script_source={ws_src!r})\n"
                "sys.exit(rc)\n",
                encoding="utf-8",
            )
            p_ws = subprocess.Popen(
                [sys.executable, str(ws_driver)],
                stdin=s5, stdout=s5, stderr=s5,
                env={**self.env, "T3_CLEAN_SSH_BIN": str(ssh_exec)},
                close_fds=True,
            )
            os.close(s5)
            s5 = -1
            buf5 = bytearray()
            dl5 = time.monotonic() + 5.0
            while time.monotonic() < dl5 and b"WS_READY" not in buf5:
                r5, _, _ = select.select([m5], [], [], 0.1)
                if r5:
                    try:
                        c5 = os.read(m5, 4096)
                    except OSError:
                        break
                    if not c5:
                        break
                    buf5.extend(c5)
            self.assertIn(b"WS_READY", buf5)
            fcntl.ioctl(m5, termios.TIOCSWINSZ, struct.pack("HHHH", 33, 117, 0, 0))
            p_ws.send_signal(signal.SIGWINCH)
            self.assertEqual(p_ws.wait(timeout=6), 0)
            self.assertEqual(ws_out.read_text(encoding="utf-8"), "33x117")
        finally:
            if s5 >= 0:
                os.close(s5)
            os.close(m5)

        # (11) WAIT_RUN SIGINT before RUN arrives reports 130 with unknown outcome (not 255).
        wait_run_stub = self.root / "ssh_wait_run_sigint"
        wait_run_stub.write_text(
            f"#!{sys.executable}\n"
            "import base64, hashlib, os, re, signal, sys, termios, time, tty\n"
            "cmd = sys.argv[-1]\n"
            "m = re.search(r'b64decode\\(\"([A-Za-z0-9+/=]+)\"\\)', cmd)\n"
            "s1 = base64.b64decode(m.group(1)).decode('ascii')\n"
            "n = re.search(r\"_t3_s1_n='([0-9a-f]{32})'\", s1).group(1)\n"
            "zl = int(re.search(r\"_t3_s1_zl=int\\('([0-9]+)'\\)\", s1).group(1))\n"
            "tok = lambda k: b'\\x1eT3' + hashlib.sha256((n + ':' + k).encode()).hexdigest()[:32].encode() + b'\\x1e'\n"
            "orig = termios.tcgetattr(0)\n"
            "tty.setraw(0, termios.TCSANOW)\n"
            "try:\n"
            " os.write(1, tok('ready_z'))\n"
            " got = 0\n"
            " while got < zl:\n"
            "  c = os.read(0, min(16384, zl - got))\n"
            "  if not c: sys.exit(87)\n"
            "  got += len(c)\n"
            " os.write(1, tok('loaded'))\n"
            " go = b''\n"
            " while len(go) < 17:\n"
            "  c = os.read(0, 17 - len(go))\n"
            "  if not c: sys.exit(87)\n"
            "  go += c\n"
            " os.kill(os.getppid(), signal.SIGINT)\n"
            " time.sleep(0.15)\n"
            " sys.exit(255)\n"
            "finally:\n"
            " termios.tcsetattr(0, termios.TCSANOW, orig)\n",
            encoding="utf-8",
        )
        wait_run_stub.chmod(0o755)
        wr_driver = self.root / "wr_driver.py"
        wr_driver.write_text(
            "import importlib.machinery, importlib.util, sys\n"
            f"ldr = importlib.machinery.SourceFileLoader('t3m', {str(SCRIPT)!r})\n"
            "sp = importlib.util.spec_from_loader('t3m', ldr)\n"
            "m = importlib.util.module_from_spec(sp)\n"
            "sys.modules['t3m'] = m\n"
            "ldr.exec_module(m)\n"
            f"rc = m.run_remote_ssh('gpu-box', {sys.executable!r}, ['-n'], m.Style(False), m.Translator('en'), script_source='print(1)\\n')\n"
            "sys.exit(rc)\n",
            encoding="utf-8",
        )
        rc_wr, caps_wr = run_pty(
            [sys.executable, str(wr_driver)],
            env={**self.env, "T3_CLEAN_SSH_BIN": str(wait_run_stub)},
            cols=96, rows=24, steps=[],
        )
        self.assertEqual(rc_wr, 130, strip_ansi("".join(caps_wr)))
        self.assertIn("outcome is unknown", strip_ansi("".join(caps_wr)).lower())

        # (12) stage1 termios restore failure on success path exits 87 and refuses to exec business code.
        rest_marker = self.root / "restore_fail_must_not_run.txt"
        rest_src = f"open({str(rest_marker)!r}, 'w').write('RAN')\n"
        launch_rf = mod._build_remote_ssh_launch("gpu-box", "python3", ["-n"], expect_pty=True, script_source=rest_src, idle_timeout=5)
        outer_rf = launch_rf.command[len("python3 -B -c '") : -1]
        rf_probe = (
            "import termios\n"
            "_orig_set = termios.tcsetattr\n"
            "_calls = [0]\n"
            "def _flaky_set(fd, when, attrs):\n"
            "    _calls[0] += 1\n"
            "    if _calls[0] >= 3:\n"
            "        raise termios.error('simulated restore failure')\n"
            "    return _orig_set(fd, when, attrs)\n"
            "termios.tcsetattr = _flaky_set\n"
            f"exec({outer_rf!r}, {{'__name__': '__main__'}})\n"
        )
        m6, s6 = pty.openpty()
        try:
            with subprocess.Popen([sys.executable, "-B", "-c", rf_probe], stdin=s6, stdout=s6, stderr=s6, close_fds=True) as p_rf:
                os.close(s6)
                s6 = -1
                assert launch_rf.z_wire is not None
                sc_rf = mod._TokenScanner([launch_rf.ready_z_token, launch_rf.ready_n_token])
                dl6 = time.monotonic() + 5.0
                got_rdy = None
                while time.monotonic() < dl6 and got_rdy is None:
                    r6, _, _ = select.select([m6], [], [], 0.1)
                    if r6:
                        _, got_rdy, _ = sc_rf.feed(os.read(m6, 4096))
                self.assertEqual(got_rdy, launch_rf.ready_z_token)
                wire_rf = launch_rf.z_wire
                off = 0
                while off < len(wire_rf):
                    off += os.write(m6, wire_rf[off : off + 512])
                sc_rf.set_targets([launch_rf.loaded_token])
                got_ld = None
                while time.monotonic() < dl6 and got_ld is None:
                    r6, _, _ = select.select([m6], [], [], 0.1)
                    if r6:
                        _, got_ld, _ = sc_rf.feed(os.read(m6, 4096))
                self.assertEqual(got_ld, launch_rf.loaded_token)
                os.write(m6, launch_rf.go_frame)
                self.assertEqual(p_rf.wait(timeout=5), mod.SSH_EXIT_HANDSHAKE)
            self.assertFalse(rest_marker.exists())
        finally:
            if s6 >= 0:
                os.close(s6)
            os.close(m6)

        # (13) Interrupting SEND_GO after writing only 16 of 17 bytes keeps go_sent=False and never executes remote code.
        go16_marker = self.root / "go16_must_not_run.txt"
        go16_src = f"open({str(go16_marker)!r}, 'w').write('RAN')\n"
        real_os_write = os.write
        wrote_go_part = [False]
        def _write_16_then_interrupt(fd, data):
            if fd > 2 and len(data) == 17 and bytes(data).startswith(b"G") and not wrote_go_part[0]:
                wrote_go_part[0] = True
                n = real_os_write(fd, bytes(data[:16]))
                os.kill(os.getpid(), signal.SIGINT)
                return n
            return real_os_write(fd, data)
        err_g16 = io.StringIO()
        with mock.patch.dict(os.environ, {"T3_CLEAN_SSH_BIN": str(ssh_exec)}), mock.patch.object(
            sys.stdin, "isatty", return_value=False
        ), mock.patch.object(sys.stdout, "isatty", return_value=False), mock.patch(
            "os.write", side_effect=_write_16_then_interrupt
        ), redirect_stderr(err_g16):
            rc_g16 = mod.run_remote_ssh(
                "gpu-box", sys.executable, ["-n"], mod.Style(False), mod.Translator("en"),
                script_source=go16_src, idle_timeout=2,
            )
        self.assertTrue(wrote_go_part[0])
        self.assertEqual(rc_g16, 130)
        self.assertIn("no cleanup was executed", err_g16.getvalue().lower())
        self.assertFalse(go16_marker.exists())

    def test_ssh_confirm_identity_two_deployments_and_posix_restore_fallback(self):
        # (1) Remote identity uses actual EUID (ignoring LOGNAME/USER) and falls back to numeric UID when passwd lookup fails.
        real_uid = os.geteuid()
        with mock.patch.dict(os.environ, {"LOGNAME": "spoofed_user", "USER": "spoofed_user"}, clear=False):
            r_user_ok, _ = mod._remote_identity()
        self.assertNotEqual(r_user_ok, "spoofed_user")
        with mock.patch("pwd.getpwuid", side_effect=KeyError(real_uid)):
            r_user_fb, _ = mod._remote_identity()
        self.assertEqual(r_user_fb, str(real_uid))

        # (2) Two independent T3 deployments under the same account: CLI and TUI confirmation screens distinguish each root & remote identity.
        dep_a = self.root / "deploy_alpha"
        dep_b = self.root / "deploy_beta"
        acps_a, ids_a = make_fixture(dep_a, del_sizes=(2048,))
        acps_b, ids_b = make_fixture(dep_b, del_sizes=(4096,))
        ssh_exec, _ = self._make_mock_ssh("ssh_dep", mode="exec")
        run_env = {**self.env, "T3_CLEAN_SSH_BIN": str(ssh_exec)}
        exp_user, exp_host = mod._remote_identity()
        exp_id = f"{exp_user}@{exp_host}"

        for dep, acp, uid in ((dep_a, acps_a[0], ids_a[0]), (dep_b, acps_b[0], ids_b[0])):
            rc_cli, caps_cli = run_pty(
                [sys.executable, str(SCRIPT), "--ssh", "gpu-box", "--remote-python", sys.executable, "--t3-home", str(dep), "--skip-lsof", "--apply", "--lang", "en"],
                env=run_env, cols=100, rows=26,
                steps=[(b"n\r", "Cancelled")],
            )
            self.assertEqual(rc_cli, 0)
            cli_txt = strip_ansi("".join(caps_cli))
            cli_joined = re.sub(r"[\r\n]+", "", cli_txt)
            self.assertIn(exp_id, cli_joined)
            self.assertIn(str(dep.resolve()), cli_joined)
            self.assertTrue((acp / "conversations" / f"{uid}.db").exists())

            rc_tui, caps_tui = run_pty(
                [sys.executable, str(SCRIPT), "--ssh", "gpu-box", "--remote-python", sys.executable, "--t3-home", str(dep), "--skip-lsof", "--lang", "en", "-i"],
                env=run_env, cols=100, rows=26,
                steps=[(b"\r", "Confirm Cleanup"), (b"n", None), (b"q", None)],
            )
            self.assertEqual(rc_tui, 0)
            confirm_txt = strip_ansi(caps_tui[1])
            # Rejoin wrapped box body lines to verify full identity and resolved root path without truncation.
            joined_box = "".join(
                line.strip().strip("│").strip()
                for line in confirm_txt.splitlines()
                if "│" in line
            )
            self.assertIn(exp_id, joined_box)
            self.assertIn(str(dep.resolve()), joined_box)
            self.assertBoxAligned(caps_tui[1], 100, "remote confirm box")
            self.assertTrue((acp / "conversations" / f"{uid}.db").exists())

        # (3) Confirm height budget: local 20-row (minimum) terminal shows >=4 items; narrow 74x22 remote terminal with long path keeps confirm/cancel visible.
        t_rows = self.root / "t_confirm_rows"
        make_fixture(t_rows, del_sizes=(1024, 1024, 1024, 1024, 1024))
        rc_loc20, caps_loc20 = run_pty(
            [sys.executable, str(SCRIPT), "--t3-home", str(t_rows), "--lang", "en", "-i"],
            env=self.env, cols=92, rows=20,
            steps=[(b"\r", "Confirm Cleanup"), (b"n", None), (b"q", None)],
        )
        self.assertEqual(rc_loc20, 0)
        loc20_txt = strip_ansi(caps_loc20[1])
        self.assertIn("Move to Trash · 5 session(s)", loc20_txt)
        self.assertIn("Cancel and go back", loc20_txt)
        self.assertGreaterEqual(loc20_txt.count("• 22222222"), 4, loc20_txt)

        long_dep = self.root / ("nested_" + "segment_" * 8) / "deploy_long"
        make_fixture(long_dep, del_sizes=(1024, 1024, 1024, 1024))
        rc_rem22, caps_rem22 = run_pty(
            [sys.executable, str(SCRIPT), "--ssh", "gpu-box", "--remote-python", sys.executable, "--t3-home", str(long_dep), "--lang", "en", "-i"],
            env=run_env, cols=74, rows=22,
            steps=[(b"\r", "Confirm Cleanup"), (b"n", None), (b"q", None)],
        )
        self.assertEqual(rc_rem22, 0)
        rem22_txt = strip_ansi(caps_rem22[1])
        self.assertIn("Move to Trash · 4 session(s)", rem22_txt)
        self.assertIn("Cancel and go back", rem22_txt)
        self.assertBoxAligned(caps_rem22[1], 74, "narrow remote long-path confirm")

        # (4) Both restore.sh scripts use POSIX #!/bin/sh + set -eu; summaries restore prefers custom sys.executable (with space & quote) and falls back to PATH python3.
        t_res = self.root / "t_posix_restore"
        u_orph = "44444444-4444-4444-4444-000000000001"
        acps_r, del_r = make_fixture(t_res, del_sizes=(2048,), orphan_ids=(u_orph,))
        acp_r = acps_r[0]
        jpb = acp_r / mod.JETBOX_SUMMARIES_FILENAME
        jpb.write_bytes(self._pb_summary_entry(u_orph, b"\x0a\x05hello"))

        custom_py_dir = self.root / "py dir 'quoted'"
        custom_py_dir.mkdir()
        custom_py = custom_py_dir / "python3-custom"
        marker = self.root / "custom_py_used.txt"
        custom_py.write_text(
            "#!/bin/sh\n"
            f"echo used > {shlex.quote(str(marker))}\n"
            f"exec {shlex.quote(sys.executable)} \"$@\"\n",
            encoding="utf-8",
        )
        custom_py.chmod(0o755)

        with mock.patch.object(sys, "executable", str(custom_py)):
            out_a = io.StringIO()
            with redirect_stdout(out_a):
                rc_a = mod.main(["--t3-home", str(t_res), "--apply", "-y", "--prune-summaries", "--skip-lsof", "--no-color", "--lang", "en"])
        self.assertEqual(rc_a, 0, out_a.getvalue())

        session_bundles = sorted(p for p in self.trash_dir.iterdir() if p.name.startswith("t3-session-cleaner-") and "summaries-backup" not in p.name)
        summary_backups = sorted(p for p in self.trash_dir.iterdir() if p.name.startswith("t3-session-cleaner-summaries-backup-"))
        self.assertEqual(len(session_bundles), 1)
        self.assertEqual(len(summary_backups), 1)

        sess_rsh = session_bundles[0] / "restore.sh"
        sum_rsh = summary_backups[0] / "restore.sh"
        for rsh in (sess_rsh, sum_rsh):
            txt = rsh.read_text(encoding="utf-8")
            self.assertTrue(txt.startswith("#!/bin/sh\n"), f"{rsh.name} must start with #!/bin/sh")
            self.assertIn("set -eu\n", txt)
            self.assertNotIn("pipefail", txt)

        def _sum_ids() -> set:
            conn = sqlite3.connect(acp_r / "conversation_summaries.db")
            try:
                return {r[0] for r in conn.execute("SELECT conversation_id FROM conversation_summaries").fetchall()}
            finally:
                conn.close()

        # First run uses the preferred custom Python with space & quote in path.
        r1 = subprocess.run(["/bin/sh", str(sum_rsh)], env=self.env, capture_output=True, text=True, check=False)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertTrue(marker.exists(), "preferred Python was not invoked")
        self.assertIn(u_orph, _sum_ids())
        self.assertIn(b"hello", jpb.read_bytes())

        # Remove the preferred Python and re-prune; restore.sh must fall back to PATH python3 and succeed.
        custom_py.unlink()
        marker.unlink()
        conn = sqlite3.connect(acp_r / "conversation_summaries.db")
        try:
            conn.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?", (u_orph,))
            conn.commit()
        finally:
            conn.close()
        jpb.write_bytes(b"")
        r2 = subprocess.run(["/bin/sh", str(sum_rsh)], env=self.env, capture_output=True, text=True, check=False)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertFalse(marker.exists())
        self.assertIn(u_orph, _sum_ids())
        self.assertIn(b"hello", jpb.read_bytes())

        # Session bundle restore works under /bin/sh too.
        r3 = subprocess.run(["/bin/sh", str(sess_rsh)], env=self.env, capture_output=True, text=True, check=False)
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertTrue((acp_r / "conversations" / f"{del_r[0]}.db").exists())

    def test_summaries_backup_failure_preserves_original_error_and_ctrl_c_stops_next_profile(self):
        t = self.root / "t_bak_exc"
        u_orph = "66666666-6666-6666-6666-000000000001"
        acps, _ = make_fixture(t, del_sizes=(), orphan_ids=(u_orph,), multi_profile=True)
        self.assertEqual(len(acps), 2)

        def _ids(acp: Path) -> set:
            conn = sqlite3.connect(acp / "conversation_summaries.db")
            try:
                return {r[0] for r in conn.execute("SELECT conversation_id FROM conversation_summaries").fetchall()}
            finally:
                conn.close()

        # Ordinary trash failure propagates the original OSError rather than NameError and cleans staging.
        with mock.patch.object(mod, "send_bundle_to_trash", side_effect=OSError("mock trash rejected")):
            with self.assertRaisesRegex(OSError, "mock trash rejected"):
                mod.backup_summaries_to_trash(acps[0], multi_profile=True, tr=mod.Translator("en"))
        self.assertFalse((acps[0].parent / ".t3-clean-staging").exists())
        self.assertIn(u_orph, _ids(acps[0]))

        # KeyboardInterrupt during first profile backup returns 130, stops before second profile, and leaves both DBs intact.
        backup_calls = 0

        def _interrupt_first(*a, **kw):
            nonlocal backup_calls
            backup_calls += 1
            raise KeyboardInterrupt()

        with mock.patch.object(mod, "send_bundle_to_trash", side_effect=_interrupt_first):
            out = mod._run_cleanup(
                t, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en")
            )
        self.assertEqual(out.exit_code, 130, out.stderr_lines)
        self.assertEqual(backup_calls, 1)
        for acp in acps:
            self.assertIn(u_orph, _ids(acp))
            self.assertFalse((acp.parent / ".t3-clean-staging").exists())

    def test_multiprofile_subsequent_profile_reverify_and_contract_abort(self):
        # Two profiles each hold an eligible deleted session; opening profile 2's file during profile 1's trash blocks profile 2.
        t = self.root / "t_mp_rev"
        acps, del_ids = make_fixture(t, del_sizes=(2048,), multi_profile=True)
        u1 = del_ids[0]
        u2 = "22222222-2222-2222-2222-000000000002"
        old_ts = time.time() - 72 * 3600

        conn = sqlite3.connect(t / "userdata" / "statev2.sqlite")
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            ("t-del-p2", "Deleted P2", "antigravity", "antigravity", None, iso_utc_ago(72.0)),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            ("t-del-p2", "antigravity", f"native-thread:{u2}", json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": u2}})),
        )
        conn.commit()
        conn.close()

        p1_db = acps[0] / "conversations" / f"{u1}.db"
        p2_db = acps[1] / "conversations" / f"{u2}.db"
        p2_db.write_bytes(b"D" * 2048)
        os.utime(p2_db, (old_ts, old_ts))
        sconn2 = sqlite3.connect(acps[1] / "conversation_summaries.db")
        sconn2.execute("INSERT INTO conversation_summaries VALUES (?,?,?,?,?)", (u2, "Del P2", 3, "2026-11-20", ""))
        sconn2.commit()
        sconn2.close()

        sig_hit = self.root / "p1_trash_started"
        sig_ack = self.root / "p2_holder_ready"
        sync_trash = self.root / "bin" / "sync_trash"
        sync_trash.write_text(
            f"#!{sys.executable}\n"
            "import os, shutil, sys, time\n"
            f"dst = {str(self.trash_dir)!r}\n"
            f"hit = {str(sig_hit)!r}\n"
            f"ack = {str(sig_ack)!r}\n"
            "os.makedirs(dst, exist_ok=True)\n"
            "for p in sys.argv[1:]:\n"
            "    if p.startswith('-'):\n"
            "        continue\n"
            "    shutil.move(p, os.path.join(dst, os.path.basename(p)))\n"
            "if not os.path.exists(hit):\n"
            "    open(hit, 'w').close()\n"
            "    deadline = time.time() + 10.0\n"
            "    while not os.path.exists(ack) and time.time() < deadline:\n"
            "        time.sleep(0.02)\n",
            encoding="utf-8",
        )
        sync_trash.chmod(0o755)

        holder_stop = self.root / "p2_holder_stop"
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import os, sys, time\n"
                "hit, ack, stop, target = sys.argv[1:5]\n"
                "deadline = time.time() + 15.0\n"
                "while not os.path.exists(hit) and not os.path.exists(stop) and time.time() < deadline:\n"
                "    time.sleep(0.02)\n"
                "if os.path.exists(stop):\n"
                "    sys.exit(0)\n"
                "f = open(target, 'rb')\n"
                "open(ack, 'w').close()\n"
                "while not os.path.exists(stop) and time.time() < deadline:\n"
                "    time.sleep(0.05)\n"
                "f.close()\n",
                str(sig_hit),
                str(sig_ack),
                str(holder_stop),
                str(p2_db),
            ]
        )
        try:
            res = subprocess.run(
                [str(SCRIPT), "--t3-home", str(t), "--apply", "-y", "--prune-summaries", "--lang", "en"],
                env={**self.env, "T3_CLEAN_TRASH_BIN": str(sync_trash)},
                capture_output=True,
                text=True,
                check=False,
            )
        finally:
            holder_stop.write_text("stop")
            try:
                holder.wait(timeout=3)
            except subprocess.TimeoutExpired:
                holder.kill()
                holder.wait()

        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertFalse(p1_db.exists())
        self.assertTrue(p2_db.exists(), "profile 2 session opened during profile 1 trash must remain intact")
        self.assertIn("Blocked by live re-check", res.stdout)
        self.assertIn("open by process", res.stdout)
        self.assertIn("moved 1 session(s) (2.0 KB) to Trash", res.stdout)
        c1 = sqlite3.connect(acps[0] / "conversation_summaries.db")
        c2 = sqlite3.connect(acps[1] / "conversation_summaries.db")
        try:
            ids1 = {r[0] for r in c1.execute("SELECT conversation_id FROM conversation_summaries").fetchall()}
            ids2 = {r[0] for r in c2.execute("SELECT conversation_id FROM conversation_summaries").fetchall()}
        finally:
            c1.close()
            c2.close()
        self.assertNotIn(u1, ids1)
        self.assertIn(u2, ids2, "profile 2 summary row must remain when its file was kept")

        # Unchanged multi-profile cleanup moves both profiles cleanly.
        t_ok = self.root / "t_mp_ok"
        acps_ok, del_ok = make_fixture(t_ok, del_sizes=(2048,), multi_profile=True)
        conn_ok = sqlite3.connect(t_ok / "userdata" / "statev2.sqlite")
        conn_ok.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            ("t-del-p2", "Deleted P2", "antigravity", "antigravity", None, iso_utc_ago(72.0)),
        )
        conn_ok.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            ("t-del-p2", "antigravity", f"native-thread:{u2}", json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": u2}})),
        )
        conn_ok.commit()
        conn_ok.close()
        p2_ok = acps_ok[1] / "conversations" / f"{u2}.db"
        p2_ok.write_bytes(b"D" * 2048)
        os.utime(p2_ok, (old_ts, old_ts))
        res_ok = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t_ok), "--apply", "-y", "--skip-lsof", "--lang", "en"],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_ok.returncode, 0, res_ok.stdout + res_ok.stderr)
        self.assertFalse((acps_ok[0] / "conversations" / f"{del_ok[0]}.db").exists())
        self.assertFalse(p2_ok.exists())
        self.assertIn("moved 2 session(s) (4.0 KB) to Trash", res_ok.stdout)

        # ContractError during second profile re-check aborts subsequent writes with exit 2 while preserving profile 1 result.
        t_ce = self.root / "t_mp_ce"
        acps_ce, del_ce = make_fixture(t_ce, del_sizes=(2048,), multi_profile=True)
        conn_ce = sqlite3.connect(t_ce / "userdata" / "statev2.sqlite")
        conn_ce.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            ("t-del-p2", "Deleted P2", "antigravity", "antigravity", None, iso_utc_ago(72.0)),
        )
        conn_ce.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            ("t-del-p2", "antigravity", f"native-thread:{u2}", json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": u2}})),
        )
        conn_ce.commit()
        conn_ce.close()
        p2_ce = acps_ce[1] / "conversations" / f"{u2}.db"
        p2_ce.write_bytes(b"D" * 2048)
        os.utime(p2_ce, (old_ts, old_ts))

        _, reps_ce = mod.build_plan(t_ce, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen_ce = [s for rep in reps_ce for s in rep.sessions if s.selected]
        self.assertEqual(len(chosen_ce), 2)

        orig_trash_bundle = mod.trash_profile_bundle

        def _break_contract_after_p1(acp_dir, sessions, tr, **kw):
            name = orig_trash_bundle(acp_dir, sessions, tr, **kw)
            (t_ce / "userdata" / "statev3.sqlite").write_bytes(b"")
            return name

        with mock.patch.object(mod, "trash_profile_bundle", side_effect=_break_contract_after_p1):
            out_ce = mod._run_cleanup(
                t_ce, chosen_ce, prune_summaries=False, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en")
            )
        self.assertEqual(out_ce.exit_code, 2)
        self.assertEqual(out_ce.cleaned_count, 1)
        self.assertFalse((acps_ce[0] / "conversations" / f"{del_ce[0]}.db").exists())
        self.assertTrue(p2_ce.exists())
        self.assertTrue(any("Moved bundle to Trash" in ln for ln in out_ce.stdout_lines))
        self.assertTrue(any("statev3.sqlite" in ln for ln in out_ce.stderr_lines))

    def test_staging_uncheckable_blocks_index_prune_and_symlink_bundle_creation(self):
        orphans = ("33333333-3333-3333-3333-000000000001",)

        def _summary_ids(acp: Path) -> set:
            c = sqlite3.connect(acp / "conversation_summaries.db")
            try:
                return {r[0] for r in c.execute("SELECT conversation_id FROM conversation_summaries").fetchall()}
            finally:
                c.close()

        # (1) PermissionError while listing profile 0's .t3-clean-staging blocks profile 0 index prune while profile 1 succeeds.
        t_perm = self.root / "t_stg_perm"
        acps_p, _ = make_fixture(t_perm, del_sizes=(), orphan_ids=orphans, multi_profile=True)
        stg_p0 = acps_p[0].parent / ".t3-clean-staging"
        stg_p0.mkdir()
        (stg_p0 / "hidden-leftover").mkdir()

        orig_iterdir = Path.iterdir

        def _deny_p0_staging(p: Path):
            if p == stg_p0:
                raise PermissionError("simulated unreadable staging dir")
            return orig_iterdir(p)

        with mock.patch.object(Path, "iterdir", autospec=True, side_effect=_deny_p0_staging):
            _, reps_p = mod.build_plan(t_perm, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
            self.assertIsNotNone(reps_p[0].staging_error)
            self.assertIsNone(reps_p[1].staging_error)
            self.assertEqual(mod.estimate_pruned_summaries(reps_p, []), 1)
            out_p = mod._run_cleanup(
                t_perm, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en")
            )
        self.assertEqual(out_p.exit_code, 0)
        self.assertIn(orphans[0], _summary_ids(acps_p[0]), "unreadable staging dir must block index prune")
        self.assertNotIn(orphans[0], _summary_ids(acps_p[1]), "healthy profile must still prune normally")
        self.assertTrue(any("cannot inspect staging directory" in ln.lower() for ln in out_p.stdout_lines))

        # (2) Same-UID symlink .t3-clean-staging blocks index prune AND refuses bundle creation without touching link target.
        t_sym = self.root / "t_stg_sym"
        acps_s, del_s = make_fixture(t_sym, del_sizes=(2048,), orphan_ids=orphans)
        ext_target = self.root / "ext_staging_target"
        ext_target.mkdir()
        (ext_target / "sentinel.txt").write_text("untouched", encoding="utf-8")
        (acps_s[0].parent / ".t3-clean-staging").symlink_to(ext_target)

        r_prune = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t_sym), "--apply", "-y", "--prune-summaries", "--skip-lsof", "--lang", "en"],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        # File cleanup hits symlink staging dir and fails closed (exit 2), preserving session, index, and symlink target.
        self.assertEqual(r_prune.returncode, 2, r_prune.stdout + r_prune.stderr)
        self.assertTrue((acps_s[0] / "conversations" / f"{del_s[0]}.db").exists())
        self.assertIn(orphans[0], _summary_ids(acps_s[0]))
        self.assertEqual([p.name for p in ext_target.iterdir()], ["sentinel.txt"])

        # Index-only apply with symlink .t3-clean-staging warns and preserves index without touching symlink target.
        (acps_s[0] / "conversations" / f"{del_s[0]}.db").unlink()
        r_idx = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t_sym), "--apply", "-y", "--prune-summaries", "--skip-lsof", "--lang", "en"],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(r_idx.returncode, 0, r_idx.stdout + r_idx.stderr)
        self.assertIn(orphans[0], _summary_ids(acps_s[0]))
        self.assertIn("cannot inspect staging directory", r_idx.stdout.lower())
        self.assertEqual([p.name for p in ext_target.iterdir()], ["sentinel.txt"])

        # Non-directory regular file at .t3-clean-staging is also rejected cleanly.
        (acps_s[0].parent / ".t3-clean-staging").unlink()
        (acps_s[0].parent / ".t3-clean-staging").write_text("not-a-dir", encoding="utf-8")
        with self.assertRaises(mod.ContractError):
            mod.create_staging_bundle(acps_s[0], "test-bundle")

    def test_ssh_remote_python_allows_at_sign_and_rejects_shell_metachars(self):
        homebrew_like = "/opt/homebrew/opt/python@3.15/bin/python3.15"
        self.assertEqual(mod._validate_remote_python(homebrew_like), homebrew_like)

        parser = mod.build_arg_parser()
        target, py, fwd = mod._strip_ssh_argv(
            ["--ssh", "gpu-box", "--remote-python", homebrew_like, "-n", "--lang", "en"], parser
        )
        self.assertEqual((target, py), ("gpu-box", homebrew_like))
        self.assertIn("-n", fwd)

        # End-to-end mock SSH execution using a synthetic interpreter path containing '@'.
        at_bin_dir = self.root / "python@3.15" / "bin"
        at_bin_dir.mkdir(parents=True)
        at_py = at_bin_dir / "python3.15"
        at_py.symlink_to(sys.executable)

        t = self.root / "t_ssh_at"
        make_fixture(t, del_sizes=(1024,))
        ssh_exec, _ = self._make_mock_ssh("ssh_exec_at", mode="exec")
        res = subprocess.run(
            [sys.executable, str(SCRIPT), "--ssh", "gpu-box", "--remote-python", str(at_py), "--t3-home", str(t), "-n", "--lang", "en"],
            env={**self.env, "T3_CLEAN_SSH_BIN": str(ssh_exec)},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("[SSH: gpu-box · ", res.stdout)

        # Leading '-', spaces, quotes, newlines, and shell metacharacters remain rejected.
        for bad_py in ("-python@3", "/opt/python@3.15/bin/py 3", "py@3'x", 'py@3"x', "py@3;id", "py@3\n"):
            with self.assertRaises(ValueError, msg=bad_py):
                mod._validate_remote_python(bad_py)

    def test_run_pty_drains_delayed_large_output_and_kills_hung_child(self):
        # Delayed first output (>0.6s) followed by >16 KiB output must complete cleanly without SIGKILL.
        payload_len = 16384
        rc, caps = run_pty(
            [
                sys.executable,
                "-c",
                f"import sys, time; time.sleep(0.75); sys.stdout.write('A' * {payload_len} + '\\nEND_MARKER\\n'); sys.stdout.flush()",
            ],
            env=self.env,
            steps=(),
        )
        self.assertEqual(rc, 0)
        joined = "".join(caps)
        self.assertIn("END_MARKER", joined)
        self.assertGreaterEqual(joined.count("A"), payload_len)

        # Truly hung child must be killed and reaped within the bounded timeout.
        t0 = time.monotonic()
        rc_hung, _ = run_pty(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            env=self.env,
            steps=(),
            exit_timeout=0.4,
        )
        elapsed = time.monotonic() - t0
        self.assertNotEqual(rc_hung, 0)
        self.assertLess(elapsed, 2.5)

    def test_unreadable_summary_index_blocks_unknown_and_avoids_clean_report(self):
        t = self.root / "t_bad_idx"
        acps, del_ids = make_fixture(t, del_sizes=(2048,), multi_profile=True)
        u_act = "11111111-1111-1111-1111-111111111111"
        u_sub_only_idx = "11111111-1111-1111-1111-333333333333"
        u_unk_p1 = "99999999-9999-9999-9999-000000000001"
        old_ts = time.time() - 72 * 3600

        # Profile 0: active subagent linked ONLY via conversation_summaries.db parent_conversation_id.
        sub_db = acps[0] / "conversations" / f"{u_sub_only_idx}.db"
        sub_db.write_bytes(b"S" * 1024)
        os.utime(sub_db, (old_ts, old_ts))
        sconn0 = sqlite3.connect(acps[0] / "conversation_summaries.db")
        sconn0.execute(
            "INSERT INTO conversation_summaries VALUES (?,?,?,?,?)",
            (u_sub_only_idx, "Idx-only subagent", 4, "2026-11-25", u_act),
        )
        sconn0.commit()
        sconn0.close()

        # Profile 1: healthy index + genuine UNKNOWN session past cooldown.
        unk_p1_db = acps[1] / "conversations" / f"{u_unk_p1}.db"
        unk_p1_db.write_bytes(b"U" * 1024)
        os.utime(unk_p1_db, (old_ts, old_ts))

        # Healthy index protects u_sub_only_idx as ACTIVE.
        _, reps_ok = mod.build_plan(t, include_superseded=False, include_unknown=True, min_age_hours=24, skip_lsof=True)
        by_id_p0 = {s.uuid: s for s in reps_ok[0].sessions}
        self.assertEqual(by_id_p0[u_sub_only_idx].category, "ACTIVE")

        # Corrupt Profile 0's conversation_summaries.db: preview still works, warns instead of reporting clean,
        # blocks UNKNOWN in Profile 0 (CLI + TUI custom), while DELETED in Profile 0 and UNKNOWN in Profile 1 proceed.
        for suf in mod.SQLITE_SIDECAR_SUFFIXES:
            p = acps[0] / f"conversation_summaries{suf}"
            if p.exists():
                p.unlink()
        (acps[0] / "conversation_summaries.db").write_bytes(b"not a valid sqlite database")

        r_dry = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t), "-n", "--include-unknown", "--skip-lsof", "--lang", "en"],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(r_dry.returncode, 0, r_dry.stdout + r_dry.stderr)
        self.assertIn("Index read failed", r_dry.stdout)
        p0_section = r_dry.stdout.split("Antigravity · cccc3333")[0]
        self.assertNotIn("Stale index: clean", p0_section)

        _, reps_bad = mod.build_plan(t, include_superseded=False, include_unknown=True, min_age_hours=24, skip_lsof=True)
        self.assertIsNotNone(reps_bad[0].index.summaries_read_error)
        self.assertIsNone(reps_bad[1].index.summaries_read_error)
        bad_p0 = {s.uuid: s for s in reps_bad[0].sessions}
        bad_p1 = {s.uuid: s for s in reps_bad[1].sessions}
        self.assertEqual(bad_p0[u_sub_only_idx].category, "UNKNOWN")
        self.assertFalse(bad_p0[u_sub_only_idx].selected)
        self.assertFalse(bad_p0[u_sub_only_idx].selectable_in_tui)
        self.assertTrue(bad_p0[del_ids[0]].selected)
        self.assertTrue(bad_p1[u_unk_p1].selected)
        self.assertTrue(bad_p1[u_unk_p1].selectable_in_tui)

        # TUI home card shows read error (not Clean), and custom selector refuses toggling Profile 0's UNKNOWN row.
        rc_tui, caps_tui = run_pty(
            [str(SCRIPT), "--t3-home", str(t), "--skip-lsof", "--lang", "en", "-i"],
            env=self.env,
            cols=100,
            rows=26,
            steps=[(b"j\r", "Select Sessions"), (b"n", None), (b"q", None), (b"q", None)],
        )
        self.assertEqual(rc_tui, 0)
        home_txt = strip_ansi(caps_tui[0])
        self.assertIn("Index read failed", home_txt)
        sel_txt = strip_ansi(caps_tui[1])
        self.assertIn("Index unread", sel_txt)

        # CLI --apply -y --include-unknown cleans Profile 0's DELETED and Profile 1's UNKNOWN, keeping Profile 0's UNKNOWN.
        r_apply = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t), "--apply", "-y", "--include-unknown", "--skip-lsof", "--lang", "en"],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(r_apply.returncode, 0, r_apply.stdout + r_apply.stderr)
        self.assertFalse((acps[0] / "conversations" / f"{del_ids[0]}.db").exists())
        self.assertFalse(unk_p1_db.exists())
        self.assertTrue(sub_db.exists(), "UNKNOWN session in profile with unreadable index must remain intact")

        # TOCTOU: preview with healthy DB selects UNKNOWN, then DB corrupts before reverify -> blocked.
        t_rev = self.root / "t_bad_idx_rev"
        acps_r, _ = make_fixture(t_rev, del_sizes=())
        u_unk_r = "99999999-9999-9999-9999-000000000002"
        unk_r = acps_r[0] / "conversations" / f"{u_unk_r}.db"
        unk_r.write_bytes(b"U" * 1024)
        os.utime(unk_r, (old_ts, old_ts))
        _, reps_r = mod.build_plan(t_rev, include_superseded=False, include_unknown=True, min_age_hours=24, skip_lsof=True)
        chosen_r = [s for s in reps_r[0].sessions if s.uuid == u_unk_r]
        self.assertEqual(len(chosen_r), 1)
        self.assertTrue(chosen_r[0].selected)

        for suf in mod.SQLITE_SIDECAR_SUFFIXES:
            p = acps_r[0] / f"conversation_summaries{suf}"
            if p.exists():
                p.unlink()
        (acps_r[0] / "conversation_summaries.db").write_bytes(b"corrupted")
        approved_r, blocked_r = mod.reverify_before_execute(t_rev, mod.Translator("en"), chosen_r, skip_lsof=True)
        self.assertEqual(approved_r, [])
        self.assertEqual(len(blocked_r), 1)
        self.assertIn("index unreadable", blocked_r[0][1].lower())

        # Restoring subagent JSON protects u_sub_only_idx even while conversation_summaries.db stays corrupted.
        sub_meta = acps[0] / "brain" / u_act / ".system_generated" / "subagents"
        sub_meta.mkdir(parents=True, exist_ok=True)
        (sub_meta / f"{u_sub_only_idx}.json").write_text(json.dumps({"conversationId": u_sub_only_idx}))
        _, reps_json = mod.build_plan(t, include_superseded=False, include_unknown=True, min_age_hours=24, skip_lsof=True)
        self.assertEqual({s.uuid: s.category for s in reps_json[0].sessions}[u_sub_only_idx], "ACTIVE")

    def test_ssh_apply_yes_prints_remote_identity_and_root_non_tty(self):
        dep_a = self.root / "ssh_yes_alpha"
        dep_b = self.root / "ssh_yes_beta"
        acps_a, ids_a = make_fixture(dep_a, del_sizes=(1024,))
        acps_b, ids_b = make_fixture(dep_b, del_sizes=(2048,))
        ssh_exec, _ = self._make_mock_ssh("ssh_yes_exec", mode="exec")
        run_env = {**self.env, "T3_CLEAN_SSH_BIN": str(ssh_exec)}
        exp_user, exp_host = mod._remote_identity()
        exp_id = f"{exp_user}@{exp_host}"

        # Non-TTY remote --apply -y executes without waiting for input and prints live account + resolved root.
        for dep, acp, uid in ((dep_a, acps_a[0], ids_a[0]), (dep_b, acps_b[0], ids_b[0])):
            res = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT),
                    "--ssh",
                    "gpu-box",
                    "--remote-python",
                    sys.executable,
                    "--t3-home",
                    str(dep),
                    "--apply",
                    "-y",
                    "--skip-lsof",
                    "--lang",
                    "en",
                ],
                env=run_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertFalse((acp / "conversations" / f"{uid}.db").exists())
            self.assertEqual(res.stdout.count(f"Remote account: {exp_id}"), 1, res.stdout)
            self.assertEqual(res.stdout.count(f"T3 data root: {dep.resolve()}"), 1, res.stdout)

        # Remote --apply -y with nothing to clean does not emit write identity banner.
        res_empty = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--ssh",
                "gpu-box",
                "--remote-python",
                sys.executable,
                "--t3-home",
                str(dep_a),
                "--apply",
                "-y",
                "--skip-lsof",
                "--lang",
                "en",
            ],
            env=run_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_empty.returncode, 0, res_empty.stdout + res_empty.stderr)
        self.assertNotIn("Remote account:", res_empty.stdout)
        self.assertNotIn("T3 data root:", res_empty.stdout)

        # Local --apply -y and remote -n dry-run keep original output without remote write identity lines.
        t_loc = self.root / "ssh_yes_local"
        make_fixture(t_loc, del_sizes=(1024,))
        res_loc = subprocess.run(
            [sys.executable, str(SCRIPT), "--t3-home", str(t_loc), "--apply", "-y", "--skip-lsof", "--lang", "en"],
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_loc.returncode, 0, res_loc.stdout + res_loc.stderr)
        self.assertNotIn("Remote account:", res_loc.stdout)
        self.assertNotIn("T3 data root:", res_loc.stdout)

        res_dry = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--ssh",
                "gpu-box",
                "--remote-python",
                sys.executable,
                "--t3-home",
                str(dep_a),
                "-n",
                "--skip-lsof",
                "--lang",
                "en",
            ],
            env=run_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_dry.returncode, 0, res_dry.stdout + res_dry.stderr)
        self.assertNotIn("Remote account:", res_dry.stdout)
        self.assertNotIn("T3 data root:", res_dry.stdout)

        # Interactive remote --apply prints identity exactly once (no duplicate).
        t_int = self.root / "ssh_yes_interactive"
        make_fixture(t_int, del_sizes=(1024,))
        rc_int, caps_int = run_pty(
            [
                sys.executable,
                str(SCRIPT),
                "--ssh",
                "gpu-box",
                "--remote-python",
                sys.executable,
                "--t3-home",
                str(t_int),
                "--apply",
                "--skip-lsof",
                "--lang",
                "en",
            ],
            env=run_env,
            cols=100,
            rows=26,
            steps=[(b"n\r", "Cancelled")],
        )
        self.assertEqual(rc_int, 0)
        int_txt = strip_ansi("".join(caps_int))
        self.assertEqual(int_txt.count(f"Remote account: {exp_id}"), 1, int_txt)
        self.assertEqual(int_txt.count(f"T3 data root: {t_int.resolve()}"), 1, int_txt)

    def test_focused_rechecks_keep_global_guards(self):
        t = self.root / "focused"
        uid = "33333333-3333-3333-3333-000000000001"
        acps, _ = make_fixture(t, del_sizes=(24,), orphan_ids=(uid,), multi_profile=True)
        first, second = acps
        _, reports = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen = [s for s in reports[0].sessions if s.selected]
        tr = mod.Translator("en")
        seen_probes = []

        def fake_probes(_db, *, mode, profile_inodes, check_procs=False, **_kw):
            seen_probes.append((mode, list(profile_inodes.keys())))
            per_p = {acp: (set(), False, None) for acp in profile_inodes}
            procs = {acp.parent: (False, None) for acp in profile_inodes} if check_procs else {}
            return False, None, per_p, procs

        with mock.patch.object(mod, "inspect_plan_probes", side_effect=fake_probes):
            approved, _ = mod.reverify_before_execute(t, tr, chosen, skip_lsof=False)
            self.assertEqual(approved, chosen)
            self.assertEqual(seen_probes, [("reverify", [first])])
            seen_probes.clear()
            out = mod._run_cleanup(t, [], prune_summaries=True, skip_lsof=False, st=mod.Style(False), tr=tr)
            self.assertEqual(out.pruned_rows, 2, out.stderr_lines)
            self.assertEqual(
                seen_probes,
                [("index", [first, second]), ("index", [first]), ("index", [second]), ("index", [second])],
            )

        # Only the other profile has a live descendant. Losing it must trip the global breaker.
        for acp in acps:
            (acp / "conversations" / "11111111-1111-1111-1111-111111111111.db").unlink()
        child = "11111111-1111-1111-1111-222222222222"
        (second / "conversations" / f"{child}.db").write_bytes(b"child")
        conn = sqlite3.connect(second / "conversation_summaries.db")
        try:
            conn.execute("INSERT INTO conversation_summaries VALUES (?, '', 1, '', ?)",
                         (child, "11111111-1111-1111-1111-111111111111"))
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(mod.reverify_before_execute(t, tr, chosen, skip_lsof=True)[0], chosen)
        with mock.patch.object(mod, "inspect_owner_mismatch", side_effect=lambda db, path, **_kw: "wrong uid" if path == second else None):
            with self.assertRaises(mod.OwnerMismatchError):
                mod.reverify_before_execute(t, tr, chosen, skip_lsof=True)
        (second / "conversations" / f"{child}.db").unlink()
        with self.assertRaisesRegex(mod.ContractError, "circuit breaker"):
            mod.reverify_before_execute(t, tr, chosen, skip_lsof=True)

    def test_darwin_index_handle_pid_groups(self):
        uid = "33333333-3333-3333-3333-000000000001"
        db = "conversation_summaries.db"
        files = (db, db + "-wal", db + "-shm", mod.JETBOX_SUMMARIES_FILENAME)
        prefix = "/data/"
        specs = {self.root: (prefix, set(), {})}
        own = f"p{os.getpid()}\nf3\nn/data/conversations/{uid}.db\n" + "".join(f"f4\nn/data/{f}\n" for f in files)
        for other in ("", *files):
            text = own + (f"p{os.getpid() + 1}\nf5\nn/data/conversations/{uid}.db\nf6\nn/data/{other}\n" if other else "")
            _, parsed = mod._darwin_parse_lsof_batch(
                text,
                owner_canon=None,
                owner_ident=None,
                check_owner_open=False,
                profile_specs=specs,
                need_summaries=True,
                need_session_handles=True,
            )
            self.assertEqual(parsed[self.root], ({uid} if other else set(), bool(other)), other)

    def test_index_wal_checkpoint(self):
        uid = "33333333-3333-3333-3333-000000000001"
        for held in (False, True):
            with self.subTest(reader=held):
                t = self.root / f"checkpoint_{held}"
                acps, _ = make_fixture(t, del_sizes=(), orphan_ids=(uid,))
                db = acps[0] / "conversation_summaries.db"
                query = "SELECT count(*) FROM conversation_summaries WHERE conversation_id=?"
                if held:
                    reader = sqlite3.connect(db)
                    self.addCleanup(reader.close)
                    reader.execute("BEGIN")
                    self.assertEqual(reader.execute(query, (uid,)).fetchone(), (1,))
                out = mod._run_cleanup(t, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en"))
                self.assertEqual((out.exit_code, out.pruned_rows), (0, 1), out.stderr_lines)
                if not held:
                    main = sqlite3.connect(db.as_uri() + "?immutable=1", uri=True)
                    try:
                        self.assertEqual(main.execute(query, (uid,)).fetchone(), (0,))
                    finally:
                        main.close()
                else:
                    self.assertEqual(reader.execute(query, (uid,)).fetchone(), (1,))
                    reader.close()
                self.assertNotIn(uid, mod.read_summary_index(acps[0])[1])

    def test_index_backup_data_version(self):
        uid = "33333333-3333-3333-3333-000000000001"
        t = self.root / "idx_version"
        acps, _ = make_fixture(t, del_sizes=(), orphan_ids=(uid,))
        acp = acps[0]
        db = acp / "conversation_summaries.db"
        pb = acp / mod.JETBOX_SUMMARIES_FILENAME
        original = self._pb_summary_entry(uid, b"old")
        pb.write_bytes(original)
        backup = mod.backup_summaries_to_trash

        def update_after_backup(*args, **kwargs):
            name = backup(*args, **kwargs)
            conn = sqlite3.connect(db)
            try:
                conn.execute("UPDATE conversation_summaries SET title='new', step_count=7 WHERE conversation_id=?", (uid,))
                conn.commit()
            finally:
                conn.close()
            return name

        with mock.patch.object(mod, "backup_summaries_to_trash", side_effect=update_after_backup):
            with self.assertRaises(mod.SummariesPruneError) as ctx:
                mod.prune_summaries_db(acp, [uid], cleaned_ids={uid})
        self.assertIn("conversation_summaries.db changed", ctx.exception.reason)
        self.assertTrue((self.trash_dir / ctx.exception.backup_name / db.name).is_file())
        self.assertEqual(mod.read_summary_index(acp)[1][uid].step_count, 7)
        self.assertEqual(pb.read_bytes(), original)

    def test_index_rechecks_profile_evidence(self):
        uid = "33333333-3333-3333-3333-000000000001"
        extra = "33333333-3333-3333-3333-000000000002"
        backup = mod.backup_summaries_to_trash
        for case in ("disk", "active", "no_evidence", "contract"):
            with self.subTest(case=case):
                t = self.root / case
                acps, _ = make_fixture(t, del_sizes=(), orphan_ids=(uid,), multi_profile=True)
                first, second = acps
                pb = second / mod.JETBOX_SUMMARIES_FILENAME
                original = self._pb_summary_entry(uid, b"old")
                pb.write_bytes(original)

                def change_second(acp, **kwargs):
                    name = backup(acp, **kwargs)
                    if acp == first:
                        if case == "disk":
                            (second / "conversations" / f"{uid}.db").write_bytes(b"new")
                        elif case == "active":
                            sub = second / "brain" / "11111111-1111-1111-1111-111111111111" / ".system_generated" / "subagents"
                            sub.mkdir(parents=True)
                            (sub / f"{uid}.json").write_text("{}")
                        elif case == "contract":
                            (t / "userdata" / "statev3.sqlite").touch()
                        else:
                            conn = sqlite3.connect(second / "conversation_summaries.db")
                            try:
                                conn.execute("UPDATE conversation_summaries SET step_count=7 WHERE conversation_id=?", (uid,))
                                conn.execute("INSERT INTO conversation_summaries VALUES (?, '', 0, '', '')", (extra,))
                                conn.commit()
                            finally:
                                conn.close()
                    return name

                tr = mod.Translator("zh" if case == "active" else "en")
                with mock.patch.object(mod, "backup_summaries_to_trash", side_effect=change_second):
                    out = mod._run_cleanup(t, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=tr)
                self.assertEqual(out.exit_code, 2 if case == "contract" else 0, out.stderr_lines)
                if case != "contract":
                    self.assertEqual(out.pruned_rows, 1)
                    self.assertTrue(out.has_warnings)
                    warning = tr("skip_idx_scope", p=second.parent.name[:12])
                    self.assertEqual(out.display_items.count(("warn", warning)), 1)
                    self.assertIn(warning, " ".join(out.stdout_lines))
                rows = mod.read_summary_index(second)[1]
                self.assertIn(uid, rows)
                if case == "no_evidence":
                    self.assertIn(extra, rows)
                self.assertEqual(pb.read_bytes(), original)

    def test_index_session_returns_during_own_backup(self):
        uid = "33333333-3333-3333-3333-000000000001"
        t = self.root / "idx_return"
        acps, _ = make_fixture(t, del_sizes=(), orphan_ids=(uid,))
        acp = acps[0]
        backup = mod.backup_summaries_to_trash

        def restore_file(*args, **kwargs):
            name = backup(*args, **kwargs)
            (acp / "conversations" / f"{uid}.db").write_bytes(b"restored")
            return name

        with mock.patch.object(mod, "backup_summaries_to_trash", side_effect=restore_file):
            out = mod._run_cleanup(t, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("zh"))
        self.assertIn(uid, mod.read_summary_index(acp)[1])
        self.assertEqual(out.exit_code, 1)
        self.assertTrue(any("t3-session-cleaner-summaries-backup-" in msg for _, msg in out.display_items))

    def test_index_partial_commit(self):
        uid = "33333333-3333-3333-3333-000000000001"
        t = self.root / "idx_partial"
        acps, _ = make_fixture(t, del_sizes=(), orphan_ids=(uid,))
        pb = acps[0] / mod.JETBOX_SUMMARIES_FILENAME
        original = self._pb_summary_entry(uid, b"old")
        pb.write_bytes(original)

        # (1) Staging temp .pb failure aborts before mutating SQLite or original .pb.
        with mock.patch.object(mod, "_stage_pb_temp_file", side_effect=OSError("disk full")):
            out_stage = mod._run_cleanup(t, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en"))
        self.assertEqual(out_stage.exit_code, 1)
        self.assertIn(uid, mod.read_summary_index(acps[0])[1])
        self.assertEqual(pb.read_bytes(), original)
        self.assertEqual(out_stage.pruned_rows, 0)

        # (2) Commit failure AFTER .pb replace reports retryable pb-only error; re-running converges cleanly.
        real_connect = sqlite3.connect

        class FailCommitConn:
            def __init__(self, inner):
                self._inner = inner

            def __getattr__(self, key):
                return getattr(self._inner, key)

            def commit(self):
                raise sqlite3.OperationalError("simulated commit failure")

        def fail_rw_connect(db_target, *a, **kw):
            conn = real_connect(db_target, *a, **kw)
            if "mode=rw" in str(db_target) and "conversation_summaries.db" in str(db_target):
                return FailCommitConn(conn)
            return conn

        with mock.patch("sqlite3.connect", side_effect=fail_rw_connect):
            out = mod._run_cleanup(t, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en"))
        self.assertEqual(out.exit_code, 1)
        self.assertIn(uid, mod.read_summary_index(acps[0])[1])
        self.assertEqual(pb.read_bytes(), b"")
        self.assertEqual(out.pruned_rows, 0)
        self.assertIn("Re-run cleanup", " ".join(out.stderr_lines))
        self.assertTrue(any(kind == "err" and pb.name in msg and "commit failed" in msg for kind, msg in out.display_items))
        self.assertIn("t3-session-cleaner-summaries-backup-", " ".join(out.stdout_lines + out.stderr_lines))

        # Re-running converges cleanly without manual restore.
        out_retry = mod._run_cleanup(t, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en"))
        self.assertEqual((out_retry.exit_code, out_retry.pruned_rows), (0, 1), out_retry.stderr_lines)
        self.assertNotIn(uid, mod.read_summary_index(acps[0])[1])
        self.assertEqual(pb.read_bytes(), b"")

    def test_post_backup_staging_recheck_blocks_index_mutation(self):
        u_act = "11111111-1111-1111-1111-111111111111"
        u_orph = "33333333-3333-3333-3333-000000000001"

        def _make_index_case(name: str):
            t = self.root / name
            acps, _ = make_fixture(t, del_sizes=(), orphan_ids=(u_orph,))
            acp = acps[0]
            jpb = acp / "jetbox_summaries_proto.pb"
            pb_bytes = self._pb_summary_entry(u_act, b"\x0a\x03act") + self._pb_summary_entry(u_orph, b"\x0a\x04orph")
            jpb.write_bytes(pb_bytes)
            return t, acp, jpb, pb_bytes

        def _summary_ids(acp: Path) -> set:
            c = sqlite3.connect(acp / "conversation_summaries.db")
            try:
                return {r[0] for r in c.execute("SELECT conversation_id FROM conversation_summaries").fetchall()}
            finally:
                c.close()

        # (1) Leftover created in .t3-clean-staging while trash moves the backup must block SQLite & .pb mutation.
        t1, acp1, jpb1, pb1 = _make_index_case("t_postbak_leftover")
        stg1 = acp1.parent / ".t3-clean-staging"
        inject_trash = self.root / "bin" / "inject_staging_trash"
        inject_trash.write_text(
            f"#!{sys.executable}\n"
            "import os, shutil, sys\n"
            "from pathlib import Path\n"
            f"dst_root = Path({str(self.trash_dir)!r})\n"
            f"stg = Path({str(stg1)!r})\n"
            "dst_root.mkdir(parents=True, exist_ok=True)\n"
            "for a in sys.argv[1:]:\n"
            "    if a.startswith('-'): continue\n"
            "    p = Path(a)\n"
            "    shutil.move(str(p), str(dst_root / p.name))\n"
            "rec = stg / 'recovery'\n"
            "rec.mkdir(parents=True, exist_ok=True)\n"
            "(rec / 'marker').write_text('keep', encoding='utf-8')\n",
            encoding="utf-8",
        )
        inject_trash.chmod(0o755)
        r1 = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t1), "--apply", "-y", "--prune-summaries", "--lang", "en"],
            env={**self.env, "T3_CLEAN_TRASH_BIN": str(inject_trash)},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(r1.returncode, 1, r1.stdout + r1.stderr)
        self.assertIn(u_orph, _summary_ids(acp1))
        self.assertEqual(jpb1.read_bytes(), pb1)
        self.assertEqual((stg1 / "recovery" / "marker").read_text(encoding="utf-8"), "keep")
        self.assertIn("leftover staging directory detected after backup", r1.stderr.lower())
        self.assertIn("t3-session-cleaner-summaries-backup-", r1.stdout)

        # (2) Unreadable .t3-clean-staging after backup (PermissionError) also blocks mutation and reports backup name.
        t2, acp2, jpb2, pb2 = _make_index_case("t_postbak_perm")
        stg2 = acp2.parent / ".t3-clean-staging"
        orig_backup = mod.backup_summaries_to_trash
        orig_iterdir = Path.iterdir
        post_backup = False

        def _backup_then_leave_dir(*a, **kw):
            nonlocal post_backup
            name = orig_backup(*a, **kw)
            (stg2 / "hidden").mkdir(parents=True, exist_ok=True)
            post_backup = True
            return name

        def _deny_after_backup(p: Path):
            if post_backup and p == stg2:
                raise PermissionError("unreadable after backup")
            return orig_iterdir(p)

        with mock.patch.object(mod, "backup_summaries_to_trash", side_effect=_backup_then_leave_dir), mock.patch.object(
            Path, "iterdir", autospec=True, side_effect=_deny_after_backup
        ):
            out2 = mod._run_cleanup(
                t2, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en")
            )
        self.assertEqual(out2.exit_code, 1)
        self.assertIn(u_orph, _summary_ids(acp2))
        self.assertEqual(jpb2.read_bytes(), pb2)
        self.assertTrue(any("cannot inspect staging directory after backup" in ln.lower() for ln in out2.stderr_lines))
        self.assertTrue(any("t3-session-cleaner-summaries-backup-" in ln for ln in out2.stdout_lines))

        # (3) Regular .DS_Store appearing in .t3-clean-staging after backup still allows pruning.
        t3, acp3, jpb3, _ = _make_index_case("t_postbak_dsstore")
        stg3 = acp3.parent / ".t3-clean-staging"

        def _backup_then_ds_store(*a, **kw):
            name = orig_backup(*a, **kw)
            stg3.mkdir(parents=True, exist_ok=True)
            (stg3 / ".DS_Store").write_bytes(b"\x00\x00\x00\x01Bud1")
            return name

        with mock.patch.object(mod, "backup_summaries_to_trash", side_effect=_backup_then_ds_store):
            out3 = mod._run_cleanup(
                t3, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en")
            )
        self.assertEqual(out3.exit_code, 0, out3.stderr_lines)
        self.assertNotIn(u_orph, _summary_ids(acp3))
        self.assertNotIn(u_orph.encode("ascii"), jpb3.read_bytes())

    def test_execution_phase_unreadable_summary_index_warns_without_silent_skip(self):
        orphans = ("33333333-3333-3333-3333-000000000001",)

        def _corrupt_sdb(acp: Path) -> None:
            for suf in mod.SQLITE_SIDECAR_SUFFIXES:
                p = acp / f"conversation_summaries{suf}"
                if p.exists():
                    p.unlink()
            (acp / "conversation_summaries.db").write_bytes(b"corrupted sqlite payload")

        # (1) Pure index prune: DB becomes unreadable after confirmation -> emits profile warning instead of silent skip.
        t_pure = self.root / "t_exec_idx_pure"
        acps_p, _ = make_fixture(t_pure, del_sizes=(), orphan_ids=orphans)
        _corrupt_sdb(acps_p[0])
        out_p = mod._run_cleanup(
            t_pure, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en")
        )
        self.assertEqual(out_p.exit_code, 0)
        self.assertTrue(out_p.has_warnings)
        self.assertTrue(
            any(acps_p[0].parent.name[:12] in ln and "failed to read conversation_summaries.db" in ln for ln in out_p.stdout_lines),
            out_p.stdout_lines,
        )
        self.assertEqual((acps_p[0] / "conversation_summaries.db").read_bytes(), b"corrupted sqlite payload")

        # (2) Files + index sync (prune_only_cleaned=True): DB breaks after file bundle moves; warns for cleaned profile
        # only, preserves file result, and does not expand scope to an unrelated profile with a broken DB.
        t_mix = self.root / "t_exec_idx_mix"
        acps_m, del_m = make_fixture(t_mix, del_sizes=(2048,), multi_profile=True)
        _corrupt_sdb(acps_m[1])
        _, reps_m = mod.build_plan(t_mix, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen_m = [s for s in reps_m[0].sessions if s.selected]
        self.assertEqual(len(chosen_m), 1)

        orig_trash_bundle = mod.trash_profile_bundle

        def _corrupt_p0_after_trash(acp_dir, sessions, tr, **kw):
            name = orig_trash_bundle(acp_dir, sessions, tr, **kw)
            _corrupt_sdb(acps_m[0])
            return name

        with mock.patch.object(mod, "trash_profile_bundle", side_effect=_corrupt_p0_after_trash):
            out_m = mod._run_cleanup(
                t_mix,
                chosen_m,
                prune_summaries=True,
                prune_only_cleaned=True,
                skip_lsof=True,
                st=mod.Style(False),
                tr=mod.Translator("en"),
            )
        self.assertEqual(out_m.exit_code, 0)
        self.assertEqual(out_m.cleaned_count, 1)
        self.assertFalse((acps_m[0] / "conversations" / f"{del_m[0]}.db").exists())
        self.assertTrue(out_m.has_warnings)
        self.assertTrue(
            any(acps_m[0].parent.name[:12] in ln and "failed to read conversation_summaries.db" in ln for ln in out_m.stdout_lines),
            out_m.stdout_lines,
        )
        self.assertFalse(
            any(acps_m[1].parent.name[:12] in ln for ln in out_m.stdout_lines),
            "prune_only_cleaned=True must not warn on unrelated profiles with no cleaned sessions",
        )

    def test_custom_antigravity_instance_and_explicit_driver_detection(self):
        # (1) Custom instanceId without 'antigravity' substring classifies active/deleted/superseded attempts accurately.
        t = self.root / "t_custom_inst"
        userdata = t / "userdata"
        userdata.mkdir(parents=True)
        (userdata / "server-owner.sqlite").write_bytes(b"")
        db = userdata / "statev2.sqlite"
        conn = sqlite3.connect(db)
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
        old_iso = iso_utc_ago(72.0)
        u_act = "aaaaaaaa-1111-1111-1111-000000000001"
        u_act_sup = "aaaaaaaa-1111-1111-1111-000000000002"
        u_del = "aaaaaaaa-1111-1111-1111-000000000003"
        u_del_att = "aaaaaaaa-1111-1111-1111-000000000004"
        u_other_prov = "aaaaaaaa-1111-1111-1111-000000000005"
        u_codex_att = "aaaaaaaa-1111-1111-1111-000000000006"

        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            ("t-act", "Work Active", "work-gemini", "work-gemini", None, None),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            (
                "t-act",
                "work-gemini",
                "provider-thread:1",
                json.dumps({
                    "driver": "antigravity",
                    "providerInstanceId": "work-gemini",
                    "nativeThreadRef": {"driver": "antigravity", "nativeId": u_act},
                }),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            (
                "t-act",
                "work-gemini",
                json.dumps({"providerInstanceId": "work-gemini", "nativeThreadId": u_act_sup, "runId": "run:t-act:1"}),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            ("t-del", "Deleted thread", "work-gemini", "work-gemini", None, old_iso),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            (
                "t-del",
                "work-gemini",
                "provider-thread:2",
                json.dumps({
                    "driver": "antigravity",
                    "providerInstanceId": "work-gemini",
                    "nativeThreadRef": {"driver": "antigravity", "nativeId": u_del},
                    "nativeMetadata": {"title": "Recovered Work Del"},
                }),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            (
                "t-del",
                "work-gemini",
                json.dumps({"providerInstanceId": "work-gemini", "nativeThreadId": u_del_att, "runId": "run:t-del:1"}),
            ),
        )
        # Non-antigravity driver whose instanceId happens to contain 'antigravity' must not be misclassified.
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            ("t-codex-del", "Codex Del", "codex-antigravity", "codex-antigravity", None, old_iso),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            (
                "t-codex-del",
                "codex-antigravity",
                "provider-thread:3",
                json.dumps({
                    "driver": "codex",
                    "providerInstanceId": "codex-antigravity",
                    "nativeThreadRef": {"driver": "codex", "nativeId": u_other_prov},
                }),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            (
                "t-codex-del",
                "codex",
                json.dumps({"providerInstanceId": "codex", "nativeThreadId": u_codex_att, "runId": "run:t-codex:1"}),
            ),
        )
        conn.commit()
        conn.close()

        acp = userdata / "providers" / "antigravity" / profile_name("1234abcd") / "antigravity-acp"
        (acp / "conversations").mkdir(parents=True)
        (acp / "brain").mkdir(parents=True)
        old_ts = time.time() - 72 * 3600
        for uid in (u_act, u_act_sup, u_del, u_del_att, u_other_prov):
            f = acp / "conversations" / f"{uid}.db"
            f.write_bytes(b"X" * 1024)
            os.utime(f, (old_ts, old_ts))

        state, reps = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        self.assertTrue(state.has_live_antigravity_threads)
        by_id = {s.uuid: s for s in reps[0].sessions}
        self.assertEqual(by_id[u_act].category, "ACTIVE")
        self.assertEqual(by_id[u_act_sup].category, "SUPERSEDED")
        self.assertEqual(by_id[u_del].category, "DELETED")
        self.assertEqual(by_id[u_del_att].category, "DELETED")
        self.assertEqual(by_id[u_del_att].display_title, "Recovered Work Del")
        self.assertEqual(by_id[u_other_prov].category, "UNKNOWN")

        # (2) Live provider_threads with nativeThreadRef=None sets has_live via payload.driver; non-antigravity does not.
        t2 = self.root / "t_driver_only"
        ud2 = t2 / "userdata"
        ud2.mkdir(parents=True)
        db2 = ud2 / "statev2.sqlite"
        c2 = sqlite3.connect(db2)
        c2.executescript(
            """
            CREATE TABLE orchestration_v2_projection_threads (
                thread_id TEXT, title TEXT, default_provider TEXT,
                provider_instance_id TEXT, archived_at TEXT, deleted_at TEXT
            );
            CREATE TABLE orchestration_v2_projection_provider_threads (
                thread_id TEXT, provider TEXT, provider_thread_id TEXT, payload_json TEXT
            );
            CREATE TABLE orchestration_v2_projection_run_attempts (thread_id TEXT, provider TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_subagents (thread_id TEXT, provider TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_context_handoffs (thread_id TEXT, status TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_projection_context_transfers (source_thread_id TEXT, target_thread_id TEXT, status TEXT, payload_json TEXT);
            CREATE TABLE orchestration_v2_effect_outbox (thread_id TEXT, status TEXT, payload_json TEXT);
            """
        )
        c2.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)", ("t-c", "Codex", "codex-antigravity", "codex-antigravity", None, None))
        c2.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            ("t-c", "codex-antigravity", "pt:c", json.dumps({"driver": "codex", "providerInstanceId": "codex-antigravity", "nativeThreadRef": None})),
        )
        c2.commit()
        st_no_agy = mod.load_t3_state(db2)
        self.assertFalse(st_no_agy.has_live_antigravity_threads)

        c2.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)", ("t-a", "Work Agy", "work-gemini", "work-gemini", None, None))
        c2.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            ("t-a", "work-gemini", "pt:a", json.dumps({"driver": "antigravity", "providerInstanceId": "work-gemini", "nativeThreadRef": None})),
        )
        c2.commit()
        st_yes_agy = mod.load_t3_state(db2)
        self.assertTrue(st_yes_agy.has_live_antigravity_threads)

        # (3) Breaker and driver fallbacks: drifted driver on default 'antigravity', thread-level fallback, and nativeThreadRef.driver fallback.
        c2.execute("DELETE FROM orchestration_v2_projection_threads")
        c2.execute("DELETE FROM orchestration_v2_projection_provider_threads")
        c2.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)", ("t-drift", "Drifted", "antigravity", "antigravity", None, None))
        c2.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            ("t-drift", "antigravity", "pt:drift", json.dumps({"driver": "antigravity-v2", "nativeThreadRef": None})),
        )
        c2.commit()
        self.assertTrue(mod.load_t3_state(db2).has_live_antigravity_threads)

        c2.execute("DELETE FROM orchestration_v2_projection_provider_threads")
        c2.commit()
        self.assertTrue(mod.load_t3_state(db2).has_live_antigravity_threads)

        u_ref_only = "aaaaaaaa-1111-1111-1111-000000000007"
        c2.execute("DELETE FROM orchestration_v2_projection_threads")
        c2.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)", ("t-ref", "Ref Only", "work-gemini", "work-gemini", None, None))
        c2.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            ("t-ref", "work-gemini", "pt:ref", json.dumps({"providerInstanceId": "work-gemini", "nativeThreadRef": {"driver": "antigravity", "nativeId": u_ref_only}})),
        )
        c2.commit()
        c2.close()
        st_ref = mod.load_t3_state(db2)
        self.assertTrue(st_ref.has_live_antigravity_threads)
        self.assertIn(u_ref_only, st_ref.active_uuids)

    def test_active_native_subagent_attempt_protection_and_breaker_guard(self):
        # (1) Live thread's prior run attempt referenced by a provider_native Antigravity subagent stays ACTIVE (+ disk child).
        t = self.root / "t_native_sub_attempt"
        acps, _ = make_fixture(t, del_sizes=())
        acp = acps[0]
        db = t / "userdata" / "statev2.sqlite"
        (t / "userdata" / "settings.json").write_text(
            json.dumps({"providerInstances": {"work-gemini": {"driver": "antigravity", "enabled": True}}}),
            encoding="utf-8",
        )

        u_bound = "bbbbbbbb-1111-1111-1111-000000000001"
        u_bound_child = "bbbbbbbb-1111-1111-1111-000000000002"
        u_unbound = "bbbbbbbb-1111-1111-1111-000000000003"
        u_app_owned = "bbbbbbbb-1111-1111-1111-000000000004"
        u_non_agy = "bbbbbbbb-1111-1111-1111-000000000005"
        u_null_run = "bbbbbbbb-1111-1111-1111-000000000006"
        u_del_bound = "bbbbbbbb-1111-1111-1111-000000000007"

        run_bound = "run:thread:11111111-1111-1111-1111-111111111111:ordinal:1"
        run_app = "run:thread:11111111-1111-1111-1111-111111111111:ordinal:2"
        run_non_agy = "run:thread:11111111-1111-1111-1111-111111111111:ordinal:3"
        run_del = "run:thread:22222222-2222-2222-2222-000000000099:ordinal:1"
        old_iso = iso_utc_ago(72.0)

        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?)",
            (
                "t-act",
                "work-gemini",
                json.dumps({
                    "origin": "provider_native",
                    "driver": "antigravity",
                    "providerInstanceId": "work-gemini",
                    "runId": run_bound,
                    "nativeTaskRef": {"driver": "antigravity", "nativeId": "call_12345"},
                }),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?)",
            (
                "t-act",
                "antigravity",
                json.dumps({"origin": "app_owned", "driver": "antigravity", "runId": run_app}),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?)",
            (
                "t-act",
                "claudeAgent",
                json.dumps({"origin": "provider_native", "driver": "claudeAgent", "runId": run_non_agy}),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?)",
            (
                "t-act",
                "antigravity",
                json.dumps({"origin": "provider_native", "driver": "antigravity", "runId": None}),
            ),
        )
        for uid, rid in (
            (u_bound, run_bound),
            (u_unbound, "run:thread:11111111-1111-1111-1111-111111111111:ordinal:9"),
            (u_app_owned, run_app),
            (u_non_agy, run_non_agy),
            (u_null_run, None),
        ):
            conn.execute(
                "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
                ("t-act", "work-gemini", json.dumps({"nativeThreadId": uid, "runId": rid})),
            )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            ("t-del-sub", "Deleted Sub Parent", "work-gemini", "work-gemini", None, old_iso),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?)",
            (
                "t-del-sub",
                "work-gemini",
                json.dumps({"origin": "provider_native", "driver": "antigravity", "runId": run_del}),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-del-sub", "work-gemini", json.dumps({"nativeThreadId": u_del_bound, "runId": run_del})),
        )
        conn.commit()
        conn.close()

        old_ts = time.time() - 72 * 3600
        for uid in (u_bound, u_bound_child, u_unbound, u_app_owned, u_non_agy, u_null_run, u_del_bound):
            f = acp / "conversations" / f"{uid}.db"
            f.write_bytes(b"B" * 1024)
            os.utime(f, (old_ts, old_ts))
        sub_dir = acp / "brain" / u_bound / ".system_generated" / "subagents"
        sub_dir.mkdir(parents=True)
        (sub_dir / f"{u_bound_child}.json").write_text(json.dumps({"conversationId": u_bound_child}))

        _, reps = mod.build_plan(t, include_superseded=True, include_unknown=False, min_age_hours=24, skip_lsof=True)
        by_id = {s.uuid: s for s in reps[0].sessions}
        self.assertEqual(by_id[u_bound].category, "ACTIVE")
        self.assertEqual(by_id[u_bound].detail, "@note_subagent")
        self.assertEqual(by_id[u_bound_child].category, "ACTIVE")
        self.assertEqual(by_id[u_unbound].category, "SUPERSEDED")
        self.assertEqual(by_id[u_app_owned].category, "SUPERSEDED")
        self.assertEqual(by_id[u_non_agy].category, "SUPERSEDED")
        self.assertEqual(by_id[u_null_run].category, "SUPERSEDED")
        self.assertEqual(by_id[u_del_bound].category, "DELETED")

        # (2) Circuit breaker must still trip when active provider_threads lose native IDs and only subagent-bound old attempt matches disk.
        t_cb = self.root / "t_native_sub_breaker"
        acps_cb, _ = make_fixture(t_cb, del_sizes=())
        acp_cb = acps_cb[0]
        db_cb = t_cb / "userdata" / "statev2.sqlite"
        c_cb = sqlite3.connect(db_cb)
        c_cb.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET provider_thread_id=?, payload_json=? WHERE thread_id=?",
            ("drifted:no-uuid", json.dumps({"driver": "antigravity", "renamedRef": "opaque"}), "t-act"),
        )
        c_cb.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?)",
            ("t-act", "antigravity", json.dumps({"origin": "provider_native", "driver": "antigravity", "runId": run_bound})),
        )
        c_cb.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-act", "antigravity", json.dumps({"nativeThreadId": u_bound, "runId": run_bound})),
        )
        c_cb.commit()
        c_cb.close()
        (acp_cb / "conversations" / f"{u_bound}.db").write_bytes(b"B" * 1024)
        with self.assertRaises(mod.ContractError):
            mod.build_plan(t_cb, include_superseded=True, include_unknown=False, min_age_hours=0, skip_lsof=True)

        # (3) Nested driver conflict (nativeTaskRef.driver / nativeThreadRef.driver), unrecognized driver (antigravity-v2),
        #     orphan native-thread: row, title UUID not disarming breaker, and live conflict still setting has_live_agy.
        t_nest = self.root / "t_nested_attr"
        acps_n, _ = make_fixture(t_nest, del_sizes=())
        acp_n = acps_n[0]
        db_n = t_nest / "userdata" / "statev2.sqlite"
        u_sub_nest = "abababab-1111-4111-8111-000000000001"
        u_att_poison = "abababab-1111-4111-8111-000000000002"
        u_att_nest = "abababab-1111-4111-8111-000000000003"
        u_unrec = "abababab-1111-4111-8111-000000000004"
        u_orphan_pt = "abababab-1111-4111-8111-000000000005"
        u_live_unk_claude = "abababab-1111-4111-8111-000000000006"
        cn = sqlite3.connect(db_n)
        cn.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)", ("t-nd", "Nested Del", "custom-n", "custom-n", None, old_iso))
        # subagents row has top driver=antigravity vs nested nativeTaskRef.driver=claudeAgent -> conflict poisons custom-n!
        cn.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?)",
            ("t-nd", "custom-n", json.dumps({
                "driver": "antigravity",
                "providerInstanceId": "custom-n",
                "childSessionId": u_sub_nest,
                "nativeTaskRef": {"driver": "claudeAgent", "nativeId": "call_x"},
            })),
        )
        cn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-nd", "custom-n", json.dumps({"nativeThreadId": u_att_poison})),
        )
        cn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-nd", "antigravity", json.dumps({
                "driver": "antigravity",
                "nativeThreadId": u_att_nest,
                "nativeThreadRef": {"driver": "claudeAgent", "nativeId": u_att_nest},
            })),
        )
        # Unrecognized driver 'antigravity-v2' on deleted thread must protect only (never UNKNOWN / empty-shell).
        cn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            ("t-nd", "future-inst", "pt:unrec", json.dumps({
                "driver": "antigravity-v2",
                "nativeThreadRef": {"driver": "antigravity-v2", "nativeId": u_unrec},
            })),
        )
        # Orphan provider_threads (missing thread row) with only native-thread:<uuid> in provider_thread_id.
        cn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            ("t-missing-row", "antigravity", f"native-thread:{u_orphan_pt}", json.dumps({"driver": "antigravity"})),
        )
        # Active thread with unmapped custom instance referencing u_live_unk_claude ALSO deleted by a Claude thread.
        cn.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)", ("t-unk-live", "Unk Live", "mystery-x", "mystery-x", None, None))
        cn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            ("t-unk-live", "mystery-x", "pt:unk-live", json.dumps({"nativeThreadRef": {"nativeId": u_live_unk_claude}})),
        )
        cn.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)", ("t-c-del2", "Claude Del2", "claudeAgent", "claudeAgent", None, old_iso))
        cn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            ("t-c-del2", "claudeAgent", "pt:c-del2", json.dumps({"driver": "claudeAgent", "nativeThreadRef": {"driver": "claudeAgent", "nativeId": u_live_unk_claude}})),
        )
        cn.commit()
        cn.close()

        sn = sqlite3.connect(acp_n / "conversation_summaries.db")
        for uid in (u_sub_nest, u_att_poison, u_att_nest, u_unrec, u_orphan_pt):
            sn.execute("INSERT OR REPLACE INTO conversation_summaries (conversation_id, title, step_count) VALUES (?, '', 0)", (uid,))
        sn.commit()
        sn.close()
        state_n, reps_n = mod.build_plan(t_nest, include_superseded=True, include_unknown=True, min_age_hours=24, skip_lsof=True)
        for uid in (u_sub_nest, u_att_poison, u_att_nest, u_unrec, u_orphan_pt):
            self.assertIn(uid, state_n.active_uuids)
            self.assertNotIn(uid, state_n.deleted_uuids)
            self.assertNotIn(uid, reps_n[0].index.orphan_summary_ids)
        self.assertIn(u_live_unk_claude, state_n.claude_pending_uuids)
        self.assertNotIn(u_live_unk_claude, state_n.claude_deleted_uuids)

        # (4) Free-text title UUID must NOT disarm Antigravity breaker, and conflicting live row still sets has_live_agy.
        t_brk2 = self.root / "t_brk_title"
        acps_b2, _ = make_fixture(t_brk2, del_sizes=(1024,))
        acp_b2 = acps_b2[0]
        u_title_disk = "cdcdcdcd-1111-4111-8111-000000000001"
        (acp_b2 / "conversations" / f"{u_title_disk}.db").write_bytes(b"T" * 512)
        cb2 = sqlite3.connect(t_brk2 / "userdata" / "statev2.sqlite")
        cb2.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET provider_thread_id=?, payload_json=? WHERE thread_id='t-act'",
            ("pt:no-native", json.dumps({"driver": "antigravity", "nativeMetadata": {"title": f"mentions {u_title_disk}"}})),
        )
        cb2.commit()
        cb2.close()
        with self.assertRaises(mod.ContractError):
            mod.build_plan(t_brk2, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)

        # Conflicting custom instance (row driver=antigravity vs settings.json driver=codex) still triggers breaker!
        t_brk3 = self.root / "t_brk_conflict"
        make_fixture(t_brk3, del_sizes=(1024,))
        (t_brk3 / "userdata" / "settings.json").write_text(
            json.dumps({"providerInstances": {"work": {"driver": "codex", "enabled": True}}}),
            encoding="utf-8",
        )
        cb3 = sqlite3.connect(t_brk3 / "userdata" / "statev2.sqlite")
        cb3.execute("UPDATE orchestration_v2_projection_threads SET default_provider='work', provider_instance_id='work' WHERE thread_id='t-act'")
        cb3.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET provider='work', provider_thread_id='pt:work', payload_json=? WHERE thread_id='t-act'",
            (json.dumps({"driver": "antigravity", "providerInstanceId": "work", "nativeThreadRef": {"driver": "antigravity", "nativeId": "dededede-1111-4111-8111-000000000001"}}),),
        )
        cb3.commit()
        cb3.close()
        self.assertTrue(mod.load_t3_state(t_brk3 / "userdata" / "statev2.sqlite").has_live_antigravity_threads)
        with self.assertRaises(mod.ContractError):
            mod.build_plan(t_brk3, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)

    def test_purged_subagents_swarm_worker_stays_deleted(self):
        t = self.root / "t_purged_swarm"
        acps, _ = make_fixture(t, del_sizes=())
        acp = acps[0]
        db = t / "userdata" / "statev2.sqlite"
        (t / "userdata" / "settings.json").write_text(
            json.dumps({"providerInstances": {"work-gemini": {"driver": "antigravity", "enabled": True}}}),
            encoding="utf-8",
        )
        old_iso = iso_utc_ago(72.0)
        u_worker = "cccccccc-1111-1111-1111-000000000001"

        conn = sqlite3.connect(db)
        # Child swarm worker thread is deleted and subagents table has been purged; only provider_threads remains.
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            ("t-swarm-child", "Deleted thread", "work-gemini", "work-gemini", None, old_iso),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            (
                "t-swarm-child",
                "work-gemini",
                "provider-thread:swarm-1",
                json.dumps({
                    "driver": "antigravity",
                    "providerInstanceId": "work-gemini",
                    "nativeThreadRef": {"driver": "antigravity", "nativeId": u_worker},
                }),
            ),
        )
        conn.commit()
        conn.close()

        old_ts = time.time() - 72 * 3600
        wf = acp / "conversations" / f"{u_worker}.db"
        wf.write_bytes(b"W" * 1024)
        os.utime(wf, (old_ts, old_ts))

        _, reps = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        by_id = {s.uuid: s for s in reps[0].sessions}
        self.assertEqual(by_id[u_worker].category, "DELETED")

    def test_run_attempts_strict_driver_attribution_and_breaker_separation(self):
        # (1) Claude/Codex run_attempts, unmapped custom instances, substring names, and conflicting drivers
        #     must never grant Antigravity deletion/superseded or empty-shell index prune authority.
        t = self.root / "t_strict_attr"
        acps, _ = make_fixture(t, del_sizes=())
        acp = acps[0]
        db = t / "userdata" / "statev2.sqlite"
        (t / "userdata" / "settings.json").write_text(
            json.dumps({"providerInstances": {"work-gemini": {"driver": "antigravity", "enabled": True}}}),
            encoding="utf-8",
        )
        old_iso = iso_utc_ago(72.0)

        u_claude_live_att = "eeeeeeee-1111-1111-1111-000000000001"
        u_claude_del_att = "eeeeeeee-1111-1111-1111-000000000002"
        u_codex_del_att = "eeeeeeee-1111-1111-1111-000000000003"
        u_ambig_live_att = "eeeeeeee-1111-1111-1111-000000000004"
        u_ambig_del_att = "eeeeeeee-1111-1111-1111-000000000005"
        u_conflict_del = "eeeeeeee-1111-1111-1111-000000000006"
        u_substr_del = "eeeeeeee-1111-1111-1111-000000000007"
        u_settings_mapped = "eeeeeeee-1111-1111-1111-000000000008"
        u_settings_conflict = "eeeeeeee-1111-1111-1111-000000000009"

        (t / "userdata" / "settings.json").write_text(
            json.dumps({
                "providerInstances": {
                    "custom-agy": {"driver": "antigravity", "enabled": True},
                    "conflict-inst": {"driver": "codex", "enabled": True},
                }
            }),
            encoding="utf-8",
        )

        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            ("t-c-live", "Claude Live", "claudeAgent", "claudeAgent", None, None),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-c-live", "claudeAgent", json.dumps({"nativeThreadId": u_claude_live_att})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            ("t-c-del", "Claude Del", "claudeAgent", "claudeAgent", None, old_iso),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-c-del", "claudeAgent", json.dumps({"nativeThreadId": u_claude_del_att})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            ("t-x-del", "Codex Del", "codex", "codex", None, old_iso),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-x-del", "codex", json.dumps({"driver": "codex", "nativeThreadId": u_codex_del_att})),
        )
        # Multi-provider live thread: t-act has Antigravity provider_threads, but mystery-inst has no mapping.
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-act", "mystery-inst", json.dumps({"nativeThreadId": u_ambig_live_att})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            ("t-ambig-del", "Ambig Del", "mystery-inst", "mystery-inst", None, old_iso),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-ambig-del", "mystery-inst", json.dumps({"nativeThreadId": u_ambig_del_att})),
        )
        # Conflicting top driver vs nativeThreadRef.driver must protect only.
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            (
                "t-ambig-del",
                "antigravity",
                "pt:conflict",
                json.dumps({
                    "driver": "antigravity",
                    "nativeThreadRef": {"driver": "claudeAgent", "nativeId": u_conflict_del},
                }),
            ),
        )
        # Substring 'antigravity' in unmapped custom instance name must not grant deletion authority.
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-ambig-del", "my-antigravity-clone", json.dumps({"nativeThreadId": u_substr_del})),
        )
        # Explicit settings.json providerInstances mapping resolves custom instance cleanly.
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-ambig-del", "custom-agy", json.dumps({"nativeThreadId": u_settings_mapped})),
        )
        # Explicit row driver conflicting with settings.json providerInstances mapping protects only.
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-ambig-del", "conflict-inst", json.dumps({"driver": "antigravity", "nativeThreadId": u_settings_conflict})),
        )
        conn.commit()
        conn.close()

        # Create empty-shell summary rows (absent from disk) for ambiguous/conflicting/Claude UUIDs.
        sdb = acp / "conversation_summaries.db"
        sconn = sqlite3.connect(sdb)
        sconn.execute("CREATE TABLE IF NOT EXISTS conversation_summaries (conversation_id TEXT PRIMARY KEY, title TEXT, step_count INTEGER)")
        for uid in (u_ambig_live_att, u_ambig_del_att, u_conflict_del, u_substr_del, u_settings_conflict):
            sconn.execute("INSERT OR REPLACE INTO conversation_summaries (conversation_id, title, step_count) VALUES (?, '', 0)", (uid,))
        sconn.commit()
        sconn.close()

        # Also materialize disk sessions for all test UUIDs on a second pass to verify --include-unknown protection.
        state, reps = mod.build_plan(t, include_superseded=True, include_unknown=True, min_age_hours=24, skip_lsof=True)
        self.assertNotIn(u_claude_live_att, state.superseded_uuids)
        self.assertNotIn(u_claude_del_att, state.deleted_uuids)
        self.assertIn(u_claude_del_att, state.claude_deleted_uuids)
        self.assertNotIn(u_codex_del_att, state.deleted_uuids)
        self.assertIn(u_settings_mapped, state.deleted_uuids)
        for protected_u in (u_ambig_live_att, u_ambig_del_att, u_conflict_del, u_substr_del, u_settings_conflict):
            self.assertIn(protected_u, state.active_uuids)
            self.assertNotIn(protected_u, state.deleted_uuids)
            self.assertNotIn(protected_u, state.superseded_uuids)
            self.assertNotIn(protected_u, reps[0].index.orphan_summary_ids)

        old_ts = time.time() - 72 * 3600
        for uid in (u_ambig_live_att, u_ambig_del_att, u_conflict_del, u_substr_del, u_settings_mapped, u_settings_conflict):
            f = acp / "conversations" / f"{uid}.db"
            f.write_bytes(b"Z" * 1024)
            os.utime(f, (old_ts, old_ts))
        _, reps2 = mod.build_plan(t, include_superseded=True, include_unknown=True, min_age_hours=24, skip_lsof=True)
        by_id = {s.uuid: s for s in reps2[0].sessions}
        self.assertEqual(by_id[u_settings_mapped].category, "DELETED")
        for protected_u in (u_ambig_live_att, u_ambig_del_att, u_conflict_del, u_substr_del, u_settings_conflict):
            self.assertEqual(by_id[protected_u].category, "ACTIVE")
            self.assertFalse(by_id[protected_u].selected)

        # (2) Wide-protection-only UUIDs (live Claude, ambiguous driver, outbox) must NEVER disarm Antigravity circuit breaker.
        t_cb = self.root / "t_breaker_sep"
        acps_cb, _ = make_fixture(t_cb, del_sizes=())
        acp_cb = acps_cb[0]
        db_cb = t_cb / "userdata" / "statev2.sqlite"
        u_claude_live = "ffffffff-1111-1111-1111-000000000001"
        u_outbox = "ffffffff-1111-1111-1111-000000000002"
        c_cb = sqlite3.connect(db_cb)
        c_cb.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET provider_thread_id=?, payload_json=? WHERE thread_id=?",
            ("drifted:no-uuid", json.dumps({"driver": "antigravity", "renamedRef": "opaque"}), "t-act"),
        )
        c_cb.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            ("t-c-only", "Claude Live", "claudeAgent", "claudeAgent", None, None),
        )
        c_cb.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            (
                "t-c-only",
                "claudeAgent",
                "pt:c-only",
                json.dumps({"driver": "claudeAgent", "nativeThreadRef": {"driver": "claudeAgent", "nativeId": u_claude_live}}),
            ),
        )
        c_cb.execute(
            "INSERT INTO orchestration_v2_effect_outbox VALUES (?,?,?)",
            ("t-act", "pending", json.dumps({"nativeId": u_outbox})),
        )
        c_cb.commit()
        c_cb.close()
        for uid in (u_claude_live, u_outbox):
            (acp_cb / "conversations" / f"{uid}.db").write_bytes(b"C" * 1024)
        with self.assertRaises(mod.ContractError):
            mod.build_plan(t_cb, include_superseded=True, include_unknown=False, min_age_hours=0, skip_lsof=True)

        # (3) Nested driver conflict (nativeTaskRef.driver / nativeThreadRef.driver), unrecognized driver (antigravity-v2),
        #     orphan native-thread: row, title UUID not disarming breaker, and live conflict still setting has_live_agy.
        t_nest = self.root / "t_nested_attr"
        acps_n, _ = make_fixture(t_nest, del_sizes=())
        acp_n = acps_n[0]
        db_n = t_nest / "userdata" / "statev2.sqlite"
        u_sub_nest = "abababab-1111-4111-8111-000000000001"
        u_att_poison = "abababab-1111-4111-8111-000000000002"
        u_att_nest = "abababab-1111-4111-8111-000000000003"
        u_unrec = "abababab-1111-4111-8111-000000000004"
        u_orphan_pt = "abababab-1111-4111-8111-000000000005"
        u_live_unk_claude = "abababab-1111-4111-8111-000000000006"
        cn = sqlite3.connect(db_n)
        cn.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)", ("t-nd", "Nested Del", "custom-n", "custom-n", None, old_iso))
        # subagents row has top driver=antigravity vs nested nativeTaskRef.driver=claudeAgent -> conflict poisons custom-n!
        cn.execute(
            "INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?)",
            ("t-nd", "custom-n", json.dumps({
                "driver": "antigravity",
                "providerInstanceId": "custom-n",
                "childSessionId": u_sub_nest,
                "nativeTaskRef": {"driver": "claudeAgent", "nativeId": "call_x"},
            })),
        )
        cn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-nd", "custom-n", json.dumps({"nativeThreadId": u_att_poison})),
        )
        cn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-nd", "antigravity", json.dumps({
                "driver": "antigravity",
                "nativeThreadId": u_att_nest,
                "nativeThreadRef": {"driver": "claudeAgent", "nativeId": u_att_nest},
            })),
        )
        # Unrecognized driver 'antigravity-v2' on deleted thread must protect only (never UNKNOWN / empty-shell).
        cn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            ("t-nd", "future-inst", "pt:unrec", json.dumps({
                "driver": "antigravity-v2",
                "nativeThreadRef": {"driver": "antigravity-v2", "nativeId": u_unrec},
            })),
        )
        # Orphan provider_threads (missing thread row) with only native-thread:<uuid> in provider_thread_id.
        cn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            ("t-missing-row", "antigravity", f"native-thread:{u_orphan_pt}", json.dumps({"driver": "antigravity"})),
        )
        # Active thread with unmapped custom instance referencing u_live_unk_claude ALSO deleted by a Claude thread.
        cn.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)", ("t-unk-live", "Unk Live", "mystery-x", "mystery-x", None, None))
        cn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            ("t-unk-live", "mystery-x", "pt:unk-live", json.dumps({"nativeThreadRef": {"nativeId": u_live_unk_claude}})),
        )
        cn.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)", ("t-c-del2", "Claude Del2", "claudeAgent", "claudeAgent", None, old_iso))
        cn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            ("t-c-del2", "claudeAgent", "pt:c-del2", json.dumps({"driver": "claudeAgent", "nativeThreadRef": {"driver": "claudeAgent", "nativeId": u_live_unk_claude}})),
        )
        cn.commit()
        cn.close()

        sn = sqlite3.connect(acp_n / "conversation_summaries.db")
        for uid in (u_sub_nest, u_att_poison, u_att_nest, u_unrec, u_orphan_pt):
            sn.execute("INSERT OR REPLACE INTO conversation_summaries (conversation_id, title, step_count) VALUES (?, '', 0)", (uid,))
        sn.commit()
        sn.close()
        state_n, reps_n = mod.build_plan(t_nest, include_superseded=True, include_unknown=True, min_age_hours=24, skip_lsof=True)
        for uid in (u_sub_nest, u_att_poison, u_att_nest, u_unrec, u_orphan_pt):
            self.assertIn(uid, state_n.active_uuids)
            self.assertNotIn(uid, state_n.deleted_uuids)
            self.assertNotIn(uid, reps_n[0].index.orphan_summary_ids)
        self.assertIn(u_live_unk_claude, state_n.claude_pending_uuids)
        self.assertNotIn(u_live_unk_claude, state_n.claude_deleted_uuids)

        # (4) Free-text title UUID must NOT disarm Antigravity breaker, and conflicting live row still sets has_live_agy.
        t_brk2 = self.root / "t_brk_title"
        acps_b2, _ = make_fixture(t_brk2, del_sizes=(1024,))
        acp_b2 = acps_b2[0]
        u_title_disk = "cdcdcdcd-1111-4111-8111-000000000001"
        (acp_b2 / "conversations" / f"{u_title_disk}.db").write_bytes(b"T" * 512)
        cb2 = sqlite3.connect(t_brk2 / "userdata" / "statev2.sqlite")
        cb2.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET provider_thread_id=?, payload_json=? WHERE thread_id='t-act'",
            ("pt:no-native", json.dumps({"driver": "antigravity", "nativeMetadata": {"title": f"mentions {u_title_disk}"}})),
        )
        cb2.commit()
        cb2.close()
        with self.assertRaises(mod.ContractError):
            mod.build_plan(t_brk2, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)

        # Conflicting custom instance (row driver=antigravity vs settings.json driver=codex) still triggers breaker!
        t_brk3 = self.root / "t_brk_conflict"
        make_fixture(t_brk3, del_sizes=(1024,))
        (t_brk3 / "userdata" / "settings.json").write_text(
            json.dumps({"providerInstances": {"work": {"driver": "codex", "enabled": True}}}),
            encoding="utf-8",
        )
        cb3 = sqlite3.connect(t_brk3 / "userdata" / "statev2.sqlite")
        cb3.execute("UPDATE orchestration_v2_projection_threads SET default_provider='work', provider_instance_id='work' WHERE thread_id='t-act'")
        cb3.execute(
            "UPDATE orchestration_v2_projection_provider_threads SET provider='work', provider_thread_id='pt:work', payload_json=? WHERE thread_id='t-act'",
            (json.dumps({"driver": "antigravity", "providerInstanceId": "work", "nativeThreadRef": {"driver": "antigravity", "nativeId": "dededede-1111-4111-8111-000000000001"}}),),
        )
        cb3.commit()
        cb3.close()
        self.assertTrue(mod.load_t3_state(t_brk3 / "userdata" / "statev2.sqlite").has_live_antigravity_threads)
        with self.assertRaises(mod.ContractError):
            mod.build_plan(t_brk3, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)

    def test_load_t3_state_uses_consistent_readonly_snapshot(self):
        t = self.root / "t_snapshot"
        make_fixture(t, del_sizes=())
        db = t / "userdata" / "statev2.sqlite"
        wconn = sqlite3.connect(db)
        wconn.execute("PRAGMA journal_mode=WAL")
        # Materialize the WAL/SHM files like a live T3 database so mode=ro can attach on SQLite 3.54+.
        wconn.execute("UPDATE orchestration_v2_projection_threads SET title = title WHERE thread_id = 't-act'")
        wconn.commit()

        u_late = "dddddddd-1111-1111-1111-000000000001"
        mutated = {"done": False}
        real_open = mod.open_readonly_sqlite

        class _SnapshotSpyCursor:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, sql, *a, **kw):
                res = self._inner.execute(sql, *a, **kw)
                if not mutated["done"] and "orchestration_v2_projection_threads" in sql:
                    mutated["done"] = True
                    wconn.execute(
                        "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
                        (
                            "t-act",
                            "antigravity",
                            f"native-thread:{u_late}",
                            json.dumps({"driver": "antigravity", "nativeThreadRef": {"driver": "antigravity", "nativeId": u_late}}),
                        ),
                    )
                    wconn.commit()
                return res

        class _SnapshotSpyConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, *a, **kw):
                return self._inner.execute(*a, **kw)

            def cursor(self):
                return _SnapshotSpyCursor(self._inner.cursor())

            def close(self):
                return self._inner.close()

        try:
            with mock.patch.object(mod, "open_readonly_sqlite", side_effect=lambda p: _SnapshotSpyConn(real_open(p))):
                state = mod.load_t3_state(db)
        finally:
            wconn.close()

        self.assertTrue(mutated["done"])
        self.assertNotIn(u_late, state.active_uuids)

    def test_wal_databases_without_sidecar_files_stay_usable(self):
        """T3 / agy delete -wal and -shm on a clean exit; Apple's SQLite then fails a plain mode=ro open."""
        u_orphan = "33333333-3333-3333-3333-000000000078"
        t = self.root / "t_no_sidecars"
        acps, _ = make_fixture(t, del_sizes=(4096,), orphan_ids=(u_orphan,))
        state_db = t / "userdata" / "statev2.sqlite"
        sdb = acps[0] / "conversation_summaries.db"

        def sidecars(db):
            return [s for s in ("-wal", "-shm", "-journal") if Path(f"{db}{s}").exists()]

        def strip_sidecars():
            for db in (state_db, sdb):
                with closing(sqlite3.connect(db)) as c:
                    self.assertEqual(c.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
                for suffix in ("-wal", "-shm"):
                    Path(f"{db}{suffix}").unlink(missing_ok=True)
                self.assertEqual(sidecars(db), [])

        # Preview with the real SQLite of this interpreter, without changing a byte of either database.
        strip_sidecars()
        before = (state_db.read_bytes(), sdb.read_bytes())
        cmd = [str(SCRIPT), "--t3-home", str(t), "-n", "--prune-summaries", "--skip-lsof"]
        res = subprocess.run(cmd, env=self.env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("unable to open", res.stdout + res.stderr)
        self.assertEqual((state_db.read_bytes(), sdb.read_bytes()), before)

        # From here on emulate Apple's SQLite so that every interpreter exercises the fallback.
        real_connect = sqlite3.connect
        modes = []

        def apple_connect(target, *a, **kw):
            for db in (state_db.resolve(), sdb.resolve()):
                if str(target).startswith(f"file:{db}?mode="):
                    modes.append(target[-2:])
                    if target.endswith("ro") and not Path(f"{db}-wal").exists():
                        raise sqlite3.OperationalError("unable to open database file")
            return real_connect(target, *a, **kw)

        patcher = mock.patch.object(mod.sqlite3, "connect", side_effect=apple_connect)
        patcher.start()
        self.addCleanup(patcher.stop)

        # The returned connection is read-only, sees outside commits (prune relies on data_version), and does
        # not checkpoint them into the database on close even when the writer died and it is the last one left.
        strip_sidecars()
        modes.clear()
        ro = mod.open_readonly_sqlite(sdb)
        self.assertEqual(modes, ["ro", "rw", "ro"])
        with closing(ro):
            version = ro.execute("PRAGMA data_version").fetchone()[0]
            ro.execute("PRAGMA query_only=OFF")
            with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                ro.execute("DELETE FROM conversation_summaries")
            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import os, sqlite3, sys; c = sqlite3.connect(sys.argv[1]); "
                    "c.execute(\"UPDATE conversation_summaries SET title = 'x' WHERE title = 'Active'\"); "
                    "c.commit(); os.kill(os.getpid(), 9)",
                    str(sdb),
                ],
                check=False,
            )
            self.assertNotEqual(ro.execute("PRAGMA data_version").fetchone()[0], version)
            main_before = sdb.read_bytes()
        self.assertEqual(sdb.read_bytes(), main_before)
        self.assertGreater(Path(f"{sdb}-wal").stat().st_size, 0)

        # Index pruning works end to end from the same on-disk state, observer connection included.
        strip_sidecars()
        modes.clear()
        self.assertEqual(mod.prune_summaries_db(acps[0], [u_orphan])[0], 1)
        self.assertEqual(modes[:3], ["ro", "rw", "ro"])
        self.assertNotIn(u_orphan, mod.read_summary_index(acps[0])[1])

        # Never open read-write next to an existing -wal / -journal, on another user's database (root would
        # leave sidecars the owner cannot write), or for a missing file.
        def assert_no_fallback(db, message="unable to open"):
            existing = sidecars(db)
            modes.clear()
            with self.assertRaisesRegex(sqlite3.OperationalError, message):
                mod.open_readonly_sqlite(db)
            self.assertEqual(set(modes), {"ro"})
            self.assertEqual(sidecars(db), existing)

        strip_sidecars()
        with mock.patch.object(mod.os, "geteuid", return_value=os.geteuid() + 1):
            assert_no_fallback(state_db)
        journal = Path(f"{state_db}-journal")
        journal.write_bytes(b"")
        assert_no_fallback(state_db)
        journal.unlink()
        wal = Path(f"{state_db}-wal")
        wal.symlink_to(self.root / "missing-wal-target")
        assert_no_fallback(state_db)
        wal.unlink()
        state_db.unlink()
        assert_no_fallback(state_db)

    def test_scoped_build_plan_disk_ids_and_measure_skip(self):
        t = self.root / "t_scoped_plan"
        u_orphan = "33333333-3333-3333-3333-000000000077"
        acps, del_ids = make_fixture(t, del_sizes=(512, 1024), orphan_ids=(u_orphan,))
        acp = acps[0]
        _, full_reps = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen = [s for s in full_reps[0].sessions if s.uuid == del_ids[0]]

        # (1) reverify mode measures only chosen sessions (skips active + unselected deleted sessions).
        measured_paths = []
        real_measure = mod.measure_paths

        def spy_measure(paths, inode_sink=None):
            measured_paths.append([p.name for p in paths])
            return real_measure(paths, inode_sink=inode_sink)

        with mock.patch.object(mod, "measure_paths", side_effect=spy_measure):
            approved, blocked = mod.reverify_before_execute(t, mod.Translator("en"), chosen, skip_lsof=True)
        self.assertEqual(len(approved), 1)
        self.assertEqual(blocked, [])
        self.assertEqual(len(measured_paths), 1)
        self.assertTrue(all(del_ids[0] in name for name in measured_paths[0]))

        # (2) index mode skips measure_paths completely yet preserves disk_ids so a session reappearing during backup blocks prune.
        measured_paths.clear()
        orig_backup = mod.backup_summaries_to_trash

        def reappear_during_backup(acp_dir, **kw):
            bname = orig_backup(acp_dir, **kw)
            (acp_dir / "conversations" / f"{u_orphan}.db").write_bytes(b"back")
            return bname

        with mock.patch.object(mod, "measure_paths", side_effect=spy_measure), mock.patch.object(
            mod, "backup_summaries_to_trash", side_effect=reappear_during_backup
        ):
            out = mod._run_cleanup(t, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en"))
        self.assertEqual(measured_paths, [])
        self.assertEqual(out.pruned_rows, 0)
        self.assertTrue(out.has_errors)
        conn = sqlite3.connect(acp / "conversation_summaries.db")
        try:
            ids = {r[0] for r in conn.execute("SELECT conversation_id FROM conversation_summaries").fetchall()}
        finally:
            conn.close()
        self.assertIn(u_orphan, ids)

    def test_extract_uuids_matches_plain_regex_on_random_text(self):
        rng = random.Random(7)
        for _ in range(20000):
            u = str(uuid.UUID(int=rng.getrandbits(128)))
            v = str(uuid.UUID(int=rng.getrandbits(128)))
            parts = [u, v, u[:9], u[9:], v[:8], v[24:], u.upper(), "-", "_", "a", " ", "\u00e9", "0123-4567-"]
            text = "".join(rng.choice(parts) for _ in range(6))
            self.assertEqual(mod.extract_uuids(text), set(mod.UUID_RE.findall(text)), text)
        self.assertEqual(mod.extract_uuids(f"{u} {v}", exclude=(u,)), {v})

    def test_fork_call_falls_back_inline_and_leaves_no_child(self):
        parent = os.getpid()
        job = mod._ForkCall(os.getpid)
        child = job._pid
        self.assertEqual(job.result(), child)
        self.assertNotEqual(child, parent)

        def die_in_child():
            if os.getpid() != parent:
                os.kill(os.getpid(), signal.SIGKILL)
            return "inline"

        def raise_in_child():
            if os.getpid() != parent:
                raise ValueError("child only")
            return "inline"

        for fn in (die_in_child, raise_in_child, lambda: threading.Lock() and "inline"):
            self.assertEqual(mod._ForkCall(fn).result(), "inline")

        old_handler = signal.signal(signal.SIGCHLD, signal.SIG_IGN)  # the kernel then reaps children itself
        try:
            self.assertNotEqual(mod._ForkCall(os.getpid).result(), parent)
        finally:
            signal.signal(signal.SIGCHLD, old_handler)

        slow = mod._ForkCall(lambda: time.sleep(60))
        slow_pid = slow._pid
        slow.close()
        with self.assertRaises(ProcessLookupError):
            os.kill(slow_pid, 0)

        stop = threading.Event()
        t = threading.Thread(target=stop.wait)
        t.start()
        try:
            self.assertEqual(mod._ForkCall(os.getpid).result(), parent)
        finally:
            stop.set()
            t.join()

    def test_launcher_caches_compiled_code_and_notices_edits(self):
        app_dir = self.root / "it's an app"
        app_dir.mkdir()
        app = app_dir / "t3-session-cleaner"
        shutil.copy(SCRIPT, app)
        cwd = self.root / "cwd_shadow"
        cwd.mkdir()
        for name in ("importlib", "json", "argparse"):
            (cwd / f"{name}.py").write_text("raise SystemExit('imported from the current directory')\n")

        def version(cmd=(str(app),), **env):
            r = subprocess.run([*cmd, "-V"], env={**self.env, **env}, cwd=cwd, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout.split()[-1]

        def cached():
            return {p: p.stat().st_mtime_ns for p in Path(self.env["XDG_CACHE_HOME"]).rglob("*") if p.is_file()}

        self.assertEqual(version(), mod.__version__)
        first = cached()
        self.assertEqual([p.suffix for p in first], [".pyc"])
        self.assertEqual(version(), mod.__version__)
        self.assertEqual(cached(), first, "the second launch must reuse the compiled code")
        self.assertEqual(list(app_dir.iterdir()), [app])

        pyc = next(iter(first))
        stamp = pyc.stat()
        pyc.write_bytes(pyc.read_bytes()[:400_000])  # what a full disk can leave behind
        self.assertEqual(version(), mod.__version__)
        self.assertLess(pyc.stat().st_size, stamp.st_size)

        app.write_text(app.read_text(encoding="utf-8").replace(f'__version__ = "{mod.__version__}"', '__version__ = "99.10.0"'), encoding="utf-8")
        self.assertEqual(version(), "99.10.0")
        self.assertEqual(version(XDG_CACHE_HOME="/dev/null/unwritable"), "99.10.0")
        self.assertEqual(version(cmd=(sys.executable, str(app))), "99.10.0")

    def test_readonly_open_survives_a_neighbour_recreating_the_wal(self):
        """Apple's SQLite: start-up scans open the database at the same moment, and one of them has to recreate -wal."""
        db = self.root / "race.sqlite"
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("CREATE TABLE t(a)")
        real_connect, calls = sqlite3.connect, []

        def connect(*args, **kwargs):
            calls.append(args[0])
            if len(calls) == 1:
                Path(f"{db}-wal").touch()
                raise sqlite3.OperationalError("unable to open database file")
            return real_connect(*args, **kwargs)

        with mock.patch.object(mod.sqlite3, "connect", connect), closing(mod.open_readonly_sqlite(db)):
            pass
        self.assertEqual([c.endswith("mode=ro") for c in calls], [True, True])

    def test_startup_forks_every_child_before_touching_sqlite(self):
        """Apple's SQLite crashes in a child forked after the parent has used SQLite."""
        t = self.root / "t_fork_order"
        make_fixture(t, del_sizes=(512,))
        pi_home = self.root / "pi_fork_order"
        (pi_home / "sessions").mkdir(parents=True)
        events = []
        real_connect = sqlite3.connect

        class InlineCall:
            _pid = 0

            def __init__(self, fn):
                events.append("fork")
                self.result = fn

            def close(self):
                pass

        def connect(*args, **kwargs):
            events.append("sqlite")
            return real_connect(*args, **kwargs)

        base = ["--t3-home", str(t), "--pi-home", str(pi_home), "--pi", "deleted", "--enable", "antigravity", "--skip-lsof"]
        for mode in ("-n", "-i"):
            events.clear()
            with mock.patch.dict(os.environ, self.env), mock.patch.object(mod, "_ForkCall", InlineCall), \
                    mock.patch.object(mod.sqlite3, "connect", connect), \
                    mock.patch.object(mod, "run_interactive_menu", return_value=0), \
                    redirect_stdout(io.StringIO()):
                mod.main([*base, mode])
            self.assertEqual(events[:4], ["fork"] * 3 + ["sqlite"], mode)
            self.assertNotIn("fork", events[3:], mode)

    def test_cold_database_is_paged_in_and_a_cached_one_is_not(self):
        t = self.root / "t_prefetch"
        make_fixture(t)
        db = t / "userdata" / "statev2.sqlite"
        tables = ["orchestration_v2_projection_subagents", "orchestration_v2_projection_run_attempts"]
        for elapsed, names, expected in ((0.0001, tables, 0), (0.01, tables, 2), (0.01, ["no_such_table"], 0)):
            pool = mock.Mock()
            with mock.patch.object(mod.time, "perf_counter", side_effect=[0.0, elapsed]):
                mod._prefetch_cold_state_db(pool, db, names)
            self.assertEqual(pool.submit.call_count, expected)
            for call in pool.submit.call_args_list:
                call[0][0](*call[0][1:])

        with closing(sqlite3.connect(db, isolation_level=None)) as holder:
            holder.execute("BEGIN EXCLUSIVE")
            pool, started = mock.Mock(), time.monotonic()
            mod._prefetch_cold_state_db(pool, db, tables)
            self.assertLess(time.monotonic() - started, 2, "only the real read may wait for a lock")
            pool.submit.assert_not_called()

    def test_startup_notice_is_wiped_before_the_dashboard_or_an_error(self):
        t = self.root / "t_notice"
        make_fixture(t, del_sizes=(512,))
        cmd = [str(SCRIPT), "--t3-home", str(t), "--skip-lsof", "--lang", "en"]
        rc, caps = run_pty(cmd, self.env, steps=[b"q"])
        self.assertEqual(rc, 0)
        before, _, _ = caps[0].partition("\x1b[?1049h")
        self.assertIn("Scanning sessions…", before)
        self.assertIn("\r\x1b[K", before.partition("Scanning sessions…")[2])

        with closing(sqlite3.connect(t / "userdata" / "statev2.sqlite")) as conn:
            conn.execute("DROP TABLE orchestration_v2_projection_provider_threads")
            conn.commit()
        rc, caps = run_pty(cmd, self.env)
        self.assertEqual(rc, 2)
        out = "".join(caps)
        self.assertLess(out.index("\r\x1b[K"), out.index("ERROR"))

    def test_open_session_dir_in_own_measuring_child_is_not_in_use(self):
        acp = self.root / "t_own_child" / "antigravity-acp"
        uid = "33333333-3333-3333-3333-000000000001"
        spec = {acp: (f"{acp}/", set(), {(5, 7): {uid}})}

        def open_uuids(pid):
            _, per = mod._darwin_parse_lsof_batch(
                f"p{pid}\nf3\nD0x5\ni7\nn{acp}/brain/{uid}\n", owner_canon=None, owner_ident=None, check_owner_open=False,
                profile_specs=spec, need_summaries=False, need_session_handles=True,
            )
            return per[acp][0]

        seen = {}

        def scan_one(key, extra):
            pid = extra["measure_jobs"][0]._pid
            seen[key] = (pid, open_uuids(pid), open_uuids(1))
            return []

        mod._run_scans(self.root / "t_own_child", ["antigravity"], scan_one)
        pid, during, foreign = seen["antigravity"]
        self.assertEqual((during, foreign), (set(), {uid}))
        self.assertEqual(open_uuids(pid), {uid}, "a pid reused after the scan must count again")

    def test_premeasured_sessions_match_inline_scan(self):
        t = self.root / "t_premeasure"
        acps, del_ids = make_fixture(t, del_sizes=(512, 1024, 2048))

        def rows(jobs):
            _, reps = mod.build_plan(
                t, include_superseded=True, include_unknown=True, min_age_hours=0, skip_lsof=True, measure_jobs=jobs,
            )
            return [(s.uuid, s.category, s.size_bytes, s.latest_mtime, s.paths) for r in reps for s in r.sessions]

        inline = rows(())
        real_measure = mod.measure_paths
        for parts in (1, 2):
            jobs = mod._fork_antigravity_measure(t, parts)
            with mock.patch.object(mod, "measure_paths", side_effect=AssertionError("must reuse the children's results")):
                self.assertEqual(rows(jobs), inline)

        # A session that gained a file after the children listed it is measured again.
        jobs = mod._fork_antigravity_measure(t, 1)
        stale = jobs[0].result()
        (acps[0] / "conversations" / f"{del_ids[0]}.db-wal").write_bytes(b"x" * 77)
        with mock.patch.object(jobs[0], "result", return_value=stale), \
                mock.patch.object(mod, "measure_paths", side_effect=real_measure) as spy:
            sizes = {r[0]: r[2] for r in rows(jobs)}
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(sizes[del_ids[0]], dict((r[0], r[2]) for r in inline)[del_ids[0]] + 77)

    def test_darwin_lsof_batch_partial_rc1_stderr_casing_nonascii_and_mmap(self):
        # (1) Multi-target lsof returning rc=1 with empty stderr AND matching stdout must still report open handles.
        t = self.root / "t_lsof_batch"
        acps, del_ids = make_fixture(t, del_sizes=(512,))
        acp = acps[0]
        state_db = t / "userdata" / "statev2.sqlite"
        st_db = os.stat(state_db)
        sdb = acp / "conversation_summaries.db"
        st_sdb = os.stat(sdb)
        canon_acp = mod._canonical_fs_path(acp)
        fake_out = (
            f"p{os.getpid() + 7}\n"
            f"f3\nD{hex(st_db.st_dev)}\ni{st_db.st_ino}\nn{mod._canonical_fs_path(state_db)}\n"
            f"f4\nD{hex(st_sdb.st_dev)}\ni{st_sdb.st_ino}\nn{canon_acp}/conversation_summaries.db\n"
            f"f5\nD0x1\ni999999\nn{canon_acp}/conversations/{del_ids[0]}.db\n"
        )

        class _FakeProc:
            def __init__(self, rc, out, err):
                self._res = (rc, out, err, None)

            def wait(self):
                return self._res

            def close(self):
                pass

        specs = {acp: (canon_acp.rstrip("/") + "/", mod._collect_acp_summary_inodes(acp), {})}
        s_open, s_err, per_p = mod._darwin_finish_lsof_batch(
            _FakeProc(1, fake_out, ""),
            None,
            is_global=False,
            owner_canon=mod._canonical_fs_path(state_db),
            owner_ident=(st_db.st_dev & 0xFFFFFFFF, st_db.st_ino),
            check_owner_open=True,
            profile_specs=specs,
            need_summaries=True,
            need_session_handles=True,
        )
        self.assertEqual((s_open, s_err), (True, None))
        self.assertEqual(per_p[acp], ({del_ids[0]}, True, None))

        # (2) Non-empty stderr (e.g. unreadable dir warning when -w is NOT passed) must fail closed on both owner & profile.
        s_open2, s_err2, per_p2 = mod._darwin_finish_lsof_batch(
            _FakeProc(1, "", "lsof: WARNING: can't opendir: Permission denied\n"),
            None,
            is_global=False,
            owner_canon=mod._canonical_fs_path(state_db),
            owner_ident=(st_db.st_dev & 0xFFFFFFFF, st_db.st_ino),
            check_owner_open=True,
            profile_specs=specs,
            need_summaries=True,
            need_session_handles=True,
        )
        self.assertFalse(s_open2)
        self.assertIn("Permission denied", s_err2 or "")
        self.assertIn("Permission denied", per_p2[acp][2] or "")

        # (3) Global lsof exiting non-zero fails closed even with empty stderr.
        s_open3, s_err3, per_p3 = mod._darwin_finish_lsof_batch(
            _FakeProc(1, "", ""),
            None,
            is_global=True,
            owner_canon=mod._canonical_fs_path(state_db),
            owner_ident=(st_db.st_dev & 0xFFFFFFFF, st_db.st_ino),
            check_owner_open=True,
            profile_specs=specs,
            need_summaries=True,
            need_session_handles=True,
        )
        self.assertFalse(s_open3)
        self.assertIn("exited with code 1", s_err3 or "")
        self.assertIn("exited with code 1", per_p3[acp][2] or "")

        if sys.platform != "darwin":
            return

        # (4) Real macOS: non-ASCII path under LC_ALL=C, case-mismatched path on APFS, and mmap-after-close-fd detection.
        non_ascii_root = self.root / "测试_café_root"
        acps_na, del_na = make_fixture(non_ascii_root, del_sizes=(4096,))
        acp_na = acps_na[0]
        target_db = acp_na / "conversations" / f"{del_na[0]}.db"
        mmap_code = (
            "import mmap, os, sys, time; "
            "fd = os.open(sys.argv[1], os.O_RDONLY); "
            "mm = mmap.mmap(fd, 0, access=mmap.ACCESS_READ); "
            "os.close(fd); "
            "print('READY', flush=True); "
            "time.sleep(15)"
        )
        holder = subprocess.Popen([sys.executable, "-c", mmap_code, str(target_db)], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "READY")
            with mock.patch.dict(os.environ, {"LC_ALL": "C"}, clear=False):
                _, reps_na = mod.build_plan(
                    non_ascii_root, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=False
                )
            by_id = {s.uuid: s for s in reps_na[0].sessions}
            self.assertTrue(by_id[del_na[0]].locked)

            # Verify case-mismatched path still matches via F_GETPATH on case-insensitive APFS.
            upper_root = self.root / "测试_CAFÉ_ROOT"
            if upper_root.exists():
                self.assertEqual(mod._canonical_fs_path(upper_root), mod._canonical_fs_path(non_ascii_root))
        finally:
            holder.terminate()
            holder.wait()
            if holder.stdout is not None:
                holder.stdout.close()

    def test_sql_pushdown_collate_binary_and_null_status_preservation(self):
        t = self.root / "t_sql_nocase"
        make_fixture(t, del_sizes=())
        db = t / "userdata" / "statev2.sqlite"
        u_upper = "aaaa1111-1111-1111-1111-000000000001"
        u_null = "aaaa1111-1111-1111-1111-000000000002"
        u_lower = "aaaa1111-1111-1111-1111-000000000003"
        u_res_native = "aaaa1111-1111-1111-1111-000000000004"
        conn = sqlite3.connect(db)
        try:
            conn.execute("DROP TABLE orchestration_v2_projection_context_handoffs")
            conn.execute(
                "CREATE TABLE orchestration_v2_projection_context_handoffs "
                "(thread_id TEXT, status TEXT COLLATE NOCASE, payload_json TEXT)"
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_context_handoffs VALUES (?,?,?)",
                ("t-act", "READY", json.dumps({"nativeId": u_upper})),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_context_handoffs VALUES (?,?,?)",
                ("t-act", None, json.dumps({"nativeId": u_null})),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_context_handoffs VALUES (?,?,?)",
                ("t-act", "ready", json.dumps({"nativeId": u_lower})),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_context_transfers VALUES (?,?,?,?)",
                ("t-act", "t-act", "resolved_native", json.dumps({"nativeId": u_res_native})),
            )
            conn.commit()
        finally:
            conn.close()

        state = mod.load_t3_state(db)
        self.assertIn(u_upper, state.active_uuids)
        self.assertIn(u_null, state.active_uuids)
        self.assertIn(u_res_native, state.active_uuids)
        self.assertNotIn(u_lower, state.active_uuids)

    def test_linux_single_pass_plan_probes_and_ps_short_circuit(self):
        # (1) _index_usage short-circuits ps when summaries_open is True while preserving lsof error.
        t = self.root / "t_linux_batch"
        acps, del_ids = make_fixture(t, del_sizes=(512,), multi_profile=True)
        rep_busy = mod.ProfileReport(
            "antigravity", "p0", acps[0], lsof_error="kept lsof err",
            index=mod.AntigravityIndexState(summaries_open=True),
        )
        with mock.patch.object(mod, "is_profile_in_use_by_process", side_effect=AssertionError("ps must short-circuit")):
            self.assertEqual(mod._index_usage(rep_busy), (True, "kept lsof err"))

        # (2) Linux single-pass /proc scan detects owner_db, multi-profile summaries/sessions/cmdline, and skips sessions in index mode.
        fake_proc = self.root / "fake_proc_batch"
        (fake_proc / str(os.getpid()) / "fd").mkdir(parents=True)
        pid_dir = fake_proc / "424242"
        (pid_dir / "fd").mkdir(parents=True)
        owner_db = t / "userdata" / "server-owner.sqlite"
        os.symlink(str(owner_db.resolve()), pid_dir / "fd" / "3")
        os.symlink(str((acps[0] / "conversation_summaries.db").resolve()), pid_dir / "fd" / "4")
        os.symlink(str((acps[1] / "conversations" / f"{del_ids[0]}.db").resolve()), pid_dir / "fd" / "5")
        (pid_dir / "cmdline").write_bytes(f"agy\x00--profile={acps[1].parent}\x00".encode("utf-8"))

        s_open, s_err, per_p, procs = mod._linux_inspect_plan_probes(
            owner_db,
            check_owner_open=True,
            profile_inodes={acps[0]: {}, acps[1]: {}},
            need_summaries=True,
            need_session_handles=False,
            check_procs=True,
            proc_root=fake_proc,
        )
        self.assertEqual((s_open, s_err), (True, None))
        self.assertEqual(per_p[acps[0]], (set(), True, None))
        self.assertEqual(per_p[acps[1]], (set(), False, None))
        self.assertEqual(procs[acps[0].parent], (False, None))
        self.assertEqual(procs[acps[1].parent], (True, None))

        _, _, per_p_full, _ = mod._linux_inspect_plan_probes(
            owner_db,
            check_owner_open=True,
            profile_inodes={acps[0]: {}, acps[1]: {}},
            need_summaries=True,
            need_session_handles=True,
            check_procs=False,
            proc_root=fake_proc,
        )
        self.assertEqual(per_p_full[acps[1]][0], {del_ids[0]})

    def test_tui_progress_card_and_buffered_input_flush(self):
        # Verify progress stage cards appear and buffered keypresses during cleanup do not confirm a follow-up action.
        t = self.root / "t_tui_progress_flush"
        acps, del_ids = make_fixture(t, del_sizes=(4096,), del_age_hours=72.0)
        acp = acps[0]
        # Add a second deleted session inside cooldown so Deep clean stays actionable after Standard clean finishes.
        u_cd = "22222222-2222-2222-2222-000000000088"
        c_t3 = sqlite3.connect(t / "userdata" / "statev2.sqlite")
        c_t3.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
            ("t-cd2", "Second", "antigravity", "antigravity", None, iso_utc_ago(1.0)),
        )
        c_t3.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?)",
            ("t-cd2", "antigravity", f"native-thread:{u_cd}", json.dumps({"nativeThreadRef": {"driver": "antigravity", "nativeId": u_cd}})),
        )
        c_t3.commit()
        c_t3.close()
        second_db = acp / "conversations" / f"{u_cd}.db"
        second_db.write_bytes(b"D" * 2048)

        started = self.root / "trash_slow.started"
        slow_trash = self.root / "slow_trash_flush"
        slow_trash.write_text(
            f"#!/bin/sh\n"
            f"if [ \"$1\" = \"--stopOnError\" ]; then shift; fi\n"
            f"case \"$1\" in *summaries-backup*) ;; *)\n"
            f"  : > {str(started)!r}\n"
            f"  sleep 0.35\n"
            f"  ;; esac\n"
            f"exec {str(self.trash_stub)!r} \"$@\"\n",
            encoding="utf-8",
        )
        slow_trash.chmod(0o755)
        env = {**self.env, "T3_CLEAN_TRASH_BIN": str(slow_trash)}

        captured_mid = bytearray()

        def confirm_and_spam_keys(_proc, master):
            os.write(master, b"y")
            deadline = time.time() + 4.0
            spammed = False
            while time.time() < deadline:
                if not spammed and started.exists():
                    # Impatient keypresses arriving mid-cleanup must be flushed before returning to home menu.
                    os.write(master, b"\ry")
                    spammed = True
                if select.select([master], [], [], 0.03)[0]:
                    chunk = os.read(master, 65536)
                    if not chunk:
                        break
                    captured_mid.extend(chunk)
                    if "已移入废纸篓 1 个会话" in strip_ansi(captured_mid.decode("utf-8", errors="replace")):
                        break

        rc, caps = run_pty(
            [str(SCRIPT), "--t3-home", str(t), "--skip-lsof", "--lang", "zh"],
            env,
            cols=92,
            rows=26,
            steps=[
                (b"\r", "移入废纸篓 · 1 个会话"),
                confirm_and_spam_keys,
                (b"r", "已重新扫描磁盘与运行状态"),
                b"q",
            ],
        )
        self.assertEqual(rc, 0)
        mid_all = strip_ansi(captured_mid.decode("utf-8", errors="replace") + caps[2])
        self.assertIn("已移入废纸篓 1 个会话", mid_all)
        self.assertIn("正在处理", mid_all)
        self.assertIn("正在复检并移入废纸篓", mid_all)
        self.assertIn("正在备份并同步索引", mid_all)
        self.assertIn("正在刷新状态", mid_all)
        ref_all = strip_ansi(caps[3])
        self.assertIn("正在刷新状态", ref_all)
        # Buffered "\ry" must NOT have triggered Deep clean on the second session!
        self.assertTrue(second_db.exists())
        self.assertFalse((acp / "conversations" / f"{del_ids[0]}.db").exists())

    def test_async_subprocess_pipe_own_pid_exclusion_progress_sigint_and_u2028(self):
        # (1) A1: _AsyncSubprocess drains large (>1 MB) stdout via PIPE without using TMPDIR.
        big_code = "import sys; sys.stdout.write('x' * 1200000); sys.stdout.flush()"
        with mock.patch.dict(os.environ, {"TMPDIR": "/nonexistent_tmpdir_should_not_be_used"}, clear=False):
            proc = mod._AsyncSubprocess([sys.executable, "-c", big_code])
            rc, out, err, run_err = proc.wait()
        self.assertEqual((rc, err, run_err), (0, "", None))
        self.assertEqual(len(out), 1200000)

        # (2) A2 & A5: _darwin_parse_lsof_batch ignores own-PID session handles (e.g. overlapped scandir fd)
        #     and splits on '\n' only so U+2028 in paths does not break matching.
        t = self.root / "t_a2_a5"
        acps, del_ids = make_fixture(t, del_sizes=(512,))
        acp = acps[0]
        canon_acp = mod._canonical_fs_path(acp)
        specs = {acp: (canon_acp.rstrip("/") + "/", mod._collect_acp_summary_inodes(acp), {})}
        own_and_u2028_out = (
            f"p{os.getpid()}\n"
            f"f9\nn{canon_acp}/brain/{del_ids[0]}\n"
            f"p{os.getpid() + 5}\n"
            f"f10\nn{canon_acp}/conversations/{del_ids[0]}.db\u2028extra\n"
        )
        _, parsed_own_only = mod._darwin_parse_lsof_batch(
            f"p{os.getpid()}\nf9\nn{canon_acp}/brain/{del_ids[0]}\n",
            owner_canon=None,
            owner_ident=None,
            check_owner_open=False,
            profile_specs=specs,
            need_summaries=False,
            need_session_handles=True,
        )
        self.assertEqual(parsed_own_only[acp][0], set())

        _, parsed_u2028 = mod._darwin_parse_lsof_batch(
            own_and_u2028_out,
            owner_canon=None,
            owner_ident=None,
            check_owner_open=False,
            profile_specs=specs,
            need_summaries=False,
            need_session_handles=True,
        )
        self.assertEqual(parsed_u2028[acp][0], {del_ids[0]})

        ps_u2028 = f"{os.getpid() + 5} agy \u2028 --profile={acp.parent.resolve()}\n"
        self.assertEqual(mod._darwin_parse_ps_output(ps_u2028, [acp.parent])[acp.parent], (True, None))

        # (3) A2 real macOS overlapped build_plan on a large brain/ tree must never self-lock own scandir fd.
        if sys.platform == "darwin":
            t_big = self.root / "t_big_brain_no_self_lock"
            acps_big, del_big = make_fixture(t_big, del_sizes=(512,) * 15, del_age_hours=72.0)
            acp_big = acps_big[0]
            for uid in del_big:
                bdir = acp_big / "brain" / uid
                bdir.mkdir(parents=True, exist_ok=True)
                for idx in range(40):
                    (bdir / f"f{idx}.txt").write_bytes(b"a")
            for _ in range(5):
                _, reps_big = mod.build_plan(
                    t_big, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=False
                )
                self.assertEqual([s.uuid for s in reps_big[0].sessions if s.locked], [])

        # (4) A3: KeyboardInterrupt raised inside on_progress at stage_index_prune is caught and keeps trashed outcome.
        t_int = self.root / "t_a3_progress_int"
        make_fixture(t_int, del_sizes=(512,), del_age_hours=72.0)
        _, reps_int = mod.build_plan(t_int, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen_int = [s for s in reps_int[0].sessions if s.selected]
        tr_en = mod.Translator("en")

        def interrupt_on_index(msg: str) -> None:
            if msg == tr_en("stage_index_prune"):
                raise KeyboardInterrupt()

        out_int = mod._run_cleanup(
            t_int, chosen_int, prune_summaries=True, prune_only_cleaned=True,
            skip_lsof=True, st=mod.Style(False), tr=tr_en, on_progress=interrupt_on_index,
        )
        self.assertEqual(out_int.exit_code, 130)
        self.assertEqual(out_int.cleaned_count, 1)
        self.assertTrue(any("t3-session-cleaner-" in line for line in out_int.stdout_lines))

    def test_live_t3_owner_visibility_proof_allows_idle_and_blocks_invisible_or_agy(self):
        u_active = "11111111-1111-1111-1111-111111111111"
        u_orphan = "33333333-3333-3333-3333-000000000001"
        jpb_orig = self._pb_summary_entry(u_active, b"act") + self._pb_summary_entry(u_orphan, b"orp")

        # (1) T3 holds server-owner.sqlite lock AND is visible in the same PID namespace with no agy -> index prune succeeds!
        t_vis = self.root / "t_live_t3_vis"
        acps_v, _ = make_fixture(t_vis, del_sizes=(), orphan_ids=(u_orphan,))
        acp_v = acps_v[0]
        owner_v = t_vis / "userdata" / "server-owner.sqlite"
        sdb_v = acp_v / "conversation_summaries.db"
        jpb_v = acp_v / mod.JETBOX_SUMMARIES_FILENAME
        jpb_v.write_bytes(jpb_orig)

        holder_vis = self._spawn_owner_lock_holder(owner_v)
        try:
            _, reps_v = mod.build_plan(t_vis, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=False)
            self.assertIsNone(reps_v[0].index.index_visibility_error)
            snap_v = mod.build_menu_snapshot(reps_v)
            self.assertFalse(snap_v.profiles_busy)
            self.assertEqual(snap_v.prunable_orphan_cnt, 1)
            out_v = mod._run_cleanup(t_vis, [], prune_summaries=True, skip_lsof=False, st=mod.Style(False), tr=mod.Translator("en"))
            self.assertEqual((out_v.exit_code, out_v.pruned_rows), (0, 1), out_v.stderr_lines)
            self.assertNotIn(u_orphan, mod.read_summary_index(acp_v)[1])
            self.assertEqual(jpb_v.read_bytes(), self._pb_summary_entry(u_active, b"act"))
        finally:
            self._stop_holder(holder_vis)

        # (2) Linux: visible T3 owner fd + agy process present ONLY in cmdline (zero index fds) -> blocked as busy.
        t_cmd = self.root / "t_linux_cmdline_only"
        acps_c, _ = make_fixture(t_cmd, del_sizes=(), orphan_ids=(u_orphan,))
        acp_c = acps_c[0]
        owner_c = t_cmd / "userdata" / "server-owner.sqlite"
        fake_proc = self._make_fake_proc("fake_proc_vis_cmdline")
        t3_pid = str(os.getpid() + 60001)
        (fake_proc / t3_pid / "fd").mkdir(parents=True)
        (fake_proc / t3_pid / "fd" / "25").symlink_to(owner_c.resolve())
        agy_pid = str(os.getpid() + 60002)
        (fake_proc / agy_pid / "fd").mkdir(parents=True)
        (fake_proc / agy_pid / "cmdline").write_bytes(
            b"agy\x00acp\x00--gemini-dir\x00" + str(acp_c.parent.resolve()).encode("utf-8") + b"\x00"
        )

        holder_c = self._spawn_owner_lock_holder(owner_c)
        try:
            with mock.patch.object(sys, "platform", "linux"), mock.patch.dict(
                os.environ, {"T3_CLEAN_PROC_ROOT": str(fake_proc)}, clear=False
            ):
                _, reps_c = mod.build_plan(t_cmd, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
                self.assertIsNone(reps_c[0].index.index_visibility_error)
                self.assertFalse(reps_c[0].index.summaries_open)
                self.assertTrue(reps_c[0].index.proc_in_use)
                snap_c = mod.build_menu_snapshot(reps_c)
                self.assertEqual((snap_c.prunable_orphan_cnt, snap_c.busy_orphan_cnt), (0, 1))
                # Even with --skip-lsof, index safety probes still run and refuse to mutate the DB!
                out_c = mod._run_cleanup(t_cmd, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en"))
                self.assertEqual((out_c.exit_code, out_c.pruned_rows), (0, 0))
                self.assertIn(u_orphan, mod.read_summary_index(acp_c)[1])
                self.assertTrue(any("Antigravity (agy)" in line for line in out_c.stdout_lines))

                # Removing agy while keeping visible T3 owner fd unblocks Linux prune even with --skip-lsof.
                shutil.rmtree(fake_proc / agy_pid)
                out_c2 = mod._run_cleanup(t_cmd, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en"))
                self.assertEqual((out_c2.exit_code, out_c2.pruned_rows), (0, 1), out_c2.stderr_lines)
                self.assertNotIn(u_orphan, mod.read_summary_index(acp_c)[1])
        finally:
            self._stop_holder(holder_c)

    def test_multi_profile_partial_busy_and_tui_busy_enter_rescan(self):
        u_orphan = "33333333-3333-3333-3333-000000000001"
        t_mp = self.root / "t_mp_partial"
        acps, _ = make_fixture(t_mp, del_sizes=(), orphan_ids=(u_orphan,), multi_profile=True)
        acp_a, acp_b = acps

        # Profile A has an agy process referencing its profile dir; Profile B is idle.
        agy_a = subprocess.Popen(
            [sys.executable, "-c", "import sys, time; print('READY', flush=True); time.sleep(30)",
             "--gemini-dir", str(acp_a.parent.resolve())],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(agy_a.stdout.readline().strip(), "READY")
            _, reps = mod.build_plan(t_mp, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=False)
            snap = mod.build_menu_snapshot(reps)
            self.assertEqual((snap.prunable_orphan_cnt, snap.busy_orphan_cnt), (1, 1))
            self.assertIn(acp_b, snap.ready_acps)
            self.assertIn(acp_a, snap.busy_acps)
            self.assertEqual(mod.can_prune_summaries_now(reps, snap, [], only_cleaned=False), (True, 1, None))

            card_zh = "\n".join(mod._render_home_card(snap, 92, mod.make_style(True), mod.Translator("zh")))
            card_en = "\n".join(mod._render_home_card(snap, 92, mod.make_style(True), mod.Translator("en")))
            self.assertIn("1 条索引", card_zh)
            self.assertIn("1 idx", card_en)

            out = mod._run_cleanup(t_mp, [], prune_summaries=True, skip_lsof=False, st=mod.Style(False), tr=mod.Translator("en"))
            self.assertEqual((out.exit_code, out.pruned_rows), (0, 1), out.stderr_lines)
            self.assertIn(u_orphan, mod.read_summary_index(acp_a)[1])
            self.assertNotIn(u_orphan, mod.read_summary_index(acp_b)[1])
            self.assertTrue(any("Antigravity (agy)" in line for line in out.stdout_lines))
        finally:
            agy_a.terminate()
            agy_a.wait(timeout=3)
            agy_a.stdout.close()
            agy_a.stderr.close()

        # TUI: when the only profile is busy with agy, stopping agy and pressing Enter on "Prune index" auto-rescans into confirm.
        t_tui = self.root / "t_tui_busy_enter"
        acps_t, _ = make_fixture(t_tui, del_sizes=(), orphan_ids=(u_orphan,))
        acp_t = acps_t[0]
        agy_t = subprocess.Popen(
            [sys.executable, "-c", "import sys, time; print('READY', flush=True); time.sleep(30)",
             "--gemini-dir", str(acp_t.parent.resolve())],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(agy_t.stdout.readline().strip(), "READY")

            def stop_agy(_proc, _master):
                agy_t.terminate()
                agy_t.wait(timeout=3)

            rc, caps = run_pty(
                [str(SCRIPT), "--t3-home", str(t_tui), "--lang", "en"],
                self.env,
                cols=92,
                rows=26,
                steps=[
                    # Initial cursor lands on Select manually (slot 4) when Clean eligible is blocked; move up 1 to Clean eligible (slot 3).
                    (b"\x1b[A", "agy running"),
                    stop_agy,
                    (b"\r", "Back up and prune ~1 stale index"),
                    (b"y", "Pruned 1 stale index"),
                    b"q",
                ],
            )
            self.assertEqual(rc, 0)
            self.assertNotIn(u_orphan, mod.read_summary_index(acp_t)[1])
        finally:
            if agy_t.poll() is None:
                agy_t.terminate()
                agy_t.wait(timeout=3)
            agy_t.stdout.close()
            agy_t.stderr.close()

    def test_pb_last_moment_drift_before_replace_aborts_and_cleans_temp(self):
        u_active = "11111111-1111-1111-1111-111111111111"
        u_orphan = "33333333-3333-3333-3333-000000000001"
        u_new = "33333333-3333-3333-3333-000000000009"

        # (1) Drift between post-backup verification and critical-section os.replace aborts, rolls back, and cleans temp.
        t = self.root / "t_pb_last_drift"
        acps, _ = make_fixture(t, del_sizes=(), orphan_ids=(u_orphan,))
        acp = acps[0]
        jpb = acp / mod.JETBOX_SUMMARIES_FILENAME
        orig_pb = self._pb_summary_entry(u_active, b"act") + self._pb_summary_entry(u_orphan, b"orp")
        drifted_pb = orig_pb + self._pb_summary_entry(u_new, b"new")
        jpb.write_bytes(orig_pb)

        orig_verify = mod._verify_index_after_backup

        def verify_then_drift(*a, **kw):
            orig_verify(*a, **kw)
            jpb.write_bytes(drifted_pb)

        with mock.patch.object(mod, "_verify_index_after_backup", side_effect=verify_then_drift):
            with self.assertRaises(mod.SummariesPruneError) as ctx:
                mod.prune_summaries_db(acp, [u_orphan], tr=mod.Translator("en"))
        self.assertIn("jetbox_summaries_proto.pb changed", ctx.exception.reason)
        self.assertEqual(ctx.exception.committed_rows, 0)
        self.assertEqual(jpb.read_bytes(), drifted_pb)
        self.assertIn(u_orphan, mod.read_summary_index(acp)[1])
        self.assertEqual(list(acp.glob(".t3-clean-*")), [])

        # (2) Unconditional .pb recheck in critical section also catches a .pb appearing when orig_pb_bytes is None.
        t_none = self.root / "t_pb_appear_crit"
        acps_n, _ = make_fixture(t_none, del_sizes=(), orphan_ids=(u_orphan,))
        acp_n = acps_n[0]
        jpb_n = acp_n / mod.JETBOX_SUMMARIES_FILENAME
        self.assertFalse(jpb_n.exists())

        def verify_then_create_pb(*a, **kw):
            orig_verify(*a, **kw)
            jpb_n.write_bytes(orig_pb)

        with mock.patch.object(mod, "_verify_index_after_backup", side_effect=verify_then_create_pb):
            with self.assertRaises(mod.SummariesPruneError) as ctx_n:
                mod.prune_summaries_db(acp_n, [u_orphan], tr=mod.Translator("en"))
        self.assertIn("jetbox_summaries_proto.pb changed", ctx_n.exception.reason)
        self.assertIn(u_orphan, mod.read_summary_index(acp_n)[1])
        self.assertEqual(jpb_n.read_bytes(), orig_pb)

    def test_r1_audit_guards_skip_lsof_cli_confirm_narrow_card_sigmask_mode_and_nonwal(self):
        u_active = "11111111-1111-1111-1111-111111111111"
        u_orphan = "33333333-3333-3333-3333-000000000001"

        # (1) Pure file CLI --apply -y --skip-lsof (without --prune-summaries) does NOT hang on a wedged lsof.
        t_skip = self.root / "t_skip_lsof_no_hang"
        acps_s, del_s = make_fixture(t_skip, del_sizes=(512,), del_age_hours=72.0, orphan_ids=(u_orphan,))
        hang_dir = self.root / "hang_lsof_bin"
        hang_dir.mkdir()
        hang_lsof = hang_dir / "lsof"
        hang_lsof.write_text("#!/bin/sh\nexec sleep 30\n", encoding="utf-8")
        hang_lsof.chmod(0o755)
        r_fast = subprocess.run(
            [str(SCRIPT), "--t3-home", str(t_skip), "--apply", "-y", "--skip-lsof"],
            env={**self.env, "PATH": f"{hang_dir}:{os.environ['PATH']}"},
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(r_fast.returncode, 0, r_fast.stdout + r_fast.stderr)
        self.assertFalse((acps_s[0] / "conversations" / f"{del_s[0]}.db").exists())

        # (2) CLI confirm_execution omits '~0' and prints skip reason when all index profiles are busy.
        t_cli = self.root / "t_cli_confirm_skip"
        acps_c, _ = make_fixture(t_cli, del_sizes=(512,), del_age_hours=72.0, orphan_ids=(u_orphan,))
        _, reps_c = mod.build_plan(t_cli, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen_c = [s for s in reps_c[0].sessions if s.selected]
        out_cf = io.StringIO()
        with mock.patch("sys.stdin.isatty", return_value=True), mock.patch("builtins.input", return_value="n"), redirect_stdout(out_cf):
            ans = mod.confirm_execution(
                chosen_c, prune_summaries=True, orphan_summary_count=0,
                assume_yes=False, st=mod.make_style(True), tr=mod.Translator("en"),
                index_skip_reasons=["Skipped index prune: profile p0 is in use by Antigravity (agy)."],
            )
        self.assertEqual(ans, "no")
        cf_txt = out_cf.getvalue()
        self.assertNotIn("~0", cf_txt)
        self.assertIn("in use by Antigravity (agy)", cf_txt)

        # (3) Narrow 74-col home card with agy busy never overflows box width; TUI confirm prints partial busy line.
        snap_narrow = mod.MenuSnapshot(
            all_sessions=[], total_bytes=0, active=[], del_old=[], del_recent=[], del_locked=[],
            superseded=[], unknown=[], orphan_summary_cnt=128, prunable_orphan_cnt=0,
            any_summaries_db=True, staging_leftovers=[], profiles_in_use=True,
            busy_orphan_cnt=128, busy_acps={acps_c[0]},
        )
        for lang in ("en", "zh"):
            inner_w = 74 - 6
            lines = mod._render_home_card(snap_narrow, inner_w, mod.make_style(True), mod.Translator(lang))
            for ln in lines:
                if ln:
                    self.assertLessEqual(mod.display_width(ln), inner_w + 4, f"[{lang}] overflow: {ln!r}")
            tr_n = mod.Translator(lang)
            for state, key in (
                (dict(), "idx_busy"),
                (dict(busy_orphan_cnt=0, unverified_orphan_cnt=128), "idx_unverified"),
                (dict(busy_orphan_cnt=0, staging_leftovers=[Path("/x/.t3-clean-staging/a")]), "idx_staging"),
                (dict(owner_mismatch_error="uid 0"), "idx_owner"),
                (dict(busy_orphan_cnt=0, prunable_orphan_cnt=128), "prov_idx_only_stat"),
                (dict(busy_orphan_cnt=0, orphan_summary_cnt=0), "prov_clean_short"),
            ):
                card = mod._render_home_card(dataclasses.replace(snap_narrow, **state), inner_w, mod.make_style(True), tr_n)
                self.assertEqual({mod.display_width(ln) for ln in card if ln}, {inner_w + 4}, (lang, key))
                exp = tr_n(key, n=128) if key == "prov_idx_only_stat" else tr_n(key)
                self.assertTrue(any(exp in ln for ln in card), (lang, key, card))
            mixed = dataclasses.replace(snap_narrow, busy_orphan_cnt=0, prunable_orphan_cnt=5, unverified_orphan_cnt=123)
            idx_line = next(ln for ln in mod._render_home_card(mixed, inner_w, mod.make_style(True), tr_n) if "Antigravity" in ln)
            self.assertIn(tr_n("prov_idx_only_stat", n=5), idx_line)
            self.assertNotIn("128", idx_line)

        painted: list = []
        with mock.patch.object(mod, "paint_screen", side_effect=lambda b: painted.append("\n".join(b))), mock.patch.object(
            mod, "read_key", return_value="esc"
        ):
            mod.tui_confirm_cleanup(
                [], prune_summaries=True, orphan_summary_count=2, skipped_busy_summaries=3,
                st=mod.make_style(True), tr=mod.Translator("en"),
            )
        self.assertIn("3 other index row(s) kept while agy is running", strip_ansi(painted[-1]))

        # (4) Critical section blocks SIGINT/SIGTERM/SIGHUP, restores mask, and preserves original .pb mode (0o640).
        t_sig = self.root / "t_sigmask_mode"
        acps_m, _ = make_fixture(t_sig, del_sizes=(), orphan_ids=(u_orphan,))
        acp_m = acps_m[0]
        jpb_m = acp_m / mod.JETBOX_SUMMARIES_FILENAME
        jpb_m.write_bytes(self._pb_summary_entry(u_active, b"act") + self._pb_summary_entry(u_orphan, b"orp"))
        jpb_m.chmod(0o640)
        seen_masks: list = []
        restored_masks: list = []
        orig_sigmask = signal.pthread_sigmask

        def spy_sigmask(how, mask):
            if how == signal.SIG_BLOCK:
                seen_masks.append(set(mask))
            elif how == signal.SIG_SETMASK:
                restored_masks.append(set(mask))
            return orig_sigmask(how, mask)

        with mock.patch("signal.pthread_sigmask", side_effect=spy_sigmask):
            deleted_m, removed_pb_m, _ = mod.prune_summaries_db(acp_m, [u_orphan], tr=mod.Translator("en"))
        self.assertEqual((deleted_m, removed_pb_m), (1, 1))
        self.assertIn({signal.SIGINT, signal.SIGTERM, signal.SIGHUP}, seen_masks)
        self.assertTrue(restored_masks)
        self.assertEqual(jpb_m.stat().st_mode & 0o777, 0o640)

        # (5) Non-WAL (DELETE journal) + concurrent reader fails fast with pb_only, then converges on retry.
        t_nw = self.root / "t_nonwal_pb_only"
        acps_nw, _ = make_fixture(t_nw, del_sizes=(), orphan_ids=(u_orphan,))
        acp_nw = acps_nw[0]
        sdb_nw = acp_nw / "conversation_summaries.db"
        jpb_nw = acp_nw / mod.JETBOX_SUMMARIES_FILENAME
        jpb_nw.write_bytes(self._pb_summary_entry(u_active, b"act") + self._pb_summary_entry(u_orphan, b"orp"))
        c_nw = sqlite3.connect(sdb_nw)
        c_nw.execute("PRAGMA journal_mode=DELETE").fetchall()
        c_nw.close()
        reader_nw = sqlite3.connect(sdb_nw)
        self.addCleanup(reader_nw.close)
        reader_nw.execute("BEGIN")
        reader_nw.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()
        # Same-PID reader is invisible to lsof/proc self-exclusion, simulating a reader arriving after final probe.
        out_nw = mod._run_cleanup(t_nw, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en"))
        self.assertEqual(out_nw.exit_code, 1)
        self.assertIn("commit failed", " ".join(out_nw.stderr_lines))
        self.assertEqual(jpb_nw.read_bytes(), self._pb_summary_entry(u_active, b"act"))
        self.assertIn(u_orphan, mod.read_summary_index(acp_nw)[1])
        reader_nw.close()
        out_nw2 = mod._run_cleanup(t_nw, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en"))
        self.assertEqual((out_nw2.exit_code, out_nw2.pruned_rows), (0, 1), out_nw2.stderr_lines)
        self.assertNotIn(u_orphan, mod.read_summary_index(acp_nw)[1])

        # (6) TUI Enter on unverified Prune index auto-rescans and opens confirmation once probes recover.
        t_unv_rec = self.root / "t_tui_unv_enter"
        acps_u, _ = make_fixture(t_unv_rec, del_sizes=(), orphan_ids=(u_orphan,))
        flag_bad = self.root / "lsof_toggle_bad.flag"
        flag_bad.write_text("1", encoding="utf-8")
        if sys.platform == "darwin":
            tog_dir = self.root / "toggle_lsof_dir"
            tog_dir.mkdir()
            tog_lsof = tog_dir / "lsof"
            real_lsof = shutil.which("lsof") or "/usr/sbin/lsof"
            tog_lsof.write_text(
                f"#!/bin/sh\nif [ -f {str(flag_bad)!r} ]; then echo 'temp probe err' >&2; exit 2; fi\nexec {real_lsof!r} \"$@\"\n",
                encoding="utf-8",
            )
            tog_lsof.chmod(0o755)
            unv_env = {**self.env, "PATH": f"{tog_dir}:{os.environ['PATH']}"}

            def recover_probe(_proc, _master):
                flag_bad.unlink(missing_ok=True)

            rc_u, _ = run_pty(
                [str(SCRIPT), "--t3-home", str(t_unv_rec), "--lang", "en"],
                unv_env,
                cols=92,
                rows=26,
                steps=[
                    (b"\x1b[A", "Unverified"),
                    recover_probe,
                    (b"\r", "Back up and prune ~1 stale index"),
                    (b"y", "Pruned 1 stale index"),
                    b"q",
                ],
            )
            self.assertEqual(rc_u, 0)
            self.assertNotIn(u_orphan, mod.read_summary_index(acps_u[0])[1])

    def test_tui_custom_return_preserves_state_and_empty_enter(self):
        t = self.root / "t_tui_custom_return"
        make_fixture(t, del_sizes=(4096, 2048), del_age_hours=72.0)

        rc, caps = run_pty(
            [str(SCRIPT), "--t3-home", str(t), "--skip-lsof", "--lang", "zh"],
            self.env,
            cols=92,
            rows=26,
            steps=[
                # Enter custom picker from home (Clean eligible = slot 3, Custom = slot 4)
                (b"\x1b[B\r", "自定义勾选"),
                # Clear selection, press Enter with 0 items -> stays on picker with inline notice
                (b"n\r", "未选中任何项目"),
                # Show active (s), move down 1 to Deleted 2, select it (Space) -> Enter to confirm
                (b"s\x1b[B \r", "返回勾选页"),
                # Toggle p on confirm page (ON -> OFF), then Esc -> returns to picker with state preserved
                (b"p\x1b", "自定义勾选"),
                # Enter confirm again, cancel via Enter on default-focused Cancel button -> still returns to picker
                (b"\r", "返回勾选页"),
                (b"\r", "自定义勾选"),
                # Esc from picker -> back to home, then Enter custom again -> default pre-selection restored
                (b"\x1b", "立即清理"),
                (b"\r", "已预选 2 项"),
                (b"\x1b", "立即清理"),
                b"q",
            ],
        )
        self.assertEqual(rc, 0)
        # Step 2: 0-item Enter stays on picker and shows inline notice
        empty_frame = strip_ansi(caps[2].split("\x1b[H")[-1])
        self.assertIn("自定义勾选", empty_frame)
        self.assertIn("未选中任何项目", empty_frame)
        # Step 4 & 6: Returned from confirm to picker with 1 item selected, cursor on Deleted 2, active visible, and p=OFF preserved
        for step_idx in (4, 6):
            ret_frame = strip_ansi(caps[step_idx].split("\x1b[H")[-1])
            self.assertIn("自定义勾选", ret_frame)
            self.assertIn("已选 1 项", ret_frame)
            self.assertIn("隐藏活跃", ret_frame)
            self.assertIn("同步索引 关", ret_frame)
            cursor_lines = [ln for ln in ret_frame.splitlines() if "❯" in ln]
            self.assertTrue(any("Deleted 2" in ln for ln in cursor_lines), cursor_lines)
        # Step 8: Re-entering from home restores default pre-selection and active hidden
        reenter_frame = strip_ansi(caps[8].split("\x1b[H")[-1])
        self.assertIn("已预选 2 项", reenter_frame)
        self.assertIn("显示活跃", reenter_frame)
        self.assertIn("同步索引 开", reenter_frame)

    def test_tui_cooldown_notice_default_preselect_and_index_only_copy(self):
        # Verify: (1) Deep clean 74-col zh/en menu desc includes cooldown without truncation,
        # (2) Confirm shows cooldown line for both deep clean and custom selection,
        # (3) Default pre-selection reflects --include-superseded without hardcoding "Standard clean",
        # (4) Index-only confirm uses dedicated wording without session-cleanup phrasing.
        t = self.root / "t_tui_copy_cooldown"
        u_orph = "33333333-3333-3333-3333-000000000001"
        acps, _ = make_fixture(t, del_sizes=(4096,), del_age_hours=2.0, orphan_ids=(u_orph,))
        acp = acps[0]
        # Add a superseded session so --include-superseded affects default pre-selection
        u_sup = "44444444-4444-4444-4444-000000000001"
        c_t3 = sqlite3.connect(t / "userdata" / "statev2.sqlite")
        c_t3.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-act", "antigravity", json.dumps({"nativeThreadId": u_sup})),
        )
        c_t3.commit()
        c_t3.close()
        sup_f = acp / "conversations" / f"{u_sup}.db"
        sup_f.write_bytes(b"S" * 3072)
        old_ts = time.time() - 72 * 3600
        os.utime(sup_f, (old_ts, old_ts))

        for lang, exp_clean, exp_cd, exp_pre, exp_idx_body, exp_idx_ok, bad_idx in (
            (
                "zh",
                "立即清理",
                "其中 1 项仍在冷静期内（<12h）",
                "已预选 1 项",
                "备份后清理 summaries.db 约 1 条失效索引",
                "确认备份并清理失效索引",
                ("同步清理", "打包移入废纸篓"),
            ),
            (
                "en",
                "Clean now",
                "1 of these still in cooldown (<12h)",
                "Pre-selected 1",
                "Back up and prune ~1 stale index entries in summaries.db",
                "Back up and prune stale index",
                ("Single Trash bundle", "Move to Trash ·"),
            ),
        ):
            rc, caps = run_pty(
                [str(SCRIPT), "--t3-home", str(t), "--skip-lsof", "--include-superseded", "--lang", lang],
                self.env,
                cols=74,
                rows=24,
                steps=[
                    # Initial cursor lands on Clean eligible (slot 3, superseded + orphan index); Enter -> confirm shows extra orphan!
                    (b"\r", "失效索引" if lang == "zh" else "stale index"),
                    (b"\x1b", exp_clean),
                    # Move down 1 to Custom (slot 4) -> Enter to picker (default pre-selects superseded!)
                    (b"\x1b[B\r", exp_pre),
                    # Select cooldown session (row 0 is DELETED cooldown, Space toggles it ON) -> Enter to confirm
                    (b" \r", exp_cd),
                    # Cancel custom confirm -> returns to picker, then Esc -> home, then disable Superseded in drawer -> index-only confirm!
                    (b"\x1b", "22222222"),
                    (b"\x1b", exp_clean),
                    (b"kkkk\r", "Antigravity"),
                    (b"j \r", exp_clean),
                    (b"jjj\r", exp_idx_body),
                    (b"\x1b", exp_clean),
                    b"q",
                ],
            )
            self.assertEqual(rc, 0, f"[{lang}]")
            self.assertBoxAligned(caps[0], 74, f"home-74-{lang}")
            self.assertBoxAligned(caps[1], 74, f"clean-conf-74-{lang}")

            picker = strip_ansi(caps[3].split("\x1b[H")[-1])
            self.assertIn(exp_pre, picker)
            self.assertNotIn("标准清理", picker)
            self.assertNotIn("Standard clean", picker)
            self.assertBoxAligned(caps[3], 74, f"picker-74-{lang}")

            custom_conf = strip_ansi(caps[4].split("\x1b[H")[-1])
            self.assertIn(exp_cd, custom_conf)
            self.assertBoxAligned(caps[4], 74, f"custom-conf-74-{lang}")

            idx_conf = strip_ansi(caps[9].split("\x1b[H")[-1])
            self.assertIn(exp_idx_body, idx_conf)
            self.assertIn(exp_idx_ok, idx_conf)
            for forbidden in bad_idx:
                self.assertNotIn(forbidden, idx_conf, f"[{lang}] index-only confirm leaked {forbidden!r}")
            self.assertBoxAligned(caps[9], 74, f"idx-conf-74-{lang}")

    def test_tui_cooldown_key_toggles_cleans_and_persists(self):
        t = self.root / "t_tui_cooldown_key"
        cfg_dir = self.root / "cfg_cooldown_key"
        env = dict(self.env, XDG_CONFIG_HOME=str(cfg_dir))
        cfg = cfg_dir / "t3-session-cleaner" / "config.json"
        acps, deleted = make_fixture(t, del_sizes=(4096, 2048), del_age_hours=2.0)
        cmd = [str(SCRIPT), "--t3-home", str(t), "--skip-lsof"]

        def last(cap: str) -> str:
            return strip_ansi(cap.split("\x1b[H")[-1])

        for lang, on, off in (("zh", "冷静期 12h", "冷静期 已关"), ("en", "Cooldown 12h", "Cooldown off")):
            for cols, rows in ((74, 20), (92, 26)):
                rc, caps = run_pty(cmd + ["--lang", lang], env, cols=cols, rows=rows, steps=[(b"c", off), (b"c", on), b"q"])
                self.assertEqual(rc, 0)
                self.assertIn(on, last(caps[0]))
                self.assertNotIn("6.0 KB", last(caps[0]))
                self.assertIn("6.0 KB", last(caps[1]))
                self.assertNotIn("6.0 KB", last(caps[2]))
                for i in range(3):
                    self.assertBoxAligned(caps[i], cols, f"cooldown-{lang}-{cols}-{i}")
                self.assertIs(json.loads(cfg.read_text(encoding="utf-8"))["tui_cooldown"], True)

        rc, _ = run_pty(cmd + ["--lang", "zh"], env, cols=74, rows=20, steps=[(b"c", "冷静期 已关"), b"q"])
        self.assertEqual(rc, 0)
        self.assertIs(json.loads(cfg.read_text(encoding="utf-8"))["tui_cooldown"], False)

        # A failed save is reported: the toggle still works now but will not survive a restart.
        lock = cfg.with_suffix(".lock")
        lock.unlink()
        lock.mkdir()
        rc, caps = run_pty(cmd + ["--lang", "zh"], env, cols=74, rows=20, steps=[(b"c", "未能保存，仅本次生效"), b"q"])
        lock.rmdir()
        self.assertEqual(rc, 0)
        self.assertIn("冷静期 12h", last(caps[1]))
        self.assertBoxAligned(caps[1], 74, "cooldown-unsaved")
        self.assertIs(json.loads(cfg.read_text(encoding="utf-8"))["tui_cooldown"], False)

        # The saved toggle is TUI-only, and an explicit --min-age (even the default value) wins without being saved.
        res = subprocess.run(cmd + ["-n", "--no-color", "--lang", "en"], env=env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Cooldown 12h", res.stdout)
        for hours, first, second in (("12", "冷静期 12h", "冷静期 已关"), ("48", "冷静期 48h", "冷静期 已关"), ("0", "冷静期 已关", "冷静期 12h")):
            rc, caps = run_pty(cmd + ["--lang", "zh", "--min-age", hours], env, cols=74, rows=20, steps=[(b"c", second), b"q"])
            self.assertEqual(rc, 0)
            self.assertIn(first, last(caps[0]))
            self.assertIs(json.loads(cfg.read_text(encoding="utf-8"))["tui_cooldown"], False)

        # A new run starts with the saved toggle; the confirm page says so, and cleaning really skips the cooldown.
        rc, caps = run_pty(
            cmd + ["--lang", "zh"], env, cols=74, rows=24,
            steps=[(b"\r", "冷静期已关：其中 2 项在 12 小时内有变动"), (b"y", "冷静期 已关"), b"q"],
        )
        self.assertEqual(rc, 0)
        self.assertIn("6.0 KB", last(caps[0]))
        self.assertBoxAligned(caps[1], 74, "cooldown-off-confirm")
        self.assertFalse(any((acps[0] / "conversations" / f"{u}.db").exists() for u in deleted))

        # Off, the confirm page counts against the window that was switched off, not the default one.
        t48 = self.root / "t_tui_cooldown_48"
        make_fixture(t48, del_sizes=(4096, 2048), del_age_hours=20.0)
        rc, _ = run_pty(
            [str(SCRIPT), "--t3-home", str(t48), "--skip-lsof", "--lang", "zh", "--min-age", "48"], env, cols=74, rows=24,
            steps=[(b"c", "冷静期 已关"), (b"k\r", "冷静期已关：其中 2 项在 48 小时内有变动"), (b"\x1b", "冷静期 已关"), b"q"],
        )
        self.assertEqual(rc, 0)

        # The default window is 12h for both the dashboard and the CLI.
        cfg.unlink()
        for hours, ready in ((11.0, False), (13.0, True)):
            t_def = self.root / f"t_default_{hours:g}"
            make_fixture(t_def, del_sizes=(4096, 2048), del_age_hours=hours)
            cmd_def = [str(SCRIPT), "--t3-home", str(t_def), "--skip-lsof", "--lang", "en"]
            rc, caps = run_pty(cmd_def, env, cols=74, rows=20, steps=[b"q"])
            self.assertEqual(rc, 0)
            self.assertEqual("Reclaimable 6.0 KB" in last(caps[0]), ready)
            res = subprocess.run(cmd_def + ["-n", "--no-color"], env=env, capture_output=True, text=True)
            self.assertEqual("Skipped" not in res.stdout, ready, res.stdout)

        # Anything but an explicit false keeps the cooldown on.
        with mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": str(cfg_dir)}):
            for raw, want in ((False, False), (True, True), (0, True), ("false", True), (None, True)):
                cfg.write_text(json.dumps({"tui_cooldown": raw}), encoding="utf-8")
                self.assertIs(mod.load_saved_tui_cooldown(), want)
            cfg.write_text("{", encoding="utf-8")
            self.assertIs(mod.load_saved_tui_cooldown(), True)

    def test_drawer_counts_guarded_sessions_apart_from_cooldown(self):
        def rec(provider, category, hard=None, too_recent=True, locked=False):
            return mod.SessionRecord(
                provider, "p", self.root, "n", "u", category, "", "", [], 1, 0.0,
                locked=locked, too_recent=too_recent, hard_block_reason=hard,
            )

        for lang, texts in (
            ("zh", ("就绪 1 · 冷静期 1 · 6h 保护 1 · 占用 1", "冷静期 1 · 占用 1")),
            ("en", ("1 ready · 1 cooldown · 1 guarded · 1 busy", "1 cooldown · 1 busy")),
        ):
            tr = mod.Translator(lang)
            for spec, scope, rows, want in (
                (mod.PI_SPEC, "deleted", [
                    rec("pi", "DELETED", too_recent=False), rec("pi", "DELETED"),
                    rec("pi", "DELETED", "pi_cooldown_floor"), rec("pi", "DELETED", "pi_cwd_busy"),
                ], texts[0]),
                (mod.CLAUDE_SPEC, "superseded", [
                    rec("claude", "SUPERSEDED", too_recent=False), rec("claude", "SUPERSEDED"),
                    rec("claude", "SUPERSEDED", "claude_cooldown"), rec("claude", "SUPERSEDED", "claude_cooldown", locked=True),
                ], texts[0]),
                (mod.get_provider_spec("antigravity"), "unknown", [
                    rec("antigravity", "UNKNOWN"), rec("antigravity", "UNKNOWN", "agy_active_guard"),
                ], texts[1]),
            ):
                sd = next(d for d in spec.scope_defs if d.key == scope)
                rep = mod.ProfileReport(spec.key, "p", self.root, rows)
                self.assertEqual(mod._drawer_scope_stat(spec, sd, [rep], None, tr), want)

    def test_tui_split_csi_arrow_does_not_trigger_select_all_and_esc_returns(self):
        t = self.root / "t_tui_split_csi"
        make_fixture(t, del_sizes=(4096, 2048), del_age_hours=72.0)

        def send_split_up(_proc, master):
            os.write(master, b"\x1b[")
            time.sleep(0.06)
            os.write(master, b"A")

        rc, caps = run_pty(
            [str(SCRIPT), "--t3-home", str(t), "--skip-lsof", "--lang", "zh"],
            self.env,
            cols=92,
            rows=26,
            steps=[
                # Enter custom picker, clear selection (0 selected), move down to item 2
                (b"\x1b[B\r", "自定义勾选"),
                (b"n\x1b[B", "已选 0 项"),
                # Send split ESC[ + 60ms + A: must move cursor up (to Deleted 1), NOT trigger 'a' (select all)
                send_split_up,
                # Standalone Esc must return immediately to home menu
                (b"\x1b", "立即清理"),
                b"q",
            ],
        )
        self.assertEqual(rc, 0)
        after_split = strip_ansi(caps[3].split("\x1b[H")[-1])
        self.assertIn("已选 0 项", after_split, f"split ESC[+60ms+A triggered select-all:\n{after_split}")
        cursor_lines = [ln for ln in after_split.splitlines() if "❯" in ln]
        self.assertTrue(any("Deleted 1" in ln for ln in cursor_lines), cursor_lines)
        home_after_esc = strip_ansi(caps[4].split("\x1b[H")[-1])
        self.assertIn("立即清理", home_after_esc)

    @staticmethod
    def _frame(capture: str) -> list:
        return [strip_ansi(ln).rstrip("\r") for ln in capture.split("\x1b[H")[-1].split("\n")]

    def _insert_superseded(self, t: Path, acp: Path, uid: str, size: int) -> None:
        conn = sqlite3.connect(t / "userdata" / "statev2.sqlite")
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?)",
            ("t-act", "antigravity", json.dumps({"nativeThreadId": uid})),
        )
        conn.commit()
        conn.close()
        path = acp / "conversations" / f"{uid}.db"
        path.write_bytes(b"S" * size)
        old_ts = time.time() - 72 * 3600
        os.utime(path, (old_ts, old_ts))

    def test_tui_too_small_window_blocks_blind_confirm_and_restores_page(self):
        t = self.root / "t_tui_small"
        acps, del_ids = make_fixture(t, del_sizes=(4096, 2048), del_age_hours=72.0)
        target = acps[0] / "conversations" / f"{del_ids[0]}.db"
        untouched: list = []

        def resize(cols, rows, keys=b""):
            def _do(proc, master):
                fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
                os.write(master, keys)  # may reach the app before it repaints
                proc.send_signal(signal.SIGWINCH)
            return _do

        def stalled_round_trip(proc, master):
            # Shrink, press y, enlarge again, all before the app gets to run.
            proc.send_signal(signal.SIGSTOP)
            for cols, rows, keys in ((60, 15, b"y"), (92, 26, b"")):
                fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
                os.write(master, keys)
                proc.send_signal(signal.SIGWINCH)
            proc.send_signal(signal.SIGCONT)

        def check(_proc, _master):
            time.sleep(0.5)
            untouched.append(target.exists() and not list(self.trash_dir.iterdir()))

        rc, caps = run_pty(
            [str(SCRIPT), "--t3-home", str(t), "--skip-lsof", "--lang", "zh"],
            self.env,
            cols=92,
            rows=26,
            steps=[
                (b"\r", "确认执行清理"),
                (b"p", "暂不清理对应的 2 条"),
                resize(60, 24, b"y"),
                b"y",
                b"\x1b[A\r",
                b" ap",
                check,
                resize(92, 26),
                resize(92, 19),
                b"y",
                check,
                (b"\x1b", "92×19"),
                resize(92, 26),
                (b"\r", "确认执行清理"),
                stalled_round_trip,
                check,
                b"\x1b",
                b"q",
            ],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(untouched, [True, True, True])
        self.assertIn("窗口过小（60×24）", strip_ansi(caps[3]))
        restored = self._frame(caps[8])
        self.assertEqual(restored, self._frame(caps[2]), "page state must survive a too-small window")
        self.assertIn("窗口过小（92×19）", strip_ansi(caps[9]))
        self.assertIn("立即清理", strip_ansi(caps[13]))
        self.assertTrue(target.exists())

    def test_tui_unknown_window_size_still_usable(self):
        t = self.root / "t_tui_unknown_size"
        make_fixture(t, del_sizes=(4096,), del_age_hours=72.0)
        rc, caps = run_pty(
            [str(SCRIPT), "--t3-home", str(t), "--skip-lsof", "--lang", "zh"],
            self.env, cols=0, rows=0, steps=[(b"\r", "确认执行清理"), (b"\x1b", "已取消操作"), b"q"],
        )
        self.assertEqual(rc, 0)
        self.assertIn("立即清理", strip_ansi(caps[0]))

    def test_tui_index_only_confirm_counts_ready_and_busy_rows_separately(self):
        t = self.root / "t_tui_idx_mixed"
        acps, _ = make_fixture(t, del_sizes=(), multi_profile=True)
        for acp, rows in ((acps[0], 2), (acps[1], 3)):
            conn = sqlite3.connect(acp / "conversation_summaries.db")
            conn.execute("DELETE FROM conversation_summaries WHERE conversation_id LIKE '33333333-%'")
            conn.executemany(
                "INSERT INTO conversation_summaries VALUES (?,?,?,?,?)",
                [(f"33333333-3333-3333-3333-{i:012d}", "", 0, "2026-11-20", "") for i in range(rows)],
            )
            conn.commit()
            conn.close()
        agy = subprocess.Popen(
            [sys.executable, "-c", "import time; print('READY', flush=True); time.sleep(30)",
             "--gemini-dir", str(acps[1].parent.resolve())],
            stdout=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(agy.stdout.readline().strip(), "READY")
            rc, caps = run_pty(
                [str(SCRIPT), "--t3-home", str(t), "--lang", "zh"],
                self.env, cols=92, rows=26, steps=[(b"\r", "约 2 条失效索引"), b"\x1b", b"q"],
            )
        finally:
            agy.terminate()
            agy.wait(timeout=3)
            agy.stdout.close()
        self.assertEqual(rc, 0)
        self.assertIn("2 条索引", strip_ansi(caps[0]))
        self.assertIn("另有 3 条因 agy 运行中暂保留", strip_ansi(caps[1]))

    def test_tui_pages_fit_minimum_window_and_warnings_fold(self):
        t = self.root / "t_tui_min_window"
        acps, _ = make_fixture(t, del_sizes=tuple(range(4096, 4096 + 16)), del_age_hours=72.0, multi_profile=True)
        long_title = "超长标题" * 40
        conn = sqlite3.connect(t / "userdata" / "statev2.sqlite")
        conn.execute("UPDATE orchestration_v2_projection_threads SET title=? WHERE thread_id='t-del-15'", (long_title,))
        conn.commit()
        conn.close()
        for i in range(4):
            leftover = acps[0].parent / ".t3-clean-staging" / f"t3-session-cleaner-2026-12-2{i}_000000"
            leftover.mkdir(parents=True)
            (leftover / "marker").write_text("x")
        profile = acps[0].parent.name

        for lang, more, page_hint, quit_label in (("zh", "条警告", "PgUp/PgDn 翻页", "退出"), ("en", "more warning", "PgUp/PgDn Page", "Quit")):
            for cols, rows in ((74, 20), (80, 24)):
                rc, caps = run_pty(
                    [str(SCRIPT), "--t3-home", str(t), "--skip-lsof", "--lang", lang],
                    self.env,
                    cols=cols,
                    rows=rows,
                    steps=[
                        (b"\r", page_hint),
                        (b"\x1b[6~", "↑ +"),
                        (b"\x1b", more),
                        (b"\x1b[B\r", page_hint),
                        b"s",
                        (b"\x1b", more),
                        (b"\x1b[B\r", page_hint if rows == 20 else "22222222"),
                        b"\x1b",
                        b"q",
                    ],
                )
                label = f"{lang}-{cols}x{rows}"
                self.assertEqual(rc, 0, label)
                for idx, cap in enumerate(caps[:8]):
                    self.assertBoxAligned(cap, cols, f"{label}-{idx}")
                    self.assertLessEqual(len(self._frame(cap)), rows, f"{label}-{idx} scrolls")
                home = "\n".join(self._frame(caps[0]))
                self.assertIn(more, home)
                self.assertIn(quit_label, home)
                confirm = "\n".join(self._frame(caps[1]))
                self.assertIn(f"[{profile[:12]}]", confirm)
                pointers = [[i for i, ln in enumerate(self._frame(caps[k])) if "❯" in ln] for k in (1, 2)]
                self.assertEqual(pointers[0], pointers[1], f"{label}: paging must not shift the buttons")
                picker = "\n".join(self._frame(caps[4]))
                exp_prof = profile if cols >= 84 else profile[:8]
                self.assertIn(f"22222222-2222-2222-2222-000000000016 · Antigravity · {exp_prof}", picker)
                self.assertGreater(picker.count("超长标题"), 12 if rows >= 24 else 6)
                self.assertIn("…", picker)

        snap = mod.build_menu_snapshot(
            mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)[1]
        )
        st, tr = mod.make_style(True), mod.Translator("en")
        base_h = len(mod._render_home_card(snap, 68, st, tr, room=1))
        for room, shown, more in ((1, 1, None), (2, 1, 3), (5, 1, 3)):
            card = "\n".join(mod._render_home_card(snap, 68, st, tr, room=base_h + room))
            self.assertLessEqual(card.count("\n") + 1, base_h + room)
            self.assertEqual(card.count("Leftover staging item"), shown, card)
            self.assertEqual("more warning" in card, more is not None, card)
            if more:
                self.assertIn(f"{more} more warning", card)

    def test_tui_custom_cleanup_removes_only_picked_sessions_and_index_rows(self):
        orphan = "33333333-3333-3333-3333-000000000001"
        for keep_index in (False, True):
            t = self.root / f"t_tui_custom_run_{keep_index}"
            acps, del_ids = make_fixture(t, del_sizes=(4096, 2048), del_age_hours=72.0, orphan_ids=(orphan,))
            rc, _ = run_pty(
                [str(SCRIPT), "--t3-home", str(t), "--skip-lsof", "--lang", "zh"],
                self.env,
                cols=92,
                rows=26,
                steps=[
                    (b"\x1b[B\r", "自定义勾选"),
                    (b"n\rx", "未选中任何项目"),
                    (b"x", "未选中任何项目"),  # unknown keys keep the notice
                    (b"\x1b[B \r", "即将清理 1 个会话"),
                    *([(b"p", "暂不清理对应的 1 条")] if keep_index else []),
                    (b"y", "已移入废纸篓 1 个会话"),
                    b"q",
                ],
            )
            self.assertEqual(rc, 0)
            conv = acps[0] / "conversations"
            self.assertTrue((conv / f"{del_ids[0]}.db").exists())
            self.assertFalse((conv / f"{del_ids[1]}.db").exists())
            conn = sqlite3.connect(acps[0] / "conversation_summaries.db")
            left = {row[0] for row in conn.execute("SELECT conversation_id FROM conversation_summaries")}
            conn.close()
            self.assertTrue({orphan, del_ids[0]} <= left, left)  # pre-existing stale rows stay
            self.assertEqual(del_ids[1] in left, keep_index)

    def test_tui_follows_terminal_background_color(self):
        t = self.root / "t_tui_light"
        make_fixture(t, del_sizes=(4096, 2048), del_age_hours=72.0)
        cmd = [str(SCRIPT), "--t3-home", str(t), "--skip-lsof", "--lang", "zh"]
        env = {**self.env, "TERM": "xterm-256color"}
        dark_bar, light_bar, ask = "\x1b[48;5;236m", "\x1b[48;5;254m", "\x1b]11;?"
        light, dark = b"\x1b]11;rgb:ffff/ffff/ffff\x1b\\", b"\x1b]11;rgb:1a1a/1b1b/aaaa\x07"

        rc, caps = run_pty(
            cmd, env, cols=92, rows=26,
            steps=[(light, "立即清理"), (b"\x1b[B\r", "自定义勾选"), (b"n", "已选 0 项"), dark, b"x", b"\x1b", b"q"],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(caps[0].count(ask), 1)
        self.assertIn(dark_bar, caps[0])
        for cap in caps[1:4]:
            self.assertIn(light_bar, cap)
            self.assertNotIn(dark_bar, cap)
        self.assertIn(dark_bar, caps[4])
        # The "a" digits of a reply must not act as the select-all key.
        self.assertIn("已选 0 项", strip_ansi((caps[4] + caps[5]).split("\x1b[H")[-1]))

        # Neither the tail of a split reply nor an oversized one may reach the page as keys.
        def split_reply(_proc, master):
            os.write(master, b"\x1b]11;rgb:1a1a/")
            time.sleep(0.4)
            os.write(master, b"1b1b/aaaa\x07")

        rc, caps = run_pty(
            cmd, env, cols=92, rows=26,
            steps=[
                (b"\x1b[B\r", "自定义勾选"), (b"n", "已选 0 项"), split_reply, (b"\x1b[B", "已选 0 项"), b"\x1b",
                (b"\x1b[A\r", "确认执行清理"), b"\x1b]11;" + b"x" * 300 + b"y\x07", (b"\x1b", "已取消操作"), b"q",
            ],
        )
        self.assertEqual(rc, 0)
        self.assertEqual(len(list(t.rglob("22222222-*.db"))), 2)

        # A repeated or malformed reply changes nothing; without color nothing is asked.
        rc, caps = run_pty(cmd, env, cols=92, rows=26, steps=[dark, b"\x1b]11;bad\x07", b"\x1b[B", b"q"])
        self.assertEqual(rc, 0)
        self.assertNotIn(light_bar, "".join(caps))
        rc, caps = run_pty([*cmd, "--no-color"], env, cols=92, rows=26, steps=[b"q"])
        self.assertEqual(rc, 0)
        self.assertNotIn(ask, "".join(caps))

        style = load_module().Style
        self.assertEqual(style._CODES.keys(), style._LIGHT_CODES.keys())

    def test_tui_cursor_band_and_titles_stay_inside_card_border(self):
        t = self.root / "t_tui_band"
        make_fixture(t, del_sizes=(4096, 2048), del_age_hours=72.0)
        conn = sqlite3.connect(t / "userdata" / "statev2.sqlite")
        conn.execute("UPDATE orchestration_v2_projection_threads SET title = ?", ("long title " * 20,))
        conn.commit()
        conn.close()
        env = {**self.env, "TERM": "xterm-256color"}
        band_on = "\x1b[48;5;236m"
        for cols in (74, 92):
            rc, caps = run_pty(
                [str(SCRIPT), "--t3-home", str(t), "--skip-lsof", "--lang", "en"],
                env, cols=cols, rows=26,
                steps=[
                    (b"\x1b[B\r", "Select Sessions"), (b"\r", "Confirm"), (b"\x1b", "Select Sessions"),
                    (b"\x1b", "Quit"), (b"\x1b[B\r", "long title"), (b"\x1b", "Quit"), b"q",
                ],
            )
            self.assertEqual(rc, 0)
            for page, cap, has_band in (("menu", caps[0], True), ("picker", caps[1], True), ("confirm", caps[2], True), ("view", caps[5], False)):
                with self.subTest(cols=cols, page=page):
                    raw = [ln.rstrip("\r") for ln in cap.split("\x1b[H")[-1].split("\n")]
                    border = {disp_w(ln) for ln in raw if strip_ansi(ln).startswith("  ╰")}
                    self.assertEqual(len(border), 1, raw)
                    right = border.pop()
                    bands = [ln for ln in raw if band_on in ln]
                    self.assertEqual(len(bands), int(has_band))
                    for ln in bands:
                        self.assertRegex(strip_ansi(ln), r"^     ❯ ")
                        self.assertEqual((disp_w(ln.split(band_on)[0]), disp_w(ln)), (4, right - 2))
                    if page == "menu":
                        self.assertTrue(any(("─" in strip_ansi(ln) and "━" in strip_ansi(ln)) for ln in raw))
                    if page in ("picker", "view"):
                        titled = [disp_w(ln.rstrip()) for ln in raw if "long title" in ln and band_on not in ln]
                        self.assertTrue(titled)
                        self.assertLess(max(titled), right)

    def test_tui_ratio_notice_and_show_active_cursor(self):
        t = self.root / "t_tui_polish"
        acps, _ = make_fixture(t, active_sz=2500, del_sizes=(2000, 1000), del_age_hours=72.0, multi_profile=True)
        # In the second profile, so revealing the first profile's active row shifts its index.
        self._insert_superseded(t, acps[1], "44444444-4444-4444-4444-000000000001", 2000)

        rc, caps = run_pty(
            [str(SCRIPT), "--t3-home", str(t), "--skip-lsof", "--include-superseded", "--lang", "zh"],
            self.env,
            cols=92,
            rows=26,
            steps=[
                (b"\r", "确认执行清理"),
                (b"\x1b", "已取消操作。"),
                b"xz",
                b"\x1b[B",
                (b"\r", "自定义勾选"),
                b"\x1b[B\x1b[Bs",
                b"\x1b[Fs",
                b"\x1b",
                b"q",
            ],
        )
        self.assertEqual(rc, 0)
        home = "\n".join(self._frame(caps[0]))
        self.assertIn("可释放 4.9 KB · 50%", home)  # deleted 3000 B + superseded 2000 B of 10000 B
        for cap in caps[2:4]:  # neutral style, and unknown keys keep the notice
            cancelled = "\n".join(self._frame(cap))
            self.assertIn("已取消操作。", cancelled)
            self.assertNotIn("⚠", cancelled)
        self.assertNotIn("已取消操作。", "\n".join(self._frame(caps[4])))

        def pointed(cap):
            return [ln for ln in self._frame(cap) if "❯" in ln]

        self.assertIn("44444444", pointed(caps[6])[0])
        self.assertIn("隐藏活跃", "\n".join(self._frame(caps[6])))
        self.assertIn("44444444", pointed(caps[7])[0])  # hidden active row clamps to the nearest remaining one
        self.assertIn("显示活跃", "\n".join(self._frame(caps[7])))

    def test_provider_registry_cli_conflicts_composite_key_and_rollback_hooks(self):
        # (1) Unknown provider fails closed via ContractError (and _run_cleanup returns exit code 2).
        with self.assertRaises(mod.ContractError):
            mod.get_provider_spec("unknown_provider")
        with self.assertRaises(mod.ContractError):
            mod._staging_parent_for(self.root, "unknown_provider")
        with self.assertRaises(mod.ContractError):
            mod.scan_providers(self.root, {"typo": mod.ProviderAccess(True, True, False, frozenset())}, min_age_hours=24, skip_lsof=True, probe_index=False)

        t = self.root / "t_cli_matrix"
        acps, _ = make_fixture(t, del_sizes=(1024,))
        claude_dir = self.root / "claude_matrix"
        claude_dir.mkdir()
        bad_sess = mod.SessionRecord(
            "unknown_provider", "Bad", self.root, "id1", "11111111-1111-4111-8111-000000000099",
            "DELETED", "@note_deleted_on:12-20", "Bad", [], 10, 0.0,
        )
        out_bad = mod._run_cleanup(t, [bad_sess], skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en"))
        self.assertEqual(out_bad.exit_code, 2)

        # (2) CLI --enable / --disable / --claude complete conflict matrix.
        conflict_cases = (
            ["--enable", "claude", "--disable", "claude"],
            ["--enable", "antigravity", "--disable", "antigravity"],
            ["--enable", "claude", "--claude", "off"],
            ["--claude", "off", "--claude", "deleted"],
            ["--claude", "deleted", "--claude", "off"],
            ["--claude", "forks", "--claude", "all"],
            ["--disable", "claude", "--claude", "deleted"],
            ["--disable", "claude", "--claude", "forks"],
            ["--disable", "antigravity", "--include-superseded"],
            ["--disable", "antigravity", "--include-unknown"],
            ["--disable", "antigravity", "--prune-summaries"],
            ["--disable", "antigravity", "--apply"],
            ["--disable", "antigravity", "--disable", "claude", "--disable", "pi", "--apply"],
            ["--schedule", "on", "--enable", "claude"],
            ["--schedule", "status", "--disable", "antigravity"],
            ["--schedule", "on", "--pi", "deleted"],
        )
        for argv in conflict_cases:
            with self.subTest(argv=argv):
                res = subprocess.run(
                    [str(SCRIPT), "--t3-home", str(t), "--claude-home", str(claude_dir), "--no-color", *argv],
                    env=self.env, capture_output=True, text=True,
                )
                self.assertEqual(res.returncode, 2, f"expected exit 2 for {argv}, got {res.returncode}: {res.stderr}")

        # (3) --disable antigravity --disable claude -n exits 0 even with missing T3 DB (no DB open or disk scan);
        #     --disable claude --claude off is idempotent and skips Claude scan;
        #     --ssh forwarding preserves --enable/--disable/--claude off and does not expand remote ~user locally.
        missing_t3 = self.root / "missing_t3_home"
        with mock.patch.object(mod, "build_plan", side_effect=AssertionError("antigravity must not be scanned")), \
                mock.patch.object(mod, "build_claude_plan", side_effect=AssertionError("claude must not be scanned")), \
                mock.patch.object(mod, "build_pi_plan", side_effect=AssertionError("pi must not be scanned")), \
                redirect_stdout(io.StringIO()):
            rc_all_off = mod.main([
                "--t3-home", str(missing_t3), "--claude-home", str(claude_dir),
                "-n", "--no-color", "--disable", "antigravity", "--disable", "claude", "--disable", "pi",
            ])
        self.assertEqual(rc_all_off, 0)

        with mock.patch.object(mod, "build_claude_plan", side_effect=AssertionError("claude must not be scanned")), \
                redirect_stdout(io.StringIO()):
            rc_c_off = mod.main([
                "--t3-home", str(t), "--claude-home", str(claude_dir),
                "-n", "--no-color", "--disable", "claude", "--claude", "off", "--skip-lsof",
            ])
        self.assertEqual(rc_c_off, 0)

        # --ssh forwarding preserves new flags and defers ~user expansion.
        p_ssh = mod.build_arg_parser()
        _tgt, _rpy, fwd = mod._strip_ssh_argv(
            ["--ssh", "gpu-box", "--enable", "claude", "--disable", "antigravity", "--claude-home", "~nonexistent_remote_u/.claude", "-n", "--lang", "en"],
            p_ssh,
        )
        self.assertIn("--enable", fwd)
        self.assertIn("--disable", fwd)
        self.assertIn("~nonexistent_remote_u/.claude", fwd)
        with mock.patch.object(mod, "run_remote_ssh", return_value=0) as m_ssh:
            rc_ssh_tilde = mod.main(["--ssh", "gpu-box", "--claude-home", "~nonexistent_remote_u/.claude", "-n", "--lang", "en"])
        self.assertEqual(rc_ssh_tilde, 0)
        m_ssh.assert_called_once()

        # (4) --disable antigravity --enable claude skips Antigravity even if Antigravity breaker would trip;
        #     --enable claude displays Forks (not Off) in -n report; enabled-provider safety refusal exits non-zero in -n.
        t_no_agy = self.root / "t_disable_agy"
        make_fixture(t_no_agy, del_sizes=(1024,))
        c_na = sqlite3.connect(t_no_agy / "userdata" / "statev2.sqlite")
        c_na.execute("UPDATE orchestration_v2_projection_provider_threads SET payload_json='{\"driver\":\"antigravity\"}' WHERE thread_id='t-act'")
        c_na.commit()
        c_na.close()
        buf_en = io.StringIO()
        fake_c_rep = mod.ProfileReport("claude", mod.CLAUDE_PROFILE_LABEL, claude_dir, [])
        with mock.patch.object(mod, "build_plan", side_effect=AssertionError("antigravity must not run")), \
                mock.patch.object(mod, "build_claude_plan", return_value=(fake_c_rep, {})), \
                redirect_stdout(buf_en):
            rc_only_c = mod.main([
                "--t3-home", str(t_no_agy), "--claude-home", str(claude_dir),
                "-n", "--no-color", "--lang", "en", "--disable", "antigravity", "--enable", "claude",
            ])
        self.assertEqual(rc_only_c, 0)
        self.assertIn("Claude Code · Forks", buf_en.getvalue())

        # Enabled provider safety refusal in -n: all enabled refused -> exit 2; mixed partial refusal -> exit 1.
        refused_c_rep = mod.ProfileReport("claude", mod.CLAUDE_PROFILE_LABEL, claude_dir, [], scan_error="breaker tripped")
        with mock.patch.object(mod, "build_claude_plan", return_value=(refused_c_rep, {})), redirect_stdout(io.StringIO()):
            self.assertEqual(
                mod.main(["--t3-home", str(t), "--claude-home", str(claude_dir), "-n", "--no-color", "--disable", "antigravity", "--enable", "claude"]),
                2,
            )
            self.assertEqual(
                mod.main(["--t3-home", str(t), "--claude-home", str(claude_dir), "-n", "--no-color", "--skip-lsof", "--enable", "claude"]),
                1,
            )

        # (4b) TUI --disable antigravity survives 'r' refresh without ever calling build_plan!
        rc_tui_dis, caps_tui_dis = run_pty(
            [str(SCRIPT), "--t3-home", str(t_no_agy), "--claude-home", str(claude_dir), "--disable", "antigravity", "--lang", "en"],
            self.env, cols=92, rows=24,
            steps=[(b"r", "Rescanned"), b"q"],
        )
        self.assertEqual(rc_tui_dis, 0)
        self.assertIn("Rescanned", "\n".join(self._frame(caps_tui_dis[1])))

        # (5) Cross-provider same UUID + SAME root composite key isolation in TUI custom selector & index estimation.
        shared_uid = "99999999-1111-4111-8111-000000000001"
        s_agy = mod.SessionRecord(
            "antigravity", "p0", acps[0], shared_uid, shared_uid, "DELETED",
            "@note_deleted_on:12-20", "Agy Shared", [acps[0] / "conversations" / f"{shared_uid}.db"],
            2048, 0.0, selected=True,
        )
        s_cld = mod.SessionRecord(
            "claude", mod.CLAUDE_PROFILE_LABEL, acps[0], shared_uid, shared_uid, "DELETED",
            "@note_deleted_on:12-20", "Claude Shared", [acps[0] / "projects" / "p" / f"{shared_uid}.jsonl"],
            1024, 0.0, selected=True,
        )
        self.assertNotEqual(s_agy.composite_key, s_cld.composite_key)
        rep_a = mod.ProfileReport(
            "antigravity", "p0", acps[0], [s_agy],
            index=mod.AntigravityIndexState(summary_ids={shared_uid}, summaries_db_exists=True, proc_checked=True),
        )
        rep_c = mod.ProfileReport("claude", mod.CLAUDE_PROFILE_LABEL, acps[0], [s_cld])
        # Same root + same UUID: only Antigravity session contributes to Antigravity summary index estimate.
        self.assertEqual(mod.estimate_pruned_summaries([rep_a, rep_c], [s_cld], only_cleaned=True), 0)
        self.assertEqual(mod.estimate_pruned_summaries([rep_a, rep_c], [s_agy], only_cleaned=True), 1)
        # Same root + same UUID: unchecking s_agy leaves s_cld checked.
        snap_both = mod.build_menu_snapshot([rep_a, rep_c], claude_scope="all", has_claude_hint=True)
        keys_iter = iter(["space", "enter"])
        with mock.patch.object(mod, "_term_size", return_value=(92, 26)), \
                mock.patch.object(mod, "paint_screen"), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(keys_iter)):
            sel_res = mod.tui_per_session_selector(
                [rep_a, rep_c], snap_both, mod.build_arg_parser().parse_args(["--lang", "en"]),
                mod.Style(False), mod.Translator("en"), {},
            )
        assert sel_res is not None
        self.assertEqual([s.provider for s in sel_res[0]], ["claude"])

        # (6) Shared rollback/restore hooks:
        #     - restore_file_safe executed via /bin/sh: concurrent target conflict preserves target, skips group 1,
        #       continues to restore group 2, and prints final WARNING!
        #     - move_plans missing key raises ContractError.
        #     - atomic_no_overwrite_rollback os.link FileExistsError race does not call os.rename and keeps group intact in staging.
        #     - post_trash_verify exception never rolls back and emits warning with bundle name.
        fake_root = self.root / "fake_pi_hooks"
        slug = fake_root / "sessions" / "--tmp-demo--"
        slug.mkdir(parents=True)
        uid_1 = "88888888-1111-4111-8111-000000000001"
        uid_2 = "88888888-1111-4111-8111-000000000002"
        jf1 = slug / f"2026-12-20T00-00-00-000Z_{uid_1}.jsonl"
        bd1 = slug / f"{uid_1}-blobs"
        jf2 = slug / f"2026-12-20T00-00-01-000Z_{uid_2}.jsonl"
        bd1.mkdir()
        (bd1 / "a.txt").write_text("blob1", encoding="utf-8")
        jf1.write_text('{"type":"session","version":3}\n', encoding="utf-8")
        jf2.write_text('{"type":"session","version":3,"g":2}\n', encoding="utf-8")
        hook_layout = mod.StorageLayout(
            root=fake_root, staging_parent=fake_root, managed_dirs=("sessions",),
            same_device=True, atomic_no_overwrite_rollback=True,
            reverse_restore_in_group=True, cross_device_safe_restore=True,
        )
        hook_spec = mod.ProviderSpec(
            key="fake_hook", display_name="Fake", drivers=("fake",), scope_defs=(),
            default_cli_enabled=False, default_enable_scopes=frozenset(),
            scan=lambda *a, **kw: [], reverify=lambda *a, **kw: mod.ReverifyResult([], []),
            layout=lambda _r: hook_layout, validate_managed_path=lambda _r, _rel: None,
            extra_conflict_paths=lambda _r, _u, _k: [], owner_extra_paths=lambda _r: ((), ()),
            bundle_suffix=lambda _r, _m: "-fake", restore_header="# fake",
            post_trash_verify=lambda *_a, **_kw: (_ for _ in ()).throw(OSError("post probe boom")),
        )
        # Execute generated restore.sh with a stub `ln` that fails (simulating no hardlink/conflict) on group 1 jsonl.
        bdir = self.root / "fake_restore_bundle"
        (bdir / "sessions" / "--tmp-demo--" / f"{uid_1}-blobs").mkdir(parents=True)
        (bdir / "sessions" / "--tmp-demo--" / f"{uid_1}-blobs" / "a.txt").write_text("blob1", encoding="utf-8")
        (bdir / "sessions" / "--tmp-demo--" / jf1.name).write_text("ORIG1", encoding="utf-8")
        (bdir / "sessions" / "--tmp-demo--" / jf2.name).write_text("ORIG2", encoding="utf-8")
        with mock.patch.dict(mod.PROVIDER_BY_KEY, {"fake_hook": hook_spec}):
            entries = [
                {"uuid": uid_1, "bundle_relpath": f"sessions/--tmp-demo--/{jf1.name}", "original_path": str(jf1.resolve())},
                {"uuid": uid_1, "bundle_relpath": f"sessions/--tmp-demo--/{bd1.name}", "original_path": str(bd1.resolve())},
                {"uuid": uid_2, "bundle_relpath": f"sessions/--tmp-demo--/{jf2.name}", "original_path": str(jf2.resolve())},
            ]
            rsh = mod.build_restore_script(entries, fake_root.resolve(), provider="fake_hook")
        self.assertIn("restore_file_safe", rsh)
        self.assertNotIn('mv "$tmp_dst" "$dst"', rsh)
        self.assertLess(rsh.rindex(bd1.name), rsh.rindex(jf1.name))
        # Remove targets so pre-check passes, then stub ln to fail on jf1 (and create LATE at jf1) while succeeding on jf2!
        jf1.unlink()
        shutil.rmtree(bd1)
        jf2.unlink()
        stub_bin = self.root / "stub_ln_bin"
        stub_bin.mkdir()
        (stub_bin / "ln").write_text(
            f"#!/bin/sh\nif [ \"$2\" = {shlex.quote(str(jf1.resolve()))} ]; then printf LATE > \"$2\"; exit 1; fi\nexec /bin/ln \"$@\"\n",
            encoding="utf-8",
        )
        (stub_bin / "ln").chmod(0o755)
        rsh_path = bdir / "restore.sh"
        rsh_path.write_text(rsh, encoding="utf-8")
        rsh_path.chmod(0o755)
        r_run = subprocess.run(
            ["/bin/sh", str(rsh_path)],
            env={**os.environ, "PATH": f"{stub_bin}:{os.environ.get('PATH', '')}"},
            capture_output=True, text=True,
        )
        self.assertEqual(r_run.returncode, 0, r_run.stderr)
        self.assertEqual(jf1.read_text(encoding="utf-8"), "LATE")  # concurrent file NEVER overwritten!
        self.assertTrue((bdir / "sessions" / "--tmp-demo--" / jf1.name).exists())  # bundle copy preserved!
        self.assertEqual(jf2.read_text(encoding="utf-8"), "ORIG2")  # group 2 STILL restored!
        self.assertIn("WARNING: skipped session(s) remain only", r_run.stdout)

        # Recreate jf1 & bd1 to test move_plans missing key, os.link FileExistsError race, and post_trash_verify exception.
        bd1.mkdir(exist_ok=True)
        (bd1 / "a.txt").write_text("blob1", encoding="utf-8")
        jf1.write_text('{"type":"session","version":3}\n', encoding="utf-8")
        s_hook = mod.SessionRecord(
            "fake_hook", "Fake", fake_root, str(jf1.resolve()), uid_1, "DELETED",
            "@note_deleted_on:12-20", "HookTest", [jf1.resolve(), bd1.resolve()], 64, 0.0,
        )
        with mock.patch.dict(mod.PROVIDER_BY_KEY, {"fake_hook": hook_spec}):
            with self.assertRaises(mod.ContractError):
                mod.trash_profile_bundle(
                    fake_root, [s_hook], mod.Translator("en"),
                    ts="2026-12-29_000001", multi_profile=False, provider="fake_hook",
                    state_db=t / "userdata" / "statev2.sqlite", move_plans={},
                )

        # os.link race: conflict pre-check sees src absent, then os.link raises FileExistsError -> whole group stays in staging!
        def _link_race(dst_p, src_p):
            Path(src_p).write_text("LATE_RACE", encoding="utf-8")
            raise FileExistsError("concurrently created")
        with mock.patch.dict(mod.PROVIDER_BY_KEY, {"fake_hook": hook_spec}), \
                mock.patch.object(mod, "send_bundle_to_trash", side_effect=RuntimeError("trash fail")), \
                mock.patch.object(mod.os, "link", side_effect=_link_race):
            with self.assertRaises(mod.PartialRollbackError) as pr_ctx:
                mod.trash_profile_bundle(
                    fake_root, [s_hook], mod.Translator("en"),
                    ts="2026-12-29_000002", multi_profile=False, provider="fake_hook",
                    state_db=t / "userdata" / "statev2.sqlite",
                    move_plans={s_hook.composite_key: [jf1.resolve(), bd1.resolve()]},
                )
        self.assertEqual(jf1.read_text(encoding="utf-8"), "LATE_RACE")
        # Group-atomic rollback: bd1 was also moved back into staging instead of left half-restored!
        self.assertFalse(bd1.exists())
        self.assertTrue((pr_ctx.exception.bundle_dir / "sessions" / "--tmp-demo--" / bd1.name).exists())
        shutil.rmtree(fake_root / ".t3-clean-staging")

        # post_trash_verify raising OSError must NOT roll back and must append warning with bundle name.
        bd1.mkdir()
        (bd1 / "a.txt").write_text("blob1", encoding="utf-8")
        pt_warns: List[str] = []
        with mock.patch.dict(mod.PROVIDER_BY_KEY, {"fake_hook": hook_spec}):
            bname_ok = mod.trash_profile_bundle(
                fake_root, [s_hook], mod.Translator("en"),
                ts="2026-12-29_000003", multi_profile=False, provider="fake_hook",
                state_db=t / "userdata" / "statev2.sqlite",
                move_plans={s_hook.composite_key: [jf1.resolve(), bd1.resolve()]},
                post_trash_warnings=pt_warns,
            )
        self.assertTrue(pt_warns and bname_ok in pt_warns[0])

    def test_tui_confirm_advisory_preservation_and_result_stability(self):
        mod = load_module()
        st, tr = mod.Style(False), mod.Translator("en")
        root = self.root / "t_s7"
        chosen = [
            mod.SessionRecord("claude", "Claude Code", root, f"k{i}", f"44444444-0000-0000-0000-00000000000{i}",
                              "DELETED" if i < 3 else "SUPERSEDED", "@note_deleted_on:12-20", f"[app] Chat {i}",
                              [], 1024 * (i + 1), 0.0)
            for i in range(6)
        ]
        # 74x20 with 6 sessions + both Claude deleted & superseded advisories + index line:
        # list must paginate BEFORE truncating safety advisories, badge width must fit 'Superseded', index uses '+'.
        frames: List[List[str]] = []
        keys = iter(["pgdn", "esc"])
        with mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda lines, *a, **kw: frames.append(list(lines))), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(keys)):
            confirmed, _ = mod.tui_confirm_cleanup(
                chosen, prune_summaries=True, orphan_summary_count=2, can_toggle_prune=True,
                st=st, tr=tr,
            )
        self.assertFalse(confirmed)
        self.assertEqual(len(frames), 2)
        for frame in frames:
            self.assertLessEqual(len(frame), 20, frame)
            joined = " ".join(ln.strip().strip("│").strip() for ln in frame if "│" in ln)
            # Full safety advisories stay intact (not truncated to ellipsis)!
            self.assertIn("no longer resumable in Claude Code; restore via restore.sh in Trash.", joined)
            self.assertIn("run restore.sh before rolling back past 2 compactions.", joined)
            self.assertNotIn("Superse…", joined)
            self.assertIn("+ Also remove 2 matching summaries.db", joined)
            self.assertIn("Move to Trash · 6 session(s)", "\n".join(frame))
        self.assertTrue(any("↓ +" in ln for ln in frames[0]))
        self.assertTrue(any("↑ +" in ln for ln in frames[1]))

        # Result page: height stays constant across scroll, error title omits "Trash · Restorable".
        outcome_err = mod.CleanupOutcome(
            exit_code=1, has_errors=True,
            display_items=[("err", f"Failed item {i}: permission denied") for i in range(25)],
        )
        res_frames: List[List[str]] = []
        rkeys = iter(["down", "pgdn", "esc"])
        with mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda lines, *a, **kw: res_frames.append(list(lines))), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(rkeys)):
            mod.tui_show_cleanup_result(outcome_err, st=st, tr=tr)
        self.assertEqual(len({len(f) for f in res_frames}), 1, [len(f) for f in res_frames])
        self.assertNotIn("Restorable", "\n".join(res_frames[0]))

        # View all sessions: counts sum exactly to len(all_sessions) (no buffer+deleted/locked overlap)
        # AND 74-col EN with all 6 categories stays strictly inside the 74-col card border!
        v_sessions = [
            mod.SessionRecord("antigravity", "p", root, "k0", "00000000-0000-0000-0000-000000000000", "ACTIVE", "@note_active", "Act", [], 1024, 0.0),
            mod.SessionRecord("antigravity", "p", root, "k1", "00000000-0000-0000-0000-000000000001", "DELETED", "@note_deleted_on:12-20", "Del", [], 1024, 0.0),
            mod.SessionRecord("antigravity", "p", root, "k2", "00000000-0000-0000-0000-000000000002", "SUPERSEDED", "@note_super", "Sup", [], 1024, 0.0),
            mod.SessionRecord("antigravity", "p", root, "k3", "00000000-0000-0000-0000-000000000003", "UNKNOWN", "@note_unknown", "Unk", [], 1024, 0.0),
            mod.SessionRecord("claude", "Claude Code", root, "k4", "00000000-0000-0000-0000-000000000004", "DELETED", "", "BufDelLocked", [], 1024, 0.0, locked=True, rollback_buffer=True),
            mod.SessionRecord("antigravity", "p", root, "k5", "00000000-0000-0000-0000-000000000005", "DELETED", "", "Lock", [], 1024, 0.0, locked=True),
        ]
        v_reps = [mod.ProfileReport("antigravity", "p", root, v_sessions[:4] + [v_sessions[5]]), mod.ProfileReport("claude", "Claude Code", root, [v_sessions[4]])]
        v_frames: List[List[str]] = []
        with mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                mock.patch.object(mod, "paint_screen", side_effect=lambda lines, *a, **kw: v_frames.append(list(lines))), \
                mock.patch.object(mod, "read_key", return_value="esc"):
            mod.tui_view_all_sessions(v_reps, st, tr)
        self.assertEqual(len(v_frames), 1)
        vf = v_frames[0]
        self.assertLessEqual(len(vf), 20, vf)
        box_lines = [ln for ln in vf if "│" in ln]
        for bl in box_lines:
            self.assertEqual(mod.display_width(bl), 72, bl)  # exact 74-col box border width, zero overflow!
        joined_box = " ".join(ln.strip().strip("│").strip() for ln in box_lines)
        counts = [int(m) for m in re.findall(r"(?:Active|Deleted|Superseded|Unlinked|Buffer|Locked) (\d+)", joined_box)]
        self.assertEqual(len(counts), 6, joined_box)
        self.assertEqual(sum(counts), len(v_sessions), (counts, joined_box))


if __name__ == "__main__":
    unittest.main()
