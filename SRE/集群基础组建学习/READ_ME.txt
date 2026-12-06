打开 report.html 阅读。evidence/ 为脱敏后的 GET 证据；YAML 由 API 返回 JSON 等价转换，去除 managedFields 与历史 apply 配置。query-audit.json 记录 GET 命令、时间与远端错误。未读取 Secret，未修改集群。
已检查 YAML 可解析、页面锚点与内部文件链接、组件数量和敏感值脱敏。自动浏览器限制 file://，没有完成渲染预览。详细结果见 validation.json。
补充：第 03 章「网络与 DNS」的详细展开见 网络与DNS.md（原理 → 本集群证据 → 端到端链路 → 排障手册 → 自测）。
补充：本集群 DNS / NodeLocal 的现状说明（含 2026-11-23 实测、YAML 抽取、风险与变更手册）见 dns-nodelocal/README.md。
补充：kube-proxy iptables 模式的对照、规则链与切换实验见 kube-proxy-iptables/README.md。
补充：指标采集链路（node-exporter / cAdvisor / kube-state-metrics，含 RBAC 授权链与「权限≠指标」）见 metrics-exporters/README.md。
补充：cert-manager 证书续期链路（Certificate / ClusterIssuer / acme-dns / 公网 DNS-01）的逐层解释、现状诊断与补证清单见 cert-manager-lease/README.md。
补充：cert-manager 的系统学习（TLS/ACME 原理）、本集群资源地图、续期排障与迁移手册见 cert-manager/README.md；333 个资源的 YAML 索引与提取工具见 cert-manager/yaml-index.md。
补充：第一次接触 TLS / ACME，建议先读 cert-manager/tls-acme-primer.md（零基础版，含完整走查与协议速查卡）；系统版是 cert-manager/tls-acme-from-scratch.md。
补充：cert-manager 的实际修复步骤（只读检查 → 验证 target/auth → 单域名 canary → 逐张放量 → 回滚）见 cert-manager/cert-manager-repair-guide.md。
