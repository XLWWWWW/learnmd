# 指标采集与 exporter：node-exporter / cAdvisor / kube-state-metrics

> **版本**：2026-11-29
> **范围**：`lens-metrics/node-exporter`、`lens-metrics/kube-state-metrics`、`monitoring/kube-state-metrics`、`monitoring/shopee-cadvisor`，以及把它们串起来的 Prometheus 配置。
> **数据来源**：
>
> - **[快照]** 2026-10-19 的只读 `kubectl get` 证据，在 [`../evidence/`](../evidence/)；
> - **[确认]** 2026-11-29 集群维护者提供的 RBAC 对象，在 [`yaml/`](yaml/README.md)；
> - **[推断]** 由 YAML 字段与上游实现推出的结论；
> - **[待验证]** 本次没有采到的证据（需要 exec、curl 或更高权限）。
>
> **标记约定**：`[快照]` 是配置事实；`[确认]` 是集群侧提供的事实；`[推断]` 是原理推导；`[待验证]` 是缺口。
>
> 相关文档：[report.html](../report.html) 第 06 节（全量快照总览）、[网络与DNS.md](../网络与DNS.md)（同类 deep-dive 写法参考）。

---

## 0. 30 秒结论

1. **三个组件都不「上报」**，都是被动 endpoint：各自在 Pod 里跑 HTTP server 暴露 `/metrics`，Prometheus 每 15s 主动 GET。真正的「上报」只有 `remote_write`，而本集群 prometheus 配置里**没有** `remote_write`，也没有 `alerting`。[快照]
2. **node-exporter = 节点视角**。只读挂 `/proc`、`/sys`、`/`，把内核计数器翻译成 `node_*` 指标；`hostNetwork=false`，靠 headless Service 被发现，`job="node-exporter"`。[快照]
3. **cAdvisor = 容器视角**，数据源是 cgroup。本集群有**两个入口**：kubelet 的 `/metrics/cadvisor`（Lens Prometheus 抓这个）和独立 DaemonSet `shopee-cadvisor:9189`（不是 Lens Prometheus 抓的）。[快照] + [推断]
4. **kube-state-metrics = 对象声明状态视角**。它 list/watch apiserver，把对象状态翻译成 `kube_*` 指标；**不需要 kubeconfig**，用 Pod 内自动挂载的 ServiceAccount 凭据。[推断，与上游实现一致]
5. **`monitoring` 那套的授权已取证**：`ServiceAccount` + `ClusterRole` + `ClusterRoleBinding`，**全集群只读**（`[确认]`，见 [`yaml/`](yaml/README.md)）。
6. **RBAC 宽 ≠ 指标多**。能读什么由 RBAC 决定，**导出什么由二进制支持的资源 + `--resources` 默认集决定**。这份 ClusterRole 里的 RBAC 对象、`tokenreviews`、`subjectaccessreviews` 都**没有**对应的指标族，属于权限超出导出需求。
7. **配置对 ≠ 有数据**：Lens Prometheus 当前 Pending（有 data 卷 FailedMount 事件），所以第 5 节的拓扑图描述的是「谁该抓谁」，不是「现在有数据」。[快照]

---

## 1. 先把模型摆正：pull，不是 push

```
数据源              生产者（exporter）                采集端                    使用方
/proc /sys    →   node-exporter :9100        ┐
cgroup        →   kubelet /metrics/cadvisor  ├→  Prometheus 15s pull  →  查询 / 规则 /（本该有）告警
apiserver     →   kube-state-metrics :8080   ┘        │
                                                      └→ remote_write（本集群没有）
```

三个要点：

- **格式**：`/metrics` 是 Prometheus text exposition format，一行一个样本：`指标名{标签="值"} 数值 时间戳`。exporter 只负责「翻译」，不负责存储、不负责聚合、不负责发送。
- **标签来自两处**：
  - exporter 输出的**资源维度**：`cpu="3"`、`mode="idle"`、`device="eth0"`、`mountpoint="/data"`、`container="app"`；
  - Prometheus 抓取时加的**采集维度**：`job`、`instance`，以及 relabel 从服务发现元数据搬来的 `kubernetes_node`、`kubernetes_namespace`。

  所以 `job="node-exporter"` 不是 node-exporter 自己写的，是 Prometheus 配置里 `source_labels: [__meta_kubernetes_service_name] → target_label: job` 干的活。[快照]
- **周期**：`scrape_interval: 15s`，全局一个值。[快照]

> **一句话**：exporter 是「只读翻译器」，Prometheus 是「主动拉取 + 存储 + 计算」的那一方。

---

## 2. node-exporter：节点 OS 指标

### 2.1 它读什么、算什么

| 数据源 | 典型指标 | 说明 |
| --- | --- | --- |
| `/proc/stat` | `node_cpu_seconds_total{cpu,mode}` | 每个 CPU 每种模式的累计秒数，要 `rate()` 才有意义 |
| `/proc/meminfo` | `node_memory_MemTotal_bytes`、`node_memory_MemAvailable_bytes` | 注意用 `MemAvailable` 算使用率，别用 `MemFree` |
| `/proc/loadavg` | `node_load1/5/15` | |
| `/proc/net/dev` | `node_network_receive_bytes_total` 等 | 按 `device` 分 |
| `/proc/diskstats` | `node_disk_read_bytes_total` 等 | 按 `device` 分 |
| `statfs()` 系统调用 | `node_filesystem_size_bytes`、`node_filesystem_avail_bytes` | 需要 `/host/root` 才能解析挂载点 |
| `/sys/class/thermal`、`/sys/class/power_supply` 等 | 温度、电源等 | 取决于内核是否导出 |

**它几乎不「计算」**：主要是解析文本、换算单位、统一命名。唯一的「算」是用 `statfs` 拿文件系统容量、以及部分 collector 需要做差分。

### 2.2 本集群参数逐条

对象 YAML：[`yaml/node-exporter-daemonset.yaml`](yaml/node-exporter-daemonset.yaml)（原文出处 `../evidence/workloads.yaml` L1348–1457）。镜像 `node-exporter:v1.1.2`，247 desired / 245 ready。[快照]

| 参数 / 字段 | 作用 |
| --- | --- |
| `--path.procfs=/host/proc` | 用挂进来的宿主机 procfs，而不是容器自己的 |
| `--path.sysfs=/host/sys` | 同上，sysfs |
| `--path.rootfs=/host/root` | 给 filesystem collector 解析挂载点用；**不是给 OS 指标用的** |
| `--collector.filesystem.ignored-mount-points=^/(dev\|proc\|sys\|var/lib/docker\|var/lib/containerd\|var/lib/containers/.+)($\|/)` | 排除容器运行时目录，避免把镜像层算成「磁盘」 |
| `--collector.filesystem.ignored-fs-types=^(autofs\|...\|overlay\|proc\|sysfs\|...)$` | 排除伪文件系统 |
| `hostPID: true` | 容器内能看见宿主机 PID（processes collector 需要） |
| `runAsNonRoot: true` / `runAsUser: 65534` | 以 nobody 运行，权限最小化 |
| `volumeMounts.readOnly: true` ×3 | `/proc`、`/sys`、`/` 全部只读 |
| `containerPort: 9100` | `/metrics` 端口 |

**注意 `hostNetwork=false`**：它通过挂载看宿主机，但**监听在自己的 Pod 网络里**。所以抓取目标是 `PodIP:9100`，不是 `节点IP:9100`。

### 2.3 它是怎么被发现的

对象 YAML：[`yaml/node-exporter-service.yaml`](yaml/node-exporter-service.yaml)。

```yaml
# node-exporter-service.yaml（节选）
kind: Service
metadata:
  name: node-exporter          # → relabel 后 job="node-exporter"
  namespace: lens-metrics
  annotations:
    prometheus.io/scrape: "true"
spec:
  clusterIP: None              # headless：每个 Pod 一个 endpoint，247 个 target
  ports:
  - port: 80
    targetPort: 9100
```

链路：DaemonSet Pod → headless Service 的 Endpoints → `kubernetes-service-endpoints` job 发现（只扫 `lens-metrics` 命名空间 + 要求 `prometheus.io/scrape=true`）→ `job` 被 relabel 成服务名 → 这正好对上告警规则里的 `absent(up{job="node-exporter"})`。[快照] + [推断]

### 2.4 边界

- 给的是**节点视角**：整机 CPU/内存/磁盘/网络，**看不到是哪个 Pod 用的**。
- 看不到容器限额、看不到容器内部进程。
- `ignored-mount-points` 让磁盘指标**不含**容器镜像层，这是有意的：算「磁盘要满了」应该看宿主机文件系统。
- 单实例只能看本节点；跨节点对比要 `sum by (instance)` 或 `max by (kubernetes_node)`。

---

## 3. cAdvisor：容器 / cgroup 指标

### 3.1 名字的来历

**cAdvisor = Container Advisor**（「容器顾问」），Google 开源，后来被 kubelet 内嵌——kubelet 的 `/metrics/cadvisor` 端点背后就是它。

所以 `shopee-cadvisor` 不是另一个概念，是这个项目的**自维护分支**（镜像 `harbor.shopeemobile.com/shopee/smm-cadvisor-live-sg:v0.39-shopee-3`）。分支具体改了什么 `[待验证]`，但采集模型没变。

### 3.2 数据源

主体是 **cgroupfs**（`/sys/fs/cgroup` 下的 `cpu`/`cpuacct`、`memory`、`blkio`、`pids` 控制器），补充 `/proc`（进程、网络）、容器运行时元数据（`/var/lib/docker`）、`/dev/disk`（设备）。

因为按 cgroup 层级读，它天然能按 container 维度输出，**限额也直接来自 cgroup**：

- `memory.limit_in_bytes` → `container_spec_memory_limit_bytes`
- `cpu.cfs_quota_us` / `cfs_period_us` → `container_spec_cpu_quota` / `container_spec_cpu_period`

这就是「实时用量 + 限额」的来源。但注意：`container_spec_*` 是否在这个 fork 里导出，`[待验证]`。

### 3.3 本集群的参数取舍

对象 YAML：[`yaml/shopee-cadvisor-daemonset.yaml`](yaml/shopee-cadvisor-daemonset.yaml)。[快照]

| 参数 | 含义 / 影响 |
| --- | --- |
| `--docker_only` | 只报 docker 容器（对应当时的运行时是 docker） |
| `--raw_cgroup_prefix_whitelist=/kubepods,/docker,/system.slice` | 只采集这些 cgroup 前缀 |
| `--raw_cgroup_prefix_blacklist=/user.slice` | 排除用户会话 |
| `--disable_root_cgroup_stats=true` | 不出根 cgroup 汇总 |
| `--enable_kubernetes_aggregation=false` | **不做 pod 级聚合**，只有容器级 |
| `--store_container_labels_only=true` | 只保留容器标签 |
| `--disable_metrics=memory_numa,udp,tcp,sched,advtcp,hugetlb,referenced_memory,cpu_topology,resctrl,cpuset` | 关掉一批采集项，控制体积 |
| `--port=9189` + `hostNetwork: true` | 每节点 `节点IP:9189` |
| `--max_procs=3` | 限制 Go 调度线程数 |
| `privileged: true`、`hostPID` | 读宿主资源所需 |
| 挂载 | `/rootfs`（host `/`）只读、`/sys` 只读、`/var/run`、`/var/lib/docker` 只读、`/dev/disk` 只读、`/data/log` |

> 因为挂的是 host `/` 到 `/rootfs`，它实际读的是 `/rootfs/sys/fs/cgroup`——这就是为什么「cgroup 指标」和「rootfs 只读挂载」会同时出现。

### 3.4 两个入口，别混

| | kubelet 内嵌 cadvisor | shopee-cadvisor DaemonSet |
| --- | --- | --- |
| 端口/路径 | `https://节点:10250/metrics/cadvisor` | `http://节点:9189/metrics` |
| 认证 | bearer token + ca（Prometheus 用 SA token） | 无（hostNetwork 暴露） |
| 采集方 | **Lens Prometheus**，`job="kubernetes-cadvisor"` [快照] | 未确认；有独立 Service `shopee-cadvisor-prometheus`，但**没有** `prometheus.io/scrape` 注解、也不在 `lens-metrics` 命名空间 [快照] |
| 数据源 | cgroup（同一套） | cgroup（同一套） |
| 指标口径 | kubelet 版本决定 | fork 的 `--disable_metrics` 等决定 |

**关键结论**：查 `container_cpu_usage_seconds_total` 这类指标时，要知道它是从 kubelet 来的；9189 的那份是给平台另一套监控用的，两边的采集项和聚合口径可能不同，**不能混着做对比**。

### 3.5 和 node-exporter 的分工

| 问题 | 用谁 |
| --- | --- |
| 这台机器 CPU 是否打满？ | node-exporter |
| 是哪个容器打满的？ | cadvisor（或 kubelet `/metrics/cadvisor`） |
| 容器 limit 是多少、用了多少（利用率）？ | `container_spec_*`（limit）+ `container_cpu_usage_seconds_total`（usage） |
| 磁盘要满了吗？ | node-exporter（`node_filesystem_*`） |
| 容器里的磁盘写多吗？ | cadvisor 的 `container_fs_*`（若未 disabled） |

---

## 4. kube-state-metrics

### 4.1 工作机制

```
list/watch apiserver  →  内存里维护对象 store  →  每次 /metrics 请求时翻译成 kube_* 样本
```

所以：

- 它**不是**每次 scrape 去查一次 apiserver（那会打爆 apiserver）；是 watch 增量、本地缓存。
- 内存占用与「对象总数」正相关——这解释了为什么 limit 给到 3Gi（lens）/ 8Gi（monitoring）。
- 它**只读**（除了两个 `create` 的 review API，见 4.4）。

### 4.2 凭据：为什么不需要 kubeconfig

容器里 client-go 用的是 `rest.InClusterConfig()`，只依赖三样东西：

```text
KUBERNETES_SERVICE_HOST / KUBERNETES_SERVICE_PORT   ← kubelet 注入的环境变量
/var/run/secrets/kubernetes.io/serviceaccount/token ← ServiceAccount token
/var/run/secrets/kubernetes.io/serviceaccount/ca.crt
```

外加同目录的 `namespace` 文件。所以**没有 kubeconfig 文件**，也不需要在容器里放证书。

本集群还留着一个老式痕迹：`monitoring/kube-state-metrics` 的 ServiceAccount 里带 `secrets: [kube-state-metrics-token-rv4v2]`。[确认，见 `yaml/ksm-monitoring-serviceaccount.yaml`]

- 这是 **K8s < 1.24** 时代每个 SA 自动生成的长期 token Secret；
- 1.24+ 默认改成 projected token（有有效期、会轮换），不再生成这种 Secret；
- 两种方式对 client-go 是透明的，都从同一个文件路径读。

### 4.3 授权：ClusterRole + ClusterRoleBinding = 全集群

三份对象（附件）：

- [`yaml/ksm-monitoring-serviceaccount.yaml`](yaml/ksm-monitoring-serviceaccount.yaml) — `monitoring/kube-state-metrics`
- [`yaml/ksm-monitoring-clusterrole.yaml`](yaml/ksm-monitoring-clusterrole.yaml) — 规则清单
- [`yaml/ksm-monitoring-clusterrolebinding.yaml`](yaml/ksm-monitoring-clusterrolebinding.yaml) — 绑定

```
ServiceAccount(monitoring/kube-state-metrics)
        ↑ subjects
ClusterRoleBinding(kube-state-metrics)   ← 集群级对象，没有 namespace
        ↓ roleRef
ClusterRole(kube-state-metrics)          ← 集群级规则
        ↓ list/watch
所有 namespace 的对象
```

**结论：是的**——SA + ClusterRole 绑定，能读**所有 namespace** 的对象。但要补三点精确性：

1. **是只读**：workload 类资源只有 `list`、`watch`，没有 `create/update/delete/patch`。
2. **拿不到的东西**：没有 `pods/log`、`pods/exec`、`pods/portforward`。所以「workload 详情」指 **spec/status 对象**，不含日志和进去执行。
3. **比「workload 详情」更大**：这份 ClusterRole 还包含
   - `secrets` 的 list/watch → 能读**全集群所有 Secret 的 data 明文**；
   - `tokenreviews` **create** → 能校验任意 bearer token 是否有效；
   - `subjectaccessreviews` **create** → 能替任意 user/group 做授权判定（探测权限边界）；
   - `clusterroles/roles/*bindings` 读 → 能盘点全集群 RBAC；
   - `mutating/validatingwebhookconfigurations`、`certificatesigningrequests`、`leases` 读。

   这些已经超出 kube-state-metrics 的导出需求，见 4.5。

### 4.4 权限 ≠ 指标：RBAC 是上限，不是输出清单

这是最容易误解的一点：**RBAC 决定「能不能读」，`--resources` 决定「导不导出指标」**。

`monitoring` 这套的 StatefulSet args 里**没有** `--resources`，所以走默认资源集；两条 `--metric-labels-allowlist` 只过滤**标签**，不增删资源。[快照]

对照表（指标族名以 kube-state-metrics 文档为准，本集群未实测 `/metrics`）：

| ClusterRole 里的资源 | 有对应指标族 | 示例 | 置信度 |
| --- | --- | --- | --- |
| `pods` | ✅ | `kube_pod_status_phase`、`kube_pod_container_status_restarts_total`、`kube_pod_container_resource_limits`（**只有声明值，不是用量**） | 高 |
| `deployments` | ✅ | `kube_deployment_spec_replicas`、`status_ready_replicas`、`status_condition` | 高 |
| `statefulsets` / `daemonsets` / `replicasets` | ✅ | `kube_statefulset_status_ready_replicas`、`kube_daemonset_status_number_ready` | 高 |
| `jobs` / `cronjobs` | ✅ | `kube_job_status_succeeded`、`kube_cronjob_spec_suspend` | 高 |
| `nodes` | ✅ | `kube_node_status_condition`、`status_capacity`、`spec_unschedulable` | 高 |
| `persistentvolumeclaims` / `persistentvolumes` | ✅ | `kube_persistentvolumeclaim_status_phase`、`kube_persistentvolume_status_phase` | 高 |
| `services` / `endpoints` | ✅ | `kube_service_info`、`kube_endpoint_address_available` | 高 |
| `namespaces` | ✅ | `kube_namespace_status_phase` | 高 |
| `configmaps` / `secrets` | ✅ 但**只有元数据** | `kube_configmap_info`、`kube_secret_info`（**不含 data**） | 高 |
| `resourcequotas` / `limitranges` | ✅ | `kube_resourcequota_hard` / `used` | 高 |
| `horizontalpodautoscalers` / `poddisruptionbudgets` | ✅ | `kube_horizontalpodautoscaler_status_current_replicas`、`kube_poddisruptionbudget_status_current_healthy` | 高 |
| `ingresses` / `networkpolicies` | ✅ | `kube_ingress_info`、`kube_networkpolicy_info` | 高 |
| `storageclasses` / `volumeattachments` | ✅ | `kube_storageclass_info`、`kube_volumeattachment_status_attached` | 高 |
| `certificatesigningrequests` | ✅ | `kube_certificatesigningrequest_condition` | 高 |
| `mutating/validatingwebhookconfigurations` | ✅ | `kube_mutatingwebhookconfiguration_info` | 高 |
| `leases` | ✅ 实验性 | `kube_lease_owner`、`kube_lease_renew_time` | 中（EXPERIMENTAL） |
| `replicationcontrollers` | ✅ | `kube_replicationcontroller_status_ready_replicas` | 高 |
| `serviceaccounts` | ⚠️ 版本相关 | `kube_serviceaccount_info`（EXPERIMENTAL，v2.3 是否默认启用 `[待验证]`） | 中 |
| `endpointslices` | ⚠️ 版本相关 | `kube_endpointslice_*`（较新版本才有） | 低 |
| `clusterroles` / `clusterrolebindings` / `roles` / `rolebindings` | ❌ | 上游没有 RBAC 对象指标族 | 高 |
| `tokenreviews` / `subjectaccessreviews` | ❌（不是被观察对象） | 这是「能发起校验请求」的权限，不是导出数据 | 高 |

**所以「这里应该还能上报更多指标」要拆成两句话**：

- 这份 ClusterRole **允许** ksm 读更多对象 → 只要 ksm 支持该资源且 `--resources` 包含它，就能多出指标；
- 但**当前没有** `--resources` 覆盖，实际导出 = 默认集 ∩ 二进制支持；RBAC 多出来的部分（RBAC 对象、两个 review API）**不会**变成指标。
- 想真正加指标：改 `--resources`（例如显式开启实验性资源）+ 重启，而不是改 RBAC。

### 4.5 安全观察：这份 ClusterRole 偏宽

| 权限 | 导出的指标 | 风险 |
| --- | --- | --- |
| `secrets` list/watch | `kube_secret_info` 等元数据 | 权限本身可读**全集群 Secret 明文**；SA token 泄露 = Secret 泄露 |
| `tokenreviews` create | 无 | 可批量校验 token 有效性 |
| `subjectaccessreviews` create | 无 | 可替任意主体探测授权结果 |
| `rbac.*` 读 | 无 | 可完整盘点权限关系（对攻击者是信息收集） |

判断：这更像**平台统一的「只读监控」角色**，而不是 kube-state-metrics 的最小权限。若要做最小化：

1. 用 `--resources` **排除** `secrets`（如果确实不需要 `kube_secret_*`），然后从 ClusterRole 删 `secrets`；
2. 删 `tokenreviews` / `subjectaccessreviews`（除非有同 SA 的其他组件在用）；
3. 删 RBAC 四个对象的读权限；
4. 若只监控部分 namespace，可以把 `ClusterRole` 降级为 `Role`。

> 注意：不能只看名字就断定「这个 SA 只给 ksm 用」——`[待验证]` 是否有别的进程复用同一个 SA。

### 4.6 lens 那套 vs monitoring 那套

**结论：同类同源，但不是同一份配置。** 主要差异如下：

| 维度 | `lens-metrics/kube-state-metrics` | `monitoring/kube-state-metrics` |
| --- | --- | --- |
| 形态 | Deployment，1 副本 | StatefulSet，1 副本，**没有 volumeClaimTemplates** → 其实完全无状态 |
| 版本 | `v2.0.0`（k8s.gcr.io 原版） | `v2.3.0`（`harbor.shopeemobile.com/shopee/` 自维护） |
| 资源 | 200m / 3000Mi limit | 4C / 8Gi，requests = limits（Guaranteed） |
| 探针 | readiness `/healthz:8080` | liveness `/healthz:8080` + readiness `:8081` |
| 关键 args | **无**（标签/注解策略取版本默认，业务标签默认不进指标） | 两条 allowlist：把 `application,cid,env,module,project` 与 `shopee.io*` 等业务标签/注解**放行**进指标（基数更高，但能按业务维度聚合） |
| 授权 | SA 同名，**RBAC `[待验证]`** | ClusterRole + ClusterRoleBinding，全集群 `[确认]` |
| Service 注解 | 有 `prometheus.io/scrape: "true"` → 被 Lens Prometheus 抓，`job="kube-state-metrics"` | **无**注解 → 不在 Lens 抓取范围 |

对象 YAML：[lens Deployment](yaml/kube-state-metrics-lens-deployment.yaml) · [lens Service](yaml/kube-state-metrics-lens-service.yaml) · [monitoring StatefulSet](yaml/kube-state-metrics-monitoring-statefulset.yaml) · [monitoring Service](yaml/kube-state-metrics-monitoring-service.yaml)

两个补充：

- **`StatefulSet` 不代表有状态**：没有 `volumeClaimTemplates`、`serviceName: ''`，它只是平台用 StatefulSet 管单副本的习惯。
- **同名 Service 会撞 `job`**：如果将来两个都被同一个 Prometheus 抓，`job` 都会是 `kube-state-metrics`，`instance` 才区分得开。现在不冲突，因为 `monitoring` 那个没在抓取范围内。

---

## 5. 本集群采集拓扑（谁该抓谁）

点名字直接打开对象 YAML（全部索引见 [`yaml/README.md`](yaml/README.md)）。

| 数据源 | 生产者 | 暴露 / 抓取入口 | 采集方 / `job` | 原始证据 |
| --- | --- | --- | --- | --- |
| 节点 OS | [`node-exporter` DS](yaml/node-exporter-daemonset.yaml)（247） | [svc `node-exporter`](yaml/node-exporter-service.yaml)：headless，`80→9100`，有 scrape 注解 | Lens Prometheus，`job="node-exporter"`（[service-endpoints](yaml/prometheus-scrape-jobs.yaml#L89)） | [workloads L1348](../evidence/workloads.yaml#L1348) · [services L4033](../evidence/services.yaml#L4033) |
| 容器 cgroup | **kubelet 内嵌** cadvisor（无独立对象） | `https://node:10250/metrics/cadvisor`（[job 定义](yaml/prometheus-scrape-jobs.yaml#L45)） | Lens Prometheus，`job="kubernetes-cadvisor"` | [cm L78](../evidence/cm-lens-metrics.yaml#L78) |
| 容器 cgroup | [`shopee-cadvisor` DS](yaml/shopee-cadvisor-daemonset.yaml) | [svc `shopee-cadvisor-prometheus`](yaml/shopee-cadvisor-prometheus-service.yaml)：hostNetwork `:9189`，**无** scrape 注解 | 非 Lens Prometheus（采集方 `[待验证]`） | [workloads L2132](../evidence/workloads.yaml#L2132) · [services L4860](../evidence/services.yaml#L4860) |
| K8s 对象 | ksm [`Deployment`](yaml/kube-state-metrics-lens-deployment.yaml)（`lens-metrics`，8080） | [svc `kube-state-metrics`](yaml/kube-state-metrics-lens-service.yaml)：有 scrape 注解 | Lens Prometheus，`job="kube-state-metrics"` | [workloads L4339](../evidence/workloads.yaml#L4339) · [services L3999](../evidence/services.yaml#L3999) |
| K8s 对象 | ksm [`StatefulSet`](yaml/kube-state-metrics-monitoring-statefulset.yaml)（`monitoring`，8080/8081） | [svc `kube-state-metrics`](yaml/kube-state-metrics-monitoring-service.yaml)：**无**注解 | 非 Lens Prometheus | [workloads L5925](../evidence/workloads.yaml#L5925) · [services L4829](../evidence/services.yaml#L4829) |
| API server | 集群内置（无 Pod） | `default/kubernetes:https`（[job 定义](yaml/prometheus-scrape-jobs.yaml#L8)） | Lens Prometheus，`job="apiserver"` | [cm L26](../evidence/cm-lens-metrics.yaml#L26) |
| etcd | `etcd-scraper-proxy`（`kube-system`；只在 job 配置里出现，pods 摘要中未见） | [job 定义](yaml/prometheus-scrape-jobs.yaml#L74)：`role: pod` + label `component=etcd-scraper-proxy` | Lens Prometheus，`job="etcd"` | [cm L112](../evidence/cm-lens-metrics.yaml#L112) |

**服务发现的边界**（`cm-lens-metrics.yaml`）：[快照]

- `kubernetes-service-endpoints` 与 `kubernetes-pods` 两个 job 的 `namespaces` 都**只写死 `lens-metrics`**；
- 所以「暴露了 metrics 端口」不等于「被它抓」——注解和命名空间两个条件缺一不可；
- `kubelet` / `kubernetes-cadvisor` 走 `role: node`，不受命名空间限制。

---

## 6. 排障手册：指标没有了，按链路倒着查

### 6.1 链路

```
① 生产者进程活着 → ② 端口监听/端点 200 → ③ 被服务发现选中 → ④ relabel 后 target 正确
→ ⑤ 采集端（Prometheus）自己活着 → ⑥ 存储/查询 → ⑦ 规则/告警真的发出去
```

本集群在 ⑤ 就断了（Prometheus Pending + data 卷 FailedMount）。[快照]

### 6.2 常用只读检查

```bash
# ② 指标能不能出来（走 apiserver 代理，需要 get services/proxy 权限）
kubectl -n monitoring get --raw \
  "/api/v1/namespaces/monitoring/services/kube-state-metrics:8080/proxy/metrics" | grep -c '^kube_'

# ③ 有没有被发现的资格（注解 + namespace）
kubectl -n monitoring get svc kube-state-metrics -o jsonpath='{.metadata.annotations}'

# ⑤ 采集端自己是否就绪
kubectl -n lens-metrics get deploy,sts,pods

# ⑦ 规则是否加载、是否配置了 alerting
kubectl -n lens-metrics get cm prometheus-rules -o yaml | head -40
```

> 本快照只用过 `kubectl get`；上面几条带 `--raw` / `jsonpath` 的需要相应权限，本次 `[待验证]`。

### 6.3 三个「看起来正常但没数据」的坑

| 坑 | 表现 | 原因 |
| --- | --- | --- |
| 有 RBAC ≠ 有指标 | ClusterRole 很宽，但查不到 `kube_role_*` | 资源不在 `--resources` / 二进制不支持 |
| 有 Service ≠ 被采集 | 端口通、Pod Ready，Prometheus 里没 target | 缺注解，或不在 job 的 namespace 白名单 |
| 有规则 ≠ 有告警 | `prometheus-rules` 里规则齐全 | 无 `alerting` 配置、无 `remote_write`、Prometheus 本身 Pending |

---

## 7. 自测

1. 为什么 kube-state-metrics 不需要 kubeconfig？
2. 要把 ksm 的权限限制到单个 namespace，改哪个对象？
3. 样本上的 `job="kube-state-metrics"` 是谁加的？
4. `container_cpu_usage_seconds_total` 在本集群来自哪个入口？
5. `StatefulSet` 是否意味着这个 ksm 有状态？
6. ClusterRole 里有 RBAC 对象读权限，是否说明会有 `kube_role_*` 指标？
7. 想算「容器 CPU 利用率」，limit 和 usage 分别来自哪个组件？

<details>
<summary>答案</summary>

1. client-go 用 `InClusterConfig`：环境变量 `KUBERNETES_SERVICE_HOST/PORT` + `/var/run/secrets/kubernetes.io/serviceaccount/{token,ca.crt}`。
2. 把 `ClusterRoleBinding` + `ClusterRole` 换成 namespace 级的 `RoleBinding` + `Role`，并给 ksm 加 `--namespaces` 限定。
3. Prometheus 的 relabel：`source_labels: [__meta_kubernetes_service_name] → target_label: job`。
4. kubelet 的 `https://节点:10250/metrics/cadvisor`（`job="kubernetes-cadvisor"`），不是 9189。
5. 不意味着：没有 `volumeClaimTemplates`，`serviceName` 为空，进程本身无状态。
6. 不说明：RBAC 只决定能读；上游没有 RBAC 对象指标族。
7. limit 来自 cadvisor 读的 cgroup（`container_spec_*`）；usage 来自 cadvisor 的 `container_cpu_usage_seconds_total` 做 `rate`。ksm 只给 spec 里的 request/limit。

</details>

---

## 8. 证据边界与待验证清单

**已确认**

- 三个工作负载、两个 Service、Prometheus 抓取配置与 15s 间隔；Lens Prometheus 无 `remote_write` / `alerting`。[快照]
- `monitoring` ksm 的 SA + ClusterRole + ClusterRoleBinding 及规则清单。[确认]
- Lens Prometheus 当前 Pending，有 data 卷 FailedMount 事件。[快照]

**待验证**

- `[待验证]` `monitoring` ksm 实际 `/metrics` 的指标族清单（需 curl/exec）。
- `[待验证]` `lens-metrics` ksm 的 RBAC（10-19 快照里 `rolebindings/clusterrolebindings` 查询被 Forbidden）。
- `[待验证]` 9189 的 `shopee-cadvisor` 到底被哪套 Prometheus 抓、是否导出 `container_spec_*`。
- `[待验证]` 是否有其他进程复用 `monitoring/kube-state-metrics` 这个 SA。
- `[待验证]` `etcd-scraper-proxy` 是否在运行：10-19 的 Pod 摘要里没有它，`job="etcd"` 可能没有 target。
- `[待验证]` v2.3 的默认 `--resources` 清单（本集群未显式设置）。

**未做的事**：没有 exec、没有读 Secret、没有端口探测、没有修改任何集群对象。
