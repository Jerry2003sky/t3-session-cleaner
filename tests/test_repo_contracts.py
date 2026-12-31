"""Mechanical repository contracts: packaging, i18n parity, docs sync, hygiene, and comment rules."""

from __future__ import annotations

import ast
import importlib.machinery
import importlib.util
import io
import os
import re
import string
import subprocess
import sys
import tokenize
import unittest
import urllib.parse
from pathlib import Path
from typing import Dict, List, Set, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "t3-session-cleaner"
READMES = (REPO_ROOT / "README.md", REPO_ROOT / "README.zh-CN.md")

REVIEW_ID_RE = re.compile(r"(?<![A-Za-z0-9])(?:[QqRr]\d{2}|review_v\d+)(?![0-9A-Za-z])|§")
DIVIDER_RE = re.compile(r"[-=]{4,}")
LOCAL_ABS_PATH_RE = re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+/|C:\\Users\\")
FORBIDDEN_TRACKED_RE = re.compile(
    r"(^|/)(?:AGENTS\.md|DEVLOG\.md|\.local/|\.DS_Store|__pycache__/)"
)


def _load_script_module():
    mod_name = "t3_session_cleaner_contract_mod"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    loader = importlib.machinery.SourceFileLoader(mod_name, str(SCRIPT))
    spec = importlib.util.spec_from_loader(mod_name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    loader.exec_module(mod)
    return mod


def _github_heading_slug(heading: str) -> str:
    s = heading.strip().lower()
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"[`*_~]", "", s)
    s = re.sub(r"[^\w\u4e00-\u9fff -]", "", s)
    return s.replace(" ", "-")


def _cli_long_flags(script_text: str) -> Set[str]:
    flags: Set[str] = {"--help"}
    tree = ast.parse(script_text, filename=str(SCRIPT))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_argument"
        ):
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and arg.value.startswith("--"):
                    flags.add(arg.value)
    return flags


def _format_fields(template: str) -> Set[str]:
    fields: Set[str] = set()
    for _, field_name, _, _ in string.Formatter().parse(template):
        if field_name is not None:
            fields.add(field_name.split("!", 1)[0].split(".", 1)[0].split("[", 1)[0])
    return fields


def _iter_docstrings(tree: ast.AST) -> List[Tuple[int, str]]:
    out: List[Tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                out.append((node.body[0].lineno, node.body[0].value.value))
    return out


class TestRepoContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_script_module()
        cls.script_text = SCRIPT.read_text(encoding="utf-8")

    def test_script_executable_shebang_and_py38_future_import(self) -> None:
        mode = os.stat(SCRIPT).st_mode
        self.assertTrue(mode & 0o111, "t3-session-cleaner must keep executable permission (0755)")
        self.assertTrue(
            self.script_text.startswith("#!/bin/sh\n''':'\n"),
            "t3-session-cleaner must start with the sh launcher that is also the opening of the Python docstring",
        )
        self.assertIn(
            "from __future__ import annotations",
            self.script_text,
            "t3-session-cleaner must keep future annotations for system Python 3.9 compatibility",
        )
        self.assertNotIn(
            "/usr/bin/sqlite3",
            self.script_text,
            "t3-session-cleaner must use Python's stdlib sqlite3 instead of hardcoding /usr/bin/sqlite3",
        )
        self.assertNotIn(
            "#!/usr/bin/env bash",
            self.script_text,
            "generated restore.sh scripts must use POSIX #!/bin/sh instead of bash",
        )
        self.assertNotIn(
            "set -euo pipefail",
            self.script_text,
            "generated restore.sh scripts must use POSIX set -eu instead of pipefail",
        )

    def test_ssh_remote_payload_size_and_bootstrap_hygiene(self) -> None:
        import base64 as _b64
        import hashlib as _hl
        import json as _js

        try:
            import zlib as _zl
        except Exception:
            _zl = None

        small_src = "print('ok')\n"
        big_src = ("# filler_line_for_size_invariance\n" * 65000) + "print('big_sentinel_value')\n"
        long_arg = "/remote/path/" + ("segment_" * 120) + "arg_sentinel_value"
        max_py = "/" + ("p" * (self.mod.SSH_REMOTE_PYTHON_MAX_LEN - 1))

        launch_real = self.mod._build_remote_ssh_launch(
            "gpu-box", "python3", ["-n", "--lang", "en", "--t3-home", "/tmp/t3"], expect_pty=False
        )
        launch_pty = self.mod._build_remote_ssh_launch(
            "gpu-box", "python3", ["-n", "--lang", "en", "--t3-home", "/tmp/t3"], expect_pty=True
        )
        launch_small = self.mod._build_remote_ssh_launch(
            "gpu-box", "python3", ["-n"], expect_pty=False, script_source=small_src
        )
        launch_big = self.mod._build_remote_ssh_launch(
            "gpu-box", "python3", ["-n", "--t3-home", long_arg], expect_pty=False, script_source=big_src
        )
        launch_max_py = self.mod._build_remote_ssh_launch(
            "gpu-box", max_py, ["-n"], expect_pty=False, script_source=small_src
        )
        self.assertLess(
            len(launch_max_py.command.encode("utf-8")) + 1,
            self.mod.SSH_BOOTSTRAP_CMD_MAX_BYTES,
            "1024-char --remote-python bootstrap must stay under hard limit",
        )

        for launch in (launch_real, launch_pty, launch_small, launch_big):
            cmd = launch.command
            cmd_bytes = len(cmd.encode("utf-8")) + 1
            self.assertLess(
                cmd_bytes,
                self.mod.SSH_BOOTSTRAP_CMD_MAX_BYTES,
                f"remote SSH bootstrap ({cmd_bytes} B) exceeded hard limit ({self.mod.SSH_BOOTSTRAP_CMD_MAX_BYTES} B)",
            )
            self.assertLessEqual(
                cmd_bytes,
                6144,
                f"remote SSH bootstrap ({cmd_bytes} B) exceeded 6 KiB standard-python budget",
            )
            prefix = "python3 -B -c '"
            self.assertTrue(cmd.startswith(prefix) and cmd.endswith("'"))
            outer = cmd[len(prefix) : -1]
            self.assertTrue(outer.isascii(), "outer SSH bootstrap must be pure ASCII")
            for forbidden in ("'", "$", "!", "\\", "`", "\n", "\r"):
                self.assertNotIn(forbidden, outer, f"outer SSH bootstrap must not contain {forbidden!r}")
            tree = ast.parse(outer, feature_version=(3, 7))
            for node in ast.walk(tree):
                self.assertNotIsInstance(node, ast.JoinedStr, "outer SSH bootstrap must not use f-strings (Python <3.6)")
                if hasattr(ast, "NamedExpr"):
                    self.assertNotIsInstance(node, ast.NamedExpr, "outer SSH bootstrap must not use walrus operator (Python <3.8)")

            # Derived token bytes and printable 32-char hex digests must never appear in the outer command.
            for tag in ("ready_z", "ready_n", "loaded", "run"):
                digest = self.mod._ssh_token_digest(launch.nonce, tag)
                self.assertNotIn(digest, cmd)

            # Decode stage1, verify valid Python 3.8 syntax, and check embedded lengths/digests match actual wires.
            m = re.search(r'b64decode\("([A-Za-z0-9+/=]+)"\)', outer)
            self.assertIsNotNone(m, "outer command must embed base64 stage1 loader")
            stage1_src = _b64.b64decode(m.group(1)).decode("ascii")
            ast.parse(stage1_src, feature_version=(3, 8))
            exp_n_sha = _hl.sha256(launch.n_wire).hexdigest()
            self.assertIn(f"_t3_s1_nl=int('{len(launch.n_wire):010d}')", stage1_src)
            self.assertIn(f"_t3_s1_ns='{exp_n_sha}'", stage1_src)
            if launch.z_wire is not None:
                exp_z_sha = _hl.sha256(launch.z_wire).hexdigest()
                self.assertIn(f"_t3_s1_zl=int('{len(launch.z_wire):010d}')", stage1_src)
                self.assertIn(f"_t3_s1_zs='{exp_z_sha}'", stage1_src)

        # Size-invariance: fixed-width metadata keeps command length identical regardless of script/argv size.
        self.assertEqual(len(launch_small.command), len(launch_big.command))
        self.assertEqual(len(launch_real.command), len(launch_big.command))
        self.assertNotIn("big_sentinel_value", launch_big.command)
        self.assertNotIn("arg_sentinel_value", launch_big.command)

        # Verify both n_wire and (when available) z_wire round-trip exact JSON header and verbatim source.
        raw_n = _b64.b64decode(launch_big.n_wire, validate=True)
        hdr_n, sep_n, src_n = raw_n.partition(b"\n")
        self.assertEqual(sep_n, b"\n")
        self.assertEqual(_js.loads(hdr_n.decode("ascii"))["argv"], ["-n", "--t3-home", long_arg])
        self.assertEqual(src_n.decode("utf-8"), big_src)
        if launch_big.z_wire is not None and _zl is not None:
            raw_z = _zl.decompress(_b64.b64decode(launch_big.z_wire, validate=True))
            self.assertEqual(raw_z, raw_n)

    def test_messages_i18n_keys_and_placeholders_match(self) -> None:
        messages = self.mod.MESSAGES
        self.assertEqual(set(messages.keys()), {"zh", "en"})
        zh, en = messages["zh"], messages["en"]
        self.assertEqual(set(zh.keys()), set(en.keys()), "MESSAGES['zh'] and MESSAGES['en'] keys drifted")
        mismatches = []
        for key in sorted(zh):
            zf, ef = _format_fields(zh[key]), _format_fields(en[key])
            if zf != ef:
                mismatches.append(f"{key}: zh={sorted(zf)} vs en={sorted(ef)}")
        self.assertEqual(mismatches, [], f"i18n format placeholder mismatch: {mismatches}")

        # Verify every MESSAGES key is referenced in runtime code (directly or via @note_* token).
        tree = ast.parse(self.script_text, filename=str(SCRIPT))
        msg_lines: Set[int] = set()
        for node in tree.body:
            if (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == "MESSAGES"
            ):
                msg_lines.update(range(node.lineno, (node.end_lineno or node.lineno) + 1))
        code_body = "\n".join(
            line for lineno, line in enumerate(self.script_text.splitlines(), 1) if lineno not in msg_lines
        )
        unused_keys = [
            key
            for key in sorted(en)
            if not re.search(rf"""['"]@?{re.escape(key)}(?:['":])""", code_body)
        ]
        self.assertEqual(unused_keys, [], f"unused MESSAGES keys in t3-session-cleaner: {unused_keys}")

    def test_provider_default_scopes_match_specs(self) -> None:
        for spec in self.mod.PROVIDER_SPECS:
            spec_keys = tuple(sd.key for sd in spec.scope_defs)
            spec_defaults = tuple(sd.key for sd in spec.scope_defs if sd.default_on)
            self.assertEqual(self.mod._TUI_PROVIDER_SCOPE_KEYS[spec.key], spec_keys)
            self.assertEqual(self.mod._TUI_PROVIDER_DEFAULT_SCOPES[spec.key], spec_defaults)

    def test_tracked_files_hygiene_and_no_local_paths(self) -> None:
        try:
            proc = subprocess.run(["git", "ls-files"], cwd=REPO_ROOT, capture_output=True, text=True, check=False)
        except FileNotFoundError:
            self.skipTest("git not installed")
        if proc.returncode != 0:
            self.skipTest("not a git checkout")
        tracked = proc.stdout.splitlines()
        forbidden = [rel for rel in tracked if FORBIDDEN_TRACKED_RE.search(rel)]
        self.assertEqual(forbidden, [], f"forbidden local/runtime files tracked in git: {forbidden}")

        path_hits = []
        for rel in tracked:
            fp = REPO_ROOT / rel
            if not fp.is_file() or fp.suffix in {".png", ".jpg", ".jpeg", ".gif", ".ico"}:
                continue
            for lineno, line in enumerate(fp.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                if LOCAL_ABS_PATH_RE.search(line):
                    path_hits.append(f"{rel}:{lineno}")
        self.assertEqual(path_hits, [], f"tracked files must not embed local absolute paths: {path_hits}")

    def test_readmes_badges_links_images_and_cli_flags(self) -> None:
        version = self.mod.__version__
        expected_badge = f"release-v{version}-"
        known_flags = _cli_long_flags(self.script_text)

        headings: Dict[Path, Set[str]] = {}
        for md in READMES:
            text = md.read_text(encoding="utf-8")
            headings[md.resolve()] = {
                _github_heading_slug(m.group(1))
                for m in re.finditer(r"^#{1,6}\s+(.+)$", text, flags=re.M)
            }

        broken_links: List[str] = []
        unknown_flags: List[str] = []
        for md in READMES:
            text = md.read_text(encoding="utf-8")
            self.assertIn(expected_badge, text, f"{md.name} release badge out of sync with __version__={version}")

            for target, frag in re.findall(r"\]\(([^)#\s]*)(?:#([^)\s]+))?\)", text):
                if "://" in target or target.startswith("mailto:"):
                    continue
                dest = (md.parent / target).resolve() if target else md.resolve()
                if not dest.exists():
                    broken_links.append(f"{md.name} -> {target}")
                    continue
                if frag and dest.suffix == ".md" and frag not in headings.get(dest, set()):
                    broken_links.append(f"{md.name} -> {target}#{frag}")

            for src in re.findall(r'<img\s+[^>]*src="([^"]+)"', text):
                if "://" in src:
                    continue
                if not (md.parent / src).resolve().exists():
                    broken_links.append(f"{md.name} img -> {src}")

            doc_flags = set(re.findall(r"(?<![A-Za-z0-9-])(--[a-z][a-z0-9-]*)(?![A-Za-z0-9-])", text))
            missing = sorted(doc_flags - known_flags)
            if missing:
                unknown_flags.append(f"{md.name}: {missing}")

        self.assertEqual(broken_links, [], f"broken relative links/images in README: {broken_links}")
        self.assertEqual(unknown_flags, [], f"README references unknown CLI flags: {unknown_flags}")

    def test_script_url_literals_allowlisted(self) -> None:
        tree = ast.parse(self.script_text, filename=str(SCRIPT))
        bad_urls = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for raw_url in re.findall(r"https?://[^\s'\"`)}>]+", node.value):
                    host = (urllib.parse.urlsplit(raw_url).hostname or "").lower()
                    if host != "github.com":
                        bad_urls.append(f"L{node.lineno}:{raw_url}")
        self.assertEqual(bad_urls, [], f"unexpected external URL literal in t3-session-cleaner: {bad_urls}")

    def test_comment_hygiene_no_review_ids_or_indented_dividers(self) -> None:
        targets = [
            SCRIPT,
            REPO_ROOT / "tests" / "test_t3_session_cleaner.py",
            REPO_ROOT / "tests" / "test_auto_clean.py",
            REPO_ROOT / "tests" / "test_claude_cleanup.py",
            REPO_ROOT / "tests" / "test_pi_cleanup.py",
            REPO_ROOT / "tests" / "test_diagnostics.py",
        ]
        review_hits: List[str] = []
        divider_hits: List[str] = []

        for path in targets:
            rel = path.relative_to(REPO_ROOT)
            text = path.read_text(encoding="utf-8")
            for tok in tokenize.generate_tokens(io.StringIO(text).readline):
                if tok.type != tokenize.COMMENT:
                    continue
                if REVIEW_ID_RE.search(tok.string):
                    review_hits.append(f"{rel}:{tok.start[0]}")
                if tok.start[1] > 0 and DIVIDER_RE.search(tok.string):
                    divider_hits.append(f"{rel}:{tok.start[0]}")

            tree = ast.parse(text, filename=str(path))
            for lineno, doc in _iter_docstrings(tree):
                if REVIEW_ID_RE.search(doc):
                    review_hits.append(f"{rel}:{lineno} (docstring)")

        self.assertEqual(review_hits, [], f"review IDs / section refs rot; describe behavior instead: {review_hits}")
        self.assertEqual(divider_hits, [], f"indented decorative divider comments forbidden: {divider_hits}")


if __name__ == "__main__":
    unittest.main()
