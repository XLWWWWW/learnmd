# YAML 索引（cert-manager 续期链路）

这些文件是从 [`../evidence/`](../evidence/) 的 **2026-10-19 `kubectl get -o yaml` 快照**中抽取的**单个对象**，用于和正文逐段对照。

- 抽取脚本：[`../tools/extract_yaml.rb`](../tools/extract_yaml.rb)（可重跑）。
- 头注释标明了 `source` / `object`；`metadata.managedFields` 已去除，其余字段（包括 snapshot 当时的 `status`）未裁剪。
- 两个 webhook 配置里的 `clientConfig.caBundle` 是 cainjector 注入的超长 base64，已替换为占位符；原始值见 [`evidence/webhooks.yaml`](../../evidence/webhooks.yaml)。

| 文件 | kind | 对象 | 来源 |
| --- | --- | --- | --- |
| `certificate-crdb-tenant-ui-crdb.yaml` | Certificate | `crdb-tenant/ui-crdb` | `certificates.yaml` |
| `certificate-reposilite-reposilite.yaml` | Certificate | `reposilite/reposilite` | `certificates.yaml` |
| `certificate-shopee-operating-coder.yaml` | Certificate | `shopee-operating/coder` | `certificates.yaml` |
| `certificate-shopee-operating-mattermost.yaml` | Certificate | `shopee-operating/mattermost` | `certificates.yaml` |
| `certificate-shopee-operating-n8n.yaml` | Certificate | `shopee-operating/n8n` | `certificates.yaml` |
| `certificate-shopee-operating-proxy.yaml` | Certificate | `shopee-operating/proxy` | `certificates.yaml` |
| `certificate-shopee-operating-tooljet.yaml` | Certificate | `shopee-operating/tooljet` | `certificates.yaml` |
| `clusterissuer-letsencrypt.yaml` | ClusterIssuer | `letsencrypt` | `certificates.yaml` |
| `clusterissuer-letsencrypt-staging.yaml` | ClusterIssuer | `letsencrypt-staging` | `certificates.yaml` |
| `deployment-cert-manager.yaml` | Deployment | `cert-manager/cert-manager` | `workloads.yaml` |
| `deployment-cert-manager-cainjector.yaml` | Deployment | `cert-manager/cert-manager-cainjector` | `workloads.yaml` |
| `deployment-cert-manager-webhook.yaml` | Deployment | `cert-manager/cert-manager-webhook` | `workloads.yaml` |
| `deployment-acmedns.yaml` | Deployment | `cert-manager/acmedns` | `workloads.yaml` |
| `deployment-acmedns-coredns.yaml` | Deployment | `cert-manager/acmedns-coredns` | `workloads.yaml` |
| `service-acmedns.yaml` | Service | `cert-manager/acmedns` | `services.yaml` |
| `service-acmedns-coredns.yaml` | Service | `cert-manager/acmedns-coredns` | `services.yaml` |
| `service-cert-manager.yaml` | Service | `cert-manager/cert-manager` | `services.yaml` |
| `service-cert-manager-webhook.yaml` | Service | `cert-manager/cert-manager-webhook` | `services.yaml` |
| `ingressrouteudp-acmedns.yaml` | IngressRouteUDP | `cert-manager/acmedns` | `traefik-routes.yaml` |
| `configmap-acmedns.yaml` | ConfigMap | `cert-manager/acmedns` | `cm-cert-manager.yaml` |
| `configmap-acmedns-coredns.yaml` | ConfigMap | `cert-manager/acmedns-coredns` | `cm-cert-manager.yaml` |
| `mutatingwebhook-cert-manager.yaml` | MutatingWebhookConfiguration | `cert-manager-webhook` | `webhooks.yaml` |
| `validatingwebhook-cert-manager.yaml` | ValidatingWebhookConfiguration | `cert-manager-webhook` | `webhooks.yaml` |

> 注意：
>
> - 快照里的 `status` 是 2026-10-19 的状态，**不代表现在**；证书状态见 [`../evidence/certificates-status.md`](../evidence/certificates-status.md)。
> - `acmedns` 的 ConfigMap 里数据库密码已被原始采集流程脱敏为 `[REDACTED]`。
> - 这些 YAML 没有 Secret 内容；`acme-dns`、`letsencrypt-issuer-account-key`、`*-tls` 等 Secret 本次未读取。
