# 系统层面的 CPU 优化：六种手段的原理、边界与实战

> 本文对应的是「应用已经写得差不多、机器也够用，但 CPU 还是不稳/不均/不划算」这一类问题。
> 六种手段：**CPU 绑定、CPU 独占、优先级调整、cgroups 资源限制、NUMA 优化、中断负载均衡**。
> 先给结论：**它们大多不是"提升算力"，而是"把算力用得更确定"**。真正缺算力时，扩容、降负载、改算法永远排在前面。
>
> 读法：第 0~1 节速览并建立判断标准；第 2~7 节是六种手段的原理、命令、案例和坑；第 8~11 节是组合实战、验证方法、反模式和速查表。
> 观测工具（mpstat/pidstat/iostat/sar 等）的详细用法见 [日常问题积累.md](日常问题积累.md) 第 25 章。

---

## 0. 先给结论：六种手段到底解决什么

| 手段 | 一句话 | 真正解决的问题 | 解决不了的问题 | 主要代价 | 验证指标 |
| --- | --- | --- | --- | --- | --- |
| CPU 绑定 | 进程只准在指定核上跑 | 缓存局部性、减少迁移、隔离干扰 | 单核性能不足、算法慢 | 负载不均、弹性下降 | `cpu-migrations`、cache-misses、P99 |
| CPU 独占 | 这些核只给指定进程用 | 尾延迟、确定性、抗干扰 | 自身线程打架 | 核数浪费、编排复杂 | 抖动、IRQ 分布、`nvcswch/s` |
| 优先级调整 | 争抢时按权重分配 | 核心业务优先拿到 CPU | 绝对算力不足、IO 慢 | 低优先级饿死、优先级反转 | `nvcswch/s`、各 cgroup 的 CPU 时间 |
| cgroups 限制 | 给进程/容器设上限与权重 | 防止跑飞、混部隔离 | 提升性能 | CFS throttling 造成长尾 | `nr_throttled`、`cpu.pressure` |
| NUMA 优化 | 让 CPU 尽量访问本地内存 | 内存延迟、跨 socket 带宽 | 内存容量不足 | 绑死导致 OOM/swap | `numastat`、远程访问占比 |
| 中断负载均衡 | 把 IRQ/软中断摊到多核 | 单核被中断打满 | 协议栈/应用本身的问题 | 配置复杂、cache 抖动 | `%si`、`/proc/softirqs` |

**优化顺序（很重要）**：

1. **先定位**：CPU 时间是花在 `us`、`sy`、`si`、`wa` 还是 `steal`？是一个核满还是全部核满？
2. **先减工作量**：算法、缓存、批量、连接复用、减少系统调用、减少锁竞争。
3. **再谈并行与扩容**：线程模型、水平扩容。
4. **最后才是系统级手段**：绑核、独占、优先级、限制、NUMA、中断。
5. **必须回归验证**：固定压测、看 P99/P999、看迁移和 throttle，不看"感觉快了"。

> 一句话记忆：**绑定和独占管"在哪跑"，优先级和 cgroups 管"跑多少"，NUMA 管"内存在哪"，中断均衡管"谁来打断"**。

---

## 1. 前置知识：不搞懂这四点，绑核就是玄学

### 1.1 每个 CPU 有自己的 runqueue

Linux CFS 是 per-CPU runqueue。任务在哪个核上运行，由调度器的负载均衡决定，任务迁移是常态而不是异常。迁移本身不贵，贵的是**迁移之后缓存全冷**：

- L1/L2 是 per-core 的，任务换核等于把热数据全丢掉；
- TLB 可能要重新填充；
- 分支预测器状态丢失；
- 跨 NUMA node 时，连内存访问都变远。

所以绑核的本质是：**用调度灵活性，换缓存局部性和可预测性**。

### 1.2 nice 是"权重"，不是"上限"

CFS 按权重比例分配 CPU 时间。nice 每降一级，权重大约变为原来的 1.25 倍；`nice -20` 与 `nice 19` 的权重比约为 **5900:1**。但注意：

- 系统空闲时，`nice 19` 的进程照样能跑满 CPU；
- 只有**发生争抢**时，nice 才有意义；
- nice 对 IO 完全无效，对实时任务也无效。

### 1.3 NUMA：内存不在"一个池子"里

多路服务器上，每个 socket 有自己的内存控制器。CPU 访问本地 node 的内存快，访问另一个 node 的内存要过互连（UPI/Infinity Fabric），延迟通常高 **1.5~2 倍**，带宽还受互连限制。

关键点：**Linux 默认的 first-touch 策略**——内存页分配在"第一次写它的那个 CPU"所在的 node。这意味着：

- 只绑 CPU 不绑内存，可能让进程的 CPU 在 node0、内存却在 node1；
- 多线程程序如果不控制，堆会自然散布在两个 node 上。

### 1.4 中断也是 CPU 开销

硬中断（网卡、磁盘）和软中断（NET_RX/NET_TX、TIMER、RCU、SCHED）都跑在某个具体的 CPU 上。**网卡收包的中断打在哪个核，协议栈就在哪个核跑**。单队列网卡 + 默认亲和性，很容易把 CPU0 打满，而其他核闲着。

### 1.5 先分清"不够"和"不均"

| 现象 | 更像 | 先做什么 |
| --- | --- | --- |
| 所有核 `%us` 都高，`r` 远大于核数 | 算力不够 | 扩容 / 降负载 / 优化算法 |
| 个别核 100%，其他核低 | 不均 | 绑核、中断均衡、检查单线程瓶颈 |
| `%sy` 高 | 系统调用、锁、中断 | `perf`、`strace`、检查中断 |
| `%si` 高 | 网络软中断 | 多队列、RPS、IRQ 亲和性 |
| `%steal` 高 | 宿主机争抢（云） | 换规格/换宿主机，优化无效 |
| `nvcswch/s` 高 | CPU 争抢 | 隔离、限流、加核 |
| `cswch/s` 高 | 主动让出（锁/IO/sleep） | 查锁竞争和 IO，不是绑核 |
| `%wa` 高 | IO 等待 | 查磁盘/NFS，不是 CPU |

---

## 2. CPU 绑定：把进程钉在核上

### 2.1 原理

通过 `sched_setaffinity(2)` 设置任务的 CPU 亲和性掩码（`cpus_allowed`）。设置后，调度器只会在掩码内的 CPU 上调度该任务，负载均衡也不会把它挪走。

收益来自三处：

1. **缓存复用**：同一份数据反复在同一个核的 L1/L2 上命中；
2. **减少迁移**：省掉迁移本身和迁移后的 cache/TLB 冷启动；
3. **减少干扰**：把不同业务、日志采集、监控 agent 错开到不同核。

### 2.2 操作

```bash
# 1. 先认清拓扑：哪个 CPU 属于哪个 socket / node / 物理核
lscpu -e
lscpu | grep -i numa

# 2. 看当前亲和性（$$ 是当前 shell 的 PID）
taskset -pc $$

# 3. 启动时绑定
taskset -c 0-3 ./app

# 4. 运行中修改（注意 -a：对所有线程生效）
taskset -apc 0-3 1234

# 5. 验证
grep Cpus_allowed_list /proc/1234/status
```

> **坑**：不加 `-a` 时，`taskset -p` 只改主线程。对于 Nginx、Java 这类多线程进程，必须用 `taskset -ap`，否则看起来绑了、实际只有主线程在绑定的核上。

systemd 服务：

```ini
[Service]
# 亲和性（等价于 taskset）
CPUAffinity=0-3
# 只允许使用这些 CPU（cgroup cpuset，作用域更彻底；依赖 cgroup v2）
AllowedCPUs=0-3
```

> `CPUAffinity` 是进程级亲和性；`AllowedCPUs` 是 cgroup cpuset，连子进程和线程一起限制。两者可以配合使用，但别写出互相矛盾的配置。

Kubernetes 里不直接写 `taskset`，而是靠 **CPU Manager 的 static 策略**分配 cpuset（见第 3 节）。

### 2.3 什么时候值得绑

适合：

- 长时间运行、线程数固定的服务（Nginx worker、Redis、网关、Java 业务）；
- 单机多实例，需要把实例错开，避免互相抢同一个核；
- 有明确的热点数据、缓存命中率对性能影响大；
- 需要把**业务线程**和**中断/日志/监控**分开。

不适合：

- 负载波动很大、需要弹性伸缩；
- 线程数远大于核数（绑了也是自己排队）；
- 短生命周期任务（进程还没热起来就结束了）；
- 容器里由编排系统统一管理 CPU 的场景，手工 `taskset` 容易和 kubelet 打架。

### 2.4 工作案例：网关 P99 抖动

**现象**：16 核网关，Nginx 16 worker，平均 CPU 只有 45%，但 P99 从 20ms 抖到 45ms。

**排查**：

```bash
mpstat -P ALL 1 10        # 两个核 95%+，其余 30%~50%
pidstat -t -p <nginx-pid> 1   # worker 在核之间跳
pidstat -w 1              # nvcswch/s 偏高
perf stat -e cpu-migrations,cache-misses -p <pid> sleep 10
grep -E 'eth0|ens' /proc/interrupts   # 网卡中断集中在 CPU0/1
```

**结论**：worker 被调度器来回搬，缓存反复失效；同时网卡中断和 worker 抢同一批核。

**处置**：

- worker 绑 `0-11`；
- 网卡 IRQ 绑 `12-13`（与 worker 隔离）；
- 日志采集绑 `14-15`，并降优先级；
- 打开 keepalive，减少连接建立开销。

**验证**：同压力下 `cpu-migrations` 下降一个数量级，P99 45ms → 30ms 左右（示意数据）。

### 2.5 绑核的常见坑

| 坑 | 说明 | 正确做法 |
| --- | --- | --- |
| 绑太窄 | 16 线程绑 2 核，等于自己造了一个瓶颈 | 绑定的核数 ≥ 并发线程数，或留出余量 |
| 绑太散 | `0,4,8,12` 看起来均匀，可能跨 node | 先看 `lscpu -e` 的 NODE 列，按 node 成组绑 |
| 忽略超线程 | 绑到同一物理核的两个 HT，吞吐可能不如两个物理核 | 看 `CORE` 列，避免把重负载放在兄弟核 |
| 只绑主线程 | `taskset -p` 默认只改主线程 | 用 `taskset -ap` |
| 容器里用宿主机编号 | 容器内 `taskset` 的 CPU 编号是宿主机视角 | 用 cpuset 限制，别在容器里手工绑 |
| 绑完不管运行时 | JVM/Go 仍按"看到的核数"起线程 | JVM：`-XX:ActiveProcessorCount=N`；Go：设置 `GOMAXPROCS`（新版本会感知 cgroup） |
| 绑核后不再监控 | 流量上涨后绑定的核先饱和 | 对绑定核单独做 CPU 水位告警 |

---

## 3. CPU 独占：比绑定更彻底

### 3.1 绑定 vs 独占

| | CPU 绑定 | CPU 独占 |
| --- | --- | --- |
| 语义 | 我的任务只在这些核上跑 | 这些核**只**给我的任务跑 |
| 其他进程 | 仍然可以被调度到这些核 | 不允许（尽量） |
| 内核线程/中断 | 不受影响 | 尽量避开 |
| 实现 | `sched_setaffinity` | cpuset + 隔离 + `isolcpus` |
| 目的 | 局部性 | 确定性、低抖动 |

一句话：**绑定是"我不去别处"，独占是"别人别来"**。只做绑定不做独占，隔壁的日志采集照样能挤上你的核。

### 3.2 三种实现方式

#### 方式 A：cgroup cpuset（最常用，容器友好）

cgroup v1：

```bash
# 创建 cpuset，分配 CPU 4-7 和 node0 的内存
mkdir /sys/fs/cgroup/cpuset/latency
echo 4-7 > /sys/fs/cgroup/cpuset/latency/cpuset.cpus
echo 0   > /sys/fs/cgroup/cpuset/latency/cpuset.mems
# 关闭该 cpuset 的负载均衡，形成独占
echo 0   > /sys/fs/cgroup/cpuset/latency/cpuset.sched_load_balance
# 把进程放进去
echo <pid> > /sys/fs/cgroup/cpuset/latency/tasks
```

> 注意：祖先 cpuset 如果仍然对这些 CPU 开启负载均衡，隔离就不彻底。生产上更推荐用 v2 的 `cpuset.cpus.partition=isolated`，语义更明确。

cgroup v2（新内核）：

```bash
mkdir /sys/fs/cgroup/latency
echo "+cpuset" > /sys/fs/cgroup/cgroup.subtree_control
echo "4-7" > /sys/fs/cgroup/latency/cpuset.cpus
echo "0"   > /sys/fs/cgroup/latency/cpuset.mems
# 标记为隔离分区：不参与负载均衡
echo "isolated" > /sys/fs/cgroup/latency/cpuset.cpus.partition
cat /sys/fs/cgroup/latency/cpuset.cpus.partition   # 应为 isolated
```

> v2 的 `isolated` 分区通常还需要配合 `cpuset.cpus.exclusive`（新内核才有），并且这些 CPU 不能同时被兄弟 cgroup 使用。不同发行版/内核版本行为有差异，上线前先在测试机确认 `cpuset.cpus.partition` 的实际值。

#### 方式 B：内核启动参数（真正的"整机级"隔离）

```bash
# /etc/default/grub 里的 GRUB_CMDLINE_LINUX，改完 update-grub && reboot
isolcpus=domain,managed_irq,4-7
nohz_full=4-7
rcu_nocbs=4-7
irqaffinity=0-3
```

| 参数 | 作用 |
| --- | --- |
| `isolcpus=4-7` | 调度器不主动往这些核上放任务（显式亲和仍可放） |
| `managed_irq` | 让内核把 managed IRQ 尽量避开隔离核 |
| `nohz_full=4-7` | 减少这些核上的时钟 tick，降低抖动 |
| `rcu_nocbs=4-7` | 把 RCU 回调搬到其他核，减少隔离核上的内核工作 |
| `irqaffinity=0-3` | 默认中断亲和性设到非隔离核 |

注意：

- **必须留 housekeeping 核**（这里 0-3），否则系统线程、RCU、定时器没地方跑；
- `isolcpus` 是静态配置，改完要重启；云主机/托管容器通常没有权限；
- 只 `isolcpus` 不做 `nohz_full`，隔离核上仍有周期性 tick，抖动只能降一部分；
- 这些参数和 cpuset 可以叠加，但不要互相覆盖。

#### 方式 C：Kubernetes 的 CPU Manager

```yaml
# kubelet 配置
cpuManagerPolicy: static
cpuManagerPolicyOptions:
  full-pcpus-only: "true"     # 避免只分到超线程兄弟中的一个
topologyManagerPolicy: single-numa-node
```

要点：

- 只有 **Guaranteed QoS + 整数 CPU request** 的 Pod 才能拿到独占 cpuset；
- 非 Guaranteed Pod 共用共享池，可能被调度到任何非保留核；
- 必须用 `--reserved-cpus`（或配置项 `reservedSystemCPUs`）给系统和运行时留核，并配 `kubeReserved` / `systemReserved`；否则 kubelet、容器运行时、CNI 会和业务抢核；
- 开了 static 策略后，节点可分配资源会变少，调度器可能认为"资源不足"，要同步调整容量规划。

### 3.3 工作案例：Redis 备份时的尾延迟

**现象**：Redis 单实例，平时 P99.9 5ms；每天凌晨备份窗口 P99.9 冲到 200ms，业务超时。

**排查**：

- `pidstat -t` 看到 `redis-server` 的 fork 子进程和 AOF rewrite 在跑；
- 同机还有日志轮转、备份脚本；
- `mpstat` 显示 Redis 所在核被其他进程周期性抢占；
- `pidstat -w` 的 `nvcswch/s` 在备份窗口飙升。

**处置**：

- 4 个核 `isolcpus=4-7 nohz_full=4-7 rcu_nocbs=4-7`；
- Redis 通过 cpuset 独占 `4-7`；
- 备份/日志任务绑 `0-3`，并 `nice 19`；
- 关闭透明大页（THP）避免 fork 时的额外延迟（与 CPU 优化配合）。

**验证**：备份窗口 P99.9 回落到 8ms 以内，`/proc/interrupts` 确认中断没有落在 4-7。

> 云主机上改不了内核参数时，退而求其次：用 cgroup cpuset + 业务侧错峰 + 限制备份进程的 CPU 配额，效果会打折但仍有收益。

### 3.4 独占的坑

| 坑 | 后果 | 规避 |
| --- | --- | --- |
| 没留 housekeeping 核 | 系统线程/RCU 挤在隔离核，抖动反而更大 | 至少留 1~2 个核 |
| 隔离核仍收中断 | 独占失效 | `managed_irq`、`irqaffinity`、手动 IRQ 亲和性 |
| 独占核上线程数 > 核数 | 自己和自己抢 | 线程数 ≤ 核数，或留一个核做调度余量 |
| cpuset 与 taskset 冲突 | 实际生效的是交集，排查时容易误判 | 只保留一层控制 |
| 容器里 `cpuset.cpus` 和 `cpuset.mems` 只设一个 | 内存仍可能跨 node | 两个都设 |
| 独占比例过高 | 整机利用率低，成本上升 | 只对延迟敏感组件独占，其余共享 |

---

## 4. 优先级调整：争抢时谁先拿 CPU

### 4.1 nice 的机制

- 范围 `-20 ~ 19`，默认 `0`；
- 数值越小优先级越高；
- 普通用户只能调高 nice 值（降优先级），调负值需要 root 或 `CAP_SYS_NICE`；
- 子进程继承父进程的 nice；
- CFS 按权重分配，权重表大致是每级 1.25 倍，`-20` 与 `19` 相差约 5900 倍。

**关键认知**：nice 不是配额，不限制上限。系统空闲时，低优先级任务照样跑满；系统饱和时，nice 只是决定"谁多拿一点"。

### 4.2 操作

```bash
# 启动时降优先级
nice -n 10 ./batch-job

# 调整运行中的进程
renice -n 10 -p 1234
renice -n 5  -g 5678        # 进程组

# 查看
ps -eo pid,ni,pri,comm | grep batch
```

实时优先级（慎用）：

```bash
chrt -p 1234                # 查看调度策略和优先级
chrt -f -p 50 1234          # SCHED_FIFO，优先级 1-99
```

> RT 任务会**无条件抢占**所有 CFS 任务。一旦写死循环，sshd、监控、日志全部饿死，只能重启。必须配合 `kernel.sched_rt_runtime_us`（默认 950000/1000000，即 95%）或 cgroup 的 RT bandwidth 限制。生产上能用 cgroup 权重解决，就不要用 RT。

cgroup 权重（推荐）：

```bash
# cgroup v2：只影响争抢比例，不设上限
echo 50 > /sys/fs/cgroup/app/cpu.weight     # 默认 100
```

systemd：

```ini
[Service]
Nice=10
CPUWeight=50          # 等价于 cpu.weight
CPUQuota=200%         # 硬上限，2 个核
```

### 4.3 工作案例：日志采集抢在线服务

**现象**：8 核机器上跑在线 API + Filebeat + node_exporter。流量高峰时 API P99 从 80ms 涨到 150ms，但整机 CPU 只有 70%。

**排查**：

- `pidstat -u 1`：API 350%，Filebeat 120%，node_exporter 30%；
- `pidstat -w`：API 的 `nvcswch/s` 明显上升；
- Filebeat 是突发型负载，峰值时和 API 抢同一批核。

**处置**：

- Filebeat 降为 `nice 19`，`CPUWeight=10`；
- Filebeat 绑到 `6-7`，API 绑 `0-5`；
- 限制 Filebeat 读文件的批量大小，降低突发。

**结果**：API P99 回到 85ms；Filebeat 采集延迟从 1s 变成 3s，业务可接受。

**注意**：如果瓶颈是磁盘 IO，nice 没用，要用 `ionice` 或 blkio 控制器。

### 4.4 优先级的坑

| 坑 | 说明 |
| --- | --- |
| 以为 nice 能限流 | 它只改权重，不设上限 |
| 对 IO 用 nice | 无效，用 `ionice` / cgroup io 控制器 |
| 对 RT 任务用 nice | 无效，RT 不受 CFS 权重影响 |
| 优先级反转 | 低优先级进程持有锁，高优先级进程等锁；mutex 不会因为 nice 自动继承 |
| 把数据库降 nice | 数据库通常是核心依赖，降优先级会放大尾延迟 |
| 容器里调负 nice | 通常没有 `CAP_SYS_NICE`，会失败 |
| 只调进程不调线程 | 多线程程序里，线程可以各自有 nice；用 `-t` 观察 |

---

## 5. 为进程设置资源限制：cgroups

### 5.1 两个维度：保底和上限

| 维度 | cgroup v1 | cgroup v2 | 语义 |
| --- | --- | --- | --- |
| 权重（争抢比例） | `cpu.shares` | `cpu.weight` | 只在争抢时按比例分配，不是保底 |
| 上限（配额） | `cpu.cfs_quota_us` + `cpu.cfs_period_us` | `cpu.max` | 硬上限，超了就 throttle |
| 统计 | `cpu.stat` | `cpu.stat` | `nr_periods` / `nr_throttled` / `throttled_usec` |
| 压力 | 无 | `cpu.pressure` | PSI，反映真实排队 |

**份额用权重（只在争抢时生效），上限用配额（硬截断），两者不是一回事。**

### 5.2 操作

```bash
# cgroup v2
mkdir /sys/fs/cgroup/order
echo "+cpu" > /sys/fs/cgroup/cgroup.subtree_control
echo "200000 100000" > /sys/fs/cgroup/order/cpu.max   # 2 核（quota/period，单位 us）
echo 50 > /sys/fs/cgroup/order/cpu.weight
cat /sys/fs/cgroup/order/cpu.stat
```

```bash
# cgroup v1
mkdir /sys/fs/cgroup/cpu/order
echo 200000 > /sys/fs/cgroup/cpu/order/cpu.cfs_quota_us
echo 100000 > /sys/fs/cgroup/cpu/order/cpu.cfs_period_us
echo 512   > /sys/fs/cgroup/cpu/order/cpu.shares
```

systemd：

```bash
systemctl set-property order.service CPUQuota=200% CPUWeight=50
systemd-cgtop
```

Kubernetes：`requests.cpu` → `cpu.weight`（按节点可分配量换算），`limits.cpu` → `cpu.max`。

### 5.3 CFS throttling：最容易被忽略的长尾来源

CFS 的配额是按 period（默认 100ms）结算的：

- 一个 period 内，cgroup 用完了 quota；
- 该 cgroup 的**所有线程**被 throttle，直到下一个 period 开始；
- 即使此时机器完全空闲，也不能用。

结果就是：**平均 CPU 使用率不高，但请求会周期性卡顿**，卡顿上限接近一个 period（100ms）。这就是很多"CPU 没用满但 P99 很高"的元凶。

诊断：

```bash
cat /sys/fs/cgroup/order/cpu.stat
# nr_periods 10000
# nr_throttled 3200
# throttled_usec 96000000

cat /sys/fs/cgroup/order/cpu.pressure
```

Kubernetes 里对应 `container_cpu_cfs_throttled_periods_total / container_cpu_cfs_periods_total`，超过 10% 就值得看。

### 5.4 工作案例：容器 limit 导致 P99 毛刺

**现象**：订单服务容器 `limits.cpu=2`，压测 QPS 到 800 后 P99 从 40ms 涨到 300ms，但监控显示 CPU 使用率只有 60%。

**排查**：

- 容器 `cpu.stat`：`nr_throttled` 持续增长，`throttled_usec` 占比高；
- 应用是突发型：一次请求里有多段并行计算，几个线程同时抢配额，瞬间打满 2 核；
- 100ms 周期内前 40ms 用光配额，剩下 60ms 全部被 throttle。

**处置（按优先级）**：

1. 延迟敏感服务**只设 request，不设 limit**（或把 limit 提高到峰值的 1.5~2 倍）；
2. 必须设 limit 时，把 `cpu.max.burst` 打开，允许短时突发；
3. 把 period 调小（如 10ms），让 throttle 更平滑，但切换开销会上升；
4. 减少请求内的并行度，避免瞬时抢配额；
5. 检查 JVM GC 线程数，容器里按 limit 设置 `ActiveProcessorCount`。

**结果**：limit 从 2 提到 4、保留 request=2 后，`nr_throttled` 归零，P99 回到 55ms。

> 这个案例的教训：**"CPU 使用率不高"不能证明 CPU 够用**。限流场景下，使用率是被 quota 截断后的结果，不是需求。

### 5.5 cgroups 的坑

| 坑 | 后果 |
| --- | --- |
| `limits == requests` | 完全没有 burst 空间，稍一突发就 throttle |
| 只看平均值 | 看不到 100ms 粒度的 throttle |
| 父 cgroup 也有限制 | 子 cgroup 的配额再大也受父级约束 |
| 把 limit 当"性能优化" | 它只会限制，不会提升 |
| 容器内看到的 `cpu.stat` 是容器自己的 | 宿主机层面的争抢要看父级或节点指标 |
| v1 和 v2 字段混用 | 脚本/监控采集错指标 |
| 忘记 `cpuset.mems` | CPU 限制了，内存仍跨 node |

---

## 6. NUMA 优化：让 CPU 吃本地内存

### 6.1 原理

NUMA 机器上：

- 每个 node = 一组 CPU + 本地内存控制器；
- 本地访问延迟约 80~100ns，远程约 130~200ns；
- 跨 socket 带宽受互连限制，多核并发时更明显；
- 默认 first-touch：内存在第一次写入的 CPU 所在 node 分配。

所以 NUMA 优化就两件事：

1. **CPU 和内存绑在同一个 node**；
2. **尽量让每个线程访问自己 node 上的数据**。

### 6.2 观测

```bash
numactl --hardware          # node 数量、每个 node 的 CPU 和内存、距离矩阵
numastat -m                 # 各 node 的内存使用
numastat -p 1234            # 指定进程的本地/远程内存分布
lscpu | grep -i numa
cat /sys/class/net/eth0/device/numa_node   # 网卡挂在哪个 node
```

`numastat -p` 里重点看 `Numa_Hit`（本地命中）和 `Numa_Miss`（远程）。远程占比超过 10%~20% 就值得关注。

### 6.3 操作

```bash
# 绑定 CPU 和内存到 node0
numactl --cpunodebind=0 --membind=0 ./app

# 优先本地，本地不够时允许回退（比硬绑安全）
numactl --cpunodebind=0 --preferred=0 ./app

# 交错分配，适合带宽敏感、内存需求大于单 node 的场景
numactl --interleave=all ./app

# 查看进程当前的 mempolicy
numactl --show
```

容器里同时设置：

```bash
echo 0 > /sys/fs/cgroup/.../cpuset.mems
```

Kubernetes：

```yaml
topologyManagerPolicy: single-numa-node
```

配合 static CPU 策略，保证 Pod 的 CPU 和内存来自同一个 node。

### 6.4 自动 NUMA 平衡

```bash
cat /proc/sys/kernel/numa_balancing     # 1 = 开启（多数发行版默认开）
```

- 内核会周期性扫描、把热页迁移到访问它的 CPU 所在 node；
- 对长期运行、访问模式稳定的多线程程序有帮助；
- 但会带来 minor page fault、页迁移和短时抖动；
- 延迟极敏感的服务可以关掉，改为显式绑定。

### 6.5 工作案例：Java 服务 GC 抖动

**现象**：双路 32 核、256G 内存，JVM 堆 24G。GC 停顿平时 50ms，高峰期偶发 300ms；CPU 使用率并不高。

**排查**：

```bash
numastat -p <java-pid>
# node0: 本地命中 55%，node1: 45%（大量远程访问）
numactl --hardware
# node0/node1 各 128G，距离 10/21
```

**结论**：堆跨了两个 node，GC 线程和业务线程在访问远程内存；GC 线程越多，跨 node 带宽争抢越严重。

**处置**：

- 单实例绑 `node0`：`numactl --cpunodebind=0 --membind=0`，堆限制在 48G 以内；
- 或者起两个实例，每个实例绑一个 node；
- 关闭自动 NUMA 平衡，避免页迁移带来的额外抖动；
- 网卡在 node0，确认 IRQ 也落在 node0。

**结果**：远程访问占比降到 3%，GC 停顿 P99 从 300ms 降到 120ms。

### 6.6 NUMA 的坑

| 坑 | 后果 |
| --- | --- |
| 只绑 CPU 不绑内存 | CPU 在 node0，内存分配在 node1，比不绑更糟 |
| `--membind` 到单 node，但内存需求超过 node 容量 | OOM 或 swap |
| 盲目 `--interleave=all` | 延迟敏感型应用远程访问比例上升，尾延迟变差 |
| 忽略网卡 NUMA node | 跨 node DMA，网络延迟和带宽受损 |
| 忘记容器 `cpuset.mems` | 容器内 NUMA 绑定不生效 |
| 以为开了 `numa_balancing` 就不用管 | 自动平衡有开销，且不保证及时 |
| 云主机 vNUMA 与物理拓扑不一致 | 按 `lscpu` 看到的拓扑为准，别照搬物理机经验 |

---

## 7. 中断负载均衡：别让一个核被网卡打满

### 7.1 硬中断与软中断

- **硬中断**：网卡收到包 → 触发 IRQ → CPU 执行中断处理程序（上半部），通常只做最少的工作；
- **软中断**：下半部，`NET_RX_SOFTIRQ` / `NET_TX_SOFTIRQ` 等，由 `ksoftirqd/N` 或中断返回路径执行，真正跑协议栈；
- 多队列网卡：每个 RX/TX 队列一个 IRQ（MSI-X），可以把不同队列绑到不同核；
- 单队列网卡：所有包一个 IRQ，天生只能落在一个核上。

判断：

```bash
grep -E 'eth0|ens|bond' /proc/interrupts   # 每个 IRQ 在各 CPU 上的计数
cat /proc/softirqs                         # 各 CPU 的软中断累计
mpstat -I SUM -P ALL 1                     # 各核 %soft
mpstat -I SCPU -P ALL 1                    # 各核各类软中断
watch -n1 'grep NET_RX /proc/softirqs'
```

如果 `/proc/interrupts` 里某个 IRQ 的计数几乎全在 CPU0，同时 CPU0 的 `%si` 很高，就是典型的单核中断瓶颈。

### 7.2 手段一：irqbalance

```bash
systemctl status irqbalance
systemctl enable --now irqbalance
irqbalance --oneshot --debug      # 只跑一次，看它怎么分配
```

irqbalance 会根据负载自动迁移 IRQ。适合通用场景，但它有两个问题：

- 会周期性地改亲和性，和你手工绑定**互相打架**；
- 不理解业务拓扑，可能把中断搬到你想留给业务的核上。

所以：**要么用 irqbalance，要么手工绑，不要同时用**。手工绑之前先停掉 irqbalance，或用 `IRQBALANCE_BANNED_CPUS` 排除指定核。

### 7.3 手段二：手工设置 smp_affinity

```bash
# 查看某个 IRQ 的亲和性（十六进制掩码 / 十进制列表）
cat /proc/irq/90/smp_affinity
cat /proc/irq/90/smp_affinity_list

# 绑到 CPU 4-7
echo 4-7 > /proc/irq/90/smp_affinity_list

# 确认网卡队列对应的 IRQ
grep eth0 /proc/interrupts
ethtool -l eth0        # 当前队列数
```

多队列网卡尽量做到：**每个 RX 队列一个核，且这些核和业务核分开**。

### 7.4 手段三：RPS / RFS / XPS

单队列网卡或虚拟化环境里，硬中断只有一个，靠 RPS 把软中断处理分散到多个核：

```bash
# 把 rx-0 的软中断处理分到 CPU 0-3（掩码 f = 0b1111）
echo f > /sys/class/net/eth0/queues/rx-0/rps_cpus

# RFS：让同一条 flow 固定到同一个核，提升 cache 命中
sysctl -w net.core.rps_sock_flow_entries=32768
echo 4096 > /sys/class/net/eth0/queues/rx-0/rps_flow_cnt

# XPS：发送侧选择 CPU
echo 1 > /sys/class/net/eth0/queues/tx-0/xps_cpus
```

注意：

- RPS 是把软中断处理"发包"给其他核，跨核会带来 cache miss，吞吐不一定上升；
- 多队列网卡 + RSS 已经能分散时，通常不需要 RPS；
- 云主机的 virtio 网卡队列数受实例规格限制，`ethtool -L` 不一定能改。

### 7.5 工作案例：单队列虚机网络瓶颈

**现象**：8 核虚机跑网关，QPS 到 3 万后上不去，CPU0 100%、其他核 40%，`%si` 35%。

**排查**：

```bash
grep virtio /proc/interrupts     # 所有中断计数都在 CPU0
ethtool -l eth0                  # Combined: 1
mpstat -P ALL 1                  # CPU0 的 %soft 很高
```

**处置**：

1. 先尝试多队列：`ethtool -L eth0 combined 4`（云平台不支持则跳过）；
2. 不支持多队列就开 RPS：`echo c0 > .../rx-0/rps_cpus`（十六进制掩码，`c0` = CPU 6-7，按实际核调整）；
3. 中断绑到 `4-5`，业务绑 `0-3`，RPS 分到 `6-7`，把硬中断、软中断处理、业务尽量错开；核不够时 RPS 只能和业务共享，收益会打折扣；
4. 打开 GRO/GSO，减少协议栈开销（`ethtool -k eth0`）。

**结果**：`%si` 从 35% 降到 10%，QPS 提升约 40%（示意数据）。

### 7.6 中断均衡的坑

| 坑 | 说明 |
| --- | --- |
| irqbalance 和手工绑核共存 | 亲和性被反复改，表现不稳定 |
| 只绑硬中断不管软中断 | 软中断仍在收包核上跑 |
| 把中断绑到隔离核 | 独占被破坏，抖动回来 |
| RPS 掩码写错 | `smp_affinity`/`rps_cpus` 是十六进制位图，`4-7` 这种写法只适用于 `smp_affinity_list` |
| 忽略网卡队列数 | 单队列怎么绑都只有一个核收包 |
| 容器内改宿主机中断 | 通常没权限，也不该由业务容器做 |
| 开 RPS 后不做对比 | 跨核 cache miss 可能让吞吐反而下降 |

---

## 8. 组合拳：一次完整的 CPU 抖动排查

> 下面是一个把六种手段串起来的完整链路，数据为示意，重点是顺序。

**背景**：K8s 节点 16 核，跑订单服务（Guaranteed，4 核）+ 日志采集 + 监控 agent。告警：节点 CPU 75%，服务 P99 从 80ms 涨到 260ms。

**第 1 步：确认是不是 CPU 问题**

```bash
mpstat -P ALL 1 10
# 平均 us 50%、sy 12%、si 8%、steal 0
# 但有 5 个核长期 90%+，分布不均

vmstat 1
# r 列 20+，b 列接近 0 → 是 CPU 排队，不是 IO
```

**第 2 步：找是谁**

```bash
pidstat -u 1 10
# order-service 380%、filebeat 150%、node_exporter 40%

pidstat -t -p <order-pid> 1
# 业务线程和 GC 线程都在抢

pidstat -w 1
# nvcswch/s 高 → 真抢 CPU
```

**第 3 步：看干扰和迁移**

```bash
perf stat -e cpu-migrations,cache-misses,context-switches -p <order-pid> sleep 10
cat /proc/interrupts | grep -E 'eth0|ens'
# 网卡中断集中在 CPU2，和业务核重叠
```

**第 4 步：定性**

- CPU 总量够（75%），但**分布不均 + 争抢 + 迁移 + 中断干扰**；
- 不是算力不够，是"确定性不够"。

**第 5 步：处置（从便宜到贵）**

1. Filebeat 降 `nice 19` + `CPUWeight=10`，限制批量；
2. 业务 cpuset 绑 `0-7`，Filebeat 绑 `8-9`，监控绑 `10`；
3. 网卡 IRQ 绑 `14-15`，与业务核分开；
4. 确认 kubelet 配了 `reservedSystemCPUs`，系统组件不占业务核；
5. 观察是否需要 static policy 独占（如果抖动仍在）。

**第 6 步：验证**

- 同 QPS 压测 30 分钟：P99 260ms → 110ms；
- `cpu-migrations` 下降 80%；
- `nr_throttled` 为 0；
- 节点 CPU 总利用率变化不大（说明不是靠扩容解决的）。

**第 7 步：回归与固化**

- 把绑定关系写进 Helm chart / kubelet 配置，不靠手工；
- 加告警：绑定核的 CPU 水位、`cpu.stat` 的 throttle 比例、`numastat` 远程占比；
- 记录基线，下一次变更才有对比。

---

## 9. 怎么验证优化真的有效

| 层面 | 指标 | 工具 |
| --- | --- | --- |
| 业务 | P50/P99/P999、超时率、吞吐 | 压测 + APM |
| 调度 | `cpu-migrations`、`nvcswch/s`、`cswch/s` | `perf stat`、`pidstat -w` |
| 缓存 | cache-misses、IPC | `perf stat` |
| 隔离 | `%steal`、绑定核水位 | `mpstat`、`/proc/stat` |
| 限流 | `nr_throttled` / `nr_periods`、`throttled_usec` | `cpu.stat`、Prometheus |
| NUMA | 远程访问占比、`numa_hit/miss` | `numastat -p` |
| 中断 | 各核 `%si`、IRQ 分布 | `mpstat -I`、`/proc/interrupts` |

验证原则：

1. **固定压测条件**：同样的 QPS、并发、数据量、预热时间；
2. **跑够时间**：至少 10~30 分钟，覆盖 GC、定时任务、突发；
3. **看尾部**：P99/P999 比平均值更能反映抖动；
4. **灰度**：先一台 → 一个池 → 全量，保留回滚；
5. **记录基线**：没有基线就没有"优化"，只有"感觉"。

火焰图（找用户态热点）：

```bash
perf record -F 99 -g -p <pid> -- sleep 30
perf script | stackcollapse-perf.pl | flamegraph.pl > cpu.svg
```

---

## 10. 反模式清单：这些事别做

1. **一上来就绑核**：先确认瓶颈在 CPU，且是"不均"而不是"不够"。
2. **把绑核当扩容**：绑核不会增加算力，只会改变分配。
3. **16 线程绑 2 核**：自己给自己造瓶颈。
4. **跨 NUMA 绑 CPU 不绑内存**：比不绑更糟。
5. **`limits == requests`**：没有 burst，轻微突发就 throttle。
6. **irqbalance 和手工绑核同时开**：配置互相覆盖。
7. **只 `isolcpus` 不做 `nohz_full`/`rcu_nocbs`**：抖动只降一半。
8. **隔离核不留 housekeeping**：系统线程没地方跑。
9. **业务高峰改内核参数/重启**：变更风险远大于收益。
10. **用 nice 解决 IO 瓶颈**：方向错了。
11. **只看平均 CPU 使用率**：throttle 和抖动都藏在尾部。
12. **忽略超线程兄弟核**：绑到同一物理核的两个 HT，吞吐可能下降。
13. **云主机上照搬物理机经验**：`steal` 高时，任何绑核都救不了。
14. **优化后不做回归**：流量一涨，绑定核先饱和。

---

## 11. 速查表

| 我想…… | 命令/配置 |
| --- | --- |
| 看 CPU 拓扑 | `lscpu -e`、`numactl --hardware` |
| 看进程绑在哪些核 | `taskset -pc <pid>`、`grep Cpus_allowed_list /proc/<pid>/status` |
| 绑核（含所有线程） | `taskset -apc 0-3 <pid>` |
| 看谁在抢 CPU | `pidstat -u 1`、`pidstat -t -p <pid> 1` |
| 看迁移和切换 | `perf stat -e cpu-migrations,context-switches -p <pid> sleep 10` |
| 看是否被限流 | `cat /sys/fs/cgroup/.../cpu.stat`（`nr_throttled`） |
| 看 NUMA 远程访问 | `numastat -p <pid>` |
| 绑 NUMA | `numactl --cpunodebind=0 --membind=0 <cmd>` |
| 看中断分布 | `grep eth0 /proc/interrupts`、`mpstat -I SUM -P ALL 1` |
| 绑中断 | `echo 4-7 > /proc/irq/<n>/smp_affinity_list` |
| 单队列网卡分散软中断 | `echo f > /sys/class/net/eth0/queues/rx-0/rps_cpus` |
| 降优先级 | `renice -n 10 -p <pid>`、`CPUWeight=50` |
| 限 CPU | `CPUQuota=200%`、`cpu.max` |
| K8s 独占核 | `cpuManagerPolicy: static` + Guaranteed + 整数 request |
| K8s NUMA 对齐 | `topologyManagerPolicy: single-numa-node` |

---

## 12. 参考

- 内核 cgroup v2（cpu/cpuset 控制器）：[docs.kernel.org/admin-guide/cgroup-v2.html](https://docs.kernel.org/admin-guide/cgroup-v2.html)
- 内核启动参数（`isolcpus` / `nohz_full` / `rcu_nocbs`）：[docs.kernel.org/admin-guide/kernel-parameters.html](https://docs.kernel.org/admin-guide/kernel-parameters.html)
- cgroup v1 cpuset：[docs.kernel.org/admin-guide/cgroup-v1/cpusets.html](https://docs.kernel.org/admin-guide/cgroup-v1/cpusets.html)
- `sched(7)`（调度策略、nice、RT）：[man7.org/linux/man-pages/man7/sched.7.html](https://man7.org/linux/man-pages/man7/sched.7.html)
- `taskset(1)`：[man7.org/linux/man-pages/man1/taskset.1.html](https://man7.org/linux/man-pages/man1/taskset.1.html)
- `numactl(8)`：[man7.org/linux/man-pages/man8/numactl.8.html](https://man7.org/linux/man-pages/man8/numactl.8.html)
- Kubernetes CPU Manager：[kubernetes.io/docs/tasks/administer-cluster/cpu-management-policies](https://kubernetes.io/docs/tasks/administer-cluster/cpu-management-policies/)
- Kubernetes Topology Manager：[kubernetes.io/docs/tasks/administer-cluster/topology-manager](https://kubernetes.io/docs/tasks/administer-cluster/topology-manager/)
- irqbalance：[github.com/Irqbalance/irqbalance](https://github.com/Irqbalance/irqbalance)
- Brendan Gregg, USE Method：[brendangregg.com/usemethod.html](https://www.brendangregg.com/usemethod.html)
