# DNS-01 的“指路牌”链路：谁把 Let's Encrypt 领到那条 TXT

> 这篇只做一件事：把本集群里和 ACME DNS-01 验证有关的 DNS 配置串起来，标清楚哪些是快照直接证据、哪些是根据配置的推断、哪些还没采集。
> 涉及文件：[`../yaml/configmap-acmedns-coredns.yaml`](../yaml/configmap-acmedns-coredns.yaml)、[`../yaml/configmap-acmedns.yaml`](../yaml/configmap-acmedns.yaml)、[`../yaml/service-acmedns.yaml`](../yaml/service-acmedns.yaml)、[`../yaml/service-acmedns-coredns.yaml`](../yaml/service-acmedns-coredns.yaml)、[`../yaml/ingressrouteudp-acmedns.yaml`](../yaml/ingressrouteudp-acmedns.yaml)、[`../yaml/clusterissuer-letsencrypt.yaml`](../yaml/clusterissuer-letsencrypt.yaml)。

## 1. 先把“写”和“查”分开

DNS-01 有两条独立的动作，很多人会混成一条：

| 动作 | 谁发起 | 目标 | 走什么协议 | 本集群证据 |
| --- | --- | --- | --- | --- |
| **写 TXT** | cert-manager 的 acmeDNS solver | acme-dns 的 HTTP API | `POST http://acmedns.cert-manager.svc.cluster.local/update` | ClusterIssuer `solvers[].dns01.acmeDNS.host` |
| **查 TXT** | ① cert-manager 自检；② Let's Encrypt 验证器 | 公网 DNS（最终到 acme-dns） | DNS 53/UDP（+TCP） | Corefile 的 NS/TXT 模板、Traefik UDP 路由 |

写 TXT 走的是**集群内 HTTP**；查 TXT 走的是**公网 DNS**。两条都通，续期才会成功；只通一条，就会一直失败。

## 2. Corefile 原文（带注释）

来源：`cert-manager/acmedns-coredns` ConfigMap。`[证据]`

```coredns
dv.shopee.io:53 {
    errors
    health { lameduck 5s }
    ready
    prometheus 0.0.0.0:9153

    # ① 任何 *.dv.shopee.io 的 NS 查询，都回答“权威服务器是这条 NLB”
    template IN NS . {
        match "^(.+\.)?dv\.shopee\.io\.?$"
        answer "{{ .Name }} 30 IN NS a2un3e1e.nlb.sgw.shopeemobile.com."
        fallthrough
    }

    # ② 同理，SOA 也指向 NLB（给解析器一个“我是权威”的信号）
    template IN SOA . {
        match "^(.+\.)?dv\.shopee\.io\.?$"
        answer "{{ .Name }} 30 IN SOA a2un3e1e.nlb.sgw.shopeemobile.com. hostmaster.shopee.io. 1 7200 900 1209600 86400"
        fallthrough
    }

    # ③ 所有 _acme-challenge.*.dv.shopee.io 的 TXT 查询，
    #    都返回同一个 CNAME：5b5cad94-....auth.dv.shopee.io
    template IN TXT . {
        match "^_acme-challenge\.(.+\.)?dv\.shopee\.io\.?$"
        answer "{{ .Name }} 30 IN CNAME 5b5cad94-a317-4747-bf7f-10ff05c23466.auth.dv.shopee.io."
        fallthrough
    }

    # ④ 其余查询全部转给 acmedns（ClusterIP 192.168.170.105:53）
    forward . 192.168.170.105 {
        force_tcp
    }

    cache 30
    loop
    reload
    loadbalance
}
```

### 2.1 这条 Corefile 到底在做什么

- 它不是普通的“业务域名 DNS”：没有 A 记录模板，`records = []`（acme-dns 侧）。从这份 Corefile 看，它只服务 ACME 这一段 `[推断]`。
- 它用 `template` 插件伪造了三类回答：NS、SOA、TXT(CNAME)。
- 对 `auth.dv.shopee.io`（以及它的子域）的 TXT 查询，不命中 ③，会走到 ④，被转发给 acme-dns；acme-dns 才是真正存 TXT 的地方。
- `force_tcp`：转发到 acmedns 时强制 TCP。acmedns 的 Service 同时开了 UDP/TCP 53，Pod 监听 5353，端口映射上这条能通 `[证据]`；实际连通性 `[待验证]`。

## 3. 一次 TXT 查询的完整路径

```text
Let's Encrypt 验证器（或 cert-manager 自检）
  │
  │ 查询 _acme-challenge.1.ui.crdb.dv.shopee.io TXT
  ▼
公网父域 dv.shopee.io 的委派
  │  ⚠ 具体是“整域委派”还是“只委派 auth 子域 + 父域 CNAME”，
  │    本次没有采集公网 DNS 记录 [待验证]
  ▼
a2un3e1e.nlb.sgw.shopeemobile.com（NLB）
  │  [推断] NLB 后端是 Traefik 的 :53 入口
  ▼
Traefik entryPoint "dns"
  │  IngressRouteUDP cert-manager/acmedns → Service acmedns-coredns:53  [证据]
  ▼
acmedns-coredns Pod（2 副本）
  │
  ├─ 第一次查询：命中 ③ → 返回 CNAME 5b5cad94-....auth.dv.shopee.io
  │
  └─ 解析器跟随 CNAME，第二次查询 5b5cad94-....auth.dv.shopee.io TXT
        │ 不命中 ③（名字不以 _acme-challenge 开头）
        ▼
     forward . 192.168.170.105:53（force_tcp）  [证据]
        ▼
     Service acmedns（ClusterIP 192.168.170.105）:53 → Pod:5353  [证据]
        ▼
     acme-dns 从 PostgreSQL 读出该 subdomain 的 TXT，返回
```

关键点：**CNAME 的目标仍然在 `dv.shopee.io` 这个 zone 内**，所以不需要再委派一次；同一个 acmedns-coredns 先给 CNAME，再把对目标的 TXT 查询转发给 acme-dns。

## 4. 三个配置的“死耦合”

这套设计能成立，依赖三处严格对齐：

| # | 配置 | 位置 | 必须满足 |
| --- | --- | --- | --- |
| 1 | CNAME 的目标 UUID | `acmedns-coredns` Corefile ③ | 必须等于 acme-dns 注册信息里的 `fulldomain` |
| 2 | `acmedns.json` 的 `subdomain` | Secret `cert-manager/acme-dns`（**未读取**） | 必须对应同一个 UUID；username/password 必须能通过 `/update` 认证 |
| 3 | `cnameStrategy: Follow` | ClusterIssuer `solvers[].dns01.cnameStrategy` | 必须为 `Follow`；否则 cert-manager 自检不会跟随 CNAME，直接判定“没有 TXT” |

任意一处漂移，**所有**证书都会失败，而且错误信息通常只是“DNS 里找不到预期的 TXT”，不会直接告诉你“CNAME 指错了”。

> `[原理]` 如果没有 `cnameStrategy: Follow`，cert-manager 的自检会在 `_acme-challenge.<domain>` 上直接查 TXT。由于该名字只有 CNAME、没有 TXT，自检会失败；即使 Let's Encrypt 自己能跟随 CNAME，cert-manager 也不会去 `Accept` challenge。

## 5. 为什么“所有挑战共用一个 UUID”很危险

Corefile ③ 的 `match` 覆盖**所有** `_acme-challenge.*.dv.shopee.io`，但答案永远是同一个 UUID。这意味着：

- 7 张证、所有域名，共用 acme-dns 里**同一条 TXT 记录**；
- acme-dns 的 `/update` 是**覆盖写**（一个 subdomain 一条 TXT）；
- 只要两个 challenge 同时处于“已写入、等验证”的窗口，后写的就会覆盖先写的；
- cert-manager 的 `--max-concurrent-challenges=2` 允许 2 个 challenge 同时进行，正好踩中这个窗口。

`[推断]` 这不是“每次都失败”，而是“串行时能过、并发时互相踩”。历史上这些证续过很多次（`revision` 6~17），说明大部分时候是串行的；但一旦失败进入重试，重试与下一张证的续期重叠，就会互相放大。

> 同一条风险也适用于单张证里的 `apex + wildcard`：`coder.dv.shopee.io` 和 `*.coder.dv.shopee.io` 的 challenge 名都是 `_acme-challenge.coder.dv.shopee.io`，TXT 值不同，但槽位只有一个。`[待验证]`：需要看 Challenge 对象是串行还是并行处理。

## 6. 还没采集的关键一环：公网父域

从集群内只能看到“acmedns-coredns 自称权威、NS 指向 NLB”。但 Let's Encrypt 是从**公网**开始解析的，它看到的是父域（`dv.shopee.io` 或 `auth.dv.shopee.io`）的委派记录。本次没有采集：

- `dv.shopee.io` 的 NS 到底是谁；
- `auth.dv.shopee.io` 是否单独委派给 `a2un3e1e.nlb.sgw.shopeemobile.com`；
- `_acme-challenge.*` 在父域是 CNAME 还是别的；
- `8.8.8.8` / `1.1.1.1` 实际能不能解析到 TXT。

没有这组记录，就无法判断“公网这一跳”是通的还是断的。采集命令见 [`commands.md`](commands.md) 第 4 组。

## 7. 一句话总结

> **acme-dns 负责“写纸条”，Corefile 负责“立指路牌”，Traefik/NLB 负责“把查纸条的人送到指路牌前”，`cnameStrategy: Follow` 负责“让 cert-manager 自己也跟着指路牌走”。四者缺一，续期就断。**
