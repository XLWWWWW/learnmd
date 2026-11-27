# YAML 索引

这些文件是从 `../evidence/`（2026-10-19 的 `kubectl get` 快照）中抽取的**原始对象的等价 YAML**，只保留对象本身，未做字段裁剪。

| 文件 | kind | name | 来源 |
| --- | --- | --- | --- |
| `node-local-dns-daemonset.yaml` | DaemonSet | `node-local-dns` | `workloads.yaml` |
| `node-local-dns-configmap.yaml` | ConfigMap | `node-local-dns` | `cm-kube-system.yaml` |
| `node-local-dns-service.yaml` | Service | `node-local-dns` | `services.yaml` |
| `kube-dns-service.yaml` | Service | `kube-dns` | `services.yaml` |
| `kube-dns-endpoints.yaml` | Endpoints | `kube-dns` | `dns-endpoints.yaml` |
| `kube-dns-upstream-service.yaml` | Service | `kube-dns-upstream` | `services.yaml` |
| `kube-dns-upstream-endpoints.yaml` | Endpoints | `kube-dns-upstream` | `dns-endpoints.yaml` |
| `coredns-deployment.yaml` | Deployment | `coredns` | `workloads.yaml` |
| `coredns-configmap.yaml` | ConfigMap | `coredns` | `cm-kube-system.yaml` |
| `coredns-pod-sample.yaml` | Pod | `coredns-*` | `coredns-pods.yaml` |
| `kube-proxy-daemonset.yaml` | DaemonSet | `kube-proxy` | `workloads.yaml` |
| `kube-proxy-configmap.yaml` | ConfigMap | `kube-proxy` | `cm-kube-system.yaml` |

> 注意：
>
> - 文件头有 `# source:` / `# collected:` 注释，标明来源与时间；
> - `status` 字段保留快照当时的值（副本数、Ready 数等），不代表当前状态；
> - 10-19 快照之后，CoreDNS Pod 有过重建（IP 变化），以 11-23 实测为准。
