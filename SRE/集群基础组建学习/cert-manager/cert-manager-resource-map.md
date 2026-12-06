# cert-manager 资源地图：控制链、DNS 链、信任链与变更边界

> **现场快照**：2026-11-29 16:43–16:49 CST，集群 `cls-94kdwxfj`（SG10），只读 Viewer
> **数据来源**：[`sg10-cert-manager-overview.html`](sg10-cert-manager-overview.html) 内嵌的 333 个脱敏资源；本目录的整理与推导
> **边界**：没有读取 Secret，没有登录 PostgreSQL，没有修改集群，没有试签。YAML 含 `status` / UID / 旧 IP / `[REDACTED]`，**不能直接 apply**。
> **标记约定**：
>
> - **[证据]**：快照 YAML / status 能直接确认；
> - **[原理]**：Kubernetes / cert-manager / ACME 的通用机制；
> - **[推断]**：配置能支撑，但没有直接观测；
> - **[待验证]**：需要补证据。
>
> 前置阅读：[`tls-acme-from-scratch.md`](tls-acme-from-scratch.md)（证书、ACME、DNS-01 的概念）。协议细节看着复杂时，先看 [`tls-acme-primer.md`](tls-acme-primer.md#附录-a协议速查卡只记-5-件事) 的速查卡。排障见 [`cert-manager-ops-runbook.md`](cert-manager-ops-runbook.md)。

---

## 目录

- [0. 60 秒模型](#0-60-秒模型)
- [1. 命名空间与安装面](#1-命名空间与安装面)
- [2. 资源全景](#2-资源全景)
- [3. 声明层：Certificate 与 ClusterIssuer](#3-声明层certificate-与-clusterissuer)
- [4. 过程层：CertificateRequest / Order / Challenge](#4-过程层certificaterequest--order--challenge)
- [5. 控制面：controller / webhook / cainjector](#5-控制面controller--webhook--cainjector)
- [6. 写链路：controller → acme-dns → PostgreSQL](#6-写链路controller--acme-dns--postgresql)
- [7. 读链路：公网 DNS → Traefik → CoreDNS → acme-dns](#7-读链路公网-dns--traefik--coredns--acme-dns)
- [8. 消费层：Ingress / Secret / Service](#8-消费层ingress--secret--service)
- [9. 耦合与变更矩阵](#9-耦合与变更矩阵)
- [10. 读资源的顺序与命令](#10-读资源的顺序与命令)
- [11. 迁移边界：哪些要带走](#11-迁移边界哪些要带走)
- [12. 术语表](#12-术语表)
- [13. 自测](#13-自测)

---

## 0. 60 秒模型

这套系统有**四条互相独立的链**。排障时先问“断在哪条链”，不要一上来就看 Certificate。

```mermaid
flowchart LR
    subgraph ctl["① 控制链（谁创建谁）"]
        direction LR
        A1["人改 Certificate / ClusterIssuer"] --> A2["controller reconcile"]
        A2 --> A3["CR → Order → Challenge"]
        A3 --> A4["TLS Secret"]
    end
    subgraph write["② 写链（TXT 怎么写进去）"]
        direction LR
        B1["controller"] --> B2["acmedns:80"] --> B3["acmedns:8080"] --> B4["PostgreSQL"]
    end
    subgraph read["③ 读链（公网怎么查 TXT）"]
        direction LR
        C1["LE / 自检"] --> C2["公网 DNS"] --> C3["NLB"] --> C4["Traefik UDP"] --> C5["acmedns-coredns"] --> C6["acme-dns"]
    end
    subgraph trust["④ 信任链（内部 webhook）"]
        direction LR
        D1["webhook CA Secret"] --> D2["serving cert"] --> D3["cainjector"] --> D4["caBundle"]
    end
```

四句话：

1. **控制链**：`Certificate` 是长期期望，controller 派生 `CertificateRequest` → `Order` → `Challenge`，成功后写 TLS Secret。
2. **写链**：controller 调 acme-dns 的 HTTP API，把 TXT 写进 PostgreSQL；这条链通，只说明“纸条放进信箱了”。
3. **读链**：Let's Encrypt / 自检从公网查 TXT，要经过父域 CNAME / NS 委派、NLB、Traefik UDP、独立 CoreDNS、acme-dns；这条链通，才说明“别人能看到纸条”。
4. **信任链**：webhook 的 CA / serving cert / caBundle 是另一套证书，和业务 TLS 无关；它坏了会让 cert-manager 资源写不进去，但不会让业务证书“自动过期”。

---

## 1. 命名空间与安装面

### 1.1 资源分布

| 命名空间 | 本主题里的角色 | 关键对象 |
| --- | --- | --- |
| `cert-manager` | 控制面 + acme-dns + 独立 CoreDNS | 5 个 Deployment、4 个 Service、2 个 ConfigMap、2 个 ClusterIssuer 的账号 Secret（未读） |
| `postgresql` | acme-dns 的共享数据库 | Pgpool 2/2、PostgreSQL StatefulSet 3 副本（2 Ready）、3 个 300Gi PVC |
| `traefik-labs` | 公网 DNS / 业务 HTTPS 入口 | Traefik DaemonSet 7/7、Service `traefik` |
| `reposilite` | 业务 + Certificate | `Certificate/reposilite`、`Ingress/reposilite`、TLS Secret 引用 |
| `shopee-operating` | 业务 + 4 张 Certificate | coder / mattermost / n8n / proxy / tooljet |
| `crdb-tenant` | 业务 + 1 张 Certificate | `Certificate/ui-crdb` |
| `longhorn-system` | 存储 | 3 个 PostgreSQL 卷 |

> 这套系统的持久状态不只在 Kubernetes：**TLS Secret 在业务 namespace，acme-dns 注册/TXT 在 PostgreSQL，公网 CNAME / NS 在集群外 DNS**。只备份 YAML 等于什么都没备份。**[原理 + 证据]**

### 1.2 安装来源

| 组件 | 安装方式/标签 | 说明 |
| --- | --- | --- |
| cert-manager controller / webhook / cainjector | Helm release `cert-manager`，chart `cert-manager-v1.10.2` | 三个 Deployment 都带 `meta.helm.sh/release-name: cert-manager` |
| acmedns-coredns | Helm release `acmedns`，chart `coredns-1.19.7` | 标签写 `app.kubernetes.io/version: 1.9.4`，镜像实际 `coredns:1.10.0` |
| PostgreSQL | Helm release `postgresql`，chart `postgresql-ha-11.1.1` | Pgpool + PostgreSQL |
| Traefik | `traefik-labs` DaemonSet | 镜像 `traefik:v2.10.4`，`hostNetwork: true` |
| **acmedns** | **没有 Helm 标签/注解**（`annotations: {}`） | **[推断]** 手工 apply 或别的发布方式；改之前先确认所有权 |
| IngressRouteUDP | 没有 Helm 标签 | 手工/其他方式 |

**为什么要在意这个？** 改一个由 Helm 管理的对象，下次 `helm upgrade` 会被覆盖；改一个手工对象，没有 GitOps 记录，容易变成“只有某个人知道”。本集群 acme-dns 主 Deployment 和 ConfigMap 恰好是后者。**[证据]**

### 1.3 五个 Deployment

| Deployment | 副本 | 镜像 | 关键参数/端口 | resources |
| --- | --- | --- | --- | --- |
| `cert-manager` | 1/1 | 自建 `cert-manager-controller:v1.10.2-10-g88dbec1cfad287` | `--max-concurrent-challenges=2`、`--dns01-recursive-nameservers=8.8.8.8:53,1.1.1.1:53`、`:9402` | `{}` |
| `cert-manager-webhook` | 1/1 | `cert-manager-webhook:v1.10.2` | `--secure-port=10250`、`--dynamic-serving-ca-secret-name=cert-manager-webhook-ca` | `{}` |
| `cert-manager-cainjector` | 1/1 | `cert-manager-cainjector:v1.10.2` | `--leader-election-namespace=cert-manager` | `{}` |
| `acmedns` | 2/2 | `joohoi/acme-dns:latest` | 5353/UDP+TCP、8080/HTTP；`-c /etc/acme-dns/config.cfg` | 2 CPU / 4Gi（req=lim） |
| `acmedns-coredns` | 2/2 | `coredns:1.10.0` | 53/UDP+TCP、9153；`-conf /etc/coredns/Corefile` | 100m / 128Mi |

五个 Deployment 的 7 个 Pod 分布在两个 operating 节点：`10-188-64-75...`、`10-188-132-1...`。节点 kubelet 是 `v1.22.13-ske.15`。**[证据]**

### 1.4 版本表

| 组件 | 版本 | 风险 |
| --- | --- | --- |
| Kubernetes | `v1.22.13-ske.15` | 很老；新 chart/CRD 可能不兼容 |
| cert-manager chart | `v1.10.2` | 远落后于当前受支持版本 |
| controller | `v1.10.2-10-g88dbec1cfad287` | **自建镜像**，行为和上游可能有差异 |
| webhook / cainjector | `v1.10.2` | 上游 jetstack |
| acme-dns | `latest` | 可变标签；迁移必须记录实际 digest |
| acmedns-coredns | `1.10.0` | chart 标签与镜像版本不一致 |
| Traefik | `2.10.4` | 老版本；TLS/DNS 行为按 2.10 文档 |
| PostgreSQL | `15.1.0`（bitnami `postgresql-ha 11.1.1`） | 3 副本只有 2 Ready |

> acme-dns 两个 Pod 的实际 `imageID` 相同：`sha256:08435bf0c6cfe7c29816ff48beabcc333743b5bb060cae3867777d9b0d956517`。迁移时记录这个 digest，不能只写 `latest`。**[证据]**

---

## 2. 资源全景

### 2.1 333 个对象是什么

| kind | 数量 | 说明 |
| --- | ---: | --- |
| CertificateRequest | 88 | 历史累计，含当前 7 个 pending |
| Order | 88 | 81 个历史 `valid`，7 个当前 `pending` |
| ReplicaSet | 28 | 历史滚动更新 |
| Pod | 21 | 当前/历史 Pod |
| Endpoints | 14 | 4 个 cert-manager Service + 业务/PG |
| Service | 14 | 含 cert-manager、Traefik、业务、PG |
| Challenge | 10 | 2 个有 status，8 个没有 |
| Deployment | 9 | 5 个 cert-manager 相关 + 业务/PG |
| Node | 9 | 集群节点 |
| Certificate | 7 | 7 张业务证书 |
| Namespace | 7 | 本主题涉及 |
| CustomResourceDefinition | 6 | cert-manager 六个 CRD |
| ServiceAccount | 6 | 3 个 cert-manager + default 等 |
| ConfigMap | 5 | acmedns / acmedns-coredns / webhook / root-ca |
| Ingress | 4 | 4 个引用 TLS |
| PersistentVolume / PVC / Longhorn Volume | 各 3 | PostgreSQL 300Gi ×3 |
| ClusterIssuer | 2 | production / staging |
| DaemonSet | 1 | Traefik |
| IngressRouteUDP | 1 | acmedns DNS |
| Mutating/ValidatingWebhookConfiguration | 各 1 | 内部信任链 |
| StatefulSet | 1 | PostgreSQL |

> 333 是**去重后的主题范围**，不是全集群导出。ReplicaSet/Pod/Node 等只保留与本主题相关的部分。**[证据]**

### 2.2 分层图

```mermaid
flowchart TB
    subgraph install["安装层"]
        I1["CRD ×6"]
        I2["RBAC / ServiceAccount"]
        I3["Mutating / Validating Webhook"]
        I4["Deployment ×5"]
        I5["Service ×4"]
    end
    subgraph decl["声明层"]
        D1["ClusterIssuer ×2"]
        D2["Certificate ×7"]
    end
    subgraph proc["过程层"]
        P1["CertificateRequest ×88"]
        P2["Order ×88"]
        P3["Challenge ×10"]
    end
    subgraph data["数据层"]
        S1["Secret：账号 / acmedns.json / TLS / 临时私钥"]
        S2["PostgreSQL acmedns"]
        S3["Longhorn Volume ×3"]
    end
    subgraph dns["DNS 层"]
        N1["acmedns"]
        N2["acmedns-coredns"]
        N3["Traefik dns entryPoint"]
        N4["公网 NLB / 父域 DNS"]
    end
    subgraph consumer["消费层"]
        C1["Ingress ×4"]
        C2["Service / Endpoints"]
    end
    install --> decl --> proc --> data
    proc --> dns
    data --> consumer
```

### 2.3 一句话所有权

| 层 | 谁负责 | 你能改什么 |
| --- | --- | --- |
| 安装层 | 平台/发布 | chart、CRD、RBAC、webhook |
| 声明层 | 应用/运维 | Certificate、ClusterIssuer、Ingress |
| 过程层 | controller | **不要手改** |
| 数据层 | controller + 运维 | Secret 内容由 controller 管；acme-dns DB 由运维管 |
| DNS 层 | 运维 + 网络/DNS 团队 | acme-dns、CoreDNS、Traefik、公网委派 |
| 消费层 | 应用 | Ingress 的 host / `tls.secretName` |

---

## 3. 声明层：Certificate 与 ClusterIssuer

### 3.1 Certificate：长期期望

以 `reposilite` 为例（省略 `metadata` 的运行字段）：

```yaml
apiVersion: cert-manager.io/v1
kind: Certificate
metadata:
  name: reposilite
  namespace: reposilite
spec:
  dnsNames:
  - mvn.dv.shopee.io
  issuerRef:
    kind: ClusterIssuer
    name: letsencrypt
  secretName: reposilite-tls
```

| 字段 | 现场值 | 含义 |
| --- | --- | --- |
| `metadata.namespace` | `reposilite` | Certificate 和目标 TLS Secret 都在这里 |
| `spec.dnsNames` | `mvn.dv.shopee.io` | 证书 SAN |
| `spec.issuerRef.kind` | `ClusterIssuer` | 用集群级 issuer，不是 namespaced Issuer |
| `spec.issuerRef.name` | `letsencrypt` | 生产 Let's Encrypt |
| `spec.secretName` | `reposilite-tls` | 签好后写到这里 |
| `spec.duration` | 未设置 | 默认 90 天 |
| `spec.renewBefore` | 未设置 | 默认寿命 1/3（约 30 天） |
| `spec.privateKey` | 未设置 | 默认 RSA 2048 / PKCS1 / `rotationPolicy: Never`（v1.10） |

**7 张证的状态（CST）：**

| Namespace / Certificate | SAN | 最终 Secret | notAfter | renewalTime | revision | 失败次数 | lastFailureTime | nextPrivateKeySecretName |
| --- | --- | --- | --- | --- | ---: | ---: | --- | --- |
| `crdb-tenant/ui-crdb` | `1.ui.crdb.dv.shopee.io` | `ui-crdb-tls` | 2025-10-10 05:06:41 | 2025-09-10 05:06:41 | 17 | 18 | 2026-11-16 09:00:45 | `ui-crdb-sffbw` |
| `reposilite/reposilite` | `mvn.dv.shopee.io` | `reposilite-tls` | 2025-10-27 03:12:56 | 2025-09-27 03:12:56 | 16 | 19 | 2026-11-15 01:00:42 | `reposilite-jkd7g` |
| `shopee-operating/coder` | `coder.dv.shopee.io` + `*.coder...` | `coder-tls` | 2025-10-16 04:04:23 | 2025-09-16 04:04:23 | 16 | 16 | 2026-09-22 17:50:07 | `coder-z77mn` |
| `shopee-operating/mattermost` | `mm.dv.shopee.io` + `*.mm...` | `mattermost-tls` | 2025-10-21 10:38:57 | 2025-09-21 10:38:57 | 10 | 18 | 2026-11-16 09:00:49 | `mattermost-tjt78` |
| `shopee-operating/n8n` | `n8n.dv.shopee.io` | `n8n-tls` | 2025-10-11 12:58:11 | 2025-09-11 12:58:11 | — | 14 | 2026-11-16 09:00:44 | `n8n-9ps7k` |
| `shopee-operating/proxy` | `p.dv.shopee.io` + `*.p...` | `proxy-tls` | 2025-10-09 13:47:59 | 2025-09-09 13:47:59 | 6 | 16 | 2026-11-16 09:00:46 | `proxy-2h5tn` |
| `shopee-operating/tooljet` | `tj.dv.shopee.io` | `tooljet-tls` | 2025-10-24 00:15:48 | 2025-09-24 00:15:48 | 16 | 19 | 2026-11-16 09:00:48 | `tooljet-d2x2j` |

状态补充：

- 表中时间均为 CST；YAML 原始值是 UTC，`lastFailureTime` 由 UTC +8 换算。
- 7 张证全部 `Ready=False / Expired`，且 `Issuing=True / Renewing`。**[证据]**
- 7 张证都没有显式 `duration` / `renewBefore` / `privateKey`；`renewalTime` 都正好比 `notAfter` 早 30 天。**[证据]**
- `n8n` 没有 `revision`，且 Certificate 创建于 2025-10-22，晚于它记录的 `notAfter`（2025-10-11）。**[推断]** 这个对象是后来重建的，status 里的旧证书信息不等于一次成功签发。
- `mattermost` 有两个非标准注解：`cert-manager.io/force-renewal: "true"`、`cert-manager.io/renew-attempt: "1761099475"`。它们没有带来成功，也不应作为标准续期手段。**[证据]**
- **升级提醒**：cert-manager 1.18 起 `privateKey.rotationPolicy` 默认从 `Never` 改为 `Always`；从 1.10 升级时要显式设置并回归。**[原理]**

### 3.2 ClusterIssuer：ACME 账号 + solver

```yaml
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata:
  name: letsencrypt
spec:
  acme:
    email: yixin.hao@shopee.com
    server: https://acme-v02.api.letsencrypt.org/directory
    privateKeySecretRef:
      name: letsencrypt-issuer-account-key
    solvers:
    - dns01:
        acmeDNS:
          host: http://acmedns.cert-manager.svc.cluster.local
          accountSecretRef:
            name: acme-dns
            key: acmedns.json
        cnameStrategy: Follow
```

| 字段 | 含义 | 本集群 |
| --- | --- | --- |
| `spec.acme.server` | ACME directory | 生产 LE |
| `spec.acme.email` | 账号邮箱 | `yixin.hao@shopee.com` |
| `spec.acme.privateKeySecretRef.name` | ACME **账号**私钥 | `letsencrypt-issuer-account-key` |
| `solvers[].dns01.acmeDNS.host` | acme-dns API 根地址 | Service `acmedns` 80 → Pod 8080 |
| `accountSecretRef.name/key` | acme-dns 注册 JSON | Secret `cert-manager/acme-dns` 的 `acmedns.json` 应该是写明了每个domin的subdomain 和 fulldomain信息， 后续用于向solver写入txt信息 |
| `cnameStrategy` | 自检是否跟随 CNAME | `Follow` |

两个 Issuer：

| 名字 | server | 账号 Secret | status |
| --- | --- | --- | --- |
| `letsencrypt` | `https://acme-v02.api.letsencrypt.org/directory` | `letsencrypt-issuer-account-key` | `Ready=True / ACMEAccountRegistered`，账号 `acct/928333637` |
| `letsencrypt-staging` | `https://acme-staging-v02.api.letsencrypt.org/directory` | `letsencrypt-staging-issuer-account-key` | `Ready=True / ACMEAccountRegistered`，账号 `acct/84095383` |

要点：

- 两个 Issuer **共用同一个 acme-dns solver / Secret**。staging 和 production 如果同时跑，会写同一个验证后端，可能互相覆盖。**[证据 + 推断]**
- `status` 的 `lastTransitionTime` 停在 2023 年 1 月；它只证明“历史上注册成功”，不证明 2026-11-29 账号还能用、DNS 还能写。**[证据]**
- 7 张 Certificate 全部引用生产 `letsencrypt`，没有一张用 staging。**[证据]**

---

## 4. 过程层：CertificateRequest / Order / Challenge

### 4.1 对象链与 ownerReference

```text
Certificate/reposilite
  └── CertificateRequest/reposilite-pqg25          (owner: Certificate)
        └── Order/reposilite-pqg25-1419013056      (owner: CertificateRequest)
              └── Challenge/reposilite-pqg25-...   (owner: Order)
```

- 这些对象是 controller 自动生成的；`ownerReference` 让你能从任意一层追到 Certificate。
- 历史对象会保留；`Order` 的 `valid` 只代表**当时**那次订单成功。
- 一个 Order 可以包含多个 authorization；每个 authorization 对应一个 Challenge。

### 4.2 CertificateRequest

```yaml
apiVersion: cert-manager.io/v1
kind: CertificateRequest
metadata:
  name: reposilite-pqg25
  namespace: reposilite
  annotations:
    cert-manager.io/certificate-name: reposilite
    cert-manager.io/certificate-revision: '17'
    cert-manager.io/private-key-secret-name: reposilite-jkd7g
spec:
  issuerRef:
    kind: ClusterIssuer
    name: letsencrypt
  request: <base64 CSR>
status:
  conditions:
  - type: Approved
    status: 'True'
    reason: cert-manager.io
  - type: Ready
    status: 'False'
    reason: Pending
    message: 'Waiting on certificate issuance from order ...: "pending"'
```

| 字段 | 含义 |
| --- | --- |
| `spec.request` | Base64 编码的 CSR |
| `spec.issuerRef` | 用哪个 issuer |
| `metadata.annotations.cert-manager.io/certificate-revision` | 对应 Certificate 的 revision |
| `metadata.annotations.cert-manager.io/private-key-secret-name` | 这次签发用的临时私钥 Secret |
| `status.conditions[Approved]` | cert-manager 自动批准（或人工批准） |
| `status.conditions[Ready]` | 证书是否已签发 |
| `status.certificate` | 签发后的 PEM（当前 pending 没有） |

> 本集群 88 个 CertificateRequest，其中 7 个是当前 pending。**[证据]**

### 4.3 Order

```yaml
apiVersion: acme.cert-manager.io/v1
kind: Order
metadata:
  name: reposilite-pqg25-1419013056
  namespace: reposilite
spec:
  dnsNames:
  - mvn.dv.shopee.io
  issuerRef:
    kind: ClusterIssuer
    name: letsencrypt
  request: <base64 CSR>
status:
  state: pending
  url: https://acme-v02.api.letsencrypt.org/acme/order/928333637/582862673942
  finalizeURL: https://acme-v02.api.letsencrypt.org/acme/finalize/...
  authorizations:
  - identifier: mvn.dv.shopee.io
    initialState: pending
    wildcard: false
    url: https://acme-v02.api.letsencrypt.org/acme/authz/...
    challenges:
    - type: http-01
    - type: tls-alpn-01
    - type: dns-01
```

| 字段 | 含义 |
| --- | --- |
| `status.state` | `pending` / `ready` / `processing` / `valid` / `invalid` |
| `status.authorizations[]` | 每个域名的授权 |
| `authorizations[].challenges[]` | CA 提供的三种挑战；cert-manager 只选配置的 solver |
| `status.finalizeURL` | 提交 CSR 的地址 |
| `status.url` | 订单 URL |

**数量**：88 个 Order，81 个 `valid`，7 个 `pending`。**[证据]**

### 4.4 Challenge

```yaml
apiVersion: acme.cert-manager.io/v1
kind: Challenge
metadata:
  name: reposilite-pqg25-1419013056-3871319568
  namespace: reposilite
spec:
  dnsName: mvn.dv.shopee.io
  type: DNS-01
  wildcard: false
  token: <redacted>
  key: <redacted>
  url: https://acme-v02.api.letsencrypt.org/acme/chall/...
  authorizationURL: https://acme-v02.api.letsencrypt.org/acme/authz/...
  solver:
    dns01:
      acmeDNS:
        accountSecretRef:
          name: acme-dns
          key: acmedns.json
        host: http://acmedns.cert-manager.svc.cluster.local
      cnameStrategy: Follow
status:
  state: pending
  presented: true
  processing: true
  reason: 'Waiting for DNS-01 challenge propagation: DNS record for "mvn.dv.shopee.io" not yet propagated'
```

| 字段 | 含义 |
| --- | --- |
| `spec.dnsName` | 要验证的域名（wildcard 会去掉 `*.`） |
| `spec.type` | 本集群都是 `DNS-01` |
| `spec.wildcard` | 是否 wildcard challenge |
| `spec.token` | CA 给的 token |
| `spec.key` | TXT 值（base64url SHA256），已脱敏 |
| `status.state` | `pending` / `processing` / `valid` / `invalid` |
| `status.presented` | controller 认为记录已呈现 |
| `status.processing` | 是否已提交给 CA |
| `status.reason` | 失败/等待原因 |

**本集群 10 个 Challenge 的分布：**

| Certificate | Order | Order 创建（CST） | Challenge 数 | 状态 |
| --- | --- | --- | ---: | --- |
| `ui-crdb` | `ui-crdb-5mr7s-1066703163` | 2026-11-17 17:00:45 | 1 | 无 status |
| `reposilite` | `reposilite-pqg25-1419013056` | 2026-11-16 09:00:42 | 1 | `pending`（presented/processing） |
| `coder` | `coder-kr88s-1752254287` | 2026-09-24 01:50:07 | 2 | 1 个 wildcard `pending`；1 个无 status |
| `mattermost` | `mattermost-58srq-954149941` | 2026-11-17 17:00:49 | 2 | 无 status |
| `n8n` | `n8n-lph5f-2145170277` | 2026-11-17 17:00:44 | 1 | 无 status |
| `proxy` | `proxy-jdv7w-3455560117` | 2026-11-17 17:00:46 | 2 | 无 status |
| `tooljet` | `tooljet-fbw6t-899458441` | 2026-11-17 17:00:48 | 1 | 无 status |

**怎么读这张表：**

- 7 个 pending Order 对应 10 个 Challenge（3 张 wildcard 证各有 2 个 identifier）。
- 只有 2 个 Challenge 有 `status`，正好占满 `--max-concurrent-challenges=2` 的两个槽位。
- 其余 8 个没有 status，**[推断]** 是在队列里等槽位，不是“8 个都验证失败”。
- `coder` 的 wildcard Challenge 从 2026-09-24 一直 pending 到现在；`reposilite` 从 2026-11-16 开始 pending。两个槽位都被“卡住的自检”占着，后面的 Challenge 无法推进。

> `presented=true` 只说明 controller 认为记录已呈现，**不证明** CA 能查到正确 TXT。**[证据 + 原理]**

### 4.5 为什么历史对象这么多

- 每次续期都会新建 CR / Order / Challenge；
- 成功的历史对象不一定马上删；
- `revision` 从 6 到 17，说明历史上成功过多次；
- 这些历史对象是排障证据，但**不是迁移对象**；新集群让 controller 重新协调即可。

### 4.6 不要手工管理过程对象

| 操作 | 后果 |
| --- | --- |
| 手工改 Challenge 的 status | controller 会覆盖；可能让排障判断失真 |
| 手工删 Order | 对应 CR 会重建；可能丢现场 |
| 手工创建 CR | 可以，但通常用 `cmctl` 或 Certificate 触发更安全 |
| 把历史 valid Order 当“当前有效” | 证书可能早已过期 |

---

## 5. 控制面：controller / webhook / cainjector

### 5.1 controller 的启动参数

```yaml
args:
- --v=2
- --cluster-resource-namespace=$(POD_NAMESPACE)
- --leader-election-namespace=cert-manager
- --max-concurrent-challenges=2
- --dns01-recursive-nameservers=8.8.8.8:53,1.1.1.1:53
- --dns01-recursive-nameservers-only
```

| 参数 | 作用 | 对本集群的影响 |
| --- | --- | --- |
| `--cluster-resource-namespace` | ClusterIssuer 引用的 Secret 去哪个 namespace 找 | 必须是 `cert-manager` |
| `--leader-election-namespace` | 选主 namespace | 单副本，影响不大 |
| `--max-concurrent-challenges=2` | 全局同时处理多少个 Challenge | 只有 2 个槽位；两个卡住就堵住后面 |
| `--dns01-recursive-nameservers` | 自检用哪些递归 DNS | 固定 8.8.8.8 / 1.1.1.1 |
| `--dns01-recursive-nameservers-only` | 只用上面两个，不回退 `/etc/resolv.conf` | 出口 53 被拦就必然失败 |

其他现场字段：

- 镜像：`harbor.shopeemobile.com/deep-vespa/cert-manager-controller:v1.10.2-10-g88dbec1cfad287`（自建）；
- `resources: {}`（没有 requests/limits）；
- `nodeSelector: node-role.shopee.io/operating: ''`；
- `securityContext: runAsNonRoot: true`、`seccompProfile: RuntimeDefault`；
- 注解 `kubectl.kubernetes.io/restartedAt: 2025-10-23T02:44:19Z`（人工重启过）；
- 端口 9402（metrics），Pod 注解 `prometheus.io/scrape: "true"`。

### 5.2 webhook

```yaml
args:
- --v=2
- --secure-port=10250
- --dynamic-serving-ca-secret-namespace=$(POD_NAMESPACE)
- --dynamic-serving-ca-secret-name=cert-manager-webhook-ca
- --dynamic-serving-dns-names=cert-manager-webhook
- --dynamic-serving-dns-names=cert-manager-webhook.$(POD_NAMESPACE)
- --dynamic-serving-dns-names=cert-manager-webhook.$(POD_NAMESPACE).svc
```

| 项 | 值 |
| --- | --- |
| 端口 | 10250（https）、6080（healthcheck） |
| 探针 | `/livez`、`/healthz` |
| Service | `cert-manager-webhook:443` → `targetPort: https` |
| CA Secret | `cert-manager-webhook-ca`（未读取） |
| resources | `{}` |

它负责 `cert-manager.io` / `acme.cert-manager.io` 的准入校验和默认值，不参与“写 TXT / 查 TXT”的数据路径。

### 5.3 cainjector

```yaml
args:
- --v=2
- --leader-election-namespace=cert-manager
```

它监听 Secret / WebhookConfiguration / CRD / APIService，把 CA 注入 Webhook 配置的 `caBundle`。它不负责业务域名续期。

### 5.4 两条 webhook 配置与内部 CA

```yaml
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingWebhookConfiguration
metadata:
  name: cert-manager-webhook
  annotations:
    cert-manager.io/inject-ca-from-secret: cert-manager/cert-manager-webhook-ca
webhooks:
- name: webhook.cert-manager.io
  clientConfig:
    service:
      name: cert-manager-webhook
      namespace: cert-manager
      path: /validate
      port: 443
  failurePolicy: Fail
  timeoutSeconds: 10
  namespaceSelector:
    matchExpressions:
    - key: cert-manager.io/disable-validation
      operator: NotIn
      values: ['true']
    - key: name
      operator: NotIn
      values: [cert-manager]
  rules:
  - apiGroups: [cert-manager.io, acme.cert-manager.io]
    apiVersions: [v1]
    operations: [CREATE, UPDATE]
    resources: ['*/*']
    scope: '*'
```

Mutating 版本类似，只把路径换成 `/mutate`，且 `namespaceSelector` 为空。

| 项 | 值 | 含义 |
| --- | --- | --- |
| `failurePolicy` | `Fail` | webhook 不可达时，相关写入失败 |
| `timeoutSeconds` | 10 | API Server 最多等 10 秒 |
| `namespaceSelector`（Validating） | 排除 `name=cert-manager` 和 `disable-validation=true` | 避免 cert-manager 自己写自己时死锁 |
| `rules` | `cert-manager.io` / `acme.cert-manager.io` v1 CREATE/UPDATE | 所有 cert-manager 资源 |
| `caBundle` | 由 cainjector 注入 | 不是手工维护 |

**内部 CA 的现场信息**：把 `ValidatingWebhookConfiguration` 的 `caBundle` 解码后，是一张自签名证书：

```text
Subject: CN=cert-manager-webhook-ca
Issuer:  CN=cert-manager-webhook-ca
Key:     ECDSA P-384
Valid:   2026-05-22 03:25:08 UTC ~ 2027-05-22 03:25:08 UTC
```

这说明内部信任链在采集时是有效的（2026 年 5 月轮换过），和业务证书 2025 年过期是两回事。**[证据]**

### 5.5 六个 CRD

| CRD | scope | 版本 | conversion | 作用 |
| --- | --- | --- | --- | --- |
| `certificates.cert-manager.io` | Namespaced | v1 served/storage | None | 证书期望 |
| `certificaterequests.cert-manager.io` | Namespaced | v1 | None | 签发请求 |
| `issuers.cert-manager.io` | Namespaced | v1 | None | 命名空间 issuer |
| `clusterissuers.cert-manager.io` | Cluster | v1 | None | 集群 issuer |
| `orders.acme.cert-manager.io` | Namespaced | v1 | None | ACME 订单 |
| `challenges.acme.cert-manager.io` | Namespaced | v1 | None | 验证任务 |

> `conversion.strategy: None` 意味着当前不做多版本转换。升级跨大版本时，要按官方升级路径逐 minor 走，不能假设 webhook 会帮你转 schema。**[证据 + 原理]**

### 5.6 RBAC：本次没采到

本次只采到 3 个 ServiceAccount（controller / webhook / cainjector）和 `default`。直接 `GET ClusterRole` 被 Viewer 拒绝（Forbidden）。

**所以：**

- 不能从这份快照判断“RBAC 权限够不够”；
- 不能因为没看到 ClusterRole 就说“没有 RBAC”；
- 迁移/重装必须按目标 chart 的 RBAC 清单单独核对。

**[证据 + 待验证]**

---

## 6. 写链路：controller → acme-dns → PostgreSQL

### 6.1 四跳

```mermaid
flowchart LR
    C["controller"] -->|"HTTP POST /update"| S["Service acmedns:80"]
    S -->|"targetPort 8080"| P["acmedns Pod"]
    P -->|"SQL"| PG["Pgpool:5432"]
    PG --> DB["PostgreSQL"]
    DB --> V["PVC 300Gi → Longhorn"]
```

| 跳 | YAML 依据 | 含义 |
| --- | --- | --- |
| controller → Service | ClusterIssuer `acmeDNS.host: http://acmedns.cert-manager.svc.cluster.local` | 集群内 HTTP |
| Service → Pod | `port: 80` → `targetPort: 8080` | acme-dns API |
| Pod → Pgpool | ConfigMap `database.connection` | `postgresql-postgresql-ha-pgpool.postgresql.svc:5432/acmedns` |
| Pgpool → PostgreSQL | StatefulSet + headless Service | 3 副本，2 Ready |
| PostgreSQL → Longhorn | PVC / PV / Longhorn Volume | 3 × 300Gi |

### 6.2 acme-dns 配置

[`../cert-manager-lease/yaml/configmap-acmedns.yaml`](../cert-manager-lease/yaml/configmap-acmedns.yaml)：

```ini
[general]
    listen = "0.0.0.0:5353"
    protocol = "both4"
    domain = "auth.dv.shopee.io"
    nsname = "auth.dv.shopee.io"
    nsadmin = "hostmaster.dv.shopee.io"
    records = []
    debug = false
[database]
    engine = "postgres"
    connection = "postgres://acmedns:[REDACTED]@postgresql-postgresql-ha-pgpool.postgresql.svc.cluster.local:5432/acmedns?sslmode=disable"
[api]
    ip = "0.0.0.0"
    disable_registration = true
    port = "8080"
    tls = "none"
    corsorigins = ["*"]
[logconfig]
    loglevel = "info"
    logtype = "stdout"
    logformat = "text"
```

| 字段 | 含义 | 现场影响 |
| --- | --- | --- |
| `general.listen` | DNS 监听地址 | **5353**，不是 53 |
| `general.protocol` | UDP/TCP 都监听 | Service 同时映射 53/UDP、53/TCP |
| `general.domain` | 验证记录所属域 | `<uuid>.auth.dv.shopee.io` |
| `general.nsname` | auth 区的 NS 名 | 对外 NS 记录用 |
| `general.records` | 静态记录 | `[]`，TXT 全在 PostgreSQL |
| `database.connection` | PostgreSQL 连接串 | 指向 Pgpool；口令已脱敏 |
| `api.port` | 更新 API 端口 | 8080 |
| `api.disable_registration` | 禁止 `/register` | 不能自助注册新账号 |
| `api.tls` | API 是否 TLS | `none`，集群内明文 HTTP |
| `corsorigins` | CORS | `*` |

**两个端口不要混：**

- **5353**：acme-dns 的 DNS 监听；Service 把 53 映射到 5353；
- **8080**：acme-dns 的 HTTP API；Service 把 80 映射到 8080。

`disable_registration = true` 意味着迁移时不能“起个新 acme-dns 就自动注册”；账号必须提前在数据库/注册流程里准备好，并写进 `acmedns.json`。**[证据 + 原理]**

### 6.3 Service 与 Endpoints

```yaml
apiVersion: v1
kind: Service
metadata:
  name: acmedns
  namespace: cert-manager
spec:
  clusterIP: 192.168.170.105
  ports:
  - name: dns
    port: 53
    protocol: UDP
    targetPort: 5353
  - name: dns-tcp
    port: 53
    protocol: TCP
    targetPort: 5353
  - name: http
    port: 80
    protocol: TCP
    targetPort: 8080
  selector:
    app: acmedns
```

| 端口名 | Service 端口 | 协议 | targetPort | 用途 |
| --- | ---: | --- | ---: | --- |
| `dns` | 53 | UDP | 5353 | DNS 查询 |
| `dns-tcp` | 53 | TCP | 5353 | DNS TCP 回退 |
| `http` | 80 | TCP | 8080 | acme-dns `/update` |

Endpoints 有 2 个 Pod，和 Deployment 2/2 一致。**[证据]**

### 6.4 PostgreSQL / Pgpool / Longhorn

```mermaid
flowchart LR
    A["acme-dns"] -->|"5432"| P["Service pgpool"]
    P --> PG1["postgresql-0"]
    P --> PG2["postgresql-1 (Pending)"]
    P --> PG3["postgresql-2"]
    PG1 --> V0["PVC-0 300Gi"]
    PG2 --> V1["PVC-1 300Gi"]
    PG3 --> V2["PVC-2 300Gi"]
    V0 --> L0["Longhorn healthy"]
    V1 --> L1["Longhorn unknown"]
    V2 --> L2["Longhorn healthy"]
```

| 项 | 现场 |
| --- | --- |
| Pgpool | 2/2 |
| PostgreSQL StatefulSet | 3 副本，2 Ready；`postgresql-1` Pending |
| 镜像 | `postgresql-repmgr:15.1.0-debian-11-r29` |
| 同步副本 | `POSTGRESQL_NUM_SYNCHRONOUS_REPLICAS=2` |
| 连接上限 | `POSTGRESQL_MAX_CONNECTIONS=1600` |
| TLS | `POSTGRESQL_ENABLE_TLS=no` |
| PVC | 3 × 300Gi，`storageClassName: longhorn` |
| PV reclaim | `Delete` |
| Longhorn | 2 healthy，1 unknown |

**三个卷的细节：**

| PVC | Longhorn 状态 | 当前节点 | lastBackupAt（CST） |
| --- | --- | --- | --- |
| `data-...-0` | attached / **healthy** | `10-188-64-75...` | 2026-11-29 16:00:06 |
| `data-...-1` | attached / **unknown** | `10-188-64-77...` | 2026-09-22 16:00:57 |
| `data-...-2` | attached / **healthy** | `10-188-132-1...` | 2026-11-29 16:00:01 |

**怎么读：**

- PVC/PV `Bound` 只说明绑定关系，不证明数据库事务一致；
- Longhorn `healthy` 只说明存储层副本状态，不证明备份可恢复；
- `lastBackupAt` 是控制面记录，没验证备份文件/恢复结果；
- `postgresql-1` Pending 的调度条件停留在 2026-09-22，不能当成今天重新计算的全部节点条件；
- 迁移前要单独核对主从角色、实际可用副本、逻辑备份/恢复演练。

**[证据 + 推断]**

### 6.5 `/update` 的语义

```http
POST /update
Authorization: Basic <username:password>
Content-Type: application/json

{"subdomain": "<uuid>", "txt": "<base64url SHA256>"}
```

- 一个 `subdomain` 对应一条 TXT；
- 覆盖写，不是追加；
- 同一 subdomain 并发写两个 challenge，后写覆盖先写；
- `allowfrom` 限制来源 IP；迁移后 Pod CIDR 变了要同步改；
- `disable_registration=true` 时，不能通过 API 新注册。

### 6.6 写链的失败边界

| 失败点 | 现象 | 先看 |
| --- | --- | --- |
| ClusterIssuer host 错 | controller 连不上 acme-dns | `acmeDNS.host`、Service、DNS |
| Service 端口错 | 连接被拒/超时 | `port` / `targetPort` |
| `acmedns.json` 账号错 | 401 | Secret 内容（脱敏后） |
| `allowfrom` 不含 Pod IP | 403/401 | 注册 JSON、Pod 网段 |
| PostgreSQL 不可用 | 500/超时 | acme-dns 日志、Pgpool、PG |
| PVC/Longhorn 异常 | DB 起不来/写入失败 | PVC、PV、Longhorn Volume |
| 单槽位覆盖 | `incorrect TXT` | 并发、UUID、base+wildcard |

> 注意：`/health` 200 不代表 `/update` 能写；acme-dns 的健康检查不一定检查 DB。**[原理]**

---

## 7. 读链路：公网 DNS → Traefik → CoreDNS → acme-dns

### 7.1 Corefile

[`../cert-manager-lease/yaml/configmap-acmedns-coredns.yaml`](../cert-manager-lease/yaml/configmap-acmedns-coredns.yaml)：

```coredns
dv.shopee.io:53 {
    errors
    health {
        lameduck 5s
    }
    ready
    prometheus 0.0.0.0:9153
    template IN NS . {
        match "^(.+\\.)?dv\\.shopee\\.io\\.?$"
        answer "{{ .Name }} 30 IN NS a2un3e1e.nlb.sgw.shopeemobile.com."
        fallthrough
    }
    template IN SOA . {
        match "^(.+\\.)?dv\\.shopee\\.io\\.?$"
        answer "{{ .Name }} 30 IN SOA a2un3e1e.nlb.sgw.shopeemobile.com. hostmaster.shopee.io. 1 7200 900 1209600 86400"
        fallthrough
    }
    template IN TXT . {
        match "^_acme-challenge\\.(.+\\.)?dv\\.shopee\\.io\\.?$"
        answer "{{ .Name }} 30 IN CNAME 5b5cad94-a317-4747-bf7f-10ff05c23466.auth.dv.shopee.io."
        fallthrough
    }
    forward . 192.168.170.105 {
        force_tcp
    }
    cache 30
    loop
    reload
    loadbalance
}
```

逐段解释：

| 段 | 作用 | 关键点 |
| --- | --- | --- |
| `template IN NS` | 对 `dv.shopee.io` 及其子域返回 NS | 指向 `a2un3e1e.nlb...`（见 7.5） |
| `template IN SOA` | 返回 SOA | 同样是 `a2un3e1e.nlb...` |
| `template IN TXT` | 对 `_acme-challenge.*.dv.shopee.io` 返回 CNAME | 统一指向 UUID `5b5cad94-...` |
| `forward . 192.168.170.105` | 其余查询转给 acme-dns | **写死 ClusterIP**，`force_tcp` |
| `cache 30` | 缓存 30 秒 | 传播/排障时注意 |
| `loop` / `reload` / `loadbalance` | 标准插件 | — |

**关键理解：**

- `template` 只能影响**已经到达这个 CoreDNS** 的查询；它不能修改公网父域的 CNAME/NS 委派。
- TXT 模板返回的是 **CNAME**，不是 TXT；解析器会继续跟到 `UUID.auth.dv.shopee.io`，那条查询再被 `forward` 到 acme-dns。
- 所以 `cnameStrategy: Follow` 必须开；否则 cert-manager 自检不会跟着 CNAME 去查目标 TXT。**[原理 + 证据]**

### 7.2 Traefik / UDP 入口

| 层 | 现场配置 |
| --- | --- |
| Traefik 参数 | `--entrypoints.dns.address=:5353/udp` |
| Traefik Pod | `hostNetwork: true`，`hostPort: 5353/UDP` |
| Traefik Service | `port: 53/UDP` → `targetPort: dns` |
| IngressRouteUDP | `entryPoints: [dns]` → Service `acmedns-coredns:53` |
| acmedns-coredns Service | ClusterIP `192.168.230.47`，53/UDP + 53/TCP → Pod 53 |
| CoreDNS forward | `force_tcp` → `192.168.170.105:53` |
| acmedns Service | 53/UDP + 53/TCP → Pod 5353 |

> **三种记录不要混**：`_acme-challenge` 是 **CNAME**；`auth.dv.shopee.io` 是 **NS 委派**，不是 CNAME；NLB 名字再解析成 **A**。完整链条（CNAME → NS → A → NLB → 集群）见 [`tls-acme-primer.md`](tls-acme-primer.md) 的 7.11。

```yaml
apiVersion: traefik.containo.us/v1alpha1
kind: IngressRouteUDP
metadata:
  name: acmedns
  namespace: cert-manager
spec:
  entryPoints:
  - dns
  routes:
  - services:
    - name: acmedns-coredns
      port: 53
```

### 7.3 完整跳表

| # | 跳 | 协议 | 证据 |
| ---: | --- | --- | --- |
| 1 | 公网递归 / LE → 父域 DNS | DNS | `dig +trace` |
| 2 | 父域 → `auth.dv.shopee.io` NS | DNS | 实际是 `61u68o70...`（见 7.5） |
| 3 | NLB → Traefik `dns` :5353/UDP | UDP | Traefik 参数 + hostPort |
| 4 | Traefik Service 53/UDP → `dns` | UDP | Service 端口 |
| 5 | IngressRouteUDP → `acmedns-coredns:53` | UDP | YAML |
| 6 | CoreDNS → `forward 192.168.170.105:53` | TCP（`force_tcp`） | Corefile |
| 7 | acmedns Service 53 → Pod 5353 | TCP/UDP | Service |
| 8 | acme-dns → PostgreSQL | SQL | ConfigMap |

### 7.4 三个结构性缺口

1. **`forward` 写死 ClusterIP `192.168.170.105`。** 如果 `acmedns` Service 被删除重建、ClusterIP 变了，CoreDNS 会转发到旧 IP。迁移时不要照抄这个 IP；如果 CoreDNS 的解析路径能稳定解析 Service 名，优先用 Service 名，否则保留 IP 并纳入变更检查。**[证据]**
2. **只看到 UDP 入口。** 当前 Traefik 参数和 IngressRouteUDP 只覆盖 `:5353/udp`；没有发现 acmedns 的 `IngressRouteTCP` 或 `:53/tcp` 公网入口。内部 Service 同时有 TCP/UDP，不代表公网 TCP 53 已打通。**[证据 + 待验证]**
3. **Corefile 的 NS 名字和实际委派不一致。** 见 7.5。

### 7.5 公网委派 vs Corefile：最关键的现场事实

2026-11-29 的只读 DNS 查询结果：

| 查询 | 结果 | 含义 |
| --- | --- | --- |
| `dig TXT _acme-challenge.<7 个基础域> @8.8.8.8` / `@1.1.1.1` | 全部 **NXDOMAIN** | 公网拿不到预期的 CNAME/TXT |
| 直接问 `shopee.io` 父域权威 `ns-376.awsdns-47.com`，不递归 | `_acme-challenge.mvn.dv.shopee.io` TXT 返回带 **AA 的 NXDOMAIN** | 父域权威也认为记录不存在 |
| 问父域 `auth.dv.shopee.io NS` | 委派到 **`61u68o70.nlb.sgw.shopeemobile.com`** | 实际 auth NS |
| 查 `61u68o70...` A | `147.136.146.156` | 实际 NS 地址 |
| 本机直连 `147.136.146.156` 的 UDP 53 / TCP 53 | **超时** | 本机没拿到权威回答；不能断言归属/删除 |
| 查 Corefile 里的 `a2un3e1e.nlb.sgw.shopeemobile.com` | 本地和公共递归都 **NXDOMAIN** | 模板引用的是另一个当前不能解析的名字 |
| 查 `auth.dv.shopee.io NS` / `UUID.auth... TXT`（公共递归） | **SERVFAIL** | auth 区本身没有形成可用解析 |
| 本机内网 DNS `10.12.2.3/.4` | 业务域名返回业务 CLB 的 CNAME，不是预期 TXT 链 | 内外解析视图不同 |

**结论：**

- 公网 `_acme-challenge` 在父域就 NXDOMAIN；CoreDNS 模板很可能**根本没被公网查询命中**。
- `auth.dv.shopee.io` 的 NS 本身是存在的，指向 `61u68o70...`；`<subdomain>.auth...` 是 acme-dns **动态回答**的记录，不会出现在父域记录列表里。
- Corefile 的 NS/SOA 回答写的是 `a2un3e1e...`，与公网实际 `61u68o70...` 不一致；这是配置漂移，但 TXT 查询按父域 NS 走，不一定是第一断点。
- 仅修改 Corefile 的 UUID 或 NS 名字，**不能**补齐父域的 `_acme-challenge` CNAME；必须在公网 DNS 侧补记录，并验证 NLB / 动态 TXT。
- 不能仅凭只读集群资源判断“是谁、何时改了父域”，这需要 DNS 变更记录/云平台权限。**[待验证]**

> **2026-12-06 核对补充**：`auth` NS 已存在并指向可进入集群的 NLB；`<subdomain>.auth...` 不在父域记录列表里是正常的。当前第一断点更可能是 `_acme-challenge` CNAME 缺失；`a2un3e1e` 是 Corefile 旧名字，属于次要漂移。用 `dig @61u68o70... TXT <subdomain>.auth... +norecurse` 验证动态记录。

### 7.6 两套 DNS 不要混

| 系统 | 作用 | 服务对象 | 本文 |
| --- | --- | --- | --- |
| kube-system CoreDNS / NodeLocal | 集群服务发现（`*.svc.cluster.local`） | Pod 里的应用 | 不涉及 |
| cert-manager/acmedns-coredns | `dv.shopee.io` 的 NS/SOA/TXT 模板 + 转发 | **公网 Let's Encrypt / 自检** | 本文重点 |

LE 的验证器在公网，它**不会**用集群的 CoreDNS；所以“Pod 里 `dig` 能通”不能证明 LE 能查到。**[原理]**

---

## 8. 消费层：Ingress / Secret / Service

### 8.1 Certificate → Secret → 消费者

| Certificate | TLS Secret | 消费者/后端 | 当前状态 |
| --- | --- | --- | --- |
| `ui-crdb` | `crdb-tenant/ui-crdb-tls` | 已查资源未发现引用 | 不能据此删除 |
| `reposilite` | `reposilite/reposilite-tls` | `Ingress/reposilite` → `Service/reposilite:8080`；2 Ready Endpoints；Deployment 2/2 | 后端仍在，证书已过期 |
| `coder` | `shopee-operating/coder-tls` | `Ingress/coder` → `Service/coder:80`；Endpoints 空；未发现 Deployment | 后端缺失 |
| `mattermost` | `shopee-operating/mattermost-tls` | 已查 TLS 入口未发现引用；NodePort 32141→8065，Endpoints 空 | 无 TLS 消费者 |
| `n8n` | `shopee-operating/n8n-tls` | 已查资源未发现引用；当前 Service 清单未发现 n8n | 无消费者 |
| `proxy` | `shopee-operating/proxy-tls` | `Ingress/proxy` → `Service/proxy` 的 `/ws*` 端口；Deployment 0；Endpoints 空 | 后端缺失 |
| `tooljet` | `shopee-operating/tooljet-tls` | `Ingress/tooljet` → `Service/tooljet:80`；Deployment 0；Endpoints 空 | 后端缺失 |

### 8.2 四个 Ingress

| Ingress | host | backend | TLS |
| --- | --- | --- | --- |
| `reposilite/reposilite` | `mvn.dv.shopee.io` | `reposilite:8080` | `reposilite-tls` |
| `shopee-operating/coder` | `coder.dv.shopee.io`、`*.coder.dv.shopee.io` | `coder:http` | `coder-tls`（两个 host） |
| `shopee-operating/proxy` | `p.dv.shopee.io` | `proxy:proxy-ws` ~ `proxy-ws-4`（`/ws` ~ `/ws4`） | `proxy-tls` |
| `shopee-operating/tooljet` | `tj.dv.shopee.io` | `tooljet:80` | `tooljet-tls` |

这 4 个 Ingress **没有** cert-manager 的 Issuer 注解；证书由显式 Certificate 管理，Ingress 只引用 `tls.secretName`。**[证据]**

### 8.3 三个 Secret 没有消费者

`ui-crdb-tls`、`mattermost-tls`、`n8n-tls` 在已查 Ingress / IngressRoute 中没找到引用。但这**不等于可以删**：

- 可能有未采集的消费者（其他 namespace、其他 IngressClass、外部系统）；
- 业务保留范围要单独确认；
- 删 Secret 会让潜在入口立刻没有证书。

### 8.4 Traefik 的 TLS 读法

- 业务 HTTPS entryPoint 是 `websecure=:8443/tcp`，`hostPort: 8443`；
- **不要**把 Service 的 `443 → git-https` 当成 websecure；`git-https` 的 targetPort 是 `38443`，是另一个入口；
- `websecure` 开了 `http.tls=true`，默认会选 SNI 匹配的证书；没有匹配时可能返回 Traefik 默认证书（`TRAEFIK DEFAULT CERT`）。

### 8.5 本机 TLS 探测（补充证据）

| 域名 | 探测结果 | 解读 |
| --- | --- | --- |
| `mvn` / `coder` / `p` / `tj` | 返回与 Certificate 到期日一致的 2025 年过期证书 | 入口证书与资源记录吻合；不代表 Secret 字节级相同 |
| `ui-crdb` / `mm` / `n8n` | 返回 `TRAEFIK DEFAULT CERT` | 没有匹配的业务证书；默认证书到期日 2027 不代表业务续期正常 |

探测不是业务 HTTP 健康检查；没有读取 TLS Secret，所以不能证明“入口证书 = Secret 内容”。**[证据 + 边界]**

### 8.6 全局扫描范围

- 84 个 Ingress、24 个 IngressRoute、3 个 IngressRouteTCP、1 个 IngressRouteUDP；
- 4 个 Ingress 明确引用 TLS Secret；
- 未发现 TLSStore / TLSOption；
- IngressClass 资源数量为 0，但 Traefik 开启了 `providers.kubernetesingress` / `providers.kubernetescrd`，不能据此判断它不处理 Ingress。

**[证据]**

---

## 9. 耦合与变更矩阵

### 9.1 五组“死耦合”

| # | 配置 A | 配置 B | 必须一致 | 漂移后果 |
| ---: | --- | --- | --- | --- |
| 1 | Corefile 的 CNAME 目标 UUID | `acmedns.json` 的 `subdomain` / `fulldomain` | 同一个 UUID | LE 跟到空/旧 TXT |
| 2 | Corefile 的 NS/SOA 名字 | 公网 `auth.dv.shopee.io` 的 NS 委派 | 同一个 NLB 名字 | 公网查询根本到不了 CoreDNS |
| 3 | Corefile `forward` 的 IP | `acmedns` Service 的 ClusterIP | 同一个 IP | 转发到旧 IP，查不到 TXT |
| 4 | ClusterIssuer `cnameStrategy` | 公网 CNAME | `Follow` | 自检不跟 CNAME，直接判无 TXT |
| 5 | Certificate `secretName` + namespace | Ingress `tls.secretName` + namespace | 同名同 namespace | 入口用旧证书/默认证书 |

外加两条：

| # | 配置 A | 配置 B | 漂移后果 |
| ---: | --- | --- | --- |
| 6 | `acmedns.json` 的 `allowfrom` | controller Pod 源 IP / 网段 | `/update` 被拒 |
| 7 | PostgreSQL 的注册记录 | `acmedns.json` | 写错 subdomain / 401 / 查不到 |

### 9.2 变更矩阵

| 想改什么 | 改哪里 | 影响 | 注意 |
| --- | --- | --- | --- |
| 加/改域名 | 对应 `Certificate.spec.dnsNames` | 触发重新签发 | 所有 SAN 一起签；wildcard 要 DNS-01 |
| 换 issuer/CA | `Certificate.spec.issuerRef` 或 `ClusterIssuer` | 所有引用者重签 | 先 staging 验证 |
| 换 acme-dns 地址 | `ClusterIssuer.solvers[].dns01.acmeDNS.host` | 所有证书 | 同步 Service/DNS |
| 换 acme-dns 账号 | Secret `cert-manager/acme-dns` | 所有证书 | 必须和 DB/CNAME 对齐 |
| 改 Corefile UUID | ConfigMap `acmedns-coredns` | 所有证书 | 同步 Secret/DB；只改一边 = 指向另一个错 |
| 改 NS 名字 | ConfigMap + 公网父域 | 所有证书 | 公网委派才是关键 |
| 改 forward IP | ConfigMap `acmedns-coredns` | 所有查询 | 优先用 Service 名 |
| 改 TLS Secret 名 | Certificate + Ingress | 该业务 | 两边必须同步 |
| 换 namespace | Certificate/Ingress/ClusterIssuer Secret | 该业务/全局 | `--cluster-resource-namespace` 要一起看 |
| 加并发 | controller `--max-concurrent-challenges` | 所有 challenge | 单槽位下不是修复，可能放大冲突 |
| 扩 PG 存储 | PVC/Longhorn | acme-dns 数据 | 先备份，注意 reclaim `Delete` |
| 升级 cert-manager | chart/CRD/RBAC | 全局 | 逐 minor，核对 CRD conversion |

### 9.3 责任边界

| 边界 | 谁 | 不该做什么 |
| --- | --- | --- |
| Certificate / Ingress | 应用/运维 | 不要手改 CR/Order/Challenge |
| ClusterIssuer | 平台/运维 | 不要把所有证书都指向未验证的 staging |
| ACME 账号 Secret | controller | 不要手改/删除 |
| `acmedns.json` | 运维 | 不要和 DB/CNAME 脱节 |
| acme-dns / CoreDNS | 运维 | 不要只改模板不改公网 |
| 公网父域 / NLB | 网络/DNS 团队 | 不要在集群里“假装”改好了 |
| PostgreSQL / Longhorn | 平台 | 不要只备份 YAML |
| CRD / RBAC / webhook | 平台 | 不要跳过版本兼容 |

---

## 10. 读资源的顺序与命令

### 10.1 推荐顺序

1. **Certificate**：`spec` 要什么，`status` 现在是什么；
2. **ClusterIssuer**：哪个 CA、哪个 solver、哪个 Secret；
3. **controller 参数/日志**：并发、递归 DNS、最近错误；
4. **CertificateRequest / Order / Challenge**：卡在哪一层；
5. **acme-dns ConfigMap/Service**：写链路；
6. **CoreDNS / Traefik**：读链路；
7. **公网 DNS**：CNAME / NS / TXT 实际值；
8. **TLS Secret / Ingress**：最后有没有落到入口。

### 10.2 命令

```bash
# 1) 证书总览
kubectl get certificate -A -o wide

# 2) 单张证书
kubectl -n reposilite describe certificate reposilite
kubectl -n reposilite get certificate reposilite -o yaml

# 3) issuer
kubectl get clusterissuer letsencrypt -o yaml
kubectl get clusterissuer letsencrypt-staging -o yaml

# 4) 过程对象
kubectl get certificaterequest,order,challenge -A -o wide
kubectl -n reposilite describe challenge <name>

# 5) controller 日志
kubectl -n cert-manager logs deploy/cert-manager --since=1h \
  | grep -Ei "acme|dns|challenge|propagat|error"

# 6) acme-dns 配置
kubectl -n cert-manager get configmap acmedns -o yaml
kubectl -n cert-manager get svc acmedns -o yaml
kubectl -n cert-manager get endpoints acmedns

# 7) CoreDNS / Traefik
kubectl -n cert-manager get configmap acmedns-coredns -o yaml
kubectl -n cert-manager get ingressrouteudp acmedns -o yaml
kubectl -n traefik-labs get svc traefik -o yaml
```

### 10.3 一行看全

```bash
kubectl get certificate -A -o json | jq -r '.items[] | [
  .metadata.namespace,
  .metadata.name,
  ([.status.conditions[]? | select(.type=="Ready") | .status][0] // "-"),
  (.status.notAfter // "-"),
  (.status.renewalTime // "-"),
  (.status.revision // "-"),
  (.status.failedIssuanceAttempts // "-")
] | @tsv' | column -t
```

> 需要 `jq`；没有的话用 `-o custom-columns` 或 `kubectl get ... -o wide`。

---

## 11. 迁移边界：哪些要带走

### 11.1 必须评估的状态

| 类别 | 对象/位置 | 处理 |
| --- | --- | --- |
| 证书期望 | 7 个 Certificate；2 个 ClusterIssuer | 先确认域名/业务保留范围，清理 spec |
| ACME 账号私钥 | `cert-manager` 的两个账号 Secret | 保留账号则安全迁移；也可重新注册 |
| acme-dns 更新账号 | `Secret/acme-dns` 的 `acmedns.json` | 必须和 DB、CNAME、`allowfrom` 配套 |
| acme-dns 数据库 | PostgreSQL `acmedns` 库 | 备份/恢复演练；不能只靠 YAML |
| 业务证书/私钥 | 7 个 `*-tls` | 安全备份；过期证书不能作为有效回滚 |
| 公网 DNS | CNAME、NS 委派、auth NS | 不在 Kubernetes 里；必须实际验证 |
| 内部 webhook 信任 | CA、serving cert、caBundle | 新安装重新生成，不盲拷 |
| 在途状态 | CR / Order / Challenge、临时私钥 | 保留排障证据，通常不迁 |
| 安装权限/二进制 | RBAC、CRD、chart values、自建 controller 源码/digest | 按版本重建 |

### 11.2 不要带走

- Certificate / CR / Order / Challenge 的 `status`、UID、resourceVersion；
- 历史 CR / Order / Challenge（让新 controller 重新协调）；
- 已经过期的证书当作“有效回滚”；
- 旧 `caBundle`（新安装重新生成）；
- 写死的 ClusterIP（`192.168.170.105`）；
- `latest` 标签当作版本（记录 digest）。

### 11.3 两条路线

| 路线 | 保留/重建 | 适用 | 代价 |
| --- | --- | --- | --- |
| **A：继续用 acme-dns** | DB、更新账号、验证域、CNAME/NS、UDP/TCP 入口；再迁 cert-manager 和消费者 | 能找回注册状态、DNS 管理权、自建镜像来源 | 继续维护 PG + CoreDNS + DNS 服务 |
| **B：改用组织 DNS provider / 独立验证区** | 新 provider 凭证、最小权限验证区、solver、委派 | 有受支持的 DNS API 和组织管理方式 | 重新验证权限/传播；改 solver 是正式变更 |

wildcard 仍然需要 DNS-01。改 solver/provider/验证域会改变续期行为，必须走正式变更评审。**[原理]**

### 11.4 迁移风险清单

| 风险 | 影响 | 建议 |
| --- | --- | --- |
| 自建 controller 源码/digest 不明 | 行为与上游不一致 | 找回构建来源；升级前回归 |
| acme-dns `latest` | 不可复现 | 固定 tag/digest |
| Corefile 写死 ClusterIP | 换集群必坏 | 用 Service 名或纳入检查 |
| 所有验证名共用一个 UUID | base+wildcard 冲突；一处漂移全挂 | 独立 subdomain 或串行 |
| `disable_registration=true` | 不能自助注册 | 写清注册/恢复流程 |
| PG 2/3、一个卷 unknown | 数据可用性未验证 | 逻辑备份 + 恢复演练 |
| PVC reclaim `Delete` | 删 PVC 触发卷删除 | 先保全数据 |
| 公网只有 UDP 53 | 强制 TCP 的解析器失败 | 评估 `IngressRouteTCP` |
| staging/prod 共用 solver | 测试覆盖生产 TXT | 串行/隔离验证目标 |
| 过期证书 | 不能作为有效回滚 | 重新签发后再切换 |
| CRD conversion None / 版本老 | 升级 schema 不兼容 | 逐 minor 升级 |
| 没有验证监控 | 过期一年无人发现 | 补 9402 指标告警 |

---

## 12. 术语表

| 术语 | 一句话解释 |
| --- | --- |
| Certificate | “我要一张什么证书”的长期期望 |
| ClusterIssuer | 集群级签发策略（ACME 服务器、账号、solver） |
| CertificateRequest | 一次 CSR / 签发请求 |
| Order | 一次 ACME 订单 |
| Challenge | 某个域名的验证任务 |
| Authorization | ACME 对某个域名的授权状态 |
| `renewalTime` | 计划续期时间，不是重试时间 |
| `revision` | 成功签发的版本号 |
| `nextPrivateKeySecretName` | 在途签发的临时私钥 Secret |
| `failedIssuanceAttempts` | 连续失败次数（受退避影响） |
| acme-dns | 只提供 TXT 写入 API 的小型权威 DNS |
| Corefile | acmedns-coredns 的配置 |
| CNAME | DNS 别名；这里把 challenge 名指向 acme-dns |
| NS | 把某个 DNS 区委派给指定服务器 |
| NLB | 公网负载均衡，DNS 的落点 |
| Pgpool | PostgreSQL 连接池/代理 |
| Longhorn | 集群的持久卷存储 |
| cainjector | 把 CA 注入 webhook 配置 |
| caBundle | webhook 配置里信任的 CA |
| `failurePolicy: Fail` | webhook 不可达时拒绝写入 |

---

## 13. 自测

<details>
<summary>1. 为什么“controller 能写 TXT”不代表“LE 能查到”？</summary>

写链路是 controller → acme-dns API → PostgreSQL；读链路是公网 DNS → 父域 CNAME/NS → NLB → Traefik → CoreDNS → acme-dns。两条链完全独立，写成功只说明纸条进了信箱，不说明别人能找到信箱。
</details>

<details>
<summary>2. Corefile 里的 `template IN TXT` 返回的是什么？</summary>

返回的是 CNAME，指向 `5b5cad94-....auth.dv.shopee.io`。解析器会继续查这个目标的 TXT，那条查询再被 `forward` 到 acme-dns。
</details>

<details>
<summary>3. 为什么 `cnameStrategy` 必须是 `Follow`？</summary>

因为 Corefile 对 challenge 名返回的是 CNAME，不是 TXT。不 Follow 的话，cert-manager 自检在原名上查不到 TXT，就不会 Accept challenge。
</details>

<details>
<summary>4. 7 张 Certificate 为什么都只差 30 天续期？</summary>

都没有显式 `renewBefore`，使用默认值“实际证书寿命的 1/3”；90 天证书 → 30 天。
</details>

<details>
<summary>5. `revision` 不涨说明什么？</summary>

没有新的成功签发。可能卡在 CR / Order / Challenge / solver，也可能证书还没写进 Secret。
</details>

<details>
<summary>6. 为什么只有 2 个 Challenge 有 status？</summary>

`--max-concurrent-challenges=2` 只允许两个同时处理；另外两个槽位被 reposilite 和 coder 的 pending challenge 占着，其余 8 个在队列里没有 status。
</details>

<details>
<summary>7. 为什么不能只改 Corefile 修好续期？</summary>

Corefile 只能回答已经到达 CoreDNS 的查询；公网父域的 CNAME/NS 委派、实际 auth NS、NLB 后端都要一起对账。只改模板，公网查询仍然到不了它。
</details>

<details>
<summary>8. 为什么删 PVC 很危险？</summary>

PVC 的 reclaimPolicy 是 `Delete`；删 PVC 会触发底层 Longhorn 卷删除，acme-dns 的注册/TXT 状态就没了。
</details>

<details>
<summary>9. webhook 的 CA 和业务证书是什么关系？</summary>

两套独立信任链。webhook CA 由 cert-manager 自己维护，给 API Server 验证 webhook；业务证书由 Let's Encrypt 签发，给公网客户端验证网站。webhook 坏了会影响 cert-manager 资源写入，但不会直接让业务证书过期。
</details>

<details>
<summary>10. 迁移时哪些状态不能只靠 YAML？</summary>

ACME 账号 Secret、`acmedns.json`、PostgreSQL 的 `acmedns` 库、公网 DNS 委派、业务 TLS Secret、自建 controller 的源码/digest。YAML 只是配置，不是数据/凭证的完整备份。
</details>

---

## 参考与文件索引

| 文件 | 内容 |
| --- | --- |
| [`README.md`](README.md) | 目录、60 秒模型、现场结论 |
| [`tls-acme-from-scratch.md`](tls-acme-from-scratch.md) | 原理篇 |
| [`cert-manager-ops-runbook.md`](cert-manager-ops-runbook.md) | 排障、修复、迁移 |
| [`yaml-index.md`](yaml-index.md) | 333 个资源的索引与提取方法 |
| [`../cert-manager-lease/yaml/`](../cert-manager-lease/yaml/) | 23 个核心对象的单文件 YAML（2026-10-19） |
| [`../cert-manager-lease/evidence/`](../cert-manager-lease/evidence/) | 旧快照的时间线、renewal 反推、命令 |
| [`sg10-cert-manager-overview.html`](sg10-cert-manager-overview.html) | 2026-11-29 的完整 HTML 证据 |

| 编号 | 来源 | 用途 |
| --- | --- | --- |
| O1 | [cert-manager v1.10 ACMEDNS](https://cert-manager.io/v1.10-docs/configuration/acme/dns01/acme-dns/) | acme-dns solver |
| O2 | [cert-manager v1.10 Certificate](https://cert-manager.io/v1.10-docs/usage/certificate/) | 字段/默认值 |
| O3 | [cert-manager v1.10 DNS01](https://cert-manager.io/v1.10-docs/configuration/acme/dns01/) | 自检/CNAME |
| O4 | [cert-manager v1.10 Backup and Restore](https://cert-manager.io/v1.10-docs/devops-tips/backup/) | 备份边界 |
| O5 | [cert-manager v1.10 Webhook](https://cert-manager.io/v1.10-docs/concepts/webhook/) | 准入/内部 TLS |
| O6 | [cert-manager v1.10 CA Injector](https://cert-manager.io/v1.10-docs/concepts/ca-injector/) | caBundle |
