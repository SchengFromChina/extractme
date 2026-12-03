---
name: pcap-triage
description: PCAP 流量初筛：会话、DNS、HTTP/SMB 对象、TLS 元数据、C2 与数据外传线索。
version: "1.0.0"
requires_tools:
  - evidence.add
  - evidence.verify
  - pcap.summary
  - pcap.flows
  - pcap.objects
  - ioc.extract
  - hash.file
  - vt.lookup
requires_mcp: []
applies_to:
  - pcap
  - network
  - traffic
  - dns
  - http
outputs:
  - capture_summary
  - conversation_table
  - dns_findings
  - extracted_objects
  - c2_candidates
  - iocs
---

# PCAP 流量初筛

## 适用条件

- 已有 pcap/pcapng 抓包，目标是识别主机、协议、会话、可疑外联、C2 与导出对象。
- 已知抓包位置（镜像、镜像口、主机）与时间范围；未知时先记录。
- 不适用于解密后的应用层日志分析；TLS 内容不可见时只能做元数据判断。

## 步骤

1. **登记与校验**：`evidence.add` 登记 pcap，`evidence.verify` 校验 SHA-256 与大小；记录抓包起止时间、时区、接口。
2. **概要**：`pcap.summary(path)` 获取包数、时间范围、协议层级、平均速率、截断包比例。
3. **会话**：`pcap.flows(path)` 输出五元组会话，按字节数、包数、持续时间排序。标出非常用端口、长连接、周期心跳、内外网大量传输。
4. **DNS**：从 flows/objects 结果提取查询名、响应码、TTL、解析 IP。关注 DGA 特征、超长标签、TXT 滥用、非常用 TLD、内部域名外带。
5. **HTTP/SMB 对象**：`pcap.objects(path, proto="http")` 与 `proto="smb"` 导出对象到 `work/exports/<节点>/`；对每个对象 `hash.file` 记录 SHA-256，必要时交给 `malware-static-triage`。
6. **TLS/协议元数据**：提取 SNI、证书主题/颁发者、JA3（工具支持时）、User-Agent、SMB 命令与文件名。不要声称能看到加密内容。
7. **C2 初筛**：结合周期、固定 URI、罕见 UA、直连 IP、非标准端口、DNS 隧道特征、上传/下载比例，给出候选并标注置信度。
8. **威胁情报**：对 IOC 调用 `vt.lookup`（需 Key）或本地规则；记录查询时间与结果，未配置时写 `unknown`，不要用记忆替代。
9. **IOC 汇总**：`ioc.extract` 提取 IP、域名、URL、哈希、文件名；与主机侧进程/网络表交叉引用。
10. **时间线**：把首次/末次通信、对象下载、DNS 查询归一化后交给 `timeline-correlation`。

## 输出

- 抓包概要：包数、时间范围、协议分布、截断比例。
- 会话表：源/目的、端口、协议、包数、字节数、持续时间、方向。
- DNS 发现与可疑域名。
- 导出对象清单：协议、文件名、来源会话、SHA-256。
- C2/外传候选：判据、置信度、证据引用。
- IOC 表与主机侧关联结果。

## 证据引用要求

- 引用 pcap 路径与 SHA-256；引用具体流时写五元组与帧号/时间戳（工具支持时）。
- 导出对象必须引用 `work/exports/...` 路径与 SHA-256。
- 不得把「未观察到」写成「不存在」；限定抓包时间窗与接口。
- 威胁情报结论注明查询时间、数据源与命中字段，不复制受限内容。

## 失败处理

- 抓包截断（snaplen）导致内容缺失：记录截断比例，只做头部/元数据结论。
- 大文件导致工具超时：按时间窗或 BPF 过滤拆分，记录过滤表达式；不要抽样后冒充全量。
- 解密失败/无密钥：明确只能分析元数据，不猜测明文。
- `pcap.objects` 无对象：检查协议与端口，记录「未导出」而非「无传输」。
- `vt.lookup` 未配置或限流：记录 `unknown`/错误码，不阻断本地分析。
