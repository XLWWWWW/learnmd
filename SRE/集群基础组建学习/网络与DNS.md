# 网络与 DNS：一次请求背后到底发生了什么

> 本文对应 `report.html` 第 03 章「网络与 DNS」，面向**没有容器网络基础**的读者，以本集群（`cls-94kdwxfj`，247 个节点）真实 GET 到的 YAML 为锚：
> 先建立 Linux 网络的最小模型，再逐层对上 Anchor / kube-proxy / CoreDNS / NodeLocal DNS 的配置，最后走一遍端到端链路和排障决策树。
>
> **读法**：第 0 节 30 秒速览；第 1~2 节建立模型；第 3~4 节 Pod 网络与 Anchor；第 5~6 节 Service 与 kube-proxy；第 7~9 节 DNS；第 10~11 节链路与排障；第 12~15 节风险、边界、术语、自测。
>
> **标记约定**（全文都按这个来）：
>
> - **[证据]**：本次 `kubectl get` 到的 YAML / ConfigMap 能直接确认的事实；
> - **[原理]**：Kubernetes / Linux 的通用机制，与具体集群无关；
> - **[待验证]**：配置能支撑推断，但本次没有读取运行结果（没有 `exec`、`dig`、`iptables-save`、`ipvsadm`）。
>
> 证据目录见 [`evidence/`](evidence/)，原始报告见 [`report.html`](report.html)。
> 本集群 DNS / NodeLocal 的现状、YAML 与实测证据见 [`dns-nodelocal/README.md`](dns-nodelocal/README.md)。

---

## 0. 速览：四个问题，四个答案

很多人把「Pod 网络」「Service」「DNS」混成一个东西，其实它们是四个**独立**的问题：

| # | 问题 | 谁负责 | 关键对象 | 本集群实现 |
| --- | --- | --- | --- | --- |
| 1 | 容器里的进程，IP 从哪来？包怎么出节点？ | CNI 插件 + IPAM | netns / veth / 路由 | **Anchor**（anchor-minion、anchor-ipam-shim、anchor-operator） |
| 2 | 后端 Pod 一重建就换 IP，客户端怎么找到它？ | Service + kube-proxy | ClusterIP / Endpoints | **kube-proxy**（IPVS 模式，调度器 `sh`） |
| 3 | 名字怎么变成 IP？ | 集群 DNS | Corefile / 记录 | **NodeLocal DNS + CoreDNS** |
| 4 | 集群外的请求怎么进来？ | Ingress / Gateway | 七层路由 | **Traefik**（第 04 章，本文不展开） |

**一句话记忆**：

> **Anchor 让 Pod「有 IP、包能到」；kube-proxy 让「访问 Service 时被换成某个 Pod」；DNS 让「名字先变成地址」。三者串在一起工作，但故障时必须分开判断。**

把一次完整请求拆成两段（本文第 10 节会逐跳展开）：

```text
① 解析：把名字变成地址
   业务 Pod ──A? redis.default──► NodeLocal DNS（本机 192.168.0.10:53）
                                          │ 未命中，force_tcp
                                          ▼
                                kube-dns ClusterIP 192.168.0.11:53
                                          │ kube-proxy DNAT 到某个 CoreDNS
                                          ▼
                                CoreDNS ×5（不是每节点一个，共 5 副本）
                                          │ 查 API 缓存里的 Service/Endpoints
                                          ▼
                                返回 A 记录：192.168.12.34

② 数据：连到后端
   业务 Pod ──TCP 192.168.12.34:6379──► 节点 A 的 kube-proxy 规则（IPVS sh）
                                          │ DNAT 成某个后端 PodIP
                                          ▼
                                目标 Pod 10.193.5.21:6379（节点 B）
                                          ▲
                                数据面：veth / 网桥 / 路由或隧道
```

> 注意两段是**独立**的：解析失败不代表连不上（可以用 IP 直连），连不上也不代表解析有问题（错误信息会不同：`no such host` vs `connection timed out/refused`）。

**为什么容易混**：三层的「地址」长得很像，含义完全不同——

| 地址 | 例子 | 属于谁 | 谁维护 |
| --- | --- | --- | --- |
| 节点 IP | `10.188.25.155` | 物理机 / 虚拟机 | 基础设施 / DHCP |
| Pod IP | `10.104.74.170`、`10.193.181.174` | 每个 Pod，生命周期同 Pod | CNI（Anchor）分配 |
| ClusterIP | `192.168.0.11`、`192.168.26.22` | Service 这个抽象对象 | kube-apiserver 分配，kube-proxy 实现 |
| 外部域名 | `git.garena.com` | 外部 DNS | 公司 DNS / 公网 DNS |

---

## 1. 最小模型：容器网络就是 Linux 网络

先破除一个神秘感：**容器网络没有任何魔法，它用的就是 Linux 内核的命名空间、veth、网桥、路由和 iptables。** 只要把这四样东西搞懂，Kubernetes 网络就只剩下「谁在什么时候调用它们」。

### 1.1 进程只认两样东西：IP:端口 + 路由表

一个进程要发一个包，内核只关心三件事：

1. 目标 IP 是什么（`connect()` 的参数，或 DNS 解析结果）；
2. 查路由表：这个目标走哪块网卡、下一跳是谁；
3. 从哪块网卡出去（源 IP 由网卡和路由决定）。

所以「容器能不能访问某个地址」这个问题，永远可以拆成：

```
应用拿到目标 IP 了吗？   → DNS / 配置问题
路由表里有这条路吗？     → 网络命名空间 / CNI 问题
包出去了吗？             → veth / 网桥 / 隧道 / 安全组
对端收到了吗？           → 对端 netns / 端口监听 / NetworkPolicy
```

### 1.2 network namespace：一套独立的网络栈

Linux 的 **network namespace（netns）** 把「网卡、IP、路由表、ARP 表、iptables 规则、端口空间」整体隔离。每个 netns 里都可以有自己独立的 `eth0`、`lo`、`127.0.0.1`、路由表。

- 宿主机默认在 **root netns**；
- 每创建一个 Pod，运行时就会为它创建一个新的 netns；
- Pod 里的 `eth0` 只存在于这个 netns 里；
- 所以两个 Pod 都可以监听 `:8080` 而不冲突——**端口空间是隔离的**。

查看 netns（在节点上）：

```bash
ip netns list
ls /var/run/netns/ 2>/dev/null    # 不同运行时/CNI 放的位置可能不同
```

> **[证据]** `anchor-minion` 挂载了宿主机的 `/run/netns`，并设置 `mountPropagation: HostToContainer`。这是 CNI 类组件的典型做法：netns 文件由运行时（containerd）在别处创建后挂载到 `/run/netns`，其他容器要能「看到」这些挂载点，才能 `setns()` 进去配置网卡。

### 1.3 veth pair：一根成对的虚拟网线

**veth pair** 是内核提供的一对虚拟网卡，像一根网线：从一端进去的包，会从另一端出来。

```bash
# 实验机执行（不要在集群节点上做）
ip netns add red
ip link add veth-red type veth peer name veth-host   # 创建一对
ip link set veth-red netns red                        # 一端放进 red
ip netns exec red ip link set veth-red up
ip link set veth-host up
```

在 Pod 场景里：

```
 Pod 的 netns                         宿主机 root netns
┌──────────────────┐                ┌─────────────────────┐
│  eth0 (veth-xxx) │◄── 一根网线 ──►│  veth-xxxx (另一端) │
│  10.104.74.170   │                │                     │
└──────────────────┘                └─────────────────────┘
```

**关键点**：Pod 里的 `eth0` 是一个 veth 的一端；另一端留在宿主机上（名字通常带随机后缀）。所以「Pod 有没有网卡」在宿主机上能看到一半。

### 1.4 bridge：虚拟交换机

只有 veth 还不够：同一节点上多个 Pod 之间要互通，需要一个「交换机」。Linux **bridge**（如 `docker0`、`cni0`、`br0`）就是虚拟二层交换机。

```
        宿主机 root netns
   ┌────────────────────────────────┐
   │            br0 (网桥)           │
   │   ┌──────┐  ┌──────┐  ┌──────┐ │
   └───┤veth-a│  │veth-b│  │veth-c│─┘
       └──┬───┘  └──┬───┘  └──┬───┘
          │         │         │
       ┌──▼──┐   ┌──▼──┐   ┌──▼──┐
       │Pod A│   │Pod B│   │Pod C│   同节点：二层直通，不过网关
       └─────┘   └─────┘   └─────┘
```

同节点 Pod ↔ Pod：包从 Pod A 的 veth 出来 → 进网桥 → 从 Pod B 那一端的 veth 出去 → 进 Pod B 的 netns。**不经过 Service，也不需要 kube-proxy。**

### 1.5 跨节点：路由（underlay）或隧道（overlay）

同节点靠网桥，跨节点就必须让节点 A 知道「`10.104.0.0/24` 这个 Pod 网段在节点 B 后面」。两种主流做法：

**① Underlay / 路由型**：把 Pod 网段直接路由到物理网络。

```
节点 A 路由表：
  10.104.1.0/24 via 10.188.25.155 dev eth0   # 目标节点 B
```

- 代表：Calico 的 BGP 模式、云厂商的 VPC 路由、静态路由。
- 优点：无封装开销，MTU 不损失，抓包直观。
- 缺点：要求底层网络能承载 Pod 网段（云上要配路由表 / 安全组）。

**② Overlay / 隧道型**：把 Pod 的包整个塞进节点之间的 UDP 包里。

```
[ 外层 IP 头 ][ UDP ][ VXLAN 头 ][ 内层 IP 头 ][ 内层 TCP ][ 数据 ]
  20 字节      8      8           20            20
```

- 代表：Flannel 的 VXLAN、Calico 的 IPIP / VXLAN、Cilium 的 VXLAN / Geneve。
- 优点：底层网络只要节点互通即可，不关心 Pod 网段。
- 缺点：**MTU 要扣掉封装开销**。物理网卡 1500 时，VXLAN 的 Pod MTU 通常设 1450（14+20+8+8 = 50 字节）。

> **[原理] MTU 是「小请求正常、大请求卡死」的经典元凶**：TCP 三次握手和 GET 都小，能通；一传大文件或大 POST 就超时。排查用 `ping -M do -s 1472 <对端>`（1472 + 28 = 1500）逐级试。

### 1.6 把上面的东西串起来（一次最小实验）

```bash
# 1) 两个 netns
ip netns add red; ip netns add blue

# 2) 各建一根 veth，把宿主侧插到网桥上
ip link add veth-red  type veth peer name br-red
ip link add veth-blue type veth peer name br-blue
ip link set veth-red netns red
ip link set veth-blue netns blue

# 3) 网桥
ip link add br0 type bridge
ip link set br0 up
ip link set br-red master br0;  ip link set br-red up
ip link set br-blue master br0; ip link set br-blue up

# 4) 配 IP、起网卡
ip netns exec red  ip addr add 10.0.0.2/24 dev veth-red
ip netns exec red  ip link set veth-red up
ip netns exec red  ip link set lo up
ip netns exec blue ip addr add 10.0.0.3/24 dev veth-blue
ip netns exec blue ip link set veth-blue up
ip netns exec blue ip link set lo up

# 5) 验证
ip netns exec red ping -c1 10.0.0.3
ip netns exec red ip route
```

做完这个实验，你就已经「手写」了一遍 Pod 网络最基础的部分：netns + veth + bridge + IP。**CNI 插件做的事，本质就是把这个过程自动化，并把 IP 分配（IPAM）和路由通告接进来。**

### 1.7 这一节的常见误解

| 误解 | 事实 |
| --- | --- |
| 「容器有自己的内核」 | 没有。容器共享宿主机内核，只做 namespace / cgroup 隔离 |
| 「每个 Pod 是一台虚拟机」 | 不是。Pod 只是「一组共享 netns 的进程」 |
| 「Pod 的 IP 在宿主机上 ping 不到就是网络坏了」 | 要先确认从哪个 netns 发起、路由是否存在、是否被 NetworkPolicy 拦 |
| 「容器网络是 Docker 发明的」 | Docker 只是把 Linux 能力产品化；K8s 通过 CNI 规范把这些能力插件化 |

---

## 2. Kubernetes 的网络模型与 CNI

### 2.1 Kubernetes 对网络的三条要求

官方模型（[Cluster Networking](https://kubernetes.io/docs/concepts/cluster-administration/networking/)）只要求三件事：

1. **所有 Pod 之间可以直接通信**，不需要 NAT；
2. **所有节点与所有 Pod 之间可以直接通信**，不需要 NAT；
3. **Pod 看到的自己的 IP，和别人看到的它的一致**（没有「内外两个 IP」的错位）。

注意它**没有**规定必须用哪种实现。所以「K8s 网络」不是一个产品，而是**一组必须被满足的约束**，由 CNI 插件来兑现。

推论：

- Pod 到 Pod 是**直接 IP 通信**，不经过 Service，也不经过 kube-proxy；
- 「访问 Service」才需要 kube-proxy 做地址转换；
- 「Pod 没有 IP」时，连 DNS 都没法用（因为 DNS 也要发 UDP 包）。

### 2.2 Pod 的网卡到底是谁插的

现代集群（本集群是 containerd 1.7.15）的链路是：

```
kubelet
  └─ CRI: RunPodSandbox
       └─ containerd
            ├─ 启动 pause 容器（runc）→ 创建 netns（Pod 的“网络隔离域”）
            ├─ 读 /etc/cni/net.d/*.conf            ← 网络配置（type / ipam / 自定义字段）
            ├─ 执行 /opt/cni/bin/<type>，注入环境变量：
            │     CNI_COMMAND=ADD
            │     CNI_CONTAINERID=...
            │     CNI_NETNS=/run/netns/cni-xxxx    ← 运行时建好的 netns 路径
            │     CNI_IFNAME=eth0
            │     CNI_PATH=/opt/cni/bin
            │     stdin = 网络配置 JSON
            ├─ 插件（或它背后的 daemon）干活：
            │     ├─ 建 veth pair，宿主侧接网桥 / 配路由（取决于数据面）
            │     ├─ 把另一端塞进 CNI_NETNS，改名 eth0
            │     ├─ 进入 netns：ip addr add、ip route add
            │     └─ 需要地址时，委派 IPAM 插件（本地或远端）
            └─ stdout 返回 JSON：interfaces / ips / routes / dns
  └─ kubelet 把 ips[0].address 写进 Pod 的 status.podIP
```

> **常见误解**：「kubelet 直接调用 CNI」。更准确的说法是：**kubelet 调 CRI，containerd 的 CRI 插件按 CNI 规范调用插件**。早期 dockershim 时代是 kubelet 侧调，现在（1.22 + containerd）走 CRI。这也解释了为什么 Anchor 要挂 `/run/containerd` 目录——它需要和容器运行时打交道。

这里有三个容易被忽略、但排障时很关键的细节（[CNI 规范](https://www.cni.dev/docs/spec/)）：

1. **netns 是运行时创建的，不是 CNI 插件创建的。** 插件拿到的是一个路径（`CNI_NETNS`），它只负责「进去配置」。所以「Pod 卡在 sandbox 阶段」多半是运行时/CRI 的问题，不是 CNI 插件的问题。
2. **插件进程默认就在宿主机的网络域里跑。** 规范要求运行时「在自己的网络域（通常是 root netns）执行插件」。所以插件能碰宿主机的网卡和路由，是**规范给的位置**，不是靠 `hostNetwork`。
3. **IPAM 是「插件委派」。** 主插件需要地址时，会用**同一套环境变量**再执行一个 IPAM 插件（`ipam.type` 指向的二进制），由它返回 `ips` / `routes`。远端 IPAM 服务就是在这一步被调到的。如果 IPAM 失败，规范要求主插件先执行一次 `DEL` 回滚，再报错——这就是事件里 `failed to call hook [ipam-allocate]` 的来源。

### 2.3 CNI 规范：三个约定

CNI（Container Network Interface）是一个很薄的规范，只有三样东西：**配置文件、二进制、调用协议**。

先把「是什么 / 不是什么」分清，可以省掉很多误会：

| 常见说法 | 更准确的说法 |
| --- | --- |
| 「CNI 是一个插件进程 / 守护进程」 | CNI 是**规范**；插件是 `/opt/cni/bin/` 下的**可执行文件**，每次 `ADD`/`DEL` 起一个短命进程 |
| 「CNI 自己做全部事」 | 主插件可以把 IPAM **委派**给另一个插件，也可以**链式**组合（如 `bridge` + `tuning` + `portmap`） |
| 「CNI 负责分 IP」 | 不负责。分 IP 的是 IPAM 插件或它背后的服务 |
| 「CNI 会自己清理残留」 | 规范里有 `GC` / `CHECK`，但很多实现并不完整；清理常靠 agent 或人工 |
| 「CNI 一定用网桥」 | 不一定。`bridge` 只是最常见的一种；路由型、veth + 策略路由、eBPF 都可以 |
| 「CNI 会常驻维护网络」 | 插件基本无状态；常驻维护的是 `anchor-minion` 这类 agent |

**① 配置文件**：放在 `/etc/cni/net.d/`，JSON 格式。

```json
{
  "cniVersion": "0.3.1",
  "name": "mynet",
  "type": "bridge",
  "bridge": "cni0",
  "isGateway": true,
  "ipMasq": true,
  "ipam": {
    "type": "host-local",
    "ranges": [[{ "subnet": "10.244.1.0/24", "gateway": "10.244.1.1" }]]
  }
}
```

（以上是**通用示例**，不是本集群的真实文件；本集群的 `/etc/cni/net.d/` 内容本次没有读取。）

**② 二进制**：放在 `/opt/cni/bin/`，可执行文件，`type` 字段就是它的名字。

**③ 调用协议**：运行时通过环境变量 + stdin 调用，插件通过 stdout 返回 JSON：

| 环境变量 | 含义 |
| --- | --- |
| `CNI_COMMAND` | `ADD` / `DEL` / `CHECK` / `GC` / `STATUS` / `VERSION` |
| `CNI_CONTAINERID` | 容器 / sandbox ID |
| `CNI_NETNS` | 目标网络命名空间的路径 |
| `CNI_IFNAME` | 要在容器里创建的网卡名（如 `eth0`） |
| `CNI_ARGS` | 额外参数（如 `K8S_POD_NAMESPACE=...`） |
| `CNI_PATH` | 插件搜索路径 |

`ADD` 成功后返回类似：

```json
{
  "cniVersion": "0.3.1",
  "interfaces": [
    { "name": "eth0", "sandbox": "/var/run/netns/cni-xxxx" },
    { "name": "veth1234", "mac": "..." }
  ],
  "ips": [ { "address": "10.244.1.17/24", "gateway": "10.244.1.1" } ],
  "routes": [ { "dst": "0.0.0.0/0" } ],
  "dns": { "nameservers": ["192.168.0.10"] }
}
```

> 看到 `ips` 了吗？**Pod 的 IP 就是这个 JSON 里的 `address`**，一路回传给 kubelet。

> **再强调一次：插件 ≠ agent。** containerd 每次调用的 `/opt/cni/bin/<type>` 是**短命进程**；`anchor-minion` 是**常驻 agent**。两者常见的协作方式是「薄客户端 → 本地 daemon」（Cilium 就是这种结构）：客户端只负责把请求通过 unix socket 交给 daemon，由 daemon 真正进 netns 干活。
>
> **[待验证]** Anchor 很可能就是这种结构：`anchor-minion` 开了 2100 API、挂了 `/run/anchor-minion`（典型 socket 目录）、还挂了 `/run/netns` 和 `/run/containerd`——这些都是「daemon 常驻、客户端很薄」的迹象。但 `/opt/cni/bin` 里的二进制内容和 `/run/anchor-minion` 下的文件，本次没有读取。

> **插件可以链式组合。** CNI 配置里的 `plugins` 是一个列表，运行时按顺序执行；后一个插件拿到的 `prevResult` 是前一个的输出。常见组合：`bridge`（建网卡）→ `tuning`（写 sysctl）→ `portmap`（hostPort 规则）。所以「sysctl 调优」在标准 CNI 生态里也有现成位置（见 3.4 节）。

### 2.4 IPAM：地址从哪来

CNI 只规定了「怎么配网卡」，没规定「IP 从哪来」。IPAM（IP Address Management）是单独的一层，常见实现：

| 类型 | 做法 | 典型场景 |
| --- | --- | --- |
| `host-local` | 每个节点本地维护一个网段文件 | 简单、单机自治 |
| `dhcp` | 走 DHCP | 传统网络 |
| 云厂商 IPAM | 向 VPC 申请 ENI / 辅助 IP | 云上 underlay |
| **远程 IPAM 服务** | 向一个中心服务申请地址 | 大规模、需要统一地址池 |

**本集群就是最后一种**：

```yaml
# anchor/minion-config（[证据]）
ipam:
    default-mode: remote
    remote:
        server: ap-sg-1-general-c.anchor.sdn.shopeemobile.com:9628
        network-id: az-paidads
service:
    cluster-ip-cidr: 192.168.0.0/16
```

逐行读：

- `default-mode: remote`：IP 不是节点本地随便分的，要向远端 IPAM 申请；
- `server`：IPAM 服务地址（集群外部，Shopee SDN 域名）；
- `network-id: az-paidads`：**在哪个网络里分配**。同一个 IPAM 服务可能服务多个网络/集群，这个 ID 决定用哪个地址池；
- `service.cluster-ip-cidr: 192.168.0.0/16`：告诉 Anchor「这段是 Service VIP，别当 Pod IP 分出去」，同时也用于判断某个地址是不是 Service 地址。

IPAM 出问题是容器网络里最常见的故障之一，典型现象：

```
Pod 一直 ContainerCreating
  describe pod 事件：failed to call hook [ipam-allocate]: ...
```

> **[证据]** 本集群的 `node-problem-detector` 配置里正好有一条专门的规则：
>
> ```json
> { "type": "temporary", "reason": "IpamAllocationFailed",
>   "pattern": ".* preprocess failed: failed to call hook \\[ipam-allocate\\]: .*" }
> ```
>
> 这说明平台**预期** IPAM 分配失败会发生，并把它上报成 Node 事件。看到 `IpamAllocationFailed` 时，第一反应应该是「IPAM / Anchor 链路」，而不是「镜像拉不下来」。

### 2.5 本集群到底用没用什么数据面？

报告里有一句话很重要：

> 不要凭「网络插件」四个字认定它采用 Flannel 的 VXLAN、Calico 的 BGP 或某种 eBPF 数据面。

这是**证据边界**，不是知识缺陷。我们手上能确认的只有：

- Anchor 是 CNI 体系（挂 `/etc/cni/net.d`、`/opt/cni/bin`、`/run/netns`）；
- IPAM 是远程模式；
- Pod IP 是 `10.x` 大段（`10.104.41.223`、`10.193.181.174`、`10.212.25.222`），说明地址池跨多个节点段；
- `anchor-routes.yaml` 查询结果为空 → **Anchor Route 这个 CRD 已注册，但当前没有实例**。

不能确认的：

- 跨节点是路由（underlay）还是隧道（overlay）；
- 有没有 eBPF 程序、有没有加密；
- MTU、Pod 网段规划。

**这正是读 YAML 的正确姿势**：能确认的说确认，不能确认的标「未验证」，不要用「一般是……」补全成结论。

---

## 3. 本集群的 Anchor：把机制落到证据

### 3.1 三个组件，三种角色

| 组件 | 类型 | 命名空间 | 副本 / 状态 | 角色 |
| --- | --- | --- | --- | --- |
| `anchor-minion` | DaemonSet | `anchor` | 245/247 Ready | 节点侧网络 agent：初始化 CNI、接 IPAM、管容器网络环境 |
| `anchor-ipam-shim` | Deployment | `anchor` | 2 副本 | IPAM 适配层：把集群内的 IPAM 请求翻译后转给远端服务（调用方未验证，见 3.7） |
| `anchor-operator` | Deployment | `anchor` | 5 副本，选 master | 全局控制器：下发配置、分阶段升级、告警 |

这三个加起来的职责，正好覆盖第 2 节讲的「配置 + 二进制 + IPAM」三件事。它们之间谁管理谁、能不能绕过 operator 直接改，见 3.9 节。

### 3.2 `anchor-minion` 的 Pod 模板逐项读

```yaml
# anchor/anchor-minion（[证据]，有删节）
spec:
  template:
    spec:
      hostNetwork: true          # 用宿主机网络栈
      dnsPolicy: ClusterFirst
      priorityClassName: system-node-critical
      tolerations:
      - operator: Exists         # 容忍一切污点 → 所有节点都跑
      initContainers:
      - name: node-init
        command: ["sh", "-c", "/anchor-minion/init.sh"]
        env:                     # 把节点名、节点 IP 传进去
        - { name: NODE_NAME, valueFrom: { fieldRef: { fieldPath: spec.nodeName } } }
        - { name: NODE_IP,   valueFrom: { fieldRef: { fieldPath: status.hostIP } } }
        securityContext: { privileged: true }
      containers:
      - name: anchor-minion
        command: ["sh", "-c", "ulimit -l unlimited && /anchor-minion/run.sh"]
        ports:
        - { containerPort: 2100, hostPort: 2100, name: api }   # 健康检查 / API
        - { containerPort: 2101, hostPort: 2101, name: gops }  # Go 诊断
        securityContext: { privileged: true }
```

挂载（这才是重点）：

| 挂载点 | 来源 | 为什么需要 |
| --- | --- | --- |
| `/etc/cni/net.d` | hostPath | 写 CNI 配置文件，告诉 containerd 用哪个插件 |
| `/opt/cni/bin` | hostPath | 放 / 更新 CNI 二进制 |
| `/run/netns` | hostPath（HostToContainer） | 进入 Pod 的 netns 配置网卡 |
| `/run/containerd` | hostPath | 和容器运行时交互（socket / 状态） |
| `/run/anchor-minion` | hostPath | 自己的运行时状态 |
| `/var/log/anchor-minion` | hostPath | 日志落盘 |

**读法**：`initContainer` 先跑 `init.sh` 做节点初始化（从挂载推断是写 CNI 配置、放二进制），主容器 `run.sh` 常驻做后续维护。

> 关于「为什么这类 agent 必须是 `hostNetwork` + `privileged`」，单独放在 3.3 节展开——因为这两个开关经常被混为一谈。

### 3.3 为什么必须 `hostNetwork` + `privileged`

这两个开关解决的是**两个不同维度**的问题，少一个都不行：

| 开关 | 解决的问题 | 少了会怎样 |
| --- | --- | --- |
| `hostNetwork: true` | **在哪个网络栈里干活**（位置） | 进程待在自己的 Pod netns 里，`ip link` 只看到 Pod 自己的网卡，改不到宿主机 |
| `privileged: true` | **有没有权限干活**（能力） | 即使站在宿主机 netns 里，容器默认也没有 `CAP_NET_ADMIN`，`ip link add` 直接 `EPERM` |

#### `hostNetwork` 给了什么

1. **看到并修改宿主机的网络状态**：网卡、路由、iptables/nft、bridge、ARP；
2. **绑定宿主机端口**：`anchor-minion` 的 `hostPort 2100/2101` 就是直接在节点上监听；
3. **不依赖 Pod 网络**：这是「鸡生蛋」问题——**CNI agent 不能依赖它自己正在建设的网络**，否则网络坏了连修它的人都进不来；
4. **能访问 `127.0.0.1` 和 ClusterIP**：宿主机上的进程同样走 kube-proxy 的规则，所以 minion 可以在「Pod 网络还没建好」时去调 IPAM shim。

#### `privileged` 给了什么

容器默认的能力集里**有** `NET_RAW`、`NET_BIND_SERVICE`、`DAC_OVERRIDE`，但**没有**下表这些：

| 要做的操作 | 需要的 capability | 默认容器有吗 |
| --- | --- | --- |
| `ip link add veth` / 建 bridge / 改路由 / 写 iptables | `CAP_NET_ADMIN` | ❌ |
| `setns()` 进入 Pod 的 netns | `CAP_SYS_ADMIN` | ❌ |
| `mount` / 处理挂载传播（`HostToContainer`） | `CAP_SYS_ADMIN` | ❌ |
| `modprobe ip_vs` / `br_netfilter` | `CAP_SYS_MODULE` | ❌ |
| 写节点级 `/proc/sys/...` | 视参数而定，常需 `CAP_NET_ADMIN` / root | ❌ |
| 访问 `/dev/*`、绕过 seccomp / AppArmor | privileged 整体放开 | ❌ |

`privileged: true` ≈ 一次性给全这些能力，并放开设备、seccomp、AppArmor 的限制。

#### 为什么不能「只加 `NET_ADMIN`」

对比本集群三个节点组件就很清楚（[证据]）：

| 组件 | `hostNetwork` | 权限 | 它要做什么 |
| --- | --- | --- | --- |
| `node-local-dns` | ✅ | 只加 `NET_ADMIN` | 绑 `:53`、可能写 iptables —— 够用 |
| `kube-proxy` | ✅ | `privileged` | 写 iptables/IPVS、加载内核模块 |
| `anchor-minion` | ✅ | `privileged` | 操作 netns（`setns`）、挂载传播、写 CNI 目录、可能加载模块、写 sysctl |

只要涉及 **`setns` 进别人的 netns** 或 **mount**，`NET_ADMIN` 就不够，必须有 `SYS_ADMIN`；再加上模块加载、设备访问，最后基本就是 `privileged`。这是「按需授权不够用」的典型场景。

#### 一个容易混的点：插件进程 ≠ 容器

- containerd 调用的 `/opt/cni/bin/<type>` 是**宿主机上的 root 进程**，不受 Pod 的 `securityContext` 约束；
- `anchor-minion` 是**容器**，它的能力限制只作用于它自己；
- 如果 Anchor 是「薄客户端 + daemon」结构（2.3 节的推测），真正干活的 daemon 就在容器里——**这才是必须 `privileged` + `hostNetwork` 的原因**。

#### 代价：它等于节点 root

`privileged + hostNetwork + hostPath` 的组合，等于**容器逃逸后直接拿到节点 root**。所以这类 DaemonSet 必须：

- 镜像来源可信（本集群走内部 harbor，是加分项）；
- RBAC 最小化（`anchor-minion` 的 ServiceAccount 权限要单独审）；
- 严格控制谁能改这个 DaemonSet——**能改它，就等于能改整个集群的网络**。

> 顺带回答一个常见疑问：**CoreDNS 为什么不需要？** 因为它只是普通 Pod，只处理 DNS 请求，不碰宿主机网络。
>
> 另一个细节：`hostNetwork: true` + `dnsPolicy: ClusterFirst` 的 Pod，实际用的是**节点 DNS**（见 4.4）。所以 `anchor-minion` 解析不了 `svc.cluster.local` 是正常的，它也不需要。

### 3.4 `cni-config`：sysctl 不是 CNI 的参数

先直接回答一个常见疑问：

> **`sysctl-tuning` 不是 CNI 规范字段，也不是传给插件的命令行参数。** 它是 Anchor 自己的配置，由 `anchor-minion` 读取，最终的效果是**往内核的 `/proc/sys/net/...` 写值**。

证据也支持这一点：这个 ConfigMap 通过 projected volume 被挂成三个文件，放在**容器的 `/etc/anchor-minion/configmap/`** 下，而不是 `/etc/cni/net.d/`：

```yaml
# anchor-minion 的 volume（[证据]，已简化成 flow 写法）
volumes:
- name: anchor-configmap
  projected:
    sources:
    - configMap: { name: cluster-id,    items: [{ key: value,       path: cluster-id }] }
    - configMap: { name: minion-config, items: [{ key: anchor.conf, path: anchor.conf }] }
    - configMap: { name: cni-config,    items: [{ key: cni.conf,    path: cni.conf }], optional: true }
```

所以它是给 minion 读的，不是给 containerd 读的标准网络配置（`optional: true` 也说明：文件缺失时 agent 要能容错）。

#### 为什么放在 CNI 这一层做

因为这些参数**按 network namespace 生效，而且新建的 netns 会回到默认值，不会继承宿主机当前的调优**：

```text
在宿主机 sysctl -w net.core.somaxconn=65535
        ↓
新建的 Pod netns 里仍然是默认值（比如 4096）
        ↓
想让每个 Pod 都生效，必须在每个新 netns 里再设一遍
        ↓
谁最方便在每个新 netns 里设？—— CNI（它天然会进这个 netns）
```

标准 CNI 生态里也有对应做法：链一个 `tuning` 插件，配置里写 `sysctl`（[规范示例](https://www.cni.dev/docs/spec/) 里就有 `"sysctl": {"net.core.somaxconn": "500"}`）。Anchor 只是把这件事收进了自己的 agent。

#### 四个参数分别是什么

| 参数 | 默认（常见） | 调成 | 作用 | 风险 |
| --- | --- | --- | --- | --- |
| `net.ipv4.tcp_retries2` | 15（约 13~30 分钟才放弃） | **7**（约 1~2 分钟） | 已建立连接上重传多少次后判定对端死了；对端真挂了时更快失败，不会挂十几分钟 | 调太小，网络瞬断时可能误杀本来能恢复的连接 |
| `net.core.somaxconn` | 4096（老内核 128） | 65535 | `listen()` 的**已完成连接队列**上限，高并发建连时不易丢 | 只是上限，真正长度是 `min(应用 backlog, somaxconn)` |
| `net.ipv4.tcp_max_syn_backlog` | 1024~4096 | 65535 | **半连接队列**（收到 SYN、未完成握手）上限，抗 SYN 突发 | 可能被 SYN Flood 利用，通常配合 `syncookies` |
| `net.ipv4.tcp_tw_reuse` | 新内核默认 `2`（只对 loopback） | `1`（对所有出站连接） | 在时间戳可判定安全时，复用 `TIME_WAIT` 的**出站**连接，缓解主动发起方的临时端口耗尽 | 只对客户端有效；中间有 NAT/老防火墙时理论上可能异常；对服务端没有帮助 |

两个常见误解：

- `tcp_tw_reuse` **不会减少** `TIME_WAIT` 的数量，它只是允许「复用」；
- 它不是「TIME_WAIT 优化万能药」，生产上不要随手打开。这里由平台统一设定，属于网络团队的决策。

#### 执行者 vs 受益者

这些参数**不会**让 veth 建得更快，也不会让 CNI 插件更稳定。受益的是 **Pod 里的 TCP 连接**（无论是当服务端还是客户端）。对 CNI 来说，它只是「顺手把内核调优也做了」，因为只有它稳定地见到每个新 netns。

#### 验证与边界

```bash
# Pod 里
kubectl exec <pod> -- sysctl net.ipv4.tcp_retries2 net.core.somaxconn
# 节点上对比
sysctl net.ipv4.tcp_retries2 net.core.somaxconn
```

- 如果 Pod 里是 7、节点上是 15 → 说明确实按 Pod netns 写入；
- 如果两边都是 7 → 可能也写了宿主机；
- **是节点级还是 Pod 级、是在 node-init 阶段写一次还是每次 ADD 都写，本次没有验证。**

### 3.5 `cluster-id`：集群在 SDN 里的身份

```yaml
# anchor/cluster-id（[证据]）
data:
  value: cls-94kdwxfj[142D89A6]
immutable: true
```

- `cls-94kdwxfj` 是集群 ID（和节点域名 `*.cls-94kdwxfj.ecp.shopeemobile.com` 一致）；
- 方括号里像是一个部署/代际标识；
- `immutable: true`：**这个值不允许改**，改了就等于换了一个网络身份，会牵扯 IPAM 地址池、路由、防火墙规则。

配合 `minion-config` 的 `network-id: az-paidads`，可以理解为：

```
(cluster-id, network-id) → IPAM 服务里的一个地址池 / 网络域
```

### 3.6 `anchor-operator`：升级也要分阶段

```yaml
# anchor/operator-configmap（[证据]）
upgrade-strategy.conf: |
  stages:
    - { target-percent: 10,  delay-seconds: 600 }
    - { target-percent: 50,  delay-seconds: 240 }
    - { target-percent: 100, delay-seconds: 120 }
  max-unavailable-percent: 2
```

这是把 **CNI 当成了「节点级基础设施」** 来升级：先 10% 节点观察 10 分钟，再 50%，最后全量；任何阶段不可用节点超过 2% 就应当停下。

> **为什么 CNI 升级要这么小心**：CNI 是所有 Pod 网络的入口。如果新版本在某个内核上起不来，那一批节点上**所有新 Pod 都无法联网**，而且已有的 Pod 在网络中断时也会受影响。这比升级一个业务 Deployment 危险得多。

顺带一个证据：`anchor-minion` 这个 DaemonSet 自己也用了 `updateStrategy: OnDelete`（[证据]），当前 `updatedNumberScheduled: 247`——说明这轮 247 个节点都是按当前模板更新的。**同样是 `OnDelete`，全量更新需要有人（operator 或人）逐批删 Pod**，这和 9.7 节 NodeLocal 的「19/247」形成对照（后者是外部镜像迁移的有意渐进状态）。

### 3.7 `anchor-ipam-shim`：IPAM 的「适配层」

一句话：

> 它是**两个接口之间的翻译/适配层**（shim 的本义就是垫片），**不是 IPAM 服务本身，也不存地址**。

#### 为什么需要「垫片」

两边的「语言」不一样：

```text
左边：CNI 的 IPAM 协议（本地二进制、环境变量 + stdin/stdout JSON、同步短调用）
右边：Shopee SDN 的远端 IPAM 服务（HTTP/gRPC、要认证、要 network-id、可能限流）
```

直接让每个节点上的插件去适配远端协议，会有几个问题：

| 问题 | shim 怎么帮上忙 |
| --- | --- |
| 远端协议变更 | 只改 shim，节点上的插件不动 |
| 认证 / 网络出口 | 节点不必都持有远端凭证或出网权限，收敛到一处 |
| 可观测性 | 统一打日志、指标、告警（谁在申请、失败率多少） |
| 重试 / 限流 | 在 shim 做退避和并发控制，避免打爆 IPAM |
| 服务发现 | 节点拿到一个稳定的 ClusterIP（`192.168.26.22:80`），不用写死远端地址 |

从证据看也符合：

- 它复用 `cluster-id` 和 `minion-config` → 它得知道「我是哪个集群、哪个 network-id」，才能代你向远端申请；
- 它对外是 `Service 80 → 容器 8080`，2 副本 → 说明它是**被网络调用**的服务，而不是本地库；
- 名字叫 `ipam-shim`，不是 `ipam-server`。

```yaml
# anchor/anchor-ipam-shim Service（[证据]）
spec:
  clusterIP: 192.168.26.22
  ports:
  - { name: server, port: 80, targetPort: server }   # 命名端口 → 容器 8080
  selector: { app: anchor-ipam-shim }
```

> 注意 `targetPort: server` 是**命名端口**，真正的端口号（8080）写在 Pod 模板里。这种写法让「Service 端口」和「容器端口」解耦，改容器端口不用改 Service。

#### 一次 IP 分配大概长这样（箭头方向是推断）

```text
containerd 调 CNI ADD
   └─ /opt/cni/bin/anchor（或 minion daemon）
        └─ 需要 IP → 调 IPAM
             ├─ 路 A：直接请求远端 IPAM（minion-config 里的 server:9628）
             └─ 路 B：请求 shim 的 Service 192.168.26.22:80
                       └─ anchor-ipam-shim（2 副本，:8080）
                            └─ 带 cluster-id + network-id 请求远端 IPAM
                                 └─ 远端地址池（az-paidads）返回一个 IP
```

**到底是 A 还是 B、以及谁调谁，现有证据证明不了**（报告也明确写了「三个组件之间每个私有 RPC 的具体调用顺序，当前配置无法完整证明」）。`minion-config` 里同时有远端地址，说明 A 这条路也存在。

#### 两个副本够不够

- 对 247 个节点来说，2 副本不算多；但 IPAM 调用只在**新建 Pod** 时发生，不是每个请求都走，实际 QPS 取决于 Pod 创建速率；
- Service 是 ClusterIP + kube-proxy（本集群全局 `sh` 调度），**每个源节点会固定命中同一个 shim 副本**——两个副本的负载取决于节点 IP 的哈希分布，可能出现偏斜；
- 如果 shim 在「Pod 创建」关键路径上，它挂了 → 新 Pod 全部 `ContainerCreating` + NPD 报 `IpamAllocationFailed`；
- 这些都要看 shim 的指标/日志才能确认，属于**值得观察的容量点**。

#### 顺手澄清：集群里有三个「IPAM」

| 名字 | 管什么 | 谁实现 |
| --- | --- | --- |
| Service CIDR 分配 | 给 Service 分 ClusterIP（`192.168.0.0/16`） | kube-apiserver |
| **Pod IPAM** | 给 Pod 分 IP（`10.x`） | CNI / Anchor / 远端 IPAM |
| 云 IPAM | 给节点 / 网卡分 IP | 云平台 |

`anchor-ipam-shim` 属于第二个。

#### 怎么验证它

```bash
kubectl -n anchor get deploy,pod,endpoints -l app=anchor-ipam-shim -o wide
kubectl -n anchor get svc anchor-ipam-shim -o yaml
kubectl -n anchor logs deploy/anchor-ipam-shim --tail=100
# 节点上（只读）
cat /etc/anchor-minion/configmap/anchor.conf
ls -l /run/anchor-minion/
```

### 3.8 三个常见理解的纠正 + 故障画像

先把最常见的三个偏差列出来：

| 常见理解 | 更准确的说法 | 为什么重要 |
| --- | --- | --- |
| 「anchor-minion 创建 netns」 | **containerd 创建 netns**（pause 容器），CNI 插件拿到路径后 `setns` 进去配置 | Pod 卡在 sandbox 阶段，多半是运行时问题，不是 CNI 插件 |
| 「宿主机一定有个 docker0 式网桥」 | **可能**是 bridge，也可能是路由型（veth + 路由）；本集群证据不足 | 假设错方向，跨节点排障会走弯路 |
| 「Pod netns 里维护 IP」 | netns 里是**配置结果**（`ip addr`），**分配记录/租约**在远端 IPAM | IP 冲突、泄漏要去查 IPAM，不是看 netns |

然后是这一层的故障画像：

| 现象 | 可能在这一层的原因 | 先看什么 |
| --- | --- | --- |
| Pod 一直 `ContainerCreating`，事件里有 `ipam-allocate` | IPAM 服务不可达 / 地址池耗尽 / network-id 错 | Pod events、`anchor-minion` 日志、NPD 事件 `IpamAllocationFailed` |
| Pod 有 IP，但同节点 Pod 互 ping 不通 | 网桥 / veth / 路由没建好 | 节点上 `ip link`、`bridge link` |
| 同节点通，跨节点不通 | 路由没通告 / 隧道没起来 / 安全组 | 节点路由表、`ip route get <PodIP>` |
| 小包通、大包断 | MTU | `ping -M do -s 1472` |
| 某个节点上**所有** Pod 网络异常 | 该节点 `anchor-minion` 未 Ready / 版本不对 | `kubectl get pod -n anchor -o wide`、DS 的 `updatedNumberScheduled` |
| 新建 Pod 慢但存量正常 | IPAM 分配慢 / shim 副本不足 | `anchor-ipam-shim` 副本数与延迟 |

### 3.9 谁管理谁：operator、DaemonSet 与 tenant 模式的区别

3.1 节列了三个对象的类型，这里回答两个后续问题：**operator 到底怎么控制 minion / shim？** 以及**能不能绕过 operator 直接改？**

#### 三个对象的类型与滚动语义

| 对象 | 类型 | 副本 | 滚动方式（[证据]） | 谁在维护它 |
| --- | --- | --- | --- | --- |
| `anchor-minion` | DaemonSet | 245/247 | **`OnDelete`**：改模板不会自动重建 Pod | operator（见下方注解） |
| `anchor-ipam-shim` | Deployment | 2 | `RollingUpdate`，`maxSurge/maxUnavailable = 25%` | 不确定：有同版本注解，但 operator 配置里没有它 |
| `anchor-operator` | Deployment | 5 | `RollingUpdate`，25%/25% | 平台发布系统（operator 不会管自己） |

> 关键差异：**只有 minion 是 `OnDelete`**。这意味着「改模板」和「生效」之间隔着一个「删 Pod」的动作，而这个动作正好需要分阶段策略。

#### 证据：operator 接管 minion 的线索

| 证据 | 说明 |
| --- | --- |
| DS 注解 `shopee.com/cni.operator-take-over: "true"` | 声明这个 DS 由 operator 接管 |
| 三个对象都有 `anchor.addons.ecp.shopee.io/version: 2.11.12` | 它们是同一个 **addon bundle**，版本统一标注 |
| `upgrade-strategy.conf`：10% → 50% → 100%，`max-unavailable-percent: 2` | 分阶段滚动；2% × 247 ≈ **5 个节点**，10% ≈ 25 个 |
| minion DS 是 `OnDelete` | 必须有东西**主动删 Pod** 才能推进，正好对应上面的阶段 |
| operator 5 副本、`nodeSelector` master、`hostNetwork: true`、独立 ServiceAccount | 集群内控制器，有 API 身份，可能还要访问 SDN 侧网络 |
| CRD `routes.anchor.shopee.com`（kind `Route`，cluster-scoped）存在、**实例为空** | operator 可能也 reconcile 这类 CR，但当前没有配置 |
| RoleBinding / ClusterRoleBinding 查询 Forbidden | operator 的**具体权限和 watch 范围看不到** |

#### 推断的 reconcile 流程（未证实）

```text
         ┌──────────────────────────────────┐
         │ 期望状态：addon version 2.11.12  │
         │ （来自 operator 内置 / 发布系统）│
         └───────────────┬──────────────────┘
                         │ watch / 定时对账
                         ▼
         ┌──────────────────────────────────┐
         │ anchor-operator（Deployment ×5） │
         │ 1) 对比期望与实际                 │
         │ 2) patch DS / Deployment 模板     │
         │ 3) 按 10%/50%/100% 分批删 minion  │
         │ 4) 失败通过 Kafka 告警            │
         └───────┬──────────────────┬───────┘
                 │                  │
        patch DaemonSet       patch Deployment ?
                 ▼                  ▼
        anchor-minion        anchor-ipam-shim
       （OnDelete，需删 Pod）  （普通滚动）
```

这是典型的 **controller / operator 模式**：**level-triggered**（不断对比「期望」和「实际」）、**幂等**（重复执行结果一致）、**不直接操作节点**（只改 API 对象，由 kubelet / DS 控制器完成剩下的）。

> **未验证**：operator 是否 watch 某个 CR、是否用 leader election（5 副本通常 1 主 4 备）、**是否真的管 shim**、期望版本从哪里来。`operator-configmap` 里只有升级节奏和告警，**没有镜像版本**——说明期望状态很可能内置在 operator 镜像里（升级 operator = 升级整个 addon），或者在本次没采集到的 CR 里。

#### 为什么不是「operator + tenant」模式

「tenant」通常指**一个 operator 管很多个隔离的租户实例**，典型例子是本集群里 MinIO 的 `Tenant` CR：每个 Tenant 是一套独立的对象存储，operator 为它创建 StatefulSet、Service、用户等。

| 维度 | operator + tenant（如 MinIO） | Anchor |
| --- | --- | --- |
| 实例数量 | 一个集群里多个 tenant | 一个集群**只有一份**网络栈 |
| CR 语义 | 每个 CR = 一个新实例 | `Route` CR 更像「一条路由配置」，不是租户 |
| 隔离 | 租户之间资源/命名空间隔离 | 没有租户维度，是整个集群的基础设施 |
| 谁在用 | 业务团队各自申请 tenant | 平台统一管理，业务方不感知 |

更准确的类比是 **Calico 的 `Installation` CR + operator**、**Cilium 的 operator**、**OpenShift 的 ClusterOperator**：一个集群一份网络组件，operator 负责把它收敛到期望状态。

**结论：operator 模式——是；tenant 模式——不是。**

#### 能不能绕过 operator 直接改？

**技术上：能。** Kubernetes 没有「对象锁」，只要 RBAC 允许 `patch/update` `anchor` 命名空间里的对象就行。`operator-take-over: true` 只是**注解**，没有强制力。

**但实际上大概率不行，也不该这么做**：

| 直接改什么 | 会发生什么 | 风险 |
| --- | --- | --- |
| `kubectl edit ds anchor-minion` 改镜像 | **什么都不会发生**（`OnDelete`） | 最危险：以为改好了，旧 Pod 还在跑 |
| 手动 `delete pod` 推进 | 一次性删一批，绕过 10%/50%/100% 和 2% 上限 | 一批节点同时失去 CNI |
| 改 `minion-config` / `cni-config` | kubelet 延迟更新挂载文件，但 agent 是否 reload 未知 | 配置与进程不一致，且不会自动重启 |
| 改 shim Deployment | 立即按 25%/25% 滚动 | 若 shim 在 Pod 创建关键路径上，会影响新建 Pod |
| 任何直接改 | operator 下次 reconcile 可能**覆盖回去** | 改动「神秘消失」，排查困难 |

另外，业务身份连 RoleBinding 都读不到（[证据]：Forbidden），说明 `anchor` 命名空间对业务侧基本是只读或不可见——「变更不了」首先是**权限和流程**，不是 API 限制。

**正确的变更路径**（按可信度）：

1. **走平台的 addon 发布流程**：改 addon 版本，让 operator 按策略滚动——这是设计意图；
2. 如果 operator 有 CR / 配置对象，改那个对象（本次没采集到，需要平台确认）；
3. 只有紧急 hotfix 才直接动对象，并同步通知平台，避免被覆盖。

> 所以更准确的说法是：**「期望状态由 operator 拥有，人工改会被覆盖；而 operator 的可调参数（升级节奏、告警）并不包含镜像版本和网络参数」**。真正的变更入口在 addon 版本 / 发布系统这一层，不在 `operator-configmap` 的那几个参数里。

---

## 4. Pod 的网络身份与 `hostNetwork`

### 4.1 Pod IP 的生命周期

- Pod 创建时由 CNI 分配，**写进 `status.podIP`**；
- Pod 重建（哪怕是同一个 Deployment）会拿到**新 IP**；
- Pod 被删除后 IP 回收，可能过一会儿分给别人。

```
Pod A (10.104.1.5)  ──删除──►  IP 回收
Deployment 创建新 Pod B     ──►  10.104.1.9（通常是新地址）
```

**这就是 Service 存在的根本原因**：客户端不应该记 Pod IP。

> 一个常见的「服务发现」直觉错误：以为「同一个 Deployment 的 Pod 会保留 IP」。不会。只有 `StatefulSet` + Headless Service 才提供**稳定的名字**，但 IP 一样会变。

### 4.2 一个 Pod 内多个容器共享网络

同一个 Pod 里的容器共享**同一个 netns**：

- 它们看到同一个 `eth0`、同一个 IP；
- 容器之间用 `localhost` 互通；
- **端口不能重复**（都在一个端口空间里）。

```
Pod
┌────────────────────────────────┐
│  netns（共享）                  │
│  eth0 10.104.1.5  lo 127.0.0.1 │
│  ┌────────┐   ┌────────┐       │
│  │ app    │   │ sidecar│       │
│  │ :8080  │   │ :9090  │       │
│  └────────┘   └────────┘       │
└────────────────────────────────┘
   app 访问 sidecar: localhost:9090
```

> 所以「sidecar 注入」之所以可行，前提就是共享 netns。Istio 的 iptables 劫持、SPIRE 的 agent socket 挂载，都是建立在这个模型上。

### 4.3 `hostNetwork: true`：不要独立 netns

设置 `hostNetwork: true` 的 Pod **不创建独立 netns**，直接使用宿主机的网络栈：

| 特性 | 普通 Pod | `hostNetwork: true` |
| --- | --- | --- |
| 网络命名空间 | 独立 | 宿主机 root netns |
| Pod IP | CNI 分配 | 没有独立 IP，看到的是节点 IP |
| 端口 | 自己的端口空间 | **和宿主机共享**，可能冲突 |
| 可访问 `127.0.0.1` | 自己 | 宿主机上的服务 |
| 需要 `hostPort` | 不需要 | 直接用 `containerPort` 即可 |

> 节点组件为什么必须用 `hostNetwork`、以及为什么还要 `privileged`，见 3.3 节。

本集群的三个例子（[证据]）：

| 组件 | hostNetwork | 为什么 |
| --- | --- | --- |
| `anchor-minion` | true | 要改宿主机的 CNI 配置、netns、路由 |
| `kube-proxy` | true | 要写宿主机内核的 iptables / IPVS 规则 |
| `node-local-dns` | true | 要监听节点上的 `:53`，被所有 Pod 访问 |

> 反面例子：`coredns` 是 `hostNetwork: false`（[证据]），因为它只服务 `kube-dns` Service，没必要占宿主机端口。

### 4.4 `dnsPolicy` 与 hostNetwork 的坑

> 一句话：`dnsPolicy` **不决定「能不能访问集群 DNS」**，只决定 **kubelet 往这个 Pod 的 `/etc/resolv.conf` 里写什么**；而 `hostNetwork: true` 会让 `ClusterFirst` 被 kubelet 按 `Default` 处理。

#### 四种策略，实际产物是什么

| 策略 | kubelet 生成什么 | 常见场景 |
| --- | --- | --- |
| `ClusterFirst`（默认，非 hostNetwork） | `nameserver` = `--cluster-dns`；`search` = `<ns>.svc.<domain> svc.<domain> <domain>`（+ 节点 search）；`options` 含 `ndots:5` | 业务 Pod |
| `ClusterFirst` + `hostNetwork: true` | **按 `Default` 处理**：直接用节点 resolv.conf | CNI / kube-proxy 等节点 agent |
| `ClusterFirstWithHostNet` | 即使 hostNetwork 也生成集群版 | 需要按 Service 名访问的 hostNetwork agent |
| `Default` | 节点 resolv.conf（原样） | 节点 agent、CoreDNS |
| `None` | 空配置，必须由 `dnsConfig` 给 `nameservers` | 特殊定制 |

#### 同样写 `ClusterFirst`，两种文件

普通 Pod（`hostNetwork: false`）拿到的是集群版：

```text
search app.svc.cluster.local svc.cluster.local cluster.local
nameserver 192.168.0.10          # 来自 kubelet --cluster-dns
options ndots:5
```

`hostNetwork: true` 的 Pod 拿到的是节点版（内容随环境不同，这里只是示意）：

```text
search corp.shopee.io
nameserver 10.188.0.2
options ndots:1
```

> 注意：**Pod 的 YAML 里 `dnsPolicy` 字段仍然是 `ClusterFirst`**。kubelet 不会改写 spec，只在生成 sandbox 配置时按 `Default` 处理。所以 `kubectl get pod -o yaml` 看到的和实际生效的**不是一回事**——这是最容易误判的地方。

#### kubelet 的判断逻辑（伪代码）

```text
if dnsPolicy == None
        → 空配置（必须自带 dnsConfig，否则解析全废）

if hostNetwork and dnsPolicy == ClusterFirst
        → 按 Default 处理                       ← 关键的一条

if dnsPolicy == Default
        → 容器直接用节点 /etc/resolv.conf

if dnsPolicy == ClusterFirst                （非 hostNetwork）
        → nameserver = --cluster-dns
          search     = <ns>.svc.<domain> svc.<domain> <domain> + 节点 search
          options    = ndots:5

if dnsPolicy == ClusterFirstWithHostNet
        → 同 ClusterFirst（hostNetwork 也强制用集群 DNS）
```

#### 为什么有这条「退化」规则

1. **鸡生蛋**：`hostNetwork` Pod 大多是节点级基础设施（CNI、kube-proxy、日志/监控 agent）。如果它们依赖集群 DNS，CoreDNS 挂了之后，修 DNS 的组件自己也解析不了。
2. **它们要解析的往往是公司域名**：比如 SDN 的 `ap-sg-1-general-c.anchor.sdn.shopeemobile.com`，通常由公司内网 DNS 解析，节点 DNS 正好能答（仍需实测）。
3. **历史兼容**：`ClusterFirstWithHostNet` 是后来才加的 opt-in，早期 hostNetwork Pod 只有「用节点 DNS」这一种行为。

关键澄清：**不是「不能」，是「没配」**。hostNetwork Pod 和节点共享网络栈，数据面上完全能访问 kube-dns 的 ClusterIP（宿主机网络也走 kube-proxy 规则）：

```bash
# 名字解析会失败
kubectl exec -n anchor <anchor-minion-pod> -- nslookup kube-dns.kube-system.svc.cluster.local
# 但直接连 IP 是通的
kubectl exec -n anchor <anchor-minion-pod> -- nc -zv 192.168.0.11 53
```

#### 三个常见误解

| 误解 | 事实 |
| --- | --- |
| 「hostNetwork 就用不了集群 DNS」 | 能用。IP 直连没问题，只是 `nameserver` 没指向它；要按名字访问就显式 `ClusterFirstWithHostNet` |
| 「`Default` 就是不用 DNS」 | 用的是**节点 DNS**，一样会解析，只是不认识 `cluster.local` |
| 「改 `dnsPolicy` 能修网络不通」 | 它只改解析配置。连不通是路由 / Service / 策略层的问题 |

#### 本集群逐个对号

| 组件 | hostNetwork | dnsPolicy | 实际生效 | 结果 |
| --- | --- | --- | --- | --- |
| `anchor-minion` | ✅ | `ClusterFirst` | **节点 DNS**（退化） | 解析不了 `svc.cluster.local`；能解析 SDN 域名（前提是节点 DNS 支持），而它正好只需要后者 |
| `kube-proxy` | ✅ | `ClusterFirst` | **节点 DNS** | 连 apiserver 用 `127.0.0.1:16443`，不需要 DNS |
| `node-local-dns` | ✅ | `Default` | 节点 DNS | 显式写 `Default` 把意图写清楚；即使写 `ClusterFirst` 也会退化 |
| `coredns` | ❌ | `Default` | 节点 DNS | `forward . /etc/resolv.conf` 必须指向节点，**不能指向自己** |
| `anchor-operator` | ✅ | `ClusterFirst` | **节点 DNS** | 访问 apiserver 用 `KUBERNETES_SERVICE_HOST`（IP），不需要 DNS |
| `anchor-ipam-shim` | ❌ | `ClusterFirst` | **集群 DNS** | 普通 Pod，能解析 `*.svc.cluster.local` |

两个值得单独说：

- **`anchor-minion` 解析不了 `svc.cluster.local` 是正常的**：它要的是 SDN 域名，节点 DNS 能答；它不需要 Service 名。
- **`coredns` 必须是 `Default`**：它不是 hostNetwork，所以**不会**触发上面的退化规则。如果写成 `ClusterFirst`，`forward . /etc/resolv.conf` 会读到一个指向 `192.168.0.11`（它自己）的文件 → 转发给自己，`loop` 插件报错退出。

#### 什么时候才需要 `ClusterFirstWithHostNet`

典型场景：一个 hostNetwork agent 需要**按 Service 名字**访问集群内服务，比如监控 agent 要 `curl http://prometheus.lens-metrics:9090`。

```yaml
spec:
  hostNetwork: true
  dnsPolicy: ClusterFirstWithHostNet   # ← 强制 hostNetwork 也用集群 DNS
```

代价：这个 agent 从此**依赖 CoreDNS 可用**。对 CNI 这种「修网络」的组件通常不值得；对监控/日志 agent 可以接受。

#### 怎么验证 dnsPolicy 的效果

```bash
# 1) Pod 里最终的 resolv.conf（最直接）
kubectl exec -n anchor <pod> -- cat /etc/resolv.conf

# 2) spec 里写的策略（可能和实际生效不一致）
kubectl get pod -n anchor <pod> -o jsonpath='{.spec.dnsPolicy}{"\n"}'
kubectl get pod -n anchor <pod> -o jsonpath='{.spec.hostNetwork}{"\n"}'

# 3) 实测
kubectl exec -n anchor <pod> -- nslookup kube-dns.kube-system.svc.cluster.local
kubectl exec -n anchor <pod> -- nslookup ap-sg-1-general-c.anchor.sdn.shopeemobile.com

# 4) 节点的 DNS 是什么
cat /etc/resolv.conf
```

---

## 5. Service：把「会变的 Pod IP」变成「稳定的入口」

### 5.1 为什么需要 Service

```
没有 Service：
  客户端 → 10.104.1.5:8080     Pod 重建后变成 10.104.1.9 → 客户端挂

有 Service：
  客户端 → redis.default.svc.cluster.local:6379（稳定）
              → ClusterIP 192.168.12.34:6379（稳定）
                   → kube-proxy 规则 → 某个 Ready 的 PodIP:6379（会变，但客户端无感）
```

Service 提供三件事：

1. **稳定的地址**（ClusterIP / DNS 名字）；
2. **后端选择**（按 label selector 找 Pod）；
3. **只把流量发给 Ready 的 Pod**（结合 readinessProbe）。

### 5.2 Service 的几个关键字段

```yaml
apiVersion: v1
kind: Service
metadata:
  name: redis
  namespace: default
spec:
  type: ClusterIP            # ClusterIP / NodePort / LoadBalancer / ExternalName
  selector:
    app: redis               # 选哪些 Pod 当后端
  ports:
  - name: redis
    port: 6379               # Service 自己的端口（客户端连这个）
    targetPort: 6379         # 容器里的端口（可以写名字）
    protocol: TCP
  sessionAffinity: None      # 是否按客户端 IP 粘住
```

| 字段 | 含义 | 常见错误 |
| --- | --- | --- |
| `port` | ClusterIP 上暴露的端口 | 写成容器端口，导致「Service 端口」和「容器端口」混为一谈 |
| `targetPort` | 转发到容器的哪个端口 | 容器实际监听端口不同却没改 |
| `selector` | 选 Pod 的标签 | 标签拼错 → Endpoints 为空 → 连接失败 |
| `type` | 暴露方式 | 以为 `ClusterIP` 能被集群外访问 |

### 5.3 ClusterIP 是「假」的：为什么 ping 不通

**ClusterIP 不属于任何一块网卡**（iptables 模式下）。它只是一条「看到目标 IP 是 X，就改写成 Y」的规则。

```
# iptables 模式下（示意）
-A KUBE-SERVICES -d 192.168.0.11/32 -p tcp --dport 53 -j KUBE-SVC-XXXX
-A KUBE-SVC-XXXX -m statistic --mode random --probability 0.2 -j KUBE-SEP-A
...
-A KUBE-SEP-A -p tcp -j DNAT --to-destination 10.104.41.223:53
```

- **TCP / UDP 到 `port` 的包**会被 DNAT 到后端；
- **ICMP（ping）没有对应规则**，所以 ping ClusterIP 通常**不通**；
- 但在 **IPVS 模式**下，kube-proxy 会把所有 ClusterIP 绑到 `kube-ipvs0` 这个 dummy 网卡上，于是本机可能直接回 ICMP —— **所以 ping 通不通根本不能用来判断 Service 是否可用**。

#### 为什么 `ping` 和 `curl` 的结果不一样

把 ClusterIP 想成「公司总机」：

- ClusterIP = 总机号码；
- Service 的 `port` = 分机号；
- kube-proxy = 总机的转接规则：「拨 8080 转给某个 Pod」；
- `curl VIP:8080` = 拨总机 + 分机，规则生效；
- `ping VIP` = 只拨总机、不说话（ICMP 没有端口），没有分机规则，总机不会转。

ClusterIP 本质上不是一台主机，而是一组**按「协议 + 端口」匹配的 NAT 规则**：

| 你的包 | 有端口吗 | 会命中 Service 规则吗 | 结果 |
| --- | --- | --- | --- |
| ICMP echo（`ping`） | 没有 | 不会 | 不被转发 |
| TCP/UDP 到 `servicePort` | 有 | 会 | DNAT 到 PodIP |

两种模式下 `ping` 的表现不同：

**iptables 模式**（VIP 不在任何网卡上）：

```text
ping VIP      → 普通路由 → VIP 不是本机地址 → 走默认网关 → 没人回 → 超时
curl VIP:port → PREROUTING/OUTPUT → KUBE-SERVICES 命中 → DNAT → 通
```

**IPVS 模式**（VIP 绑在 `kube-ipvs0` 上）：

```text
ping VIP      → VIP 是本机地址 → 内核直接回 ICMP（回包来自节点，不是后端）
curl VIP:port → IPVS VS 命中 → DNAT 到 PodIP → 通
```

所以在 IPVS 集群里，`ping <ClusterIP>` **可能反而是通的**——但那是节点自己回的，和后端、Endpoints 都没有关系。

**结论**：`ping` 不能作为 Service 的健康检查：

- iptables 模式：ping 永远不通，即使服务正常；
- IPVS 模式：ping 可能永远通，即使后端全挂；
- 正确做法：`curl`/`nc` 测端口 + `kubectl get endpoints` 看后端。

**正确验证方式**：

```bash
curl -v telnet://192.168.0.11:53        # 或 nc -zv
curl -v http://my-svc:8080/healthz
```

> 另一个坑：`kubectl port-forward svc/xxx` 是**通过 apiserver 转发**的，不经过 Service 的 iptables/IPVS 规则（它是直接找到 Pod 端口）。所以 port-forward 通了**不能证明** Service 本身没问题。

### 5.4 Endpoints / EndpointSlice：谁真正在接流量

Service 只是「意图」，**后端列表**由 Endpoints / EndpointSlice 记录：

```
Service (selector: app=redis)
        │  endpoint controller 持续匹配
        ▼
Endpoints / EndpointSlice
        │  只包含「Ready」的 Pod（默认）
        ▼
[10.104.1.5:6379, 10.193.7.2:6379, ...]
        │
        ▼
kube-proxy 读它 → 生成转发规则
```

几个容易忽略的点：

1. **Pod 不 Ready 就不在地址列表里**（除非 `publishNotReadyAddresses: true`）；
2. Pod 变成 NotReady 后，要从 Endpoints 里摘掉，需要一点时间（kubelet 探测 → 状态更新 → endpoint controller 同步）；
3. 查后端要用 `kubectl get endpoints` 或 `kubectl get endpointslice -n <ns> -l kubernetes.io/service-name=<svc>`。

本集群的实例（[证据]）：

```
kube-dns          ClusterIP 192.168.0.11     Endpoints: 5 个 10.x 地址
kube-dns-upstream ClusterIP 192.168.162.44   Endpoints: 同一组 5 个地址
```

> **初学者最容易混的地方**：`kubectl get svc kube-dns` 看到 `192.168.0.11`，`kubectl get endpoints kube-dns` 看到 `10.104.41.223 ...`。前者是 VIP，后者是真实 Pod IP，**它们本来就该不同**。

### 5.5 四种 Service 类型 + Headless

| 类型 | 访问方式 | 谁实现 | 典型用途 |
| --- | --- | --- | --- |
| `ClusterIP` | 集群内 `VIP:port` | kube-proxy | 绝大多数内部服务 |
| `NodePort` | 任意节点 `IP:30000-32767` | kube-proxy | 临时暴露 / 自建 LB |
| `LoadBalancer` | 外部 LB 的 IP | 云控制器 / MetalLB | 对外服务 |
| `ExternalName` | CNAME 到外部域名 | CoreDNS | 把外部依赖伪装成集群内名字 |
| `ClusterIP: None`（Headless） | **没有 VIP**，DNS 直接返回所有 Pod IP | CoreDNS | StatefulSet、需要客户端自己选后端 |

**Headless 的两面性**：

- 好处：客户端能拿到所有 Pod IP，自己做负载均衡 / 分片 / 一致性哈希；
- 坏处：DNS 返回的 A 记录数量 = Pod 数量。本集群的 `anchor-minion-prometheus` 就是 Headless（`clusterIP: None`），selector 选 `app: anchor-minion`，**意味着一条查询最多返回 247 个 A 记录（只算 Ready 的 Pod）**——这种服务不适合给普通客户端用。

### 5.6 本集群的 Service 实例

| Service | 命名空间 | ClusterIP | 端口 → targetPort | 后端 | 说明 |
| --- | --- | --- | --- | --- | --- |
| `kube-dns` | kube-system | `192.168.0.11` | 53/UDP、53/TCP、9153/TCP | CoreDNS ×5 | 集群 DNS 入口 |
| `kube-dns-upstream` | kube-system | `192.168.162.44` | 53/UDP、53/TCP | 同一组 CoreDNS | NodeLocal 的上游专用 VIP |
| `anchor-ipam-shim` | anchor | `192.168.26.22` | 80 → `server`(8080) | 2 副本 | IPAM 适配 |
| `anchor-minion-prometheus` | anchor | `None`（Headless） | 2100 | 全部 anchor-minion | 指标抓取 |
| `kube-proxy-prometheus` | kube-system | `None`（Headless） | 10249 | 全部 kube-proxy | 指标抓取 |

> **[证据]** 本次导出的 180 个 Service 里，**51 个有 ClusterIP，全部在 `192.168.x.x`**，与 Anchor 配置的 `service.cluster-ip-cidr: 192.168.0.0/16` 一致；另外 **129 个是 Headless**（`clusterIP: None`）。而 Pod IP 是 `10.x`，两段完全不重叠——这是良好的规划（Service 段和 Pod 段不应重叠，否则路由会打架）。

### 5.7 这一节的常见误解

| 误解 | 事实 |
| --- | --- |
| 「ClusterIP 是某个 Pod 的 IP」 | 它是独立分配的虚拟 IP，和 Pod 无关 |
| 「Service 会做健康检查」 | 不会。探针是 kubelet 做的，Service 只是消费 Pod 的 Ready 状态 |
| 「Service 是负载均衡器进程」 | 不是进程。数据面是内核规则（iptables/IPVS），kube-proxy 只负责写规则 |
| 「ping 不通说明 Service 坏了」 | ping 走 ICMP，Service 只处理配置的 TCP/UDP 端口 |
| 「改完 Service，所有客户端立刻生效」 | 规则同步有周期（本集群 `syncPeriod: 30s`），DNS 还有缓存 TTL |

### 5.8 Service 的 VIP 与域名：两层地址，不要混着判断

Service 对外有两个「地址」，分别由两套机制维护：

| 层 | 是什么 | 谁维护 | 失败时你会看到 |
| --- | --- | --- | --- |
| **VIP**（ClusterIP） | `192.168.x.x:port`，内核规则把它 DNAT 到某个 PodIP | kube-apiserver 分配 + kube-proxy 写规则 | `connection timed out` / `connection refused` |
| **域名** | `<svc>.<ns>.svc.<cluster-domain>`，A 记录解析成 VIP | CoreDNS 的 `kubernetes` 插件 | `no such host` / `NXDOMAIN` / 解析超时 |

两句话记住：

> **VIP 能用，不代表域名能用；域名能解析，也不代表服务能连上。**
>
> 前者取决于「解析配置有没有指向集群 DNS」，后者取决于「Endpoints 里有没有 Ready 的 Pod」。

#### 谁能用 VIP，谁不能用

| 位置 | 能用 ClusterIP 吗 | 原因 |
| --- | --- | --- |
| 任意 Pod（任何命名空间） | ✅（受 NetworkPolicy 影响） | 内核规则在每个 Pod 所在节点上都生效 |
| 节点上的进程（hostNetwork / 宿主机） | ✅ | kube-proxy 把规则写在 **host netns** 里 |
| 集群外部 | ❌ | 需要 NodePort / LoadBalancer / 入口 |
| Headless Service | ❌（没有 VIP） | `clusterIP: None` |
| ExternalName | ❌（没有 VIP） | 只是一个 CNAME |

注意：**VIP 是集群级的，和命名空间无关**；同一命名空间并不是用 VIP 的前提。

#### 域名怎么拼

```text
<service 名> . <namespace> . svc . <cluster-domain> .
   redis          default       svc    cluster.local
```

| 部分 | 来自哪里 |
| --- | --- |
| `redis` | `Service.metadata.name` |
| `default` | `Service.metadata.namespace` |
| `svc` | 固定标识（Pod 记录用的是 `pod`） |
| `cluster.local` | 集群域，来自 kubelet `--cluster-domain` 和 CoreDNS 的 `kubernetes cluster.local ...` |

本集群的两个现成例子：

```text
kubernetes.default.svc.cluster.local    → 192.168.0.1    （默认 Service）
kube-dns.kube-system.svc.cluster.local  → 192.168.0.11   （CoreDNS 入口）
```

#### 为什么短名字也能用：search + ndots

Pod 的 `/etc/resolv.conf` 里有 search 列表（见 7.3），所以同一个名字在不同写法下查询次数不同：

| 写法 | 从 `app` 命名空间看 | 结果 |
| --- | --- | --- |
| `redis` | 补 `<自己的 ns>`：`redis.app.svc.cluster.local` | 只有**同命名空间**能命中 |
| `redis.default` | 补 `svc.cluster.local`：`redis.default.svc.cluster.local` | 跨命名空间可用（第 2 次查询命中） |
| `redis.default.svc.cluster.local` | 绝对域名 | 任何命名空间都可用（1 次查询） |

> **`redis.default` 为什么能跨命名空间？**
>
> resolver 不会把名字拆成「服务.命名空间」——它只是**字符串拼接**：`你写的名字 + "." + search 后缀`。所以 `redis.default` 的候选是：
>
> 1. `redis.default.app.svc.cluster.local`：`redis.default` 后面被拼上了 Pod 自己的 `app`，形状不是 `<svc>.<ns>.svc.<zone>` → NXDOMAIN
> 2. `redis.default.svc.cluster.local`：恰好是合法 FQDN（`redis` + `default` + `svc` + `cluster.local`）→ ✅ 命中
>
> 目标命名空间 `default` 已经写在名字里，第二个后缀又是固定的 `svc.cluster.local`，所以从**任何**命名空间查都一样。

**「同命名空间能写短名」不是特权，只是 search 列表第一条正好是自己的命名空间。**

#### 为什么节点上 VIP 通、域名却不行

- VIP 通：kube-proxy 的规则写在节点的 host netns 里，宿主进程访问 `192.168.0.11:53` 会被正常 DNAT；
- 域名不行：节点的 `/etc/resolv.conf` 指向公司 DNS，它不认识 `cluster.local`（见 4.4 的 `hostNetwork` 退化规则）。

所以在节点上验证域名，要么显式指定集群 DNS，要么绕过解析：

```bash
dig @192.168.0.11 kube-dns.kube-system.svc.cluster.local +short   # 显式问集群 DNS
curl --resolve redis.default.svc.cluster.local:6379:192.168.12.34 ...  # 绕过 DNS
```

#### CoreDNS 是怎么“生成”这些记录的

CoreDNS 的 `kubernetes` 插件 watch Service / Endpoints，把结果放在内存里，**不是每次查询都去打 apiserver**：

| Service 类型 | 记录 |
| --- | --- |
| 普通 ClusterIP | `A` 记录 = **VIP**（不是 Pod IP） |
| Headless（`clusterIP: None`） | `A` 记录 = **每个 Ready Pod 的 IP** |
| ExternalName | `CNAME` 到外部域名 |
| 任意 Service | `SRV`：`_<port>._<proto>.<svc>.<ns>.svc.<domain>` |
| Pod（`pods insecure`） | `<ip-用-横线>. <ns>.pod.<domain>` |
| 反查 | `<倒序 IP>.in-addr.arpa` → PTR |

两个容易误判的点：

- **Service 没有 Endpoints 时，A 记录照样存在**（记录来自 Service 对象，不是来自 Pod）。`dig` 能拿到 VIP，但 `curl` 连不上——这就是「解析成功 ≠ 可访问」。
- Headless / ExternalName **没有 VIP**，所以「VIP 能通」这句话对它们不成立，只能靠 DNS。

#### 「域名不行」的排查清单

| 现象 | 最可能的原因 | 先查什么 |
| --- | --- | --- |
| `NXDOMAIN` | 名字拼错 / 跨命名空间没带 ns / 集群域不是 `cluster.local` | `kubectl get svc -n <ns>` 核对 `name`；`grep kubernetes /etc/coredns/Corefile` |
| 在节点或 hostNetwork Pod 上失败 | 用的是节点 DNS | `cat /etc/resolv.conf`；`dig @192.168.0.11 ...` |
| 解析成功但连不上 | Endpoints 为空 / 端口错 / NetworkPolicy | `kubectl get endpoints <svc>` |
| 换了 IP 后仍解析到旧地址 | CoreDNS/NodeLocal TTL（30s） | 等 30~60 秒再试 |
| 只有某个命名空间失败 | `search` 截断 / `ndots` 被改过 | `cat /etc/resolv.conf` |
| 全集群都失败 | CoreDNS 或 kube-dns Service 异常 | `kubectl get pod -n kube-system -l k8s-app=kube-dns`、`get endpoints kube-dns` |

#### 验证命令

```bash
# Pod 里（应该能解析）
getent hosts kube-dns.kube-system.svc.cluster.local
getent hosts kube-dns.kube-system
getent hosts kube-dns          # 只在同命名空间有效

# 节点上（默认解析失败，但 VIP 通）
getent hosts kube-dns.kube-system.svc.cluster.local   # 失败
curl -v telnet://192.168.0.11:53                      # 通
dig @192.168.0.11 kube-dns.kube-system.svc.cluster.local +short

# 确认 A 记录指向的是 VIP
kubectl get svc -n kube-system kube-dns -o jsonpath='{.spec.clusterIP}{"\n"}'
```

---

## 6. kube-proxy：把「Service 地址」翻译成「Pod 地址」

### 6.1 它的角色：只写规则，不搬数据

kube-proxy 是一个**控制面 agent**：

```
watch Service / EndpointSlice / Node
        │
        ▼
计算「哪些 VIP:port 要转到哪些 PodIP:port」
        │
        ▼
写内核规则（iptables 或 IPVS）
        │
        ▼
数据包由内核直接处理，不经过 kube-proxy 进程
```

所以：

- **kube-proxy 挂了，已有规则还在**，已有连接通常还能通；
- 但新 Service、后端变化不会同步，新连接可能打到已经死掉的 Pod；
- 它**不分配 IP**，也**不参与 DNS**。

### 6.2 本集群的 kube-proxy 配置逐项读

Pod 模板（[证据]）：

```
hostNetwork: true            # 必须：规则要写到宿主机
privileged: true             # 必须：改 iptables/IPVS、加载模块
priorityClassName: system-node-critical
nodeSelector: kubernetes.io/os: linux
nodeAffinity: 排除 liqo.io/type=virtual-node   # 虚拟节点不跑
args:
  --config=/var/lib/kube-proxy/config.conf
  --hostname-override=$(NODE_NAME)
  --v=3
volumeMounts:
  /var/lib/kube-proxy   ← ConfigMap
  /run/xtables.lock     ← 宿主机文件锁，避免并发改 iptables
  /lib/modules (ro)     ← 可能加载 ip_vs 等内核模块
```

配置文件 `config.conf`（[证据]）：

| 配置 | 值 | 含义 |
| --- | --- | --- |
| `mode` | **`ipvs`** | 用 IPVS 做 Service 转发，而不是 iptables |
| `ipvs.scheduler` | **`sh`** | 调度算法：source hashing（按源 IP 哈希） |
| `ipvs.syncPeriod` | 30s | 多久校对一次 IPVS 规则 |
| `ipvs.strictARP` | false | 与 DSR / keepalived 场景相关，这里关闭 |
| `iptables.syncPeriod` | 30s | iptables 侧规则的同步周期 |
| `iptables.masqueradeBit` | 14 | 出集群流量的 SNAT 标记位（`0x4000`） |
| `conntrack.maxPerCore` | 32768 | 每核 conntrack 上限 |
| `conntrack.min` | 131072 | 总量下限 |
| `conntrack.tcpEstablishedTimeout` | 24h | 已建立 TCP 连接的跟踪超时 |
| `conntrack.tcpCloseWaitTimeout` | 1h | CLOSE_WAIT 状态的跟踪超时 |
| `metricsBindAddress` | `0.0.0.0:10249` | 指标端口 |
| `healthzBindAddress` | `0.0.0.0:10256` | 健康检查端口 |
| `oomScoreAdj` | -999 | 尽量不被 OOM Kill |
| `clientConnection.qps/burst` | 5 / 10 | 访问 apiserver 的限速 |
| `clientConnection.kubeconfig` | `/var/lib/kube-proxy/kubeconfig.conf` | 指向 `https://127.0.0.1:16443` |

> **`https://127.0.0.1:16443` 是什么意思**：每个节点上有一个本地 API 入口（可能是 haproxy / nginx / 其他代理），kube-proxy 通过它访问 apiserver，而不是直连某个 master。**监听 16443 的进程不在本次证据里**（它不在 Pod 列表里，可能是宿主机进程），所以「这个本地入口怎么部署的」是未验证项。

> **可疑点：`clusterCIDR: 172.16.0.0/12` 出现在 `clientConnection` 下面**。上游的 `KubeProxyConfiguration` 里，`clusterCIDR` 是顶层字段，不会放在 `clientConnection` 里；而且本集群实际 Pod IP 是 `10.x`，和 `172.16.0.0/12` 也对不上。所以**不要把这个值当作「本集群 Pod CIDR」**。这很可能是配置拼接/版本差异留下的字段，是否生效需要看 kube-proxy 启动日志（本次未读取）。

### 6.3 IPVS 模式下，一个包是怎么被转发的

```
Pod A 访问 192.168.0.11:53
        │
        ▼
节点内核 PREROUTING
        │  命中 IPVS 虚拟服务（VIP:port）
        ▼
IPVS 按调度算法（sh：源 IP 哈希）选一个 real server
        │
        ▼
DNAT：目标改成 10.104.41.223:53
        │
        ▼
路由到 veth → 目标 Pod
```

关键实现细节：

1. **`kube-ipvs0` dummy 网卡**：kube-proxy 把所有 ClusterIP（以及 `externalIPs`、LB 入口 IP）绑到这张**没有真实收发能力**的网卡上。目的不是「用它转发」，而是让内核把这些 VIP 当成**本地地址**——否则发往 VIP 的包会被路由到默认网关，根本进不了 IPVS 的钩子；
2. **真正转发的是 `ip_vs`**：每个 `VIP:port` 建一个 virtual service，Endpoints 里的 PodIP 作为 real server。只绑 IP、没有 virtual service，照样不通；
3. **IPVS 是内核模块**（`ip_vs`、`ip_vs_sh`、`ip_vs_rr` 等），需要 `/lib/modules` 和 privileged；
4. **conntrack 仍然是必需的**：SNAT、回程包的反向转换都依赖 conntrack；
5. 查看规则（节点上）：

```bash
ipvsadm -Ln
# IP Virtual Server version 1.2.1 (size=4096)
# Prot LocalAddress:Port Scheduler Flags
#   -> RemoteAddress:Port           Forward Weight ActiveConn InActConn
# TCP  192.168.0.11:53 sh
#   -> 10.104.41.223:53             Masq    1      0          0
#   -> 10.104.74.170:53             Masq    1      0          0
#   ...
```

（以上输出为**示意**，本次没有在节点上执行。）

> **常见误解：`kube-ipvs0` 不是转发器。**
>
> 它是一张 dummy 网卡，不搬任何包，只负责「让 VIP 看起来是本地地址」。把包按 VIP 做 DNAT、按 `sh` 选后端，都是 `ip_vs` 内核模块干的（`ipvsadm -Ln` 里那些行）。
>
> | 角色 | 负责什么 |
> | --- | --- |
> | kube-proxy | watch Service / EndpointSlice / Node，计算并写规则 |
> | `kube-ipvs0` | 把 VIP 标记成本地地址（dummy，不转发） |
> | `ip_vs` | 四层转发：选 real server + DNAT |
> | conntrack | 回程包的反向转换 |
>
> 两个必要条件缺一不可：`ip addr show kube-ipvs0` 能看到 VIP，**并且** `ipvsadm -Ln` 里有对应的 virtual service。只有前者时，包会被本机接住但没有后端，表现为 `connection refused`。
>
> 另外：virtual service 是按 **IP:port** 建的，不是只按 IP；Headless Service（无 VIP）、ExternalName 根本不会出现在这里。

#### 怎么把 `ip addr` 里的 VIP 对回端口 / Service

`ip addr` 只有 L3（IP），**端口在 IPVS 的 virtual service 里**：

```bash
sudo ipvsadm -Ln                  # 所有 VIP:port → real server
sudo ipvsadm -Ln -t 192.168.0.11:53   # 只看某个 TCP VIP
sudo ipvsadm -Ln -u 192.168.0.11:53   # UDP
sudo ipvsadm -Lnc                 # 当前连接（谁 → 哪个 VIP → 哪个后端）
```

| 想知道 | 命令 |
| --- | --- |
| 这个 VIP 上有哪些端口 | `ipvsadm -Ln` |
| 这个 VIP 是哪个 Service | `kubectl get svc -A -o wide \| grep -w <VIP>` |
| 后端是哪些 Pod | `kubectl get endpoints <svc> -n <ns>` / `kubectl get endpointslice -n <ns> -l kubernetes.io/service-name=<svc>` |
| 现在谁在连、落到哪 | `ipvsadm -Lnc`、`conntrack -L \| grep <VIP>` |
| 为什么 `ss` 看不到 VIP | IPVS 在内核里做，没有用户态 socket；`ss` 只显示真实监听（比如 NodeLocal 的 `192.168.0.10:53`） |

> 如果 `ip addr` 里能看到 VIP，但 `ipvsadm -Ln` 里没有对应的 virtual service：要么规则还没同步（`syncPeriod: 30s`），要么这个 IP 只是 `externalIPs` / LB 入口，需要看 kube-proxy 日志。

> **节点上没有 `ipvsadm` 怎么办**（很常见，kube-proxy 是直接走 netlink 的，不依赖它）：
>
> ```bash
> sudo /usr/sbin/ipvsadm -Ln      # 先确认是不是 PATH 问题（非 root 的 PATH 常缺少 sbin）
> cat /proc/net/ip_vs             # 格式与 ipvsadm -Ln 基本一致，含 VIP:port 与 real server
> cat /proc/net/ip_vs_conn        # 当前连接
> ```
>
> 注意 `/proc/net/ip_vs` 是**按 netns** 的，必须在宿主机 netns 里读；在普通 Pod 里读只会看到空的。

> `/proc/net/ip_vs` 里的地址和端口都是**十六进制**：8 位十六进制 = IPv4（每 2 位一段），4 位 = 端口。例如 `C0A88F3A:1F90` = `192.168.143.58:8080`（`C0`=192、`A8`=168、`8F`=143、`3A`=58；`1F90`=8080）。批量解码：
>
> ```bash
> python3 - <<'PY'
> import re
> def ip4(h): return ".".join(str(int(h[i:i+2], 16)) for i in (0, 2, 4, 6))
> for line in open("/proc/net/ip_vs"):
>     line = line.strip()
>     m = re.match(r"^(TCP|UDP)\s+([0-9A-Fa-f]{8}):([0-9A-Fa-f]{4})\s+(\S+)", line)
>     if m:
>         print(f"{m.group(1)} {ip4(m.group(2))}:{int(m.group(3), 16)}")
>         continue
>     m = re.match(r"^->\s+([0-9A-Fa-f]{8}):([0-9A-Fa-f]{4})\s+(\S+)\s+(\d+)\s+(\d+)\s+(\d+)", line)
>     if m:
>         print(f"   -> {ip4(m.group(1))}:{int(m.group(2), 16)} active={m.group(5)} inactive={m.group(6)}")
> PY
> ```

### 6.4 iptables 模式 vs IPVS 模式

| 维度 | iptables | IPVS |
| --- | --- | --- |
| 实现 | netfilter 规则链 | 内核 LVS 虚拟服务 |
| 规则数量 | 每个 Service/Endpoint 若干条，**O(后端数)** | 虚拟服务 + real server，哈希表 |
| 大集群性能 | 规则多时同步慢、包处理路径长 | 查找快，规则同步压力小 |
| 负载均衡算法 | 只有随机（`statistic` 概率） | rr / wrr / lc / wlc / sh / sed / nq / mh 等 |
| 会话保持 | `sessionAffinity` 用 recent 模块 | `-p` 持久化 / `sh` 哈希 |
| 健康检查 | 无（靠 Endpoints 的 Ready） | 无（同样靠 Endpoints） |
| 排障工具 | `iptables-save -t nat`、`conntrack` | `ipvsadm -Ln`、`conntrack` |
| 本集群 | — | **使用中** |

> **共同点**：两者都**没有真正的健康检查**。它们只相信 Endpoints 里的地址。所以「Pod 挂了但 kubelet 还没来得及标记 NotReady」的几秒到几十秒里，流量仍可能打到坏 Pod。这就是为什么业务要有重试。

#### 如果换成 iptables 模式：同一件事长什么样（注解版）

> 本集群是 IPVS，下面这段是**假设**切到 `mode: iptables` 的样子。规则文本随 kube-proxy 版本略有差异，但链路一致。

**第一眼的变化**：`ip addr` 里**没有 `kube-ipvs0`**，VIP 不出现在任何网卡上；`/proc/net/ip_vs` 是空的；转发规则全在 `nat` 表。

##### 规则链骨架

```text
PREROUTING ─┐
OUTPUT ─────┴─► KUBE-SERVICES ─┬─► KUBE-SVC-xxxx ─► KUBE-SEP-a/b/c ─► DNAT
                               └─► KUBE-NODEPORTS
KUBE-SEP-* ─► KUBE-MARK-MASQ ─► KUBE-POSTROUTING ─► MASQUERADE
```

##### 注解版规则

```bash
# 1) 入口：Pod 的包走 PREROUTING，本机进程的包走 OUTPUT
-A PREROUTING -m comment --comment "kubernetes service portals" -j KUBE-SERVICES
-A OUTPUT     -m comment --comment "kubernetes service portals" -j KUBE-SERVICES

# 2) 命中某个 Service：VIP:port → 进入该 Service 专属的链
-A KUBE-SERVICES -d 192.168.0.11/32 -p tcp    -m comment --comment "kube-system/kube-dns:dns-tcp cluster IP"    -m tcp --dport 53 -j KUBE-SVC-XXXX

# 3) 在 Service 链里按概率挑后端（3 个后端：1/3、剩下的一半、最后全收）
-A KUBE-SVC-XXXX -m statistic --mode random --probability 0.33333333349 -j KUBE-SEP-AAAA
-A KUBE-SVC-XXXX -m statistic --mode random --probability 0.50000000000 -j KUBE-SEP-BBBB
-A KUBE-SVC-XXXX -j KUBE-SEP-CCCC

# 4) 每个后端：先给“需要 SNAT 的流量”打 mark，再真正改写目的地址
-A KUBE-SEP-AAAA -s 10.104.41.223/32 -p tcp -m tcp --dport 53 -j KUBE-MARK-MASQ
-A KUBE-SEP-AAAA -p tcp -m tcp -j DNAT --to-destination 10.104.41.223:53

# 5) 打了 mark 的包，在 POSTROUTING 做 SNAT
-A KUBE-MARK-MASQ -j MARK --set-xmark 0x4000/0x4000
-A KUBE-POSTROUTING -m mark --mark 0x4000/0x4000 -j MASQUERADE

# 6) NodePort：目标是本机地址时进入 NodePort 链
-A KUBE-SERVICES -m addrtype --dst-type LOCAL -j KUBE-NODEPORTS
-A KUBE-NODEPORTS -p tcp -m tcp --dport 30080 -j KUBE-SVC-YYYY
```

（`KUBE-SVC-XXXX` / `KUBE-SEP-AAAA` 是 kube-proxy 按规则内容算出的哈希名，不是固定值。）

**为什么概率是 1/3、1/2、1**：iptables 没有调度算法，只能用**条件概率**模拟均匀——

- 第 1 条：1/3 概率命中 A；
- 没命中的 2/3 继续往下；
- 第 2 条：在剩下的 2/3 里以 1/2 概率命中 B（实际 1/3）；
- 最后一条无条件，剩下 1/3 去 C。

所以三个后端各 1/3。**增删后端时，kube-proxy 会重算这些概率。**

##### 一个包怎么走

```text
Pod（节点 A）访问 192.168.0.11:53
   │
   ▼
节点 A 的 PREROUTING（nat）
   └─ KUBE-SERVICES 命中 -d 192.168.0.11 --dport 53
        └─ KUBE-SVC-XXXX 按概率选 SEP
             └─ KUBE-SEP-AAAA：DNAT → 10.104.41.223:53
   │
   ▼
路由：目标已变成 10.104.41.223（可能在别的节点）
   │  同节点 → veth；跨节点 → 路由 / 隧道
   ▼
目标 Pod 收到包（源地址可能是 Pod A，也可能被 MASQUERADE 成节点 IP）
   │
   ▼
回包：conntrack 反向转换（把 10.104.41.223:53 还原成 192.168.0.11:53）
```

##### 和 IPVS 的观察方式对照

| 想看的 | IPVS 模式 | iptables 模式 |
| --- | --- | --- |
| 表在哪 | `ipvsadm -Ln` / `/proc/net/ip_vs` | `iptables-save -t nat` |
| VIP 在哪 | `kube-ipvs0` 上 | 不在任何网卡上 |
| 选后端 | `sh` 等算法 | `statistic` 概率 |
| 无后端时 | VS 无 RS → 丢包 → **超时** | 规则 `REJECT` → **connection refused** |
| 每后端计数 | `ipvsadm -Ln` 的 ActiveConn | `iptables -t nat -L KUBE-SVC-xxxx -n -v` 的 pkts/bytes |
| 连接跟踪 | conntrack | conntrack |
| 规模 | 哈希查找，接近 O(1) | 链式匹配，服务多时变长 |

> 在**本集群**（IPVS 模式）里 `iptables-save -t nat | grep 192.168.0.11` 是**看不到 DNAT 规则**的——只有 masquerade / NodePort 的辅助规则。别拿它当 IPVS 的替代。

##### 怎么验证（若真是 iptables 模式）

```bash
iptables-save -t nat | grep -n 'kube-dns'             # 规则里带 Service 名注释
iptables-save -t nat | grep -A6 'KUBE-SVC-'           # 某个 Service 的整条链
iptables -t nat -L KUBE-SERVICES -n -v --line-numbers # 每条规则的命中计数
iptables -t nat -L KUBE-SVC-xxxx -n -v                # 后端分布
conntrack -L | grep 192.168.0.11                      # DNAT 后的连接
```

> 如果是 nft 后端（Ubuntu 24.04 常见），`iptables-save` 通常仍可用（走 iptables-nft 兼容层）；也可以 `nft list ruleset` 看同一批规则。

更完整的对照、逐条注释、包路径、排障命令和“切换到 iptables”的实验步骤，见 **[kube-proxy-iptables/README.md](kube-proxy-iptables/README.md)**。

### 6.5 `sh` 调度器意味着什么

`sh` = source hashing：**同一个源 IP 的请求，固定落到同一个后端**（除非后端集合变化导致哈希重算）。

好处：

- 对「有状态、依赖本地缓存」的后端友好；
- 同一个客户端总是命中同一后端，能提高后端的本地缓存命中率。

代价：

- **客户端少的时候负载会偏**。比如 5 个 CoreDNS 副本，如果只有几十个源（节点），哈希分布可能明显不均；
- 后端扩缩容会导致部分源重新映射（连接可能被打断）；
- 它**不是**「按连接轮询」，不要期望它均匀。

> 本集群把 `sh` 设为**全局默认**（所有 Service 都用它），这是一个需要结合业务评估的选择：对无状态服务，`rr`/`lc` 通常更均匀；对有状态服务，`sh` 更稳。**是否所有业务都适合 `sh`，本次无法判断。**

### 6.6 kube-proxy 这层的故障画像

| 现象 | 可能原因 | 先看什么 |
| --- | --- | --- |
| Service 完全不通，Pod IP 直连正常 | Endpoints 为空 / 端口写错 / kube-proxy 未运行 | `kubectl get endpoints`、`kubectl get ds -n kube-system kube-proxy` |
| 部分客户端通、部分不通 | `sh` 哈希 + 某个后端异常 / conntrack 指向已死 Pod | `conntrack -L`、`ipvsadm -Ln` 的 ActiveConn |
| 间歇性连接超时（尤其 UDP） | conntrack 超时 / 表满 | `conntrack -S`、`dmesg \| grep conntrack` |
| 改完 Service 后旧连接还打旧 Pod | 连接复用 + conntrack 仍有效 | 属正常现象，客户端需重连 |
| 只有某几个节点上的 Pod 访问 Service 异常 | 这些节点的 kube-proxy 未 Ready / 规则没同步 | DS 的 `numberReady`、Pod 日志 |
| `NodePort` 访问不通 | 节点防火墙 / `nodePortAddresses` / externalTrafficPolicy | `ss -lntp`、云安全组 |

> **本集群的 245/247**：kube-proxy、node-local-dns、anchor-minion 都是 245/247 Ready（[证据]），说明有 2 个节点上的节点级组件没起来。**它们很可能是同一批节点**（可以交叉验证 `kubectl get nodes` 是否有 NotReady）。这类「齐刷刷少 2 个」的现象，通常指向节点本身的问题（kubelet 不健康、磁盘/网络异常），而不是某个组件单独的 bug。

---

## 7. DNS 基础：从名字到 IP

### 7.1 一次域名解析发生了什么

```
应用 connect("redis.default.svc.cluster.local")
        │
        ▼
glibc 的 resolver（stub resolver）
        │  1. 查 /etc/hosts
        │  2. 查 /etc/resolv.conf 里的 nameserver、search、ndots
        ▼
向 nameserver 发 DNS 查询（UDP 53，响应太大时退化为 TCP）
        │
        ▼
拿到 A 记录（IPv4 地址）
        │
        ▼
connect 到那个 IP
```

对应用来说，**DNS 只是「名字 → IP」的翻译**，它不传输业务流量。所以：

> 「域名解析失败」和「服务连不上」是**两个不同的问题**，只是前者经常伪装成后者。

### 7.2 `/etc/resolv.conf`：解析器读的配置文件

`/etc/resolv.conf` **不是 DNS 服务**，它自己不会解析任何名字。它只是**解析器的配置文件**：告诉 libc 的 resolver「问谁、补什么后缀、怎么重试」。

应用也不直接读它——应用调 `getaddrinfo()`，由 libc 读它。

#### 一次解析经过了谁

```text
应用 connect("redis.default")
   │
   ▼
libc: getaddrinfo()
   ├─ 1. /etc/nsswitch.conf     hosts: files dns    ← 先文件，后 DNS
   ├─ 2. /etc/hosts             命中就直接返回，根本不发 DNS
   └─ 3. /etc/resolv.conf       nameserver / search / options
            │
            ▼
        向 nameserver 发 DNS 查询（UDP 53；响应大或强制时用 TCP）
```

顺序是：**nsswitch → /etc/hosts → resolv.conf → DNS 服务器**。resolv.conf 只负责第 3 步之后「怎么问」。

> 除了 `systemd-resolved`、`nscd` 这类可选的本地缓存，Linux 上没有一个常驻的「DNS 服务」在读它。每次解析，libc 都按它去发查询（NodeLocal 这类缓存是另外加的组件，见第 9 节）。

#### `nsswitch.conf`：先问谁，再问谁

`/etc/resolv.conf` 只管「怎么问 DNS」；**要不要问 DNS、在 `/etc/hosts` 之前还是之后问，由 `/etc/nsswitch.conf` 决定**。

```text
# /etc/nsswitch.conf
hosts: files dns
        ↑     ↑
   /etc/hosts  DNS（读 /etc/resolv.conf）
```

| 来源 | 含义 |
| --- | --- |
| `files` | 查 `/etc/hosts` |
| `dns` | 走 DNS（nameserver 来自 resolv.conf） |
| `mdns4_minimal` | mDNS（`.local` 域名） |
| `resolve` | systemd-resolved |
| `myhostname` | 本机主机名 |

常见写法（Ubuntu 系）：

```text
hosts: files mdns4_minimal [NOTFOUND=return] dns
```

`[NOTFOUND=return]` 的意思是：如果 mDNS 返回“不存在”，就**停止**，不再问后面的 DNS。这类“动作”还有 `[UNAVAIL=continue]`、`[SUCCESS=return]` 等。

三个和排障直接相关的点：

1. **`/etc/hosts` 命中时，DNS 根本不会被问**——这是“改了 DNS 但解析还是旧 IP”的常见原因（也可能是 `hostAliases` 写进去的）；
2. **`getent hosts` 走 NSS（files → dns），`dig` 直接发 DNS（绕过 hosts 和 nsswitch）**——两者结果不同时，先看这一层；
3. **容器里不一定有 `/etc/nsswitch.conf`**：glibc 缺省是 `files dns`；musl（Alpine）不读它，固定 hosts → DNS；scratch/distroless 取决于基础镜像。

```bash
cat /etc/nsswitch.conf
getent hosts <name>
getent -s files hosts <name>   # 只查 /etc/hosts
getent -s dns hosts <name>     # 只走 DNS
```

#### 四个指令

| 指令 | 例子 | 作用 | 限制 |
| --- | --- | --- | --- |
| `nameserver` | `nameserver 192.168.0.10` | 查询发给谁（可写多个，按顺序试） | glibc 最多用 **3 个**，多的忽略 |
| `search` | `search app.svc.cluster.local svc.cluster.local cluster.local` | 名字「不够长」时依次补后缀 | 常见限制 6 个域 / 256 字符 |
| `options` | `options ndots:5 timeout:2 attempts:1` | 控制「怎么查」 | 见下表 |
| `domain` | `domain corp.example.com` | 只指定一个搜索域（老写法） | 和 `search` 同时出现时 `search` 优先 |

`options` 常用项：

| 选项 | 默认 | 含义 |
| --- | --- | --- |
| `ndots:N` | 1（K8s 里是 5） | 名字里点数 ≥ N 时先按绝对域名查；否则先补 `search` |
| `timeout:N` | 5 秒 | 等一个 nameserver 多久算超时 |
| `attempts:N` | 2 | 对一个 nameserver 重试几次 |
| `rotate` | 关 | 多个 nameserver 轮询，而不是只用第一个 |
| `single-request-reopen` | 关 | A 和 AAAA 用两个 socket 查，规避 conntrack 端口冲突 |
| `use-vc` | 关 | 强制用 TCP 查 DNS |
| `edns0` / `trust-ad` | 关 | 启用 EDNS0 / 信任 AD 位（DNSSEC 相关） |

#### 查询算法

简化版（glibc 的实际行为更细，但顺序基本是这样）：

```text
1. 名字以 "." 结尾？  → 只查它本身（不再补 search）
2. 数点数 dots：
     dots >= ndots → 先查「名字本身」，失败再补 search
     dots <  ndots → 先补 search，都失败再查「名字本身」
3. 对每个候选名字，向 nameserver 发 A / AAAA
     NOERROR  → 返回
     NXDOMAIN → 换下一个候选
     超时     → 重试 / 换下一个 nameserver
```

两个细节：

- 补上 search 的候选，在线上同样是**绝对域名**（末尾隐式带根点），所以「补后缀」和「末尾加点」是两件事；
- 大多数 libc 会**同时发 A 和 AAAA**。IPv4-only 的集群里，AAAA 返回空，应用照常拿到 A。

#### 怎么验证解析行为

```bash
getent hosts redis.default       # 走 libc 的完整路径（nsswitch/hosts/resolv.conf），最接近应用行为
getent ahosts redis.default      # 看 A / AAAA 结果

dig redis.default                # ⚠️ dig 默认不走 search，发出的是字面量 redis.default.
dig +search redis.default        # 强制走 search
nslookup redis.default           # nslookup 默认会用 search

dig @192.168.0.10 redis.default.svc.cluster.local +short   # 指定服务器直查

strace -f -e trace=network getent hosts redis.default 2>&1 | grep -E 'connect|sendto'
tcpdump -ni any port 53 -c 20
```

```python
import socket
print(socket.getaddrinfo("redis.default", 6379))
```

> `dig` 和 `getent` 结果不一致，是 DNS 排障里最常见的误会之一：**`dig` 查的是「你写的这个名字」，`getent` 查的是「应用实际会查的候选列表」**。
>
> macOS 不用 glibc，`/etc/resolv.conf` 基本是摆设，实际由 mDNSResponder 管；看配置用 `scutil --dns`，别拿 Mac 的行为套 Linux。

#### 常见坑

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 外部域名解析慢 | `ndots:5` + 3 个 search 域，白跑 3 次 | 用 FQDN 末尾加点；或给 Pod 调小 `ndots` |
| 跨命名空间短名字失败 | 只写服务名，只会在**当前**命名空间找 | 写 `svc.ns` 或 FQDN |
| `dig` 正常但应用失败 | `dig` 不走 search | 用 `getent hosts` 验证 |
| 改完 resolv.conf 不生效 | 老进程可能仍持有旧配置（取决于 libc 版本） | 新进程，或重启应用 |
| 解析卡 5 秒 / 10 秒 | nameserver 不可达，默认 `timeout:5 attempts:2` | 加 `options timeout:1 attempts:1`；查网络 |
| 第 4 个 nameserver 不生效 | glibc 最多用 3 个 | 合并 / 去掉多余的 |
| 容器里 nameserver 是 `127.0.0.53` | 节点用了 systemd-resolved 的 stub，容器里没有那个地址 | kubelet 的 `--resolv-conf` 指向真实文件 |
| `search` 太长被截断 | 6 个域 / 256 字符上限 | 缩短命名空间名或减少 search |
| 改 hosts 不生效 | 顺序是 hosts 优先，但进程可能缓存 | 新进程；用 `getent` 验证 |

### 7.3 `ndots:5` 的代价（必须算一遍）

Kubernetes 默认 `ndots:5`。这意味着：**任何点数少于 5 的名字，都会先被拼上 search 后缀试一遍。**

以本集群的 search 列表为例（3 个域）：

| 你查的名字 | 点数 | 实际发出的查询（按顺序） | 次数 |
| --- | --- | --- | --- |
| `redis` | 0 | `redis.default.svc.cluster.local` → 命中，停 | 1 |
| `redis.default` | 1 | `redis.default.default.svc.cluster.local`（NXDOMAIN）→ `redis.default.svc.cluster.local`（命中） | 2 |
| `kube-dns.kube-system` | 1 | `kube-dns.kube-system.default.svc.cluster.local`（NX）→ `kube-dns.kube-system.svc.cluster.local`（**命中**） | 2 |
| `redis`（在 `app` 里查 `default` 的服务） | 0 | `redis.app.svc.cluster.local`（NX）→ `redis.svc.cluster.local`（NX）→ `redis.cluster.local`（NX）→ `redis.`（NX） | 4，失败 |
| `www.google.com` | 2 | `www.google.com.default.svc.cluster.local`（NX）→ `www.google.com.svc.cluster.local`（NX）→ `www.google.com.cluster.local`（NX）→ `www.google.com.`（命中） | 4 |
| `www.google.com.`（**末尾加点**） | 2 | 只查 `www.google.com.`（绝对域名，不补 search） | **1** |
| `a.b.c.d.e.f` | 5 | 先按绝对域名查 → 1 次 | 1 |

> **为什么「末尾加点」只查一次？**
>
> 最后一个 `.` 不是「补了一个后缀」，而是 DNS 的**根标签**：它表示「这已经是完整域名（FQDN），不要再补 search」。所以候选列表只有它自己。
>
> 对比：不加点的 `www.google.com` 也会在**最后**被按绝对域名查一次（线上格式同样是 `www.google.com.`），但前面要先白跑 3 次 search。**两者查的是同一个名字，区别只在「试不试 search」。**

**结论**：

- 集群内**短名字**（`redis`、`kube-dns`）很划算，1 次命中；
- **外部域名**每次都要先浪费 3 次 NXDOMAIN 查询——量大时会给 CoreDNS 和上游 DNS 带来可观压力；
- **末尾加点**（`www.google.com.`）表示「不要再补 search」，外部域名用它可以直接省掉那 3 次；
- `kube-dns.kube-system` 这种「服务.命名空间」写法能解析（第 2 次补上 `svc.cluster.local` 就命中），但**要 2 次查询**；
- 真正坑的是**只写服务名**：`kube-dns` 只会在**当前命名空间**里找（第 1 个后缀），跨命名空间必须带命名空间或写全 FQDN。

**正确的写法**：

```bash
redis.default.svc.cluster.local.     # 绝对域名：1 次查询，最省
redis.default                        # 服务.命名空间：2 次查询（靠第 2 个后缀命中）
redis                                # 只在同一个命名空间内有效：1 次查询
```

或者给 Pod 调小 ndots（`dnsConfig.options`）：这样 `www.google.com` 这类外部名字会先按绝对域名查，少浪费 3 次；但 `kube-dns.kube-system` 这种依赖 `svc.cluster.local` 后缀补全的写法，顺序会变成「先查绝对域名、失败再补后缀」，多一次无效查询，行为也更难解释。要结合业务实际写法评估，别一刀切。

### 7.4 常见 DNS 记录类型

| 类型 | 含义 | 在 K8s 里的例子 |
| --- | --- | --- |
| `A` | 域名 → IPv4 | `kube-dns.kube-system.svc.cluster.local → 192.168.0.11` |
| `AAAA` | 域名 → IPv6 | 单栈集群通常返回空 |
| `CNAME` | 别名 | `ExternalName` Service、本集群的 `git.garena.com` |
| `PTR` | IP → 域名（反向） | `170.74.104.10.in-addr.arpa` |
| `SRV` | 服务 + 端口 + 优先级 | Headless Service 的 `_port._proto...` |
| `TXT` | 文本 | ACME DNS-01 验证 |

### 7.5 Pod 里的 `/etc/resolv.conf` 从哪来

由 kubelet 根据 `dnsPolicy` 生成（或者由 CRI 直接挂载节点文件）。完整的规则、`hostNetwork` 的退化、以及本集群各组件的实际结果，见 **4.4 节**。

先解释一个容易含糊的值：**`--cluster-dns` 是 kubelet 的启动参数**（配置文件里叫 `clusterDNS`），值是**一个或多个 IP**，不是域名。它决定 `ClusterFirst` Pod 的 `nameserver` 写什么：

- **没装 NodeLocal**：写 `kube-dns` Service 的 **ClusterIP（VIP）**；
- **装了 NodeLocal**：写 **NodeLocal 的本地监听 IP**（社区常用 `169.254.20.10`；本集群证据里是 `192.168.0.10`），它**不是** Service VIP。

配合 `--cluster-domain`（默认 `cluster.local`），两者一起构成 Pod 的 `search` 后缀。所以 `<kubelet --cluster-dns>` 更准确的说法是「**kubelet 配置的集群 DNS 入口地址**」——可能是 Service VIP，也可能是本地缓存 IP。

```bash
# 节点上确认 kubelet 配了什么
ps -ef | grep kubelet | grep -o -- '--cluster-dns=[^ ]*'
cat /var/lib/kubelet/config.yaml | grep -A2 clusterDNS
cat /var/lib/kubelet/kubeadm-flags.env 2>/dev/null | tr ' ' '\n' | grep cluster-dns

# 和 Service VIP 对比
kubectl get svc -n kube-system kube-dns -o jsonpath='{.spec.clusterIP}{"\n"}'
```

> 注意：`--cluster-dns` 是**每节点**的配置，不同节点组可能不同（比如迁移期间一部分节点还指向旧 VIP）。这种“节点间配置不一致”会造成“同样的 Pod 在不同节点解析行为不一样”，排障时要先对齐。

它是 kubelet **启动时读取的静态配置**（flag 或配置文件里的 `clusterDNS`），**不热更新**：

- 改完要重启 kubelet 才生效；
- 而且**只影响之后新建的 Pod**——已运行 Pod 的 `/etc/resolv.conf` 是在创建 sandbox 时写好的，不会因为 kubelet 重启而自动改，要等 Pod 重建（或重建 sandbox）；
- 托管节点（如 EKS 托管节点组）通常不让你直接改 kubelet 配置，要通过 bootstrap 模板 / NodeLocal DNS add-on 来调整。

这里只记结论：

- 普通 Pod + `ClusterFirst` → `nameserver <kubelet --cluster-dns>`、`search <ns>.svc.<domain> svc.<domain> <domain>`、`options ndots:5`；
- `hostNetwork: true` + `ClusterFirst` → **实际按 `Default`**，用节点文件；
- `Default` → 节点 `/etc/resolv.conf`（受 kubelet `--resolv-conf` 影响）；
- `None` → 完全按 `dnsConfig` 里的 `nameservers` / `searches` / `options`。

> **一个容易踩的细节**：search 列表有长度限制（常见实现限制 6 个域 / 256 字符），**命名空间名很长时可能被截断**，表现为某些短名字突然解析不了。这不是 CoreDNS 的问题。

### 7.6 为什么会有「DNS 5 秒超时」

glibc 的默认解析超时是 **5 秒、重试 2 次**。在 iptables 模式下：

1. 客户端发 UDP 查询到 ClusterIP；
2. kube-proxy 规则 DNAT 到某个 CoreDNS Pod，并创建 **conntrack** 条目；
3. 如果那个 Pod 正好挂了/被重建，包发过去没人应答；
4. 客户端的 conntrack 条目**仍然指向旧 Pod**，重试的包还是发到同一个死地址；
5. 直到 UDP conntrack 超时（默认几十秒）或客户端放弃 → **应用看到 5 秒 / 10 秒的卡顿**。

NodeLocal DNS 和 `force_tcp` 就是为了绕开这条路径（第 9 节）。

---

## 8. CoreDNS：集群 DNS 的「权威服务器」

### 8.1 CoreDNS 是什么

CoreDNS 是一个**插件化**的 DNS 服务器：一个二进制，按 Corefile 里的插件链处理请求。它不是「Kubernetes 专属」的——只是它的 `kubernetes` 插件知道怎么从 apiserver 读 Service / Endpoint 信息。

```
收到查询
  │
  ├─ errors        记录错误
  ├─ health        /health 健康端点
  ├─ ready         /ready 就绪端点
  ├─ kubernetes    集群内域名（查 API 缓存）
  ├─ prometheus    /metrics
  ├─ forward       非集群域名 → 上游
  ├─ cache         缓存
  ├─ loop          检测转发环路
  ├─ reload        Corefile 变更热加载
  └─ loadbalance   打乱 A/AAAA 记录顺序
```

> **注意**：插件**执行顺序由编译时的 `plugin.cfg` 决定**，不是 Corefile 里写的顺序。Corefile 只负责「启用哪些插件、参数是什么」。

### 8.2 本集群的 CoreDNS 部署状态（[证据]）

| 项 | 值 |
| --- | --- |
| 类型 / 副本 | Deployment，`replicas: 5`，5/5 Ready |
| 镜像 | `coredns:1.7.0`（经 harbor 镜像站） |
| 反亲和 | **required** `podAntiAffinity`，`topologyKey: kubernetes.io/hostname` → 5 个副本必须在 5 个不同节点 |
| 优先级 | `system-cluster-critical` |
| 容忍 | `CriticalAddonsOnly` + master 的 `NoSchedule` |
| 资源 | request = limit = 2 CPU / 4Gi（Guaranteed） |
| 探针 | liveness `/health:8080`；readiness `/ready:8181` |
| `dnsPolicy` | **`Default`**（不是 ClusterFirst！） |
| 安全上下文 | `readOnlyRootFilesystem`、只加 `NET_BIND_SERVICE` |

**5 个副本 + 247 个节点**：平均每个 CoreDNS 要服务约 49 个节点的「未命中缓存」查询。所以 NodeLocal 的缓存命中率直接决定 CoreDNS 的压力。

### 8.3 Corefile 逐行读（[证据]）

```text
.:53 {
    errors
    health {
       lameduck 5s
    }
    ready
    kubernetes cluster.local in-addr.arpa ip6.arpa {
       pods insecure
       fallthrough in-addr.arpa ip6.arpa
       ttl 30
    }
    prometheus :9153
    forward . /etc/resolv.conf {
       max_concurrent 1000
    }
    cache 30
    loop
    reload
    loadbalance
}
```

| 行 | 作用 | 注意 |
| --- | --- | --- |
| `.:53` | 监听所有地址的 53 端口 | UDP + TCP |
| `errors` | 把错误打到日志 | 排查时最有用 |
| `health { lameduck 5s }` | `/health:8080`；关闭前先「跛脚」5 秒，停止接新请求 | 配合 `terminationGracePeriodSeconds` |
| `ready` | `/ready:8181`，插件都同步完成后才 Ready | **readinessProbe 用它**，API 不可达时 CoreDNS 不会接流量 |
| `kubernetes cluster.local in-addr.arpa ip6.arpa` | 接管这三个域：正向、IPv4 反查、IPv6 反查 | 域名后缀是 `cluster.local` |
| `pods insecure` | 允许返回 Pod 的 A/PTR 记录，且不校验 Pod IP 归属 | `insecure` 省 API 调用；`verified` 更严格但更贵 |
| `fallthrough in-addr.arpa ip6.arpa` | 反查不到时交给后面的插件（forward） | 否则反查 NXDOMAIN 直接返回 |
| `ttl 30` | 集群记录 TTL 30 秒 | 影响 Service IP 变更的传播速度 |
| `prometheus :9153` | 指标端口 | Service 里也暴露了 9153 |
| `forward . /etc/resolv.conf` | 其余域名转发到节点 resolv.conf 里的上游 | 因为 `dnsPolicy: Default`，这个文件就是节点的 |
| `max_concurrent 1000` | 最多 1000 个并发上游查询 | 防止被打爆 |
| `cache 30` | 缓存，TTL 上限 30 秒 | 负缓存时长由插件默认值决定 |
| `loop` | 检测「转发给自己」的环路 | 命中会记录 Loop 并退出 → CrashLoopBackOff |
| `reload` | Corefile 改动自动重载 | 改 ConfigMap 后无需重启 Pod（但要等同步周期） |
| `loadbalance` | 打乱返回的 A/AAAA 顺序 | 让客户端「碰运气」均匀选后端 |

### 8.4 为什么 CoreDNS 必须是 `dnsPolicy: Default`

如果 CoreDNS 用 `ClusterFirst`，它的 `/etc/resolv.conf` 会指向 `kube-dns` Service，也就是**指向它自己**：

```
CoreDNS 查外部域名 → 转发到 kube-dns(192.168.0.11) → 又是 CoreDNS → 死循环
```

`loop` 插件会检测到并退出。所以：

> **DNS 服务自己绝不能把上游指向自己。** 这是 `dnsPolicy: Default` + `forward . /etc/resolv.conf` 组合的原因。

同理，`kube-dns-upstream` 这个「第二个 VIP」也是为了避免回环（见 9.4）。

### 8.5 CoreDNS 返回的记录长什么样

| 查询 | 返回 | 说明 |
| --- | --- | --- |
| `kubernetes.default.svc.cluster.local` | `192.168.0.1` | 默认 Service 的 ClusterIP |
| `kube-dns.kube-system.svc.cluster.local` | `192.168.0.11` | 普通 ClusterIP Service → 返回 VIP |
| `redis.default.svc.cluster.local` | `192.168.12.34` | 同上 |
| `anchor-minion-prometheus.anchor.svc.cluster.local` | **最多 247 个 A 记录** | Headless → 返回所有 Ready Pod 的 IP |
| `10-104-74-170.kube-system.pod.cluster.local` | `10.104.74.170` | Pod 记录（`pods insecure`），IP 里的 `.` 换成 `-` |
| `_dns-tcp._tcp.kube-dns.kube-system.svc.cluster.local` 的 SRV | 端口 + 目标 | 只有 Headless 才有完整 SRV 语义 |
| `170.74.104.10.in-addr.arpa` | 反向域名 | 反查 |

> **Headless 的 A 记录数量 = Ready Pod 数量**。客户端如果用「取第一个 A 记录」的朴素策略，会退化成单点；这也是为什么 Headless 常配客户端侧负载均衡（gRPC、StatefulSet 分片）。

### 8.6 版本细节：CoreDNS 1.7.0 意味着什么

- CoreDNS **1.8.0 才开始支持 EndpointSlice**；1.7.0 的 `kubernetes` 插件读的是**传统 Endpoints 对象**；
- 本集群 Service 的后端仍然由 Endpoints controller 维护（[证据] 里能直接看到 `kube-dns` 的 Endpoints），所以目前能工作；
- 但 Kubernetes 社区在推进 EndpointSlice 取代 Endpoints，**升级 CoreDNS / 集群前需要把这一条纳入检查**；
- 1.7.0 也缺少后续版本的一些插件与修复（如更完善的缓存、健康检查行为）。

### 8.7 CoreDNS 这层的故障画像

| 现象 | 可能原因 | 先看什么 |
| --- | --- | --- |
| 所有域名都解析不了 | CoreDNS Pod 不 Ready / Service 无 Endpoints | `kubectl get pod -n kube-system -l k8s-app=kube-dns`、`get endpoints kube-dns` |
| 只有集群内域名失败 | `kubernetes` 插件同步失败（RBAC / API 不可达） | CoreDNS 日志、`/ready` 状态 |
| 只有外部域名失败 | `forward` 上游不可达 / 节点 resolv.conf 指向 `127.0.0.53` | 节点 `/etc/resolv.conf`、CoreDNS 日志 |
| CoreDNS 反复重启，日志有 `Loop` | 上游指回自己 | Corefile 的 `forward`、`dnsPolicy` |
| 解析慢但最终成功 | 缓存未命中 + 上游慢 / ndots 放大 | 抓包看查询次数 |
| 修改 Service 后解析仍旧 IP | TTL 30s + NodeLocal 缓存 + 客户端缓存 | 等 30~60 秒再测 |

---

## 9. NodeLocal DNS：把缓存放到每个节点

### 9.1 它要解决的两个问题

**问题一：DNS 查询穿过了 Service 的 DNAT**

默认情况下，Pod 的 DNS 查询目标是 `kube-dns` 的 ClusterIP，要经过 kube-proxy 的 DNAT + conntrack。UDP 的 conntrack 条目在 CoreDNS 重建后会指向死地址，造成 5 秒超时（7.6 节）。

**问题二：延迟和尖刺**

每次解析都要跨节点到 5 个 CoreDNS 之一；高峰时 CoreDNS 和 conntrack 都会成为瓶颈。

**NodeLocal DNS 的思路**：在每个节点上跑一个 DNS 缓存，Pod 直接问本机，命中就返回。

```
没有 NodeLocal：
  Pod → ClusterIP → kube-proxy DNAT → 跨节点 CoreDNS

有 NodeLocal：
  Pod → 本机 192.168.0.10:53 → 命中缓存直接返回
                              → 未命中才转发给 CoreDNS
```

### 9.2 它是怎么「截获」DNS 的

关键在 **kubelet 的 `--cluster-dns`**：如果 kubelet 的 cluster DNS 指向 NodeLocal 的地址，那么**每个新建 Pod 的 `/etc/resolv.conf` 里 `nameserver` 就是 NodeLocal 的 IP**，流量根本不会走到 ClusterIP。

```
kubelet --cluster-dns=192.168.0.10
        │  写进每个 Pod 的 /etc/resolv.conf
        ▼
Pod 查 DNS → 192.168.0.10:53（本机 hostNetwork 监听）
```

所以 NodeLocal 必须：

1. `hostNetwork: true`（才能监听节点的 `:53`，用 `hostPort`）；
2. 监听在 kubelet 配置的那个 IP 上（本集群是 `192.168.0.10`）；
3. 未命中时自己再转发给 `kube-dns`（`192.168.0.11`）。

#### 它怎么让 `.10` 变成“本机地址”

`ip addr` 里那行是关键：

```text
inet 192.168.0.10/32 scope global nodelocaldns
```

NodeLocal 启动时会创建一张 **dummy 网卡 `nodelocaldns`**，把 `-localip` 以 `/32` 挂上去。于是内核的本地路由表里出现：

```text
local 192.168.0.10 dev nodelocaldns table local
```

这带来两个效果：

1. **任何去 `.10` 的包都会被「本地投递」**，而不是按默认路由发到网关；
2. 而本机唯一监听 `.10:53` 的，就是 hostNetwork 的 NodeLocal。

所以“强制走 NodeLocal”靠的不是 iptables DNAT，而是**地址归属**：节点“拥有”这个 IP，包自然进本机协议栈；NodeLocal 只是占住了这个 IP 的 53 端口。

```text
Pod（resolv.conf: nameserver 192.168.0.10）
  → 192.168.0.10:53
  → 节点路由：local（nodelocaldns）
  → LOCAL_IN（.10:53 没有 IPVS VS）
  → NodeLocal 的 socket
```

验证：

```bash
ip addr show nodelocaldns
ip route get 192.168.0.10         # local 192.168.0.10 ...（dev 可能是 lo，也可能是 nodelocaldns）
ss -lntup | grep 192.168.0.10:53  # node-cache 进程
ipvsadm -Ln -t 192.168.0.10:53    # 应该没有 VS
```

> dummy 网卡显示 `state DOWN` / `qdisc noop` 是正常的——它没有真实链路，不需要 up，地址照样进本地路由表。`ip route get` 里 `dev lo` 也不影响：类型是 `local` 就代表本地投递。
>
> 这需要 `NET_ADMIN`（创建 dummy + 加地址），正是 DS 里 `capabilities: add: [NET_ADMIN]` 的用途。`kube-ipvs0` 是同一个套路的另一个例子——都是「dummy 网卡 + /32 地址」，只是一个给 IPVS VIP 用，一个给本地 DNS 用。
>
> 风险：如果以后有人创建了 `192.168.0.10:53` 的 Service，IPVS 的 VS 会在包到达 NodeLocal 的 socket 之前先接走——所以这个地址要“专属”。

> **`nameserver` 只是一个「入口 IP」，不一定是 CoreDNS 本身。** 本集群的链条是：
>
> ```text
> Pod 的 nameserver 192.168.0.10（NodeLocal，本机缓存）
>     → 未命中，force_tcp 转发 192.168.0.11（kube-dns Service VIP）
>         → kube-proxy（IPVS）→ 5 个 CoreDNS 之一
> ```
>
> 所以在 Pod 里看到 `nameserver 192.168.0.10`，不代表「DNS 就是 CoreDNS」——第一跳是缓存，第二跳才是 Service。节点上或 hostNetwork Pod 里则是节点 DNS，连 `cluster.local` 都不认识（见 4.4）。
>
> **[待验证] 最关键的一跳**：`kubelet --cluster-dns` 到底是不是 `192.168.0.10`？本次没有读取 kubelet 配置，也没有读 Pod 的实际 `/etc/resolv.conf`。报告的「第一跳还需 Pod 的实际 DNS 配置才能完全闭环」说的就是这个。

**要完整证明这条链，至少要凑齐 5 组证据**（缺一组就只能算“配置推断”）：

| # | 证据 | 证明什么 |
| --- | --- | --- |
| 1 | 节点 kubelet 的 `clusterDNS`（或一个 Pod 的 `/etc/resolv.conf`） | 第一跳确实是 `.10` |
| 2 | NodeLocal 容器内**最终**的 `/etc/Corefile` | 占位符替换后 `bind` 与 `forward` 的真实值 |
| 3 | `kube-dns` 与 `node-local-dns` 两个 Service 的 YAML + Endpoints | 谁有 VIP、VIP 是谁、后端是 Pod IP 还是节点 IP |
| 4 | Service 的 `metadata.creationTimestamp`，或 apiserver 审计日志 | 证明“VIP 从 .10 迁到 .11”的先后顺序 |
| 5 | 实测：`dig @.10`、`dig @.11`、`dig @.10 <外部域名>` + NodeLocal 9253 指标 | 证明缓存/转发真的按设计工作 |

> **一个关键事实**：`Service.spec.clusterIP` 是**不可变**的，所以“把 VIP 从 .10 改成 .11”在 Kubernetes 里只能是**删除后重建**。因此 `creationTimestamp` 会变，审计日志里能看到 `DELETE` + `CREATE`——这是证明迁移过程最直接的证据，比任何配置文本都硬。

**同址判断**：如果 `.10` 同时出现在 `kube-ipvs0` 和 NodeLocal 的 bind 上，先判断它属于哪一类：

```bash
ip addr show | grep 192.168.0.10      # 地址挂在 kube-ipvs0 上，还是 lo/dummy 上？
ip route get 192.168.0.10             # 结果是 local，还是走网关？
ipvsadm -Ln -t 192.168.0.10:53        # 有没有 virtual service
kubectl get svc -A -o wide | grep -w 192.168.0.10
```

- **挂在 `kube-ipvs0` + 有 VS** → 它是 Service VIP，包会在 `LOCAL_IN` 被 IPVS 接走；
- **只在 `lo`/dummy 上、没有 VS** → 它只是本地地址，包直接进 NodeLocal 的 socket。

> **2026-11-23 实测（节点 `10.188.69.12` 的 `/proc/net/ip_vs`，已解码）**：
>
> - `192.168.0.11:53`（TCP/UDP）→ 5 个 CoreDNS Pod；`192.168.0.11:9153` → 同一组；
> - `192.168.162.44:53` → 同一组 5 个（`kube-dns-upstream`）；
> - **没有 `192.168.0.10:53` 的 VS**；`.10` 只出现在 NodePort（`30080`/`32073`/`32141`）→ 说明 `.10` 是本地地址、没有 Service 抢 53，查询直接进本机 NodeLocal；
> - 另外还有 `192.168.170.105:53 → 2 个 Pod:5353`、`192.168.230.47:53 → 2 个 Pod:53`、`192.168.150.92:53 → 7 个节点 IP:5353`——**53 端口不等于 kube-dns**，集群里可能还有别的 DNS 服务，别一看到 53 就当成 CoreDNS。

### 9.3 本集群的配置逐项读

DaemonSet（[证据]）：

```yaml
args:
  - -localip
  - 192.168.0.10
  - -conf
  - /etc/Corefile
  - -upstreamsvc
  - kube-dns-upstream
hostNetwork: true
dnsPolicy: Default
ports:
  - { name: dns,     containerPort: 53, hostPort: 53, protocol: UDP }
  - { name: dns-tcp, containerPort: 53, hostPort: 53, protocol: TCP }
  - { name: metrics, containerPort: 9253, hostPort: 9253, protocol: TCP }
securityContext:
  capabilities:
    add: [NET_ADMIN]     # 需要改 iptables / 网络配置
livenessProbe:            # 探测 192.168.0.10:8080/health
updateStrategy: OnDelete  # ← 重要
```

| 参数 | 含义 |
| --- | --- |
| `-localip 192.168.0.10` | 本机 DNS 监听地址（必须与 kubelet clusterDNS 一致） |
| `-conf /etc/Corefile` | 启动时生成/读取的最终 Corefile |
| `-upstreamsvc kube-dns-upstream` | 按上游设计：外部域名的上游用这个 Service 的 ClusterIP（避免与本地 bind 的 VIP 回环） |
| `hostPort: 53` | 占用节点的 53 端口（所以不能和别的 DNS 共存） |
| `dnsPolicy: Default` | 它自己用节点 DNS，避免自环 |
| `NET_ADMIN` | 可能要写 iptables 规则或绑地址 |
| `updateStrategy: OnDelete` | **不会自动滚动升级**，必须手动删 Pod |

### 9.4 NodeLocal 的 Corefile 逐段读（[证据]）

它把 DNS 分成四个 zone：

```text
cluster.local:53 {                       # 集群内域名
    errors
    cache {
        success 9984 30                  # 最多 9984 条，成功结果缓存 30s
        denial  9984 5                   # 否定结果缓存 5s
    }
    reload
    loop
    bind 192.168.0.10 __PILLAR__DNS__SERVER__
    forward . 192.168.0.11 { force_tcp } # 未命中 → kube-dns VIP，走 TCP
    prometheus :9253
    health 192.168.0.10:8080
}

in-addr.arpa:53 { ... }                  # IPv4 反查，同样转发 192.168.0.11
ip6.arpa:53     { ... }                  # IPv6 反查
.:53 {                                   # 其他所有域名
    errors
    cache 30
    reload
    loop
    bind 192.168.0.10 __PILLAR__DNS__SERVER__
    template IN A . {                    # 特例：git.garena.com 固定 CNAME
        match "^git\.garena\.com\.?$"
        answer "{{ .Name }} 30 IN CNAME lqmv9umm.nlb.sgw.shopee.io."
        fallthrough
    }
    forward . __PILLAR__UPSTREAM__SERVERS__
    prometheus :9253
}
```

几个设计点：

| 设计 | 原因 |
| --- | --- |
| 集群域单独一个 zone | 只有集群域需要转发给 CoreDNS；外部域名走另一条路 |
| `force_tcp` | 用 TCP 转发，避开 UDP conntrack 超时问题，也避免大响应被截断 |
| `cache success 30 / denial 5` | 成功结果缓存 30 秒；否定结果只缓存 5 秒，让「刚创建的 Service」更快可见 |
| `9984` | 缓存条目容量上限 |
| `bind 192.168.0.10 __PILLAR__DNS__SERVER__` | 监听本机 IP **和** 占位符替换后的地址 |
| `template ... git.garena.com` | 运维特例：把这个域名固定解析到一个 NLB，绕过外部 DNS |
| `prometheus :9253` | 指标端口，DS 上带 `prometheus.io/scrape` 注解 |

> **`__PILLAR__DNS__SERVER__` / `__PILLAR__UPSTREAM__SERVERS__` 是什么**：node-cache 的占位符，按上游设计：
>
> - `__PILLAR__LOCAL__DNS__` → 本地监听地址（如 169.254.20.10）；
> - `__PILLAR__DNS__SERVER__` → **kube-dns Service IP**；
> - `__PILLAR__CLUSTER__DNS__` → 集群域的上游；
> - `__PILLAR__UPSTREAM__SERVERS__` → 外部域的上游（由 `-upstreamsvc` 或节点 resolv.conf 决定）。
>
> 本集群的 Corefile **把前两个地址直接写死**，只留下 `__PILLAR__DNS__SERVER__` 在 `bind` 行、`__PILLAR__UPSTREAM__SERVERS__` 在 `forward` 行。也就是说：
>
> - `bind` 的最终地址列表、`forward` 的最终上游，**取决于容器启动时的替换逻辑**；
> - 本次**没有读取容器内生成的 `/etc/Corefile`**，所以「最终监听了哪几个地址、上游到底是哪个 VIP」属于 **[待验证]**。
>
> 这正好是一个教学点：**ConfigMap 里的文本 ≠ 运行时生效的配置**。DNS 排障最后一定要 `exec` 进去看最终文件。

按上游语义，`__PILLAR__DNS__SERVER__` 会替换成 **kube-dns Service IP**，所以最终 `bind` 很可能是 `192.168.0.10 192.168.0.11`（本地 IP + CoreDNS VIP 都监听）；`__PILLAR__UPSTREAM__SERVERS__` 在 `-upstreamsvc` 模式下替换成 `kube-dns-upstream` 的 ClusterIP（本集群是 `192.168.162.44`）。也就是说，**集群域走 `.11`（TCP），外部域走 `.162.44`（UDP）**，两条上游分开。

还有一层容易忽略的漂移：DS 把 ConfigMap 挂成 **`/etc/coredns/Corefile.base`**，node-cache **启动时**才生成 `/etc/Corefile`。改 ConfigMap 只会更新 `Corefile.base`，**不会重新生成** `/etc/Corefile`；要让新规则生效，必须重建 Pod。加上 `updateStrategy: OnDelete`，不同节点上的 NodeLocal 可能正跑着不同版本的转发目标——排障时要挑几个节点分别 `exec cat /etc/Corefile` 对比。

### 9.5 为什么还要一个 `kube-dns-upstream`

`kube-dns`（192.168.0.11）和 `kube-dns-upstream`（192.168.162.44）**选的是同一组 5 个 CoreDNS Pod**（[证据]：两个 Endpoints 的后端地址完全一致），区别只是 VIP 不同。

为什么要两个 VIP？

```
假设 NodeLocal 在本机 bind 了 192.168.0.11（kube-dns 的 VIP）
    │
    ├─ 客户端查询 192.168.0.11 → 命中本机 NodeLocal → 正常
    │
    └─ NodeLocal 自己转发外部域名到 192.168.0.11
           → 又回到自己 → 死循环
```

所以给「NodeLocal 自己用」的上游单独一个 VIP（`kube-dns-upstream`），转发时用它，就不会绕回自己。这是很典型的**「同一组后端、两个入口」**设计。

> 注意 `kube-dns-upstream` 与 Corefile 里的 `192.168.0.11` **不一致**。报告特意提醒：不能只凭参数名就画链路图。到底哪个 VIP 用在哪个 zone，要看最终 Corefile。
>
> 这也留下了一个**看似矛盾**的点：如果 `bind` 里真的包含 `192.168.0.11`，那 `forward . 192.168.0.11` 就会转发给自己，`loop` 插件应当报错；反过来，如果 `bind` 只监听 `192.168.0.10`，那 `192.168.0.11` 作为上游就没有问题。**这两种情况哪种成立，取决于容器启动时怎么替换占位符**——本次没读到最终 Corefile，所以不能替它下结论。这类「配置文本自相矛盾」的地方，正是必须去运行时确认的信号。

### 9.6 NodeLocal 的代价

| 收益 | 代价 |
| --- | --- |
| 缓存命中不走网络，延迟低 | 每节点多一个 DaemonSet 要维护 |
| 避开 UDP DNAT / conntrack 问题 | 节点级故障会影响该节点**所有** Pod 的解析 |
| CoreDNS 压力大幅下降 | 缓存有 TTL，Service 变更要等 30 秒左右 |
| CoreDNS 短时不可用时，命中缓存仍能解析 | 节点上 `:53` 被占用，不能跑其他 DNS |
| 减少跨节点 DNS 流量 | `OnDelete` 升级策略 → 版本容易漂移 |

### 9.7 一个真实的运维信号：`updatedNumberScheduled: 19/247`

```yaml
status:
  desiredNumberScheduled: 247
  numberReady: 245
  updatedNumberScheduled: 19     # ← 只有 19 个 Pod 是「当前模板」
updateStrategy:
  type: OnDelete
```

**这个 19/247 是“有意为之”，不是意外漂移。** 背景（维护者说明）：

- 早期 NodeLocal 用的是外部镜像；平台要求把外部镜像下载、补签名、上传内部 harbor；
- 为了不在同一时刻重启 247 个节点的 DNS 缓存（会造成大面积解析抖动），采用“渐进替换”：
  - 改 DS 模板的 `image` 为内部 harbor；
  - `imagePullPolicy: Always`：每次 Pod 重建都重新拉取，确保拿到内部镜像；
  - `updateStrategy: OnDelete`：不自动滚动，只有 Pod 被删除/重建时才用新模板。

于是“老 Pod 继续跑，意外死掉的 Pod 重建时换新镜像”，19/247 就是迁移中途的状态。

**但有三个边界必须注意**：

1. **容器崩溃重启 ≠ Pod 重建。** 同一个 Pod 里的容器挂了，kubelet 只是在**原 Pod** 里重启容器，Pod spec 不变，用的还是旧镜像（可能还是旧 registry）。只有 Pod 被删除/驱逐/节点重启后由 DS 重建，才会用新模板。
2. **旧 Pod 可能还指向外部 registry。** 如果旧 Pod 的 `imagePullPolicy` 是 `Always`，而外部 registry 已经不可达，容器崩溃后重启会 `ImagePullBackOff`——这个节点的 DNS 缓存就起不来了。迁移完成前要保证旧 registry 可达，或者主动把旧 Pod 删掉。
3. **`updatedNumberScheduled` 只说明模板匹配，不说明镜像 digest。** 要确认迁移是否完成，得看每个 Pod 的 `image` / `imageID`：

```bash
kubectl -n kube-system get pods -l k8s-app=node-local-dns \
  -o jsonpath='{range .items[*]}{.status.containerStatuses[0].image}{"\n"}{end}' | sort | uniq -c

kubectl -n kube-system get pods -l k8s-app=node-local-dns \
  -o jsonpath='{range .items[*]}{.spec.nodeName}{"\t"}{.status.containerStatuses[0].imageID}{"\n"}{end}' | sort | head
```

**另外**：`OnDelete` 只影响“镜像/模板”的推进；如果同时改过 ConfigMap（Corefile），Pod 重建时也会重新生成 `/etc/Corefile`。所以“意外死掉”的 Pod 可能**同时**换镜像和换转发目标——变更时要意识到这一点。

**建议**：给这次迁移设一个完成标准（例如 2 周内全部使用内部镜像；或按 10%/50%/100% 主动分批删 Pod），不要停在 19/247 不动；同时保留旧镜像/旧 registry 直到全部完成，并准备回滚（改回 image + 删 Pod）。

### 9.8 NodeLocal 这层的故障画像

| 现象 | 可能原因 | 先看什么 |
| --- | --- | --- |
| 某个节点上所有 Pod 解析失败，其他节点正常 | 该节点 node-local-dns 未 Ready / 端口冲突 | 该节点 Pod 状态、`ss -lntup \| grep :53` |
| 解析慢、偶发 5 秒 | 未命中 + 上游 force_tcp 建连慢 / conntrack | 抓包、CoreDNS 指标 |
| 新建 Service 后立刻解析不到 | 否定缓存 5 秒 + TTL | 等 5~30 秒 |
| Pod 的 nameserver 不是 192.168.0.10 | kubelet clusterDNS 没指向 NodeLocal | `cat /var/lib/kubelet/config.yaml` |
| 改了 Corefile 但没生效 | reload 周期 / OnDelete 未重建 | 进容器看 `/etc/Corefile` |
| 节点 53 端口被占用，Pod 起不来 | 节点上另有 DNS 服务 | `ss -lntup \| grep :53` |

---

---

## 10. 把一次请求走完：端到端时序

假设：业务 Pod（`ns=app`，节点 A）访问 `redis.default.svc.cluster.local:6379`，后端 Pod 在节点 B。

### 10.1 九步链路

| 步 | 发生了什么 | 在哪一层 | 失败会怎样 |
| --- | --- | --- | --- |
| 1 | 读 `/etc/resolv.conf`：`nameserver 192.168.0.10`、`search`、`ndots:5` | Pod 内 | 配置错 → 查错地址 / 查错域 |
| 2 | 向 `192.168.0.10:53` 发 A 查询（可能并行 AAAA） | NodeLocal | 节点 DNS 挂了 → 本节点全部解析失败 |
| 3 | 命中缓存 → 直接返回；未命中 → `force_tcp` 转发 `192.168.0.11:53` | NodeLocal → kube-dns VIP | 未命中且上游不通 → 超时 |
| 4 | `192.168.0.11:53` 被 kube-proxy 换成某个 CoreDNS PodIP | kube-proxy（IPVS） | 无 Endpoints → 连接失败 |
| 5 | CoreDNS `kubernetes` 插件返回 `redis.default.svc.cluster.local → ClusterIP` | CoreDNS | API 数据不同步 → NXDOMAIN / 旧 IP |
| 6 | 应用向 ClusterIP:6379 建 TCP 连接 | Pod → kube-proxy | — |
| 7 | kube-proxy 按源 IP 哈希（`sh`）选一个后端 PodIP:6379 并 DNAT | kube-proxy（IPVS） | 后端不 Ready 却仍在列表 → 超时 |
| 8 | 包经 veth / 网桥 / 节点路由（或隧道）到节点 B，进入目标 Pod | Anchor 数据面 | 路由/MTU/NetworkPolicy → 超时或 reset |
| 9 | 回包按 conntrack 反向转换，连接建立成功 | 内核 | conntrack 异常 → 单向通 |

> **第 4 步怎么理解**：`.11:53` 是 `kube-dns` 的 ClusterIP；kube-proxy 为它建了一个 IPVS virtual service，real server 就是 5 个 CoreDNS Pod 的 `PodIP:53`。正常情况下，包会被 DNAT 到其中任意一个。
>
> “无 Endpoints → 连接失败”说的是**失败列**：Endpoints 是 Service 的 **Ready 后端列表**（`kubectl get endpoints kube-dns`），不是 DNS 记录。如果 5 个 CoreDNS 全部 NotReady（比如 `/ready` 失败）或者 selector 不匹配，IPVS 的 VS 就没有 real server；NodeLocal 的 `force_tcp` 连不上 `.11:53`，客户端表现为 DNS 超时 / SERVFAIL。
>
> IPVS 模式下没有 real server 是**丢包**（表现为超时）；iptables 模式下 kube-proxy 会插一条 `REJECT`（表现为 connection refused）。

### 10.2 每一步的观察点

| 步 | 命令（只读） | 正常应该看到 |
| --- | --- | --- |
| 1 | `kubectl exec <pod> -- cat /etc/resolv.conf` | `nameserver 192.168.0.10`（或 kubelet 配置的地址） |
| 2/3 | `kubectl exec <pod> -- nslookup redis.default.svc.cluster.local` | 返回 ClusterIP |
| 3/4 | `kubectl exec <pod> -- nslookup kube-dns.kube-system.svc.cluster.local` | `192.168.0.11` |
| 4 | `kubectl get endpoints kube-dns -n kube-system` | 5 个 Pod IP |
| 5 | `kubectl exec <pod> -- nslookup redis.default.svc.cluster.local` | 与 `kubectl get svc redis` 的 ClusterIP 一致 |
| 6/7 | 节点上 `ipvsadm -Ln \| grep -A6 <ClusterIP>` | 有 virtual server + real servers |
| 7 | 节点上 `conntrack -L \| grep <ClusterIP>` | 有 DNAT 后的条目 |
| 8 | 节点上 `ip route get <目标PodIP>` | 指向正确的下一跳 / 隧道网卡 |
| 8 | 节点上 `tcpdump -ni any host <目标PodIP> and port 6379` | 看到 SYN / SYN-ACK |
| 9 | 目标 Pod 里 `ss -lntp \| grep 6379` | 端口在监听 |

> 以上命令**本次一条都没有在集群里执行**。它们是「下次要验证时怎么查」，不是「已经验证过的结论」。

---

## 11. 排障手册：症状 → 层 → 命令

### 11.1 先分层，再动手

```
Pod 起不来？
  ├─ Pending                → 调度问题（资源/污点/亲和性），不是网络
  └─ ContainerCreating      → 镜像 / 卷 / CNI / IPAM
       ├─ 事件含 ipam-allocate → Anchor / IPAM
       └─ 事件含 sandbox      → 运行时 / CNI

Pod 起来了，但访问异常？
  ├─ 直接连 PodIP 也不通   → 数据面（CNI/路由/MTU/NetworkPolicy）
  └─ PodIP 通，Service 不通 → kube-proxy / Endpoints / 端口

Service 通了，域名不通？
  └─ DNS 链（resolv.conf → NodeLocal → kube-dns → CoreDNS → 上游）

只有部分节点/部分客户端异常？
  └─ 节点级组件（NodeLocal / kube-proxy / Anchor）或哈希/连接复用
```

### 11.2 六个典型案例

**案例 1：Pod 一直 `ContainerCreating`，事件里有 `ipam-allocate`**

```bash
kubectl describe pod <pod> | tail -20
kubectl get events -n <ns> --sort-by=.lastTimestamp | tail
kubectl get pod -n anchor -o wide          # anchor-minion 是否在该节点 Ready
kubectl get ds -n anchor anchor-minion     # 245/247？
```

→ 指向 IPAM：地址池耗尽、IPAM 服务不可达、`network-id` 配错。NPD 会报 `IpamAllocationFailed`。

**案例 2：Pod IP 能 ping 通，Service 不通**

```bash
kubectl get svc <svc> -o wide
kubectl get endpoints <svc>
kubectl get endpointslice -n <ns> -l kubernetes.io/service-name=<svc>
kubectl exec <pod> -- curl -v --max-time 3 http://<svc>:<port>/
```

→ 先看 Endpoints 是否为空：selector 错、Pod 不 Ready、端口写错。Endpoints 正常再看 kube-proxy 规则。

**案例 3：只有某些客户端访问 Service 超时**

→ 典型是 `sh` 哈希把某些源固定到了异常后端，或 conntrack 指向已重建的 Pod。

```bash
# 节点上
conntrack -L | grep <ClusterIP>
ipvsadm -Ln | grep -A10 <ClusterIP>
```

**案例 4：域名解析不了，但 `curl <PodIP>` 正常**

```bash
kubectl exec <pod> -- cat /etc/resolv.conf
kubectl exec <pod> -- nslookup kubernetes.default
kubectl exec <pod> -- nslookup kube-dns.kube-system.svc.cluster.local
kubectl get pod -n kube-system -l k8s-app=kube-dns
kubectl get svc -n kube-system kube-dns
kubectl get endpoints -n kube-system kube-dns
```

→ 分四段查：resolv.conf → NodeLocal（本节点）→ kube-dns VIP → CoreDNS 副本。

**案例 5：CoreDNS 重启后，间歇性解析失败 5~10 秒**

→ 经典 conntrack 残留：UDP DNAT 条目还指向旧 Pod。缓解手段：

- 部署 NodeLocal（本集群已有）；
- NodeLocal 用 `force_tcp`；
- 应用侧重试 / 调小 `timeout`；
- 客户端 resolv.conf 加 `single-request-reopen`（针对 A+AAAA 并行查询的端口复用问题）。

**案例 6：小请求正常，大响应/大上传失败**

→ MTU。检查：

```bash
kubectl exec <pod> -- ip link show eth0        # 看 MTU
ping -M do -s 1472 <对端IP>                     # 1500 链路
ping -M do -s 1422 <对端IP>                     # 1450 链路（VXLAN）
```

### 11.3 命令清单（按「在哪执行」分类）

**集群侧（只读，最安全）**

```bash
kubectl get svc,endpoints -n <ns>
kubectl get endpointslice -A | grep <svc>
kubectl get pods -n kube-system -l k8s-app=kube-dns -o wide
kubectl get ds -n kube-system kube-proxy node-local-dns
kubectl get ds -n anchor anchor-minion
kubectl get events -A --sort-by=.lastTimestamp | tail -30
kubectl describe pod <pod>
kubectl get configmap -n kube-system coredns node-local-dns -o yaml
kubectl get configmap -n anchor minion-config cni-config -o yaml
kubectl exec <pod> -- cat /etc/resolv.conf
kubectl exec <pod> -- nslookup kubernetes.default
```

**节点侧（需要登录或 `kubectl debug node`）**

```bash
ss -lntup | grep -E ':(53|9253|10249|10256)\b'
ip addr show | grep -E 'kube-ipvs0|192\.168\.0\.(10|11)'
ip route
ipvsadm -Ln | head -50
iptables-save -t nat | grep -c '^:KUBE'      # iptables 模式才有意义
conntrack -L | grep -E ':(53|6379)\b' | head
tcpdump -ni any port 53 -c 20
cat /var/lib/kubelet/config.yaml | grep -A3 clusterDNS
ps -ef | grep kubelet | grep -o -- '--cluster-dns=[^ ]*'
ls -l /etc/cni/net.d/ && ls /opt/cni/bin/
```

**Pod 网络命名空间内**

```bash
kubectl debug -it <pod> --image=<可用的调试镜像> --target=<容器名> -- sh
# 或者节点上 nsenter
nsenter --net=/run/netns/<ns> ip addr
nsenter --net=/run/netns/<ns> ip route
```

> **注意**：`kubectl debug node/<node>` 会创建一个 hostNetwork + privileged 的 Pod（根文件系统在 `/host`），这在 1.22 可用但需要相应权限；本集群的 Viewer 身份**没有**做过这类操作，是否允许需要确认。

---

## 12. 本集群的现状与风险清单（只基于证据）

| # | 观察 | 影响 | 怎么验证 |
| --- | --- | --- | --- |
| 1 | `kube-proxy` / `node-local-dns` / `anchor-minion` 都是 **245/247** | 2 个节点上节点级网络组件未 Ready | `kubectl get nodes` 找 NotReady；`kubectl get pod -A -o wide \| grep <node>` |
| 2 | `node-local-dns` **updatedNumberScheduled 19/247**，策略 `OnDelete` | 这是外部镜像迁移的**有意渐进**状态；若长期不推进，部分节点仍跑旧镜像/旧 registry，容器崩溃重启有拉取失败风险 | 统计 Pod 的 `image`/`imageID`；对比 creationTimestamp |
| 3 | CoreDNS **1.7.0** | 不支持 EndpointSlice（1.8.0 起）；老版本，升级前要评估 | `kubectl get deploy -n kube-system coredns -o jsonpath='{.spec.template.spec.containers[0].image}'` |
| 4 | NodeLocal IP `192.168.0.10` **落在 Service CIDR `192.168.0.0/16` 内**（上游惯例用 link-local `169.254.20.10`，正是为了避开这类冲突） | 若分配给一个**暴露 53 端口的 Service**，IPVS 会抢在 NodeLocal 前，导致 DNS 故障；其他端口也会造成地址双占 | `kubectl get svc -A -o wide \| grep 192.168.0.10`（本次 51 个 ClusterIP 中未见） |
| 5 | `kube-dns-upstream`(192.168.162.44) 与 NodeLocal Corefile 里的 `192.168.0.11` 不一致 | 文档/配置漂移，链路图不能只凭参数名画 | 进 NodeLocal 容器 `cat /etc/Corefile` |
| 6 | NodeLocal Corefile 里 `__PILLAR__DNS__SERVER__` **未解析** | 最终 bind 的地址取决于运行时替换 | 同上 |
| 7 | kube-proxy 的 `clusterCIDR: 172.16.0.0/12` 位于 `clientConnection` 下 | 不能据此推断 Pod CIDR；字段是否被忽略需看启动日志 | kube-proxy 日志（本次未读） |
| 8 | 本次**只查到 1 条** NetworkPolicy（postgresql/pgadmin4） | 东西向流量默认几乎全通；隔离能力取决于 CNI 是否支持 | `kubectl get networkpolicy -A` |
| 9 | IPVS 全局 `sh` 调度 | 负载可能不均；扩缩容会重映射 | 看 `ipvsadm -Ln` 的 ActiveConn 分布 |
| 10 | 没有 DNS 实测、没有 resolv.conf、没有 iptables/IPVS 规则 | 所有「解析链路」结论都有边界 | 按第 10 节逐跳验证 |
| 11 | `anchor-ipam-shim` 只有 2 副本，且假设走 ClusterIP + `sh` 调度 | 若在 Pod 创建关键路径上，负载可能偏斜、抖动会影响新建 Pod | 看 shim 的指标/日志与 Endpoints |

> **第 4 条的补充**：真正触发 DNS 故障的是“新 Service 拿到 `.10` **并且暴露 53 端口**”；只占其他端口时 DNS 不受影响，但仍是地址双占（kube-proxy 想把 `.10` 加到 `kube-ipvs0` 时会和 `nodelocaldns` 上的地址冲突）。防护优先级：
>
> 1. **最佳**：把 NodeLocal 的 `-localip` 移到 Service CIDR 之外（上游用 `169.254.20.10`），同时改 kubelet `--cluster-dns`、Corefile 的 `bind`，重建 Pod；
> 2. **次优**：用一个显式 `clusterIP: 192.168.0.10` 的占位 Service 把它“占住”（端口别用 53），代价是多一个 VS 要维护；
> 3. **兜底**：定时检查 `kubectl get svc -A -o wide | grep -w 192.168.0.10`，一旦出现就告警。

---

## 13. 知识边界：这份笔记哪些是「确定」的

| 类别 | 内容 |
| --- | --- |
| **确定（[证据]）** | 组件清单、镜像版本、副本数、Ready 数、hostNetwork、挂载、ConfigMap 内容、Service ClusterIP、Endpoints 列表、DS 更新策略、反亲和、探针 |
| **通用原理（[原理]）** | netns / veth / bridge、CNI 调用协议、IPVS / iptables、DNS 记录、ndots、resolv.conf、conntrack |
| **推断（[待验证]）** | NodeLocal 的最终 Corefile 与 bind 列表、kubelet 的 clusterDNS、实际 iptables/IPVS 规则、数据面是 underlay 还是 overlay、MTU、NetworkPolicy 是否被执行 |
| **明确不知道** | 节点上 16443 的本地 API 代理是什么、coreDNS 的 RBAC 细节、IPAM 的地址池容量、Anchor 的私有 RPC 调用顺序 |

三条方法论，比记结论更重要：

1. **ConfigMap ≠ 运行时配置**：占位符、reload、OnDelete 都会让「文件里写的」和「实际生效的」不同；
2. **`kubectl get` ≠ 行为验证**：能读到对象，不代表链路能通；
3. **名字 ≠ 职责**：`kube-dns-upstream`、`-upstreamsvc`、`cluster.local` 这些名字只是线索，链路要按配置逐跳核对。

---

## 14. 术语表

| 术语 | 一句话解释 |
| --- | --- |
| **netns（network namespace）** | 独立的网络栈：网卡、IP、路由、端口空间都隔离 |
| **veth pair** | 成对的虚拟网线，一端在容器、一端在宿主机 |
| **bridge** | 虚拟二层交换机，把同节点的 veth 连起来 |
| **CNI** | 容器网络接口规范：配置文件 + 二进制 + ADD/DEL 协议 |
| **IPAM** | 给 Pod 分配 IP 的机制（本地 / DHCP / 远程服务） |
| **underlay** | 用底层网络直接路由 Pod 网段 |
| **overlay** | 把 Pod 包封装进节点间的隧道（VXLAN/IPIP） |
| **MTU** | 一次能发多大的包；overlay 要扣封装开销 |
| **ClusterIP** | Service 的虚拟 IP，不属于任何网卡，由内核规则实现 |
| **NodePort** | 在每个节点上开一个端口映射到 Service |
| **Headless Service** | `clusterIP: None`，DNS 直接返回 Pod IP |
| **Endpoints / EndpointSlice** | Service 的后端地址列表（只含 Ready 的 Pod） |
| **kube-proxy** | 把 Service 规则写进内核的节点级 agent |
| **IPVS** | 内核 LVS，用哈希表做四层转发 |
| **iptables** | netfilter 规则链，逐个匹配 |
| **conntrack** | 连接跟踪，NAT 回程依赖它 |
| **NAT / DNAT / SNAT / MASQUERADE** | 改目标地址 / 改源地址 / 自动 SNAT |
| **hairpin** | 访问自己的 Service 又转回自己，需要额外处理 |
| **CoreDNS** | 插件化 DNS 服务器，`kubernetes` 插件提供集群域名 |
| **NodeLocal DNS** | 每节点 DNS 缓存，监听本机 IP:53 |
| **resolv.conf** | 解析器配置：nameserver / search / ndots |
| **ndots** | 点数达到多少才先按绝对域名查询 |
| **search domain** | 短名字自动补的后缀列表 |
| **TTL** | 记录缓存时长 |
| **A / AAAA / CNAME / PTR / SRV** | IPv4 / IPv6 / 别名 / 反向 / 服务记录 |
| **NXDOMAIN** | 域名不存在（否定结果） |
| **force_tcp** | DNS 转发强制走 TCP |
| **NetworkPolicy** | Pod 级防火墙规则，需 CNI 支持才生效 |
| **hostNetwork** | Pod 直接使用宿主机网络栈 |
| **dnsPolicy** | Pod 的 DNS 配置来源（ClusterFirst / Default / …） |

---

## 15. 自测：能回答这 10 个问题就算过关

1. **Pod 里的 `eth0` 是谁创建的？** 它的另一端在哪？
2. **同一个 Pod 里的两个容器能同时监听 8080 吗？为什么？**
3. **为什么 `ping <ClusterIP>` 不通，但 `curl <ClusterIP>:port` 可以？**
4. **`kubectl get svc kube-dns` 显示 192.168.0.11，`get endpoints` 却是 10.x，哪个错了？**
5. **一个 Pod 的 IP 是 10.104.1.5，另一个是 10.193.7.2，它们跨节点通信，包一定经过 kube-proxy 吗？**
6. **`hostNetwork: true` + `dnsPolicy: ClusterFirst` 的 Pod，实际用的是节点 DNS 还是集群 DNS？**
7. **为什么 CoreDNS 自己必须用 `dnsPolicy: Default`？**
8. **`ndots:5` 下查 `www.google.com` 会发几次查询？怎么减少？**
9. **NodeLocal DNS 为什么还要一个 `kube-dns-upstream` 的 VIP？**
10. **`node-local-dns` 的 `updatedNumberScheduled` 只有 19/247，意味着什么？**

<details>
<summary>答案要点（先自己想，再展开）</summary>

1. 由 CNI 插件在容器运行时里创建（veth 的一端），另一端在宿主机 root netns，通常接在网桥上。
2. 能。它们共享同一个 netns（同一个端口空间），所以只要端口不冲突就行；反过来，同一个端口只能被一个进程监听。
3. ClusterIP 是虚拟 IP，iptables 模式只对 Service 声明的 TCP/UDP 端口做 DNAT，没有 ICMP 规则；IPVS 模式下 VIP 绑在 `kube-ipvs0` 上，ping 可能通。总之 ping 不能作为判据。
4. 都没错。前者是 Service 的 VIP，后者是后端 Pod 的真实 IP。
5. 不一定。Pod 到 Pod 是直接 IP 通信，kube-proxy 只参与「访问 Service」的地址转换。跨节点走的是 CNI 的数据面（路由或隧道）。
6. 节点 DNS。`ClusterFirst` 的语义是「除非 hostNetwork 为 true」，hostNetwork 时退化为 Default。
7. 否则它的上游会指向 `kube-dns` Service，也就是自己，形成转发环，`loop` 插件会检测并退出。
8. 通常 4 次：3 个 search 后缀各一次 NXDOMAIN，再查绝对域名。用末尾加点（`www.google.com.`）或调小 `ndots` 可减少。
9. 因为 NodeLocal 可能在本机 bind 了 kube-dns 的 VIP，外部域名如果还转发到同一个 VIP 会绕回自己；用另一个 VIP（同一组后端）避免回环。
10. DaemonSet 用了 `OnDelete` 策略，只有 19 个 Pod 是当前模板；其余 228 个仍是旧配置，需要手动逐步重建才能生效。

</details>

---

## 附：继续往下看

- **第 04 章「入口与证书」**：Traefik 如何把集群外的请求引到 Service，和本文的 ClusterIP / Headless 怎么衔接；
- **第 05 章「存储与 Longhorn」**：为什么「进程可重建」不等于「数据可恢复」；
- **第 08 章「按链路理解问题」**：把 DNS、Service、入口、存储串成一张排障图；
- 以及 [`linux-basics/虚拟内存与页表.md`](../linux-basics/虚拟内存与页表.md)：同类「从原理推导」的写法，可以对照阅读。

> 最后记住三句话：
>
> 1. **Pod 网络解决「能不能到」，Service 解决「找谁」，DNS 解决「叫什么」。**
> 2. **排障永远先分层：DNS → Service → Pod 网络 → 应用。**
> 3. **配置能读到，不等于行为已验证。**

