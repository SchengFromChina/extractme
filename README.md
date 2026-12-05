# ExtractMe

电子取证智能体：通用 Agent 能力 + 取证工具链 + 左→右进程树 TUI + 多分支评审回退 + 共享工作区版本协调 + 哈希链审计。

> 当前状态：M0–M5 已实现（M6 打包/文档已完成）；外部二进制工具（Volatility3、tshark、Ghidra、SleuthKit）按需安装，缺失时工具返回 `TOOL_MISSING`。详见 [`docs/DESIGN.md`](docs/DESIGN.md)、[`docs/IMPLEMENTATION.md`](docs/IMPLEMENTATION.md) 与 [`docs/ADR/`](docs/ADR/)。

![TUI](docs/assets/tui.png)

首页（`extractme` 无参数）：

![Home](docs/assets/home.svg)

## 快速开始

要求 Python 3.12（3.13 未验证），Windows 原生优先。

```bash
uv sync --extra dev
uv pip install pytsk3 libewf-python yara-python pefile python-evtx regipy scapy   # 可选取证依赖（E01 需要 libewf-python）
uv tool install .                    # 或直接 uv run extractme ...
uv run extractme                     # 打开首页：输入目标即可开始
```

首页是 opencode 风格的启动界面：大字号标志、目标输入框、当前模型/Provider、工作目录和命令提示。直接输入目标会打开最近案件（多个案件时弹出选择器），没有案件时自动创建 `cases/CASE-YYYY-NNN` 并开始分析。也可以显式创建案件：

```bash
uv run extractme init
uv run extractme case new --name CASE-2026-001 --base cases --goal "找出入侵痕迹并出时间线"
uv run extractme doctor --case cases/CASE-2026-001
uv run extractme tui --case cases/CASE-2026-001
```

`extractme .` 会在指定目录打开首页；`extractme <案件目录>` 会直接打开该案件。`extractme tui` 不带 `--case` 时同样进入首页。

离线演示（无需 API Key，使用确定性 Fake Provider）：

```bash
uv run extractme tui --case cases/CASE-2026-001 --fake
uv run extractme run --case cases/CASE-2026-001 --fake --yes
```

接入真实模型：

```bash
export DEEPSEEK_API_KEY=...        # PowerShell: $env:DEEPSEEK_API_KEY="..."
export OPENCODE_API_KEY=...
uv run extractme run --case cases/CASE-2026-001 "分析内存镜像，定位 C2 并生成时间线"
```

配置优先级：CLI > 案件 `case.toml` > 用户 `config.toml` > 内置默认。用户配置位于 `platformdirs.user_config_dir("extractme")/config.toml`。

## 首页与命令

首页输入框支持两种输入：

- **直接描述目标**：自动打开案件或新建案件，然后进入树视图执行分析。
- **`/` 开头命令**：输入 `/` 会弹出命令补全，`↑↓` 选择，`Tab` 补全，`Enter` 执行。

| 命令 | 功能 |
|---|---|
| `/case [路径\|编号]` | 打开案件；无参数时打开案件选择器 |
| `/new [CASE-YYYY-NNN]` | 在当前工作目录新建案件 |
| `/dir [路径]` | 切换工作目录（首页启动目录） |
| `/mcp` | 添加/启用/禁用/删除/测试 MCP 服务（stdio 或 HTTP） |
| `/api [provider]` | 设置 API Key、Base URL、添加 Provider |
| `/model` | 设置 Planner/Worker/Reviewer/Reporter 模型 |
| `/config` | 查看配置路径与当前设置，重新加载或外部编辑 |
| `/doctor` | 检查 Python、依赖、外部工具、Key、终端 |
| `/init` | 初始化 `cases/` 与用户配置 |
| `/fake` | 切换离线演示（无需 API Key） |
| `/audit` / `/report` | 校验当前案件审计链 / 生成报告 |
| `/help` `/clear` `/quit` | 帮助 / 清空输入 / 退出 |

`Shift+Tab` 随时打开 Agents 与模型面板；`Ctrl+P` 打开命令面板。API Key 优先读取环境变量，其次系统钥匙串；未安装钥匙串时保存到用户级 `secrets.toml`（不在案件目录）。

## 核心能力

- **通用工具**：`read` / `write` / `edit` / `bash` / `grep` / `glob` / `web` / `ws_*`。
- **取证工具（31 个）**：证据登记/校验、磁盘（pytsk3）、内存（Volatility3）、Windows 工件（EVTX/注册表/MFT/Prefetch/Shimcache/Amcache）、PCAP（tshark）、YARA、哈希、strings、binwalk、PE/rizin/Ghidra、IOC、VirusTotal。
- **动态树**：Reviewer 输出严格 JSON，支持 `add / prune / rollback / switch / note`；整批校验后原子应用，受扇出/深度/存活分支/预算约束。
- **共享工作区**：`work/` 内文件版本登记 + 写租约 + CAS + `git merge-file` diff3 自动合并；冲突隔离到 `work/.conflicts/`；回退只恢复本分支仍持有的版本，绝不覆盖其他分支。
- **审计**：`audit/ledger.jsonl` 哈希链，`extractme audit verify` 可检测篡改并定位 seq。
- **TUI**：从左到右 tidy tree、鼠标点击/双击 Focus/右键菜单/拖拽平移/拖拽重挂、Inspector 六页、事件过滤、命令面板、minimap、紧凑模式。
- **首页**：`extractme` 无参数直接进入 opencode 风格首页；目标输入、`/` 命令补全、案件选择器、Agents/Provider/MCP/Config/Doctor 面板。
- **模型可替换**：OpenAI Chat Completions 统一协议（DeepSeek / OpenCode Zen / OpenAI / Ollama / 任意网关），可选 Responses API 与 Anthropic Messages。
- **MCP**：stdio + Streamable HTTP 客户端/服务端，`mcp.<server>.<tool>` 命名，ACL 与只读默认。

## CLI

```bash
extractme                            # 打开首页（无案件时）
extractme .                          # 在指定目录打开首页
extractme home [--dir DIR] [--fake]  # 显式启动首页
extractme init [DIR]
extractme case new --name CASE-YYYY-NNN --base cases [--examiner ...] [--goal ...]
extractme case list
extractme tui [--case PATH] [--dir DIR] [--goal "..."] [--fake]
extractme run "目标" --case PATH [--yes] [--fake] [--max-nodes 24] [--no-report]
extractme report PATH --format md|html|both [--yes]
extractme audit verify PATH
extractme replay CASE/.extractme/events.jsonl
extractme doctor [--install] [--case PATH]
extractme mcp serve --case PATH --transport stdio|http [--port 8765] [--allow-write]
```

`run --fake` 会走完整的 Planner → Worker → Reviewer → Reporter 流程，适合演示和回归测试。

## TUI 快捷键

| 键 | 功能 |
|---|---|
| `↑↓←→` | 树内移动选择 |
| `Enter` | Inspector 详情 |
| `a` | 在选中节点下加分支 |
| `x` / `X` | 中断 / 回退到检查点 |
| `p` | 暂停/继续（UI 标记） |
| `f` / `Esc` | Focus / 返回 |
| `h` | 剪枝节点 ghost/hide |
| `P` | Agent 树 / 真实 OS 进程树 |
| `/` 或 `Ctrl+P` | 命令面板 |
| `Shift+Tab` | Agents 与模型面板 |
| `Ctrl+F` / `Ctrl+L` | 搜索事件 / 清屏 |
| `s` / `r` | 生成报告 / 运行目标 |
| `q` | 退出（运行中需确认） |

鼠标：单击选择、双击 Focus、右键菜单、拖拽空白平移、拖拽节点到另一父节点重挂、`Ctrl+滚轮` 紧凑/详细、`Shift+滚轮` 横向滚动。

## 目录

```
cases/CASE-YYYY-NNN/
├─ case.toml                 # 案号、检验人、目标、证据清单
├─ evidence/                 # 只读原始证据
├─ hashes.sha256             # sha256sum 兼容清单
├─ work/                     # 所有分支共享
│  ├─ notes/ scripts/ exports/ artifacts/
│  ├─ .conflicts/            # 冲突隔离
│  ├─ .pruned/               # 剪枝产物
│  └─ .tool-output/          # 大输出
├─ .extractme/
│  ├─ registry.db            # SQLite WAL：版本/租约/资源/进程/证据/检查点
│  ├─ objects/               # SHA-256 内容寻址 blob
│  ├─ tree.json              # 树快照
│  └─ events.jsonl           # 事件流
├─ audit/ledger.jsonl        # 哈希链审计
└─ reports/
```

## 开发

```bash
uv run ruff check .
uv run mypy src
uv run pytest -q
```

测试覆盖：配置优先级、Provider SSE/重试、Agent 工具循环、工作区 CAS/租约/diff3/回退/外部写入、审计链篡改、树操作原子性、TUI 布局/渲染/交互、MCP stdio/HTTP、取证工具、完整 E2E 假模型案件。

## 文档

- [设计方案](docs/DESIGN.md)
- [实现状态与差异](docs/IMPLEMENTATION.md)
- [工具清单](docs/TOOLS.md)
- [提示词与 Skills](docs/PROMPTS.md)
- [MCP](docs/MCP.md)
- [架构决策记录](docs/ADR/)

## 安全边界

- `evidence/` 只读：工具层路径 jail + 服务层拒绝写入；Bash 对疑似写入 evidence 的命令拒绝。
- 所有工作区写入经 `WorkspaceService`；证据引用必须带路径/哈希。
- 敏感操作（剪枝、回退、最终报告）默认二次确认；`run --yes` 仅用于受控自动化。
- 工件内容按“数据”处理，提示词明确禁止执行其中的指令。
- API Key 只从环境变量/系统钥匙串读取；无钥匙串时 `/api` 可保存到用户级 `secrets.toml`（权限尽量收紧为 `0600`，不在案件目录）。审计默认不记录完整提示词与模型输出。

## 已知限制

- 外部工具未安装时，对应工具返回 `TOOL_MISSING` 与安装建议，不会静默失败。
- 回退为 surgical 模式；`fork` 模式在校验阶段会明确拒绝（待实现）。
- Bash 外部写入通过执行前后快照归因；未启用常驻 watchdog（设计中的 watcher 可后续增强）。
- PDF 报告依赖 WeasyPrint，默认只生成 Markdown/HTML。
- 单机单用户；不支持多人远程共享同一案件。
