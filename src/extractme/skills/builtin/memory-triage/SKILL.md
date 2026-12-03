---
name: memory-triage
description: Windows/Linux 内存镜像快速初筛：OS 识别、进程树、网络、命令行、注入区域与隐藏模块。
version: "1.0.0"
requires_tools:
  - evidence.add
  - evidence.verify
  - mem.symbols
  - mem.run
  - hash.file
requires_mcp: []
applies_to:
  - memory
  - windows
  - linux
  - volatility
outputs:
  - os_profile
  - process_tree
  - network_connections
  - injected_regions
  - suspicious_pids
  - iocs
---

# 内存镜像快速初筛

## 适用条件

- 已有 raw/LiME/WinPmem/Crash dump 等内存镜像，需要快速回答「有哪些进程、外联、注入、隐藏模块」。
- 已知或可推断操作系统版本；符号可获取。
- 不适用于磁盘文件系统恢复（用 `disk-image-triage`）或纯 PCAP 分析（用 `pcap-triage`）。

## 步骤

1. **登记与校验**：`evidence.add` 登记镜像，`evidence.verify` 校验大小与 SHA-256；记录采集时间、主机名、采集工具（若已知）。
2. **识别 OS**：用 `mem.run(id, plugin="windows.info")` 或 `linux.bash`/`banners.Banners` 判断系统与内核版本。Linux 先跑 `banners.Banners` 或 `linux.pslist` 试探。
3. **准备符号**：Windows 用 `mem.symbols(id, os)` 获取/转换符号；Linux 准备匹配的 ISF。符号失败时记录，不要用错版符号硬跑。
4. **进程与树**：依次 `windows.pslist`、`windows.pstree`、`windows.cmdline`（Linux 对应 `linux.pslist`、`linux.pstree`、`linux.bash`）。记录 PID、PPID、镜像路径、启动时间、命令行。
5. **网络**：`windows.netscan` 或 `linux.sockstat`，关联 PID、协议、本地/远端地址、状态。标出非常用端口、外联与监听。
6. **注入与隐藏**：`windows.malfind` 找 RWX/无文件映射区域；`windows.modules`/`linux.lsmod` 查模块；`windows.handles` 仅在需要时针对可疑 PID。`windows.ldrmodules` 可辅助发现未链接模块。
7. **服务与持久化线索**：按需 `windows.svcscan`、`windows.registry.printkey` 读取 Run/服务键；Linux 用 `linux.check_syscall` 等。不要一次跑全部插件。
8. **导出可疑区域**：对 malfind 命中区域，用 `mem.run` 支持的 dump 插件或 `windows.dumpfiles` 导出到 `work/exports/<节点>/`；`hash.file` 记录哈希。原始镜像只读。
9. **关联**：把 PID、命令行、外联与磁盘提取物、EVTX、PCAP 交叉引用；把 IOC 交给 `ioc.extract` 或手工整理。

## 输出

- OS/内核/符号版本与插件执行清单。
- 进程表：PID、PPID、名称、路径、命令行、启动时间、异常标记。
- 网络表：PID、协议、本地、远端、状态、归属进程。
- 注入区域：PID、地址、保护属性、大小、导出路径、哈希。
- 隐藏/未链接模块与可疑服务。
- 可疑 PID/IOC 清单与置信度。

## 证据引用要求

- 引用内存镜像路径与 SHA-256；引用插件输出时写插件名、关键参数与事件 ID。
- 导出区域必须引用 `work/exports/...` 路径与 SHA-256。
- PID/地址/时间戳必须来自插件输出，不得推测；符号版本不同要在结论旁标注。
- 进程「恶意」判断需有命令行、路径、注入、外联中的至少两类证据。

## 失败处理

- 符号下载失败：记录 `TOOL_MISSING`/网络错误，尝试离线符号；无法解决时只输出不需符号的插件结果并标注局限。
- 插件不存在或版本不兼容：换等价插件（如 `windows.netscan` ↔ `windows.netstat`），记录替代关系。
- 镜像截断或格式错误：停止，提交 `review_request`，不要对部分镜像下结论。
- `malfind` 结果过多：按进程路径、保护属性、命令行排序，先导出高风险项，避免上下文爆炸。
- 单插件超时：记录超时与已处理范围，重试一次后再决定是否跳过。
