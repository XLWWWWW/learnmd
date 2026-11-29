# YAML 索引

两类来源：

- **拓扑对象**：从 [`../../evidence/`](../../evidence/) 的 10-19 `kubectl get` 快照里抽出的**原始对象等价 YAML**，只保留对象本身，未裁字段；
- **RBAC 对象**：2026-11-29 集群维护者提供，已脱敏。

## 1. 拓扑对象（10-19 快照）

| 文件 | kind | name | namespace | evidence 位置 |
| --- | --- | --- | --- | --- |
| [`node-exporter-daemonset.yaml`](node-exporter-daemonset.yaml) | DaemonSet | `node-exporter` | `lens-metrics` | `workloads.yaml` L1348–1457 |
| [`node-exporter-service.yaml`](node-exporter-service.yaml) | Service | `node-exporter` | `lens-metrics` | `services.yaml` L4033–4066 |
| [`kube-state-metrics-lens-deployment.yaml`](kube-state-metrics-lens-deployment.yaml) | Deployment | `kube-state-metrics` | `lens-metrics` | `workloads.yaml` L4339–4439 |
| [`kube-state-metrics-lens-service.yaml`](kube-state-metrics-lens-service.yaml) | Service | `kube-state-metrics` | `lens-metrics` | `services.yaml` L3999–4032 |
| [`kube-state-metrics-monitoring-statefulset.yaml`](kube-state-metrics-monitoring-statefulset.yaml) | StatefulSet | `kube-state-metrics` | `monitoring` | `workloads.yaml` L5925–6029 |
| [`kube-state-metrics-monitoring-service.yaml`](kube-state-metrics-monitoring-service.yaml) | Service | `kube-state-metrics` | `monitoring` | `services.yaml` L4829–4859 |
| [`shopee-cadvisor-daemonset.yaml`](shopee-cadvisor-daemonset.yaml) | DaemonSet | `shopee-cadvisor` | `monitoring` | `workloads.yaml` L2132–2267 |
| [`shopee-cadvisor-prometheus-service.yaml`](shopee-cadvisor-prometheus-service.yaml) | Service | `shopee-cadvisor-prometheus` | `monitoring` | `services.yaml` L4860–4886 |
| [`prometheus-scrape-jobs.yaml`](prometheus-scrape-jobs.yaml) | —（**摘录**） | 6 个 scrape job | `lens-metrics` | `cm-lens-metrics.yaml` L26/52/78/112/137/229 |

## 2. RBAC 对象（11-29 确认）

| 文件 | kind | name | namespace | 来源 |
| --- | --- | --- | --- | --- |
| [`ksm-monitoring-serviceaccount.yaml`](ksm-monitoring-serviceaccount.yaml) | ServiceAccount | `kube-state-metrics` | `monitoring` | `[确认]` 集群维护者提供 |
| [`ksm-monitoring-clusterrole.yaml`](ksm-monitoring-clusterrole.yaml) | ClusterRole | `kube-state-metrics` | 集群级 | `[确认]` 集群维护者提供 |
| [`ksm-monitoring-clusterrolebinding.yaml`](ksm-monitoring-clusterrolebinding.yaml) | ClusterRoleBinding | `kube-state-metrics` | 集群级 | `[确认]` 集群维护者提供 |

## 注意

- 每个文件头有 `# source:` / `# collected:` 注释；
- `status` 字段保留快照当时的值（副本数、Ready 数、条件），**不代表当前状态**；
- `prometheus-scrape-jobs.yaml` 是**摘录**，只含 `global` 和 6 个相关 job；完整配置（含全部告警规则文件）见 [`../../evidence/cm-lens-metrics.yaml`](../../evidence/cm-lens-metrics.yaml)；
- `lens-metrics` 那套 kube-state-metrics 的 RBAC `[待验证]`（10-19 查询被 Forbidden）；
- ServiceAccount 里的 `secrets` 只是引用名，没有读取 Secret 内容。
