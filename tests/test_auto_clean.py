"""Tests for the agy-in-use guard, the cleanup lock, and scheduled cleanup (isolated; no real scheduler)."""

from __future__ import annotations

import contextlib
import fcntl
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import test_t3_session_cleaner as base

mod = base.mod
UNKNOWN_ID = "44444444-4444-4444-4444-444444444444"
SUPER_ID = "55555555-5555-5555-5555-555555555555"


class AutoCleanCase(base.TestT3SessionCleaner):
    """Shares the isolated environment without re-running the inherited tests."""


for _name in dir(base.TestT3SessionCleaner):
    if _name.startswith("test_"):
        setattr(AutoCleanCase, _name, None)


class TestAgyGuard(AutoCleanCase):
    def _fixture(self, name: str, *, age_hours: float = 1.0, **kwargs):
        t = self.root / name
        acps, deleted = base.make_fixture(t, del_age_hours=age_hours, **kwargs)
        self._insert_superseded(t, acps[0], SUPER_ID, 1024)
        unknown = acps[0] / "conversations" / f"{UNKNOWN_ID}.db"
        unknown.write_bytes(b"U" * 1024)
        stamp = time.time() - age_hours * 3600
        for uid in (UNKNOWN_ID, SUPER_ID):
            os.utime(acps[0] / "conversations" / f"{uid}.db", (stamp, stamp))
        return t, acps, deleted

    @contextlib.contextmanager
    def _process(self, code: str, *args: str):
        proc = subprocess.Popen(
            [sys.executable, "-c", code, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )
        try:
            self.assertEqual(proc.stdout.readline().strip(), b"ready")
            yield proc
        finally:
            proc.kill()
            proc.communicate()

    def _agy(self, acp: Path):
        """A process that names the profile like T3's agy but holds no session or index file."""
        return self._process(
            "print('ready', flush=True); input()", "acp", "--gemini-dir", str(acp.parent)
        )

    def _plan(self, t: Path, *, min_age: float = 0.0, skip_lsof: bool = False):
        _, reports = mod.build_plan(
            t, include_superseded=True, include_unknown=True, min_age_hours=min_age, skip_lsof=skip_lsof
        )
        return reports

    @staticmethod
    def _by_id(reports):
        return {s.uuid: s for rep in reports for s in rep.sessions if s.category != "ACTIVE"}

    def test_recent_superseded_and_unknown_wait_for_agy_while_deleted_do_not(self):
        t, acps, deleted = self._fixture("t_guard")
        with self._agy(acps[0]):
            rows = self._by_id(self._plan(t))
            for uid in (UNKNOWN_ID, SUPER_ID):
                self.assertFalse(rows[uid].locked, "agy must not hold the file, or this proves nothing")
                self.assertTrue(rows[uid].agy_blocked)
                self.assertFalse(rows[uid].selected)
                self.assertFalse(rows[uid].selectable_in_tui)
                self.assertEqual(rows[uid].skip_reason, "@note_agy")
            self.assertTrue(all(rows[uid].selected for uid in deleted))
            snap = mod.build_menu_snapshot(self._plan(t))
            self.assertEqual({s.uuid for s in snap.deep_targets}, set(deleted))
            self.assertEqual([s.uuid for s in snap.superseded], [SUPER_ID])  # still counted on the home card
        rows = self._by_id(self._plan(t))
        self.assertTrue(all(s.selected and not s.agy_blocked for s in rows.values()))

    def test_guard_window_is_a_fixed_24_hours(self):
        for hours, min_age, held in ((23.9, 0.0, True), (23.9, 1.0, True), (24.1, 0.0, False), (24.1, 48.0, False)):
            with self.subTest(hours=hours, min_age=min_age):
                t, acps, _ = self._fixture(f"t_win_{hours}_{min_age}", age_hours=hours)
                with self._agy(acps[0]):
                    rows = self._by_id(self._plan(t, min_age=min_age))
                self.assertEqual({rows[u].agy_blocked for u in (UNKNOWN_ID, SUPER_ID)}, {held})

    def test_agy_started_after_the_scan_is_caught_before_writing(self):
        t, acps, deleted = self._fixture("t_late")
        chosen = [s for s in self._by_id(self._plan(t)).values() if s.selected]
        self.assertEqual(len(chosen), 4)
        tr = mod.Translator("en")
        with self._agy(acps[0]):
            for skip in (False, True):
                approved, blocked = mod.reverify_before_execute(t, tr, chosen, skip_lsof=skip, min_age_hours=0.0)
                self.assertEqual({s.uuid for s in approved}, set(deleted))
                self.assertEqual({(s.uuid, why) for s, why in blocked}, {(u, tr("rev_agy")) for u in (UNKNOWN_ID, SUPER_ID)})
        approved, blocked = mod.reverify_before_execute(t, tr, chosen, skip_lsof=False, min_age_hours=0.0)
        self.assertEqual((len(approved), blocked), (4, []))

    def test_cli_skip_lsof_cannot_bypass_the_guard(self):
        t, acps, deleted = self._fixture("t_cli")
        cmd = [str(base.SCRIPT), "--t3-home", str(t), "--apply", "-y", "--include-unknown", "--include-superseded",
               "--min-age", "0", "--skip-lsof", "--no-color"]
        conv = acps[0] / "conversations"
        with self._agy(acps[0]):
            res = subprocess.run(cmd, env=self.env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("agy running", res.stdout)
        self.assertTrue((conv / f"{UNKNOWN_ID}.db").exists() and (conv / f"{SUPER_ID}.db").exists())
        self.assertFalse(any((conv / f"{u}.db").exists() for u in deleted))
        res = subprocess.run(cmd, env=self.env, capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse((conv / f"{UNKNOWN_ID}.db").exists() or (conv / f"{SUPER_ID}.db").exists())

    def test_failed_process_probe_counts_as_running(self):
        t, acps, deleted = self._fixture("t_unverified")
        chosen = [s for s in self._by_id(self._plan(t)).values() if s.selected]
        fail = {acps[0].parent: (False, "ps failed")}
        with mock.patch.object(mod, "inspect_plan_probes", return_value=(True, None, {acps[0]: (set(), False, None)}, fail)):
            rows = self._by_id(self._plan(t))
            self.assertTrue(rows[UNKNOWN_ID].agy_blocked and rows[SUPER_ID].agy_blocked)
            approved, _ = mod.reverify_before_execute(t, mod.Translator("en"), chosen, skip_lsof=False, min_age_hours=0.0)
        self.assertEqual({s.uuid for s in approved}, set(deleted))

    def test_running_t3_alone_does_not_hold_sessions_back(self):
        t, acps, _ = self._fixture("t_owner")
        code = (
            "import sqlite3,sys; c=sqlite3.connect(sys.argv[1],isolation_level=None);"
            "c.execute('BEGIN EXCLUSIVE'); print('ready', flush=True); input()"
        )
        tr = mod.Translator("en")
        with self._process(code, str(t / "userdata" / "server-owner.sqlite")):
            self.assertTrue(mod.inspect_t3_owner_lock(t / "userdata")[0])
            chosen = [s for s in self._by_id(self._plan(t)).values() if s.selected]
            self.assertEqual(len(chosen), 4)
            self.assertEqual(mod.reverify_before_execute(t, tr, chosen, skip_lsof=False, min_age_hours=0.0)[1], [])
            # Locked by a process this probe cannot see: agy could be invisible too.
            real = mod.inspect_plan_probes

            def hidden(*args, **kwargs):
                _, err, handles, procs = real(*args, **kwargs)
                return False, err, handles, procs

            with mock.patch.object(mod, "inspect_plan_probes", side_effect=hidden):
                _, blocked = mod.reverify_before_execute(t, tr, chosen, skip_lsof=False, min_age_hours=0.0)
            self.assertEqual({s.uuid for s, _ in blocked}, {UNKNOWN_ID, SUPER_ID})

    def test_guard_is_per_profile(self):
        t, acps, _ = self._fixture("t_multi", multi_profile=True)
        other = "66666666-6666-6666-6666-666666666666"
        (acps[1] / "conversations" / f"{other}.db").write_bytes(b"U")
        with self._agy(acps[0]):
            rows = self._by_id(self._plan(t))
            self.assertTrue(rows[UNKNOWN_ID].agy_blocked)
            self.assertTrue(rows[other].selected)

    def test_second_cleanup_is_refused_while_one_is_running(self):
        t, acps, deleted = self._fixture("t_lock")
        chosen = [s for s in self._by_id(self._plan(t)).values() if s.selected]
        kwargs = dict(prune_summaries=True, skip_lsof=False, st=mod.Style(False), tr=mod.Translator("en"), min_age_hours=0.0)
        fd = os.open(t / "userdata", os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            out = mod._run_cleanup(t, chosen, **kwargs)
        finally:
            os.close(fd)
        self.assertEqual((out.exit_code, out.lock_busy, out.cleaned_count), (1, True, 0))
        self.assertEqual(list(self.trash_dir.iterdir()), [])
        out = mod._run_cleanup(t, chosen, **kwargs)
        self.assertEqual((out.exit_code, out.cleaned_count), (0, 4))


if __name__ == "__main__":
    base.unittest.main()
