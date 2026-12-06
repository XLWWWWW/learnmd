# 零基础版：从“浏览器输入网址”到 cert-manager 自动续期

> **写给谁**：第一次系统接触 TLS、证书、ACME、DNS-01 的人。不要求先懂 DNS、加密或 Kubernetes。
> **怎么读**：每节先打比方，再给一个具体例子，最后落回本集群。遇到不懂的词，先看本节末尾的“术语注解”。
> **协议看着复杂？** 先看文末的 [附录 A：协议速查卡](#附录-a协议速查卡只记-5-件事)，它把整套东西压成 5 张表。
> **想看完整流程？** 直接跳到 [附录 B：完整走查](#附录-b完整走查给-mvndvshopeio-申请一张证书)，从“证书过期”一路走到“LE 签发、写 Secret”。
> **配套**：
>
> - 系统版：[`tls-acme-from-scratch.md`](tls-acme-from-scratch.md)（更严谨，适合查漏补缺）
> - 现场版：[`cert-manager-resource-map.md`](cert-manager-resource-map.md)（本集群资源）
> - 排障版：[`cert-manager-ops-runbook.md`](cert-manager-ops-runbook.md)（为什么没续上）
>
> **标记约定**：**[比方]** 是帮助理解的类比，不完全等价于协议；**[例子]** 是具体数据；**[本集群]** 是现场情况；**[注意]** 是容易错的地方。

---

## 目录

- [0. 先看一个动作：输入网址后发生了什么](#0-先看一个动作输入网址后发生了什么)
- [1. DNS：把名字变成地址](#1-dns把名字变成地址)
- [2. 加密：为什么需要两把钥匙](#2-加密为什么需要两把钥匙)
- [3. 证书：一张带签名的身份证](#3-证书一张带签名的身份证)
- [4. CA：谁有资格签发](#4-ca谁有资格签发)
- [5. ACME：自动办证协议](#5-acme自动办证协议)
- [6. DNS-01：在域名下留一张纸条](#6-dns-01在域名下留一张纸条)
- [7. acme-dns：只保管纸条的信箱](#7-acme-dns只保管纸条的信箱)
- [8. cert-manager：把流程自动化](#8-cert-manager把流程自动化)
- [9. 把整条链串起来](#9-把整条链串起来)
- [10. 术语表与自测](#10-术语表与自测)
- [附录 A：协议速查卡：只记 5 件事](#附录-a协议速查卡只记-5-件事)
- [附录 B：完整走查：给 mvn.dv.shopee.io 申请一张证书](#附录-b完整走查给-mvndvshopeio-申请一张证书)

---

## 0. 先看一个动作：输入网址后发生了什么

你在浏览器输入：

```text
https://mvn.dv.shopee.io
```

浏览器要做四件事：

```mermaid
sequenceDiagram
    participant B as 浏览器
    participant DNS as DNS 服务器
    participant S as 网站服务器
    B->>DNS: mvn.dv.shopee.io 的 IP 是多少？
    DNS-->>B: 1.2.3.4
    B->>S: 建立 TCP 连接（到 1.2.3.4:443）
    B->>S: TLS 握手（出示/验证证书）
    B->>S: HTTP 请求 GET /
    S-->>B: HTTP 响应
```

| 步骤 | 在干什么 | 谁负责 | 和 cert-manager 的关系 |
| --- | --- | --- | --- |
| ① DNS | 把域名翻译成 IP | DNS 系统 | **不负责**，但 ACME 要用 DNS 验证 |
| ② TCP | 和 IP 的 443 端口建立连接 | 网络/负载均衡 | 不负责 |
| ③ TLS | 协商密钥、验证证书 | 浏览器 + 服务器 | **证书由 cert-manager 管** |
| ④ HTTP | 发请求、收响应 | 应用 | 不负责 |

所以先记住一句话：

> **cert-manager 只负责“证书”这一件事。DNS 解析、TCP 连接、HTTP 业务、域名续费，都不归它管。**

### 0.1 四个最基础的名词

| 名词 | 大白话 | 例子 |
| --- | --- | --- |
| **域名** | 网站的名字 | `mvn.dv.shopee.io` |
| **IP** | 服务器在网络里的门牌号 | `10.188.64.75` |
| **端口** | 服务器上某个服务的“窗口号” | HTTPS 默认 `443` |
| **协议** | 双方约定的说话方式 | HTTPS = HTTP + TLS |

### 0.2 本集群的对应关系

```text
浏览器
  → 公网 DNS（把 mvn.dv.shopee.io 解析到某个入口 IP）
  → NLB / Traefik（443）
  → Kubernetes Service
  → 业务 Pod
```

cert-manager 在另一条线上工作：

```text
cert-manager → 向 Let's Encrypt 申请证书
             → 用 DNS-01 证明“我们控制这个域名”
             → 把证书写进 Kubernetes Secret
             → Traefik 读取 Secret，对外提供 HTTPS
```

**[注意]** 这两条线只在“TLS Secret”这里交汇；DNS 解析失败不等于证书有问题，证书过期也不等于 DNS 有问题。

---

## 1. DNS：把名字变成地址

### 1.1 先打个比方

**[比方]** DNS 就像通讯录：

- 你记得的是“张三”，不是“138xxxx”；
- 你查通讯录，把“张三”换成电话号码；
- DNS 把 `mvn.dv.shopee.io` 换成 IP 地址。

### 1.2 域名是一棵树

```text
.                        根
└── io                   顶级域（TLD）
    └── shopee.io        公司域
        └── dv.shopee.io 子域
            └── mvn.dv.shopee.io  主机名
```

越往右越“大”，越往左越“具体”。`mvn` 是主机名，`dv.shopee.io` 是它所属的域。

**[注意]** “域”和“zone”不完全一样。zone 是**管理边界**：一个团队可能只管理 `dv.shopee.io` 这个 zone，也可能把 `auth.dv.shopee.io` 单独委派出去。后面 acme-dns 就利用了“单独委派一小段”。

### 1.3 两种 DNS 服务器

| 类型 | 作用 | 类比 |
| --- | --- | --- |
| **递归解析器**（recursive resolver） | 替你去问一圈，把最终答案带回来 | 帮你跑腿查通讯录的人 |
| **权威服务器**（authoritative） | 保存某个 zone 的真实记录，是“最终答案” | 派出所户籍科 |

你电脑/浏览器通常只配置递归解析器（例如 `8.8.8.8`、`1.1.1.1`、公司 DNS）。递归解析器会从根开始，一层层问：

```text
问根：.io 谁管？
问 io：shopee.io 谁管？
问 shopee.io：mvn.dv.shopee.io 的 A 记录是什么？
```

### 1.4 常见 DNS 记录

| 记录类型 | 作用 | 例子 |
| --- | --- | --- |
| **A** | 域名 → IPv4 地址 | `mvn.dv.shopee.io → 1.2.3.4` |
| **AAAA** | 域名 → IPv6 地址 | `mvn... → 2001:db8::1` |
| **CNAME** | 别名：这个名字等同于另一个名字 | `_acme-challenge... → 5b5cad94....auth...` |
| **NS** | 把某个子域委派给哪台 DNS 服务器 | `auth.dv.shopee.io NS 61u68o70...` |
| **TXT** | 一段文本，随便放什么 | `_acme-challenge... TXT "abc123"` |
| **SOA** | 这个 zone 的“管理员信息” | 序列号、刷新时间等 |
| **MX** | 邮件服务器 | 和本文无关 |

**CNAME 和 NS 的区别（非常重要）：**

- **CNAME**：这个名字是另一个名字的**别名**。查询会“跟过去”。
- **NS**：这个子域的**管理权**交给了另一台服务器。查询会“去问那台服务器”。

acme-dns 同时用了这两种：

```text
_acme-challenge.mvn.dv.shopee.io  CNAME  5b5cad94-....auth.dv.shopee.io
auth.dv.shopee.io                 NS     61u68o70.nlb...
```

第一行说“去那个名字找答案”；第二行说“`auth` 这个子域由那台 NLB 后面的 DNS 负责”。

### 1.5 一个真实的查询例子

```bash
dig +short A mvn.dv.shopee.io
# 1.2.3.4

dig +short CNAME _acme-challenge.mvn.dv.shopee.io
# 5b5cad94-a317-4747-bf7f-10ff05c23466.auth.dv.shopee.io.

dig +short TXT _acme-challenge.mvn.dv.shopee.io
# "某个 base64url 字符串"

dig +short NS auth.dv.shopee.io
# 61u68o70.nlb.sgw.shopeemobile.com.
```

如果查不到，`dig` 会返回：

- **NXDOMAIN**：这个名字不存在；
- **SERVFAIL**：服务器处理失败（可能委派坏了、权威不可达）；
- **超时**：网络不通/服务器不回。

### 1.6 TTL 和缓存

每条记录都有 **TTL（Time To Live）**，单位秒。递归解析器会缓存：

- 查到了，缓存 TTL 秒；
- 查不到（NXDOMAIN），也会“负缓存”一段时间；
- 所以改完 DNS，不是立刻全世界生效，要等 TTL 过期。

**[注意]** ACME 验证时，CA 可能从多个递归解析器查；一个地方缓存了旧的 NXDOMAIN，就可能失败。所以 DNS-01 要留传播时间。

### 1.7 公网 DNS 和集群 DNS 是两套

| 系统 | 作用 | 谁在用 |
| --- | --- | --- |
| **公网 DNS**（`shopee.io` 的权威、8.8.8.8 等） | 解析公网域名 | 浏览器、Let's  Encrypt |
| **集群 DNS**（kube-system CoreDNS / NodeLocal） | 解析 `*.svc.cluster.local` | Pod 里的应用 |
| **acmedns-coredns** | 专门回答 `dv.shopee.io` 的 ACME 查询 | 公网验证器（如果委派对了） |

**[注意]** 在 Pod 里 `dig` 通，不等于 Let's Encrypt 能查到；LE 在公网，用的是公网 DNS。

### 1.8 本集群的 DNS 链

```text
Let's Encrypt / 自检
  → 公网递归 DNS
  → 父域（shopee.io）的 CNAME / NS 委派
  → NLB
  → Traefik 的 dns entryPoint（5353/UDP）
  → acmedns-coredns（53）
  → acme-dns（5353）
  → PostgreSQL
```

现场的问题是：**公网父域这一步就没有把查询送到 NLB**。所以后面的 Traefik、CoreDNS、acme-dns 再正常，也没人访问到。

### 1.9 常见误解

| 误解 | 实际 |
| --- | --- |
| “域名能打开，DNS 就没问题” | 业务 A 记录和 `_acme-challenge` TXT 是两条记录，可能一条有一条没有 |
| “Pod 里 dig 能查到，LE 就能查到” | LE 用公网 DNS，视角不同 |
| “CNAME 配了就行” | CNAME 的目标还要能解析，NS 委派还要对 |
| “改完 DNS 立刻生效” | 有 TTL 和缓存，可能要等 |

### 1.10 小练习

1. `mvn.dv.shopee.io` 和 `dv.shopee.io` 哪个是“主机名”，哪个是“域”？
2. CNAME 和 NS 都是“指向别处”，它们分别把什么“指过去”？
3. 为什么 `_acme-challenge` 用 TXT，而不是 A？

<details>
<summary>参考答案</summary>

1. `mvn.dv.shopee.io` 是主机名；`dv.shopee.io` 是它所属的域。
2. CNAME 把“这个名字的查询”指到另一个名字；NS 把“这个子域的管理权”指到另一台 DNS 服务器。
3. TXT 可以放任意文本，ACME 要在里面放验证值；A 只能放 IP，表达不了这个值。
</details>

---

## 2. 加密：为什么需要两把钥匙

### 2.1 先打个比方

**[比方]** 一把挂锁和一把钥匙：

- 你把**打开的挂锁**寄给别人，别人把东西锁进盒子，只有你有钥匙能打开；
- 这解决“别人能安全发东西给你”，但解决不了“别人怎么确认盒子是你寄的”。

数字签名解决后者：

- 你用**私钥**在文件上“盖章”；
- 别人用**公钥**验证这个章是不是你盖的；
- 私钥只有你有，所以别人伪造不了。

### 2.2 对称加密 vs 非对称加密

| 类型 | 用几把钥匙 | 速度 | 典型算法 | 用途 |
| --- | --- | --- | --- | --- |
| **对称加密** | 同一把 | 快 | AES、ChaCha20 | 加密大量数据 |
| **非对称加密** | 公钥/私钥一对 | 慢 | RSA、ECDSA | 密钥交换、签名、证书 |

TLS 的做法是“两者结合”：

1. 用非对称算法（ECDHE）协商出一个**临时对称密钥**；
2. 之后用对称密钥加密 HTTP 数据；
3. 证书用于**认证服务器**，不直接加密业务数据。

**[注意]** 证书里只有公钥，没有私钥。证书是公开的，私钥永远在服务器/Secret 里。

### 2.3 签名和验签

```text
签名：签名值 = Sign(私钥, 内容)
验签：Verify(公钥, 内容, 签名值) → 真 / 假
```

TLS 握手里：

- 服务器用私钥对握手内容签名（`CertificateVerify`）；
- 浏览器用证书里的公钥验签；
- 验证通过 = “对端真的持有这张证书对应的私钥”。

### 2.4 哈希：指纹

**[比方]** 哈希像“指纹”：

- 同样的内容，指纹相同；
- 内容改一个字，指纹完全变；
- 从指纹反推内容几乎不可能。

常见哈希：SHA-256。证书、ACME、文件校验都用它。

```bash
echo -n "hello" | shasum -a 256
# 2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824
```

### 2.5 Base64：编码，不是加密

**[比方]** Base64 像“把二进制翻译成字母表里的字符”，方便在文本里传输。

- 它**不是加密**，任何人都能解码；
- 它**不是哈希**，可以还原；
- URL 安全的 Base64 会把 `+` `/` 换成 `-` `_`，去掉 `=`。

ACME 的 TXT 值就是 `base64url(SHA256(...))`：先哈希，再 Base64URL 编码。

```bash
echo -n "hello" | openssl dgst -sha256 -binary | openssl base64 -A
# LPJNul+wow4m6DsqxbninhsWHlwfp0JecwQzYpOLmCQ=
```

### 2.6 本集群里的“两把钥匙”

| 钥匙 | 存在哪 | 用途 |
| --- | --- | --- |
| **ACME 账号私钥** | Secret `letsencrypt-issuer-account-key` | 和 Let's Encrypt 交互，证明“我是这个账号” |
| **网站 TLS 私钥** | Secret `reposilite-tls` 的 `tls.key` | HTTPS 握手，证明“我是这个网站” |
| **acme-dns 密码** | Secret `acme-dns` 的 `acmedns.json` | 调 acme-dns `/update`，写 TXT |

**[注意]** 这三把不是同一把。换 ACME 账号不会换网站证书私钥；换网站私钥也不影响 ACME 账号。

### 2.7 常见误解

| 误解 | 实际 |
| --- | --- |
| “证书能加密数据” | 证书用于认证和协商；业务数据用对称密钥加密 |
| “Base64 是加密” | 只是编码，能解码 |
| “哈希可以还原” | 不能；哈希是单向的 |
| “私钥可以放在镜像里” | 绝对不行；镜像/ Git / 日志都会泄露 |

### 2.8 小练习

1. 为什么 TLS 不直接用非对称加密传所有数据？
2. 证书里有没有私钥？
3. `base64url(SHA256(x))` 先做哪一步？

<details>
<summary>参考答案</summary>

1. 非对称加密太慢；TLS 只用它协商/认证，业务数据用对称密钥。
2. 没有。证书里只有公钥和签名。
3. 先 SHA-256 哈希，再 Base64URL 编码。
</details>

---

## 3. 证书：一张带签名的身份证

### 3.1 先打个比方

**[比方]** 证书像身份证：

- 上面有你的名字（域名）、照片（公钥）、有效期；
- 由公安机关（CA）盖章；
- 别人看到盖章，就相信“这个公钥确实属于这个域名”。

但身份证只能证明“身份”，不能证明“你是好人”。证书也一样。

### 3.2 证书里到底有什么

一张 X.509 证书，最重要的字段：

| 字段 | 大白话 | 例子 |
| --- | --- | --- |
| **Subject** | 这张证书是谁的 | `CN=mvn.dv.shopee.io` |
| **Issuer** | 谁签的 | `Let's Encrypt R3` |
| **Validity** | 有效期 | 2025-07-28 ~ 2025-10-26 |
| **Public Key** | 公钥 | RSA/ECDSA 公钥 |
| **SAN** | 这张证书对哪些名字有效 | `mvn.dv.shopee.io` |
| **Signature** | CA 的签名 | 用 CA 私钥签的 |

**[注意]** 现代浏览器看的是 **SAN**，不是 **CN**。CN 是历史字段，只在没有 SAN 的老证书里兜底。

### 3.3 SAN 和 wildcard

**SAN**（Subject Alternative Name）就是“这张证书覆盖的域名列表”。

| SAN 写法 | 能匹配 | 不能匹配 |
| --- | --- | --- |
| `mvn.dv.shopee.io` | `mvn.dv.shopee.io` | 其他名字 |
| `*.coder.dv.shopee.io` | `a.coder.dv.shopee.io` | `coder.dv.shopee.io`、`a.b.coder.dv.shopee.io` |
| `coder.dv.shopee.io` + `*.coder.dv.shopee.io` | 基础域 + 一级子域 | 多级子域 |

**[比方]** `*.example.com` 的 `*` 只匹配“一层”，像“一个房间号”，不能匹配“房间号.楼层号”。

**[本集群]** `coder`、`mattermost`、`proxy` 都同时写了基础域名和 wildcard，所以一张证书覆盖两个名字。

### 3.4 证书链：leaf → intermediate → root

```mermaid
flowchart BT
    R["Root CA<br/>根证书，预装在系统/浏览器"] --> I["Intermediate CA<br/>中间证书"]
    I --> L["Leaf<br/>mvn.dv.shopee.io"]
```

- **Leaf**：网站实际使用的那张证书；
- **Intermediate**：中间 CA，由 root 签，用来签 leaf；
- **Root**：根 CA，自签名，预装在客户端信任库。

服务器在 TLS 握手时应该发送 **leaf + intermediate**；root 由客户端自己找。少发 intermediate，客户端就可能报“证书链不完整”。

**[比方]** 像三级证明：

- root = 国家公安部；
- intermediate = 省公安厅；
- leaf = 你的身份证；
- 对方要能一路验证到“公安部”，才信你的身份证。

### 3.5 PEM 是什么

PEM 就是 Base64 文本，头尾有标记：

```text
-----BEGIN CERTIFICATE-----
MIIF...（很多行 Base64）
-----END CERTIFICATE-----
```

Kubernetes Secret 里的 `tls.crt`、`tls.key` 都是 PEM。

- `tls.crt`：证书（可能包含 leaf + intermediate）；
- `tls.key`：私钥；
- 有时还有 `ca.crt`：CA 链。

### 3.6 CSR：申请表

**CSR**（Certificate Signing Request）就是你向 CA 提交的“申请表”：

- 我的公钥；
- 我要签哪些域名（SAN）；
- 我用私钥签了名，证明“我持有对应私钥”。

CSR 里**没有私钥**。CA 收到后：

1. 验证你控制这些域名（ACME challenge）；
2. 用 CA 私钥签一张证书；
3. 把证书链返回给你。

**[比方]** 办护照：

- 申请表 = CSR；
- 照片/指纹 = 公钥；
- 出入境管理局 = CA；
- 护照 = 证书。

### 3.7 一个证书的例子

```bash
openssl s_client -connect mvn.dv.shopee.io:443 \
  -servername mvn.dv.shopee.io </dev/null 2>/dev/null \
  | openssl x509 -noout -subject -issuer -dates -ext subjectAltName
```

可能输出：

```text
subject=CN = mvn.dv.shopee.io
issuer=C = US, O = Let's Encrypt, CN = R3
notBefore=Jul 28 19:12:57 2025 GMT
notAfter=Oct 26 19:12:56 2025 GMT
X509v3 Subject Alternative Name:
    DNS:mvn.dv.shopee.io
```

读法：

- `subject`：证书是谁的；
- `issuer`：谁签的；
- `notBefore/notAfter`：有效期；
- `SAN`：覆盖的域名。

**[本集群]** 这张证书在 2025-10-26 过期；现在入口返回的还是它，所以浏览器会报过期。

### 3.8 常见误解

| 误解 | 实际 |
| --- | --- |
| “CN 写对就行” | 现代客户端看 SAN |
| “证书里包含私钥” | 不包含；私钥单独存 |
| “wildcard 能匹配多级” | 只匹配一级 |
| “有证书就安全” | 只证明身份，不证明应用安全 |

### 3.9 小练习

1. `*.a.example.com` 能匹配 `x.y.a.example.com` 吗？
2. 服务器应该发送哪些证书？
3. CSR 里有私钥吗？

<details>
<summary>参考答案</summary>

1. 不能，只匹配一级。
2. leaf + intermediate；root 由客户端信任库提供。
3. 没有。CSR 只有公钥、域名和申请者的签名。
</details>

---

## 4. CA：谁有资格签发

### 4.1 先打个比方

**[比方]** CA 像发证机关：

- 根 CA = 国家级机构，预装在系统里；
- 中间 CA = 省级机构，由国家级授权；
- leaf 证书 = 你手里的证件，由省级签发。

客户端只信任“预装在系统里的根”。中间 CA 和 leaf 要能一路链到根。

### 4.2 信任库

操作系统/浏览器/语言运行时都有一份“信任的根证书列表”：

- macOS：Keychain；
- Windows：Certificate Store；
- Linux：`/etc/ssl/certs`；
- Java：`cacerts`；
- 容器：基础镜像里的 `ca-certificates`。

**私有 CA / 自签名证书**不在这个列表里，除非你手动导入。这就是为什么内网服务用私有 CA 时，客户端要装 CA。

### 4.3 公有 CA、私有 CA、自签名

| 类型 | 谁签 | 谁信 | 用在哪 |
| --- | --- | --- | --- |
| 公有 CA | Let's Encrypt、DigiCert 等 | 默认信任 | 公网网站 |
| 私有 CA | 公司内部 CA | 装了这个 CA 的客户端 | 内网、mTLS |
| 自签名 | 自己签自己 | 手动信任的客户端 | 测试 |
| ACME + 公有 CA | Let's Encrypt | 默认信任 | 公网 + 自动续期 |

### 4.4 DV / OV / EV

这三个是“验证等级”，不是“信任等级”：

- **DV**：只验证你控制域名（Let's Encrypt 是 DV）；
- **OV**：还验证公司身份；
- **EV**：更严格，以前浏览器地址栏会变绿，现在差异不大。

对本集群来说，只需要 DV：证明 `dv.shopee.io` 的控制权即可。

### 4.5 Let's Encrypt 是什么

- 一个免费的公有 CA；
- 用 **ACME** 协议自动化签发；
- 证书默认 **90 天**；
- 有 **staging**（测试，证书不被信任）和 **production**（正式）；
- 有速率限制，失败太多会被限流。

**[比方]** Let's Encrypt 像“自动办证机”：你按它的流程证明域名是你的，它就给你签一张 90 天的证书；到期前你可以再走一遍。

### 4.6 为什么是 90 天

| 有效期 | 好处 | 坏处 |
| --- | --- | --- |
| 很长（1 年） | 少续期 | 私钥泄露/配置错误的暴露窗口大 |
| 很短（90 天） | 暴露窗口小，强制自动化 | 必须可靠地自动续期 |

90 天 + 提前 30 天续期，是“安全”和“可运维”的折中。

### 4.7 证书链验证过程

以 `https://mvn.dv.shopee.io` 为例：

1. 服务器发 leaf + intermediate；
2. 浏览器用 intermediate 的公钥验证 leaf 签名；
3. 用 root 的公钥验证 intermediate 签名；
4. root 在信任库 → 链成立；
5. leaf 的 SAN 包含 `mvn.dv.shopee.io`；
6. 当前时间在有效期内；
7. EKU 允许 serverAuth；
8. 没被吊销。

任何一步失败，浏览器就报错。

### 4.8 常见错误码

| 错误 | 常见原因 |
| --- | --- |
| `ERR_CERT_AUTHORITY_INVALID` | 自签名/私有 CA/链不全 |
| `ERR_CERT_COMMON_NAME_INVALID` | SAN 不含域名/wildcard 层级不对 |
| `ERR_CERT_DATE_INVALID` | 过期/未生效/时钟错 |
| `ERR_CERT_REVOKED` | 被吊销 |
| `TRAEFIK DEFAULT CERT` | 入口没匹配到业务证书，返回默认证书 |

### 4.9 本集群的 CA

| Issuer | 用途 | ACME 服务器 |
| --- | --- | --- |
| `letsencrypt` | 生产证书 | `acme-v02.api.letsencrypt.org` |
| `letsencrypt-staging` | 测试证书 | `acme-staging-v02...` |

两个 Issuer 各自有 ACME 账号 Secret，但共用同一个 acme-dns solver。

### 4.10 常见误解

| 误解 | 实际 |
| --- | --- |
| “Let's Encrypt 签的就一定被信任” | 还要看链、有效期、域名 |
| “私有 CA 的证书浏览器也认” | 不认，除非导入 CA |
| “证书过期只是浏览器警告” | 很多客户端会直接拒绝连接 |
| “域名注册过期和证书过期是一回事” | 两码事 |

### 4.11 小练习

1. root、intermediate、leaf 谁签谁？
2. 为什么私有 CA 的证书需要客户端导入？
3. staging 证书能用在生产吗？

<details>
<summary>参考答案</summary>

1. root 自签名；root 签 intermediate；intermediate 签 leaf。
2. 因为私有 CA 不在默认信任库里。
3. 不能，客户端不信任 staging 的根。
</details>

---

## 5. ACME：自动办证协议

### 5.1 先打个比方

**[比方]** 办护照：

1. 你先在出入境系统里注册一个账号；
2. 填申请表（要办什么、给谁办）；
3. 证明“你是你”（按指纹/拍照）；
4. 审核通过；
5. 领护照。

ACME 就是“自动办 TLS 证书”的流程：

1. 注册 ACME 账号；
2. 下单（Order）；
3. 证明域名控制权（Challenge）；
4. 审核通过（Authorization valid）；
5. 提交 CSR，领证书。

### 5.2 三个角色

| 角色 | 是谁 | 干什么 |
| --- | --- | --- |
| **ACME 客户端** | cert-manager / certbot | 发起请求、写验证记录、下载证书 |
| **ACME 服务器** | Let's Encrypt | 发订单、验证、签发 |
| **域名系统** | 公网 DNS | 让 CA 能查到验证记录 |

### 5.3 两把不同的钥匙

| 钥匙 | 作用 | 存在哪 |
| --- | --- | --- |
| **ACME 账号私钥** | 证明“我是这个 ACME 账号” | issuer 的 `privateKeySecretRef` |
| **网站证书私钥** | HTTPS 握手时证明“我是这个网站” | Certificate 的 `secretName` |

**[注意]** 这是两把完全不同的钥匙。ACME 账号私钥丢了，要重新注册账号；网站私钥丢了，要重新签发证书。

### 5.4 ACME 服务器有一个“目录”

客户端先访问一个固定 URL：

```text
https://acme-v02.api.letsencrypt.org/directory
```

它返回一组“接口地址”：

| 接口 | 作用 |
| --- | --- |
| `newNonce` | 拿一个一次性随机数 |
| `newAccount` | 注册/查找账号 |
| `newOrder` | 创建订单 |
| `revokeCert` | 吊销证书 |
| `keyChange` | 换账号密钥 |

**[比方]** 像政务网站的“办事大厅”，先看目录，知道每个窗口在哪。

### 5.5 一次订单的流程

```mermaid
sequenceDiagram
    participant CM as cert-manager
    participant LE as Let's Encrypt
    participant DNS as 公网 DNS
    CM->>LE: 我要给 mvn.dv.shopee.io 签证书
    LE-->>CM: 订单 pending + 一个挑战（token）
    CM->>DNS: 写 _acme-challenge.mvn... TXT
    CM->>LE: 我准备好了，你来验证
    LE->>DNS: 从公网查 TXT
    DNS-->>LE: 返回 TXT
    LE-->>CM: 验证通过
    CM->>LE: 提交 CSR
    LE-->>CM: 证书
```

用“办证”的话说：

| ACME 对象 | 办证类比 |
| --- | --- |
| **Order** | 一份申请单 |
| **Authorization** | 对某个域名的审核 |
| **Challenge** | 审核方式（比如“去门口留纸条”） |
| **Finalize** | 审核通过后提交照片/制证 |
| **Certificate** | 办好的证 |

### 5.6 状态机

| 对象 | 状态 | 大白话 |
| --- | --- | --- |
| Order | `pending` | 还有审核没完成 |
| Order | `ready` | 审核都过了，可以提交 CSR |
| Order | `processing` | 已提交，CA 正在制证 |
| Order | `valid` | 证书好了 |
| Order | `invalid` | 失败，要重新下单 |
| Authorization | `pending` / `valid` / `invalid` | 某个域名的审核状态 |
| Challenge | `pending` / `processing` / `valid` / `invalid` | 某个验证任务的状态 |

### 5.7 nonce、JWS 和 keyAuthorization

这三个词看起来很吓人，其实各干一件事：

**nonce**：

- 一次性随机数；
- 每个请求带一个新的；
- 防止别人把旧请求重放。

**[比方]** 像银行 U 盾的动态码，一次一换。

**JWS**：

- 把请求内容用账号私钥签个名；
- 服务器用账号公钥验签；
- 证明“这个请求真的是账号持有人发的”。

**keyAuthorization**：

```text
keyAuthorization = token + "." + 账号公钥的指纹
```

它是“这次挑战的暗号”。DNS-01 不直接放 keyAuthorization，而是放它的 SHA-256：

```text
TXT 值 = base64url(SHA256(keyAuthorization))
```

**[比方]** 门卫要你说暗号；你怕别人听到，就把暗号先“加密”成一个固定长度的指纹，写在纸条上。门卫用同样的方法算一遍，对上了就放行。

### 5.8 一个具体的例子

假设：

```text
域名：mvn.dv.shopee.io
token：abc123
账号公钥指纹：XYZ
```

那么：

```text
keyAuthorization = "abc123.XYZ"
TXT 值 = base64url(SHA256("abc123.XYZ"))
```

最终 DNS 里应该有：

```text
_acme-challenge.mvn.dv.shopee.io. 30 IN TXT "某个 base64url 字符串"
```

CA 查到这条 TXT 后，会自己算一遍：

1. 拿 token 和你的账号公钥指纹拼成 keyAuthorization；
2. 算 SHA-256 + Base64URL；
3. 和 DNS 里的 TXT 比较；
4. 一样 → 验证通过。

**[注意]** 所以 TXT 值不是随便写的；它和 token、账号公钥绑定。换账号后，旧 TXT 就对不上了。

### 5.9 本集群的 ACME 对象

| 对象 | 数量 | 说明 |
| --- | ---: | --- |
| CertificateRequest | 88 | 历史 + 当前 7 个 pending |
| Order | 88 | 81 个历史 valid，7 个当前 pending |
| Challenge | 10 | 2 个有 status，8 个没有 |

**为什么有 88 个？** 每次续期都会新建一轮；历史对象不一定马上删。**不要拿“历史 81 个 valid”证明现在有有效证书。**

### 5.10 常见 ACME 错误

| 错误 | 大白话 | 先查 |
| --- | --- | --- |
| `badNonce` | 动态码过期/重复 | 通常自动重试 |
| `malformed` | 请求格式不对 | 客户端版本/字段 |
| `unauthorized` | 账号/权限不对 | 账号 Secret |
| `orderNotReady` | 还没审核完就提交 | authorization 是否 valid |
| `rateLimited` | 请求太多，被限流 | 停止重试，换 staging |
| `accountDoesNotExist` | 账号不存在 | 账号 Secret |
| `timeout` | 到 LE 的网络不通 | 出口网络/代理 |

### 5.11 常见误解

| 误解 | 实际 |
| --- | --- |
| “ACME 就是 Let's Encrypt” | ACME 是协议，Let's Encrypt 是其中一个 CA |
| “ACME 账号私钥就是证书私钥” | 两把不同的钥匙 |
| “TXT 值随便填” | 必须由 token + 账号公钥算出 |
| “订单创建成功就等于证书签发” | 还要过验证、finalize、下载 |

### 5.12 小练习

1. Order、Authorization、Challenge 三者是什么关系？
2. 为什么换 ACME 账号后，旧 challenge 的 TXT 会失效？
3. `pending` 和 `invalid` 有什么区别？

<details>
<summary>参考答案</summary>

1. 一个 Order 包含多个 Authorization（每个域名一个），每个 Authorization 通过一个 Challenge 完成验证。
2. TXT 值由 token + 账号公钥指纹算出；换账号后指纹变了。
3. `pending` 是还没完成；`invalid` 是已经失败。
</details>

---

## 6. DNS-01：在域名下留一张纸条

### 6.1 先打个比方

**[比方]** 门卫要确认你住在这栋楼：

- 你说：“我在门口留了一张纸条，上面写着暗号。”
- 门卫去看纸条，暗号对得上，就相信你住这里。

DNS-01 就是：

- 你在 `_acme-challenge.<域名>` 放一条 TXT；
- CA 从公网查这条 TXT；
- 对得上，就相信你控制这个域名。

### 6.2 为什么是 TXT

| 记录 | 能放什么 | 适合验证吗 |
| --- | --- | --- |
| A | 只能放 IP | 不适合，表达不了任意值 |
| CNAME | 只能指向另一个名字 | 可以用于“转交”，但不能直接放值 |
| TXT | 任意文本 | **适合**，可以放验证值 |

### 6.3 查询名和值

以 `mvn.dv.shopee.io` 为例：

```text
查询名：_acme-challenge.mvn.dv.shopee.io
记录类型：TXT
记录值：base64url(SHA256(keyAuthorization))
```

一条真实的查询：

```bash
dig +short TXT _acme-challenge.mvn.dv.shopee.io @8.8.8.8
```

如果返回：

```text
"abc123..."
```

说明公网能查到；如果返回空/NXDOMAIN，说明没有。

### 6.4 传播：为什么“写了”不等于“能查到”

你写完 TXT 后，要等：

- 权威 DNS 更新；
- 各级递归解析器缓存过期；
- 负缓存（之前查不到的记录）过期。

**[比方]** 你在小区门口贴了通知，但每个来看的人手里都有一本旧通讯录；他们要翻到最新一页才能看到。

所以 ACME 验证要留“传播时间”。TTL 越长，等得越久。

### 6.5 CNAME 委派：把“查纸条”转交给别人

有时候 `_acme-challenge` 不直接放 TXT，而是 CNAME 到另一个名字：

```text
_acme-challenge.mvn.dv.shopee.io  CNAME  5b5cad94-....auth.dv.shopee.io
```

这样验证器会“跟过去”，去查目标名字的 TXT。

**[注意]** CNAME 和 TXT 不能同时存在于同一个名字上（除非特殊配置）。所以要么直接放 TXT，要么 CNAME 到别处。

### 6.6 wildcard 的查询名

证书写：

```text
*.coder.dv.shopee.io
```

查询名会去掉 `*.`：

```text
_acme-challenge.coder.dv.shopee.io
```

**[注意]** 如果一张证书同时有：

```text
coder.dv.shopee.io
*.coder.dv.shopee.io
```

两个 authorization 会查**同一个名字**，需要**两条 TXT 同时存在**。如果 DNS 后端只能存一条（acme-dns 就是），就会互相覆盖。

### 6.7 自检和 CA 验证不是一回事

| 验证 | 谁发起 | 查什么 | 失败表现 |
| --- | --- | --- | --- |
| **自检** | cert-manager | 用 8.8.8.8 / 1.1.1.1 查 TXT | Challenge 一直 `pending`，reason `not yet propagated` |
| **CA 验证** | Let's Encrypt | 自己从公网查 TXT | Challenge `invalid`，reason 有 NXDOMAIN / incorrect TXT |

**[比方]** 自检是“你自己先去看一眼纸条在不在”；CA 验证是“门卫亲自去看”。你自己看不到，就不敢叫门卫；门卫看不到，就直接判失败。

**两边都通才算成功。**

### 6.8 本集群的 DNS-01

现场：

- 7 个 `_acme-challenge.*` 在 8.8.8.8 / 1.1.1.1 全部 NXDOMAIN；
- 父域权威也 NXDOMAIN；
- Corefile 里把 `_acme-challenge` CNAME 到 `5b5cad94-...`；
- 但公网 `auth` 实际委派到 `61u68o70...`，不是 Corefile 的 `a2un3e1e...`；
- 实际委派目标 53 从本机超时。

结论：**公网查询没有到达 acmedns-coredns**，所以自检看不到 TXT。

### 6.9 常见误解

| 误解 | 实际 |
| --- | --- |
| “TXT 写进数据库就行了” | 还要公网 DNS 能查到 |
| “CNAME 配了就行” | 目标还要能解析，NS 委派还要对 |
| “Pod 里 dig 通就行” | LE 用公网 DNS |
| “自检通过就一定签发” | 还要 LE 也能查到 |
| “TXT 可以一直留着” | 每次 challenge 值不同，会被覆盖/清理 |

### 6.10 小练习

1. `*.a.example.com` 的 DNS-01 查询名是什么？
2. 为什么 base + wildcard 会冲突？
3. 自检失败和 CA 验证失败分别长什么样？

<details>
<summary>参考答案</summary>

1. `_acme-challenge.a.example.com`。
2. 两者去掉 `*.` 后查同一个名字，需要两条 TXT 同时存在。
3. 自检失败：`pending` + `not yet propagated`；CA 验证失败：`invalid` + `incorrect TXT`/`NXDOMAIN`。
</details>

---

## 7. acme-dns：只保管纸条的信箱

### 7.1 先打个比方

**[比方]** 小区快递柜：

- 快递员不能进你家，但可以把包裹放进快递柜；
- 你有一组柜子密码，只能开自己的柜子；
- 别人取件时，按地址找到快递柜，再开对应的柜子。

acme-dns 就是“专门保管 ACME 纸条的快递柜”：

- 你不需要把整个 DNS zone 的写权限给它；
- 它只给你一个很小的 subdomain；
- cert-manager 只能改这个 subdomain 的 TXT。

### 7.2 为什么需要它

如果公司的 DNS 提供商有 API，cert-manager 可以直接调 API 写 TXT。但很多环境：

- 权威 DNS 在集团/网络团队手里，不开放写 API；
- 不想为了 ACME 把整个 zone 的写权限给集群。

acme-dns 的方案：

1. 公网 DNS 里把 `_acme-challenge.<domain>` CNAME 到 `<uuid>.auth.example.com`；
2. 把 `auth.example.com` 委派给 acme-dns；
3. cert-manager 只拿到 acme-dns 的账号，只能改自己那条 TXT。

### 7.3 两个关键 DNS 记录

```text
# 1) 把 challenge 名转交出去
_acme-challenge.mvn.dv.shopee.io  CNAME  5b5cad94-....auth.dv.shopee.io

# 2) 把 auth 子域委派给 acme-dns 的入口
auth.dv.shopee.io                 NS     61u68o70.nlb...
```

第一行是“别名”，第二行是“委派”。**两个都要对**。

### 7.4 注册信息

acme-dns 注册后返回一份 JSON：

```json
{
  "username": "eabcdb41-...",
  "password": "pbAXVjl...",
  "fulldomain": "d420c923-....auth.example.com",
  "subdomain": "d420c923-...",
  "allowfrom": ["10.244.0.0/16"]
}
```

| 字段 | 大白话 |
| --- | --- |
| `username` / `password` | 开柜子的账号密码 |
| `fulldomain` | 柜子的完整地址（CNAME 要指向它） |
| `subdomain` | 柜子编号（写入时用） |
| `allowfrom` | 只允许哪些 IP 来写 |

cert-manager 的 Secret `acmedns.json` 里存的就是“域名 → 这份 JSON”的映射。

### 7.5 `/update`：往柜子里放纸条

```http
POST /update
Authorization: Basic <username:password>
Content-Type: application/json

{"subdomain": "<uuid>", "txt": "<base64url SHA256>"}
```

- 一个 `subdomain` 只有**一个 TXT 槽位**；
- 每次写入是**覆盖**，不是追加；
- 两个 challenge 同时写同一个 subdomain，后写的会覆盖先写的。

**[注意]** 这就是“单槽位”问题。它不会报错，但会让验证值不稳定。

### 7.6 本集群的 acme-dns

```text
acme-dns 配置：
  listen = 0.0.0.0:5353
  domain = auth.dv.shopee.io
  records = []
  database = PostgreSQL
  disable_registration = true
```

- DNS 监听 5353，Service 把 53 映射到 5353；
- HTTP API 监听 8080，Service 把 80 映射到 8080；
- TXT 存在 PostgreSQL；
- `disable_registration=true`：不能通过 API 新注册账号。

### 7.7 失败模式

| 失败点 | 现象 | 先查 |
| --- | --- | --- |
| CNAME 目标不对 | 验证器跟到空/旧名字 | Secret、Corefile、公网 CNAME |
| NS 委派不对 | 验证器到不了 acme-dns | `dig NS auth...`、`dig +trace` |
| `allowfrom` 不含 Pod IP | `/update` 被拒 | 注册 JSON、Pod 网段 |
| PostgreSQL 不可用 | `/update` 500/超时 | acme-dns 日志、DB |
| 单槽位覆盖 | `incorrect TXT` | 并发、UUID、base+wildcard |

### 7.8 常见误解

| 误解 | 实际 |
| --- | --- |
| “CNAME 到 UUID 就够了” | 还要 NS 委派和公网记录 |
| “acme-dns 能存很多 TXT” | 一个 subdomain 只有一个槽位 |
| “写入成功就一定能查到” | 还要公网 DNS 能路由到它 |
| “registrar 的 API 不能写就不能自动化” | acme-dns 就是为这种场景设计的 |

### 7.9 小练习

1. acme-dns 用到了哪两种 DNS 记录？
2. 为什么 `/update` 是覆盖写会导致并发问题？
3. 三个必须一致的配置是什么？

<details>
<summary>参考答案</summary>

1. CNAME（把 challenge 名转交）和 NS（把 auth 子域委派）。
2. 同一个 subdomain 只有一个 TXT 槽位，后写覆盖先写。
3. Corefile 的 UUID、`acmedns.json` 的 subdomain/fulldomain、PostgreSQL 的注册记录。
</details>

### 7.10 哪些是固定的，哪些每次续期会变

这是 acme-dns 最容易被误解的一点：**CNAME 不变，TXT 变。**

| 东西 | 什么时候确定 | 每次续期会变吗 | 例子 |
| --- | --- | --- | --- |
| `dnsName` | 创建/修改 Certificate 时 | 不变 | `mvn.dv.shopee.io` |
| 查询名 | 由 `dnsName` 派生 | 不变 | `_acme-challenge.mvn.dv.shopee.io` |
| `subdomain` | acme-dns 注册时 | 不变 | `5b5cad94-...` |
| `fulldomain` | `subdomain + auth.dv.shopee.io` | 不变 | `5b5cad94-....auth.dv.shopee.io` |
| **CNAME** | **首次接入时配一次** | **不变**（除非换 subdomain） | `_acme-challenge.mvn...` → `5b5cad94...auth...` |
| **TXT 值** | 每次 challenge 计算 | **每次都变** | `h1`、`h2`…… |

```text
公网 DNS（静态）：
  _acme-challenge.mvn.dv.shopee.io
    CNAME 5b5cad94-....auth.dv.shopee.io

acme-dns（动态）：
  5b5cad94-....auth.dv.shopee.io
    TXT "h1"  → 下次续期覆盖成 "h2"
```

> **回顾时看这句**：上面的 CNAME 一直指向同一个 `fulldomain`，续期不动它；每次续期只有 `/update` 把 `<subdomain>.auth...` 下的 TXT 覆盖成新值。
> 如果哪天 CNAME 变了，那不是正常续期，而是 subdomain / 公网委派发生了漂移。

#### 第一次接入 vs 每次续期

**第一次接入：**

1. 注册 acme-dns，拿到 `subdomain` / `fulldomain`；
2. 在公网 DNS 配一次 CNAME；
3. 配置 `auth.dv.shopee.io` 的 NS 委派。

**每次续期：**

1. controller 计算新的 TXT 值；
2. 用**同一个 subdomain** 调 `/update`；
3. acme-dns 覆盖旧 TXT；
4. 验证器查 `_acme-challenge...`，跟着**固定的 CNAME** 找到新 TXT。

#### `subdomain` 是从哪来的

不是每次算出来的，也不是从 DNS 发现的，而是从 Secret 里的 `acmedns.json` 读出来的：

```json
{
  "mvn.dv.shopee.io": {
    "subdomain": "5b5cad94-...",
    "fulldomain": "5b5cad94-....auth.dv.shopee.io",
    "username": "...",
    "password": "..."
  }
}
```

controller 按 `Challenge.spec.dnsName` 找到对应条目，取 `subdomain` 去调 `/update`。

#### 三方对账

下面三个值必须一致：

```text
acmedns.json 的 subdomain
  = PostgreSQL 注册记录里的 subdomain
  = 公网 CNAME 指向的 fulldomain 的前缀
```

任意一个漂移，就会出现：

- 写到了 A，公网指向 B；
- 或者公网指向 B，但 B 在 DB 里没有注册；
- 结果都是“写了但查不到”。

#### 如果不用 acme-dns

也可以让 cert-manager 直接调 DNS provider API：

```text
cert-manager → DNS provider API
  → 每次直接创建/更新 _acme-challenge.<domain> 的 TXT
```

这时没有 CNAME，**TXT 记录本身每次变**；前提是 cert-manager 有该 provider 的写权限。

| 模式 | 公网记录 | 每次续期改什么 | 需要父域写权限吗 |
| --- | --- | --- | --- |
| acme-dns | 静态 CNAME + auth NS | 改 acme-dns 里的 TXT | 不需要 |
| DNS provider API | 直接是 TXT | 改 TXT 记录本身 | 需要 |

**一句话**：**CNAME 是信箱地址，配一次就不动；TXT 是每次换的纸条，每次续期由 `/update` 覆盖。**

### 7.11 完整链路：CNAME → NS → A → NLB → 集群

这是最容易混的一段：**`_acme-challenge` 是 CNAME，`auth` 是 NS，NLB 名字是 A 记录。**  
不是“`auth` CNAME 到 NLB”。

```text
① _acme-challenge.mvn.dv.shopee.io
      │ CNAME
      ▼
② 5b5cad94-....auth.dv.shopee.io
      │ auth.dv.shopee.io 这个 zone 的 NS 委派
      ▼
③ 61u68o70.nlb.sgw.shopeemobile.com
      │ A
      ▼
④ 147.136.146.156
      │ 53/UDP
      ▼
⑤ NLB → Traefik dns entryPoint :5353/UDP
      → acmedns-coredns:53
      → acme-dns:5353
      → PostgreSQL
```

三种记录：

| 层级 | 记录类型 | 例子 | 作用 |
| --- | --- | --- | --- |
| `_acme-challenge.<domain>` | **CNAME** | → `5b5cad94-....auth...` | 把验证查询转交给 acme-dns |
| `auth.dv.shopee.io` | **NS** | → `61u68o70.nlb...` | 把整个 `auth` 区交给 NLB 后面的 DNS |
| `61u68o70.nlb...` | **A / AAAA** | → `147.136.146.156` | NLB 的地址 |

#### 为什么 `auth` 用 NS，不用 CNAME

- **CNAME** 只能把“一个名字”别名到另一个名字；
- **NS** 是“把一个子域的管理权交给另一台 DNS 服务器”；
- `auth.dv.shopee.io` 是一个 **zone**，要让整个 zone 的查询都去 acme-dns，必须用 NS；
- 而且 CNAME 不能和 TXT 在同一个名字上共存，表达不了“这个区由谁回答”。

所以：

```text
_acme-challenge...  CNAME  → 具体的一个名字
auth...             NS     → 一个 zone 的权威服务器
```

> **NS 是 zone 级的**：`auth.dv.shopee.io NS 61u68o70...` 这一条就覆盖了它下面的**所有**名字，包括 `5b5cad94-....auth.dv.shopee.io`。  
> 不需要、也不应该给每个 UUID 单独配 NS；UUID 是 zone 里的记录，不是新的 zone。

#### “每个域名对应自己的 subdomain” vs 本集群的单 UUID

干净的设计是：

```text
_acme-challenge.mvn...    CNAME 5b5cad94-....auth...
_acme-challenge.coder...  CNAME 6c6d...auth...
```

每个域名在 `acmedns.json` 里有自己的 `fulldomain`，CNAME 指向各自的目标。

本集群的 Corefile 用模板把**所有** `_acme-challenge.*.dv.shopee.io` 都 CNAME 到**同一个** UUID：

```text
_acme-challenge.*.dv.shopee.io
  CNAME 5b5cad94-....auth.dv.shopee.io
```

这意味着所有域名共用一个 acme-dns subdomain，不是“每个域名一个”。  
它会带来单槽位覆盖问题；实际 `acmedns.json` 是不是也只有一个 subdomain，本次没读 Secret，不能 100% 确认。

#### 为什么在公网记录列表里找不到 `<subdomain>.auth...`

因为 `auth.dv.shopee.io` 是 **zone delegation**，不是一条一条静态记录。

公网父域只需要两类静态记录：

```text
auth.dv.shopee.io              NS     61u68o70.nlb...
_acme-challenge.mvn.dv.shopee.io CNAME 5b5cad94-....auth.dv.shopee.io
```

而 `<subdomain>.auth.dv.shopee.io` 本身是 **acme-dns 动态回答**的：

- 它的数据在 PostgreSQL；
- 它不会出现在父域的记录列表里；
- 所以“记录列表里没有”不等于“不存在”。

要判断它存不存在，用 `dig` 直接问 `auth` 区的权威服务器：

```bash
dig @61u68o70.nlb.sgw.shopeemobile.com \
  TXT 5b5cad94-....auth.dv.shopee.io +norecurse
```

- 有 TXT → 动态记录存在，auth/NS/NLB 至少这一段通；
- NXDOMAIN → subdomain 没注册，或 TXT 没写进去；
- SERVFAIL/超时 → NLB 后端、Traefik、CoreDNS、acme-dns 这一段有问题。

#### 为什么也找不到 `_acme-challenge...`

`_acme-challenge.mvn.dv.shopee.io` 是一条 **DNS 记录**，不是独立注册的“域名”。  
在 DNS 系统里应该去 `dv.shopee.io` 或 `shopee.io` 这个 **zone** 下找一条 CNAME 记录，而不是找“一个叫 `_acme-challenge` 的域名”。

如果公网 DNS 系统里完全没有它，通常只有三种可能：

1. **从来没创建**（最常见）；
2. **只创建在内网视图**（split-horizon），公网看不到；
3. **创建在错误的 zone / 错误的名字下**。

`8.8.8.8` / `1.1.1.1` 返回 NXDOMAIN，和“公网没有这条记录”是一致的，不是递归缓存问题。

要确认该加到哪个 zone，用 `dig +trace`：

```bash
dig +trace _acme-challenge.mvn.dv.shopee.io
```

看它最后停在哪台权威服务器 / 哪个 zone，就在那个 zone 里加：

```text
_acme-challenge.mvn.dv.shopee.io  CNAME  5b5cad94-....auth.dv.shopee.io
```

注意：

- 只加在内网视图不够，Let's Encrypt 用的是公网；
- `_acme-challenge` 是“记录名”，不是“子域名注册”；
- 如果 UI 只显示 zone，需要进 `dv.shopee.io` / `shopee.io` 的 zone 里看记录列表。

> **只看到 `_acme-challenge.dv.shopee.io` 不代表覆盖子域。**
>
> - `_acme-challenge.dv.shopee.io` 对应的是 **`dv.shopee.io` 本身**；
> - `mvn.dv.shopee.io` 的查询名是 `_acme-challenge.mvn.dv.shopee.io`，是**另一条记录**；
> - `coder.dv.shopee.io` 的查询名是 `_acme-challenge.coder.dv.shopee.io`，又是另一条；
> - 一条 `_acme-challenge.dv.shopee.io` 不会自动覆盖 `mvn` / `coder` / `tj` 这些子域。
>
> 所以要么为每个 `dnsName` 各加一条 `_acme-challenge.<dnsName>` CNAME，要么把整个 `dv.shopee.io`（或一个专门用来验证的子域）委派给能合成这些记录的 DNS（例如 acmedns-coredns 的 template）。本集群 Corefile 的 template 就是后者，但公网目前只委派了 `auth`，没有委派 `dv.shopee.io`，所以 template 没有被公网查询命中。

#### 当前现场断在哪

| 断点 | 现场 | 后果 |
| --- | --- | --- |
| ① `_acme-challenge` 的 CNAME | 公网 NXDOMAIN | 查询在父域就失败，根本到不了 `auth` |
| ② `auth` 的 NS | 公网实际 `61u68o70`（存在，指向 NLB）；Corefile 写 `a2un3e1e`（旧名） | 公网 TXT 查询按父域 NS `61u68o70` 走；Corefile 的 NS 回答是次要漂移，不一定是第一断点 |
| ③ NLB 的 53 | 本机直连 `61u68o70:53` 超时 | 可能是 NLB/安全组/本机出站限制，需换网络验证 |
| ④ 集群入口 | Traefik 5353 / CoreDNS / acme-dns | 需要 NLB 后端指向当前集群才通 |

所以：

- **只补 NLB**：`_acme-challenge` 没 CNAME，还是 NXDOMAIN；
- **只补 CNAME**：如果 `auth` NS、NLB、动态 TXT 都通，可能就够；但还要用 `dig @61u68o70` 验证；
- **只改 Corefile 的 NS 名字**：公网 `auth` NS 还是按父域走，不按 Corefile 走。

> **2026-12-06 核对补充**：`auth.dv.shopee.io` 的 NS 已经存在并指向 NLB；`<subdomain>.auth...` 不在父域记录列表里是正常的（acme-dns 动态回答）。当前第一断点更可能是 `_acme-challenge` CNAME 缺失；`a2un3e1e` 与 `61u68o70` 的差异是次要配置漂移，但仍应清理。

怎么验证：

```bash
# 看断在哪一层
dig +trace _acme-challenge.mvn.dv.shopee.io

# 看 auth 的实际 NS
dig +short NS auth.dv.shopee.io @8.8.8.8

# 看 NLB 地址
dig +short A 61u68o70.nlb.sgw.shopeemobile.com @8.8.8.8

# 直接问 NLB（+norecurse，避免递归）
dig @61u68o70.nlb.sgw.shopeemobile.com \
  TXT 5b5cad94-....auth.dv.shopee.io +norecurse

# 强制 TCP
dig +tcp @61u68o70.nlb.sgw.shopeemobile.com \
  TXT 5b5cad94-....auth.dv.shopee.io +norecurse
```

**一句话**：**CNAME 把 `_acme-challenge` 指到具体 subdomain；NS 把 `auth` 这个区指到 NLB；NLB 再把 53/UDP 转回集群。三段都通，验证器才能拿到 TXT。**

---

## 8. cert-manager：把流程自动化

### 8.1 先打个比方

**[比方]** 代办公司：

- 你只需要填一张“我要什么证书”的单子（Certificate）；
- 代办公司（controller）去注册账号、下单、写 TXT、提交 CSR、领证书；
- 最后把证书放到你指定的抽屉（Secret）里。

你不需要手动跑 ACME 流程，但要知道它在哪一步。

### 8.2 四个核心对象

| 对象 | 大白话 | 谁创建 |
| --- | --- | --- |
| **Certificate** | 我要什么证书 | 你/Helm/Ingress |
| **CertificateRequest** | 一次具体申请 | controller |
| **Order** | 一次 ACME 订单 | controller |
| **Challenge** | 某个域名的验证任务 | controller |

还有两个“策略”对象：

| 对象 | 大白话 |
| --- | --- |
| **Issuer** | 命名空间级的签发策略 |
| **ClusterIssuer** | 集群级的签发策略 |

### 8.3 对象链

```text
Certificate
  └── CertificateRequest
        └── Order
              └── Challenge（每个域名一个）
```

成功之后：

```text
Order valid → CertificateRequest Ready → Certificate 写 Secret
```

**[注意]** 只有 `Certificate` 和 `ClusterIssuer` 是你应该手工管理的；`CR/Order/Challenge` 是过程对象，不要手改。

### 8.4 Certificate 长什么样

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

读法：

- `dnsNames`：要签哪些名字；
- `issuerRef`：找谁签；
- `secretName`：签好放哪个 Secret。

### 8.5 status 怎么看

| 字段 | 大白话 |
| --- | --- |
| `Ready=False / Expired` | 当前证书过期了 |
| `Issuing=True / Renewing` | 正在尝试续期，不代表成功 |
| `notAfter` | 当前证书到期时间 |
| `renewalTime` | 计划什么时候续 |
| `revision` | 成功签发的版本号 |
| `failedIssuanceAttempts` | 连续失败次数 |
| `nextPrivateKeySecretName` | 在途签发的临时私钥 |

**[注意]** `renewalTime` 不是“下次重试时间”；失败后它不会自动更新。

### 8.6 续期怎么算

```text
renewBefore = 证书寿命 / 3
renewalTime = notAfter - renewBefore
```

90 天证书：

```text
renewBefore = 30 天
renewalTime = 第 60 天
```

本集群 7 张证都没有显式设置，所以都是“第 60 天续”。

### 8.7 一次续期的步骤

| # | 谁 | 做什么 |
| ---: | --- | --- |
| 1 | controller | 发现到 renewalTime |
| 2 | controller | 标记 Issuing=True |
| 3 | controller | 准备下一把私钥 |
| 4 | controller | 创建 CertificateRequest |
| 5 | controller | 创建 Order |
| 6 | controller | 创建 Challenge |
| 7 | controller | 写 TXT |
| 8 | controller | 自检 |
| 9 | controller | 通知 CA |
| 10 | CA | 验证 TXT |
| 11 | controller | finalize、下载证书 |
| 12 | controller | 写 Secret、revision++ |

### 8.8 webhook 和 cainjector

前面讲的都是 **ACME 数据面**：写 TXT、查 TXT、LE 签发。  
webhook 和 cainjector 在另一条 **Kubernetes 准入/信任面**：它们不写 TXT、不查 DNS、不签业务证书，但 controller 每次创建/修改 `Certificate` / `CertificateRequest` / `Order` / `Challenge`，都要经过它们。

先把两条平面分开：

```text
【ACME 平面】
Certificate → CR → Order → Challenge → 写 TXT → 查 TXT → LE → Secret

【准入 / 信任平面】
kubectl / controller
  → Kubernetes API Server
  → admission webhook（validate / mutate）
  → etcd

API Server 要信任 webhook 的 TLS 证书
  ← caBundle
  ← cainjector
  ← Secret cert-manager-webhook-ca
  ← webhook 自己生成/轮换 CA
```

**[关键]** 这两条平面只在“controller 通过 API Server 写对象”这一点交汇；webhook 不参与 ACME 的 DNS 验证。

#### 8.8.1 webhook 是干什么的

Kubernetes 的 **admission webhook** 是“API Server 在写对象之前，先问一下外部服务”：

```text
kubectl apply / controller 创建 Certificate
  → API Server
  → 调用 cert-manager-webhook 的 /validate 或 /mutate
  → 通过才写入 etcd
```

cert-manager webhook 做两类事：

| 路径 | 作用 | 例子 |
| --- | --- | --- |
| `/mutate` | 补默认值、改字段 | 某些字段没写，补默认 |
| `/validate` | 校验合法性 | `secretName` 为空、`dnsNames` 非法、字段组合不合法 |

它**不负责**：

- 不向 Let's Encrypt 下单；
- 不写 TXT；
- 不签发证书；
- 不写业务 Secret。

它只负责：**这个 cert-manager 对象能不能进 API Server。**

本集群的 webhook：

```text
Service cert-manager-webhook:443
  → Pod:10250
路径：/mutate、/validate
failurePolicy: Fail
timeoutSeconds: 10
```

`failurePolicy: Fail` 的意思是：**webhook 不可达时，相关写入直接失败**。  
所以 webhook 挂了，controller 可能连 `CertificateRequest` / `Order` / `Challenge` 都创建不了；但已经在跑的证书仍然能提供服务。

#### 8.8.2 cainjector 是干什么的

cainjector 是 **CA injector**：把 CA 证书“贴”到 webhook 配置的 `caBundle` 里。

为什么要贴？

- API Server 调用 webhook 时，要验证 webhook 的 TLS 证书；
- 它需要一个“信任锚”来验证，这个信任锚就是 `clientConfig.caBundle`；
- webhook 的 serving cert 是 cert-manager 自己签的，不是公共 CA 签的；
- 所以要把这个内部 CA 放进 `caBundle`。

流程：

```text
webhook 生成/轮换内部 CA
  → Secret cert-manager-webhook-ca
  → cainjector 读取
  → 写入 MutatingWebhookConfiguration / ValidatingWebhookConfiguration 的 caBundle
  → API Server 用 caBundle 验证 webhook 的 serving cert
```

webhook 配置上的注解告诉 cainjector 去哪个 Secret 取 CA：

```yaml
metadata:
  annotations:
    cert-manager.io/inject-ca-from-secret: cert-manager/cert-manager-webhook-ca
```

cainjector 只做“复制信任锚”，**不签证书、不碰业务证书**。

#### 8.8.2.1 谁在生成/轮换 webhook 证书

一句话：**是 `cert-manager-webhook` 这个进程自己做的，不是主 controller，也不是 cainjector，更不是 Let's Encrypt。**

| 事情 | 谁做 |
| --- | --- |
| 生成内部 CA | `cert-manager-webhook` 进程 |
| 用 CA 签 serving cert | `cert-manager-webhook` 进程 |
| 把 CA/serving cert 写进 Secret `cert-manager-webhook-ca` | `cert-manager-webhook` 进程 |
| 把 CA 注入 `caBundle` | `cainjector` |
| 业务证书 | `cert-manager` controller + Let's Encrypt（和这条链无关） |

为什么不是主 controller：

- webhook 必须在 controller 还没完全就绪时就能提供服务；
- 如果 webhook 的证书依赖 `Certificate` CR / 主 controller，就会形成循环依赖；
- 所以 webhook 自带一个“自举”的内部 CA，自己签自己。

**为什么你在 HTML 里找不到：**

- 本次采集**没有读取 Secret**；
- webhook 的 CA/serving cert 存在 Secret `cert-manager-webhook-ca` 里，不在 HTML 的资源列表里；
- 也没有对应的 `Certificate` CR（它不是 ACME 签的）。

线上怎么确认：

```bash
# 看 webhook 的 dynamic-serving 参数
kubectl -n cert-manager get deploy cert-manager-webhook -o yaml \
  | grep -A2 dynamic-serving

# 看 Secret 是否存在，以及有哪些 key
kubectl -n cert-manager get secret cert-manager-webhook-ca
kubectl -n cert-manager get secret cert-manager-webhook-ca \
  -o jsonpath='{.data}' | jq 'keys'

# 看 CA 证书
kubectl -n cert-manager get secret cert-manager-webhook-ca \
  -o jsonpath='{.data.ca\.crt}' | base64 -d \
  | openssl x509 -noout -subject -issuer -dates -text \
  | grep -A2 "Basic Constraints"

# 看 serving cert 的 SAN / 有效期
kubectl -n cert-manager get secret cert-manager-webhook-ca \
  -o jsonpath='{.data.tls\.crt}' | base64 -d \
  | openssl x509 -noout -subject -issuer -dates -ext subjectAltName
```

如果 Secret 不存在，webhook 启动时会重新生成；cainjector 随后把新 CA 注入 `caBundle`。

#### 8.8.3 为什么要一条内部 CA

因为 webhook 是集群内部服务：

- 没有公网域名；
- 不需要 Let's Encrypt 签；
- 证书要短、可自动轮换；
- 不能让外部 CA 参与 API Server 的信任链。

所以 cert-manager 让 webhook 自己维护一套内部 CA：

```text
cert-manager-webhook-ca（自签名 CA）
  └── webhook serving cert（leaf，由 CA 签）
        └── API Server 用 caBundle 验证它
```

这和业务 TLS 是两条完全独立的链：

```text
业务 TLS：ISRG Root → Intermediate → mvn.dv.shopee.io
webhook：cert-manager-webhook-ca → serving cert
```

本集群的 `caBundle` 解码后是 `CN=cert-manager-webhook-ca`，ECDSA P-384，有效期 2026-05-22 到 2027-05-22；而业务证书 2025 年就过期了。  
所以“业务证书过期”和“webhook 正常”可以同时成立。

#### 8.8.4 它和 ACME 流程怎么接上

回到完整流程：

```text
controller 创建 CertificateRequest
  → 经过 API Server
  → 经过 webhook 校验
  → 写入 etcd

controller 创建 Order / Challenge
  → 同样经过 webhook
  → 写入 etcd
```

所以：

- webhook 正常时，它在 ACME 流程里是“透明”的；
- webhook 挂了，controller 可能**连对象都建不出来**，ACME 流程在第一步就停了；
- cainjector 挂了，webhook 的 `caBundle` 可能过期，API Server 会拒绝 webhook，表现也是“对象写不进去”。

**但它们不是当前故障的原因：**

- 本集群 webhook 1/1、cainjector 1/1；
- `caBundle` 有效；
- controller 在 2026-11 还成功创建了 CR/Order/Challenge；
- 当前卡点是 DNS-01 自检，不是准入。

#### 8.8.5 本集群现场

| 项 | 现场 |
| --- | --- |
| Deployment `cert-manager-webhook` | 1/1 |
| Deployment `cert-manager-cainjector` | 1/1 |
| webhook Service | `443 → targetPort https`（Pod 10250） |
| `caBundle` | 存在，解码为 `CN=cert-manager-webhook-ca` |
| CA 算法/有效期 | ECDSA P-384，2026-05-22 ~ 2027-05-22 |
| `failurePolicy` | `Fail` |
| `timeoutSeconds` | 10 |
| `namespaceSelector`（Validating） | 排除 `name=cert-manager` 和 `disable-validation=true` |
| CRD conversion | `None`（当前不经过 webhook 做多版本转换） |

#### 8.8.6 排障命令

```bash
# 组件是否在
kubectl -n cert-manager get deploy,pod,svc | grep -E 'webhook|cainjector'

# webhook 配置
kubectl get mutatingwebhookconfiguration cert-manager-webhook -o yaml
kubectl get validatingwebhookconfiguration cert-manager-webhook -o yaml

# caBundle 解码
kubectl get validatingwebhookconfiguration cert-manager-webhook \
  -o jsonpath='{.webhooks[0].clientConfig.caBundle}' | base64 -d \
  | openssl x509 -noout -subject -issuer -dates -text \
  | grep -A2 "Basic Constraints"

# CA Secret 是否存在
kubectl -n cert-manager get secret cert-manager-webhook-ca

# 日志
kubectl -n cert-manager logs deploy/cert-manager-webhook --since=1h
kubectl -n cert-manager logs deploy/cert-manager-cainjector --since=1h
```

常见错误：

```text
failed calling webhook "webhook.cert-manager.io":
  x509: certificate signed by unknown authority
```

这通常说明 `caBundle` 和 webhook 当前 serving cert 不匹配，或者 cainjector 没把新 CA 注入。

#### 8.8.7 常见误解

| 误解 | 实际 |
| --- | --- |
| “webhook 是签发证书的” | 它只做准入校验/默认化 |
| “cainjector 管业务证书” | 它只管内部 CA 注入 |
| “`caBundle` 是 Let's Encrypt 的 intermediate” | 它是 webhook 的内部 CA |
| “webhook 挂了，业务证书立刻失效” | 已有证书还能用；受影响的是 API 写入 |
| “cainjector 挂了，证书会过期” | 它不参与续期；受影响的是 webhook 信任 |
| “CRD 多版本转换一定走 webhook” | 本集群 `conversion.strategy: None` |

> **回顾时看这句**：controller 在 ACME 平面“干活”；webhook 在 API 入口“验表”；cainjector 给 API Server“贴信任标签”。三者不是同一条链，但在“controller 写对象”这一点交汇。

### 8.9 本集群现状

- 7 张 Certificate 全部过期；
- 7 张都在 `Issuing=True / Renewing`；
- 2 个 Challenge 占满并发槽位；
- 其余 8 个 Challenge 在排队；
- 所以不是“没配置”，而是“配置了但 DNS 读链路断了”。

### 8.10 常见误解

| 误解 | 实际 |
| --- | --- |
| “renewalTime 是定时器” | 是 controller 算出来的时间点 |
| “revision 不涨就是没配置” | 可能卡在 CR/Order/Challenge |
| “Ready=False 就是证书没签发” | 也可能是证书过期 |
| “删了 Certificate 就会自动好” | 可能丢现场，且不会修 DNS |

### 8.11 小练习

1. Certificate、CR、Order、Challenge 谁创建谁？
2. 90 天证书默认第几天续？
3. 为什么 `Ready=False / Expired` 和 `Issuing=True` 可以同时存在？

<details>
<summary>参考答案</summary>

1. 用户创建 Certificate；controller 创建 CR、Order、Challenge。
2. 第 60 天（提前 30 天）。
3. `Ready` 描述“当前证书是否可用”，`Issuing` 描述“是否正在尝试续期”；过期后正在重试就会同时出现。
</details>

---

## 9. 把整条链串起来

### 9.1 两条链

cert-manager 的 DNS-01 有两条独立的链：

```text
【写链】
controller
  → POST acme-dns /update
  → acme-dns
  → PostgreSQL

【读链】
Let's Encrypt / 自检
  → 公网 DNS
  → 父域 CNAME / NS 委派
  → NLB
  → Traefik dns entryPoint（5353/UDP）
  → acmedns-coredns（53）
  → acme-dns（5353）
  → PostgreSQL
```

**[关键]** 写链和读链只在“acme-dns + PostgreSQL”这里交汇；写成功不代表读得到。

### 9.2 回答你的问题

> “他写 TXT 的话，还是写到集群中的某些地方了对吧？”

对。TXT 最终写在**集群内的 PostgreSQL**（acme-dns 的数据库），数据落在 Longhorn 卷上。

> “后续查询 TXT 记录的话，还是从外部的 NLB 路由回了当前集群？”

对，**前提是公网 DNS 把查询指到了这个 NLB**。完整路径是：

```text
公网 DNS → 父域 CNAME / NS 委派 → NLB → Traefik → acmedns-coredns → acme-dns
```

如果父域没有 CNAME，或者 NS 委派到了别的 NLB，那么查询在公网 DNS 就失败了，**根本不会回到集群**。

> “所以这里很可能是后面 dig 的问题，是这个理解吗？”

“读链路失败”是对的，但不要理解成“`dig` 命令本身有问题”。

- `dig` 只是我们用来**观察** DNS 的工具；
- 它返回 NXDOMAIN，说明**公网 DNS 里确实没有/没有指对**；
- 真正坏的是“父域 CNAME / NS 委派 / NLB 后端”，不是 `dig`。

更准确的说法：

> **写链路可能是好的；读链路的公网 DNS 这一段是坏的。**
> **TXT 可能已经写进集群，但公网查不到。**

### 9.3 三种可能

| 情况 | 集群内查 acmedns-coredns | 公网查 | 结论 |
| --- | --- | --- | --- |
| A | 有 TXT | NXDOMAIN | 写对了，公网读链路坏（最可能） |
| B | 没 TXT | NXDOMAIN | 写链路或 UUID/DB 映射也坏 |
| C | 有 TXT 但值不对/很快变 | 可能 NXDOMAIN | 单槽位/并发覆盖 |

### 9.4 怎么验证 A/B/C

```bash
# 1) 在集群内查 acmedns-coredns
kubectl -n cert-manager run dns-test --rm -it \
  --image=nicolaka/netshoot -- \
  dig @192.168.230.47 TXT _acme-challenge.mvn.dv.shopee.io

# 2) 直接查 acme-dns
kubectl -n cert-manager run dns-test --rm -it \
  --image=nicolaka/netshoot -- \
  dig @192.168.170.105 TXT 5b5cad94-a317-4747-bf7f-10ff05c23466.auth.dv.shopee.io

# 3) 公网对照
dig @8.8.8.8 TXT _acme-challenge.mvn.dv.shopee.io
```

判读：

- 1 有、3 没有 → A；
- 1 没有、2 没有 → B；
- 1 有但值不对/变化 → C。

### 9.5 本集群为什么 7 张一起挂

因为它们共享同一套读链路：

- 同一个父域；
- 同一个 `auth` 委派；
- 同一个 NLB；
- 同一个 acmedns-coredns；
- 同一个 acme-dns。

所以父域/委派一处漂移，7 张证一起失败。

### 9.6 一张图记住

```text
证书过期
  ↑
revision 不涨
  ↑
没有新证书写入 Secret
  ↑
Order 一直 pending
  ↑
Challenge 一直 pending
  ↑
自检查不到 TXT
  ↑
公网 DNS 查不到 _acme-challenge
  ↑
父域 CNAME / NS 委派 / NLB 对不上
```

**根因不在证书本身，而在“公网怎么找到集群里的 TXT”。**

---

---

## 10. 术语表与自测

### 10.1 术语表（按主题）

**网络与 DNS**

| 术语 | 大白话 |
| --- | --- |
| **DNS** | 把域名翻译成 IP 的系统 |
| **A 记录** | 域名 → IPv4 |
| **AAAA 记录** | 域名 → IPv6 |
| **CNAME** | 别名，查询会跟到另一个名字 |
| **NS** | 把某个子域委派给哪台 DNS 服务器 |
| **TXT** | 一段任意文本，ACME 用它放验证值 |
| **SOA** | zone 的管理员信息 |
| **TTL** | 缓存多久（秒） |
| **递归解析器** | 替你去问一圈的 DNS（8.8.8.8 等） |
| **权威服务器** | 保存 zone 真实记录的 DNS |
| **NXDOMAIN** | 这个名字不存在 |
| **SERVFAIL** | DNS 服务器处理失败 |
| **传播** | 记录从权威到各级缓存生效的过程 |
| **NLB** | 网络负载均衡，公网流量入口 |

**加密与证书**

| 术语 | 大白话 |
| --- | --- |
| **TLS** | HTTPS 的加密层 |
| **HTTP / HTTPS** | 网页传输协议 / 加了 TLS 的版本 |
| **端口** | 服务器上的“窗口号”，HTTPS 默认 443 |
| **对称加密** | 同一把钥匙加密解密，快 |
| **非对称加密** | 公钥/私钥一对，慢但能签名 |
| **公钥** | 可以公开，用来验签/加密 |
| **私钥** | 必须保密，用来签名/解密 |
| **签名** | 用私钥盖章，别人用公钥验证 |
| **哈希** | 单向指纹，SHA-256 |
| **Base64** | 编码，不是加密 |
| **证书** | 公钥 + 域名 + CA 签名 |
| **X.509** | 证书的标准格式 |
| **SAN** | 证书覆盖的域名列表 |
| **CN** | 老字段，现代客户端看 SAN |
| **wildcard** | `*.example.com`，只匹配一级 |
| **leaf** | 网站实际使用的证书 |
| **intermediate** | 中间 CA 证书 |
| **root** | 根 CA，预装在信任库 |
| **证书链** | leaf → intermediate → root |
| **信任库** | 客户端信任的根证书集合 |
| **CSR** | 证书申请表，含公钥和域名 |
| **PEM** | Base64 文本格式的证书/私钥 |

**CA 与 ACME**

| 术语 | 大白话 |
| --- | --- |
| **CA** | 签发证书的机构 |
| **DV / OV / EV** | 验证等级：域名 / 组织 / 扩展 |
| **Let's Encrypt** | 免费、自动化的公有 CA |
| **staging** | 测试环境，证书不被信任 |
| **ACME** | 自动办证协议 |
| **account key** | ACME 账号私钥 |
| **Order** | 一次 ACME 订单 |
| **Authorization** | 对某个域名的审核 |
| **Challenge** | 审核方式（HTTP-01 / DNS-01 / TLS-ALPN-01） |
| **nonce** | 一次性随机数，防重放 |
| **JWS** | 用账号私钥签名的请求 |
| **keyAuthorization** | token + 账号公钥指纹 |
| **finalize** | 审核通过后提交 CSR |
| **DNS-01** | 用 TXT 证明域名控制权 |
| **自检** | cert-manager 自己先查 TXT |
| **acme-dns** | 只保管 TXT 的小型 DNS + HTTP API |
| **subdomain** | acme-dns 的“柜子编号” |
| **fulldomain** | acme-dns 的“柜子完整地址” |
| **allowfrom** | 允许哪些 IP 写 TXT |

**cert-manager 与 Kubernetes**

| 术语 | 大白话 |
| --- | --- |
| **cert-manager** | 自动申请/续期证书的控制器 |
| **controller** | 不断对比期望态和实际态的程序 |
| **CRD** | Kubernetes 自定义资源类型 |
| **Certificate** | “我要什么证书” |
| **CertificateRequest** | 一次具体申请 |
| **Issuer / ClusterIssuer** | 命名空间级 / 集群级签发策略 |
| **Secret** | 存私钥/证书的 Kubernetes 对象 |
| **webhook** | 准入校验组件 |
| **cainjector** | 给 webhook 注入 CA |
| **Traefik** | 本集群的入口控制器 |
| **CoreDNS** | 本集群的 DNS 服务 |
| **PostgreSQL** | acme-dns 的数据库 |
| **Longhorn** | 本集群的持久卷存储 |

### 10.2 自测 15 问

<details>
<summary>1. 浏览器输入 https://mvn.dv.shopee.io 后，大致发生哪四步？</summary>

DNS 解析 → TCP 连接 → TLS 握手（验证证书）→ HTTP 请求/响应。
</details>

<details>
<summary>2. CNAME 和 NS 有什么区别？</summary>

CNAME 是“这个名字是另一个名字的别名”，查询会跟过去；NS 是“这个子域的管理权交给另一台 DNS 服务器”。
</details>

<details>
<summary>3. 为什么 DNS-01 用 TXT，不用 A？</summary>

TXT 能放任意文本，适合放验证值；A 只能放 IP。
</details>

<details>
<summary>4. cert-manager 自检和 Let's Encrypt 验证有什么区别？</summary>

自检是 controller 自己用指定递归 DNS 查 TXT；LE 验证是 CA 从自己的网络查。自检失败通常 `pending`，LE 失败通常 `invalid`。
</details>

<details>
<summary>5. DNS-01 的 TXT 值怎么算？</summary>

`keyAuthorization = token + "." + 账号公钥指纹`；TXT 值 = `base64url(SHA256(keyAuthorization))`。
</details>

<details>
<summary>6. 为什么 wildcard 只能用 DNS-01？</summary>

HTTP-01 / TLS-ALPN-01 只能证明某个具体主机名；wildcard 要证明整个一级子域，只有 DNS 能表达。
</details>

<details>
<summary>7. 同一张证书里有 base 和 wildcard，为什么会冲突？</summary>

两者去掉 `*.` 后查同一个 `_acme-challenge` 名字，需要两条 TXT 同时存在；很多后端只能存一条。
</details>

<details>
<summary>8. acme-dns 的“单槽位”是什么意思？</summary>

一个 subdomain 只有一个 TXT 槽位，`/update` 是覆盖写；两个 challenge 同时写会互相覆盖。
</details>

<details>
<summary>9. Certificate、CertificateRequest、Order、Challenge 是什么关系？</summary>

Certificate 是长期期望；controller 为每次签发创建 CR；CR 创建 Order；Order 为每个域名创建 Challenge。
</details>

<details>
<summary>10. 90 天证书默认什么时候续？</summary>

`renewBefore = 寿命 / 3 = 30 天`；`renewalTime = notAfter - 30 天`，即第 60 天。
</details>

<details>
<summary>11. `Ready=False / Expired` 和 `Issuing=True / Renewing` 为什么能同时存在？</summary>

`Ready` 说“当前证书不可用（已过期）”；`Issuing` 说“正在尝试续期”。两者描述不同维度。
</details>

<details>
<summary>12. 写链和读链分别是什么？</summary>

写：controller → acme-dns API → PostgreSQL。读：公网 DNS → NLB → Traefik → acmedns-coredns → acme-dns。
</details>

<details>
<summary>13. 本集群读链路断在哪？</summary>

公网父域：`_acme-challenge.*` 是 NXDOMAIN；`auth` 实际委派到 `61u68o70...`，和 Corefile 的 `a2un3e1e...` 不一致；实际目标 53 超时。
</details>

<details>
<summary>14. 为什么 7 张证一起失败？</summary>

它们共享同一套公网 DNS、NLB、CoreDNS、acme-dns；一处漂移，7 张一起挂。
</details>

<details>
<summary>15. 下一步先做什么？</summary>

先读只读取证，再在集群内直接查 acmedns-coredns/acme-dns，确认“写对了但读不到”还是“写也错了”；然后修公网 CNAME/NS/NLB/Corefile，最后用 staging 或单张证 canary。
</details>

### 10.3 接下来读什么

| 你已经理解 | 下一步 |
| --- | --- |
| 基本概念 | 读 [`tls-acme-from-scratch.md`](tls-acme-from-scratch.md)，把协议细节补齐 |
| 对象关系 | 读 [`cert-manager-resource-map.md`](cert-manager-resource-map.md)，对照本集群 YAML |
| 为什么失败 | 读 [`cert-manager-ops-runbook.md`](cert-manager-ops-runbook.md)，看证据链和修复顺序 |
| 想看原始 YAML | 读 [`yaml-index.md`](yaml-index.md)，用 `tools/extract_yaml.py` 提取 |

---

## 附录 A：协议速查卡：只记 5 件事

> 协议之所以看起来复杂，是因为它把很多边界情况都写进去了。日常排障不需要背字段，只需要记住 5 件事：**分层、6 个动作、3 个字符串、3 层证书、2 套信任链。**

### A.0 第一件事：先分层，不要把协议混在一起

```mermaid
flowchart TB
    subgraph data["数据面：一次 HTTPS 请求"]
        D1["DNS<br/>名字 → IP/记录"] --> D2["TCP<br/>连到 IP:443"]
        D2 --> D3["TLS<br/>证书 + 握手"]
        D3 --> D4["HTTP<br/>请求/响应"]
    end
    subgraph ctrl["控制面：证书怎么来"]
        C1["ACME<br/>cert-manager ↔ LE"] --> C2["DNS-01<br/>写 TXT / 查 TXT"]
    end
    subgraph trust["信任面：谁信谁"]
        T1["Root CA"] --> T2["Intermediate"] --> T3["Leaf"]
    end
```

| 层 | 协议/机制 | 解决什么 | 你只需要记 |
| --- | --- | --- | --- |
| 名字 | DNS | 名字 → IP/记录 | A / CNAME / NS / TXT |
| 传输 | TCP/UDP | 把包送到 IP:端口 | HTTPS 443，DNS 53 |
| 安全 | TLS | 加密 + 认证 | 证书链、私钥 |
| 应用 | HTTP | 请求/响应 | 和证书无关 |
| 自动化 | ACME | 自动办证 | Order / Challenge / TXT |
| 信任 | X.509 | 谁信谁 | root → intermediate → leaf |

**一句话**：DNS 负责“找到”，TCP 负责“送到”，TLS 负责“信不信”，HTTP 负责“说什么”，ACME 负责“证书怎么来”。

### A.1 第二件事：ACME 只有 6 组动作

| 组 | 动作 | 谁做 | 结果 |
| ---: | --- | --- | --- |
| 1 | 注册账号（`newAccount`） | cert-manager → LE | 拿到账号 URL，只需一次 |
| 2 | 下单（`newOrder`） | cert-manager → LE | Order `pending` |
| 3 | 拿挑战（authorization/challenge） | LE → cert-manager | 拿到 token |
| 4 | 写 TXT（Present） | cert-manager → acme-dns | TXT 进数据库 |
| 5 | 自检 + Accept | cert-manager → DNS/LE | 自己先查，查到了才通知 LE |
| 6 | finalize + 下载 | cert-manager → LE | 提交 CSR，拿回证书链 |

中间还有轮询、重试、状态更新，但**主路径就是这 6 组**。你现在卡在第 5 组的“自检”。

### A.2 第三件事：DNS-01 只记 3 个字符串

| 字符串 | 怎么来 | 作用 |
| --- | --- | --- |
| **查询名** | `_acme-challenge.` + 域名 | TXT 放在哪 |
| **keyAuthorization** | `token + "." + 账号公钥指纹` | 这次挑战的“暗号” |
| **TXT 值** | `base64url(SHA256(keyAuthorization))` | 真正写进 DNS 的值 |

**[注意]** **域名不参与哈希**。域名只决定“记录名”，token 决定“值”。不同 challenge 的 token 不同，所以不同域名的 TXT 值通常不同。

例子：

```text
账号指纹 = THUMB（同一账号所有 challenge 共用）
mvn 的 token = AAA → keyAuth = "AAA.THUMB" → TXT = h1
coder 的 token = BBB → keyAuth = "BBB.THUMB" → TXT = h2
```

base + wildcard：

```text
coder.dv.shopee.io 和 *.coder.dv.shopee.io
查询名都是 _acme-challenge.coder.dv.shopee.io
但 token 不同 → 需要两条 TXT 同时存在
```

### A.3 第四件事：证书链只有 3 层

```mermaid
flowchart BT
    R["Root<br/>在客户端信任库"] --> I["Intermediate<br/>服务器发送"]
    I --> L["Leaf<br/>服务器发送"]
```

| 你看到的大块 | 实际是什么 | 谁用 | 怎么判断 |
| --- | --- | --- | --- |
| `tls.crt` | **leaf + intermediate** | Traefik/浏览器 | 多段 `BEGIN CERTIFICATE` |
| `tls.key` | leaf 私钥 | Traefik | `BEGIN PRIVATE KEY` |
| `ca.crt` | CA 证书 | 客户端/服务端 | `CA:TRUE` |
| webhook `caBundle` | **内部 CA 证书** | API Server | `CA:TRUE`，通常是自签名 |
| `CertificateRequest.spec.request` | **CSR** | LE | `BEGIN CERTIFICATE REQUEST` |
| `CertificateRequest.status.certificate` | 签好的证书链 | cert-manager → Secret | `BEGIN CERTIFICATE` |
| `Secret.data.*` | 字节的 Base64 | Kubernetes | 需要 `base64 -d` |
| CRD 的 schema | OpenAPI 定义 | API Server | **不是证书** |

**所以“一大坨”不一定是证书：**

- `tls.crt` 一大坨 → leaf + intermediate；
- `caBundle` 一大坨 → 内部 CA；
- `spec.request` 一大坨 → CSR；
- CRD 一大坨 → OpenAPI schema。

### A.4 第五件事：两套信任链不要混

**业务 TLS：**

```text
ISRG Root X1/X2（浏览器信任库）
  └── R3 等 Intermediate（tls.crt 发送）
        └── Leaf mvn.dv.shopee.io（tls.crt 发送）
```

**webhook 内部 TLS：**

```text
cert-manager-webhook-ca（内部 CA）
  └── webhook serving cert（leaf）
        └── API Server 用 caBundle 验证
```

| 维度 | 业务 TLS | webhook TLS |
| --- | --- | --- |
| 谁签 | Let's Encrypt | cert-manager webhook 自己 |
| 存哪 | 业务 Secret 的 `tls.crt` | webhook CA Secret + `caBundle` |
| 谁信任 | 浏览器 | Kubernetes API Server |
| 过期影响 | 网站打不开 | cert-manager 资源写不进去 |

这解释了为什么本集群 **业务证书 2025 年过期，但 webhook 内部 CA 2026 年还在正常工作**：它们不是同一条链。

### A.5 排障只问 4 个问题

| # | 问题 | 看什么 |
| ---: | --- | --- |
| 1 | 证书要哪些名字？ | `Certificate.spec.dnsNames` |
| 2 | 谁签？ | `issuerRef` / `ClusterIssuer` |
| 3 | TXT 写哪儿、谁能查到？ | solver + acme-dns + 公网 DNS |
| 4 | 谁信任这张证书？ | `tls.crt` 链 / `caBundle` |

如果 4 个都通了，证书还是没被用上，再去查 Ingress / Service / 入口。

### A.6 不需要背的字段

下面这些“看起来很复杂”的东西，**用到再查**：

- 证书的 `serialNumber`、`subjectKeyIdentifier`、`authorityKeyIdentifier`、`authorityInfoAccess`、`cRLDistributionPoints`；
- ACME 的 JWS protected header、nonce 的具体格式、错误码全集；
- CRD 的 OpenAPI schema；
- PEM 的换行、Base64 的填充。

你只需要记住：**谁签谁、哪个名字、哪把钥匙、谁信任谁**。

### A.7 一张总图

```text
Certificate（要什么）
  → CertificateRequest（一次申请）
    → Order（一次订单）
      → Challenge（一个域名一个）
        → 写 TXT
        → 自检
        → Accept
          → LE 验证
            → finalize
              → 证书链
                → tls.crt（leaf + intermediate）
                → tls.key（私钥）
                  → Ingress / Traefik
                    → 浏览器

webhook 内部链（另一条）：
webhook CA → serving cert → caBundle → API Server
```

---

## 附录 B：完整走查：给 mvn.dv.shopee.io 申请一张证书

> 以本集群的 `reposilite` 为例，从“证书过期”一路走到“LE 签发、写 Secret”。
> **下面先按“成功路径”走一遍**；本集群当前的真实失败状态统一放在 [B.10 现场注记](#b10-现场注记当前为什么卡住)，不打断主线。
> 数字来自 2026-11-29 快照。

### B.0 场景：现在有什么

| 对象 | 现场值 | 作用 |
| --- | --- | --- |
| Certificate | `reposilite/reposilite` | 要一张覆盖 `mvn.dv.shopee.io` 的证书 |
| `dnsNames` | `mvn.dv.shopee.io` | 要验证/签发的域名 |
| `secretName` | `reposilite-tls` | 签好后写到这个 Secret |
| `issuerRef` | `ClusterIssuer/letsencrypt` | 找 Let's Encrypt 生产环境签 |
| 旧证书 | 2025-07-28 ~ 2025-10-26 | 已经过期 |
| `renewalTime` | 2025-09-26 | 早就过了续期时间 |
| `revision` | 16 | 历史上成功签过 16 次 |
| `nextPrivateKeySecretName` | `reposilite-jkd7g` | 本轮签发准备的临时私钥 |
| Challenge | `reposilite-pqg25-1419013056-3871319568` | 当前卡住的验证任务 |

另外还有几样“不是这次创建、但必须存在”的东西：

- `ClusterIssuer/letsencrypt`：ACME 账号 + solver 配置；
- Secret `cert-manager/acme-dns`：acme-dns 的用户名/密码/fulldomain；
- `Service/acmedns`：写 TXT 的 HTTP API；
- PostgreSQL：真正存 TXT 的地方；
- 公网 DNS：`_acme-challenge` 的 CNAME / `auth` 的 NS 委派；
- `acmedns-coredns` + Traefik + NLB：公网查询回到集群的路径。

### B.0.1 先把 `dnsNames` 说清楚

`dnsNames` 不是一个“域名”，而是一张**证书要覆盖的 DNS 名字清单**。

```yaml
spec:
  dnsNames:
  - mvn.dv.shopee.io
```

它的意思是：

> 这张证书要能证明“`mvn.dv.shopee.io` 这个 HTTPS 站点是可信的”。

它同时驱动两件事：

| 用途 | 具体发生什么 |
| --- | --- |
| **验证** | ACME 要证明你控制清单里的**每一个名字**；DNS-01 就去查 `_acme-challenge.<名字>` |
| **签发** | CA 把这些名字写进证书的 **SAN**；浏览器用 SAN 判断“这张证书是否覆盖你访问的域名” |

所以“要验证/签发的域名”可以拆成：

```text
dnsNames = 清单
  → 每个名字：验证一次（DNS-01 查 TXT）
  → 全部通过：签发一张证书，SAN 里包含清单里的所有名字
```

几个容易混的点：

1. **`dnsNames` 是复数**：一张证书可以覆盖多个名字。  
   例如：

   ```yaml
   dnsNames:
   - coder.dv.shopee.io
   - '*.coder.dv.shopee.io'
   ```

   这时会验证两次、产生两个 Challenge，但最后只有**一张**证书，SAN 里有两个名字。

2. **一个名字失败，整张证书失败**。  
   ACME 不会“先发一半”；所有 authorization 都 valid，Order 才会 `ready`，才会 finalize。

3. **`metadata.name` 不是域名**。  
   `Certificate/reposilite` 里的 `reposilite` 只是 Kubernetes 对象名；真正的域名在 `spec.dnsNames`。

4. **`dnsNames` 里的名字决定 TXT 查询名**：

   | `dnsNames` 里的名字 | DNS-01 查询名 |
   | --- | --- |
   | `mvn.dv.shopee.io` | `_acme-challenge.mvn.dv.shopee.io` |
   | `*.coder.dv.shopee.io` | `_acme-challenge.coder.dv.shopee.io`（去掉 `*.`） |
   | `1.ui.crdb.dv.shopee.io` | `_acme-challenge.1.ui.crdb.dv.shopee.io` |

5. **`dnsNames` 不是 `acmeDNS.host`，也不是 ACME `server`**。  
   后两个是“去哪里写/找谁签”，`dnsNames` 是“给哪些名字签”。

**[比方]** `dnsNames` 像办一张门禁卡时填的“要开通哪些房间”：

- 每个房间都要证明你有权限（验证）；
- 全部通过后，一张卡上印所有房间号（签发）；
- 有一个房间没通过，这张卡就办不下来。

本集群的 7 张 Certificate 一共覆盖 10 个 SAN，就是因为有的证书 `dnsNames` 里写了两个名字（基础域名 + wildcard）。

### B.1 阶段 0：controller 发现“该续期了”

Certificate 本身不会“感知”，是 controller 在 watch：

```text
controller 看到：
  now >= Certificate.status.renewalTime
```

然后做三件事：

1. 把 `Certificate.status.conditions[Issuing]` 置为 `True / Renewing`；
2. 准备下一把私钥，写入 `nextPrivateKeySecretName`（本集群是 `reposilite-jkd7g`）；
3. 创建 `CertificateRequest`。

此时**还没有**创建 Order/Challenge；也还没有写 TXT。

### B.2 阶段 1：创建 CertificateRequest

现场对象：

```text
CertificateRequest/reposilite-pqg25
namespace: reposilite
```

关键字段：

```yaml
spec:
  issuerRef:
    kind: ClusterIssuer
    name: letsencrypt
  request: <base64 CSR>
metadata:
  annotations:
    cert-manager.io/certificate-name: reposilite
    cert-manager.io/certificate-revision: '17'
    cert-manager.io/private-key-secret-name: reposilite-jkd7g
```

这个 CSR 里包含：

- 公钥（对应 `reposilite-jkd7g` 里的私钥）；
- `dnsNames`：`mvn.dv.shopee.io`；
- 申请者的签名。

**注意**：CSR 里没有私钥；私钥一直在 `nextPrivateKeySecretName`。

### B.3 阶段 2：创建 Order，请求的域名就是 dnsNames

CR controller 调用 ACME `newOrder`，把 `mvn.dv.shopee.io` 作为 identifier 发给 Let's Encrypt。

现场对象：

```text
Order/reposilite-pqg25-1419013056
```

关键字段：

```yaml
spec:
  dnsNames:
  - mvn.dv.shopee.io
  issuerRef:
    kind: ClusterIssuer
    name: letsencrypt
  request: <base64 CSR>
status:
  state: pending
  url: https://acme-v02.api.letsencrypt.org/acme/order/928333637/...
  finalizeURL: https://acme-v02.api.letsencrypt.org/acme/finalize/...
  authorizations:
  - identifier: mvn.dv.shopee.io
    initialState: pending
    wildcard: false
    challenges:
    - type: http-01
    - type: tls-alpn-01
    - type: dns-01
```

回答“请求了什么域名”：

> **Order 的 identifier 就是 `Certificate.spec.dnsNames`。**  
> 对 `reposilite` 来说，只有一个：`mvn.dv.shopee.io`。  
> 不是 `acmeDNS.host`，也不是 ACME `server`。

### B.4 阶段 3：创建 Challenge

LE 给每个 identifier 一个 authorization；Order controller 为它创建 Challenge。

现场对象：

```text
Challenge/reposilite-pqg25-1419013056-3871319568
```

关键字段：

```yaml
spec:
  dnsName: mvn.dv.shopee.io
  type: DNS-01
  wildcard: false
  token: <redacted>
  key: <redacted>       # 这就是要写进 TXT 的值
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
```

注意：

- `spec.dnsName` 才是“验证哪个域名”；
- `spec.issuerRef` 只是“用哪个 issuer/CA/账号”；
- `spec.key` 就是 TXT 值（已脱敏）；
- `spec.solver` 才是“往哪里写”。

### B.5 阶段 4：写 TXT（controller → acme-dns → PostgreSQL）

Challenge controller 调 solver 的 `Present`，做三件事：

1. 用 `ClusterIssuer` 的 solver 配置：
   - `acmeDNS.host` = `http://acmedns.cert-manager.svc.cluster.local`
   - `accountSecretRef` = `cert-manager/acme-dns` 的 `acmedns.json`
2. 从 `acmedns.json` 里找到 `mvn.dv.shopee.io` 对应的：
   - `username` / `password`
   - `subdomain`
   - `fulldomain`
   - `allowfrom`
3. 调 acme-dns：

```http
POST /update
Authorization: Basic <username:password>
Content-Type: application/json

{"subdomain": "<subdomain>", "txt": "<Challenge.spec.key>"}
```

> **不要把 `acmeDNS.host` 当成“TXT 的域名”。**
>
> - `http://acmedns.cert-manager.svc.cluster.local` 是**写 API 的地址**（Kubernetes Service 名）；
> - acme-dns 自己的 DNS zone 由 ConfigMap 里的 `domain = auth.dv.shopee.io` 决定；
> - 所以记录名是 `<subdomain>.auth.dv.shopee.io`，不是 `acmedns.cert-manager.svc.cluster.local`；
> - 公网验证器查的是 `_acme-challenge.<dnsName>`，通过 CNAME 指到 `<subdomain>.auth...`。

acme-dns 收到后：

```text
写 PostgreSQL
  → 记录 <subdomain>.auth.dv.shopee.io 的 TXT
```

**这里最关键的一句话：**

> **TXT 不是直接写在 `_acme-challenge.mvn.dv.shopee.io` 上，而是写在 acme-dns 的 `<subdomain>.auth.dv.shopee.io` 上。**  
> 公网 `_acme-challenge.mvn.dv.shopee.io` 通过 CNAME 指到它。

三个名字的关系：

```text
① 公网查询名：
   _acme-challenge.mvn.dv.shopee.io
        │ CNAME
        ▼
② acme-dns 的存储名 / fulldomain：
   5b5cad94-....auth.dv.shopee.io
        │ 由 acme-dns 读 PostgreSQL
        ▼
③ 真正的 TXT：
   "Challenge.spec.key 的值"
```

> **回顾时看这句**：`/update` 是“把新 TXT 交给 acme-dns”；`<subdomain>.auth...` 是 acme-dns 真正对外回答的 DNS 名；`_acme-challenge...` 是验证器查的名字，靠 CNAME 指到 `<subdomain>.auth...`。  
> 写 API 和查 DNS 不是同一个地址。完整的 CNAME → NS → A → NLB 链条见 7.11。

本集群的 `acmedns.json` 没有读，所以不能 100% 确认它映射到哪个 subdomain；但 Corefile 里 CNAME 指向的是 `5b5cad94...`，设计上应该一致。

> **CNAME 不变，TXT 变。**  
> 第一次接入配一次 CNAME；每次续期只用同一个 subdomain 覆盖 TXT。subdomain 从 `acmedns.json` 读，不是每次算的。  
> 固定的/变化的东西、三方对账，见 [7.10](#710-哪些是固定的哪些每次续期会变)。

### B.6 阶段 5：自检（正常流程）

写完后，controller 不会立刻通知 LE，而是先自检：

```text
用 8.8.8.8 / 1.1.1.1 查：
  _acme-challenge.mvn.dv.shopee.io TXT
```

因为 ClusterIssuer 配了 `cnameStrategy: Follow`，如果查询名是 CNAME，它会跟着到 `5b5cad94....auth.dv.shopee.io` 再查 TXT。

**成功时应该看到：**

```text
dig +short TXT _acme-challenge.mvn.dv.shopee.io @8.8.8.8
"<Challenge.spec.key 的值>"
```

也就是：查到的 TXT 值和 `Challenge.spec.key` 一致。

自检通过后，controller 才会进入下一步：通知 LE（Accept），见 B.7。

> **现场注记**：本集群当前不是这个结果——公网返回 NXDOMAIN，自检失败。具体证据和原因放在 [B.10](#b10-现场注记当前为什么卡住)，先不影响你理解正常流程。

### B.7 阶段 6：Accept + LE 验证（正常流程）

如果自检通过，controller 才会通知 LE：

```text
POST <Challenge.spec.url>
{}
```

LE 收到后，从**它自己的公网网络**查：

```text
_acme-challenge.mvn.dv.shopee.io TXT
```

LE 可能从多个递归解析器查，也可能跟 CNAME。它期望看到 `Challenge.spec.key`。

- 查到且匹配 → authorization `valid`；
- 查不到/不匹配 → Challenge `invalid`，reason 里是 ACME 的错误。

**自检和 LE 验证是两次不同的查询：**

| 验证 | 谁查 | 从哪里查 | 失败表现 |
| --- | --- | --- | --- |
| 自检 | controller | 8.8.8.8 / 1.1.1.1 | `pending` + `not yet propagated` |
| LE 验证 | Let's Encrypt | LE 自己的网络 | `invalid` + `incorrect TXT` / `NXDOMAIN` |

### B.8 阶段 7：finalize + 下载证书

所有 authorization 都 valid 后：

```text
Order.state = ready
```

controller 调 `finalizeURL`，提交 CSR：

```text
POST <Order.status.finalizeURL>
{"csr": "<base64 DER CSR>"}
```

LE 用 CA 私钥签证书，返回：

```text
Order.state = processing
  → Order.state = valid
  → certificate URL
```

controller 下载证书链：

```text
leaf + intermediate
```

写入：

```text
CertificateRequest.status.certificate
```

### B.9 阶段 8：写 Secret，更新 status

最后，issuing controller 把证书写进 Secret：

```text
Secret/reposilite/reposilite-tls
  tls.crt = leaf + intermediate
  tls.key = 私钥
  ca.crt  = CA 链（可选）
```

然后更新 Certificate：

```text
Ready=True
revision++（16 → 17）
notBefore / notAfter / renewalTime 重算
```

Ingress/Traefik 监听 Secret 变化，新 TLS 握手就会用新证书；通常不需要重启业务 Pod。

### B.10 现场注记：当前为什么卡住

> 这一节不是“正常流程”，是 2026-11-29 的现场状态；前面的 B.1–B.9 都是成功路径。

当前现场的自检结果：

```text
8.8.8.8 / 1.1.1.1 → NXDOMAIN
父域权威 → NXDOMAIN
实际 auth NS → 61u68o70...
Corefile NS → a2un3e1e...（NXDOMAIN）
```

所以自检失败，Challenge 保持：

```text
state=pending
presented=true
processing=true
reason=Waiting for DNS-01 challenge propagation:
       DNS record for "mvn.dv.shopee.io" not yet propagated
```

**注意**：`presented=true` 只说明 controller 认为“已经写了”；不证明公网能查到。

> **2026-12-06 核对补充**：`auth.dv.shopee.io` 的 NS 已经存在并指向 NLB；`<subdomain>.auth...` 是 acme-dns **动态回答**的记录，不会出现在父域记录列表里。当前第一断点更可能是 `_acme-challenge` CNAME 缺失；`a2un3e1e` 与 `61u68o70` 的差异是次要配置漂移。  
> 用 `dig @61u68o70.nlb.sgw.shopeemobile.com TXT <subdomain>.auth.dv.shopee.io +norecurse` 验证动态 TXT；返回 NXDOMAIN 才说明 subdomain 没注册或 TXT 没写进去。

| 阶段 | 现场状态 | 说明 |
| --- | --- | --- |
| 发现续期 | ✅ 已发生 | `Issuing=True / Renewing` |
| 准备私钥 | ✅ 已发生 | `nextPrivateKeySecretName` 存在 |
| 创建 CR | ✅ 已发生 | `reposilite-pqg25` |
| 创建 Order | ✅ 已发生 | `reposilite-pqg25-1419013056`，pending |
| 创建 Challenge | ✅ 已发生 | `reposilite-pqg25-...-3871319568` |
| 写 TXT | ✅/❓ 很可能已发生 | `presented=true`，但未读 DB 确认 |
| **自检** | ❌ **失败** | 公网 NXDOMAIN |
| Accept | ❌ 没走到 | 自检未过 |
| LE 验证 | ❌ 没走到 | 没有 LE invalid 记录 |
| finalize / 签发 | ❌ 没走到 | Order 仍 pending |
| 写 Secret | ❌ 没走到 | `revision` 不涨 |

### B.11 一张时序图

```mermaid
sequenceDiagram
    participant C as cert-manager controller
    participant K as Kubernetes API
    participant A as acme-dns
    participant P as PostgreSQL
    participant D as 公网 DNS
    participant L as Let's Encrypt
    participant S as TLS Secret

    C->>K: 创建 CertificateRequest
    C->>K: 创建 Order
    C->>K: 创建 Challenge
    C->>A: POST /update (subdomain, txt)
    A->>P: 写 TXT
    C->>D: 查 _acme-challenge TXT
    D-->>C: TXT（等于 Challenge.spec.key）
    Note over C,D: 自检通过
    C->>L: Accept
    L->>D: 查 TXT
    D-->>L: TXT
    L-->>C: authorization valid
    C->>L: finalize (CSR)
    L-->>C: 证书链
    C->>S: 写 tls.crt / tls.key
    C->>K: 更新 Certificate status
```

> **现场注记**：本集群当前在“查 _acme-challenge TXT”这一步得到 NXDOMAIN，所以 `Note over C,D: 自检通过` 没有发生；详见 [B.10](#b10-现场注记当前为什么卡住)。

### B.12 七个名字对照表（最容易混）

| 名字 | 例子 | 谁用 | 作用 |
| --- | --- | --- | --- |
| Certificate `dnsNames` | `mvn.dv.shopee.io` | Certificate | 要证书覆盖的域名 |
| Challenge `dnsName` | `mvn.dv.shopee.io` | Challenge | 这次验证哪个域名 |
| 公网查询名 | `_acme-challenge.mvn.dv.shopee.io` | CA/自检 | 查 TXT |
| acme-dns `fulldomain` | `5b5cad94-....auth.dv.shopee.io` | acme-dns/CNAME | TXT 的实际存储名 |
| `acmeDNS.host` | `http://acmedns.cert-manager.svc.cluster.local` | controller | 写 TXT 的 API |
| ACME `server` | `https://acme-v02.api.letsencrypt.org/directory` | controller | LE 的 ACME 目录 |
| `auth` NS | `61u68o70.nlb...` | 公网 DNS | `auth` 区的委派目标 |

#### B.12.1 这些长串 ID 不是“序号”

| 你看到的 | 是什么 | 能不能推断顺序/域名 |
| --- | --- | --- |
| `5b5cad94-a317-4747-bf7f-10ff05c23466` | **UUID**，acme-dns 注册时生成 | 不能；随机唯一，不是序号 |
| `61u68o70` | NLB 名字前缀，云平台生成 | 不能 |
| `reposilite-pqg25` | CertificateRequest 名，`pqg25` 是随机后缀 | 不能 |
| `reposilite-pqg25-1419013056` | Order 名，最后一段是 cert-manager 生成的对象后缀/ID | 不能 |
| `...-3871319568` | Challenge 名后缀/ID | 不能 |
| `acct/928333637` | Let's Encrypt 的 ACME 账号 ID | 不是证书序号 |
| `pvc-10249211-...` | PV 的 UUID | 不是序号 |

**怎么找它对应哪个域名？** 不要从名字猜：

- Challenge → 看 `spec.dnsName`；
- Order → 看 `spec.dnsNames` 和 `status.authorizations[].identifier`；
- CertificateRequest → 看 `spec.request` 或注解 `cert-manager.io/certificate-name`；
- Certificate → 看 `spec.dnsNames`。

UUID 的格式是 `8-4-4-4-12` 位十六进制，例如：

```text
5b5cad94 - a317 - 4747 - bf7f - 10ff05c23466
   8位      4位    4位    4位       12位
```

它没有“第几次”的含义，只是唯一标识。

### B.13 常见误解

| 误解 | 实际 |
| --- | --- |
| “每个域名一个 Certificate” | 一个 Certificate 可以有多个 `dnsNames` |
| “Certificate 自己感知续期” | controller 感知 |
| “前面的都成功才创建 Challenge” | Challenge 是 Order 处理的一部分，先创建再验证 |
| “ClusterIssuer 负责写 TXT” | controller 用 ClusterIssuer 的配置去写 |
| “TXT 写到 host/server” | 写到 `_acme-challenge.<dnsName>`，存储名是 `fulldomain` |
| “LE 写 Secret” | cert-manager 写 |
| “自检通过就等于 LE 验证通过” | 两次不同的查询，都要通过 |
| “TXT 存进 CoreDNS 配置” | 存在 acme-dns 的 PostgreSQL；CoreDNS 只转发/模板 |
| “subdomain 每次续期会变” | subdomain 注册时固定；每次变的是 TXT 值 |
| “每次续期要改 CNAME” | CNAME 首次配好就不动（除非换 subdomain） |
| “subdomain 是算出来的” | 从 `acmedns.json` 读出来的 |
| “`5b5cad94...` 是第几次申请” | 它是 UUID，不是序号 |

---

## 附：一句话总结

> **证书是“公钥的身份证”；ACME 是“自动办证”；DNS-01 是“在域名下留纸条”；acme-dns 是“代你保管纸条的信箱”；cert-manager 是“代办公司”。**
>
> **本集群的问题不是“不会办证”，而是“门卫找不到信箱”——公网 DNS 没有把 `_acme-challenge` 的查询送到集群里的 acme-dns。**
