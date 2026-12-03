# ADR-0004：证据只读 + SHA-256 清单 + 哈希链审计

- 状态：已采纳
- 日期：2026-12-03

## 背景

取证结论必须可复核、可追溯；任何自动化都必须证明证据未被修改、操作未被篡改。

## 决策

- `evidence/` 由服务层与路径 jail 双重保护；Bash 对疑似写入 evidence 的命令直接拒绝。
- 证据入库计算 SHA-256、记录大小/mtime/来源，写 `hashes.sha256` 与 `case.toml` 证据清单；Windows 设置只读属性。
- `audit/ledger.jsonl` 每条记录包含 `seq/ts/actor/action/target/before/after/detail/prev_hash/hash`，`hash = SHA256(canonical_json(record_without_hash))`。
- 默认只记录哈希/摘要，不记录完整提示词/模型输出；可通过 `audit.full_content=true` 开启。
- `extractme audit verify` 重算链，发现篡改定位 seq。

## 后果

- 审计账本只追加，不修复、不删除；删除账本会破坏链，报告会标记失败。
- 外部工具输出仍可能包含敏感信息；工具输出落盘在 `work/.tool-output/`，需按案件规范清理/归档。
