"""逐周期合并通道报警，未知数据不产生虚假的恢复事件。"""
from dataclasses import dataclass
from .pdo import FLAGS

ALARM_FLAGS = ("underrange", "overrange", "error", "sync_error", "invalid", "overflow", "underflow")
STATUS_MASKS = {name: 1 << (sub-1) for sub, name in FLAGS.items() if name in ALARM_FLAGS}


def alarm_state(flags, valid):
    """缺少本轮映像时不关闭既有报警。独立状态位与紧凑字取并集。"""
    if flags is None:
        return None
    status = flags.get("status")
    packed = status if type(status) is int else 0
    active = tuple(key for key in ALARM_FLAGS if flags.get(key) or packed & STATUS_MASKS.get(key, 0))
    if active:
        return active
    if valid is None or any(flags.get(k, False) is None for k in (*ALARM_FLAGS, "status")):
        return None
    return () if valid else ("invalid",)


@dataclass
class AlarmEpisode:
    flags: tuple
    first_ns: int
    last_ns: int
    samples: int = 1


class ChannelAlarms:
    def __init__(self):
        self.episodes = {}
        self.identity = None

    def observe(self, sample, channels):
        identity = (sample.get("run_id"), sample.get("bus_id"), sample.get("connection_epoch"), sample.get("session"))
        if self.identity != identity:
            # 新连接不能把上一连接的未知状态报告为已恢复。
            self.episodes.clear()
            self.identity = identity
        if (sample.get("wkc") != sample.get("expected_wkc") or sample.get("wkc") is None
                or sample.get("cycle_outcome","ok") != "ok"):
            return []
        stamp = sample.get("host_send_ns") or sample["time_ns"]
        rows = []
        catalog = channels.get("ai", [])
        validity = sample.get("valid")
        for index, flags in enumerate(sample.get("flags", [])):
            channel = catalog[index] if index < len(catalog) else {"id":f"AI{index+1}"}
            valid = True if validity is None else validity[index] if index < len(validity) else None
            rows.append((channel, alarm_state(flags,valid)))
        for row in sample.get("typed", []):
            rows.append((row, alarm_state(row.get("flags"),row.get("valid"))))
        events = []
        for channel, state in rows:
            ident = channel.get("id") or channel.get("channel_id")
            if not ident or state is None:
                continue
            before = self.episodes.get(ident)
            if before and before.flags == state:
                before.last_ns, before.samples = stamp, before.samples+1
                continue
            if before or state:
                events.append(dict(channel_id=ident, flags=list(state), previous_flags=list(before.flags) if before else [],
                                   channel_name=channel.get("full_name") or channel.get("label") or channel.get("name") or ident,
                                   wkc=sample.get("wkc"),expected_wkc=sample.get("expected_wkc"),
                                   first_ns=before.first_ns if before else stamp, last_ns=stamp,
                                   affected_samples=before.samples if before else 1,
                                   duration_ms=(stamp-before.first_ns)/1e6 if before else 0,
                                   restored=not state, occurred_ns=stamp,
                                   run_id=sample.get("run_id"), bus_id=sample.get("bus_id"),
                                   connection_epoch=sample.get("connection_epoch"),
                                   cycle_seq=sample.get("cycle_seq",sample.get("seq"))))
            if state:
                self.episodes[ident] = AlarmEpisode(state,stamp,stamp)
            else:
                self.episodes.pop(ident,None)
        return events
