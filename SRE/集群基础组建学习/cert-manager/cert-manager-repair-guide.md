# cert-manager 修复指南：从只读检查到单域名 canary

> **适用现场**：SG10 `cls-94kdwxfj`，`cert-manager` + `acme-dns` + 独立 CoreDNS + Traefik UDP + PostgreSQL。
> **数据基础**：2026-11-29 的 HTML 快照 + 2026-12-06 的补充核对（`auth` NS 已存在、`<subdomain>.auth...` 是动态记录、公网只有 `_acme-challenge.dv.shopee.io`）。
> **原则**：先只读、再一次只改一条记录、只观察一张证书；不确认 target 不写 DNS，不确认 auth 路径不碰 Corefile。
> **标记约定**：
>
> - **[证据]**：快照 / `dig` / `kubectl` 能直接确认；
> - **[原理]**：ACME / DNS / cert-manager 的通用机制；
> - **[推断]**：配置能支撑，但没有直接观测；
> - **[待验证]**：需要补证据，不能当成结论。

---

## 目录

- [0. 一页结论](#0-一页结论)
- [1. 先建立模型](#1-先建立模型)
- [2. 当前证据与未知](#2-当前证据与未知)
- [3. 修复原则](#3-修复原则)
- [4. Phase 0：只读基线](#4-phase-0只读基线)
- [5. Phase 1：验证 target 和 auth 路径](#5-phase-1验证-target-和-auth-路径)
- [6. Phase 2：单域名 canary（mvn）](#6-phase-2单域名-canarymvn)
- [7. Phase 3：观察 cert-manager](#7-phase-3观察-cert-manager)
- [8. Phase 4：逐张放量](#8-phase-4逐张放量)
- [9. Phase 5：恢复并发与监控](#9-phase-5恢复并发与监控)
- [10. 失败分支与决策树](#10-失败分支与决策树)
- [11. 回滚](#11-回滚)
- [12. 不要做的事](#12-不要做的事)
- [13. 验收清单](#13-验收清单)
- [14. 附录：证据、未知与术语](#14-附录证据未知与术语)

---

## 0. 一页结论

### 0.1 现在最可能的问题

```text
Certificate(reposilite) 要 mvn.dv.shopee.io
  → Order / Challenge 已创建
  → controller 很可能已经把 TXT 写进 acme-dns/PostgreSQL（presented=true）
  → 但公网 _acme-challenge.mvn.dv.shopee.io 是 NXDOMAIN
  → 自检查不到 TXT → Challenge pending
  → 不会 Accept → LE 不会验证 → 不会签发 → Secret 不更新
```

**第一断点**：公网父域里缺 `_acme-challenge.mvn.dv.shopee.io` 这条 CNAME。**[证据 + 推断]**

### 0.2 最小影响面的验证

给 `mvn` 补一条 CNAME：

```text
_acme-challenge.mvn.dv.shopee.io  CNAME  <fulldomain>
```

它只影响这一个名字，不影响 `_acme-challenge.dv.shopee.io`，也不影响其他域名。**[原理]**

但要注意：

- `<fulldomain>` 必须从 `Secret/cert-manager/acme-dns` 的 `acmedns.json` 里取，不能猜；
- 如果所有域名共用一个 acme-dns subdomain，验证 `mvn` 时可能覆盖其他域名的 TXT；
- 补 CNAME 只解决第一跳，仍需 auth NS / NLB / acme-dns / DB 都通。

### 0.3 推荐顺序

```text
只读取证
  → 读 acmedns.json 拿 fulldomain
  → 读 Challenge.spec.key
  → dig @NLB TXT <fulldomain> +norecurse，和 key 对比   ← 第一步验证
  → 公网 dig CNAME/TXT
  → 给 mvn 补一条 CNAME（低 TTL）
  → 只观察 reposilite
  → 成功后再逐张补其他域名
```

### 0.4 第一步验证：直接问 NLB 的 TXT

**不要先改公网 CNAME。** 先直接问 NLB：

```bash
# 1) 从 Challenge 拿当前应写的值
EXPECTED=$(kubectl -n reposilite get challenge <challenge-name> \
  -o jsonpath='{.spec.key}')

# 2) 直接问 auth 区的权威服务器（NLB）
GOT=$(dig +short TXT <FULLDOMAIN> \
  @61u68o70.nlb.sgw.shopeemobile.com +norecurse | tr -d '"')

# 3) 对比
printf 'expected=%s\ngot=%s\n' "$EXPECTED" "$GOT"
[ "$EXPECTED" = "$GOT" ] && echo MATCH || echo MISMATCH
```

这一步**绕过了公网 `_acme-challenge` CNAME**，直接验证：

```text
auth NS → NLB → Traefik → CoreDNS → acme-dns → PostgreSQL
```

以及 controller 有没有把当前 Challenge 的 TXT 写进去。

判读：

| 结果 | 含义 | 下一步 |
| --- | --- | --- |
| **MATCH** | 写链路、auth/NLB、DB 都通 | 缺的只是公网 CNAME，去补 |
| TXT 存在但 != key | 陈旧 TXT、被别的域名覆盖、subdomain 写错 | 查 Challenge、DB、共享槽位 |
| NXDOMAIN | TXT 没写/没注册/target 错 | 查 `Present`、`acmedns.json`、DB |
| SERVFAIL / 超时 | NLB 路径不通 | 查 NLB 后端、Traefik、CoreDNS |

> `Challenge.spec.key` 是敏感值，别贴到工单/公开渠道；在终端里对比即可。

**这个结果决定你下一步做什么：**

```text
MATCH        → 补 _acme-challenge.mvn... CNAME
MISMATCH     → 先别补 CNAME，先查写链路/target
NXDOMAIN     → 先别补 CNAME，先查 DB/Secret
超时/SERVFAIL → 先别补 CNAME，先查 NLB 路径
```

---

## 1. 先建立模型

### 1.1 五层链路

```text
① Certificate.spec.dnsNames
      mvn.dv.shopee.io

② 公网 CNAME
      _acme-challenge.mvn.dv.shopee.io
        CNAME <fulldomain>

③ auth zone 的 NS
      auth.dv.shopee.io
        NS 61u68o70.nlb...

④ NLB 的 53/UDP
      61u68o70...:53
        → Traefik dns entryPoint :5353/UDP
        → acmedns-coredns:53

⑤ acme-dns / PostgreSQL
      <fulldomain> TXT "<Challenge.spec.key>"
```

### 1.2 每层谁负责

| 层 | 谁 | 做什么 | 失败表现 |
| --- | --- | --- | --- |
| ① 声明 | 用户 / Helm | 声明 `dnsNames` | 证书不覆盖该域名 |
| ② CNAME | DNS 团队 | 把 challenge 名指到 `<fulldomain>` | 公网 NXDOMAIN |
| ③ NS | DNS 团队 | 把 `auth` zone 委派给 NLB | 公网 SERVFAIL/超时 |
| ④ NLB / Traefik / CoreDNS | 平台/网络 | 把 53/UDP 转进集群 | 有 CNAME 也查不到 |
| ⑤ acme-dns / DB | controller + 运维 | 存/回答 TXT | NXDOMAIN/旧值/401 |
| 验证 | controller + LE | 自检 + CA 验证 | Challenge pending/invalid |

### 1.3 三种记录不要混

| 名字 | 类型 | 作用 |
| --- | --- | --- |
| `_acme-challenge.mvn.dv.shopee.io` | **CNAME** | 把验证查询转交给 acme-dns |
| `auth.dv.shopee.io` | **NS** | 把整个 `auth` zone 委派给 NLB |
| `61u68o70.nlb...` | **A/AAAA** | NLB 的地址 |

`<subdomain>.auth.dv.shopee.io` 是 **acme-dns 动态回答**的记录，不是父域的静态记录。

---

## 2. 当前证据与未知

### 2.1 已确认

| 事实 | 来源 |
| --- | --- |
| 7 张 Certificate 全部 `Ready=False / Expired`、`Issuing=True / Renewing` | HTML / YAML |
| 7 个 Order pending，81 个历史 valid | HTML |
| 10 个 Challenge，只有 2 个有 status，都是 `pending` + `not yet propagated` | HTML |
| `--max-concurrent-challenges=2`，两个槽位被占 | Deployment |
| 公网 `_acme-challenge.*` 在 8.8.8.8/1.1.1.1 全部 NXDOMAIN | 2026-11-29 `dig` |
| `auth.dv.shopee.io NS` 实际是 `61u68o70.nlb...` | `dig` |
| `61u68o70...` A 是 `147.136.146.156` | `dig` |
| 公网只有 `_acme-challenge.dv.shopee.io`，没有 `_acme-challenge.mvn...` | 2026-12-06 核对 |
| webhook / cainjector 1/1，`caBundle` 有效 | HTML |

### 2.2 仍然未知

| 未知 | 影响 | 怎么补 |
| --- | --- | --- |
| `acmedns.json` 里 `mvn` 的 `subdomain` / `fulldomain` | CNAME target 是否正确 | 读 Secret（脱敏） |
| PostgreSQL 里是否有对应 TXT | 写链路是否成功 | 只读 SQL |
| NLB 后端是否指向当前 Traefik | 有 CNAME 也可能查不到 | NLB 控制台 / `dig @NLB` |
| 公网 TCP/53 是否开放 | 部分解析器失败 | `dig +tcp` |
| 当前现场是否仍与 2026-11-29 一致 | 结论可能过时 | 重新只读采集 |

### 2.3 容易误解的两件事

**① `_acme-challenge.dv.shopee.io` 不覆盖子域。**

```text
_acme-challenge.dv.shopee.io        → 对应 dv.shopee.io
_acme-challenge.mvn.dv.shopee.io    → 对应 mvn.dv.shopee.io
```

它们是不同名字；DNS 不会自动继承。

**② `auth` NS 存在，不代表 `<subdomain>.auth...` 是静态记录。**

```text
auth.dv.shopee.io NS 61u68o70...    ← 静态委派
5b5cad94-....auth.dv.shopee.io TXT  ← acme-dns 动态回答
```

在父域记录列表里找不到 `<subdomain>.auth...` 是正常的；要用 `dig @61u68o70` 去问。

---

## 3. 修复原则

| 原则 | 原因 |
| --- | --- |
| **先只读，再写** | 现场状态是排障证据 |
| **一次只改一条 DNS 记录** | 出问题能定位 |
| **只观察一张证书** | 避免全量重签、限流、单槽位冲突 |
| **target 从 Secret 取，不猜** | CNAME 指向错误等于白改 |
| **低 TTL（30–60s）** | 方便回滚和快速验证 |
| **不删 Certificate / Secret / PVC** | 会丢现场/服务/数据 |
| **不在 DNS 未通时 force renew** | 烧 LE 失败限额 |
| **共享 subdomain 要特别小心** | 验证一个域名可能覆盖另一个的 TXT |
| **保留回滚材料** | 记录原值、时间、命令输出 |

---

## 4. Phase 0：只读基线

> 目标：确认“现在到底是什么状态”，不改任何东西。

### 4.1 Certificate / CR / Order / Challenge

```bash
kubectl get certificate -A -o wide
kubectl get certificaterequest,order,challenge -A -o wide
```

期望/判读：

| 看到 | 含义 |
| --- | --- |
| `Ready=False / Expired` | 当前证书已过期 |
| `Issuing=True / Renewing` | controller 正在尝试续期 |
| `revision` 不涨 | 没有新证书写入 Secret |
| Order `pending` | 还在等 Challenge |
| Challenge `pending` + `not yet propagated` | 卡在自检 |
| Challenge `invalid` + `incorrect TXT` | LE 验证失败或 TXT 被覆盖 |

单张证书：

```bash
kubectl -n reposilite get certificate reposilite -o yaml
kubectl -n reposilite get certificaterequest,order,challenge -o wide
kubectl -n reposilite get challenge <name> -o yaml
```

重点字段：

```text
Certificate.spec.dnsNames
Certificate.status.renewalTime / notAfter / revision / failedIssuanceAttempts
Challenge.spec.dnsName / type / key
Challenge.status.state / presented / processing / reason
```

### 4.2 controller 日志

```bash
kubectl -n cert-manager logs deploy/cert-manager --since=2h \
  | grep -Ei "acme|dns|challenge|propagat|error|timeout|rate"
```

重点字符串：

- `Waiting for DNS-01 challenge propagation`
- `expected TXT record`
- `incorrect TXT record`
- `failed to update acme-dns`
- `dial udp 8.8.8.8:53: i/o timeout`
- `rateLimited`

### 4.3 公网 DNS 基线

```bash
# CNAME 是否存在
dig +short CNAME _acme-challenge.mvn.dv.shopee.io @8.8.8.8
dig +short CNAME _acme-challenge.mvn.dv.shopee.io @1.1.1.1

# TXT 是否能查到
dig +short TXT _acme-challenge.mvn.dv.shopee.io @8.8.8.8

# 看断在哪一层
dig +trace _acme-challenge.mvn.dv.shopee.io

# auth 委派
dig +short NS auth.dv.shopee.io @8.8.8.8
dig +short A 61u68o70.nlb.sgw.shopeemobile.com @8.8.8.8
```

判读：

| 结果 | 含义 |
| --- | --- |
| CNAME 空/NXDOMAIN | 父域没有这条记录（当前） |
| CNAME 有，但 TXT NXDOMAIN | target 不对，或 auth/DB 没有 |
| CNAME 有，TXT 有 | 第一跳和 auth 路径至少通 |
| `dig +trace` 停在父域 | CNAME 没配 |
| `dig +trace` 停在 auth NS | NLB/CoreDNS 问题 |
| NLB A 无记录 | NS 指向的名字失效 |

### 4.4 记录现场

```bash
kubectl get certificate -A -o yaml > /tmp/certificates.before.yaml
kubectl get certificaterequest,order,challenge -A -o yaml > /tmp/process.before.yaml
kubectl -n cert-manager logs deploy/cert-manager --since=2h > /tmp/controller.before.log
```

不要只截图；保留 YAML/日志。

---

## 5. Phase 1：验证 target 和 auth 路径

> 目标：在改 DNS 之前，先确认“要指向哪里”和“指过去能不能通”。
>
> **第一步不是改公网 CNAME，而是 0.4 的“直接问 NLB”对比。** 这一步通过，才说明写链路和 auth 路径是好的。

### 5.1 从 `acmedns.json` 取 `fulldomain`

```bash
kubectl -n cert-manager get secret acme-dns \
  -o jsonpath='{.data.acmedns\.json}' \
  | base64 -d \
  | jq 'with_entries(.value |= del(.password))'
```

期望结构：

```json
{
  "mvn.dv.shopee.io": {
    "username": "...",
    "fulldomain": "5b5cad94-....auth.dv.shopee.io",
    "subdomain": "5b5cad94-...",
    "allowfrom": ["..."]
  }
}
```

记下：

```text
FULLDOMAIN = <mvn 对应的 fulldomain>
SUBDOMAIN  = <mvn 对应的 subdomain>
```

**不要用 Corefile 里的 UUID 直接当 target**；它只是候选。以 Secret 为准。

### 5.2 对账三处

```text
acmedns.json 的 fulldomain
  = Corefile/公网 CNAME 的目标
  = PostgreSQL 里的注册记录
```

如果三者不一致：

- CNAME 指向 A，Secret 写到 B → 写了也查不到；
- 先修 Secret/DB 或 Corefile，不要急着加 CNAME。

### 5.3 直接问 NLB，并和 `Challenge.spec.key` 对比

```bash
# auth 委派
dig +short NS auth.dv.shopee.io @8.8.8.8

# NLB 地址
dig +short A 61u68o70.nlb.sgw.shopeemobile.com @8.8.8.8

# 当前 Challenge 期望的 TXT
EXPECTED=$(kubectl -n reposilite get challenge <challenge-name> \
  -o jsonpath='{.spec.key}')

# 直接问 NLB 的 TXT
GOT=$(dig +short TXT <FULLDOMAIN> \
  @61u68o70.nlb.sgw.shopeemobile.com +norecurse | tr -d '"')

printf 'expected=%s\ngot=%s\n' "$EXPECTED" "$GOT"
[ "$EXPECTED" = "$GOT" ] && echo MATCH || echo MISMATCH
```

判读：

| 结果 | 含义 | 下一步 |
| --- | --- | --- |
| **MATCH** | 写链路、auth/NLB、DB 都通 | 只缺公网 CNAME，进入 Phase 2 |
| TXT 存在但 != key | 陈旧 TXT、被覆盖、subdomain 写错 | 查 Challenge/DB/共享槽位 |
| NXDOMAIN | subdomain 没注册，或 TXT 没写 | 查 Secret/DB/写链路 |
| SERVFAIL | auth 区/权威配置问题 | 查 NLB 后端/CoreDNS |
| 超时 | 网络/安全组/NLB 后端 | 换网络验证，查 NLB |

> 注意：本机直连 53 超时，可能是本机/公司网络限制；最好从另一台公网机器再试。  
> `Challenge.spec.key` 是敏感值，别贴到工单/公开渠道。

### 5.4 验证公网基线

```bash
dig +trace _acme-challenge.mvn.dv.shopee.io
```

如果最后停在父域权威并返回 NXDOMAIN，说明记录缺失；如果停在 `auth` NS 后失败，说明 NLB/CoreDNS 段有问题。

### 5.5 Phase 1 决策

```text
FULLDOMAIN 不确定            → 先别加 CNAME，先读 Secret/DB
NLB 返回 MATCH               → 写链路/auth 通，进入 Phase 2
NLB 返回 MISMATCH            → 先查写链路/共享槽位/target，别加 CNAME
NLB 返回 NXDOMAIN            → 先查 DB/Secret/Present，别加 CNAME
NLB 超时/SERVFAIL            → 先修 NLB/Traefik/CoreDNS
```

---

## 6. Phase 2：单域名 canary（mvn）

> 目标：只改一条 CNAME，只验证 `reposilite` 一张证书。

### 6.1 选 `mvn` 的理由

- 它是一张单域名证书（只有一个 Challenge）；
- `reposilite` 有真实后端（2 Ready Endpoints），验证成功可直接观察；
- 只改 `_acme-challenge.mvn...`，不影响其他域名。

### 6.2 加记录

在 `dv.shopee.io` 或 `shopee.io` 的权威 zone 里加：

```text
_acme-challenge.mvn.dv.shopee.io  CNAME  <FULLDOMAIN>
```

要求：

- TTL 30–60 秒（方便回滚）；
- 不要动 `_acme-challenge.dv.shopee.io`；
- 不要动 `auth.dv.shopee.io NS`；
- 不要动其他 `_acme-challenge.*`；
- 如果已有同名记录，先记录原值，再改。

### 6.3 等传播并验证

```bash
# 权威 / 公共递归都查
dig +short CNAME _acme-challenge.mvn.dv.shopee.io @8.8.8.8
dig +short CNAME _acme-challenge.mvn.dv.shopee.io @1.1.1.1

# TXT
dig +short TXT _acme-challenge.mvn.dv.shopee.io @8.8.8.8

# 跟随 CNAME
dig +trace _acme-challenge.mvn.dv.shopee.io
```

期望：

```text
CNAME → <FULLDOMAIN>
TXT   → "<Challenge.spec.key>"
```

如果 CNAME 有了但 TXT 没有：

- 回 Phase 1，查 auth/NLB/DB；
- 不要继续加其他域名。

### 6.4 影响范围

| 层面 | 影响 |
| --- | --- |
| DNS | 只影响 `_acme-challenge.mvn...` 这一条 |
| 其他域名 | 不影响 `_acme-challenge.dv...`、`coder`、`tj` 等 |
| cert-manager | 只影响 `reposilite` 这张证的下一次自检 |
| acme-dns | **如果 subdomain 共享，验证 `mvn` 可能覆盖其他域名的 TXT** |

最后一条是唯一需要特别确认的：如果 `acmedns.json` 里所有域名都用同一个 `subdomain`，那 acme-dns 只有一个 TXT 槽位；验证 `mvn` 时可能覆盖别人。  
如果每个域名有独立 subdomain，就没有这个跨域名影响。

---

## 7. Phase 3：观察 cert-manager

> 目标：只盯 `reposilite`，看它是否从 pending 走到 valid。

### 7.1 观察对象

```bash
kubectl -n reposilite get challenge -w
kubectl -n reposilite get order -w
kubectl -n reposilite get certificate reposilite -o jsonpath='{.status.conditions}{"\n"}'
kubectl -n reposilite get certificate reposilite -o jsonpath='{.status.revision}{"\n"}'
```

### 7.2 期望状态变化

```text
Challenge:
  pending → processing → valid

Order:
  pending → ready → processing → valid

CertificateRequest:
  Ready=False/Pending → Ready=True

Certificate:
  Issuing=True → Ready=True
  revision++（16 → 17）

Secret:
  tls.crt 的 notAfter 更新
```

### 7.3 如果原来的 Challenge 一直不动

现有 `reposilite` Challenge 可能从 2026-11-16 就 pending；补了 CNAME 后，controller 不一定会立刻重试。

可选操作（维护窗口）：

```bash
# 先保存现场
kubectl -n reposilite get challenge <name> -o yaml > /tmp/challenge.before.yaml
kubectl -n reposilite get order <name> -o yaml > /tmp/order.before.yaml

# 触发一次续期（如果装了 cmctl）
cmctl renew reposilite -n reposilite

# 或者：删掉卡住的 Challenge/Order，让 controller 重建
# 注意：这会丢该对象的 status，但不会删 Certificate/Secret
```

不要删 Certificate，不要删 `reposilite-tls`。

### 7.4 如果失败

| 现象 | 含义 | 下一步 |
| --- | --- | --- |
| `pending` + `not yet propagated` | 自检还是查不到 | 回 Phase 2，查公网 TXT/CNAME |
| `invalid` + `incorrect TXT` | TXT 值不对/被覆盖 | 查 target、UUID、共享 subdomain |
| `invalid` + `NXDOMAIN` | 验证器查不到 | 查公网 DNS/NLB |
| `rateLimited` | LE 限流 | 停止重试，等窗口/换 staging |
| Order 一直 pending | 并发槽位被占 | 看两个 active Challenge；必要时清理 |
| Certificate Ready 但入口旧证书 | Secret/Ingress/Traefik | 查 Secret 日期、Ingress `secretName` |

---

## 8. Phase 4：逐张放量

> 前提：`reposilite` 已成功，`revision` 增长，入口证书更新。

### 8.1 顺序建议

1. `reposilite`（已完成 canary）
2. `tooljet` / `n8n` / `ui-crdb`（单域名）
3. `mattermost` / `proxy` / `coder`（wildcard，最后）

每张之间留观察窗口，不要一次全加。

### 8.2 每张的检查

```text
dnsNames 有哪些？
  → 每个名字一条 _acme-challenge.<name> CNAME
  → wildcard 去掉 *.（*.coder... → _acme-challenge.coder...）
  → base + wildcard 同名的，需要两条 TXT（acme-dns 单槽位可能冲突）
```

### 8.3 wildcard 的特别注意

- `*.coder.dv.shopee.io` 查询名是 `_acme-challenge.coder.dv.shopee.io`；
- `coder.dv.shopee.io` 和 `*.coder...` 都用同一个查询名；
- 如果 acme-dns 只有一个 subdomain，两个 TXT 会互相覆盖；
- 解决方向：每个域名独立 subdomain、串行验证、或换 DNS provider。

### 8.4 共享 subdomain 的检查

```bash
kubectl -n cert-manager get secret acme-dns \
  -o jsonpath='{.data.acmedns\.json}' | base64 -d \
  | jq -r 'to_entries[] | "\(.key)\t\(.value.subdomain)"'
```

如果多个域名同一 subdomain：

- 验证一个域名时可能覆盖另一个；
- 不要并发批量签；
- 最好拆成独立 subdomain。

---

## 9. Phase 5：恢复并发与监控

### 9.1 并发

- 修复期间建议 `--max-concurrent-challenges=1`；
- 稳定后再评估是否恢复 2；
- 如果所有域名共享一个 subdomain，建议长期保持 1，或拆独立 subdomain。

### 9.2 监控

| 指标 | 用途 |
| --- | --- |
| `certmanager_certificate_expiration_timestamp_seconds` | 到期时间 |
| `certmanager_certificate_ready_status` | 是否 Ready |
| `certmanager_certificate_renewal_timestamp_seconds` | 计划续期 |
| `certmanager_certificate_revision` | 是否在涨 |
| `certmanager_http_acme_client_request_count` | ACME 请求/错误 |

建议告警：

- 剩余 < 21 天 P2；
- 剩余 < 7 天 P1；
- 已过期 / `Ready` 非 True 1 小时 P0；
- Challenge pending > 1 小时 P1；
- `failedIssuanceAttempts` 持续增长 P2。

### 9.3 公网合成探测

建议加一个从公网发起的 DNS 检查：

```text
_Acme-challenge.<domain> CNAME 是否存在
auth.dv.shopee.io NS 是否指向预期 NLB
```

这样下次父域记录漂移能提前发现。

### 9.4 清理

- 保留本次的 YAML / 日志 / DNS 变更记录；
- 不要急着删历史 CR/Order/Challenge；
- 确认无引用后再清理临时对象。

---

## 10. 失败分支与决策树

```mermaid
flowchart TD
    A["Challenge pending"] --> B{"公网 CNAME 存在?"}
    B -->|"否"| C["补 _acme-challenge.<domain> CNAME"]
    B -->|"是"| D{"公网 TXT 存在且匹配?"}
    D -->|"否"| E{"auth NS / NLB 通?"}
    E -->|"否"| F["修 NLB / Traefik / CoreDNS"]
    E -->|"是"| G["查 acmedns.json / DB / target"]
    D -->|"是"| H{"Challenge 变 valid?"}
    H -->|"是"| I["签发 / Secret / Ingress"]
    H -->|"否"| J["查 controller 日志 / 旧 Challenge / 并发槽位"]
```

| 现象 | 最可能层 | 动作 |
| --- | --- | --- |
| CNAME NXDOMAIN | ② 父域 | 加 CNAME（从 Secret 取 target） |
| CNAME 有，TXT NXDOMAIN | ③/④/⑤ | `dig @auth`、查 NLB/CoreDNS/DB |
| TXT 有但值不对 | ⑤ 共享槽位/UUID | 对账 acmedns.json/DB，串行 |
| `not yet propagated` | 自检读链路 | 公网 `dig`，TTL/缓存 |
| `incorrect TXT` | 值/覆盖 | target/UUID/并发 |
| `rateLimited` | LE | 停，等窗口/换 staging |
| webhook 报错 | 准入 | 查 webhook/cainjector/caBundle |
| Secret 不更新 | 签发/写 Secret | 查 CR/Order、controller 日志 |
| 入口旧证书 | Secret/Ingress/Traefik | 查 Secret 日期、`tls.secretName` |

---

## 11. 回滚

| 改了什么 | 怎么回滚 |
| --- | --- |
| 加了一条 CNAME | 删除该 CNAME，等待 TTL |
| 改了 CNAME target | 恢复原 target |
| 改了 Corefile | 恢复原 ConfigMap，等 reload |
| 改了 NLB 后端 | 恢复原 target group |
| 删了 Challenge/Order | controller 会重建；无需手工恢复 |
| 改了并发 | 改回原值 |

**不要用回滚来“恢复”已经过期的证书**；过期证书不是有效回滚目标。

---

## 12. 不要做的事

| 不要 | 原因 |
| --- | --- |
| 只改 Corefile，不改公网 CNAME | 公网查询到不了 CoreDNS |
| 加 `_acme-challenge.dv...` 就以为覆盖子域 | 名字不同，不继承 |
| 用 `*.dv` 覆盖 `_acme-challenge.mvn...` | DNS wildcard 只匹配一层 |
| 在 DNS 没通时 force renew 全部 | 烧 LE 限额 |
| 一次补 7 张证的记录 | 单槽位/并发/限流风险 |
| 删 Certificate / Secret / PVC | 丢现场/服务/数据 |
| 把 `presented=true` 当成“公网可查” | 只是 controller 视角 |
| 在共享 subdomain 上并发验证 | 互相覆盖 TXT |
| 把 staging 证书用于生产 | 客户端不信任 |

---

## 13. 验收清单

### 13.1 单张证书

```text
[ ] _acme-challenge.<dnsName> CNAME 存在且指向正确 fulldomain
[ ] 公网 TXT 能查到，且等于 Challenge.spec.key
[ ] Challenge state=valid
[ ] Order state=valid
[ ] CertificateRequest Ready=True
[ ] Certificate Ready=True
[ ] revision 增长
[ ] Secret tls.crt notAfter 更新
[ ] 入口实际证书更新（openssl s_client）
```

### 13.2 集群

```text
[ ] 7 张 Certificate 全部 Ready=True
[ ] 7 个 pending Order 清零
[ ] Challenge 没有长期 pending
[ ] renewalTime / notAfter 合理
[ ] 告警能发现未就绪/临期/持续 pending
[ ] 没有两个 controller 同时写同一验证目标
```

---

## 14. 附录：证据、未知与术语

### 14.1 证据与推断

| 结论 | 类型 |
| --- | --- |
| `_acme-challenge` 是 CNAME | [原理] |
| `auth` 是 NS 委派 | [原理] |
| `<subdomain>.auth...` 是动态记录 | [原理] |
| 当前公网 `_acme-challenge.mvn...` NXDOMAIN | [证据] |
| `auth NS` 指向 `61u68o70` | [证据] |
| `presented=true` 不代表公网可查 | [证据 + 原理] |
| 写链路可能成功 | [推断] |
| `a2un3e1e` 是次要漂移 | [推断] |
| NLB 后端是否指向当前集群 | [待验证] |
| `acmedns.json` / DB 的 subdomain | [待验证] |

### 14.2 当前不确定点

- `acmedns.json` 没读；
- PostgreSQL 没查；
- NLB 控制台没看；
- 2026-11-29 快照之后的现场可能变化；
- 自建 controller 是否改了上游行为，未确认。

### 14.3 术语

| 术语 | 一句话 |
| --- | --- |
| CNAME | 别名，把查询转交给另一个名字 |
| NS | 把 zone 委派给另一台 DNS |
| TXT | 放验证值的记录 |
| `fulldomain` | acme-dns 的完整记录名 |
| `subdomain` | acme-dns 的柜子编号 |
| `renewalTime` | 计划续期时间，不是重试时间 |
| `revision` | 成功签发版本号 |
| `presented` | controller 认为记录已呈现 |
| `self-check` | controller 自己查 TXT |
| LE validation | Let's Encrypt 从公网查 TXT |

---

## 参考

| 文件 | 内容 |
| --- | --- |
| [`tls-acme-primer.md`](tls-acme-primer.md) | 零基础 + 完整走查 + 协议速查 |
| [`tls-acme-from-scratch.md`](tls-acme-from-scratch.md) | 系统版原理 |
| [`cert-manager-resource-map.md`](cert-manager-resource-map.md) | 资源地图 |
| [`cert-manager-ops-runbook.md`](cert-manager-ops-runbook.md) | 诊断与迁移 |
| [`yaml-index.md`](yaml-index.md) | YAML 索引与提取 |
| [`sg10-cert-manager-overview.html`](sg10-cert-manager-overview.html) | 2026-11-29 现场快照 |
