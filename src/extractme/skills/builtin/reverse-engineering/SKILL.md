---
name: reverse-engineering
description: 二进制逆向初筛：Ghidra 函数梳理、字符串定位、交叉引用、伪代码审阅与行为归纳。
version: "1.0.0"
requires_tools:
  - evidence.add
  - evidence.verify
  - hash.file
  - rev.packers
  - rev.analyze
  - rev.strings
  - rev.xrefs
  - rev.decompile
  - yara.scan
requires_mcp: []
applies_to:
  - reverse
  - reversing
  - malware
  - binary
  - ghidra
outputs:
  - binary_metadata
  - function_inventory
  - suspicious_functions
  - xref_findings
  - behavior_summary
  - iocs
---

# 二进制逆向初筛

## 适用条件

- 已有 PE/ELF/Mach-O/固件二进制，需要理解入口、关键函数、API 调用与行为，而不是仅做字符串扫描。
- 已按 `malware-static-triage` 完成哈希、查壳与初步 IOC；样本可能加壳时先记录，不要直接进入深层反编译。
- 分析在 `work/` 副本或 Ghidra 工程中进行，原始样本只读。

## 步骤

1. **准备副本**：`hash.file` 记录原始样本 SHA-256；把副本放到 `work/re/<节点>/`，Ghidra 工程也放该目录。不要在原证据路径创建工程或修改文件。
2. **查壳与架构**：`rev.packers(path)` 确认架构、位数、端序、壳/编译器。加壳或混淆严重时记录限制，避免把解包 stub 当业务逻辑。
3. **自动分析**：`rev.analyze(path)` 生成函数列表、导入/导出、节区与入口点。记录工具版本与工程名。
4. **带地址字符串**：`rev.strings(path)` 获取字符串及其虚拟地址；把 URL、IP、互斥体、注册表路径、命令行、错误信息映射到引用函数。
5. **定位关键函数**：从入口点、导出表、TLS 回调、服务入口、`WinMain`/`DllMain` 开始。优先关注：
   - 内存操作：`VirtualAlloc`、`VirtualProtect`、`WriteProcessMemory`、`CreateRemoteThread`、`NtMapViewOfSection`。
   - 执行与加载：`CreateProcess`、`ShellExecute`、`LoadLibrary`、`GetProcAddress`、`LdrLoadDll`。
   - 网络：`InternetOpen`、`WinHttp*`、`WSA*`、`connect`、`send`、`recv`。
   - 加密/编码：`Crypt*`、`BCrypt*`、RC4/AES 常量、Base64 表。
   - 持久化：Run 键、服务、计划任务、WMI 字符串。
   - 反分析：`IsDebuggerPresent`、`CheckRemoteDebuggerPresent`、时序检查、VM 产物字符串。
6. **交叉引用**：对每个可疑 API/字符串调用 `rev.xrefs(path, address)`，确认调用链与参数来源。记录调用者函数地址、调用点地址。
7. **伪代码审阅**：只对已定位的关键函数调用 `rev.decompile(path, function)`，逐个阅读，记录参数、返回值、错误处理与数据流。不要一次性反编译全部函数。
8. **行为归纳**：把「字符串 → xref → 函数 → API 调用 → 参数」串成证据链；区分已确认行为、可能行为、无法确定。
9. **IOC 与规则**：整理 URL/IP/域名/互斥体/注册表/文件路径；必要时用 `yara.scan` 验证家族特征。不要仅凭单个字符串定性家族。
10. **交接**：把函数地址、工程路径、关键伪代码片段、行为结论与局限交给 `report-writing` 或 `malware-static-triage`。

## 输出

- 二进制元数据：架构、位数、入口点、节区、编译器/壳、哈希。
- 函数清单：地址、名称（自动/人工）、大小、调用者数量。
- 可疑函数表：地址、行为、关键 API、字符串引用、xref。
- 关键伪代码摘要（不粘贴大段反编译全文）。
- 行为链与 MITRE 映射候选。
- IOC 与未解析区域/局限。

## 证据引用要求

- 引用样本路径与 SHA-256；引用函数写 `path!0xADDRESS` 或 Ghidra 工程中的稳定名称，并注明基址。
- 每个行为结论至少引用一个 xref、字符串地址或 API 调用点。
- 伪代码片段注明函数地址与反编译器版本；不要改写地址。
- 推测的家族归属注明「推测」与依据，不引用未实际查询的情报。

## 失败处理

- Ghidra headless 启动失败：记录 JDK/工程错误，检查 `doctor`；不要改用未授权工具。
- 自动分析超时：缩小范围或只分析入口/导出；记录未分析函数比例。
- 反编译失败：改用反汇编/字符串/xref 证据，标注「未反编译」。
- 加壳/虚拟化保护：记录保护类型与熵，停止深层结论，建议动态分析。
- 地址空间不确定（PIE/ASLR）：统一使用镜像基址并注明；不要混用运行时地址。
