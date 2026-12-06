# YAML 索引：333 个资源怎么找、怎么取、怎么读

> **用途**：这份文档不解释原理，只解决“原始 YAML 在哪里、怎么取出来、哪个对象对应哪个问题”。
> **数据来源**：[`sg10-cert-manager-overview.html`](sg10-cert-manager-overview.html) 内嵌的 `embedded-yaml-data`（2026-11-29 快照）。
> **重要**：这些 YAML 是**脱敏分析快照**，含 `status`、UID、resourceVersion、旧 IP、`[REDACTED]`，**不能直接 `kubectl apply`**。 Secret 内容从未被读取。

---

## 目录

- [0. 一句话](#0-一句话)
- [1. HTML 里的数据长什么样](#1-html-里的数据长什么样)
- [2. 对象类型与数量](#2-对象类型与数量)
- [3. 用工具提取](#3-用工具提取)
- [4. 按问题找对象](#4-按问题找对象)
- [5. 关键对象索引](#5-关键对象索引)
- [6. 已有的人工抽取版](#6-已有的人工抽取版)
- [7. 读 YAML 的顺序](#7-读-yaml-的顺序)
- [8. 想 apply 之前必须清理什么](#8-想-apply-之前必须清理什么)
- [9. 手动提取的最小脚本](#9-手动提取的最小脚本)
- [10. 命名规律](#10-命名规律)

---

## 0. 一句话

HTML 把 333 个脱敏对象塞进一个 `<script id="embedded-yaml-data">` 的 JSON 数组里；用 [`tools/extract_yaml.py`](tools/extract_yaml.py) 可以按 kind / namespace / name 取出来，不需要连集群。

---

## 1. HTML 里的数据长什么样

HTML 末尾附近有：

```html
<script id="embedded-yaml-data" type="application/json">
[["Certificate","reposilite","reposilite","apiVersion: cert-manager.io/v1\nkind: Certificate\n..."],
 ["Challenge","reposilite","reposilite-pqg25-...","apiVersion: acme.cert-manager.io/v1\n..."],
 ...]
</script>
```

每一行是 `[kind, namespace, name, yaml]`：

| 位置 | 含义 |
| --- | --- |
| `[0]` | Kubernetes kind，例如 `Certificate` |
| `[1]` | namespace；集群级对象为空字符串 |
| `[2]` | 对象名 |
| `[3]` | 完整 YAML 文本（含 status） |

页面上还有一个资源检索器，做的是同一件事：按类型/namespace/名称过滤，展开看 YAML。

---

## 2. 对象类型与数量

按 `kind` 统计（工具 `--list` 的输出）：

| kind | 数量 | 备注 |
| --- | ---: | --- |
| CertificateRequest | 88 | 历史 + 当前 7 个 pending |
| Order | 88 | 81 valid / 7 pending |
| ReplicaSet | 28 | 历史滚动更新 |
| Pod | 21 | 当前/历史 |
| Endpoints | 14 | cert-manager + 业务 + PG |
| Service | 14 | 含 Traefik、业务、PG |
| Challenge | 10 | 2 个有 status |
| Deployment | 9 | 5 个 cert-manager 相关 |
| Node | 9 | 集群节点 |
| Certificate | 7 | 7 张业务证书 |
| Namespace | 7 | 本主题涉及 |
| CustomResourceDefinition | 6 | cert-manager 六个 CRD |
| ServiceAccount | 6 | 3 个 cert-manager + default 等 |
| ConfigMap | 5 | acmedns / coredns / webhook / root-ca |
| Ingress | 4 | 4 个引用 TLS |
| PersistentVolume | 3 | PostgreSQL |
| PersistentVolumeClaim | 3 | 300Gi ×3 |
| Volume（Longhorn） | 3 | 对应 3 个 PVC |
| ClusterIssuer | 2 | production / staging |
| DaemonSet | 1 | Traefik |
| IngressRouteUDP | 1 | acmedns |
| Middleware | 1 | redirectscheme |
| MutatingWebhookConfiguration | 1 | cert-manager-webhook |
| ValidatingWebhookConfiguration | 1 | cert-manager-webhook |
| StatefulSet | 1 | PostgreSQL |
| **合计** | **333** | |

> HTML 正文说“19 组资源”，是按主题分组的口径；按 Kubernetes `kind` 统计是上表 25 类。两者不矛盾。

---

## 3. 用工具提取

工具：[`tools/extract_yaml.py`](tools/extract_yaml.py)。只用 Python 3 标准库，不连集群。

### 3.1 列清单

```bash
cd 集群基础组建学习/cert-manager
python3 tools/extract_yaml.py --list
```

### 3.2 看一个对象

```bash
python3 tools/extract_yaml.py \
  --kind Certificate \
  --namespace reposilite \
  --name reposilite \
  --stdout
```

### 3.3 看一类对象

```bash
# 所有 Challenge（含 status）
python3 tools/extract_yaml.py --kind Challenge --stdout

# 所有 Deployment
python3 tools/extract_yaml.py --kind Deployment --stdout

# cert-manager namespace 的 Service
python3 tools/extract_yaml.py --kind Service --namespace cert-manager --stdout
```

### 3.4 导出到目录

```bash
# 7 张 Certificate，去掉 status
python3 tools/extract_yaml.py \
  --kind Certificate --out /tmp/cm-certs --no-status

# 4 个 Ingress
python3 tools/extract_yaml.py \
  --kind Ingress --out /tmp/cm-ingress --no-status

# 所有 Challenge
python3 tools/extract_yaml.py \
  --kind Challenge --out /tmp/cm-challenges
```

文件名格式是 `Kind__namespace__name.yaml`，例如：

```text
Certificate__reposilite__reposilite.yaml
Challenge__reposilite__reposilite-pqg25-1419013056-3871319568.yaml
```

### 3.5 过滤

```bash
# 正则：所有 shopee-operating 的 Certificate
python3 tools/extract_yaml.py \
  --kind Certificate --namespace 'shopee.*' --regex --stdout

# 名称里带 coder 的 Order
python3 tools/extract_yaml.py \
  --kind Order --name 'coder.*' --regex --stdout

# 只取前 3 个
python3 tools/extract_yaml.py --kind Challenge --limit 3 --stdout
```

### 3.6 参数速查

| 参数 | 作用 |
| --- | --- |
| `--html PATH` | 指定 HTML；默认 `sg10-cert-manager-overview.html` |
| `--kind K` | 精确 kind |
| `--namespace NS` | 精确 namespace；集群级用 `--namespace ""` |
| `--name N` | 精确名称 |
| `--regex` | 上面三个参数按正则解释 |
| `--list` | 只打印类型/数量 |
| `--stdout` | 打印选中的 YAML |
| `--out DIR` | 写到目录 |
| `--no-status` | 去掉顶层 `status:` |
| `--limit N` | 最多 N 个 |

---

## 4. 按问题找对象

| 你想回答 | 先看这些对象 | 再看 |
| --- | --- | --- |
| 这张证书要哪些域名、写到哪个 Secret | `Certificate` | `cert-manager-resource-map.md` 第 3.1 |
| 用哪个 CA / solver / 账号 | `ClusterIssuer` | 第 3.2 |
| 现在卡在哪一步 | `CertificateRequest` / `Order` / `Challenge` | 第 4 节 |
| 为什么两槽位满了 | `Deployment/cert-manager` 的 args | 第 5.1 |
| TXT 怎么写进去 | `ConfigMap/acmedns`、`Service/acmedns`、`Deployment/acmedns` | 第 6 节 |
| 公网怎么查 TXT | `ConfigMap/acmedns-coredns`、`IngressRouteUDP`、Traefik | 第 7 节 |
| 数据库/持久化 | PostgreSQL StatefulSet、PVC、PV、Longhorn Volume | 第 6.4 |
| 签好的证书谁在用 | `Ingress`、`Service`、`Endpoints` | 第 8 节 |
| webhook 信任链 | webhook/cainjector Deployment、Mutating/ValidatingWebhookConfiguration | 第 5.4 |
| 迁移要带什么 | 全部 + Secret（未采集） | 第 11 节 |

---

## 5. 关键对象索引

### 5.1 安装/控制面

| 对象 | 说明 | 文档 |
| --- | --- | --- |
| `Deployment/cert-manager/cert-manager` | controller，1/1 | resource-map 5.1 |
| `Deployment/cert-manager/cert-manager-webhook` | webhook，1/1 | 5.2 |
| `Deployment/cert-manager/cert-manager-cainjector` | cainjector，1/1 | 5.3 |
| `Deployment/cert-manager/acmedns` | acme-dns，2/2 | 6.2 |
| `Deployment/cert-manager/acmedns-coredns` | 独立 CoreDNS，2/2 | 7.1 |
| `Service/cert-manager/cert-manager` | 9402 metrics | 5.1 |
| `Service/cert-manager/cert-manager-webhook` | 443 → 10250 | 5.2 |
| `Service/cert-manager/acmedns` | 53 → 5353、80 → 8080 | 6.3 |
| `Service/cert-manager/acmedns-coredns` | 53 → 53 | 7.2 |
| `ConfigMap/cert-manager/acmedns` | acme-dns 配置 | 6.2 |
| `ConfigMap/cert-manager/acmedns-coredns` | Corefile | 7.1 |
| `IngressRouteUDP/cert-manager/acmedns` | Traefik UDP 路由 | 7.2 |
| `MutatingWebhookConfiguration/cert-manager-webhook` | 准入 | 5.4 |
| `ValidatingWebhookConfiguration/cert-manager-webhook` | 准入 | 5.4 |
| 6 个 CRD | certificates / CR / issuers / clusterissuers / orders / challenges | 5.5 |

### 5.2 声明层

| 对象 | 说明 |
| --- | --- |
| `ClusterIssuer/letsencrypt` | 生产 LE，账号 `acct/928333637` |
| `ClusterIssuer/letsencrypt-staging` | staging LE，账号 `acct/84095383` |
| `Certificate/reposilite/reposilite` | `mvn.dv.shopee.io` |
| `Certificate/crdb-tenant/ui-crdb` | `1.ui.crdb.dv.shopee.io` |
| `Certificate/shopee-operating/coder` | `coder` + wildcard |
| `Certificate/shopee-operating/mattermost` | `mm` + wildcard |
| `Certificate/shopee-operating/n8n` | `n8n` |
| `Certificate/shopee-operating/proxy` | `p` + wildcard |
| `Certificate/shopee-operating/tooljet` | `tj` |

### 5.3 过程层（当前重点）

| 对象 | 说明 |
| --- | --- |
| `Order/reposilite/reposilite-pqg25-1419013056` | 当前 pending，mvn |
| `Challenge/reposilite/reposilite-pqg25-1419013056-3871319568` | 当前 pending，presented |
| `Order/shopee-operating/coder-kr88s-1752254287` | 当前 pending，coder |
| `Challenge/shopee-operating/coder-kr88s-1752254287-1659887565` | 当前 pending，wildcard |
| `Order/crdb-tenant/ui-crdb-5mr7s-1066703163` | 当前 pending |
| `Order/shopee-operating/mattermost-58srq-954149941` | 当前 pending |
| `Order/shopee-operating/n8n-lph5f-2145170277` | 当前 pending |
| `Order/shopee-operating/proxy-jdv7w-3455560117` | 当前 pending |
| `Order/shopee-operating/tooljet-fbw6t-899458441` | 当前 pending |

> 当前 pending 的 7 个 Order 和 10 个 Challenge 的完整列表见 `cert-manager-ops-runbook.md` 第 1.2。

### 5.4 存储

| 对象 | 说明 |
| --- | --- |
| `StatefulSet/postgresql/postgresql-postgresql-ha-postgresql` | PG 3 副本 |
| `Deployment/postgresql/postgresql-postgresql-ha-pgpool` | Pgpool 2/2 |
| `PersistentVolumeClaim/postgresql/data-...-0/1/2` | 3 × 300Gi |
| `PersistentVolume/pvc-...` | 3 个 CSI PV |
| `Volume/longhorn-system/pvc-...` | 3 个 Longhorn 卷 |

### 5.5 消费层

| 对象 | 说明 |
| --- | --- |
| `Ingress/reposilite/reposilite` | mvn → reposilite:8080 |
| `Ingress/shopee-operating/coder` | coder + wildcard |
| `Ingress/shopee-operating/proxy` | p → proxy /ws* |
| `Ingress/shopee-operating/tooljet` | tj → tooljet:80 |
| `Service/reposilite/reposilite` | 2 Ready Endpoints |
| `Service/shopee-operating/coder` | Endpoints 空 |
| `Service/shopee-operating/proxy` | Endpoints 空 |
| `Service/shopee-operating/tooljet` | Endpoints 空 |
| `Service/shopee-operating/mattermost-nodeport` | NodePort 32141→8065，Endpoints 空 |

---

## 6. 已有的人工抽取版

[`../cert-manager-lease/yaml/`](../cert-manager-lease/yaml/) 有 23 个核心对象的单文件版本（2026-10-19 快照，去掉了 `managedFields`）：

| 文件 | 对象 |
| --- | --- |
| `certificate-*.yaml` | 7 张 Certificate |
| `clusterissuer-*.yaml` | 2 个 ClusterIssuer |
| `deployment-*.yaml` | controller / cainjector / webhook / acmedns / acmedns-coredns |
| `service-*.yaml` | 4 个 Service |
| `configmap-*.yaml` | acmedns / acmedns-coredns |
| `ingressrouteudp-acmedns.yaml` | Traefik UDP |
| `mutatingwebhook-*.yaml` / `validatingwebhook-*.yaml` | 两个 webhook 配置 |
| `README.md` | 索引与来源说明 |

**差异**：

- 这 23 个是 2026-10-19 的状态；HTML 是 2026-11-29；
- 它去掉了 `managedFields`，webhook 的 `caBundle` 换成了占位符；
- 它没有 CR / Order / Challenge、CRD、PostgreSQL、Longhorn、Traefik、Node。

需要新状态或这些额外对象时，用 `tools/extract_yaml.py` 从 HTML 取。

---

## 7. 读 YAML 的顺序

对每个对象，建议按这个顺序看：

1. `kind` / `metadata.name` / `metadata.namespace`：它是谁；
2. `metadata.ownerReferences`：谁创建它；
3. `spec`：期望态；
4. `status`：实际态；
5. `metadata.annotations`：有没有人工标记（如 `force-renewal`、`restartedAt`）；
6. `metadata.creationTimestamp`：什么时候创建的；
7. `metadata.resourceVersion`：快照版本（不要用于判断新旧业务状态）。

**对过程对象（CR/Order/Challenge）**：先看 `status`，再看 `spec`；`spec` 只是请求，`status` 才是结果。

**对 Deployment**：先看 `spec.template.spec.containers[].args` 和 `env`，再看 `status`。

**对 ConfigMap**：`data` 里的多行字符串要展开看；`Corefile` / `config.cfg` 是核心。

---

## 8. 想 apply 之前必须清理什么

> 这些 YAML 是**分析快照**，不是备份，也不是安装清单。直接 apply 会失败或污染集群。

| 要清理 | 原因 |
| --- | --- |
| `status:` | 服务端字段，apply 会被拒绝/忽略 |
| `metadata.uid` / `resourceVersion` / `creationTimestamp` / `generation` | 服务端分配 |
| `metadata.managedFields` | 服务端管理 |
| `metadata.ownerReferences`（过程对象） | 指向旧 UID；新集群不存在 |
| `metadata.annotations` 里的运行标记 | 如 `restartedAt`、`deployment.kubernetes.io/revision` |
| `[REDACTED]` | 必须换成真实值（从 Secret/配置管理拿，不要写进 Git） |
| `clusterIP` / `clusterIPs` | 由集群分配；写死会冲突 |
| `nodePort` / `healthCheckNodePort` | 由集群分配或需重新规划 |
| `PersistentVolume.claimRef` / `volumeName` | 绑定旧 PVC/节点 |
| `Ingress.status.loadBalancer` | 服务端字段 |
| CRD 的 `status` / `metadata.annotations` | 服务端字段 |

**Secret 不在快照里**：ACME 账号私钥、`acmedns.json`、7 个 `*-tls`、临时私钥都没有被读取。要迁移必须单独备份/恢复，不能从这份 YAML 重建。

---

## 9. 手动提取的最小脚本

如果不想用工具，核心逻辑就是：

```python
import json
import re

html = open("sg10-cert-manager-overview.html", encoding="utf-8").read()
raw = re.search(
    r'<script[^>]*id="embedded-yaml-data"[^>]*>(.*?)</script>',
    html,
    re.S,
).group(1)

objects = json.loads(raw)  # [[kind, namespace, name, yaml], ...]

for kind, namespace, name, yaml_text in objects:
    if kind == "Certificate":
        print(f"# {namespace}/{name}")
        print(yaml_text)
```

工具额外做了：

- 过滤/正则/limit；
- `--no-status`；
- 文件名清洗；
- 错误提示（HTML 不对、JSON 形状不对）。

---

## 10. 命名规律

| 对象 | 命名规律 | 例子 |
| --- | --- | --- |
| Certificate | 业务自定义 | `reposilite`、`ui-crdb` |
| CertificateRequest | `<cert>-<5位随机>` | `reposilite-pqg25` |
| Order | `<cr>-<数字>` | `reposilite-pqg25-1419013056` |
| Challenge | `<order>-<数字>` | `reposilite-pqg25-1419013056-3871319568` |
| ReplicaSet | `<deployment>-<hash>` | `cert-manager-cc7f599f7` |
| Pod | `<rs>-<5位随机>` | `cert-manager-cc7f599f7-fwck4` |
| Secret（未采集） | `<cert>-tls` / `<cert>-<rand>` | `reposilite-tls`、`reposilite-jkd7g` |

**怎么从 Challenge 追到 Certificate：**

1. Challenge `ownerReferences` → Order；
2. Order `ownerReferences` → CertificateRequest；
3. CR `ownerReferences` → Certificate；
4. 或者看 Order/CR 的注解 `cert-manager.io/certificate-name`。

```bash
# 用工具取一个 Challenge，看 ownerReferences 和注解
python3 tools/extract_yaml.py \
  --kind Challenge \
  --name reposilite-pqg25-1419013056-3871319568 \
  --stdout
```

---

## 参考

| 文件 | 内容 |
| --- | --- |
| [`README.md`](README.md) | 目录与 60 秒模型 |
| [`tls-acme-from-scratch.md`](tls-acme-from-scratch.md) | 原理 |
| [`cert-manager-resource-map.md`](cert-manager-resource-map.md) | 资源地图 |
| [`cert-manager-ops-runbook.md`](cert-manager-ops-runbook.md) | 排障与迁移 |
| [`tools/extract_yaml.py`](tools/extract_yaml.py) | 提取工具 |
| [`../cert-manager-lease/yaml/README.md`](../cert-manager-lease/yaml/README.md) | 旧的人工抽取索引 |