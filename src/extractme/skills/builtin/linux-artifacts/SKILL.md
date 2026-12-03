---
name: linux-artifacts
description: Linux 主机取证：auth.log、bash history、cron、systemd、SSH、账户与持久化线索。
version: "1.0.0"
requires_tools:
  - evidence.add
  - evidence.verify
  - disk.ls
  - disk.extract
  - disk.timeline
  - hash.file
  - read
  - grep
requires_mcp: []
applies_to:
  - linux
  - host
  - artifacts
  - ssh
outputs:
  - auth_findings
  - persistence_inventory
  - user_account_changes
  - command_history
  - normalized_timeline
---

# Linux 主机伪影解析

## 适用条件

- 已有 Linux 磁盘镜像、rootfs 导出或 `/var/log` 采集包，目标是登录、提权、持久化、横向与命令历史。
- 文件系统已识别 offset，或已有可读的目录树。
- 不适用于仅内存镜像的进程分析（用 `memory-triage`）。

## 步骤

1. **登记与校验**：`evidence.add` / `evidence.verify` 记录镜像或采集包哈希；确认采集时间、发行版、主机名（可从 `/etc/os-release`、`/etc/hostname` 读取）。
2. **账户与权限**：读取 `/etc/passwd`、`/etc/shadow`（只记录哈希类型与异常账户，不输出完整哈希）、`/etc/group`、`/etc/sudoers`、`/etc/sudoers.d/*`。关注 UID 0 非 root 账户、新增账户、空密码、异常 sudo 规则。
3. **认证日志**：解析 `/var/log/auth.log`、`/var/log/secure`、`/var/log/wtmp`、`/var/log/btmp`、`/var/log/lastlog`。关注失败登录暴破、成功登录后的提权、SSH 公钥登录、异常来源 IP。
4. **SSH**：检查 `/etc/ssh/sshd_config`（PermitRootLogin、PasswordAuthentication、AuthorizedKeysFile）、各用户 `~/.ssh/authorized_keys`、`known_hosts`、`~/.ssh/config`。记录新增或异常公钥的指纹与注释。
5. **持久化**：检查 `/etc/cron*`、用户 crontab、`/etc/systemd/system/*.service|*.timer`、`/lib/systemd/system` 的异常单元、`/etc/rc.local`、`/etc/init.d`、`/etc/profile*`、`/etc/bash.bashrc`、用户 `.bashrc`/`.profile`、`/etc/ld.so.preload`、`/etc/ld.so.conf.d`。记录文件内容哈希。
6. **命令历史**：提取各用户 `.bash_history`、`.zsh_history`、`.python_history`、`.mysql_history`；注意历史可能被清空或伪造，记录文件 mtime 与大小。时间戳缺失时标注「无时间」。
7. **临时目录与落地文件**：`disk.ls` 查看 `/tmp`、`/var/tmp`、`/dev/shm`、`/run`、用户下载目录；对 ELF/脚本用 `hash.file` 记录，必要时交给 `malware-static-triage`。
8. **日志与审计**：检查 `/var/log/syslog`、`messages`、`kern.log`、`audit/audit.log`、`journal`（若存在）。关注服务启动、内核模块、计划任务执行。
9. **时间线**：用 `disk.timeline` 或现有 bodyfile 生成时间线；把账户、SSH、cron、systemd 事件归一化后交给 `timeline-correlation`。

## 输出

- 账户与 sudo 异常清单。
- 认证/SSH 登录发现：时间、用户、来源、成功/失败、证据引用。
- 持久化清单：类型、路径、内容摘要、启用状态、文件哈希。
- 命令历史摘要与可疑命令。
- 临时目录可执行文件清单与哈希。
- 归一化时间线与缺口。

## 证据引用要求

- 引用镜像内路径时写 `evidence/<镜像>!<绝对路径>`，并附镜像 SHA-256 与工具事件 ID；提取文件写 `work/exports/...` 与 SHA-256。
- 账户结论引用具体文件与行号；不要只写「发现异常账户」。
- 公钥引用指纹（SHA-256）与文件路径，不粘贴完整公钥以外的无关内容。
- 历史命令保持原样，注明可能被清空/伪造；不要补全命令参数。

## 失败处理

- 镜像未挂载且没有 `disk.extract`：先按 `disk-image-triage` 找 offset，再提取目标文件；不要假设路径存在。
- 日志轮转/压缩：记录 `.gz`/`.xz` 文件并解压到 `work/`，保留原文件哈希。
- 日志缺失：明确写「未发现/未采集」，不要据此推断「未发生」。
- 账户文件损坏：记录错误，改用备份或 `/etc/passwd-`，标注来源。
- 历史文件为空：记录大小与 mtime，标注可能被清理，不作为反证。
