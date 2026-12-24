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


STUB = """#!/bin/sh
dir=%(dir)s
echo "$*" >> "$dir/calls"
case "$*" in
  print*|*is-active*) [ -e "$dir/active" ] ;;
  bootout*|*" stop "*|*disable*) rm -f "$dir/active" ;;
  bootstrap*|*" start "*)
    if [ -e "$dir/fail" ]; then echo "simulated failure" >&2; exit 5; fi
    touch "$dir/active" ;;
esac
"""


class TestSchedule(AutoCleanCase):
    def setUp(self):
        super().setUp()
        self.home = self.root / "home dir"  # the space must survive quoting
        self.home.mkdir()
        self.sched = self.root / "sched"
        self.sched.mkdir()
        stub = self.sched / "stub"
        stub.write_text(STUB % {"dir": self.sched}, encoding="utf-8")
        stub.chmod(0o755)
        self.script = self.home / "bin" / "t3-session-cleaner"
        self.script.parent.mkdir()
        shutil.copy2(base.SCRIPT, self.script)
        extra = {"HOME": str(self.home), "T3_CLEAN_SCHEDULER_BIN": str(stub)}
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
        data = {**vars(mod.AutoSettings()), **changes}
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

    # ---- what a scheduled run cleans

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
        good = vars(mod.AutoSettings())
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

    # ---- registering the job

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
        self.assertEqual(vars(mod.load_auto_settings()), vars(mod.AutoSettings()))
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
                files = mod._auto_job_files() + [mod._auto_path("schedule.json")]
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
                self.assertIsNotNone(mod.registered_auto_command())
                mod.disable_auto_clean()
                self.assertIsNone(mod.registered_auto_command())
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
            self.assertEqual(job["EnvironmentVariables"]["XDG_DATA_HOME"], str(self.root / "data %u"))
            self.assertEqual(mod.registered_auto_command(), expected)
        with mock.patch.object(mod, "platform_family", return_value="linux"):
            mod.enable_auto_clean(mod.AutoSettings(time="07:30"), t, self.tr)
            service, timer = (p.read_text(encoding="utf-8") for p in mod._auto_job_files())
            self.assertIn('data %%u"', service)
            self.assertIn("$$HOME", service)
            self.assertIn("OnCalendar=*-*-* 07:30:00\nPersistent=true", timer)
            self.assertEqual(mod.registered_auto_command(), expected)

    def test_changing_the_systemd_timer_does_not_run_it_at_once(self):
        t = self.root / "t_stamp"
        base.make_fixture(t)
        with mock.patch.object(mod, "platform_family", return_value="linux"):
            mod.enable_auto_clean(mod.AutoSettings(), t, self.tr)
            stamp = Path(os.environ["XDG_DATA_HOME"]) / "systemd/timers/stamp-t3-session-cleaner-auto.timer"
            os.utime(stamp, (1, 1))
            (self.sched / "calls").unlink()
            mod.enable_auto_clean(mod.AutoSettings(time="07:30"), t, self.tr)
            calls = (self.sched / "calls").read_text(encoding="utf-8")
            self.assertLess(calls.index(" stop "), calls.index("daemon-reload"))
            self.assertLess(calls.index("daemon-reload"), calls.index(" start "))
            self.assertLess(abs(time.time() - stamp.stat().st_mtime), 60)
            mod.disable_auto_clean()
            self.assertFalse(stamp.exists())

    def test_virtualenv_uses_its_base_interpreter(self):
        with mock.patch.object(mod.sys, "_base_executable", "/base/python3", create=True):
            self.assertEqual(mod._auto_command(self.root)[0], "/base/python3")

    # ---- settings page

    def test_tui_page_saves_reports_and_turns_off(self):
        t = self.root / "t_tui"
        base.make_fixture(t)
        for lang, cols, rows in (("zh", 74, 20), ("en", 100, 30)):
            with self.subTest(lang=lang):
                tr = mod.Translator(lang)
                rc, caps = base.run_pty(
                    [sys.executable, str(self.script), "--t3-home", str(t), "--lang", lang], self.env, cols=cols, rows=rows,
                    steps=[
                        (b"jjjjj", "❯ " + tr("act_auto")),
                        (b"\r", tr("auto_note_trash")),
                        (b"\x1b[C", tr("auto_dirty")),  # daily -> interval
                        (b"jjjjj ", tr("off")),  # stale index off
                        (b"j\r", tr("auto_saved", when=tr("auto_every", h=6))),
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
                saved = mod.load_auto_settings()
                self.assertEqual((saved.mode, saved.index), ("interval", False))
                self.assertFalse((self.sched / "active").exists())
                (self.cfg / "schedule.json").unlink()

    def test_tui_page_reports_a_failed_registration(self):
        t = self.root / "t_tui_fail"
        base.make_fixture(t)
        env = {**self.env, "T3_CLEAN_SCHEDULER_BIN": str(self.root / "missing")}
        rc, _ = base.run_pty(
            [sys.executable, str(self.script), "--t3-home", str(t), "--lang", "en"], env, cols=74, rows=20,
            steps=[b"jjjjj", b"\r", (b"k\r", "Could not change auto clean"), b"\x1b", b"\x1b"],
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


if __name__ == "__main__":
    base.unittest.main()
