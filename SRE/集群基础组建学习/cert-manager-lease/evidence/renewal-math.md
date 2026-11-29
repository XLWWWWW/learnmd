# renewalTime 的反推：7 张证都是“90 天有效期、第 60 天续期”

> 目的：用快照里的 `notBefore` / `notAfter` / `renewalTime` 反推 cert-manager 的默认续期规则，证明这套配置**没有显式 `renewBefore`**，走的是默认值。
> 数据：[`../../evidence/certificates.yaml`](../../evidence/certificates.yaml)。

## 1. 计算结果

| Certificate | notBefore | notAfter | 总有效期 | renewalTime | notBefore → renewalTime | renewalTime → notAfter |
| --- | --- | --- | --- | --- | --- | --- |
| `ui-crdb` | 2025-07-11T21:06:42Z | 2025-10-09T21:06:41Z | 90.00 天 | 2025-09-09T21:06:41Z | 60.00 天 | 30.00 天 |
| `reposilite` | 2025-07-28T19:12:57Z | 2025-10-26T19:12:56Z | 90.00 天 | 2025-09-26T19:12:56Z | 60.00 天 | 30.00 天 |
| `coder` | 2025-07-17T20:04:24Z | 2025-10-15T20:04:23Z | 90.00 天 | 2025-09-15T20:04:23Z | 60.00 天 | 30.00 天 |
| `mattermost` | 2025-07-23T02:38:58Z | 2025-10-21T02:38:57Z | 90.00 天 | 2025-09-21T02:38:57Z | 60.00 天 | 30.00 天 |
| `n8n` | 2025-07-13T04:58:12Z | 2025-10-11T04:58:11Z | 90.00 天 | 2025-09-11T04:58:11Z | 60.00 天 | 30.00 天 |
| `proxy` | 2025-07-11T05:48:00Z | 2025-10-09T05:47:59Z | 90.00 天 | 2025-09-09T05:47:59Z | 60.00 天 | 30.00 天 |
| `tooljet` | 2025-07-25T16:15:49Z | 2025-10-23T16:15:48Z | 90.00 天 | 2025-09-23T16:15:48Z | 60.00 天 | 30.00 天 |

七行完全同构，说明不是巧合，而是同一个默认规则。

## 2. 规则

`[原理]` cert-manager 的 Certificate 控制器在计算续期时间时：

```text
如果 spec.renewBefore 设置了：
    renewBefore = spec.renewBefore
否则：
    renewBefore = 证书实际有效期的 1/3

renewalTime = notAfter - renewBefore
```

对 Let's Encrypt 的 90 天证书：

```text
renewBefore = 90 天 / 3 = 30 天
renewalTime = notAfter - 30 天
            = notBefore + 60 天
```

表中 `notBefore → renewalTime` 全部是 60 天、`renewalTime → notAfter` 全部是 30 天，正好对应默认值。

## 3. 为什么是 2/3 而不是“到期前 7 天”

- 续期不是一次就能成功：DNS 传播、ACME 验证、限流、人工介入都可能拖时间；
- 留 1/3 的寿命（30 天）作为重试窗口，即使失败很多次也不至于把线上证书拖到过期；
- 本集群的实际情况正好说明“留 30 天也不够”：2025-09 开始续期，到 2025-10 全部过期，说明故障持续了整整一个续期窗口。

## 4. 如果显式设置 `renewBefore` 会怎样

例如：

```yaml
spec:
  renewBefore: 720h   # 30 天
```

效果与默认值几乎相同（90 天的 1/3 就是 30 天）。真正要更早续期，应该设更大的值，例如 `renewBefore: 1440h`（60 天，相当于第 30 天就续）。但**不建议**在没有解决 DNS-01 链路前调大：更早续期只会更早开始失败，不会提高成功率。

## 5. 一个容易混淆的点

`status.renewalTime` 是**上次签发时算出来的**，不是实时值。证书过期后，这个字段仍然停在旧值（本快照里都是 2025-09），不能拿它判断“下次什么时候续”；要看 `Issuing` 条件和 controller 日志。
