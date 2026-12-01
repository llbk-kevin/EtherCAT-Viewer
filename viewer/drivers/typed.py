"""EL5152 与 EL3202 的实际 PDO 解码和安全控制握手。"""
from dataclasses import asdict
import time


class ProcessImage:
    def __init__(self, entries, size):
        self.entries, self.size = entries, size
        self.fields = {}
        offset = 0
        for entry in entries:
            if entry.offset != offset or entry.width < 1 or entry.offset+entry.width > size*8:
                raise ValueError("PDO 位偏移或缓冲区长度异常")
            offset += entry.width
            if entry.index:
                key = entry.index, entry.sub
                if key in self.fields:
                    raise ValueError("PDO 存在重复对象字段")
                self.fields[key] = entry
        if offset != size*8:
            raise ValueError("PDO 长度与过程映像不一致")

    def field(self, index, sub, widths=None):
        value = self.fields.get((index,sub))
        if value is None or widths and value.width not in widths:
            raise ValueError(f"缺少所需 PDO {index:04X}:{sub:02X}")
        return value

    def get(self, data, index, sub, signed=False, default=None):
        if len(data) != self.size:
            raise ValueError("PDO 输入长度改变")
        entry = self.fields.get((index,sub))
        if entry is None:
            return default
        value = int.from_bytes(data,"little") >> entry.offset & ((1 << entry.width)-1)
        return value-(1 << entry.width) if signed and value & (1 << (entry.width-1)) else value

    def encode(self, fields):
        image = 0
        for key,value in fields.items():
            entry = self.field(*key)
            image |= (value & ((1 << entry.width)-1)) << entry.offset
        return image.to_bytes(self.size,"little")

    def describe(self):
        return [asdict(entry) for entry in self.entries]


class TemperatureCodec(ProcessImage):
    def __init__(self, entries, size, presentations=None):
        super().__init__(entries,size)
        self.presentations = presentations or [0,0]
        for i in range(2):
            self.field(0x6000+i*16,0x11,(16,))
        allowed = {(0x6000+i*16,sub) for i in range(2) for sub in (0,1,2,3,5,7,14,15,16,0x11)}
        allowed.update((0x1800+i,sub) for i in range(2) for sub in (7,9))
        if set(self.fields)-allowed:
            raise ValueError("EL3202 PDO 包含未经支持的字段")
        for (index,sub),entry in self.fields.items():
            widths = (16,) if sub == 0x11 else (8,16) if sub == 0 else (2,) if sub in (3,5) else (1,)
            if entry.width not in widths:
                raise ValueError("EL3202 状态或数值位宽不正确")

    def decode(self, data):
        result = []
        for i in range(2):
            index = 0x6000+i*16
            flags = {name:bool(self.get(data,index,sub,default=0)) for sub,name in ((1,"underrange"),(2,"overrange"),(7,"error"),(14,"sync_error"),(15,"invalid"))}
            flags["invalid"] |= bool(self.get(data,0x1800+i,7,default=0))
            flags["toggle"] = self.get(data,0x1800+i,9,default=self.get(data,index,16))
            raw = self.get(data,index,0x11,signed=True)
            presentation = self.presentations[i]
            if presentation == 1:
                word = raw & 0xffff
                raw = -(word & 0x7fff) if word & 0x8000 else word
            value = raw/(100 if presentation == 2 else 10)
            valid = not any(flags[k] for k in ("underrange","overrange","error","sync_error","invalid"))
            result.append(dict(raw=raw,value=value if valid else None,valid=valid,flags=flags,unit="°C",kind="temperature",resolution=.01 if presentation == 2 else .1))
        return result


class EncoderCodec:
    def __init__(self, input_entries, input_size, output_entries, output_size):
        self.inputs = ProcessImage(input_entries,input_size)
        self.outputs = ProcessImage(output_entries,output_size)
        self.requests, self.results = {}, {}
        self.scaling = [dict(period_ns=100,frequency=100),dict(period_ns=100,frequency=100)]
        for i in range(2):
            width = self.inputs.field(0x6000+i*16,0x11,(16,32)).width
            self.inputs.field(0x6000+i*16,3,(1,))
            self.outputs.field(0x7000+i*16,3,(1,))
            self.outputs.field(0x7000+i*16,0x11,(width,))
        allowed_output = {(0x7000+i*16,sub) for i in range(2) for sub in (3,0x11)}
        if set(self.outputs.fields)-allowed_output:
            raise ValueError("EL5152 输出 PDO 含未经支持的控制字段")
        allowed_input = {(0x6000+i*16,sub) for i in range(2) for sub in (3,8,9,10,14,16,0x11,0x13,0x14)}
        allowed_input.update((0x1800+i,9) for i in range(8))
        allowed_input.add((0x1C32,0x20))
        if set(self.inputs.fields)-allowed_input:
            raise ValueError("EL5152 输入 PDO 含未经支持的字段")
        for (index,sub),entry in self.inputs.fields.items():
            widths = (16,32) if sub == 0x11 else (32,) if sub in (0x13,0x14) else (1,)
            if entry.width not in widths:
                raise ValueError("EL5152 状态或测量值位宽不正确")

    def request(self, channel, value):
        if channel in self.requests:
            raise ValueError("该计数通道有尚未完成的预置")
        width = self.outputs.field(0x7000+channel*16,0x11).width
        if type(value) is not int or not -(1 << (width-1)) <= value < 1 << (width-1):
            raise ValueError(f"计数预置必须在有符号 {width} 位范围内")
        self.requests[channel] = dict(value=value,phase="clear",deadline=time.monotonic()+2)
        self.results[channel] = dict(state="pending",value=value,error="")

    def cancel(self, reason):
        for channel,request in self.requests.items():
            self.results[channel] = dict(state="failed",value=request["value"],error=reason)
        self.requests.clear()

    def output(self):
        fields = {}
        for channel,request in list(self.requests.items()):
            if time.monotonic() > request["deadline"]:
                self.results[channel] = dict(state="failed",value=request["value"],error="计数预置回执超时，已撤销请求位")
                del self.requests[channel]
                continue
            if request["phase"] == "set":
                fields[0x7000+channel*16,3] = 1
                fields[0x7000+channel*16,0x11] = request["value"]
        return self.outputs.encode(fields)

    def decode(self, data, acknowledged=True):
        result = []
        for i in range(2):
            index = 0x6000+i*16
            raw = self.inputs.get(data,index,0x11,signed=True)
            done = bool(self.inputs.get(data,index,3))
            levels = [self.inputs.get(data,index,sub) for sub in (9,10)]
            flags = dict(set_counter_done=done,input_a=None if levels[0] is None else bool(levels[0]),input_b=None if levels[1] is None else bool(levels[1]),
                         sync_error=bool(self.inputs.get(data,index,14,default=self.inputs.get(data,0x1C32,0x20,default=0))),
                         toggle=self.inputs.get(data,index,16),extrapolation_stall=bool(self.inputs.get(data,index,8,default=0)))
            valid = acknowledged and not flags["sync_error"]
            row = dict(raw=raw,value=raw if valid else None,valid=valid,flags=flags,unit="count",kind="counter",
                       width=self.inputs.field(index,0x11).width)
            for sub,key,scale in ((0x14,"period_ns",self.scaling[i]["period_ns"]),(0x13,"frequency_hz",1/self.scaling[i]["frequency"])):
                value = self.inputs.get(data,index,sub)
                if value is not None:
                    row[key] = value*scale if valid else None
            request = self.requests.get(i)
            if request and acknowledged:
                if request["phase"] == "clear" and not done:
                    request["phase"] = "set"
                elif request["phase"] == "set" and done:
                    request["actual"] = raw
                    request["phase"] = "release"
                elif request["phase"] == "release" and not done:
                    self.results[i] = dict(state="complete",value=request["value"],actual=request["actual"],error="")
                    del self.requests[i]
            result.append(row)
        return result
