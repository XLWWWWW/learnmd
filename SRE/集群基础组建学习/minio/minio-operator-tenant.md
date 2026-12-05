# MinIO Operator 与 Tenant：控制链路、资源地图与变更边界

> 本文是 [`sg10-minio-overview.html`](sg10-minio-overview.html) 的**概念入口版**：
> HTML 是现场证据快照（哪台机器、哪个 PV、哪个字段等于多少），本文回答「这些对象为什么这样连」。
> 现场数字一律以 HTML 为准；本文的数字只用于说明结构。
>
> **读法**：第 0 节 60 秒建立模型；第 1~4 节拆 Operator / Tenant / 三条链路 / 责任边界；第 5~6 节是变更与排障手册；第 7 节拿现场四个现象验模型。
>
> **标记约定**：
>
> - **[证据]**：本次只读采集到的 YAML / 状态 / 事件能直接确认；
> - **[原理]**：MinIO / Kubernetes 的通用机制，与具体集群无关；
> - **[待验证]**：配置能支撑推断，但没有读运行结果。
>
> 图使用 Mermaid。GitHub、GitLab、Obsidian、Typora、VS Code（装 Mermaid 插件）可直接渲染；
> 纯文本编辑器里会显示为代码块。相关机制对照：[网络与 DNS · 3.9 谁管理谁](../网络与DNS.md)。
>
> **前置阅读**：如果对 S3 / 对象存储还没有概念，先看 [`s3-minio-from-scratch.md`](s3-minio-from-scratch.md)
> （bucket 与 key、签名与权限、纠删码、版本控制）。

---

## 目录

- [0. 60 秒模型](#0-60-秒模型)
- [1. Operator 到底是什么](#1-operator-到底是什么)
- [2. Tenant 这个 CR 在描述什么](#2-tenant-这个-cr-在描述什么)
- [3. 三条链路：控制、访问、落盘](#3-三条链路控制访问落盘)
- [4. 责任边界：哪些东西 Tenant 管不了](#4-责任边界哪些东西-tenant-管不了)
- [5. 变更手册：想改 X 去哪里改](#5-变更手册想改-x-去哪里改)
- [6. 读资源的顺序与命令](#6-读资源的顺序与命令)
- [7. 用这套模型解释现场的四个现象](#7-用这套模型解释现场的四个现象)
- [8. 术语表](#8-术语表)
- [9. 参考与本文边界](#9-参考与本文边界)

---

## 0. 60 秒模型

**Operator 是控制器，Tenant 是一个 MinIO 集群的声明。** 两者不是「主从服务」，而是 Kubernetes 里最常见的
**声明式控制器**关系：人只写期望态，控制器把实际态收敛过去。

三条链路互相独立，**排障时必须分开看**：

```mermaid
flowchart LR
    subgraph ctl["① 控制链（谁创建谁）"]
        direction LR
        A1["人改 Tenant.spec"] --> A2["Operator reconcile"] --> A3["StatefulSet / Service / Secret"]
    end
    subgraph data["② 访问链（数据怎么进出）"]
        direction LR
        B1["S3 客户端"] --> B2["DNS / LB"] --> B3["Ingress"] --> B4["Service :80"] --> B5["MinIO Pod :9000"]
    end
    subgraph disk["③ 落盘链（字节落在哪）"]
        direction LR
        C1["容器 /export"] --> C2["PVC"] --> C3["hostPath PV"] --> C4["固定 Node 的本地目录"]
    end
```

三句话概括：

1. **控制链里的人只有一个人**：Tenant。改派生资源会被拉回去，改基础设施（节点、PV、DNS）则根本不归它管。
2. **访问链不经过 Operator**。Operator 挂了 S3 照常读写；反过来 Operator 正常也不代表数据健康。
3. **落盘链决定了「迁移」有多难**。数据在宿主机的本地目录里，且 PV 被钉在某台机器上——复制 YAML 搬不动任何字节。

---

## 1. Operator 到底是什么

### 1.1 它的全部工作：把期望态收敛成实际态

**[原理]** Operator = 一个跑在集群里的 Go 程序，带对 `Tenant`（`minio.min.io/v2`）的 watch 权限。
每次被事件唤醒或定时触发，就做同一件事：

```mermaid
flowchart TD
    A["读 Tenant.spec<br/>（期望态）"] --> B["读集群现状<br/>StatefulSet / Service / Secret / Pod"]
    B --> C{"diff 是否为空?"}
    C -->|"是"| A
    C -->|"否"| D["create / update / patch<br/>（幂等）"]
    D --> E["把观察结果写回 Tenant.status"]
    E --> A
    A -.->|"下次事件: watch / 定时重同步"| A
```

这个循环有三个性质，直接决定你怎么操作：

| 性质 | 含义 | 对你的影响 |
| --- | --- | --- |
| **level-triggered** | 不是「收到一次命令做一次」，而是「不断对比期望和实际」 | 状态最终会收敛，但**收敛时间**取决于 Operator 是否正常 |
| **幂等** | 同样的期望态执行多次结果一致 | 重复 apply 是安全的；但这也意味着**你的手改会被反复抹平** |
| **拥有派生资源** | 派生物带 `controller` ownerReference | 直接 `kubectl edit` StatefulSet 属于「跟控制器抢所有权」 |

**[证据]** 现场 `default-pool-0`、`default-log`、`default-prometheus` 三个 StatefulSet 和
`default-log-search-api` 这个 Deployment，都带指向 `Tenant/default` 的 controller ownerReference。

### 1.2 Operator 的边界：五个「不」

很多人把 Operator 想成「MinIO 的总管」，实际它只做生命周期协调。以下五件事它**不**做：

| 不做什么 | 谁在做 | 为什么重要 |
| --- | --- | --- |
| 不转发 S3 数据 | Service → Pod 直连 | `operator:4222` 不是 S3 endpoint，不能写进业务配置 |
| 不存对象数据 | MinIO 进程 + 本地盘 | 删 Operator 不影响已有数据 |
| 不创建 PV / 不做存储 | CSI / local-path provisioner | 存储类坏了是基础设施问题，不是 Tenant 问题 |
| 不管 DNS / LB / 证书签发 | Ingress 控制器、DNS 平台、cert-manager | `features.domains` 只配置 MinIO 自己认哪些域名 |
| 不管 bucket / IAM / 生命周期 | MinIO 内部的 S3 / Admin API | 这些状态**不在 CRD 里**，不在 etcd 里 |

### 1.3 两个 namespace：管理面 vs 租户面

**[证据]** 现场资源分布在两个 namespace，这一点是理解「Operator 与 Tenant 是两回事」最直观的证据：

```mermaid
flowchart TB
    subgraph OP["namespace minio-operator（管理面，全集群一份）"]
        OPD["Deployment minio-operator 2/2<br/>v4.5.6，管所有 Tenant"]
        CON["Deployment console 0/1<br/>镜像 v0.22.3，被准入拦截"]
        WH["webhook / RBAC / TLS"]
    end

    subgraph TN["namespace minio-tenant（租户面，一个 Tenant = 一个 MinIO 集群）"]
        TEN["Tenant default<br/>minio.min.io/v2"]
        STS["StatefulSet default-pool-0<br/>replicas=30"]
        SVC["Service minio :80→9000<br/>Service default-hl（headless）"]
        CS["Service default-console :9090"]
        LOG["default-log（PG13）<br/>+ log-search-api"]
        PRO["default-prometheus"]
        ING["Ingress default<br/>两个 S3 域名"]
    end

    OPD -->|"watch + reconcile"| TEN
    TEN -->|"派生"| STS
    TEN -->|"派生"| SVC
    TEN -->|"派生"| CS
    TEN -->|"派生"| LOG
    TEN -->|"派生"| PRO
    ING -.->|"现场未确认由谁创建"| SVC
    OPD -.->|"Operator 升级走安装包<br/>不经过 Tenant"| OPD
```

两个 namespace 的分离不是风格问题，是**权限与生命周期**问题：

- 管理面一套，全集群一份；升级 Operator 是**平台动作**，与某个租户无关；
- 租户面可以多套（多个 Tenant = 多个互相独立的 MinIO 集群），各自带自己的命名空间；
- 所以「所有资源都由 Tenant 管」在**跨命名空间**时立刻失效。

---

## 2. Tenant 这个 CR 在描述什么

### 2.1 一句话：Tenant = 一个 MinIO 集群的「整机规格单」

字段可以按「它决定什么」分成五组：

```mermaid
flowchart LR
    T["Tenant.spec"] --> G1["① 镜像与身份<br/>image / credsSecret"]
    T --> G2["② 数据集群形状<br/>pools[]"]
    T --> G3["③ 配置注入<br/>configuration / env / users"]
    T --> G4["④ 对外暴露<br/>features.domains / requestAutoCert"]
    T --> G5["⑤ 配套组件<br/>console / log / prometheus"]

    G2 --> P["servers × volumesPerServer<br/>= 成员数 × 每成员盘数"]
    P --> S["StatefulSet + N 个 PVC template"]
    G5 --> S2["额外 StatefulSet / Deployment<br/>+ Longhorn 卷"]
```

**[证据]** 现场 spec 的实际取值（节选，完整 YAML 见 HTML）：

| 字段 | 现场值 | 它决定了什么 |
| --- | --- | --- |
| `spec.image` | `minio:RELEASE.2023-06-02T23-17-26Z` | 30 个成员跑哪个 MinIO 版本 |
| `spec.credsSecret` | `default-secret` | root 凭据来自哪个 Secret |
| `spec.configuration` | `default-env-configuration` | 环境变量类配置（内容本次不可见） |
| `spec.pools[0].servers` | `30` | → StatefulSet `replicas: 30` |
| `spec.pools[0].volumesPerServer` | `1` | → 每成员 1 个 `data0` 卷 |
| `spec.pools[0].volumeClaimTemplate` | `local-path`，`733007751850`（字节） | → 30 个 PVC，**声明值不强制** |
| `spec.pools[0].resources` | req 8C/16Gi，lim 16C/32Gi | 每个成员的调度占位 |
| `spec.pools[0].affinity` | `node-role.shopee.io/minio` + 同 pool 反亲和 | 落在哪些节点、每节点最多一个 |
| `spec.mountPath` | `/export` | 容器内数据目录 |
| `spec.features.domains` | `minio: 1.mi.dv`、`console: 1.mc.dv` | 写进 MinIO 的 URL 类配置 |
| `spec.requestAutoCert` | `false` | 不启用 Operator 自动签发证书 |
| `spec.log.audit.diskCapacityGB` | `30` | **只影响模板**：实际 PVC 已 60Gi |
| `spec.users` | `default-user-0` | 初始用户（凭据在 Secret 里） |

### 2.2 最容易读错的三个字段

**① `servers: 30` 不是 30 个副本。** 它是**一个对象存储集群的 30 个成员**，对象被纠删码切成数据片和校验片
分散写入。任何一个成员都不是「完整数据的一份拷贝」，所以 30 ≠ 30 份冗余。

**② `volumesPerServer: 1` 决定的是「盘数」，不是容量。** 容量取决于
`servers × volumesPerServer × volumeClaimTemplate.storage` 以及底层文件系统实际大小。

**③ `volumeClaimTemplate.storage` 是声明值。** local-path 不执行容量限制
[原理]，所以它既不是磁盘配额，也不代表可用空间——这正是现场
「PVC 合计 20 TiB，但指标显示 72.74 TiB」的原因：两个数不是同一个口径。

### 2.3 pool / server / drive / erasure set：四个层级别混用

```mermaid
flowchart TB
    T["Tenant default"] --> P0["pools[0] name=pool-0<br/>扩容的组织单元，一套 EC 参数"]
    P0 --> S["servers: 30<br/>= StatefulSet replicas"]
    S --> D["drive × 30<br/>= 30 个 PVC（MinIO 眼里的盘）"]
    D --> E["erasure set<br/>数据冗余单元，本次未取到布局"]
    E --> O["object<br/>被切成分片 + 校验片写进同一个 set"]
```

四个层级的含义完全不同：

| 层级 | 是什么 | 扩容/缩容语义 |
| --- | --- | --- |
| pool | 一组同构成员，Operator 的扩容单位 | **加容量 = 加 pool**；不能把成员数原地改小 |
| server | 一个 MinIO 进程 / 一个 Pod | 加成员 = 改 pool 的 servers（受版本约束） |
| drive | 一个卷，对应一个 PVC/PV | 每个 driver 独立 healed，坏一个降级不丢 |
| erasure set | 由 MinIO 在启动时按盘数划分 | **布局由版本算法决定，本次未读到** |

> **[待验证]** 30 个盘会划分成几个 set、每个 set 多大、parity 是多少，本次没有从 MinIO 管理面读到。
> 因此**不能**由「30 个 Pod」或 status 里的 quorum 字段反推「可以同时停几台」。
> 要回答容错能力，必须看逐 set 的 online/healing 状态。

---

## 3. 三条链路：控制、访问、落盘

### 3.1 控制链：Tenant → 派生资源

```mermaid
flowchart LR
    T["Tenant/default<br/>spec = 期望态"] -->|"1. watch 到变更"| O["Operator ×2"]
    O -->|"2. create/update<br/>+ ownerReference"| STS["StatefulSet default-pool-0"]
    O --> SVC["Service minio / default-hl"]
    O --> SEC["Secret / ConfigMap<br/>（部分只是引用，不是生成）"]
    STS -->|"3. kubelet 拉起"| POD["MinIO Pod ×30"]
    POD -->|"4. status 回写"| T
```

关键在**第 2 步的所有权**。派生资源带 `ownerReference` + `controller: true`，含义是：

- Operator 认为这些对象归它管，会持续把差异抹平；
- 你手改镜像、replicas、volumeClaimTemplate，**下一轮对账就会消失**；
- 反过来，删 Tenant 会级联删除派生对象；但 PVC/PV 是否跟着删、目录会不会被清，取决于 Operator 的清理逻辑与回收策略。
  本集群 PV 的回收策略是 `Delete`，所以「删到 PVC 这一层」就等于走进清理目录的路径——**删之前先确认数据有没有备份** [待验证：Tenant 删除时对 PVC 的实际处理]。

> **[待验证]** `Ingress default` 是否也由 Operator 协调，本次没有读它的 ownerReferences。
> 现场证据只覆盖 4 个对象。验证方法：`kubectl -n minio-tenant get ingress default -o jsonpath='{.metadata.ownerReferences}'`。
> 按 CRD 文档，`features.domains` 的作用是「配置 MinIO 认哪些域名」，**外部 DNS 仍需单独配置**
> （[CRD 字段说明 `crd.adoc`](https://github.com/minio/operator/blob/v4.5.6/docs/crd.adoc)）。

### 3.2 访问链：S3 请求怎么进来

**[证据]** 现场可确认的部分是实线；不可确认的部分是虚线，**不要**把它们当成已证实的生产事实：

```mermaid
flowchart LR
    C["业务客户端<br/>S3 SDK / HTTP"] --> DNS["DNS: s3.dv / 1.mi.dv"]
    DNS -.-> ING["Ingress default<br/>backend: Service minio"]
    ING --> SVC["Service minio<br/>192.168.161.247:80"]
    SVC -->|"targetPort 9000<br/>Endpoints 29 个"| P["MinIO Pod ×29/30"]
    P -->|"纠删码分片<br/>实际 set 布局待补"| DISK["30 个本地卷"]

    MC["1.mc.dv<br/>Tenant 自带控制台"] --> CS["Service default-console :9090"]
    CS --> P
    MO["1.mo.dv<br/>Operator 管理台"] --> OCS["Service minio-operator/console :9090"]
    OCS --> OPOD["console Pod 0/1<br/>被镜像准入拦截"]
```

三个要点：

1. **两个 console 完全不是一回事**（详见 [7.3](#73-console-01-不是-minio-挂了)）。
2. `s3.dv` 与 `1.mi.dv` 指向**同一个存储集群**，不是两套数据；但 Tenant 的 `features.domains`
   只声明了 `1.mi.dv`，`s3.dv` 是额外的 Ingress 别名 [证据]。迁移时两个域名要分别验证。
3. 集群内还有 `minio.minio-tenant.svc.cluster.local:80` 这条路径，已在 Prometheus 抓取配置中出现
   [证据]——说明**除了 Ingress 还有内网直连**，盘点客户端时不能只看域名。

### 3.3 落盘链：字节最终在哪

这是理解「迁移为什么难」的关键一节。链条是**四段**，每段都有自己的名字和所有者：

```mermaid
flowchart TB
    POD["Pod default-pool-0-N"] --> MNT["volumeMount /export ← data0"]
    MNT --> PVC["PVC data0-default-pool-0-N<br/>ReadWriteOnce, local-path"]
    PVC --> PV["PV pvc-UUID<br/>hostPath, reclaimPolicy: Delete"]
    PV --> AFF["nodeAffinity<br/>钉死 kubernetes.io/hostname"]
    PV --> DIR["宿主机目录<br/>/data/local-path-provisioner/..."]
    AFF --> NODE["某一台具体 Node"]
    DIR --> NODE
```

现场那条完整的路径（[证据]，逐成员表见 HTML 第 8 节）：

```text
/data/local-path-provisioner/pvc-8c381495-0838-40b6-8f20-bfdce2793d50_minio-tenant_data0-default-pool-0-4
```

为什么这条链决定了迁移难度：

| 你做的事 | 数据会过去吗 | 原因 |
| --- | --- | --- |
| 删掉 Pod，让它在别的节点重建 | ❌ | PVC 已绑定 PV，PV 的 hostPath 在**原节点** |
| 改 Tenant 的 nodeSelector | ❌ | 只影响**新** Pod 的调度；已绑定 PVC 的 Pod 仍被 PV 拉回原节点 |
| 改 PV 的 nodeAffinity 指向新机器 | ❌ | PV 只是个指针，目录内容不会跟着走 |
| 用 S3 复制 / decommission 排空 | ✅ | 这是**数据面**操作，MinIO 自己搬字节 |
| 复制 Tenant YAML 到新集群 | ❌ | 只复制了「规格」，没有任何对象数据 |

> **[证据]** 30 个 PV 的回收策略全是 `Delete`，local-path 的 teardown 脚本会删卷目录
> [原理]。所以「删 PVC 释放空间」在本环境等于**主动删数据目录**，不是常规缩容手段。

### 3.4 Service 的 selector 到底选中了谁

外部域名全部打到 Service，而 Service 的 selector 只有一行 `v1.min.io/tenant: default`。
这行的意思是「**Tenant 名字叫 default 的成员**」，不是「namespace default」。

```mermaid
flowchart LR
    ING["Ingress default<br/>1.mi.dv / s3.dv"] --> S1["Service minio<br/>port 80 → 9000"]
    MC["1.mc.dv"] --> S2["Service default-console<br/>port 9090"]
    HL["集群内发现<br/>default-hl.minio-tenant.svc"] --> S3["Service default-hl<br/>headless, 9000"]

    S1 -->|"selector:<br/>v1.min.io/tenant=default"| P
    S2 -->|"同一组 Pod<br/>自带 Console 的 9090"| P
    S3 -->|"同一组 Pod<br/>为稳定域名服务"| P

    P["Pod default-pool-0-0 … -29<br/>namespace: minio-tenant<br/>由 StatefulSet default-pool-0 管理"]
```

| Service | selector | 端口 | 后端 |
| --- | --- | --- | --- |
| `minio` | `v1.min.io/tenant: default` | 80 → 9000 | 29 个 Running 的 MinIO 成员 |
| `default-console` | 同上 | 9090 | **同一批成员**的 9090（Console 是进程内功能） |
| `default-hl` | 同上 | 9000（headless） | 同一批成员，给稳定域名用 |

**[证据]** Service YAML 里确实只有 `v1.min.io/tenant: default` 一个 selector，且
`sessionAffinity: None`；`default-console` 当时有 29 个就绪后端。

**为什么容易找不到这个 workload**，三个典型原因：

1. **把 `default` 读成命名空间**。真正的 namespace 是 `minio-tenant`，`default` 是 Tenant 的名字。
   在 `default` namespace 里找 Pod 当然找不到。
2. **在找 Deployment**。数据面是 **StatefulSet** `default-pool-0`，Pod 名是
   `default-pool-0-0` … `default-pool-0-29`；`minio-tenant` 下没有叫 `minio` 的 Deployment。
3. **在找「console 的 Pod」**。v4.5.6 的 Console 跑在 MinIO 进程里，容器 args 就是
   `server --console-address :9090` [证据]；所以不存在独立的 console Pod，
   只有一个容器同时开 9000 和 9090。

**怎么自己确认**（只读）：

```bash
# 1. 谁带着这个标签
kubectl -n minio-tenant get pods -l v1.min.io/tenant=default -o wide

# 2. 标签是谁写进模板的
kubectl -n minio-tenant get sts default-pool-0 \
  -o jsonpath='{.spec.template.metadata.labels}{"\n"}'

# 3. Service 实际把流量给了谁
kubectl -n minio-tenant get endpointslice \
  -l kubernetes.io/service-name=minio -o wide

# 4. 顺手确认「谁拥有」这个 STS
kubectl -n minio-tenant get sts default-pool-0 \
  -o jsonpath='{.metadata.ownerReferences}{"\n"}'
```

两条推论，值得记住：

- **一个 Service 背后是多个成员，落到哪个 Pod 由 kube-proxy 随机选**（`sessionAffinity: None`）。
  所以「某个域名时好时坏」不一定是服务挂了，也可能是**个别成员**有问题——
  这也是为什么会话型排障要看 `mc admin trace` 或逐 Pod 日志。
- **`-4` Pending 直接减少 Endpoints**（30 个成员只有 29 个进 Endpoints）。
  这解释了「为什么日志里只有 29 个后端」——不是 Service 配错，是有成员没起来。

---

## 4. 责任边界：哪些东西 Tenant 管不了

这是全文最该记住的一节。把「改哪里」拆成四类：

```mermaid
flowchart TD
    Q["你想改的东西"] --> A["A. MinIO 集群的形状<br/>版本/规格/pool/调度/域名/TLS"]
    Q --> B["B. Operator 自身<br/>版本/管理台/Webhook/RBAC"]
    Q --> C["C. S3 数据面<br/>bucket/用户/策略/复制/ILM"]
    Q --> D["D. 基础设施<br/>StorageClass/PV/Node/Ingress/DNS/签发"]

    A -->|"✅ 改 Tenant.spec"| A2["Operator 协调<br/>滚动重启或新建对象"]
    B -->|"❌ 不在 CRD 里"| B2["换 Operator 安装包<br/>helm / kustomize"]
    C -->|"❌ 不在 etcd 里"| C2["mc / Console / S3 API"]
    D -->|"❌ 改了也没用"| D2["改基础设施对象<br/>或其管理平台"]
```

| 类别 | 典型对象 | 入口 | 判断方法 |
| --- | --- | --- | --- |
| **A 形状** | 镜像、servers、resources、affinity、storageClass、log、prometheus、users | `Tenant.spec` | 删掉它，Operator 会重建 → 归 A |
| **B 管理面** | `minio-operator` Deployment、console、webhook、RBAC | Operator 安装包 | 在 `minio-operator` namespace → 归 B |
| **C 数据面** | bucket、对象、IAM user/policy、ILM、复制、事件通知、SSE/KMS、版本控制 | `mc` / Console / S3 API | 不在 Kubernetes 对象里 → 归 C |
| **D 地基** | StorageClass、provisioner、PV、Node 标签、Ingress、DNS、LB、证书 | 各自的平台 | 生命周期比 Tenant 长 → 归 D |

**A 类也不是「随便改」**。原因有三个：

1. **很多字段是「模板」**：改模板只影响**新建**的对象。现场的 `log.audit.diskCapacityGB: 30`
   与实际 60Gi PVC 就是活例子——改模板不会扩已有卷。
2. **StatefulSet 的部分字段不可变**：`volumeClaimTemplates` 就是典型，改 storagClass/容量需要重建 STS。
3. **改 spec 常常等于滚动重启**：改镜像/资源/affinity 会触发全部 30 个成员逐个重建，
   在只有 29/30 健康的时候做这件事，等于**在降级状态上再叠一次重启**。

---

## 5. 变更手册：想改 X 去哪里改

### 5.1 变更矩阵

| 目标 | 改哪里 | 具体字段 | 实际影响 | 可逆性 |
| --- | --- | --- | --- | --- |
| 升级 MinIO 版本 | `Tenant.spec` | `image` | 滚动重建全部成员 | 镜像可回退，**数据格式升级不可回退** |
| 调 CPU / 内存 | `Tenant.spec` | `pools[].resources` | 滚动重建该 pool | 可回退 |
| **加容量** | `Tenant.spec` | `pools[]` **追加新 pool** | 新建 STS；已初始化 pool 会被重启以读取新端点 | 不可简单撤回 |
| 加成员（同 pool） | `Tenant.spec` | `pools[].servers` | 受版本约束，通常需重建 STS | 高风险 |
| **减容量 / 减节点** | — | 无 | 只能**整个 pool decommission** 或新建集群迁移 | 单向 |
| 改单盘容量 | `Tenant.spec` | `volumeClaimTemplate.storage` | 模板变更，且 local-path 不支持扩卷 | 无效 |
| 换一批节点 | `Tenant.spec` | `pools[].affinity` | 只对新 Pod 生效；已绑定 PV 的 Pod 不动 | 部分有效 |
| 改 S3 域名 | `Tenant.spec` | `features.domains` | 只改 MinIO 自己的 URL 配置 | 需同步改 DNS/证书 |
| 换 TLS 证书 | Secret + `Tenant.spec` | `requestAutoCert` / 证书 Secret | 需确认 MinIO 重载行为 | [待验证] |
| 加 bucket / 用户 / 策略 | ❌ 不是 Kubernetes | — | 通过 `mc` / Console / S3 API | 独立于 Tenant |
| 升 Operator | ❌ Operator 安装包 | — | 影响所有 Tenant 的协调能力 | 看版本兼容 |
| 换 StoreClass / 扩底层盘 | ❌ 基础设施 | — | 与 Tenant 无直接关系 | 按存储平台流程 |

> ⚠️ **最容易误解的一条**：直接改 `pools[0].servers`（30→31 或 30→29）**不会**让 MinIO 把数据重新分布。
> pool 的 set 布局在创建时就写进了每块盘的元数据，改盘数等于让布局与盘上记录对不上，
> 结果通常是成员起不来或集群降级，而不是「自动调和」。扩容 = **加新 pool**，缩容 = **decommission 整个 pool**。
> 详见 [`s3-minio-from-scratch.md` 7.5](s3-minio-from-scratch.md)。

### 5.2 加 pool 的实际时序（v4.5.6）

**[原理]**（依据 HTML 中 R6 的代码路径）加 pool 不是「追加一行」这么简单：

```mermaid
sequenceDiagram
    participant U as 人
    participant T as Tenant/default
    participant O as Operator
    participant S0 as STS default-pool-0
    participant S1 as STS default-pool-1

    U->>T: 追加 pools[1]（servers / 存储 / 亲和性）
    T->>O: watch 事件
    O->>S1: 创建新 StatefulSet + 新 PVC
    O->>S0: 重启已初始化的 pool 以读取新端点
    Note over S0: 现存 30 个成员逐个重建<br/>扩容期不是零中断
    S1-->>O: 新成员就绪，加入同一集群
```

要点：

- 新 pool 的**盘数、EC 布局**必须与现有集群兼容，否则会拒绝或行为异常；
- 「重启老 pool」这一步意味着**扩容窗口内会叠加一次滚动**，必须先解决现有降级；
- 上游旧扩容文档里还有关于 StatefulSet/PVC 重建与 `Retain` 的警告（R8），
  版本的行为**必须先在测试环境演练**，不能照抄新版本文档。

### 5.3 缩容为什么特别难

```mermaid
flowchart LR
    A["想减少容量"] --> B{"怎么减?"}
    B -->|"删 Pod / 改 replicas"| C["❌ 数据留在 PV 里<br/>且 PV 被 Delete 回收<br/>删 PVC = 删目录"]
    B -->|"把 PVC 改小"| D["❌ 声明值不可缩，<br/>local-path 也不强制"]
    B -->|"decommission 整个 pool"| E["✅ 先把数据排空<br/>再移除 pool"]
    E --> F["前提：还有别的 pool<br/>当前只有 pool-0"]
```

**[证据]** 现场只有 `pool-0`，所以「把 30 个成员排空到同集群的其他 pool」这条路不存在——
缩容只能走「新建更小集群 + 迁移」。

### 5.4 换硬件：decommission 与 replication 是两条不同的路

先纠正三个容易混的说法：

| 常见说法 | 为什么不对 | 正确的说法 |
| --- | --- | --- |
| 加个 pool，再把数据复制到新 pool | **pool 是容量单元，不是副本单元**。同一集群里一个对象只存在于某一个 pool 的某个 erasure set 中，pool 之间没有复制机制 | 同集群搬数据用 **decommission**（MinIO 自己把对象重写到其他 pool） |
| 设置复制，把 pool-0 复制一份 | **replication 的目标必须是另一个 MinIO 部署/站点**，不是同集群的另一个 pool | 只有「新建独立集群」方案才谈得上复制 |
| 最后直接把 pool-0 删掉 | 删 `pools[0]` 会连带删 STS/PVC，而 PV 是 `Delete`，目录被 `rm -rf` | **先排空、验证为 0 对象，再删** |

还有一句要澄清：「数据跟节点强绑定、无法移动」——**绑死的是 PV/PVC（盘）**，
**对象是可以搬的**：MinIO 是分布式对象存储，decommission 和 replication 都在对象层搬数据。
所以迁移的单位是「对象」，不是「PV」。

两条路的分界很简单：**新硬件还进不进同一个集群**。

```mermaid
flowchart TB
    Q{"新硬件进同一个集群吗?"}

    Q -->|"进（同 Tenant 加 pool）"| A1
    Q -->|"不进（另建集群）"| B1

    A1["A1 加 pool-1<br/>affinity 指向新节点"] --> A2["A2 decommission 排空 pool-0<br/>只读 + 把对象重写到 pool-1"]
    A2 --> A3["A3 确认 pool-0 已 0 对象"] --> A4["A4 spec 移除 pools[0]"] --> A5["A5 清理旧 STS / PVC<br/>不可逆"]

    B1["B1 新建 Tenant / 集群<br/>在新节点上"] --> B2["B2 bucket 或 site replication"] --> B3["B3 校验对象数 / 版本 / 元数据"] --> B4["B4 切 DNS 与客户端"] --> B5["B5 保留旧集群做回滚"]
```

#### 方案 A：同集群换硬件（decommission）

适用：换一批机器、盘位升级、但**仍是一个 MinIO 集群、一套 IAM**。

> ⚠️ **先读这条再动手**：v4.5.6 的官方扩容文档 [`docs/expansion.md`](https://github.com/minio/operator/blob/v4.5.6/docs/expansion.md) 明确写着
> 「扩容时 Operator 会删除现有 StatefulSet 并重建，**PVC 也会被删除**」，因此要求
> **所有 PV 的回收策略先改成 `Retain`**，否则可能丢数据；同一文档还写明
> **MinIO 服务端不支持减少容量**。
>
> 但 v4.5.6 的控制器代码里，新增 pool 走的是 `restartInitializedPool` → MinIO Admin `ServiceRestart`
> （进程内重启读取新参数），并不直接删 PVC。**文档与实现不一致**，
> 所以在 `reclaimPolicy: Delete` 的本集群上，正确顺序是：
> **先把 30 个 PV 改成 Retain → 测试环境演练 → 再谈生产**。

```mermaid
sequenceDiagram
    participant U as 管理员
    participant T as Tenant.spec
    participant O as Operator
    participant M as MinIO 集群

    U->>T: 追加 pool-1（新节点亲和性 + 容量）
    T->>O: reconcile
    O->>M: 新建 STS default-pool-1 与成员
    O->>M: 对已初始化 pool 调 ServiceRestart<br/>（读取新端点，会滚动重启）
    U->>M: mc admin decommission start <pool-0>
    Note over M: pool-0 转只读<br/>对象逐个搬到 pool-1<br/>期间可读、写入落新 pool
    U->>M: mc admin decommission status
    M-->>U: pool-0 空
    U->>T: 从 pools 移除 pool-0
    Note over O: decomission.go 检测到 spec 少了 pool<br/>删 STS + 再次重启已初始化 pool<br/>但不调用 MinIO 的 decommission API
    U->>M: 手工清理旧 PVC（PV 为 Retain 时目录仍在）
```

命令形状（K8s 部署下 pool 用 endpoint 展开表示，具体写法随 mc 版本变化）：

```bash
mc admin decommission start myminio/ \
  https://default-pool-0-{0...29}.default-hl.minio-tenant.svc.cluster.local/export
mc admin decommission status myminio/
```

**硬性前提**（不满足就别开始）：

- **PV 回收策略改 `Retain`**：`Delete` + 任何「删 PVC」路径都会让 local-path 的 teardown 执行 `rm -rf`；
- 剩余 pool 的空闲空间要装得下 pool-0 上的对象；官方口径更保守：
  **部署的总可用容量必须大于被退役 pool 的总容量**（[Decommission Server Pools](https://minio.community/community/minio-object-store/operations/deployments/baremetal-decommission-server-pool.html)）；
- **新 pool 的盘数必须是初始 pool erasure set 数 `n` 的整数倍**（官方规则，例如初始 4 个 set，新 pool 至少要 4 块盘且最好是其倍数），否则 SLA/容错会不一致；
- 现有降级（29/30、1 盘离线）必须先处理——在降级状态上再叠一次全量重写，风险不可控；
- decommission 会持续占用 IO 与带宽，耗时按**对象数 × 版本数**估，不是按 TiB 除网速；
- 可以 `cancel`/重启，但**已搬走的对象不会自动搬回**。

**关于「从 spec 删 pool」到底会发生什么**（已对 v4.5.6 代码核实）：

`pkg/controller/cluster/decomission.go` 会在「spec 的 pool 数少于 status」时：
校验 pool 名非空且不重复 → 从 status 移除该 pool → 重启已初始化的 pool → **删除对应 StatefulSet**。
它**不会**调用 MinIO 的 decommission API，也就是说：**数据不会被排空，只是没有 Pod 再去挂那些 PVC**。
所以顺序不能反：**先 `mc` 排空，再改 spec**。

#### 方案 B：另建集群（replication）

适用：跨机房/跨集群、要一份**真正独立的副本**、或新旧集群版本/拓扑不同。

- 复制方式：`mc mirror`（一次性）、**bucket replication**（持续增量）、
  **site replication**（多站点，连 IAM/策略/ILM 一起同步）；
- bucket replication 要求**源 bucket 开启版本控制**，否则复制不生效；
- 复制的是「对象 + 版本 + 元数据」，**bucket 策略、IAM、通知、加密配置要单独盘点和迁移**；
- 切流靠 DNS/客户端 endpoint，不靠 MinIO；切完保留旧集群做回滚窗口。

#### 每一步到底改哪里

回答「是不是都在 Tenant CR 里」：**只有第 1 步和最后的 spec 修改在 CR 里，其余都不在**。

| 步骤 | 操作 | 入口 | 在 Tenant CR 里？ |
| --- | --- | --- | --- |
| A1 加 pool | `spec.pools` 追加一项 | Tenant CR | ✅ |
| A2 排空 | `mc admin decommission start` | mc / Admin API | ❌ 数据面 |
| A3 验证 | `mc admin decommission status` + 对象数核对 | mc | ❌ |
| A4 移除 pool | 从 `spec.pools` 删掉 | Tenant CR | ✅（会**直接删 STS**，不排空，见 R9） |
| A5 清旧盘 | 删 STS/PVC/PV | kubectl（**不可逆**） | ❌ |
| B1 建新集群 | 新建一个 Tenant 对象 | Tenant CR（另一个对象） | ✅ |
| B2 复制 | replication / mirror / site replication | mc | ❌ |
| B4 切流 | DNS、Ingress、客户端 endpoint | 平台 | ❌ |

#### 四条别做的事

1. ❌ **加了 pool 就直接从 spec 删 pool-0**：对象还在旧盘上，删 PVC 等于删数据目录。
2. ❌ **指望新写入自动写两份**：写入会按剩余空间选 pool，不是镜像。
3. ❌ **给同一集群的两个 pool 配 replication**：不支持，replication 的目标是远端部署。
4. ❌ **在 29/30 的降级状态上直接开 decommission**：先把成员补齐或明确隔离。

### 5.5 哪些是 MinIO 原生能力，哪些是 Operator 加的

**结论：decommission、replication、版本控制、healing 都是 MinIO 服务端原生能力**，
和 Kubernetes、和 Operator 都没有关系——裸机部署同样是这几条命令。Operator 只负责把
「pool」翻译成 StatefulSet/PVC，它**不实现**这些数据面功能，也不知道它们发生了。

| 能力 | 实现位置 | 依赖 | 命令 | 与 Operator 的关系 |
| --- | --- | --- | --- | --- |
| decommission（排空 pool） | MinIO **服务端**（Admin API） | 服务端版本支持 + mc 版本匹配 | `mc admin decommission` | 无关。Operator 不会感知 pool 已被排空 |
| bucket replication | MinIO 服务端（S3 兼容扩展） | **源 bucket 开版本控制** + 远端目标 | `mc replicate` | 无关 |
| site replication | MinIO 服务端（MinIO 专有） | 2+ 站点、版本兼容 | `mc admin replicate` | 无关，跨 Tenant/跨集群 |
| 版本控制 / Object Lock / ILM | MinIO 服务端（S3） | bucket 级配置 | `mc version` / `mc ilm` | **不在 CRD 里** |
| healing / `mc admin info` | MinIO 服务端 | — | `mc admin heal` | 无关 |
| `mc mirror` | **客户端**（mc 自己循环拷贝） | 能访问两端的机器 | `mc mirror` | 无关，一次性兜底可以，长期增量不行 |
| pool → StatefulSet/PVC | **Operator** | Tenant CR | `kubectl` | 这才是 Operator 的唯一职责 |

因为「原生」，会产生三个必须知道的后果：

1. **数据面动了，K8s 不会自动跟着动。** decommission 完成后，MinIO 认为 pool-0 没了，
   但 `StatefulSet default-pool-0` 和 30 个 PVC 还在原地——必须人工清理，否则你以为删了、其实没删。
2. **pool 的身份是 endpoint 串，不是 CR 里的名字。** `decommission` 的目标要写成成员 DNS 展开
   （`default-pool-0-{0...29}.default-hl...`），写错了就是「找不到这个 pool」，而不是「改 CR 名」。
3. **加 pool 后老成员必须重启，才能认识新端点。** 这不是 Operator 多事：
   成员启动参数里带着整个集群的端点列表（`MINIO_ARGS` 来自 `operator-webhook-secret`），
   新增 pool 后要重新下发并重启已初始化的 pool，新 pool 才真正「加入集群」[R6]。

> 所以责任划分是：**Operator 管「有几个成员、跑在哪些节点」，MinIO 管「对象在哪个 pool、副本怎么同步」**。
> 换硬件的方案设计、耗时评估、回滚预案，都落在存储层，不在平台层。

### 5.6 `mc` 在哪里跑

`mc` 是**独立的客户端二进制**，不属于 Operator，也不属于 Tenant。它只需要两样东西：
能到达 MinIO 端点的网络 + 一个 admin 凭据。所以「装在哪」不是架构问题，是**网络可达性**问题。

**不要进 Operator Pod 跑**，四个理由：

| 理由 | 说明 |
| --- | --- |
| 镜像里不一定有 `mc` | Operator 镜像是控制器，不保证带 mc |
| 没有 MinIO 凭据 | Operator 的权限是 **K8s API RBAC**，不是 MinIO admin；root 凭据在 `default-secret` |
| 权限过大 | 一个容器里同时握着集群级 RBAC 和对象存储 admin，违反最小权限 |
| 审计与网络 | `exec` 常被策略禁止；Operator 的 NetworkPolicy 未必放行到 S3 端 |

三种实际执行位置：

| 位置 | 怎么跑 | 适合 | 坑 |
| --- | --- | --- | --- |
| 跳板机 / 运维机 | `brew install minio-mc` 或下载二进制 / `docker run --rm -it minio/mc` | 日常查询、`mc admin info`、bucket 操作 | **解析不了 `*.svc.cluster.local`**，做不了 decommission |
| 集群内临时 Pod | `kubectl -n minio-tenant run mc --rm -it --restart=Never --image=<minio/mc> -- sh` | **decommission**（target 要 headless DNS） | 交互式，退出即丢；凭据别写进命令行 |
| Job / CronJob | 把 mc 命令包成 Job，日志留存 | 可审计、可重放的批量操作 | 需要镜像与 Secret 挂载 |

关键点：**decommission 的 TARGET 是 pool 成员的 headless 域名展开**，
在集群外根本解析不了，所以退役操作**必须在集群内**执行。

```bash
# ① 集群内临时 Pod（退役用这个）
kubectl -n minio-tenant run mc --rm -it --restart=Never \
  --image=harbor.shopeemobile.com/deep-vespa/3rdparty/minio/mc:RELEASE.2023-06-02T23-17-26Z -- sh

# ② 容器内：建 alias（凭据用 env 传入，避免进 history）
mc alias set local http://minio.minio-tenant.svc.cluster.local:80 "$AK" "$SK"
mc admin info local
mc admin decommission status local
mc admin decommission start local \
  https://default-pool-0-{0...29}.default-hl.minio-tenant.svc.cluster.local/export
```

三个注意点：

1. **凭据**：`default-secret` 里是 root 凭据，长期用建议单独建 admin 用户；
   命令行里不要出现明文，用 `MC_HOST_<alias>` 环境变量或 Secret 挂载。
2. **证书**：本集群 `requestAutoCert: false`，内网走 http 最省事；走 https 且是自签时要给 CA 或显式 `--insecure`（并接受风险）。
3. **版本**：mc 尽量与服务端同代（本环境 `RELEASE.2023-06-02`）；旧 mc 认不出新子命令，新 mc 对旧服务端也可能有字段差异。

**Console 能替多少**：`1.mc.dv` 那个 Console 能做 bucket / IAM / ILM / 部分复制的图形操作，
但**decommission 没有界面**，仍然只能走 `mc` 或 Admin API。

---

## 6. 读资源的顺序与命令

新手最容易犯的错是直接看 Pod 状态。推荐顺序是**从期望态往下读**，每一步只回答一个问题：

| 步骤 | 命令 | 回答什么问题 |
| --- | --- | --- |
| 1 | `kubectl -n minio-tenant get tenant` | 有几个 MinIO 集群？版本、状态、pool 数 |
| 2 | `kubectl -n minio-tenant get tenant default -o yaml` | 期望态到底是什么（**唯一可信的配置源**） |
| 3 | `kubectl -n minio-tenant get sts,svc,ingress,cm` | 派生资源齐不齐，ownerReference 指向谁 |
| 4 | `kubectl -n minio-tenant get pods -o wide` | 实际跑起来几个，落在哪些节点 |
| 5 | `kubectl -n minio-tenant get pvc,pv` | 盘绑到哪个 PV、哪个节点、什么回收策略 |
| 6 | `kubectl -n minio-tenant describe pod <pending>` | 卡在哪：调度？挂载？镜像？ |
| 7 | MinIO 管理面 / `mc admin info` | **数据层**健康：set、healing、parity（K8s 看不到） |
| 8 | `mc admin trace` / 业务读写 | 真实行为，而不是配置推断 |

两条经验：

- **第 2 步和第 7 步不能互相替代**。Tenant YAML 说的是「应该怎样」，`mc admin info` 说的是「数据现在怎样」。
- **第 5 步是迁移评估的核心**。只要 PV 是 hostPath + 固定 nodeAffinity，「换机器」就不是 K8s 层面能解决的事。

---

## 7. 用这套模型解释现场的四个现象

### 7.1 `default-pool-0-4` 为什么 Pending，且改 Tenant 没用

```mermaid
flowchart TD
    P["Pod default-pool-0-4<br/>自 2026-10-19 起 Pending"] --> E1["事件: node affinity 冲突"]
    E1 --> PVC["PVC data0-default-pool-0-4 已 Bound"]
    PVC --> PV["PV pvc-8c38… nodeAffinity 指向 10-188-64-139"]
    PV --> NF["该 Node 查询返回 NotFound"]
    NF --> R["结论：没有节点满足 PV 的硬约束"]
    R --> W["换节点 / 改 Tenant nodeSelector 都无效<br/>因为约束来自 PV，不是 Pod"]
```

这正好是「改 Tenant 解决一切」的**反例**：症状在 Pod，根因在 D 类（节点与 PV）。
可行方向只有三类：恢复原节点、把 PV/目录迁移到新节点并改亲和性（需要存储层操作）、
或者走「新集群 + 数据迁移」。**都不在 Tenant 的字段里。**

### 7.2 30 个成员、29 就绪、30/30 的 `availableReplicas`

现场有四套「状态」，来自四个不同的地方，混用就会得出矛盾结论：

```mermaid
flowchart LR
    T["Tenant.status<br/>availableReplicas=30"] -.->|"Operator 汇总，<br/>非原子快照"| X["别直接当健康度"]
    S["StatefulSet.status<br/>readyReplicas=29"] --> Y["Kubernetes 就绪成员 = 29"]
    P["Pod 实际<br/>29 Running"] --> Y
    EP["Endpoints<br/>29 个地址"] --> Y
    M["MinIO 管理面<br/>29 盘在线 / 1 盘离线"] --> Z["数据层视角：降级"]
```

**[证据]** 三者不一致是事实，不是采集错误：Tenant 字段是 Operator 缓存的汇总，
StatefulSet/Pod/Endpoints 是 Kubernetes 的即时结果，MinIO 管理面是数据层自检结果。
**报告和判断以 29 为准**，并把「1 盘离线」当作需要先处理的前置条件。

### 7.3 Console 0/1 不是 MinIO 挂了

```mermaid
flowchart LR
    subgraph M["1.mo.dv —— Operator 管理台"]
        A1["Deployment console<br/>minio-operator ns"] --> A2["0/1"]
        A2 --> A3["ReplicaSet FailedCreate<br/>镜像签名准入返回 NOT_FOUND"]
    end
    subgraph N["1.mc.dv —— Tenant 自带控制台"]
        B1["Service default-console<br/>:9090"] --> B2["由 MinIO Pod 提供<br/>29 个后端可用"]
    end
```

一个管「所有 Tenant」（Operator 的 UI），一个管「这一个 MinIO 集群」（bucket / IAM / 指标）。
前者挂了不影响后者，更不影响 S3 读写。

### 7.4 四个容量数字为什么差这么多

| 数字 | 来源 | 口径 |
| --- | --- | --- |
| 682.67 GiB / 盘 | `volumeClaimTemplate.storage` | 声明值，local-path 不强制 |
| **20.00 TiB** | `status.usage.rawCapacity` | servers × volumes × 声明值（算术结果） |
| **72.74 TiB** | `status.usage.capacity` | 来自 `minio_cluster_capacity_usable_total_bytes`，**可用容量** |
| 8.28 TiB | `status.usage.rawUsage` | 各盘 UsedSpace 累加 |
| 0.843 TiB | `status.usage.usage` | bucket 用量指标累加 |

结论：`capacity > rawCapacity` 不代表算错——**一个是可用的文件系统空间，一个是声明的 PVC 请求**。
也不能拿两个数相减当剩余空间。真实可用量必须从 MinIO 管理面或主机文件系统读。

---

## 8. 术语表

| 词 | 含义 | 容易混的点 |
| --- | --- | --- |
| Operator | 控制器进程，把 Tenant 收敛成实际资源 | 不是 MinIO 本身，不转发数据 |
| Tenant | `minio.min.io/v2` CR，描述一个 MinIO 集群 | 一个 Tenant = 一个集群，不是「一个用户」 |
| pool | 同构成员组，扩容单位 | 不是「节点池」，也不是 AZ |
| server | 一个 MinIO 进程 / Pod | 不是「一台物理机」 |
| drive | 一个卷（PVC） | 不是「一块物理盘」（可能共享文件系统） |
| erasure set | MinIO 划分的冗余组 | 布局由算法决定，K8s 字段看不出来 |
| 派生资源 | Operator 创建的 StatefulSet/Service 等 | 手改会被覆盖 |
| hostPath PV | 指向宿主机目录的 PV | 数据不在 etcd，也不在镜像里 |
| decommission | 把一个 pool 的数据排空 | 缩容的唯一安全路径 |
| ownerReference | 对象间所有权，决定级联删除与协调 | 看到它就说明「有人在管」 |

---

## 9. 参考与本文边界

**本文不重复报告内容。** 具体字段、逐成员映射、采集时间、查询权限记录，以
[`sg10-minio-overview.html`](sg10-minio-overview.html) 为准；本文只解释机制与边界。

上游资料（用于解释机制，不能替代现场证据）。**链接全部钉在当时的版本 tag 上**，
避免 `master` 漂移导致「看的代码和现场不一致」；核对日期 2026-12-05：

| 编号 | 资料（已核实链接） | 用来解释本文哪一节 |
| --- | --- | --- |
| **R1** | [Tenant 类型定义 `types.go`](https://github.com/minio/operator/blob/v4.5.6/pkg/apis/minio.min.io/v2/types.go) · [CRD 字段说明 `crd.adoc`](https://github.com/minio/operator/blob/v4.5.6/docs/crd.adoc) · [官方 CRD 参考（注：min.io 已迁到 docs.min.io/aistor，v2 字段以仓库 `crd.adoc` 为准）](https://github.com/minio/operator/blob/v4.5.6/docs/crd.adoc) | §2 spec 各字段；§4 A/B 类边界 |
| **R2** | [纠删码说明（同版本 tag）](https://github.com/minio/minio/blob/RELEASE.2023-06-02T23-17-26Z/docs/erasure/README.md) · [storage-class 与 parity](https://github.com/minio/minio/tree/RELEASE.2023-06-02T23-17-26Z/docs/erasure/storage-class) | §2.3 pool/set/drive 层级；§7.1–7.3 |
| **R3** | [local-path-provisioner `v0.0.22`](https://github.com/rancher/local-path-provisioner/tree/v0.0.22)（README 明确不做容量限制） | §3.3 落盘链；§7.4 容量口径 |
| **R4** | [`pkg/controller/cluster/monitoring.go`](https://github.com/minio/operator/blob/v4.5.6/pkg/controller/cluster/monitoring.go)（`status.usage.*` 的汇总来源） | §7.4 四个容量数字 |
| **R5** | [`pkg/controller/cluster/prometheus.go`](https://github.com/minio/operator/blob/v4.5.6/pkg/controller/cluster/prometheus.go)（指标字段解析） | §7.4 `capacity` / `usage` 口径 |
| **R6** | [`pkg/controller/cluster/pools.go`](https://github.com/minio/operator/blob/v4.5.6/pkg/controller/cluster/pools.go)（`restartInitializedPool` → MinIO Admin `ServiceRestart`） | §5.2 加 pool 为何会重启老成员；§5.4 方案 A |
| **R7** | [MinIO `docs/distributed/DECOMMISSION.md`（同版本 tag）](https://github.com/minio/minio/blob/RELEASE.2023-06-02T23-17-26Z/docs/distributed/DECOMMISSION.md) | §5.3–5.4 排空语义、可取消/重启 |
| **R8** | [`docs/expansion.md`（v4.5.6）](https://github.com/minio/operator/blob/v4.5.6/docs/expansion.md)（「扩容会删 STS 与 PVC、PV 必须先 Retain」、「不支持减少容量」） | §5.4 方案 A 的 ⚠️ 警告 |
| **R9** | [`pkg/controller/cluster/decomission.go`](https://github.com/minio/operator/blob/v4.5.6/pkg/controller/cluster/decomission.go)（spec 少了一个 pool 时：删 STS + 重启初始化 pool，**不调用 decommission API**） | §5.4「从 spec 删 pool 到底发生什么」 |

> **文档与代码不一致的地方**要在测试环境裁决，不要只看文档：
> R8 说扩容会删 PVC，R6/R9 的代码路径里新增 pool 走的是进程内 `ServiceRestart`。
> 两者都可能随版本变化，本集群又恰好是 `reclaimPolicy: Delete`，所以「先改 Retain」是唯一稳的做法。

仓库内资料：

- [`sg10-minio-overview.html`](sg10-minio-overview.html)：现场证据快照（逐成员映射、185 个资源 YAML、采集时间）
- [`s3-minio-from-scratch.md`](s3-minio-from-scratch.md)：S3 / MinIO 概念与原理（bucket、签名、纠删码、版本控制）
- [`../网络与DNS.md`](../网络与DNS.md)：3.9 节对「operator 与 tenant 模式」有另一组对照案例

**本文的边界**：

- 没有执行任何变更、扩缩容、迁移、修复；
- 没有读 MinIO 管理面逐 set 明细，EC 布局与真实容错能力**未证实**；
- 没有读 Secret 内容与 Operator 真实 RBAC；
- `Ingress` 是否由 Operator 协调、证书重载行为，均标注为 [待验证]。

> 最后记住三句话：
>
> 1. **Operator 拥有期望态，Tenant 就是那份期望态；手改派生资源是和控制器抢所有权。**
> 2. **数据面不在 CRD 里**：bucket、IAM、复制、对象，都只能通过 S3/Admin API 改。
> 3. **能改的（A）和能救命的（C、D）是两回事**：迁移难度由落盘链决定，不由 YAML 决定。

<details>
<summary>自测：6 个问题（先自己想，再展开）</summary>

1. 删掉 `minio-operator` 的 Deployment，S3 还能读写吗？为什么？
2. 把 `Tenant.spec.pools[0].servers` 从 30 改成 29，会发生什么？
3. 只改 `Tenant.spec.pools[0].affinity`，能让 Pending 的 `-4` 跑起来吗？
4. 想给业务加一个 bucket 和一个只读用户，要改 Tenant 吗？
5. 为什么 `status.usage.capacity`（72.74 TiB）比 `rawCapacity`（20 TiB）还大？
6. 迁移到新集群时，哪些东西无法通过「复制 YAML」带走？

<details>
<summary>答案要点</summary>

1. 能。Operator 不在数据链路上，S3 请求走 Service → Pod；但失去协调能力后，改 Tenant 不生效、成员故障不会自愈。
2. StatefulSet 的 `volumeClaimTemplates` 不可变，且缩成员会减少 drive、影响 EC 布局；通常需要重建 STS，属于高风险动作，**不能用普通 Deployment 改 replicas 的思路**。
3. 不能。Pending 的硬约束来自 PV 的 `nodeAffinity`（指向已 NotFound 的节点），不是 Pod 的调度规则。
4. 不用。bucket 与 IAM 是 MinIO 内部状态（C 类），走 `mc` / Console / S3 API。
5. 两个字段口径不同：`rawCapacity` 是 `servers × volumes × PVC 声明值` 的算术结果，`capacity` 来自 MinIO 上报的可用容量指标；local-path 的声明值不强制。
6. 对象数据、bucket、IAM/策略、ILM、复制配置、版本与 delete marker、加密/KMS、事件通知——以及 DNS/LB/证书这些 D 类依赖。

</details>

</details>
