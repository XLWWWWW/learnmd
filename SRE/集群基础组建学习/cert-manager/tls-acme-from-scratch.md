# 从零理解 TLS 证书与 ACME：密钥、信任链、DNS-01 与 cert-manager

> **定位**：概念篇。本文尽量不依赖本集群，先把“证书为什么能证明身份、ACME 怎么签发、DNS-01 在做什么”讲清楚；最后再落到 cert-manager 的对象模型。
> **第一次读？** 如果你对 DNS、加密、证书还比较陌生，先读零基础版 [`tls-acme-primer.md`](tls-acme-primer.md)。本文默认你已经知道“域名、IP、公钥/私钥、证书、CA”这些词的基本意思。
> **协议太复杂？** 先看 primer 文末的 [附录 A：协议速查卡](tls-acme-primer.md#附录-a协议速查卡只记-5-件事)，它把 ACME / DNS-01 / 证书链压成 5 张表。
> **读法**：0 节建立五句话模型；1–4 节讲 TLS / X.509 / CA；5–7 节讲 ACME / DNS-01 / acme-dns；8–10 节讲 cert-manager 与续期；11 节接回本集群；12–15 节是排障、命令、术语和自测。
> **标记约定**：
>
> - **[原理]**：协议或通用机制，和具体集群无关；
> - **[证据]**：本集群 YAML / 状态 / DNS 查询能直接确认；
> - **[推断]**：配置能支撑，但没有直接观测；
> - **[待验证]**：需要补证据。
>
> 相关文档：[`README.md`](README.md)（目录与结论）、[`cert-manager-resource-map.md`](cert-manager-resource-map.md)（本集群资源）、[`cert-manager-ops-runbook.md`](cert-manager-ops-runbook.md)（排障与迁移）。

---

## 目录

- [0. 五句话模型](#0-五句话模型)
- [1. 证书解决什么问题](#1-证书解决什么问题)
- [2. 一把钥匙、一张身份证](#2-一把钥匙一张身份证)
- [3. X.509 证书解剖](#3-x509-证书解剖)
- [4. CA 与信任链](#4-ca-与信任链)
- [5. ACME 协议](#5-acme-协议)
- [6. 域名控制权验证](#6-域名控制权验证)
- [7. acme-dns 模式](#7-acme-dns-模式)
- [8. 映射到 cert-manager](#8-映射到-cert-manager)
- [9. 续期不是定时任务](#9-续期不是定时任务)
- [10. 另一条信任链：webhook 与 cainjector](#10-另一条信任链webhook-与-cainjector)
- [11. 接回本集群：两条 DNS 链](#11-接回本集群两条-dns-链)
- [12. 常见错误对照](#12-常见错误对照)
- [13. 命令速查](#13-命令速查)
- [14. 术语表](#14-术语表)
- [15. 自测 10 问](#15-自测-10-问)

---

## 0. 五句话模型

1. **证书是“公钥的身份证”**：它把“某个公钥”和“某个域名”绑定起来，并由一个受信任的 CA 签名。
2. **私钥证明“我持有这张身份证”**：TLS 握手时，服务器用私钥签名，客户端用证书里的公钥验签。
3. **信任链决定“要不要信”**：客户端从 leaf 往上找到 intermediate，再找到本地信任的 root；任何一环缺失、过期、名字不匹配，都会失败。
4. **ACME 是“自动办证协议”**：客户端向 CA 下单、证明域名控制权、提交 CSR、下载证书；Let's Encrypt 是最大的 ACME CA。
5. **DNS-01 是“在域名下留一张纸条”**：在 `_acme-challenge.<域名>` 放一条 TXT，CA 从公网查到它，就相信你控制这个域名；acme-dns 只是“代你保管纸条的信箱”。

---

## 1. 证书解决什么问题

> **小白版**：一句话，证书解决的是“你连到的服务器是不是它声称的那台”；它不负责权限、漏洞、磁盘加密。先看 [`tls-acme-primer.md`](tls-acme-primer.md#0-先看一个动作输入网址后发生了什么) 里“浏览器输入网址后发生了什么”。

### 1.1 HTTPS 的三件事

HTTPS = HTTP + TLS。TLS 提供三件事：

| 目标 | 靠什么 | 没有什么后果 |
| --- | --- | --- |
| **机密性** | 握手协商出的对称会话密钥（ECDHE 等） | 明文传输，链路上任何人可读 |
| **完整性** | AEAD（AES-GCM / ChaCha20-Poly1305） | 内容可被篡改 |
| **身份认证** | 服务器证书 + 私钥签名 | 中间人可以冒充服务器 |

很多人把“有证书”理解成“安全了”，其实证书只解决**“你连到的服务器是不是它声称的那台”**。它不解决：

- 用户有没有权限；
- 应用有没有漏洞；
- 数据在磁盘上是否加密；
- 域名注册是否到期；
- 服务器是否健康；
- SNI / IP 是否暴露；
- DDoS 防护。

### 1.2 没有证书会发生什么

假设你连 `https://mvn.dv.shopee.io`，但没有证书校验：

```text
你 ── ClientHello(SNI=mvn...) ──► 中间人 ──► 真服务器
你 ◄── 中间人自己的证书/密钥 ───── 中间人 ◄── 真服务器
```

中间人可以分别和两边建立 TLS，读改写所有内容。证书校验让客户端在握手阶段就发现“对端出示的不是 `mvn.dv.shopee.io` 的证书”，从而中止。

### 1.3 证书能证明什么，不能证明什么

| 能证明 | 不能证明 |
| --- | --- |
| 对端持有该证书对应的私钥 | 对端服务器没有被入侵 |
| 证书上的域名包含你访问的域名 | 网站内容合法/安全 |
| 证书在有效期内 | 域名注册商那边没有过期 |
| 证书由某个 CA 签发 | 这个 CA 一定“好人”（取决于信任模型） |
| （DV 证书）申请者控制过该域名 | 申请者是某个真实公司（OV/EV 才含组织信息） |

### 1.4 一次 TLS 握手里证书在哪

以 TLS 1.3 为例（简化）：

```mermaid
sequenceDiagram
    participant C as 客户端
    participant S as 服务器
    C->>S: ClientHello（SNI、支持的版本、key share）
    S->>C: ServerHello（选中的版本、key share）
    S->>C: Certificate（leaf + intermediate）
    S->>C: CertificateVerify（用私钥签名握手 transcript）
    S->>C: Finished
    C->>C: 验证证书链、域名、有效期、用途
    C->>C: 用证书公钥验证 CertificateVerify 签名
    C->>S: Finished
    Note over C,S: 之后用协商出的对称密钥加密应用数据
```

要点：

- **证书本身不加密数据**；它用于认证和协商。
- **SNI** 是客户端在 ClientHello 里明文发送的域名（TLS 1.3 有 ECH 可加密，但不是默认）。一台入口上挂多个域名时，服务器靠 SNI 选证书。
- **CertificateVerify** 这一步证明“服务器真的持有私钥”，防止有人只复制了公开的证书。
- 客户端验证失败的原因通常是：链不全、过期、域名不匹配、根不受信任、证书用途不对。

---

## 2. 一把钥匙、一张身份证

> **小白版**：把私钥想成“能力”，公钥/证书想成“公开身份证明”。看不懂签名/哈希/Base64，先看 [`tls-acme-primer.md`](tls-acme-primer.md#2-加密为什么需要两把钥匙)。

### 2.1 私钥、公钥、证书

| 对象 | 是什么 | 能否公开 | 典型文件/位置 |
| --- | --- | --- | --- |
| **私钥** | 一个随机数，能对数据签名、能解密 | **绝对不能** | `tls.key`、`*.key` |
| **公钥** | 由私钥推导出来，能验签、能加密 | 可以 | 在证书里、`*.pub` |
| **证书** | 公钥 + 身份信息 + CA 签名 | 可以 | `tls.crt`、`*.pem`、`*.crt` |
| **证书链** | leaf + 中间 CA（有时带 root） | 可以 | `fullchain.pem`、`tls.crt` 多段 PEM |
| **CSR** | 公钥 + 申请信息 + 私钥签名 | 可以（不含私钥） | `*.csr` |

一句话：**私钥是“能力”，证书是“能力对应的公开身份证明”**。证书丢了可以重新申请；私钥丢了，证书就作废（因为无法再证明持有）。

### 2.2 签名与验签

非对称加密里，私钥和公钥是一对：

```text
签名：signature = Sign(private_key, message)
验签：Verify(public_key, message, signature) -> true / false
```

TLS 证书里的公钥用来验证服务器在握手时的签名；服务器私钥永远不出服务器。证书的 CA 签名也是同一套机制：CA 用它的私钥签你的证书，客户端用 CA 的公钥验。

### 2.3 为什么私钥不能进 Git / 镜像 / 日志

- Git 历史一旦提交，删除文件也不会从历史消失；
- 镜像层、CI 缓存、日志、`kubectl describe` 都可能泄露；
- 私钥泄露后，攻击者可以冒充你的域名，直到证书被吊销或过期；
- 在 Kubernetes 里，私钥应放在 Secret，限制 RBAC，必要时用 External Secrets / KMS / Vault。

### 2.4 CSR：把公钥和名字交给 CA

CSR（Certificate Signing Request）包含：

- 申请者的公钥；
- 主题（subject）和 SAN（要签哪些域名）；
- 申请者的签名（证明“我持有对应私钥”）；
- 一些扩展请求（Key Usage、EKU 等）。

CA 收到 CSR 后：

1. 验证申请者确实控制这些域名（ACME 的 challenge）；
2. 用 CA 私钥签一张证书；
3. 返回证书链。

注意：

- **CSR 里没有私钥**；私钥一直在申请者手里。
- CA 不一定完全照抄 CSR 的字段；它可能改有效期、加/减扩展、拒绝某些名字。
- 证书里的 SAN 才是最终生效的名字；CSR 里的 SAN 只是“申请”。

```bash
# 生成私钥 + CSR（示例）
openssl req -new -newkey rsa:2048 -nodes \
  -keyout tls.key -out tls.csr \
  -subj "/CN=mvn.dv.shopee.io" \
  -addext "subjectAltName=DNS:mvn.dv.shopee.io"

# 查看 CSR
openssl req -in tls.csr -noout -text
```

---

## 3. X.509 证书解剖

> **小白版**：证书就是一张带 CA 签名的身份证；浏览器看 SAN，不看 CN。逐字段的入门解释见 [`tls-acme-primer.md`](tls-acme-primer.md#3-证书一张带签名的身份证)。

### 3.1 一张证书里有什么

X.509 v3 证书的主要字段：

| 字段 | 含义 | 排障时看什么 |
| --- | --- | --- |
| `version` | 版本，通常是 v3 | 一般不用管 |
| `serialNumber` | CA 分配的唯一序列号 | 吊销、审计 |
| `signatureAlgorithm` | CA 签名算法 | 太弱（SHA-1）会被拒 |
| `issuer` | 签发者 DN | 链对不对 |
| `validity.notBefore` | 生效时间（UTC） | 是否“还没生效” |
| `validity.notAfter` | 过期时间（UTC） | 是否过期 |
| `subject` | 主体 DN | CN 已不用于域名匹配 |
| `subjectAltName` | SAN：DNS / IP / URI / email | **浏览器真正校验的域名列表** |
| `subjectPublicKeyInfo` | 公钥算法和公钥 | RSA / ECDSA |
| `keyUsage` | 密钥用途 | digitalSignature、keyEncipherment |
| `extendedKeyUsage` | 扩展用途 | serverAuth、clientAuth |
| `basicConstraints` | 是否 CA、路径长度 | CA 证书必须是 CA:TRUE |
| `authorityKeyIdentifier` | 指向签发者公钥 | 建链 |
| `subjectKeyIdentifier` | 本证书公钥标识 | 建链 |
| `authorityInfoAccess` | 怎么找签发者证书（AIA） | 链不全时，部分客户端会去抓 |
| `cRLDistributionPoints` | 吊销列表地址 | 吊销检查 |

### 3.2 SAN、CN 与 wildcard

**CN（Common Name）** 是历史字段。现代浏览器和 Go / Java 客户端都用 **SAN** 做域名匹配；CN 只在没有 SAN 的老证书里兜底。申请证书时，确保所有域名都在 `dnsNames` / SAN 里。

**wildcard 规则**：

| 证书 SAN | 匹配 | 不匹配 |
| --- | --- | --- |
| `*.example.com` | `a.example.com`、`b.example.com` | `example.com`、`a.b.example.com`、`*.a.example.com` |
| `*.a.example.com` | `x.a.example.com` | `a.example.com`、`x.y.a.example.com` |
| `example.com` + `*.example.com` | 基础域和一级子域 | 多级子域 |

所以一张证书要同时覆盖 `coder.dv.shopee.io` 和 `*.coder.dv.shopee.io`，必须写两个 SAN。本集群的 `coder`、`mattermost`、`proxy` 就是这样。**[证据]**

### 3.3 有效期

- `notBefore` / `notAfter` 都是 UTC；
- 客户端时间不准、时区错误、容器时钟漂移，都可能造成“还没生效/已过期”；
- Let's Encrypt 目前签发 **90 天**证书（以 CA 实际签发为准）；
- 有效期越短，越依赖自动化；有效期越长，私钥泄露的暴露窗口越大。

### 3.4 扩展字段：CA 和 leaf 的区别

| 扩展 | leaf 证书 | CA 证书 |
| --- | --- | --- |
| `basicConstraints` | `CA:FALSE`（通常省略） | `CA:TRUE`，可能有 `pathlen` |
| `keyUsage` | digitalSignature、keyEncipherment | keyCertSign、cRLSign |
| `extendedKeyUsage` | serverAuth（网站） | 通常没有，或 CA 专用 |
| `subjectAltName` | 域名/IP | 通常没有 |

如果一张 leaf 证书被当成 CA 用，或者 CA 证书没有 `keyCertSign`，验链会失败。

### 3.5 PEM、DER 与证书链

| 格式 | 长相 | 用途 |
| --- | --- | --- |
| **PEM** | `-----BEGIN CERTIFICATE-----` 的 Base64 文本 | 最常见；Kubernetes Secret、Nginx、Traefik 都用 |
| **DER** | 二进制 | Java keystore、某些设备 |
| **PKCS#12 / PFX** | 二进制，含证书+私钥 | Windows / Java 导入 |
| **JKS** | Java KeyStore | Java 应用 |

一个 PEM 文件里可以放多段证书，顺序通常是：

```text
leaf（服务器证书）
intermediate（中间 CA）
root（可选，一般不放）
```

服务器应该发送 **leaf + intermediate**；root 由客户端信任库提供。少发 intermediate 是最常见的“浏览器/客户端不信任”原因之一。

```bash
# 看一个 PEM 里有几张证书
grep -c "BEGIN CERTIFICATE" tls.crt

# 逐张看 subject / issuer / 有效期
openssl crl2pkcs7 -nocrl -certfile tls.crt \
  | openssl pkcs7 -print_certs -noout
```

### 3.6 一条完整的信任链

```mermaid
flowchart BT
    R["Root CA<br/>自签名，预装在信任库"] --> I["Intermediate CA<br/>由 Root 签发"]
    I --> L["Leaf<br/>mvn.dv.shopee.io"]
    L -->|"服务器在握手时发送"| C["客户端"]
    I -->|"服务器应一并发送"| C
    R -.->|"客户端本地信任库"| C
```

验证顺序（简化）：

1. 用 issuer 找到上一级证书；
2. 用上一级公钥验证下一级签名；
3. 一直走到本地信任的 root；
4. 检查每张证书的有效期；
5. 检查 leaf 的 SAN 是否包含访问的域名；
6. 检查 EKU 是否允许 serverAuth；
7. （可选）检查吊销状态。

任何一步失败，客户端都会拒绝连接。

---

## 4. CA 与信任链

> **小白版**：CA 像发证机关；客户端只信预装在系统里的根。root / intermediate / leaf 的类比见 [`tls-acme-primer.md`](tls-acme-primer.md#4-ca谁有资格签发)。

### 4.1 信任锚

客户端不会“无条件相信任何证书”。它只相信**本地信任库里的 root CA**：

- 操作系统：macOS Keychain、Windows Certificate Store、Linux `ca-certificates`；
- 浏览器：很多浏览器用自己的根程序（或复用系统）；
- 语言运行时：Go 用系统根 + 可选自定义；Java 用 `cacerts`；Python `certifi`；
- 容器：基础镜像里的 `ca-certificates` 包。

**私有 CA / 自签名证书**不会被公共信任库认可，除非你把它显式加入信任库。这就是为什么内部服务常用私有 CA，而对外网站用公共 CA。

### 4.2 公有 CA、私有 CA、自签名

| 类型 | 谁签发 | 谁信任 | 适用 |
| --- | --- | --- | --- |
| **公有 CA** | Let's Encrypt、DigiCert、GlobalSign 等 | 操作系统/浏览器默认信任 | 公网网站 |
| **私有 CA** | 企业内部 CA（Vault、cert-manager CA Issuer、公司 PKI） | 只有显式导入该 CA 的客户端 | 内网服务、mTLS |
| **自签名** | 自己签自己 | 只有显式信任该证书的客户端 | 测试、临时 |
| **ACME + 公有 CA** | Let's Encrypt 等 | 默认信任 | 公网网站，自动化续期 |

DV / OV / EV 是**验证等级**，不是信任等级：

- **DV（Domain Validation）**：只证明控制域名；Let's Encrypt 是 DV；
- **OV（Organization Validation）**：还验证组织身份；
- **EV（Extended Validation）**：更严格，浏览器 UI 曾经有特殊展示，现在差异不大。

### 4.3 浏览器/客户端怎么验证

以 `https://mvn.dv.shopee.io` 为例：

1. 从服务器拿到 leaf + intermediate；
2. 用 intermediate 验 leaf 签名；
3. 用 root 验 intermediate 签名；
4. root 在本地信任库 → 链成立；
5. leaf 的 SAN 包含 `mvn.dv.shopee.io`；
6. 当前时间在 `notBefore` / `notAfter` 之间；
7. EKU 允许 serverAuth；
8. 没被吊销（或吊销检查被忽略/软失败）。

失败时浏览器给的错误码只是“最后一层”：

| 浏览器错误 | 常见原因 |
| --- | --- |
| `ERR_CERT_AUTHORITY_INVALID` | 自签名 / 私有 CA / 链不全 / root 不受信任 |
| `ERR_CERT_COMMON_NAME_INVALID` | SAN 不含该域名 / wildcard 层级不对 |
| `ERR_CERT_DATE_INVALID` | 过期 / 还未生效 / 客户端时钟错 |
| `ERR_CERT_REVOKED` | 被吊销 |
| `ERR_SSL_PROTOCOL_ERROR` | 不是证书问题，协议/端口/明文连 HTTPS |

### 4.4 Let's Encrypt 的特殊之处

- **免费、自动化、DV**；
- 使用 **ACME v2** 协议；
- 证书默认 **90 天**；
- 有**速率限制**（按注册域名、失败验证、订单数等）；
- 有 **staging 环境**，证书不被信任，用来测试；
- 证书链的 root 是 ISRG Root X1（RSA）和 ISRG Root X2（ECDSA）；老客户端可能只认交叉签名的旧链。

**staging 和 production 是两套 ACME 服务器、两套账号**，但可以共用同一个 DNS-01 solver。测试时不要把 staging 证书用于生产信任。

### 4.5 为什么是 90 天 + 提前 30 天

90 天是“短到必须自动化、长到足够重试”的折中：

- 有效期短 → 私钥泄露/配置错误的暴露窗口小；
- 提前 1/3 续期 → 留 30 天给 DNS 传播、ACME 验证、限流、人工介入；
- 如果到期才续，一次 DNS 抖动就会直接造成线上 TLS 失败。

cert-manager 的默认规则正是“证书寿命的 1/3 作为提前量”，详见第 9 节。

### 4.6 速率限制

Let's Encrypt 的限额会调整，常见维度：

| 维度 | 含义 | 触发后的表现 |
| --- | --- | --- |
| Certificates per Registered Domain | 每个注册域每周能签多少张 | `rateLimited`，新订单被拒 |
| Failed Validations | 每个账号/主机名每小时失败多少次 | 继续失败，越试越久 |
| New Orders | 每 3 小时新订单数 | 订单创建失败 |
| Duplicate Certificate | 相同 SAN 的重复签发 | 可能被限 |

排障时如果看到 `too many failed authorizations` / `rateLimited`，先停下来，不要继续 `force-renew`。用 staging 复现，或等窗口过去。**[原理]**

---

## 5. ACME 协议

> **小白版**：ACME 就是“自动办证”：注册账号 → 下单 → 证明域名 → 领证。用办护照打比方的版本见 [`tls-acme-primer.md`](tls-acme-primer.md#5-acme自动办证协议)。

### 5.1 角色

```mermaid
flowchart LR
    A["ACME 客户端<br/>cert-manager"] -->|"HTTPS + JWS"| B["ACME 服务器<br/>Let's Encrypt"]
    B -->|"验证"| C["公网 DNS / HTTP"]
    A -->|"写 challenge"| D["acme-dns / DNS provider"]
    C -->|"查询"| D
    B -->|"签发证书"| A
```

- **ACME 客户端**：cert-manager（或 certbot、lego）；
- **ACME 服务器**：Let's Encrypt / staging / 其他 CA；
- **验证目标**：DNS、HTTP 或 TLS-ALPN；
- **账号**：客户端在 CA 注册的身份，用账号私钥签名请求；
- **证书私钥**：和账号私钥是两把不同的钥匙。

### 5.2 目录与账号

ACME 服务器有一个 **directory** URL，例如：

```text
https://acme-v02.api.letsencrypt.org/directory
```

它返回一组端点：

| 端点 | 用途 |
| --- | --- |
| `newNonce` | 获取一次性随机数，防重放 |
| `newAccount` | 注册/查找账号 |
| `newOrder` | 创建订单 |
| `revokeCert` | 吊销证书 |
| `keyChange` | 更换账号密钥 |

首次使用时，客户端用账号私钥注册账号（`newAccount`），之后每个请求用 JWS 签名，并带上 `kid`（账号 URL）和 `nonce`。

### 5.3 一次签发的状态机

```mermaid
sequenceDiagram
    participant CM as cert-manager
    participant ACME as ACME 服务器
    participant DNS as 公网 DNS
    CM->>ACME: newOrder（identifiers）
    ACME-->>CM: Order(pending) + authorizations
    loop 每个域名
        CM->>ACME: 获取 authorization
        ACME-->>CM: Challenge(dns-01, token)
        CM->>DNS: 写 _acme-challenge TXT
        CM->>ACME: 通知 challenge ready
        ACME->>DNS: 从公网查询 TXT
        ACME-->>CM: authorization valid
    end
    CM->>ACME: finalize（提交 CSR）
    ACME-->>CM: Order(processing)
    CM->>ACME: 轮询 Order
    ACME-->>CM: Order(valid) + certificate URL
    CM->>ACME: 下载证书链
    CM->>CM: 写入 TLS Secret
```

关键状态：

| 对象 | 状态 | 含义 |
| --- | --- | --- |
| Order | `pending` | 还有 authorization 未完成 |
| Order | `ready` | 所有 authorization 完成，可以 finalize |
| Order | `processing` | 已提交 CSR，CA 正在签发 |
| Order | `valid` | 证书已签发，可下载 |
| Order | `invalid` | 失败，需重新下单 |
| Authorization | `pending` / `valid` / `invalid` | 某个域名的控制权验证 |
| Challenge | `pending` / `processing` / `valid` / `invalid` | 某个验证任务 |

### 5.4 JWS、nonce 与 keyAuthorization

ACME 请求用 **JWS**（JSON Web Signature）签名：

```json
{
  "protected": {
    "alg": "ES256",
    "kid": "https://acme.../acct/123",
    "nonce": "...",
    "url": "https://acme.../newOrder"
  },
  "payload": "...",
  "signature": "..."
}
```

- `nonce` 一次性，防止重放；过期/重复会返回 `badNonce`；
- 账号用 `kid`，首次注册用 `jwk`；
- **keyAuthorization** = `token + "." + base64url(SHA256(账号公钥 JWK thumbprint))`；
- DNS-01 的 TXT 值 = `base64url(SHA256(keyAuthorization))`。

这就是为什么：

- 换 ACME 账号（账号私钥）后，旧 challenge 的 TXT 值就对不上；
- 只复制 `acmedns.json`（acme-dns 凭证）不等于复制 ACME 账号；
- TXT 值不是“随便一个字符串”，它和 token、账号公钥都绑定。

### 5.5 常见 ACME 错误

| 错误 | 含义 | 先看什么 |
| --- | --- | --- |
| `badNonce` | nonce 过期/重复 | 通常自动重试；频繁出现看网络/时间 |
| `malformed` | 请求格式错 | 客户端版本/字段 |
| `unauthorized` | 账号/授权无效 | 账号 Secret、issuer |
| `orderNotReady` | 还没 finalize 就提交 | authorization 是否全 valid |
| `rateLimited` | 触发限流 | 降低重试、换 staging |
| `accountDoesNotExist` | 账号不存在/被删 | 账号 Secret、重新注册 |
| `connection` / `timeout` | 到 ACME 服务器的 HTTPS 不通 | 出口网络、代理、DNS |

---

## 6. 域名控制权验证

> **小白版**：DNS-01 就是“在域名下留一张纸条”，CA 从公网查 TXT。想先看懂 TXT/CNAME/NS 和“自检 vs CA 验证”，看 [`tls-acme-primer.md`](tls-acme-primer.md#6-dns-01在域名下留一张纸条)。

### 6.1 三种方式

| 方式 | 证明什么 | 端口/记录 | 支持 wildcard | 本集群 |
| --- | --- | --- | --- | --- |
| **HTTP-01** | 能在 `http://<domain>/.well-known/acme-challenge/<token>` 提供内容 | 80/TCP | ❌ | 未配置 |
| **DNS-01** | 能在 `_acme-challenge.<domain>` 放 TXT | 53/UDP+TCP（CA 侧） | ✅ | **唯一配置** |
| **TLS-ALPN-01** | 能在 443 上完成特殊 TLS 握手 | 443/TCP | ❌ | 未配置 |

### 6.2 HTTP-01

流程：

1. CA 给一个 token；
2. 客户端在 `http://<domain>/.well-known/acme-challenge/<token>` 返回 `keyAuthorization`；
3. CA 从公网请求这个 URL；
4. 内容匹配 → 通过。

限制：

- 80 端口必须公网可达；
- 不能签 wildcard；
- 重定向、CDN、WAF、IPv6、负载均衡都可能干扰；
- 多副本应用要保证每个副本都能返回同样的内容。

本集群有 3 张 wildcard，所以 HTTP-01 不够。**[证据]**

### 6.3 DNS-01

流程：

1. CA 给 token；
2. 客户端计算 `keyAuthorization` 和 TXT 值；
3. 在 `_acme-challenge.<domain>` 写 TXT；
4. 通知 CA；
5. CA 从公网递归 DNS 查询 TXT；
6. 匹配 → 通过。

细节：

- **查询名**：`_acme-challenge.` + 域名；
- **TXT 值**：`base64url(SHA256(keyAuthorization))`；
- **wildcard**：`*.example.com` 的查询名是 `_acme-challenge.example.com`（去掉 `*.`）；
- **base + wildcard**：`example.com` 和 `*.example.com` 会共用同一个查询名，需要**两条 TXT**同时存在；
- **CNAME**：`_acme-challenge.example.com` 可以 CNAME 到别处，验证器会跟随；
- **传播**：CA 可能从多个递归解析器查询，TTL / 缓存 / 负缓存都会影响；
- **TCP**：响应大或截断时，解析器可能回退 TCP；只开 UDP 不够。

### 6.4 TLS-ALPN-01

- 在 443 上完成特殊 ALPN 握手；
- 不能签 wildcard；
- 需要 443 可达；
- 本集群未使用。

### 6.5 wildcard 的特殊性

Let's Encrypt 只允许 **DNS-01** 签 wildcard。原因是 HTTP-01 / TLS-ALPN-01 只能证明“某个具体主机名”，无法证明“整个一级子域”。

wildcard 的查询名会去掉 `*.`：

```text
证书 SAN: *.coder.dv.shopee.io
DNS 查询: _acme-challenge.coder.dv.shopee.io
```

所以同一张证书里同时有 `coder.dv.shopee.io` 和 `*.coder.dv.shopee.io` 时，两个 authorization 会查**同一个名字**。如果 DNS 后端只能保存一条 TXT（acme-dns 就是），就会互相覆盖。**[原理]**

### 6.6 自检不是 CA 验证

这是排障时最容易混的一点：

| 验证 | 谁发起 | 查什么 | 失败表现 |
| --- | --- | --- | --- |
| **cert-manager 自检** | controller | 用 `--dns01-recursive-nameservers` 指定的递归 DNS 查 TXT | Challenge 一直 `pending`，reason `not yet propagated` |
| **ACME 验证** | Let's Encrypt | 自己从公网查 TXT | Challenge `invalid`，reason 里有 NXDOMAIN / incorrect TXT |

自检通过不代表 LE 能查到（解析器/缓存/出口不同）；LE 能查到也不代表自检能过（controller 出口 53 被拦）。**两边都通才算成功。**

---

## 7. acme-dns 模式

> **小白版**：acme-dns 是“只保管纸条的快递柜”；它只拿到一个小 subdomain 的写权限。CNAME/NS 委派和单槽位的入门解释见 [`tls-acme-primer.md`](tls-acme-primer.md#7-acme-dns只保管纸条的信箱)。

### 7.1 为什么需要 acme-dns

如果公司的 DNS 提供商有 API，cert-manager 可以直接调 API 写 TXT。但很多环境里：

- 权威 DNS 在集团/网络团队手里，不开放写 API；
- 或者开放 API 的成本很高，不想为了 ACME 把整个 zone 的写权限给集群。

acme-dns 的思路是“**只把 challenge 这一小段委派出来**”：

1. 在公网 DNS 里把 `_acme-challenge.<domain>` CNAME 到 `<uuid>.auth.example.com`；
2. 把 `auth.example.com` 委派给 acme-dns（一个很小的权威 DNS + HTTP API）；
3. cert-manager 只拿到 acme-dns 的账号，只能改自己那条 TXT，碰不到主 zone。

### 7.2 委派模型

```mermaid
flowchart TB
    Q["验证器查询<br/>_acme-challenge.mvn.dv.shopee.io TXT"] --> P["公网父域 DNS<br/>shopee.io"]
    P -->|"CNAME"| U["5b5cad94-....auth.dv.shopee.io"]
    U -->|"NS 委派 auth.dv.shopee.io"| N["NLB / Traefik / acmedns-coredns"]
    N --> A["acme-dns"]
    A -->|"查数据库"| DB["PostgreSQL"]
    A -->|"TXT 回答"| N
```

前提是**公网父域真的配置了 CNAME 和 NS 委派**。CoreDNS 的 template 只能回答“已经到达它的查询”，不能替你修改父域。**[原理]**

### 7.3 注册 JSON

acme-dns 注册后返回：

```json
{
  "username": "eabcdb41-...",
  "password": "pbAXVjl...",
  "fulldomain": "d420c923-....auth.example.com",
  "subdomain": "d420c923-...",
  "allowfrom": ["10.244.0.0/16"]
}
```

| 字段 | 用途 |
| --- | --- |
| `username` / `password` | 调 `/update` 的 Basic Auth |
| `fulldomain` | CNAME 的目标，必须和公网 CNAME 完全一致 |
| `subdomain` | 写入时指定哪条记录 |
| `allowfrom` | 限制哪些源 IP 能调 `/update` |

cert-manager 的 `ClusterIssuer.spec.acme.solvers[].dns01.acmeDNS.accountSecretRef` 引用的 Secret（`acmedns.json`）里存的就是这份 JSON 的映射：

```json
{
  "mvn.dv.shopee.io": {
    "username": "...",
    "password": "...",
    "fulldomain": "5b5cad94-....auth.dv.shopee.io",
    "subdomain": "5b5cad94-...",
    "allowfrom": ["..."]
  }
}
```

### 7.4 `/update` 的语义

```http
POST /update
Authorization: Basic <username:password>
Content-Type: application/json

{"subdomain": "<uuid>", "txt": "<base64url SHA256>"}
```

- 一个 `subdomain` 对应**一条 TXT**；
- `/update` 是**覆盖写**，不是追加；
- 所以同一 subdomain 上并发写两条 challenge，后写的会覆盖先写的；
- `disable_registration = true` 时，`/register` 不可用，新账号只能提前注册。

### 7.5 单槽位与并发

acme-dns 的设计是“每个注册 subdomain 只服务一个 challenge 槽位”。官方文档也明确：**同一个 subdomain 不能在同一张证书里被多个域名复用**，否则两个 challenge 会互相覆盖，结果不确定。

规避方式：

- 为每个域名/每张证书注册独立 subdomain；
- 或者降低并发，让 challenge 串行；
- 或者改用支持多 TXT / 有完整 DNS API 的 provider。

本集群把**所有** `_acme-challenge.*.dv.shopee.io` 都 CNAME 到**同一个 UUID**，同时又配置了 `--max-concurrent-challenges=2`。这不会“自动解决”单槽位问题，反而把风险集中了。**[证据 + 推断]**

### 7.6 acme-dns 的失败模式

| 失败点 | 现象 | 先查 |
| --- | --- | --- |
| `fulldomain` 和公网 CNAME 不一致 | 验证器跟到空/旧名字 | 对比 Secret、Corefile、公网 CNAME |
| `subdomain` 和数据库注册不一致 | `/update` 写错记录或 401 | Secret 内容、数据库 |
| `allowfrom` 不含 controller Pod 网段 | `/update` 被拒 | 注册 JSON、Pod IP |
| PostgreSQL 不可用 | `/update` 500 / 超时 | acme-dns 日志、DB 连接 |
| `disable_registration=true` | 不能新注册 | 注册流程是否在别处完成 |
| 公网 NS 委派错 | 验证器根本到不了 acme-dns | `dig NS auth...`、`dig +trace` |
| 只开 UDP 53 | 大响应/强制 TCP 失败 | 公网 TCP 53 实测 |

---

## 8. 映射到 cert-manager

### 8.1 四个角色

cert-manager 不是“一个程序”，而是一组控制器 + 准入 webhook：

| 组件 | 作用 | 不做什么 |
| --- | --- | --- |
| **cert-manager controller** | 监听 Certificate / Issuer / CR / Order / Challenge，驱动签发、续期、写 Secret | 不转发业务流量 |
| **cert-manager-webhook** | 对 `cert-manager.io` / `acme.cert-manager.io` 对象做准入校验和默认值 | 不签发业务证书 |
| **cert-manager-cainjector** | 把 CA 注入 webhook 配置的 `caBundle` | 不参与 ACME |
| **acmesolver**（可选） | HTTP-01 / TLS-ALPN-01 时临时起 Pod 提供验证响应 | DNS-01 不需要它 |

本集群只配了 DNS-01，所以没有 `acmesolver`；但有自建的 **acme-dns** 和 **acmedns-coredns** 作为 solver 后端。**[证据]**

### 8.2 六个 CRD

| CRD | 作用域 | 谁创建 | 作用 |
| --- | --- | --- | --- |
| `certificates.cert-manager.io` | Namespaced | 用户/Ingress shim | “我要一张什么证书” |
| `certificaterequests.cert-manager.io` | Namespaced | controller（也可手动） | 一次 CSR / 签发请求 |
| `issuers.cert-manager.io` | Namespaced | 用户 | 命名空间级签发策略 |
| `clusterissuers.cert-manager.io` | Cluster | 用户 | 集群级签发策略 |
| `orders.acme.cert-manager.io` | Namespaced | controller | ACME 订单 |
| `challenges.acme.cert-manager.io` | Namespaced | controller | 某个域名的验证任务 |

本集群六个 CRD 都只服务/存储 **v1**，`conversion.strategy: None`。这意味着升级时如果目标版本改了 schema，不能依赖 webhook 做多版本转换，要按官方升级路径处理。**[证据]**

### 8.3 对象链

```mermaid
flowchart LR
    C["Certificate<br/>长期期望"] -->|"ownerReference"| CR["CertificateRequest<br/>一次 CSR"]
    CR -->|"ownerReference"| O["Order<br/>一次 ACME 订单"]
    O -->|"ownerReference"| CH["Challenge<br/>每个域名一个"]
    CH -->|"solver"| S["acme-dns / DNS API"]
    O -->|"finalize + 下载"| CERT["证书链"]
    CERT -->|"写入"| SEC["Secret<br/>tls.crt / tls.key"]
    SEC -->|"被引用"| ING["Ingress / Traefik"]
```

- 用户只应该管理 **Certificate / ClusterIssuer**（以及 Ingress 的 `tls.secretName`）。
- `CertificateRequest` / `Order` / `Challenge` 是**过程状态**，由 controller 创建和清理；手工改它们通常没有意义，还会误导排障。
- 历史对象会保留一段时间；不要拿“历史 valid Order”证明当前证书有效。

### 8.4 Certificate 的字段

最简 YAML：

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

| 字段 | 必填 | 含义 | 本集群 |
| --- | --- | --- | --- |
| `spec.secretName` | ✅ | 证书和私钥写到哪个 Secret（同 namespace） | `reposilite-tls` 等 7 个 |
| `spec.dnsNames` | ✅（或 `commonName`） | 证书 SAN | 7 个基础域名 + 3 个 wildcard，共 10 个 SAN |
| `spec.issuerRef` | ✅ | 用哪个 Issuer / ClusterIssuer | 全部 `ClusterIssuer/letsencrypt` |
| `spec.duration` | ❌ | 请求的有效期 | 未设置，默认 90 天 |
| `spec.renewBefore` | ❌ | 到期前多久续 | 未设置，默认寿命的 1/3 |
| `spec.privateKey.algorithm` | ❌ | RSA / ECDSA / Ed25519 | 未设置，默认 RSA 2048 |
| `spec.privateKey.rotationPolicy` | ❌ | `Never` / `Always` | 未设置；v1.10 默认 `Never` |
| `spec.usages` | ❌ | 证书用途 | 未设置，默认数字签名 + 密钥加密 |
| `spec.secretTemplate` | ❌ | 给 Secret 加 label/annotation | 未设置 |
| `spec.commonName` | ❌ | CN（兼容老客户端） | 未设置 |
| `spec.isCA` | ❌ | 是否签 CA 证书 | 未设置（leaf） |

**易错点**：

- `secretName` 只在 Certificate 所在 namespace 生效；不能跨 namespace 读另一个同名 Secret。
- `dnsNames` 写的是 SAN；`commonName` 不替代 SAN。
- `duration` 只是“请求”，CA 可能给不同长度；续期按**实际** `notAfter - notBefore` 算。
- `rotationPolicy: Never` 表示续期时复用私钥；`Always` 表示每次签发换新私钥。不要把“续发了证书”等同于“轮换了私钥”。

### 8.5 Certificate 的 status

| 字段 | 含义 | 排障价值 |
| --- | --- | --- |
| `status.conditions[type=Ready]` | 当前是否有可用证书 | `False/Expired` = 证书过期；`False/DoesNotExist` = 还没有 |
| `status.conditions[type=Issuing]` | 是否正在签发 | `True/Renewing` = 正在尝试续期，不代表成功 |
| `status.notBefore` / `notAfter` | 当前证书的实际有效期 | 判断过期 |
| `status.renewalTime` | 上次签发时算出的计划续期时间 | 只说明“计划何时续”，失败后不会自动变成“下次重试时间” |
| `status.revision` | 成功签发的版本号 | 每成功一次 +1；不涨 = 没有新证书落地 |
| `status.nextPrivateKeySecretName` | 在途签发使用的临时私钥 Secret | 存在说明已进入新一轮签发 |
| `status.failedIssuanceAttempts` | 连续失败次数 | 受退避影响，不等于总失败次数 |
| `status.lastFailureTime` | 最后一次失败时间 | 判断控制器是否还在重试 |

### 8.6 ClusterIssuer 的字段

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

| 字段 | 含义 | 本集群注意点 |
| --- | --- | --- |
| `server` | ACME directory | 生产 LE；staging 是另一个 |
| `email` | 账号联系邮箱 | 到期提醒/通知 |
| `privateKeySecretRef` | ACME **账号**私钥 | 不是网站私钥，也不是 acme-dns 密码 |
| `solvers[].dns01.acmeDNS.host` | acme-dns HTTP API 根地址 | Service 80 → Pod 8080 |
| `accountSecretRef` | acme-dns 注册 JSON | Secret `cert-manager/acme-dns` 的 `acmedns.json` |
| `cnameStrategy` | 自检是否跟随 CNAME | 本集群必须是 `Follow` |
| `preferredChain` | 优先证书链 | 未设置 |
| `skipTLSVerify` | 跳过 ACME 服务器 TLS 校验 | **不要**在生产开 |

**ClusterIssuer 的 Secret 去哪找？** 由 controller 的 `--cluster-resource-namespace` 决定；本集群是 `cert-manager`。所以 `acme-dns` 和两个账号 Secret 必须在 `cert-manager` 命名空间。迁移改 namespace 时，这个参数和 Secret 落点要一起核对。**[证据]**

### 8.7 谁创建谁

| 对象 | 创建者 | 能否手工改 | 说明 |
| --- | --- | --- | --- |
| Certificate | 用户 / Helm / Ingress shim | ✅ | 改 spec 会触发重新签发 |
| ClusterIssuer / Issuer | 用户 / Helm | ✅ | 改 solver 会影响所有引用它的 Certificate |
| ACME 账号 Secret | controller | ❌（内容由 controller 维护） | 删了要重新注册 |
| `acmedns.json` Secret | 运维 | ✅（谨慎） | 改错会导致所有 challenge 写失败 |
| CertificateRequest | controller | ❌ | 过程对象 |
| Order | controller | ❌ | 过程对象 |
| Challenge | controller | ❌ | 过程对象 |
| TLS Secret | controller | ❌（内容） | 手工改会被下一次签发覆盖 |
| `nextPrivateKeySecret` | controller | ❌ | 临时私钥 |
| CRD / RBAC / webhook | 安装 | ❌ | 跟 chart/版本走 |

### 8.8 控制循环

```mermaid
flowchart TD
    A["watch Certificate / Secret / Issuer"] --> B{"需要签发或续期?"}
    B -->|"否"| A
    B -->|"是"| C["置 Issuing=True"]
    C --> D["准备下一把私钥<br/>nextPrivateKeySecretName"]
    D --> E["创建 CertificateRequest"]
    E --> F["创建 Order"]
    F --> G["创建 Challenge"]
    G --> H["solver Present<br/>写 TXT"]
    H --> I["self-check"]
    I -->|"通过"| J["Accept challenge"]
    J --> K["CA 验证"]
    K -->|"通过"| L["finalize / 下载证书"]
    L --> M["写 TLS Secret"]
    M --> N["revision++<br/>renewalTime 重算"]
    I -->|"失败"| O["重试 / 退避"]
    K -->|"失败"| O
```

三个性质：

- **level-triggered**：不是“收到一次命令做一次”，而是不断对比期望和实际；
- **幂等**：重复 apply 安全，但手改派生资源会被拉回去；
- **ownerReference**：CR/Order/Challenge 带 ownerReference，删上层会级联清理。

---

## 9. 续期不是定时任务

### 9.1 公式

```text
duration     = spec.duration ?? 默认 90 天
renewBefore  = spec.renewBefore ?? 实际证书寿命 / 3
renewalTime  = notAfter - renewBefore
```

对 90 天证书：

```text
renewBefore = 30 天
renewalTime = notAfter - 30 天 = notBefore + 60 天
```

| 时间点 | 含义 |
| --- | --- |
| 第 0 天 | `notBefore`，证书生效 |
| 第 60 天 | `renewalTime`，开始续期 |
| 第 90 天 | `notAfter`，证书过期 |

### 9.2 默认值

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `duration` | 90 天 | 请求值；CA 可能给不同长度 |
| `renewBefore` | 实际寿命的 1/3 | 90 天 → 30 天 |
| `privateKey.algorithm` | RSA | v1.10 默认 |
| `privateKey.size` | 2048 | v1.10 默认 |
| `privateKey.encoding` | PKCS1 | v1.10 默认 |
| `privateKey.rotationPolicy` | `Never` | v1.10 默认；升级时核对目标版本 |
| `usages` | digital signature + key encipherment | 需要 clientAuth 等要显式写 |

本集群 7 张证都没有显式设置 `duration` / `renewBefore` / `privateKey`，所以 `renewalTime` 都正好比 `notAfter` 早 30 天。**[证据]**

> **升级注意**：cert-manager **1.18 起**把 `rotationPolicy` 默认值从 `Never` 改成了 `Always`。从 1.10 升级到 1.18+ 时，续期会开始轮换私钥；如果下游有按旧私钥做固定配置的系统，要显式设置并回归。**[原理]**

### 9.3 一次成功续期的时序

| # | 谁 | 做什么 | 产生的对象/状态 |
| --- | --- | --- | --- |
| 1 | certificate controller | 发现 `now >= renewalTime` | — |
| 2 | certificate controller | 置 `Issuing=True / Renewing` | Certificate.status |
| 3 | certificate controller | 准备下一把私钥（`Never` 复用 / `Always` 新建） | `nextPrivateKeySecretName` |
| 4 | certificate controller | 生成 CSR，创建 CertificateRequest | `CertificateRequest/<name>-<rand>` |
| 5 | CR controller | 调 ACME `newOrder` | `Order/<cr>-<index>` |
| 6 | Order controller | 为每个 identifier 创建 authorization/challenge | `Challenge/<order>-<index>` |
| 7 | Challenge controller | solver `Present`：写 TXT | acme-dns / DNS |
| 8 | Challenge controller | self-check：查 TXT | Challenge 等待 |
| 9 | Challenge controller | 自检通过 → `Accept` | Challenge `processing` |
| 10 | CA | 从公网验证 TXT | authorization `valid` |
| 11 | Order controller | 所有 authorization valid → finalize | Order `processing` |
| 12 | CA | 签发证书 | Order `valid` |
| 13 | CR controller | 把 PEM 写到 `status.certificate` | CR `Ready=True` |
| 14 | issuing controller | 写 TLS Secret | `tls.crt` / `tls.key` / `ca.crt` |
| 15 | certificate controller | 更新 status | `Ready=True`、`revision++`、`renewalTime` 重算 |
| 16 | controller | 清理临时对象 | CR/Order/Challenge 清理 |

### 9.4 失败与退避

失败时：

- `failedIssuanceAttempts++`；
- `lastFailureTime` 更新；
- 控制器按退避策略安排下一次重试；
- 证书过期后 `Ready=False / Expired`，但**不是终态**；只要 Certificate 还在、issuer 还能用，就会继续重试。

两个常见误解：

1. **`failedIssuanceAttempts` 不是总失败次数**：它是连续失败计数，受退避和“上一轮卡住”影响。一年只有十几次，不代表只试了十几次。
2. **`renewalTime` 不是“下次重试时间”**：它停留在上次签发时算出的值；过期后仍然是旧值。重试时间要看 `lastFailureTime` 和 controller 日志。

### 9.5 Secret 更新后要不要重启业务 Pod

通常不需要：

- Ingress controller / Traefik 监听 Secret 变化，新 TLS 握手会读新证书；
- 已建立的连接不会被强制断开；
- 但某些应用把证书读进内存、只在启动时加载，这种需要 reload/restart。

本集群 Traefik 引用 `secretName`，只要 Secret 被覆盖，入口会用新证书；不需要重启业务 Pod。**[推断，基于 Ingress 引用 + Traefik 行为]**

### 9.6 手动触发续期

优先用 `cmctl`：

```bash
cmctl status certificate reposilite -n reposilite
cmctl renew reposilite -n reposilite
```

也可以删掉目标 Secret（controller 会发现证书缺失并重签），但要注意：

- 删 Secret 会让入口短暂没有证书；
- 旧证书即使过期，至少还能提供服务（浏览器报警）；删了就真没有；
- 不要在生产高峰做。

**不要依赖非标准注解**：`cert-manager.io/force-renewal` 不是 cert-manager 官方文档里的续期开关；本集群 `mattermost` 上有这个注解，但没有带来成功。**[证据]**

### 9.7 监控指标

controller 在 `:9402/metrics` 暴露指标；Service `cert-manager` 已映射 9402。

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

# 已过期仍未续期
(certmanager_certificate_expiration_timestamp_seconds - time()) < 0
```

建议分层：

- **P2**：剩余 < 21 天；
- **P1**：剩余 < 7 天；
- **P0**：剩余 < 0（已过期），或 `Ready` 非 True 持续 1 小时。

---

## 10. 另一条信任链：webhook 与 cainjector

### 10.1 为什么 webhook 需要证书

Kubernetes API Server 调 webhook 时，必须通过 TLS 验证 webhook 的身份。这个证书不是 Let's Encrypt 签的，而是 cert-manager 自己维护的**内部 CA**：

```text
Secret cert-manager-webhook-ca（内部 CA）
  ├─ webhook 动态生成 serving certificate
  └─ cainjector → 注入 Mutating/ValidatingWebhookConfiguration 的 caBundle
```

流程：

1. webhook 启动时，用 `--dynamic-serving-ca-secret-name=cert-manager-webhook-ca` 读取/生成 CA；
2. webhook 用 CA 签自己的 serving cert，监听 10250；
3. cainjector 监听 Secret 和 webhook 配置，把 CA 写入 `clientConfig.caBundle`；
4. API Server 用 `caBundle` 验证 webhook 的 serving cert。

### 10.2 关键配置

| 配置 | 作用 |
| --- | --- |
| `--dynamic-serving-ca-secret-namespace` | CA Secret 所在 namespace |
| `--dynamic-serving-ca-secret-name` | CA Secret 名字 |
| `--dynamic-serving-dns-names` | serving cert 的 SAN |
| `cert-manager.io/inject-ca-from-secret` | 告诉 cainjector 从哪个 Secret 取 CA |
| `failurePolicy: Fail` | webhook 不可达时，相关写入失败 |
| `namespaceSelector` | 排除 cert-manager 自身，避免死锁 |

本集群两条 webhook 配置的 `caBundle` 都存在；解码后是一张 `CN=cert-manager-webhook-ca` 的自签名 CA（ECDSA P-384，有效期 2026-05-22 至 2027-05-22）。这说明内部信任链在采集时是有效的，和业务证书过期是两回事。**[证据]**

### 10.3 和业务证书的区别

| 维度 | 业务 TLS | webhook 内部 TLS |
| --- | --- | --- |
| 谁签发 | Let's Encrypt（ACME） | cert-manager webhook 自己 |
| 存哪 | 业务 namespace 的 `*-tls` | `cert-manager-webhook-ca` + serving cert |
| 信任谁 | 公网客户端/浏览器 | Kubernetes API Server |
| 过期影响 | 网站打不开/告警 | cert-manager 资源写入失败 |
| 迁移 | 可备份/恢复 Secret | 新安装重新生成，不要盲拷旧 caBundle |

---

## 11. 接回本集群：两条 DNS 链

### 11.1 写链路

```mermaid
flowchart LR
    C["cert-manager controller"] -->|"POST /update"| S["Service acmedns:80"]
    S --> P["acmedns Pod:8080"]
    P -->|"SQL"| PG["Pgpool:5432"]
    PG --> DB["PostgreSQL"]
    DB --> LH["PVC 300Gi → Longhorn"]
```

- ClusterIssuer 的 `acmeDNS.host` 指向 `http://acmedns.cert-manager.svc.cluster.local`；
- Service 80 → Pod 8080；
- acme-dns 用 `acmedns.json` 里的账号密码调 `/update`；
- TXT 写入 PostgreSQL；
- PostgreSQL 数据落在 3 个 300Gi 的 Longhorn 卷上。

### 11.2 读链路

```mermaid
flowchart LR
    L["Let's Encrypt / 自检"] -->|"查 TXT"| PUB["公网 DNS"]
    PUB -->|"CNAME"| NLB["NLB"]
    NLB -->|"UDP 53"| T["Traefik dns entryPoint :5353/udp"]
    T -->|"IngressRouteUDP"| CD["acmedns-coredns:53"]
    CD -->|"template / forward"| A["acmedns:53"]
    A -->|"查 DB"| PG["PostgreSQL"]
```

- 公网父域要先有 `_acme-challenge` 的 CNAME，或者把验证区委派给 CoreDNS；
- CoreDNS 对 `dv.shopee.io` 做 NS/SOA/TXT 模板；
- 其余查询 `forward . 192.168.170.105`（acmedns Service 的 ClusterIP）；
- acme-dns 回答 TXT。

### 11.3 三段式记忆

```text
① 写：controller → acme-dns HTTP API → PostgreSQL
② 查：自检（8.8.8.8/1.1.1.1）
      + Let's Encrypt（公网 DNS → NLB → Traefik → acmedns-coredns → acme-dns）
③ 落：CR Ready → TLS Secret → Ingress/Traefik
```

排障时先定位断在哪一段：

| 断点 | 先看什么 |
| --- | --- |
| ① 写 | controller 日志的 `Present` 错误、acme-dns 日志、PostgreSQL |
| ② 查 | 自检出口、公网 `dig`、Corefile、NLB/Traefik |
| ③ 落 | CR/Order status、Secret 写入、Certificate `revision` |

本集群的具体断点、证据和修复顺序见 [`cert-manager-ops-runbook.md`](cert-manager-ops-runbook.md)。

---

## 12. 常见错误对照

| 错误/现象 | 常见原因 | 先查什么 |
| --- | --- | --- |
| `x509: certificate has expired or is not yet valid` | 证书过期 / 客户端时钟错 | `notBefore/notAfter`、`date -u` |
| `x509: certificate signed by unknown authority` | 自签名 / 私有 CA / 链不全 | 是否发送 intermediate、信任库 |
| `x509: certificate is valid for A, not B` | SAN 不含 B / wildcard 层级不对 | `openssl x509 -ext subjectAltName` |
| `tls: failed to verify certificate` | 上面几种的统称 | 完整错误链 |
| 浏览器 `ERR_CERT_AUTHORITY_INVALID` | 链/根不受信任 | 是否缺 intermediate |
| 浏览器 `ERR_CERT_COMMON_NAME_INVALID` | 域名不匹配 | SAN |
| 浏览器 `ERR_CERT_DATE_INVALID` | 过期/未生效 | 有效期、时钟 |
| Traefik 返回 `TRAEFIK DEFAULT CERT` | 没有匹配的 router/cert | Ingress host、`tls.secretName` |
| `Waiting for DNS-01 challenge propagation` | 自检查不到 TXT | 公网 TXT、CNAME、递归 DNS |
| `Incorrect TXT record ... found ...` | TXT 值不对 / 被覆盖 | challenge 的 key、acme-dns 单槽位 |
| `NXDOMAIN looking up TXT` | 记录不存在 / 委派错 | `dig +trace` |
| `rateLimited` / `too many failed authorizations` | 触发 LE 限流 | 停止重试、换 staging |
| `ACME account does not exist` | 账号 Secret 丢失/被删 | `privateKeySecretRef` |
| `webhook ... context deadline exceeded` | webhook 不可达/证书不信任 | webhook Pod、Service、caBundle |
| `no matches for kind "Certificate"` | CRD 没装 | `kubectl get crd` |
| `secret "xxx-tls" not found` | 消费者引用了不存在的 Secret | Ingress `tls.secretName` |
| Certificate `Ready=False / Expired` | 证书已过期 | 续期链路，不是 Ingress |

---

## 13. 命令速查

### 13.1 看证书本身

```bash
# 看站点实际返回的证书链
openssl s_client -connect mvn.dv.shopee.io:443 \
  -servername mvn.dv.shopee.io -showcerts </dev/null 2>/dev/null

# 看 leaf 的 subject / issuer / 有效期 / SAN
openssl s_client -connect mvn.dv.shopee.io:443 \
  -servername mvn.dv.shopee.io </dev/null 2>/dev/null \
  | openssl x509 -noout -subject -issuer -dates -ext subjectAltName

# 看 PEM 里有几张证书
grep -c "BEGIN CERTIFICATE" tls.crt
openssl crl2pkcs7 -nocrl -certfile tls.crt \
  | openssl pkcs7 -print_certs -noout

# 验证链（需要 root / intermediate）
openssl verify -CAfile root.pem -untrusted intermediate.pem leaf.pem
```

### 13.2 看 DNS

```bash
# 查 TXT（指定公共递归）
dig +short TXT _acme-challenge.mvn.dv.shopee.io @8.8.8.8
dig +short TXT _acme-challenge.mvn.dv.shopee.io @1.1.1.1

# 跟踪委派
dig +trace _acme-challenge.mvn.dv.shopee.io

# 查 auth 区的 NS
dig +short NS auth.dv.shopee.io @8.8.8.8

# 直接问权威（跳过递归缓存）
dig TXT _acme-challenge.mvn.dv.shopee.io @<authoritative-ns> +norecurse
```

### 13.3 看 Kubernetes 对象

```bash
# 总览
kubectl get certificate,certificaterequest,order,challenge -A

# 单张证书
kubectl -n reposilite describe certificate reposilite
kubectl -n reposilite get certificate reposilite -o yaml

# 过程对象
kubectl -n reposilite get certificaterequest,order,challenge -o wide
kubectl -n reposilite describe challenge <name>

# controller 日志
kubectl -n cert-manager logs deploy/cert-manager --since=1h \
  | grep -Ei "acme|dns|challenge|propagat|error"

# 证书 Secret 的实际日期（只读 tls.crt）
kubectl -n reposilite get secret reposilite-tls \
  -o jsonpath='{.data.tls\.crt}' \
  | base64 -d | openssl x509 -noout -subject -issuer -dates
```

### 13.4 cmctl

```bash
cmctl status certificate reposilite -n reposilite
cmctl renew reposilite -n reposilite
cmctl inspect certificate reposilite -n reposilite   # 视版本而定
```

> `cmctl` 不是必装组件；没有的话用 `kubectl` 也能看。

---

## 14. 术语表

| 术语 | 一句话解释 |
| --- | --- |
| **TLS** | 传输层安全协议，HTTPS 的底座 |
| **X.509** | 证书的标准格式 |
| **CA** | Certificate Authority，签发证书的机构 |
| **Root CA** | 自签名、预装在信任库的根证书 |
| **Intermediate CA** | 由 Root 签发、用来签 leaf 的中间 CA |
| **Leaf** | 服务器/客户端实际使用的证书 |
| **SAN** | Subject Alternative Name，证书里的域名列表 |
| **CN** | Common Name，老字段；现代客户端用 SAN |
| **CSR** | Certificate Signing Request，证书签名请求 |
| **PEM** | Base64 文本格式的证书/私钥 |
| **DER** | 二进制格式的证书 |
| **Trust Store** | 客户端信任的根证书集合 |
| **ACME** | 自动证书管理协议，RFC 8555 |
| **Directory** | ACME 服务器的端点目录 |
| **Account Key** | ACME 账号私钥 |
| **Order** | 一次 ACME 订单 |
| **Authorization** | 对某个域名的授权 |
| **Challenge** | 某个验证任务（HTTP-01 / DNS-01 / TLS-ALPN-01） |
| **keyAuthorization** | `token + "." + 账号公钥 thumbprint` |
| **DNS-01** | 在 `_acme-challenge.<domain>` 放 TXT 的验证方式 |
| **TXT** | DNS 文本记录 |
| **CNAME** | DNS 别名 |
| **NS** | 把一个 DNS 区委派给指定服务器 |
| **TTL** | DNS 缓存时间 |
| **acme-dns** | 只提供 TXT 写入 API 的小型权威 DNS |
| **wildcard** | `*.example.com` 形式的证书 |
| **renewalTime** | 计划续期时间 |
| **revision** | 成功签发的版本号 |
| **rotationPolicy** | 续期时是否轮换私钥 |
| **webhook** | Kubernetes 准入 webhook |
| **cainjector** | 把 CA 注入 webhook 配置的组件 |
| **caBundle** | webhook 配置里信任的 CA 证书 |

---

## 15. 自测 10 问

<details>
<summary>1. 证书里的公钥和私钥分别用来做什么？</summary>

公钥放在证书里，用来验签/加密；私钥留在服务器，用来签名/解密。TLS 握手时服务器用私钥签 `CertificateVerify`，客户端用证书公钥验证，证明服务器持有私钥。
</details>

<details>
<summary>2. 为什么浏览器有时报“证书链不完整”？</summary>

服务器只发了 leaf，没有发 intermediate。客户端无法从 leaf 走到本地信任的 root。解决：把 intermediate 一并放进 `tls.crt`。
</details>

<details>
<summary>3. `*.example.com` 能匹配 `a.b.example.com` 吗？</summary>

不能。wildcard 只匹配一级子域；`a.b.example.com` 需要 `*.b.example.com` 或明确的 SAN。
</details>

<details>
<summary>4. 为什么 wildcard 只能用 DNS-01？</summary>

HTTP-01 / TLS-ALPN-01 只能证明某个具体主机名的控制权；wildcard 要证明整个一级子域，只有 DNS 能表达。
</details>

<details>
<summary>5. DNS-01 的 TXT 值是怎么算出来的？</summary>

`keyAuthorization = token + "." + base64url(SHA256(账号公钥 JWK thumbprint))`；TXT 值 = `base64url(SHA256(keyAuthorization))`。
</details>

<details>
<summary>6. 自检通过是否等于 Let's Encrypt 能查到？</summary>

不等于。自检用 controller 指定的递归 DNS，LE 用他自己的验证网络；出口、缓存、解析器都可能不同。两边都通才算成功。
</details>

<details>
<summary>7. `renewalTime` 过了但没续上，它会自动变成“下次重试时间”吗？</summary>

不会。它停留在上次签发时算出的值；失败重试看 `lastFailureTime` / `failedIssuanceAttempts` 和 controller 日志。
</details>

<details>
<summary>8. `revision` 不涨说明什么？</summary>

没有新的成功签发。可能卡在 CR / Order / Challenge / solver，也可能证书还没写入 Secret。
</details>

<details>
<summary>9. 为什么 `ClusterIssuer` 引用的 Secret 必须在 `cert-manager` 命名空间？</summary>

因为 controller 的 `--cluster-resource-namespace` 指向 `cert-manager`；ClusterIssuer 是集群级的，没有自己的 namespace，只能去这个固定 namespace 找 Secret。
</details>

<details>
<summary>10. webhook 证书过期会影响业务证书续期吗？</summary>

会间接影响：webhook 挂了，Certificate/CertificateRequest 等资源的 CREATE/UPDATE 可能失败，controller 就无法推进签发。但它和 Let's Encrypt 的业务证书是两条独立的信任链。
</details>

---

## 参考

| 编号 | 来源 | 用途 |
| --- | --- | --- |
| O1 | [cert-manager v1.10 ACMEDNS](https://cert-manager.io/v1.10-docs/configuration/acme/dns01/acme-dns/) | 预注册、Secret、TXT 并发限制 |
| O2 | [cert-manager v1.10 Certificate](https://cert-manager.io/v1.10-docs/usage/certificate/) | 字段、默认值、续期 |
| O3 | [cert-manager v1.10 DNS01](https://cert-manager.io/v1.10-docs/configuration/acme/dns01/) | 递归 DNS、CNAME Follow |
| O4 | [cert-manager v1.10 Orders and Challenges](https://cert-manager.io/v1.10-docs/concepts/acme-orders-challenges/) | 状态机 |
| O5 | [cert-manager v1.10 Webhook](https://cert-manager.io/v1.10-docs/concepts/webhook/) | 内部 TLS |
| O6 | [cert-manager v1.10 CA Injector](https://cert-manager.io/v1.10-docs/concepts/ca-injector/) | caBundle 注入 |
| O7 | [Let's Encrypt Challenge Types](https://letsencrypt.org/docs/challenge-types/) | 三种验证方式 |
| O8 | [Let's Encrypt Rate Limits](https://letsencrypt.org/docs/rate-limits/) | 限流 |
| O9 | [RFC 8555 (ACME)](https://datatracker.ietf.org/doc/html/rfc8555) | 协议 |
| O10 | [RFC 5280 (X.509)](https://datatracker.ietf.org/doc/html/rfc5280) | 证书结构 |
| O11 | [acme-dns](https://github.com/joohoi/acme-dns) | 注册/更新模型 |

> 本文把“通用机制”和“本集群现场”分开标注；涉及现场数字时，以 [`sg10-cert-manager-overview.html`](sg10-cert-manager-overview.html) 和 [`cert-manager-resource-map.md`](cert-manager-resource-map.md) 为准。
