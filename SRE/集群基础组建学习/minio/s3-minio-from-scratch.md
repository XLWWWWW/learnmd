# 从零理解 S3 与 MinIO

> 面向「第一次接触对象存储」的读者。目标不是背 API，而是建立**能自己推理**的模型：
> 为什么对象存储没有目录、为什么不能改名、`mc admin` 凭什么要凭据、
> 30 个 Pod 为什么坏 1 个不丢数据。
>
> 本文与本目录的 [`minio-operator-tenant.md`](minio-operator-tenant.md) 分工：
> 那篇讲「Kubernetes 里这些资源怎么连起来」，本篇讲「S3 / MinIO 本身是什么」。
>
> **标记约定**：**[原理]** = 协议或实现层的事实；**[本集群]** = 对应到 SG10 现场；
> **[待验证]** = 需要你自己查一下的。
>
> 图使用 Mermaid，GitHub / Obsidian / Typora / VS Code + Mermaid 插件可直接渲染。

---

## 目录

- [0. 三句话](#0-三句话)
- [1. 对象存储到底解决什么问题](#1-对象存储到底解决什么问题)
- [2. S3 是协议，不是产品](#2-s3-是协议不是产品)
- [3. 数据模型：bucket、object、key](#3-数据模型bucketobjectkey)
- [4. 一次请求的解剖](#4-一次请求的解剖)
- [5. 认证与授权：谁在管理谁](#5-认证与授权谁在管理谁)
- [6. 一致性与并发语义](#6-一致性与并发语义)
- [7. MinIO 怎么放数据：纠删码、set、pool](#7-minio-怎么放数据纠删码setpool)
- [8. 版本控制、生命周期、对象锁](#8-版本控制生命周期对象锁)
- [9. 加密、预签名 URL、匿名访问](#9-加密预签名-url匿名访问)
- [10. 性能直觉：什么会慢，为什么](#10-性能直觉什么会慢为什么)
- [11. 命令速查：我想干什么](#11-命令速查我想干什么)
- [12. 错误码与排障](#12-错误码与排障)
- [13. 本集群的域名与凭据对应](#13-本集群的域名与凭据对应)
- [14. 自测 10 问](#14-自测-10-问)

---

## 0. 三句话

1. **对象存储是「键值 + HTTP」**：一个 `key` 对应一整个对象，没有目录、没有 rename、没有 append。
2. **S3 是一个 HTTP API 规范**，MinIO 是它的一个实现；所有客户端（SDK、`mc`、Console）都只是在发 HTTP 请求。
3. **写成功 = 数据已经落到多块盘上**（不是缓存），所以「返回 200」是很强的承诺；也正因为如此，
   它做不了「改文件中间一个字节」这种操作。

---

## 1. 对象存储到底解决什么问题

三种存储不是替代关系，而是**访问模型**不同：

```mermaid
flowchart LR
    subgraph BLOCK["块存储"]
        A1["/dev/sdb"] --> A2["你自己格式化 + 挂载<br/>自己管文件系统"]
    end
    subgraph FILE["文件存储"]
        B1["NFS / SMB 共享"] --> B2["挂载成目录<br/>多个客户端共享路径"]
    end
    subgraph OBJ["对象存储"]
        C1["HTTP + S3 API"] --> C2["bucket + key<br/>不挂载，无目录树"]
    end
```

| 维度 | 块存储 | 文件存储 | 对象存储 |
| --- | --- | --- | --- |
| 访问方式 | 块设备（iSCSI、云盘） | 挂载路径（NFS/SMB） | HTTP API |
| 寻址 | 扇区 / LBA | 路径 + 文件名 | bucket + key |
| 能否改中间字节 | 能 | 能 | **不能**，整对象重写 |
| 元数据 | 文件系统自己管 | 有限（属主、权限、ACL） | 可自定义 KV（每个对象 2 KB 级） |
| 容量上限 | 单卷 GB~TB | 单文件系统 | 理论无上限（对象数、总容量） |
| 典型场景 | 数据库 | 共享办公文件、配置 | 图片/视频/备份/日志/数据湖 |

一句话：**块存储给操作系统用，文件存储给多人共享用，对象存储给程序用。**

对象存储的设计目标只有一个：**用便宜的机器和 HTTP，存海量不可变对象，并且能横向扩**。
为了这个目标，它主动放弃了 POSIX 的很多东西（下一节列表）。

---

## 2. S3 是协议，不是产品

**[原理]** S3（Simple Storage Service）本是 AWS 的一个产品，但它的 HTTP API 成了事实标准。
任何「说 S3 兼容」的服务，都实现了同一套语义：

| 实现 | 说明 |
| --- | --- |
| AWS S3 | 标准制定者 |
| **MinIO** | 兼容度最高的一批，本文主角 |
| Ceph RGW | Ceph 的对象网关 |
| 阿里云 OSS / 腾讯 COS / 华为 OBS | 大体兼容，细节有差异 |
| Wasabi / Backblaze B2 / Cloudflare R2 | 兼容 S3 的云存储 |

所以「用 S3」= **用 HTTP 调这几个动作**：

| HTTP | S3 操作 | 语义 |
| --- | --- | --- |
| `PUT /bucket/key` | PutObject | 整体写入/覆盖 |
| `GET /bucket/key` | GetObject | 整体读取（支持 Range） |
| `HEAD /bucket/key` | HeadObject | 只取元数据（大小、ETag、content-type） |
| `DELETE /bucket/key` | DeleteObject | 删除（幂等，删不存在的也返回 204） |
| `GET /bucket?list-type=2` | ListObjectsV2 | 按 key 字典序列出 |
| `POST /bucket/key?uploads` | CreateMultipartUpload | 开始分片上传 |
| `PUT /bucket/key?partNumber=N&uploadId=…` | UploadPart | 上传一片 |
| `POST /bucket/key?uploadId=…` | CompleteMultipartUpload | 合并 |

每个操作的具体路径、query 参数与报文样例见 [4.5](#45-原始-http可以直接对照抓包的样例)，可以直接与抓包对照。

MinIO 与 AWS 的差异主要在**扩展能力**（site replication、`mc admin`、Console），
核心 S3 语义一致。所以「换个 S3 后端」通常不用改业务代码，只改 endpoint 和凭据。

---

## 3. 数据模型：bucket、object、key

### 3.1 三层，就三层

```mermaid
flowchart TD
    S["MinIO 部署<br/>（一个集群）"] --> B1["bucket: images"]
    S --> B2["bucket: backups"]
    B1 --> O1["object: 2026/12/a.jpg<br/>（key 是一整串字符串）"]
    B1 --> O2["object: 2026/12/b.jpg"]
    O1 --> M["value（字节）<br/>+ user metadata<br/>+ system metadata<br/>+ tags / 版本"]
```

| 概念 | 是什么 | 约束 |
| --- | --- | --- |
| bucket | 顶层容器，类似「命名空间」 | 名 3~63 字符、小写、DNS 风格；**MinIO 里是集群内唯一** |
| object | 字节 + 元数据 | 单对象上限 5 TiB 量级 |
| key | 对象名，一整串 UTF-8 | 最长 1024 字节；**可以含 `/`，但不是目录** |

> ⚠️ 一个常见的误解：AWS 的 bucket 名是**全球**唯一的（因为 URL 里带域名）。
> MinIO 是**自己集群内**唯一，两个不同集群完全可以都有 `images`。

### 3.2 「目录」是假的

S3 里 `a/b/c.txt` 只是一个名字里带两个斜杠的对象。所谓「文件夹」是客户端用
**前缀（prefix）+ 分隔符（delimiter）** 模拟出来的：

```text
真实存储（扁平）：
  a/b/c.txt
  a/b/d.txt
  a/e.txt

你看到的目录树（客户端模拟）：
  a/
  a/b/
  a/b/c.txt
  a/b/d.txt
  a/e.txt
```

`ListObjectsV2(prefix="a/b/", delimiter="/")` 返回的是「下一层的公共前缀」，不是真实目录。
这意味着：

- **没有空目录**：删掉最后一个对象，「目录」自然消失；
- **没有 rename**：改 key 只能「复制成新 key + 删旧 key」；
- **没有硬链接、没有 inode、没有权限位**；
- 想要「目录对象」，可以塞一个 key 以 `/` 结尾的 0 字节对象，但那是约定，不是机制。

### 3.3 与文件系统对照（背下来能省很多坑）

| 你习惯的操作 | 对象存储里怎么做 | 代价 |
| --- | --- | --- |
| `mkdir` | 不存在；直接写 key | 无 |
| `mv a b` | CopyObject + DeleteObject | **O(对象大小)**，大文件很慢 |
| `echo >> file` | 不支持追加，只能重写整个对象 | 大对象代价高 |
| `sed -i` 改一行 | 下载 → 修改 → 上传 | 同上 |
| `chmod` | 用 bucket policy / IAM policy 控制 | 粒度是 API 动作，不是文件位 |
| `ls -l` | ListObjectsV2（最多 1000 个/页） | 大桶 list 慢 |
| `df -h` | `mc du` / `mc admin info` | 口径不同（见 operator 那篇 7.4） |
| 文件锁 | **没有锁** | 并发写同一个 key 是 last-writer-wins |

---

## 4. 一次请求的解剖

### 4.1 PUT：从客户端到磁盘

```mermaid
sequenceDiagram
    participant C as 客户端（SDK / mc）
    participant E as 入口（LB / Ingress / Service）
    participant M as MinIO 成员
    participant D as 多块盘

    C->>C: 1. 计算 SigV4 签名（用 secret 派生密钥）
    C->>E: 2. PUT /bucket/key + 签名头
    E->>M: 3. 转发到某个成员（任一成员都能接）
    M->>M: 4. 校验签名、策略、bucket 是否存在
    M->>M: 5. 纠删码分片（k 数据 + m 校验）
    M->>D: 6. 并行写各分片（要满足 write quorum）
    D-->>M: 7. 各盘确认
    M-->>C: 8. 200 + ETag
```

三个关键点：

1. **任一成员都能接请求**（无中心网关），所以 Service 后面可以直接挂 30 个 Pod；
2. **200 代表已达 quorum**，不是「进队列了」——写成功就能立刻读到；
3. 返回的 `ETag` 通常不是你以为的「文件 MD5」（见 4.3）。

### 4.2 GET、HEAD、404 与 403

- `GET` 需要 **read quorum** 个分片（通常是数据块数），少到不够就报 `XMinioStorageFull`/`read quorum` 类错误；
- `HEAD` 只返回元数据，**不带 body**，适合判断对象是否存在、多大；
- **不存在** → `404 NoSuchKey`；**无权限** → `403 AccessDenied`。

> **[原理]** 安全实践里常有「把 403 伪装成 404」的做法，避免攻击者通过错误码探测 bucket 是否存在。
> 所以看到 404 不一定是「没有」，也可能是「没权限」。排障时先确认凭据。

**「直接拿 URL 下载」到底能不能行**，取决于三件事：

| 场景 | 结果 |
| --- | --- |
| 浏览器/`curl` 裸开 `http://…/bucket/key` | **403**（没有签名），不要误判成文件不存在 |
| bucket 设为匿名可读（`mc anonymous set download`） | 200，但整个桶对外公开，慎用 |
| 带预签名参数的 URL（9.2） | 200，且可限制有效期 |
| SDK / `mc cp` / `aws s3 cp` | 200（客户端帮你签名） |

拿到 200 之后，浏览器是「预览」还是「下载」由对象自己的 `Content-Type` 决定；
想强制下载而不改对象，可以在 URL 上加 `response-content-disposition=attachment`。
另外两个常用的 query 参数：

```text
GET /bucket/key?versionId=<id>                     # 指定历史版本（开版本控制才有）
GET /bucket/key?response-content-type=text/plain   # 临时改返回的 Content-Type
```

大文件下载靠 `Range: bytes=…` 分块（4.5 ②），断点续传、多线程下载都是这个机制，**不是**「从中间继续写」。

### 4.3 分片上传（multipart）

大对象必须分片，原因不是「协议限制」，而是**失败重传成本**：

```mermaid
flowchart LR
    A["1. InitiateMultipartUpload<br/>拿到 uploadId"] --> B["2. 并发上传 N 个 part<br/>每片 5 MiB ~ 5 GiB"]
    B --> C["3. CompleteMultipartUpload<br/>列出 part 编号与 ETag"]
    C --> D["服务端合并成对象"]
```

规则（**[原理]**，牢记）：

| 规则 | 值 | 后果 |
| --- | --- | --- |
| 每片大小 | 5 MiB ~ 5 GiB（**最后一片**可小于 5 MiB） | 切片太小会被拒；切片太大并发度低 |
| 最多片数 | 10,000 | 单对象上限 × 片数 = 5 TiB 量级 |
| ETag | `<md5(每个part的md5拼接)>-<片数>`，形如 `abc…-7` | **带 `-N` 的 ETag 不是对象 MD5** |
| 未完成的 upload | 会占存储，需要 `AbortMultipartUpload` 或生命周期清理 | 见「残留分片」故障 |

`mc` 默认会自动用分片上传大文件，所以你可能从没手动调过这些 API。

### 4.4 为什么「小对象」是个问题

每个对象都有固定开销：元数据、纠删码、目录项、每盘一次写。
1 KiB 的对象写到 30 盘上，**元数据比数据还大**。经验值：

| 对象大小 | 表现 |
| --- | --- |
| < 128 KiB | 元数据开销显著，吞吐和容量都被放大 |
| 1 MiB ~ 64 MiB | 比较舒服 |
| > 100 MiB | 建议分片 + 并发，单流打不满 |

---

### 4.5 原始 HTTP：可以直接对照抓包的样例

路径与参数名由 **S3 规范**固定，客户端库只是替你拼字符串。会变的地方只有三处：

1. **bucket 放在哪**：path-style（MinIO 默认，`/bucket/key`）还是 virtual-host（`bucket.host/key`）；
2. **签名里的 region**：MinIO 默认 `us-east-1`，必须与服务端一致，否则 `SignatureDoesNotMatch`；
3. **扩展能力**：site replication、`/minio/admin/v3/...` 的 Admin API 都不在 S3 规范里。

下面的例子全部按 MinIO 默认（path-style、us-east-1）写，`<AK>`/`<SK>`/`<hex>` 是占位符。
**Authorization 头在真实请求里是一整行**，示例里折行只为可读。

**① 上传对象**（`x-amz-meta-*` 是自定义元数据，键会被小写）

```http
PUT /images/2026/12/a.jpg HTTP/1.1
Host: minio.minio-tenant.svc.cluster.local:80
x-amz-date: 20261205T090000Z
x-amz-content-sha256: 9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08
x-amz-meta-owner: team-a
Content-Type: image/jpeg
Content-Length: 34816
Authorization: AWS4-HMAC-SHA256 Credential=<AK>/20261205/us-east-1/s3/aws4_request,
               SignedHeaders=content-length;content-type;host;x-amz-content-sha256;x-amz-date;x-amz-meta-owner,
               Signature=<hex>

<34816 字节的二进制 body>
```

```http
HTTP/1.1 200 OK
ETag: "3b1c4f4a1b9e0f5b3a7c2d1e8f9a0b6c"      # 单段上传时通常 = 内容 MD5（带引号）
x-amz-request-id: 17A2B3C4D5E6F708
```

**② 范围读取 + HEAD + 删除**

```http
GET /images/2026/12/a.jpg HTTP/1.1
Host: minio.minio-tenant.svc.cluster.local:80
Range: bytes=0-1023
x-amz-date: 20261205T090100Z
x-amz-content-sha256: e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855
Authorization: AWS4-HMAC-SHA256 Credential=<AK>/20261205/us-east-1/s3/aws4_request,
               SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, Signature=<hex>
```

```http
HTTP/1.1 206 Partial Content
Content-Range: bytes 0-1023/34816
Content-Length: 1024
ETag: "3b1c4f4a1b9e0f5b3a7c2d1e8f9a0b6c"
```

```http
HEAD /images/2026/12/a.jpg HTTP/1.1        # 只返回头，无 body；用来判断存在/大小/ETag
Host: minio.minio-tenant.svc.cluster.local:80
...

HTTP/1.1 200 OK
Content-Length: 34816
```

```http
DELETE /images/2026/12/a.jpg HTTP/1.1      # 幂等：删不存在的也返回 204
Host: minio.minio-tenant.svc.cluster.local:80
...

HTTP/1.1 204 No Content
```

**③ 列对象（模拟目录靠 prefix + delimiter）**

```http
GET /images?list-type=2&prefix=2026/12/&delimiter=/&max-keys=1000 HTTP/1.1
Host: minio.minio-tenant.svc.cluster.local:80
x-amz-date: 20261205T090200Z
x-amz-content-sha256: e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855
Authorization: AWS4-HMAC-SHA256 Credential=<AK>/20261205/us-east-1/s3/aws4_request,
               SignedHeaders=host;x-amz-content-sha256;x-amz-date, Signature=<hex>
```

```text
HTTP/1.1 200 OK
Content-Type: application/xml

<ListBucketResult>
  <Name>images</Name>
  <Prefix>2026/12/</Prefix>
  <KeyCount>2</KeyCount>
  <IsTruncated>false</IsTruncated>
  <!-- 真实对象 -->
  <Contents>
    <Key>2026/12/a.jpg</Key><Size>34816</Size>
    <ETag>"3b1c4f4a1b9e0f5b3a7c2d1e8f9a0b6c"</ETag>
  </Contents>
  <!-- 只有带 delimiter 时才会出现「子目录」 -->
  <CommonPrefixes><Prefix>2026/12/sub/</Prefix></CommonPrefixes>
</ListBucketResult>
```

> 翻页参数是不透明的：响应给 `<NextContinuationToken>`，下次请求原样带 `continuation-token=...`，
> **不要自己拼 key 当游标**。`max-keys` 上限 1000。

**④ 分片上传的四步**

```http
# 1) 初始化：注意是 POST + ?uploads（空值）
POST /backups/db-2026-12-05.tar?uploads HTTP/1.1
Host: minio.minio-tenant.svc.cluster.local:80
...

HTTP/1.1 200 OK
Content-Type: application/xml

<InitiateMultipartUploadResult>
  <Bucket>backups</Bucket><Key>db-2026-12-05.tar</Key>
  <UploadId>2~kQ9x...</UploadId>            <!-- 后续每一步都要带 -->
</InitiateMultipartUploadResult>
```

```http
# 2) 上传第 N 片：PUT + partNumber + uploadId
PUT /backups/db-2026-12-05.tar?partNumber=1&uploadId=2~kQ9x... HTTP/1.1
Host: minio.minio-tenant.svc.cluster.local:80
Content-Length: 67108864                  # 64 MiB，必须 ≥ 5 MiB（最后一片除外）

HTTP/1.1 200 OK
ETag: "5d41402abc4b2a76b9719d911017c592"   # 这一片的 ETag，Complete 时要用
```

```http
# 3) 完成：POST + uploadId，body 是片清单（XML）
POST /backups/db-2026-12-05.tar?uploadId=2~kQ9x... HTTP/1.1
Host: minio.minio-tenant.svc.cluster.local:80
Content-Type: application/xml

<CompleteMultipartUpload>
  <Part><PartNumber>1</PartNumber><ETag>"5d41..."</ETag></Part>
  <Part><PartNumber>2</PartNumber><ETag>"8e02..."</ETag></Part>
</CompleteMultipartUpload>

HTTP/1.1 200 OK
ETag: "c2f1...-2"                         # 注意末尾的 -2：片数，不是 MD5
```

```http
# 4) 放弃：DELETE + uploadId（不清理会一直占空间）
DELETE /backups/db-2026-12-05.tar?uploadId=2~kQ9x... HTTP/1.1
```

**⑤ 复制对象**（`mv` 就是「复制 + 删除」，没有原子的 rename）

```http
PUT /images/2026/12/b.jpg HTTP/1.1
Host: minio.minio-tenant.svc.cluster.local:80
x-amz-copy-source: /images/2026/12/a.jpg    # 源对象（以 / 开头，可带 ?versionId=）
...

HTTP/1.1 200 OK
<CopyObjectResult><ETag>"..."</ETag></CopyObjectResult>
```

**⑥ 预签名 URL**（凭据不进请求，签名进 query）

```text
GET /images/2026/12/a.jpg
    ?X-Amz-Algorithm=AWS4-HMAC-SHA256
    &X-Amz-Credential=<AK>%2F20261205%2Fus-east-1%2Fs3%2Faws4_request
    &X-Amz-Date=20261205T090300Z
    &X-Amz-Expires=3600
    &X-Amz-SignedHeaders=host
    &X-Amz-Signature=<hex>
```

**⑦ bucket 级操作**（容易记混）

```http
PUT    /images        → 创建 bucket（幂等：已存在也 200）
HEAD   /images        → bucket 是否存在（404 代表没有）
DELETE /images        → 删 bucket（必须先是空的，否则 409 BucketNotEmpty）
GET    /images?location → 查 region
```

三个实践提醒：

- **key 必须 URL 编码**：空格用 `%20`（不是 `+`，path 里 `+` 是字面加号）；`/` 保留作分隔符。
- **`Content-MD5` 是可选的完整性校验**（base64），MinIO 支持；有它就能在写入前拒绝坏数据。
- **Admin API 不是 S3 API**：`mc admin` 走的是 `/minio/admin/v3/...`，S3 SDK 调不到——
  这就是「能读写对象」≠「能退役 pool」的协议层原因。

## 5. 认证与授权：谁在管理谁

这是你上一个问题（「`mc admin` 凭什么能管整个 MinIO」）的完整答案。

### 5.1 为什么不是「用户名密码」

**[原理]** S3 用的是 **access key + secret key + 请求签名（SigV4）**：

```mermaid
flowchart LR
    A["secret key（只在客户端）"] --> B["派生签名密钥<br/>HMAC-SHA256"]
    B --> C["对请求（方法/路径/头/时间）签名"]
    C --> D["Authorization 头带 access key + 签名"]
    D --> E["服务端用同一 secret 重算<br/>一致则通过"]
```

- **secret 永远不上网**，所以抓包看不到；
- 签名里带**时间戳**，偏差超过 15 分钟会 `RequestTimeTooSkewed`；
- 同一个请求换个 header、改个路径，签名就失效——防篡改。

### 5.2 四种身份：先分清「身份」和「权限」

两个概念别混：

- **身份（identity）** = 一对 `access key + secret key`，回答「你是谁」；
- **权限（policy）** = 一份 JSON 规则，回答「你能做什么」。

MinIO 只有三种身份来源 + 匿名，所谓「角色」在日常口语里指的是「身份 + 绑定的 policy」，
**MinIO 没有 AWS 那种可切换的 role**，你能建的只有 user / group / service account。

| 身份 | 从哪里来 | 凭据存在哪 | 能不能被限制 | 典型用途 |
| --- | --- | --- | --- | --- |
| **root** | 启动环境变量 `MINIO_ROOT_USER/PASSWORD` | K8s Secret `default-secret` | ❌ 不能，天然全权 | 开局、救援、建第一个用户 |
| **IAM user** | `mc admin user add`，或 `Tenant.spec.users` | MinIO 内部（密码哈希） | ✅ 由 policy 决定 | 人/团队账号 |
| **service account** | `mc admin svcacct add` | MinIO 内部 | ✅ 继承父用户，只能更窄 | 应用、脚本 |
| **anonymous** | 不带凭据 | 无 | ✅ 由 bucket policy 决定 | 公开读（慎用） |

```mermaid
flowchart TB
    root["root 用户<br/>来自 default-secret"] -->|"绕过 policy"| all["全部 S3 + Admin 动作"]
    user["IAM user"] --> pol["policy / group"]
    sa["MinIO service account"] -->|"挂在父 user 下，只能收窄"| user
    anon["anonymous"] --> bpol["bucket policy"]
```

#### root：就是 `default-secret` 里那对 key

你的理解是对的，但要把「谁的值」说清楚：

```mermaid
flowchart LR
    CR["Tenant.spec.credsSecret<br/>= default-secret"] --> SEC["K8s Secret default-secret<br/>键: accesskey / secretkey"]
    SEC --> ENV["Pod 环境变量<br/>MINIO_ROOT_USER / MINIO_ROOT_PASSWORD"]
    ENV --> ROOT["MinIO root 用户"]
```

- **它是 MinIO 的用户，不是 Kubernetes 的身份**；`default-secret` 只是「存放位置」；
- 因此有两层权限，经常被混淆：
  - 谁能**读**这个 Secret → 由 **K8s RBAC** 决定（本次采集的 Viewer 读不到，就是这个原因）；
  - 拿到 key 能**做什么** → 由 **MinIO** 决定（root = 一切，无法收窄）。
- root 不能改名、不能禁用、不能被 policy 限制；换密码等于改 Secret + 让 MinIO 重新加载
  （本集群走 Operator，**具体重启行为 [待验证]**）；
- 所以 root 只用于开局和救援，日常运维应当建一个 admin 用户（或 service account）。

#### IAM user：不是「角色」，是一个带 policy 的账号

```bash
mc admin user add local alice 'S3cr3t-Passw0rd!'        # 建人
mc admin policy attach local readwrite --user alice     # 挂内置策略
mc admin user list local                                # 看有哪些人
mc admin user disable local alice                       # 临时停用（比删更安全）
```

- **新用户默认没有任何权限**，必须 attach policy 或加入 group；
- 密码只在创建时设置，MinIO 存哈希，**忘了只能重设**；
- 本集群里 `Tenant.spec.users` 已经声明了一个用户（`default-user-0`），
  它的凭据由 Operator 生成在同名 Secret 里 [证据：Tenant spec 与 Secret 引用关系]；
- 但**后续加人不需要改 CR**：日常增删用户走 `mc admin`，CR 只管「初始那几个人」。

#### service account：一个应用一把钥匙（下一节单独讲）

#### anonymous：默认关闭

```bash
mc anonymous set download local/images    # ⚠️ 整个 bucket 变成公开可读
mc anonymous get local/images             # 审计时先看这个
```

公开读是最常见的泄露来源；需要对外分享时优先用**预签名 URL**（见 9.2）。

> **这些身份存在哪？** 在 MinIO 内部（各盘的 `.minio.sys/config`），**不在 Kubernetes 的 etcd 里**。
> 所以 `kubectl get secret` 只能看到 root 和初始用户的凭据，看不到你后来用 `mc` 建的 user/svcacct。
> 备份/迁移 IAM 需要单独导出（新版本 mc 提供 `mc admin cluster iam export`，本环境是否支持 [待验证]）。

### 5.3 service account 不是 Kubernetes 的 ServiceAccount

名字撞了，但完全是两回事：

| 维度 | MinIO service account | K8s ServiceAccount |
| --- | --- | --- |
| 所属系统 | MinIO（对象存储） | Kubernetes（API Server） |
| 本质 | 挂在某个 MinIO user 下的**第二套 access key** | 一个 K8s 对象，Pod 用它换 JWT |
| 凭据形式 | access key + secret key | 短期 JWT token（projected volume） |
| 控制什么 | 能不能读/写 bucket、能不能调 Admin API | 能不能 get/list/patch K8s 资源 |
| 权限来源 | 父用户的 policy ∩ 可选的内联 policy | RoleBinding / ClusterRoleBinding |
| 怎么吊销 | `mc admin svcacct rm` | 删 SA、删绑定、换 token |
| 界面上在哪 | `1.mc.dv` 的 Identity → Service Accounts | `kubectl get sa` |

**「不能超过父用户」的准确含义**是**交集**：

```mermaid
flowchart LR
    U["IAM user: app-readonly<br/>policy = 只读 images"] --> S1["svcacct A<br/>无额外 policy"]
    U --> S2["svcacct B<br/>额外 policy = 只允许 images/logs/*"]
    S1 --> R1["最终 = 只读 images"]
    S2 --> R2["最终 = 父 ∩ 子<br/>只能更窄，不能更宽"]
```

所以给应用开权限的顺序是：**先建一个有合适权限的 user，再给每个应用建一个 svcacct**。
不能跳过父用户直接给 svcacct「更大的权限」。

**为什么要用它**（而不是让应用直接用 user 的 key）：

| 好处 | 说明 |
| --- | --- |
| 隔离爆炸半径 | 10 个应用 10 把钥匙，泄露一个只吊销一个 |
| 长期凭据不外流 | 应用只拿到自己的 AK/SK，父用户的凭据留在管人手里 |
| 可以更窄 | 同一个 user 下，A 应用只读、B 应用只写某个前缀 |
| 可以自动过期 | `--expiry 720h`，到期即失效 |
| 轮换成本低 | 建新的 → 改 Secret → 验证 → 删旧的，全程不用停服务 |

**它没有「用户名 + 密码」**。IAM user 是 `access key = 用户名`、`secret = 密码`（Console 登录也用这一对）；
而 svcacct 只有一对**随机生成的 AK/SK**，没有名字、不在 `mc admin user list` 里、也不用于 Console 登录——
它纯粹是「某个用户派生出来的 API 凭据」。

命令里的三个参数别混淆：

```bash
# 参数顺序：add <alias> <父用户> [flags]
#   local        = 集群入口（alias）
#   app-readonly = 父用户，必须是已存在的 IAM user
#   --name       = 给人看的标签，不是用户名
#   --policy     = 可选，与父 policy 取交集
#   --expiry     = 可选，到期自动失效
mc admin svcacct add local app-readonly \
  --name orders-api \
  --expiry 720h \
  --policy ./orders-only.json

# 返回一次 AK/SK，之后再也查不到 → 立刻写进 Secret
#   Access Key: 8f3c...（随机串，可用 --access-key 自己指定）
#   Secret Key: ...

mc admin svcacct ls local app-readonly   # 列这个父用户名下的
mc admin svcacct rm local <access-key>   # 按 AK 删，删完立即失效
```

请求进来时，MinIO 是这样判定权限的：

```mermaid
sequenceDiagram
    participant APP as 应用（svcacct 的 AK/SK）
    participant M as MinIO
    APP->>M: 请求 + SigV4 签名
    M->>M: 用 AK 查出记录：父用户 + 内联 policy
    M->>M: 取父用户的 policy 集合
    M->>M: 两边都 Allow 才放行（交集）
    M-->>APP: 200 / 403 AccessDenied
```

所以「和 IAM user 有没有关系」有明确答案：**有关系，而且是强绑定**——
命令的第 2 个位置参数就是父用户；删父用户，其下所有 svcacct 一起失效。

轮换的标准动作：

```mermaid
sequenceDiagram
    participant A as 管理员
    participant M as MinIO
    participant APP as 应用

    A->>M: 给同一个 user 建 svcacct v2
    M-->>A: 返回 AK/SK（仅此一次）
    A->>APP: 更新 Secret，滚动重启
    APP->>M: 用 v2 读写（验证通过）
    A->>M: 删除 v1
```

四个常见误解：

1. ❌ 「svcacct 是独立用户」——不是，它必须挂在一个 user 下，删父用户则全部失效；
2. ❌ 「创建时能选更大的权限」——不能，只能等于或小于父用户；
3. ❌ 「secret 丢了能再查」——不能，只能删掉重建；
4. ❌ 「能用它登录 Console / 当人用账号」——它的定位是 API 凭据，人用账号请建 IAM user。

### 5.4 policy 长什么样

**[原理]** MinIO 的 policy 是 IAM 风格 JSON：

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject"],
      "Resource": ["arn:aws:s3:::images/*"]
    },
    {
      "Effect": "Allow",
      "Action": ["s3:ListBucket"],
      "Resource": ["arn:aws:s3:::images"]
    }
  ]
}
```

注意最后一条：**`ListBucket` 的资源是 bucket 本身（不带 `/*`）**，
而对象操作的资源是 `bucket/*`。这是最容易写错的地方。

`mc admin` 的管理命令则是另一套动作名（如 `admin:ServerInfo`、`admin:Decommission`），
所以「能读写对象」和「能退役 pool」是**完全不同的授权**。

### 5.5 `mc alias` 里到底存了什么

```bash
mc alias set local http://minio.minio-tenant.svc.cluster.local:80 "$AK" "$SK"
```

**[原理]** 它把 `endpoint + access key + secret` 写进 `~/.mc/config.json`（明文，权限 600）。
后果：

- 在临时 Pod 里配的 alias，**Pod 一退就没了**（这是好事，也是「别在 Pod 里配」的原因之一）；
- 生产建议用 `MC_HOST_<alias>` 环境变量（形如 `http://AK:SK@host`），从 Secret 注入；
- 拿到 `~/.mc/config.json` 就等于拿到凭据，容器镜像里不要打进去。

### 5.6 典型权限错误与含义

| 报错 | 含义 | 排查方向 |
| --- | --- | --- |
| `InvalidAccessKeyId` | access key 不存在 | 拼写、alias 用错、用户被删 |
| `SignatureDoesNotMatch` | 签名不一致 | secret 错、代理改了 header、时钟偏差 |
| `AccessDenied` | 认证过了但没权限 | policy 缺 action/resource |
| `RequestTimeTooSkewed` | 时间偏差 > 15 min | NTP |
| `NoSuchBucket` | bucket 名错或不存在 | 是不是连到别的集群了 |

---

## 6. 一致性与并发语义

| 行为 | 语义 | 注意 |
| --- | --- | --- |
| 写后读 | **强一致**：200 之后立刻能读到 | 跨成员、跨 pool 也一样 |
| 覆盖写 | 原子替换，**last-writer-wins** | 没有锁、没有 CAS |
| 删除 | 立即不可见（开版本控制则变成删除标记） | 删不存在的对象也返回成功 |
| List | 强一致 | 但**不保证顺序稳定**（按 key 字典序分页） |
| 并发改同一对象 | 后完成者胜出，**不会冲突报错** | 需要业务自己做版本或锁 |

因此：

- **不要**用「读-改-写」实现计数器（会丢更新）；
- 需要互斥就用外部系统（Redis/etcd/DB），S3 没有锁；
- 「事务」只能靠业务层：写临时 key → 校验 → 复制到最终 key（原子可见）。

---

## 7. MinIO 怎么放数据：纠删码、set、pool

### 7.1 三层结构

```mermaid
flowchart TB
    P["pool（容量单元）<br/>一组同构成员"] --> S["set（冗余单元）<br/>一组盘，通常是 4~16 块"]
    S --> D["drive（一块盘 / 一个卷）"]
    D --> X["xl.meta + part.1<br/>（数据分片 + 元数据）"]
```

**[原理]** 对象被切成 `k` 个数据片 + `m` 个校验片，写到同一个 set 的不同盘上：

```text
对象 100 MiB，set = 16 盘，k=12，m=4
 ┌───┬───┬───┬───┬───┬───┬───┬───┬───┬───┬───┬───┬───┬───┬───┬───┐
 │D1 │D2 │D3 │D4 │D5 │D6 │D7 │D8 │D9 │D10│D11│D12│P1 │P2 │P3 │P4 │
 └───┴───┴───┴───┴───┴───┴───┴───┴───┴───┴───┴───┴───┴───┴───┴───┘
   读需要 12 个（任意组合）  写需要 13 个（data+1）
   可以同时坏 4 块仍能读
```

| 量 | 含义 |
| --- | --- |
| `m`（parity） | 容错盘数：可同时坏 m 块仍可读 |
| `k = N - m` | 数据盘数：可用容量约 `k/N` |
| read quorum | = k |
| write quorum | = k + 1（MinIO 用「多写一块」保证写后读不串旧分片） |

> **[原理]** 因为是「任意 k 块就能恢复」，所以坏盘恢复（heal）只需要读其余盘重建那一块，
> 不是整盘 RAID 重建；而且**跨节点**，不是同一台机器上的盘。

**关键：一个对象只落在「一个 set」里，不是落在整个 pool 的所有盘上。**

以现场的「30 块盘、1 个 pool」为例，MinIO 会把它切成若干个 set（每个 set 的盘数在 2~16 之间、
且能整除 30）：一种切法是 **2 个 set × 15 盘**：

```text
                      pool-0（30 个 drive = 30 个 PVC）
        ┌──────────────────────────────┐   ┌──────────────────────────────┐
        │ set A：15 盘                  │   │ set B：15 盘                  │
        │  EC:4 → 11 数据 + 4 校验       │   │  同样 11+4                    │
        └──────────────────────────────┘   └──────────────────────────────┘
                     ▲                                    ▲
        object=a.jpg 的 15 个分片放这里      object=b.jpg 的 15 个分片放这里
        （b.jpg 跟 set A 一点关系都没有）
```

三个直接推论：

1. **只有一半的盘装 a.jpg 的分片**，另外 15 个盘装的是别的对象；
2. 「最多坏 4 块」是**每个 set 内**的口径，不是「整个 pool 随便坏 4 台」——
   如果你坏掉的 4 块恰好都在 set A，set A 就正好到边界；
3. 小对象也一样：1 KB 的对象同样被切成 `k+m` 片、散在同一个 set 的 15 块盘上，
   只不过小到一定程度（约 128 KiB 以下）会**内联进 `xl.meta`**，不单独存 `part.1` 文件；
   分片逻辑不变，所以「小对象开销大」不会因此消失。
4. 对象进入哪个 set，由**对象名（key）的哈希**决定，写入后基本固定

> **[待验证]** 现场到底是 2×15 还是 3×10 等切法，本次没有读到 set 明细。
> 一个间接线索：status 里出现 `writeQuorum: 11`，与「15 盘 set + EC:4（11 数据 + 4 校验）」相吻合，
> 但**不能**据此断言布局。用一条命令就能确认：
>
> ```bash
> mc admin info local        # 输出里有 Erasure sets / Drives per erasure set
> ```

### 7.2 为什么 pool 不是「副本」

```mermaid
flowchart LR
    W["写入一个新对象"] --> Q{"选哪个 pool？"}
    Q -->|"按剩余空间"| P1["pool-0"]
    Q -->|"按剩余空间"| P2["pool-1"]
    P1 --> A["对象完整地存在于 pool-0 的某个 set 里"]
    P2 --> B["另一个对象完整地存在于 pool-1 的某个 set 里"]
```

- 一个对象**只属于一个 pool**（不跨 pool 复制）；
- 30 个成员 ≠ 30 份副本，而是「一个对象的 30 个分片分布在不同成员上」；
- 所以「加 pool」只是扩容量，**不会**让已有数据多一份。

### 7.3 healing

- 写成功后如果某盘掉线，MinIO 标记为 `offline`，并在扫描（scanner）时**自动 heel**；
- 也可以手动 `mc admin heal -r local/bucket`；
- heal 过程读多写多，会和业务抢 IO——大集群 heal 往往要跑很久；
- 判断是否 heal 完成，看 `mc admin info` 的 `healing` 状态和 set 明细，而不是看 Pod Ready。

### 7.4 与 RAID 的对比（常见误解）

| 维度 | RAID（本地） | MinIO 纠删码（跨节点） |
| --- | --- | --- |
| 冗余范围 | 一台机器内的盘 | 跨 4~16 个成员 |
| 单机故障 | 整机挂了数据不可用 | 仍可用（只要够 quorum） |
| 重建粒度 | 整盘 | 单个分片（heal） |
| 能否扩容量 | 换大盘或加盘，难 | 加 pool |

### 7.5 为什么 pool 的拓扑「改不得」

这是最容易误解的一步：**没有「改个盘数，MinIO 自动把数据重新分布」这回事。**

**[原理]** pool 的盘数在第一刻就决定了它的布局，并被写进每块盘的元数据：

```mermaid
flowchart TB
    N["pool 有 N 个 drive"] --> L["启动时计算布局<br/>切成若干 set，每 set 固定 k+m"]
    L --> F["写进每块盘的 format.json / xl.meta<br/>（我属于哪个 pool、哪个 set、set 多大）"]
    F --> H["对象名哈希决定它进哪个 set"]
    H --> R["所以：对象 ↔ set 的映射在写入时就固定了"]
```

推论：

| 你的操作 | 实际发生什么 | 数据会重分布吗 |
| --- | --- | --- |
| 改 `servers` 30 → 31 | 多出一个新盘；与盘上记录的布局不一致 | ❌ 不重分布，通常表现为成员起不来/布局校验失败 |
| 改 `servers` 30 → 29 | 少一个成员，那个 set 永久少一块 | ❌ 不重分布，只剩「降级」或「不可读」 |
| 改 parity（如 EC:4 → EC:2） | 只影响**新写入**的对象 | ❌ 已有对象要重写才生效 |
| 加一个 pool | 新对象可能落到新 pool | ❌ 老对象原地不动 |

换句话说：**分片数（k+m）由 set 大小决定，不随成员数变化**；
而 set 布局一变，旧对象「第几片在哪块盘」的映射就对不上了。

真正会**搬动已有数据**的，只有三个机制，而且都要显式触发：

| 机制 | 搬什么 | 触发方式 |
| --- | --- | --- |
| decommission | 整个 pool 的对象 → 其他 pool | `mc admin decommission start` |
| replication | 对象（含版本）→ 另一个部署 | `mc replicate add` |
| heal | 只重建**缺失的分片**，不搬对象 | 自动扫描 / `mc admin heal` |

heal 特别容易被误会成「重新平衡」：它只负责把丢掉的第 N 片从其他片算回来，
**对象的归属（在哪个 set、哪个 pool）不会因为 heal 而改变**。

> 所以「扩 pool-0 / 缩 pool-0」在 MinIO 里都不是合法操作：
> **扩 = 加新 pool，缩 = decommission 整个 pool**。
> 想改已有 pool 的盘数，本质上等于「换一个集群」，必须走迁移。

### 7.6 heal 不是迁移工具：它补「盘位」，不搬「节点」

一个很自然的想法是：既然有 4 个校验片，那我把旧机器下线，让 MinIO 在新机器上把分片重算出来，
不就平滑迁移了吗？**这个链条在「新机器」这一步断掉。**

heal 的语义是「**这块盘该有的数据没了，我用同一 set 里其他盘把它算回来**」。
每个分片在 set 里有确定的**位次（index）**，重建的目标就是那个位次对应的盘，
MinIO 没有「把这片换个地方放」的调度器：

```text
set A = [d0 d1 d2 d3 d4 d5 d6 d7 d8 d9 d10 p1 p2 p3 p4]   （15 盘，EC:4）
                  ▲
       d2 掉线/清空 → heal 只能用其余盘重算 d2 的片，写回 d2 这个位置
```

所以「换到新节点」在技术上只有一种成立方式：**新节点接管了原来的盘位**
（同一个 Pod 名、同一个 endpoint、同一条 PVC 名，只是 PV 落在了新机器上）。
这时 MinIO 看到的是「d2 这块盘变空了」，于是格式化成新盘并 heal 进去。
本质上这是**换盘**，不是**迁移**——它要求旧盘上的数据先消失。

在 Kubernetes 里，这一点更明显：

| 你想做的 | 实际发生 |
| --- | --- |
| `kubectl drain` 节点 | MinIO Pod 被驱逐，但 PVC/PV 的 `nodeAffinity` 钉在原节点 → Pod **Pending**，不会在别处重建 |
| 改 Tenant 的 `affinity` 让它换节点 | 只影响**新** Pod；已绑定 PVC 的 Pod 仍被 PV 拉回原节点 |
| 删 PVC 让它重新绑定 | local-path 的 teardown 会 `rm -rf` 目录；数据先没了，才轮到 heal |

正确对照：

| | heal | decommission |
| --- | --- | --- |
| 目标位置 | **原盘位**（同一 set、同一 index） | **其他 pool** 的盘 |
| 搬对象吗 | 不搬，只重建缺失分片 | 搬，逐个对象重写到新 pool |
| 用于 | 盘坏、短暂离线、数据损坏 | 换机器、缩容、退役 pool |
| 单位 | 一块盘 | 一整个 pool |
| 前提 | 同 set 其余盘至少 `k` 块在线 | 其他 pool 有足够空间 |

**关于「不能一次处理太多」**：你的直觉方向对，但边界要说准——
4 校验意味着「一个 set 内同时坏 4 块仍可读」，但它**不是迁移预算**：
- 4 块下线时你只剩 `k=11` 块，读已经贴着底线（heal 也必须从这 11 块算回来）；
- 此刻**再坏一块就整 set 不可读**，heal 也无从下手；
- 所以工程上的做法是 **一个 set 内一次只动一块盘，等 heal 完成后才动下一块**。

---

## 8. 版本控制、生命周期、对象锁

这三节其实在回答同一个问题：**「被覆盖/删除的东西还能不能回来，什么时候才真的消失？」**

- **版本控制**：让覆盖和删除变成可回滚；
- **生命周期**：决定旧东西什么时候真正被清掉（否则版本控制会把桶撑爆）；
- **对象锁**：反过来——**谁都不许删**，用于合规和防勒索。

它们都是 **bucket 级配置**（不是对象级，锁的保留期除外），都不在 Kubernetes 里，
只能通过 S3 API / `mc` / Console 设置。

---

### 8.1 没有版本控制时，一切都是「就地覆盖」

```text
PUT a.jpg (A)  →  bucket 里只有 A
PUT a.jpg (B)  →  A 被彻底替换，找不回来
DELETE a.jpg   →  连 B 也没了
```

对象存储的「替换」是原子的、彻底替换，**没有备份、没有回收站**。
版本控制就是给这个桶装一个「历史栈」。

---

### 8.2 版本控制：每次写入都追加一条历史

开启后（`mc version enable local/photos`），同一个 key 不再被覆盖，而是**多一个版本**：

```mermaid
flowchart TB
    subgraph S["bucket=photos, key=a.jpg 的版本栈（新 → 旧）"]
        M["① delete marker（没有内容）<br/>GET a.jpg → 404"]
        V3["② v3 · 10:00 · 1.2 MB"]
        V2["③ v2 · 09:00 · 1.2 MB"]
        V1["④ v1 · 08:00 · 1.2 MB"]
    end
    M --> V3 --> V2 --> V1
```

四个事实：

| 事实 | 含义 |
| --- | --- |
| 每个版本有唯一 `versionId` | 由服务端生成，客户端不要自己造 |
| 「当前版本」= 最新的一条 | 它可能是一个 delete marker（此时对象「看起来被删了」） |
| `GET` 不带 versionId | 永远拿当前版本 |
| `GET ?versionId=…` | 拿任意历史版本（内容、大小都可能完全不同） |

**三种状态，注意别混**：

| 状态 | 新写入的行为 | 已有版本 |
| --- | --- | --- |
| 未开启（默认） | 覆盖，没有历史 | — |
| 已开启（Enabled） | 生成新 versionId | 全部保留 |
| 已暂停（Suspended） | 写入的 versionId 为 `null`，会覆盖上一个 `null` 版本 | **仍在**，不会消失 |

> **[原理]** 一旦开启就**不能回到「未开启」**，只能 `suspend`。
> 所以「先开一下试试」在生产环境是不可逆的决定。

---

### 8.3 删除标记（delete marker）：DELETE 不等于删除

这是最容易懵的一点。开了版本控制后：

```mermaid
flowchart LR
    D["DELETE a.jpg<br/>（不带 versionId）"] --> M["插入一个 delete marker<br/>0 字节，排在最上面"]
    M --> R1["GET a.jpg → 404"]
    M --> R2["GET a.jpg?versionId=v2 → 200，数据还在"]
    M --> R3["再 DELETE 掉这个 marker<br/>→ 对象「复活」"]
```

三种删除，结果完全不同：

| 命令 | 作用 | 数据 |
| --- | --- | --- |
| `DELETE /bucket/a.jpg` | 插入 delete marker | **没删** |
| `DELETE /bucket/a.jpg?versionId=v2` | 永久删掉 v2 这一个版本 | 删了 |
| `DELETE /bucket/a.jpg?versionId=<marker>` | 删掉标记 → 对象回到上一版 | 恢复可见 |
| `mc rm -r --force` | 只对当前版本插入 marker | **空间不减** |

所以「我明明删了，怎么容量没降」的答案通常就在这里：
**你删的是可见性，不是字节。**

---

### 8.4 一个完整的例子（建议按顺序读一遍）

| 步骤 | 操作 | bucket 里变成 | `GET a.jpg` | 占用 |
| --- | --- | --- | --- | --- |
| 1 | PUT a.jpg（内容 A） | v1=A | 200 A | 1.2 MB |
| 2 | PUT a.jpg（内容 B） | v2=B, v1 仍在 | 200 B | 2.4 MB |
| 3 | DELETE a.jpg | v3=delete marker | **404** | 2.4 MB |
| 4 | GET `?versionId=<v1>` | 不变 | 200 A | 2.4 MB |
| 5 | DELETE `?versionId=<v3>` | marker 没了 | **200 B** | 2.4 MB |
| 6 | DELETE `?versionId=<v2>` | v2 永久消失 | 200 A | 1.2 MB |
| 7 | 再 DELETE `?versionId=<v1>` | 全空 | 404 | 0 |

关键观察：

- **第 3 步没省任何空间**（marker 只有几十字节，两个版本都还在）；
- **只有带 versionId 的 DELETE 才真正回收**；
- 所以「版本控制 + 生命周期」必须成对使用，否则桶只会越用越大。

---

### 8.5 生命周期：决定「什么时候真的消失」

生命周期规则 = **过滤条件 + 动作 + 时间**。服务端按规则定期扫描并执行。

```mermaid
flowchart LR
    F["过滤：前缀 / 标签 / 大小"] --> A["动作"]
    A --> A1["当前版本过期"]
    A --> A2["非当前版本过期"]
    A --> A3["清理孤立 delete marker"]
    A --> A4["清理未完成分片"]
    A --> A5["转 tier"]
    A1 --> T["时间：N 天"]
```

五种动作，逐个说清：

| 动作 | 对什么生效 | 效果 | 典型用法 |
| --- | --- | --- | --- |
| **Expiration** | 当前版本 | 无版本控制→直接删；有版本控制→**插入 delete marker** | 日志保留 30 天 |
| **NoncurrentVersionExpiration** | 历史版本 | 超过 N 天的旧版本**永久删除** | 历史只留 7 天 |
| **ExpiredObjectDeleteMarker** | 孤立的 marker | 某 key 只剩一个 marker、没有别的版本时，把 marker 也删掉 | 防止桶里堆满空标记 |
| **AbortIncompleteMultipartUpload** | 未完成的分片上传 | S3 规范里有这个动作，但 **MinIO 不由 bucket 生命周期处理它**：服务端按 `api stale_uploads_expiry`（默认 24h）自动清理 | 防止「看不见的」残留占满盘 |
| **Transition** | 当前版本 | 转到远端 tier（对象分层） | 冷数据下沉 |

常用命令：

```bash
# 当前版本 30 天后过期
mc ilm rule add local/photos --prefix logs/ --expire-days 30

# 历史版本只保留 7 天（不开这条，空间永远不会降）
mc ilm rule add local/photos --noncurrent-expire-days 7

# 清理孤立 delete marker
mc ilm rule add local/photos --expire-delete-marker

# 未完成分片：MinIO 走服务端配置，不是 ILM 规则
mc admin config get local api stale_uploads_expiry             # 默认 24h
mc admin config set local api stale_uploads_expiry=72h

mc ilm rule ls local/photos          # 看现有规则
mc ilm export local/photos > ilm.json   # 备份/迁移配置
```

四个常见坑（都很费钱）：

1. **只配 Expiration、不配 Noncurrent** → 每次过期只是多一个 marker，历史全留着，空间不减；
2. **以为 `mc rm -r --force` 会释放空间** → 版本控制下它只插 marker；
3. **未完成的分片不清理** → `mc du` 里看不到，但盘在涨；MinIO 上它由服务端 `stale_uploads_expiry` 管，`mc ls --incomplete` 可以列出来；
4. **指望它准时** → 由后台扫描器周期执行，**小时级**，不是定时任务，不能拿来做「整点删除」。

---

### 8.6 对象锁（Object Lock / WORM）：谁都删不掉

用途：合规归档、防勒索软件（备份写完就不可变）。

**前提很硬**：必须在**创建 bucket 时**启用（`mc mb --with-lock`，同时自动开版本控制），
**开启后不可关闭**。所以只能新建桶来用，不能给老桶「补开」。

锁的作用对象是**每一个版本**，不是 object 这个 key。

| 类型 | 谁可以绕过 | 过期 | 典型场景 |
| --- | --- | --- | --- |
| **Governance（治理）** | 有 `s3:BypassGovernanceRetention` 权限的人 | 有保留期 | 内部合规，留出应急口 |
| **Compliance（合规）** | **没有任何人**，包括 root | 有保留期，**到期前不可缩短** | 法务留存、审计 |
| **Legal Hold（法律保留）** | 显式解除 | **无期限**，手动解除 | 诉讼取证期间冻结 |

```bash
# 建桶时开启（之后不可关闭）
mc mb --with-lock local/audit

# 设置默认保留策略（之后上传的对象自动带锁）
mc retention set --default GOVERNANCE 30d local/audit

# 给某个版本单独加锁 / 加 legal hold
mc retention set --version-id <vid> COMPLIANCE 365d local/audit/a.bin
mc legalhold set --version-id <vid> on local/audit/a.bin
```

三个必须知道的后果：

1. **锁定时长内，连 `mc rb` 都删不掉桶**（要先等过期并清空所有版本）；
2. **生命周期不会删除被锁的版本**——规则照跑，对象不动；
3. 合规模式是**单向门**：保留期设错（比如 10 年），没有后悔药。

---

### 8.7 三者关系一览

| 功能 | 解决的问题 | 依赖 | 可逆性 |
| --- | --- | --- | --- |
| 版本控制 | 覆盖/删除可回滚 | — | 开启后**只能 suspend**，不能关闭 |
| 生命周期 | 旧数据何时真正回收/下沉 | — | 规则随时改，但已执行的不可回退 |
| 对象锁 | 规定时间内谁都不能删 | **必须**版本控制 + 建桶时开启 | **不可关闭** |

读一个桶的当前状态，三条命令：

```bash
mc version info local/photos     # 版本控制状态（enabled / suspended）
mc ilm rule ls local/photos      # 有哪些生命周期规则
mc retention info local/audit    # 锁策略（桶级默认值）
mc ls --versions local/photos    # 看某个前缀下的所有版本 + marker
```

> 一个直觉检验：**如果「删除后容量没降」，先查版本控制和 delete marker；
> 如果「文件莫名其妙消失了」，先查生命周期规则；如果「怎么都删不掉」，查对象锁和 legal hold。**

---

## 9. 加密、预签名 URL、匿名访问

### 9.1 两个层面的加密

| 层 | 做什么 | 谁管密钥 |
| --- | --- | --- |
| TLS（传输） | 客户端 ↔ MinIO 之间加密 | 证书（Ingress / MinIO 自身） |
| SSE（静态） | 落盘前加密 | SSE-S3（MinIO 内部）/ SSE-KMS（KES 外部） |

不要混淆：**TLS 不加密磁盘**，**SSE 不保护传输**。

### 9.2 预签名 URL

```mermaid
sequenceDiagram
    participant App as 应用（有凭据）
    participant M as MinIO
    participant B as 浏览器（无凭据）
    App->>M: 用 secret 生成签名放进 URL
    App-->>B: 返回 https://…?X-Amz-Signature=…
    B->>M: GET 该 URL（不需要 access key）
    M-->>B: 通过（签名有效且未过期）
```

用途：让前端直接上传/下载，**不暴露长期凭据**。风险：URL 一旦泄露，在有效期内任何人都能用。

### 9.3 匿名访问

`mc anonymous set download local/bucket` 会把 bucket 设为公共可读。
**这是最常见的「数据泄露」来源**，生产环境应默认拒绝，用预签名 URL 代替。

---

## 10. 性能直觉：什么会慢，为什么

| 现象 | 原因 | 对策 |
| --- | --- | --- |
| 单流上传只有几十 MB/s | 单连接、单盘、单分片串行 | 分片 + 并发（`mc cp --parallel`） |
| 小文件吞吐低 | 每对象都有元数据与 quorum 开销 | 打包成大对象（tar/parquet） |
| `ls` 一个千万对象的桶很慢 | List 是分页遍历 | 用前缀缩小范围，别做「全桶扫描」 |
| 删除很慢 | 每个对象一次删除 + 版本 | 用生命周期规则批量过期 |
| heal 时业务变慢 | 重建抢 IO | 限速、错峰、分批 |
| `mv` 目录很慢 | 是「复制 + 删除」 | 别在对象存储里做目录重命名 |

---

## 11. 命令速查：我想干什么

| 目标 | 命令 |
| --- | --- |
| 配一个集群入口 | `mc alias set <名字> <endpoint> <AK> <SK>` |
| 看集群健康 | `mc admin info <alias>` |
| 建/删 bucket | `mc mb local/bucket` / `mc rb local/bucket` |
| 看对象 | `mc ls local/bucket/prefix/` |
| 上传/下载 | `mc cp file local/bucket/key` |
| 同步目录 | `mc mirror ./dir local/bucket/prefix` |
| 看大小 | `mc du local/bucket` |
| 看对象详情 | `mc stat local/bucket/key` |
| 找文件 | `mc find local/bucket --name '*.log'` |
| 分享临时链接 | `mc share download --expire 1h local/bucket/key` |
| 版本 | `mc version enable local/bucket` |
| 生命周期 | `mc ilm rule add --expire-days 30 local/bucket` |
| 复制到远端 | `mc replicate add local/bucket --remote-bucket …` |
| 用户与策略 | `mc admin user add` / `mc admin policy attach` |
| 应用专用凭据 | `mc admin svcacct add` |
| 修复 | `mc admin heal -r local/bucket` |
| 追踪请求 | `mc admin trace local` |
| 排空 pool | `mc admin decommission start` |

---

## 12. 错误码与排障

| 现象 | 先查什么 |
| --- | --- |
| 所有请求 403 | 凭据/policy；时钟偏差；是不是打到了别的集群 |
| 只有一个客户端慢 | 客户端并发、分片大小、网络路径 |
| 写入报 `XMinioStorageFull` | 盘满 / 配额 / 未完成分片堆积 |
| 读到旧数据 | 是不是开了版本控制看错了 versionId；有没有缓存层 |
| 容量对不上 | 三种口径：声明、可用、已用（见 operator 那篇 7.4） |
| heal 一直不完成 | 有成员长期离线；磁盘有坏块；set 不完整 |

---

## 13. 本集群的域名与凭据对应

**[本集群]** 四个域名是四种不同用途，别混：

| 域名 | 指向 | 作用 | 用什么身份 |
| --- | --- | --- | --- |
| `1.mi.dv` / `s3.dv` | Service `minio` → Pod:9000 | **S3 API**（业务读写对象） | MinIO 用户 / service account |
| `1.mc.dv` | Service `default-console` → Pod:9090 | **Tenant Console**：bucket、IAM、指标 | MinIO 用户（root 或 IAM） |
| `1.mo.dv` | Service `minio-operator/console` → Pod:9090 | **Operator Console**：管控多个 Tenant（CR） | K8s ServiceAccount token |

补充三点：

1. Console 只是**同一套 API 的 Web 界面**，它没有额外权限——你登录的账号有多少权限，界面上就有多少。
2. Operator Console 管的是「Kubernetes 资源」，不是「对象」；它和 MinIO 的 IAM 是两套完全不同的认证。
3. **bucket 和 IAM 不在 Kubernetes 里**：`kubectl get` 永远看不到它们，只能用 `mc` / Console / S3 API。

---

## 14. 自测 10 问

<details>
<summary>先自己想，再展开</summary>

1. 为什么对象存储没有 `mv`？
2. `a/b/c.txt` 里，`a` 和 `b` 是什么？
3. 上传 100 MiB 文件时，服务端收了几次 HTTP 请求？
4. 返回的 ETag 是文件 MD5 吗？
5. 一个 16 盘 set、EC:4，能同时坏几块？可用容量是多少比例？
6. `writeQuorum: 11` 能直接推出 set 布局吗？
7. 两个客户端同时 PUT 同一个 key，结果是什么？
8. 开了版本控制后，`mc rm -r --force` 能释放容量吗？
9. 为什么 bucket replication 要求先开版本控制？
10. `mc admin decommission` 需要什么权限？凭据从哪来？

<details>
<summary>答案要点</summary>

1. 没有目录项和 inode，key 不可变，改 key 等于复制 + 删除，代价是 O(对象大小)。
2. 都只是 key 字符串里的两个字符；`a/`、`a/b/` 是客户端用 prefix/delimiter 模拟出来的。
3. 通常 1 次 Initiate + 若干 UploadPart（比如 5 MiB 一片就是 20 片）+ 1 次 Complete；`mc` 会自动分片。
4. 单段上传通常是 MD5；**分片上传是 `md5(各片md5拼接)-片数`**；SSE 场景还可能不是 MD5。不要拿它当内容校验。
5. 同时坏 4 块仍可读；可用容量约 12/16 = 75%（还要扣副本/开销）。
6. 不能。set 布局由盘数和版本算法决定，writeQuorum 只是结果之一；要以 `mc admin info` 的 set 明细为准。
7. 后完成的覆盖先完成的，不报错（last-writer-wins），没有锁。
8. 不能。强制删除只删当前版本，历史版本与 delete marker 仍占空间，要配非当前版本过期规则。
9. 因为复制要按版本对比增量、保留删除标记；没有版本就无从判断「哪个更老」。
10. 需要带 admin 动作的 policy；凭据来自 MinIO 用户（root 或 admin 用户）/service account，通常从 `default-secret` 或自建用户获取。

</details>

</details>

---

## 参考

链接都钉在**当时版本**的 tag 上，避免文档漂移；MinIO 官网已改名为 AIStor（`min.io` 会跳 `docs.min.io/aistor`），
所以优先给仓库内、同版本的原始文档：

- [MinIO 纠删码说明（RELEASE.2023-06-02）](https://github.com/minio/minio/blob/RELEASE.2023-06-02T23-17-26Z/docs/erasure/README.md)
- [MinIO storage-class / parity 配置（同版本）](https://github.com/minio/minio/tree/RELEASE.2023-06-02T23-17-26Z/docs/erasure/storage-class)
- [MinIO 分布式设计（同版本）](https://github.com/minio/minio/blob/RELEASE.2023-06-02T23-17-26Z/docs/distributed/DESIGN.md)
- [MinIO 池退役 decommission（同版本）](https://github.com/minio/minio/blob/RELEASE.2023-06-02T23-17-26Z/docs/distributed/DECOMMISSION.md)
- [MinIO bucket replication（同版本）](https://github.com/minio/minio/blob/RELEASE.2023-06-02T23-17-26Z/docs/bucket/replication/README.md)
- [Operator Tenant CRD 字段（v4.5.6 `crd.adoc`）](https://github.com/minio/operator/blob/v4.5.6/docs/crd.adoc)
- [Operator 扩容文档（v4.5.6，含 Retain 警告）](https://github.com/minio/operator/blob/v4.5.6/docs/expansion.md)
- [AWS S3 API Reference](https://docs.aws.amazon.com/AmazonS3/latest/API/Welcome.html)（协议本身）

仓库内姊妹文档：

- [`minio-operator-tenant.md`](minio-operator-tenant.md)：Kubernetes 侧的资源地图与变更边界
