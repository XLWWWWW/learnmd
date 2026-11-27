# 证据文件索引

所有文件都是 2026-11-23 在节点 `10.188.69.12`（cls-94kdwxfj）采集/整理的，另有标注的除外。

| 文件 | 内容 | 来源 |
| --- | --- | --- |
| `2026-11-23-corefile-node-local-dns.txt` | NodeLocal 的 Corefile 模板（含占位符） | 用户提供；与 10-19 快照的 ConfigMap 一致 |
| `2026-11-23-ip-addr-nodelocaldns.txt` | `nodelocaldns` dummy 网卡与 `192.168.0.10/32` | 用户提供 |
| `2026-11-23-ip-route-get.txt` | `ip route get 192.168.0.10` → `local` | 用户提供 |
| `2026-11-23-ss-53.txt` | `node-cache` 监听 `.10:53` UDP/TCP | 用户提供 |
| `2026-11-23-ipvs-grep-10.txt` | `.10` 在 IPVS 里只有 NodePort（无 53） | 用户提供 |
| `ipvs-node-10.188.69.12.decoded.txt` | 该节点完整 IPVS 表（85 个 VS / 854 个 RS，十六进制已转十进制） | Job `338898100` 的 `cat /proc/net/ip_vs` |
| `ipvs-node-10.188.69.12.summary.md` | 上表的 VS/RS 数量汇总 | 由上一份生成 |
| `raw/ipvs-job-338898100.sanitized.log` | 原始附件（已脱敏 job runner / task id） | 用户提供的日志文件 |
| `node-local-dns-pods.txt` | 10-19 快照里的 NodeLocal Pod 列表（节点、镜像） | `pods-summary.txt` 过滤 |
| `coredns-pods.txt` | 10-19 快照里的 CoreDNS Pod 列表 | `pods-summary.txt` 过滤 |
| `other-cluster/*` | 另一集群的对照数据，**不要混入当前集群分析** | 用户提供 |

## 未采集（待补）

- 容器内最终 `/etc/Corefile`
- Pod 的 `/etc/resolv.conf`
- 节点 kubelet 的 `clusterDNS` 配置
- `kubectl get svc/endpoints -n kube-system kube-dns node-local-dns` 的当前输出
- `kubectl get svc -A -o wide | grep -w 192.168.0.10` 的输出（维护者已口头确认“没有其他 Service 用 .10”，但未保存原始输出）
- NodeLocal `:9253` 的缓存命中指标
- Service ClusterIP 迁移的审计日志

> 原始粘贴/附件在 [`../sources/`](../sources/README.md)；这里是整理后的版本。
