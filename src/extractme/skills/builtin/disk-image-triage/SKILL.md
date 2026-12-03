---
name: disk-image-triage
description: 磁盘镜像首轮分诊：分区、文件系统、目录、删除文件、提取与时间线，适用于 E01/raw/VMDK/VHD。
version: "1.0.0"
requires_tools:
  - evidence.add
  - evidence.verify
  - disk.partitions
  - disk.fsstat
  - disk.ls
  - disk.extract
  - disk.timeline
  - disk.carve
  - hash.file
  - shell
requires_mcp: []
applies_to:
  - disk
  - image
  - filesystem
  - windows
  - linux
outputs:
  - partition_table
  - filesystem_summary
  - deleted_file_list
  - bodyfile_timeline
  - extracted_artifacts
---

# 磁盘镜像首轮分诊

## 适用条件

- 已登记 E01/Ex01、raw/dd、VMDK 或 VHD 镜像，目标是快速确定分区布局、文件系统、用户目录、删除文件与可疑落地文件。
- 证据已做写保护或只读打开；镜像分段齐全。
- 不适用于内存镜像、单纯日志包或已挂载的活体系统（改用 `memory-triage` / `windows-artifacts` / `linux-artifacts`）。

## 步骤

1. **登记与校验**：调用 `evidence.add(path, type?, note?)` 登记镜像，记录 SHA-256、大小、来源。随后 `evidence.verify(id, full=false)` 做快速校验；报告前再 `full=true`。
2. **读取分区表**：调用 `disk.partitions(id)`。记录每段起始扇区、长度、类型。后续所有工具显式传 `offset`，禁止猜测。
3. **文件系统摘要**：对每个可识别分区调用 `disk.fsstat(id, offset)`，记录文件系统类型、簇大小、卷标、时间范围。
4. **目录概览**：从根目录开始 `disk.ls(id, offset, path="/")`；重点检查 `Users`/`home`、`Windows\Temp`、`ProgramData`、`/tmp`、`/var/tmp`、`/dev/shm`、回收站、浏览器下载目录。需要递归时逐层调用，避免一次输出过大。
5. **删除文件**：对关键目录调用 `disk.ls(..., deleted=true)`。记录 inode、文件名、父目录、删除状态；不要仅凭文件名判定恶意。
6. **选择性提取**：只对与目标相关的 inode 调用 `disk.extract(id, offset, inode, out)`，输出到 `work/exports/<节点>/`。提取后立刻 `hash.file(path)` 记录哈希。原始镜像保持只读。
7. **雕刻补充**：仅当文件系统损坏或关键文件被删除且未残留时，使用 `disk.carve(id, offset, types)`；雕刻结果噪音大，必须二次验证文件类型与内容。
8. **时间线**：调用 `disk.timeline(id, offset)` 生成 bodyfile。若环境有 `mactime`，用 `shell` 在 `work/` 下生成可读时间线；记录命令与参数。统一使用案件时区，并保留原始 UTC。
9. **关联**：把提取物交给 `windows-artifacts`、`linux-artifacts`、`timeline-correlation` 或 `malware-static-triage`，不要在本 Skill 内做深度逆向。

## 输出

- 分区表：序号、起始扇区、长度、类型、文件系统、offset。
- 文件系统摘要：类型、卷标、簇大小、时间范围、异常标志。
- 目录与删除文件清单：路径、inode、大小、mtime、deleted。
- 提取产物清单：源 inode、输出路径、SHA-256、用途。
- bodyfile/时间线路径与生成命令。
- 初步可疑点与下一步建议，逐条附证据引用。

## 证据引用要求

- 每条结论引用 `evidence/<镜像>` 或 `work/exports/<节点>/<文件>`，并附 SHA-256 与工具事件 ID。
- 引用分区/文件系统结论时必须写 `offset`；引用文件时必须写 inode 或完整路径。
- 时间线条目保留原始时间戳与来源工具，不得只写换算后的本地时间。
- 不得引用未实际提取的文件内容；预览片段注明「片段」。

## 失败处理

- `evidence.verify` 哈希或大小不符：立即停止，标记证据完整性异常，提交 `review_request`。
- E01 分段缺失或顺序错误：停止读取，记录缺失段，不要用不完整镜像下结论。
- `TOOL_MISSING`（pytsk3/SleuthKit）：记录缺失工具，建议运行 `doctor`；可退回 `disk.carve` 做有限初筛。
- 文件系统不支持或损坏：记录错误，改用 `disk.carve`，并在报告中标注覆盖范围。
- 输出过大：先落盘到 `work/exports/`，上下文只保留路径、摘要与前 80 行。
- 任一提取失败：记录 inode、offset、错误码，不把失败文件计入覆盖。
