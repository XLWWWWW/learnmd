# 时间线：从“正常续期”到“全部过期且卡住”

> 来源：`certificates.yaml`、`cm-cert-manager.yaml`、`workloads.yaml`、`services.yaml`、`traefik-routes.yaml`、`pods-summary.txt`（均为 2026-10-19 快照）。
> 时间均为 UTC。标 `[推断]` 的条目是根据字段关系推出来的。

| 时间 | 事件 | 依据 |
| --- | --- | --- |
| 2023-01-21 09:10:50 | `cert-manager/acmedns` ConfigMap 创建（acme-dns 主配置） | `configmap-acmedns.yaml` |
| 2023-01-21 09:18:26 | `acmedns` Deployment 创建（2 副本） | `deployment-acmedns.yaml` |
| 2023-01-21 09:29:24 | `acmedns` Service 创建（ClusterIP `192.168.170.105`，53→5353，80→8080） | `service-acmedns.yaml` |
| 2023-01-21 11:24:53 | `cert-manager` / `cainjector` / `webhook` Deployment、Service、webhook 配置创建 | `workloads.yaml`、`services.yaml` |
| 2023-01-21 12:57:50 | `letsencrypt-staging` ACME 账号注册成功 | `clusterissuer-letsencrypt-staging.yaml` |
| 2023-01-22 11:30:59 | `letsencrypt` ClusterIssuer 创建 | `clusterissuer-letsencrypt.yaml` |
| 2023-01-22 11:31:00 | `letsencrypt` ACME 账号注册成功（acct/928333637） | 同上 `status.acme.uri` |
| 2023-01-22 11:41:06/07 | `acmedns-coredns` ConfigMap / Deployment 创建（2 副本，Corefile 见正文） | `configmap-acmedns-coredns.yaml` |
| 2023-01-22 13:28:57 | `ui-crdb` Certificate 创建 | `certificate-crdb-tenant-ui-crdb.yaml` |
| 2023-01-30 10:11:29 | `coder` Certificate 创建 | `certificate-shopee-operating-coder.yaml` |
| 2023-02-07 07:47:16 | `tooljet` Certificate 创建 | `certificate-shopee-operating-tooljet.yaml` |
| 2023-02-10 10:42:27 | `reposilite` Certificate 创建 | `certificate-reposilite-reposilite.yaml` |
| 2024-01-30 12:00:00 | `mattermost` Certificate 创建 | `certificate-shopee-operating-mattermost.yaml` |
| 2024-09-14 11:16:51 | `proxy` Certificate 创建 | `certificate-shopee-operating-proxy.yaml` |
| 2025-07-11 ~ 2025-07-28 | **最后一轮成功签发**：7 张证的 `notBefore` 落在这个窗口 | 各 Certificate `status.notBefore` |
| 2025-09-09 ~ 2025-09-23 | **续期应触发**：`renewalTime` 落在这个窗口（第 60 天） | 各 Certificate `status.renewalTime` |
| 2025-09 ~ 2025-10 | 7 张证逐张进入续期并失败；没有 `revision` 增长 | `failedIssuanceAttempts`、`revision` |
| 2025-10-09 ~ 2025-10-26 | **全部过期**：7 张证的 `notAfter` 落在这个窗口 | 各 Certificate `status.notAfter` |
| 2025-10-21 08:23:03 | `mattermost` 第一个被标记 `Ready=False/Expired` | `certificate-shopee-operating-mattermost.yaml` |
| 2025-10-22 01:54 ~ 02:13 | `ui-crdb`、`coder`、`proxy` 被标记 `Expired` | 各 Certificate |
| 2025-10-22 02:17:55 | `mattermost` 上出现 `cert-manager.io/force-renewal=true` + `renew-attempt=1761099475` | 注解；时间由 epoch 换算 |
| 2025-10-22 02:40:37 | `n8n` Certificate 被创建（此时旧证书已过期） | `certificate-shopee-operating-n8n.yaml` |
| 2025-10-23 02:44:19 | `cert-manager` Deployment 模板 `kubectl.kubernetes.io/restartedAt` 更新（有人重启过控制器） | `deployment-cert-manager.yaml` |
| 2025-10-31 13:43 | `reposilite`、`tooljet` 最后被标记 `Expired` | 各 Certificate |
| 2026-09-22 09:49:56 | `cert-manager` Deployment 的 `Available` 条件发生转移（Pod 重启/重新调度） | `deployment-cert-manager.yaml` `status.conditions` |
| 2026-09-22 09:50:07~08 | **7 张证在同一秒级窗口全部刷新 `lastFailureTime`** | 各 Certificate `status.lastFailureTime` |
| 2026-09-23 17:50:07~08 | **7 张证同时进入 `Issuing=True/Renewing`**（约 32 小时后） | 各 Certificate `status.conditions` |
| 2026-10-19 | 快照采集；状态仍停在“过期 + Renewing”，没有新 revision | 本目录 / `../../evidence/` |
| 2026-10-19 | 距最早过期（2025-10-09）约 375 天，距最晚过期（2025-10-26）约 358 天 | 计算 |

## 三个关键“同时”

1. **续期触发时间分散**（2025-09-09 ~ 09-23，14 天），说明 7 张证不是同一时刻到期的；但**全部失败**。
2. **第一次大规模失败集中在 2026-09-22 09:50:07/08**（2 秒内），紧跟在控制器 09:49:56 恢复可用之后。`[推断]` 控制器启动后会重新入队所有 Certificate，到期的会立即重试；这解释了“同一秒全部失败”，而共享链路仍然是坏的。
3. **2026-09-23 17:50:07/08 又同时进入 Renewing**（2 秒内）；之后到快照没有任何新的失败回写，像是有一轮 issuance 卡住。

> `[推断]` 2025-09 的逐张失败说明问题不是“并发”才出现的；2026-09 的同一秒失败说明还存在一个**所有证书共用**的依赖。两者可以同时成立：共享链路先坏，失败后的重试再被单 TXT 槽位的并发放大。
