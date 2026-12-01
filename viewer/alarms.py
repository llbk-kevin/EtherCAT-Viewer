"""逐周期合并通道报警，未知数据不产生虚假的恢复事件。"""
from dataclasses import dataclass

ALARM_FLAGS = ("underrange", "overrange", "error", "sync_error", "invalid", "overflow", "underflow")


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
        if sample.get("wkc") != sample.get("expected_wkc") or sample.get("wkc") is None:
            return []
        stamp = sample.get("host_send_ns") or sample["time_ns"]
        rows = []
        for index, flags in enumerate(sample.get("flags", [])):
            catalog = channels.get("ai", [])
            ident = catalog[index]["id"] if index < len(catalog) else f"AI{index+1}"
            rows.append((ident, flags))
        for row in sample.get("typed", []):
            rows.append((row.get("id") or row.get("channel_id"), row.get("flags")))
        events = []
        for ident, flags in rows:
            if not ident or flags is None:
                continue
            state = tuple(key for key in ALARM_FLAGS if flags.get(key))
            before = self.episodes.get(ident)
            if before and before.flags == state:
                before.last_ns, before.samples = stamp, before.samples+1
                continue
            if before or state:
                events.append(dict(channel_id=ident, flags=list(state), previous_flags=list(before.flags) if before else [],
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
