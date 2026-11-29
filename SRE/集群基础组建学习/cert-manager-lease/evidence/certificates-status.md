# Certificate 现状表（2026-10-19 快照）

> 数据来源：[`../../evidence/certificates.yaml`](../../evidence/certificates.yaml)（2026-10-19 `kubectl get certificate,clusterissuer -A -o yaml`）。
> 时间字段原样保留 UTC；`[推断]` 是根据字段关系得出的判断，`[待验证]` 需要补充证据。

## 1. 身份与声明

| 命名空间 | Certificate | `spec.dnsNames` | `spec.secretName` | issuerRef | 创建时间 |
| --- | --- | --- | --- | --- | --- |
| `crdb-tenant` | `ui-crdb` | `1.ui.crdb.dv.shopee.io` | `ui-crdb-tls` | `ClusterIssuer/letsencrypt` | 2023-01-22T13:28:57Z |
| `reposilite` | `reposilite` | `mvn.dv.shopee.io` | `reposilite-tls` | `ClusterIssuer/letsencrypt` | 2023-02-10T10:42:27Z |
| `shopee-operating` | `coder` | `coder.dv.shopee.io`, `*.coder.dv.shopee.io` | `coder-tls` | `ClusterIssuer/letsencrypt` | 2023-01-30T10:11:29Z |
| `shopee-operating` | `mattermost` | `mm.dv.shopee.io`, `*.mm.dv.shopee.io` | `mattermost-tls` | `ClusterIssuer/letsencrypt` | 2024-01-30T12:00:00Z |
| `shopee-operating` | `n8n` | `n8n.dv.shopee.io` | `n8n-tls` | `ClusterIssuer/letsencrypt` | 2025-10-22T02:40:37Z |
| `shopee-operating` | `proxy` | `p.dv.shopee.io`, `*.p.dv.shopee.io` | `proxy-tls` | `ClusterIssuer/letsencrypt` | 2024-09-14T11:16:51Z |
| `shopee-operating` | `tooljet` | `tj.dv.shopee.io` | `tooljet-tls` | `ClusterIssuer/letsencrypt` | 2023-02-07T07:47:16Z |

- 7 张证都**没有** `spec.renewBefore`、`spec.duration`、`spec.privateKey`。
- 3 张带 wildcard（`coder`、`mattermost`、`proxy`），这决定了**必须用 DNS-01**（HTTP-01 不能签 wildcard）。
- `n8n` 创建于 2025-10-22，晚于它自己记录的 `notAfter`（2025-10-11），`status` 里也没有 `revision`。`[推断]` 这是“旧 Secret 还在、Certificate 对象被重建后直接接管了旧证书”的状态，不是一次新的成功签发。

## 2. 状态（快照当时）

| Certificate | Ready | 最后失败次数 | lastFailureTime | notBefore | notAfter | renewalTime | revision | nextPrivateKeySecretName |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `ui-crdb` | `False/Expired` @2025-10-22T01:54:49Z | 17 | 2026-09-22T09:50:08Z | 2025-07-11T21:06:42Z | 2025-10-09T21:06:41Z | 2025-09-09T21:06:41Z | 17 | `ui-crdb-v5zlf` |
| `reposilite` | `False/Expired` @2025-10-31T13:43:51Z | 18 | 2026-09-22T09:50:08Z | 2025-07-28T19:12:57Z | 2025-10-26T19:12:56Z | 2025-09-26T19:12:56Z | 16 | `reposilite-fdsq6` |
| `coder` | `False/Expired` @2025-10-22T01:54:58Z | 16 | 2026-09-22T09:50:07Z | 2025-07-17T20:04:24Z | 2025-10-15T20:04:23Z | 2025-09-15T20:04:23Z | 16 | `coder-z77mn` |
| `mattermost` | `False/Expired` @2025-10-21T08:23:03Z | 17 | 2026-09-22T09:50:07Z | 2025-07-23T02:38:58Z | 2025-10-21T02:38:57Z | 2025-09-21T02:38:57Z | 10 | `mattermost-7ksxv` |
| `n8n` | `False/Expired` @2025-10-22T02:40:37Z | 13 | 2026-09-22T09:50:07Z | 2025-07-13T04:58:12Z | 2025-10-11T04:58:11Z | 2025-09-11T04:58:11Z | — | `n8n-pfw6t` |
| `proxy` | `False/Expired` @2025-10-22T02:13:47Z | 15 | 2026-09-22T09:50:08Z | 2025-07-11T05:48:00Z | 2025-10-09T05:47:59Z | 2025-09-09T05:47:59Z | 6 | `proxy-6sd24` |
| `tooljet` | `False/Expired` @2025-10-31T13:43:50Z | 18 | 2026-09-22T09:50:08Z | 2025-07-25T16:15:49Z | 2025-10-23T16:15:48Z | 2025-09-23T16:15:48Z | 16 | `tooljet-jgm5z` |

所有 7 张的 `Issuing` 条件都是：

```text
Issuing=True / Renewing
message: Renewing certificate as renewal was scheduled at <renewalTime>
lastTransitionTime: 2026-09-23T17:50:07Z ~ 2026-09-23T17:50:08Z
```

## 3. 从字段能直接读出的四件事

1. **控制器至少在 2026-09-23 还在工作**：`Ready` / `Issuing` 条件、`lastFailureTime`、`failedIssuanceAttempts` 在 09-22 / 09-23 都有更新；`observedGeneration` 与 `metadata.generation` 一致。但 09-23 之后到快照没有新的时间戳，不能证明 10-19 当时仍正常 `[待验证]`。
2. **已经走到“准备下一把私钥”之后**：7 张证都有 `nextPrivateKeySecretName`，说明 issuing 控制器已经进入新一轮签发流程，不是卡在读 Certificate spec。
3. **没有新证书落地**：`revision` 没有增长（`n8n` 甚至没有 revision），说明 Secret `*-tls` 没有被新证书覆盖。
4. **失败是“共享依赖”级别的**：7 张证的最后失败时间集中在 **2026-09-22T09:50:07Z ~ 09:50:08Z** 的 2 秒内；跨 2 个命名空间、7 个域名同时失败，单张证的 `dnsNames` / Secret 配置错误解释不了。

> 另：`mattermost` 上有两个非标准注解：
>
> ```yaml
> cert-manager.io/force-renewal: "true"
> cert-manager.io/renew-attempt: "1761099475"   # 2025-10-22T02:17:55Z
> ```
>
> 这更像人工/脚本打的“重试标记”，不是 cert-manager 文档里的标准续期开关；它没有带来成功，也不能证明控制器支持它。`[待验证]`

## 4. 一个需要解释的时间差

- 最后失败：`2026-09-22T09:50:07/08Z`
- 再次进入 `Issuing=True/Renewing`：`2026-09-23T17:50:07/08Z`（约 32 小时后）
- 快照：`2026-10-19`

也就是说，09-23 又起了一轮签发，但到 10-19 快照时**既没有成功、也没有回写新的失败时间**。正常路径下，DNS-01 自检和 ACME 验证都有超时，不该静默挂 26 天。可能的解释：

- 这一轮 `Challenge` / `Order` 还停在某个 `Pending` 状态，控制器在等一个永远不会来的条件；
- 控制器进程本身卡住 / 重启循环 / 丢掉了 workqueue 项；
- 这版定制镜像（`v1.10.2-10-g88dbec1cfad287`）改过条件写入逻辑。

仅凭 Certificate 的 status 无法区分，需要第 9 节的 `Challenge` / `Order` / controller 日志。
