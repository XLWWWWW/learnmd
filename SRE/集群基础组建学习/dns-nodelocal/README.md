# cls-94kdwxfj 集群 DNS / NodeLocal 现状说明

> **版本**：2026-11-23
> **范围**：`kube-system` 里的 CoreDNS、NodeLocal DNS、`kube-dns` / `kube-dns-upstream` / `node-local-dns` 三个 Service，以及 kubelet 的 `clusterDNS` 配置。
> **数据来源**：
>
> - **10-19 快照**（`[快照]`）：`../evidence/` 里的 `kubectl get` YAML，采集于 2026-10-19；
> - **11-23 实测**（`[实测]`）：节点 `10.188.69.12` 的 `ip addr`、`ip route get`、`ss`、`/proc/net/ip_vs`；
> - **对话确认**（`[确认]`）：集群维护者提供的迁移背景与 Service 排查结果。
>
> **标记约定**：`[快照]` 是 10-19 的配置事实；`[实测]` 是 11-23 的运行状态；`[推断]` 是配置/原理推导；`[待验证]` 是还没采到的证据。
>
> 相关文档：[网络与DNS.md](../网络与DNS.md)（通用原理与排障）、[report.html](../report.html)（10-19 全量快照）。
>
> **阅读方式**：如果当前预览器里相对链接点不动，请用浏览器打开 [`index.html`](index.html)，或在 VS Code / Typora / GitHub 中打开本文件；原始粘贴在 [`sources/`](sources/README.md)，整理后的证据在 [`evidence/`](evidence/README.md)，YAML 在 [`yaml/`](yaml/README.md)。

---

## 0. 30 秒结论

1. Pod 的 `nameserver` 是 **`192.168.0.10`**（`[确认]` + `[推断]`，kubelet `--cluster-dns` 指向它；`[待验证]` 未读 Pod 的 `resolv.conf`）。
2. `192.168.0.10` **不是 ClusterIP**：它挂在每节点的 dummy 网卡 **`nodelocaldns`** 上（`/32`），由 node-cache 创建并监听 `:53`（dummy/地址/监听是 `[实测]`；“由 node-cache 创建”是 `[推断]`，接口名与 `NET_ADMIN` 权限都吻合）。
3. 因为 `.10` 是本机地址，**去 `.10:53` 的包直接本地投递**，没有 IPVS VS、没有 kube-proxy DNAT（`[实测]`：`/proc/net/ip_vs` 里只有 `.10` 的 NodePort，没有 `:0035`）。
4. 未命中时：
   - `cluster.local` / `in-addr.arpa` / `ip6.arpa` → **`192.168.0.11:53`**（`kube-dns` Service，5 个 CoreDNS），`force_tcp`；
   - 其他域名 → **`192.168.162.44:53`**（`kube-dns-upstream` Service，同一组 5 个 CoreDNS），UDP。
5. CoreDNS：**5 副本**，required `podAntiAffinity`（不同节点），`priorityClassName: system-cluster-critical`，`dnsPolicy: Default`（`[快照]`）。
6. 迁移故事：原 `kube-dns` 是 `.10`；引入 NodeLocal 后把它改成 `.11`，`.10` 留给 NodeLocal 本地监听（`[确认]`）；`ClusterIP` 不可变，所以必然是删除重建（`[推断]`，时间线见第 6 节）。
7. **最大风险**：`.10` 落在 Service CIDR `192.168.0.0/16` 内。若将来某个新 Service 拿到 `.10` 且 `servicePort` 为 53（对应协议），IPVS 会抢在 node-cache 前面，造成**全集群 DNS 故障**。防护见第 8.1 节。

---

## 1. 架构与数据流

```text
业务 Pod
  /etc/resolv.conf: nameserver 192.168.0.10
        │  UDP/TCP 53
        ▼
节点本地地址 192.168.0.10（dummy 网卡 nodelocaldns，/32）
        │  路由类型 local；没有 IPVS VS
        ▼
node-cache（hostNetwork，监听 192.168.0.10:53）
        │
        ├─ 缓存命中 ──────────────► 直接返回（不出节点）
        │
        ├─ cluster.local / in-addr.arpa / ip6.arpa
        │     force_tcp → 192.168.0.11:53（kube-dns Service VIP）
        │        → kube-proxy IPVS（sh）→ 5 个 CoreDNS 之一
        │
        └─ 其他域名
              UDP → 192.168.162.44:53（kube-dns-upstream VIP）
                 → kube-proxy IPVS → 同一组 5 个 CoreDNS
                    → CoreDNS `forward . /etc/resolv.conf` → 节点 DNS
```

两条“上游”是分开的：`.11` 用于集群域，`.162.44` 用于外部域。为什么分开见 4.5 节。

---

## 2. 组件清单

| 组件 | 类型 | 副本 / 状态 | 关键配置 | YAML |
| --- | --- | --- | --- | --- |
| kubelet | 节点进程 | 每节点 | `--cluster-dns=192.168.0.10`（`[待验证]` 未读配置） | — |
| `node-local-dns` | DaemonSet | 245/247（`[快照]`） | `hostNetwork`、`NET_ADMIN`、`-localip 192.168.0.10`、`-upstreamsvc kube-dns-upstream`、`updateStrategy: OnDelete` | [yaml](yaml/node-local-dns-daemonset.yaml) |
| `node-local-dns` | Service | Headless（`clusterIP: None`，`[快照]`） | 只暴露 metrics `9253`；**不是** `.10` 那个 VIP | [yaml](yaml/node-local-dns-service.yaml) |
| `kube-dns` | Service | ClusterIP `192.168.0.11` | 53/UDP、53/TCP、9153/TCP；selector `k8s-app: kube-dns` | [yaml](yaml/kube-dns-service.yaml) |
| `kube-dns-upstream` | Service | ClusterIP `192.168.162.44` | 53/UDP、53/TCP；同一组后端 | [yaml](yaml/kube-dns-upstream-service.yaml) |
| `coredns` | Deployment | 5/5（`[快照]`） | 1.7.0；required 反亲和；`system-cluster-critical`；`dnsPolicy: Default` | [yaml](yaml/coredns-deployment.yaml) |
| `kube-proxy` | DaemonSet | 245/247（`[快照]`） | IPVS；`scheduler: sh`；`syncPeriod: 30s` | [yaml](yaml/kube-proxy-daemonset.yaml) |

配置原文：

- NodeLocal Corefile：[yaml/node-local-dns-configmap.yaml](yaml/node-local-dns-configmap.yaml)、[evidence/2026-11-23-corefile-node-local-dns.txt](evidence/2026-11-23-corefile-node-local-dns.txt)
- CoreDNS Corefile：[yaml/coredns-configmap.yaml](yaml/coredns-configmap.yaml)
- kube-proxy 配置：[yaml/kube-proxy-configmap.yaml](yaml/kube-proxy-configmap.yaml)
- Endpoints：[kube-dns](yaml/kube-dns-endpoints.yaml)、[kube-dns-upstream](yaml/kube-dns-upstream-endpoints.yaml)
- CoreDNS Pod 样本：[yaml/coredns-pod-sample.yaml](yaml/coredns-pod-sample.yaml)

---

## 3. 地址与端口

| 地址 / 端口 | 是什么 | 谁维护 | 证据 |
| --- | --- | --- | --- |
| `192.168.0.10/32` | NodeLocal 的本地地址，挂在 dummy 网卡 `nodelocaldns` 上 | node-cache 启动时创建 | `[实测]` [ip addr](evidence/2026-11-23-ip-addr-nodelocaldns.txt) |
| `192.168.0.11` | `kube-dns` 的 ClusterIP（CoreDNS 的稳定入口） | kube-apiserver 分配 + kube-proxy | `[快照]` [Service](yaml/kube-dns-service.yaml) |
| `192.168.162.44` | `kube-dns-upstream` 的 ClusterIP（外部域名的上游） | 同上 | `[快照]` [Service](yaml/kube-dns-upstream-service.yaml) |
| `:53` | DNS 服务端口（UDP + TCP） | node-cache / CoreDNS | `[实测]` [ss](evidence/2026-11-23-ss-53.txt) |
| `:9153` | CoreDNS 的 Prometheus metrics | CoreDNS | `[快照]` |
| `:9253` | NodeLocal 的 Prometheus metrics | node-cache | `[快照]` |
| `192.168.0.10:30080` 等 | NodePort（不是 DNS） | kube-proxy | `[实测]` [ipvs grep](evidence/2026-11-23-ipvs-grep-10.txt) |
| 节点 IP `10.188.x` | 247 个节点的 InternalIP（全是 `10.188.0.0/16`） | 基础设施 | `[快照]` `nodes-summary.json` |

> 关键：`.10` 在 `ip addr` 里属于 `nodelocaldns`，**不属于 `kube-ipvs0`**；它没有对应的 ClusterIP Service。

---

## 4. 关键机制：为什么这套能工作

### 4.1 客户端：kubelet `--cluster-dns`

kubelet 的静态配置（flag 或 `KubeletConfiguration.clusterDNS`）决定每个 `ClusterFirst` Pod 的 `nameserver`：

```text
kubelet --cluster-dns=192.168.0.10
        → 每个新 Pod 的 /etc/resolv.conf: nameserver 192.168.0.10
```

- 每个节点一份，改完要重启 kubelet；
- 只影响**之后新建**的 Pod（已有 Pod 的 resolv.conf 不会重写）；
- 不会自动发现 `kube-dns` 的 VIP。

### 4.2 服务端：dummy 网卡 `nodelocaldns`

`node-cache` 需要 `bind 192.168.0.10:53`，但节点自己的 IP 是 `10.188.x`。它通过一张 dummy 网卡把 `.10` 变成本机地址（网卡/地址是 `[实测]`；“由 node-cache 创建”是 `[推断]`——接口名 `nodelocaldns` 与 `NET_ADMIN` 权限都吻合）：

```text
11: nodelocaldns: <BROADCAST,NOARP> mtu 1500 qdisc noop state DOWN
    inet 192.168.0.10/32 scope global nodelocaldns
```

效果：

1. 本地路由表里出现 `local 192.168.0.10`；
2. 任何去 `.10` 的包都被**本地投递**，不会走网关；
3. 本机唯一监听 `.10:53` 的是 hostNetwork 的 `node-cache`。

```text
$ ip route get 192.168.0.10
local 192.168.0.10 dev lo src 192.168.0.10 uid 0
    cache <local>
```

> `dev lo` 是本地路由的常见表现，不代表地址在 `lo` 上；类型是 `local` 才是关键。dummy 显示 `state DOWN` / `qdisc noop` 也正常，它没有真实链路。

创建 dummy、加地址、绑 53 需要 `NET_ADMIN`——正是 NodeLocal DS 的 `capabilities: add: [NET_ADMIN]`（不是 `privileged`）。

### 4.3 Corefile 的四个 zone

见 [Corefile 原文](evidence/2026-11-23-corefile-node-local-dns.txt)：

| zone | 处理什么 | 关键指令 |
| --- | --- | --- |
| `cluster.local:53` | `*.svc.cluster.local` | `cache { success 9984 30; denial 9984 5 }`；`bind 192.168.0.10 __PILLAR__DNS__SERVER__`；`forward . 192.168.0.11 { force_tcp }`；`prometheus :9253`；`health 192.168.0.10:8080` |
| `in-addr.arpa:53` | IPv4 反查 | `cache 30`；转发 `.11`，`force_tcp` |
| `ip6.arpa:53` | IPv6 反查 | 同上 |
| `.:53` | 其他所有域名 | `cache 30`；`template` 把 `git.garena.com` 固定成 CNAME；`forward . __PILLAR__UPSTREAM__SERVERS__`（UDP） |

- **`force_tcp` 只用于集群域**：避开 UDP conntrack / 截断问题；
- **`cache`**：成功 30s、否定 5s，容量 9984；
- **`template`**：`git.garena.com` 固定解析到 `lqmv9umm.nlb.sgw.shopee.io.`，不匹配则 `fallthrough`；
- **`loop`**：检测转发环；**`reload`**：Corefile 变化热加载。

### 4.4 占位符：模板 ≠ 运行时

Corefile 里还有两个占位符：

| 占位符 | 上游语义 | 本集群很可能 |
| --- | --- | --- |
| `__PILLAR__DNS__SERVER__` | kube-dns Service IP | `192.168.0.11` |
| `__PILLAR__UPSTREAM__SERVERS__` | 外部域名的上游（`-upstreamsvc` 时是该 Service 的 ClusterIP） | `192.168.162.44` |

因此最终 `bind` 很可能是 **`192.168.0.10 192.168.0.11`**（本地 IP + kube-dns VIP），最终 `forward` 是 `.11`（集群域）和 `.162.44`（外部域）。

> **待验证**：容器内最终 `/etc/Corefile` 还没采集。DS 把 ConfigMap 挂成 `/etc/coredns/Corefile.base`，**node-cache 启动时才生成** `/etc/Corefile`；改 ConfigMap 不会重新生成，必须重建 Pod。加上 `OnDelete` 和 `updatedNumberScheduled=19/247`（`[快照]`）——后者是外部镜像迁移的**有意渐进状态**（见 5.7），但也意味着不同节点可能跑着不同版本的镜像/Corefile。

### 4.5 为什么外部域名用 `kube-dns-upstream`

如果 NodeLocal 同时 bind 了 `.11`（kube-dns VIP），外部域名再转发到 `.11` 就可能绕回自己。`kube-dns-upstream` 用**另一个 VIP**（`.162.44`）指向**同一组** CoreDNS，从而避免回环。

`[实测]` 也验证了：`.11:53` 和 `.162.44:53` 的后端是同一组 5 个 Pod（第 7 节）。

### 4.6 为什么 `.10:53` 没有 IPVS VS

`[实测]` `/proc/net/ip_vs` 里：

- `.11:53`、`.162.44:53` 有 VS（因为它们是 Service ClusterIP）；
- `.10` 只有 NodePort（`30080`/`32073`/`32141`），**没有 `:0035`**。

所以 Pod 查 `.10:53` 时：

```text
PREROUTING（无 DNAT）
  → 路由判定 .10 是本机地址（local）
  → LOCAL_IN（没有 VS 匹配）
  → node-cache 的 socket
```

这就是“强制走 NodeLocal”的真正机制：**地址归属 + 唯一监听**，不是 iptables 劫持。

---

## 5. 配置逐项

### 5.1 node-local-dns DaemonSet

见 [yaml](yaml/node-local-dns-daemonset.yaml)。关键字段：

| 字段 | 值 | 作用 |
| --- | --- | --- |
| `hostNetwork` | `true` | 在节点 netns 里监听 `:53` |
| `dnsPolicy` | `Default` | 用节点 DNS，避免自环 |
| `args` | `-localip 192.168.0.10`、`-conf /etc/Corefile`、`-upstreamsvc kube-dns-upstream` | 本地地址、最终配置、外部上游 |
| `ports` | `53/UDP`、`53/TCP`（hostPort）、`9253/TCP` | DNS + metrics |
| `securityContext.capabilities` | `add: [NET_ADMIN]` | 创建 dummy、加地址、改网络 |
| `livenessProbe` | `192.168.0.10:8080/health` | 健康检查 |
| `priorityClassName` | `system-node-critical` | 节点级关键组件 |
| `updateStrategy` | `OnDelete` | 不会自动滚动 |

### 5.2 `kube-dns` Service 与 Endpoints

见 [Service](yaml/kube-dns-service.yaml)、[Endpoints](yaml/kube-dns-endpoints.yaml)：

- ClusterIP `192.168.0.11`，端口 53/UDP、53/TCP、9153/TCP；
- selector `k8s-app: kube-dns`，后端是 CoreDNS Pod；
- `[快照]` 的 5 个后端：`10.104.41.223`、`10.104.74.170`、`10.193.181.174`、`10.212.142.101`、`10.212.25.222`；
- `[实测]`（11-23）的 5 个后端：`10.104.41.223`、`10.104.74.170`、`10.193.24.237`、`10.193.181.174`、`10.212.142.101`——其中一个 Pod 被重建过。

### 5.3 `kube-dns-upstream` Service

见 [yaml](yaml/kube-dns-upstream-service.yaml)、[Endpoints](yaml/kube-dns-upstream-endpoints.yaml)：

- ClusterIP `192.168.162.44`，端口 53/UDP、53/TCP；
- 与 `kube-dns` **同一组后端**；
- 只用于 NodeLocal 的外部域名转发，不是给业务 Pod 直接用的。

### 5.4 `node-local-dns` Service

见 [yaml](yaml/node-local-dns-service.yaml)：

- **Headless**（`clusterIP: None`），只暴露 metrics `9253`；
- 它不是 `.10` 的来源；`.10` 是 node-cache 的本地地址。

### 5.5 CoreDNS Deployment

见 [yaml](yaml/coredns-deployment.yaml)、[Pod 样本](yaml/coredns-pod-sample.yaml)：

- 5 副本，`requiredDuringSchedulingIgnoredDuringExecution` 反亲和，`topologyKey: kubernetes.io/hostname`；
- `priorityClassName: system-cluster-critical`；
- `dnsPolicy: Default`（`forward . /etc/resolv.conf` 必须指向节点 DNS，不能指向自己）；
- 镜像 `coredns:1.7.0`；
- 端口 53/UDP、53/TCP、9153/TCP；liveness `/health:8080`、readiness `/ready:8181`；
- 资源 request = limit = 2 CPU / 4Gi（Guaranteed）。

### 5.6 kube-proxy（与 DNS 相关的部分）

见 [yaml](yaml/kube-proxy-daemonset.yaml)、[配置](yaml/kube-proxy-configmap.yaml)：

- `mode: ipvs`、`ipvs.scheduler: sh`、`syncPeriod: 30s`；
- `.11:53` / `.162.44:53` 的 VS 由它维护；
- `.10` 上没有 53 的 VS（只有 NodePort）。

### 5.7 为什么是 `OnDelete` + `imagePullPolicy: Always`

背景（维护者说明，`[确认]`）：

- 早期 NodeLocal 用的是**外部镜像**；平台要求把外部镜像下载、补签名、上传内部 harbor；
- 为了不在同一时刻重启 247 个节点的 DNS 缓存（会造成大面积解析抖动），采用“渐进替换”：
  - DS 模板的 `image` 改成内部 harbor；
  - `imagePullPolicy: Always`：Pod 重建时重新拉取，确保拿到内部镜像；
  - `updateStrategy: OnDelete`：不自动滚动，只有 Pod 被删除/重建时才用新模板。

效果：**老 Pod 继续跑，Pod 重建时换新镜像**。`updatedNumberScheduled=19/247`（`[快照]`）是迁移中途状态，不是意外的配置漂移。

三个必须注意的边界：

1. **容器崩溃重启 ≠ Pod 重建。** 同一个 Pod 里的容器挂了，kubelet 只在**原 Pod**里重启容器，Pod spec 不变，用的还是旧镜像（可能仍是旧 registry）。只有 Pod 被删除/驱逐/节点重启后由 DS 重建，才会用新模板。
2. **旧 Pod 可能还指向外部 registry。** 如果旧 Pod 的 `imagePullPolicy` 是 `Always`，而外部 registry 已不可达，容器崩溃后重启会 `ImagePullBackOff`——这个节点的 DNS 缓存起不来。迁移完成前要保留旧 registry 可达，或主动删掉旧 Pod。
3. **`updatedNumberScheduled` 只说明模板匹配，不说明镜像已统一。** 要统计每个 Pod 的 `image` / `imageID`：

```bash
kubectl -n kube-system get pods -l k8s-app=node-local-dns \
  -o jsonpath='{range .items[*]}{.status.containerStatuses[0].image}{"\n"}{end}' | sort | uniq -c
```

补充两点：

- **签名 ≠ 运行时校验。** containerd 默认不验证镜像签名；要有 cosign policy-controller / Kyverno `verifyImages` 之类的准入策略，才算“强制”。而且准入只在**新建 Pod**时发生，容器重启不会重新走准入。
- **tag 可变 + `Always` 有风险。** 如果同一个 tag 被重新推送，Pod 重建时拉到的内容可能和当初准入时不同；验证通过后建议 **pin digest**（`image: repo@sha256:...`），让“签名 + 拉起”真正可复现。

建议：给迁移设完成标准（例如 2 周内全部使用内部镜像，或按 10%/50%/100% 主动分批删 Pod），不要停在 19/247 不动；保留旧镜像/旧 registry 直到全部完成，并准备回滚（改回 image + 删 Pod）。

---

## 6. 迁移时间线：从 `.10` 到 `.11`

> 本节讲的是 **Service VIP** 的迁移（`.10` → `.11`）；**镜像**从外部 registry 迁到内部 harbor 的渐进替换见 5.7，两者不是同一件事。

### 6.1 维护者描述（`[确认]`）

1. 最早 `kube-dns` 的 ClusterIP 是 `192.168.0.10`；
2. 后来部署 NodeLocal DNS DaemonSet，把 `.10` 让给 NodeLocal 做本地监听；
3. `kube-dns` 重建为 `192.168.0.11`；
4. 外部域名通过 `kube-dns-upstream`（`.162.44`）转发，避免回环。

### 6.2 快照里能对上的时间线（`[快照]`）

| 对象 | creationTimestamp |
| --- | --- |
| `node-local-dns` DaemonSet | `2023-01-07T22:30:47Z` |
| `node-local-dns` Service（Headless） | `2023-01-07T22:30:48Z` |
| `kube-dns-upstream` Service | `2023-01-07T22:30:47Z` |
| `kube-dns` Service（`.11`） | `2023-01-07T22:34:54Z` |

顺序很吻合：**先建 NodeLocal 这一套（22:30），4 分钟后再重建 kube-dns（22:34）**。

### 6.3 证据边界

- `Service.spec.clusterIP` **不可变**，所以“把 `.10` 改成 `.11`”只能是**删除后重建**；
- 当前 YAML **不能**直接证明“旧 kube-dns 是 `.10`”——这需要 apiserver 审计日志（`DELETE` + `CREATE`）或发布系统历史；
- `creationTimestamp` 只能提供**间接**时间线。

---

## 7. 实测记录（2026-11-23，节点 `10.188.69.12`）

### 7.1 本地地址与监听

| 检查 | 结果 | 文件 |
| --- | --- | --- |
| dummy 网卡 | `nodelocaldns` 持有 `192.168.0.10/32` | [ip addr](evidence/2026-11-23-ip-addr-nodelocaldns.txt) |
| 本地路由 | `local 192.168.0.10` | [ip route get](evidence/2026-11-23-ip-route-get.txt) |
| 监听 | `node-cache` 监听 `.10:53` UDP/TCP | [ss](evidence/2026-11-23-ss-53.txt) |
| `.10` 的 IPVS | 只有 NodePort，没有 `:53` | [ipvs grep](evidence/2026-11-23-ipvs-grep-10.txt) |

### 7.2 DNS 相关的 VS

完整数据：[decoded（85 VS / 854 RS）](evidence/ipvs-node-10.188.69.12.decoded.txt)、[summary](evidence/ipvs-node-10.188.69.12.summary.md)。

| VS | 后端 | 说明 |
| --- | --- | --- |
| `192.168.0.11:53` TCP/UDP | 5 个 Pod：`10.104.41.223`、`10.104.74.170`、`10.193.24.237`、`10.193.181.174`、`10.212.142.101` | kube-dns |
| `192.168.162.44:53` TCP/UDP | 同一组 5 个 | kube-dns-upstream |
| `192.168.0.11:9153` | 同一组 5 个 | CoreDNS metrics |
| `192.168.0.10:53` | **不存在** | NodeLocal 本地路径 |

### 7.3 `.10` 在 IPVS 里的项

| VS | 后端 | 说明 |
| --- | --- | --- |
| `192.168.0.10:30080` | `10.212.25.53:8080` | NodePort（1 个后端） |
| `192.168.0.10:32073` | 0 个 | NodePort（无本地后端） |
| `192.168.0.10:32141` | 0 个 | 同上 |

这些是 NodePort，不是 DNS。它们说明 kube-proxy 把 `.10` 当作本机地址，会在它上面绑 NodePort。

### 7.4 其他值得注意的项

- `192.168.0.1:443` → 5 个节点 IP:6443（`10.188.25.155/158/161`、`10.188.34.200/219`），即 5 个 apiserver；
- 另外还有几组“53 端口”的服务，**不要误认为 kube-dns**：
  - `192.168.170.105:53` → 2 个 Pod:5353；
  - `192.168.230.47:53` → 2 个 Pod:53；
  - `192.168.150.92:53` → 7 个节点 IP:5353（hostNetwork 服务）。
- 大服务（与 DNS 无关）：
  - `192.168.93.71:9500`：215 个后端，`persistent 2700000`（45 分钟会话保持）；
  - `192.168.2.189:9443`、`192.168.23.50:9189`：各 220 个节点 IP 后端。

---

## 8. 风险与边界

### 8.1 `.10` 落在 Service CIDR 内（最高优先级）

- `.10` ∈ `192.168.0.0/16`，而 Service IP 分配器**不知道**它被 NodeLocal 占用；
- `.10` 目前空闲（正是旧 kube-dns 释放的），新 Service 可能拿到它；
- **触发 DNS 故障的条件**：该 Service 的 `spec.ports[].port` 是 **53**（TCP 或 UDP 中与查询匹配的协议），kube-proxy 会建 `.10:53` 的 VS，抢在 node-cache 前；
  - 有 endpoints 但不是 DNS → 错答 / refused；
  - 无 endpoints → VS 无 real server → 丢包 → **全集群 Pod DNS 超时**；
  - 如果只是别的端口（如 80），DNS 不受影响，但仍是地址双占（kube-proxy 加 `.10` 到 `kube-ipvs0` 时可能冲突）。

**防护（按优先级）**：

1. **最佳**：把 NodeLocal 的 `-localip` 移到 Service CIDR 之外（上游用 `169.254.20.10`），同时改 Corefile 的 `bind` 和 kubelet 的 `--cluster-dns`，重建 NodeLocal Pod 和新 Pod；
2. **次优**：用一个显式 `clusterIP: 192.168.0.10` 的占位 Service 把地址“占住”（端口别用 53），代价是多一个 VS 要维护；
3. **兜底**：定时任务/告警检查 `kubectl get svc -A -o wide | grep -w 192.168.0.10`，出现就处理。

> 准入 Webhook 拦不住动态分配：Service 创建时 `clusterIP` 为空，IP 是准入之后由 apiserver 分配的。

### 8.2 ConfigMap 与运行时 Corefile 漂移

- DS 挂载 `Corefile.base`，node-cache **启动时**生成 `/etc/Corefile`；
- 改 ConfigMap 不会重新生成；必须重建 Pod；
- `updateStrategy: OnDelete` + `updatedNumberScheduled=19/247`（`[快照]`）→ 这是外部镜像迁移的有意渐进状态（见 5.7），但也意味着不同节点可能跑不同版本的镜像/Corefile；
- 排查时要挑多个节点 `exec cat /etc/Corefile`。

### 8.3 占位符未解析

`__PILLAR__DNS__SERVER__`、`__PILLAR__UPSTREAM__SERVERS__` 的最终值取决于启动时的替换逻辑；最终 `bind` 列表、上游 VIP 都还没实测。

### 8.4 第一跳未验证

kubelet `--cluster-dns` 和 Pod 的 `/etc/resolv.conf` 还没采集；目前是“配置 + 维护者确认”的推断。

### 8.5 53 端口 ≠ kube-dns

集群里还有别的 DNS 服务（见 7.4），排障时先确认 VS 对应的 Service。

### 8.6 缓存效果未测量

NodeLocal `:9253` 的 cache hit / forward 指标还没采集；目前只能说“机制上会缓存”，不能说“命中率多少”。

---

## 9. 运维手册

### 9.1 验证解析链

```bash
# Pod 侧
kubectl exec -n default <pod> -- cat /etc/resolv.conf
kubectl exec -n default <pod> -- nslookup kubernetes.default
kubectl exec -n default <pod> -- nslookup kube-dns.kube-system.svc.cluster.local

# NodeLocal 侧
kubectl -n kube-system exec <node-local-dns-pod> -- cat /etc/Corefile
kubectl -n kube-system exec <node-local-dns-pod> -- ss -lntup | grep ':53'

# Service 侧
kubectl -n kube-system get svc,endpoints kube-dns kube-dns-upstream node-local-dns
```

### 9.2 判断 `.10` 的身份

```bash
ip addr show | grep 192.168.0.10
ip route get 192.168.0.10
ipvsadm -Ln -t 192.168.0.10:53     # 或 grep /proc/net/ip_vs
kubectl get svc -A -o wide | grep -w 192.168.0.10
```

- 在 `kube-ipvs0` + 有 VS → Service VIP；
- 在 `nodelocaldns` + 无 53 VS → 纯本地地址（当前状态）。

### 9.3 看 IPVS（没有 ipvsadm 时）

```bash
cat /proc/net/ip_vs
# 十六进制：8 位 = IPv4，4 位 = 端口；C0A8000B = 192.168.0.11, 0035 = 53
```

批量解码脚本见 [../网络与DNS.md 6.3 节](../网络与DNS.md)。

### 9.4 修改 localip / upstream（高风险）

大致步骤（**需要变更窗口**）：

1. 确认目标：比如把 `-localip` 改为 `169.254.20.10`；
2. 改 NodeLocal DS 的 args + Corefile 的 `bind`/`forward`；
3. 改每个节点 kubelet 的 `clusterDNS`（配置文件或 flag），重启 kubelet；
4. 删除 NodeLocal Pod 让新配置生效（`OnDelete` 不会自动滚）；
5. 新建 Pod 验证 `resolv.conf`；旧 Pod 需要重建才会更新；
6. 回滚：恢复 args/Corefile/kubelet 配置，重建 Pod。

> 不要直接改 `.11`/`.162.44` 的 Service ClusterIP——不可变，只能删除重建，且会影响所有引用。

### 9.5 CoreDNS 升级注意

- 当前是 **1.7.0**；1.8.0 起才支持 EndpointSlice；
- 升级前确认 RBAC（EndpointSlice 的 list/watch 权限）；
- CoreDNS 的 `dnsPolicy` 必须保持 `Default`，否则会转发给自己；
- 改完用 `dig @.11` / `dig @.162.44` 验证。

### 9.6 回滚思路

- NodeLocal 出问题：把 kubelet `clusterDNS` 指回 `.11`，重启 kubelet，重建 Pod；NodeLocal 可以暂时保留但不接流量；
- 但注意 `.11` 是 Service VIP，`[快照]` 里没有 `.10:53` 的冲突；回滚是安全的。

---

## 10. 待验证 / 待办

| # | 事项 | 为什么重要 | 建议命令 |
| --- | --- | --- | --- |
| 1 | kubelet `clusterDNS` / Pod `resolv.conf` | 第一跳闭环 | `cat /etc/resolv.conf` |
| 2 | 容器内最终 `/etc/Corefile` | 占位符最终值、bind/forward | `exec cat /etc/Corefile` |
| 3 | 多节点 Corefile / 镜像对比 | 确认渐进迁移是否完成、Corefile 是否一致 | 抽 3~5 个 Pod；统计 `image`/`imageID` |
| 4 | NodeLocal `:9253` 指标 | 缓存是否真的生效 | `curl :9253/metrics` |
| 5 | `.10` 是否被 Service 占用 | 最高风险 | `kubectl get svc -A \| grep .10`（定时） |
| 6 | 审计日志/迁移历史 | 证明旧 `.10` | apiserver audit |
| 7 | CoreDNS 1.7.0 升级评估 | EndpointSlice 支持 | 计划 |

---

## 11. 文件索引

### 原始材料（`sources/`）

| 文件 | 内容 |
| --- | --- |
| [sources/README.md](sources/README.md) | 原始材料索引与说明 |
| [ip addr grep](sources/2026-11-23-ip-addr-grep.raw.txt) | 原始粘贴：`ip addr \| grep 192.168.0.10` |
| [四项验证](sources/2026-11-23-verification-4parts.raw.txt) | 原始粘贴：dummy / 路由 / ss / ipvs |
| [Corefile](sources/2026-11-23-corefile.raw.txt) | 原始粘贴：未格式化的 Corefile |
| [OnDelete 背景](sources/2026-11-23-ondelete-rationale.raw.txt) | 原始粘贴：镜像迁移说明 |
| [338898100.log](sources/338898100.log) | 原始 Job 日志（未脱敏） |
| [other-cluster](sources/other-cluster/) | 另一集群的原始粘贴 |

### YAML（从 10-19 快照抽取）

| 文件 | 内容 |
| --- | --- |
| [node-local-dns-daemonset.yaml](yaml/node-local-dns-daemonset.yaml) | NodeLocal DaemonSet |
| [node-local-dns-configmap.yaml](yaml/node-local-dns-configmap.yaml) | NodeLocal Corefile 模板 |
| [node-local-dns-service.yaml](yaml/node-local-dns-service.yaml) | NodeLocal metrics Service（Headless） |
| [kube-dns-service.yaml](yaml/kube-dns-service.yaml) | kube-dns Service（`.11`） |
| [kube-dns-endpoints.yaml](yaml/kube-dns-endpoints.yaml) | kube-dns Endpoints |
| [kube-dns-upstream-service.yaml](yaml/kube-dns-upstream-service.yaml) | upstream Service（`.162.44`） |
| [kube-dns-upstream-endpoints.yaml](yaml/kube-dns-upstream-endpoints.yaml) | upstream Endpoints |
| [coredns-deployment.yaml](yaml/coredns-deployment.yaml) | CoreDNS Deployment |
| [coredns-configmap.yaml](yaml/coredns-configmap.yaml) | CoreDNS Corefile |
| [coredns-pod-sample.yaml](yaml/coredns-pod-sample.yaml) | CoreDNS Pod 样本 |
| [kube-proxy-daemonset.yaml](yaml/kube-proxy-daemonset.yaml) | kube-proxy DaemonSet |
| [kube-proxy-configmap.yaml](yaml/kube-proxy-configmap.yaml) | kube-proxy 配置 |

### 证据（11-23 实测）

| 文件 | 内容 |
| --- | --- |
| [corefile 模板](evidence/2026-11-23-corefile-node-local-dns.txt) | 用户提供的 Corefile |
| [ip addr](evidence/2026-11-23-ip-addr-nodelocaldns.txt) | dummy 网卡与 `.10/32` |
| [ip route get](evidence/2026-11-23-ip-route-get.txt) | `local` 路由 |
| [ss](evidence/2026-11-23-ss-53.txt) | node-cache 监听 `.10:53` |
| [ipvs grep](evidence/2026-11-23-ipvs-grep-10.txt) | `.10` 只有 NodePort |
| [IPVS decoded](evidence/ipvs-node-10.188.69.12.decoded.txt) | 85 VS / 854 RS |
| [IPVS summary](evidence/ipvs-node-10.188.69.12.summary.md) | VS 汇总 |
| [NodeLocal Pods](evidence/node-local-dns-pods.txt) | 10-19 的 247 个 NodeLocal Pod 列表 |
| [CoreDNS Pods](evidence/coredns-pods.txt) | 10-19 的 5 个 CoreDNS Pod 列表 |
| [raw log](evidence/raw/ipvs-job-338898100.sanitized.log) | 原始附件（已脱敏） |
| [other-cluster](evidence/other-cluster/README.md) | 另一集群对照，勿混用 |

### 工具

| 文件 | 内容 |
| --- | --- |
| [index.html](index.html) | 由 README.md 生成的浏览器版（相对链接可直接点） |
| [tools/build_html.py](tools/build_html.py) | 重新生成 index.html（需要 mistune） |

### 相关文档

- [../网络与DNS.md](../网络与DNS.md)：Linux 网络、CNI、Service、kube-proxy、DNS 原理与排障；
- [../report.html](../report.html)：10-19 全量组件快照；
- [../READ_ME.txt](../READ_ME.txt)：证据目录说明。

---

## 12. 术语

| 术语 | 一句话 |
| --- | --- |
| NodeLocal DNS | 每节点一个 DNS 缓存/转发器（本集群是 node-cache） |
| dummy 网卡 | 没有真实链路的网卡，用来“持有”地址，让内核把它当本地地址 |
| ClusterIP | Service 的虚拟 IP，由 kube-proxy 规则实现 |
| IPVS VS / RS | 虚拟服务 / 真实后端 |
| `force_tcp` | DNS 转发强制走 TCP |
| `__PILLAR__` | node-cache 的配置占位符，启动时替换 |
| Headless Service | `clusterIP: None`，DNS 直接返回 Pod IP |

---

## 附：同步到 git 前的检查

- [ ] 本目录只包含配置/证据，不含 Secret 明文；
- [ ] `evidence/raw/` 的日志已脱敏 job runner / task id；
- [ ] 内部 IP/域名属于可入库范围（与现有 `evidence/` 口径一致）；
- [ ] 若集群状态变化（如 `.10` 被占用），更新第 7、8 节并注明日期。
