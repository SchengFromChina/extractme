# MCP 子系统（DESIGN.md §8.1 / §8.2）

ExtractMe 的 MCP 子系统同时提供**客户端**与**内置服务端**：

- 客户端把外部 MCP 服务（stdio 子进程或 Streamable HTTP）暴露为 `mcp.<server>.<tool>` 形式的 ExtractMe `ToolSpec`。
- 服务端把内置 `ToolRegistry` 暴露给 Claude Desktop、OpenCode 等 MCP 客户端，默认只读，写工具需显式开启。
- 单个外部服务失败只影响自己：`McpManager` 将其标记为 `degraded`，其余服务继续工作。

实现全部位于 `src/extractme/mcp/`，仅依赖标准库、`httpx`、`pydantic` 与项目内 `tools.base`。

## 1. 文件与职责

| 文件 | 职责 |
|---|---|
| `jsonrpc.py` | JSON-RPC 2.0 消息构造、错误码、批量策略 |
| `transport.py` | stdio 子进程、stdin/stdout、stderr 环形缓冲、Windows `.cmd` 启动兼容 |
| `client.py` | `McpStdioClient`、`McpHttpClient`、握手、分页、超时、结果归一化 |
| `proxy.py` | `McpToolProxy`、JSON Schema → Pydantic 参数模型、ACL 过滤、注册到 `ToolRegistry` |
| `acl.py` | `ToolAcl`：精确名、通配前缀、`read`/`write` 令牌、`!deny` |
| `server.py` | `McpServer`：stdio 循环、`handle_request`、HTTP `/mcp` 与 `/health`、工具目录 |
| `manager.py` | `load_servers`、`McpManager`：按配置启动、失败隔离、状态描述 |
| `__init__.py` | 公共导出 |

## 2. JSON-RPC 2.0

支持 request / response / notification 与 id 匹配。错误码：

| 码 | 含义 |
|---|---|
| `-32700` | JSON 解析失败 |
| `-32600` | 非法请求 / 空批量 |
| `-32601` | 方法不存在 |
| `-32602` | 参数错误 / 未知工具 |
| `-32603` | 服务端内部异常 |
| `-32001` | 请求超时（应用码） |
| `-32002` | 客户端未启动 / 已关闭（应用码） |
| `-32003` | 权限拒绝（`data.code == "PERMISSION"`） |
| `-32004` | 工具缺失（`data.code == "TOOL_MISSING"`） |
| `-32005` | 客户端关闭 |

**批量请求**：服务端支持 batch，逐个处理并按数组返回；通知不产生响应；空数组返回 `-32600`。客户端不主动发送 batch，但能解析 batch 响应并按 id 取回自己的结果。stdio 的 stdout 只写协议 JSON，日志全部走 `extractme.mcp.*` logger（默认 stderr）。

## 3. stdio 客户端

```python
from extractme.mcp import McpStdioClient

async with McpStdioClient(
    "uvx",
    ["mcp-dfir"],
    env={"MCP_DFIR_HOME": "/data/dfir"},
    timeout_sec=120,
    server_name="mcp-dfir",
) as client:
    assert client.initialized
    tools = await client.list_tools()          # 自动跟随 nextCursor 分页
    result = await client.call_tool("pslist", {"image": "mem.raw"})
    data = result.structured_content            # MCP structuredContent
    text = result.text                          # 所有 text content 拼接
    is_error = result.is_error
    print(client.stderr_text)                   # 有界 stderr 尾部
```

- `start()`：启动子进程 → `initialize`（`protocolVersion` 首选 `2025-06-18`，兼容 `2024-11-05`，`clientInfo.name="extractme"`）→ `notifications/initialized`。
- `list_tools()`：循环 `tools/list` + `cursor`，检测重复 cursor。
- `call_tool(name, arguments)`：返回 `McpToolResult`；`content`、`structuredContent`、`isError` 均已归一化。
- 请求超时抛 `McpTimeoutError`；子进程退出/管道断开抛 `McpProcessExited`，异常 `data` 包含 `exit_code` 与 stderr 尾部。
- `close()` 幂等：取消读循环 → 失败所有 pending → 终止进程（3 秒宽限后 kill）→ 关闭管道。
- `env` 覆盖在当前环境之上；Windows 下 `npx.cmd` / `.bat` 自动用 `cmd /c` 启动。
- 子进程管道单行上限默认 4MB（`stream_limit`），足以承载 1MB 结果；stderr 保留最近 200 行。
- 支持 `async with`；`running`、`pid`、`exit_code`、`stderr_lines` 可观测。

## 4. HTTP 客户端

```python
from extractme.mcp import McpHttpClient

async with McpHttpClient(
    "http://127.0.0.1:8765/mcp",
    timeout_sec=60,
    headers={"Authorization": "Bearer TOKEN"},
    server_name="local-http",
) as client:
    tools = await client.list_tools()
    result = await client.call_tool("read_file", {"path": "work/notes/a.md"})
```

- 每次 POST 发送 `Content-Type: application/json`，`Accept: application/json, text/event-stream`。
- 支持普通 JSON 响应，也支持 `text/event-stream`：解析 `data:` 行、忽略注释/通知，直到匹配请求 id。
- 初始化响应中的 `Mcp-Session-Id` 会被保存，并随后的请求以 `Mcp-Session-Id` 头透传；同时附带 `MCP-Protocol-Version`。
- HTTP 4xx/5xx 转 `McpTransportError`，httpx 超时转 `McpTimeoutError`。
- 当前为**请求-响应**模式：不实现服务端推送的独立 SSE 流、断线续传（`Last-Event-ID`）与 OAuth 授权流程。

## 5. 工具代理与 ACL

```python
from extractme.mcp import ToolAcl, register_mcp_tools

registry = ToolRegistry()
proxies = await register_mcp_tools(
    registry,
    client,
    "mcp-dfir",
    acl=ToolAcl(["read", "forensic.*", "mcp.mcp-dfir.yara_scan"]),
)
# registry 中新增 mcp.mcp-dfir.pslist / mcp.mcp-dfir.yara_scan ...
```

- 命名固定为 `mcp.<server>.<tool>`；`pack="mcp"`。
- 入参优先按 MCP `inputSchema` 生成轻量 Pydantic 模型（顶层标量字段保留类型/required）；非法字段名或复杂 schema 退化为 `GenericMcpParams`（`extra="allow"`），不会丢失远端参数。
- 只读判定：`annotations.readOnlyHint` 为 true；缺省视为非只读（保守）。
- 无 `destructiveHint` 的非只读工具按破坏性处理，`requires_confirm=True`，由 `ToolRegistry` 的确认钩子决定是否放行。
- ACL 模式匹配 `fnmatchcase`，`forensic.*` 为前缀通配；`read` 放行所有只读工具，`write` / `all` / `*` 放行全部，`!pattern` 优先拒绝，未命中默认拒绝。ACL 可匹配裸工具名或完整 `mcp.<server>.<tool>`。
- 调用结果包成 `ToolOutput`；`isError` 转为 `ToolError("EXEC_FAILED", ...)`，超时转为 `ToolError("TIMEOUT", ...)`，由 Registry 生成统一错误信封。
- 单次结果超过 1MB 或 20k 行时，正文落盘到 `work/.tool-output/`，返回路径、字节数、行数与前 8k 字符预览（`truncated=true`）。
- 注册前检查重名；冲突时整体失败，避免半注册状态。

## 6. 内置服务端

```python
from extractme.mcp import McpServer

server = McpServer(
    registry,
    context_factory,          # () -> ToolContext，可同步或 async
    server_name="extractme",
    allow_write=False,
    acl=None,                 # 或 ["read", "forensic.*"]
    page_size=100,
)

await server.serve_stdio()                    # stdio 主循环
server.serve_stdio_sync()                     # CLI 便捷入口
httpd = server.start_http_in_thread(port=8765)  # 后台线程
server.serve_http(host="127.0.0.1", port=8765, block=True)
server.stop_http()
```

### 6.1 stdio

逐行读取 JSON-RPC，`initialize`、`ping`、`tools/list`、`tools/call`、`notifications/*` 均已实现；另返回空的 `resources/list`、`prompts/list` 与 `logging/setLevel`。stdout 只输出协议 JSON；工具执行异常转为 `isError: true` 的工具结果，上下文工厂/协议异常转为 JSON-RPC error。

### 6.2 HTTP

- `POST /mcp`：JSON-RPC。默认 JSON 响应；请求 `Accept` 含 `text/event-stream` 时返回单事件 SSE。
- 初始化请求若未带 `Mcp-Session-Id`，服务端生成并在响应头返回；后续请求原样回显。
- 通知返回 `202` 空体；请求超时返回 `504`。
- `GET /health`：`{"status":"ok","server":...,"version":...,"tools":N,"visible_tools":N,"allow_write":bool}`。
- `GET /mcp` 返回 `405`；未知路径 `404`。
- 绑定地址由调用者决定，默认 `127.0.0.1`；当前没有内置鉴权，暴露到非回环地址前应加反向代理/令牌。

### 6.3 权限

权限判定按层叠加：

1. `allow_write=False`：非只读工具一律不可见、不可调用（`-32003` / `PERMISSION`）。
2. `acl is not None`：名字还必须在 ACL 中（默认 deny）。
3. `acl is None`：仅由 `allow_write` 决定。

`describe_tool_catalog()` 返回完整工具清单（含被拒工具的 `allowed=false`）与 ACL 决策；服务端也把 `describe_tool_catalog` 作为一个只读 MCP 工具暴露。工具执行失败返回 `isError` 内容；参数错误与权限错误返回 JSON-RPC error。

## 7. 配置与 McpManager

配置字段沿用 `McpServerConfig`：`name / transport / command / args / url / env / enabled / acl / timeout_sec`。

```python
from extractme.mcp import McpManager

manager = McpManager(config, registry=registry)
proxies = await manager.start_all()   # 只启动 enabled；单个失败 -> degraded
for state in manager.describe():
    print(state["name"], state["status"], state["error"])
await manager.close()
```

- `load_servers(config)` 接受 `AppConfig`、`McpSection` 或配置列表，只返回 `enabled=True` 的项。
- `McpManager` 对每个服务独立 `try/except`；失败时关闭半启动客户端、记录 `degraded` 与错误文本，不影响其他服务。
- `config.acl` 为空表示不加 ACL；非空则构造 `ToolAcl`（默认 deny）。
- 首页 `/mcp` 提供增删、启停与连通性测试；`upsert_server` / `remove_server` / `probe_server` 负责写回用户配置与探测工具数。保存后重建 `McpManager`，下次运行生效。

## 8. 测试

```bash
uv run pytest -q tests/unit/test_mcp_stdio.py tests/unit/test_mcp_server.py tests/unit/test_mcp_http.py tests/unit/test_mcp_manager.py
uv run ruff check src/extractme/mcp tests/fakes/mcp_echo_server.py tests/unit/test_mcp_*.py
```

- `tests/fakes/mcp_echo_server.py`：纯标准库 stdio MCP 服务，含 `echo`、`add`、`fail`、`slow`、`write_note`、`crash`，可用 `MCP_ECHO_PAGE_SIZE` 测分页、`MCP_ECHO_STDERR` 测 stderr。
- `test_mcp_stdio.py`：握手、分页、调用、错误、超时、调用中进程退出、初始化进程退出、关闭、stderr、代理注册/ACL/确认。
- `test_mcp_server.py`：`handle_request` 的 initialize/list/call、`allow_write`、ACL、批量、错误码、stdio 循环、HTTP JSON/SSE/health/session。
- `test_mcp_http.py`：`McpHttpClient` 对真实本地 `McpServer` 的初始化、列表、调用、权限错误、ping（覆盖 SSE 与纯 JSON 两条路径）。
- `test_mcp_manager.py`：`load_servers` 过滤/总开关、ACL 代理过滤、单服务失败降级且不影响其他服务、transport 工厂。

## 9. 已知边界

- 客户端不支持服务端发起的请求（收到后回 `-32601`），不支持 sampling / roots / elicitation。
- 客户端不发 batch；服务端支持 batch。
- HTTP 只实现单事件 SSE 响应，不保持长连接推送，不支持断线续传。
- 无 OAuth / mTLS 等授权实现；`headers` 可手工传 Token。
- stdio 终止只针对直接子进程，未在 Windows 上使用 Job Object 递归终止进程树。
- `tools/list` 的 schema 来自 `ToolSpec.params.model_json_schema()`；MCP 代理的参数模型是尽力转换，复杂 JSON Schema 会退化为通用对象。
