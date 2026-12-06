# cert-manager 学习与现场手册

> **版本**：2026-12-05 整理
> **现场快照**：2026-11-29 16:43–16:49 CST，集群 `cls-94kdwxfj`（SG10），只读 Viewer
> **证据来源**：[`sg10-cert-manager-overview.html`](sg10-cert-manager-overview.html) 内嵌的 333 个脱敏资源，以及本目录的逐层整理
> **标记约定**：
>
> - **[证据]**：快照 YAML / status / 现场 DNS 查询能直接确认；
> - **[原理]**：TLS、ACME、cert-manager、Kubernetes 的通用机制；
> - **[推断]**：配置能支撑，但没有直接观测；
> - **[待验证]**：需要补充证据，不能当成结论。
>
> **边界**：本次没有读取任何 Secret，没有登录 PostgreSQL，没有修改集群，也没有试签。文中所有“现状”都指 2026-11-29 快照，不是今天。

相关文档：

- 上一轮（2026-10-19 快照）的专项诊断与证据包：[`../cert-manager-lease/README.md`](../cert-manager-lease/README.md)
- 集群 DNS 基础：[`../网络与DNS.md`](../网络与DNS.md)
- kube-system 的 NodeLocal DNS（和本文是两套）：[`../dns-nodelocal/README.md`](../dns-nodelocal/README.md)
- 总报告：[`../report.html`](../report.html) 第 04 章

---

## 这套文档想解决什么问题

cert-manager 的难点不在“装一个控制器”，而在于它把四件本来分开的事串成了一条链：

1. **TLS / X.509**：证书是什么、信任链怎么成立；
2. **ACME**：怎么向 Let's Encrypt 证明“这个域名归我”；
3. **Kubernetes**：`Certificate`、`CertificateRequest`、`Order`、`Challenge` 怎么一层层落地；
4. **本集群的 DNS 与存储**：acme-dns、独立 CoreDNS、Traefik UDP、PostgreSQL / Longhorn。

只看 YAML 很容易记住“有哪些对象”，但遇到“为什么续不上”仍然无从下手。所以这里拆成六份，分别回答不同问题：

| 文档 | 回答的问题 | 适合什么时候读 |
| --- | --- | --- |
| [`tls-acme-primer.md`](tls-acme-primer.md) | DNS、加密、证书、ACME、DNS-01 到底在干什么？ | **零基础先读这个**；每节有比方、例子和自测，文末有 5 张协议速查表 |
| [`tls-acme-from-scratch.md`](tls-acme-from-scratch.md) | 证书、信任链、ACME、DNS-01 的系统版细节 | 有基础后系统学，或想查漏补缺 |
| [`cert-manager-resource-map.md`](cert-manager-resource-map.md) | 本集群有哪些对象？谁创建谁？配置字段是什么意思？ | 读 YAML、改配置、做交接 |
| [`cert-manager-ops-runbook.md`](cert-manager-ops-runbook.md) | 现在为什么没续上？怎么查、怎么修、怎么迁？ | 排障、演练、迁移 |
| [`cert-manager-repair-guide.md`](cert-manager-repair-guide.md) | 怎么按“只读 → 验证 target → 单域名 canary → 逐张放量”实际修复？ | **准备动手前先读这个** |
| [`yaml-index.md`](yaml-index.md) | 333 个资源怎么从 HTML 里取出来？哪些是重点？ | 想自己翻原始 YAML |

**推荐顺序**：
- 零基础：本文 60 秒模型 → `tls-acme-primer.md` → `tls-acme-from-scratch.md` → `resource-map` → `ops-runbook`。
- 有基础：本文 60 秒模型 → `tls-acme-from-scratch.md` → `resource-map` → `ops-runbook`。
- 准备修复：`cert-manager-repair-guide.md` 从头到尾；先只读，再单域名 canary。
- 只排障：`ops-runbook` 第 0/1 节 → `resource-map` 第 5/6/7 节 → 回 `ops-runbook` 第 4/5 节。

---

## 0. 60 秒模型

一句话：**`Certificate` 是“我要一张什么证书”的长期期望；controller 把它变成一次 ACME 订单，用 DNS-01 在公网留一条 TXT 证明域名控制权，拿到证书后写进 TLS Secret；Ingress/Traefik 读 Secret 对外提供 HTTPS。**

```mermaid
flowchart LR
    subgraph decl["① 声明"]
        A["Certificate<br/>dnsNames / secretName"]
        B["ClusterIssuer<br/>ACME server + solver"]
    end
    subgraph ctrl["② 控制"]
        C["cert-manager controller"]
        D["CertificateRequest"]
        E["Order"]
        F["Challenge dns-01"]
    end
    subgraph dns["③ DNS 写 / 读"]
        G["acme-dns API"]
        H["PostgreSQL"]
        I["公网 DNS<br/>CNAME / TXT"]
    end
    subgraph out["④ 落地"]
        J["TLS Secret<br/>tls.crt / tls.key"]
        K["Ingress / Traefik"]
    end
    A --> C
    B --> C
    C --> D --> E --> F
    F -->|"写 TXT"| G --> H
    F -->|"自检查 TXT"| I
    I -->|"Let's Encrypt 查 TXT"| F
    E -->|"签发"| D
    D -->|"写入"| J --> K
```

**这张图里最容易混的两条 DNS 链：**

| 链路 | 方向 | 本集群落点 | 失败表现 |
| --- | --- | --- | --- |
| **写** | controller → acme-dns HTTP API → PostgreSQL | `acmedns.cert-manager.svc:80` → Pod `:8080` → pgpool `:5432` | Challenge 的 `Present` 报错；日志里是 401/500/DB 错误 |
| **读** | 公网递归 DNS / Let's Encrypt → NLB → Traefik UDP → acmedns-coredns → acme-dns | 公网 53 → NLB → Traefik `dns` entryPoint → CoreDNS → `192.168.170.105:53` | Challenge 一直 `pending`，reason 是 `not yet propagated` |

**写成功不等于读得到；Pod 里 `dig` 通也不等于 Let's Encrypt 能查到。**

---

## 1. 现场五条结论

> 详细证据和推理见 [`cert-manager-ops-runbook.md`](cert-manager-ops-runbook.md)。这里只给“先记住什么”。

1. **这套组件还在运行，但业务证书已经过期一年多。** 7 张 `Certificate` 全部 `Ready=False / Expired`，记录的证书在 2025-10-09 至 2025-10-26 之间过期；controller / webhook / cainjector / acme-dns / acmedns-coredns 都是 Ready。**[证据]**
2. **续期状态机确实在跑。** 7 张证都有 `Issuing=True / Renewing`、`nextPrivateKeySecretName`；2026-11-16/17 还新建了一批 `CertificateRequest` / `Order` / `Challenge`。说明不是“没配置自动续期”，也不是“控制器完全停了”。**[证据]**
3. **卡点在 DNS-01 自检。** 当前只有 2 个 Challenge 有 `status`，都是 `presented=true / processing=true / state=pending`，reason 是 `Waiting for DNS-01 challenge propagation`。其余 8 个没有 status。**[证据]**
4. **公网 TXT 读取链路已经断了，当前最确定的是第一跳 CNAME 缺失。** 从 8.8.8.8 / 1.1.1.1 查 7 个 `_acme-challenge.*.dv.shopee.io` 全是 NXDOMAIN；父域权威也返回 NXDOMAIN。`auth.dv.shopee.io` 的 NS 本身是存在的，指向 `61u68o70.nlb...`；`<subdomain>.auth...` 是 acme-dns **动态回答**的记录，不会出现在父域记录列表里。Corefile 里写的是 `a2un3e1e.nlb...`，属于次要配置漂移。**[证据]**
5. **这不是“改一下 Corefile”就能修好的问题。** 需要补 `_acme-challenge` 的 CNAME、确认 `auth` NS/NLB 路径、动态 TXT 是否存在、UUID 是否和 `acmedns.json` 一致。只改模板，等于把“指错”换成“指另一个错”。**[推断]**

**一句话类比**：`Certificate` 是“门禁卡申请单”，`ClusterIssuer` 是“找哪个发卡机构”，DNS-01 是“在域名下留一张只有控制者能留的纸条”，acme-dns 是“代你保管纸条的信箱”，CNAME 是“告诉发卡机构去哪个信箱看”，TLS Secret 是“拿到的新门禁卡”，Ingress/Traefik 是“门口的读卡器”。

---

## 2. 关键数字（先建立量级）

| 指标 | 值 | 说明 |
| --- | --- | --- |
| `Certificate` | 7 | 2 个 namespace，10 个 SAN（7 个基础域名 + 3 个 wildcard） |
| `ClusterIssuer` | 2 | `letsencrypt` 生产 / `letsencrypt-staging` 测试，共用同一个 acme-dns solver |
| `CertificateRequest` | 88 | 历史累计，含当前 7 个 pending |
| `Order` | 88 | 81 个历史 `valid`，7 个当前 `pending` |
| `Challenge` | 10 | 2 个有 status（processing/pending），8 个没有 status |
| 业务 TLS Secret | 7 个引用 | `*-tls`；本次未读取内容 |
| PostgreSQL | 3 副本 / 2 Ready | 1 个 Pending；3 个 300Gi PVC，Longhorn |
| Ingress 引用 TLS | 4 个 | reposilite / coder / proxy / tooljet；另外 3 个 Secret 未找到消费者 |
| 采集对象 | 333 | 25 类 kind（报告按主题归为 19 组），含 CRD、webhook、Traefik、PostgreSQL、Longhorn、Node |

> **不要拿“历史 81 个 valid Order”证明现在有有效证书。** Order 是过程对象，valid 只代表当时那次 ACME 订单成功；当前 TLS Secret 是否过期，要看 `Certificate.status` 和 Secret 里的 `tls.crt`。

---

## 3. 四个“不要混”

| 不要混 | 区别 |
| --- | --- |
| **域名续费 vs 证书续期** | 域名在注册商按年续费；cert-manager 只管 TLS 证书（Let's Encrypt 90 天） |
| **ACME 账号私钥 vs 网站 TLS 私钥** | 前者在 `letsencrypt-issuer-account-key`，用于和 CA 交互；后者在 `*-tls`，用于 HTTPS |
| **acme-dns 更新凭证 vs ACME 账号** | 前者是 `acmedns.json`，只能改自己的 TXT；后者是 ACME 账号，代表“我是谁” |
| **kube-system CoreDNS vs acmedns-coredns** | 前者做集群服务发现；后者只服务 `dv.shopee.io` 的 ACME 验证，公网 Let's Encrypt 不会用集群 DNS |

---

## 4. 怎么读本目录

```text
cert-manager/
├── README.md                      ← 本文：地图与结论
├── sg10-cert-manager-overview.html ← 2026-11-29 现场证据快照
├── tls-acme-primer.md             ← 零基础篇：比方 + 例子 + 自测
├── tls-acme-from-scratch.md       ← 系统篇：TLS / X.509 / ACME / DNS-01
├── cert-manager-resource-map.md   ← 资源篇：本集群对象、字段、链路、变更边界
├── cert-manager-ops-runbook.md    ← 操作篇：现状诊断、修复、迁移、验收
├── cert-manager-repair-guide.md   ← 修复篇：只读检查 → 单域名 canary → 逐张放量
├── yaml-index.md                  ← 索引篇：333 个资源怎么找、怎么取
└── tools/
    └── extract_yaml.py            ← 从 HTML 提取任意对象的 YAML
```

### 4.1 原始 YAML 从哪里取

HTML 把 333 个对象塞在一个 `<script id="embedded-yaml-data">` 的 JSON 数组里。用本目录的工具可以直接按 kind / namespace / name 取出来：

```bash
cd 集群基础组建学习/cert-manager

# 看总数和类型分布
python3 tools/extract_yaml.py --list

# 看一张 Certificate
python3 tools/extract_yaml.py \
  --kind Certificate --namespace reposilite --name reposilite --stdout

# 把 7 张 Certificate 导到临时目录（去掉 status）
python3 tools/extract_yaml.py \
  --kind Certificate --out /tmp/cm-certs --no-status
```

工具说明和对象索引见 [`yaml-index.md`](yaml-index.md)。

> **重要**：这些 YAML 是**脱敏分析快照**，含 `status`、UID、resourceVersion、旧 IP、`[REDACTED]`，**不能直接 `kubectl apply`**。 Secret 内容从未被读取，本目录不构成可恢复备份。

### 4.2 已有的人工抽取版

[`../cert-manager-lease/yaml/`](../cert-manager-lease/yaml/) 有 23 个核心对象的单文件版本（2026-10-19 快照，去掉了 `managedFields`）。适合和正文逐段对照；比 HTML 新快照旧一个月，**状态字段以 HTML 为准**。

---

## 5. 版本与迁移背景

| 组件 | 现场 | 备注 |
| --- | --- | --- |
| Kubernetes | `v1.22.13-ske.15` | 很老；新集群不能直接套最新 chart 参数 |
| cert-manager chart | `v1.10.2` | controller 是自建镜像 `.../cert-manager-controller:v1.10.2-10-g88dbec1cfad287` |
| cainjector / webhook | `v1.10.2` | 上游 jetstack 镜像 |
| acme-dns | `latest` | 两个 Pod 实际 digest 相同；标签可变，迁移要记录 digest |
| acmedns-coredns | `coredns:1.10.0` | chart 标签写 1.9.4，镜像实际 1.10.0 |
| Traefik | `2.10.4` | `traefik-labs` DaemonSet，7/7 |
| PostgreSQL | `postgresql-ha 11.1.1` / PG 15.1.0 | 3 副本，2 Ready |

**迁移时不能只复制几个 Deployment。** 需要一起考虑：ACME 账号 Secret、`acmedns.json`、PostgreSQL 的 `acmedns` 库、公网 DNS 委派、Traefik UDP 入口、RBAC/CRD、自建 controller 的构建来源。清单见 [`cert-manager-ops-runbook.md`](cert-manager-ops-runbook.md) 第 9 节。

---

## 6. 与旧文档的关系

[`../cert-manager-lease/README.md`](../cert-manager-lease/README.md) 是 2026-10-19 快照的专项诊断，优点是把 renewalTime 反推、时间线、6 个根因候选写得很细；但它没有 2026-11-29 的新状态。

新快照补上了三件事：

1. **失败次数从 13–18 涨到 14–19**，大部分证书的 `lastFailureTime` 更新到 2026-11-14/16，说明 10 月之后控制器确实又重试过；
2. **7 个 pending Order / 10 个 Challenge** 的具体对象被采集到了，可以直接看到卡在哪个 DNS 名；
3. **公网 DNS 的实际委派目标**（`61u68o70...`）和 Corefile 里的旧名字（`a2un3e1e...`）不一致，这把“读链路断了”从推断变成了可核对的事实。

旧文档里“09-23 之后没有新的失败回写”的异常，新快照给出了更细的解释：不是完全没重试，而是两个 Challenge 一直占着并发槽位；其余证书的新一轮签发在排队。详见 [`cert-manager-ops-runbook.md`](cert-manager-ops-runbook.md) 第 1.3 / 5 节。

---

## 7. 最近补充（2026-12-06）

这一轮围绕“协议看着复杂”和“怎么实际修”补了两块内容：

| 位置 | 补了什么 |
| --- | --- |
| [`cert-manager-repair-guide.md`](cert-manager-repair-guide.md) | **修复指南**：只读基线 → 验证 target/auth → 单域名 canary → 逐张放量 → 回滚 |
| §7.10 | **CNAME 不变，TXT 变**；`subdomain` 从 `acmedns.json` 读；三方对账；直连 DNS provider 的对比 |
| §7.11 | **完整链路：CNAME → NS → A → NLB → 集群**；`_acme-challenge` 是 CNAME，`auth` 是 NS，不是 CNAME |
| 附录 B.0.1 | `dnsNames` 是“证书要覆盖的名字清单”，不是一个域名；一个名字失败整张证失败 |
| 附录 B.5 | 写 API（`acmedns...svc`）和公网查询名（`_acme-challenge...`）不是一回事 |
| 附录 B.6 | 自检改成“成功时应该看到什么”，当前失败统一放到 B.10“现场注记” |
| 附录 B.12.1 | `5b5cad94...` 是 UUID，不是序号；CR/Order/Challenge 的长串 ID 也不代表顺序 |
| 附录 B.13 | 新增“subdomain 每次会变吗”“CNAME 每次要改吗”“UUID 是序号吗”等误解 |

如果你只想快速回顾这一轮，读 **§7.10 + 附录 B.12.1** 就够；想走完整流程，读**附录 B**；准备动手修复，读 [`cert-manager-repair-guide.md`](cert-manager-repair-guide.md)。

## 8. 参考

| 编号 | 来源 | 用途 |
| --- | --- | --- |
| O1 | [cert-manager v1.10 ACMEDNS](https://cert-manager.io/v1.10-docs/configuration/acme/dns01/acme-dns/) | 预注册、Secret、TXT 并发限制 |
| O2 | [cert-manager v1.10 Certificate](https://cert-manager.io/v1.10-docs/usage/certificate/) | 证书期望、Secret、续期 |
| O3 | [cert-manager v1.10 DNS01](https://cert-manager.io/v1.10-docs/configuration/acme/dns01/) | 递归 DNS、CNAME Follow |
| O4 | [cert-manager v1.10 Orders and Challenges](https://cert-manager.io/v1.10-docs/concepts/acme-orders-challenges/) | Order / Challenge 状态机 |
| O5 | [cert-manager v1.10 Backup and Restore](https://cert-manager.io/v1.10-docs/devops-tips/backup/) | 配置与 Secret 的备份边界 |
| O6 | [cert-manager v1.10 Webhook](https://cert-manager.io/v1.10-docs/concepts/webhook/) | 准入与内部 TLS |
| O7 | [cert-manager v1.10 CA Injector](https://cert-manager.io/v1.10-docs/concepts/ca-injector/) | caBundle 注入 |
| O8 | [Let's Encrypt Challenge Types](https://letsencrypt.org/docs/challenge-types/) | DNS-01 与 wildcard |
| O9 | [acme-dns](https://github.com/joohoi/acme-dns) | PostgreSQL 后端、注册/更新模型 |
| O10 | [RFC 8555 (ACME)](https://datatracker.ietf.org/doc/html/rfc8555) | 协议状态机 |
| O11 | [RFC 5280 (X.509)](https://datatracker.ietf.org/doc/html/rfc5280) | 证书结构 |

> 现场自建 controller 是否改了上游行为，仍需源码确认；本文把“官方 v1.10 行为”和“现场观测”分开标注。
