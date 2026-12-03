---
name: chain-of-custody
description: 证据保管链：登记、哈希、校验、移交记录、只读约束与完整性报告。
version: "1.0.0"
requires_tools:
  - evidence.add
  - evidence.verify
  - hash.file
  - ws_status
  - ws_history
  - ws_diff
  - write
requires_mcp: []
applies_to:
  - custody
  - evidence
  - integrity
  - chain
outputs:
  - evidence_manifest
  - custody_log
  - integrity_report
  - hash_verification
---

# 证据保管链

## 适用条件

- 案件开始、证据入库、证据移交、报告前复核，或怀疑证据被改动时。
- 适用于磁盘镜像、内存镜像、PCAP、日志包、样本与导出物。
- 不替代组织法定保管流程；本 Skill 产出的是案件内可审计记录。

## 步骤

1. **入库登记**：调用 `evidence.add(path, type?, note?)`，记录证据 ID、原始路径、类型、大小、SHA-256、来源、采集人、采集时间、备注。分段镜像记录全部段。
2. **独立复核**：用 `hash.file(path)` 或系统 `sha256sum` 重新计算，和登记值比对；`evidence.verify(id, full=true)` 做全量校验。记录两次结果与工具版本。
3. **只读确认**：确认证据目录未被工作区写入；检查 `ws_status` 是否有 `evidence/` 下的版本记录。任何写入痕迹都要报告。
4. **保管记录**：在 `work/custody/<案件>/custody.md` 追加事件：时间、操作人、动作（登记/校验/移交/复制/导出）、证据 ID、哈希、目的地、备注。使用 `write` 时带 `base_version`。
5. **移交**：记录移交人、接收人、时间、介质/路径、哈希复核结果、授权依据。没有复核哈希的移交不算完成。
6. **派生文件**：每个导出物记录来源证据、工具、参数、输出路径、SHA-256。派生文件不得覆盖原始证据。
7. **报告前复核**：对报告中引用的每个哈希重新校验；不一致的条目从结论中移除并标记。
8. **完整性报告**：汇总证据清单、校验通过/失败、未校验项、异常与建议。

## 输出

- 证据清单：ID、路径、类型、大小、SHA-256、来源、登记时间。
- 保管日志：时间线形式，含操作人、动作、哈希、备注。
- 完整性报告：通过/失败/未校验统计与异常说明。
- 派生文件清单与来源映射。

## 证据引用要求

- 每个哈希引用必须带算法标识（`sha256:`）与来源文件路径。
- 移交记录引用双方签署/确认信息；缺失时写 `unknown`。
- 不得用「已校验」代替具体哈希与校验时间。
- 引用派生文件时同时引用原始证据与工具事件 ID。

## 失败处理

- 哈希不一致：立即停止使用该证据，保留现状，记录期望值与实际值，提交 `review_request`。
- 证据路径不可读/权限不足：记录 `PERMISSION`，不要复制到未授权位置。
- 分段缺失：列出缺失段与已有段，禁止拼接不完整镜像。
- 保管记录缺失：标注「记录不完整」，不要事后补写虚假时间。
- `write` 冲突（`STALE_WRITE`/`BUSY`）：先 `ws_status`/`ws_diff`，合并或新建文件，不覆盖他人记录。
