<div align="center">

# T3 Session Cleaner

**安全预览、交互筛选并清理 T3 Code 残留的 Antigravity、Claude Code 与 Pi 会话数据，支持本机与远程 SSH**（macOS & Linux）。

[![Release](https://img.shields.io/badge/release-v0.9.0-blue)](https://github.com/Jerry2003sky/t3-session-cleaner/releases)
[![CI](https://github.com/Jerry2003sky/t3-session-cleaner/actions/workflows/ci.yml/badge.svg)](https://github.com/Jerry2003sky/t3-session-cleaner/actions/workflows/ci.yml)
[![macOS 15+ & Linux](https://img.shields.io/badge/platform-macOS%2015%2B%20%7C%20Linux-111318)](#快速开始)
[![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-3776AB?logo=python&logoColor=white)](#快速开始)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero-2ea44f)](#快速开始)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](./LICENSE)

[English](./README.md) · [简体中文](./README.zh-CN.md)

<br />

<img src="./assets/tui-zh.png" alt="t3-session-cleaner 交互式 TUI 主面板" width="760" />

</div>

> [!NOTE]
> **非官方社区工具** — 与 T3 Code 及 Google Antigravity 无官方隶属关系。当前基于 T3 Code `statev2.sqlite` 契约验证；若未来出现未知数据库结构（如 `statev3.sqlite`），工具会直接**拒跑保护数据**，绝不猜测误删。

## 快速开始

需 **macOS 15+** 或 **Linux**，以及 **Python 3.8+** — 单文件、零第三方依赖（macOS 调用系统自带 `/usr/bin/trash`、`lsof`、`ps`；Linux 直接使用原生 `/proc` 与 FreeDesktop 废纸篓规范）。

```bash
mkdir -p ~/.local/bin
curl -fsSL https://raw.githubusercontent.com/Jerry2003sky/t3-session-cleaner/main/t3-session-cleaner -o ~/.local/bin/t3-session-cleaner
chmod +x ~/.local/bin/t3-session-cleaner
```

确认 `~/.local/bin` 已在 `$PATH` 中，直接运行 `t3-session-cleaner`。后续运行 `t3-session-cleaner --update` 即可拉取最新 GitHub Release（自动校验 `SHA256SUMS.txt`）；如需下载固定版本，可前往 [Releases](https://github.com/Jerry2003sky/t3-session-cleaner/releases)。

## 使用方法

### 交互式 TUI

在终端直接执行 `t3-session-cleaner` 即可打开多 Provider 并列主面板，按需启停 **Antigravity**、**Claude Code**、**Pi** 并分别配置清理范围，执行统一「清理可清项」或逐条勾选会话（终端窗口至少 74×20，配色自动适应深色或浅色背景）：

<p align="center">
  <img src="./assets/tui-select-zh.png" alt="t3-session-cleaner 自定义会话勾选视图" width="760" />
</p>

- **并列 Provider 行与范围抽屉** — 主面板内每个 Provider 独占一行（首次无保存偏好时默认仅开启 `Antigravity`，`Claude Code` 与 `Pi` 默认关闭，纯 Claude 环境下自动开启 Claude；停用的 Provider 完全跳过磁盘扫描）。光标移至任意 Provider 行按 `Space` 可实时启停（首次启用时按需扫描），按 `Enter` 打开专属**范围抽屉**：
  - **Antigravity**：`已删对话`（超过 24 小时冷静期，含子代理产物）、`旧版会话`（撤回、`/clear`、恢复失败旧段）、`未关联会话`（磁盘上无 T3 线程记录的会话；若 `conversation_summaries.db` 读取失败则暂禁）、`失效索引`（无活跃 `agy` 时清理 `conversation_summaries.db` 与 `jetbox_summaries_proto.pb` 既有失效行）。
  - **Claude Code**：`已删对话`（T3 产生的已删 Claude 线程及其历史 attempt）与 `压缩旧代`（活跃线程后台压缩旧链，固定 24 小时下限，默认保留最近 1 代作回滚缓冲）。
  - **Pi**：`已删对话`（T3 产生的已删 Pi `.jsonl` 会话及伴生 `-blobs/`，固定 24 小时下限）。旧版 Pi 会话作为 T3 回滚目标永久受保护。
- **清理可清项** — 按全部已启用 Provider 的当前范围并集一键执行清理（Antigravity 开启 `失效索引` 时一并清理既有失效索引，或仅清理失效索引）。你的 Provider 启停与范围偏好仅保存在本机 `config.json`（`tui_providers`）供 TUI 记忆，绝不影响 CLI `--apply`、自动清理或远程 `--ssh`；传入 CLI Provider 参数仅覆盖当次会话，不覆写 `config.json`。
- **自定义勾选…** — 跨全部已启用 Provider 逐条挑选会话（可手动选择冷静期内对话、未关联 Antigravity 会话，或按 `b` 展开 Claude 回滚缓冲）。已删 Claude 会话的预览体积为预估上限，最终复检若发现伴生目录仍被其他会话引用会自动保留。

| 按键 | 功能 |
| --- | --- |
| `↑` / `↓` 或 `j` / `k` | 移动光标 / 滚动（长列表可用 `PgUp` / `PgDn` 翻页） |
| `Space` | 启停 Provider（主面板）· 勾选范围（范围抽屉）· 勾选会话（自定义勾选页） |
| `Enter` | 打开 Provider 范围抽屉 / 确认 / 打开视图（确认页可按 `y` 快捷确认） |
| `a` / `n` / `s` / `b` | 全选已删（含冷静期内）/ 清空 / 显示活跃 / 显示回滚缓冲（自定义勾选页） |
| `p` | 开关本次清理的 `conversation_summaries.db` 索引同步（确认页 / 勾选页，需无活跃 `agy`） |
| `r` | 原地重新扫描已启用 Provider 与运行状态 |
| `l` | 实时切换中 / 英文界面 |
| `Esc` / `q` / `Ctrl-C` | 返回 / 退出（从自定义勾选的确认页返回时保留勾选） |

### 自动清理

在主面板打开「自动清理…」，选好时间并通过相同的**范围抽屉**配置各 Provider 范围后开启，之后会在后台按时清理，无需再打开本工具：

- **运行时间** — 每天固定时间（默认 12:00），或从 0 点起每 1 / 3 / 6 / 12 小时一次。
- **清理范围** — **Antigravity**、**Claude Code**、**Pi** 各自独立启停并配置范围（写入 `schedule.json` v2 格式；注意若回退至旧版 v0.8.1，其对 v2 `schedule.json` 会按 Fail-Closed 拒跑）。默认仅开启 Antigravity `已删对话` + `失效索引` 并保留 24 小时冷静期（可选择无视冷静期，但 Claude 压缩旧代与 Pi 固定遵守 24 小时下限）。开启 Claude 或 Pi 时会将解析后的数据目录（`--claude-home` / `--pi-home`）固化到定时任务；对应 Profile 的 `agy` 正在运行时跳过索引清理，留到下次。
- **安全检查不变** — 与手动清理使用同一套保护；整体检查未通过时完全不清理，个别项目未通过时只跳过该项。`--schedule status` 会显示上次结果及原因类别。没有可清理的内容时，不会往废纸篓放空包。
- **仍需自行清空废纸篓** — 文件只是移入废纸篓，清空后才释放空间。

```bash
t3-session-cleaner --schedule on       # 按已保存的设置开启（首次为默认设置）
t3-session-cleaner --schedule status   # 查看设置、下次与上次运行结果
t3-session-cleaner --schedule off      # 关闭并保留设置
```

任务由系统自带的 launchd（macOS）或 systemd 用户定时器（Linux）运行。Linux 退出登录后任务会暂停，如需一直运行，请执行 `loginctl enable-linger`。清理远程服务器时，请在该服务器上安装本工具并开启。清理进行中如果关闭或保存修改，macOS 会中断并还原，Linux 会让这一次跑完。卸载前请先运行 `--schedule off`。

### 命令行模式

```bash
t3-session-cleaner -n                                        # 只读预览（含 Claude / Pi 残留提示）
t3-session-cleaner -n -v                                     # 预览并展开全部活跃保护会话
t3-session-cleaner --apply                                   # 清理超过 24h 冷静期的已删 Antigravity 会话（移入废纸篓）
t3-session-cleaner --apply --claude forks                    # 同时仅清理 Claude 压缩旧代（保留已删 Claude 对话）
t3-session-cleaner --apply --claude all                      # 同时清理 T3 产生的 Claude 已删对话与压缩旧代
t3-session-cleaner --apply --pi deleted                      # 同时清理 T3 产生的已删 Pi 会话（>24h）
t3-session-cleaner --disable antigravity --pi deleted -n     # 预览 Pi（跳过 Antigravity 扫描）
t3-session-cleaner --enable claude --enable pi -n            # 显式启用指定 Provider 参与预览 / TUI（可重复传参）
t3-session-cleaner --apply --min-age 0 --include-superseded  # CLI 彻底清理 Antigravity（含冷静期内与旧版会话）
t3-session-cleaner --apply --prune-summaries                 # 同步清理失效索引（需无活跃 agy 会话）
t3-session-cleaner --claude-home ~/.claude -n                # 显式指定 Claude Code 数据目录
t3-session-cleaner --pi-home ~/.pi/agent -n                  # 显式指定 Pi agent 数据目录
t3-session-cleaner --update                                  # 拉取最新 GitHub Release 并校验 SHA-256
t3-session-cleaner --lang zh -n                              # 单次指定显示语言
```

非交互终端下执行 `--apply` 需显式加 `-y` 跳过确认提示。完整参数可运行 `t3-session-cleaner --help` 查看。

### 远程 SSH 清理

无需在远端服务器安装任何文件，直接从本机通过 SSH 清理无头 Linux / macOS 服务器上的 T3 Code 会话：

```bash
t3-session-cleaner --ssh gpu-box                                 # ~/.ssh/config 别名（TTY 下直接打开 TUI）
t3-session-cleaner --ssh user@192.168.1.10 -n                    # 远端只读预览（TTY 下保留颜色与列宽）
t3-session-cleaner --ssh ssh://user@192.168.1.10:2222 --apply    # 通过 URI 指定端口
t3-session-cleaner --ssh gpu-box --t3-home '~/custom-t3' -n      # 远端 '~' 请加单引号，避免被本机提前展开
t3-session-cleaner --ssh gpu-box --claude-home '~/custom-claude' -n
t3-session-cleaner --ssh gpu-box --pi-home '~/custom-pi-agent' -n
t3-session-cleaner --ssh gpu-box --remote-python /opt/bin/python3 -n
```

- **单连接、远端零残留** — 通过单次 `ssh` 会话将脚本与透传参数流式送入远端内存运行（尊重 `~/.ssh/config` 与 `known_hosts`），不在远端落盘临时文件或写入配置。
- **实时确认远端身份** — 写入前始终展示远端 `user@hostname` 与解析后的数据根目录；若服务端使用自定义 `T3CODE_HOME`，请显式传入 `--t3-home`。
- **保守的异常语义** — 须登录到与 T3/agy 相同的系统账号与 PID namespace；远端执行开始前的故障会明确告知「未执行任何清理」，开始执行后一旦断网或未收到专用完成码，一律非零退出，避免盲目重试（请先用 `-n` 核对）。

## 安全机制与还原

- **最小管理范围** — Antigravity 侧仅管理 `conversations/`、`brain/`、`annotations/` 及（无活跃 `agy` 时）`conversation_summaries.db` 与 `jetbox_summaries_proto.pb`，绝不触碰 `implicit/` 等其他目录；Claude Code 侧仅处理同时具备 T3 数据库证据与纯 `t3-code` 入口标记的会话（`projects/`、`session-env/`、`file-history/`），**完全忽略原生 Claude Code / Desktop 会话**，不做 Claude 未关联清理；**Pi** 侧仅处理 T3 产生的已删会话（`sessions/<slug>/<TS>_<UUID>.jsonl` 及仅含 `.txt` 溢出文件的伴生 `<UUID>-blobs/`），**完全忽略原生 Pi CLI 会话、`pi-subagents` 子代理目录与旧版回滚目标**。
- **Pi Fail-Closed 纯度与回滚保护** — 以规范文件路径（而非 UUID）作为会话主键，校验所有绑定的 `provider_sessions` 均已停止且所有绑定线程均已删除，将 JSONL 内每一条用户轮次与 T3 `provider_turns` 对账（末条对齐、零容差已完成时间区间，拒删导入会话或被原生 `pi` 续聊过的会话），以待删集合补集做收敛引用闭包保护（`parentSession` 与结构化 `spillPath`），对 `max(deleted_at, mtime, ctime)`（含伴生 `-blobs/` 目录自身时间戳）强制执行 24 小时下限并结合活跃 `pi` 进程工作目录检查；若 T3 或 Pi 配置文件中设置了自定义会话目录或脱敏环境变量，一律按 Fail-Closed 拒扫（`--pi-home` 仅覆盖目录解析优先级，绝不绕过上述防线）。
- **Claude 压缩旧链保护** — 仅当旧会话同时被同一活跃线程的 `run_attempts` 记录且沿当前活跃 head 的 `forkedFrom` 连续可达时才视作压缩旧代；`forkedFrom` 只扩大保护集绝不扩大删除集。`forks` 范围仅清理活跃线程的压缩旧代，不触碰已删 Claude 线程及其历史 attempt（注意 Claude Code 自身仍可能按其保留策略清理过旧会话）。默认保留最近 1 代作为回滚缓冲（无父代的 2 代链根文件除外；回滚缓冲在主面板与 `-n` 中归入「受保护」，在「自定义勾选」默认隐藏、仅按专属 `b` 开关后以独立 `缓冲` 徽章展示供手动选择，绝不进「清理可清项」/CLI/自动清理，且禁止在未清理同一对话更早旧代前单独删缓冲以防断链），旧代仅移走 `.jsonl` 而完整保留伴生目录（防破坏活跃会话引用的 `tool-results`；已移走 `.jsonl` 的旧代伴生目录后续不会自动回收），固定保留 24 小时冷却下限（存活探测失败时，24 小时内的已删 Claude 会话同样受此下限保护，即使传 `--min-age 0`）；已删 Claude 线程及其历史 attempt 在移走前会递归扫描全部保留 `.jsonl`（含嵌套 `subagents/*.jsonl`），若伴生目录仍被引用或扫描不完整则自动保留；落盘前全文件校验防止误删被原生 Claude Code 手动恢复接管过的会话。若 T3 配置了多个不同的 Claude 实例目录，当前仅扫描首个目录并给出提示。
- **默认保守保护** — 自动保护活跃/已归档对话、嵌套子代理与 `/swarm` worker、进行中的上下文交接/传输与待执行任务、正在占用的文件，外加默认 **24 小时冷静期**。`agy` 运行时（或无法确认时），24 小时内动过的旧版会话与未关联会话一律保留，即使已选择无视冷静期。
- **保留可读原标题** — 当 T3 将已删对话标题清洗为 `"Deleted thread"` 时，自动回退读取 `nativeMetadata.title` 或 `conversation_summaries.db` 中的原标题，方便清理前核对。
- **单包进废纸篓，一键还原** — 每次清理打包为单个时间戳目录移入系统废纸篓（macOS 废纸篓或 Linux `~/.local/share/Trash`），内置 `manifest.json` 与防冲突 `restore.sh`。
- **支持不退出 T3 安全清索引** — 只要目标 Profile 没有活跃的 `agy` 进程或索引文件占用句柄（并通过 `server-owner.sqlite` 验证同 PID namespace 进程可见性），即使 T3 Code 保持运行（如 Linux 无头常驻服务或正运行其他 agent）也可安全清理 `conversation_summaries.db` 与 `jetbox_summaries_proto.pb`；改库前必先将完整 WAL 合并快照（同步改写时含原 `.pb`）与 `restore.sh` 备份进废纸篓。
- **同账号执行保护** — 须使用实际运行 T3/agy/Claude 的系统账号执行（**切勿使用 `sudo`**）；检测到状态库、暂存父目录、受管理目录或索引文件属主与当前账号不一致时直接拒绝写入（退出码 `2`，`--skip-lsof` 无法绕过；TUI 中仅 Claude 属主异常时只禁用 Claude 清理）。
- **用量统计说明** — T3 Code 的 Antigravity 用量页面从本地会话 `.db` 文件扫描汇总；清理旧会话后，下次扫描可能会减少历史 token 与费用统计。

### 还原已清理会话

从系统废纸篓（macOS 废纸篓或 Linux `~/.local/share/Trash/files/`）中移出 `t3-session-cleaner-YYYY-MM-DD_HHMMSS` 目录，运行：

```bash
sh ./t3-session-cleaner-YYYY-MM-DD_HHMMSS/restore.sh
```

`restore.sh` 为纯 POSIX `sh` 脚本，会按会话 UUID 整组移回原路径，若目标侧存在冲突则整组跳过、绝不覆盖。

> [!TIP]
> 还原会话文件不会自动恢复已从 `conversation_summaries.db` 移除的索引行。如果当时同时清理过索引，请先完全退出 T3 Code，进入选定的 `t3-session-cleaner-summaries-backup-*` 目录后运行 `sh ./restore.sh`，它只会增量补回缺失行（及已备份的 `jetbox_summaries_proto.pb` 条目），不会丢失之后新增的记录。索引 `restore.sh` 会优先使用生成备份时的 Python 解释器（例如通过 `--remote-python` 指定的路径），若该路径已不可执行则自动回退到 `python3`。

<details>
<summary><strong>技术参考：5 条 Fail-Closed 安全不变量与索引清理规则</strong></summary>

1. **数据库契约校验** — 发现未知/新版 `statev*.sqlite` 或缺少核心 `orchestration_v2_*` 表/字段时直接拒绝执行（退出码 `2`）。
2. **安全熔断** — 若 T3 存在活跃 Antigravity 线程且磁盘存在会话，但经 T3 证实的活跃白名单命中数为 0，直接中止防止结构漂移导致误删（`ANTIGRAVITY_CONVERSATION_ID` 仅保护当前会话而不绕过熔断；纯清理索引同样受熔断保护）。
3. **宽白名单 + 窄删除** — 保护活跃及已归档对话、BFS 递归展开的嵌套子代理与 `/swarm` worker（综合 `conversation_summaries.db`、`.system_generated/subagents/*.json` 与 `.system_generated/swarm/members.json`）、未结束的 handoff/transfer/outbox、`ANTIGRAVITY_CONVERSATION_ID`、文件占用句柄（macOS 用 `lsof`，Linux 用 `/proc`）与默认 24 小时冷静期（取 T3 `deleted_at` 与文件 `mtime` 中较晚者）。清理器须与 T3/agy 运行在同一系统账号（勿用 `sudo`）及同一进程可见环境（PID namespace）下；跨 PID namespace 或同账号不可 dump 的进程无法由句柄探测自动发现。空闲的 `agy` 会关闭会话文件，但会话仍处于打开状态，因此对应 Profile 的 `agy` 正在运行或无法确认时，24 小时内动过的旧版会话与未关联会话会保留（`--min-age 0` 与 `--skip-lsof` 均不能绕过）；超过 24 小时未动的，仍可能属于在 T3 之外打开着的 `agy`。
4. **动手前实时复检** — 落盘前重新核对 T3 状态、目录属主、类别变化、文件 `mtime`、冷静期与文件占用，避免竞争条件（TOCTOU）。
5. **单包废纸篓与安全索引同步**：
   - **文件清理**：打包成单个带时间戳目录移入废纸篓（macOS 经 `/usr/bin/trash`；Linux 同分区使用归属当前用户的私有 `0700` FreeDesktop Trash v1.0 目录原子落盘，跨分区仅用 `gio trash`；无 `gio` 或挂载点拒收时可将 `XDG_DATA_HOME` 指到数据所在分区的私有目录），内含 `manifest.json` 与按 UUID 整组防冲突的 `restore.sh`（失败或按 `Ctrl-C` 中断时自动回滚；回滚未能完成时保留暂存目录与 `restore.sh`，绝不删原件）。
   - **索引保护**：逐 Profile 判定，仅当目标 Profile 无 `agy` 进程引用（以 `cmdline` 为主防线，因 Linux 上空闲 `agy` 可能不持有 SQLite fd）、无其他进程打开索引句柄、`.t3-clean-staging` 干净且可检查，且通过 `server-owner.sqlite` 进程可见性证明时才允许修改 `conversation_summaries.db` 与 `jetbox_summaries_proto.pb`（若 T3 锁定了 `server-owner.sqlite`，探测必须能在同 PID namespace 中看到其持有者；Linux 缺少 `server-owner.sqlite` 时仍按 Fail-Closed 拒改；`--skip-lsof` 仅跳过会话文件句柄检查，永不绕过索引探测；仅通过 `GEMINI_HOME`/`ANTIGRAVITY_GEMINI_DIR` 环境变量手动启动且无打开句柄的独立 `agy` 不在 `cmdline` 检测范围内）。CLI 模式需显式传入 `--prune-summaries`；自动清理按其「失效索引」设置执行，且仅在该 Profile 本次清理了会话或失效行达到 20 条时才改写；TUI 中，当 Antigravity 的「失效索引」范围开启时，「清理可清项」会连同本次清理一并移除确认页锁定的既有失效索引（关闭该范围或走「自定义勾选…」时仅同步本次清理对应行，可按 `p` 开关）。改写前校验 SQLite 已知表/无触发器/无外键契约与 `.pb` wire 结构，将完整 WAL 合并备份（同步改写时含原 `.pb`）与增量 `restore.sh`（还原脚本仍要求完全退出 T3）送入废纸篓，并在写入前复查全部探测、属主与暂存目录。
   - **并发变化与部分写入**：逐个 Profile 在备份前后复检；候选失效、SQLite 检测到并发提交（`PRAGMA data_version`）或替换前 `.pb` 身份/字节变化均立即中止。新 `.pb` 临时文件先在最终复检前、写锁外落盘并 `fsync`，随后在屏蔽 `SIGINT`/`SIGTERM`/`SIGHUP` 的临界区内先 `os.replace` 替换 `.pb` 再执行 `conn.commit()`（最终复检至替换间存在极窄理论窗口）；若 `.pb` 已更新而 SQLite 提交失败，已删/旧版/空壳行重新运行清理即可自动收敛，其他情况（如未关联会话）可通过废纸篓备份还原。
   - **索引清理条件**：仅清理不活跃、磁盘无对应文件、**且**满足以下之一的索引行：
     - T3 中标记为已删或旧版会话（含已删与旧版会话递归展开的子代理与 `/swarm` worker）；
     - 空壳行（`step_count = 0` 且 `title` 为空，例如 T3 探测产生的 `t3-antigravity-setup-*` 记录）；
     - 本次运行刚成功清理的会话。

</details>

<details>
<summary><strong>技术参考：远程 SSH 传输细节</strong></summary>

- **SSH 路径与服务端限制** — 优先调用当前进程 `PATH` 中首个可执行 `ssh`（找不到时回退 `/usr/bin/ssh`，不适用交互式 shell 的 alias/函数），绝不关闭主机指纹校验。远端命令行仅传递固定大小的短引导器，脚本正文与透传参数改走加密通道流式送达，不再受旧版 120 KiB 命令长度限制。不支持 `ForceCommand` / `RemoteCommand` 冲突目标，也不支持远端 `.bashrc` 调用 `read` 等会话内前置交互。
- **双 TTY 镜像与非 PTY 中断** — 仅当本机 `stdin` 和 `stdout` 同为 TTY 时申请远端 PTY（`-t -e none`，通过本地代理转发终端数据与 `SIGWINCH`、禁用 OpenSSH `~` 转义序列，同时保留原生 `/dev/tty` 认证与主机指纹确认）；否则传 `-T`（且仅在 `stdin` 非 TTY 时加 `-o BatchMode=yes`，因此终端重定向 `stdout` 仍可完成 SSH 认证与指纹确认；同时「终端 `stdin` + 重定向 `stdout`」拒绝交互确认，「管道 `stdin` + 终端 `stdout`」关闭颜色）。远端 `GO` 提交闸门前的故障明确提示「未执行任何清理」（包含 `ForceCommand` 未经握手直接退出 `0` 或 `80`）；执行开始后断连或中断按「远端结果未知」非零退出并提示先用 `-n` 核对。
- **进程可见性口径** — 远端 `ps` 与 shell 命令日志仅可见固定短引导器与 `--remote-python` 路径，脚本正文与透传 CLI 参数均经加密 SSH 数据流传输；「远端零残留」严格指远端磁盘零投递临时文件与零配置写入。

</details>

<details>
<summary><strong>技术参考：相关路径与退出码</strong></summary>

**相关路径**

- 管理数据目录：`${T3CODE_HOME:-~/.t3}/userdata/providers/antigravity/`（仅限 `conversations/`、`brain/`、`annotations/`、`conversation_summaries.db`、`jetbox_summaries_proto.pb`）、解析后的 Claude Code 目录（优先级 `--claude-home` > T3 `settings.json` `homePath` > `CLAUDE_CONFIG_DIR` > `~/.claude`；仅限 `projects/`、`session-env/`、`file-history/` 中 T3 产生的会话）以及解析后的 Pi agent 目录（优先级 `--pi-home` > T3 Pi 实例配置 > `PI_CODING_AGENT_DIR` > `~/.pi/agent`；仅限 `sessions/` 中 T3 产生的已删会话）
- 偏好配置：`~/.config/t3-session-cleaner/config.json`（显示语言首次按系统 locale 自动判断，另保存本机 TUI 的 `tui_providers` 启停与范围偏好——不供 CLI `--apply` 与自动清理读取，`--ssh` 远端不读写该文件）
- 自动清理：同目录下的 `schedule.json`（设置）与 `schedule-last.json`（上次结果：时间、状态、数量与大小，以及最近一次故障的白名单诊断行：版本、异常类型、代码位置与表列提示，不含路径、标题与 UUID；出错时也会打印一行「报障请复制」，可直接复制反馈）；任务文件为 `~/Library/LaunchAgents/t3-session-cleaner.auto.plist`（macOS）或 `~/.config/systemd/user/t3-session-cleaner-auto.{service,timer}`（Linux）
- Linux 废纸篓目录：`${XDG_DATA_HOME:-~/.local/share}/Trash/`（同分区校验属主与私有 `0700` 权限后原子移动；跨分区仅用 `gio trash`，或将 `XDG_DATA_HOME` 指到数据所在分区的私有目录）

**退出码**

| 退出码 | 含义 |
| --- | --- |
| `0` | 执行成功（或用户主动取消） |
| `1` | 运行时错误 |
| `2` | Fail-closed 安全/结构契约校验拦截 |
| `130` | 用户中断（`Ctrl-C`） |
| `255` | SSH 连接、认证或 PTY 分配失败（`--ssh`） |

</details>

## 开发与许可

```bash
python3 tests/run_parallel.py               # 并行全测（与 CI 使用同一运行器）
python3 -m unittest discover -s tests -v    # 串行全测
```

全部测试在隔离临时目录中运行，使用模拟 `trash` / `/proc` 夹具，不会触碰真实 `~/.t3`、`~/.claude`、`~/.pi`、`~/.config` 或系统废纸篓。

基于 [MIT 协议](./LICENSE) 开源。
