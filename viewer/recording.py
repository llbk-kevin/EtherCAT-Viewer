"""按连接代次封存录制。下载只能引用当前任务或上一份确已写完的任务。"""
import csv
from copy import deepcopy
import io
import json
from datetime import datetime
from functools import partial
from uuid import uuid4

from .diagnostics import BoundedCSVWriter


def csv_rows(samples, recording_id=""):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    for s in samples:
        writer.writerow([s["seq"],s["time_ns"],s["mode"],s["wkc"],s["expected_wkc"],*s["raw"],*s["ai"],
                         *s["valid"],*(json.dumps(f) for f in s["flags"]),*s["ao"],s["ao_valid"],s["period_ms"],
                         s["interval_ms"],s["roundtrip_ms"],s.get("host_send_ns"),s.get("host_return_ns"),
                         *s.get("engineering",[None]*len(s["ai"])),*s.get("ao_engineering",[None]*len(s["ao"])),s.get("bus_id",""),json.dumps(s.get("typed",[]),ensure_ascii=False),
                         s.get("run_id"),s.get("connection_epoch"),s.get("cycle_seq",s.get("seq")),
                         json.dumps(s.get("output_confirmation"),ensure_ascii=False),s.get("planned_ns"),s.get("finished_ns"),
                         s.get("published_ns"),s.get("consumed_ns"),s.get("scheduled_seq"),s.get("missed_slots",0),
                         s.get("cycle_outcome"),json.dumps(s.get("ordinary_output_confirmation"),ensure_ascii=False),
                         json.dumps(s.get("safety_receipt"),ensure_ascii=False),recording_id])
    return stream.getvalue()


def csv_header(nai, nao):
    return ["seq","monotonic_ns","mode","wkc","expected_wkc",
            *[f"{field}{i}" for field in ("raw","ai_v","valid","flags") for i in range(1,nai+1)],
            *[f"ao_v{i}" for i in range(1,nao+1)],"ao_valid","target_period_ms","interval_ms","roundtrip_ms",
            "host_send_ns","host_return_ns",*[f"ai_engineering{i}" for i in range(1,nai+1)],
            *[f"ao_engineering{i}" for i in range(1,nao+1)],"bus_id","typed_channels_json",
            "run_id","connection_epoch","cycle_seq","output_confirmation_json","planned_ns","finished_ns","published_ns","consumed_ns","scheduled_seq","missed_slots",
            "cycle_outcome","ordinary_output_confirmation_json","safety_receipt_json","recording_id"]


def channel_document(catalog, profiles):
    rows = []
    for kind in ("ai", "ao", "typed"):
        for position, channel in enumerate(catalog.get(kind, []), 1):
            ident = channel["id"]
            profile = profiles.get(ident, {})
            rows.append(dict(id=ident, kind=channel.get("kind", kind), column=(
                f"{kind}_v{position}" if kind != "typed" else "typed_channels_json"),
                name=profile.get("name") or channel.get("name") or channel.get("label") or ident,
                source=channel.get("full_name") or channel.get("label") or channel.get("name"),
                module_id=channel.get("module_id"), unit=channel.get("unit", "V" if kind != "typed" else ""),
                calibration=profile.get("calibration"), engineering=profile.get("engineering")))
    return deepcopy(rows)


class RecordingSession:
    """录制状态仅由服务事件循环推进。CSV 和配套 JSON 在同一写线程中完成。"""
    recording_id = None
    record_tail = None
    recording_info = None
    previous_recording = None
    record_error = None

    def begin_recording(self, folder):
        if self.recording:
            raise ValueError("正在记录")
        if self.recording_status() == "flushing":
            raise ValueError("上一段记录仍在写入，请稍后重试")
        ident = uuid4().hex
        config = self.settings.data
        catalog = self.status.get("channels", {})
        bus = config["id"]
        now = datetime.now().astimezone()
        target = folder / f"{bus}-live-{now:%Y%m%d-%H%M%S}-{ident}.csv"
        nai = len(catalog.get("ai", []))
        nao = len(catalog.get("ao", self.status.get("ao", [])))
        header = csv_header(nai, nao)
        self.recording_scope = tuple(self.worker.current_scope)
        self.recording_id = ident
        self.recording_info = dict(recording_id=ident, filename=target.name, started_at=now.isoformat(),
                                   bus_id=bus, bus_name=config.get("name"), revision=config.get("revision", 0))
        document = dict(self.recording_info, format_version=1,
                        run_id=self.recording_scope[0], connection_epoch=self.recording_scope[2],
                        channels=channel_document(catalog, config.get("channels", {})))
        self.record_tail = "complete"
        self.record_stop_reason = self.record_error = None
        self.recording = target
        self.csv_writer = BoundedCSVWriter(target, header, partial(csv_rows, recording_id=ident),
                                           metadata=document)

    def record_stop(self):
        if self.csv_writer:
            if isinstance(self.csv_writer, BoundedCSVWriter):
                self.csv_writer.finish_info = dict(tail=self.record_tail, stop_reason=self.record_stop_reason)
            self.csv_writer.stop()
        self.recording = None

    def recording_status(self):
        writer = getattr(self, "csv_writer", None)
        if not writer:
            return "idle"
        if not writer.finished.is_set():
            return "recording" if self.recording else "flushing"
        self.recording = None
        if writer.error:
            self.record_error = writer.error
            self.record_tail = "unknown"
            return "failed"
        self.last_recording = writer.path
        if self.recording_info:
            self.previous_recording = dict(self.recording_info, tail=self.record_tail)
        return "complete"

    def recording_fields(self):
        state = self.recording_status()
        return dict(recording=state=="recording", recording_state=state, export=state=="complete",
                    recording_id=self.recording_id, recording_info=self.recording_info,
                    record_tail=self.record_tail if state in ("complete","failed") else None,
                    previous_recording=self.previous_recording if state!="complete" else None,
                    record_error=self.record_error, record_stop_reason=getattr(self, "record_stop_reason", None))

    def recorded_file(self, ident, format_name):
        state = self.recording_status()
        if not ident:
            if state != "complete":
                raise ValueError("当前录制尚未完成或写入失败，无法下载")
            ident = self.recording_id
        if (not self.last_recording or not self.previous_recording or
                ident != self.previous_recording["recording_id"]):
            raise KeyError("此总线没有对应的已完成录制")
        if format_name not in ("csv", "metadata"):
            raise ValueError("仅支持 CSV 或配套 JSON")
        return self.last_recording if format_name == "csv" else self.last_recording.with_suffix(".json")
