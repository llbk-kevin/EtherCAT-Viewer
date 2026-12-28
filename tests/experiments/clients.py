"""联合负载使用两个只读 TCP 客户端。仅连接本次实验创建的回环监听。"""
import asyncio
import json
import struct
import time

from viewer.bridge import protocol as wire
from viewer.soak import LongSeries


RATE = 2000
BATCH_MS = 50


class Reader:
    def __init__(self, card, scope):
        self.card = card
        self.scope = tuple(scope)
        self.legacy = card["profile"] == "legacy"
        self.sequence = 0
        self.first_ms = None
        self.requested = self.last_ns = 0
        self.reset()

    def reset(self):
        # 预热后保留最后一帧序号，检测跨越计量边界的丢帧。
        self.frames = self.size = self.samples = self.gaps = 0
        self.held = self.source_gaps = self.invalid = 0
        self.latency = LongSeries()

    def frame(self, data):
        now = time.perf_counter_ns()
        if self.legacy:
            if len(data) != 1460 or data[:2] != b"\xaa\xaa":
                raise ValueError("原版 ADC 帧头或长度错误")
            seq, = struct.unpack_from("<I", data, 12)
            count = 90  # A111 固定 8 路，720 个 16 位数
        else:
            if len(data) < 4:
                raise ValueError("扩展采集块缺少元数据长度")
            offset = 4 + struct.unpack_from("<I", data)[0]
            if not 4 < offset <= len(data):
                raise ValueError("扩展采集块元数据越界")
            meta = json.loads(data[4:offset].decode("utf-8"))
            seq, count = meta["sequence"], meta["sample_count"]
            n = len(self.card["ai"])
            if (tuple(meta[k] for k in ("run_id", "bus_id", "connection_epoch")) != self.scope or
                    meta["channel_count"] != n or meta["channels"] != list(range(n))
                    or meta["encoding"] != "i16le" or len(data)-offset != count*n*2
                    or type(count) is not int or count <= 0 or meta["held_count"] != count-1
                    or meta["mapped"] != [True]*n or len(meta["valid"]) != n):
                raise ValueError("扩展采集块的来源、布局或保持点数不符")
            stamp = meta["host_send_ns"]
            if type(stamp) is not int or not 0 < stamp <= now:
                raise ValueError("扩展采集块时间不在本机时基中")
            self.latency.append((now - stamp) / 1e6)
            self.held += meta["held_count"]
            self.source_gaps += int(bool(meta.get("source_gap_before")))
            self.invalid += int(not all(meta["valid"]))
        expected = self.sequence + 1
        if seq != (expected & 0xffffffff if self.legacy else expected):
            self.gaps += 1
        if self.first_ms is None:
            self.first_ms = (now - self.requested) / 1e6
        self.sequence = seq
        self.frames += 1
        self.size += len(data) + (0 if self.legacy else 12)
        self.samples += count
        self.last_ns = now

    async def run(self):
        reader, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", self.card["port"]), 3)
        try:
            async def read(opcode):
                code, payload = await asyncio.wait_for(wire.read_extended(reader), 3)
                if code != opcode:
                    raise ValueError(f"扩展数据流收到意外操作码 0x{code:04X}")
                return payload

            if self.legacy:
                request = wire.legacy_command(0xA111, bytes(4))
            else:
                hello = json.loads(await read(wire.CAPS))
                caps = hello["capabilities"]
                if (not hello["ok"] or caps["bus_id"] != self.scope[1] or caps["card"]["id"] != self.card["id"]
                        or caps["card"]["ai"] != self.card["ai"] or any(caps["card"]["ao_writable"])):
                    raise ValueError("连到非本次实验的扩展虚拟卡")
                request = wire.extended_json(wire.START, dict(id=1, channels=list(range(len(self.card["ai"]))),
                                                               rate_hz=RATE, metadata="on_change"))
            self.requested = time.perf_counter_ns()
            writer.write(request)
            await asyncio.wait_for(writer.drain(), 3)
            if not self.legacy:
                reply = json.loads(await read(wire.START))
                if reply.get("ok") is not True or reply.get("id") != 1:
                    raise ValueError("扩展采集未获确认")
            while True:
                self.frame(await asyncio.wait_for(reader.readexactly(1460), 3)
                           if self.legacy else await read(wire.DATA))
        finally:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), 2)
            except (OSError, TimeoutError):
                pass

    def report(self, seconds):
        result = dict(frames=self.frames, frame_gaps=self.gaps, bytes=self.size,
                      first_data_ms=self.first_ms, samples=self.samples,
                      logical_hz=self.samples / seconds if seconds else None)
        if not self.legacy:
            result.update(held_points=self.held, source_gaps=self.source_gaps, invalid_frames=self.invalid,
                          send_to_client_ms=self.latency.summary())
        return result
