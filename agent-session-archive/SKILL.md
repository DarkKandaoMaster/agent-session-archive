---
name: agent-session-archive
description: 把 Claude Code 和 Codex 的旧会话从 C 盘挪到别的盘（本机是 E:\Kandao 镜像目录）。Claude Code 的会话在 ~/.claude/projects（jsonl 加会话目录）和 file-history，Codex 的在 ~/.codex/sessions 和 archived_sessions。按"最后一条真实对话的时间"挑出旧会话，原相对路径不变，搬完逐个文件校验，需要时原样移回。附 plan/move/verify 脚本，以及 2026-11-26 实际搬运时踩过的坑。凡是用户说要把旧会话/历史对话/聊天记录挪到 E 盘或别的盘、归档 N 天前的会话、.claude\projects 或 .codex\sessions 占了太多 C 盘、想把搬走的会话找回来或移回来续聊、问搬走的会话有没有损坏，都应使用本技能——即使用户只说了"把旧会话挪走"。
---

# 旧会话归档（Claude Code / Codex）

## 先说结论

- **目标位置是 `E:\Kandao` 加上原相对路径**。`E:\Kandao` 就是 E 盘上的"用户目录"（里面已有 `Pictures\`），所以 `C:\Users\Kandao\.claude\...` 对应 `E:\Kandao\.claude\...`，`.codex` 同理。不要自己新建 `E:\xxx归档` 之类的目录，镜像目录里也不要放 README、清单等多余文件（用户明确纠正过）。
- **E 盘是 USB 移动硬盘**（WD My Passport，NTFS），所以只做纯移动。不要在 C 盘建指向它的 junction 或符号链接，拔盘后工具会出错。
- **判断新旧看最后一条 user/assistant 对话的时间，不能看文件修改时间**（见坑 1）。
- **只动会话文件**，不动任何数据库或索引；项目目录和 `memory\` 一律不动。
- 流程是先 `plan` 看数字，再 `move --yes` 真正搬，最后用 `verify` 校验。按用户的分工，实际执行可以派给 Codex（2026-11-26 就是这么做的），派活时把本文件的规则原样给它，它报告的结果要自己再跑一遍 `verify` 复核。

## 1. 存储结构（2026-11 本机实测）

| 工具 | 位置 | 内容 | 处理 |
|---|---|---|---|
| Claude Code | `~\.claude\projects\<编码后的项目路径>\` | 会话单元：名字以同一个 UUID 开头的所有顶层项，即 `<uuid>.jsonl`、`<uuid>\`（subagents\、tool-results\、custom-title.json、workflows\）、`<uuid>.desktop-released.json` | 按会话整体搬 |
| | 同上目录下的 `memory\` | 项目记忆，不是会话 | **不动** |
| | `~\.claude\file-history\<uuid>\` | 按会话 ID 存的文件快照，回退时用 | 跟着会话一起搬 |
| | `~\.claude\sessions\<pid>.json` | 正在运行的会话的登记表（`sessionId` 字段） | 只读，用来排除正在用的会话 |
| | `%LOCALAPPDATA%\Claude-Data\claude_*\claude-code-sessions\...\local_*.json` | 桌面版侧栏的会话索引（`cliSessionId` 字段） | 不动 |
| | `~\.claude\settings.json` 里的 `cleanupPeriodDays` | 用户设成了 99999，意思是永久保留 | 不要改 |
| Codex | `~\.codex\sessions\YYYY\MM\DD\rollout-*.jsonl.zst`（旧版是 `.jsonl`） | 一个文件就是一个线程。新版 Codex 会把旧 rollout 压缩成 `.zst`（不带 zstd 内容校验和） | 按文件搬 |
| | `~\.codex\archived_sessions\` | 已归档的线程 | 同上 |
| | 日目录里的 `.magpie-*.zst-<数字>` | Codex 压缩时留下的临时文件 | 不碰 |
| | `state_5.sqlite`（threads 表里有 `rollout_path`）、`thread_history_1.sqlite`（约 4 GB，存的是各线程内容的投影副本）、`session_index.jsonl`、`history.jsonl` | 数据库和索引，Codex 一直在用 | **不动**。所以搬走 rollout 不会让 thread_history 变小 |

## 2. 流程

脚本是 [scripts/archive_sessions.py](scripts/archive_sessions.py)。Python 用 `D:\Programs\DevEnvironments\Anaconda\anaconda3\envs\myenv\python.exe`（已装 zstandard）。临时文件和清单放在会话的 scratchpad 里，不要放进 E 盘。

1. **先看现状**：C/E 盘剩余空间、E 盘是否插着（`Get-PSDrive`）、哪些 claude/codex 进程在跑。另外提醒用户，搬运期间不要续聊一个月前的老会话。
2. **预览**（只读）：
   ```
   python archive_sessions.py plan --home C:\Users\Kandao --dest E:\Kandao --days 30
   ```
   会按类别输出会话数、文件数、字节数，并列出被跳过的会话和原因（正在运行、被排除）。其他参数：
   - `--before 2026-10-27`：指定截止日期（和 `--days` 二选一，都按本地时间当天 00:00 算）；
   - `--tools claude` 或 `--tools codex`：只处理其中一个工具；
   - `--exclude <会话ID> ...`：额外排除某些会话。
3. **搬运**：
   ```
   python archive_sessions.py move --home C:\Users\Kandao --dest E:\Kandao --days 30 --manifest <scratchpad>\manifest.csv --yes
   ```
   - 不加 `--yes` 时只预览，什么都不改。
   - 两边都必须是 NTFS（脚本用了事务和备用数据流）。
   - 清单（UTF-8 带 BOM）必须是一个还不存在的新文件，而且不能放在 dest、`.claude` 或 `.codex` 里。清单的列是 tool、source、dest、size、mtime、status、sha256、streams。
   - status 有这几种：
     - `moved`：搬走了；
     - `already_moved`：目标上已经有逐字节相同的文件，只删了源文件；
     - `conflict`：目标上有同名但内容不同的文件，源文件保留；
     - `skipped_running` / `skipped_changed` / `skipped_locked`：会话正在运行、搬运途中变了、或者被占用，源文件保留；
     - `error`：其他错误。
   - 遇到磁盘错误或者掉盘，脚本会立刻中止。
4. **校验**（只读）：
   ```
   python archive_sessions.py verify --home C:\Users\Kandao --dest E:\Kandao --manifest <清单1> [<清单2> ...]
   ```
   会检查以下几项：
   - 清单里每个文件的大小和修改时间（精确到 100 ns）；清单带 sha256 列的，再逐个核对默认流和命名流的 SHA-256（2026-11-26 的两份旧清单没有哈希，只能核对大小和时间）；
   - `.jsonl` 每一行都是合法 JSON，`.zst` 能完整解压，`.json` 合法，没有全是零的文件；
   - 每个会话只在 C 盘或 E 盘其中一处，不重也不漏；
   - Codex `state_5.sqlite` 里每个线程的 rollout 文件，要么在 C 盘，要么在 E 盘。
5. **改过脚本之后**，先跑 `python scripts\test_archive_sessions.py`。这是 25 项沙箱测试，沙箱建在 `%TEMP%\agent-session-archive-test\` 下，不碰真实数据，跑完也不删，需要时手动清理。
6. **汇报**：按 Claude projects / Claude file-history / Codex sessions / Codex archived_sessions 分别列出会话数、文件数和大小；C 盘搬运前后的剩余空间；跳过的会话和原因；第 4 节列出的影响；以及恢复方法。

## 3. 踩过的坑

1. **修改时间不等于最后活动时间**：Claude Code 和桌面版会往老会话的 jsonl 里追加**不带 timestamp** 的元数据，例如 `custom-title`、`last-prompt`、`agent-name`、`relocated`、`mode`、`bridge-session`、`cost-state`、`atis-latch`，文件修改时间因此被刷新。2026-11-26 第一轮按修改时间筛，漏掉了 450 个会话（1.62 GB），差不多是全部旧 Claude 会话的一半。正确做法是在会话的所有 jsonl 里（包括 subagents\ 下的）找 `type` 为 user/assistant 的条目，取其中最新的 timestamp；一条都没有，就取任意带 timestamp 的条目；连这个也没有，才退回用修改时间。Codex rollout 也按文件里最后一个 timestamp 判断。
2. **项目目录不能删**：第二轮 Codex 自己写的脚本把两个搬空了、又没有 `memory\` 的项目目录也 rmdir 了，违反了要求，事后在 C 盘重建了空目录。现在的脚本只会删会话自己的 `<uuid>\` 目录树、`file-history\<uuid>\`，以及 Codex 的日目录和月目录，而且只删空目录。
3. **C 盘空间没涨够，不代表没搬成功**：搬运期间，系统自动管理的 `C:\pagefile.sys` 涨到了 37 GB（修改时间正好在搬运那几分钟），同一时段大约 3.7 GB 空间被占掉，中途看 C 盘可用空间只有 5 GB。后来页面文件缩回 32.7 GB，C 盘从 2.0 GB 涨到 10.2 GB，跟搬走的 8.3 GB 对得上。要查页面文件大小，用 Python 的 `os.scandir('C:\\')`；`Get-Item C:\pagefile.sys` 会报找不到。
4. **搬运时文件可能正在被写**：Node（Claude Code）和 Rust（Codex）打开文件时都带 FILE_SHARE_DELETE，删除源文件不会因为文件被占用而失败。所以删除前必须重新 stat 源文件，大小或修改时间变了就保留源文件（记为 `skipped_changed`）。正在运行的会话从 `~\.claude\sessions\*.json` 排除。
5. **长路径**：有些项目目录名长约 190 个字符，加上子目录后整条路径会超过 260，文件操作一律用 `\\?\` 前缀。
6. **掉盘**：E 盘是 USB 盘。脚本在写入前和提交前都会检查卷序列号，对不上就立刻中止。目标文件在 NTFS 事务里写入并核对，核对通过才提交；源文件的删除也放在事务里，同一个会话的文件一起提交。
7. **同名 rollout**：有个 rollout 同时在 `sessions\2026\06\30\` 和 `archived_sessions\` 里，大小相同，两份都搬走了。按文件名去重统计会少 1 个，这不是丢失。
8. **目标已存在时必须比内容**：两轮实际用过的脚本，遇到"目标已有同名文件，大小和修改时间也都相同"时，会直接当作已经搬过并删除源文件。事后审查发现，这在"大小、时间相同但内容不同"时会丢数据。实际搬运没有走到这个分支，因为第一轮开始时目标目录是空的，两轮的目标文件也不重叠。现在的脚本会逐字节比较，有不同就记为冲突，保留源文件。
9. **NTFS 备用数据流（ADS）**：两轮实际用过的脚本只复制了默认数据流。源文件如果带命名流（比如下载文件上的 `Zone.Identifier`），删掉源文件后这些流就没了。2026-11-26 事后扫描了 C 盘上剩下的 4319 个同类文件（同样的程序写出来的），一个命名流都没有，所以搬走的文件基本不可能带 ADS。现在的脚本会枚举命名流并一起复制，同时记进清单。
10. **事后不能逐字节保证**：2026-11-26 搬运时只核对了大小，没有算哈希，原件删除后，就没法再证明每个字节都没变。用户会问"能保证没有任何损失吗"，诚实的回答是："大小、修改时间、逐行 JSON、解压、不重不漏全部通过，但做不到逐字节保证。"现在的脚本会在清单里记录 SHA-256：复制时边读边算，写完再重新读一遍目标文件核对。命名流也一起记录。以后用 `verify` 对照清单，就能逐字节确认。

## 4. 搬走之后的影响和恢复

- **Claude Code（CLI 和 VS Code）**：`/resume` 列表里看不到搬走的会话。
- **Claude 桌面版**：侧栏索引 `local_*.json` 没动，条目还在，但打不开。2026-11-26 有 845 条指向已搬走的会话。打开或续聊之前先把会话移回来。没验证过直接点开会怎样，有可能在 C 盘原路径新建一个同 ID 的文件，导致以后移回时冲突。
- **Codex**：`state_5.sqlite` 里的线程记录还在（实测 2538 条全部能在 C 盘或 E 盘找到对应文件），历史列表里能看到但打不开。
- **E 盘上的文件**：创建时间变成了搬运时间，修改时间保持原样。
- **恢复**：把文件按相同的相对路径移回 `C:\Users\Kandao` 就行。比如恢复一个 Claude 会话，要移回 `projects\<项目>\` 下的 `<uuid>.jsonl`、`<uuid>\`、`<uuid>.*`，以及 `file-history\<uuid>\`。在资源管理器里剪切粘贴，同名文件夹会自动合并。移回前要先插上 E 盘。

## 5. 2026-11-26 实际搬运记录

- **搬运前**：C 盘只剩 2.0 GB；`.claude\projects` 8.39 GB，`.codex\sessions` 7.22 GB。
- **筛选标准**：最后一次对话早于 2026-10-27。第一轮按修改时间筛，第二轮改按对话时间补搬。
- **搬走的**：
  - Claude 926 个会话，3.20 GB，另有 file-history 348 个目录，19 MB；
  - Codex 1958 个 rollout，5.10 GB（其中 `archived_sessions` 8 个）；
  - 合计 6910 个文件，8.32 GB，零跳过、零出错。
- **搬运后**：C 盘剩 10.2 GB。留在 C 盘的都是最近 30 天里真用过的：Claude 651 个会话 5.60 GB（11 月新开的约 4.5 GB），Codex 662 个 2.48 GB；另有 `thread_history_1.sqlite` 3.96 GB。
- **按新规则复查**：搬完后跑了一次 plan，Claude 已经是 0 个。Codex 还剩 4 个 rollout（17.5 MB）按内容算是旧的，但修改时间晚于截止日，所以第一轮没搬，暂未处理。
- **校验结果**：零问题；650,399 行 JSON 全部能解析；1958 个 `.zst` 全部能解压；每个会话只在一处；Codex 索引全部能找到对应文件；`memory\` 一共 289 个文件，前后字节数一致。
