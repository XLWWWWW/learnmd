# kube-proxy iptables 模式：从小白到能看懂规则

> **写给谁**：知道 Pod、Service、`kubectl`，但没系统学过 iptables 的人。
> **本集群现状**：cls-94kdwxfj 目前是 **IPVS 模式**（`mode: ipvs`、`scheduler: sh`）。本文讲的是“如果换成 iptables，会长什么样”。
> **规则说明**：文中的 `iptables-save` 都是**示意**。链名里的 `KUBE-SVC-XXXX` 是占位符，实际是一串哈希；个别规则会随 kube-proxy 版本、内核、nft/legacy 后端略有差异。**思路和链路是一致的。**

---

## 0. 先读这一页

### 0.1 这些例子怎么读

- `#` 开头是注释；`\` 是换行续行，不是命令的一部分；
- `-A` = 往链尾追加一条规则；
- `-d` = destination（目标 IP）；`-s` = source（源 IP）；
- `-p` = protocol（tcp/udp）；
- `-m` = 加载一个“匹配模块”（match），比如 `-m tcp`、`-m comment`、`-m statistic`；
- `-j` = jump / target：跳到另一个链，或者执行 DNAT、REJECT 等动作；
- `KUBE-SVC-XXXX`、`KUBE-SEP-AAAA` 是 kube-proxy 生成的**哈希链名**，每台机器上同一个 Service 相同，但不同 Service 不同——**不要背具体名字**；
- 规则里的 `--comment` 通常写着 `namespace/service:port`，这是找规则的最好线索。

### 0.2 十分钟 iptables 基础

#### 表（table）和链（chain）

iptables 把规则按“表”和“链”组织。kube-proxy 主要用 **`nat` 表**（地址转换），另外用 **`filter` 表**做转发/丢弃。

先认识包的 5 个关键时刻（不同表都有这些钩子）：

| 时刻（链） | 什么时候经过 | 通俗理解 |
| --- | --- | --- |
| `PREROUTING` | 包刚进网卡，**路由之前** | 门口安检，还能改目的地 |
| `INPUT` | 确认是发给本机的包 | 送到前台 |
| `FORWARD` | 不是给本机、要转发的包 | 中转站 |
| `OUTPUT` | 本机进程发出的包 | 从公司寄出的快递 |
| `POSTROUTING` | 包即将离开网卡，**路由之后** | 出门前最后改一次寄件人 |

kube-proxy 的挂载点（简化，注意分表）：

```text
nat 表：
  PREROUTING  ─► KUBE-SERVICES
  OUTPUT      ─► KUBE-SERVICES
  POSTROUTING ─► KUBE-POSTROUTING

filter 表：
  FORWARD     ─► KUBE-FORWARD
  INPUT       ─► KUBE-FIREWALL
```

#### 一条规则 = 匹配 + 动作

```text
-A KUBE-SERVICES  -d 192.168.12.34/32  -p tcp  --dport 8080  -j KUBE-SVC-AAAA
   └ 加到哪个链     └ 目标 IP          └ 协议  └ 目标端口   └ 匹配后干什么
```

- 匹配条件全中，才执行 `-j` 后面的动作；
- 不中，就继续看下一条；
- 走到链尾还没中，就返回上一级（`RETURN` 的默认行为）。

#### DNAT / SNAT / MASQUERADE

| 名词 | 改什么 | 在本项目里的用途 |
| --- | --- | --- |
| **DNAT** | 改**目标**地址 | `VIP:port` → `PodIP:port`，Service 的核心 |
| **SNAT** | 改**源**地址 | 让回包能回到发起者 |
| **MASQUERADE** | 一种自动选源地址的 SNAT | `POSTROUTING` 里对打了 mark 的包做 |

类比：

- DNAT = 把快递面单上的“收件地址”从“公司总机”改成“某个工位”；
- SNAT = 把“寄件人”改成公司前台，回信先到前台再转给你。

#### conntrack：只改第一包

DNAT/SNAT 不是每个包都重新算。内核用 **conntrack** 记录“这条连接被改成了什么”：

```text
第 1 个包（SYN）→ 命中 DNAT → 记录到 conntrack → 转到 Pod
后续包          → 直接按 conntrack 的记录转发
回包            → 按 conntrack 反向改回来
```

所以 `iptables` 里的概率规则，**效果上是“每条新连接选一次后端”**，不是每个包都重新选。

#### mark：给包打个标签

`-j MARK --set-xmark 0x4000/0x4000` 是给包打一个“标记位”，后面的规则可以用 `-m mark` 再匹配它。kube-proxy 用它来标记“这个包需要 SNAT”。

`0x4000/0x4000` 读作：**值 0x4000，掩码 0x4000**。掩码表示“只关心这一位”。

#### 常见符号速查

| 写法 | 读法 | 作用 |
| --- | --- | --- |
| `-m statistic --mode random --probability 0.333` | 按概率匹配 | 负载均衡 |
| `-m addrtype --dst-type LOCAL` | 目标是本机地址 | NodePort 入口 |
| `-m recent --rcheck --seconds 10800` | 查“最近连接表” | 会话保持 |
| `-m comment --comment "..."` | 只是注释 | 方便人看 |
| `-j RETURN` | 返回上一级链 | 不再往下匹配 |
| `-j REJECT --reject-with icmp-port-unreachable` | 拒绝 | 客户端看到 refused |
| `-j DNAT --to-destination IP:port` | 改目的地址 | Service 转发 |

### 0.3 一个包在节点里的旅程

```text
Pod 发出包
  → veth 进入宿主机
  → PREROUTING（nat）──► KUBE-SERVICES ──► KUBE-SVC ──► KUBE-SEP ──► DNAT
  → 路由（此时目标已经是 PodIP）
  → 同节点：veth 到目标 Pod；跨节点：节点路由/隧道
  → 回包按 conntrack 反向转换
```

节点自己的进程（kubelet、NodeLocal、kube-proxy）访问 ClusterIP 时，包从 `OUTPUT` 开始，也会经过 `KUBE-SERVICES`。

---

## 1. 换成 iptables 后，集群里会少什么、多什么

| 检查 | IPVS（当前） | iptables |
| --- | --- | --- |
| `ip addr show kube-ipvs0` | 有 | **没有** |
| `ip addr \| grep <ClusterIP>` | 能看到 | **看不到** |
| `/proc/net/ip_vs` / `ipvsadm -Ln` | 有表 | **空** |
| `iptables-save -t nat` | 少量辅助规则 | **大量 KUBE-*** |
| `ping <ClusterIP>` | 可能通（本机回 ICMP） | 通常**不通** |
| 无 Endpoints | 丢包 → **超时** | `REJECT` → **connection refused** |
| 选后端 | `rr` / `sh` / `lc` | 只有**随机概率** |

一句话：**VIP 从“网卡上的地址”变成了“nat 表里的规则”。**

---

## 2. 规则链全景

```text
nat 表：
PREROUTING ─┐
OUTPUT ─────┴─► KUBE-SERVICES ─┬─► KUBE-SVC-xxxx ─► KUBE-SEP-a/b/c ─► DNAT
                               └─► KUBE-NODEPORTS（NodePort）
KUBE-SEP-* ─► KUBE-MARK-MASQ ─► KUBE-POSTROUTING ─► MASQUERADE
KUBE-MARK-DROP（打 0x8000）

filter 表：
FORWARD ─► KUBE-FORWARD
INPUT   ─► KUBE-FIREWALL（丢弃 0x8000）
```

| 链 | 表 | 作用 |
| --- | --- | --- |
| `KUBE-SERVICES` | nat | 总入口：按 `-d VIP --dport port` 匹配 |
| `KUBE-SVC-xxxx` | nat | 某个 Service 的**某个端口**的“选后端”链 |
| `KUBE-SEP-xxxx` | nat | 某个后端（该端口的一个 endpoint）：打 mark + DNAT |
| `KUBE-NODEPORTS` | nat | NodePort 的端口匹配 |
| `KUBE-MARK-MASQ` | nat | 给需要 SNAT 的包打 `0x4000` |
| `KUBE-POSTROUTING` | nat | 对 `0x4000` 的包做 MASQUERADE |
| `KUBE-MARK-DROP` | nat | 给要丢弃的包打 `0x8000` |
| `KUBE-FW-xxxx` | nat | LoadBalancer 的源地址范围（有则生成） |
| `KUBE-FIREWALL` | filter | 丢弃打了 `0x8000` 的包 |
| `KUBE-FORWARD` | filter | 转发链的 conntrack / mark 规则 |

> **为什么一条 Service 会有多个 `KUBE-SVC`？** 因为它是**按端口**建的。`kube-dns` 有 53/UDP、53/TCP、9153/TCP 三个端口，就有三个 `KUBE-SVC-*`。

---

## 3. 最简单的例子：1 个后端的 Service

### 3.1 场景

```text
Service: demo.default
  ClusterIP: 192.168.12.34
  port: 8080 → targetPort: 8080
  selector: app=demo
后端（只有 1 个）:
  Pod 10.104.1.11:8080
```

### 3.2 规则（只有 5 条）

```bash
# 1) 总入口：目标是 VIP、端口是 8080 → 进入这个 Service 的链
-A KUBE-SERVICES -d 192.168.12.34/32 -p tcp \
   -m comment --comment "default/demo:http cluster IP" \
   -m tcp --dport 8080 -j KUBE-SVC-AAAA

# 2) 只有 1 个后端：直接跳到这个后端
-A KUBE-SVC-AAAA -m comment --comment "default/demo:http" -j KUBE-SEP-BBBB

# 3) 如果源地址正好是后端自己（hairpin），打个 mark
-A KUBE-SEP-BBBB -s 10.104.1.11/32 -p tcp \
   -m comment --comment "default/demo:http" \
   -m tcp --dport 8080 -j KUBE-MARK-MASQ

# 4) 真正改目的地址
-A KUBE-SEP-BBBB -p tcp \
   -m comment --comment "default/demo:http" \
   -m tcp -j DNAT --to-destination 10.104.1.11:8080

# 5) 打 mark 的公共链
-A KUBE-MARK-MASQ -j MARK --set-xmark 0x4000/0x4000
```

### 3.3 逐条读

| 行 | 怎么读 | 作用 |
| --- | --- | --- |
| 1 | 目标 `192.168.12.34`、TCP 8080 → 跳 `KUBE-SVC-AAAA` | 找到 Service |
| 2 | 无条件跳 `KUBE-SEP-BBBB` | 只有 1 个后端，不用选 |
| 3 | 源地址是 `10.104.1.11` 且 TCP 8080 → 打 mark | 处理“自己访问自己” |
| 4 | TCP → DNAT 到 `10.104.1.11:8080` | 真正转发 |
| 5 | 设置 `0x4000` 标记 | 给 `POSTROUTING` 做 SNAT 用 |

### 3.4 一个包怎么走

```text
1. Pod A（10.104.2.9）发出：目标 192.168.12.34:8080
2. 进入节点 PREROUTING（nat）
3. KUBE-SERVICES 命中第 1 条 → 跳 KUBE-SVC-AAAA
4. KUBE-SVC-AAAA 第 2 条无条件 → 跳 KUBE-SEP-BBBB
5. KUBE-SEP-BBBB 第 3 条：源是 10.104.2.9，不是 10.104.1.11 → 不匹配
6. KUBE-SEP-BBBB 第 4 条：DNAT → 目标变成 10.104.1.11:8080
7. 路由：目标 Pod 在本节点 → veth；在别的节点 → 节点路由/隧道
8. 回包：conntrack 把“来自 10.104.1.11:8080”还原成“来自 192.168.12.34:8080”
```

### 3.5 如果后端在别的节点

DNAT 发生在**路由之前**，所以：

```text
DNAT 后目标 = 10.104.1.11（在节点 B）
  → 节点 A 查路由：10.104.1.0/24 在节点 B 后面
  → 转发到节点 B（underlay 路由或 overlay 隧道）
  → 节点 B 的 veth → Pod
```

iptables 不关心后端在哪，它只负责改地址；跨节点转发是 CNI/路由的事。

### 3.6 为什么 1 个后端还要 `KUBE-SVC` 链？

为了**结构统一**：

- 0 个后端：可以在 `KUBE-SERVICES` 里直接 `REJECT`；
- 1 个后端：`KUBE-SVC` 无条件跳；
- N 个后端：`KUBE-SVC` 里放概率规则。

这样 kube-proxy 的代码只需要“往 `KUBE-SVC` 里写不同数量的规则”，不用为 1 个/多个后端写两套逻辑。

---

## 4. 多个后端：概率规则

### 4.1 3 个后端

```text
10.104.1.11:8080
10.104.1.12:8080
10.104.1.13:8080
```

```bash
-A KUBE-SVC-AAAA -m statistic --mode random --probability 0.33333333349 -j KUBE-SEP-B1
-A KUBE-SVC-AAAA -m statistic --mode random --probability 0.50000000000 -j KUBE-SEP-B2
-A KUBE-SVC-AAAA -j KUBE-SEP-B3
```

### 4.2 为什么是 1/3、1/2、1

iptables 没有“轮询”这种调度算法，只能用**条件概率**模拟均匀：

| 情况 | 第 1 条 | 第 2 条 | 第 3 条 | 最终 |
| --- | --- | --- | --- | --- |
| 1/3 的包 | 命中 | — | — | B1 |
| 1/3 的包 | 不中 | 在剩下的 2/3 里命中 1/2 | — | B2 |
| 1/3 的包 | 不中 | 不中 | 无条件 | B3 |

所以三个后端各 1/3。N 个后端就是：

```text
1/N, 1/(N-1), 1/(N-2), …, 1/2, 1
```

**加/删后端时，kube-proxy 会重算这些概率。**

### 4.3 为什么数字是 0.33333333349

这是浮点数格式化后的近似值，就是 1/3。`0.5` 就是 1/2。不要被尾数吓到。

### 4.4 真实例子：kube-dns（5 个后端）

```text
Service: kube-dns（192.168.0.11:53/TCP）
后端:
  10.104.41.223:53
  10.104.74.170:53
  10.193.24.237:53
  10.193.181.174:53
  10.212.142.101:53
```

```bash
-A KUBE-SERVICES -d 192.168.0.11/32 -p tcp \
   -m comment --comment "kube-system/kube-dns:dns-tcp cluster IP" \
   -m tcp --dport 53 -j KUBE-SVC-XXXX

-A KUBE-SVC-XXXX -m statistic --mode random --probability 0.20000000000 -j KUBE-SEP-A
-A KUBE-SVC-XXXX -m statistic --mode random --probability 0.25000000000 -j KUBE-SEP-B
-A KUBE-SVC-XXXX -m statistic --mode random --probability 0.33333333333 -j KUBE-SEP-C
-A KUBE-SVC-XXXX -m statistic --mode random --probability 0.50000000000 -j KUBE-SEP-D
-A KUBE-SVC-XXXX -j KUBE-SEP-E
```

> 注意：UDP 53、TCP 53、TCP 9153 是**三个不同的 `KUBE-SVC`**；上面只是 TCP 53 这一条。

### 4.5 概率是“每包”还是“每连接”？

规则本身是“每包”匹配，但因为 **conntrack**：

- 一条新连接的**第一个包**做概率选择；
- 后续包和回包都按 conntrack 的记录走，**不会**重新选后端。

所以效果上是“每条连接选一次”。这也意味着：长连接会一直落在同一个后端，短连接才会分散。

---

## 5. 四种流量怎么走

### 5.1 Pod → ClusterIP

```text
Pod（10.104.2.9）→ 192.168.12.34:8080
  → 节点 PREROUTING
  → KUBE-SERVICES → KUBE-SVC → KUBE-SEP
  → DNAT → 10.104.1.11:8080
  → 路由到 veth / 跨节点
```

这是最常见的情况，也是本文大部分例子的场景。

### 5.2 节点 → ClusterIP

```text
NodeLocal / kubelet / 其他 hostNetwork 进程
  → 本机 OUTPUT（nat）
  → KUBE-SERVICES → KUBE-SVC → KUBE-SEP → DNAT
```

**为什么 `OUTPUT` 也要挂 `KUBE-SERVICES`？** 因为节点上的进程访问 ClusterIP 时，包不是“从网卡进来”的，而是本机产生的，只经过 `OUTPUT`。

### 5.3 集群外 → NodePort

```bash
# 总入口的最后一条：目标是“本机地址”才进 NodePort 链
-A KUBE-SERVICES -m comment --comment "kubernetes service nodeports; NOTE: this must be the last rule in this chain" \
   -m addrtype --dst-type LOCAL -j KUBE-NODEPORTS

# 匹配具体 NodePort
-A KUBE-NODEPORTS -p tcp -m comment --comment "default/demo:http" \
   -m tcp --dport 30080 -j KUBE-SVC-AAAA
```

```text
外部客户端 → 节点 IP:30080
  → PREROUTING
  → KUBE-SERVICES：`--dst-type LOCAL` 命中（目标是本机地址）
  → KUBE-NODEPORTS：匹配 30080
  → KUBE-SVC → KUBE-SEP → DNAT 到 Pod
```

`--dst-type LOCAL` 的意思是：**目标地址是本机地址**（节点 IP、`127.0.0.1` 等）。这样 NodePort 只在“发给本机”的包上生效。

### 5.4 hairpin：Pod 访问自己的 Service

```text
Pod A（10.104.1.11）访问的 Service，后端正好是 Pod A 自己
  → DNAT 目标 = 10.104.1.11:8080
```

问题：回包可能不经过节点，导致“去程走了节点、回程直接回 Pod”的非对称路径，conntrack 对不上。

解决：

```bash
-A KUBE-SEP-BBBB -s 10.104.1.11/32 ... -j KUBE-MARK-MASQ
-A KUBE-POSTROUTING -m mark --mark 0x4000/0x4000 -j MASQUERADE
```

源地址等于后端时，打 mark → `POSTROUTING` 做 SNAT → 回包也经过节点。

### 5.5 `externalTrafficPolicy`

| 策略 | 行为 |
| --- | --- |
| `Cluster` | 所有节点都能转发到任意后端；外部流量做 SNAT，后端看到的是节点 IP |
| `Local` | 只用**本节点**的后端；不做 SNAT，保留客户端源 IP；没有本地后端的节点会拒绝/丢弃 |

`Local` 下，`KUBE-SVC` 里只会出现本节点的 `KUBE-SEP`。这也是“为什么某些节点访问 NodePort 正常、另一些节点不正常”的常见原因。

---

## 6. 更多规则例子

### 6.1 没有后端：`REJECT`

```bash
-A KUBE-SERVICES -d 192.168.0.99/32 -p tcp \
   -m comment --comment "default/empty:http has no endpoints" \
   -m tcp --dport 80 -j REJECT --reject-with icmp-port-unreachable
```

- 客户端：`curl` 很快报 **connection refused**；
- 对比 IPVS：VS 无 real server → 丢包 → **超时**。

### 6.2 Headless Service：没有规则

`clusterIP: None` 的 Service：

- 没有 VIP；
- `KUBE-SERVICES` 里**没有**它的规则；
- DNS 直接返回每个 Ready Pod 的 IP；
- 客户端连 Pod IP，不经过 kube-proxy。

所以“Headless 的 Service 没有 iptables 规则”是正常的。

### 6.3 `externalIPs`

```bash
-A KUBE-SERVICES -d 1.2.3.4/32 -p tcp --dport 80 -j KUBE-SVC-YYYY
```

任何节点收到“目标 1.2.3.4:80”的包，都会按规则 DNAT。前提是网络能把 `1.2.3.4` 的流量送到节点（路由/ARP/云网络配置）。

### 6.4 LoadBalancer 与 `KUBE-FW`

```bash
-A KUBE-SERVICES -d <LB_IP>/32 -p tcp --dport 80 -j KUBE-FW-YYYY
-A KUBE-FW-YYYY -m comment --comment "default/demo:http" -j KUBE-SVC-YYYY
```

`KUBE-FW-*` 用于 `loadBalancerSourceRanges`：只允许指定源网段访问，其他源直接丢弃。

### 6.5 `sessionAffinity: ClientIP`

用 `recent` 模块做“源 IP 粘住”：

```bash
# 先查：这个源 IP 最近 3 小时是否被分到过 SEP-A
-A KUBE-SVC-XXXX -m recent --name KUBE-SEP-A --rcheck --seconds 10800 --reap -j KUBE-SEP-A

# 第一次访问：记录源 IP
-A KUBE-SEP-A -m recent --name KUBE-SEP-A --set -j DNAT --to-destination 10.104.1.11:8080
```

- `--seconds 10800`：默认 3 小时；
- `--reap`：清理过期记录；
- 这是 iptables 模式的粘性，和 IPVS 的 `-p` / `sh` 不是一回事。

### 6.6 `KUBE-MARK-DROP`

```bash
-A KUBE-MARK-DROP -j MARK --set-xmark 0x8000/0x8000
-A KUBE-FIREWALL -m mark --mark 0x8000/0x8000 -j DROP
```

某些版本对“无后端的 NodePort”用 `KUBE-MARK-DROP`；ClusterIP 通常是 `REJECT`。以实际版本为准。

---

## 7. kube-proxy 怎么生成这些规则

```text
watch Service / EndpointSlice / Node
        │
        ▼
计算：每个 Service 端口的 VIP → 哪些 Ready 后端
        │
        ▼
生成 iptables 规则文本
        │
        ▼
iptables-restore --noflush（批量提交）
        │
        ▼
内核执行；数据包不经过 kube-proxy 进程
```

- 同步周期：本集群 `iptables.syncPeriod: 30s`、`minSyncPeriod: 0s`；
- 规则里的 `--comment` 带 `namespace/service:port`；
- `KUBE-SVC-*` / `KUBE-SEP-*` 的哈希由 Service 端口名/后端地址生成，**不要硬编码**。

---

## 8. 怎么查看和排障（带例子）

### 8.1 看当前模式

```bash
kubectl -n kube-system get cm kube-proxy -o yaml | grep -E '^\s*mode:'
kubectl -n kube-system logs ds/kube-proxy | grep -i 'Proxier'
ip addr show kube-ipvs0 2>/dev/null || echo "no kube-ipvs0 → likely iptables"
```

### 8.2 找某个 Service 的规则

```bash
iptables-save -t nat > /tmp/nat.txt

# 用注释找（推荐）
grep -n 'kube-dns' /tmp/nat.txt

# 找到 KUBE-SVC 名字后看整条链
grep -A8 'KUBE-SVC-XXXX' /tmp/nat.txt
```

### 8.3 看每条规则命中了多少包

```bash
iptables -t nat -L KUBE-SERVICES -n -v --line-numbers
iptables -t nat -L KUBE-SVC-XXXX -n -v
```

- `pkts` / `bytes`：命中计数；
- `-Z` 可以清零（`iptables -t nat -Z KUBE-SVC-XXXX`），方便观察一段时间的分布。

### 8.4 看连接

```bash
conntrack -L | grep 192.168.0.11
```

能看到“原始目标 VIP → DNAT 后的 PodIP”。

### 8.5 统计规则数量

```bash
iptables-save -t nat | wc -l
iptables-save -t nat | grep -c '^-A KUBE-SVC-'
iptables-save -t nat | grep -c '^-A KUBE-SEP-'
```

### 8.6 nft 后端

```bash
iptables --version          # legacy 还是 nf_tables
nft list ruleset | grep -A5 KUBE
```

Ubuntu 24.04 等系统默认可能是 nft 兼容层；`iptables-save` 通常仍可用。

---

## 9. 规模与性能：为什么大集群用 IPVS

一个 Service 端口（N 个后端）大约需要：

```text
1 条 KUBE-SERVICES 匹配
+ N 条 KUBE-SVC 概率
+ 2N 条 KUBE-SEP（mark + DNAT）
+ 少量全局链
≈ 3N + 4 条规则
```

本集群约 180 个 Service，假设平均 5 个后端：

```text
180 × (15 + 4) ≈ 3400 条规则
```

- **同步**：`iptables-restore` 是 O(规则数)，规则多时 sync 变慢；
- **匹配**：包进入 `KUBE-SERVICES` 后逐条匹配，再进 `KUBE-SVC` 逐条匹配；
- **IPVS**：哈希查找，规则同步压力小，支持更多调度算法。

所以：**小/中型集群 iptables 够用；几千 Service、上万 Endpoint 时 IPVS 更合适。**

---

## 10. 和 IPVS 的逐项对照

| 想看的 | IPVS 模式 | iptables 模式 |
| --- | --- | --- |
| VIP 在哪 | `kube-ipvs0` | 不在任何网卡 |
| 转发表 | `ipvsadm -Ln` / `/proc/net/ip_vs` | `iptables-save -t nat` |
| 选后端 | `rr` / `sh` / `lc` … | `statistic` 概率 |
| 会话保持 | `-p` / `sh` | `recent` |
| 无后端 | 丢包（超时） | `REJECT`（refused） |
| 规则可读性 | 只有 IP | 带 `namespace/service:port` 注释 |
| 计数 | `ActiveConn` | `iptables -L -v` 的 pkts/bytes |
| 规模 | O(1) 查找 | O(n) 匹配 |
| `ping VIP` | 可能通 | 通常不通 |

---

## 11. 在测试集群切换到 iptables（可选实验）

> **不要在 prod 直接做**；切换会导致短暂的 Service 转发中断，且两种模式的残留规则需要确认清理。

```bash
# 1) 看当前模式
kubectl -n kube-system get cm kube-proxy -o yaml | grep -E '^\s*mode:'

# 2) 改 ConfigMap
kubectl -n kube-system edit cm kube-proxy
#    把 mode: ipvs 改成 mode: iptables（ipvs 段可以保留）

# 3) 重启 kube-proxy
kubectl -n kube-system rollout restart ds/kube-proxy
kubectl -n kube-system rollout status ds/kube-proxy

# 4) 验证
ip addr show kube-ipvs0 2>/dev/null || echo "no kube-ipvs0"
iptables-save -t nat | grep -c '^-A KUBE-SVC-'
iptables -t nat -L KUBE-SERVICES -n -v | head

# 5) 回滚
kubectl -n kube-system edit cm kube-proxy   # 改回 mode: ipvs
kubectl -n kube-system rollout restart ds/kube-proxy
```

切换后注意：

- `ipvs.scheduler: sh` 在 iptables 模式下**不生效**，流量变成按连接随机；
- 如果业务依赖源 IP 粘性，要显式加 `sessionAffinity: ClientIP`；
- 两种模式切换可能残留规则；确认 `ipvsadm -Ln` / `iptables-save` 的状态；
- 切换期间 DNS（NodeLocal → `.11:53`）会短暂受影响，先在测试集群验证。

---

## 12. 常见误解

| 误解 | 事实 |
| --- | --- |
| 「iptables 模式没有负载均衡」 | 有，只是用 `statistic` 概率 |
| 「iptables 模式不需要 conntrack」 | 需要；DNAT 回程依赖 conntrack |
| 「`ping VIP` 不通说明 Service 坏了」 | iptables 模式本来就不通；要测端口 |
| 「规则越多越慢」 | 匹配是线性的，规则多确实会变慢 |
| 「`iptables-save` 的注释只是给人看的」 | 它也是定位 Service 的最好线索 |

---

## 13. 最小验证清单（换到 iptables 后）

- [ ] `ip addr show kube-ipvs0` 不存在；
- [ ] `ipvsadm -Ln` / `/proc/net/ip_vs` 为空；
- [ ] `iptables-save -t nat | grep KUBE-SVC` 有规则；
- [ ] `iptables-save -t nat | grep 'kube-dns'` 能看到 `.11:53`；
- [ ] `curl telnet://192.168.0.11:53` 通；
- [ ] `kubectl get endpoints kube-dns` 有 5 个后端；
- [ ] `ping 192.168.0.11` 不通（正常）；
- [ ] 删除一个后端 Pod 后，`KUBE-SVC` 的概率规则数量变化；
- [ ] `conntrack -L | grep 192.168.0.11` 能看到 DNAT 连接。

---

## 14. 术语表

| 术语 | 一句话 |
| --- | --- |
| VIP / ClusterIP | Service 的虚拟 IP |
| DNAT | 改目标地址 |
| SNAT | 改源地址 |
| MASQUERADE | 自动选源地址的 SNAT |
| conntrack | 连接跟踪；只对首包做 NAT |
| chain（链） | 一组规则的集合 |
| table（表） | 按功能分的规则集合；kube-proxy 用 nat |
| mark | 给包打的标记位 |
| `KUBE-SERVICES` | 所有 Service 的总入口 |
| `KUBE-SVC-*` | 某个 Service 端口的选后端链 |
| `KUBE-SEP-*` | 某个后端的 mark + DNAT |
| `KUBE-NODEPORTS` | NodePort 的端口匹配 |
| hairpin | Pod 访问“后端是自己”的 Service |
| NodePort | 每个节点上开的端口 |
| `externalTrafficPolicy` | NodePort/LB 流量只给本节点后端（Local）还是全部（Cluster） |

---

## 15. 自测题

1. 为什么 `ping <ClusterIP>` 在 iptables 模式通常不通？
2. `KUBE-SVC` 里 3 个后端的概率为什么是 `1/3、1/2、1`？
3. `KUBE-SEP` 里为什么有一条 `-s <PodIP>` 的 mark 规则？
4. 没有 Endpoints 时，iptables 和 IPVS 分别是什么表现？
5. `--dst-type LOCAL` 是干什么的？
6. 为什么 iptables 模式不需要 `kube-ipvs0`？
7. `0x4000/0x4000` 是什么意思？
8. 怎么在 `iptables-save` 里快速找到某个 Service 的规则？

<details>
<summary>答案要点</summary>

1. ICMP 没有端口，没有匹配的 DNAT 规则；包按普通路由走，VIP 又不是本机地址，所以没人回。
2. 条件概率：第一条 1/3；没中的 2/3 里第二条 1/2（实际 1/3）；最后一条无条件接住剩下的 1/3。
3. 处理 hairpin：源地址就是后端自己时，打 mark 让 `POSTROUTING` 做 SNAT，保证回包经过节点。
4. iptables：`REJECT` → connection refused；IPVS：VS 无 RS → 丢包 → 超时。
5. 匹配“目标是本机地址”的包，用来把 NodePort 流量导入 `KUBE-NODEPORTS`。
6. iptables 在路由前就 DNAT，VIP 不需要是本机地址；IPVS 需要 VIP 是本地地址才能被 LOCAL_IN 钩子接住。
7. 值 `0x4000`、掩码 `0x4000`：只设置/匹配这一位，表示“这个包需要 SNAT”。
8. 用 `--comment` 里的 `namespace/service:port`：`iptables-save -t nat | grep 'kube-dns'`，再按 `KUBE-SVC-*` 看整条链。

</details>
