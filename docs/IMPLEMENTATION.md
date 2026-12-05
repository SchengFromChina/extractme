# 实现状态（对照 DESIGN.md）

> 更新：2026-12-03。此处只记录实现与设计之间的差异，详细规格仍以 `docs/DESIGN.md` 为准。

## 已实现

| 模块 | 文件 | 说明 |
|---|---|---|
| 配置 | `config/` | Pydantic schema、层级合并、TOML、环境变量、钥匙串/用户级 secrets.toml |
| Provider | `providers/` | OpenAI Chat 流式/工具调用/重试、Fake、Responses、Anthropic、能力缓存 |
| Agent | `agent/` | 上下文预算、工具循环、Planner/Worker/Reviewer/Reporter、并行只读工具 |
| 编排 | `orchestration/` | 树状态机、Reviewer ops、预算、评分、调度、报告触发 |
| 工作区 | `workspace/` | SQLite WAL、blob、租约、CAS、diff3、checkpoint、surgical 回退、DELTA、外部写入归因 |
| 证据 | `evidence/` | 登记/复制/只读、SHA-256、格式识别、校验、清单 |
| 取证 | `tools/forensic/` | 31 个工具（磁盘/内存/Windows/PCAP/YARA/逆向/IOC/VT） |
| 审计 | `audit/` | 哈希链、事件回放、篡改定位 |
| MCP | `mcp/` | stdio + HTTP 客户端/服务端、ACL、工具代理、Manager、配置增删/连通性探测 |
| TUI | `tui/` | 左→右 tidy tree、鼠标、Inspector、事件过滤、命令面板、Focus、minimap、进程树 |
| 首页 | `tui/home.py`, `tui/settings.py` | opencode 风格启动页、`/` 命令补全、案件选择器、Agents/Provider/MCP/Config/Doctor 面板 |
| 诊断 | `diagnostics.py` | `doctor` 与 TUI 共用的环境/依赖/Key 检查 |
| 报告 | `report/` | Markdown/HTML 模板、证据引用、IOC/时间线/MITRE/审计摘要 |
| CLI | `cli.py` | 无参数启动首页；init/case/home/tui/run/report/audit/replay/doctor/mcp |

## 有意的简化 / 未完成

1. **`rollback` 的 `fork` 模式**：校验阶段明确拒绝，只实现 `surgical`；设计 §5.8 的 fork 需要单独复制分支工作区。
2. **常驻 watchdog**：Bash 使用执行前后快照归因外部写入；未启动后台 watchdog 线程。`reconcile_external` 逻辑已具备，可后续接入。
3. **PDF**：默认 Markdown/HTML；WeasyPrint 作为可选 extra，未在默认安装中启用。
4. **MCP 长连接推送**：HTTP 只做请求-响应；不支持服务端发起 sampling/roots/elicitation、断线续传。
5. **VirusTotal**：需要 `VT_API_KEY`；未默认启用，避免隐私与配额问题。
6. **Reporter LLM**：只允许生成摘要段落，报告正文由结构化数据确定性渲染；模型失败自动回退模板摘要。
7. **TUI 悬停浮层**：悬停会高亮节点并在 Inspector 中展示选中详情；未实现 600ms 独立浮层窗口（终端能力/复杂度考虑）。
8. **`prefer_fork_over_rewind`**：配置项保留，当前回退统一走 surgical + 冲突隔离。

## 验证

```text
uv run ruff check .          # pass
uv run mypy src              # pass (79 files)
uv run pytest -q             # 101 passed, 2 skipped
uv build                     # wheel + sdist
uv tool install / wheel 安装 # 已验证 --version
```

TUI 快照：`tests/snapshots/tui_80x24.txt`（80×24 固定树），另含 120×40 Textual smoke、首页 100×32/80×24 渲染与 `/` 命令补全测试。
