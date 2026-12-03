# ExtractMe 取证工具包（forensic pack）

本文件对应 `src/extractme/tools/forensic/`。工具名严格遵循 `docs/DESIGN.md §7.1`，
统一注册在 `register_forensic_tools(registry)` 中，`pack="forensic"`。

## 1. 输入引用与路径规则

所有接受文件参数的工具都支持以下引用形式：

| 形式 | 示例 | 说明 |
|---|---|---|
| 证据 ID | `E001` | 通过 `EvidenceService.get()` 解析为只读证据路径 |
| 证据相对路径 | `evidence/case.E01` | 只允许 `evidence/` 内，且拒绝 `..`、符号链接逃逸 |
| 工作区相对路径 | `exports/B0/report.json`、`work/notes/a.txt` | 自动补 `work/` 前缀 |
| 案件内绝对路径 | `D:\cases\CASE-2026-001\work\samples\a.bin` | 仅允许案件 `work/` 或 `evidence/` 下 |

`common.resolve_input()` 的查找顺序为：证据 ID → `evidence/` → `work/`。
证据文件只读：工具不会向 `evidence/` 写入任何内容。

磁盘工具（`disk.*`）的 `offset` **始终是扇区偏移**（512 字节/扇区，默认 `0`）。
如果镜像有 MBR/GPT，先调用 `disk.partitions` 获取每个分区的 `start_sector`，再把它传给
`disk.fsstat` / `disk.ls` / `disk.extract` / `disk.timeline` / `disk.carve`。

## 2. 工具清单

### 证据

| 工具 | 说明 | 关键参数 |
|---|---|---|
| `evidence.add` | 复制入 `evidence/`、计算 SHA-256、识别格式、写案件清单 | `path`、`kind?`、`note?` |
| `evidence.verify` | 校验大小与 SHA-256；`full=false` 只比大小 | `id`/`evidence_id`、`full?` |
| `evidence.list` | 列出已登记证据 | 无 |

### 磁盘（pytsk3，用户态只读）

| 工具 | 说明 | 关键参数 |
|---|---|---|
| `disk.partitions` | MBR/GPT 分区表；裸文件系统会返回 offset=0 的提示分区 | `evidence_id`/`id`/`path` |
| `disk.fsstat` | 文件系统块大小、inode 范围、标志等 | `offset`（扇区） |
| `disk.ls` | 列目录；默认过滤已删除条目 | `offset`、`fs_path`、`deleted`、`limit` |
| `disk.extract` | 按 inode 提取到 `exports/<branch>/disk/` | `offset`、`inode`、`out?`、`max_bytes` |
| `disk.timeline` | 递归 bodyfile 时间线（atime/mtime/ctime/crtime），可选 CSV | `offset`、`max_entries`、`write_csv` |
| `disk.carve` | 按签名雕刻 jpg/png/pdf/zip/gzip/7z/PE/ELF/SQLite/EVTX/registry | `offset`、`types?`、`limit`、`max_size` |

`disk.partitions` 在识别不出分区表时会返回 `partition_table=false`，并把 offset 0
可识别的文件系统写入 `partitions[0].filesystem`，不会伪造 MBR/GPT。

### 内存（Volatility 3）

| 工具 | 说明 | 关键参数 |
|---|---|---|
| `mem.run` | 运行白名单插件（`^[A-Za-z0-9_.]+$`），`-r json`，解析结果 | `plugin`、`args?`、`max_rows`、`timeout_sec` |
| `mem.symbols` | 运行 `banners.Banners` 并给出系统/插件建议 | `os?` |

Volatility 解析顺序：`config.forensics.volatility_path` → `vol`/`vol.py`/`volatility3`
→ `python -m volatility3`。全部不可用时返回 `TOOL_MISSING`。

### Windows 产物

| 工具 | 后端 | 说明 |
|---|---|---|
| `win.evtx` | python-evtx | XML 子串/正则查询、limit、可选 JSON 产物 |
| `win.registry` | regipy | 按键路径/内容过滤，返回键值和时间戳 |
| `win.mft` | EZ Tools `MFTECmd` | 导出 CSV 到 `exports/<branch>/win-mft/` |
| `win.prefetch` | EZ Tools `PECmd` | 导出 Prefetch CSV |
| `win.shimcache` | EZ Tools `AppCompatCacheParser` | 导出 Shimcache CSV |
| `win.amcache` | EZ Tools `AmcacheParser` | 导出 Amcache CSV |

EZ Tools 解析顺序：`config.forensics.<tool>_path`（如 `mftexcmd_path`）→
`config.forensics.ez_tools_path` 目录搜索 → `PATH`。`.dll` 版本自动通过 `dotnet` 启动。
未安装时返回 `TOOL_MISSING`，不会尝试自行解析这些格式。

### 网络流量

| 工具 | 后端 | 说明 |
|---|---|---|
| `pcap.summary` | capinfos → tshark | `capinfos -M` 解析为键值；无 capinfos 时退回 `tshark -z io,stat,0` |
| `pcap.flows` | tshark | 五元组聚合包数/字节数/首末时间 |
| `pcap.objects` | tshark | `--export-objects` 导出到 `exports/<branch>/pcap-objects/` |

`tshark` 缺失时返回 `TOOL_MISSING`；可通过 `config.forensics.tshark_path` 指定。
capinfos 会优先使用与 tshark 同目录的同名程序。

### YARA / 哈希 / 字符串 / 签名

| 工具 | 说明 | 关键参数 |
|---|---|---|
| `yara.scan` | `.yar` 文件、规则目录、内联源码；返回 rule/tags/meta/strings 命中 | `rules?`、`timeout_sec`、`limit`、`write_json` |
| `hash.file` | 流式 SHA-256/SHA-1/MD5，默认 SHA-256 | `algorithms?` |
| `strings` | 自研 ASCII + UTF-16LE，支持偏移/最小长度/数量 | `min_len`、`offset`、`limit` |
| `binwalk` | 自研签名扫描：zip/png/jpg/gif/pdf/gzip/7z/RAR/CAB/OLE/PE/ELF/SQLite/EVTX/registry | `offset`、`limit` |

`yara.scan` 的 `rules` 留空时使用 `config.forensics.yara_rules_dir`；规则目录会递归收集
`.yar`/`.yara`。`strings` 对 UTF-16LE 与相邻 ASCII 串的边界做了去重修正。

### 逆向

| 工具 | 后端 | 说明 |
|---|---|---|
| `rev.analyze` | Ghidra headless → rizin → pefile | 函数列表/PE 头、节、导入导出、编译时间、熵、imphash、overlay |
| `rev.decompile` | Ghidra headless / rizin | 无外部工具时返回 `TOOL_MISSING` |
| `rev.xrefs` | Ghidra headless / rizin | 无外部工具时返回 `TOOL_MISSING` |
| `rev.strings` | Ghidra / rizin / pefile | 带文件偏移、RVA、VA 的字符串 |
| `rev.packers` | detect-it-easy（可选）→ pefile | 节名、熵、导入数量、W+X 节、overlay、特征字符串启发式 |

Ghidra 支持：`config.forensics.ghidra_path` 指向 `analyzeHeadless`，或指向 Ghidra 安装目录
（自动查找 `support/analyzeHeadless.bat`）。rizin 通过 `rizin_path` 或 `PATH`。
无外部工具时 `rev.analyze`/`rev.strings` 返回 pefile 静态结果，不伪造函数列表。

### IOC 与威胁情报

| 工具 | 说明 | 关键参数 |
|---|---|---|
| `ioc.extract` | 提取 IPv4/IPv6、域名、URL、email、MD5/SHA1/SHA256、Windows 注册表路径、mutex 风格字符串；去重限流 | `text` 或 `path`/`evidence_id`、`limit`、`write_json` |
| `vt.lookup` | VirusTotal v3 `ip_addresses`/`domains`/`files` | `indicator`、`kind`、`timeout_sec` |

`vt.lookup` 需要环境变量 `VT_API_KEY`；未设置时返回 `PERMISSION`。工具声明
`needs_network=true`，`security.network="deny"` 时由注册表在调用前拦截。

## 3. 产物约定

所有派生文件通过 `WorkspaceService.write_bytes`/`write_text` 写入：

```
work/exports/<branch>/<tool-subdir>/<name>
```

返回的 `artifacts` 元素形如：

```json
{"path": "work/exports/B0/disk/HELLO.TXT", "sha256": "…", "size": 18}
```

同名产物已存在时，`common.write_export()` 会追加 ULID；若遇到已登记版本则使用
`base_version` 覆盖。不会直接 `open()` 写 `work/`。

大文本输出（bodyfile、反编译代码、Volatility JSON、EZ Tools 日志）通过
`base.spill_text()` 落到 `work/.tool-output/`，并在 `ToolOutput.full_output` 返回相对路径。
工具结果中的 `truncated` 表示行数/长度限制或 spill 发生。

## 4. 外部依赖与缺失行为

Python 可选依赖使用 `try/except ImportError` 守卫，缺失不会导致 `extractme` 导入失败：

- `pytsk3` → `disk.*` 返回 `TOOL_MISSING`
- `yara-python` → `yara.scan` 返回 `TOOL_MISSING`
- `pefile` → `rev.*` 的 PE 静态分析返回 `TOOL_MISSING`
- `python-evtx`（导入名 `Evtx`）→ `win.evtx` 返回 `TOOL_MISSING`
- `regipy` → `win.registry` 返回 `TOOL_MISSING`
- `scapy` 不强制依赖；pcap 工具使用 tshark/capinfos

外部二进制：

| 工具 | 配置键 | 缺失时 |
|---|---|---|
| Volatility 3 | `forensics.volatility_path` | `TOOL_MISSING` |
| tshark/capinfos | `forensics.tshark_path` | `TOOL_MISSING` |
| Ghidra | `forensics.ghidra_path` | `rev.decompile`/`rev.xrefs` 为 `TOOL_MISSING` |
| rizin | `forensics.rizin_path` | 同上 |
| EZ Tools | `forensics.<tool>_path` / `forensics.ez_tools_path` | `TOOL_MISSING` |
| detect-it-easy | `forensics.die_path`/`detect_it_easy_path` | 退回 pefile 启发式 |

外部命令统一通过 `asyncio.create_subprocess_exec` 启动，登记 `WorkspaceService.register_proc`；
超时后使用 `taskkill /T /F`（Windows）或进程组 kill（POSIX）终止进程树。

## 5. 示例

```python
from extractme.tools.base import ToolContext
from extractme.tools.forensic import register_forensic_tools
from extractme.tools.base import ToolRegistry

registry = ToolRegistry()
register_forensic_tools(registry)

# 登记证据
await registry.execute("evidence.add", {"path": r"D:\samples\disk.E01", "note": "工作站镜像"}, ctx)

# 分区 → 文件系统 → 列目录
parts = await registry.execute("disk.partitions", {"evidence_id": "E001"}, ctx)
await registry.execute("disk.ls", {"evidence_id": "E001", "offset": 2048, "fs_path": "/"}, ctx)

# 哈希、字符串、IOC
await registry.execute("hash.file", {"path": "samples/suspicious.bin", "algorithms": ["sha256"]}, ctx)
await registry.execute("strings", {"path": "samples/suspicious.bin", "min_len": 8}, ctx)
await registry.execute("ioc.extract", {"path": "notes/report.txt", "write_json": True}, ctx)
```

## 6. 测试

```powershell
uv run pytest -q tests/unit/test_forensic_tools.py
uv run ruff check src/extractme/tools/forensic tests/unit/test_forensic_tools.py
```

单元测试不联网；`vt.lookup` 只验证缺少 `VT_API_KEY` 时的错误路径。测试覆盖工具注册、
哈希、strings/binwalk/ioc、YARA（安装了 yara-python 时）、证据登记/校验、最小 FAT12 镜像的
分区/文件系统/列目录/提取/时间线，以及外部工具缺失时的 `TOOL_MISSING` 封装。
