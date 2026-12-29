<div align="center">

# T3 Session Cleaner

**Safely preview, select, and clean orphaned Antigravity and Claude Code sessions left behind by T3 Code — locally or over SSH** *(macOS & Linux)*.

[![Release](https://img.shields.io/badge/release-v0.8.0-blue)](https://github.com/Jerry2003sky/t3-session-cleaner/releases)
[![macOS 15+ & Linux](https://img.shields.io/badge/platform-macOS%2015%2B%20%7C%20Linux-111318)](#quick-start)
[![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-3776AB?logo=python&logoColor=white)](#quick-start)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero-2ea44f)](#quick-start)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](./LICENSE)

[English](./README.md) · [简体中文](./README.zh-CN.md)

<br />

<img src="./assets/tui-en.png" alt="t3-session-cleaner interactive TUI dashboard" width="760" />

</div>

> [!NOTE]
> **Unofficial community tool** — not affiliated with T3 Code or Google Antigravity. Verified against T3 Code's `statev2.sqlite` schema; if an unknown schema appears (e.g. `statev3.sqlite`), the tool **refuses to run** rather than guessing.

## Quick Start

Requires **macOS 15+** or **Linux**, and **Python 3.8+** — single file, zero third-party dependencies (macOS uses built-in `/usr/bin/trash`, `lsof`, and `ps`; Linux uses native `/proc` and FreeDesktop Trash).

```bash
mkdir -p ~/.local/bin
curl -fsSL https://raw.githubusercontent.com/Jerry2003sky/t3-session-cleaner/main/t3-session-cleaner -o ~/.local/bin/t3-session-cleaner
chmod +x ~/.local/bin/t3-session-cleaner
```

Make sure `~/.local/bin` is in your `$PATH`, then run `t3-session-cleaner`. Run `t3-session-cleaner --update` to upgrade to the latest GitHub Release (verifies `SHA256SUMS.txt`), or download a pinned release from [Releases](https://github.com/Jerry2003sky/t3-session-cleaner/releases).

## Usage

### Interactive TUI

Running `t3-session-cleaner` in a terminal opens the dashboard, where you can inspect disk usage, run a standard or deep clean, prune stale index rows, or pick sessions individually (needs a window of at least 74×20; colors follow the terminal's light or dark background):

<p align="center">
  <img src="./assets/tui-select-en.png" alt="t3-session-cleaner per-session selector" width="760" />
</p>

- **Standard clean** — cleans deleted threads past the 24h cooldown (Antigravity, including their subagent artifacts; includes T3-created deleted Claude Code threads when TUI Claude scope is `Deleted` or `All`).
- **Deep clean** — cleans all deleted threads (ignoring cooldown, unless Claude live-session probing fails) plus **superseded** segments (Antigravity rewind/`/clear`/failed-resume segments; includes Claude compaction forks when TUI Claude scope is `Forks` or `All`, keeping the latest 1 ancestor as a rollback buffer except 2-gen root files with a fixed 24h guard).
- **Prune index** — removes stale `conversation_summaries.db` rows (and matching `jetbox_summaries_proto.pb` cache entries) for any profile with no active Antigravity (`agy`) session, even while T3 Code stays open.
- **Unlinked sessions** — sessions on disk with no T3 thread record; never auto-cleaned by default (pick via **Select manually…** or CLI `--include-unknown`, or opt in under **Auto clean…**; blocked for a profile if its `conversation_summaries.db` cannot be read).
- **Claude scope (`c`)** — in mixed Antigravity + Claude setups, TUI defaults to `Off` (skips scanning `~/.claude` and shows Antigravity only; pure-Claude machines default to `Forks`). Press `c` on the dashboard to cycle `Off → Forks → Deleted → All` live (lazy-loads `~/.claude` on first enable and updates dashboard storage stats and **View all sessions** dynamically; your choice is saved locally in `config.json` for TUI only and never affects CLI `--apply`, Auto clean, or remote `--ssh` runs; launching with `--claude forks|deleted|all` overrides that entire session without overwriting `config.json`). Preview sizes for deleted Claude sessions are an upper bound — any companion directories cited by retained transcripts are preserved during final verification.

| Key | Action |
| --- | --- |
| `↑` / `↓` or `j` / `k` | Move cursor / scroll (`PgUp` / `PgDn` pages long lists) |
| `Space` | Toggle session selection (picker) |
| `a` / `n` / `s` / `b` | Select all deleted (incl. cooldown) / clear / show active / show rollback buffers (picker) |
| `c` | Cycle Claude cleanup scope (`Off` / `Forks` / `Deleted` / `All`) on dashboard |
| `p` | Toggle `conversation_summaries.db` sync (when `agy` is idle) |
| `Enter` | Confirm / open view (`y` quick-confirms on confirm screen) |
| `r` | Rescan disk & running status |
| `l` | Switch English / 中文 live |
| `Esc` / `q` / `Ctrl-C` | Back / quit (backing out of a manual selection's confirm screen keeps your picks) |

### Auto Clean

Open **Auto clean…** on the dashboard, choose when it runs, and turn it on. Cleanup then happens in the background without opening the tool:

- **When** — daily at a fixed time (12:00 by default), or every 1 / 3 / 6 / 12 hours counted from midnight.
- **What** — always cleans deleted Antigravity threads, with a 24h cooldown you can choose to ignore. Superseded (Antigravity), unlinked, and **Claude Code** (`Off` / `Forks` / `Deleted` / `All`, independent of Antigravity Superseded) are off by default, each with its own switch (any Claude scope other than `Off` pins the resolved Claude dir into the job; compaction forks always enforce the fixed 24h guard). Stale index rows are pruned by default; profiles with `agy` running are skipped until the next run.
- **Same safety checks** — uses the same protections as a manual clean. If an overall check fails, nothing is cleaned; if a single item fails, only that item is skipped. `--schedule status` shows the last result and the kind of problem. Runs with nothing to clean leave no empty bundle in Trash.
- **Trash still needs emptying** — files only move to Trash; space is freed once you empty it.

```bash
t3-session-cleaner --schedule on       # Turn on with the saved settings (defaults the first time)
t3-session-cleaner --schedule status   # Show settings, next run, and last result
t3-session-cleaner --schedule off      # Turn off and keep the settings
```

The job runs on the system's own launchd (macOS) or a systemd user timer (Linux). On Linux it pauses while you are logged out; run `loginctl enable-linger` to keep it going. For a remote server, install the tool on that server and turn it on there. Turning it off or saving changes during a cleanup stops and rolls that cleanup back on macOS, and lets it finish on Linux. Run `--schedule off` before uninstalling.

### CLI Mode

```bash
t3-session-cleaner -n                                        # Read-only preview (incl. Claude leftover hint)
t3-session-cleaner -n -v                                     # Preview including active protected sessions
t3-session-cleaner --apply                                   # Clean deleted Antigravity sessions older than 24h (to Trash)
t3-session-cleaner --apply --claude forks                    # Also clean old Claude compaction forks (keeps deleted Claude chats)
t3-session-cleaner --apply --claude all                      # Also clean both deleted Claude chats & old compaction forks
t3-session-cleaner --apply --min-age 0 --include-superseded  # Deep clean Antigravity via CLI
t3-session-cleaner --apply --prune-summaries                 # Also prune stale index rows (requires agy idle)
t3-session-cleaner --claude-home ~/.claude -n                # Override Claude Code data directory
t3-session-cleaner --update                                  # Update to the latest GitHub Release (SHA-256 verified)
t3-session-cleaner --lang en -n                              # Override display language for one run
```

Add `-y` to skip the confirmation prompt in non-interactive CLI `--apply` runs. Run `t3-session-cleaner --help` for all options.

### Remote Cleanup over SSH

Clean a headless Linux or macOS server running T3 Code without installing anything on the remote host:

```bash
t3-session-cleaner --ssh gpu-box                                 # ~/.ssh/config alias (opens TUI in a TTY)
t3-session-cleaner --ssh user@192.168.1.10 -n                    # Read-only preview (keeps colors & width in TTY)
t3-session-cleaner --ssh ssh://user@192.168.1.10:2222 --apply    # Custom SSH port via URI
t3-session-cleaner --ssh gpu-box --t3-home '~/custom-t3' -n      # Quote '~' so it expands on the remote host
t3-session-cleaner --ssh gpu-box --claude-home '~/custom-claude' -n
t3-session-cleaner --ssh gpu-box --remote-python /opt/bin/python3 -n
```

- **Single-connection, zero remote footprint** — streams this script and forwarded arguments into remote memory over a single `ssh` session (respecting `~/.ssh/config` and `known_hosts`), leaving no delivered files or remote config behind.
- **Live remote confirmation** — always displays the live remote `user@hostname` and resolved data root before writing; pass `--t3-home` explicitly if a service uses a custom `T3CODE_HOME`.
- **Conservative failure handling** — run as the same OS account and PID namespace as T3/agy; failures before remote execution starts report clearly that no cleanup ran, while disconnects after execution starts exit non-zero so you can re-check with `-n` instead of retrying blindly.

## Safety & Restore

- **Minimal scope** — for Antigravity, only manages `conversations/`, `brain/`, `annotations/`, and (when `agy` is idle) `conversation_summaries.db` + `jetbox_summaries_proto.pb` (never touching `implicit/`). For Claude Code, only handles sessions backed by both T3 DB evidence and pure `t3-code` entrypoint markers under `projects/`, `session-env/`, and `file-history/` — **native Claude Code / Desktop sessions are completely ignored**, with no unlinked cleanup for Claude.
- **Claude compaction fork safety** — an older session is classified as a superseded fork only when recorded by the same live thread's `run_attempts` AND continuously reachable via `forkedFrom` from that thread's active head; `forkedFrom` only expands protection and never deletion. `forks` scope targets only superseded forks of live threads (leaving deleted Claude threads and their historical attempts untouched; note Claude Code itself may expire old sessions under its own retention policy). Keeps the latest 1 ancestor as a K=1 rollback buffer by default (root files with no `forkedFrom` exempt; buffers count under **Protected** on the dashboard and `-n`, stay hidden by default in **Select manually…**, and can only be unlocked there via the dedicated `b` toggle with a `Buffer` badge — never cleaned by Standard/Deep/CLI/Auto clean, and deleting a fork/buffer before earlier superseded forks of the same thread is blocked to avoid severing the chain), moves only `.jsonl` for superseded forks so companion `tool-results` referenced by active heads stay intact (those kept companion directories are not auto-reclaimed later), enforces a fixed 24h guard floor (also applied to `<24h` deleted Claude sessions if live-session probing fails, even with `--min-age 0`), recursively scans all retained `.jsonl` files (including nested `subagents/*.jsonl`) before moving companion directories of deleted Claude threads and their attempts (keeping them on any reference or incomplete scan), and runs a full-file entrypoint check before moving to avoid sessions manually resumed in native Claude Code. When T3 configures multiple distinct Claude instance directories, only the first directory is scanned with a warning.
- **Conservative by default** — protects active/archived threads, nested subagents & `/swarm` workers, in-flight handoffs/transfers/outbox tasks, open file handles, and enforces a **24h cooldown**. While `agy` is running (or cannot be ruled out), superseded and unlinked sessions touched within 24 hours are always kept, even if you ignore the cooldown.
- **Readable deleted titles** — when T3 scrubs a deleted thread's title to `"Deleted thread"`, recovers the original title from `nativeMetadata.title` or `conversation_summaries.db` for safer review.
- **One-bundle Trash & restore** — moves cleaned files into a single timestamped folder in system Trash (macOS Trash or Linux `~/.local/share/Trash`) with `manifest.json` and a conflict-safe `restore.sh`.
- **Safe live-T3 index pruning** — `conversation_summaries.db` and `jetbox_summaries_proto.pb` can be pruned while T3 Code stays open (e.g. headless Linux servers or while running other agents) as long as the target profile has no active `agy` process or open index handles (with PID-namespace visibility verified via `server-owner.sqlite`); any index change backs up a WAL-merged snapshot (plus original `.pb` when synced) + `restore.sh` to Trash first.
- **Same-account execution** — run as the OS account owning T3/agy/Claude data (do **not** use `sudo`); ownership mismatches on T3 state, profile/Claude staging parent, managed directories, or index files refuse writes (exit `2`, not bypassed by `--skip-lsof`; in TUI, a Claude-only mismatch disables only Claude cleanup).
- **Usage stats note** — T3 Code's Antigravity Usage view scans local session `.db` files; cleaning old sessions may reduce historical token and cost totals on the next rescan.

### Restoring a Cleaned Bundle

Move `t3-session-cleaner-YYYY-MM-DD_HHMMSS` out of Trash (macOS Trash or Linux `~/.local/share/Trash/files/`) and run:

```bash
sh ./t3-session-cleaner-YYYY-MM-DD_HHMMSS/restore.sh
```

`restore.sh` is a POSIX `sh` script that moves each session back to its exact original paths and skips an entire UUID group if any target conflicts.

> [!TIP]
> File restoration does not re-insert removed `conversation_summaries.db` rows. If the index was also synced or pruned, quit T3 Code first, `cd` into the chosen `t3-session-cleaner-summaries-backup-*` directory, and run `sh ./restore.sh` to merge missing rows (and backed-up `jetbox_summaries_proto.pb` entries) back without losing newer ones. Index `restore.sh` prefers the Python interpreter that created the backup (such as one passed via `--remote-python`) and falls back to `python3` if that path is no longer executable.

<details>
<summary><strong>Reference: 5 Fail-Closed Safety Invariants &amp; Index Pruning Rules</strong></summary>

1. **Schema contract check** — refuses to run (exit code `2`) if a newer/unknown `statev*.sqlite` exists or any required `orchestration_v2_*` table or column is missing.
2. **Circuit breaker** — aborts (for both file cleanup and index-only pruning) if T3 reports live Antigravity threads and sessions exist on disk, yet zero T3-backed sessions match the active whitelist (`ANTIGRAVITY_CONVERSATION_ID` protects the current session without bypassing the breaker).
3. **Wide whitelist, narrow deletion** — protects active and archived threads, BFS-expanded nested native subagents and `/swarm` workers (from `conversation_summaries.db`, `.system_generated/subagents/*.json`, and `.system_generated/swarm/members.json`), in-flight handoffs/transfers/outbox entries, `ANTIGRAVITY_CONVERSATION_ID`, open file handles (`lsof` on macOS, `/proc` on Linux), and a 24-hour cooldown window (computed from the later of T3 `deleted_at` and file `mtime`). Run under the same OS account (never with `sudo`) and process-visibility scope (PID namespace) as T3/agy; cross-PID-namespace or non-dumpable same-account processes cannot be automatically detected by handle probes. An idle `agy` closes its session files while the session is still open, so superseded and unlinked sessions touched within 24 hours are kept while `agy` is running for that profile or cannot be ruled out (neither `--min-age 0` nor `--skip-lsof` bypasses this); one untouched for longer may still belong to an `agy` left open outside T3.
4. **TOCTOU re-check** — re-verifies T3 state, ownership, category, `mtime`, cooldown, and open handles immediately before touching disk.
5. **Restorable Trash bundle &amp; safe DB syncing**:
   - **Files**: staged and moved as one timestamped bundle into Trash (`/usr/bin/trash` on macOS; private `0700` same-filesystem FreeDesktop Trash v1.0 on Linux, or `gio trash` across filesystems; when `gio` is unavailable or rejects a mount, point `XDG_DATA_HOME` to a private directory on the data filesystem) with `manifest.json` and a non-overwriting UUID-grouped `restore.sh` (auto-rolls back on failure or `Ctrl-C`; preserves the staging bundle with `restore.sh` if rollback cannot complete).
   - **Index safety**: `conversation_summaries.db` and `jetbox_summaries_proto.pb` are mutated per profile only when no `agy` process references the profile (`cmdline` is the primary guard, as idle `agy` may hold no SQLite fds on Linux), no other process holds index handles, `.t3-clean-staging` is clean and inspectable, and `server-owner.sqlite` visibility is verified (when T3 holds `server-owner.sqlite`, the probe must see another process holding it in the same PID namespace; missing `server-owner.sqlite` on Linux also fails closed; `--skip-lsof` skips only session-file handle checks and never bypasses index probes; standalone `agy` started solely via `GEMINI_HOME`/`ANTIGRAVITY_GEMINI_DIR` without profile path in `argv` or open handles is outside `cmdline` detection). CLI mode requires explicit `--prune-summaries`; auto clean follows its **Stale index** setting and only rewrites a profile that had sessions cleaned in that run or has at least 20 stale rows; TUI session cleanups automatically sync only the sessions cleaned in that run for idle profiles (toggleable via `p`; pre-existing stale rows stay for **Prune index**). Before any mutation, the tool verifies the SQLite known-table / no-trigger / no-FK contract and `.pb` wire schema, backs up a consistent WAL-merged snapshot (plus original `.pb` when synced) and a merge-safe `restore.sh` (which still requires T3 completely closed) to Trash, and re-verifies probes, ownership, and staging right before writing.
   - **Concurrent changes and partial writes**: Each profile is rechecked before and after backup. If a selected row no longer qualifies, SQLite detects a concurrent commit (`PRAGMA data_version`), or `.pb` identity/bytes drift right before replacement, pruning aborts for that profile. Replacement `.pb` bytes are staged and `fsync`ed before the final probe and outside the SQLite write lock, then `os.replace` runs immediately before `conn.commit()` under blocked `SIGINT`/`SIGTERM`/`SIGHUP` (a tiny narrow race remains if T3 spawns `agy` between the final probe and replace); if `.pb` updates but SQLite commit fails, re-running cleanup converges deleted/superseded/empty-shell rows automatically (unlinked sessions require restoring from the Trash backup).
   - **Index pruning scope**: a row is pruned only when inactive, unbacked by files on disk, **and** matching at least one of:
     - marked deleted or superseded in T3 (including recursively expanded subagents and `/swarm` workers of deleted or superseded threads);
     - an empty shell row (`step_count = 0` and empty `title`, e.g. `t3-antigravity-setup-*` probe entries);
     - a session successfully cleaned during the current run.

</details>

<details>
<summary><strong>Reference: Remote SSH Transport Details</strong></summary>

- **SSH binary &amp; command limits** — uses the first executable `ssh` on `PATH` (falling back to `/usr/bin/ssh`; shell aliases/functions do not apply) and never disables host-key verification. Only a fixed-size short bootstrap loader is passed to the remote shell while the script body and forwarded arguments stream over the encrypted channel, removing the legacy 120 KiB command-length limit. Targets with `ForceCommand` / `RemoteCommand` overrides or in-band pre-exec stdin prompts (e.g. interactive `read` in `.bashrc`) are unsupported.
- **TTY mirroring &amp; non-PTY interrupts** — allocates a remote PTY (`-t -e none`) via a local raw-mode proxy only when both local `stdin` and `stdout` are TTYs (disabling OpenSSH `~` escapes in PTY mode while forwarding `SIGWINCH` and preserving native `/dev/tty` auth/host-key prompts); otherwise passes `-T` (adding `-o BatchMode=yes` only when `stdin` is not a TTY, so redirecting `stdout` from a terminal still permits SSH auth/host-key prompts, while TTY `stdin` + redirected `stdout` declines interactive confirmation and piped `stdin` + TTY `stdout` disables color). Failures before the remote `GO` commit gate report clearly that no cleanup ran (including `ForceCommand` exiting `0` or `80` without completing handshake); disconnects or interrupts after execution starts report an unknown remote outcome so you can verify with `-n`.
- **Process visibility** — only the short fixed bootstrap loader and `--remote-python` path appear in remote `ps` and shell command logs; the script body and forwarded CLI arguments travel over the encrypted SSH data stream, and "zero remote footprint" applies strictly to remote disk files and config.

</details>

<details>
<summary><strong>Reference: Paths &amp; Exit Codes</strong></summary>

**Paths**

- Managed data roots: `${T3CODE_HOME:-~/.t3}/userdata/providers/antigravity/` (`conversations/`, `brain/`, `annotations/`, `conversation_summaries.db`, `jetbox_summaries_proto.pb`) and the resolved Claude Code directory (`--claude-home` > T3 `settings.json` `homePath` > `CLAUDE_CONFIG_DIR` > `~/.claude`; only T3-created sessions under `projects/`, `session-env/`, `file-history/`)
- Saved preferences: `~/.config/t3-session-cleaner/config.json` (display language auto-detected from system locale on first run, plus local TUI Claude scope — the Claude scope setting is ignored by CLI `--apply` and Auto clean, and remote `--ssh` sessions neither read nor write remote `config.json`)
- Auto clean: `schedule.json` (settings) and `schedule-last.json` (last result — time, status, counts, size — plus the most recent failure's allowlisted diagnostic line: versions, error type, code location, and schema hint, with no paths, titles, or UUIDs; errors also print a `Report code:` line you can copy when reporting an issue) in the same directory; the job lives in `~/Library/LaunchAgents/t3-session-cleaner.auto.plist` (macOS) or `~/.config/systemd/user/t3-session-cleaner-auto.{service,timer}` (Linux)
- Linux Trash directory: `${XDG_DATA_HOME:-~/.local/share}/Trash/` (private `0700` owner-verified same-filesystem atomic move; cross-filesystem uses `gio trash` only, or point `XDG_DATA_HOME` to a private directory on the data filesystem)

**Exit Codes**

| Code | Meaning |
| --- | --- |
| `0` | Success (or user cancelled cleanly) |
| `1` | Runtime error |
| `2` | Fail-closed safety / schema contract violation |
| `130` | Interrupted (`Ctrl-C`) |
| `255` | SSH transport / authentication / PTY failure (`--ssh`) |

</details>

## Development & License

```bash
python3 -m unittest discover -s tests -v
```

All tests run in isolated temporary directories with mock `trash` / `/proc` fixtures and never touch `~/.t3`, `~/.claude`, `~/.config`, or system Trash.

Licensed under the [MIT License](./LICENSE).
