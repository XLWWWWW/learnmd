# 证据索引（cert-manager 续期）

本目录区分三类东西：

1. **快照派生**：从 2026-10-19 的 `kubectl get -o yaml` 里计算/整理的表格；
2. **配置摘录**：把链路相关的几段配置单独拎出来加注释；
3. **采集计划**：还缺什么、怎么采、能证明什么。

| 文件 | 类型 | 内容 | 数据来源 |
| --- | --- | --- | --- |
| [`certificates-status.md`](certificates-status.md) | 快照派生 | 7 张 Certificate 的身份、状态、四个直接结论 | `../../evidence/certificates.yaml` |
| [`renewal-math.md`](renewal-math.md) | 快照派生 | 反推 `renewalTime = notBefore + 2/3 寿命`，证明走了默认规则 | 同上 |
| [`timeline.md`](timeline.md) | 快照派生 | 2023-01 ~ 2026-10 的关键时间点与三个“同时” | 多份快照 |
| [`dns-chain.md`](dns-chain.md) | 配置摘录 | Corefile / Service / IngressRouteUDP / ClusterIssuer 的串联与死耦合 | `cm-cert-manager.yaml`、`services.yaml`、`traefik-routes.yaml`、`certificates.yaml` |
| [`commands.md`](commands.md) | 采集计划 | 6 组根因候选对应的只读命令与判读方法 | — |

## 未采集（需要补充）

- `Challenge` / `Order` / `CertificateRequest` 的当前对象（最关键，能定位卡在哪一层）
- `cert-manager` controller 的近期日志（含 `--previous`）
- `acme-dns` 的注册信息（`Secret cert-manager/acme-dns` 的 `acmedns.json`，需脱敏）
- 公网 DNS 的实际委派与记录（`dig +trace`）
- `acme-dns` 的 PostgreSQL 后端状态
- 7 个 TLS Secret 里 `tls.crt` 的实际有效期（只读证书，不读私钥）
- controller 的自检出口（Pod → 8.8.8.8:53 / 1.1.1.1:53）
- `cert-manager` Pod 的 `restartCount` / 近期事件

> 这些不是“文档缺字段”，而是“根因还没闭环”。补上后可以把第 8 节的候选收敛成一条，并把本目录的结论从 `[推断]` 升级为 `[证据]`。
