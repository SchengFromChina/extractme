# ADR-0002：共享 `work/` + 版本登记/CAS，而不是 git worktree 隔离

- 状态：已采纳
- 日期：2026-12-03

## 背景

多分支需要共享证据派生文件与笔记，同时允许并发试错和回退。目录隔离会让分支看不到彼此成果；git worktree 会复制工作区且难以处理大二进制/外部工具写入。

## 决策

- 所有分支共用 `work/`。
- 写入前 `claim(path, base_version, ttl)`：版本不匹配返回 `STALE_WRITE`，租约被其他分支持有返回 `BUSY`。
- 文本冲突优先 `git merge-file` 三方合并（base=读取版本，ours=本分支，theirs=当前版本）；失败则隔离到 `work/.conflicts/<branch>/<ts>/`。
- 回退按 checkpoint 中本分支最后写入版本做 CAS：当前版本等于本分支最后写入才恢复；否则隔离，绝不覆盖其他分支。
- 二进制不自动合并；大文件（>16MB）视为不可变，只能新建文件。

## 后果

- 分支可以复用彼此的产物，回退安全。
- 依赖调用方遵守 `base_version`；Bash 直接写文件通过执行前后快照归因为 `external`，不能完全阻止绕过。
- 冲突不会丢数据，但需要 Reviewer/人工选择 rebase/fork。
