# 本机通信契约 v1

本目录定义 Python 参考实现与 C++ 通信进程共享的受理、回执、恢复观察和传输语义。正式入口由每条总线的单一通信执行者处理已受理命令。运行接口、事件、采样环各自独立版本化，配置修订号属于配置服务。

## 周期与输出

一次运行、物理总线和连接代次组成作用域。每个调度周期在尝试 PDO 前分配正整数 `cycle_seq`，无回帧或调用抛错均保留该编号。三项身份和序号共同组成 `CycleIdentity`。跳过的调度时隙单独计数；改变总线、重启或重连时重新绑定作用域。事件通过周期身份关联故障。无对应 PDO 的生命周期事件允许 `cycle_seq=null`。

`OutputConfirmation` 为不可变对象，可保存单路目标或一次 PDO 的完整输出向量，默认当前确认未知。向量按拓扑目录顺序逐通道保存目标，整帧 WKC 决定本次确认状态。请求和完成分别调用 `request` 与 `observe`。只有收到当前尝试的 WKC 确认，才能更新 `last_ack` 和 `last_ack_cycle`。丢回帧保留目标及上一次获得回执的目标。安全策略可在同一调度周期追加一次清零、保持或设定值交换，以 `safety=True` 标记请求与回执并保存独立的 `safety_state`。故障事件保留普通交换原始快照，并另记安全交换的收发时刻及原始 WKC。终端电压实测单列证据。

```python
fault = CycleIdentity(run_id, bus_id, connection_epoch, 42)
uncertain = previous.request(1.0, fault).observe(fault, acknowledged=False)
safety = uncertain.request(0.0, fault, safety=True)
after = safety.observe(fault, acknowledged=zero_wkc_ok, safety=True)
```

`RecoveryObservation.observe(valid, now_ns)` 每周期调用一次，传入 True、False 或 None。False 与 None 分别累计无效及未知次数，均中断连续成功观察。从第一个有效样本至本周期至少 100 ms 且连续至少 100 个有效周期后方可通过。采样间隔严格 1 ms 时，从第 1 次到第 100 次仅经过 99 ms。窗口统计独立于现有故障触发条件。

## 命令、回执和查询

`BoundedCommandLedger` 由一个执行者独占。管理服务为同一作用域的首次命令按投递顺序分配正整数 `command_id`；重试沿用同一个编号、授权代次、截止时刻和参数。外部会话请求 ID 映射到这个编号，转发失败及等待超时均保留映射。多个生产者通过同一管理服务排序。新运行和新连接使用新账本。

1. `admit` 检查作用域、授权代次、截止时刻和参数指纹。新受理的命令为 `pending`。已存在且相同的请求返回当前快照；同号不同内容返回 `id_conflict`。
2. `start` 在即将执行时再次核对截止及授权条件。只有首次 `pending → started` 返回 True。超过截止或授权过期则在账本记录拒绝；已经可能执行的动作遇到代次撤销，`revoke` 将其关闭为未知。
3. `complete` 保存一个有界 JSON 结果，如动作状态、相关周期和原始回执。结果通知丢失时按原编号 `lookup`。首次请求在准入时已过期或代次失效，其编号被水位封存。
4. 满载时优先回收最早准入的终态结果，全部在途时拒收新普通命令。已淘汰或被水位越过的编号返回 `expired_id`。该错误表示原结果无法查询，不能据此推断物理动作成功或失败。紧急清零和停止走独立通道。

## 命名管道帧

头为小端 `<4sHHI`，依次为 `ECVP`、协议版本、帧类型、UTF-8 JSON 正文的字节数。读取固定 12 字节后先调用 `frame_body_length`，正文长度范围 2 字节至 4 MiB。仅解析完整帧。`decode_frame` 拒绝未知版本、未知类型、截断、尾随字节、重复字段、非法 UTF-8、非有限数及额外的顶层字段。

| 帧 | 公共身份以外的必填字段 |
|---|---|
| HELLO = 1 | protocol_version、event_version、ring_layout_version、capacity、slot_bytes、first_cycle_seq、clock_hz |
| COMMAND = 2 | command_id、write_generation、deadline_ns、action、args |
| RESULT = 3 | command_id、state、result；pending/started 的 result 为 null，final 为对象 |
| QUERY = 4 | command_id |
| EVENT = 5 | event_version、event_seq、cycle_seq、occurred_ns、name、details |

各帧均携带 run_id、bus_id、connection_epoch。版本和长度均须在打开数据通路前校验。标识符最多 128 个字符；JSON 容许有限浮点数和有界整数。每层对象最多 4096 项，数组最多 65536 项，最大嵌套深度 16。命令内容仍由各动作自己的校验器核对通道、权限、量程和配置修订。原始整型计数保留整数表示。

## 单生产者、单消费者采样环

整数均为小端。头部前缀采用 `<4sHHIIQ32s`，含 `ECVR`、布局版本、头长 320、容量、槽字节数、首周期序号及作用域 SHA-256。摘要使用 run_id、bus_id、connection_epoch 组成的 JSON 对象，键排序，UTF-8 编码，分隔符为逗号和冒号，保留中文且不插空格。创建前核对总长度 `320 + capacity * slot_bytes`，最高 128 MiB。固定槽宽为 8 的倍数。

| 字节偏移 | 无符号 64 位字段 | 唯一写者 |
|---:|---|---|
| 64 | 已发布槽数，初始 0 | 生产者 |
| 128 | 已释放槽数，初始 0 | 消费者 |
| 192 | 最近真实周期序号，初始 first_cycle_seq − 1 | 生产者 |
| 256 | 源环满导致的累计丢样数，初始 0 | 生产者 |

每槽前 16 字节采用 `<QII`，依次为周期序号、负载字节数、保留字段零。读取者校验长度后仅复制有效负载。业务采样内容由原生采样负载布局承载，本阶段固定环与槽的外层格式。

生产者读取已释放游标，确认有空槽后写完整负载，再以 release 语义发布写游标。消费者以 acquire 语义取得写游标，完整复制后才以 release 语义发布读游标。生产者以 acquire 语义取得此读游标后才复用槽。环满时保留未读数据，跳过新记录并递增源丢样计数。下一记录序号揭示中间缺口；停机稳定快照的最后尝试序号和累计丢样数揭示尾部缺口。活动中独立读取的多个游标可能来自不同瞬间，守恒核对使用停止后的快照或一致性快照协议。

批量通知仅唤醒消费者。写者在发布前死亡，半成品不对读者可见；管理服务为新运行建立新映射和新握手。原生进程和 Python 消费端须使用兼容的跨进程原子访问器。此处 `SampleRingModel` 和单元测试只验证布局、边界及逻辑发布顺序；实际映射、进程崩溃与内存可见性由原生跨进程测试验证。
