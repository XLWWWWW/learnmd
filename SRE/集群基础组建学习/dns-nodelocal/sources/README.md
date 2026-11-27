# 原始材料（未整理）

这里放的是**用户提供的原始文本/附件**，尽量保持粘贴时的原样（单行、无缩进、无转义处理），用于追溯。

| 文件 | 内容 | 来源 |
| --- | --- | --- |
| `2026-11-23-ip-addr-grep.raw.txt` | `ip addr \| grep 192.168.0.10` 的结果 | 对话粘贴 |
| `2026-11-23-verification-4parts.raw.txt` | dummy / 路由 / ss / ipvs 四项验证 | 对话粘贴 |
| `2026-11-23-corefile.raw.txt` | node-local-dns Corefile（未格式化） | 对话粘贴 |
| `2026-11-23-ondelete-rationale.raw.txt` | `OnDelete` + `Always` 的迁移背景 | 对话粘贴 |
| `338898100.log` | 节点 `10.188.69.12` 上 `cat /proc/net/ip_vs` 的原始 Job 日志 | 微信附件（原样复制，**未脱敏**） |
| `other-cluster/2026-11-23-kube-ipvs0-ip-addr.raw.txt` | 另一集群的 `ip addr`（kube-ipvs0） | 对话粘贴 |
| `other-cluster/2026-11-23-ipvs.raw.txt` | 另一集群的 `/proc/net/ip_vs` | 对话粘贴 |

> 和 `../evidence/` 的区别：
>
> - `sources/` = **原始粘贴/附件**，不保证格式；
> - `../evidence/` = 整理后的版本（补了命令、节点、日期、注释，IPVS 还做了十六进制解码）；
> - `../evidence/raw/ipvs-job-338898100.sanitized.log` 是同一份日志的**脱敏版**（job runner / task id 已替换）。
>
> `sources/` 里的日志是内部资料，同步到公开仓库前请确认访问范围。
