# 采集命令

| 证据 | 命令 |
| --- | --- |
| dummy 网卡与地址 | `ip addr show nodelocaldns` |
| 本地路由 | `ip route get 192.168.0.10` |
| 监听 socket | `ss -lntup \| grep 192.168.0.10:53` |
| .10 的 IPVS 项 | `cat /proc/net/ip_vs \| grep C0A8000A` |
| 完整 IPVS 表 | `cat /proc/net/ip_vs`（经 Job `338898100` 在 `10.188.69.12` 执行） |
| NodeLocal 配置 | `kubectl -n kube-system get ds node-local-dns -o yaml`（10-19 快照） |
| NodeLocal Corefile | `kubectl -n kube-system get cm node-local-dns -o yaml`（10-19 快照） |
| kube-dns / upstream | `kubectl -n kube-system get svc,ep kube-dns kube-dns-upstream`（10-19 快照） |
| CoreDNS | `kubectl -n kube-system get deploy coredns -o yaml`（10-19 快照） |

## 建议补采

```bash
# 最终 Corefile（挑几个不同节点）
kubectl -n kube-system exec <node-local-dns-pod> -- cat /etc/Corefile

# Pod 实际解析配置
kubectl exec -n default <pod> -- cat /etc/resolv.conf

# kubelet 配置
ps -ef | grep kubelet | grep -o -- '--cluster-dns=[^ ]*'
cat /var/lib/kubelet/config.yaml | grep -A2 clusterDNS

# 当前 Service / Endpoints
kubectl -n kube-system get svc kube-dns kube-dns-upstream node-local-dns -o yaml
kubectl -n kube-system get endpoints kube-dns kube-dns-upstream node-local-dns

# 缓存指标
curl -s http://192.168.0.10:9253/metrics | grep -E 'cache|forward|request'
```
