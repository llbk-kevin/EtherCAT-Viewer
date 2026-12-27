r"""Vue 浏览器验收专用内存模型。运行 .venv\Scripts\python.exe tests/browser/fixture_server.py。

仅监听 127.0.0.1:18888，无物理网卡、TCP 虚拟卡监听器或磁盘配置。GET /__test/state
读模型状态与命令记录。POST /__test/scenario 的 name 可取 reset、disconnect_web、epoch、
fail_next、late_next、lost_next、stale、resume、fault、typed。可指定 bus_id、action、delay_ms。
"""
import asyncio
from collections import deque
from contextlib import asynccontextmanager, suppress
from copy import deepcopy
import csv
from dataclasses import asdict
from datetime import datetime
import io
from itertools import count
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from uuid import uuid4
import zipfile

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import uvicorn

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from viewer.bridge.config import preset, validate_config
from viewer.calibration import drive_voltage, engineering_value, engineering_voltage, reviewed_output, two_point
from viewer.configuration import SettingError, changed_impact, make_plan, merge_cards
from viewer.recording import channel_document, csv_header, csv_rows
from viewer.drivers.catalog import module_catalog
from viewer.diagnostics import FIELDS
from viewer.generator import build_wave
from viewer.requests import RequestLedger
from viewer.settings import GLOBAL_STARTUP, bus_defaults, stored_bus, validate, validate_bus
from viewer.topology import PRODUCTS, confirm, discover

ORIGIN = "http://127.0.0.1:18888"
LABEL = "隔离浏览器模型 · 内存配置 · 无实机"
CHAIN = ("EK1100", "EL3104", "EL4134", "EK1100", "EL3104", "EL4134", "EL5152", "EL3202")
EXPECTED_WKC = 10
ROUNDTRIP_MS = .2
page_revisions = count(1)


def model_config(ident):
    products = {name: code for code, (name, _, _) in PRODUCTS.items()}
    nodes = [SimpleNamespace(name=name, man=2, id=products[name], rev=1) for name in CHAIN]
    config = bus_defaults(ident, f"模型总线 {ident.upper()}")
    config["topology"] = confirm(discover(nodes, ident))
    config["topology"]["devices"] = [
        {**module, "module_id": module["id"], "supported": module["kind"] != "unsupported",
         **{key: f"0x{module[key]:08X}" for key in ("vendor", "product", "revision")}}
        for module in config["topology"]["modules"]
    ]
    config["hardware"]["interface"] = "model-nic-" + ident
    config["bridge"]["fingerprint"] = config["topology"]["fingerprint"]
    return validate_bus(config)


class Bus:
    def __init__(self, config, online=False):
        self.config = config
        self.id = config["id"]
        self.run = uuid4().hex
        self.session = 0
        self.connection = "OP" if online else "DISCONNECTED"
        self.events = deque(maxlen=120)
        self.history = deque(maxlen=600)
        self.record = deque(maxlen=2000)
        self.recording = self.recorded = self.stale = False
        self.recording_info = None
        self.typed = {}
        self.runtime = {}
        self.ledger = RequestLedger(capacity=64)
        self.review = None
        self.new_epoch()
        self.log("connection", "隔离模型已加载八从站" if len(self.config["topology"]["devices"]) == 8 else "隔离模型已加载")

    def zero(self):
        count = len(self.config["topology"]["channels"]["ao"])
        self.owners = ["locked"] * count
        self.targets = [0.0] * count
        self.waves = [None] * count
        self.runtime.clear()
        self.safety_pending = True

    def new_epoch(self):
        self.session += 1
        self.epoch = uuid4().hex
        self.seq = 0
        self.latest = None
        self.samples = deque(maxlen=25)
        self.zero()
        self.safety_pending = False
        self.last_safety = None

    def scope(self):
        return dict(bus_id=self.id, run_id=self.run, session=self.session, connection_epoch=self.epoch)

    def history_point(self, wall_ms, seq, wkc):
        period = self.config["hardware"]["period_ms"]
        values = dict(self.scope(), time_ms=wall_ms, cycle_seq=seq, interval_ms=period, period_ms=period,
                      roundtrip_ms=ROUNDTRIP_MS, wkc=wkc, expected_wkc=EXPECTED_WKC)
        return [values.get(field) for field in FIELDS]

    def log(self, category, message, fault=False):
        now = time.time() * 1000
        event = dict(self.scope(), event_id=uuid4().hex, revision=1, id=len(self.events) + 1,
                     time_ms=now, time=datetime.now().isoformat(), category=category, message=message,
                     severity="error" if fault else "info", fragment_state="none")
        if fault:
            # A deterministic three-cycle illustration, deliberately independent of machine timing.
            target = self.config["hardware"]["period_ms"]
            rows = [self.history_point(now + i*target, self.seq + i, 0 if i == 0 else EXPECTED_WKC) for i in (-1, 0, 1)]
            event.update(fragment_state="complete", before={"rows": rows[:2]}, after={"rows": rows[2:]},
                         coverage={"received_cycles": 3}, cycle_seq=self.seq)
        self.events.append(event)

    def tick(self):
        if self.connection != "OP" or self.stale:
            return
        self.seq += 1
        now = time.monotonic_ns()
        topology = self.config["topology"]
        ao = [wave.voltage_at(now) if wave else target for wave, target in zip(self.waves, self.targets)]
        ai = [ao[i] if i < len(ao) else 0.0 for i in range(len(topology["channels"]["ai"]))]
        typed = []
        for channel in topology["channels"]["typed"]:
            counter = channel["kind"] == "counter"
            value = self.typed.get(channel["id"], self.seq + 100 if counter else (23.4 if channel["channel"] == 1 else None))
            typed.append(dict(channel, channel_id=channel["id"], value=value, valid=value is not None, resolution=1 if counter else .1,
                              flags={"input_a": bool(self.seq % 2), "input_b": True} if counter else {"error": value is None}))
        valid = [True] * len(ai)
        cycle = dict(self.scope(), cycle_seq=self.seq)
        ordinary = dict(state="acknowledged", requested=ao, attempt_cycle=cycle, last_ack=ao, last_ack_cycle=cycle,
                        safety_state="not_requested", safety_requested=None, safety_cycle=None)
        confirmation = ordinary.copy()
        if self.safety_pending:
            self.last_safety = dict(state="acknowledged", requested=ao, cycle=cycle, send_ns=now,
                                    return_ns=now+200_000, occurred_ns=now+200_000, wkc=EXPECTED_WKC, expected_wkc=EXPECTED_WKC)
            confirmation.update(safety_state="acknowledged", safety_requested=ao, safety_cycle=cycle)
            self.safety_pending = False
        def engineering(kind, values):
            return [engineering_value(v, self.config["channels"].get(ch["id"], {}))
                    for ch, v in zip(topology["channels"][kind], values)]
        self.latest = dict(self.scope(), seq=self.seq, time_ns=now, ai=ai, ao=ao, valid=valid,
                           raw=[round(v*3276) for v in ai], flags=[{} for _ in ai], ao_valid=True, typed=typed,
                           engineering=engineering("ai", ai), ao_engineering=engineering("ao", ao), wkc=EXPECTED_WKC,
                           expected_wkc=EXPECTED_WKC, output_confirmation=confirmation, ordinary_output_confirmation=ordinary,
                           last_exchange_confirmation=confirmation, safety_receipt=self.last_safety)
        self.samples.append(self.latest)
        self.history.append(self.history_point(time.time()*1000, self.seq, EXPECTED_WKC))
        if self.recording:
            period = self.config["hardware"]["period_ms"]
            self.record.append(dict(self.latest,mode="MODEL",interval_ms=period,period_ms=period,roundtrip_ms=ROUNDTRIP_MS))


class Fixture:
    def __init__(self):
        self.buses = {key: Bus(model_config(key), online=key == "a") for key in ("a", "b")}
        self.controller = None
        self.clients = {}
        self.resumable = deque(maxlen=64)
        self.generation = uuid4().hex
        self.revision = 1
        self.commands = deque(maxlen=128)
        self.next_effect = {}
        self.protection = 0

    def bus(self, ident=None):
        bus = self.buses.get(ident or next(iter(self.buses)))
        if bus is None:
            raise HTTPException(404, "模型总线不存在")
        return bus

    def summaries(self):
        return [dict(id=b.id, name=b.config["name"], connection=b.connection, interface=b.config["hardware"]["interface"],
                     period_ms=b.config["hardware"]["period_ms"], station_count=len(b.config["topology"]["stations"]),
                     wkc=EXPECTED_WKC if b.connection == "OP" else None, expected_wkc=EXPECTED_WKC) for b in self.buses.values()]

    def document(self):
        return dict(version=4, revision=self.revision, startup={k: self.bus().config["startup"][k] for k in GLOBAL_STARTUP},
                    buses=[stored_bus(b.config) for b in self.buses.values()])

    def status(self, bus, token):
        config = bus.config
        top = config["topology"]
        online = bus.connection == "OP"
        devices = [dict(d, state=8 if online else 1, al_status=0) for d in top["devices"]]
        period = config["hardware"]["period_ms"]
        readback = {"hardware/sync": config["hardware"]["sync"]}
        for ident, module in config["modules"].items():
            for key, value in module.items():
                readback[f"modules/{ident}/{key}"] = value
                if isinstance(value, list):
                    readback.update({f"modules/{ident}/{key}/{i}": v for i, v in enumerate(value)})
        return dict(bus.scope(), page_revision=next(page_revisions), app_version="隔离模型", bus_name=config["name"], buses=self.summaries(), ready=online,
                    controller=bool(token and self.controller == token), controller_busy=bool(self.controller),
                    connection=bus.connection, config_revision=self.revision, health="TOLERATING" if bus.stale else "NORMAL",
                    period_ms=period, interface=config["hardware"]["interface"], mode="LIVE", reason=LABEL,
                    expected_wkc=EXPECTED_WKC, wkc=EXPECTED_WKC if online else None, seq=bus.seq, errors=0, missed=0,
                    output_owners=list(bus.owners), targets=list(bus.targets), wave_tasks=[asdict(w) if w else None for w in bus.waves],
                    zero="模型零目标回执" if not any(bus.targets) else "", authorization_available=True,
                    output_confirmation=(bus.latest or {}).get("output_confirmation", {"state": "unknown"}) if online and not bus.stale else {"state": "unknown"},
                    ordinary_output_confirmation=(bus.latest or {}).get("ordinary_output_confirmation", {"state": "unknown"}),
                    last_exchange_confirmation=(bus.latest or {}).get("last_exchange_confirmation", {"state": "unknown"}),
                    safety_receipt=bus.last_safety,
                    discovery=bus.review, topology=top, devices=devices, channels=top["channels"], fingerprint=top["fingerprint"],
                    channel_profiles=config["channels"], hardware_details=[dict(d, supported_modes=15) for d in devices],
                    parameter_readback=dict(connected=online, values=readback if online else {}),
                    timing=dict(interval=dict(latest=period), roundtrip=dict(latest=ROUNDTRIP_MS), update_hz=1000/period),
                    bridge=dict(config=config["bridge"], active=bool(bus.runtime), cards=list(bus.runtime.values()), native_hz=1000/period),
                    recording=bus.recording, recording_state="recording" if bus.recording else "complete" if bus.recorded else "idle",
                    recording_info=bus.recording_info,recording_id=bus.recording_info["recording_id"] if bus.recording_info else None,
                    export=bus.recorded)

    def save(self, bus, data):
        self.revision += 1
        bus.config = {**data, "revision": self.revision}
        for other in self.buses.values():
            other.config["revision"] = self.revision
            other.config["startup"].update({k: bus.config["startup"][k] for k in GLOBAL_STARTUP})


model = Fixture()


@asynccontextmanager
async def lifespan(app):
    async def clock():
        while True:
            for bus in model.buses.values():
                bus.tick()
            await asyncio.sleep(.1)
    task = asyncio.create_task(clock())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)
app.mount("/static/ui", StaticFiles(directory=ROOT/"build/frontend", check_dir=False))
app.mount("/static", StaticFiles(directory=ROOT/"viewer/static"))


@app.middleware("http")
async def local_only(request, call_next):
    if request.headers.get("host") != "127.0.0.1:18888" or request.headers.get("origin", ORIGIN) != ORIGIN:
        return Response("仅供本机 18888 隔离模型使用", status_code=403)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/")
def root():
    path = ROOT/"build/frontend/index.html"
    if not path.exists():
        raise HTTPException(503, "请先构建 Vue 页面")
    return HTMLResponse(path.read_text(encoding="utf-8").replace("<title>", "<title>【隔离浏览器模型】"))


@app.get("/api/config")
async def config(bus_id: str = ""):
    b = model.bus(bus_id)
    return dict(selected_bus_id=b.id, config=dict(b.config, revision=model.revision), document=model.document(), buses=model.summaries(),
                path=LABEL, module_catalog=module_catalog(), capabilities=model.status(b, None)["hardware_details"],
                login=dict(supported=True, enabled=b.config["startup"]["login"], reason=LABEL), error="")


@app.get("/api/status")
async def status(request: Request, bus_id: str = ""):
    result = model.status(model.bus(bus_id), request.headers.get("x-viewer-session"))
    for key in ("run_id", "connection_epoch", "session"):
        if key in request.query_params and request.query_params[key] != str(result[key]):
            raise HTTPException(409, "模型连接代次已改变")
    return result


@app.get("/api/adapters")
async def adapters():
    return {"items": [dict(name="模型网卡 " + b.id.upper(), interface="model-nic-" + b.id, status="Up", speed="100 Mbps")
                      for b in model.buses.values()]}


@app.get("/api/bridge/network")
async def addresses():
    return {"addresses": ["127.0.0.1"]}


@app.get("/api/events")
async def events(bus_id: str = "", category: str = "", scope: str = "bus"):
    buses = model.buses.values() if scope == "all" else [model.bus(bus_id)]
    rows = [e for bus in buses for e in bus.events if not category or e["category"] == category]
    return dict(generation=model.generation, events=sorted(rows, key=lambda e:e["time_ms"]))


@app.get("/api/events/{event_id}")
async def event(event_id: str, bus_id: str = "", generation: str = "", scope: str = "bus"):
    if generation and generation != model.generation:
        raise HTTPException(410, "模型片段已过期")
    buses = model.buses.values() if scope == "all" else [model.bus(bus_id)]
    for row in (row for bus in buses for row in bus.events):
        if row["event_id"] == event_id:
            return dict(event=row, generation=model.generation)
    raise HTTPException(404, "模型事件不存在")


@app.get("/api/diagnostics/history")
async def history(bus_id: str = "", start: float = 0, end: float | None = None, limit: int = 4000):
    return {"fields": FIELDS, "rows": [r for r in model.bus(bus_id).history if r[0] >= start and (end is None or r[0] <= end)][:max(0, limit)]}


@app.get("/api/diagnostics/export")
async def export(bus_id: str = "",scope:str="bus"):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
        for bus in (model.buses.values() if scope=="all" else [model.bus(bus_id)]):
            prefix=bus.id+"/" if scope=="all" else ""
            archive.writestr(prefix+"model-events.json", json.dumps(list(bus.events),ensure_ascii=False))
            archive.writestr(prefix+"诊断历史.json",json.dumps(dict(bus_id=bus.id,fields=FIELDS,rows=list(bus.history))))
    return Response(data.getvalue(), media_type="application/zip", headers={"Content-Disposition": "attachment; filename=model-events.zip"})


@app.get("/api/recording")
async def recording(bus_id: str = "", recording_id:str="",format:str="csv"):
    b = model.bus(bus_id)
    if not b.recorded or (recording_id and recording_id!=b.recording_info["recording_id"]):
        raise HTTPException(404, "尚无模型记录")
    if format=="metadata":
        return Response(json.dumps(b.recording_info,ensure_ascii=False),media_type="application/json",
                        headers={"Content-Disposition":"attachment; filename=model-recording.json"})
    data = io.StringIO(newline="")
    writer = csv.writer(data)
    catalog = b.config["topology"]["channels"]
    writer.writerow(csv_header(len(catalog["ai"]),len(catalog["ao"])))
    data.write(csv_rows(b.record,b.recording_info["recording_id"]))
    return Response(data.getvalue(), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=model-recording.csv"})


class Command(BaseModel):
    id: str = Field(min_length=1, max_length=80)
    sequence: int = Field(gt=0, strict=True)
    action: str
    args: dict = Field(default_factory=dict)


def outputs(bus, action, args):
    ids = [row["id"] for row in bus.config["topology"]["channels"]["ao"]]
    selected = args.get("channel_ids", [args.get("channel_id")])
    indices = [ids.index(key) for key in selected]
    if bus.connection != "OP" or bus.stale:
        raise ValueError("模型总线尚未就绪")
    if action == "arm":
        if any(bus.owners[i] not in ("web", "locked") for i in indices):
            raise ValueError("其他控制方已获授权")
        for i in indices:
            bus.owners[i] = "web"
    elif action == "lock_channel":
        for i in indices:
            bus.targets[i], bus.owners[i], bus.waves[i] = 0.0, "locked", None
    else:
        index, = indices
        if bus.owners[index] != "web":
            raise ValueError("当前通道未授权给网页")
        if action == "wave":
            bus.waves[index] = build_wave(args["shape"], args["peak"], args["frequency"],
                                          bus.config["hardware"]["period_ms"], time.monotonic_ns())
        else:
            profile = bus.config["channels"][ids[index]]
            value = (engineering_voltage(args["engineering"], profile) if "engineering" in args else args.get("voltage")) if action == "set_output" else 0
            drive_voltage(value, profile)
            bus.targets[index], bus.waves[index] = value, None


def bridge(bus, action, args):
    config = bus.config
    topology = config["topology"]
    if action == "bridge_preset":
        return {"config": preset(topology["channels"], topology["fingerprint"], args["profile"], bus.id)}
    if action == "bridge_save":
        data = args["config"]
        if "base_config" in args:
            data = merge_cards(config["bridge"], args["base_config"], data)
        checked = validate_config(data, topology["channels"], topology["fingerprint"], ["127.0.0.1"], bus.id)
        before = {card["id"]: card for card in config["bridge"]["cards"]}
        after = {card["id"]: card for card in checked["cards"]}
        if any(before.get(ident) != after.get(ident) for ident in bus.runtime):
            raise ValueError("请先停止受影响的模型虚拟卡")
        model.save(bus, {**config, "bridge": checked})
        return {"config": checked}
    cards = [c for c in config["bridge"]["cards"] if not args.get("card") or c["id"] == args["card"]]
    if args.get("card") and not cards:
        raise ValueError("模型虚拟卡不存在")
    ao = [ch["id"] for ch in topology["channels"]["ao"]]
    receipts = []
    for card in cards:
        ident = card["id"]
        mapped = [ao.index(key) for key, writable in zip(card["ao"], card["ao_writable"]) if key and writable]
        if action == "bridge_start" and card["enabled"]:
            if bus.connection != "OP":
                raise ValueError("请先连接模型总线")
            bus.runtime.setdefault(ident, dict(id=ident, name=card["name"], listening=True, authorized=False, controller=None,
                                              address=f'{card["host"]}:{card["port"]}', connections=0, physical_ao=[], sessions=[]))
        elif action == "bridge_authorize":
            if ident not in bus.runtime or any(bus.owners[i] not in ("locked", ident) for i in mapped):
                raise ValueError("模型输出不可授权")
            bus.runtime[ident]["authorized"] = True
            for i in mapped:
                bus.owners[i] = ident
        elif action == "bridge_stop" and ident in bus.runtime:
            owned = [i for i in mapped if bus.owners[i] == ident]
            for i in owned:
                bus.owners[i], bus.targets[i], bus.waves[i] = "locked", 0.0, None
            receipts.append(dict(id=ident, zero_confirmed=[ao[i] for i in owned], unaffected=[ao[i] for i in mapped if i not in owned]))
            del bus.runtime[ident]
    return {"card_stops": receipts, **({"card_stop": receipts[0]} if args.get("card") and receipts else {})}


def execute(b, action, args, token):
    c = b.config
    extra = {}
    if action == "claim":
        model.controller = token
    elif action == "zero":
        for bus in model.buses.values():
            bus.zero()
            bus.tick()
        extra["bus_results"] = [dict(bus_id=bus.id, ok=True, zero="模型零目标已回执" if bus.connection=="OP" and not bus.stale
                                     else "模型已锁定，零目标回执未知") for bus in model.buses.values()]
    elif action in ("preview_settings", "apply_settings"):
        plan = make_plan({**c, "revision": model.revision}, args["changes"], model.status(b, token))
        if action == "preview_settings":
            return b, {"plan": {k: v for k, v in plan.items() if k != "config"}}
        if args["approved"] != plan["changes"] or ("review" in args and changed_impact(plan,args["review"])):
            raise SettingError("关联字段已变化，请重新预览", [row["path"] for row in plan["changes"]])
        model.save(b, plan["config"])
        if plan["mode"] == "reconnect":
            b.new_epoch()
        extra["config"] = b.config
    elif action in ("connect", "disconnect", "scan", "confirm_topology"):
        if action in ("connect", "scan"):
            if args.get("interface") != "model-nic-" + b.id:
                raise ValueError("只能选择本总线模型接口")
        if action == "confirm_topology" and (not b.review or args.get("fingerprint") != b.review["fingerprint"]):
            raise ValueError("模型扫描结果已改变")
        b.new_epoch()
        b.connection = {"scan": "REVIEW", "disconnect": "DISCONNECTED"}.get(action, "OP")
        b.review = deepcopy(c["topology"]) if action == "scan" else None
        if b.review:
            b.review["confirmed"] = False
    elif action in ("arm", "lock_channel", "set_output", "wave", "stop_wave"):
        if action in ("set_output","wave"):
            reviewed_output(b.config,model.status(b,token),dict(args))
        outputs(b, action, args)
    elif action == "encoder_preset":
        channel = next((ch for ch in c["topology"]["channels"]["typed"] if ch["id"] == args["channel_id"] and ch["kind"] == "counter"), None)
        value = args["value"]
        if not channel or type(value) is not int or not -(2**31) <= value < 2**31 or b.connection != "OP":
            raise ValueError("模型编码器通道或预置值无效")
        b.typed[channel["id"]] = value
    elif action in ("bridge_save", "bridge_preset", "bridge_start", "bridge_stop", "bridge_authorize"):
        extra = bridge(b, action, args)
    elif action == "calibration_two_point":
        extra["calibration"] = two_point(*(args[k] for k in ("x1", "y1", "x2", "y2")))
    elif action == "config_save":
        if args["revision"] != model.revision:
            raise ValueError("配置修订号已改变")
        incoming = validate(args["config"])
        model.buses = {bus["id"]: Bus(validate_bus(dict(bus, startup={**bus["startup"], **incoming["startup"]})))
                       for bus in incoming["buses"]}
        b = model.bus()
        model.save(b, b.config)
        extra.update(selected_bus_id=b.id, document=model.document(), config=b.config)
    elif action == "bus_add":
        ident = uuid4().hex[:8]
        b = Bus(model_config(ident))
        model.buses[ident] = b
        model.save(b, {**b.config, "name": args["name"]})
        extra["selected_bus_id"] = ident
    elif action == "bus_rename":
        model.save(b, {**c, "name": args["name"]})
    elif action == "bus_remove":
        if len(model.buses) == 1 or b.connection != "DISCONNECTED":
            raise ValueError("保留至少一条模型总线，先断开待移除的总线")
        del model.buses[b.id]
        b = model.bus()
        model.save(b, b.config)
        extra["selected_bus_id"] = b.id
    elif action == "clear_diagnostics":
        for bus in (model.buses.values() if args.get("scope")=="all" else [b]):
            bus.events.clear()
        model.generation = uuid4().hex
        extra["diagnostics"] = {"generation": model.generation}
    elif action == "record_start":
        b.record.clear()
        b.recording_info = dict(bus_id=b.id,bus_name=b.config["name"],recording_id=uuid4().hex,
                                connection_epoch=b.epoch,run_id=b.run,revision=model.revision,filename="model-recording.csv",
                                channels=channel_document(b.config["topology"]["channels"],b.config["channels"]),
                                started_at=datetime.now().isoformat(),state="recording",tail="unknown")
        b.recording, b.recorded = True, False
    elif action == "record_stop":
        b.recording, b.recorded = False, True
        if b.recording_info:
            b.recording_info.update(state="complete",tail="complete",samples=len(b.record))
    elif action=="check_update":
        extra["update"]=dict(version="0.3.0",available=False,current="隔离模型")
    elif action == "maintenance_read":
        b.zero()
        extra["maintenance"] = dict(target=args.get("target"), ok=True, message="模型只读维护窗口已完成")
    elif action != "open_config_directory":
        raise ValueError("模型未实现命令 " + action)
    if action not in ("clear_diagnostics", "preview_settings"):
        b.log("control", "模型操作 · " + action)
    return b, extra


@app.post("/api/commands")
async def commands(command: Command, request: Request):
    token = request.headers.get("x-viewer-session")
    if token not in model.clients or (command.action != "claim" and token != model.controller):
        raise HTTPException(403, "需要模型管理页面身份")
    b = model.bus(command.args.get("bus_id"))
    action = command.action
    guard = model.protection

    async def admitted():
        nonlocal guard
        model.commands.append(dict(id=command.id, action=action, sequence=command.sequence, bus_id=b.id,
                                   args=deepcopy(command.args), timestamp=time.time()))
        effect = model.next_effect.pop(action, {})
        if action in ("zero", "disconnect"):
            model.protection += 1
            guard = model.protection
        if effect.get("name") == "fail_next":
            raise HTTPException(409, "隔离模型注入一次拒绝")
        if effect.get("name") == "late_next":
            await asyncio.sleep(effect["delay_ms"] / 1000)
        if action != "claim" and (token != model.controller or guard != model.protection):
            raise HTTPException(409, "模型操作已被接管或清零取代")
        if action not in ("claim", "zero", "disconnect") and command.args.get("connection_epoch") != b.epoch:
            raise HTTPException(409, "模型连接代次已改变")
        try:
            target, extra = execute(b, action, command.args, token)
        except SettingError as exc:
            raise HTTPException(409, dict(message=str(exc), paths=exc.paths)) from exc
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(409, str(exc)) from exc
        return dict(id=command.id, ok=True, result=model.status(target, token), **extra)

    lose_response = model.next_effect.get(action, {}).get("name") == "lost_next"
    reply = await b.ledger.execute(token, command, admitted, set(model.clients))
    if lose_response:
        raise HTTPException(504, "隔离模型已处理，首个回报丢失，请查原命令 ID")
    return reply


@app.get("/api/commands/{ident}")
async def receipt(ident: str, request: Request, bus_id: str = ""):
    token = request.headers.get("x-viewer-session")
    if token not in model.clients:
        raise HTTPException(403, "需要模型会话")
    return model.bus(bus_id).ledger.query(token, ident)


@app.websocket("/ws")
async def websocket(ws: WebSocket):
    if ws.headers.get("origin") != ORIGIN or ws.headers.get("host") != "127.0.0.1:18888":
        await ws.close(code=1008)
        return
    await ws.accept()
    owner = model
    resume = ws.query_params.get("resume")
    token = resume if resume in owner.resumable and resume not in owner.clients else uuid4().hex
    owner.clients[token] = ws
    if owner.controller is None:
        owner.controller = token
    bus_id = ws.query_params.get("bus_id")
    first = owner.buses.get(bus_id) or owner.bus()
    sent = {}

    async def publish():
        b = first
        await ws.send_json(dict(kind="hello", token=token, status=owner.status(b, token), bus_id=b.id,
                                status_complete=True, samples=list(b.samples)[-10:]))
        sent[b.id] = b.epoch, b.seq
        while owner is model and owner.clients.get(token) is ws:
            await asyncio.sleep(.2)
            for b in list(owner.buses.values()):
                epoch, last = sent.get(b.id, (None, 0))
                rows = [s for s in b.samples if epoch != b.epoch or s["seq"] > last]
                await ws.send_json(dict(kind="samples", bus_id=b.id, status=owner.status(b, token),
                                        status_complete=True, samples=rows, viewer_drops=0))
                sent[b.id] = b.epoch, b.seq

    async def receive():
        while await ws.receive_text() != "pagehide":
            pass

    tasks = [asyncio.create_task(publish()), asyncio.create_task(receive())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        owner.clients.pop(token, None)
        owner.resumable.append(token)
        if owner.controller == token:
            owner.controller = None
        with suppress(RuntimeError, WebSocketDisconnect):
            await ws.close()


@app.get("/__test/state")
async def test_state():
    return dict(model=LABEL, pid=os.getpid(), port=18888, clients=len(model.clients), generation=model.generation,
                commands=list(model.commands), buses={ident: dict(epoch=b.epoch, session=b.session, seq=b.seq,
                connection=b.connection, owners=b.owners, targets=b.targets, cards=b.config["bridge"]["cards"],
                recording=b.recording, events=len(b.events)) for ident, b in model.buses.items()})


@app.post("/__test/scenario")
async def scenario(params: dict):
    global model
    name = params.get("name")
    if name in ("reset", "disconnect_web"):
        for ws in list(model.clients.values()):
            with suppress(RuntimeError, WebSocketDisconnect):
                await ws.close(code=1012)
        if name == "reset":
            model = Fixture()
    elif name in ("late_next", "fail_next", "lost_next"):
        action = params.get("action")
        if not action or len(model.next_effect) >= 32:
            raise HTTPException(400, "需要命令 action；最多允许 32 种待处理注入")
        model.next_effect[action] = dict(name=name, delay_ms=min(60_000, max(1, int(params.get("delay_ms", 250)))))
    else:
        b = model.bus(params.get("bus_id"))
        if name == "epoch":
            b.new_epoch()
        elif name in ("stale", "resume"):
            b.stale = name == "stale"
        elif name == "fault":
            b.log("runtime", "模型注入一次 WKC 异常", fault=True)
        elif name == "typed":
            channel = params.get("channel_id")
            if channel not in {c["id"] for c in b.config["topology"]["channels"]["typed"]}:
                raise HTTPException(400, "请指定模型类型化通道 ID")
            b.typed[channel] = params.get("value")
        else:
            raise HTTPException(400, "未知模型场景")
    return {"ok": True, "scenario": name}


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=18888, access_log=False)
