<div align="center">

# T3 Session Cleaner

**安全预览、交互筛选并清理 T3 Code 残留的 Antigravity、Claude Code 与 Pi 会话数据，支持本机与远程 SSH**（macOS & Linux）。

[![Release](https://img.shields.io/badge/release-v0.10.1-blue)](https://github.com/Jerry2003sky/t3-session-cleaner/releases)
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

确认 `~/.local/bin` 已在 `$PATH` 中，直接运行 `t3-session-cleaner`。后续运行 `t3-session-cleaner --update` 即可拉取最新 GitHub Release（自动校验 `SHA256SUMS.txt`）；如需下载固定版本，可前往 [Releases](https://github.com/Jerry2003sky/t3-session-cleaner/releases)。v0.10.0 及更早版本的 `--update` 会拒绝之后的新版：请重新执行一次上面的安装命令，此后即可正常更新。

## 使用方法

### 交互式 TUI

在终端执行 `t3-session-cleaner`（窗口至少 74×20，配色自动适应深色或浅色背景）即可打开多 Provider 并列主面板，按需启停 **Antigravity**、**Claude Code**、**Pi**、配置各自范围、执行「立即清理」或逐条勾选：

<p align="center">
  <img src="./assets/tui-select-zh.png" alt="t3-session-cleaner 自定义会话勾选视图" width="760" />
</p>

- **并列 Provider 行与范围抽屉** — 首次默认开启 `Antigravity`，`Claude Code` 与 `Pi` 默认关闭（纯 Claude 环境自动开启 Claude）；停用的 Provider 完全跳过扫盘。光标移至 Provider 行按 `Space` 实时启停（首次启用时按需扫描，再次启用时恢复上次范围），按 `Enter` 打开专属**范围抽屉**（取消全部勾选后按 `Enter` 将直接停用该 Provider；在未启用项内勾选范围并按 `Enter` 可直接启用）：
  - **Antigravity**：`已删对话`（默认 >12h 冷静期，含子代理）、`遗留会话`（撤回、`/clear`、恢复失败旧段）、`未关联`（磁盘上无 T3 线程记录的会话）、`失效索引`（无活跃 `agy` 时清理既有失效索引行）。
  - **Claude Code**：`已删对话`（T3 产生的已删线程及历史 attempt）、`遗留会话`（活跃线程压缩后留下的旧会话，默认 12h 冷静期，固定 6h 下限，留 K=1 回滚缓冲）。
  - **Pi**：`已删对话`（T3 产生的已删 `.jsonl` 会话及伴生 `-blobs/`，默认 12h 冷静期，固定 6h 下限）。被替换的 Pi 会话作为回滚目标永久受保护。
- **立即清理** — 按全部已启用 Provider 当前范围并集一键清理（Antigravity 开启 `失效索引` 时一并清理既有失效索引）。TUI 启停与范围偏好仅保存在本机 `config.json`，不影响 CLI `--apply`、自动清理或 `--ssh`；命令行传入 Provider 参数仅当次覆盖。
- **自定义勾选…** — 跨全部已启用 Provider 逐条挑会话，支持手动勾选冷静期内会话、未关联 Antigravity 会话，或按 `b` 展开 Claude 回滚缓冲。

| 按键 | 功能 |
| --- | --- |
| `↑` / `↓` 或 `j` / `k` | 移动光标 / 滚动（长列表可用 `PgUp` / `PgDn` 翻页） |
| `Space` | 启停 Provider（主面板）· 勾选范围（范围抽屉）· 勾选会话（勾选页） |
| `Enter` | 打开范围抽屉 / 抽屉内应用、启用或停用 / 确认 / 打开视图（确认页可按 `y` 快捷确认） |
| `a` / `n` / `s` / `b` | 全选已删（含冷静期内）/ 清空 / 显示活跃 / 显示回滚缓冲（勾选页） |
| `p` | 开关本次清理的 `conversation_summaries.db` 索引同步（确认页 / 勾选页，需无活跃 `agy`） |
| `c` | 开关冷静期（主面板；下次打开 TUI 仍保留，但显式传 `--min-age` 或 `--ssh` 时仅本次生效；不影响 CLI 与自动清理） |
| `r` | 原地重新扫描已启用 Provider 与运行状态 |
| `l` | 实时切换中 / 英文界面 |
| `Esc` / `q` / `Ctrl-C` | 返回 / 退出（从自定义勾选的确认页返回时保留勾选） |

### 自动清理

在主面板打开「自动清理…」，选好运行周期并通过相同的**范围抽屉**配置各 Provider 后开启即可后台按时运行：

- **运行时间** — 每天固定时间（默认 12:00），或从 0 点起每 1 / 3 / 6 / 12 小时一次。
- **清理范围** — 默认仅开启 Antigravity `已删对话` + `失效索引` 与 12 小时冷静期（可选无视，Claude 遗留会话、Pi，以及存活探测失败时的 Claude 已删会话仍固定遵守 6 小时下限）。开启 Claude 或 Pi 时会将解析后的 `--claude-home` / `--pi-home` 固化到定时任务；`agy` 正在运行的 Profile 会将索引清理延后到下次。
- **安全检查不变** — 整体检查未通过时完全不写入，单项失败只跳过该项，无可清项时不往废纸篓放空包；可用 `--schedule status` 查看上次结果。
- **仍需自行清空废纸篓** — 文件仅移入废纸篓，清空后才释放空间。

```bash
t3-session-cleaner --schedule on       # 按已保存设置开启（首次使用默认设置）
t3-session-cleaner --schedule status   # 查看设置、下次与上次运行结果
t3-session-cleaner --schedule off      # 关闭并保留设置
```

任务由系统自带的 `launchd`（macOS）或 `systemd` 用户定时器（Linux；如需退出登录后继续运行，请执行 `loginctl enable-linger`）驱动。远程服务器请在服务端安装并开启。清理进行中关闭或保存修改时，macOS 会中断并回滚，Linux 会让当次跑完。卸载前请先运行 `--schedule off`。

### 命令行模式

```bash
# 预览
t3-session-cleaner -n                                        # 只读预览（含 Claude / Pi 残留提示）
t3-session-cleaner -n -v                                     # 预览并展开全部活跃保护会话
t3-session-cleaner --disable antigravity --pi deleted -n     # 仅预览 Pi（跳过 Antigravity 扫描）
t3-session-cleaner --enable claude --enable pi -n            # 显式启用指定 Provider 参与预览 / TUI（可重复传参）

# 清理（移入废纸篓；非交互终端加 -y 跳过确认）
t3-session-cleaner --apply                                   # 清理超过 12h 冷静期的已删 Antigravity 会话
t3-session-cleaner --apply --claude forks                    # 同时仅清理 Claude 遗留会话
t3-session-cleaner --apply --claude all                      # 同时清理已删 Claude 对话与遗留会话
t3-session-cleaner --apply --pi deleted                      # 同时清理 T3 产生的已删 Pi 会话（>12h）
t3-session-cleaner --apply --min-age 0 --include-superseded  # CLI 彻底清理 Antigravity（含冷静期内与遗留会话）
t3-session-cleaner --apply --prune-summaries                 # 同步清理失效索引（需无活跃 agy）

# 目录覆盖、语言与自更新
t3-session-cleaner --claude-home ~/.claude -n                # 显式指定 Claude Code 数据目录
t3-session-cleaner --pi-home ~/.pi/agent -n                  # 显式指定 Pi agent 数据目录
t3-session-cleaner --lang zh -n                              # 单次指定显示语言
t3-session-cleaner --update                                  # 拉取最新 GitHub Release 并校验 SHA-256
```

完整参数可运行 `t3-session-cleaner --help` 查看。

### 远程 SSH 清理

无需在远端服务器安装任何文件，直接从本机通过 SSH 清理无头 Linux / macOS 服务器上的 T3 Code 会话：

```bash
t3-session-cleaner --ssh gpu-box                                 # ~/.ssh/config 别名（TTY 下直接打开 TUI）
t3-session-cleaner --ssh user@192.168.1.10 -n                    # 远端只读预览（TTY 下保留颜色与列宽）
t3-session-cleaner --ssh ssh://user@192.168.1.10:2222 --apply    # 通过 URI 指定端口
t3-session-cleaner --ssh gpu-box --t3-home '~/custom-t3' -n      # 远端 '~' 请加单引号，避免本机提前展开
t3-session-cleaner --ssh gpu-box --claude-home '~/custom-claude' -n
t3-session-cleaner --ssh gpu-box --pi-home '~/custom-pi-agent' -n
t3-session-cleaner --ssh gpu-box --remote-python /opt/bin/python3 -n
```

- **单连接、远端零残留** — 通过单次 `ssh` 会话将脚本与透传参数流式送入远端内存运行（尊重 `~/.ssh/config` 与 `known_hosts`），不在远端落盘文件或写入配置。
- **实时确认远端身份** — 写入前始终展示远端 `user@hostname` 与解析后的数据根目录；自定义 `T3CODE_HOME` 服务请显式传 `--t3-home`。
- **保守的异常语义** — 须登录与 T3/agy 相同的系统账号与 PID namespace；执行开始前的故障会明确告知未做任何清理，开始后断连一律非零退出，避免盲目重试（请先用 `-n` 核对）。

## 安全机制与还原

### 清理范围一览

| Provider | 管理路径 | 允许清理 | 永久保护 |
| --- | --- | --- | --- |
| **Antigravity** | `conversations/`、`brain/`、`annotations/`、`conversation_summaries.db`、`jetbox_summaries_proto.pb` | 已删（>12h）、遗留、未关联、失效索引 | 活跃/归档对话、子代理与 `/swarm`、进行中任务、`implicit/` |
| **Claude Code** | `projects/`、`session-env/`、`file-history/` 中 T3 产生的会话 | 已删 T3 线程与历史 attempt、遗留会话（>12h） | 原生 Claude Code / Desktop 会话、K=1 回滚缓冲、活跃链与被引文件 |
| **Pi** | `sessions/` 中 T3 产生的已删会话（`.jsonl` 与纯 `.txt` `-blobs/`） | 已删 T3 线程（>12h） | 原生 Pi CLI 会话、`pi-subagents/`、全部 Pi 回滚目标 |

### 核心安全保障

- **默认保守保护** — 自动保护活跃/归档对话、嵌套子代理与 `/swarm` worker、进行中的 handoff/transfer/outbox 任务、打开文件句柄及 **12 小时冷静期**（可按 `c` 开关或用 `--min-age` 调整）。`agy` 运行中（或无法确认）时，12 小时内动过的遗留与未关联 Antigravity 会话一律保留，即使已关闭冷静期；Claude 遗留会话与 Pi 已删会话始终至少等待 6 小时，存活探测失败时的 Claude 已删会话同样如此。
- **Fail-Closed 契约与复检** — 遇到未知数据库结构（如 `statev3.sqlite`）直接拒跑，活跃白名单 0 命中时触发熔断，且动手前实时复查数据库状态、属主、冷静期与占用句柄。
- **单包进废纸篓，失败自动回滚** — 每次清理打包为单个时间戳目录移入系统废纸篓（macOS 废纸篓或 Linux `~/.local/share/Trash`），内含 `manifest.json` 与防冲突 `restore.sh`；出错或按 `Ctrl-C` 自动回滚。
- **支持不退出 T3 安全清索引** — 仅当目标 Profile 无活跃 `agy` 进程或索引文件句柄（且通过 `server-owner.sqlite` 验证同 PID namespace 进程可见性）时才改写 `conversation_summaries.db` 与 `jetbox_summaries_proto.pb`，改库前必先将完整 WAL 合并快照（含原 `.pb`）与 `restore.sh` 备份进废纸篓。
- **同账号执行保护** — 须使用拥有 T3 及各 Provider 数据的系统账号运行（**切勿使用 `sudo`**）；检测到属主不一致时拒绝写入（退出码 `2`，`--skip-lsof` 无法绕过）。
- **原标题恢复与用量提示** — 当 T3 将已删对话标题清洗为 `"Deleted thread"` 时自动恢复原标题；清理旧 Antigravity `.db` 文件后，下次扫描可能会减少 T3 用量页的历史 token 与费用统计。

### 还原已清理会话

从系统废纸篓（macOS 废纸篓或 Linux `~/.local/share/Trash/files/`）移出 `t3-session-cleaner-YYYY-MM-DD_HHMMSS` 目录，运行：

```bash
sh ./t3-session-cleaner-YYYY-MM-DD_HHMMSS/restore.sh
```

`restore.sh` 为纯 POSIX `sh` 脚本，按会话 UUID 整组移回原路径，遇目标冲突则整组跳过、绝不覆盖。

> [!TIP]
> 还原会话文件不会自动补回已移除的 `conversation_summaries.db` 索引行。如需恢复索引，请先完全退出 T3 Code，进入选定的 `t3-session-cleaner-summaries-backup-*` 目录后运行 `sh ./restore.sh`，即可增量补回缺失行（及已备份的 `jetbox_summaries_proto.pb` 条目）而不丢失之后新增的记录。索引 `restore.sh` 会优先使用生成备份时的 Python 解释器（如 `--remote-python`），不可执行时自动回退到 `python3`。

<details>
<summary><strong>技术参考：5 条 Fail-Closed 安全不变量与索引清理规则</strong></summary>

1. **数据库契约校验** — 发现未知/新版 `statev*.sqlite` 或缺少核心 `orchestration_v2_*` 表/字段时直接拒跑（退出码 `2`）。
2. **安全熔断** — 若 T3 存在活跃 Antigravity 线程且磁盘存在会话，但经 T3 证实的活跃白名单命中数为 0，直接中止文件清理与纯索引清理（`ANTIGRAVITY_CONVERSATION_ID` 仅保护当前会话而不绕过熔断）。
3. **宽白名单 + 窄删除** — 保护活跃及归档对话、BFS 递归展开的嵌套子代理与 `/swarm` worker（综合 `conversation_summaries.db`、`.system_generated/subagents/*.json` 与 `.system_generated/swarm/members.json`）、未结束的 handoff/transfer/outbox、`ANTIGRAVITY_CONVERSATION_ID`、文件占用句柄（macOS 用 `lsof`，Linux 用 `/proc`）与 12 小时冷静期（`max(deleted_at, mtime)`）。
   - 须与 T3/agy 运行在同一系统账号与同一 PID namespace 下；跨 PID namespace 或同账号不可 dump 进程无法由句柄探测自动发现。
   - 空闲 `agy` 会关闭打开着的会话文件，因此对应 Profile 的 `agy` 运行中或无法确认时，12 小时内动过的遗留与未关联会话一律保留（`--min-age 0` 与 `--skip-lsof` 均不能绕过）。
4. **动手前实时复检** — 落盘前重新核对 T3 状态、目录属主、类别、文件 `mtime`、冷静期与文件占用（防 TOCTOU）。
5. **单包废纸篓与安全索引同步**：
   - **文件清理**：打包为单个带时间戳目录移入废纸篓（macOS 经 `/usr/bin/trash`；Linux 同分区使用归属当前用户的私有 `0700` FreeDesktop Trash v1.0 目录原子落盘，跨分区仅用 `gio trash`；无 `gio` 或挂载点拒收时可将 `XDG_DATA_HOME` 指到数据所在分区的私有目录）；回滚未能完成时保留暂存目录与 `restore.sh`，绝不删原件。
   - **索引准入**：逐 Profile 判定，仅当目标 Profile 无 `agy` 进程引用（`cmdline` 主防线）、无其他进程持有索引句柄、`.t3-clean-staging` 干净，且通过 `server-owner.sqlite` PID namespace 可见性证明时才改写（Linux 缺少 `server-owner.sqlite` 仍按 Fail-Closed 拒改；`--skip-lsof` 永不绕过索引探测；仅通过 `GEMINI_HOME`/`ANTIGRAVITY_GEMINI_DIR` 启动且无打开句柄的独立 `agy` 不在 `cmdline` 检测范围内）。
   - **触发口径**：CLI 须显式传 `--prune-summaries`；自动清理按其「失效索引」设置执行，且仅在该 Profile 本次清理了会话或失效行达 20 条时改写；TUI「立即清理」在 Antigravity 开启 `失效索引` 时一并移除确认页锁定的既有失效行（关闭该范围或走「自定义勾选…」时仅同步本次清理行，可按 `p` 开关）。
   - **原子写入与收敛**：改写前校验 SQLite 已知表/无触发器/无外键契约与 `.pb` wire 结构，将 WAL 合并快照 + 原 `.pb` + `restore.sh`（还原需退出 T3）备份进废纸篓；遇并发提交（`PRAGMA data_version`）或 `.pb` 漂移立即中止。新 `.pb` 临时文件先在写锁外落盘并 `fsync`，再于屏蔽 `SIGINT`/`SIGTERM`/`SIGHUP` 内先 `os.replace` 后 `conn.commit()`；若 `.pb` 已更新而 SQLite 提交失败，重跑清理可自动收敛已删/遗留/空壳行（未关联会话可由废纸篓备份还原）。
   - **可清索引行**：不活跃、磁盘无对应文件、**且**满足以下之一：
     - T3 标记为已删或遗留会话（含递归展开的子代理与 `/swarm` worker）；
     - 空壳行（`step_count = 0` 且 `title` 为空，如 `t3-antigravity-setup-*`）；
     - 本次运行成功清理的会话。

</details>

<details>
<summary><strong>技术参考：Claude Code 与 Pi 专项安全规则</strong></summary>

**Claude Code**

- **原生会话隔离**：仅处理同时具备 T3 数据库证据与纯 `t3-code` 入口标记的会话，完全忽略原生 Claude Code / Desktop 会话且不做未关联清理；落盘前全文件校验入口标记，避免误删被原生 Claude Code 手动恢复接管过的会话。
- **遗留会话判定**：仅当旧会话同时被同一活跃线程的 `run_attempts` 记录、且沿当前活跃 head 的 `forkedFrom` 连续可达时才视作遗留会话（`forkedFrom` 只扩大保护集，绝不扩大删除集）。`forks` 范围不触碰已删 Claude 线程及其历史 attempt（注意 Claude Code 自身仍可能按其保留策略过期旧会话）。
- **K=1 回滚缓冲与防断链**：默认保留最近 1 代作回滚缓冲（无父代的 2 代链根文件除外）。回滚缓冲在主面板与 `-n` 归入「受保护」，在「自定义勾选」默认隐藏、仅按 `b` 展开并以 `缓冲` 徽章展示，绝不进「立即清理」/CLI/自动清理；禁止在未清同一对话更早遗留会话前单独删缓冲以防断链。
- **伴生目录与冷却下限**：遗留会话仅移走 `.jsonl` 而保留伴生目录（防破坏活跃会话引用的 `tool-results`，已留伴生目录后续不自动回收）。已删 Claude 线程的预览体积为预估上限——移走伴生目录前会递归扫描全部保留 `.jsonl`（含嵌套 `subagents/*.jsonl`），发现引用或扫描不完整即保留。遗留会话固定遵守 6 小时冷却下限（存活探测失败时，6 小时内的已删 Claude 会话同样受此下限保护，即使传 `--min-age 0`）。
- **多目录与属主**：T3 配置多个不同 Claude 实例目录时仅扫描首个并提示；TUI 中仅 Claude 属主异常时只禁用 Claude 清理。

**Pi**

- **规范路径主键与窄范围**：以规范文件路径（而非 UUID）作为主键，仅处理 T3 产生的已删会话（`sessions/<slug>/<TS>_<UUID>.jsonl` 及仅含 `.txt` 溢出文件的伴生 `<UUID>-blobs/`），永久保护原生 Pi CLI 会话、`pi-subagents/` 子代理目录与全部 Pi 回滚目标。
- **轮次纯度与数据库核验**：校验所有绑定的 `provider_sessions` 均已停止且所有绑定线程均已删除，并将 JSONL 内每一条用户轮次与 T3 `provider_turns` 对账（末条对齐、零容差已完成时间区间），拒删导入会话或被原生 `pi` 续聊过的会话。
- **引用闭包与运行态防护**：对待删集合补集做收敛引用闭包保护（`parentSession` 与结构化 `spillPath`），对 `max(deleted_at, mtime, ctime)`（含伴生 `-blobs/` 目录自身时间戳）强制执行 6 小时下限，并检查活跃 `pi` 进程工作目录。
- **配置 Fail-Closed**：若 T3 或 Pi 配置文件设置了自定义会话目录或脱敏环境变量，直接拒扫 Pi（`--pi-home` 仅覆盖目录解析优先级，绝不绕过上述防线）。

</details>

<details>
<summary><strong>技术参考：远程 SSH 传输细节</strong></summary>

- **SSH 路径与服务端限制** — 优先调用 `PATH` 中首个可执行 `ssh`（回退 `/usr/bin/ssh`，不适用交互式 shell 的 alias/函数），绝不关闭主机指纹校验。远端命令行仅传固定大小的短引导器，脚本正文与透传参数经加密通道流式送达，移除旧版 120 KiB 长度限制。不支持 `ForceCommand` / `RemoteCommand` 冲突目标或远端 `.bashrc` 调用 `read` 等前置交互。
- **双 TTY 镜像与非 PTY 中断** — 仅当本机 `stdin` 与 `stdout` 同为 TTY 时申请远端 PTY（`-t -e none`，经本地代理转发终端数据与 `SIGWINCH`、禁用 OpenSSH `~` 转义，保留原生 `/dev/tty` 认证与主机指纹确认）；否则传 `-T`（且仅在 `stdin` 非 TTY 时加 `-o BatchMode=yes`，使终端重定向 `stdout` 仍可完成 SSH 认证，而「终端 `stdin` + 重定向 `stdout`」拒绝交互确认、「管道 `stdin` + 终端 `stdout`」关闭颜色）。远端 `GO` 提交闸门前的故障明确告知未执行清理（含 `ForceCommand` 未经握手退出 `0` 或 `80`）；执行开始后断连或中断一律非零退出并提示先用 `-n` 核对。
- **进程可见性口径** — 远端 `ps` 与 shell 命令日志仅可见固定短引导器与 `--remote-python` 路径，脚本正文与透传 CLI 参数均走加密 SSH 数据流；「远端零残留」严格指远端磁盘零投递临时文件与零配置写入。

</details>

<details>
<summary><strong>技术参考：相关路径、配置与退出码</strong></summary>

**管理与配置路径**

- **Antigravity**：`${T3CODE_HOME:-~/.t3}/userdata/providers/antigravity/`（`conversations/`、`brain/`、`annotations/`、`conversation_summaries.db`、`jetbox_summaries_proto.pb`）
- **Claude Code**：`--claude-home` > T3 `settings.json` `homePath` > `CLAUDE_CONFIG_DIR` > `~/.claude`（`projects/`、`session-env/`、`file-history/`）
- **Pi**：`--pi-home` > T3 Pi 实例配置 > `PI_CODING_AGENT_DIR` > `~/.pi/agent`（`sessions/`）
- **TUI 偏好**：`~/.config/t3-session-cleaner/config.json`（首次按系统 locale 自动判断语言，另保存本机 TUI 的 `tui_providers` 启停与范围；不供 CLI `--apply` 与自动清理读取，`--ssh` 远端不读写）
- **自动清理**：同目录下的 `schedule.json`（v2 格式；若回退至旧版 v0.8.1，其对 v2 会按 Fail-Closed 拒跑）与 `schedule-last.json`（上次结果及最近一次故障的白名单诊断行：版本、异常类型、代码位置与表列提示，不含路径、标题与 UUID；出错时同步打印一行可复制的「报障请复制」）；任务文件为 `~/Library/LaunchAgents/t3-session-cleaner.auto.plist`（macOS）或 `~/.config/systemd/user/t3-session-cleaner-auto.{service,timer}`（Linux）
- **启动缓存**：`${XDG_CACHE_HOME:-~/.cache}/t3-session-cleaner/`（仅存编译后的代码以加快启动；可随时删除，会自动重建；`--ssh` 远端不写入）
- **Linux 废纸篓**：`${XDG_DATA_HOME:-~/.local/share}/Trash/`（同分区校验属主与私有 `0700` 后原子移动；跨分区仅用 `gio trash`，或将 `XDG_DATA_HOME` 指到数据所在分区的私有目录）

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
