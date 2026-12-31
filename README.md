<div align="center">

# T3 Session Cleaner

**Safely preview, select, and clean orphaned Antigravity, Claude Code, and Pi sessions left behind by T3 Code — locally or over SSH** *(macOS & Linux)*.

[![Release](https://img.shields.io/badge/release-v0.10.0-blue)](https://github.com/Jerry2003sky/t3-session-cleaner/releases)
[![CI](https://github.com/Jerry2003sky/t3-session-cleaner/actions/workflows/ci.yml/badge.svg)](https://github.com/Jerry2003sky/t3-session-cleaner/actions/workflows/ci.yml)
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

Make sure `~/.local/bin` is in your `$PATH`, then run `t3-session-cleaner`. Run `t3-session-cleaner --update` to upgrade to the latest GitHub Release (verifies `SHA256SUMS.txt`), or download a pinned version from [Releases](https://github.com/Jerry2003sky/t3-session-cleaner/releases). On v0.10.0 or older, `--update` rejects newer releases: rerun the install commands above once, and it works again from then on.

## Usage

### Interactive TUI

Run `t3-session-cleaner` in a terminal (at least 74×20; colors adapt to light or dark themes) to toggle providers (**Antigravity**, **Claude Code**, **Pi**), customize each provider's cleanup scope, run **Clean now**, or pick sessions individually:

<p align="center">
  <img src="./assets/tui-select-en.png" alt="t3-session-cleaner per-session selector" width="760" />
</p>

- **Provider rows & Scope Drawer** — `Antigravity` starts enabled by default while `Claude Code` and `Pi` start `Off` (unless a pure-Claude setup is detected); disabled providers skip disk scanning completely. Press `Space` on a provider row to enable/disable it (lazy-scanning on first enable and remembering your last scopes) and `Enter` to open its **Scope Drawer** (clearing all scopes and pressing `Enter` disables the provider; selecting scopes on an `Off` provider enables it directly):
  - **Antigravity**: `Deleted` (>12h cooldown by default, incl. subagents), `Superseded` (rewind/`/clear`/failed-resume segments), `Unlinked` (disk sessions without a T3 thread record), and `Stale index` (pre-existing stale index rows when `agy` is idle).
  - **Claude Code**: `Deleted` (T3-created deleted threads & attempts) and `Superseded forks` (compaction forks of live threads, 12h cooldown by default, fixed 6h guard, K=1 rollback buffer kept).
  - **Pi**: `Deleted` (T3-created deleted `.jsonl` sessions & companion `-blobs/`, 12h cooldown by default, fixed 6h guard). Superseded Pi sessions stay protected as rollback targets.
- **Clean now** — cleans the union of all enabled providers' selected scopes in one pass (including Antigravity stale index rows when `Stale index` is on). TUI toggles and scopes save locally in `config.json` and never affect CLI `--apply`, Auto clean, or `--ssh`; CLI provider flags override only that run.
- **Select manually…** — inspect and pick individual sessions across enabled providers, including cooldown sessions, unlinked Antigravity sessions, or Claude rollback buffers via `b`.

| Key | Action |
| --- | --- |
| `↑` / `↓` or `j` / `k` | Move cursor / scroll (`PgUp` / `PgDn` pages long lists) |
| `Space` | Toggle provider (dashboard) · toggle scope (Scope Drawer) · toggle session (picker) |
| `Enter` | Open Scope Drawer / apply, enable or disable in drawer / confirm / open view (`y` quick-confirms on confirm screen) |
| `a` / `n` / `s` / `b` | Select all deleted (incl. cooldown) / clear / show active / show rollback buffers (picker) |
| `p` | Toggle `conversation_summaries.db` sync for cleaned sessions (confirm / picker, when `agy` is idle) |
| `c` | Turn the cooldown on / off (dashboard; remembered for later TUI runs, except with an explicit `--min-age` or over `--ssh`; CLI and Auto Clean are unaffected) |
| `r` | Rescan enabled providers & running status |
| `l` | Switch English / 中文 live |
| `Esc` / `q` / `Ctrl-C` | Back / quit (backing out of manual confirm keeps your picks) |

### Auto Clean

Open **Auto clean…** from the dashboard, choose a schedule, configure each provider with the same **Scope Drawer**, and turn it on:

- **Schedule** — daily at a fixed time (12:00 by default), or every 1 / 3 / 6 / 12 hours from midnight.
- **Scope** — defaults to Antigravity `Deleted` + `Stale index` with a 12h cooldown (can be ignored; a fixed 6h floor still applies to Claude compaction forks, Pi, and deleted Claude sessions when live probing fails). Enabling Claude or Pi pins its resolved `--claude-home` / `--pi-home` into the scheduled job; busy `agy` profiles defer index pruning to the next run.
- **Same safety checks** — overall check failures abort without writing; single-item failures skip only that item; empty runs never leave an empty Trash bundle. Check `--schedule status` for the last outcome.
- **Trash still needs emptying** — files move to Trash; empty it to reclaim disk space.

```bash
t3-session-cleaner --schedule on       # Turn on with saved settings (defaults on first run)
t3-session-cleaner --schedule status   # Show settings, next run, and last result
t3-session-cleaner --schedule off      # Turn off and keep saved settings
```

Runs via `launchd` (macOS) or a `systemd` user timer (Linux; run `loginctl enable-linger` if you want it active while logged out). For remote servers, install and enable it on the server itself. Turning it off or saving edits mid-run cancels and rolls back on macOS, and lets the current run finish on Linux. Run `--schedule off` before uninstalling.

### CLI Mode

```bash
# Preview
t3-session-cleaner -n                                        # Read-only preview (incl. Claude / Pi hints)
t3-session-cleaner -n -v                                     # Preview including active protected sessions
t3-session-cleaner --disable antigravity --pi deleted -n     # Preview Pi only (skips Antigravity scan)
t3-session-cleaner --enable claude --enable pi -n            # Enable specific providers in CLI / TUI (repeatable)

# Clean (moves to Trash; add -y for non-interactive runs)
t3-session-cleaner --apply                                   # Clean deleted Antigravity sessions (>12h)
t3-session-cleaner --apply --claude forks                    # Also clean old Claude compaction forks
t3-session-cleaner --apply --claude all                      # Also clean deleted Claude chats & compaction forks
t3-session-cleaner --apply --pi deleted                      # Also clean T3-created deleted Pi sessions (>12h)
t3-session-cleaner --apply --min-age 0 --include-superseded  # Deep clean Antigravity via CLI
t3-session-cleaner --apply --prune-summaries                 # Also prune stale index rows (requires agy idle)

# Directory overrides, language & self-update
t3-session-cleaner --claude-home ~/.claude -n                # Override Claude Code data directory
t3-session-cleaner --pi-home ~/.pi/agent -n                  # Override Pi agent data directory
t3-session-cleaner --lang en -n                              # Override display language for one run
t3-session-cleaner --update                                  # Update to latest GitHub Release (SHA-256 verified)
```

Run `t3-session-cleaner --help` for the full list of options.

### Remote Cleanup over SSH

Clean a headless Linux or macOS server without installing anything on the remote host:

```bash
t3-session-cleaner --ssh gpu-box                                 # ~/.ssh/config alias (opens TUI in a TTY)
t3-session-cleaner --ssh user@192.168.1.10 -n                    # Read-only preview (keeps colors & width)
t3-session-cleaner --ssh ssh://user@192.168.1.10:2222 --apply    # Custom SSH port via URI
t3-session-cleaner --ssh gpu-box --t3-home '~/custom-t3' -n      # Quote '~' so it expands on the remote host
t3-session-cleaner --ssh gpu-box --claude-home '~/custom-claude' -n
t3-session-cleaner --ssh gpu-box --pi-home '~/custom-pi-agent' -n
t3-session-cleaner --ssh gpu-box --remote-python /opt/bin/python3 -n
```

- **Zero remote footprint** — streams this script and forwarded arguments into remote memory over a single `ssh` connection (respecting `~/.ssh/config` and `known_hosts`), leaving no files or config on disk.
- **Live remote identity** — always shows the remote `user@hostname` and resolved data root before writing; pass `--t3-home` explicitly for custom `T3CODE_HOME` services.
- **Conservative failure handling** — run as the same OS account and PID namespace as T3/agy; pre-exec failures confirm nothing ran, while mid-run disconnects exit non-zero so you re-check with `-n` instead of retrying blindly.

## Safety & Restore

### Scope at a Glance

| Provider | Managed Paths | Eligible to Clean | Permanently Protected |
| --- | --- | --- | --- |
| **Antigravity** | `conversations/`, `brain/`, `annotations/`, `conversation_summaries.db`, `jetbox_summaries_proto.pb` | Deleted (>12h), Superseded, Unlinked, Stale index | Active/archived threads, subagents & `/swarm`, in-flight tasks, `implicit/` |
| **Claude Code** | T3-created sessions under `projects/`, `session-env/`, `file-history/` | Deleted T3 threads & attempts, Superseded compaction forks (>12h) | Native Claude Code / Desktop sessions, K=1 rollback buffer, active heads & cited files |
| **Pi** | T3-created deleted sessions under `sessions/` (`.jsonl` & `.txt`-only `-blobs/`) | Deleted T3 threads (>12h) | Native Pi CLI sessions, `pi-subagents/`, all superseded Pi rollback targets |

### Core Protections

- **Conservative by default** — protects active/archived threads, nested subagents & `/swarm` workers, in-flight handoffs/transfers/outbox tasks, open handles, and a **12h cooldown** (press `c` or pass `--min-age` to change it). While `agy` is running (or cannot be ruled out), superseded and unlinked Antigravity sessions touched within 12 hours are always kept, even with the cooldown off; Claude compaction forks and deleted Pi sessions always wait at least 6 hours, as do deleted Claude sessions when live probing fails.
- **Fail-closed verification** — refuses to run on unknown T3 schemas (e.g. `statev3.sqlite`), aborts if zero active sessions match (circuit breaker), and re-verifies DB state, ownership, cooldown, and handles right before writing.
- **One-bundle Trash & auto-rollback** — moves cleaned files into a single timestamped folder in system Trash (macOS Trash or Linux `~/.local/share/Trash`) with `manifest.json` and a conflict-safe `restore.sh`; errors or `Ctrl-C` automatically roll back.
- **Safe live-T3 index pruning** — prunes `conversation_summaries.db` and `jetbox_summaries_proto.pb` while T3 Code stays open only when the target profile has no active `agy` process or open index handles (with PID-namespace visibility verified via `server-owner.sqlite`), backing up a WAL-merged snapshot + original `.pb` + `restore.sh` to Trash first.
- **Same-account execution** — run as the OS account owning T3 and provider data (**never `sudo`**); ownership mismatches refuse writes (exit `2`, never bypassed by `--skip-lsof`).
- **Readable titles & usage note** — recovers original titles when T3 scrubs deleted threads to `"Deleted thread"`; note that cleaning old Antigravity `.db` files may reduce historical token/cost totals in T3's Usage view on the next rescan.

### Restoring a Cleaned Bundle

Move `t3-session-cleaner-YYYY-MM-DD_HHMMSS` out of Trash (macOS Trash or Linux `~/.local/share/Trash/files/`) and run:

```bash
sh ./t3-session-cleaner-YYYY-MM-DD_HHMMSS/restore.sh
```

`restore.sh` is a POSIX `sh` script that restores each session to its exact original paths and skips an entire UUID group on any target conflict rather than overwriting.

> [!TIP]
> File restoration does not re-insert removed `conversation_summaries.db` rows. To restore pruned index entries, quit T3 Code completely, `cd` into the chosen `t3-session-cleaner-summaries-backup-*` directory, and run `sh ./restore.sh` to merge missing rows (and backed-up `jetbox_summaries_proto.pb` entries) without losing newer ones. Index `restore.sh` prefers the Python interpreter that created the backup (e.g. `--remote-python`) and falls back to `python3`.

<details>
<summary><strong>Reference: 5 Fail-Closed Safety Invariants &amp; Index Pruning</strong></summary>

1. **Schema contract check** — refuses to run (exit `2`) if a newer/unknown `statev*.sqlite` exists or any required `orchestration_v2_*` table or column is missing.
2. **Circuit breaker** — aborts both file cleanup and index-only pruning if T3 reports live Antigravity threads and sessions exist on disk, yet zero T3-backed sessions match the active whitelist (`ANTIGRAVITY_CONVERSATION_ID` protects the current session without bypassing the breaker).
3. **Wide whitelist, narrow deletion** — protects active/archived threads, BFS-expanded nested native subagents and `/swarm` workers (`conversation_summaries.db`, `.system_generated/subagents/*.json`, `.system_generated/swarm/members.json`), in-flight handoffs/transfers/outbox entries, `ANTIGRAVITY_CONVERSATION_ID`, open file handles (`lsof` on macOS, `/proc` on Linux), and a 12h cooldown (`max(deleted_at, mtime)`).
   - Run under the same OS account and PID namespace as T3/agy; cross-PID-namespace or non-dumpable processes cannot be detected by handle probes.
   - An idle `agy` closes its session files while the session remains open, so superseded and unlinked sessions touched within 12h are always kept while `agy` is running or cannot be ruled out (neither `--min-age 0` nor `--skip-lsof` bypasses this).
4. **TOCTOU re-check** — re-verifies T3 state, ownership, category, `mtime`, cooldown, and open handles immediately before touching disk.
5. **Restorable Trash bundle &amp; safe index syncing**:
   - **Files**: staged and moved as one timestamped bundle into Trash (`/usr/bin/trash` on macOS; private `0700` same-filesystem FreeDesktop Trash v1.0 on Linux, or `gio trash` across filesystems; if `gio` is unavailable or rejects a mount, point `XDG_DATA_HOME` to a private directory on the data filesystem). Preserves the staging bundle with `restore.sh` if rollback cannot complete.
   - **Index gating**: per profile, `conversation_summaries.db` and `jetbox_summaries_proto.pb` are mutated only when no `agy` process references the profile (`cmdline` primary guard), no process holds index handles, `.t3-clean-staging` is clean, and `server-owner.sqlite` PID-namespace visibility passes (missing `server-owner.sqlite` on Linux also fails closed; `--skip-lsof` never bypasses index probes; standalone `agy` launched solely via `GEMINI_HOME`/`ANTIGRAVITY_GEMINI_DIR` without profile path in `argv` or open handles is outside `cmdline` detection).
   - **Trigger rules**: CLI requires explicit `--prune-summaries`; Auto clean follows its `Stale index` setting and rewrites a profile only when it cleaned sessions or has >=20 stale rows; TUI **Clean now** prunes confirmed stale rows alongside cleaned sessions when `Stale index` is on (or syncs only cleaned sessions when `Stale index` is off or via **Select manually…**, toggleable via `p`).
   - **Atomic write &amp; convergence**: verifies SQLite known-table / no-trigger / no-FK contract and `.pb` wire schema, backs up a WAL-merged snapshot + `.pb` + `restore.sh` (requires T3 closed) to Trash, and aborts on concurrent SQLite commits (`PRAGMA data_version`) or `.pb` drift. Replacement `.pb` bytes are staged and `fsync`ed outside the write lock, then `os.replace` runs right before `conn.commit()` under blocked `SIGINT`/`SIGTERM`/`SIGHUP`; if `.pb` updates but SQLite commit fails, re-running converges deleted/superseded/empty-shell rows automatically (unlinked sessions restore from Trash backup).
   - **Prunable index rows**: inactive, unbacked on disk, **and** at least one of:
     - deleted or superseded in T3 (including recursively expanded subagents and `/swarm` workers);
     - empty shell rows (`step_count = 0` and empty `title`, e.g. `t3-antigravity-setup-*`);
     - sessions cleaned during the current run.

</details>

<details>
<summary><strong>Reference: Claude Code &amp; Pi Safety Rules</strong></summary>

**Claude Code**

- **Native session isolation**: requires both T3 DB evidence and pure `t3-code` entrypoint markers; native Claude Code / Desktop sessions are completely ignored, with no unlinked cleanup. Before moving, runs a full-file entrypoint check to skip sessions manually resumed in native Claude Code.
- **Compaction fork classification**: an older session is a superseded fork only when recorded in the same live thread's `run_attempts` **and** continuously reachable via `forkedFrom` from that thread's active head (`forkedFrom` only expands protection, never deletion). `forks` scope never touches deleted Claude threads or their historical attempts (note Claude Code may still expire old sessions under its own retention policy).
- **K=1 rollback buffer &amp; chain guard**: keeps the latest ancestor as a rollback buffer (root files with no `forkedFrom` exempt). Buffers count under **Protected** on the dashboard and `-n`, stay hidden by default in **Select manually…**, and unlock only via `b` with a `Buffer` badge — never cleaned by **Clean now**, CLI, or Auto clean. Deleting a fork/buffer before earlier superseded forks of the same thread is blocked to prevent severing the chain.
- **Companion directories &amp; cooldown**: superseded forks move only `.jsonl` so companion `tool-results` cited by active heads stay intact (those kept directories are not auto-reclaimed later). For deleted Claude threads and attempts, preview sizes are an upper bound — before moving companion directories, all retained `.jsonl` files (including nested `subagents/*.jsonl`) are recursively scanned, keeping any referenced directory or aborting on incomplete scan. Enforces a fixed 6h guard floor on forks (and on `<6h` deleted Claude sessions if live probing fails, even with `--min-age 0`).
- **Multi-directory &amp; ownership**: if T3 configures multiple distinct Claude instance directories, only the first is scanned with a warning; in TUI, a Claude-only ownership mismatch disables only Claude cleanup.

**Pi**

- **Canonical path identity &amp; strict scope**: identifies sessions by canonical file path (not UUID), manages only T3-created deleted sessions (`sessions/<slug>/<TS>_<UUID>.jsonl` and companion `<UUID>-blobs/` containing only `.txt` spill files), and permanently protects native Pi CLI sessions, `pi-subagents/`, and all superseded Pi rollback targets.
- **Turn purity &amp; DB verification**: verifies every bound `provider_sessions` record is stopped and every bound thread is deleted, then reconciles every user turn in the JSONL against T3's `provider_turns` (tail-aligned, zero-tolerance completed intervals) — rejecting imported or natively resumed sessions.
- **Reference closure &amp; runtime guards**: computes a convergent reference closure (`parentSession` + structured `spillPath`) against the complement of the approved deletion set, enforces a fixed 6h floor on `max(deleted_at, mtime, ctime)` (including companion `-blobs/` directory timestamps), and checks active `pi` process working directories.
- **Config fail-closed**: refuses Pi cleanup if T3 or Pi settings configure custom session directories or redacted instance environments (`--pi-home` overrides directory resolution priority only and never bypasses fail-closed guards).

</details>

<details>
<summary><strong>Reference: Remote SSH Transport Details</strong></summary>

- **SSH binary &amp; command limits** — uses the first executable `ssh` on `PATH` (falling back to `/usr/bin/ssh`; shell aliases/functions do not apply) and never disables host-key verification. Only a fixed-size short bootstrap loader is passed on the remote command line while the script body and forwarded arguments stream over the encrypted channel, removing the legacy 120 KiB command-length limit. Targets with `ForceCommand` / `RemoteCommand` overrides or pre-exec interactive stdin prompts (e.g. `read` in `.bashrc`) are unsupported.
- **TTY mirroring &amp; non-PTY interrupts** — allocates a remote PTY (`-t -e none`) via a local raw-mode proxy only when both local `stdin` and `stdout` are TTYs (disabling OpenSSH `~` escapes while forwarding `SIGWINCH` and preserving native `/dev/tty` auth/host-key prompts); otherwise passes `-T` (adding `-o BatchMode=yes` only when `stdin` is not a TTY, so redirecting `stdout` from a terminal still permits SSH auth/host-key prompts, while TTY `stdin` + redirected `stdout` declines interactive confirmation and piped `stdin` + TTY `stdout` disables color). Failures before the remote `GO` commit gate confirm no cleanup ran (including `ForceCommand` exiting `0` or `80` without handshake); disconnects or interrupts after execution starts exit non-zero so you verify with `-n`.
- **Process visibility** — only the short fixed bootstrap loader and `--remote-python` path appear in remote `ps` and shell logs; script body and forwarded arguments travel over the encrypted SSH data stream, and "zero remote footprint" applies strictly to remote disk files and config.

</details>

<details>
<summary><strong>Reference: Paths, Config &amp; Exit Codes</strong></summary>

**Managed &amp; Config Paths**

- **Antigravity**: `${T3CODE_HOME:-~/.t3}/userdata/providers/antigravity/` (`conversations/`, `brain/`, `annotations/`, `conversation_summaries.db`, `jetbox_summaries_proto.pb`)
- **Claude Code**: `--claude-home` > T3 `settings.json` `homePath` > `CLAUDE_CONFIG_DIR` > `~/.claude` (`projects/`, `session-env/`, `file-history/`)
- **Pi**: `--pi-home` > T3 Pi instance config > `PI_CODING_AGENT_DIR` > `~/.pi/agent` (`sessions/`)
- **TUI preferences**: `~/.config/t3-session-cleaner/config.json` (display language auto-detected on first run + local TUI `tui_providers` toggles & scopes; ignored by CLI `--apply` and Auto clean; never read/written over `--ssh`)
- **Auto clean**: `schedule.json` (v2 format; older v0.8.1 binaries fail closed on v2 if downgraded) and `schedule-last.json` (last result + allowlisted diagnostic line with versions, error type, code location, and schema hint — no paths, titles, or UUIDs; errors also print a copyable `Report code:` line) in `~/.config/t3-session-cleaner/`; scheduler files live in `~/Library/LaunchAgents/t3-session-cleaner.auto.plist` (macOS) or `~/.config/systemd/user/t3-session-cleaner-auto.{service,timer}` (Linux)
- **Launch cache**: `${XDG_CACHE_HOME:-~/.cache}/t3-session-cleaner/` (compiled code only, for faster launches; safe to delete, rebuilt automatically; never written over `--ssh`)
- **Linux Trash**: `${XDG_DATA_HOME:-~/.local/share}/Trash/` (private `0700` owner-verified same-filesystem atomic move; cross-filesystem uses `gio trash` only, or point `XDG_DATA_HOME` to a private directory on the data filesystem)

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
python3 tests/run_parallel.py               # Parallel full suite (same runner used by CI)
python3 -m unittest discover -s tests -v    # Serial full suite
```

All tests run in isolated temporary directories with mock `trash` / `/proc` fixtures and never touch `~/.t3`, `~/.claude`, `~/.pi`, `~/.config`, or system Trash.

Licensed under the [MIT License](./LICENSE).
