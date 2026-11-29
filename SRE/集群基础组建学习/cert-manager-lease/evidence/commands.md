# 待补充证据 & 采集命令

> 目标：把第 8 节的 6 个根因候选逐个“证实/排除”。命令默认只读，不删除、不改 Certificate、不输出私钥。
> 采集完把输出脱敏后放到本目录，或在会话里贴给我。

## 0. 优先级最高的一组（先给这 5 条）

如果只能给 5 条，按这个顺序：

```bash
# ① 当前在飞的 ACME 对象：能直接看到卡在 Challenge / Order / CertificateRequest 哪一层
#    （如果 short name 和其他 CRD 冲突，用下面的全名）
kubectl get certificaterequests.cert-manager.io,orders.acme.cert-manager.io,challenges.acme.cert-manager.io -A -o wide

# ② controller 最近日志：看 ACME / DNS-01 的具体报错
kubectl -n cert-manager logs deploy/cert-manager --since=24h --tail=2000 | grep -Ei 'acme|challenge|order|dns|error|failed'

# ③ acme-dns 的注册信息：只脱敏打印 username/password，保留 subdomain/fulldomain
kubectl -n cert-manager get secret acme-dns -o jsonpath='{.data.acmedns\.json}' \
  | base64 -d | jq 'del(.username,.password)'

# ④ 公网 DNS 实际看到什么（在能上公网的机器上跑）
for n in _acme-challenge.1.ui.crdb.dv.shopee.io _acme-challenge.mvn.dv.shopee.io \
         5b5cad94-a317-4747-bf7f-10ff05c23466.auth.dv.shopee.io; do
  echo "=== $n"
  dig +short CNAME "$n" @8.8.8.8
  dig +short TXT   "$n" @8.8.8.8
done

# ⑤ TLS Secret 里实际证书的日期（只读 tls.crt，不碰 tls.key）
kubectl -n crdb-tenant get secret ui-crdb-tls -o jsonpath='{.data.tls\.crt}' \
  | base64 -d | openssl x509 -noout -subject -issuer -dates -ext subjectAltName
```

## 1. ACME 对象（区分“卡在哪一层”）

```bash
# 全集群概览
kubectl get certificaterequest,order,challenge -A

# 按命名空间细看（7 张证分布在两个 namespace）
kubectl -n crdb-tenant        get certificaterequest,order,challenge -o yaml
kubectl -n reposilite         get certificaterequest,order,challenge -o yaml
kubectl -n shopee-operating   get certificaterequest,order,challenge -o yaml

# 最有用的是 Challenge 的 status：reason / message / presented
kubectl get challenge -A -o jsonpath='{range .items[*]}{.metadata.namespace}/{.metadata.name}{"\t"}{.status.state}{"\t"}{.status.reason}{"\t"}{.status.message}{"\n"}{end}'
```

**能证明什么：**

- 没有 CertificateRequest：卡在 issuing 控制器（密钥、API、webhook）。
- 有 CR、没有 Order：卡在 ACME 账号 / newOrder（网络、账号密钥、限流）。
- 有 Order、没有 Challenge：卡在 authorization 创建。
- 有 Challenge 且 `state=pending`：卡在 solver（写 TXT / 自检 / Accept）。
- Challenge `state=invalid` + `reason`：直接给出 ACME 的失败原因（NXDOMAIN、incorrect TXT、timeout、rate limit）。

## 2. controller 日志

```bash
kubectl -n cert-manager logs deploy/cert-manager --since=2h --tail=5000
kubectl -n cert-manager logs deploy/cert-manager --since=2h --tail=5000 | grep -Ei 'error|fail|acme|challenge|order|dns01'
# 如果 Pod 近期重启过：
kubectl -n cert-manager logs deploy/cert-manager --previous --tail=1000
kubectl -n cert-manager describe pod -l app.kubernetes.io/component=controller | tail -60
```

重点找这些字符串：

| 日志关键字 | 指向 |
| --- | --- |
| `failed to update acme-dns` / `acmedns` / `401` | acme-dns API 认证或服务 |
| `NXDOMAIN` / `no such host` / `could not find the requested resource` | 公网 DNS / CNAME 目标 |
| `Timeout` / `i/o timeout` + `8.8.8.8` / `1.1.1.1` | 自检出口或递归 DNS |
| `incorrect TXT record` / `expected ... found ...` | TXT 被覆盖 / CNAME 指错 |
| `too many failed authorizations` / `rateLimited` | Let's Encrypt 限流 |
| `context deadline exceeded` | 某一跳挂住（对应第 4 节的时间差） |

## 3. acme-dns 侧

```bash
# 服务/后端是否活着
kubectl -n cert-manager get pods,svc -l app=acmedns -o wide
kubectl -n cert-manager logs deploy/acmedns --since=2h --tail=1000
kubectl -n cert-manager exec deploy/acmedns -- wget -qO- http://127.0.0.1:8080/health || true

# 注册信息（脱敏）
kubectl -n cert-manager get secret acme-dns -o jsonpath='{.data.acmedns\.json}' \
  | base64 -d | jq 'del(.username,.password)'

# PostgreSQL 后端
kubectl -n postgresql get pods,svc
kubectl -n postgresql logs <pgpool-or-postgres-pod> --tail=200
```

**要对比的两个值：**

- Secret 里的 `subdomain` / `fulldomain`（以及 `allowfrom` 是否限制了来源 IP）
- Corefile 里的 `5b5cad94-a317-4747-bf7f-10ff05c23466`

不一致 → 直接命中候选 H1，基本可以解释“为什么所有证同时失败”。

> `[原理]` acme-dns 的注册接口默认是 `POST /register`；本集群配置里 `disable_registration = true`，所以不能临时注册新账号，只能在数据库/Secret 层面核对。

## 4. 公网 DNS（从集群外看）

在能访问公网的机器上：

```bash
# 父域委派
dig +short NS dv.shopee.io @8.8.8.8
dig +short NS auth.dv.shopee.io @8.8.8.8
dig +short SOA dv.shopee.io @8.8.8.8

# challenge 名（CNAME 和 TXT 都看）
dig +short CNAME _acme-challenge.1.ui.crdb.dv.shopee.io @8.8.8.8
dig +short TXT   _acme-challenge.1.ui.crdb.dv.shopee.io @8.8.8.8

# CNAME 目标
dig +short TXT 5b5cad94-a317-4747-bf7f-10ff05c23466.auth.dv.shopee.io @8.8.8.8

# 完整委派链
dig +trace _acme-challenge.1.ui.crdb.dv.shopee.io @8.8.8.8

# 换一个递归，排除单个解析器缓存
dig +short TXT _acme-challenge.1.ui.crdb.dv.shopee.io @1.1.1.1
```

判读时注意：**challenge 名上本来就只有 CNAME、没有 TXT**，直接对 challenge 名查 TXT 看到 CNAME 是正常的。真正要比对的是：

1. `dig CNAME _acme-challenge...` 的结果是否等于 Corefile 里的 UUID；
2. 直接查 `<uuid>.auth...` 的 TXT，是否等于当前 Challenge 的期望值（TXT 只在 challenge 存活期间有值，cleanup 后为空）。

- CNAME 指向的 UUID ≠ Secret 里的 `fulldomain` → **H1**；
- CNAME 查不到 / NXDOMAIN → **公网委派/CNAME 没到 NLB**（H3）；
- CNAME 指向正确 UUID，但 `<uuid>.auth...` 的 TXT 为空 → 写 TXT 没落库（H2），或者查询时 challenge 已经 cleanup（换一个正在重试的时间窗口再查）；
- 两者都正常 → 公网这一跳是通的，问题在写 TXT 或自检出口。

## 5. cert-manager 自检出口（8.8.8.8 / 1.1.1.1）

controller 启动参数里有：

```text
--dns01-recursive-nameservers=8.8.8.8:53,1.1.1.1:53
--dns01-recursive-nameservers-only
```

这意味着自检**只**用这两个递归，不回退到集群 DNS。验证 Pod 能不能到它们：

```bash
# ① 先看 controller 镜像里有没有 dig / nslookup
kubectl -n cert-manager exec deploy/cert-manager -- sh -c 'command -v dig; command -v nslookup; command -v nc' || true

# ② 没有工具时，用带 dig 的临时 Pod（镜像按公司 harbor 实际可用的替换）
#    netshoot / dnsutils 均可；关键是和 controller 在同一个集群网络里
kubectl -n cert-manager run dnsprobe --rm -it --restart=Never \
  --image=harbor.shopeemobile.com/deep-vespa/3rdparty/nicolaka/netshoot:latest -- \
  dig +short TXT _acme-challenge.1.ui.crdb.dv.shopee.io @8.8.8.8
```

判读：

- `dig` 超时 / `connection timed out` → 出口 UDP/TCP 53 被拦（H4）；
- `dig` 返回 `NXDOMAIN` / 空 → 公网 DNS 没有这条记录（H1/H3）；
- `dig` 能拿到 TXT，但 controller 仍报错 → 看 controller 日志里的具体 query 名，可能是 CNAME 跟随或缓存问题。

> 注意：临时 Pod 用完要删（`kubectl -n cert-manager delete pod dnsprobe`），不要在 cert-manager 命名空间留调试负载。

## 6. Secret 里的实际证书（不输出私钥）

```bash
for ns_secret in \
  "crdb-tenant ui-crdb-tls" "reposilite reposilite-tls" \
  "shopee-operating coder-tls" "shopee-operating mattermost-tls" \
  "shopee-operating n8n-tls" "shopee-operating proxy-tls" "shopee-operating tooljet-tls"; do
  set -- $ns_secret
  echo "=== $1/$2"
  kubectl -n "$1" get secret "$2" -o jsonpath='{.data.tls\.crt}' \
    | base64 -d | openssl x509 -noout -subject -issuer -dates 2>/dev/null || echo "no tls.crt"
done
```

**用途：** 确认 Secret 里还是旧证书（和 Certificate 的 `notAfter` 一致），排除“证书其实已经换了、只是 status 没更新”。

## 7. 事件与限流

```bash
kubectl -n cert-manager get events --sort-by=.lastTimestamp | tail -50
kubectl -n crdb-tenant get events --sort-by=.lastTimestamp | tail -30
kubectl -n shopee-operating get events --sort-by=.lastTimestamp | tail -30

# 控制器指标（如果 Prometheus 已抓 :9402）
# certmanager_http_acme_client_request_count
# certmanager_certificate_ready_status
# certmanager_certificate_expiration_timestamp_seconds
```

## 8. 建议的采集顺序

1. 第 1 组（ACME 对象）→ 决定“卡在哪一层”；
2. 第 2 组（controller 日志）→ 拿到具体错误字符串；
3. 第 3 组（acme-dns + Secret 注册信息）→ 验证/排除 H1、H2；
4. 第 4 组（公网 dig）→ 验证/排除 H1、H3；
5. 第 5、6、7 组 → 补齐自检出口、Secret 实际状态、限流。

> 不要先做的事：删除 Certificate、删除 `*-tls` Secret、重启 acmedns、改 Corefile、把 `max-concurrent-challenges` 调大。这些都会让现场更难还原。
