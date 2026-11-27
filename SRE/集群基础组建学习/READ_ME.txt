打开 report.html 阅读。evidence/ 为脱敏后的 GET 证据；YAML 由 API 返回 JSON 等价转换，去除 managedFields 与历史 apply 配置。query-audit.json 记录 GET 命令、时间与远端错误。未读取 Secret，未修改集群。
已检查 YAML 可解析、页面锚点与内部文件链接、组件数量和敏感值脱敏。自动浏览器限制 file://，没有完成渲染预览。详细结果见 validation.json。
补充：第 03 章「网络与 DNS」的详细展开见 网络与DNS.md（原理 → 本集群证据 → 端到端链路 → 排障手册 → 自测）。
补充：本集群 DNS / NodeLocal 的现状说明（含 2026-11-23 实测、YAML 抽取、风险与变更手册）见 dns-nodelocal/README.md。
