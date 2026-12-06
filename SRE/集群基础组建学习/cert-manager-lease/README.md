# cert-manager 证书续期链路：从 90 天租约到 DNS-01 自动续签

> **版本**：2026-11-29
> **范围**：`cls-94kdwxfj` 集群里 `cert-manager` 命名空间的 controller / webhook / cainjector / acme-dns / acmedns-coredns，以及 2 个 ClusterIssuer、7 张 Certificate、它们引用的 TLS Secret。
> **数据来源**：2026-10-19 的 `kubectl get -o yaml` 快照（[`../evidence/`](../evidence/)），加上本目录的整理与推导。
> **标记约定**：
>
> - `[证据]`：快照里的 YAML / 字段能直接确认；
> - `[原理]`：cert-manager / ACME / acme-dns / DNS 的通用机制；
> - `[推断]`：配置能支撑，但没有直接观测；
> - `[待验证]`：需要补充证据（见 [`evidence/commands.md`](evidence/commands.md)）。

相关文档：[`report.html`](../report.html) 第 04 章（外部访问、路由与证书）、[`网络与DNS.md`](../网络与DNS.md)（K8s DNS 基础）、[`dns-nodelocal/README.md`](../dns-nodelocal/README.md)（kube-system 的 DNS，和本文是两套）。

> **更新提示（2026-12-05）**：本目录基于 **2026-10-19** 快照。2026-11-29 的新快照（333 个资源、含 7 个 pending Order / 10 个 Challenge、实际公网 DNS 委派证据）已经整理成一套新文档：[`../cert-manager/`](../cert-manager/)。新快照里 `failedIssuanceAttempts` 已涨到 14–19，大部分证书的 `lastFailureTime` 更新到 2026-11-14/16，实际 `auth` 委派是 `61u68o70...` 而 Corefile 里是 `a2un3e1e...`。本文的 renewalTime 反推、时间线和命令仍有参考价值，但**现状与根因判断以新文档为准**。

---

## 0. 30 秒结论

1. **这套续的是 Let's Encrypt 的 TLS 证书（90 天有效期），不是域名注册。** 域名注册在注册商那边按年续费，cert-manager 管不到。
2. **续期不是 cron，是控制器对每张 Certificate 的 `status.renewalTime` 做比较。** 本集群 7 张证都是 90 天、在第 60 天进入续期（到期前 30 天，正好是寿命的 2/3），说明没写 `renewBefore`，走默认规则。
3. **一次续期要穿过四个系统**：K8s API（Certificate → CertificateRequest → Order → Challenge）→ acme-dns HTTP API（写 TXT）→ 公网 DNS（NLB → Traefik UDP → acmedns-coredns → acme-dns）→ Let's Encrypt（自检 + 验证 + 签发）→ 回到 TLS Secret。
4. **当前 7 张证全部 `Ready=False/Expired` + `Issuing=True/Renewing`**，`failedIssuanceAttempts` 13–18，`nextPrivateKeySecretName` 已生成但 `revision` 没涨：**卡在“已开始签发、没拿到新证书”**。
5. **7 张证在 2026-09-22 09:50:07/08 同一秒失败**，跨 2 个命名空间、7 个域名：这是**共享依赖**故障，不是某张证的 `dnsNames` 写错。
6. **最值得先查的三件事**：① Corefile 里固定 UUID 的 CNAME 和 `acme-dns` 注册信息是否还对得上；② acme-dns API/PostgreSQL 是否还能写；③ 公网 DNS 能不能真的查到那条 TXT。缺的证据和命令见第 9 节。

**一张图记住链路：**

```text
Certificate(spec)
   │ ① 到期前 30 天
   ▼
cert-manager controller ──② 生成新私钥──► Secret <cert>-<rand>
   │ ③ 创建 CertificateRequest(CSR)
   ▼
CertificateRequest ──④ newOrder──► Order ──⑤ 每个域名──► Challenge(dns-01)
                                                             │
                                    ⑥ POST /update            ▼
                              acme-dns ◄────────────── acmeDNS solver
                                 │ ⑦ 写 PostgreSQL
                                 ▼
                          TXT <uuid>.auth.dv.shopee.io   ← ⑧ 应答
                                 ▲
                 ⑨ 自检（8.8.8.8/1.1.1.1，Follow CNAME）
                                 │
                          cert-manager
                                 │ ⑩ Accept
                                 ▼
                         Let's Encrypt ──⑪ 自己查公网 DNS──► NLB → Traefik → acmedns-coredns → acme-dns
                                 │ ⑫ 验证通过、签发
                                 ▼
                    CertificateRequest.Ready ──⑬ 写入──► Secret <secretName>
                                 │
                                 ▼
                    Certificate.Ready=True, revision++, renewalTime 重算
                                 │ ⑭
                                 ▼
                    Ingress/Traefik 监听到 Secret 变化 → 新连接用新证书
```

> **一句话类比**：`Certificate` 是“门禁卡申请单”，`ClusterIssuer` 是“找哪个发卡机构”，DNS-01 是“在域名下留一张只有控制者能留的纸条”，acme-dns 是“代你保管纸条的信箱”，CNAME 是“告诉发卡机构去哪个信箱看”，TLS Secret 是“拿到的新门禁卡”，Ingress/Traefik 是“门口的读卡器”。

---

## 1. 先把“租约”说清楚

### 1.1 四种“租约”，只有一种归这套管

| 你可能说的“租约” | 实际指什么 | 谁管理 | 本集群对应 |
| --- | --- | --- | --- |
| 域名租约 | 域名注册有效期（通常 1 年） | 域名注册商 | **不在这套里** |
| DNS 记录租约 | TTL，缓存多久 | 权威 DNS / 递归 DNS | Corefile 里 TTL 30s、`cache 30` |
| **TLS 证书租约** | 证书有效期（Let's Encrypt 90 天） | CA + cert-manager | **本文讲的就是这个** |
| ACME 授权 | 一次域名控制权验证，通常几十分钟 | ACME 服务器 | 每次签发/续期临时创建 |

所以下文说“续租”，统一指 **TLS 证书到期前的自动续签**；说“租约长度”，指证书的 `notAfter - notBefore`。

### 1.2 为什么是 90 天 + 提前 30 天

`[原理]` 本集群这些证书的有效期是 90 天（Let's Encrypt 当时的默认）。90 天短到必须自动化，长到足够做重试，是刻意的设计：

- 有效期短 → 私钥泄露/配置错误的暴露窗口小；
- 提前 1/3 续期 → 留 30 天给 DNS 传播、ACME 验证、限流、人工介入；
- 如果到期才续，一次 DNS 抖动就会直接造成线上 TLS 失败。

本集群的实际情况正好说明“30 天缓冲也不够”：2025-09 开始续期，2025-10 全部过期，故障持续了整整一个续期窗口（[`evidence/timeline.md`](evidence/timeline.md)）。

### 1.3 为什么用 DNS-01，而不是 HTTP-01

ACME 验证“你控制这个域名”有几种方式，本集群只配了 DNS-01：

| 方式 | 怎么证明 | 限制 | 本集群 |
| --- | --- | --- | --- |
| HTTP-01 | 在 `http://<domain>/.well-known/acme-challenge/<token>` 放一段内容 | 80 端口必须公网可达；**不能签 wildcard** | 未配置 |
| DNS-01 | 在 `_acme-challenge.<domain>` 放一条 TXT | 需要能改 DNS；支持 wildcard | **唯一配置** |
| TLS-ALPN-01 | 443 上特殊握手 | 需要 443 可达；不能签 wildcard | 未配置 |

本集群有 3 张 wildcard 证（`coder`、`mattermost`、`proxy`），**必须**用 DNS-01；再加上很多服务不一定愿意暴露 80 端口，DNS-01 是更自然的选择。

### 1.4 为什么还要 acme-dns

如果公司的 DNS 提供商有 API，cert-manager 可以直接调它的 API 写 TXT。但很多环境里：

- 权威 DNS 在集团/网络团队手里，不开放写 API；
- 或者开放 API 的成本很高，不想为了 ACME 把整个 zone 的写权限给集群。

acme-dns 的思路是“**只把 challenge 这一小段委派出来**”：

1. 在公网 DNS 里把 `_acme-challenge.<domain>` CNAME 到 `<uuid>.auth.example.com`；
2. 把 `auth.example.com` 委派给 acme-dns（一个很小的权威 DNS + HTTP API）；
3. cert-manager 只拿到 acme-dns 的账号，只能改自己那条 TXT，碰不到主 zone。

本集群就是这个模式，只是名字换成了 `auth.dv.shopee.io`，CNAME 目标是一个固定的 UUID。

---

## 2. 组件清单：谁在链条的哪一段

| 层 | 组件 | 在续期里的角色 | 本集群证据 | 关键路径? |
| --- | --- | --- | --- | --- |
| 声明 | `Certificate` | “我要哪些名字、放进哪个 Secret、用哪个 issuer” | 7 张证，[`evidence/certificates-status.md`](evidence/certificates-status.md) | ✅ |
| 策略 | `ClusterIssuer` | “找哪个 ACME 服务器、怎么验证域名” | `letsencrypt` / `letsencrypt-staging` | ✅ |
| 控制面 | `cert-manager` controller | 续期状态机、创建 CR/Order/Challenge、写 Secret | 1 副本，`--max-concurrent-challenges=2` | ✅ |
| 控制面 | `cert-manager-webhook` | 校验/变更 cert-manager API 对象 | 1 副本，`failurePolicy: Fail` | ⚠️ 控制面 |
| 控制面 | `cert-manager-cainjector` | 给 webhook 注入 CA | 1 副本 | ⚠️ 控制面 |
| ACME 中间对象 | `CertificateRequest` / `Order` / `Challenge` | 一次签发的三层状态机 | CRD 存在（[`crds.txt`](../evidence/crds.txt)），**对象未采集** | ✅ |
| 记录写入 | `acmedns`（acme-dns） | 提供 `/update` API，把 TXT 写进 PostgreSQL | 2 副本，Service 80→8080 / 53→5353 | ✅ |
| 记录存储 | PostgreSQL | 存 acme-dns 的账号与 TXT | `postgresql-postgresql-ha-pgpool.postgresql.svc...` | ✅ |
| 公网 DNS | `acmedns-coredns` | 对 `dv.shopee.io` 的 NS/SOA/TXT 做模板，其余转发 acmedns | 2 副本，Corefile 见 3.5 | ✅ |
| 公网入口 | Traefik `IngressRouteUDP/acmedns` | 把 `dns` entryPoint 的 UDP 53 转到 acmedns-coredns | 见 [`yaml/ingressrouteudp-acmedns.yaml`](yaml/ingressrouteudp-acmedns.yaml) | ✅ |
| 公网入口 | NLB `a2un3e1e.nlb.sgw.shopeemobile.com` | 公网 53 的落点 | Corefile 里的 NS 答案 | ✅（推断后端） |
| 使用方 | TLS Secret `*-tls` | 存 `tls.crt` / `tls.key` / `ca.crt` | 7 个 Secret，**未读取** | ✅ |
| 使用方 | Ingress / Traefik | 引用 `secretName`，监听 Secret 变化 | `ingress.yaml` 里的 `tls.secretName` | ✅ |
| **无关** | kube-system CoreDNS / NodeLocal | 集群服务发现 DNS | 另一套，别混 | ❌ |

> 最容易犯的错：LE 验证失败时去查 kube-system 的 CoreDNS。**LE 查的是公网 `dv.shopee.io`，走 NLB → Traefik → acmedns-coredns，和 Pod 里的 `192.168.0.10` 不是一条路。**

---

## 3. 静态配置逐层拆解

### 3.1 Certificate：只声明了 4 个字段

以 `ui-crdb` 为例（[`yaml/certificate-crdb-tenant-ui-crdb.yaml`](yaml/certificate-crdb-tenant-ui-crdb.yaml)）：

```yaml
spec:
  dnsNames:
  - 1.ui.crdb.dv.shopee.io
  issuerRef:
    kind: ClusterIssuer
    name: letsencrypt
  secretName: ui-crdb-tls
```

7 张证都没有：

- `spec.duration` → 用 issuer/CA 的默认值（Let's Encrypt 90 天）；
- `spec.renewBefore` → 用证书实际寿命的 1/3（90 天 → 30 天）；
- `spec.privateKey` → 用默认的 key 算法与 `rotationPolicy`。

`[原理]` 这三个默认值决定了“什么时候续、续多久、换不换私钥”。本集群的 `renewalTime` 反推结果与默认值完全吻合（见第 4 节）。

### 3.2 ClusterIssuer：ACME 账号 + DNS-01 solver

[`yaml/clusterissuer-letsencrypt.yaml`](yaml/clusterissuer-letsencrypt.yaml)：

```yaml
spec:
  acme:
    email: yixin.hao@shopee.com
    server: https://acme-v02.api.letsencrypt.org/directory   # 正式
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

逐项解释：

| 字段 | 含义 | 本集群含义 |
| --- | --- | --- |
| `server` | ACME 目录地址 | 正式 LE；staging 是 `acme-staging-v02...` |
| `privateKeySecretRef` | ACME **账号**私钥 | `cert-manager/letsencrypt-issuer-account-key`；账号 2023 年注册，`status.acme.uri` 是 `acct/928333637` |
| `acmeDNS.host` | acme-dns API 根地址 | `http://acmedns.cert-manager.svc.cluster.local` → Service 80 → Pod 8080 |
| `accountSecretRef` | acme-dns 的注册信息 | Secret `cert-manager/acme-dns` 的 `acmedns.json`；**本次未读取** |
| `cnameStrategy: Follow` | 自检时是否跟随 CNAME | **必须 Follow**，因为 Corefile 对 challenge 名返回的是 CNAME，不是 TXT |
| 没有 `http01` | 不做 HTTP-01 | 全部走 DNS-01 |

`status.conditions` 显示 `Ready=True / ACMEAccountRegistered`（2023-01-22），说明**账号注册**这一步历史上是成功的；但注意 `lastTransitionTime` 很旧，不能据此推断“账号现在还能用”。

### 3.3 controller 启动参数：三个关键开关

[`yaml/deployment-cert-manager.yaml`](yaml/deployment-cert-manager.yaml)：

```yaml
args:
- --v=2
- --cluster-resource-namespace=$(POD_NAMESPACE)   # = cert-manager
- --leader-election-namespace=cert-manager
- --max-concurrent-challenges=2
- --dns01-recursive-nameservers=8.8.8.8:53,1.1.1.1:53
- --dns01-recursive-nameservers-only
```

| 参数 | 作用 | 对本集群的影响 |
| --- | --- | --- |
| `--cluster-resource-namespace` | ClusterIssuer 引用的 Secret 去哪个 namespace 找 | `acme-dns`、`letsencrypt-issuer-account-key` 必须在 `cert-manager` |
| `--max-concurrent-challenges=2` | 全局同时处理多少个 Challenge | **和“单 TXT 槽位”冲突**，见 3.5 / 8.5 |
| `--dns01-recursive-nameservers` | 自检用哪些递归 DNS | 固定 8.8.8.8 / 1.1.1.1 |
| `--dns01-recursive-nameservers-only` | 只用上面两个，不回退到 `/etc/resolv.conf` | **出口 53 被拦就必然失败**，见 8.4 |

另外：镜像不是上游原版，而是 `cert-manager-controller:v1.10.2-10-g88dbec1cfad287`（定制构建）；`resources: {}`（没有 requests/limits）。这两点在排障时都要记住。

### 3.4 acme-dns：写 TXT 的那一端

主配置（[`yaml/configmap-acmedns.yaml`](yaml/configmap-acmedns.yaml)）：

```ini
[general]
    listen = "0.0.0.0:5353"
    protocol = "both4"
    domain = "auth.dv.shopee.io"
    nsname = "auth.dv.shopee.io"
    nsadmin = "hostmaster.dv.shopee.io"
    records = []
[database]
    engine = "postgres"
    connection = "postgres://acmedns:[REDACTED]@postgresql-postgresql-ha-pgpool.postgresql.svc.cluster.local:5432/acmedns?sslmode=disable"
[api]
    ip = "0.0.0.0"
    disable_registration = true
    port = "8080"
    tls = "none"
```

要点：

- 监听 **5353**（不是 53）；Service 把 53/UDP、53/TCP 映射到 5353，把 80 映射到 8080。
- `domain = auth.dv.shopee.io`：注册时返回的 `fulldomain` 形如 `<uuid>.auth.dv.shopee.io`。acme-dns 的字段名就是 `fulldomain`（一个词），**它就是 Corefile 里 CNAME 应该指向的值**。
- `records = []`：没有静态记录；TXT 全在 PostgreSQL。
- `disable_registration = true`：**不能通过 API 新注册账号**；要加新账号只能走数据库/Secret 层面的变更。
- 用 PostgreSQL 的好处是 Pod 重启不丢 TXT；代价是多了一个共享依赖（DB 挂了，所有证书都写不进去）。

`[原理]` acme-dns 的写接口大致是：

```text
POST /update
Authorization: Basic <username:password>
{"subdomain": "<uuid>", "txt": "<keyAuth 的 SHA256 base64url>"}
```

一个 `subdomain` 只对应**一条 TXT**，`/update` 是覆盖写。这是后面“单槽位”风险的根源。

### 3.5 acmedns-coredns：公网查询的“指路牌”

Corefile 全文见 [`evidence/dns-chain.md`](evidence/dns-chain.md)，这里只抓三行：

```coredns
template IN NS .  { ... answer "{{ .Name }} 30 IN NS a2un3e1e.nlb.sgw.shopeemobile.com." }
template IN TXT . {
    match "^_acme-challenge\.(.+\.)?dv\.shopee\.io\.?$"
    answer "{{ .Name }} 30 IN CNAME 5b5cad94-a317-4747-bf7f-10ff05c23466.auth.dv.shopee.io."
}
forward . 192.168.170.105 { force_tcp }
```

- **NS/SOA**：告诉解析器“`dv.shopee.io` 的权威在 NLB”。
- **TXT**：所有 `_acme-challenge.*.dv.shopee.io` 都 CNAME 到**同一个** UUID。
- **forward**：其余查询（包括对 `<uuid>.auth.dv.shopee.io` 的 TXT）转给 acme-dns；`force_tcp` 用 TCP。

它不是 kube-system 的 CoreDNS：没有 A 记录模板；从配置看，它只服务 ACME 这一段 `[推断]`。

#### 三个配置的“死耦合”

| # | 配置 | 必须满足 | 漂移后果 |
| --- | --- | --- | --- |
| 1 | Corefile 的 CNAME 目标 UUID | 等于 acme-dns 注册的 `fulldomain` | LE 跟着 CNAME 到一个空/旧的 TXT |
| 2 | Secret `acme-dns` 的 `acmedns.json` | `subdomain` 对应同一 UUID，账号密码能过 `/update` | 写 TXT 401/写错 subdomain |
| 3 | ClusterIssuer 的 `cnameStrategy` | `Follow` | cert-manager 自检不跟随 CNAME，直接判“没 TXT” |

任意一处变了，**7 张证一起失败**。这正好符合第 7 节“同一秒全部失败”的观测。

### 3.6 Traefik UDP：把 53 送进集群

[`yaml/ingressrouteudp-acmedns.yaml`](yaml/ingressrouteudp-acmedns.yaml)：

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

`[推断]` 完整的公网路径是：

```text
公网 53 → NLB a2un3e1e → Traefik entryPoint "dns" → Service acmedns-coredns:53 → CoreDNS Pod
```

`IngressRouteUDP` 只覆盖 UDP；DNS 响应很小，通常不会触发 TCP 回退，但如果某个解析器强制 TCP，这条链路没有对应的 `IngressRouteTCP`（本次快照里没看到），是一个潜在边界。

### 3.7 webhook / cainjector：控制面，不在数据面

- `cert-manager-webhook`：对 `cert-manager.io` / `acme.cert-manager.io` 的 CREATE/UPDATE 做校验和变更（`failurePolicy: Fail`）。
- `cert-manager-cainjector`：把 `cert-manager-webhook-ca` 的 CA 注入 webhook 配置的 `caBundle`。

它们**不参与**“写 TXT / 查 TXT”的数据路径；但如果 webhook 挂了，Certificate/CertificateRequest 的写入会失败，表现是 API 报错，不是 DNS 报错。本次快照里 `observedGeneration` 与 `metadata.generation` 一致、status 也在更新，说明控制面至少能写，暂时可以排在 DNS/ACME 之后。

### 3.8 两套 DNS 不要混

| 系统 | 作用 | 服务对象 | 本文 |
| --- | --- | --- | --- |
| kube-system CoreDNS / NodeLocal | 集群服务发现（`*.svc.cluster.local`） | Pod 里的应用 | 不涉及 |
| cert-manager/acmedns-coredns | `dv.shopee.io` 的 NS/SOA/TXT 模板 + 转发 | **公网 Let's Encrypt** | 本文重点 |

LE 的验证器在公网，它**不会**用集群的 CoreDNS；所以“Pod 里 `dig` 能通”不能证明 LE 能查到。

---

## 4. renewalTime 是怎么算出来的

### 4.1 用 7 张证反推

| Certificate | notBefore | notAfter | 寿命 | renewalTime | notBefore→renewalTime | renewalTime→notAfter |
| --- | --- | --- | --- | --- | --- | --- |
| `ui-crdb` | 2025-07-11T21:06:42Z | 2025-10-09T21:06:41Z | 90 天 | 2025-09-09T21:06:41Z | 60 天 | 30 天 |
| `reposilite` | 2025-07-28T19:12:57Z | 2025-10-26T19:12:56Z | 90 天 | 2025-09-26T19:12:56Z | 60 天 | 30 天 |
| `coder` | 2025-07-17T20:04:24Z | 2025-10-15T20:04:23Z | 90 天 | 2025-09-15T20:04:23Z | 60 天 | 30 天 |
| `mattermost` | 2025-07-23T02:38:58Z | 2025-10-21T02:38:57Z | 90 天 | 2025-09-21T02:38:57Z | 60 天 | 30 天 |
| `n8n` | 2025-07-13T04:58:12Z | 2025-10-11T04:58:11Z | 90 天 | 2025-09-11T04:58:11Z | 60 天 | 30 天 |
| `proxy` | 2025-07-11T05:48:00Z | 2025-10-09T05:47:59Z | 90 天 | 2025-09-09T05:47:59Z | 60 天 | 30 天 |
| `tooljet` | 2025-07-25T16:15:49Z | 2025-10-23T16:15:48Z | 90 天 | 2025-09-23T16:15:48Z | 60 天 | 30 天 |

七行完全同构，说明是同一个默认规则，不是人工逐张设的。详细计算见 [`evidence/renewal-math.md`](evidence/renewal-math.md)。

### 4.2 规则

`[原理]`：

```text
renewBefore = spec.renewBefore ?? (证书实际寿命 / 3)
renewalTime = notAfter - renewBefore
```

对 90 天证书：

```text
renewBefore = 30 天
renewalTime = notAfter - 30 天 = notBefore + 60 天
```

### 4.3 触发方式

`[原理]` certificate controller 会 watch 所有 Certificate，并在以下情况检查：

- 周期性 resync；
- Certificate spec 变化；
- 相关 Secret/CR 变化；
- `status.renewalTime` 已过。

到点后不是“直接签”，而是进入第 5 节的状态机。**没有 CronJob、没有外部定时器**；停了 controller，续期就停。

### 4.4 不要用 `status.renewalTime` 判断“下次什么时候续”

证书过期后，`status.renewalTime` 仍停在**上次签发时算出的值**（本快照是 2025-09）。它只说明“上次计划何时续”，不代表重试计划。重试间隔由 `failedIssuanceAttempts` / `lastFailureTime` 和控制器退避决定。

---

## 5. 一次成功续期的完整时序

> 下面把“正常路径”走一遍。每一步都标了产生的对象/状态；失败分支见第 6 节。

### 5.1 步骤表

| # | 谁 | 做什么 | 产生的对象 / 状态 | 依据 |
| --- | --- | --- | --- | --- |
| 0 | controller | watch Certificate、Secret、CR | — | `[原理]` |
| 1 | controller | 发现 `now >= status.renewalTime`（或 `renewBefore` 触发） | — | `[原理]` + 第 4 节 |
| 2 | controller | 把 `Issuing` 置 `True / Renewing` | `Certificate.status.conditions` | 快照里 7 张都是这个状态 `[证据]` |
| 3 | controller | 准备下一把私钥（新建或复用，取决于 `rotationPolicy`） | `status.nextPrivateKeySecretName` → Secret `<cert>-<rand>` | 7 张都有 `[证据]` |
| 4 | controller | 生成 CSR，创建 CertificateRequest | `CertificateRequest/<cert>-<rand>` | `[原理]` |
| 5 | CR controller | 调 ACME `newOrder` | `Order/<cr>-<index>` | `[原理]` |
| 6 | Order controller | 为每个 identifier 创建 authorization/challenge | `Challenge/<order>-<index>`（type `dns-01`） | `[原理]` |
| 7 | Challenge controller | 调 solver `Present`：POST acme-dns `/update` | acme-dns 里该 subdomain 的 TXT | ClusterIssuer solver `[证据]` |
| 8 | acme-dns | 把 TXT 写入 PostgreSQL | DB 行 | 配置 `[证据]`；写入结果 `[待验证]` |
| 9 | Challenge controller | 自检：用 8.8.8.8/1.1.1.1 查 `_acme-challenge.<domain>` TXT，`Follow` CNAME | Challenge 等待中 | controller 参数 `[证据]`；查询结果 `[待验证]` |
| 10 | Challenge controller | 自检通过 → `Accept` challenge（向 ACME 提交） | Challenge `processing`（等 LE 验证） | `[原理]` |
| 11 | Let's Encrypt | 自己从公网查 TXT：父域委派 → NLB → Traefik → acmedns-coredns → acme-dns | authorization `valid` | 路径 `[推断]`；结果 `[待验证]` |
| 12 | Order controller | 所有 authorization valid → `finalize`（提交 CSR）→ 下载证书链 | Order `valid`；CR `status.certificate` | `[原理]` |
| 13 | CR controller | 把 PEM 写到 CR 的 `status.certificate` | CR `Ready=True` | `[原理]` |
| 14 | issuing controller | 把证书 + 私钥写入 `spec.secretName` | Secret `tls.crt` / `tls.key` / `ca.crt` | `[原理]` |
| 15 | issuing controller | 更新 Certificate status | `Ready=True`、`revision++`、`notBefore/notAfter/renewalTime` 重算 | `[原理]` |
| 16 | controller | 清理临时对象（CR/Order/Challenge、临时私钥） | — | `[原理]` |
| 17 | Ingress/Traefik | watch 到 Secret 变化，新连接用新证书 | — | `[推断]`（Ingress 引用 `secretName` `[证据]`） |

### 5.2 两个“验证”不要混

| 验证 | 谁发起 | 查什么 | 失败表现 |
| --- | --- | --- | --- |
| cert-manager 自检 | controller | 用 8.8.8.8/1.1.1.1 查 TXT | Challenge 一直不 Accept，日志里是 timeout/找不到记录 |
| ACME 验证 | Let's Encrypt | 自己从公网查 TXT | Challenge `invalid`，`reason` 里是 NXDOMAIN / incorrect TXT |

自检通过不代表 LE 能查到（自检和 LE 的解析器/缓存/出口可能不同）；LE 能查到也不代表自检能过（例如控制器出口 53 被拦）。两边都通才算成功。

### 5.3 为什么 Secret 更新后不用重启

`[原理]` Ingress/Traefik 监听 Secret 变化（或定期 reload），新 TLS 握手会读取新证书；已经建立的连接不会被强制断开。也就是说，**续期成功后通常不需要重启业务 Pod**。本集群 `ingress.yaml` 里 `tls.secretName` 引用的是同一批 `*-tls`，所以只要 Secret 被覆盖，入口就会用新证书。

### 5.4 三段式记忆

```text
① 写：controller → acme-dns HTTP API → PostgreSQL
② 查：cert-manager 自检（8.8.8.8/1.1.1.1）
      + Let's Encrypt（公网 DNS → NLB → Traefik → acmedns-coredns → acme-dns）
③ 落：CertificateRequest.Ready → Secret → Ingress/Traefik
```

排障时先定位断在哪一段：

| 断点 | 先看什么 |
| --- | --- |
| ① 写 | controller 日志的 `Present` 错误、acme-dns 日志、PostgreSQL |
| ② 查 | 自检出口、公网 `dig`、Corefile、NLB/Traefik |
| ③ 落 | CR/Order status、Secret 写入、Certificate `revision` |

---

## 6. 失败分支：每一层挂掉长什么样

| 失败点 | 典型现象 | 关键证据 |
| --- | --- | --- |
| ACME 账号注册/密钥 | ClusterIssuer `Ready=False`，CR 创建失败 | issuer status、controller 日志 |
| `newOrder` 失败 | 有 CR、没有 Order；或 Order `invalid` | Order status、ACME HTTP 错误 |
| 写 TXT 失败 | Challenge `pending`，`Present` 报错 | controller 日志、acme-dns 日志 |
| 自检失败 | Challenge 长时间 `pending`，超时后 `invalid` | controller 日志里的 DNS query |
| LE 验证失败 | Challenge `invalid`，`reason` 明确 | Challenge status |
| finalize 失败 | Order `invalid`，CR `Failed` | Order/CR status |
| 写 Secret 失败 | CR `Ready=True`，Certificate 不 `Ready` | Secret/API 错误 |
| 限流 | `too many failed authorizations` / `rateLimited` | controller 日志、ACME 响应 |
| 控制器卡住 | 状态长时间不变，无新失败时间 | 第 7 节的“26 天时间差” |

### 6.1 失败后会发生什么

`[原理]`：

- `Certificate.status.failedIssuanceAttempts++`；
- `status.lastFailureTime` 更新；
- 按退避策略安排下一次重试；
- 证书一旦过期，`Ready` 变成 `False / Expired`，message 里写 “Certificate expired on ...”。

注意：**过期不是终态**。只要 Certificate 对象还在、issuer 还能用，控制器会继续重试；所以本集群在过期一年后仍然有 `lastFailureTime` 更新。

### 6.2 本集群的失败次数为什么只有 13–18

如果按“每小时重试”算，一年应该上千次；即使按“每天一次”算，也应该有几百次。实际只有 13–18 次，说明中间有很长时间**没有真正重试**（例如上一轮 `Issuing=True` 卡住、控制器没有再推进），这和第 7.4 节的异常一致。`failedIssuanceAttempts` 记录的是连续失败次数，但重试被退避拉长，不能拿它直接推算故障持续时长。

---

## 7. 本集群现状：链条断在哪

### 7.1 状态汇总

| 指标 | 值 |
| --- | --- |
| Certificate 总数 | 7（`crdb-tenant` 1 张，`reposilite` 1 张，`shopee-operating` 5 张） |
| `Ready` | 7/7 `False / Expired` |
| `Issuing` | 7/7 `True / Renewing` |
| `revision` | 6–17；`n8n` 无 revision |
| `failedIssuanceAttempts` | 13–18 |
| `nextPrivateKeySecretName` | 7/7 已生成 |
| 最早过期 | 2025-10-09（`ui-crdb`、`proxy`） |
| 最晚过期 | 2025-10-26（`reposilite`） |
| 快照时间 | 2026-10-19 |
| 过期时长 | 约 358–375 天 |

详细表见 [`evidence/certificates-status.md`](evidence/certificates-status.md)。

### 7.2 时间线（压缩版）

```text
2023-01 ~ 2024-09   7 张证陆续创建；revision 逐步涨到 6~17，说明历史上续期成功过
2025-07-11~07-28    最后一轮成功签发（当前 notBefore）
2025-09-09~09-23    7 张证陆续到 renewalTime，开始续期
2025-10-09~10-26    7 张证陆续过期
2025-10-21~10-31    Ready 陆续变成 False/Expired
2025-10-22          mattermost 被人工加 force-renewal 注解；n8n Certificate 被重建
2025-10-23          控制器被重启（restartedAt 注解）
2026-09-22 09:49:56 控制器重新 Available
2026-09-22 09:50:07 7 张证在同一秒刷新 lastFailureTime
2026-09-23 17:50:07 7 张证同时进入 Issuing=True/Renewing
2026-10-19          快照：仍过期 + Renewing，没有新 revision
```

完整时间线见 [`evidence/timeline.md`](evidence/timeline.md)。

### 7.3 四个直接结论

1. **不是“没配置自动续期”**：renewalTime、Issuing、lastFailureTime 都在，状态机至少在 2026-09-23 还在跑。
2. **不是“某张证的 dnsNames 写错”**：7 张证跨 2 个 namespace、7 个域名，同一秒失败。
3. **已经过了“准备私钥”这一步**：`nextPrivateKeySecretName` 存在，说明卡在 CR/Order/Challenge/solver，而不是读 spec。
4. **新证书没落地**：`revision` 没涨，Secret 里还是旧证书（`[推断]`，可用第 9 节命令确认）。

### 7.4 一个异常：09-23 之后没有新的失败回写

- 09-22 09:50 失败；
- 09-23 17:50 又进入 `Renewing`；
- 到 10-19 快照，`lastFailureTime` 仍停在 09-22。

正常 DNS-01 有超时，不会静默挂 26 天。可能的解释：

- `Challenge` / `Order` 停在 `Pending`，控制器在等一个不会来的条件；
- controller 进程卡住 / 重启循环 / workqueue 丢项；
- 定制镜像改了状态写入逻辑。

仅凭 Certificate status 无法区分，必须看 `Challenge`/`Order` 和 controller 日志（第 9 节）。这个异常很重要：**它可能意味着“失败的重试”本身也停了**。

---

## 8. 根因候选：按可能性排序

> 前提：没有 `Challenge`/`Order`/`CertificateRequest` 和 controller 日志，下面是**候选**，不是结论。每一条都给了“成立时应该看到什么”和“怎么排除”。
> 排序只是“先查哪个”的建议，不是概率结论；如果日志里出现 `8.8.8.8:53 timeout`，H4 应直接提到第一位。

### 8.1 H1：Corefile 的 UUID 和 acme-dns 注册信息漂移（最可疑）

**机制**：Corefile 把所有 challenge 名 CNAME 到固定 UUID `5b5cad94-...`；如果 Secret `acme-dns` 里的 `subdomain`/`fulldomain` 已经不是这个 UUID（例如 acme-dns 数据库重建、账号重注册、Secret 被换过），cert-manager 会把 TXT 写到**另一个** `<uuid2>.auth...`，而 LE 跟着 CNAME 去查 `<uuid1>.auth...`，永远查不到。

**成立时应该看到**：

- `dig CNAME _acme-challenge...` 有值（指向 `5b5cad94...`）；
- `dig TXT 5b5cad94...auth.dv.shopee.io` 为空或旧值；
- Secret 里的 `fulldomain` ≠ `5b5cad94-....auth.dv.shopee.io`；
- controller 日志：`expected TXT record ... found none` / `incorrect TXT record`。

**排除方法**：Secret 里的 `fulldomain` 与 Corefile 一致，且 `dig TXT` 能查到当前 challenge 的值。

**为什么排第一**：它是“所有证书共享”的单点，且完全符合“同一秒全部失败”。

### 8.2 H2：acme-dns API 或 PostgreSQL 不可用

**机制**：`/update` 写不进去，Challenge 的 `Present` 直接失败，根本到不了自检和 LE 验证。

**成立时应该看到**：

- controller 日志：`failed to update acme-dns` / `401` / `500`；
- acme-dns 日志：DB 连接错误、写入错误；
- `PostgreSQL` Pod 不 Ready，或 pgpool 连接失败；
- `acmedns` 的 `/health` 可能仍然是 200（它不一定检查 DB），所以**不能只用 health 判断**；
- `acmedns.json` 里如果配了 `allowfrom` 限制来源 IP，而控制器 Pod 网段变了，`/update` 也会被拒。

**排除方法**：在受控条件下调一次 `/update`（或用测试 subdomain），确认写入成功；查 acme-dns 日志无 DB 错误。

### 8.3 H3：公网 DNS 路径断了（NLB / Traefik / acmedns-coredns）

**机制**：LE 从公网查 TXT，路径是父域委派 → NLB → Traefik `dns` entryPoint → acmedns-coredns → acme-dns。任何一段断（NLB 后端、Traefik UDP 路由、CoreDNS Pod、Corefile 没加载），LE 都查不到。

**成立时应该看到**：

- `dig +trace` 在父域/委派处就断了；
- `dig @8.8.8.8 TXT ...` 超时或 NXDOMAIN，但集群内 `dig @192.168.230.47` 正常；
- acmedns-coredns 日志没有收到查询；
- Traefik 的 `dns` entryPoint 没有监听 53。

**排除方法**：从公网（不是集群内）`dig` 到 TXT，且 `dig +trace` 能看到 NLB。

### 8.4 H4：控制器自检出口到 8.8.8.8 / 1.1.1.1 不通

**机制**：`--dns01-recursive-nameservers-only` 让自检**只**用 8.8.8.8 / 1.1.1.1，不回退到集群 DNS。如果 Pod 所在节点/网络策略拦了到公网 53 的 UDP/TCP，自检永远超时，Challenge 不会 `Accept`，LE 也就不会验证。

**成立时应该看到**：

- controller 日志：`dial udp 8.8.8.8:53: i/o timeout` / `context deadline exceeded`；
- 从 controller 同网络的临时 Pod `dig @8.8.8.8` 失败；
- 但从集群外 `dig @8.8.8.8` 正常。

**排除方法**：临时 Pod 能查到 TXT；或 controller 日志里没有 8.8.8.8/1.1.1.1 的超时。

### 8.5 H5：单 TXT 槽位 + 并发，失败互相放大

**机制**：在 Secret 与 Corefile 对齐的前提下，所有 challenge 共用一个 acme-dns subdomain，而 `/update` 覆盖写；`--max-concurrent-challenges=2` 允许两个 challenge 同时进行。两个同时写，后写的覆盖先写的，LE 对先写的那张证就会看到错误值。

**成立时应该看到**：

- Challenge 错误是 `incorrect TXT record` / `expected ... found ...`；
- 多个 challenge 的时间窗口重叠；
- 把并发降到 1、单独重试一张，能成功。

**排除方法**：并发设为 1 后单张仍失败 → 不是并发问题（或不止并发问题）。

**定位**：它更像“放大器”，不一定是第一次失败的原因。第一次失败更可能是 H1–H4。

### 8.6 H6：ACME 账号 / 网络 / 限流

**机制**：ACME 账号私钥 Secret 丢失、到 `acme-v02.api.letsencrypt.org` 的 HTTPS 被拦、或触发 LE 限流（failed validation 5 次/账号/主机名/小时；new order 300 次/3 小时等）。

**成立时应该看到**：

- CR/Order 创建失败，错误里有 `acme` / `rateLimited` / `too many failed authorizations`；
- `letsencrypt-issuer-account-key` Secret 不存在或内容异常；
- 控制器到 LE 的 HTTPS 请求失败。

**排除方法**：Order 能创建；日志无 rate limit；账号 Secret 存在。

### 8.7 不太可能：控制面（webhook/cainjector）

如果 webhook 挂了，Certificate/CR 写入会直接报 admission 错误，`observedGeneration` 不会跟上、status 也不会更新。本快照里两者都正常，所以暂时排在后面。但 `failurePolicy: Fail` 意味着它一旦挂，修复动作也会被卡，排障时要留意。

---

## 9. 需要补充的证据

> 完整命令与判读见 [`evidence/commands.md`](evidence/commands.md)。这里只列“如果只能给 5 条”。

| 优先级 | 要什么 | 为什么 | 对应候选 |
| --- | --- | --- | --- |
| 1 | `kubectl get certificaterequest,order,challenge -A -o wide`（最好带 YAML） | 直接看出卡在 CR / Order / Challenge 哪一层，以及 `reason/message` | H1–H6 |
| 2 | `kubectl -n cert-manager logs deploy/cert-manager --since=24h` | ACME/DNS 的具体错误字符串 | H1–H6 |
| 3 | Secret `cert-manager/acme-dns` 的 `acmedns.json`（脱敏 username/password） | 和 Corefile 的 UUID 对账 | H1 |
| 4 | 公网 `dig +trace` / `dig TXT`（8.8.8.8、1.1.1.1） | 证明 LE 能不能查到 TXT | H1/H3 |
| 5 | `acmedns` 日志 + PostgreSQL 状态 | 证明 `/update` 写得进去 | H2 |

补上后，可以把第 8 节从“候选”收敛成一条，并把本文相关结论从 `[推断]` 升级为 `[证据]`。

---

## 10. 修复路径（安全顺序）

> 证书已经全部过期，没有“等到期再说”的余地；但也不要一上来就删 Certificate / Secret，否则现场和回滚材料都没了。

### 阶段 0：只读诊断（现在）

- 按第 9 节采证；
- 不要改 Corefile、不要重启 acmedns、不要删 Certificate/Secret；
- 把 7 张证的 `renewalTime`、`lastFailureTime`、`failedIssuanceAttempts` 记录下来，作为修复前后对比。

### 阶段 1：修共享链路

按 H1 → H2 → H3 → H4 的顺序排查，因为它们是“所有证书一起挂”的最可能原因：

1. **对账 UUID**：以 acme-dns **数据库里实际存在的注册**为准，核对 Secret `acmedns.json` 的 `subdomain` / `fulldomain` 与 Corefile 的 `5b5cad94-...` 是否一致。不一致时只改**一边**（通常是 Corefile 改成当前注册的 UUID，或把 Secret 改回数据库里那条旧 UUID），改完立即用 `dig` 验证；不要两边同时改。
2. **验证 acme-dns 写入**：用受控的测试（测试 subdomain 或临时账号）确认 `/update` 返回 200；检查 PostgreSQL。
3. **验证公网解析**：从集群外 `dig` 到 TXT；如果 NLB/Traefik 有问题，先修入口。
4. **验证自检出口**：临时 Pod `dig @8.8.8.8` 能通；不通就找网络策略/出口。

### 阶段 2：单张 canary

修好共享链路后，**不要一次放全部 7 张**：

- 把 `--max-concurrent-challenges` 临时改成 `1`，强制串行，排除 H5；
- 选一张影响最小的证（例如 `tooljet`）或用一个测试域名 + `letsencrypt-staging` 走一遍；
- 观察 `Challenge` 从 `pending` → `valid`，`Certificate` 从 `Renewing` → `Ready=True`，`revision++`；
- 确认 Secret 里的 `tls.crt` 日期更新。

### 阶段 3：逐张放量

- 一张成功后，再触发下一张；
- 每张之间留出观察窗口，避免 7 张同时进入 acme-dns；
- 观察 `failedIssuanceAttempts` 是否停止增长、`lastFailureTime` 是否不再更新。

### 阶段 4：恢复并发与监控

- 确认稳定后，把 `max-concurrent-challenges` 调回 2（或者永久改成 1，代价是续期慢一点，但更安全）；
- 加第 11 节的告警；
- 把这次的排障结论补进本文，并把 `[推断]`/`[待验证]` 改掉。

### 不要做的事

| 不要 | 原因 |
| --- | --- |
| 删除 Certificate | 会丢历史状态；虽然通常不会删 Secret，但现场和 canary 都没了 |
| 删除 `*-tls` Secret | 入口会立刻没有证书；旧证书至少还能提供服务（虽然浏览器报警） |
| 直接改 Corefile 的 UUID 但不同步 Secret | 只会把“指错”换成“指另一个错” |
| 把 `max-concurrent-challenges` 调大 | 单 TXT 槽位下更容易互相覆盖 |
| 在没修好链路时反复 `force-renewal` | 只会烧 LE 的 failed validation 限额 |
| 重启 acmedns 当作“试试看” | 会丢现场；DB 才是状态所在，重启不一定有用 |

---

## 11. 恢复后的验证与监控

### 11.1 单张验证清单

```bash
# 1) Certificate 状态
kubectl -n <ns> get certificate <name> -o wide
kubectl -n <ns> describe certificate <name> | sed -n '/Conditions:/,/Events:/p'

# 2) revision 是否增长
kubectl -n <ns> get certificate <name> -o jsonpath='{.status.revision}{"\n"}'

# 3) Secret 里证书的实际日期（只读 tls.crt）
kubectl -n <ns> get secret <secretName> -o jsonpath='{.data.tls\.crt}' \
  | base64 -d | openssl x509 -noout -subject -issuer -dates

# 4) 站点实际返回的证书（如果入口可达）
openssl s_client -connect <host>:443 -servername <host> </dev/null 2>/dev/null \
  | openssl x509 -noout -dates -subject
```

### 11.2 监控指标

`[原理]` cert-manager 在 `:9402/metrics` 暴露指标；Service `cert-manager` 已映射 9402。常用指标如下（以实际暴露为准）：

| 指标 | 用途 |
| --- | --- |
| `certmanager_certificate_expiration_timestamp_seconds` | 到期时间，算剩余天数 |
| `certmanager_certificate_ready_status` | `condition="True"` 是否为 1 |
| `certmanager_certificate_renewal_timestamp_seconds` | 计划续期时间 |
| `certmanager_certificate_revision` | revision 是否在涨 |
| `certmanager_http_acme_client_request_count` | ACME 请求量/错误 |

示例 PromQL：

```promql
# 14 天内到期
(certmanager_certificate_expiration_timestamp_seconds - time()) < 14 * 24 * 3600

# 任意证书 NotReady
certmanager_certificate_ready_status{condition="True"} == 0

# 过期仍未续期（剩余时间 < 0）
(certmanager_certificate_expiration_timestamp_seconds - time()) < 0
```

建议告警分层：

- **P2**：剩余 < 21 天；
- **P1**：剩余 < 7 天；
- **P0**：剩余 < 0（已过期）或 `Ready` 非 True 持续 1 小时。

### 11.3 日常巡检

```bash
# 一行看全：namespace / name / Ready / 到期 / 计划续期 / revision
kubectl get certificate -A -o json | jq -r '.items[] | [
  .metadata.namespace,
  .metadata.name,
  ([(.status.conditions // [])[] | select(.type=="Ready") | .status][0] // "-"),
  (.status.notAfter // "-"),
  (.status.renewalTime // "-"),
  (.status.revision // "-")
] | @tsv' | column -t
```

---

## 12. 风险与边界

| 风险 | 影响 | 建议 |
| --- | --- | --- |
| 所有 challenge 共用一个 UUID / 一条 TXT（配置对齐时） | 并发时互相覆盖；一处漂移全挂 | 长期方案：为每张证/每个域名注册独立 subdomain，或串行化 |
| acme-dns 依赖外部 PostgreSQL | DB 挂 = 所有证书写不进 | 把 DB 纳入同一套告警；定期演练恢复 |
| acme-dns 镜像用 `latest` | 不可复现，升级不可控 | 固定 tag/digest |
| `disable_registration = true` | 不能自助新增账号 | 变更流程里写清楚注册信息放哪、怎么恢复 |
| controller `resources: {}` | 节点压力时可能被挤掉 | 加 requests/limits |
| 定制镜像 `v1.10.2-10-g...` | 行为与上游可能有差异（例如 Issuing 条件） | 记录 patch 内容；升级前回归 |
| `max-concurrent-challenges=2` | 单 TXT 槽位下放大冲突 | 恢复期设 1；长期评估 |
| 没有显式 `renewBefore` | 默认 30 天，缓冲不算大 | 视故障恢复能力调大 |
| Traefik 只有 UDP 53 路由 | 强制 TCP 的解析器可能失败 | 评估是否需要 `IngressRouteTCP` |
| Corefile 里硬编码了 `forward . 192.168.170.105` | 如果 `acmedns` Service 被删除重建、ClusterIP 变了，转发会指向旧 IP | 用 Service 名（并确保 CoreDNS 能解析），或把 IP 纳入变更检查 |
| 快照是 2026-10-19 | 现状可能已变 | 采证时以实时为准 |
| 没有看到告警配置 | 过期一年无人发现 | 补 11.2 的告警 |

---

## 13. 术语表

| 术语 | 一句话解释 |
| --- | --- |
| ACME | 自动证书管理协议，Let's Encrypt 用的就是它 |
| Certificate | cert-manager 的声明对象：要哪些名字、放哪个 Secret |
| ClusterIssuer | 集群级签发策略：ACME 服务器、账号、solver |
| CertificateRequest | 一次签发请求，携带 CSR |
| Order | ACME 的订单，包含一组 authorization |
| Challenge | 某个域名的验证任务（本集群都是 `dns-01`） |
| Authorization | ACME 对“你控制这个域名”的授权状态 |
| keyAuth | challenge 的验证值，TXT 里放的是它的 SHA256 |
| acme-dns | 只提供 TXT 写入 API 的小型权威 DNS |
| CNAME | DNS 别名；这里把 challenge 名指向 acme-dns 的 UUID |
| `cnameStrategy: Follow` | 自检时跟随 CNAME 去目标查 TXT |
| `renewBefore` | 到期前多久开始续；默认寿命的 1/3 |
| `revision` | 成功签发的版本号，每成功一次 +1 |
| `nextPrivateKeySecretName` | 下一轮签发准备的临时私钥 Secret |
| `failedIssuanceAttempts` | 连续失败次数（受退避影响，不等于总失败次数） |

---

## 14. 自测

<details>
<summary>1. 这套系统续的是“域名”还是“证书”？</summary>

证书。域名注册在注册商那边按年续费；cert-manager 只管 TLS 证书的有效期。
</details>

<details>
<summary>2. 为什么 renewalTime 都在第 60 天？</summary>

因为没有写 `spec.renewBefore`，cert-manager 默认用证书寿命的 1/3 作为提前量：90 天 / 3 = 30 天，所以第 60 天续。
</details>

<details>
<summary>3. 写 TXT 和查 TXT 分别走哪条路？</summary>

写：cert-manager → `http://acmedns.cert-manager.svc.cluster.local/update` → acme-dns → PostgreSQL。
查：LE 或自检 → 公网 DNS → NLB → Traefik UDP → acmedns-coredns → forward → acme-dns。
</details>

<details>
<summary>4. 为什么 `cnameStrategy` 必须是 Follow？</summary>

Corefile 对 `_acme-challenge.*` 返回的是 CNAME，不是 TXT。不 Follow 的话，cert-manager 自检在原名上查不到 TXT，就不会 Accept challenge。
</details>

<details>
<summary>5. 为什么 7 张证会在同一秒失败？</summary>

它们共享同一条 acme-dns TXT 槽位、同一个 acme-dns 服务/DB、同一条公网 DNS 路径。控制器重启后会把所有到期证书一起重试，所以同一秒失败指向共享依赖，而不是单张证配置。
</details>

<details>
<summary>6. `nextPrivateKeySecretName` 存在说明什么？</summary>

说明 issuing 控制器已经进入新一轮签发，至少走过了“准备下一把私钥”这一步；卡点在后面的 CR / Order / Challenge / solver。
</details>

<details>
<summary>7. 为什么 `failedIssuanceAttempts` 只有 17 次，却过了一年？</summary>

它记录连续失败次数，但重试被退避拉长，而且中间可能有一轮 issuance 卡住、控制器没有再推进；所以 17 次/一年不代表只试了 17 次，也不能按次数推算频率。
</details>

<details>
<summary>8. 修好后为什么不用重启业务 Pod？</summary>

Ingress/Traefik 监听 Secret 变化，新 TLS 握手会读新证书；已建立的连接不会被强制断开。
</details>

---

## 附录 A：文件索引

| 文件 | 内容 |
| --- | --- |
| [`README.md`](README.md) | 本文 |
| [`yaml/README.md`](yaml/README.md) | 23 个相关对象的 YAML 索引 |
| [`yaml/certificate-*.yaml`](yaml/) | 7 张 Certificate |
| [`yaml/clusterissuer-*.yaml`](yaml/) | 2 个 ClusterIssuer |
| [`yaml/deployment-*.yaml`](yaml/) | controller / cainjector / webhook / acmedns / acmedns-coredns |
| [`yaml/service-*.yaml`](yaml/) | 4 个 Service |
| [`yaml/configmap-*.yaml`](yaml/) | acme-dns 与 acmedns-coredns 的配置 |
| [`yaml/ingressrouteudp-acmedns.yaml`](yaml/ingressrouteudp-acmedns.yaml) | Traefik UDP 路由 |
| [`yaml/*webhook-cert-manager.yaml`](yaml/) | 两个 webhook 配置（caBundle 已占位） |
| [`evidence/certificates-status.md`](evidence/certificates-status.md) | 7 张证的身份 + 状态 |
| [`evidence/renewal-math.md`](evidence/renewal-math.md) | renewalTime 反推 |
| [`evidence/timeline.md`](evidence/timeline.md) | 时间线 |
| [`evidence/dns-chain.md`](evidence/dns-chain.md) | DNS-01 路径与死耦合 |
| [`evidence/commands.md`](evidence/commands.md) | 补证命令与判读 |
| [`tools/extract_yaml.rb`](tools/extract_yaml.rb) | 从 `../evidence/` 重新抽取 YAML |

## 附录 B：和 `report.html` 的关系

`report.html` 第 04 章已经用一段话概括了“Traefik 处理应用协议，cert-manager 维护证书生命周期”，并指出 7 张证 `Ready=False / Expired`、同时 `Renewing`。本文是它的**展开版**：

- 把“Certificate + Issuer → cert-manager → ACME DNS-01 → TLS Secret”这句流程图，拆成 18 步的对象级时序；
- 把“acmedns-coredns 负责 NS/SOA/TXT 模板”展开成可对照的 Corefile 与三个死耦合；
- 把“证书状态异常”展开成时间线、共享依赖判断和 6 个根因候选；
- 增加了补证命令、修复顺序、监控建议。

`report.html` 里没有的：`Challenge`/`Order`/`CertificateRequest` 对象、controller 日志、公网 DNS 记录、Secret 实际证书。这些正是第 9 节要补的。
