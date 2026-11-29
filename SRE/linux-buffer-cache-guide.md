# Linux 内存里的 Buffer 和 Cache

把一个文件连续读两遍，第二遍为什么可能更快？第一遍读完后，Linux 可能把文件内容留在内存里。第二遍需要相同内容时，Linux 就能直接从内存取。**文件内容这一层缓存叫 Page Cache（页缓存）**。它是理解这两节课的起点。

- **内存里有多少数据？** 用 `free` 看全机，用 `pcstat` 或 `fincore` 看单个文件。
- **这段时间发生了什么？** 用 `vmstat` 看全机块设备读写，用 `cachetop` 看进程触发的缓存活动。
- **这次读取怎么走的？** 用 `dd` 做对照，用 `strace` 查看程序是怎么打开文件或设备的。

前 3 节讲内存里的数据怎么流动。第 4 节拆解第 16 讲的四个读写实验，第 5、6 节逐步解释第 17 讲的两个案例。想亲手验证时，可以做后面的临时文件练习。课文中的实测数字会标明出处，练习的预期输出用来帮你读自己的结果。 [第 16 讲 · 怎么理解内存中的 Buffer 和 Cache](https://time.geekbang.org/column/article/74633) · [第 17 讲 · 如何利用系统缓存优化程序的运行效率](https://time.geekbang.org/column/article/75242)

## 1. 一次文件读写经过哪里

假设你在 Linux 上打开一个普通文件 `notes.txt`。应用向 Linux 内核请求文件内容。课里说的 **I/O** 是输入和输出，这里指读写存储。在普通的缓冲 I/O 路径上，内核会把文件按页管理。你现在可以把**页**理解为内核管理内存时使用的一小块空间。一个文件可以有很多页，内存里可以只留其中一部分。

```text
读文件的一段内容

应用发出读取请求
        │
        ▼
Linux 查找 Page Cache
        ├─ 有需要的页 → 从内存取数据 → 应用拿到数据
        └─ 缺少需要的页 → 发起存储读取 → 把读入的页留在内存 → 应用拿到数据
```

找到需要的页就叫**命中**，缺少需要的页就叫**未命中**。Linux 还可能识别出你正在顺序读文件，提前读入后续页，这叫**预读**。所以第一次从头读一个大文件时，后面的某些页也可能已经在内存里。

例如一个文件只有 A、B、C、D 四页。读取前四页都不在内存。当程序读 A 时，内核从存储取来 A，也可能顺手取来 B。程序接下来读 B 时就能命中。再开一个进程读这个文件，如果这四页都还留在内存，就可以直接重用。

再看写入。假设应用修改了文件中的一段文字。

```text
普通的缓冲写入

应用提交数据 → 内核更新内存里的文件页 → 写入调用可以返回
                        │
                        └─ 文件页变成脏页 → 内核随后写回存储
```

- **脏页（dirty page）**是已经在内存里修改、还需要写回存储的页。这里的“脏”指内存版本有待保存的改动。
- **写回（writeback）**是内核把改动提交给存储的过程。若待写的数据积累过多，普通写入也可能等待。
- **持久化**关注的是断电或崩溃后数据能否恢复。应用如果需要在确认成功前等待数据保存，可以按业务要求调用 `fsync()` 或 `fdatasync()` 并检查返回结果。以 Python 文件对象为例，`flush()` 先把 Python 自己缓冲的数据交给内核，之后才轮到 `os.fsync()` 等待内核同步。 [fsync 手册](https://man7.org/linux/man-pages/man2/fsync.2.html)

**为什么这么设计？** 读的时候，同一批数据可以重用。写的时候，应用可以先继续处理其他事情，内核也有机会把多个小写入合在一起。内存紧张时，已经和存储一致的文件页通常可以回收，修改过的页则需要按写回流程处理。普通 `write()` 返回成功，只说明内核已经接收了返回值所报告的字节数。需要确认文件数据同步时，要另外检查同步调用的结果。 [Linux Page Cache 文档](https://www.kernel.org/doc/html/latest/mm/page_cache.html) · [write(2) 手册](https://man7.org/linux/man-pages/man2/write.2.html)

## 2. Buffer、Cache 和应用缓冲区各指什么

课里说的“磁盘”可以先理解成 Linux 看到的**块设备**，比如 SSD 之上的一个分区。“文件系统”提供的是有路径、有名字的文件视图，比如 `/home/me/notes.txt`。应用打开这个路径后，文件系统负责把文件数据与下面的存储联系起来。

| 看到的名字 | 在这里指什么 | 怎么联想 |
| --- | --- | --- |
| `/proc/meminfo` 的 `Buffers` | 内核对块设备相关缓冲的统计。某些文件系统元数据也可能涉及这类缓冲 | 从设备和块的角度看数据 |
| `/proc/meminfo` 的 `Cached` | 主要是文件页缓存相关的统计，也包含 tmpfs 等内存文件系统和共享内存的部分用量 | 从文件的角度看数据，比如内核还留着 `notes.txt` 的几页 |
| `/proc/meminfo` 的 `SReclaimable` | 内核分配给部分可回收对象的 Slab 内存 | 一些用来查找文件名或描述文件的对象也会占内存 |
| `free` 的 `cache` | 常见 procps 版本把 `Cached` 和可回收的内核对象内存 `SReclaimable` 合在这里 | 比文件内容这一项更宽 |
| `free` 的 `buff/cache` | `free` 所定义的 `buffers` 与 `cache` 之和 | 用一列概括上述几类内存 |
| 应用的 buffer | 应用自己用来暂存数据的一块空间 | Python 打开文件后的缓冲区，或者 `dd` 每轮搬运的一批数据 |

课里说“Buffer 对应磁盘，Cache 对应文件系统”，可以用来记住**入口的区别**。普通文件的内容优先看 Page Cache，一次操作涉及的文件系统元数据也可能影响其他计数。元数据是描述文件的资料，比如文件名查找结果、权限、文件大小和数据在存储上的位置。普通文件读写可以在文件页缓存和存储之间传输数据，`Buffers` 与 `Cached` 是两类统计，没法从这两个数字推出数据全都按固定顺序经过两份内存。具体表现取决于内核、文件系统和 I/O 方式。 [free 手册](https://man7.org/linux/man-pages/man1/free.1.html) · [Linux `/proc` 文档](https://docs.kernel.org/filesystems/proc.html)

## 3. 把课文里的 `free` 读一遍

下面是课文的同一组数字，列对齐后更容易看。该输出使用 KiB，`1 GiB = 1,048,576 KiB`。

```text
$ free
               total      used      free    shared  buff/cache   available
Mem:         8169348    263524   6875352       668     1030472     7611064
Swap:              0         0         0
```

| 列 | 这组数字怎么读 |
| --- | --- |
| `total` | Linux 看到的可用物理内存总量约 7.79 GiB |
| `used` | 这份旧版示例用 `total - free - buff/cache` 得到 `263524` KiB。新版 procps 的 `free(1)` 手册使用 `total - available`，以机器上的 `man free` 为准 |
| `free` | 约 6.56 GiB，当时完全空着的内存 |
| `shared` | `668` KiB，主要来自 `Shmem`，如 tmpfs 使用的内存。这项与其他统计有重叠 |
| `buff/cache` | 约 0.98 GiB，把 Buffer 与 Cache 汇总到了一起 |
| `available` | 约 7.26 GiB，内核估计新应用启动时，在无需交换的情况下还能用多少内存 |
| `Swap` | 总量为零，表示当时没有启用可用的交换空间 |

假设你要启动一个可能用掉 1 GiB 内存的程序，先看 **`available`**。这里从 `free` 的 6.56 GiB 到 `available` 的 7.26 GiB，多出来的部分主要来自内核估计可回收的内存。估算时还会考虑内核需要保留的空间等因素，所以可以把 `available` 理解成一个单独的估计值。例如这组数据里，`free + buff/cache` 约为 7.54 GiB，`available` 约为 7.26 GiB。

`free` 会把 `/proc/meminfo` 中的字段整理成表格。`/proc` 下的这些文件由 Linux 内核提供，读取它们就能查看系统当前的统计。遇到版本差异或想拆开看时，可以直接对照这几个命令。

```bash
man free
free -h
grep -E '^(MemTotal|MemFree|MemAvailable|Buffers|Cached|SReclaimable|Shmem|Dirty|Writeback|SwapTotal):' /proc/meminfo
```

`man free` 打开后，输入 `/available` 可以搜索，按 `q` 退出。`free -h` 用 MiB、GiB 等单位显示数据。`grep` 这条命令挑出指定的字段，末尾的 `:` 用来匹配字段名，便于把 `Cached` 和 `SwapCached` 分开看。 [free 手册](https://man7.org/linux/man-pages/man1/free.1.html) · [proc_meminfo 手册](https://man7.org/linux/man-pages/man5/proc_meminfo.5.html)

## 4. 第 16 讲 · 四组 `dd` 各想证明什么

`dd` 的工作是把字节从一个地方搬到另一个地方。看到一条命令，先找 `if=` 和 `of=`，顺着数据走就能看懂它在测哪一段。

原文对照两个因素。第一是读还是写，第二是经普通文件路径还是经块设备入口。作者在一个终端用 `vmstat 1` 看全机的变化，在另一个终端用 `dd` 制造活动。下表摘取了原文的参数和部分采样数据。 [第 16 讲 · 案例](https://time.geekbang.org/column/article/74633)

| 原课操作 | 数据从哪儿到哪儿 | 课里观察到的变化 | 这个结果回答了什么 |
| --- | --- | --- | --- |
| 写普通文件，500 MiB | `/dev/urandom` → `/tmp/file` | `cache` 从 `230484` 涨到 `752072`，`buff` 只小幅变化。写入后续还有一段 `bo` 活动 | 普通文件的写入也能进入页缓存，随后由内核写回 |
| 写块设备，2 GiB | `/dev/urandom` → `/dev/sdb1` | `buff` 从 `153592` 涨到 `1107960`，`cache` 也有小幅上涨 | 在课上的缓冲块设备路径中，写入能使 `Buffers` 明显增长。向真实分区写数据会覆盖其内容 |
| 读普通文件 | `/tmp/file` → `/dev/null` | `bi` 有读入，`cache` 从 `110844` 涨到 `208908`，这几行 `buff` 都是 `2380` | 读入的普通文件内容可以留在页缓存 |
| 读块设备，最多 1 GiB | `/dev/sda1` → `/dev/null` | `bi` 有读入，`buff` 从 `2716` 涨到 `126320`，`cache` 轻微变化 | 课上的 `Buffers` 在读块设备时也有明显增长，它与写入、读取两种活动都可能有关 |

`/dev/null` 会丢弃输出，所以把普通文件读到这里，可以专注于读。`/dev/urandom` 提供随机数据，`/dev/zero` 提供全零数据，两者都能做写入实验的数据来源。生成随机数据也会用到 CPU。`bs=1M count=128` 表示每次最多搬 1 MiB，最多搬 128 次。`bs` 是 `dd` 一轮搬运的大小，系统的内存页、设备扇区、文件系统分配块各有自己的大小。原文的普通文件读取命令省略了 `bs`，GNU `dd` 默认按 512 字节一块搬运，复测时记得保持参数一致。 [GNU dd 手册](https://www.gnu.org/software/coreutils/manual/html_node/dd-invocation.html)

### `vmstat 1` 的一行到底在说什么

| 列 | 怎么理解 |
| --- | --- |
| `buff`、`cache` | 此时用了多少缓冲和缓存内存。看前后差值，默认单位是 KiB。若要比较 `free` 的 `buff/cache` 和 `vmstat`，在本机手册上确认各自的口径 |
| `bi`、`bo` | 这段时间的块设备读入和写出速率。现代 procps 的手册给出 `KiB/s`。例如 `bo=122880` 约等于 `120 MiB/s` |

`vmstat 1` 每隔约一秒报告一次。第一行的速率来自开机以来的平均值，读实验时从后续行开始比较。`buff`、`cache` 是内存快照，`bi`、`bo` 是这段时间的速率。四列都汇总了全机活动，后台写日志也可能让 `bo` 波动。原课把 `bi/bo` 的单位解释成“Linux 块大小是 1 KB”，这里直接按工具手册理解为速率单位。常见发行版的 `vmstat` 随 procps 安装，`iostat` 通常才来自 `sysstat` 包。 [vmstat 手册](https://man7.org/linux/man-pages/man8/vmstat.8.html)

写普通文件那组尤其值得看时间顺序。`cache` 已经从 `390512` 涨到 `568800` 时，`bo` 在对应一行只有 `4`。之后 `cache` 变化很小，`bo` 才出现 `122880`。这与数据先在内存里积累、内核随后写回的机制一致。`bo`、`Dirty` 和 `Writeback` 都是全机统计，适合在一台空闲的练习机里观察整体变化。要确认实验文件的同步是否完成，可以看对该文件执行的 `sync -d` 是否成功。 [第 16 讲 · 文件写入实验](https://time.geekbang.org/column/article/74633) · [proc_meminfo 手册](https://man7.org/linux/man-pages/man5/proc_meminfo.5.html)

原课往 `/proc/sys/vm/drop_caches` 写 `3`，是让内核在全机范围回收干净的页缓存和可回收的 Slab 对象。脏页要先写回才会成为可以清掉的干净页。复现实验前若刚创建了文件，要先同步数据，并用 `pcstat` 或 `fincore` 实际核对状态。此接口影响其他程序的缓存，后面的练习只请求回收临时文件自身的缓存。 [Linux `drop_caches` 文档](https://docs.kernel.org/admin-guide/sysctl/vm.html#drop-caches)

## 5. 第 17 讲案例一 · 512 MiB 的文件为什么第二遍更快

作者先从 `/dev/sda1` 复制出一个 512 MiB 的普通文件，然后用同一条 `dd` 命令连续读两遍，把输出丢到 `/dev/null`。**从分区复制是准备数据，计时的两遍读都以普通文件为输入。** 两次输出里的 `512+0 records in` 表示 `dd` 都读到了 512 个完整的 1 MiB 输入块。每个块可能在内核里拆成多个页，设备请求也可能由内核合并。 [第 17 讲 · 案例一](https://time.geekbang.org/column/article/75242) · [GNU dd 手册](https://www.gnu.org/software/coreutils/manual/html_node/dd-invocation.html)

| 时间点 | 原文的证据 | 你可以怎么读 |
| --- | --- | --- |
| 第一次读前 | `pcstat` 显示 `Pages=131072`、`Cached=0`、`Percent=0` | 工具检查时，这个文件的页都没驻留在内存里 |
| 第一次读 | `16.0509 s`、`33.4 MB/s`。一轮 `cachetop` 样本的 `HITS=37077`、`MISSES=37330`、`READ_HIT%=49.8%` | 文件从冷缓存起步，随后边读边进入页缓存。工具只观察它所选的一批内核事件 |
| 第二次读 | `0.118415 s`、`4.5 GB/s`。样本 `HITS=131637`、`MISSES=0`、`READ_HIT%=100%` | 这遍同样搬运了 512 MiB，速度包含用内存数据完成读取的效果 |
| 第二次读后 | `pcstat` 显示 `Cached=131072`、`Percent=100` | 在该时刻，整个文件的页都驻留在内存 |

**冷缓存为什么还能出现 49.8%？** `pcstat` 回答的是“启动前，文件已有多少页在内存”。`cachetop` 回答的是“运行中，采样窗口看到什么事件”。第一次读开始时，Linux 可以把接下来可能会用到的页提前读进内存。等 `dd` 读到这些位置时，有些页已经可用。预读本身也产生缓存相关事件，因此 `49.8%` 只能按工具口径读，无法推算原来就有一半数据在内存里，也无法直接拆出有多少字节到过磁盘。这个样本的 `WRITE_HIT%` 还显示 `50.2%`，因为该列使用了加入页缓存相关的事件计数。它可以在纯读过程中变化。 [第 17 讲 · 案例一及作者答疑](https://time.geekbang.org/column/article/75242) · [BCC cachetop 源码](https://github.com/iovisor/bcc/blob/master/tools/cachetop.py)

**怎么判断测到的是缓存收益？** 对照三条证据。读之前 `pcstat` 显示文件未驻留，第二次读取的 `cachetop` 样本显示大量访问且未观察到未命中，读后 `pcstat` 显示文件全在缓存中。同样的数据量，第二遍只花了约 `1/136` 的时间。这里的 `4.5 GB/s` 是热缓存情况下 `dd` 的读吞吐量。评估存储性能时，先确定要测冷读、普通热读，还是直接 I/O。即便 Linux 的页缓存是冷的，设备或虚拟机宿主机也可能已有缓存。 [第 17 讲 · 案例一](https://time.geekbang.org/column/article/75242)

`pcstat` 的 `Size` 用字节，`Pages` 和 `Cached` 都是页数，`Percent` 是驻留比例。课上的 `536870912` 字节是 `512 MiB`。按每页 4 KiB 计算，正好是 `131072` 页。原课还演示了执行一次 `ls` 后，`/bin/ls` 的 `Cached` 从 0 涨到 33。执行程序也需要读取可执行文件，因而可能使所在页进入缓存。你自己的系统上，`ls` 常被其他人或程序调用，第一次检查时就可能看到一部分已经驻留。`fincore` 做类似的驻留观察，`RES` 默认用人类可读的容量显示。页大小可在 Linux 上用 `getconf PAGESIZE` 查。 [第 17 讲 · 指定文件的缓存大小](https://time.geekbang.org/column/article/75242) · [pcstat 项目](https://github.com/tobert/pcstat) · [fincore 手册](https://man7.org/linux/man-pages/man1/fincore.1.html)

## 6. 第 17 讲案例二 · 命中率 100%，程序为什么还慢

原课让程序反复从块设备读取一段 32 MiB 的数据，读取并打印耗时后进入下一轮。日志里的实际设备是 `/dev/sdb1`。程序先用 `io-direct` 版本，随后用去掉 `O_DIRECT` 的 `io-cached` 版本做对照。 [第 17 讲 · 案例二](https://time.geekbang.org/column/article/75242)

| 同一个问题的不同证据 | `io-direct` | `io-cached` |
| --- | ---: | ---: |
| 每次读取量 | 33,554,432 字节（32 MiB） | 33,554,432 字节（32 MiB） |
| 程序日志里的单次读耗时 | 约 0.93～0.95 秒 | 约 0.030～0.037 秒 |
| `cachetop` 五秒样本 `HITS` | 1,024 | 40,960 |
| 样本的 `MISSES` 和 `READ_HIT%` | 0，100% | 0，100% |

1. **先看日志**。每次搬的字节数相同，耗时却相差约 30 倍。要解释的是这 32 MiB 的主要读取路径。
2. **再看 `cachetop` 的分母**。两个 100% 对应的事件量相差 40 倍。直接 I/O 会让大批数据走另一条路径，绕过常规页缓存。这些数据也可能完全不在 `cachetop` 的命中或未命中统计范围内。该进程另外触发的缓存事件，例如与打开路径有关的活动，仍可能被计入。仅凭这行计数，无法定位 1,024 个事件究竟来自什么数据。
3. **用 `strace` 看程序怎么打开设备**。课文的关键一行如下。`openat` 是打开文件或设备的系统调用，`O_RDONLY` 表示只读，`O_DIRECT` 是请求直接 I/O 的标志，返回的 `4` 是内核给这次打开分配的文件描述符。后续对 `read(4, ...)` 的调用读取的就是这个设备。

   ```text
   openat(AT_FDCWD, "/dev/sdb1", O_RDONLY|O_DIRECT) = 4
   ```

4. **改一个条件，再测一次**。作者去掉 `O_DIRECT`，从同一个块设备做普通的缓冲读取。每轮反复读相同区域时，数据有机会留在内核缓存里。日志显示耗时明显下降，`cachetop` 同时看到更多活动。对反复读取相同数据的场景，这是直接 I/O 与缓冲 I/O 的对照。 [第 17 讲 · 案例二](https://time.geekbang.org/column/article/75242) · [open(2) 手册](https://man7.org/linux/man-pages/man2/open.2.html)

### 课里用 `HITS × 4 KiB` 的算法能用到哪里

跟着作者按 4 KiB／次、5 秒一个样本换算，`1024 × 4 KiB ÷ 5 s = 0.8 MiB/s`，而 `40960 × 4 KiB ÷ 5 s = 32 MiB/s`。原课用数量级判断，第二组与每秒约一次、每次 32 MiB 的负载相符。把这个算法当作**原案例里的粗略对照**。工具在跟踪内核事件，一个事件未必对应应用读到的一整页唯一数据，可能涉及同一页的多次活动、预读或更大的内核页单元。案例一的第二次读就有 `131637` 个 `HITS`，已经多于文件的 `131072` 页。精确计算吞吐时，用应用在同一个五秒窗口内实际完成的字节数除以 5 秒。用 `32 MiB ÷ 单次读取耗时` 算出来的是那次读取的速度，连续观测区间还包含两轮之间的等待。 [第 17 讲 · 两组案例](https://time.geekbang.org/column/article/75242) · [BCC cachetop 源码](https://github.com/iovisor/bcc/blob/master/tools/cachetop.py)

### 裸块设备和直接 I/O 是两个选项

| 你问的问题 | 可以选什么 |
| --- | --- |
| 打开什么？ | 普通文件（如 `/home/me/data.bin`），或块设备（如 `/dev/sdb1`） |
| 打开后怎么读？ | 走普通的缓冲 I/O，或通过 `O_DIRECT` 请求直接 I/O |

打开普通文件时也能用 `O_DIRECT` 请求直接 I/O。文件系统的支持情况，以及内存地址、读取长度和文件偏移的对齐要求，会影响实际走哪条路径。对齐条件不满足时，某些文件系统会报 `EINVAL`，另一些可能回退到缓冲 I/O。因此看到打开标志后，还要看读取是否成功，以及文件驻留量是否随读取增加。直接打开块设备时也能走缓冲 I/O，第 16 讲和第 17 讲优化后的案例就用到了它。直接 I/O 关注数据传输路径，持久化还需要看同步语义，例如 `O_SYNC` 或 `fsync()`。设备、虚拟机宿主机也可能各有自己的缓存。应用如果已经自行管理大块缓存，或者主要单次扫描大文件，可以用实际负载对比两种路径的延迟、吞吐和内存用量。 [open(2) 手册](https://man7.org/linux/man-pages/man2/open.2.html)

以后看到实验先执行 `sync`，再往 `/proc/sys/vm/drop_caches` 写入 `3`，可以把两步读成“先写回，再让系统回收干净的文件页缓存和可回收的内核缓存”。这个接口影响整台 Linux 系统。下面的练习只请求回收指定实验文件的缓存页。如果看到 `iflag=direct` 或 `oflag=direct`，表示实验在输入端或输出端请求直接 I/O，文件数据会走绕过普通页缓存的路径。 [Linux `drop_caches` 文档](https://docs.kernel.org/admin-guide/sysctl/vm.html#drop-caches) · [GNU dd 手册](https://www.gnu.org/software/coreutils/manual/html_node/dd-invocation.html)

## 7. 练习 A · 为什么第二遍读文件可能更快

**先做一个预测**。同一个文件、同一条读命令，如果第二遍时需要的数据已经在内存里，这次应该少等存储。如果你只做一个练习，从这一组开始。

以下命令面向 Linux 上的 Bash，使用 GNU `dd`。如果你在 Mac 上看讲义，可以在 Linux 虚拟机或练习机里运行。进入 Linux 普通磁盘上的一个可写目录，例如虚拟机的家目录。`df -T .` 可以看当前目录所在的文件系统，`ext4` 或 `xfs` 比较适合观察存储读写，`tmpfs` 本身就把文件放在内存里。完成全部练习会创建约 384 MiB 的临时文件，另留一些空间余量。尽量在同一个终端执行练习 A、B、C，后面的命令会用到前面定义的路径变量。

### A1. 准备一个 128 MiB 文件

```bash
df -T .
demo_dir=$(mktemp -d "$PWD/page-cache-demo.XXXXXX")
read_file="${demo_dir:?Create the lab directory first}/read.bin"
dd if=/dev/urandom of="$read_file" bs=1M count=128 iflag=fullblock conv=fdatasync status=none
```

`mktemp -d` 在当前目录创建一个独立的实验目录。用随机字节填充文件，可以减小压缩或全零优化对读实验的影响。`iflag=fullblock` 让 `dd` 读满每个输入块后再计数，`conv=fdatasync` 让它在结束前等待文件数据同步。**刚创建完的文件通常已经有页留在内存里**，所以还要调整第一次读的起点。

### A2. 请求 Linux 回收这个文件的缓存页，再读两遍

```bash
dd if="$read_file" iflag=nocache count=0 status=none
```

这个 GNU `dd` 用法只针对指定文件。`count=0` 表示本次不读数据，搭配 `iflag=nocache` 会请求内核丢弃整个文件的缓存页。这是一条建议，内核实际回收了多少可以观察。 [GNU dd 手册](https://www.gnu.org/software/coreutils/manual/html_node/dd-invocation.html)

如果系统里有 `fincore`，现在先执行下面这一条。`RES` 是当前驻留在内存中的文件数据量，`SIZE` 是文件大小。文件是 128 MiB，`RES` 接近零时，第一次计时更接近从冷缓存开始。

```bash
fincore -o RES,SIZE,FILE "$read_file"
```

接着执行同样的读命令两次。`dd` 每次结束时会打印已读字节数、用时和速度。用时是这里最容易比较的列。

```bash
dd if="$read_file" of=/dev/null bs=1M
dd if="$read_file" of=/dev/null bs=1M
```

两次读之间也可以插入 `fincore`，观察第一遍读完时已经有多少文件页进入内存。如果系统没有 `fincore`，直接比较两次用时即可。 [fincore 手册](https://man7.org/linux/man-pages/man1/fincore.1.html)

### A3. 用自己的输出解释结果

| 你看到的情况 | 可以怎么解释 |
| --- | --- |
| 第一次读前 `RES` 很小，读完后接近 128 MiB，第二次更快 | 三个迹象能连起来。第一次把文件页带进内存，第二次重用这些页，存储等待更少 |
| 第一次读前 `RES` 已经很高 | 这次回收请求后仍有不少页驻留。两遍之间能对比的冷、热差异就小了 |
| `RES` 确实变大，但两次用时接近 | 你已经看到了缓存建立。高速 SSD、虚拟机宿主机的缓存、`dd` 搬运数据的开销等，都可能让时间差缩小 |
| 第二次读前 `RES` 又掉下去了 | 页在两次访问之间可能被回收了。可对照 `free -h`，看这段时间内存是否紧张 |

例如，假设第一次 0.30 秒、第二次 0.04 秒，且 `RES` 从接近零涨到约 128 MiB，这组现象可以用页缓存重用来解释。这些是演示数字，你的机器可能表现不同。

## 8. 练习 B · 写完和写回之间发生了什么

**要分清两个时间点**。第一个时间点是 `dd` 完成普通写入并返回，第二个时间点是内核把待保存的数据同步到存储。两者之间可能有一段时间，你可以在系统的 `Dirty` 和 `Writeback` 字段里观察相关活动。

### B1. 普通写入后，马上看脏页

继续使用练习 A 的终端和目录。如果想对照第 16 讲，在另一个终端运行 `vmstat 1`，等几行空闲样本后再开始写，结束时按 `Ctrl+C`。这里用 `/dev/zero` 简化数据生成。

```bash
write_file="${demo_dir:?Create the lab directory first}/write.bin"
synced_file="$demo_dir/synced.bin"
grep -E '^(Dirty|Writeback):' /proc/meminfo
time dd if=/dev/zero of="$write_file" bs=1M count=128 status=none
grep -E '^(Dirty|Writeback):' /proc/meminfo
```

`time` 打印的 `real` 是经过的实际时间。写之前和写之后各查一次 `/proc/meminfo`，方便看到变化。

- `Dirty` 是等待写回的内存量。普通写结束后如果它上升，说明系统当时有更多数据等着写回。
- `Writeback` 是正在写回的内存量。写回可能很短，一次快照刚好看到 `0 kB` 也很常见。
- 两个量都覆盖整台 Linux 系统。系统在后台很快写完、机器上另有写入活动，或者存储对全零数据有优化，都可能让差值与你写入的 128 MiB 不同。

### B2. 再看显式同步的写入

```bash
sync -d "$write_file"
grep -E '^(Dirty|Writeback):' /proc/meminfo
time dd if=/dev/zero of="$synced_file" bs=1M count=128 conv=fdatasync status=none
grep -E '^(Dirty|Writeback):' /proc/meminfo
```

`sync -d` 请求把前一个文件的数据同步出去，方便观察写回之后的状态。第二条 `dd` 写入另一个文件，`conv=fdatasync` 把对该文件的数据同步放进了 `dd` 的计时范围。数据较多、存储较慢时，你更容易看到等待时间。`Dirty` 是全机统计，即便实验文件已经同步，这一列也可能因为其他文件的写入而保持较高。 [GNU sync 手册](https://www.gnu.org/software/coreutils/manual/html_node/sync-invocation.html) · [GNU dd 手册](https://www.gnu.org/software/coreutils/manual/html_node/dd-invocation.html)

用一组演示数字走一遍。假设 `Dirty` 从写前的约 2 MiB 涨到写后的 100 MiB，`sync -d` 完成后又降到 3 MiB。普通写入已经结束，但系统里还有一批数据在等待写回，随后这批待写回数据减少了。如果普通写入耗时 0.05 秒，带 `conv=fdatasync` 的那次耗时 0.24 秒，两次计时的差异与第二次要多等一次同步相符。

**从这个实验学到什么？** 阅读写入性能数字时，要问计时到哪里。如果一个程序在内核接收数据后计时结束，另一个在执行完 `fdatasync()` 后结束，两者的时间包含的工作不同。业务需要断电后仍能找回数据时，应该按所需的持久化时点比较性能。

## 9. 练习 C · 在同一个文件上对比两种读取路径

使用练习 A 留下的文件，保持输入、读取量和块大小一致。先测试直接读取前后文件页是否进入内存，再对比普通缓冲读取。两个 `fincore` 输出能帮你看直接读前后的驻留情况，最后一个输出对应普通缓冲读之后。

```bash
dd if="$read_file" iflag=nocache count=0 status=none
fincore -o RES,SIZE,FILE "$read_file"
dd if="$read_file" of=/dev/null bs=1M count=32 iflag=direct
fincore -o RES,SIZE,FILE "$read_file"

dd if="$read_file" iflag=nocache count=0 status=none
dd if="$read_file" of=/dev/null bs=1M count=32
fincore -o RES,SIZE,FILE "$read_file"
dd if="$read_file" of=/dev/null bs=1M count=32
```

如果起初 `RES` 接近 0，直接读后仍接近 0，普通缓冲读后升高到约 32 MiB 或更多，就看到了两种路径的差异。因为读取可能触发预读，驻留量可以高于本次实际读取的字节数。最后一次读可以重用这些数据。如果直接读取报 `Invalid argument`，先检查你是否在 Linux 的本地普通磁盘文件系统，文件系统支持和对齐条件会影响这个实验。若缺少 `fincore`，可用已装好的 `pcstat` 查看同一个文件，或者先完成练习 A 的耗时对照。 [GNU dd 手册](https://www.gnu.org/software/coreutils/manual/html_node/dd-invocation.html) · [open(2) 手册](https://man7.org/linux/man-pages/man2/open.2.html)

想亲眼看到 `O_DIRECT` 时，可以用下面的命令单独做一次。`-e trace=...` 只显示相关系统调用，`-yy` 帮你识别文件描述符关联的路径。`dd` 可能通过 `fcntl` 设置 `O_DIRECT`，所以同时看打开和设置标志的调用。用前面没有开启 `strace` 的命令看计时。

```bash
strace -yy -e trace=open,openat,fcntl dd if="$read_file" of=/dev/null bs=1M count=32 iflag=direct status=none
```

原课使用能访问块设备的特权 Docker 容器做对照，这里用自己的普通文件查看同一个标志，能在 Linux 虚拟机里观察同样的机制。

## 10. 缓存命中率和 BCC 工具怎么看

### 先弄懂分母

假设有 10 次读取请求，你统计的是其中多少次可以直接用缓存里的数据，8 次命中、2 次未命中，那么命中率是 `8 ÷ (8 + 2) = 80%`。这里的分母是这 10 次请求。

到了 Linux 内核，**一次应用请求可能读取多页**。其中一些页已经在内存里，另一些需要读取，还有一些可能由预读提前带进内存。BCC 是一套观测工具，eBPF 是它用来观察 Linux 内核活动的机制。`cachestat` 和 `cachetop` 用观察到的页缓存事件估计命中与未命中。读工具输出时，可以对比不同时间段的趋势。要知道业务请求有多快，还要看应用本身的耗时或吞吐。 [BCC cachestat 文档](https://github.com/iovisor/bcc/blob/master/tools/cachestat_example.txt) · [BCC cachetop 文档](https://github.com/iovisor/bcc/blob/master/tools/cachetop_example.txt)

| 工具 | 你想回答的问题 | 输出里优先看什么 |
| --- | --- | --- |
| `free` / `/proc/meminfo` | 目测系统还有多少可用内存，缓存现在占多少？ | `available`、`buff/cache`、`Cached` |
| `pcstat` / `fincore` | 我正在读的这个文件有多少数据在内存里？ | `Cached`、`Percent` 或 `RES` |
| BCC `cachestat` | 在刚过去的采样区间，整个系统有多少页缓存活动？ | `HITS`、`MISSES`、`HITRATIO`，以及活动量的变化 |
| BCC `cachetop` | 在这个区间，哪些进程产生了缓存活动？ | `PID`、`CMD`、`HITS`、`MISSES`，再结合采样时间、读取量和耗时 |

`cachestat` 常见输出还带 `DIRTIES`、`BUFFERS_MB`、`CACHED_MB`。`DIRTIES` 是工具根据内核活动得到的计数，`Dirty` 是 `/proc/meminfo` 中当时等待写回的内存量。`BUFFERS_MB` 和 `CACHED_MB` 是容量列。原课的 `cachestat 1 3` 每秒输出一行、共输出三行，其中一行 `TOTAL=2`、`HITS=2`、`MISSES=0`。只看这个采样内可见的两次活动，命中比例是 100%，也能看出这段时间活动很少。不同版本的列名会变化。 [第 17 讲 · 缓存命中率](https://time.geekbang.org/column/article/75242) · [BCC cachestat 源码](https://github.com/iovisor/bcc/blob/master/tools/cachestat.py)

对照 BCC `cachetop` 的旧版 v0.8.0 和当前上游源码，`READ_HIT%` 和 `WRITE_HIT%` 都用同一个分母，由工具汇总的访问和未命中事件数相加得到。前者的分子是标记页被访问相关的事件数，后者的分子是把页加入页缓存相关的事件数。一次纯读也能让页进入缓存。工具列名里的 `HITS`、`MISSES`、`TOTAL` 是从内核事件得来的计数，应用调用次数和块设备请求次数需要用各自的工具测。 [BCC v0.8.0 源码](https://github.com/iovisor/bcc/blob/v0.8.0/tools/cachetop.py) · [BCC 上游源码](https://github.com/iovisor/bcc/blob/master/tools/cachetop.py)

原课发布后，Linux 6.5 新增了同名的 `cachestat()` 系统调用，可以查询指定文件范围内的缓存页、脏页等数量。它回答的是文件页的状态。这里运行的 BCC `cachestat` 命令观察的是一段时间内的系统缓存活动。 [Linux cachestat(2) 手册](https://man7.org/linux/man-pages/man2/cachestat.2.html)

假设你把 `cachestat` 的某两行摘出来，只保留三列。可以这样读下面的演示数字。

| 采样时应用在干什么 | `HITS` | `MISSES` | `HITRATIO` |
| --- | ---: | ---: | ---: |
| 开始读一个需要从存储加载的文件 | 1,000 | 1,000 | 50% |
| 反复读已经在内存里的同一个文件 | 12,000 | 20 | 约 100% |

第二行在更高的读取活动量下，未命中还少了很多，和实验 A 中“文件页留下来供后续读取”的解释相符。要把这组变化归因到自己的程序，可以换 `cachetop` 核对哪个进程在产生这些活动，再用程序耗时衡量收益。

### 把练习 A 的读取活动放到工具里看

这一步可选。BCC 需要 Linux 内核提供相应的 eBPF 支持，通常需要管理员权限。下面用 Ubuntu / Debian 常见的发行版包举例，在第二个 Linux 终端执行。课文里的 `apt-key`、Ubuntu Xenial 软件源和旧版 `go get` 属于当时的安装方式。现在查看文件驻留，可以直接用 Linux 上已有的 `fincore`。

```bash
# Only if the BCC tools are missing.
sudo apt install bpfcc-tools

# Start system-wide sampling at one-second intervals.
sudo cachestat-bpfcc 1
```

某些发行版或上游安装方式使用 `cachestat` 和 `cachetop` 作为命令名。系统中也可能有同名的其他实现，查看帮助可以确认是否为 BCC 版本。容器或受限环境里如果工具因内核或权限报错，可以继续通过实验 A 的耗时和 `fincore` 来观察页缓存。

回到保留着 `$read_file` 的第一个终端，先读一次，再连续读同一个文件几十次。循环的作用是把活动维持几秒，便于落在工具的采样区间里。

```bash
dd if="$read_file" iflag=nocache count=0 status=none
dd if="$read_file" of=/dev/null bs=1M status=none

for run in {1..60}; do
  dd if="$read_file" of=/dev/null bs=1M status=none
  sleep 0.1
done
```

1. **先看空闲时的输出**。系统里可能本来就有其他进程在读写文件。
2. **再看循环读取期间**。当这批页留在内存时，通常能看到命中活动变多。单次冷读很短，它的信号可能与后续读取混在同一个采样区间里。要专看那一次，可以单独执行前两行，等一两行采样输出后再执行循环。
3. **最后换成按进程看**。在第二个终端按 `Ctrl+C`，运行 `sudo cachetop-bpfcc 1`，然后回到第一个终端再跑循环。每轮会启动一个运行时间很短的 `dd` 进程，所以可能在同一屏看到多条 `CMD` 都是 `dd`、`PID` 各不相同的记录。观察完后按 `Ctrl+C` 退出。

### 清理临时文件

做完练习后，在第一个终端删除练习创建的文件和空目录。

```bash
rm -f -- "${demo_dir:?Create the lab directory first}/read.bin" "$demo_dir/write.bin" "$demo_dir/synced.bin"
rmdir -- "$demo_dir"
```

## 11. 把案例迁移到程序和排查里

| 遇到的现象或问题 | 可以从哪里开始 |
| --- | --- |
| 同一个命令第一遍慢，之后明显变快 | 用同一个输入对比首次访问和重复访问的耗时。是本地文件时，看 `fincore` 的 `RES` 是否随首次访问上升。记录两种测试起点，便于复现 |
| `free` 很小，`buff/cache` 很大 | 看 `available` 和它的变化。比如 `free` 只有 200 MiB、`available` 还有几 GiB，说明内核预计仍有不少空间可供新程序使用 |
| 程序在读很多小块数据，想减少 I/O 开销 | 保持正确性和内存预算的前提下，看看是否能批量读取、顺序处理或重用已经打开的文件。用相同的数据比较总耗时或吞吐 |
| 写日志时很快，突然又卡一下 | 对照写入耗时、`Dirty` / `Writeback` 和存储活动，看延迟是否出现在写回或同步期间。想进一步看某块设备，可以用 `iostat -dx 1`，并先确认文件所在的设备 |
| 命中率很高，程序还是慢 | 看命中事件的数量和程序总耗时，再检查真正耗时的阶段。数据进入内存后，解压、解析和计算也可能占掉大部分时间 |

第 17 讲课后的思考题可以这样回答。同一个慢读案例，从缓存角度出发，先看 `cachetop` 的采样量，再用 `strace` 核对打开标志。从 I/O 等待出发，可以先在 `vmstat` 看 `wa`（CPU 时间中记作 I/O 等待的比例）和 `bi` 是否一起上升，再用 `iostat` 看哪块设备活跃，最后回到进程的系统调用确认读取路径。全机指标适合找方向，进程的耗时和调用才把现象具体落到这个程序上。 [第 17 讲 · 思考](https://time.geekbang.org/column/article/75242) · [vmstat 手册](https://man7.org/linux/man-pages/man8/vmstat.8.html)

如果你写的是一个反复读取 JSON 文件的程序，Page Cache 可以让下一次更快拿到文件字节。每次重新解析 JSON 仍要花 CPU 时间。如果实际慢在解析，可以在应用里缓存已经解析好的对象，并处理文件更新后何时重新加载。用同一组输入对照程序总耗时，就能知道改动是否解决了原来的瓶颈。

### 自测

1. **我读完一个文件，让读文件的进程退出，再起一个新进程读它，还可能命中吗？** 可以。Page Cache 由内核维护。只要需要的页还在，后启动的进程也能用。
2. **我想知道这一个文件是否在内存，应先看 `free`、`fincore`，还是 `cachestat`？** 看 `fincore`。它的 `RES` 对应这个文件当前驻留的大小。
3. **为什么普通 `dd` 写入结束后，我还能在 `Dirty` 里看到待写回的数据？** 因为普通缓冲写入可以在内核接收数据后返回，内核随后安排写回。`conv=fdatasync` 会让 `dd` 等待文件数据同步。
4. **为什么冷启动读文件，运行中还能看到缓存活动？** 开始前的驻留量和运行中的事件是两个时间点。读入和预读会陆续把页带进内存。
5. **看到 `READ_HIT%=100%`，程序读 32 MiB 仍很慢，下一步看哪里？** 先比采样事件数与程序实际读取量，再用 `strace` 查看打开方式。直接 I/O 的主要数据路径可以落在工具统计范围之外。
