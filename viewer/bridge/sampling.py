"""按源样本时间生成保持段；不按逻辑采样点逐个进行 Python 循环。"""
import math
import struct


SOURCE_GAPS = {
    "connection": "源连接代次中断",
    "sequence": "源周期序号中断",
    "scheduled": "源 PDO 调度时隙缺失",
    "stale": "源数据时间中断或过期",
    "out_of_order": "源周期序号或时间回退",
    "tolerating": "总线正在故障容错",
    "recovering": "总线正在观察恢复",
    "invalid": "源数据无效",
}


def source_identity(sample):
    return dict(run_id=sample.get("run_id"), bus_id=sample.get("bus_id"),
                connection_epoch=sample.get("connection_epoch", sample.get("session")),
                cycle_seq=sample.get("cycle_seq", sample.get("seq")))


def source_checkpoint(sample):
    scope = sample.get("run_id"), sample.get("bus_id"), sample.get("connection_epoch", sample.get("session"))
    return scope, sample.get("cycle_seq", sample.get("seq")), Sampler.stamp(sample), sample.get("scheduled_seq")


def source_discontinuity(previous, current, fresh_ns):
    if previous is None:
        return None
    old_scope, old_seq, old_stamp, old_scheduled = previous
    scope, seq, stamp, scheduled = current
    if old_scope != scope:
        return "connection"
    if seq <= old_seq or stamp <= old_stamp:
        return "out_of_order"
    if seq != old_seq + 1:
        return "sequence"
    if old_scheduled is not None and scheduled is not None and scheduled > old_scheduled + 1:
        return "scheduled"
    if stamp - old_stamp > fresh_ns:
        return "stale"
    return None


def source_unavailable(sample):
    health = sample.get("health")
    if health in ("TOLERATING", "RECOVERING"):
        return health.lower()
    if sample.get("ao_valid") is False or health == "FAULT":
        return "invalid"
    return None


class Sampler:
    def __init__(self, mappings, rate, policy, full_scale, target_rate):
        if type(rate) not in (int, float) or not math.isfinite(rate) or not 1 <= rate <= 200000:
            raise ValueError("逻辑采样率必须为 1–200000 Hz")
        if policy == "native" and rate > target_rate * (1+1e-9):
            raise ValueError(f"真实采样策略拒绝 {rate:g} Hz；当前目标 PDO 更新率为 {target_rate:g} Hz")
        self.mappings, self.rate, self.policy, self.full_scale = mappings, rate, policy, full_scale
        self.fresh_ns = max(100_000_000, round(3e9 / target_rate))
        self.previous = None
        self.checkpoint = None
        self.origin = None
        self.epoch_generated = 0
        self.generated = self.held = self.sources = self.clipped = 0

    def pause(self):
        self.previous = self.origin = None
        self.checkpoint = None
        self.epoch_generated = self.generated

    def usable(self, sample):
        values, valid = sample["ai"], sample["valid"]
        return all(index < len(values) and index < len(valid) and valid[index]
                   and values[index] is not None and math.isfinite(values[index])
                   for sources in self.mappings for index, _ in sources)

    def vector(self, sample):
        if not self.usable(sample):
            raise ValueError("映射输入的源数据无效")
        values, valid, mapped, clipped = [], [], [], []
        for sources in self.mappings:
            value = 0.0
            for index, sign in sources:
                value += sample["ai"][index] * sign
            raw = round(value * 32768 / self.full_scale)
            clipped.append(raw < -32768 or raw > 32767)
            values.append(min(32767, max(-32768, raw)))
            mapped.append(bool(sources))
            valid.append(bool(sources))
        self.clipped += sum(clipped)
        return struct.pack("<"+"h"*len(values), *values), valid, mapped, clipped

    @staticmethod
    def stamp(sample):
        return sample.get("host_send_ns") or sample["time_ns"]

    def feed(self, sample, *, checkpoint=None):
        if checkpoint is None:
            checkpoint = source_checkpoint(sample)
        stamp = checkpoint[2]
        previous = self.previous
        if previous is not None:
            gap = source_discontinuity(self.checkpoint, checkpoint, self.fresh_ns)
            if gap:
                raise ValueError(SOURCE_GAPS[gap])
        row, valid, mapped, clipped = self.vector(sample)
        self.sources += 1
        self.origin = stamp if self.origin is None else self.origin
        chunks = []
        if self.policy == "native":
            # Select at most one new physical sample; never manufacture native samples.
            desired = self.origin + (self.generated-self.epoch_generated) * 1e9 / self.rate
            if stamp >= desired:
                chunks.append((row, 1, self.metadata(sample, stamp, 0, valid, mapped, clipped)))
                self.generated += 1
        elif previous is not None:
            end = math.ceil((stamp - self.origin) * self.rate / 1e9 - 1e-9)
            count = max(0, end - (self.generated-self.epoch_generated))
            if count:
                old, old_row, old_valid, old_mapped, old_clipped = previous
                if len(old_row)*count > 512*1024:
                    raise ValueError("数据块过大，请减少虚拟通道数或逻辑采样率")
                start = self.origin + round((self.generated-self.epoch_generated) * 1e9 / self.rate)
                chunks.append((old_row * count, count,
                               self.metadata(old, start, count-1, old_valid, old_mapped, old_clipped)))
                self.generated += count
                self.held += max(0, count-1)
        self.previous = (sample, row, valid, mapped, clipped)
        self.checkpoint = checkpoint
        return chunks

    def metadata(self, sample, start, held, valid, mapped, clipped):
        actual = sample.get("engineering", [])
        engineering = [actual[sources[0][0]] if len(sources) == 1 and sources[0][0] < len(actual)
                       else None for sources in self.mappings]
        return dict(source_identity(sample), source_seq=sample["seq"], source_session=sample["session"],
                    logical_start_ns=start, logical_interval_ns=1e9/self.rate,
                    host_send_ns=sample.get("host_send_ns"), host_return_ns=sample.get("host_return_ns"),
                    timestamp_source="host_pdo_exchange", valid=valid, mapped=mapped, clipped=clipped,
                    held_count=held, sampling=self.policy, full_scale=self.full_scale,
                    source_interval_ms=sample.get("interval_ms"), engineering=engineering,
                    scheduled_seq=sample.get("scheduled_seq"), missed_slots=sample.get("missed_slots"),
                    output_confirmation=sample.get("output_confirmation"),
                    safety_receipt=sample.get("safety_receipt"))
