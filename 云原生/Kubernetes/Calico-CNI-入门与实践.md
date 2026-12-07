# Calico CNI 入门与实践（小白版）

> **一句话**：Calico 是 Kubernetes 里最常用的 CNI 插件之一。它负责给 Pod 分配 IP、让跨节点的 Pod 能互相通信，并且提供了比 K8s 原生 NetworkPolicy 更强大的**网络策略**能力和**BGP 路由**能力。
>
> 这篇文章假设你：会 `kubectl get pods`，知道 Pod / Service / Node 是什么，但没仔细研究过"Pod 的包到底怎么从一台机器跑到另一台机器"。我们就从这个问题开始讲。

> 版本说明：本文按 Calico v3.x 的通用行为编写，示例以 v3.29 为例。Calico 迭代很快，具体字段和默认值请以你安装的版本为准。

> 命令约定：`kubectl` / `calicoctl` 类命令在能访问集群的机器上执行；带 `sudo`、`ip`、`iptables`、`tcpdump` 的命令在**节点**上执行。别在本机（macOS 之类）执行 `ip route`，会一脸问号。

---

## 目录

1. [先搞懂：CNI 到底在解决什么问题](#1-先搞懂cni-到底在解决什么问题)
2. [Calico 是什么、能做什么](#2-calico-是什么能做什么)
3. [Calico 的架构与核心组件](#3-calico-的架构与核心组件)
4. [一个 Pod 的网络是怎么接进来的](#4-一个-pod-的网络是怎么接进来的)
5. [跨节点通信的三种方式（重点）](#5-跨节点通信的三种方式重点)
6. [安装 Calico](#6-安装-calico)
7. [第一个实验：验证 Pod 互通](#7-第一个实验验证-pod-互通)
8. [IPAM：Pod 的 IP 从哪来](#8-ipampod-的-ip-从哪来)
9. [网络策略：Calico 的杀手锏](#9-网络策略calico-的杀手锏)
10. [常用运维命令速查](#10-常用运维命令速查)
11. [故障排查手册](#11-故障排查手册)
12. [新手最容易踩的误区](#12-新手最容易踩的误区)
13. [Calico vs Flannel vs Cilium](#13-calico-vs-flannel-vs-cilium)
14. [学习路径与参考资料](#14-学习路径与参考资料)
15. [自测题](#15-自测题)
16. [术语表](#16-术语表)

---

## 1. 先搞懂：CNI 到底在解决什么问题

### 1.1 Kubernetes 对网络提出的三条要求

K8s 官方对 Pod 网络有三条硬性要求：

1. **每个 Pod 有自己的 IP**（不是宿主机端口映射）。
2. **任意两个 Pod 之间可以直接通信**，不需要 NAT。
3. **节点上的进程（kubelet、kube-proxy 等）能直接访问本节点上的 Pod**。

但 Kubernetes **自己不实现网络**。它只做两件事：

- 定义了一个接口规范：**CNI（Container Network Interface）**；
- 在创建 / 删除 Pod 时，调用实现了这个接口的插件（二进制程序）。

所以，Pod 网络的"脏活累活"全部由 CNI 插件完成：

| 职责 | 说明 |
| --- | --- |
| 分配 IP | 给 Pod 一个集群内唯一的 IP |
| 创建网卡 | 创建 veth pair，把 Pod 的网络命名空间接到宿主机 |
| 配置路由 | 让本节点知道"某个 Pod IP 从哪个网卡出去" |
| 跨节点转发 | 通过路由 / 隧道 / BGP 让包到达别的节点 |
| 清理 | Pod 删除时回收 IP、删除网卡和路由 |

### 1.2 一个 Pod 的网络长什么样

Pod 里看到的 `eth0`，其实是 **veth pair**（虚拟网线）的一端；另一端插在宿主机上，名字通常是 `caliXXXXXXX`（Calico 创建的）。

```text
Pod 的网络命名空间                     宿主机的网络命名空间
┌───────────────────┐                 ┌──────────────────────────────────┐
│  eth0             │                 │  cali3f2a1b9c8d                  │
│  10.244.1.5/24    │◄── veth pair ──►│  （veth 的一端）                 │
│  默认网关 169.254.1.1│                │  路由：10.244.1.5 dev cali3f2a...│
└───────────────────┘                 └──────────────────────────────────┘
```

- Pod 里的 `eth0` 是一个 veth；
- 宿主机上的 `caliXXXXXXX` 是 veth 的另一端；
- 宿主机上会有一条路由，告诉内核：**去 10.244.1.5 的包，从 `caliXXXXXXX` 这个网卡发出去**；
- 去**别的节点**上的 Pod，则要看宿主机上另一条路由（比如 `10.244.2.0/24 via 192.168.66.12`）。

你可以现在就在节点上敲：

```bash
ip link | grep cali          # 看到一堆 caliXXXX 网卡
ip route | grep 10.244       # 看到 Pod 网段的路由
```

> 小技巧：`kubectl get pod -o wide` 看到 Pod IP 后，`ip route get <PodIP>` 就能查出内核准备从哪块网卡把包发出去。

---

## 2. Calico 是什么、能做什么

**Calico** 是由 Tigera 主导的开源项目，最初是一个纯三层的虚拟网络方案，现在已经发展成一个完整的容器网络与安全平台。

它最核心的特点：**不强制使用 Overlay（封装）**。在条件允许时，Calico 可以让 Pod 流量直接走底层网络（underlay）路由，性能接近裸机；在条件不允许时（比如跨子网、云环境），再退化为 IPIP / VXLAN 封装。

### 2.1 能力清单

| 能力 | 说明 | 是否默认开启 |
| --- | --- | --- |
| Pod 网络互联 | veth + 路由 / 隧道 | ✅ |
| IP 地址管理（IPAM） | IPPool、Block 分配 | ✅ |
| 网络策略 | 支持 K8s NetworkPolicy，另有 Calico 扩展策略 / 全局策略 | ✅（策略需自己写） |
| BGP 路由分发 | BIRD 在节点间通告 Pod 网段 | ✅（节点全互联） |
| Overlay 封装 | IPIP、VXLAN | IPIP（官方 manifest 默认） |
| 流量加密 | WireGuard / IPsec | ❌（需手动开） |
| eBPF 数据面 | 用 eBPF 替代 iptables 做转发和策略 | ❌（可选） |
| 双栈 / IPv6 | IPv4、IPv6、双栈 | 视配置 |
| Windows 节点 | 支持 Windows 工作负载 | 视安装 |

### 2.2 为什么大家都在用它

- **性能好**：能走原生路由就不封装，没有额外包头开销。
- **策略强**：除了 K8s 原生 NetworkPolicy，还能写全局策略、节点级策略、显式 `Deny`、`Log`。
- **可观测 / 可排查**：因为常常是纯路由，出问题时 `ip route`、`tcpdump` 一看就明白，不像 Overlay 那样"包里面套包"。
- **生态成熟**：kubeadm、Rancher、EKS、AKS、OpenShift 等都能用。

> 呼应你上一张对比表：Calico 的「路由分发」「网络策略」「Ingress/Egress 策略」「网格（跨集群）」都是"是"，原因基本都能在本文找到。

---

## 3. Calico 的架构与核心组件

先看一张全局图（用 kubeadm + manifest 安装的典型形态）：

```text
                    ┌─────────────────────────────────────┐
                    │        kube-apiserver               │
                    │  （Calico 默认用它当数据存储 KDD）    │
                    └───────────────┬─────────────────────┘
                                    │ watch / 写入
        ┌───────────────────────────┼───────────────────────────┐
        │                           │                           │
   ┌────▼─────────────┐      ┌──────▼───────────┐      ┌────────▼─────────┐
   │ calico-node      │      │ calico-node      │      │ calico-node      │
   │ (DaemonSet)      │      │ (DaemonSet)      │      │ (DaemonSet)      │
   │ ├─ Felix         │      │ ├─ Felix         │      │ ├─ Felix         │
   │ ├─ BIRD (BGP)    │◄────►│ ├─ BIRD (BGP)    │◄────►│ ├─ BIRD (BGP)    │
   │ ├─ confd         │ TCP  │ ├─ confd         │ 179  │ ├─ confd         │
   │ └─ CNI 插件      │ 179  │ └─ CNI 插件      │      │ └─ CNI 插件      │
   └──────────────────┘      └──────────────────┘      └──────────────────┘
             │                        │                        │
        ┌────▼────┐              ┌────▼────┐              ┌────▼────┐
        │ Pod A   │              │ Pod B   │              │ Pod C   │
        └─────────┘              └─────────┘              └─────────┘

              calico-kube-controllers (Deployment)
              Typha (可选，规模大时启用，减轻 apiserver 压力)
```

### 3.1 组件职责

| 组件 | 运行形态 | 干什么 |
| --- | --- | --- |
| **calico-node** | DaemonSet（每个节点一个） | 节点上的"总代理"，内部包含 Felix、BIRD、confd 和 CNI 插件二进制 |
| **Felix** | calico-node 里的进程 | 把策略、路由、接口配置落到节点上（iptables / eBPF、路由表） |
| **BIRD** | calico-node 里的进程 | BGP 客户端，和其他节点交换 Pod 网段路由 |
| **confd** | calico-node 里的进程 | 监听数据存储变化，生成 BIRD 的配置文件并让 BIRD 重载 |
| **CNI 插件** | 二进制（calico、calico-ipam） | 被 kubelet 调用，创建 veth、分配 IP |
| **calico-kube-controllers** | Deployment | 处理 IPAM 垃圾回收、策略同步、节点控制器等"后台任务" |
| **Typha** | Deployment（可选） | 在节点很多时，缓存数据存储事件，避免每个 calico-node 都直连 apiserver |
| **calicoctl** | 命令行工具 | 管理 IPPool、策略、BGP 配置等 Calico 资源 |
| **Datastore** | kube-apiserver（KDD）或 etcd | 保存 Calico 的所有配置和状态 |

### 3.2 数据存储：KDD 与 etcd

历史上有两种模式：

| 模式 | 数据存哪 | 现状 |
| --- | --- | --- |
| **KDD**（Kubernetes DataStore） | 直接存 K8s API（CRD：`ippools.crd.projectcalico.org` 等） | **现在的主流 / 默认** |
| **etcd** | 独立的 etcd 集群 | 仍支持，但新集群一般不再用 |

> 新手最容易懵的点：网上很多老教程说"Calico 需要 etcd"，那是老版本的说法。现在用 kubeadm 装 Calico，**不需要额外部署 etcd**，它直接读写 apiserver。

### 3.3 Felix 到底做了什么

Felix 是 Calico 的"执行者"，它主要做四件事：

1. **接口管理**：创建 / 删除 veth，配置网卡参数（MAC、MTU、ARP）。
2. **路由管理**：往内核路由表里写"去哪个 Pod 网段走哪"。
3. **策略下发**：把 NetworkPolicy 翻译成 iptables 规则（或 eBPF 程序），挂到每个 Pod 的 veth 上。
4. **状态上报**：把节点健康状态、BGP 状态写回数据存储。

用 iptables 模式时，你在节点上能看到大量以 `cali-` 开头的链：

```bash
sudo iptables-save | grep -c 'cali-'
sudo iptables -L cali-FORWARD -n --line-numbers | head
```

> 如果你看到 `cali-INPUT`、`cali-OUTPUT`、`cali-FORWARD`、`cali-tw-<endpoint>`、`cali-fw-<endpoint>` 这些名字，不要慌，它们就是 Calico 的策略落地点。

### 3.4 BIRD 与 BGP

BIRD 是 Linux 上常用的 BGP 软件。Calico 用它在节点之间"互相告诉对方"：

> "我这里有 10.244.1.0/24 这个网段，去这个网段的包发给我。"

- 默认每两个节点之间都建一条 BGP 会话（**full mesh，全互联**）；
- 默认 AS 号是 `64512`；
- BGP 使用 **TCP 179** 端口；
- 节点多了（比如几百个）全互联会变成 O(n²) 条会话，这时会用 **Route Reflector（路由反射器）** 来收敛。

查看 BGP 会话：

```bash
calicoctl node status
# 输出类似：
# Calico process is running.
# IPv4 BGP status
# +---------------+-------------------+-------+----------+-------------+
# | PEER ADDRESS  |     PEER TYPE     | STATE |  SINCE   |    INFO     |
# +---------------+-------------------+-------+----------+-------------+
# | 192.168.66.12 | node-to-node mesh | up    | 10:21:03 | Established |
# +---------------+-------------------+-------+----------+-------------+
```

### 3.5 命名空间差异（新手高频困惑）

| 安装方式 | Calico 组件所在 namespace |
| --- | --- |
| 直接 apply `calico.yaml` | `kube-system` |
| Tigera Operator | `calico-system`（operator 本身在 `tigera-operator`） |
| Helm | 通常也是 `kube-system` 或自定义 |

所以 `kubectl get pods -n kube-system | grep calico` 查不到时，先想想是不是用了 Operator。

---

## 4. 一个 Pod 的网络是怎么接进来的

以"创建一个 Pod"为例，完整流程如下：

```text
kubectl apply -f pod.yaml
        │
        ▼
kube-apiserver 写入 Pod 对象（此时 nodeName 已确定）
        │
        ▼
kubelet 监听到"该我干活了"
        │
        ▼
kubelet 调用 CNI 插件（读 /etc/cni/net.d/10-calico.conflist）
        │
        ├─► calico-ipam：从 IPPool 里分配一个 IP
        │
        ├─► 创建 veth pair：一端进 Pod（eth0），一端留宿主机（caliXXXX）
        │
        ├─► 宿主机加路由：10.244.1.5 dev caliXXXX
        │
        └─► Felix 给这个 endpoint 挂上策略链（cali-tw-xxx / cali-fw-xxx）
        │
        ▼
BIRD 把 10.244.1.0/24 通过 BGP 通告给其他节点
        │
        ▼
其他节点学到路由：10.244.1.0/24 via 192.168.66.11
```

在节点上验证：

```bash
# 1. 看 Pod 的 veth 对
ip link show | grep cali

# 2. 看路由
ip route | grep 10.244
# 10.244.1.5 dev cali3f2a1b9c8d scope host
# 10.244.2.0/24 via 192.168.66.12 dev tunl0 onlink

# 3. 看 BGP 学到的路由（容器内）
kubectl exec -n kube-system calico-node-xxxxx -- birdcl show route
```

> 注意：不同封装模式下，路由的出口设备不一样——
> - 纯 BGP 无封装：`dev eth0`
> - IPIP：`dev tunl0`
> - VXLAN：`dev vxlan.calico`

---

## 5. 跨节点通信的三种方式（重点）

这是 Calico 最核心、也最容易被教程讲乱的部分。Calico 支持三种"把包送到另一个节点"的方式，**同一集群里通常只用一种**（IPPool 的 `ipipMode` / `vxlanMode` 决定）。

### 5.1 方式一：纯路由 + BGP（无封装）

```text
Node A 192.168.66.11                      Node B 192.168.66.12
┌─────────────────────┐                  ┌─────────────────────┐
│ Pod 10.244.1.5      │                  │ Pod 10.244.2.7      │
│   │                 │                  │   ▲                 │
│   ▼                 │                  │   │                 │
│ eth0 ── 路由表 ─────┼──────────────────┼──►eth0               │
│  10.244.2.0/24 via  │   原始 IP 包      │                     │
│  192.168.66.12      │   不做任何封装    │                     │
└─────────────────────┘                  └─────────────────────┘
```

**原理**：每个节点把自己的 Pod 网段（比如 `10.244.1.0/24`）通过 BGP 通告出去；其他节点收到后写进内核路由表。数据包就是普通的 IP 包，源 IP 是 Pod IP，目的 IP 是对方 Pod IP，中间不套任何包头。

**优点**：

- 没有封装开销，MTU 不损失，性能最好；
- 抓包直观，排障容易；
- 可以和底层网络（物理路由器）做 BGP 对接。

**缺点 / 前提**：

- 底层网络必须"认识" Pod 网段：要么所有节点在同一二层，要么底层路由器愿意帮你转发 / 运行 BGP；
- 云厂商的 VPC 通常**不支持**你注入自定义路由（AWS、阿里云等大多如此），这时纯路由走不通；
- 需要放行 **TCP 179**。

### 5.2 方式二：IPIP 隧道（默认）

```text
原始包：  [ Pod A → Pod B 的 IP 包 ]
封装后：  [ 外层 IP 头 | 原始 IP 包 ]   ← 外层源/目的是节点 IP
```

**原理**：Linux 内核的 IPIP 隧道。Calico 在节点上创建一个 `tunl0` 设备，把发往其他节点 Pod 网段的包，整个塞进一个"外层 IP 包"里，外层源地址 / 目的地址是两台节点的 IP。对方节点收到后拆掉外层头，再转给 Pod。

**配置模式**（IPPool 的 `ipipMode`）：

| 模式 | 含义 | 适用场景 |
| --- | --- | --- |
| `Always` | 所有跨节点流量都封装 | 最省心，官方 manifest 默认 |
| `CrossSubnet` | 只有跨子网的节点之间才封装，同子网直接路由 | 同子网性能更好 |
| `Never` | 不封装（等价纯路由） | 底层网络完全可控 |

**开销**：外层 IP 头 20 字节 → MTU 从 1500 变成 **1480**。

**优点**：不依赖底层网络认识 Pod 网段，跨子网也能用；配置简单。
**缺点**：有 20 字节开销；排障时看到的是"包中包"；需要放行 **IP 协议号 4**（不是端口）。

### 5.3 方式三：VXLAN 隧道

```text
原始包：  [ Pod A → Pod B 的 IP 包 ]
封装后：  [ 外层 IP | UDP | VXLAN 头 | 原始以太网帧 ]
```

**原理**：和 IPIP 类似，但用 VXLAN（UDP 4789）封装，设备名是 `vxlan.calico`。VXLAN 是二层封装，能携带更多元数据，也是云环境里最常见的 Overlay 方案。

**配置模式**（IPPool 的 `vxlanMode`）：同样有 `Always` / `CrossSubnet` / `Never`。

**开销**：外层 IP 20 + UDP 8 + VXLAN 8 + 内层以太网 14 = 约 **50 字节** → MTU 变成 **1450**。

**优点**：兼容性最好，跨子网、跨云、NAT 环境都能跑；很多云厂商的 CNI 都用它。
**缺点**：开销比 IPIP 大；同样有"包中包"的排障成本；需要放行 **UDP 4789**。

### 5.4 三种方式对比与选择

| 维度 | BGP 纯路由 | IPIP | VXLAN |
| --- | --- | --- | --- |
| 封装开销 | 0 | 20 字节 | 50 字节 |
| 默认 MTU | 1500 | 1480 | 1450 |
| 跨子网 | 需底层支持 | ✅ | ✅ |
| 云环境友好 | ❌ 多数不行 | 一般 | ✅ 最好 |
| 性能 | 最好 | 较好 | 较好（略差） |
| 排障难度 | 低 | 中 | 中 |
| 需要的放行 | TCP 179 | IP 协议 4 | UDP 4789 |
| 默认 | ❌ | ✅（manifest） | ❌ |

**怎么选？**

- 自建机房、所有节点同二层、追求性能 → **BGP 纯路由**；
- 节点跨子网、但不想折腾底层网络 → **IPIP `CrossSubnet`**（同子网不封装，跨子网封装）；
- 云上 / 网络环境复杂 / 不确定 → **VXLAN**；
- 什么都不想管 → 官方 manifest 默认的 **IPIP `Always`** 就能跑。

> 实战建议：先让集群跑通，再根据 `traceroute`、MTU、抓包结果决定要不要换模式。**不要一上来就追求"最优模式"**。

### 5.5 MTU：最容易忽略的坑

封装会增加包头，如果 MTU 没算对，会出现一种诡异现象：

> **`ping` 小包通，`curl` / `ssh` 大包卡死。**

因为小包不需要分片，大包超过路径 MTU 又设了 DF 位，就被静默丢弃了。

Calico 一般会自动计算 MTU（manifest 里 `veth_mtu: "0"` 表示自动）：

| 模式 | 自动 MTU（底层 1500） |
| --- | --- |
| 无封装 | 1500 |
| IPIP | 1480 |
| VXLAN | 1450 |
| 加密（WireGuard） | 更小（约 1440 或更低） |

验证与手动设置：

```bash
# 看 Pod 里 eth0 的 MTU
kubectl exec -it <pod> -- ip link show eth0

# 测试大包（不要分片）
kubectl exec -it <pod> -- ping -M do -s 1400 <另一个节点上的Pod IP>
```

如果底层网络本身 MTU 就不是 1500（比如某些云网络是 1450），需要显式调小：

```yaml
# calico.yaml 里的 calico-config ConfigMap（注意：不是环境变量）
apiVersion: v1
kind: ConfigMap
metadata:
  name: calico-config
  namespace: kube-system
data:
  veth_mtu: "1400"
```

`veth_mtu` 会通过 `CNI_MTU`、`FELIX_IPINIPMTU`、`FELIX_VXLANMTU` 等变量传给 CNI 和 Felix。改完后重新 apply，并等 calico-node 滚动重启。

或者（Operator 安装）在 `Installation` 资源里设置 `calicoNetwork.mtu`。

---

## 6. 安装 Calico

### 6.1 前置检查

1. **集群里还没有别的 CNI**

   ```bash
   ls /etc/cni/net.d/
   # 如果有 flannel / weave 的配置，先清理干净
   ```

2. **Pod CIDR 要和 kube-controller-manager 一致**

   ```bash
   # 查看 kube-controller-manager 的 --cluster-cidr
   kubectl -n kube-system get pod -l component=kube-controller-manager \
     -o jsonpath='{.items[0].spec.containers[0].command}' | tr ',' '\n' | grep cluster-cidr
   ```

   - kubeadm 默认是 `192.168.0.0/16`；
   - Calico 默认 IPPool 也是 `192.168.0.0/16`，所以**通常不用改**；
   - 如果你当初用 `--pod-network-cidr=10.244.0.0/16`（Flannel 常用），就必须改 Calico 的 `CALICO_IPV4POOL_CIDR`。

3. **节点间放行端口**

   | 用途 | 协议 / 端口 |
   | --- | --- |
   | BGP | TCP 179 |
   | IPIP | IP 协议号 4 |
   | VXLAN | UDP 4789 |
   | Typha（启用时） | TCP 5473 |

4. **内核模块**（一般都有）

   ```bash
   lsmod | grep -E 'ipip|vxlan'
   ```

### 6.2 方式一：直接 apply manifest（最简单）

```bash
# 1. 下载与你 Calico 版本对应的 manifest
curl -O https://raw.githubusercontent.com/projectcalico/calico/v3.29.1/manifests/calico.yaml

# 2. 如果 Pod CIDR 不是 192.168.0.0/16，改这里（默认被注释掉了）
#    - name: CALICO_IPV4POOL_CIDR
#      value: "10.244.0.0/16"

# 3. 应用
kubectl apply -f calico.yaml
```

这个 manifest 会创建：

- `kube-system/calico-node`（DaemonSet）
- `kube-system/calico-kube-controllers`（Deployment）
- 一堆 CRD（`ippools`、`networkpolicies`、`felixconfigurations` 等）
- ServiceAccount / RBAC / ConfigMap

### 6.3 方式二：Tigera Operator（推荐生产）

Operator 用 CRD 来"描述期望状态"，升级、改配置都更规范：

```bash
kubectl create -f https://raw.githubusercontent.com/projectcalico/calico/v3.29.1/manifests/tigera-operator.yaml
kubectl create -f https://raw.githubusercontent.com/projectcalico/calico/v3.29.1/manifests/custom-resources.yaml
```

`custom-resources.yaml` 里最重要的是 `Installation` 资源：

```yaml
apiVersion: operator.tigera.io/v1
kind: Installation
metadata:
  name: default
spec:
  calicoNetwork:
    ipPools:
      - blockSize: 26
        cidr: 192.168.0.0/16        # 必须与集群 Pod CIDR 一致
        encapsulation: IPIP         # IPIP / VXLAN / None
        natOutgoing: Enabled
        nodeSelector: all()
```

改完 apply 即可，Operator 会自己滚动更新。

### 6.4 方式三：Helm（了解即可）

```bash
helm repo add projectcalico https://docs.tigera.io/calico/charts
helm install calico projectcalico/tigera-operator --namespace tigera-operator --create-namespace
```

本质还是装 Operator，再创建 `Installation`。

### 6.5 安装后验证

```bash
# 1. 组件是否都 Ready
kubectl get pods -n kube-system | grep calico
kubectl get ds -n kube-system calico-node
# 期望：calico-node 在每个节点上都是 1/1 Running
# 注意：Operator 方式安装在 calico-system 命名空间，把上面的 -n kube-system 换成 -n calico-system

# 2. 看节点状态（需要 calicoctl，见下）
calicoctl node status

# 3. 看 IPPool
calicoctl get ippool -o wide

# 4. 看节点资源
calicoctl get nodes
```

`calicoctl` 的安装与配置：

```bash
# macOS
brew install calicoctl

# Linux
curl -L https://github.com/projectcalico/calico/releases/download/v3.29.1/calicoctl-linux-amd64 \
  -o /usr/local/bin/calicoctl && chmod +x /usr/local/bin/calicoctl

# 让它走 K8s API
export DATASTORE_TYPE=kubernetes
export KUBECONFIG=~/.kube/config
```

### 6.6 卸载（务必按顺序）

> ⚠️ 卸载 CNI 会让所有 Pod 失去网络，生产环境慎做。

```bash
# manifest 方式
kubectl delete -f calico.yaml

# operator 方式：先删 Installation 等自定义资源，再删 operator
kubectl delete -f custom-resources.yaml
kubectl delete -f tigera-operator.yaml
```

然后清理节点上的残留：

```bash
sudo rm -f /etc/cni/net.d/10-calico.conflist
sudo rm -f /etc/cni/net.d/calico-kubeconfig
sudo rm -rf /var/lib/calico /var/run/calico
sudo ip link delete tunl0 2>/dev/null
sudo ip link delete vxlan.calico 2>/dev/null
```

> 重装前一定要确认旧 IPAM 数据、CRD、`/var/lib/calico` 都清理干净，否则会出现"IP 池冲突 / 节点起不来"。

---

## 7. 第一个实验：验证 Pod 互通

### 7.1 准备两个跨节点的 Pod

```bash
kubectl get nodes -o wide
```

假设节点是 `node1`、`node2`，创建两个 Pod（把 `nodeName` 换成你的节点名）：

保存成一个文件 `pods.yaml`：

```yaml
# pods.yaml
apiVersion: v1
kind: Pod
metadata:
  name: pod-a
spec:
  nodeName: node1
  containers:
    - name: nginx
      image: nginx:alpine
      ports:
        - containerPort: 80
---
apiVersion: v1
kind: Pod
metadata:
  name: pod-b
spec:
  nodeName: node2
  containers:
    - name: netshoot
      image: nicolaka/netshoot
      command: ["sleep", "3600"]
```

```bash
kubectl apply -f pods.yaml
kubectl get pod -o wide
```

### 7.2 测试连通性

```bash
POD_B_IP=$(kubectl get pod pod-b -o jsonpath='{.status.podIP}')

# 从 pod-a 访问 pod-b
kubectl exec -it pod-a -- ping -c 3 $POD_B_IP
kubectl exec -it pod-a -- curl -s -m 3 $POD_B_IP
```

### 7.3 观察数据包路径

在 `node1` 上：

```bash
# 1. 看路由：去 pod-b 的包从哪出
ip route get $POD_B_IP

# 2. 抓包：能看到封装（IPIP 时是 proto 4，VXLAN 时是 UDP 4789）
sudo tcpdump -i any -n host $POD_B_IP -c 5
sudo tcpdump -i any -n proto 4 -c 5          # IPIP
sudo tcpdump -i any -n udp port 4789 -c 5    # VXLAN
```

如果 `ping` 通但 `curl` 不通，十有八九是 **MTU** 或 **策略** 问题，先看第 11 节。

---

## 8. IPAM：Pod 的 IP 从哪来

Calico 自己实现了一套 IPAM（不依赖 host-local），核心概念是 **IPPool** 和 **Block**。

### 8.1 IPPool

```yaml
apiVersion: projectcalico.org/v3
kind: IPPool
metadata:
  name: default-ipv4-ippool
spec:
  cidr: 192.168.0.0/16
  blockSize: 26          # 每个 Block 的大小，默认 /26 = 64 个 IP
  ipipMode: Always       # Always / CrossSubnet / Never
  vxlanMode: Never
  natOutgoing: true      # Pod 访问集群外时做 SNAT
  nodeSelector: all()
```

查看：

```bash
calicoctl get ippool -o wide
calicoctl ipam show
calicoctl ipam show --show-blocks
```

### 8.2 Block 是什么

Calico 把 IPPool 切成一个个 **Block**（默认 `/26`，64 个 IP），然后按节点分配 Block：

```text
IPPool 192.168.0.0/16
├── Block 192.168.1.0/26   → 分配给 node1
├── Block 192.168.2.0/26   → 分配给 node2
└── Block 192.168.3.0/26   → 分配给 node3
```

这样做的好处：每个节点只从自己的 Block 里分配 IP，**不需要每次分配都去问中心数据库**，性能好；同时 IP 和节点有归属关系，回收也简单。

### 8.3 常见 IPAM 问题

```bash
# IP 池用完了？
calicoctl ipam show

# 检查 IP 分配是否有异常（冲突、泄漏）
calicoctl ipam check

# 释放某个 IP（Pod 已删除但 IP 没回收时）
calicoctl ipam release --ip=192.168.1.5

# 加一个新的 IPPool（扩容）
calicoctl create -f - <<'EOF'
apiVersion: projectcalico.org/v3
kind: IPPool
metadata:
  name: extra-pool
spec:
  cidr: 10.0.0.0/16
  blockSize: 26
  ipipMode: Always
  natOutgoing: true
EOF
```

> `blockSize` 创建后一般不建议修改（涉及已分配的 Block），扩容的正道是**新增 IPPool**。

---

## 9. 网络策略：Calico 的杀手锏

### 9.1 先理解"默认全通"

K8s 的 Pod 网络默认是**全通**的：任何 Pod 可以访问任何 Pod。

NetworkPolicy 是**白名单**机制：

- 一旦某个 Pod 被某条策略"选中"（selector 匹配），它在这个方向上的流量就变成**默认拒绝**，只有策略里显式 Allow 的才放行；
- 没被任何策略选中的 Pod，仍然是全通。

所以写策略的正确姿势是：**先写一条"默认拒绝"，再逐条加 Allow**。

### 9.2 Calico 支持的策略类型

| 类型 | API | 作用范围 | 特点 |
| --- | --- | --- | --- |
| K8s NetworkPolicy | `networking.k8s.io/v1` | 单个 namespace | 标准、可移植 |
| Calico NetworkPolicy | `projectcalico.org/v3` | 单个 namespace | 支持 `order`、显式 `Deny`、`Log`、更丰富的 selector |
| GlobalNetworkPolicy | `projectcalico.org/v3` | 整个集群 | 跨 namespace 统一管控 |
| HostEndpoint + 策略 | `projectcalico.org/v3` | 节点网卡 | 保护宿主机本身（节点级防火墙） |

> 划重点：**Calico 会同时执行 K8s NetworkPolicy 和 Calico 自己的策略**，两者是"与"的关系——任何一条策略拒绝，流量就不通。

### 9.3 示例一：namespace 内默认拒绝所有入站

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: default-deny-ingress
  namespace: demo
spec:
  podSelector: {}          # 选中本 namespace 所有 Pod
  policyTypes:
    - Ingress
```

### 9.4 示例二：只允许 frontend 访问 db

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: allow-frontend-to-db
  namespace: demo
spec:
  podSelector:
    matchLabels:
      role: db
  policyTypes:
    - Ingress
  ingress:
    - from:
        - podSelector:
            matchLabels:
              role: frontend
      ports:
        - protocol: TCP
          port: 5432
```

### 9.5 示例三：放行 DNS（新手最常忘）

一旦你写了 `policyTypes: [Egress]`，DNS 也会被挡住，表现是"服务名解析不了"：

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: allow-dns
  namespace: demo
spec:
  podSelector: {}
  policyTypes:
    - Egress
  egress:
    - to:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: kube-system
      ports:
        - protocol: UDP
          port: 53
        - protocol: TCP
          port: 53
```

> K8s 1.21+ 会自动给 namespace 打上 `kubernetes.io/metadata.name` 标签，可以直接用。

### 9.6 示例四：Calico 全局策略（显式 Deny + order）

```yaml
apiVersion: projectcalico.org/v3
kind: GlobalNetworkPolicy
metadata:
  name: deny-db-from-outside
spec:
  order: 10                       # 越小越先执行
  selector: role == 'db'          # Calico selector 语法
  types:
    - Ingress
  ingress:
    - action: Allow
      source:
        selector: role == 'frontend'
      destination:
        ports: [5432]
    - action: Deny               # 其余一律拒绝（显式写出来更清晰）
```

Calico selector 常用写法：

| 写法 | 含义 |
| --- | --- |
| `all()` | 所有 endpoint |
| `role == 'db'` | label 等于 |
| `role in {'db', 'cache'}` | 集合 |
| `has(role)` | 有这个 label |
| `!has(role)` | 没有这个 label |

### 9.7 示例五：保护节点（HostEndpoint）

给节点的 `eth0` 建一个 HostEndpoint，再用策略限制谁能访问节点的 SSH：

```yaml
apiVersion: projectcalico.org/v3
kind: HostEndpoint
metadata:
  name: node1-eth0
  labels:
    role: kube-node
spec:
  node: node1
  interfaceName: eth0
  expectedIPs:
    - 192.168.66.11
```

```yaml
apiVersion: projectcalico.org/v3
kind: GlobalNetworkPolicy
metadata:
  name: protect-node-ssh
spec:
  selector: role == 'kube-node'
  applyOnForward: true
  types:
    - Ingress
  ingress:
    - action: Allow
      protocol: TCP
      destination:
        ports: [22]
      source:
        nets: [192.168.66.0/24]
    - action: Deny
```

> ⚠️ 玩 HostEndpoint 之前，先确认你对 Calico 的 `failsafe` 端口有概念，否则很容易把自己 SSH 锁在门外。安全做法：先在测试节点上练，或者保证有带外管理（VNC / 云控制台）。

### 9.8 策略是怎么生效的

Felix 监听策略对象的变化，把策略"翻译"成节点上的规则：

- **iptables 模式**：每个 Pod 的 veth 上挂 `cali-tw-<endpoint>`（进 Pod 方向）和 `cali-fw-<endpoint>`（出 Pod 方向）两条链，策略规则就写在这里；
- **eBPF 模式**：策略被编译成 eBPF 程序，挂在网卡上，不再走 iptables。

排查某条策略是否生效：

```bash
# 1. 看策略对象
calicoctl get networkpolicy -A -o wide
calicoctl get globalnetworkpolicy -o wide

# 2. 看 Felix 日志（策略相关）
kubectl logs -n kube-system calico-node-xxxxx -c calico-node | grep -i -E 'policy|felix'

# 3. 在节点上看 iptables 规则
sudo iptables-save | grep -A20 'cali-tw-'

# 4. 直接在 Pod 里测
kubectl exec -it pod-a -- curl -m 3 http://pod-b:80
```

### 9.9 策略常见坑

| 现象 | 原因 |
| --- | --- |
| 写了 Egress 策略后 DNS 挂了 | 忘了放行 53 端口（UDP + TCP） |
| 策略"没生效" | selector 的 label 写错 / namespace 写错 / Pod 没被选中 |
| 默认拒绝后健康检查失败 | kubelet 探针从节点 IP 发起，需要放行节点网段 |
| 策略顺序不符合预期 | Calico 用 `order` 排序，K8s 策略默认 order 较大；显式 Deny 要放在前面 |
| NodePort 访问不通 | 流量在 DNAT 前后经过的链不同，必要时用 `applyOnForward` / 调整策略 |
| 策略只对新建连接生效 | 已有连接不会被立即切断（conntrack），测试时最好新建连接 |

---

## 10. 常用运维命令速查

```bash
# ---------- 节点 / 组件 ----------
kubectl get pods -n kube-system -l k8s-app=calico-node
kubectl get ds -n kube-system calico-node
kubectl logs -n kube-system calico-node-xxxxx -c calico-node
calicoctl node status
calicoctl get nodes -o wide

# ---------- IPAM ----------
calicoctl get ippool -o wide
calicoctl ipam show
calicoctl ipam show --show-blocks
calicoctl ipam check
calicoctl ipam release --ip=192.168.1.5

# ---------- 网络对象 ----------
calicoctl get workloadendpoints -A
calicoctl get networkpolicy -A -o wide
calicoctl get globalnetworkpolicy -o wide
calicoctl get hostendpoint -o wide

# ---------- BGP ----------
calicoctl node status
kubectl exec -n kube-system calico-node-xxxxx -- birdcl show protocols
kubectl exec -n kube-system calico-node-xxxxx -- birdcl show route

# ---------- 节点上观察 ----------
ip route | grep 10.244
ip link | grep -E 'cali|tunl0|vxlan'
sudo iptables-save | grep cali-
sudo tcpdump -i any -n host <PodIP>

# ---------- 配置 ----------
calicoctl get felixconfiguration default -o yaml
calicoctl get bgpconfiguration default -o yaml
```

---

## 11. 故障排查手册

### 11.1 calico-node 没起来（CrashLoopBackOff / 0/1）

```bash
kubectl describe pod -n kube-system calico-node-xxxxx
kubectl logs -n kube-system calico-node-xxxxx -c calico-node --previous
```

常见原因：

| 日志 / 现象 | 原因 | 处理 |
| --- | --- | --- |
| `IPPool CIDR ... does not match` | Pod CIDR 与 kube-controller-manager 不一致 | 改 `CALICO_IPV4POOL_CIDR` 重新 apply |
| `connection refused` / `forbidden` | RBAC 或 apiserver 地址问题 | 检查 ServiceAccount、`KUBERNETES_SERVICE_HOST` |
| `failed to create token` | 镜像 / 证书问题 | 检查节点时间、镜像拉取 |
| 节点 NotReady 且 calico 未起 | 先修 calico-node，Pod 网络依赖它 | 同上 |

### 11.2 同节点 Pod 通，跨节点 Pod 不通

这是最典型的 BGP / 封装问题，按顺序查：

```bash
# 1. BGP 会话是否 Established
calicoctl node status

# 2. 对端节点是否学到路由
ip route | grep 10.244
# 期望看到类似：10.244.2.0/24 via 192.168.66.12 dev eth0/tunl0

# 3. 防火墙是否放行
#    TCP 179（BGP）、IP 协议 4（IPIP）或 UDP 4789（VXLAN）

# 4. 抓包确认包有没有出去
sudo tcpdump -i any -n host <对端PodIP>
```

常见原因：

- 安全组 / firewalld 挡了 179 或 4789；
- 用了 `Never` / 纯 BGP，但节点跨子网且底层路由器不认识 Pod 网段（此时应改用 IPIP/VXLAN，或开 `CrossSubnet`）；
- BGP 会话建立但路由没被接受（`birdcl show route` 看）；
- 节点 hostname 重复 / IP 冲突。

### 11.3 小包通、大包不通（MTU 问题）

现象：`ping` 通，`curl`、`ssh`、`kubectl logs` 卡住。

```bash
# 在 Pod 里测不分片的大包
kubectl exec -it pod-a -- ping -M do -s 1400 -c 2 <pod-b-ip>
kubectl exec -it pod-a -- ping -M do -s 1450 -c 2 <pod-b-ip>   # 可能失败
```

处理：

- 确认 Pod 的 MTU：`kubectl exec -it pod-a -- ip link show eth0`；
- IPIP 应为 1480，VXLAN 应为 1450，低于这个值就查封装 / 底层网络；
- 底层 MTU 不是 1500 的云环境，显式设置 `calico-config` ConfigMap 里的 `veth_mtu`。

### 11.4 Pod 一直 ContainerCreating

```bash
kubectl describe pod <pod>
# 看 Events 里的 CNI 报错，例如：
#   failed to allocate IP: no IP addresses available in range
#   plugin type="calico" failed (add): ...
```

| 报错 | 原因 | 处理 |
| --- | --- | --- |
| `no IP addresses available` | IPPool 用尽 | 扩容 IPPool / 清理泄漏 IP |
| `failed to set up veth` | 节点 CNI 配置 / 二进制缺失 | 重装 calico-node |
| `calico-kube-controllers` 未运行 | IPAM GC 停了 | 修 controllers |

### 11.5 策略导致业务不通

```bash
# 1. 先确认是不是策略问题：临时把策略删掉/放宽再测
kubectl delete networkpolicy <name> -n <ns>
# 或者用 calicoctl 看有没有全局策略
calicoctl get globalnetworkpolicy -o wide

# 2. 观察是否有 DROP
kubectl exec -it <pod> -- curl -v ...
# 节点上：
sudo iptables -L cali-tw-<endpoint> -n -v
```

高频原因：DNS 没放行、探针被挡、`order` 写反、selector 没选中。

### 11.6 重装 Calico 后异常

- 旧的 `/var/lib/calico`、`/var/run/calico` 没清；
- 旧 CRD / IPPool 还在，和新配置冲突；
- `/etc/cni/net.d` 里残留旧的 conflist；
- 节点上残留 `tunl0` / `vxlan.calico` / `cali*` 网卡。

按 6.6 节彻底清理后再装。

### 11.7 Calico 和 kube-proxy 的关系

- Calico **不替代** kube-proxy（除非你启用 eBPF 且开启 kube-proxy replacement）；
- Service 的 ClusterIP / NodePort 转发默认仍由 kube-proxy（iptables / IPVS）完成；
- Calico 负责的是 Pod 之间的网络和策略，以及（可选）通过 BGP 对外通告 Service IP。

---

## 12. 新手最容易踩的误区

1. **"Calico 就是 Overlay"**
   错。Calico 首选纯路由（BGP），IPIP / VXLAN 只是备选。很多云上教程默认开 IPIP，是因为云网络不支持 BGP。

2. **"装了 Calico 就自动有网络策略"**
   错。Calico 提供了策略能力，但**默认全通**，你得自己写策略。而且 K8s 原生 NetworkPolicy 和 Calico 策略都会被 Calico 执行。

3. **"Calico 需要 etcd"**
   老黄历。现在默认 KDD，直接存 apiserver。

4. **"Pod CIDR 随便填"**
   必须和 kube-controller-manager 的 `--cluster-cidr` 一致，否则 IP 分配 / 路由会乱。

5. **"跨节点不通就是 Calico 的锅"**
   先看安全组 / firewalld 的 179、4789、协议 4，再看 BGP 会话和路由。很多时候是基础设施挡了。

6. **"改了 MTU 只改一边就行"**
   MTU 是路径属性，两端和中间设备都要一致，否则大包黑洞。

7. **"卸载就是 `kubectl delete -f`"**
   节点上的 CNI 配置、`/var/lib/calico`、IPAM 数据不清，重装大概率出问题。

8. **"策略写 `Deny` 就万事大吉"**
   Calico 的 `order` 决定先后（越小越先执行）。K8s 原生策略默认 order 是 1000：如果它先 `Allow` 了，你后面 order 更大的 `Deny` 就不再生效。显式 `Deny` 要放在合适的 order 上。

---

## 13. Calico vs Flannel vs Cilium

| 维度 | Flannel | Calico | Cilium |
| --- | --- | --- | --- |
| 定位 | 简单 Overlay | 网络 + 安全 + BGP | eBPF 网络 + 安全 + 可观测 |
| 跨节点方式 | VXLAN / host-gw / UDP 等 | BGP / IPIP / VXLAN | VXLAN / Geneve / native routing |
| 网络策略 | ❌（需配合其他组件） | ✅ K8s + 扩展策略 | ✅ L3/L4 + L7 |
| 路由分发 | ❌ | ✅ BGP | ✅ BGP（可选） |
| 加密 | IPSec / WireGuard 后端 | WireGuard / IPsec | WireGuard / IPsec |
| 数据面 | iptables（内核转发） | iptables / eBPF | eBPF |
| 跨集群 | ❌ | 需自行方案（BGP 对接） | ✅ ClusterMesh |
| 上手难度 | 低 | 中 | 中高 |
| 适合场景 | 小集群、快速验证 | 自建机房、需要策略 | 云原生深度用户、需要 L7 |

> 一句话选型：只想"能通"→ Flannel；要"能通 + 能管"→ Calico；要"能通 + 能管 + 能看 + 高性能"→ Cilium。

---

## 14. 学习路径与参考资料

### 14.1 学习路径

1. 先跑通 kubeadm + Calico（第 6、7 节）；
2. 用 `ip route`、`tcpdump` 亲手验证 IPIP / VXLAN 的封装（第 5、7 节）；
3. 写 3 条 NetworkPolicy（默认拒绝、允许 ingress、允许 DNS），并制造一次"策略挡 DNS"的故障（第 9 节）；
4. 学会看 `calicoctl node status`、`calicoctl ipam show`、Felix 日志（第 10 节）；
5. 再去看 BGP、Route Reflector、eBPF 数据面这些进阶内容。

### 14.2 官方资料

- Calico 文档：<https://docs.tigera.io/calico/latest/>
- Calico 架构：<https://docs.tigera.io/calico/latest/reference/architecture/overview>
- 网络策略：<https://docs.tigera.io/calico/latest/reference/resources/networkpolicy>
- IPPool：<https://docs.tigera.io/calico/latest/reference/resources/ippool>
- System requirements（端口 / 内核）：<https://docs.tigera.io/calico/latest/getting-started/kubernetes/requirements>
- GitHub：<https://github.com/projectcalico/calico>

### 14.3 推荐的"动手"顺序

```text
装好集群 → 两个 Pod 跨节点互通 → 看路由和抓包
   → 切一次封装模式（IPIP → VXLAN）→ 观察 MTU 变化
   → 写策略 → 制造故障 → 排查
   → 装 calicoctl → 玩 IPPool / GlobalNetworkPolicy
```

---

## 15. 自测题

> 先自己回答，再点开看答案。

<details>
<summary>1. Calico 的 CNI 插件是在哪个环节被调用的？</summary>

kubelet 在创建 Pod 时（`SyncPod` 阶段）调用 CNI 插件，读取 `/etc/cni/net.d/` 下的配置（Calico 是 `10-calico.conflist`），由 `calico` / `calico-ipam` 二进制完成 veth 创建和 IP 分配。
</details>

<details>
<summary>2. Calico 默认用不用 etcd？</summary>

不用。默认 KDD（Kubernetes DataStore），直接读写 kube-apiserver 的 CRD。etcd 模式仍支持，但新集群一般不用。
</details>

<details>
<summary>3. IPIP 和 VXLAN 的 MTU 分别是多少（底层 1500）？</summary>

IPIP 1480（20 字节开销），VXLAN 1450（约 50 字节开销）。
</details>

<details>
<summary>4. 为什么"同节点通、跨节点不通"要先看 BGP？</summary>

因为跨节点依赖路由：每个节点通过 BGP（BIRD）把 Pod 网段通告出去。BGP 会话没建立 / 被防火墙挡了，对端就没有路由，包发不出去。
</details>

<details>
<summary>5. NetworkPolicy 默认是允许还是拒绝？</summary>

Pod 没被任何策略选中时是全通；一旦被选中，该方向默认拒绝，只放行策略里 Allow 的流量。所以正确姿势是先写默认拒绝，再加白名单。
</details>

<details>
<summary>6. 写了 Egress 策略后 DNS 挂了，为什么？</summary>

Egress 默认拒绝后，访问 kube-dns（UDP/TCP 53）的流量也被挡了。需要额外写一条允许去 kube-system 的 53 端口的策略。
</details>

<details>
<summary>7. `order` 字段是干什么的？</summary>

Calico 策略的执行顺序，值越小越先执行。显式 `Deny` 要放在合适的 order，否则可能被前面的 Allow 放行。
</details>

<details>
<summary>8. Calico 能替代 kube-proxy 吗？</summary>

默认不能。Service 的转发仍由 kube-proxy 负责；Calico 的 eBPF 数据面在开启 kube-proxy replacement 后才能接管部分能力。
</details>

<details>
<summary>9. 为什么 Pod CIDR 必须和 kube-controller-manager 一致？</summary>

kube-controller-manager 按 `--cluster-cidr` 给节点分配 PodCIDR，Calico 的 IPPool 若不一致，会出现 IP 落在他处、路由不通、IPAM 冲突等问题。
</details>

<details>
<summary>10. 卸载 Calico 后重装失败，通常忘了清理什么？</summary>

`/etc/cni/net.d/10-calico.conflist`、`/etc/cni/net.d/calico-kubeconfig`、`/var/lib/calico`、`/var/run/calico`、残留的 `tunl0` / `vxlan.calico` / `cali*` 网卡，以及旧 CRD / IPPool。
</details>

---

## 16. 术语表

| 术语 | 解释 |
| --- | --- |
| **CNI** | Container Network Interface，K8s 的网络插件规范 |
| **Overlay** | 在底层网络之上再封装一层虚拟网络（IPIP、VXLAN） |
| **Underlay** | 底层物理 / 虚拟网络（节点之间真实的 IP 网络） |
| **BGP** | 边界网关协议，用来在节点间交换路由 |
| **AS** | 自治系统号，BGP 里的"域"标识，Calico 默认 64512 |
| **veth pair** | 一对虚拟网卡，一端在 Pod，一端在宿主机 |
| **IPAM** | IP 地址管理，负责分配 / 回收 Pod IP |
| **IPPool** | Calico 的 IP 池，定义可用网段和封装模式 |
| **Block** | IPPool 的分配单元，默认 /26 |
| **Felix** | Calico 节点代理，负责把配置落到内核 |
| **BIRD** | BGP 软件，calico-node 内置 |
| **Typha** | 可选的缓存组件，减轻大规模集群的 apiserver 压力 |
| **KDD** | Kubernetes DataStore，用 apiserver 当 Calico 的数据存储 |
| **HostEndpoint** | 代表节点网卡的 Calico 资源，用于节点级策略 |
| **GlobalNetworkPolicy** | 集群级 Calico 策略 |
| **MTU** | 最大传输单元，封装会降低它，算错会"大包不通" |
| **conntrack** | 连接跟踪，策略对已有连接通常不立即生效 |

---

> 最后：Calico 看着复杂，但主线只有三条——**"IP 从哪来（IPAM）"、"包怎么过去（BGP/IPIP/VXLAN）"、"谁能访问谁（Policy）"**。把这三条线在实验里各跑一遍，比看十篇文章都管用。
