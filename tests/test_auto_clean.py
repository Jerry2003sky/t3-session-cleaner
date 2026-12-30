"""Tests for the agy-in-use guard, the cleanup lock, and scheduled cleanup (isolated; no real scheduler)."""

from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import test_t3_session_cleaner as base

mod = base.mod
UNKNOWN_ID = "44444444-4444-4444-4444-444444444444"
SUPER_ID = "55555555-5555-5555-5555-555555555555"
HOLD_OPEN = "import sys; f = open(sys.argv[1], 'rb'); print('ready', flush=True); sys.stdin.read()"


class AutoCleanCase(base.TestT3SessionCleaner):
    """Shares the isolated environment without re-running the inherited tests."""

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
                self.assertEqual(rows[uid].hard_block_reason, "agy_active_guard")
                self.assertFalse(rows[uid].selected)
                self.assertFalse(rows[uid].selectable_in_tui)
                self.assertEqual(rows[uid].skip_reason, "@note_agy")
            self.assertTrue(all(rows[uid].selected for uid in deleted))
            snap = mod.build_menu_snapshot(self._plan(t))
            self.assertEqual({s.uuid for s in snap.deep_targets}, set(deleted))
            self.assertEqual([s.uuid for s in snap.superseded], [SUPER_ID])  # still counted on the home card
        rows = self._by_id(self._plan(t))
        self.assertTrue(all(s.selected and s.hard_block_reason is None for s in rows.values()))

    def test_guard_window_is_a_fixed_12_hours(self):
        for hours, min_age, held in ((11.9, 0.0, True), (11.9, 1.0, True), (12.1, 0.0, False), (12.1, 48.0, False)):
            with self.subTest(hours=hours, min_age=min_age):
                t, acps, _ = self._fixture(f"t_win_{hours}_{min_age}", age_hours=hours)
                with self._agy(acps[0]):
                    rows = self._by_id(self._plan(t, min_age=min_age))
                self.assertEqual({rows[u].hard_block_reason == "agy_active_guard" for u in (UNKNOWN_ID, SUPER_ID)}, {held})

    def test_in_memory_cooldown_toggle_matches_a_fresh_scan(self):
        def rows(reports):
            return {
                u: (s.too_recent, s.selected, s.skip_reason, s.hard_block_reason, s.selectable_in_tui)
                for u, s in self._by_id(reports).items()
            }

        for hours in (1.0, 11.9, 12.1):
            for running in (False, True):
                with self.subTest(hours=hours, agy=running):
                    t, acps, _ = self._fixture(f"t_toggle_{hours}_{running}", age_hours=hours)
                    with self._agy(acps[0]) if running else contextlib.nullcontext():
                        on, off = self._plan(t, min_age=mod.DEFAULT_MIN_AGE_HOURS), self._plan(t)
                    want_on, want_off = rows(on), rows(off)
                    self.assertEqual(want_on != want_off, hours < 12)
                    mod._reapply_reports_cooldown(on, 0.0, time.time())
                    mod._reapply_reports_cooldown(off, mod.DEFAULT_MIN_AGE_HOURS, time.time())
                    self.assertEqual((rows(on), rows(off)), (want_off, want_on))

    def test_index_refresh_notices_agy_before_the_cooldown_is_switched_off(self):
        t, acps, _ = self._fixture("t_refresh", del_sizes=(), orphan_ids=("33333333-3333-3333-3333-000000000001",))
        args = mod.build_arg_parser().parse_args(["--t3-home", str(t), "--lang", "en"])
        snaps = []
        real_snapshot = mod.build_menu_snapshot

        def snapshot(*a, **kw):
            snaps.append(real_snapshot(*a, **kw))
            return snaps[-1]

        with mock.patch.object(mod, "RawTerminalSession", return_value=mock.MagicMock(__enter__=lambda s: s, __exit__=lambda *a: None)), \
                mock.patch.object(sys.stdin, "isatty", return_value=True), \
                mock.patch.object(sys.stdout, "isatty", return_value=True), \
                mock.patch.object(mod, "_term_size", return_value=(74, 20)), \
                mock.patch.object(mod, "paint_screen"), \
                mock.patch.object(mod, "build_menu_snapshot", side_effect=snapshot):
            agy = self._agy(acps[0])

            def keys():
                agy.__enter__()  # agy starts after the first scan, right before the index-only refresh
                yield "enter"
                yield "c"
                yield "q"

            pressed = keys()
            try:
                with mock.patch.object(mod, "read_key", side_effect=lambda: next(pressed)):
                    self.assertEqual(mod.run_interactive_menu(
                        t, self._plan(t, min_age=mod.DEFAULT_MIN_AGE_HOURS), args, mod.Style(False), mod.Translator("en"),
                        init_provider_prefs={
                            "antigravity": mod.TuiProviderPref(True, {"superseded", "unknown", "index"}),
                            "claude": mod.TuiProviderPref(False, {"deleted"}),
                            "pi": mod.TuiProviderPref(False, {"deleted"}),
                        },
                    ), 0)
            finally:
                agy.__exit__(None, None, None)
        self.assertEqual(len(snaps), 3)  # start, index refresh, toggle
        self.assertTrue(snaps[-1].busy_acps)
        self.assertEqual(snaps[-1].clean_targets, [])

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
            self.assertEqual((rows[UNKNOWN_ID].hard_block_reason, rows[SUPER_ID].hard_block_reason), ("agy_active_guard", "agy_active_guard"))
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
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    mod.main(["--t3-home", str(t), "-n", "--skip-lsof", "--include-unknown", "--min-age", "0", "--lang", "en"])
            self.assertEqual({s.uuid for s, _ in blocked}, {UNKNOWN_ID, SUPER_ID})
            self.assertIn("agy running", out.getvalue())

    def test_guard_is_per_profile(self):
        t, acps, _ = self._fixture("t_multi", multi_profile=True)
        other = "66666666-6666-6666-6666-666666666666"
        (acps[1] / "conversations" / f"{other}.db").write_bytes(b"U")
        with self._agy(acps[0]):
            rows = self._by_id(self._plan(t))
            self.assertEqual(rows[UNKNOWN_ID].hard_block_reason, "agy_active_guard")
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


STUB = """#!/bin/sh
dir=%(dir)s
echo "$*" >> "$dir/calls"
if [ -e "$dir/bus_down" ]; then echo "Failed to connect to bus" >&2; exit 1; fi
case "$*" in
  print*) [ -e "$dir/active" ] || exit 113 ;;
  *is-active*) [ -e "$dir/active" ] || { echo inactive; exit 3; } ;;
  bootout*|*" stop "*) [ -e "$dir/stuck" ] || rm -f "$dir/active" ;;
  bootstrap*|*" start "*)
    case "$1" in bootstrap) [ ! -e "$dir/active" ] || exit 5 ;; esac  # launchd refuses a loaded label
    if [ -e "$dir/fail" ]; then echo "simulated failure" >&2; exit 5; fi
    touch "$dir/active" ;;
esac
"""


class TestSchedule(AutoCleanCase):
    def setUp(self):
        super().setUp()
        self.sched = self.root / "sched"
        self.sched.mkdir()
        stub = self.sched / "stub"
        stub.write_text(STUB % {"dir": self.sched}, encoding="utf-8")
        stub.chmod(0o755)
        self.script = self.home / "bin" / "t3-session-cleaner"
        self.script.parent.mkdir()
        shutil.copy2(base.SCRIPT, self.script)
        extra = {"T3_CLEAN_SCHEDULER_BIN": str(stub)}
        os.environ.update(extra)
        self.env.update(extra)
        self.cfg = self.cfg_dir / "t3-session-cleaner"
        self.tr = mod.Translator("en")
        patcher = mock.patch.object(mod, "__file__", str(self.script))
        patcher.start()
        self.addCleanup(patcher.stop)
        # In-process scheduled runs replace the handler.
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))

    def _cli(self, *args: str):
        return subprocess.run(
            [sys.executable, str(self.script), "--no-color", *args], env=self.env, capture_output=True, text=True,
            stdin=subprocess.DEVNULL,
        )

    def _settings(self, **changes) -> None:
        self.cfg.mkdir(parents=True, exist_ok=True)
        data = {**mod.AutoSettings().to_v1_dict(), **changes}
        (self.cfg / "schedule.json").write_text(json.dumps(data), encoding="utf-8")

    def _last(self) -> dict:
        return json.loads((self.cfg / "schedule-last.json").read_text(encoding="utf-8"))

    def _run(self, t: Path) -> int:
        with contextlib.redirect_stdout(io.StringIO()):
            return mod.run_auto_clean(t, mod.Style(False), self.tr)

    def _rows(self, acp: Path) -> int:
        with contextlib.closing(base.sqlite3.connect(acp / "conversation_summaries.db")) as conn:
            return conn.execute("SELECT count(*) FROM conversation_summaries").fetchone()[0]

    @staticmethod
    def _shell_ids(count: int):
        return tuple(f"33333333-3333-3333-3333-{i:012d}" for i in range(count))

    # What a scheduled run cleans

    def test_run_follows_the_saved_settings_only(self):
        for i, (flags, expected) in enumerate((
            ({}, set()),
            ({"ignore_cooldown": True}, {"deleted"}),
            ({"ignore_cooldown": True, "superseded": True}, {"deleted", "super"}),
            ({"ignore_cooldown": True, "unknown": True}, {"deleted", "unknown"}),
        )):
            with self.subTest(flags=flags):
                t = self.root / f"t_run_{i}"
                acps, deleted = base.make_fixture(t, del_age_hours=1.0, del_sizes=(1024,))
                self._insert_superseded(t, acps[0], SUPER_ID, 1024)
                conv = acps[0] / "conversations"
                (conv / f"{UNKNOWN_ID}.db").write_bytes(b"U")
                os.utime(conv / f"{SUPER_ID}.db")
                self._settings(index=False, **flags)
                self.assertEqual(self._run(t), 0)
                names = {"deleted": deleted[0], "super": SUPER_ID, "unknown": UNKNOWN_ID}
                self.assertEqual({k for k, u in names.items() if not (conv / f"{u}.db").exists()}, expected)
                self.assertEqual((self._last()["state"], self._last()["sessions"]), ("done", len(expected)))

    def test_default_cooldown_is_12_hours_and_pi_keeps_its_floor(self):
        import test_pi_cleanup as pi_t

        for hours, cleaned in ((11.0, False), (13.0, True)):
            with self.subTest(hours=hours):
                t = self.root / f"t_auto_{hours:g}"
                acps, deleted = base.make_fixture(t, del_age_hours=hours, del_sizes=(1024,))
                self._settings(index=False)
                self.assertEqual(self._run(t), 0)
                self.assertEqual(not (acps[0] / "conversations" / f"{deleted[0]}.db").exists(), cleaned)

        now = time.time() + 72 * 3600  # Age st_ctime of the Pi files past every window.
        old = time.time() - 3600
        uid = "33333333-3333-4333-8333-000000000077"
        for hours, ignore, cleaned in ((5.0, True, False), (7.0, True, True), (11.0, False, False), (13.0, False, True)):
            with self.subTest(pi_hours=hours, ignore=ignore):
                t, pi_home = self.root / f"t_pi_{hours:g}", self.root / f"pi_{hours:g}"
                pi_home.mkdir()
                entry = {"type": "message", "id": "d1", "timestamp": pi_t._iso_utc(old - 500), "message": {"role": "user", "content": "d"}}
                path = pi_t._write_pi_session(pi_home, "--auto--", uid, header_ts=pi_t._iso_utc(old - 600), mtime=old, entries=[entry])
                pi_t._add_pi_thread(
                    pi_t._make_pi_t3_db(t), tid="t-del", title="Del", jsonl_path=path, head_id="d1", deleted_at=pi_t._iso_utc(now - hours * 3600),
                    turns=[("td", "completed", pi_t._iso_utc(old - 500), pi_t._iso_utc(old - 500), "d1")],
                )
                cfg = mod.AutoSettings(antigravity_enabled=False, index=False, pi_enabled=True, pi_deleted=True, ignore_cooldown=ignore)
                mod.enable_auto_clean(cfg, t, self.tr, pi_home=pi_home)
                with mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)), \
                        mock.patch.object(mod.time, "time", return_value=now), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(mod.run_auto_clean(t, mod.Style(False), self.tr, pi_home=pi_home), 0)
                self.assertEqual(not path.exists(), cleaned)

    def test_default_cooldown_and_nothing_to_do_leaves_trash_alone(self):
        t = self.root / "t_default"
        acps, deleted = base.make_fixture(t, del_sizes=(1024,), orphan_ids=self._shell_ids(1))
        self._settings()
        res = self._cli("--schedule", "run", "--t3-home", str(t))
        self.assertEqual((res.returncode, res.stderr), (0, ""))
        self.assertEqual(self._rows(acps[0]), 1)  # the cleaned profile drops its stale rows too
        bundles = sorted(p.name for p in self.trash_dir.iterdir())
        self.assertEqual(len(bundles), 2)
        last_raw = (self.cfg / "schedule-last.json").read_text(encoding="utf-8")
        self.assertNotIn(deleted[0], last_raw + res.stdout)
        self.assertNotIn("Deleted 1", last_raw + res.stdout)
        res = self._cli("--schedule", "run", "--t3-home", str(t))
        self.assertIn("nothing to clean", res.stdout)
        self.assertEqual(sorted(p.name for p in self.trash_dir.iterdir()), bundles)

    def test_index_threshold_counts_each_profile_alone(self):
        for rows, pruned in ((19, False), (20, True)):
            with self.subTest(rows=rows):
                t = self.root / f"t_rows_{rows}"
                acps, _ = base.make_fixture(t, del_sizes=(), orphan_ids=self._shell_ids(rows))
                self._settings()
                self.assertEqual(self._run(t), 0)
                self.assertEqual(self._rows(acps[0]), 1 if pruned else rows + 1)
        t = self.root / "t_rows_multi"
        acps, _ = base.make_fixture(t, del_sizes=(1024,), orphan_ids=self._shell_ids(2), multi_profile=True)
        self._settings()
        self.assertEqual(self._run(t), 0)
        self.assertEqual([self._rows(a) for a in acps], [1, 3])
        t = self.root / "t_rows_off"
        acps, _ = base.make_fixture(t, del_sizes=(), orphan_ids=self._shell_ids(30))
        self._settings(index=False)
        self.assertEqual(self._run(t), 0)
        self.assertEqual(self._rows(acps[0]), 31)

    def test_blocked_sessions_do_not_unlock_the_index(self):
        t = self.root / "t_blocked"
        acps, _ = base.make_fixture(t, del_sizes=(1024,), orphan_ids=self._shell_ids(2))
        self._settings()
        with mock.patch.object(mod, "reverify_before_execute", side_effect=lambda _h, _tr, chosen, **_k: ([], [(s, "x") for s in chosen])):
            self.assertEqual(self._run(t), 0)
        self.assertEqual(self._rows(acps[0]), 4)
        self.assertEqual((self._last()["state"], self._last()["sessions"]), ("partial", 0))
        self.assertEqual(list(self.trash_dir.iterdir()), [])

    def test_missing_or_invalid_settings_refuse_to_run(self):
        t = self.root / "t_invalid"
        _, deleted = base.make_fixture(t)
        good = mod.AutoSettings().to_v1_dict()
        bad = [None, "{", "[]", {"mode": "daily"}, {**good, "extra": 1}, {**good, "mode": "hourly"}, {**good, "every": 5},
               {**good, "time": "24:00"}, {**good, "index": 1}, {**good, "every": True}, {**good, "time": "12:00\n"}]
        for raw in bad:
            with self.subTest(raw=raw):
                self.cfg.mkdir(parents=True, exist_ok=True)
                path = self.cfg / "schedule.json"
                path.unlink() if path.exists() else None
                if raw is not None:
                    path.write_text(raw if isinstance(raw, str) else json.dumps(raw), encoding="utf-8")
                self.assertEqual(self._run(t), 2)
                self.assertEqual(self._last()["state"], "settings")
        self.assertEqual(list(self.trash_dir.iterdir()), [])

    def test_safety_refusals_are_recorded(self):
        t = self.root / "t_refuse"
        base.make_fixture(t)
        self._settings()
        fd = os.open(t / "userdata", os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertEqual(self._run(t), 1)
        finally:
            os.close(fd)
        self.assertEqual(self._last()["state"], "busy")
        with mock.patch.object(mod, "inspect_owner_mismatch", return_value="owner differs"):
            self.assertEqual(self._run(t), 2)
        self.assertEqual(self._last()["state"], "refused")
        real = mod.inspect_plan_probes

        def no_handles(*args, **kwargs):
            owner, err, handles, procs = real(*args, **kwargs)
            return owner, err, {acp: (set(), False, "lsof failed") for acp in handles}, procs

        with mock.patch.object(mod, "inspect_plan_probes", side_effect=no_handles):
            self.assertEqual(self._run(t), 2)
        self.assertEqual(self._last()["state"], "refused")
        (t / "userdata" / "statev3.sqlite").write_bytes(b"")
        self.assertEqual(self._run(t), 2)
        self.assertEqual(self._last()["state"], "refused")
        self.assertEqual(list(self.trash_dir.iterdir()), [])

    def test_run_keeps_a_deleted_session_another_process_holds_open(self):
        t = self.root / "t_held"
        acps, deleted = base.make_fixture(t)
        self._settings(ignore_cooldown=True, index=False)
        held, free = (acps[0] / "conversations" / f"{u}.db" for u in deleted[:2])
        with self._process(HOLD_OPEN, str(held)):
            self.assertEqual(self._run(t), 0)
        self.assertTrue(held.exists())
        self.assertFalse(free.exists())
        self.assertEqual(self._last()["state"], "done")  # already left out by the scan, not only by the final check

    def test_run_checks_open_files_again_right_before_moving(self):
        t = self.root / "t_late"
        acps, deleted = base.make_fixture(t)
        self._settings(ignore_cooldown=True, index=False)
        held, free = (acps[0] / "conversations" / f"{u}.db" for u in deleted[:2])
        real = mod._run_cleanup

        def opened_after_the_scan(home, chosen, **kwargs):
            self.assertEqual(len(chosen), 2)
            with self._process(HOLD_OPEN, str(held)):
                return real(home, chosen, **kwargs)

        with mock.patch.object(mod, "_run_cleanup", side_effect=opened_after_the_scan):
            self.assertEqual(self._run(t), 0)
        self.assertEqual((held.exists(), free.exists(), self._last()["state"]), (True, False, "partial"))

    def test_leftover_problems_are_not_reported_as_nothing_to_clean(self):
        for problem in ("staging", "index"):
            with self.subTest(problem=problem):
                t = self.root / f"t_{problem}"
                acps, _ = base.make_fixture(t, del_sizes=())
                if problem == "staging":
                    (acps[0].parent / ".t3-clean-staging" / "bundle").mkdir(parents=True)
                else:
                    (acps[0] / "conversation_summaries.db").write_bytes(b"broken" * 500)
                self._settings()
                self.assertEqual(self._run(t), 0)
                self.assertEqual(self._last()["state"], "attention")
                self.assertIn("⚠", self._cli("-n", "--t3-home", str(t)).stdout)  # where the message sends the user

    def test_failures_name_their_stage(self):
        t = self.root / "t_fail"
        base.make_fixture(t, orphan_ids=self._shell_ids(1))
        self._settings()
        with mock.patch.object(mod, "trash_profile_bundle", side_effect=OSError("disk full")):
            self.assertEqual(self._run(t), 1)
        self.assertEqual(self._last()["state"], "trash")
        self.assertIn("OSError", self._last()["err_diag"])
        self.assertNotIn("disk full", self._last()["err_diag"])
        with mock.patch.object(mod, "prune_summaries_db", side_effect=OSError("disk full")):
            self.assertEqual(self._run(t), 1)
        self.assertEqual((self._last()["state"], self._last()["sessions"] > 0), ("index", True))
        self.assertIn("OSError", self._last()["err_diag"])

    def test_last_error_survives_success_and_shows_in_status_and_tui(self):
        t = self.root / "t_err_keep"
        base.make_fixture(t)
        self._settings()
        with mock.patch.object(mod, "trash_profile_bundle", side_effect=OSError(mod.errno.ENOSPC, "CANARY_SECRET_PATH")):
            self.assertEqual(self._run(t), 1)
        first = self._last()
        self.assertIn("OSError(ENOSPC)", first["err_diag"])
        self.assertNotIn("CANARY_SECRET_PATH", first["err_diag"])
        # A later successful run clears "last run" state to done, yet preserves the most recent error.
        self.assertEqual(self._run(t), 0)
        after = self._last()
        self.assertEqual(after["state"], "done")
        self.assertEqual((after["err_at"], after["err_diag"]), (first["err_at"], first["err_diag"]))
        mod.enable_auto_clean(mod.AutoSettings(), t, self.tr)
        for lang in ("zh", "en"):
            with self.subTest(lang=lang):
                tr = mod.Translator(lang)
                st_res = self._cli("--schedule", "status", "--lang", lang)
                self.assertEqual(st_res.returncode, 0)
                self.assertIn(first["err_diag"], st_res.stdout)
                rc, caps = base.run_pty(
                    [sys.executable, str(self.script), "--t3-home", str(t), "--lang", lang], self.env, cols=74, rows=20,
                    steps=[(b"jj", "❯ " + tr("act_auto")), (b"\r", "OSError(ENOSPC)"), b"\x1b", b"\x1b"],
                )
                self.assertEqual(rc, 0)
                self.assertBoxAligned(caps[2], 74, lang)
                self.assertLessEqual(len(caps[2].split("\x1b[H")[-1].split("\n")), 20)
        # Tampered, overflow, and deeply nested schedule-last.json values are rejected safely.
        for bad in (
            {"err_at": True, "err_diag": "0.7.0 | ok"},
            {"err_at": float("nan"), "err_diag": "0.7.0 | ok"},
            {"err_at": 1e20, "err_diag": "0.7.0 | ok"},
            {"err_at": time.time(), "err_diag": "\x1b[31mbad"},
            {"err_at": time.time(), "err_diag": "中文"},
        ):
            (self.cfg / "schedule-last.json").write_text(json.dumps({**after, **bad}), encoding="utf-8")
            self.assertIsNone(mod._auto_last_error_line(self.cfg, self.tr))
        (self.cfg / "schedule-last.json").write_text("[" * 2000 + "]" * 2000, encoding="utf-8")
        self.assertIsNone(mod._read_auto_error(self.cfg))
        self.assertEqual(self._run(t), 0)

    def test_previous_error_preserved_on_busy_partial_and_tui_max_warnings(self):
        t = self.root / "t_err_preserve"
        base.make_fixture(t)
        self._settings()
        with mock.patch.object(mod, "trash_profile_bundle", side_effect=OSError(mod.errno.EIO, "io")):
            self.assertEqual(self._run(t), 1)
        saved_err = (self._last()["err_at"], self._last()["err_diag"])
        # busy (lock held) must not overwrite err_*.
        with mock.patch.object(mod, "_run_cleanup", return_value=mod.CleanupOutcome(exit_code=1, has_errors=True, lock_busy=True)):
            self.assertEqual(self._run(t), 1)
        self.assertEqual((self._last()["state"], self._last()["err_at"], self._last()["err_diag"]), ("busy", *saved_err))
        # partial skip without probe error must not overwrite err_*.
        with mock.patch.object(mod, "_run_cleanup", return_value=mod.CleanupOutcome(exit_code=0, has_warnings=True)):
            self.assertEqual(self._run(t), 0)
        self.assertEqual((self._last()["state"], self._last()["err_at"], self._last()["err_diag"]), ("partial", *saved_err))
        # reverify lsof_error records probe diagnostic in err_diag.
        with mock.patch.object(mod, "_run_cleanup", return_value=mod.CleanupOutcome(exit_code=0, has_warnings=True, probe_diag=mod.format_diag(code="probe"))):
            self.assertEqual(self._run(t), 0)
        self.assertIn(" | probe", self._last()["err_diag"])
        # Concurrent run writing an error while this run is busy/succeeding is preserved on final write.
        concurrent_diag = "0.7.0 | darwin 27.3.0 arm64 | py 3.12.7 | sqlite 3.45.3 | probe"

        def write_concurrent(*_a, **_kw):
            (self.cfg / "schedule-last.json").write_text(
                json.dumps({"started": time.time(), "state": "error", "sessions": 0, "bytes": 0, "rows": 0,
                            "err_at": time.time(), "err_diag": concurrent_diag}),
                encoding="utf-8",
            )
            return mod.CleanupOutcome(exit_code=0)

        with mock.patch.object(mod, "_run_cleanup", side_effect=write_concurrent):
            self.assertEqual(self._run(t), 0)
        self.assertEqual(self._last()["err_diag"], concurrent_diag)
        # Fixed diagnostic codes: settings, owner, staging.
        (self.cfg / "schedule.json").write_text("{", encoding="utf-8")
        self.assertEqual(self._run(t), 2)
        self.assertTrue(self._last()["err_diag"].endswith(" | settings"))
        self._settings()
        with mock.patch.object(mod, "inspect_owner_mismatch", return_value="uid mismatch"):
            self.assertEqual(self._run(t), 2)
        self.assertTrue(self._last()["err_diag"].endswith(" | owner"))
        t_stg = self.root / "t_stg_code"
        acps_s, _ = base.make_fixture(t_stg, del_sizes=())
        (acps_s[0].parent / ".t3-clean-staging" / "bundle").mkdir(parents=True)
        self.assertEqual(self._run(t_stg), 0)
        self.assertTrue(self._last()["err_diag"].endswith(" | staging"))
        # 74x20 settings page with 200-char err_diag + multiple warnings stays aligned and <= 20 rows.
        long_diag = "0.7.0 | darwin 27.3.0 arm64 | py 3.12.7 | sqlite 3.45.3 | ContractError | " + "x" * 130
        (self.cfg / "schedule-last.json").write_text(
            json.dumps({**self._last(), "err_diag": long_diag[:200]}), encoding="utf-8"
        )
        other = self.root / "other_home"
        base.make_fixture(other)
        mod.enable_auto_clean(mod.AutoSettings(), other, self.tr)
        rc, caps = base.run_pty(
            [sys.executable, str(self.script), "--t3-home", str(t), "--lang", "zh"], self.env, cols=74, rows=20,
            steps=[(b"jjj", "❯ " + mod.Translator("zh")("act_auto")), (b"\r", "ContractError"), b"\x1b", b"\x1b"],
        )
        self.assertEqual(rc, 0)
        self.assertBoxAligned(caps[2], 74, "zh")
        self.assertLessEqual(len(caps[2].split("\x1b[H")[-1].split("\n")), 20)

    def test_mixed_profile_failures_and_idx_schema_contract(self):
        # Combo A: profile 1 read error (symlink) + profile 2 index contract error -> state=contract with ContractError.
        t1 = self.root / "t_mix_a"
        acps1, _ = base.make_fixture(t1, del_sizes=(), orphan_ids=self._shell_ids(20), multi_profile=True)
        dummy = self.root / "sym_target"
        dummy.write_bytes(b"")
        (acps1[0] / "conversation_summaries.db").unlink()
        (acps1[0] / "conversation_summaries.db").symlink_to(dummy)
        conn1 = mod.sqlite3.connect(acps1[1] / "conversation_summaries.db")
        conn1.execute("CREATE TABLE extra_tbl_b (k TEXT)")
        conn1.commit()
        conn1.close()
        self._settings()
        self.assertEqual(self._run(t1), 0)
        last1 = self._last()
        self.assertEqual(last1["state"], "contract")
        self.assertIn("ContractError", last1["err_diag"])
        self.assertIn("extra_tbl_b", last1["err_diag"])
        self.assertNotIn("idx_symlink", last1["err_diag"])

        # Combo B: profile 1 index contract error + profile 2 OSError(ENOSPC) -> state=index with OSError(ENOSPC).
        t2 = self.root / "t_mix_b"
        acps2, _ = base.make_fixture(t2, del_sizes=(), orphan_ids=self._shell_ids(20), multi_profile=True)
        conn2 = mod.sqlite3.connect(acps2[0] / "conversation_summaries.db")
        conn2.execute("CREATE TABLE extra_tbl_a (k TEXT)")
        conn2.commit()
        conn2.close()
        real_prune = mod.prune_summaries_db

        def fail_second(acp_dir, *a, **kw):
            if acp_dir == acps2[1]:
                raise OSError(mod.errno.ENOSPC, "full")
            return real_prune(acp_dir, *a, **kw)

        with mock.patch.object(mod, "prune_summaries_db", side_effect=fail_second):
            self.assertEqual(self._run(t2), 1)
        last2 = self._last()
        self.assertEqual(last2["state"], "index")
        self.assertIn("OSError(ENOSPC)", last2["err_diag"])
        self.assertNotIn("extra_tbl_a", last2["err_diag"])

        # Missing conversation_id column in conversation_summaries.db -> state=contract with idx_schema.
        t3 = self.root / "t_idx_schema"
        acps3, _ = base.make_fixture(t3, del_sizes=())
        sdb3 = acps3[0] / "conversation_summaries.db"
        sdb3.unlink()
        conn3 = mod.sqlite3.connect(sdb3)
        conn3.execute("CREATE TABLE conversation_summaries (id TEXT)")
        conn3.commit()
        conn3.close()
        self.assertEqual(self._run(t3), 0)
        last3 = self._last()
        self.assertEqual(last3["state"], "contract")
        self.assertIn("idx_schema", last3["err_diag"])
        self.assertIn("cols=id", last3["err_diag"])

    def test_index_contract_failure_is_distinct_from_partial_skip(self):
        t = self.root / "t_idx_contract"
        acps, _ = base.make_fixture(t, del_sizes=(), orphan_ids=self._shell_ids(20))
        conn = mod.sqlite3.connect(acps[0] / "conversation_summaries.db")
        conn.execute("CREATE TABLE future_agy_meta (k TEXT)")
        conn.commit()
        conn.close()
        self._settings()
        self.assertEqual(self._run(t), 0)
        last = self._last()
        self.assertEqual(last["state"], "contract")
        self.assertIn("ContractError", last["err_diag"])
        self.assertIn("future_agy_meta", last["err_diag"])
        self.assertIn("index format changed", mod._auto_last_line(self.cfg, self.tr))

    def test_invalid_utf8_summary_title_never_leaks_into_schedule_last(self):
        t = self.root / "t_bad_utf8"
        acps, _ = base.make_fixture(t, del_sizes=())
        conn = mod.sqlite3.connect(acps[0] / "conversation_summaries.db")
        conn.execute(
            "INSERT INTO conversation_summaries (conversation_id, title, step_count) VALUES (?, CAST(? AS TEXT), 1)",
            ("55555555-5555-4555-8555-000000000001", b"SECRET_PRIVATE_TITLE_\xff\xfe"),
        )
        conn.commit()
        conn.close()
        self._settings()
        self.assertEqual(self._run(t), 0)
        raw_txt = (self.cfg / "schedule-last.json").read_text(encoding="utf-8")
        self.assertNotIn("SECRET_PRIVATE_TITLE", raw_txt)
        last = json.loads(raw_txt)
        self.assertEqual(last["state"], "attention")
        self.assertIn("OperationalError", last["err_diag"])

    def test_unwritable_config_directory_is_a_failure(self):
        t = self.root / "t_readonly"
        _, deleted = base.make_fixture(t)
        self._settings()
        with mock.patch.object(mod, "_replace_file", side_effect=PermissionError("no")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(mod.run_auto_clean(t, mod.Style(False), self.tr), 1)
        self.assertIn("failed", out.getvalue())
        self.assertEqual(list(self.trash_dir.iterdir()), [])

    def test_last_result_line(self):
        self.cfg.mkdir(parents=True, exist_ok=True)
        good = {"started": time.time(), "state": "running", "sessions": 0, "bytes": 0, "rows": 0}
        for change, text in (
            ({}, "running now"), ({"started": time.time() - 7200}, "did not finish"), ({"state": "done", "sessions": 2}, "2 session(s)"),
            ({"sessions": "\x1b[31mhi", "state": "done"}, "none yet"), ({"state": "x"}, "none yet"), ({"state": []}, "none yet"),
            ({"started": float("nan")}, "none yet"), ({"rows": None}, "none yet"),
        ):
            with self.subTest(change=change):
                (self.cfg / "schedule-last.json").write_text(json.dumps({**good, **change}), encoding="utf-8")
                self.assertIn(text, mod._auto_last_line(self.cfg, self.tr))

    def test_sigterm_while_trashing_rolls_back(self):
        t = self.root / "t_term"
        acps, deleted = base.make_fixture(t)
        self._settings()
        started = self.root / "started"
        slow = self.root / "bin" / "slow_trash"
        slow.write_text(f"#!/bin/sh\ntouch '{started}'\nsleep 2\nexit 1\n", encoding="utf-8")
        slow.chmod(0o755)
        proc = subprocess.Popen(
            [sys.executable, str(self.script), "--schedule", "run", "--t3-home", str(t)],
            env={**self.env, "T3_CLEAN_TRASH_BIN": str(slow)}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 15
        while not started.exists() and time.time() < deadline:
            time.sleep(0.02)
        self.assertEqual(self._last()["state"], "running")
        proc.terminate()
        self.assertEqual(proc.wait(15), 130)
        self.assertEqual(self._last()["state"], "interrupted")
        self.assertTrue(all((acps[0] / "conversations" / f"{u}.db").exists() for u in deleted))
        self.assertFalse((acps[0].parent / ".t3-clean-staging").exists())

    # Registering the job

    def test_cli_on_status_off_roundtrip(self):
        t = self.root / "t cli"
        base.make_fixture(t)
        self.assertIn("Off", self._cli("--schedule", "status", "--t3-home", str(t)).stdout)
        for _ in range(2):  # repeating it is harmless
            res = self._cli("--schedule", "on", "--t3-home", str(t))
            self.assertEqual((res.returncode, res.stderr), (0, ""))
            self.assertIn("daily 12:00", res.stdout)
            self.assertIn("Files go to the Trash", res.stdout)
        res = self._cli("--schedule", "status")  # reports the job's own data root
        self.assertIn("On · daily 12:00", res.stdout)
        self.assertIn(str(t.resolve()), res.stdout)
        self.assertNotIn("another data root", res.stdout)
        # An older version rewriting config.json on a language switch must not touch the schedule.
        mod.save_lang("zh")
        self.assertEqual(mod.load_auto_settings(self.cfg), mod.AutoSettings())
        (self.cfg / "schedule.json").write_text("{", encoding="utf-8")
        self.assertIn("settings missing or invalid", self._cli("--schedule", "status", "--lang", "en").stdout)
        self.assertEqual(self._cli("--schedule", "off").returncode, 0)  # works without readable settings
        self.assertFalse((self.sched / "active").exists())
        self.assertFalse(any(p.exists() for p in mod._auto_job_files()))
        self.assertEqual(self._cli("--schedule", "off").returncode, 0)

    def test_schedule_rejects_other_modes(self):
        for extra in (["--apply"], ["-n"], ["-y"], ["-i"], ["--skip-lsof"], ["--min-age", "0"], ["--ssh", "box"], ["--update"], ["--include-unknown"]):
            with self.subTest(extra=extra):
                self.assertEqual(self._cli("--schedule", "on", *extra).returncode, 2)
        self.assertFalse((self.sched / "calls").exists())

    def test_enable_refuses_git_checkout_and_unknown_state_db(self):
        t = self.root / "t_refuse_on"
        base.make_fixture(t)
        (self.script.parent / ".git").mkdir()
        self.assertIn("Git checkout", self._cli("--schedule", "on", "--t3-home", str(t)).stderr)
        (self.script.parent / ".git").rmdir()
        (t / "userdata" / "statev3.sqlite").write_bytes(b"")
        self.assertEqual(self._cli("--schedule", "on", "--t3-home", str(t)).returncode, 2)
        self.assertFalse(any(p.exists() for p in mod._auto_job_files()))

    def test_failed_registration_restores_the_previous_job(self):
        t = self.root / "t_restore"
        base.make_fixture(t)
        for family in ("darwin", "linux"):
            with self.subTest(family=family), mock.patch.object(mod, "platform_family", return_value=family), \
                    mock.patch.object(mod.time, "sleep"):
                files = mod._auto_job_files() + [self.cfg / "schedule.json"]
                (self.sched / "fail").touch()
                with self.assertRaisesRegex(RuntimeError, "simulated failure"):
                    mod.enable_auto_clean(mod.AutoSettings(), t, self.tr)
                (self.sched / "fail").unlink()
                self.assertFalse(any(p.exists() for p in files))
                mod.enable_auto_clean(mod.AutoSettings(), t, self.tr)
                before = [p.read_bytes() for p in files]
                real = mod._start_auto_job
                calls = []

                def fail_once():
                    calls.append(1)
                    if len(calls) == 1:
                        (self.sched / "active").unlink()
                        raise RuntimeError("no")
                    real()

                with mock.patch.object(mod, "_start_auto_job", side_effect=fail_once), self.assertRaises(RuntimeError):
                    mod.enable_auto_clean(mod.AutoSettings(mode="interval", every=3), t, self.tr)
                self.assertEqual([p.read_bytes() for p in files], before)
                self.assertEqual(mod.read_auto_job().state, "on")
                mod.disable_auto_clean()
                self.assertEqual(mod.read_auto_job().state, "off")
                (self.cfg / "schedule.json").unlink()

    def test_job_files_carry_exact_paths_times_and_environment(self):
        t = self.root / 't %h $HOME & "q"'
        base.make_fixture(t)
        os.environ["XDG_DATA_HOME"] = str(self.root / "data %u")
        settings = mod.AutoSettings(mode="interval", every=12)
        expected = [mod._auto_command(t)[0], str(self.script), "--schedule", "run", "--t3-home", str(t.resolve())]
        with mock.patch.object(mod, "platform_family", return_value="darwin"):
            mod.enable_auto_clean(settings, t, self.tr)
            job = plistlib.loads(mod._auto_job_files()[0].read_bytes())
            self.assertEqual(job["ProgramArguments"], expected)
            self.assertEqual(job["StartCalendarInterval"], [{"Hour": 0, "Minute": 0}, {"Hour": 12, "Minute": 0}])
            self.assertEqual(job["EnvironmentVariables"], {"XDG_CONFIG_HOME": str(self.cfg_dir)})
            self.assertEqual(mod.read_auto_job().command, expected)
        with mock.patch.object(mod, "platform_family", return_value="linux"):
            mod.enable_auto_clean(mod.AutoSettings(time="07:30"), t, self.tr)
            service, timer = (p.read_text(encoding="utf-8") for p in mod._auto_job_files())
            self.assertIn('data %%u"', service)
            self.assertIn("$$HOME", service)
            self.assertIn("OnCalendar=*-*-* 07:30:00\nPersistent=true", timer)
            self.assertEqual((mod.read_auto_job().command, mod.read_auto_job().config_dir), (expected, self.cfg))

    def test_unusual_paths_and_default_directories_survive_the_job_file(self):
        t = self.root / "t \u2028 \\ 'x'"
        base.make_fixture(t)
        for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME"):
            del os.environ[name]
        for family in ("darwin", "linux"):
            with self.subTest(family=family), mock.patch.object(mod, "platform_family", return_value=family):
                mod.enable_auto_clean(mod.AutoSettings(), t, self.tr)
                job = mod.read_auto_job()
                self.assertEqual(job.command[5:], [str(t.resolve())])
                self.assertEqual(job.config_dir, self.home / ".config" / "t3-session-cleaner")
                mod.disable_auto_clean()

    def test_changing_the_systemd_timer_does_not_run_it_at_once(self):
        t = self.root / "t_stamp"
        base.make_fixture(t)
        with mock.patch.object(mod, "platform_family", return_value="linux"):
            mod.enable_auto_clean(mod.AutoSettings(), t, self.tr)
            # systemd keeps its own data directory even when only this shell sets XDG_DATA_HOME.
            name = "systemd/timers/stamp-t3-session-cleaner-auto.timer"
            stamps = [self.xdg_data_dir / name, self.home / ".local/share" / name]
            for stamp in stamps:
                os.utime(stamp, (1, 1))
            (self.sched / "calls").unlink()
            mod.enable_auto_clean(mod.AutoSettings(time="07:30"), t, self.tr)
            calls = (self.sched / "calls").read_text(encoding="utf-8")
            self.assertLess(calls.index(" stop "), calls.index("daemon-reload"))
            self.assertLess(calls.index("daemon-reload"), calls.index(" start "))
            self.assertIn(" enable ", calls)
            for stamp in stamps:
                self.assertLess(abs(time.time() - stamp.stat().st_mtime), 60)
            mod.disable_auto_clean()
            self.assertFalse(any(stamp.exists() for stamp in stamps))

    def test_off_stops_a_job_whose_files_are_gone(self):
        t = self.root / "t_gone"
        base.make_fixture(t)
        for family in ("darwin", "linux"):
            with self.subTest(family=family), mock.patch.object(mod, "platform_family", return_value=family):
                mod.enable_auto_clean(mod.AutoSettings(), t, self.tr)
                for path in mod._auto_job_files():
                    path.unlink()
                job = mod.read_auto_job()
                self.assertEqual((job.state, job.command), ("on", []))
                self.assertIn("missing or damaged", mod._auto_warnings(job, t, self.tr)[0])
                mod.disable_auto_clean()
                self.assertFalse((self.sched / "active").exists())
                self.assertEqual(mod.read_auto_job().state, "off")

    def test_off_never_claims_success_while_the_job_lives(self):
        t = self.root / "t_stuck"
        base.make_fixture(t)
        for family in ("darwin", "linux"):
            with self.subTest(family=family), mock.patch.object(mod, "platform_family", return_value=family), \
                    mock.patch.object(mod.time, "sleep"):
                mod.enable_auto_clean(mod.AutoSettings(), t, self.tr)
                (self.sched / "bus_down").touch()
                with self.assertRaisesRegex(RuntimeError, "connect to bus"):
                    mod.disable_auto_clean()
                self.assertTrue(all(p.exists() for p in mod._auto_job_files()))
                job = mod.read_auto_job()
                self.assertEqual((job.state, len(job.command)), ("unknown", 6))
                self.assertIn("may still be running: Failed to connect to bus", mod._auto_warnings(job, t, self.tr)[0])
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    mod.run_schedule_command("status", t, mod.Style(False), self.tr)
                self.assertIn("Auto clean: Unknown", out.getvalue())
                self.assertNotIn("Next run", out.getvalue())
                (self.sched / "bus_down").unlink()
                (self.sched / "stuck").touch()
                with self.assertRaisesRegex(RuntimeError, "still loaded"):
                    mod.disable_auto_clean()
                self.assertFalse(any(p.exists() for p in mod._auto_job_files()))  # nothing left for the next login
                self.assertEqual(mod.read_auto_job().state, "on")
                (self.sched / "stuck").unlink()
                mod.disable_auto_clean()
                self.assertEqual(mod.read_auto_job().state, "off")

    def test_interrupted_or_failed_first_enable_leaves_nothing(self):
        t = self.root / "t_first"
        base.make_fixture(t)
        for family in ("darwin", "linux"):
            for error in (KeyboardInterrupt, RuntimeError("no")):
                with self.subTest(family=family, error=error), mock.patch.object(mod, "platform_family", return_value=family):
                    real = mod._start_auto_job
                    link = self.home / ".config/systemd/user/timers.target.wants/t3-session-cleaner-auto.timer"

                    def started_then_fails():
                        real()
                        if family == "linux":
                            link.parent.mkdir(exist_ok=True)
                            link.symlink_to(mod._auto_job_files()[1])
                        raise error

                    with mock.patch.object(mod, "_start_auto_job", side_effect=started_then_fails), \
                            self.assertRaises(error if isinstance(error, type) else RuntimeError):
                        mod.enable_auto_clean(mod.AutoSettings(), t, self.tr)
                    self.assertFalse((self.sched / "active").exists())
                    left = mod._auto_job_files() + mod._auto_stamp_paths() + [link, self.cfg / "schedule.json"]
                    self.assertEqual([p for p in left if os.path.lexists(p)], [])

    def test_unrestored_job_is_reported_and_can_still_be_removed(self):
        t = self.root / "t_lost"
        base.make_fixture(t)
        for family in ("darwin", "linux"):
            with self.subTest(family=family), mock.patch.object(mod, "platform_family", return_value=family):
                mod.enable_auto_clean(mod.AutoSettings(), t, self.tr)

                def stops_then_fails():
                    (self.sched / "active").unlink(missing_ok=True)
                    raise RuntimeError("no")

                with mock.patch.object(mod, "_start_auto_job", side_effect=stops_then_fails), \
                        self.assertRaisesRegex(RuntimeError, "previous job could not be restored"):
                    mod.enable_auto_clean(mod.AutoSettings(time="07:30"), t, self.tr)
                job = mod.read_auto_job()  # its file would load again at the next login
                self.assertEqual((job.state, len(job.command)), ("idle", 6))
                self.assertIn("at the next login", mod._auto_warnings(job, t, self.tr)[0])
                mod.disable_auto_clean()
                self.assertEqual(mod.read_auto_job().state, "off")

    def test_nothing_changes_when_the_scheduler_cannot_be_asked(self):
        t = self.root / "t_blind"
        base.make_fixture(t)
        missing = {"T3_CLEAN_SCHEDULER_BIN": str(self.root / "missing")}
        for family in ("darwin", "linux"):
            for how in ("bus", "missing"):
                for registered in (True, False):
                    with self.subTest(family=family, how=how, registered=registered), \
                            mock.patch.object(mod, "platform_family", return_value=family):
                        if registered:
                            mod.enable_auto_clean(mod.AutoSettings(), t, self.tr)
                        files = mod._auto_job_files() + [self.cfg / "schedule.json"]
                        before = [p.read_bytes() if p.exists() else None for p in files]
                        (self.sched / "bus_down").touch()
                        with mock.patch.dict(os.environ, missing if how == "missing" else {}), \
                                mock.patch.object(mod, "_start_auto_job") as start, mock.patch.object(mod, "_stop_auto_job") as stop:
                            for change in (mod.disable_auto_clean, lambda: mod.enable_auto_clean(mod.AutoSettings(time="07:30"), t, self.tr)):
                                with self.assertRaisesRegex(RuntimeError, "not found|connect to bus"):
                                    change()
                            self.assertEqual(mod.read_auto_job().state, "unknown" if registered else "off")
                            start.assert_not_called()  # the scheduler may answer again halfway through
                            stop.assert_not_called()
                        (self.sched / "bus_down").unlink()
                        self.assertEqual([p.read_bytes() if p.exists() else None for p in files], before)
                        mod.disable_auto_clean()
                        (self.cfg / "schedule.json").unlink(missing_ok=True)
                        for stamp in mod._auto_stamp_paths():
                            self.assertFalse(stamp.exists())

    def test_status_follows_the_job_not_this_shell(self):
        t = self.root / "t_xdg"
        base.make_fixture(t, del_age_hours=1.0)
        for family in ("darwin", "linux"):
            with self.subTest(family=family), mock.patch.object(mod, "platform_family", return_value=family):
                self._settings(mode="interval", every=1, ignore_cooldown=True, unknown=True)
                settings = mod.load_auto_settings(self.cfg)
                mod.enable_auto_clean(settings, t, self.tr)
                mod._write_auto_json("schedule-last.json", {"started": time.time(), "state": "done", "sessions": 1, "bytes": 1, "rows": 0})
                out = io.StringIO()
                other = {"XDG_CONFIG_HOME": str(self.root / "elsewhere")}
                with mock.patch.dict(os.environ, other), contextlib.redirect_stdout(out):
                    mod.run_schedule_command("status", t, mod.Style(False), self.tr)
                    job = mod.read_auto_job()
                self.assertEqual(vars(mod.load_auto_settings(job.config_dir)), vars(settings))
                for text in ("every 1h", "Unlinked", "Cooldown Ignored", "Last run: 1"):
                    self.assertIn(text, out.getvalue())
                self.assertNotIn("none yet", out.getvalue())

    def test_damaged_job_file_is_reported_not_fatal(self):
        t = self.root / "t_damaged"
        base.make_fixture(t)
        for family, damage in (("darwin", lambda b: b[:200]), ("darwin", lambda b: plistlib.dumps(["x"])),
                               ("darwin", lambda b: b""), ("darwin", lambda b: b.replace(b"UTF-8", b"UTX-9")), ("linux", lambda b: b'ExecStart="x\n'), ("linux", lambda b: b"\xff")):
            with mock.patch.object(mod, "platform_family", return_value=family):
                mod.enable_auto_clean(mod.AutoSettings(), t, self.tr)
                path = mod._auto_job_files()[0]
                path.write_bytes(damage(path.read_bytes()))
                job = mod.read_auto_job()
                self.assertEqual((job.state, job.command), ("on", []))
                mod.enable_auto_clean(mod.AutoSettings(), t, self.tr)
                self.assertEqual(len(mod.read_auto_job().command), 6)
                mod.disable_auto_clean()

    def test_status_warnings(self):
        t = self.root / "t_warn"
        base.make_fixture(t)
        self._settings()
        gone = str(self.root / "gone")
        job = mod.AutoJob("on", [sys.executable, gone, "--schedule", "run", "--t3-home", str(self.root / "t_other")], self.cfg)
        with mock.patch.object(mod, "platform_family", return_value="linux"), mock.patch.object(mod, "_linger_enabled", return_value=False):
            warns = mod._auto_warnings(job, t, self.tr)
        for warn, text in zip(warns, ("missing file: " + gone, "another data root", "enable-linger")):
            self.assertIn(text, warn)
        self.assertEqual(len(warns), 3)
        with mock.patch.object(mod.pwd, "getpwuid", side_effect=KeyError("uid")):  # containers may lack the account
            self.assertTrue(mod._linger_enabled())

    def test_next_run_time(self):
        class Now(mod.dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 31, 18, 30)

        with mock.patch.object(mod.dt, "datetime", Now):
            for settings, expected in (
                (dict(time="19:00"), "12-31 19:00"), (dict(time="18:30"), "01-01 18:30"),
                (dict(mode="interval", every=1), "12-31 19:00"), (dict(mode="interval", every=6), "01-01 00:00"),
            ):
                self.assertEqual(mod._auto_next_run(mod.AutoSettings(**settings)), expected)

    def test_virtualenv_uses_its_base_interpreter(self):
        with mock.patch.object(mod.sys, "_base_executable", "/base/python3", create=True):
            self.assertEqual(mod._auto_command(self.root)[0], "/base/python3")
        # Python 3.9 reports the virtualenv's own interpreter there.
        venv, real = self.root / "venv", self.root / "base"
        (real / "bin").mkdir(parents=True)
        (real / "bin" / "python3").touch()
        with mock.patch.multiple(mod.sys, prefix=str(venv), base_prefix=str(real)), \
                mock.patch.object(mod.sys, "_base_executable", str(venv / "bin" / "python3"), create=True):
            self.assertEqual(mod._auto_command(self.root)[0], str(real / "bin" / "python3"))

    # Settings page

    def test_tui_page_saves_reports_and_turns_off(self):
        t = self.root / "t_tui"
        base.make_fixture(t)
        for lang, cols, rows in (("zh", 74, 20), ("en", 100, 30)):
            with self.subTest(lang=lang):
                tr = mod.Translator(lang)
                rc, caps = base.run_pty(
                    [sys.executable, str(self.script), "--t3-home", str(t), "--lang", lang], self.env, cols=cols, rows=rows,
                    steps=[
                        (b"jjj", "❯ " + tr("act_auto")),
                        (b"\r", tr("auto_note_trash")),
                        (b"\x1b[C", tr("auto_dirty")),  # daily -> interval
                        (b"jjj\r", tr("drawer_title", name="Antigravity")),  # open Antigravity scope drawer
                        (b"jjj \r", tr("auto_dirty")),  # toggle Stale index OFF and return
                        (b"jjj\r", tr("auto_saved", when=tr("auto_every", h=6))),  # save
                        (b"\r", tr("auto_turn_off")),
                        (b"k\r", tr("auto_stopped")),
                        b"\x1b",
                    ],
                )
                self.assertEqual(rc, 0)
                for cap in caps[1:-1]:
                    if "╭" in cap:
                        self.assertBoxAligned(cap, cols, lang)
                        self.assertLessEqual(len(cap.split("\x1b[H")[-1].split("\n")), rows)
                raw_sched = json.loads((self.cfg / "schedule.json").read_text(encoding="utf-8"))
                self.assertEqual(raw_sched.get("version"), 2)
                saved = mod.load_auto_settings(self.cfg)
                self.assertEqual((saved.mode, saved.index), ("interval", False))
                self.assertFalse((self.sched / "active").exists())
                (self.cfg / "schedule.json").unlink()

    def test_tui_page_keeps_the_off_button_when_the_state_is_unknown(self):
        t = self.root / "t_tui_unknown"
        base.make_fixture(t)
        mod.enable_auto_clean(mod.AutoSettings(), t, self.tr)
        (self.sched / "bus_down").touch()
        for lang in ("zh", "en"):
            tr = mod.Translator(lang)
            rc, caps = base.run_pty(
                [sys.executable, str(self.script), "--t3-home", str(t), "--lang", lang], self.env, cols=74, rows=20,
                steps=[(b"jjj", tr("auto_unknown")), (b"\r", tr("auto_turn_off")), (b"k\r", tr("auto_err", err="Failed")), b"\x1b", b"\x1b"],
            )
            self.assertEqual(rc, 0)
            for cap in caps[1:3]:
                self.assertBoxAligned(cap, 74, lang)
                self.assertLessEqual(len(cap.split("\x1b[H")[-1].split("\n")), 20)
        self.assertTrue((self.sched / "active").exists())

    def test_tui_page_can_remove_a_job_that_is_not_running(self):
        t = self.root / "t_tui_idle"
        base.make_fixture(t)
        for lang in ("zh", "en"):
            with self.subTest(lang=lang):
                mod.enable_auto_clean(mod.AutoSettings(), t, self.tr)
                (self.sched / "active").unlink()
                tr = mod.Translator(lang)
                rc, caps = base.run_pty(
                    [sys.executable, str(self.script), "--t3-home", str(t), "--lang", lang], self.env, cols=74, rows=20,
                    steps=[(b"jjj", tr("auto_idle")), (b"\r", tr("auto_turn_off")), (b"k\r", tr("auto_stopped")), b"\x1b"],
                )
                self.assertEqual(rc, 0)
                self.assertIn(tr("auto_save_on"), caps[2])
                for cap in caps[1:3]:
                    self.assertBoxAligned(cap, 74, lang)
                    self.assertLessEqual(len(cap.split("\x1b[H")[-1].split("\n")), 20)
                self.assertFalse(any(p.exists() for p in mod._auto_job_files()))

    def test_unusable_settings_are_not_shown_as_the_default_plan(self):
        t = self.root / "t_bad"
        base.make_fixture(t)
        mod.enable_auto_clean(mod.AutoSettings(mode="interval", every=3), t, self.tr)
        for data in ("{", None):
            if data is None:
                (self.cfg / "schedule.json").unlink()
            else:
                (self.cfg / "schedule.json").write_text(data, encoding="utf-8")
            for lang in ("zh", "en"):
                with self.subTest(data=data, lang=lang):
                    tr = mod.Translator(lang)
                    plan = (tr("auto_daily", t="12:00"), tr("auto_next", t=""), tr("auto_scope", what=""))
                    res = self._cli("--schedule", "status", "--lang", lang)
                    self.assertEqual(res.returncode, 0)
                    self.assertIn(tr("auto_r_settings"), res.stdout)
                    self.assertIn(str(t.resolve()), res.stdout)
                    for text in plan:
                        self.assertNotIn(text, res.stdout)
                    rc, caps = base.run_pty(
                        [sys.executable, str(self.script), "--t3-home", str(t), "--lang", lang], self.env, cols=74, rows=20,
                        steps=[(b"jjj", tr("auto_bad")), (b"\r", tr("auto_turn_off")), b"\x1b", b"\x1b"],
                    )
                    self.assertEqual(rc, 0)
                    self.assertNotIn(plan[0], caps[1])
                    self.assertNotIn(plan[1], caps[2])
                    for cap in caps[1:3]:
                        self.assertBoxAligned(cap, 74, lang)
                        self.assertLessEqual(len(cap.split("\x1b[H")[-1].split("\n")), 20)

    def test_tui_page_reports_a_failed_registration(self):
        t = self.root / "t_tui_fail"
        base.make_fixture(t)
        env = {**self.env, "T3_CLEAN_SCHEDULER_BIN": str(self.root / "missing")}
        rc, _ = base.run_pty(
            [sys.executable, str(self.script), "--t3-home", str(t), "--lang", "en"], env, cols=74, rows=20,
            steps=[b"jjj", b"\r", (b"k\r", "Could not change auto clean"), b"\x1b", b"\x1b"],
        )
        self.assertEqual(rc, 0)
        self.assertFalse((self.cfg / "schedule.json").exists())

    def test_remote_session_has_no_auto_clean_entry(self):
        t = self.root / "t_remote"
        base.make_fixture(t)
        _, reports = mod.build_plan(t, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        frames = []
        args = mod.build_arg_parser().parse_args([])
        for remote in (False, True):
            with mock.patch.object(mod, "is_remote_ssh_session", return_value=remote), \
                    mock.patch.object(mod, "RawTerminalSession"), mock.patch.object(mod, "read_key", return_value="esc"), \
                    mock.patch.object(mod, "paint_screen", side_effect=frames.append), \
                    mock.patch.object(mod.sys, "stdin") as fake_in, mock.patch.object(mod.sys, "stdout") as fake_out:
                fake_in.isatty.return_value = fake_out.isatty.return_value = True
                mod.run_interactive_menu(t, reports, args, mod.Style(False), self.tr)
        self.assertEqual([any("Auto clean" in ln for ln in f) for f in frames], [True, False])

    def test_schedule_v2_decoder_and_corrupt_on_refusal(self):
        t = self.root / "t_v2_sched"
        acps, agy_dels = base.make_fixture(t, del_sizes=(512,))
        self.cfg.mkdir(parents=True, exist_ok=True)

        # (1) Valid v2 schedule.json decodes losslessly (including disabled Claude scope & disabled Antigravity).
        v2_lossless = {
            "version": 2,
            "mode": "interval",
            "time": "09:30",
            "every": 3,
            "ignore_cooldown": True,
            "providers": {
                "antigravity": {"enabled": True, "deleted": True, "superseded": False, "unknown": False, "index": True},
                "claude": {"enabled": False, "deleted": False, "superseded": True},
                "pi": {"enabled": False, "deleted": True},
            },
        }
        (self.cfg / "schedule.json").write_text(json.dumps(v2_lossless), encoding="utf-8")
        decoded0 = mod.load_auto_settings(self.cfg)
        self.assertEqual(decoded0.to_v2_dict(), v2_lossless)

        v2_valid = mod.AutoSettings(
            mode="interval", time="09:30", every=3, ignore_cooldown=True,
            superseded=False, unknown=False, index=False, claude="forks",
            antigravity_enabled=False, antigravity_deleted=False, pi_enabled=False, pi_deleted=True,
        ).to_v2_dict()
        (self.cfg / "schedule.json").write_text(json.dumps(v2_valid), encoding="utf-8")
        decoded = mod.load_auto_settings(self.cfg)
        self.assertFalse(decoded.antigravity_enabled)
        self.assertEqual(decoded.claude, "forks")
        self.assertFalse(decoded.pi_enabled)
        self.assertEqual((decoded.mode, decoded.every, decoded.ignore_cooldown), ("interval", 3, True))

        # (1b) --schedule on now writes v2 losslessly (preserving antigravity.enabled=false without re-enabling it!).
        r_v2_on = self._cli("--schedule", "on", "--t3-home", str(t), "--lang", "en")
        self.assertEqual(r_v2_on.returncode, 0, r_v2_on.stdout + r_v2_on.stderr)
        reloaded = mod.load_auto_settings(self.cfg)
        self.assertFalse(reloaded.antigravity_enabled)
        self.assertEqual(reloaded.claude, "forks")
        # Running scheduled job with antigravity.enabled=false MUST leave Antigravity deleted session untouched!
        self.assertEqual(self._run(t), 0)
        self.assertTrue((acps[0] / "conversations" / f"{agy_dels[0]}.db").exists())

        # (1c) v2 with pi.enabled=True pins --pi-home on registration, refuses Pi if --pi-home missing on run,
        #      and warns in --schedule status when --pi-home is missing!
        pi_home = self.root / "pi_sched"
        pi_home.mkdir()
        v2_pi = mod.AutoSettings(
            antigravity_enabled=False, antigravity_deleted=False, index=False,
            claude="off", pi_enabled=True, pi_deleted=True,
        )
        mod.enable_auto_clean(v2_pi, t, self.tr, pi_home=pi_home)
        job_pi = mod.read_auto_job()
        self.assertEqual(mod._auto_cmd_opt(job_pi.command, "--pi-home"), str(pi_home.resolve()))
        st_pi = self._cli("--schedule", "status", "--lang", "en")
        self.assertEqual(st_pi.returncode, 0)
        self.assertIn("Pi: Deleted", st_pi.stdout)
        self.assertIn(str(pi_home.resolve()), st_pi.stdout)
        # Missing --pi-home on run MUST fail-closed refuse (exit 2) when Pi is the only enabled provider!
        self.assertEqual(mod.run_auto_clean(t, mod.Style(False), self.tr, pi_home=None), 2)
        self.assertEqual(self._last()["state"], "refused")
        self.assertIn("pi_home_missing", self._last()["err_diag"])
        mod.disable_auto_clean()

        # (2) Strict v2 rejection cases: bad version, bool-as-int, extra key, missing provider, empty pi scope,
        #     all providers disabled, OR any single enabled provider with zero active scopes (even if another is active).
        bad_v2 = [
            {**v2_valid, "version": 3},
            {**v2_valid, "version": True},
            {**v2_valid, "extra": 1},
            {**v2_valid, "every": True},
            {**v2_valid, "providers": {**v2_valid["providers"], "extra": {}}},
            {
                **v2_valid,
                "providers": {
                    **v2_valid["providers"],
                    "pi": {"enabled": True, "deleted": False},
                },
            },
            {
                **v2_valid,
                "providers": {
                    "antigravity": {"enabled": False, "deleted": True, "superseded": False, "unknown": False, "index": True},
                    "claude": {"enabled": False, "deleted": False, "superseded": True},
                    "pi": {"enabled": False, "deleted": True},
                },
            },
            {
                **v2_valid,
                "providers": {
                    "antigravity": {"enabled": True, "deleted": False, "superseded": False, "unknown": False, "index": False},
                    "claude": {"enabled": False, "deleted": False, "superseded": True},
                    "pi": {"enabled": False, "deleted": True},
                },
            },
            {
                **v2_valid,
                "providers": {
                    "antigravity": {"enabled": True, "deleted": False, "superseded": False, "unknown": False, "index": False},
                    "claude": {"enabled": True, "deleted": False, "superseded": True},
                    "pi": {"enabled": False, "deleted": True},
                },
            },
            {
                **v2_valid,
                "providers": {
                    "antigravity": {"enabled": False, "deleted": True, "superseded": False, "unknown": False, "index": False},
                    "claude": {"enabled": True, "deleted": False, "superseded": False},
                    "pi": {"enabled": False, "deleted": True},
                },
            },
        ]
        for raw in bad_v2:
            with self.subTest(raw=raw):
                (self.cfg / "schedule.json").write_text(json.dumps(raw), encoding="utf-8")
                with self.assertRaises(ValueError):
                    mod.load_auto_settings(self.cfg)

        # (3) --schedule on MUST refuse (exit 2) and NEVER overwrite an existing corrupt schedule.json
        #     in either target config dir OR a different registered job config dir!
        corrupt_text = '{"version": 2, "corrupt": true}'
        (self.cfg / "schedule.json").write_text(corrupt_text, encoding="utf-8")
        r_on = self._cli("--schedule", "on", "--t3-home", str(t), "--lang", "en")
        self.assertEqual(r_on.returncode, 2, r_on.stdout + r_on.stderr)
        self.assertEqual((self.cfg / "schedule.json").read_text(encoding="utf-8"), corrupt_text)
        # Registered job points to another config_dir whose schedule.json is corrupt while target dir has none.
        (self.cfg / "schedule.json").unlink()
        other_cfg = self.root / "other_job_cfg"
        other_cfg.mkdir()
        (other_cfg / "schedule.json").write_text(corrupt_text, encoding="utf-8")
        with mock.patch.object(mod, "read_auto_job", return_value=mod.AutoJob("on", ["p", "s", "--schedule", "run", "--t3-home", str(t)], other_cfg)):
            with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                rc_other = mod.run_schedule_command("on", t, mod.Style(False), self.tr)
        self.assertEqual(rc_other, 2)
        self.assertEqual((other_cfg / "schedule.json").read_text(encoding="utf-8"), corrupt_text)
        # --schedule off still works even when schedule.json is corrupt.
        self.assertEqual(self._cli("--schedule", "off", "--lang", "en").returncode, 0)

        # (4) Mixed scheduled run where Antigravity succeeds and Claude raises ContractError (safety refusal)
        #     must exit non-zero (1) instead of silently returning 0, while preserving Antigravity's cleaned count!
        self._settings(claude="all", index=False)
        with mock.patch.object(mod, "build_claude_plan", side_effect=mod.ContractError("claude breaker")):
            rc_mix = self._run(t)
        self.assertEqual(rc_mix, 1)
        last_mix = self._last()
        self.assertEqual(last_mix["state"], "refused")
        self.assertEqual(last_mix["sessions"], 1)

    def test_phase3_auto_clean_v2_pi_end_to_end_and_tui_drawer_guards(self):
        """Verify end-to-end Pi scheduled cleanup with pinned --pi-home and TUI Auto-Clean zero-scope refusal + zero disk scan."""
        import sqlite3
        import test_pi_cleanup as pi_t

        t = self.root / "t_p3_auto"
        pi_home = self.root / "pi_p3_auto"
        pi_home.mkdir()
        db = pi_t._make_pi_t3_db(t)

        # Antigravity old deleted session (disabled in v2 settings -> must stay untouched)
        acp = t / "userdata" / "providers" / "antigravity" / "aaaa1111bbbb2222" / "antigravity-acp"
        (acp / "conversations").mkdir(parents=True)
        u_ag = "22222222-2222-4222-8222-000000000099"
        old_ts = time.time() - 72 * 3600
        ag_file = acp / "conversations" / f"{u_ag}.db"
        ag_file.write_bytes(b"x" * 1024)
        os.utime(ag_file, (old_ts, old_ts))
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)",
            ("t-ag-del", "AG Del", "antigravity", "antigravity", None, pi_t._iso_utc(old_ts), json.dumps({})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?,?)",
            ("t-ag-del", "antigravity", "pt:ag-del", None, json.dumps({"driver": "antigravity", "nativeThreadRef": {"driver": "antigravity", "nativeId": u_ag}})),
        )
        conn.commit()
        conn.close()

        # Pi sessions: 1 active + 1 old deleted (with -blobs/) + 1 superseded rollback target
        u_act = "11111111-1111-4111-8111-000000000099"
        u_del = "33333333-3333-4333-8333-000000000099"
        u_sup = "44444444-4444-4444-8444-000000000099"
        p_act = pi_t._write_pi_session(pi_home, "--auto--", u_act, header_ts=pi_t._iso_utc(old_ts - 600), mtime=old_ts, entries=[{"type": "message", "id": "a1", "timestamp": pi_t._iso_utc(old_ts - 500), "message": {"role": "user", "content": "act"}}])
        p_del = pi_t._write_pi_session(pi_home, "--auto--", u_del, header_ts=pi_t._iso_utc(old_ts - 600), mtime=old_ts, entries=[{"type": "message", "id": "d1", "timestamp": pi_t._iso_utc(old_ts - 500), "message": {"role": "user", "content": "del"}}])
        b_del = p_del.parent / f"{u_del}-blobs"
        b_del.mkdir()
        (b_del / "blob.txt").write_bytes(b"b" * 512)
        os.utime(b_del / "blob.txt", (old_ts, old_ts))
        os.utime(b_del, (old_ts, old_ts))
        p_sup = pi_t._write_pi_session(pi_home, "--auto--", u_sup, header_ts=pi_t._iso_utc(old_ts - 600), mtime=old_ts, entries=[{"type": "message", "id": "s1", "timestamp": pi_t._iso_utc(old_ts - 500), "message": {"role": "user", "content": "sup"}}])
        pi_t._add_pi_thread(db, tid="t-pi-act", title="Pi Act", jsonl_path=p_act, head_id="a1", turns=[("ta", "completed", pi_t._iso_utc(old_ts - 500), pi_t._iso_utc(old_ts - 500), "a1")])
        pi_t._add_pi_thread(db, tid="t-pi-del", title="Pi Del", jsonl_path=p_del, head_id="d1", deleted_at=pi_t._iso_utc(old_ts), turns=[("td", "completed", pi_t._iso_utc(old_ts - 500), pi_t._iso_utc(old_ts - 500), "d1")])
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?,?,?,?)",
            ("t-pi-act", "pi", "pt:t-pi-act", "completed", json.dumps({"driver": "pi", "nativeThreadRef": {"driver": "pi", "nativeId": str(p_sup)}})),
        )
        conn.commit()
        conn.close()

        # (1) Enable v2 Pi-only auto-clean and execute run_auto_clean end-to-end
        v2_pi = mod.AutoSettings(
            antigravity_enabled=False, antigravity_deleted=False, index=False,
            claude="off", pi_enabled=True, pi_deleted=True,
        )
        mod.enable_auto_clean(v2_pi, t, self.tr, pi_home=pi_home)
        raw_cfg = json.loads((self.cfg / "schedule.json").read_text(encoding="utf-8"))
        self.assertEqual(raw_cfg["version"], 2)
        self.assertFalse(raw_cfg["providers"]["antigravity"]["enabled"])
        self.assertTrue(raw_cfg["providers"]["pi"]["enabled"])
        self.assertTrue(raw_cfg["providers"]["pi"]["deleted"])

        with mock.patch.object(mod, "_detect_active_pi_cwds", return_value=(set(), set(), None)), \
                mock.patch.object(mod.time, "time", return_value=time.time() + 72 * 3600):
            rc = mod.run_auto_clean(t, mod.Style(False), self.tr, pi_home=pi_home)
        self.assertEqual(rc, 0)
        self.assertFalse(p_del.exists(), "Old deleted Pi session must be moved to Trash")
        self.assertFalse(b_del.exists(), "Pi companion -blobs/ must be moved with deleted session")
        self.assertTrue(p_act.exists(), "Active Pi session must remain intact")
        self.assertTrue(p_sup.exists(), "Superseded Pi rollback target must remain intact")
        self.assertTrue(ag_file.exists(), "Disabled Antigravity session must remain intact")
        last = self._last()
        self.assertEqual(last["state"], "done")
        self.assertEqual(last["sessions"], 1)
        mod.disable_auto_clean()

        # (2) TUI Auto-Clean subpage: zero-scope save refusal AND zero disk scan!
        (self.cfg / "schedule.json").unlink(missing_ok=True)
        painted: list = []
        # Slots: 0=mode, 1=time, 2=ignore_cooldown, 3=prov:antigravity, 4=prov:claude, 5=prov:pi, 6=save
        # Move to slot 3 (Antigravity), Space to disable it -> all providers disabled -> move to slot 6 (save), Enter -> refused! Then Esc exits.
        keys = iter(["down", "down", "down", "space", "down", "down", "down", "enter", "esc"])
        with mock.patch.object(mod, "paint_screen", side_effect=lambda buf: painted.append("\n".join(buf))), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(keys)), \
                mock.patch.object(mod, "build_plan", side_effect=AssertionError("must not scan Antigravity")), \
                mock.patch.object(mod, "build_claude_plan", side_effect=AssertionError("must not scan Claude")), \
                mock.patch.object(mod, "build_pi_plan", side_effect=AssertionError("must not scan Pi")):
            mod.tui_auto_clean(t, mod.Style(False), self.tr, pi_home=pi_home)
        self.assertIn("Enable at least one provider", "\n".join(painted))
        self.assertEqual(mod.read_auto_job().state, "off")

        # (3) Review #3 regressions:
        #     (a) Pinned --claude-home / --pi-home MUST survive env change on re-save AND off -> on roundtrip!
        cl_a = self.root / "cl_pin_a"
        cl_b = self.root / "cl_pin_b"
        pi_b = self.root / "pi_pin_b"
        for d_p in (cl_a, cl_b, pi_b):
            d_p.mkdir()
        s_both = mod.AutoSettings(claude="forks", pi_enabled=True, pi_deleted=True)
        mod.enable_auto_clean(s_both, t, self.tr, claude_home=cl_a, pi_home=pi_home)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(cl_b), "PI_CODING_AGENT_DIR": str(pi_b)}):
            # Re-saving time change without explicit paths MUST keep cl_a and pi_home!
            s_time = mod.AutoSettings(time="08:00", claude="forks", pi_enabled=True, pi_deleted=True)
            mod.enable_auto_clean(s_time, t, self.tr)
            job_resaved = mod.read_auto_job()
            self.assertEqual(mod._auto_cmd_opt(job_resaved.command, "--claude-home"), str(cl_a.resolve()))
            self.assertEqual(mod._auto_cmd_opt(job_resaved.command, "--pi-home"), str(pi_home.resolve()))
            # Off -> On without explicit paths MUST still restore cl_a and pi_home!
            mod.disable_auto_clean()
            mod.enable_auto_clean(s_time, t, self.tr)
            job_re = mod.read_auto_job()
            self.assertEqual(mod._auto_cmd_opt(job_re.command, "--claude-home"), str(cl_a.resolve()))
            self.assertEqual(mod._auto_cmd_opt(job_re.command, "--pi-home"), str(pi_home.resolve()))
        mod.disable_auto_clean()
        (self.cfg / "schedule-homes.json").unlink(missing_ok=True)

        #     (b) Opening tui_auto_clean on v1 claude="off" MUST NOT show "Unsaved changes", and corrupt schedule shows auto_bad!
        (self.cfg / "schedule.json").write_text(json.dumps(mod.AutoSettings(claude="off").to_v1_dict()), encoding="utf-8")
        p_clean: list = []
        with mock.patch.object(mod, "paint_screen", side_effect=lambda buf: p_clean.append("\n".join(buf))), \
                mock.patch.object(mod, "read_key", return_value="esc"):
            mod.tui_auto_clean(t, mod.Style(False), self.tr)
        self.assertNotIn("Unsaved changes", p_clean[0])

        # Corrupt schedule.json while job is on -> frame 1 shows auto_bad, NOT "Unsaved changes"!
        mod.enable_auto_clean(mod.AutoSettings(), t, self.tr)
        (self.cfg / "schedule.json").write_text("{corrupt", encoding="utf-8")
        p_bad: list = []
        with mock.patch.object(mod, "paint_screen", side_effect=lambda buf: p_bad.append("\n".join(buf))), \
                mock.patch.object(mod, "read_key", return_value="esc"):
            mod.tui_auto_clean(t, mod.Style(False), self.tr)
        self.assertIn(self.tr("auto_bad"), p_bad[0])
        self.assertNotIn("Unsaved changes", p_bad[0])
        mod.disable_auto_clean()

        #     (c) Unchecking all scopes in auto-clean drawer disables that provider cleanly (never zombie "No scope"),
        #         opening a disabled provider starts 0/N and checking a scope enables it, and disabling all providers still refuses Save!
        (self.cfg / "schedule.json").unlink(missing_ok=True)
        auto_frames: list = []
        # Slots: 0=mode, 1=time, 2=cooldown, 3=ag, 4=claude, 5=pi, 6=save
        # 1) Move to Claude (4, Off) -> Enter drawer (0/2) -> Space (check Deleted) -> Enter (enables Claude with Deleted -> dirty!)
        # 2) Enter drawer again -> Space (uncheck Deleted) -> Enter (disables Claude back to Off -> clean!)
        # 3) Move up to Antigravity (3, On) -> Enter drawer -> Space (uncheck Deleted), down*3, Space (uncheck Index) -> Enter (disables AG!)
        # 4) Now all 3 providers are Off -> down*3 to save (6), Enter -> refused! Then Esc exits.
        keys_cl0 = iter([
            "down", "down", "down", "down",
            "enter", "space", "enter",
            "enter", "space", "enter",
            "up", "enter", "space", "down", "down", "down", "space", "enter",
            "down", "down", "down", "enter", "esc",
        ])
        with mock.patch.object(mod, "paint_screen", side_effect=lambda buf: auto_frames.append("\n".join(buf))), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(keys_cl0)):
            mod.tui_auto_clean(t, mod.Style(False), self.tr)
        # Filter outer auto-clean frames (exclude Scope Drawer frames)
        outer_frames = [f for f in auto_frames if "· Scope" not in f]
        self.assertFalse(any("No scope" in f for f in outer_frames), "zombie 'No scope' must never appear")
        # Outer frame after step 1 (index 5 = initial + 4 downs + 1 after drawer enable): Claude On + Unsaved changes
        self.assertIn("● Claude Code  Deleted", outer_frames[5])
        self.assertIn("Unsaved changes", outer_frames[5])
        # Outer frame after step 2 (index 6 = after drawer disable): Claude back to Off + no Unsaved changes
        self.assertIn("○ Claude Code  Off", outer_frames[6])
        self.assertNotIn("Unsaved changes", outer_frames[6])
        self.assertIn("Enable at least one provider", outer_frames[-1])
        self.assertEqual(mod.read_auto_job().state, "off")
        # Backend fail-closed guard still refuses hand-crafted enabled-with-empty-scope settings
        self.assertIsNotNone(mod.AutoSettings(antigravity_enabled=True, antigravity_deleted=False, index=False).validate_scopes())

        #     (d) Enabling then disabling a previously-disabled provider in auto-clean must NOT overwrite its saved remembered scopes on Save!
        s_rem = mod.AutoSettings(claude="off", claude_deleted=False, claude_superseded=True)
        mod.enable_auto_clean(s_rem, t, self.tr)
        # Slots: 0=mode, 1=time, 2=cooldown, 3=ag, 4=claude, 5=pi, 6=save, 7=stop
        # Enable Claude with Deleted via drawer -> disable Claude via drawer (is_dirty=False) -> Save -> verify remembered superseded preserved!
        keys_rem = iter([
            "down", "down", "down", "down",
            "enter", "space", "enter",
            "enter", "space", "enter",
            "down", "down", "enter",
        ])
        with mock.patch.object(mod, "paint_screen", side_effect=lambda *_a, **_kw: None), \
                mock.patch.object(mod, "read_key", side_effect=lambda: next(keys_rem)):
            res_rem = mod.tui_auto_clean(t, mod.Style(False), self.tr)
        self.assertIsNotNone(res_rem)
        reloaded_rem = json.loads((self.cfg / "schedule.json").read_text(encoding="utf-8"))
        self.assertEqual(reloaded_rem["providers"]["claude"], {"enabled": False, "deleted": False, "superseded": True})
        mod.disable_auto_clean()


if __name__ == "__main__":
    base.unittest.main()
