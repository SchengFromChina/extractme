# ADR-0001：Python 3.12 + Textual + asyncio + SQLite

- 状态：已采纳
- 日期：2026-12-03

## 背景

需要单进程内同时驱动 LLM 流式调用、外部工具子进程、SQLite 版本登记与终端 UI；Windows 原生优先。

## 决策

- Python 3.12，asyncio 单事件循环。
- Textual 作为 TUI 框架，Rich 负责字符网格渲染。
- SQLite WAL 保存文件版本、租约、资源、进程、证据与检查点。
- 外部工具全部子进程化，登记 PID，超时按进程树终止。

## 后果

- 开发速度快，依赖生态成熟；重 IO 必须显式 `to_thread`/子进程，否则阻塞 UI。
- SQLite 单写者模型配合 `BEGIN IMMEDIATE` 与短事务即可满足单机并发；跨进程（MCP server）使用 WAL。
- Textual 升级可能带来 API 变化，UI 层保持薄封装并提供纯函数布局/渲染测试。
