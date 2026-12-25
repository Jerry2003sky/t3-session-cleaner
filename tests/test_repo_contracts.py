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
    r"(^|/)(?:AGENTS\.md|DEVLOG\.md|\.local/|\.DS_Store|__pycache__/|\.github/workflows/)"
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
            self.script_text.startswith("#!/usr/bin/env python3\n"),
            "t3-session-cleaner must start with #!/usr/bin/env python3",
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
        cmd = self.mod._build_remote_ssh_command(
            "gpu-box", "python3", ["-n", "--lang", "en", "--t3-home", "/tmp/t3"], expect_pty=False
        )
        cmd_bytes = len(cmd.encode("utf-8")) + 1
        self.assertLess(
            cmd_bytes,
            self.mod.SSH_REMOTE_CMD_MAX_BYTES,
            f"remote SSH command ({cmd_bytes} B) exceeded hard limit ({self.mod.SSH_REMOTE_CMD_MAX_BYTES} B)",
        )
        # Keep >=10 KiB headroom below the 120 KiB hard cap so growth is caught early.
        self.assertLess(
            cmd_bytes,
            112640,
            f"remote SSH command ({cmd_bytes} B) leaves less than 10 KiB headroom below 120 KiB",
        )
        prefix = "python3 -c '"
        self.assertTrue(cmd.startswith(prefix) and cmd.endswith("'"))
        outer = cmd[len(prefix) : -1]
        self.assertTrue(outer.isascii(), "outer SSH bootstrap must be pure ASCII")
        for forbidden in ("'", "$", "!", "\\", "`", "\n", "\r"):
            self.assertNotIn(forbidden, outer, f"outer SSH bootstrap must not contain {forbidden!r}")
        tree = ast.parse(outer)
        for node in ast.walk(tree):
            self.assertNotIsInstance(node, ast.JoinedStr, "outer SSH bootstrap must not use f-strings (Python <3.6)")
            if hasattr(ast, "NamedExpr"):
                self.assertNotIsInstance(node, ast.NamedExpr, "outer SSH bootstrap must not use walrus operator (Python <3.8)")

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
