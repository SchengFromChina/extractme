# ADR-0005：Reviewer 动态分支与原子树操作

- 状态：已采纳
- 日期：2026-12-03

## 背景

多方案不确定时需要并行试错，但 Worker 自我评分不可靠；分支爆炸、预算超支和回退误伤是主要风险。

## 决策

- Worker 只能提交 `review_request`；树操作仅 Reviewer 与用户可发起。
- Reviewer 输出严格 JSON（`review_id/tree_revision/summary/evidence/scores/ops`），ops 支持 `add/prune/rollback/switch/note`。
- `TreeOpsService` 先对整个批次做模拟校验（存在性、扇出、深度、存活分支、预算、切换次数、checkpoint 归属），任一失败整批拒绝；通过后按数组顺序执行。
- 剪枝保留产物到 `work/.pruned/<node>/`，取消子进程/租约；回退调用工作区 surgical restore。
- 默认 `auto_add=true`、`auto_prune=false`；剪枝/回退/最终报告需要人工确认。

## 后果

- Reviewer 不能通过一次非法批次破坏树；错误会以 `review.invalid` 事件呈现。
- 树操作与文件恢复不是跨存储的严格两阶段事务；回退失败会隔离冲突并保留报告，需人工复核。
- 启发式 Reviewer 在 LLM 输出不可解析时兜底，但自动剪枝默认关闭。
