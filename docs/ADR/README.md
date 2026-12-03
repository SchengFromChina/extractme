# 架构决策记录

| ADR | 决策 |
|---|---|
| [0001](0001-python-textual-sqlite.md) | Python 3.12 + Textual + asyncio + SQLite(WAL) |
| [0002](0002-shared-workspace-cas.md) | 共享 `work/` + 版本登记/CAS，而非 git worktree |
| [0003](0003-left-right-tree-canvas.md) | 自绘左→右 tidy tree，而非嵌套 Rich 容器 |
| [0004](0004-evidence-audit-chain.md) | 证据只读 + SHA-256 清单 + 哈希链审计 |
| [0005](0005-reviewer-tree-ops.md) | Reviewer 动态分支与原子树操作 |
