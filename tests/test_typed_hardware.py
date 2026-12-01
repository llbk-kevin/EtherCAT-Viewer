"""按官方对象与现场 32 位 PDO 排列验证温度与计数，模型无生产入口。"""
import pytest
from viewer.pdo import Entry
from viewer.drivers.typed import EncoderCodec, TemperatureCodec, ProcessImage


def mapping(channels):
    entries, offset = [], 0
    for fields in channels:
        for index,sub,width in fields:
            entries.append(Entry(index,sub,width,offset))
            offset += width
    return entries, offset//8


def encoder(width=32):
    inputs = []
    outputs = []
    for i in range(2):
        index = 0x6000+i*16
        inputs.append([(0,0,2),(index,3,1),(0,0,4),(index,8,1),(index,9,1),(index,10,1),
                       (0,0,3),(index,14,1),(0,0,1),(index,16,1),(index,0x11,width),(index,0x14,32)])
        outputs.append([(0,0,2),(index+0x1000,3,1),(0,0,13),(index+0x1000,0x11,width)])
    return EncoderCodec(*mapping(inputs),*mapping(outputs))


@pytest.mark.parametrize("width,value",[(32,-2147483648),(32,2147483647),(16,-32768),(16,32767)])
def test_counter_preserves_integer_width_and_handshake_release(width,value):
    codec = encoder(width)
    codec.request(0,value)
    assert codec.output() == bytes(codec.outputs.size)
    codec.decode(codec.inputs.encode({(0x6000,0x11):5}))
    output = codec.output()
    assert codec.outputs.get(output,0x7000,3) == 1
    assert codec.outputs.get(output,0x7000,0x11,signed=True) == value
    data = codec.inputs.encode({(0x6000,3):1,(0x6000,0x11):value,(0x6000,0x14):23})
    sample = codec.decode(data)[0]
    assert sample["value"] == value and sample["period_ns"] == 2300
    assert codec.results[0]["state"] == "pending"
    assert codec.output() == bytes(codec.outputs.size)
    codec.decode(codec.inputs.encode({(0x6000,0x11):value}))
    assert codec.results[0]["state"] == "complete" and codec.results[0]["actual"] == value


def test_invalid_exchange_cannot_complete_counter_write_and_cancel_is_not_reset():
    codec = encoder()
    codec.request(0,12)
    codec.decode(codec.inputs.encode({}),acknowledged=False)
    assert codec.output() == bytes(codec.outputs.size)
    codec.cancel("人工锁定")
    assert codec.results[0]["state"] == "failed" and not codec.requests
    assert codec.decode(codec.inputs.encode({(0x6000,0x11):123}))[0]["value"] == 123


def test_counter_timeout_withdraws_request_and_rejects_out_of_range():
    codec = encoder(16)
    with pytest.raises(ValueError,match="16 位"):
        codec.request(0,32768)
    codec.request(0,123)
    codec.requests[0]["deadline"] = 0
    assert codec.output() == bytes(codec.outputs.size)
    assert codec.results[0]["state"] == "failed"


def temperature():
    entries = []
    for i in range(2):
        index = 0x6000+16*i
        entries.append([(index,1,1),(index,2,1),(index,3,2),(index,5,2),(index,7,1),(0,0,7),
                        (0x1800+i,7,1),(0x1800+i,9,1),(index,0x11,16)])
    return TemperatureCodec(*mapping(entries))


def test_temperature_units_signed_value_and_open_sensor_invalid():
    codec = temperature()
    rows = codec.decode(codec.encode({(0x6000,0x11):-123,(0x6010,0x11):32767,(0x6010,7):1}))
    assert rows[0]["value"] == -12.3 and rows[0]["unit"] == "°C"
    assert rows[1]["value"] is None and not rows[1]["valid"] and rows[1]["flags"]["error"]
    rows = codec.decode(codec.encode({(0x6000,0x11):250,(0x1800,7):1}))
    assert rows[0]["value"] is None


def test_unknown_output_fields_are_rejected_before_any_counter_action():
    codec = encoder()
    bad = list(codec.outputs.entries)
    old = bad[1]
    bad[1] = Entry(old.index,4,old.width,old.offset)
    with pytest.raises(ValueError,match="所需 PDO"):
        EncoderCodec(codec.inputs.entries,codec.inputs.size,bad,codec.outputs.size)


def test_optional_encoder_inputs_are_unknown_not_false_and_temperature_resolution_is_explicit():
    codec = encoder()
    codec.inputs.fields.pop((0x6000,9))
    sample = codec.decode(codec.inputs.encode({}))[0]
    assert sample['flags']['input_a'] is None
    assert sample['flags']['input_b'] is False
    codec = temperature()
    codec.presentations = [0,2]
    rows = codec.decode(codec.encode({(0x6000,0x11):123,(0x6010,0x11):123}))
    assert rows[0]['resolution'] == .1 and rows[0]['value'] == 12.3
    assert rows[1]['resolution'] == .01 and rows[1]['value'] == 1.23
