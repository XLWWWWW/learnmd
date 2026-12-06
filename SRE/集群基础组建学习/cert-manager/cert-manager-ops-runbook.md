# cert-manager 续期故障诊断与迁移手册

> **现场快照**：2026-11-29 16:43–16:49 CST，集群 `cls-94kdwxfj`（SG10），只读 Viewer
> **数据来源**：[`sg10-cert-manager-overview.html`](sg10-cert-manager-overview.html) 内嵌的 333 个资源、2026-11-29 的 DNS/TLS 查询、以及本目录的整理
> **边界**：没有读取 Secret，没有登录 PostgreSQL，没有修改集群，没有试签；所有“修复动作”都只是计划，未执行。
> **标记约定**：
>
> - **[证据]**：快照 YAML / status / DNS 查询能直接确认；
> - **[原理]**：cert-manager / ACME / DNS 的通用机制；
> - **[推断]**：配置能支撑，但没有直接观测；
> - **[待验证]**：需要补证据。
>
> 前置阅读：[`README.md`](README.md)、[`tls-acme-from-scratch.md`](tls-acme-from-scratch.md)、[`cert-manager-resource-map.md`](cert-manager-resource-map.md)。

---

## 目录

- [0. 先给结论](#0-先给结论)
- [1. 现状](#1-现状)
- [2. 续期状态机与时间计算](#2-续期状态机与时间计算)
- [3. 分层诊断法](#3-分层诊断法)
- [4. 现场证据链](#4-现场证据链)
- [5. 根因候选与排除](#5-根因候选与排除)
- [6. 修复路径](#6-修复路径)
- [7. 命令与判读](#7-命令与判读)
- [8. 监控与告警](#8-监控与告警)
- [9. 迁移手册](#9-迁移手册)
- [10. 风险清单](#10-风险清单)
- [11. 自测](#11-自测)
- [附录：与旧文档/HTML 的关系](#附录与旧文档html-的关系)

---

## 0. 先给结论

1. **组件在跑，证书已过期一年多。** 5 个 Deployment 全部 Ready；7 张 `Certificate` 全部 `Ready=False / Expired`，记录的证书在 2025-10-09 至 2025-10-26 过期。**[证据]**
2. **续期状态机没有“停”。** 7 张证都有 `Issuing=True / Renewing`、`nextPrivateKeySecretName`；2026-11-16/17 还新建了 CR / Order / Challenge；大部分 `lastFailureTime` 更新到 2026-11-14/16。**[证据]**
3. **当前只有 2 个 Challenge 在实际处理，正好占满并发槽位。** 两个都是 `pending`，reason 是 `Waiting for DNS-01 challenge propagation`；其余 8 个没有 status。**[证据 + 推断]**
4. **公网读链路是断的，而且断点不止一个。** 7 个 `_acme-challenge.*` 在 8.8.8.8 / 1.1.1.1 全部 NXDOMAIN；父域权威也 NXDOMAIN；`auth.dv.shopee.io` 实际委派到 `61u68o70.nlb...`，Corefile 里写的却是 `a2un3e1e.nlb...`；实际委派目标直连 53 超时。**[证据]**
5. **这不是“改一个 Corefile 参数”的问题。** 公网父域的 CNAME / NS 委派、实际 auth NS、NLB 后端、CoreDNS 模板、`acmedns.json`、数据库注册必须一起对账；只改一边只会把“指错”换成“指另一个错”。**[推断]**
6. **下一步不是“全量 force renew”。** 先只读取证，再修共享 DNS 链路，用 staging / 单张 canary 验证，最后逐张放量；在 DNS 修好前反复重试只会烧 Let's Encrypt 的失败限额。**[建议]**

---

## 1. 现状

### 1.1 七张证书

> 时间统一为 CST；YAML 原始值是 UTC。`lastFailureTime` 由 UTC +8 换算，保留到秒。

| Namespace / Certificate | SAN | 最终 Secret | notAfter | renewalTime | revision | 失败次数 | lastFailureTime | nextPrivateKeySecretName |
| --- | --- | --- | --- | --- | ---: | ---: | --- | --- |
| `crdb-tenant/ui-crdb` | `1.ui.crdb.dv.shopee.io` | `ui-crdb-tls` | 2025-10-10 05:06:41 | 2025-09-10 05:06:41 | 17 | 18 | 2026-11-16 09:00:45 | `ui-crdb-sffbw` |
| `reposilite/reposilite` | `mvn.dv.shopee.io` | `reposilite-tls` | 2025-10-27 03:12:56 | 2025-09-27 03:12:56 | 16 | 19 | 2026-11-15 01:00:42 | `reposilite-jkd7g` |
| `shopee-operating/coder` | `coder.dv.shopee.io` + `*.coder...` | `coder-tls` | 2025-10-16 04:04:23 | 2025-09-16 04:04:23 | 16 | 16 | 2026-09-22 17:50:07 | `coder-z77mn` |
| `shopee-operating/mattermost` | `mm.dv.shopee.io` + `*.mm...` | `mattermost-tls` | 2025-10-21 10:38:57 | 2025-09-21 10:38:57 | 10 | 18 | 2026-11-16 09:00:49 | `mattermost-tjt78` |
| `shopee-operating/n8n` | `n8n.dv.shopee.io` | `n8n-tls` | 2025-10-11 12:58:11 | 2025-09-11 12:58:11 | — | 14 | 2026-11-16 09:00:44 | `n8n-9ps7k` |
| `shopee-operating/proxy` | `p.dv.shopee.io` + `*.p...` | `proxy-tls` | 2025-10-09 13:47:59 | 2025-09-09 13:47:59 | 6 | 16 | 2026-11-16 09:00:46 | `proxy-2h5tn` |
| `shopee-operating/tooljet` | `tj.dv.shopee.io` | `tooljet-tls` | 2025-10-24 00:15:48 | 2025-09-24 00:15:48 | 16 | 19 | 2026-11-16 09:00:48 | `tooljet-d2x2j` |

共同点：

- 全部 `Ready=False / Expired`；
- 全部 `Issuing=True / Renewing`；
- 全部有 `nextPrivateKeySecretName`，说明 issuing controller 至少走过了“准备下一把私钥”；
- 都没有显式 `duration` / `renewBefore` / `privateKey`，使用默认值（90 天 / 30 天提前量 / v1.10 的 `rotationPolicy: Never`）。

`n8n` 特殊：没有 `revision`，Certificate 创建于 2025-10-22，晚于它记录的 `notAfter`（2025-10-11）。**[推断]** 这是后来重建的对象，status 里的旧证书信息不代表一次成功签发。

### 1.2 过程对象

| 对象 | 数量 | 状态 |
| --- | ---: | --- |
| CertificateRequest | 88 | 含历史；当前 7 个 pending |
| Order | 88 | 81 个 `valid`，7 个 `pending` |
| Challenge | 10 | 2 个有 status（processing/pending），8 个没有 status |

7 个 pending Order：

| Certificate | Order | Order 创建（CST） | Challenge 数 | 状态 |
| --- | --- | --- | ---: | --- |
| `ui-crdb` | `ui-crdb-5mr7s-1066703163` | 2026-11-17 17:00:45 | 1 | 无 status |
| `reposilite` | `reposilite-pqg25-1419013056` | 2026-11-16 09:00:42 | 1 | `pending`（presented/processing） |
| `coder` | `coder-kr88s-1752254287` | 2026-09-24 01:50:07 | 2 | 1 个 wildcard `pending`；1 个无 status |
| `mattermost` | `mattermost-58srq-954149941` | 2026-11-17 17:00:49 | 2 | 无 status |
| `n8n` | `n8n-lph5f-2145170277` | 2026-11-17 17:00:44 | 1 | 无 status |
| `proxy` | `proxy-jdv7w-3455560117` | 2026-11-17 17:00:46 | 2 | 无 status |
| `tooljet` | `tooljet-fbw6t-899458441` | 2026-11-17 17:00:48 | 1 | 无 status |

> 10 个 Challenge = 4 个单域名证书 × 1 + 3 个 wildcard 证书 × 2。只有 2 个有 status，正好等于 `--max-concurrent-challenges=2`。

### 1.3 时间线

```text
2023-01-21/22  cert-manager / acme-dns / CoreDNS 安装；两个 ClusterIssuer 注册成功
2023-01 ~ 2025-07  7 张证陆续创建并成功续期，revision 涨到 6~17
2025-07-11~07-28  最后一轮成功签发（当前 notBefore）
2025-09-09~09-23  7 张证陆续到达 renewalTime，开始续期
2025-10-09~10-26  7 张证陆续过期
2025-10-21~10-31  Ready 陆续变成 False/Expired
2025-10-22        mattermost 被人工加 force-renewal 注解；n8n Certificate 被重建
2025-10-23        controller 被重启（restartedAt 注解）
2026-09-22 17:50  旧一轮集中失败（coder 的 lastFailureTime 仍停在这个时间）
2026-09-24 01:50  coder 新一轮 Order/Challenge；wildcard Challenge 开始 pending
2026-11-14/16     大部分证书再次失败；lastFailureTime 更新
2026-11-16 09:00  reposilite 新一轮 Order/Challenge 开始 pending
2026-11-17 17:00  ui-crdb / mattermost / n8n / proxy / tooljet 新建 Order/Challenge（无 status）
2026-11-29        快照：仍 7 张过期 + Renewing；2 个 Challenge 占满槽位
```

### 1.4 和 2026-10-19 旧文档的差异

[`../cert-manager-lease/README.md`](../cert-manager-lease/README.md) 基于 2026-10-19 快照，写的是：

- `failedIssuanceAttempts` 13–18；
- 7 张证在同一秒失败；
- 09-23 之后没有新的失败回写，怀疑 controller 卡住。

2026-11-29 新快照补上了：

1. 失败次数涨到 **14–19**；大部分证书 `lastFailureTime` 更新到 **2026-11-14/16**，说明 10 月之后确实又重试过。
2. 采集到了 **7 个 pending Order / 10 个 Challenge**，可以直接看到卡在哪些 DNS 名。
3. 公网实际 `auth` 委派是 **`61u68o70...`**，和 Corefile 的 **`a2un3e1e...`** 不一致。

所以旧文档的“controller 完全卡住”需要修正为：

> **controller 还在工作；但两个 Challenge 从 2026-09-24 / 2026-11-16 起一直 pending，占满两个并发槽位；其余证书的新一轮签发在排队。** **[证据 + 推断]**

---

## 2. 续期状态机与时间计算

### 2.1 触发条件

certificate controller 会在以下情况触发签发/续期：

- Certificate 刚创建；
- `spec` 变化（dnsNames、issuerRef、secretName 等）；
- 目标 Secret 缺失/内容无效；
- 当前时间 >= `status.renewalTime`；
- 手动 `cmctl renew` / 删除 Secret。

**没有 CronJob、没有外部定时器。** 停了 controller，续期就停。

### 2.2 状态机

```mermaid
stateDiagram-v2
    [*] --> Ready: 首次签发成功
    Ready --> Issuing: 到 renewalTime / spec 变化 / Secret 缺失
    Issuing --> Ready: 新证书写入 Secret，revision++
    Issuing --> Failed: 本轮失败
    Failed --> Issuing: 退避后重试
    Ready --> Expired: 超过 notAfter
    Expired --> Issuing: controller 继续重试
    note right of Failed : failedIssuanceAttempts++ / lastFailureTime 更新
```

- `Expired` 不是终态；只要 Certificate 还在，controller 会继续尝试。
- `renewalTime` 不会因为失败而更新；它停留在上次签发时算出的值。
- `failedIssuanceAttempts` 是连续失败计数，受退避影响，不等于总尝试次数。

### 2.3 renewalTime 的计算

```text
renewBefore = spec.renewBefore ?? 实际证书寿命 / 3
renewalTime = notAfter - renewBefore
```

7 张证都是 90 天证书、都没有显式 `renewBefore`，所以：

```text
renewBefore = 30 天
renewalTime = notAfter - 30 天 = notBefore + 60 天
```

这就是为什么 7 张证的 `renewalTime` 都正好比 `notAfter` 早 30 天。**[证据]**

### 2.4 为什么只处理 2 个 Challenge

controller 启动参数：

```text
--max-concurrent-challenges=2
```

含义：全局同时最多处理 2 个 Challenge。不是“每个证书 2 个”，也不是“每个 namespace 2 个”。

本集群当前：

- 2 个 Challenge 有 status（reposilite、coder wildcard），都卡在 self-check；
- 其余 8 个没有 status；
- 7 个 pending Order 在排队。

**[推断]** 两个槽位被卡住的 Challenge 占着，后面的 Challenge 无法推进。这不是“8 个都验证失败”，而是“还没轮到”。

### 2.5 failedIssuanceAttempts 怎么读

- 它是**连续失败次数**，不是总失败次数；
- 退避会拉长重试间隔；
- 上一轮 `Issuing=True` 卡住时，计数可能不涨；
- 7 张证 14–19 次 / 一年多，不代表只试了 14–19 次，也不能按次数推算频率。

---

## 3. 分层诊断法

### 3.1 五层

```mermaid
flowchart TB
    L1["① 声明层<br/>Certificate / ClusterIssuer"] --> L2["② 控制层<br/>controller / webhook / CR"]
    L2 --> L3["③ 写入层<br/>acme-dns / PostgreSQL"]
    L2 --> L4["④ 读取层<br/>公网 DNS / NLB / Traefik / CoreDNS"]
    L3 --> L5["⑤ 落地层<br/>TLS Secret / Ingress"]
    L4 --> L5
```

| 层 | 关键问题 | 典型证据 |
| --- | --- | --- |
| ① 声明 | dnsNames / issuerRef / secretName 对吗？ | Certificate spec |
| ② 控制 | controller 在跑吗？CR/Order/Challenge 走到哪？ | status、logs、过程对象 |
| ③ 写入 | TXT 写得进 acme-dns/DB 吗？ | `Present` 错误、acme-dns 日志 |
| ④ 读取 | 公网能查到 TXT 吗？ | `dig`、CNAME/NS、NLB |
| ⑤ 落地 | Secret 更新了吗？入口用上了吗？ | revision、Secret、TLS 握手 |

### 3.2 症状对照

| 症状 | 最可能卡在 | 先查 |
| --- | --- | --- |
| `Ready=False / Expired` | ①–⑤ 任一 | 先看 `Issuing` / `revision` |
| `Issuing=True` 但 `revision` 不涨 | ②–④ | CR/Order/Challenge、日志 |
| Challenge `pending` + `not yet propagated` | ④ 读取 | 公网 TXT、CNAME、NS |
| Challenge `pending` + `Present` 报错 | ③ 写入 | acme-dns、DB、凭证 |
| Challenge `invalid` + `incorrect TXT` | ③/④ | TXT 值、单槽位覆盖 |
| Order `pending` 很久 | ②/④ | authorization、Challenge |
| Order `invalid` + `rateLimited` | ② | ACME 账号、限流 |
| Secret 没更新 | ⑤ | CR `certificate`、Secret 写入 |
| 入口还是旧证书 | ⑤ | Ingress `secretName`、Traefik |

### 3.3 决策树

```mermaid
flowchart TD
    A["Certificate 不 Ready"] --> B{"Issuing=True?"}
    B -->|"否"| C["看 Ready condition reason<br/>DoesNotExist / Expired / 其他"]
    B -->|"是"| D{"revision 在涨?"}
    D -->|"是"| E["可能已签发但入口/Secret 未更新"]
    D -->|"否"| F{"有 pending CR/Order/Challenge?"}
    F -->|"否"| G["看 controller 日志 / webhook / 限流"]
    F -->|"是"| H{"Challenge state"}
    H -->|"pending + not propagated"| I["查公网 TXT / CNAME / NS"]
    H -->|"pending + Present 错误"| J["查 acme-dns / DB / 凭证"]
    H -->|"invalid + incorrect TXT"| K["查 TXT 值 / 单槽位 / 并发"]
    H -->|"invalid + rateLimited"| L["停重试 / 换 staging"]
```

### 3.4 写和读要分开

| 验证 | 谁发起 | 查什么 | 失败表现 |
| --- | --- | --- | --- |
| **写** | controller | POST acme-dns `/update` | Challenge `Present` 报错；日志 401/500 |
| **自检** | controller | 用 8.8.8.8/1.1.1.1 查 TXT | Challenge 一直 `pending`，`not yet propagated` |
| **CA 验证** | Let's Encrypt | 自己从公网查 TXT | Challenge `invalid`，reason 有 NXDOMAIN/incorrect |

写成功不代表自检能过；自检能过不代表 LE 能查到；LE 能查到才可能签发。

---

## 4. 现场证据链

### 4.1 Certificate status

- 7/7 `Ready=False / Expired`；
- 7/7 `Issuing=True / Renewing`；
- `revision` 6–17（n8n 无）；
- `failedIssuanceAttempts` 14–19；
- `nextPrivateKeySecretName` 7/7 存在。

这组事实说明：**controller 至少进入了新一轮签发，不是卡在读 spec。** **[证据]**

### 4.2 两个卡住的 Challenge

| Challenge | DNS 名 | 创建（CST） | status |
| --- | --- | --- | --- |
| `reposilite-pqg25-1419013056-3871319568` | `mvn.dv.shopee.io` | 2026-11-16 09:00:45 | `state=pending`、`presented=true`、`processing=true` |
| `coder-kr88s-1752254287-1659887565` | `coder.dv.shopee.io`（wildcard） | 2026-09-24 01:50:12 | 同上 |

两者的 reason 都是：

```text
Waiting for DNS-01 challenge propagation:
DNS record for "<name>" not yet propagated
```

含义：

- controller 认为记录已呈现（`presented=true`）；
- 已提交给 CA（`processing=true`）；
- 但自检一直查不到 TXT（`state=pending`）。

`presented=true` **不证明** CA 能查到正确 TXT。**[证据 + 原理]**

### 4.3 DNS 证据

2026-11-29 的只读查询：

| 查询 | 结果 | 意义 |
| --- | --- | --- |
| 8.8.8.8 / 1.1.1.1 查 7 个 `_acme-challenge.<base>` TXT | 全部 **NXDOMAIN** | 公网没有预期 CNAME/TXT |
| 父域权威 `ns-376.awsdns-47.com`，不递归查 `_acme-challenge.mvn...` | **NXDOMAIN（AA）** | 父域权威也认为不存在 |
| 父域 `auth.dv.shopee.io NS` | **`61u68o70.nlb.sgw.shopeemobile.com`** | 实际 auth NS |
| `61u68o70...` A | `147.136.146.156` | 实际地址 |
| 本机直连 `147.136.146.156` UDP/TCP 53 | **超时** | 本机没拿到权威回答 |
| Corefile 的 `a2un3e1e.nlb...` | 本地/公共递归 **NXDOMAIN** | 模板引用的是另一个名字 |
| 公共递归查 `auth NS` / `UUID.auth TXT` | **SERVFAIL** | auth 区公共解析不可用 |
| 本机内网 DNS `10.12.2.3/.4` | 业务域名返回 CLB CNAME，不是 TXT 链 | 内外视图不同 |

**结论：**

- 公网 `_acme-challenge` 记录在父域就缺失（NXDOMAIN），CoreDNS 根本没被命中；
- 即使有 CNAME，实际 `auth` 委派指向 `61u68o70`，而 Corefile 的 NS/SOA 回答写 `a2un3e1e`，两者不一致；
- `61u68o70` 的 53 从本机不可达，无法证明它是否还活着；
- 只改 Corefile 不能修复父域委派/记录缺失。

> **2026-12-06 核对补充**：后续确认 `auth.dv.shopee.io` 的 NS 已经存在，并指向能进入集群的 NLB；`<subdomain>.auth...` 是 acme-dns **动态回答**的记录，不会出现在父域记录列表里。因此当前第一断点更可能是 `_acme-challenge` CNAME 缺失；`61u68o70` 与 Corefile 的 `a2un3e1e` 差异属于次要配置漂移。仍需用 `dig @61u68o70... TXT <subdomain>.auth... +norecurse` 验证动态记录和 NLB 路径。

### 4.4 入口 TLS

| 域名 | 结果 | 解读 |
| --- | --- | --- |
| `mvn` / `coder` / `p` / `tj` | 返回与 Certificate 到期日一致的 2025 年过期证书 | 入口确实在用旧证书 |
| `ui-crdb` / `mm` / `n8n` | 返回 `TRAEFIK DEFAULT CERT` | 没有匹配的业务证书 |

这说明过期不只是“status 里的数字”，入口握手也已经是过期证书。**[证据]**

### 4.5 webhook 内部信任

- 两条 webhook 配置的 `caBundle` 都存在；
- 解码后 `CN=cert-manager-webhook-ca`，ECDSA P-384，有效期 2026-05-22 至 2027-05-22；
- `failurePolicy: Fail`、`timeoutSeconds: 10`；
- controller 在 2026-11-16/17 还能创建 CR/Order/Challenge，说明准入至少当时可用。

**webhook 不是本次“证书过期”的直接原因。** **[证据]**

### 4.6 存储

- PostgreSQL 3 副本，2 Ready；`postgresql-1` Pending；
- 3 个 300Gi PVC，Longhorn；
- 卷 0/2 healthy，卷 1 attached/unknown，仍指向旧节点 `10-188-64-77...`；
- `lastBackupAt`：卷 0/2 是 2026-11-29 16:00 左右，卷 1 停在 2026-09-22。

这意味着：**acme-dns 的持久状态有一个副本不健康/未验证**。它不一定导致当前失败（acme-dns 2/2 Ready，`presented=true`），但迁移前必须单独核对数据库主从和恢复。**[证据 + 待验证]**

### 4.7 还不能下结论的事

| 限制 | 影响 |
| --- | --- |
| 没有读取 Secret | 不能确认 `acmedns.json` 的 subdomain/fulldomain/allowfrom 是否和 Corefile/DB 一致 |
| 没有登录 DB | 不能确认注册记录、TXT 写入、事务一致性 |
| 没有 Pod exec / 抓包 | 不能确认 controller 出口 53 是否被拦 |
| 没有云平台/DNS 变更记录 | 不能确认是谁、何时改了 `auth` 委派或删了 CNAME |
| 日志只看了尾部 | 不能还原每一次失败 |
| 没有试签 | 不能证明修好后一定能签 |

---

## 5. 根因候选与排除

> 前提：没有 Secret 内容、没有 DB、没有完整日志。下面是**候选**，不是结论。每条都给“成立时应该看到什么”和“怎么排除”。

### 5.1 H1：公网父域 CNAME / NS 委派与 Corefile 不一致（最可疑）

**机制**：验证器查 `_acme-challenge.mvn.dv.shopee.io`，父域没有 CNAME，或者把 `dv.shopee.io` / `auth.dv.shopee.io` 委派到了别的 NLB；CoreDNS 模板根本没收到查询。

**成立时应该看到**：

- 公共递归 `dig TXT _acme-challenge...` → NXDOMAIN；
- 父域权威 → NXDOMAIN；
- `dig NS auth.dv.shopee.io` → 不是 Corefile 里的 `a2un3e1e...`；
- CoreDNS 日志没有对应查询。

**已看到的证据**：以上四条全部命中。**[证据]**

> **2026-12-06 补充**：后续核对发现 `auth.dv.shopee.io` 的 NS 已经存在，并指向可进入集群的 NLB。因此 H1 里“NS 委派错”可能不成立，当前最确定的是 **`_acme-challenge` CNAME 缺失**；`a2un3e1e` 是 Corefile 的旧名字，属于次要漂移。`<subdomain>.auth...` 不在父域记录列表里是正常的（acme-dns 动态回答），要用 `dig @61u68o70...` 验证。

**排除方法**：父域存在正确的 CNAME/委派，且从公网能查到 UUID 的 TXT。

**为什么排第一**：它是所有证书共享的单点，且与“7 个基础域全部 NXDOMAIN”完全一致。

### 5.2 H2：Corefile UUID / `acmedns.json` / DB 注册三者漂移

**机制**：Corefile 把所有 challenge CNAME 到固定 UUID `5b5cad94-...`；如果 `acmedns.json` 的 `subdomain`/`fulldomain` 不是这个 UUID，或 DB 里没有这条注册，controller 会把 TXT 写到另一个 subdomain，验证器跟到空/旧记录。

**成立时应该看到**：

- `acmedns.json` 的 `fulldomain` ≠ Corefile 的 UUID；
- `dig TXT 5b5cad94...auth...` 为空或旧值；
- controller 日志 `expected TXT record ... found none` / `incorrect TXT record`；
- 7 张证一起失败。

**排除方法**：Secret 的 `fulldomain`、Corefile、DB 注册记录三者一致，且 `dig` 能查到当前 challenge 的值。

**注意**：本次没有读 Secret/DB，所以这条**不能排除**，只能排在 H1 之后。**[待验证]**

### 5.3 H3：acme-dns API 或 PostgreSQL 写不进去

**机制**：`/update` 失败，Challenge 的 `Present` 报错，根本到不了自检/CA。

**成立时应该看到**：

- controller 日志 `failed to update acme-dns` / 401 / 500；
- acme-dns 日志 DB 连接错误；
- `postgresql-1` Pending 影响主从；
- `allowfrom` 不含 controller Pod 网段；
- `/health` 可能仍 200，不能只用 health 判断。

**当前证据**：两个 Challenge 都是 `presented=true`，reason 是“传播未完成”，不是“写入失败”。这不证明写一定成功，但**降低了 H3 的优先级**。**[推断]**

**排除方法**：受控测试 `/update` 返回 200；acme-dns 日志无 DB 错误；DB 能查到记录。

### 5.4 H4：controller 自检出口到 8.8.8.8 / 1.1.1.1 不通

**机制**：`--dns01-recursive-nameservers-only` 让自检只用 8.8.8.8 / 1.1.1.1；如果 Pod 所在节点/网络策略拦了公网 53，自检永远超时。

**成立时应该看到**：

- controller 日志 `dial udp 8.8.8.8:53: i/o timeout`；
- 从 controller 同网络临时 Pod `dig @8.8.8.8` 失败；
- 从集群外 `dig @8.8.8.8` 正常。

**当前证据**：本机从集群外查 8.8.8.8 也全是 NXDOMAIN（不是超时）。所以 H4 不能解释“NXDOMAIN”，但可能是修好 DNS 之后的第二层问题。**[证据 + 推断]**

### 5.5 H5：单 TXT 槽位 + 并发，互相覆盖

**机制**：所有 challenge 名都 CNAME 到同一个 acme-dns subdomain；`/update` 覆盖写；`--max-concurrent-challenges=2` 允许两个同时进行。两个 challenge 写同一个 subdomain，后写覆盖先写，验证器看到的值不稳定。

**成立时应该看到**：

- Challenge 错误是 `incorrect TXT record` / `expected ... found ...`；
- 多个 challenge 时间窗口重叠；
- 把并发降到 1、单独重试一张能成功（前提是 DNS 链路已修好）。

**当前证据**：两个 active challenge 分别是 `mvn` 和 `coder`，如果 `acmedns.json` 对两者使用同一个 subdomain，它们会互相覆盖；如果使用不同 subdomain，但 Corefile 只指向一个 UUID，则只有一个能被公网看到。**这是结构性风险，是“放大器”，不一定是第一次失败的原因。** **[推断]**

### 5.6 H6：ACME 账号 / 网络 / 限流

**机制**：账号 Secret 丢失、到 LE 的 HTTPS 被拦、触发 failed validation / new order 限额。

**成立时应该看到**：

- `Order` 创建失败 / `invalid`，错误里有 `acme` / `rateLimited`；
- `letsencrypt-issuer-account-key` 不存在或内容异常；
- controller 到 LE 的 HTTPS 失败。

**当前证据**：7 个 pending Order 能创建，说明账号/网络至少能到 `newOrder`；reason 是 DNS 传播，不是限流。优先级低。**[证据]**

### 5.7 H7：controller 卡住 / 丢队列

**机制**：controller 进程卡住、重启循环、workqueue 丢项，状态长时间不变。

**当前证据**：2026-11-16/17 还有新 CR/Order/Challenge，`lastFailureTime` 也在更新，所以“完全卡住”不成立。但两个 Challenge 确实长期 pending，可能是“卡在两个槽位上”，不是进程死。**[证据 + 推断]**

### 5.8 H8：webhook / 准入

**机制**：webhook 挂了，Certificate/CR 写入失败，controller 无法推进。

**当前证据**：controller 能创建资源；caBundle 有效；`observedGeneration` 跟得上。优先级低。但 `failurePolicy: Fail` 意味着它一旦挂，修复动作也会被卡。**[证据]**

### 5.9 排序

| 优先级 | 候选 | 状态 | 先做什么 |
| ---: | --- | --- | --- |
| 1 | H1 公网 CNAME/NS 委派 | **证据充分** | 对账父域、auth NS、NLB |
| 2 | H2 UUID/Secret/DB 漂移 | 未验证 | 读 Secret（脱敏）、查 DB、`dig` |
| 3 | H5 单槽位/并发 | 结构性风险 | 修好 DNS 后串行 canary |
| 4 | H3 acme-dns/DB 写 | 可能性较低 | 受控 `/update`、日志 |
| 5 | H4 自检出口 | 可能叠加 | 临时 Pod `dig @8.8.8.8` |
| 6 | H6 账号/限流 | 较低 | 看 Order 错误、账号 Secret |
| 7 | H7 controller 卡住 | 部分排除 | 日志、重启历史 |
| 8 | H8 webhook | 较低 | 准入 dry-run、webhook 日志 |

---

---

## 6. 修复路径

> 证书已经全部过期，没有“等到期再说”的余地；但也不要一上来就删 Certificate / Secret。下面的顺序是“先恢复可观测性，再修共享依赖，最后逐张放量”。

### 阶段 0：只读取证（现在）

目标：把“修之前”的现场固定下来，避免修完无法对比。

- 按第 7 节采集 Certificate / CR / Order / Challenge / 日志 / DNS / TLS；
- 记录 7 张证的 `renewalTime`、`lastFailureTime`、`failedIssuanceAttempts`、`revision`；
- 不要改 Corefile、不要重启 acmedns、不要删 Certificate/Secret；
- 不要反复 `force-renew`，先确认 DNS 读链路。

### 阶段 1：修共享 DNS 读链路

按 H1 → H2 → H3 → H4 的顺序，因为它们是“所有证书一起挂”的最可能原因。

#### 1.1 先确认设计意图

当前现场有两套“看起来都像答案”的设计：

| 设计 | 公网应该有什么 | 本集群现状 |
| --- | --- | --- |
| A：父域把 `_acme-challenge.*` CNAME 到 acme-dns | 每个 challenge 名一条 CNAME → `<uuid>.auth...` | 父域查不到 CNAME（NXDOMAIN） |
| B：父域把 `dv.shopee.io` 委派给 acmedns-coredns | `dv.shopee.io NS <NLB>`；CoreDNS 统一回答 | 没看到 `dv.shopee.io NS`；只看到 `auth` 子域委派 |

Corefile 的写法更像 B（它把自己当 `dv.shopee.io:53` 的权威），但公网实际只把 `auth` 子域委派到 `61u68o70...`。**必须先和 DNS/网络团队确认当初的设计，再决定改哪边。** 不要在没有设计说明的情况下同时改父域和 Corefile。

#### 1.2 对账四件事

| # | 对账项 | 以什么为准 | 改哪里 |
| ---: | --- | --- | --- |
| 1 | `_acme-challenge.*.dv.shopee.io` 是否存在/指向哪 | 公网父域实际记录 | 父域 DNS |
| 2 | `auth.dv.shopee.io` 的 NS 指向哪个 NLB | 父域实际委派 | 父域 DNS |
| 3 | NLB 后端是否是 Traefik `dns` 5353/UDP | 云平台/NLB 配置 | NLB |
| 4 | Corefile 的 NS/SOA 名字、CNAME UUID、forward IP | 实际 NLB/Service/DB | ConfigMap |

**原则：一次只改一边，改完立即用公网 `dig` 验证。** 两边同时改，出问题无法判断是哪边。

#### 1.3 修 Corefile 的注意事项

- `forward . 192.168.170.105` 写死了 `acmedns` Service 的 ClusterIP；换集群/重建 Service 会变。如果 CoreDNS 的解析路径能稳定解析 Service 名，优先改成 Service 名；否则保留 IP 并纳入变更检查。
- CNAME 目标 UUID 必须和 `acmedns.json` 的 `fulldomain`、PostgreSQL 的注册记录一致；只改 Corefile 不够。
- NS/SOA 回答里的 NLB 名字必须和公网实际委派一致；`a2un3e1e` 目前 NXDOMAIN，不能继续用。
- 改完 CoreDNS ConfigMap 后，等 `reload` 生效（或滚动重启），再用集群内 `dig @192.168.230.47` 验证。

#### 1.4 验证读链路

从**集群外**（不是 Pod 里）验证：

```bash
# 1) 父域有没有 CNAME / 委派
dig +trace _acme-challenge.mvn.dv.shopee.io

# 2) 公共递归能不能查到
dig +short TXT _acme-challenge.mvn.dv.shopee.io @8.8.8.8
dig +short TXT _acme-challenge.mvn.dv.shopee.io @1.1.1.1

# 3) auth 区委派
dig +short NS auth.dv.shopee.io @8.8.8.8

# 4) UUID 的 TXT（如果 challenge 正在跑）
dig +short TXT 5b5cad94-a317-4747-bf7f-10ff05c23466.auth.dv.shopee.io @8.8.8.8

# 5) UDP 和 TCP 都测
dig +tcp TXT _acme-challenge.mvn.dv.shopee.io @8.8.8.8
```

判定：

- `+trace` 能看到父域 → NLB 的委派；
- 公共递归返回预期 CNAME/TXT，不是 NXDOMAIN/SERVFAIL；
- UDP 和 TCP 都通（至少对强制 TCP 的解析器）；
- 从多个递归（8.8.8.8、1.1.1.1、公司 DNS）结果一致。

### 阶段 2：单张 canary

修好共享链路后，**不要一次放全部 7 张**。

推荐顺序：

1. 把 `--max-concurrent-challenges=2` 临时改成 `1`，强制串行，排除 H5；
2. 用 `letsencrypt-staging` + 一个测试域名走一遍完整流程；或者选一张影响最小的证（例如没有消费者的 `tooljet`），但要用 staging 先验证；
3. 观察 Challenge 从 `pending` → `processing` → `valid`，Order `valid`，CR `Ready=True`，Certificate `Ready=True`，`revision++`；
4. 确认 Secret 里的 `tls.crt` 日期更新；
5. 确认入口实际返回新证书。

**关于两个卡住的 Challenge：**

- 如果修好 DNS 后它们能自己推进，不要动；
- 如果它们仍停在 `pending`（例如 controller 已经不再 reconcile），在维护窗口删除这两个 Challenge/Order，让 controller 重建；
- 删除前先保存 YAML/日志，删除后观察是否重建；
- 不要一上来就删全部 CR/Order/Challenge。

### 阶段 3：逐张放量

- 一张成功后，再触发下一张；
- 每张之间留观察窗口，避免 7 张同时进入 acme-dns；
- 观察 `failedIssuanceAttempts` 是否停止增长、`lastFailureTime` 是否不再更新、`revision` 是否在涨；
- 优先恢复有真实后端的服务（reposilite），再处理没有消费者的（ui-crdb / mattermost / n8n）；
- 每张都验证“Secret 日期”和“入口实际证书”，不要只看 `Ready=True`。

### 阶段 4：恢复并发与监控

- 确认稳定后，把 `max-concurrent-challenges` 调回 2；如果长期只有一个 acme-dns 槽位，**建议保持 1**，代价是续期慢一点，但更安全；
- 加第 8 节的告警；
- 把本次结论补进文档，把 `[推断]` / `[待验证]` 改掉；
- 清理不再需要的临时 CR/Order/Challenge（按 controller 行为，不要手删正在用的）。

### 不要做的事

| 不要 | 原因 |
| --- | --- |
| 删除 Certificate | 会丢历史状态；虽然通常不会删 Secret，但现场和 canary 都没了 |
| 删除 `*-tls` Secret | 入口会立刻没有证书；旧证书至少还能提供服务 |
| 直接改 Corefile 的 UUID 但不同步 Secret/DB | 只会把“指错”换成“指另一个错” |
| 只改 Corefile 的 NS 名字但不动公网委派 | 公网查询仍然到不了 CoreDNS |
| 把 `max-concurrent-challenges` 调大 | 单槽位下更容易互相覆盖 |
| 在 DNS 没修好时反复 `force-renew` | 只会烧 LE 的 failed validation 限额 |
| 重启 acmedns 当作“试试看” | 会丢现场；状态在 DB，重启不一定有用 |
| 把 staging 证书用于生产 | 客户端不信任 |
| 把过期证书当回滚方案 | 回滚后仍然过期 |

---

## 7. 命令与判读

### 7.1 只读采集

```bash
# 证书
kubectl get certificate -A -o yaml > certificates.yaml

# issuer
kubectl get clusterissuer -o yaml > clusterissuers.yaml

# 过程对象
kubectl get certificaterequest,order,challenge -A -o yaml > process.yaml

# 控制面
kubectl -n cert-manager get deploy,svc,configmap -o yaml > controlplane.yaml

# 日志（最近 2 小时）
kubectl -n cert-manager logs deploy/cert-manager --since=2h > controller.log
kubectl -n cert-manager logs deploy/acmedns --since=2h > acmedns.log
kubectl -n cert-manager logs deploy/acmedns-coredns --since=2h > coredns.log
```

> 如果集群前面有 `smc eks kubectl ...` 之类的封装，命令主体不变；注意外层退出码为 0 不代表远端没有 Forbidden，要看实际输出。

### 7.2 Certificate / Order / Challenge

```bash
# 一行看全
kubectl get certificate -A -o json | jq -r '.items[] | [
  .metadata.namespace,
  .metadata.name,
  ([.status.conditions[]? | select(.type=="Ready") | .status][0] // "-"),
  ([.status.conditions[]? | select(.type=="Issuing") | .status][0] // "-"),
  (.status.notAfter // "-"),
  (.status.renewalTime // "-"),
  (.status.revision // "-"),
  (.status.failedIssuanceAttempts // "-")
] | @tsv' | column -t

# 某张证的过程对象
kubectl -n reposilite get certificaterequest,order,challenge -o wide
kubectl -n reposilite describe challenge <name>

# 看 challenge 的 reason/state
kubectl -n reposilite get challenge <name> \
  -o jsonpath='{.status.state}{"\t"}{.status.reason}{"\n"}'
```

判读：

- `state=pending` + `not yet propagated` → 读链路；
- `state=pending` + `Present` 错误 → 写链路；
- `state=invalid` + `incorrect TXT` → TXT 值/覆盖；
- `state=invalid` + `rateLimited` → 限流；
- `revision` 不涨 → 没有新证书落地。

### 7.3 日志

```bash
kubectl -n cert-manager logs deploy/cert-manager --since=2h \
  | grep -Ei "acme|dns|challenge|propagat|error|timeout|rate"

kubectl -n cert-manager logs deploy/acmedns --since=2h \
  | grep -Ei "error|update|database|postgres|401|500"

kubectl -n cert-manager logs deploy/acmedns-coredns --since=2h \
  | grep -Ei "error|forward|timeout|SERVFAIL"
```

重点字符串：

- `Waiting for DNS-01 challenge propagation`
- `expected TXT record`
- `incorrect TXT record`
- `failed to update acme-dns`
- `dial udp 8.8.8.8:53: i/o timeout`
- `rateLimited` / `too many failed authorizations`

### 7.4 Secret（脱敏）

> 只读，不要把密码/私钥贴到公开渠道。可以先只打印 key 名和字段名。

```bash
# 看 Secret 有哪些 key
kubectl -n cert-manager get secret acme-dns \
  -o jsonpath='{.data}' | jq 'keys'

# 看 acmedns.json 的结构（去掉 password）
kubectl -n cert-manager get secret acme-dns \
  -o jsonpath='{.data.acmedns\.json}' \
  | base64 -d \
  | jq 'with_entries(.value |= del(.password))'
```

要核对的字段：

- 每个域名的 `fulldomain` 是否等于 Corefile 的 CNAME 目标；
- `subdomain` 是否和 DB 注册一致；
- `allowfrom` 是否包含 controller Pod 网段；
- 账号 Secret 是否存在（只看存在性，不打印私钥）。

### 7.5 受控 `/update` 测试

> 会写数据，必须在维护窗口/测试 subdomain 上做；不要拿生产 challenge 的 subdomain 试。

```bash
# 在临时 Pod 里（不要进生产 controller 容器）
kubectl -n cert-manager run curl-test --rm -it --image=curlimages/curl -- sh

# 用测试 subdomain（如果 acme-dns 允许）
curl -v -u '<username>:<password>' \
  -X POST http://acmedns.cert-manager.svc.cluster.local/update \
  -H 'Content-Type: application/json' \
  -d '{"subdomain":"<test-subdomain>","txt":"test-value"}'
```

然后用 `dig TXT <test-subdomain>.auth.dv.shopee.io` 验证。**不要用生产 challenge 的 subdomain 做覆盖写。**

### 7.6 PostgreSQL 只读检查

> 本次没有登录 DB；以下命令只读，执行前确认权限和窗口。

```bash
kubectl -n postgresql get statefulset,svc,pvc -o wide
kubectl -n postgresql get pods -o wide
kubectl -n postgresql logs statefulset/postgresql-postgresql-ha-postgresql --tail=100

# 如果要进 DB：
kubectl -n postgresql exec -it postgresql-postgresql-ha-postgresql-0 -- \
  psql -U postgres -d acmedns -c '\dt'
```

先看 schema，再做只读 `SELECT`；不要 `UPDATE`/`DELETE`。重点：

- 注册记录是否存在；
- subdomain 和 `acmedns.json` 是否一致；
- 是否有旧/重复记录；
- 主从角色和复制状态。

### 7.7 TLS / 证书

```bash
# 入口实际证书
openssl s_client -connect mvn.dv.shopee.io:443 \
  -servername mvn.dv.shopee.io </dev/null 2>/dev/null \
  | openssl x509 -noout -subject -issuer -dates -ext subjectAltName

# Secret 里的证书日期（只读 tls.crt）
kubectl -n reposilite get secret reposilite-tls \
  -o jsonpath='{.data.tls\.crt}' \
  | base64 -d | openssl x509 -noout -subject -issuer -dates

# 证书链
kubectl -n reposilite get secret reposilite-tls \
  -o jsonpath='{.data.tls\.crt}' \
  | base64 -d | openssl crl2pkcs7 -nocrl -certfile /dev/stdin \
  | openssl pkcs7 -print_certs -noout
```

---

## 8. 监控与告警

### 8.1 指标

controller 在 `:9402/metrics`；Service `cert-manager` 已映射 9402；Pod 有 `prometheus.io/scrape: "true"` 注解。

| 指标 | 用途 |
| --- | --- |
| `certmanager_certificate_expiration_timestamp_seconds` | 到期时间 |
| `certmanager_certificate_ready_status` | `condition="True"` 是否为 1 |
| `certmanager_certificate_renewal_timestamp_seconds` | 计划续期时间 |
| `certmanager_certificate_revision` | revision 是否在涨 |
| `certmanager_http_acme_client_request_count` | ACME 请求量/错误 |

### 8.2 PromQL

```promql
# 14 天内到期
(certmanager_certificate_expiration_timestamp_seconds - time()) < 14 * 24 * 3600

# 已过期
(certmanager_certificate_expiration_timestamp_seconds - time()) < 0

# 任意证书 NotReady
certmanager_certificate_ready_status{condition="True"} == 0

# 计划续期时间已过但仍 Ready（近似：renewalTime < now）
certmanager_certificate_renewal_timestamp_seconds < time()
```

> 具体 label 以实际暴露为准；不同版本指标名可能略有差异。

### 8.3 告警分层

| 级别 | 条件 | 动作 |
| --- | --- | --- |
| P2 | 剩余 < 21 天 | 工单 |
| P1 | 剩余 < 7 天 | 立即排查 |
| P0 | 剩余 < 0（已过期）或 `Ready` 非 True 持续 1 小时 | 值班介入 |
| P1 | Challenge `pending` > 1 小时 | 查 DNS/写链路 |
| P2 | `failedIssuanceAttempts` 持续增长 | 查错误/限流 |

### 8.4 还缺什么

- 没验证 ServiceMonitor / PrometheusRule 是否实际采集；Viewer 查询 ServiceMonitor 返回空，PrometheusRule 类型不存在，不能据此断言“完全没有监控”。**[证据 + 待验证]**
- 没有针对 `_acme-challenge` 的**公网合成探测**；建议加一个从公网发起的 DNS 检查，直接发现 CNAME/NS 漂移。
- 没有对 `propagation` 日志的告警；建议对 controller 日志做关键字告警。
- 没有对 acme-dns/PostgreSQL 的独立告警；DB 挂了会所有证书一起挂。

---

## 9. 迁移手册

> 这里只给执行顺序和验收；状态清单/边界见 [`cert-manager-resource-map.md`](cert-manager-resource-map.md) 第 11 节。

### 9.1 先决定路线

| 路线 | 保留/重建 | 适用 | 代价 |
| --- | --- | --- | --- |
| **A：继续用 acme-dns** | DB、更新账号、验证域、CNAME/NS、UDP/TCP 入口；再迁 cert-manager 和消费者 | 能找回注册状态、DNS 管理权、自建镜像来源 | 继续维护 PG + CoreDNS + DNS |
| **B：改用组织 DNS provider / 独立验证区** | 新 provider 凭证、最小权限验证区、solver、委派 | 有受支持的 DNS API 和组织管理方式 | 重新验证权限/传播；改 solver 是正式变更 |

wildcard 仍然需要 DNS-01；改 solver/provider/验证域会改变续期行为，必须走正式变更评审。

### 9.2 执行阶段

#### 阶段 1：确认业务保留范围

- 逐张确认 7 个 Certificate / 10 个 SAN 是否仍需要；
- 优先确认有真实后端的（reposilite）；
- 没有 Endpoints 不等于已获准删除业务；
- 记录哪些 Ingress 引用了哪些 Secret。

#### 阶段 2：保全状态和来源

- 安全备份：ACME 账号 Secret、`acmedns.json`、7 个 `*-tls`、PostgreSQL `acmedns` 库、chart values、自建 controller 源码/镜像 digest；
- 做一次**数据库恢复演练**，不要只看备份文件存在；
- 记录原 DNS 记录/委派，保存变更前截图/导出；
- 过期证书不能作为有效 TLS 回滚，要准备重新签发。

#### 阶段 3：准备目标环境

- 核对目标 Kubernetes 与 cert-manager 的支持矩阵；
- 现有 K8s 1.22 / cert-manager 1.10 都很老，不能直接套今天最新 chart 参数；
- 新集群选择与目标环境兼容的受支持版本；原地升级按官方逐 minor 升级；
- 核对镜像准入、webhook 网络、CRD/RBAC。

#### 阶段 4：先验证 DNS 与状态依赖

- 路线 A：准备数据库、账号、验证 DNS 服务；替换硬编码 ClusterIP；验证 NS/CNAME/UUID 映射；确认新 Pod 源 IP 满足 `allowfrom`；
- 路线 B：验证新 provider 的更新权限和验证区解析；
- 修复父域委派必须基于已核实的 DNS 管理配置，不能只改 CoreDNS 模板；
- 公网 UDP/TCP 53 都实测。

#### 阶段 5：隔离签发测试

- 先用 staging + 独立测试验证目标做端到端试签，覆盖基础域和 wildcard；
- 当前 staging 与 production 共用同一个 acme-dns 目标；不能让旧 controller 和新 controller 同时写同一落点；
- 正式接管前，受控停止旧签发写入，保证只有一套 writer。

#### 阶段 6：受控生产切换

- 先恢复必需 Secret 和干净的 Issuer/Certificate 配置；
- 逐批启用签发和入口消费，避免全量同时重签；
- 每张证书通过 CA 签发、TLS Secret 更新、入口实际证书检查后，再推进下一批；
- 观察 `revision`、`notAfter`、`renewalTime`。

#### 阶段 7：观察续期并退役依赖

- 记录新的 `notAfter` / `renewalTime`，配置告警；
- 做重启恢复、备份恢复、续期演练；
- 确认无剩余引用后，再退役旧 DNS 服务、数据库或存储；
- 切换/回滚都要防止两个 controller 争写验证落点。

### 9.3 验收清单

| 检查点 | 通过标准 |
| --- | --- |
| 安装/API | CRD、RBAC、controller、webhook/cainjector 及镜像准入符合目标版本；准入与 CA 信任实际验证通过 |
| 更新 API/账号 | 新环境凭证可更新指定验证目标；DB 注册记录与 Secret 映射一致；`allowfrom` 正确 |
| 公网解析 | 从多个公共递归和实际权威查询，拿到预期 CNAME/TXT；没有 NXDOMAIN/SERVFAIL；区分内外 DNS 视图 |
| DNS 协议 | 公网验证路径 UDP 53 和 TCP 53 均实测通过，不仅内部 Service 端口存在 |
| staging 签发 | 基础域和 wildcard 均完成 Challenge/Order，Certificate `Ready=True`；验证多 SAN 并发不会覆盖 TXT |
| production 签发 | 正式证书 SAN、有效期、信任链正确；Certificate/Secret 记录推进；不将 staging 证书用于生产 |
| 消费者 | 每个 Ingress 引用正确 namespace 的 Secret；实际 SNI 端点展示新证书，证书链/域名校验通过 |
| 自动续期 | `renewalTime` 合理推进；受控续期演练后新证书被入口加载；告警能发现未就绪/临期/持续 pending |
| 数据与回滚 | 数据库恢复演练通过；旧状态/凭证可追溯；有可用回滚证书；同一验证目标只有一套 writer |

### 9.4 回滚

回滚要覆盖四件事：

1. **DNS 委派/目标**：恢复到变更前的 CNAME/NS/NLB 后端；
2. **唯一 writer**：确保旧/新 controller 不会同时写同一个验证目标；
3. **兼容的资源配置**：CRD/CR 版本、chart values、RBAC；
4. **有效 TLS 证书**：过期证书不算回滚；回滚前准备好可用证书。

不要把“恢复旧 YAML”等同于“业务恢复”，也不要用已经过期的旧证书作为有效回滚方案。

---

## 10. 风险清单

| 风险 | 影响 | 建议 |
| --- | --- | --- |
| 所有 challenge 共用一个 UUID / 一条 TXT | 并发互相覆盖；一处漂移全挂 | 为每个域名独立 subdomain，或串行化 |
| acme-dns 依赖外部 PostgreSQL | DB 挂 = 所有证书写不进 | 把 DB 纳入同一套告警；定期恢复演练 |
| acme-dns 镜像 `latest` | 不可复现 | 固定 tag/digest |
| `disable_registration = true` | 不能自助新增账号 | 变更流程写清注册/恢复 |
| Corefile 写死 ClusterIP | Service 重建后转发到旧 IP | 用 Service 名或纳入检查 |
| 公网只看到 UDP 53 | 强制 TCP 的解析器失败 | 评估 `IngressRouteTCP` |
| 自建 controller 镜像 | 行为与上游可能不同 | 找回源码/patch；升级前回归 |
| controller `resources: {}` | 节点压力时可能被挤掉 | 加 requests/limits |
| PG 2/3、一个卷 unknown | 数据可用性未验证 | 逻辑备份 + 恢复演练 |
| PVC reclaim `Delete` | 删 PVC 触发卷删除 | 先保全数据 |
| staging/prod 共用 solver | 测试覆盖生产 TXT | 隔离验证目标/串行 |
| 没有验证监控 | 过期一年无人发现 | 补 9402 + 公网 DNS 合成探测 |
| K8s 1.22 / cert-manager 1.10 很老 | 新 chart 不兼容 | 按支持矩阵选版本 |

---

## 11. 自测

<details>
<summary>1. 现在 7 张证是什么状态？</summary>

全部 `Ready=False / Expired`，同时 `Issuing=True / Renewing`；记录的证书在 2025-10-09 至 2025-10-26 过期。组件本身是 Ready 的。
</details>

<details>
<summary>2. 为什么说“续期状态机没有停”？</summary>

7 张证都有 `Issuing=True / Renewing`、`nextPrivateKeySecretName`；2026-11-16/17 还新建了 CR/Order/Challenge；大部分 `lastFailureTime` 更新到 2026-11-14/16。
</details>

<details>
<summary>3. 当前卡在哪一步？</summary>

DNS-01 自检。两个有 status 的 Challenge 都是 `pending` + `presented=true` + `processing=true`，reason 是 `not yet propagated`；其余 8 个没有 status。
</details>

<details>
<summary>4. 为什么只有 2 个 Challenge 有 status？</summary>

`--max-concurrent-challenges=2` 只允许两个同时处理；两个槽位被 reposilite 和 coder 的 pending challenge 占着，其余在排队。
</details>

<details>
<summary>5. 公网 DNS 到底哪里断了？</summary>

至少两处：父域 `_acme-challenge.*` 是 NXDOMAIN（没有 CNAME/委派）；`auth` 子域实际委派到 `61u68o70...`，和 Corefile 的 `a2un3e1e...` 不一致，且实际目标 53 从本机超时。
</details>

<details>
<summary>6. 只改 Corefile 能修好吗？</summary>

不能。Corefile 只影响已经到达 CoreDNS 的查询；父域 CNAME/NS 委派、NLB 后端、实际 auth NS 都要一起对账。
</details>

<details>
<summary>7. 为什么不能反复 force renew？</summary>

DNS 没修好时，每次尝试都会失败；Let's Encrypt 有 failed validation / new order 限额，越试越糟。先修链路，再用 staging/canary 验证。
</details>

<details>
<summary>8. 修好后为什么还要逐张放量？</summary>

所有证书共享同一个 acme-dns/CoreDNS/DB，且 `--max-concurrent-challenges=2`；全量同时重签会放大单槽位冲突和限流风险。
</details>

<details>
<summary>9. 迁移时最容易漏什么？</summary>

ACME 账号 Secret、`acmedns.json`、PostgreSQL 的 `acmedns` 库、公网 DNS 委派、自建 controller 源码/digest、业务 TLS Secret。YAML 不是完整备份。
</details>

<details>
<summary>10. 为什么不能把过期证书当回滚？</summary>

回滚后仍然过期，客户端仍然不信任；要有重新签发的有效证书，或者保留未过期的旧证书（本次没有）。
</details>

---

## 附录：与旧文档/HTML 的关系

### A.1 三份材料的分工

| 材料 | 快照 | 用途 |
| --- | --- | --- |
| [`../cert-manager-lease/README.md`](../cert-manager-lease/README.md) | 2026-10-19 | 专项诊断：renewalTime 反推、时间线、6 个根因候选、补证命令 |
| [`sg10-cert-manager-overview.html`](sg10-cert-manager-overview.html) | 2026-11-29 | 333 个资源的完整脱敏快照 + 关键 YAML + DNS 证据 |
| 本文 | 2026-11-29 | 把新证据收敛成现状、候选、修复顺序和迁移验收 |

### A.2 新快照修正了什么

| 旧结论 | 新证据 | 修正 |
| --- | --- | --- |
| 失败次数 13–18 | 14–19 | 控制器在 2026-11 还在重试 |
| 09-23 后没有新的失败回写 | 大部分 `lastFailureTime` 更新到 11-14/16 | 不是完全卡住；是两个 Challenge 占槽位 |
| 7 张证同一秒失败 | 09-22 集中失败；11 月又有新一轮 | 共享依赖故障 + 后续重试 |
| 根因候选 | 实际 auth NS `61u68o70` vs Corefile `a2un3e1e`；父域 NXDOMAIN | H1 从“候选”升级为“证据充分” |

### A.3 文件索引

| 文件 | 内容 |
| --- | --- |
| [`README.md`](README.md) | 目录与 60 秒模型 |
| [`tls-acme-from-scratch.md`](tls-acme-from-scratch.md) | TLS / ACME / DNS-01 原理 |
| [`cert-manager-resource-map.md`](cert-manager-resource-map.md) | 资源地图、字段、链路、变更边界 |
| [`yaml-index.md`](yaml-index.md) | 333 个资源索引与提取工具 |
| [`../cert-manager-lease/yaml/`](../cert-manager-lease/yaml/) | 23 个核心对象单文件 YAML |
| [`../cert-manager-lease/evidence/`](../cert-manager-lease/evidence/) | 旧快照时间线/renewal 反推/命令 |

### A.4 参考

| 编号 | 来源 | 用途 |
| --- | --- | --- |
| O1 | [cert-manager v1.10 ACMEDNS](https://cert-manager.io/v1.10-docs/configuration/acme/dns01/acme-dns/) | acme-dns solver |
| O2 | [cert-manager v1.10 Certificate](https://cert-manager.io/v1.10-docs/usage/certificate/) | 续期/字段 |
| O3 | [cert-manager v1.10 DNS01](https://cert-manager.io/v1.10-docs/configuration/acme/dns01/) | 自检/CNAME |
| O4 | [cert-manager v1.10 Backup and Restore](https://cert-manager.io/v1.10-docs/devops-tips/backup/) | 备份边界 |
| O5 | [cert-manager v1.10 Webhook](https://cert-manager.io/v1.10-docs/concepts/webhook/) | 准入 |
| O6 | [Let's Encrypt Rate Limits](https://letsencrypt.org/docs/rate-limits/) | 限流 |
| O7 | [Traefik 2.10 TLS](https://doc.traefik.io/traefik/v2.10/https/tls/) | 默认证书/入口 |