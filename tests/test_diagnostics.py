"""Isolated tests for allowlisted diagnostic lines across CLI, TUI, and SSH."""

from __future__ import annotations

import errno
import io
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

import test_t3_session_cleaner as base

mod = base.mod


class TestDiagnostics(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.fake_home = self.root / "home"
        self.fake_home.mkdir()
        self.script = self.root / "bin" / "t3-session-cleaner"
        self.script.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(base.SCRIPT, self.script)
        self.script.chmod(0o755)
        self.trash_dir = self.root / "trash"
        self.trash_stub = base.make_stub_trash(self.root / "bin", self.trash_dir)
        self.xdg_cfg = self.root / "xdg_cfg"
        self.xdg_data = self.root / "xdg_data"
        self._env_patch = mock.patch.dict(os.environ, {"HOME": str(self.fake_home)}, clear=False)
        self._env_patch.start()
        for k in ("CLAUDE_CONFIG_DIR", "PI_CODING_AGENT_DIR", "PI_CODING_AGENT_SESSION_DIR"):
            os.environ.pop(k, None)
        self.addCleanup(self._env_patch.stop)
        self.env = {
            **os.environ,
            "HOME": str(self.fake_home),
            "PATH": f"{self.root / 'bin'}:{os.environ.get('PATH', '')}",
            "T3_CLEAN_TRASH_BIN": str(self.trash_stub),
            "XDG_CONFIG_HOME": str(self.xdg_cfg),
            "XDG_DATA_HOME": str(self.xdg_data),
            "XDG_CACHE_HOME": str(self.xdg_data.parent / "xdg_cache"),
            "NO_COLOR": "1",
        }

    def tearDown(self):
        self._tmp.cleanup()

    def _cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(self.script), *args],
            capture_output=True, text=True, env=self.env, check=False,
        )

    def test_allowlist_blocks_secrets_and_invalid_utf8_titles(self):
        t = self.root / "CANARY_HOME_SECRET"
        acps, _ = base.make_fixture(t)
        prof_parent = acps[0].parent
        new_prof = prof_parent.parent / "CANARY_PROF_SECRET"
        prof_parent.rename(new_prof)
        acp = new_prof / "antigravity-acp"

        sdb = acp / "conversation_summaries.db"
        conn = sqlite3.connect(sdb)
        bad_uid = "a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d"
        conn.execute(
            "INSERT INTO conversation_summaries (conversation_id, title, step_count) VALUES (?, CAST(? AS TEXT), 3)",
            (bad_uid, b"CANARY_BADUTF8_\xff\xfe"),
        )
        conn.commit()
        conn.close()

        canaries = ("CANARY_HOME_SECRET", "CANARY_PROF_SECRET", "CANARY_BADUTF8", "CANARY_EXC_MSG", "CANARY_KERNEL_HOST", bad_uid)
        with mock.patch.object(mod.platform, "release", return_value="6.8.0-45-CANARY_KERNEL_HOST"):
            exists, _, err, diag = mod.read_summary_index(acp)
            self.assertTrue(exists)
            self.assertIsNotNone(err)
            self.assertIsNotNone(diag)
            self.assertIn("6.8.0", diag)
            self.assertIn("OperationalError", diag)
            self.assertIn("read_summary_index:", diag)
            for c in canaries:
                self.assertNotIn(c, diag)

            # Synthetic exception with embedded secret text and errno.
            try:
                raise OSError(errno.EACCES, f"CANARY_EXC_MSG {t}/file")
            except OSError as exc:
                d_os = mod.format_diag(exc)
            self.assertIn("PermissionError(EACCES)", d_os)
            for c in canaries:
                self.assertNotIn(c, d_os)

            # Contract hint masks unsafe names and all UUID variants, preserves +N overflow, and rejects embedded UUIDs.
            uuid_variants = (bad_uid, bad_uid.upper(), f"tmp_{bad_uid}", f"{bad_uid}_x", bad_uid.replace("-", ""))
            for variant in uuid_variants:
                self.assertEqual(mod._diag_items("t", [variant]), "t=?")
                self.assertNotIn(variant, mod.format_diag(code="x", hint=f"tag={variant}"))
                self.assertNotIn(variant, mod.format_diag(code=variant))
            hint = mod._diag_items("tables", ["extra_one", "bad name 秘密", bad_uid, "t4", "t5", "t6"])
            self.assertEqual(hint, "tables=extra_one,?,?,t4,+2")
            d_hint = mod.format_diag(mod.ContractError("CANARY_EXC_MSG", diag=hint))
            self.assertIn("tables=extra_one,?,?,t4,+2", d_hint)
            for c in canaries:
                self.assertNotIn(c, d_hint)

        # -n dry-run prints the diagnostic line below the read-error warning.
        res = self._cli("-n", "--no-color", "--lang", "en", "--t3-home", str(t))
        self.assertEqual(res.returncode, 0)
        self.assertIn("Report code:", res.stdout)
        self.assertIn("OperationalError", res.stdout)

    def test_format_diag_chains_frames_truncation_and_schema_hints(self):
        # (1) Explicit __cause__ walks to root cause; __suppress_context__ stops at outer.
        try:
            try:
                raise OSError(errno.ENOSPC, "inner")
            except OSError as inner:
                raise mod.SummariesPruneError("outer", "bak") from inner
        except mod.SummariesPruneError as exc:
            d_cause = mod.format_diag(exc)
        self.assertIn("OSError(ENOSPC)", d_cause)

        try:
            try:
                raise KeyError("hidden")
            except KeyError:
                raise RuntimeError("suppressed") from None
        except RuntimeError as exc:
            d_sup = mod.format_diag(exc)
        self.assertIn("RuntimeError", d_sup)
        self.assertNotIn("KeyError", d_sup)

        # (2) Implicit __context__ also reaches root cause, and external (test file) frames are excluded.
        try:
            try:
                raise ValueError("root")
            except ValueError:
                raise RuntimeError("wrap")
        except RuntimeError as exc:
            d_ctx = mod.format_diag(exc)
        self.assertIn("ValueError", d_ctx)
        self.assertNotIn("test_format_diag_chains", d_ctx)

        # (3) Hint appears before frames and long hints are truncated (not dropped), total <= 220.
        long_hint = "tables=" + ",".join(f"extra_table_name_{i}_abcdef" for i in range(4))
        self.assertGreater(len(long_hint), 80)
        t_long = self.root / "t_long_schema"
        base.make_fixture(t_long)
        conn = sqlite3.connect(t_long / "userdata" / "statev2.sqlite")
        conn.execute("DROP TABLE orchestration_v2_projection_provider_threads")
        conn.commit()
        conn.close()
        r_tbl = self._cli("-n", "--lang", "en", "--t3-home", str(t_long))
        self.assertEqual(r_tbl.returncode, 2)
        self.assertIn("missing_table=projection_provider_threads", r_tbl.stderr)
        self.assertLess(
            r_tbl.stderr.index("missing_table=projection_provider_threads"),
            r_tbl.stderr.index("_verify_t3_schema:"),
        )

        # Missing column on a >40-char table name still preserves full stripped table + column name.
        t_col = self.root / "t_col_schema"
        base.make_fixture(t_col)
        conn = sqlite3.connect(t_col / "userdata" / "statev2.sqlite")
        conn.execute("DROP TABLE orchestration_v2_projection_provider_threads")
        conn.execute(
            "CREATE TABLE orchestration_v2_projection_provider_threads (thread_id TEXT, provider TEXT, payload_json TEXT)"
        )
        conn.commit()
        conn.close()
        r_col = self._cli("-n", "--lang", "en", "--t3-home", str(t_col))
        self.assertEqual(r_col.returncode, 2)
        self.assertIn("missing_col:projection_provider_threads=provider_thread_id", r_col.stderr)

        # Long hint (>96 chars) is truncated cleanly instead of dropped, and overall line <= 220 even with deep frames.
        very_long_hint = "tables=" + ",".join(f"extra_table_name_{i}_abcdefghijklm" for i in range(4))
        self.assertGreater(len(very_long_hint), 100)
        d_long = mod.format_diag(mod.ContractError("msg", diag=very_long_hint))
        self.assertIn(very_long_hint[:96], d_long)
        self.assertNotIn(very_long_hint[:97], d_long)
        self.assertLessEqual(len(d_long), 220)
        t_deep = self.root / "t_deep_220"
        base.make_fixture(t_deep)
        with mock.patch.object(mod, "_find_state_db", side_effect=mod.ContractError("m", diag=very_long_hint)):
            try:
                mod.build_plan(t_deep, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
            except mod.ContractError as exc_220:
                with mock.patch.object(mod.platform, "python_version", return_value="3.12.7." + "9" * 40):
                    d_220 = mod.format_diag(exc_220)
        self.assertEqual(len(d_220), 220)
        self.assertIn(very_long_hint[:96], d_220)

        # verify_summaries_contract lists only unexpected tables (known tables don't consume the 4 slots), triggers, meta_cols.
        c = sqlite3.connect(":memory:")
        c.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY)")
        c.execute("CREATE TABLE summarystore_meta (key TEXT PRIMARY KEY, value TEXT)")
        for i in range(5):
            c.execute(f"CREATE TABLE extra_{i} (k TEXT)")
        with self.assertRaises(mod.ContractError) as ctx_t:
            mod.verify_summaries_contract(c)
        d_t = mod.format_diag(ctx_t.exception)
        self.assertIn("tables=extra_0,extra_1,extra_2,extra_3,+1", d_t)
        self.assertNotIn("summarystore_meta", d_t)
        c.close()

        c2 = sqlite3.connect(":memory:")
        c2.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY)")
        c2.execute("CREATE TABLE summarystore_meta (key TEXT PRIMARY KEY, value TEXT, extra INT)")
        with self.assertRaises(mod.ContractError) as ctx_m:
            mod.verify_summaries_contract(c2)
        self.assertIn("meta_cols=", mod.format_diag(ctx_m.exception))
        c2.close()

        c3 = sqlite3.connect(":memory:")
        c3.execute("CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY)")
        c3.execute("CREATE TRIGGER tr_block AFTER DELETE ON conversation_summaries BEGIN SELECT 1; END")
        with self.assertRaises(mod.ContractError) as ctx_tr:
            mod.verify_summaries_contract(c3)
        self.assertIn("triggers=tr_block", mod.format_diag(ctx_tr.exception))
        c3.close()

        # read_summary_index symlink and missing conversation_id produce idx_symlink / idx_schema hints.
        acp_sym = self.root / "acp_sym"
        acp_sym.mkdir()
        (acp_sym / "conversation_summaries.db").symlink_to("/nonexistent")
        self.assertIn("idx_symlink", mod.read_summary_index(acp_sym)[3])

        acp_col = self.root / "acp_col"
        acp_col.mkdir()
        cc = sqlite3.connect(acp_col / "conversation_summaries.db")
        cc.execute("CREATE TABLE conversation_summaries (id TEXT)")
        cc.commit()
        cc.close()
        d_sc = mod.read_summary_index(acp_col)[3]
        self.assertIn("idx_schema", d_sc)
        self.assertIn("cols=id", d_sc)

    def test_cli_errors_emit_diag_and_normal_skips_do_not(self):
        # (1) Newer state DB -> exit 2 + db=statev3.sqlite
        t1 = self.root / "t_v3"
        base.make_fixture(t1)
        (t1 / "userdata" / "statev3.sqlite").write_bytes(b"")
        r1 = self._cli("-n", "--lang", "en", "--t3-home", str(t1))
        self.assertEqual(r1.returncode, 2)
        self.assertIn("Report code:", r1.stderr)
        self.assertIn("ContractError", r1.stderr)
        self.assertIn("db=statev3.sqlite", r1.stderr)

        # (2) Corrupted statev2.sqlite -> exit 1 + DatabaseError + py/sqlite versions
        t2 = self.root / "t_corrupt"
        base.make_fixture(t2)
        (t2 / "userdata" / "statev2.sqlite").write_bytes(b"not a sqlite file" * 100)
        r2 = self._cli("-n", "--lang", "en", "--t3-home", str(t2))
        self.assertEqual(r2.returncode, 1)
        self.assertIn("Report code:", r2.stderr)
        self.assertIn("DatabaseError", r2.stderr)
        self.assertIn(f"py {mod.platform.python_version()}", r2.stderr)
        self.assertIn(f"sqlite {sqlite3.sqlite_version}", r2.stderr)

        # (3) Unexpected table in conversation_summaries.db during --prune-summaries -> diag with table name
        t3 = self.root / "t_idx_tbl"
        acps3, _ = base.make_fixture(t3, orphan_ids=("99999999-9999-4999-8999-000000000001",))
        conn = sqlite3.connect(acps3[0] / "conversation_summaries.db")
        conn.execute("CREATE TABLE mystery_meta (k TEXT)")
        conn.commit()
        conn.close()
        r3 = self._cli("--apply", "-y", "--prune-summaries", "--skip-lsof", "--lang", "en", "--t3-home", str(t3))
        self.assertEqual(r3.returncode, 0)
        self.assertIn("Report code:", r3.stderr)
        self.assertIn("ContractError", r3.stderr)
        self.assertIn("tables=mystery_meta", r3.stderr)

        # (4) Normal clean run with nothing broken -> no Report code
        t4 = self.root / "t_ok"
        base.make_fixture(t4)
        r4 = self._cli("--apply", "-y", "--skip-lsof", "--lang", "en", "--t3-home", str(t4))
        self.assertEqual(r4.returncode, 0)
        self.assertNotIn("Report code:", r4.stdout + r4.stderr)

        # (5) CLI --apply with lsof_error -> exit 2 + probe diagnostic line
        t5 = self.root / "t_lsof"
        base.make_fixture(t5)
        err5 = io.StringIO()
        rep_lsof = mod.ProfileReport(
            "antigravity", "p0",
            t5 / "userdata" / "providers" / "antigravity" / "p0" / "antigravity-acp",
            lsof_error="lsof failed",
            index=mod.AntigravityIndexState(),
        )
        with mock.patch.object(mod, "build_plan", return_value=(None, [rep_lsof])), \
                mock.patch("sys.stdout", io.StringIO()), redirect_stderr(err5):
            rc5 = mod.main(["--apply", "-y", "--lang", "en", "--t3-home", str(t5)])
        self.assertEqual(rc5, 2)
        self.assertIn("Report code:", err5.getvalue())
        self.assertIn(" | probe", err5.getvalue())

        # (6) Exclusions: OwnerMismatchError and interrupted exceptions never emit diag_lines.
        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            rc = mod._print_cli_err(mod.OwnerMismatchError("uid mismatch"), mod.Style(False), mod.Translator("en"))
        self.assertEqual(rc, 2)
        self.assertNotIn("Report code:", err_buf.getvalue())

        t6 = self.root / "t_intr"
        base.make_fixture(t6)
        _, reps6 = mod.build_plan(t6, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen6 = [s for r in reps6 for s in r.sessions if s.selected]
        for exc in (
            mod.InterruptedRollback(),
            KeyboardInterrupt(),
            mod.PartialRollbackError("int", t6, [t6], interrupted=True),
        ):
            with mock.patch.object(mod, "trash_profile_bundle", side_effect=exc):
                out6 = mod._run_cleanup(t6, chosen6, prune_summaries=False, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en"))
            self.assertEqual(out6.diag_lines, [])

        # (7) Real reverify_before_execute lsof_error populates out.probe_diag and stderr Report code.
        t7 = self.root / "t_rev_probe"
        acps7, _ = base.make_fixture(t7)
        _, reps7 = mod.build_plan(t7, include_superseded=False, include_unknown=False, min_age_hours=24, skip_lsof=True)
        chosen7 = [s for r in reps7 for s in r.sessions if s.selected]
        real_bp = mod.build_plan

        def fail_lsof_on_reverify(*a, **kw):
            st_res, reps_res = real_bp(*a, **kw)
            if kw.get("mode") == "reverify":
                for r in reps_res:
                    r.lsof_error = "lsof vanished"
            return st_res, reps_res

        with mock.patch.object(mod, "build_plan", side_effect=fail_lsof_on_reverify):
            out7 = mod._run_cleanup(t7, chosen7, prune_summaries=False, skip_lsof=False, st=mod.Style(False), tr=mod.Translator("en"))
        self.assertIn(" | probe", out7.probe_diag)
        self.assertTrue(any(" | probe" in ln for ln in out7.stderr_lines))

        # (8) Multi-profile sequential errors keep the last error's diagnostic matching exit_code.
        t8 = self.root / "t_multi_err"
        base.make_fixture(t8, del_sizes=(), orphan_ids=("33333333-3333-3333-3333-000000000001",), multi_profile=True)
        calls = [0]

        def two_errors(*_a, **_kw):
            calls[0] += 1
            raise OSError(errno.EIO if calls[0] == 1 else errno.ENOSPC, "fail")

        with mock.patch.object(mod, "prune_summaries_db", side_effect=two_errors):
            out8 = mod._run_cleanup(t8, [], prune_summaries=True, skip_lsof=True, st=mod.Style(False), tr=mod.Translator("en"))
        self.assertEqual(calls[0], 2)
        self.assertIn("OSError(ENOSPC)", out8.error_diag)

    def test_unhandled_exception_and_broken_pipe_with_corrupt_config(self):
        # Corrupt config.json with invalid UTF-8 must not crash normal CLI runs or __main__ fallback.
        cfg = self.xdg_cfg / "t3-session-cleaner" / "config.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_bytes(b"\xff\xfe\x00invalid")

        t_ok = self.root / "t_bad_cfg_ok"
        base.make_fixture(t_ok)
        res_ok = self._cli("-n", "--no-color", "--t3-home", str(t_ok))
        self.assertEqual(res_ok.returncode, 0)

        runner = self.root / "run_crash.py"
        runner.write_text(
            f"p = {str(self.script)!r}\n"
            "src = open(p, encoding='utf-8').read().replace(\n"
            "    'def main(argv: Optional[Sequence[str]] = None) -> int:',\n"
            "    'def main(argv: Optional[Sequence[str]] = None) -> int:\\n    raise KeyError(\"CANARY_KEY\")',\n"
            "    1,\n"
            ")\n"
            "exec(compile(src, p, 'exec'), {'__name__': '__main__', '__file__': p})\n",
            encoding="utf-8",
        )
        res = subprocess.run([sys.executable, str(runner)], capture_output=True, text=True, env=self.env, check=False)
        self.assertEqual(res.returncode, 1)
        self.assertIn("ERROR:", res.stderr)
        self.assertIn("KeyError", res.stderr)
        self.assertNotIn("Traceback", res.stderr)
        self.assertNotIn("CANARY_KEY", res.stderr)
        self.assertNotIn(str(self.root), res.stderr)

        # BrokenPipeError exits non-zero (never masks a failed cleanup as 0) without diagnostic noise.
        bp_runner = self.root / "run_bp.py"
        bp_runner.write_text(
            f"p = {str(self.script)!r}\n"
            "src = open(p, encoding='utf-8').read().replace(\n"
            "    'def main(argv: Optional[Sequence[str]] = None) -> int:',\n"
            "    'def main(argv: Optional[Sequence[str]] = None) -> int:\\n    raise BrokenPipeError()',\n"
            "    1,\n"
            ")\n"
            "exec(compile(src, p, 'exec'), {'__name__': '__main__', '__file__': p})\n",
            encoding="utf-8",
        )
        res_bp = subprocess.run([sys.executable, str(bp_runner)], capture_output=True, text=True, env=self.env, check=False)
        self.assertEqual((res_bp.returncode, res_bp.stderr), (1, ""))

    def test_tui_refresh_dedupes_contract_exit_and_index_read_err(self):
        # (1) Pressing 'r' twice on corrupted DB prints exactly one Report code on exit.
        t = self.root / "t_tui_ref"
        base.make_fixture(t)

        def corrupt_db(_proc, _master) -> None:
            (t / "userdata" / "statev2.sqlite").write_bytes(b"corrupted" * 100)

        rc, caps = base.run_pty(
            [sys.executable, str(self.script), "--t3-home", str(t), "--lang", "en"],
            self.env, cols=90, rows=26,
            steps=[corrupt_db, (b"r", "Refresh failed"), (b"r", "Refresh failed"), b"\x1b"],
        )
        self.assertEqual(rc, 0)
        final = base.strip_ansi("".join(caps[4:]))
        self.assertEqual(final.count("Report code:"), 1)
        self.assertIn("DatabaseError", final)
        self.assertNotIn(str(self.root), final)

        # (2) Starting TUI with broken conversation_summaries.db emits Report code on clean quit.
        t_idx = self.root / "t_tui_idx"
        acps_idx, _ = base.make_fixture(t_idx)
        (acps_idx[0] / "conversation_summaries.db").write_bytes(b"broken" * 200)
        rc_i, caps_i = base.run_pty(
            [sys.executable, str(self.script), "--t3-home", str(t_idx), "--lang", "en"],
            self.env, cols=90, rows=26, steps=[b"\x1b"],
        )
        self.assertEqual(rc_i, 0)
        final_i = base.strip_ansi("".join(caps_i[1:]))
        self.assertIn("Report code:", final_i)
        self.assertIn("DatabaseError", final_i)

        # (3) Refresh hitting statev3.sqlite exits with code 2 and prints ContractError + db=statev3.sqlite.
        t_v3 = self.root / "t_tui_v3"
        base.make_fixture(t_v3)

        def add_v3(_proc, _master) -> None:
            (t_v3 / "userdata" / "statev3.sqlite").write_bytes(b"")

        rc_v3, caps_v3 = base.run_pty(
            [sys.executable, str(self.script), "--t3-home", str(t_v3), "--lang", "en"],
            self.env, cols=90, rows=26, steps=[add_v3, b"r"],
        )
        self.assertEqual(rc_v3, 2)
        final_v3 = base.strip_ansi("".join(caps_v3[2:]))
        self.assertIn("Report code:", final_v3)
        self.assertIn("db=statev3.sqlite", final_v3)

    def test_ssh_remote_diag_line_matches_local_frames(self):
        t = self.root / "t_ssh_diag"
        base.make_fixture(t)
        (t / "userdata" / "statev2.sqlite").write_bytes(b"broken" * 100)

        local = self._cli("-n", "--no-color", "--lang", "en", "--t3-home", str(t))
        self.assertEqual(local.returncode, 1)

        launch = mod._build_remote_ssh_launch(
            "box", "python3", ["-n", "--no-color", "--lang", "en", "--t3-home", str(t)],
            expect_pty=False, script_source=self.script.read_text(encoding="utf-8"),
            idle_timeout=15,
        )
        outer = launch.command[len("python3 -B -c ") + 1 : -1]
        with subprocess.Popen(
            [sys.executable, "-B", "-c", outer],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env,
        ) as proc:
            assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
            try:
                ready = proc.stdout.read(len(launch.ready_z_token))
                self.assertIn(ready, (launch.ready_z_token, launch.ready_n_token))
                wire = launch.z_wire if ready == launch.ready_z_token else launch.n_wire
                assert wire is not None
                proc.stdin.write(wire)
                proc.stdin.flush()
                loaded = proc.stdout.read(len(launch.loaded_token))
                self.assertEqual(loaded, launch.loaded_token)
                proc.stdin.write(launch.go_frame)
                proc.stdin.close()
                proc.stdin = None
                run_tok = proc.stdout.read(len(launch.run_token))
                self.assertEqual(run_tok, launch.run_token)
                _, rem_err_b = proc.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise
            rem_err = rem_err_b.decode("utf-8", errors="replace")
            rem_rc = proc.returncode
        self.assertEqual(rem_rc, mod.SSH_EXIT_ERR, rem_err)

        pat = re.compile(r"Report code:\s*(.+)")
        m_loc = pat.search(local.stderr)
        m_rem = pat.search(rem_err)
        self.assertIsNotNone(m_loc, local.stderr)
        self.assertIsNotNone(m_rem, rem_err)
        self.assertEqual(m_loc.group(1).strip(), m_rem.group(1).strip())


if __name__ == "__main__":
    unittest.main()
