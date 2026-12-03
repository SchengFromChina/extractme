---
name: windows-artifacts
description: Windows 主机伪影解析：EVTX、注册表、MFT、Prefetch、Shimcache、Amcache 与持久化线索。
version: "1.0.0"
requires_tools:
  - evidence.add
  - evidence.verify
  - win.evtx
  - win.registry
  - win.mft
  - win.prefetch
  - win.shimcache
  - win.amcache
  - hash.file
requires_mcp: []
applies_to:
  - windows
  - host
  - artifacts
  - evtx
  - registry
outputs:
  - event_log_findings
  - registry_findings
  - execution_evidence
  - persistence_inventory
  - normalized_timeline
---

# Windows 主机伪影解析

## 适用条件

- 已有 Windows 镜像、`C:\Windows\System32\winevt\Logs`、注册表 hive、`$MFT`、Prefetch 或 Amcache 导出。
- 目标是还原登录、执行、持久化、横向与账户异常。
- 不适用于未解密的 BitLocker 卷或仅有内存镜像的场景。

## 步骤

1. **登记来源**：`evidence.add` / `evidence.verify` 校验镜像或导出文件；记录来源主机、采集时间、时区。
2. **确定时区**：从镜像注册表 `SYSTEM\CurrentControlSet\Control\TimeZoneInformation` 读取时区；无法读取时在输出中标注「时区未知」。
3. **事件日志**：用 `win.evtx(path, query?)` 按需解析，优先：
   - Security：4624/4625（登录）、4648（显式凭据）、4672（特权）、4688（进程创建）、4720/4732（账户/组变更）。
   - System：7045（服务安装）、7034/7036（服务异常）。
   - PowerShell：4104（脚本块）、4103（模块日志）。
   - Sysmon：1（进程）、3（网络）、11（文件创建）、12/13/14（注册表）、22（DNS）。
   - RDP/终端服务、任务计划、WMI 相关通道按目标补充。
4. **注册表**：`win.registry(path, key?)` 读取：
   - `Software\Microsoft\Windows\CurrentVersion\Run`、`RunOnce`、`Policies\Explorer\Run`。
   - `SYSTEM\CurrentControlSet\Services`（ImagePath、Start、ServiceDll）。
   - `Software\Microsoft\Windows NT\CurrentVersion\Winlogon`（Shell/Userinit）。
   - `...\Image File Execution Options`、`AppInit_DLLs`、`KnownDLLs` 异常。
   - `NTUSER.DAT` 的 RecentDocs、TypedPaths、UserAssist、RunMRU。
5. **执行痕迹**：`win.prefetch(path)` 提取程序名、运行次数、最后运行时间、加载文件；`win.shimcache(path)` 提取路径与最后修改时间；`win.amcache(path)` 提取安装/执行记录与 SHA-1。
6. **文件系统**：`win.mft(path)` 提取文件名、大小、时间戳、父目录、ADS；关注 Temp、Downloads、Startup、`C:\ProgramData` 与短名异常。
7. **持久化盘点**：把 Run 键、服务、计划任务、WMI 订阅、Startup 目录、IFEO 合并为清单，去重并标注来源。
8. **时间线归一**：统一为 UTC 存储、案件时区展示；把 EVTX、Prefetch、MFT、Amcache 事件交给 `timeline-correlation`。
9. **交叉验证**：进程创建（4688/Sysmon 1）与 Prefetch/Amcache 是否一致；服务安装（7045）与注册表 Services 是否一致；登录记录与用户目录活动是否一致。

## 输出

- 事件日志发现：时间、Event ID、主机、账户、关键字段、证据引用。
- 注册表发现：hive、键路径、值名、值数据、最后写入时间（可得时）。
- 执行痕迹表：程序、路径、运行次数、最后运行时间、来源。
- 持久化清单：类型、名称、命令/路径、启用状态、来源。
- 归一化时间线（CSV/JSON）路径。
- 矛盾与缺口清单。

## 证据引用要求

- 每条发现引用原始 hive/EVTX/MFT 路径与 SHA-256，并写工具事件 ID。
- Event ID 必须与记录中的 `EventID` 一致；不要合并不同通道的同名事件。
- 注册表引用写完整键路径与值名；Amcache 引用写条目 SHA-1 与来源文件。
- 时间戳保留原始值与时区，换算值单独标注。

## 失败处理

- EVTX 损坏：记录通道与错误，尝试 `win.evtx` 的容错模式或导出可读记录；不可读部分列入局限。
- hive 被锁定/事务日志未合并：先复制到 `work/`，用 `.LOG1/.LOG2` 重放后再解析；原始证据不动。
- `win.*` 工具缺失：记录 `TOOL_MISSING`，建议 `doctor`；不要用字符串搜索冒充结构化解析。
- 结果过多：按时间窗、账户、路径白名单过滤；完整结果落盘，上下文只留摘要。
- 时区无法确定：所有时间标注「时区未知」，不要强行套用本地时区。
