#include "hardware.hpp"
#include "ipc.hpp"
#include <ethercat.h>
#include <algorithm>
#include <array>
#include <cmath>
#include <cstring>
#include <deque>
#include <iostream>
#include <limits>
#include <map>
#include <stdexcept>
#include <thread>

using namespace viewer;
namespace {
void expect(bool ok, const char* why) { if (!ok) throw std::runtime_error(why); }
template<class F> void rejects(F f) {
    try { f(); } catch (const std::exception&) { return; }
    throw std::runtime_error("unexpected success");
}
struct Layout {
    std::vector<PdoEntry> fields;
    uint32_t bits = 0;
    void add(int index, int sub, unsigned width) {
        fields.push_back({static_cast<uint16_t>(index),static_cast<uint8_t>(sub),static_cast<uint8_t>(width),bits});
        bits += width;
    }
    size_t size() const { return bits / 8; }
};
void codec_tests() {
    expect(dac_raw(-10) == INT16_MIN && dac_raw(10) == INT16_MAX, "bipolar endpoints");
    // Python 3.12 viewer.pdo.raw_voltage() at the exact binary64 value and
    // both immediately adjacent binary64 voltages. 32767 and 32768 differ.
    struct RoundCase { double target; int below, expected, above; };
    const RoundCase rounding[] = {
        {0x1.40028005000a0p-13,0,0,1}, {0x1.e003c007800f0p-12,1,2,2},
        {0x1.90032006400c8p-11,2,2,3}, {0x1.24fb89f713ee2p+3,30000,30000,30001},
        {-0x1.4000000000000p-13,-1,0,0}, {-0x1.e000000000000p-12,-2,-2,-1},
        {-0x1.9000000000000p-11,-3,-2,-2}, {-0x1.3ffc400000000p+3,-32767,-32766,-32766},
    };
    for (const auto& r : rounding) {
        expect(dac_raw(std::nextafter(r.target,-INFINITY)) == r.below &&
               dac_raw(r.target) == r.expected && dac_raw(std::nextafter(r.target,INFINITY)) == r.above,
               "half-even DAC differs from Python binary64 vectors");
    }
    rejects([] { dac_raw(std::numeric_limits<double>::quiet_NaN()); });
    rejects([] { dac_raw(10.0001); });
    expect(!supported_revision(ModuleKind::temperature,0x170000) && !supported_revision(ModuleKind::temperature,0x160001) &&
           module_type(1,0x044c2c52).kind == ModuleKind::unsupported, "unknown identity accepted");
    Layout ai, ao;
    for (int i = 0; i < 4; ++i) {
        ai.add(0x6000+i*16,0,16);
        ai.add(0x6000+i*16,0x11,16);
        ao.add(0x7000+i*16,1,16);
    }
    ModuleCodec analog_in(ModuleKind::ai,ai.fields,ai.size(),{},0);
    ModuleCodec analog_out(ModuleKind::ao,{},0,ao.fields,ao.size());
    std::array<int16_t,8> samples = {0,INT16_MIN,2,INT16_MAX,0,1,0,-1};
    std::array<AnalogSample,4> volts{};
    analog_in.read_voltage(reinterpret_cast<uint8_t*>(samples.data()),true,volts.data());
    expect(volts[0].raw == INT16_MIN && volts[0].valid && !volts[1].valid && volts[1].status == 2,
           "compact EL3104 status");
    analog_in.read_voltage(reinterpret_cast<uint8_t*>(samples.data()),false,volts.data());
    expect(!volts[0].valid, "lost WKC made AI valid");
    std::array<double,4> drive = {-10,10,0,5};
    std::array<int16_t,4> out{};
    analog_out.write_voltage(reinterpret_cast<uint8_t*>(out.data()),drive.data());
    expect(out[0] == INT16_MIN && out[1] == INT16_MAX && out[2] == 0 && out[3] == 16384,
           "analog output order");
    auto bad = ao.fields;
    bad[1].index = bad[0].index;
    rejects([&] { ModuleCodec(ModuleKind::ao,{},0,bad,8); });
    rejects([&] { ModuleCodec(ModuleKind::ao,{},0,ao.fields,9); });
    bad = ao.fields;
    bad.back().offset += 1;
    rejects([&] { ModuleCodec(ModuleKind::ao,{},0,bad,8); });

    Layout temp;
    for (unsigned i = 0; i < 2; ++i) {
        int index = 0x6000 + i*16;
        temp.add(index,1,1); temp.add(index,2,1); temp.add(index,3,2); temp.add(index,5,2);
        temp.add(index,7,1); temp.add(0,0,7); temp.add(0x1800+i,7,1); temp.add(0x1800+i,9,1);
        temp.add(index,0x11,16);
    }
    ModuleCodec rtd(ModuleKind::temperature,temp.fields,temp.size(),{},0);
    std::array<TypedSample,2> result{};
    std::array<uint16_t,4> rtd_in = {0,0x800c,0,123};
    rtd.set_temperature_options(0,1);
    rtd.set_temperature_options(1,2);
    auto decode_rtd = [&] { rtd.read_typed(reinterpret_cast<uint8_t*>(rtd_in.data()),true,result.data()); };
    decode_rtd();
    expect(result[0].raw == -12 && result[0].raw_bits == 0x800c && result[0].value == -1.2 &&
           result[1].value == 1.23 && result[1].resolution == .01, "EL3202 presentation");
    rtd_in[0] = 0x40;
    rtd_in[2] = 0x4000;
    decode_rtd();
    expect(!result[0].valid && !result[1].valid && !result[0].value && !result[1].value, "unplugged probe");
    Layout data_only;
    data_only.add(0x6000,0x11,16);
    data_only.add(0x6010,0x11,16);
    ModuleCodec no_status(ModuleKind::temperature,data_only.fields,data_only.size(),{},0);
    uint8_t zero_temp[4] = {};
    no_status.read_typed(zero_temp,true,result.data());
    expect(!result[0].value && !result[1].value,"missing probe status expressed as valid zero");
    for (unsigned width : {16,32}) {
        Layout input, output;
        for (unsigned i = 0; i < 2; ++i) {
            int index = 0x6000 + i*16;
            input.add(0,0,2); input.add(index,3,1); input.add(0,0,10); input.add(index,14,1);
            input.add(0,0,2); input.add(index,0x11,width); input.add(index,0x14,32);
            output.add(0,0,2); output.add(index+0x1000,3,1); output.add(0,0,13);
            output.add(index+0x1000,0x11,width);
        }
        ModuleCodec enc(ModuleKind::counter,input.fields,input.size(),output.fields,output.size());
        std::vector<uint8_t> in(input.size(),0), bytes(output.size(),0);
        int64_t limit = int64_t{1} << (width-1);
        rejects([&] { enc.request_counter(0,limit,0); });
        enc.request_counter(0,-limit,0);
        rejects([&] { enc.request_counter(0,7,1); });
        enc.read_typed(in.data(),false,result.data());
        enc.write_counter(bytes.data(),1);
        expect(bytes[0] == 0 && !result[0].valid && !result[0].value, "bad WKC advanced preset");
        enc.read_typed(in.data(),true,result.data());
        enc.write_counter(bytes.data(),2);
        expect(bytes[0] == 4 && bytes[1+width/8] == 0x80, "signed counter preset encoding");
        in[0] = 4;
        in[1+width/8] = 0x80;
        std::fill_n(in.begin()+2+width/8,4,0xff);
        enc.read_typed(in.data(),true,result.data());
        expect(result[0].raw == -limit && result[0].raw_bits == uint64_t(limit) &&
               result[0].period_ns == UINT64_C(429496729500) && !(result[0].present & (1<<8)),
               "counter sign/period overflow or unsupported input misreported");
        enc.write_counter(bytes.data(),3);
        expect(bytes[0] == 0 && enc.preset(0).phase == PresetPhase::release, "preset release");
        in[0] = 0;
        enc.read_typed(in.data(),true,result.data());
        expect(enc.preset(0).phase == PresetPhase::complete && enc.preset(0).actual == -limit, "preset completion");
        enc.request_counter(0,limit-1,4);
        enc.read_typed(in.data(),true,result.data());
        enc.cancel_counters();
        enc.write_counter(bytes.data(),6);
        expect(bytes[0] == 0 && enc.preset(0).phase == PresetPhase::cancelled,"preset cancellation");
        enc.request_counter(0,42,7);
        enc.read_typed(in.data(),true,result.data());
        enc.write_counter(bytes.data(),2000000007ULL);
        expect(bytes[0] == 0 && enc.preset(0).phase == PresetPhase::timed_out,"preset timeout");

        enc.request_counter(0,42,20);
        in[1] = 0x20; // sub 14 SyncError bit (little endian bit 13).
        enc.read_typed(in.data(),true,result.data());
        enc.write_counter(bytes.data(),21);
        expect(!result[0].valid && bytes[0] == 0 && enc.preset(0).phase == PresetPhase::clear,
               "invalid clear triggered a preset");
        in[1] = 0;
        enc.read_typed(in.data(),true,result.data());
        enc.write_counter(bytes.data(),22);
        expect(bytes[0] == 4,"valid clear did not arm request");
        in[0] = 4;
        in[1] = 0x20;
        enc.read_typed(in.data(),true,result.data());
        enc.write_counter(bytes.data(),23);
        expect(enc.preset(0).phase == PresetPhase::feedback_lost && bytes[0] == 0,
               "invalid counter actual accepted after assertion");
        in[0] = in[1] = 0;
        enc.read_typed(in.data(),true,result.data());
        enc.write_counter(bytes.data(),24);
        expect(enc.preset(0).phase == PresetPhase::feedback_lost && bytes[0] == 0,
               "uncertain preset replayed on recovery");
        enc.request_counter(0,123,25);
        enc.read_typed(in.data(),true,result.data());
        in[0] = 4;
        enc.read_typed(in.data(),true,result.data());
        in[0] = 0;
        in[1] = 0x20;
        enc.read_typed(in.data(),true,result.data());
        enc.write_counter(bytes.data(),26);
        expect(enc.preset(0).phase == PresetPhase::release && bytes[0] == 0,
               "invalid release completed the preset");
        in[1] = 0;
        enc.read_typed(in.data(),true,result.data());
        expect(enc.preset(0).phase == PresetPhase::complete,"valid release of new command never completed");
    }
}

// Link-time substitute of the pinned SOEM C API. This object only participates
// in this executable, never in the production worker. No capture device opens.
struct SimBus {
    bool opened = false, request_op = false, corrupt_mapping = false, corrupt_readback = false;
    int wkc = 2, reads = 0, receives = 0, expected_receive_us = 420, ao_count = 1;
    bool fail_watchdog_read = false;
    bool reject_send = false, fail_receive = false;
    uint16_t state = EC_STATE_INIT;
    uint32_t product = 0x10263052, revision = 0x03fd0000;
    uint16_t watchdog_ticks = 0, second_watchdog_ticks = 0, port_links = 0;
    uint8_t sm_control = 4, sm_enable = 1;
    std::map<std::pair<int,int>,uint32_t> params, second_params;
    std::map<std::pair<uint16_t,uint16_t>,int> read_wkc;
    std::map<uint16_t,std::deque<int>> write_wkc;
    std::array<int16_t,4> last_frame{};
} sim;
const std::string adapter = R"(\Device\NPF_{0281aa02-a16e-4c43-9835-01e101e3a1ec})";

json config_for(json rows) {
    auto aos = json::array();
    for (size_t i = 0; i < rows.size(); ++i) {
        auto& row = rows.at(i);
        const std::string id = i == 0 ? "coupler" : i == 1 ? "terminal" : "second";
        row.update(json{{"id",id},{"module_id",id},{"station_id","coupler"},{"station_index",1},{"slot",i},{"label",id}});
        if (i == 0) continue;
        for (int ch = 1; ch <= 4; ++ch)
            aos.push_back({{"id",id+":AO"+std::to_string(ch)},{"bus_id","test-bus"},{"module_id",id},{"station_id","coupler"},
                           {"station_index",1},{"slave_position",i+1},{"channel",ch},{"kind","ao"},{"direction","output"}});
    }
    auto top = json{{"confirmed",true},{"bus_id","test-bus"},{"issues",json::array()},{"modules",rows},{"fingerprint","test"},
                    {"channels",{{"ai",json::array()},{"ao",aos},{"typed",json::array()}}}};
    return {{"id","test-bus"},{"topology",top},{"hardware",{{"interface",adapter},{"period_ms",1},{"sync","sm"},{"receive_timeout_us",420}}},
            {"modules",json::object()},{"channels",{{"terminal:AO1",{{"calibration",{{"enabled",true},{"gain",2},{"offset",1}}}}}}},
            {"faults",{{"policies",{{"bus",{{"terminal:AO2",{{"action","hold"}}},
                                             {"terminal:AO3",{{"action","value"},{"voltage",1.5}}}}}}}}}};
}
}

extern "C" {
int ecx_init(ecx_contextt*, const char*) { sim.opened = true; return 1; }
void ecx_close(ecx_contextt*) { sim.opened = false; }
int ecx_config_init(ecx_contextt* ctx,uint8) {
    *ctx->slavecount = 1 + sim.ao_count;
    for (int i = 1; i <= *ctx->slavecount; ++i) {
        auto& s = ctx->slavelist[i];
        s = {};
        s.eep_man = 2;
        s.eep_id = i == 1 ? 0x044c2c52 : sim.product;
        s.eep_rev = i == 1 ? 0x00120000 : sim.revision;
        s.configadr = uint16(i);
        s.mbx_proto = i == 1 ? 0 : ECT_MBXPROT_COE;
        s.mbx_l = i == 1 ? 0 : 128;
        s.state = EC_STATE_PRE_OP;
        strcpy_s(s.name,i == 1 ? "EK1100" : "EL4134");
    }
    sim.state = EC_STATE_PRE_OP;
    return *ctx->slavecount;
}
int ecx_readstate(ecx_contextt* ctx) {
    for (int i = 0; i <= *ctx->slavecount; ++i) ctx->slavelist[i].state = sim.state;
    return sim.state;
}
int ecx_writestate(ecx_contextt* ctx,uint16) {
    sim.state = ctx->slavelist[0].state & 15;
    sim.request_op |= sim.state == EC_STATE_OPERATIONAL;
    return *ctx->slavecount;
}
uint16 ecx_statecheck(ecx_contextt*,uint16,uint16,int) { return sim.state; }
int ecx_FPRD(ecx_portt*,uint16 pos,uint16 addr,uint16 size,void* data,int) {
    ++sim.reads;
    if (const auto reply = sim.read_wkc.find({pos,addr}); reply != sim.read_wkc.end())
        return reply->second;
    std::memset(data,0,size);
    auto bytes = static_cast<uint8_t*>(data);
    if (addr == 0x0810) { bytes[2]=8; bytes[4]=sim.sm_control; bytes[6]=sim.sm_enable; }
    if (addr == 0x0814) bytes[0] = sim.sm_control;
    if (addr == 0x0400) { uint16_t divider = 2498; std::memcpy(data,&divider,2); }
    if (addr == 0x0110) std::memcpy(data,&sim.port_links,2);
    if (addr == 0x0420) {
        if (sim.fail_watchdog_read) return 0;
        std::memcpy(data,pos == 3 ? &sim.second_watchdog_ticks : &sim.watchdog_ticks,2);
    }
    return 1;
}
int ecx_FPWR(ecx_portt*,uint16 pos,uint16 addr,uint16,void* data,int) {
    auto bytes = static_cast<uint8_t*>(data);
    if (addr == 0x0814) sim.sm_control = bytes[0];
    if (addr == 0x0816) sim.sm_enable = bytes[0];
    if (addr == 0x0420) std::memcpy(pos == 3 ? &sim.second_watchdog_ticks : &sim.watchdog_ticks,bytes,2);
    if (auto reply = sim.write_wkc.find(addr); reply != sim.write_wkc.end() && !reply->second.empty()) {
        const int wkc = reply->second.front();
        reply->second.pop_front();
        return wkc;
    }
    return 1;
}
int ecx_SDOread(ecx_contextt*,uint16 pos,uint16 index,uint8 sub,boolean,int* size,void* data,int) {
    ++sim.reads;
    uint32_t value = (pos == 3 ? sim.second_params : sim.params)[{index,sub}];
    if (index == 0x1018) value = 100000;
    if (index == 0x1c12) value = sub == 0 ? 1 : 0x1600;
    if (index == 0x1600)
        value = sub == 0 ? 4 : ((0x7000u+16u*(sub-1)) << 16) | (sim.corrupt_mapping ? 0x210 : 0x110);
    if (index == 0x1c32 && sub == 4) value = 7;
    if (index == 0x8000 && sub == 0x13 && sim.corrupt_readback) value ^= 1;
    std::memcpy(data,&value,*size);
    return 1;
}
int ecx_SDOwrite(ecx_contextt*,uint16 pos,uint16 index,uint8 sub,boolean,int size,const void* data,int) {
    uint32_t value = 0;
    std::memcpy(&value,data,size);
    (pos == 3 ? sim.second_params : sim.params)[{index,sub}] = value;
    return 1;
}
int ecx_config_map_group(ecx_contextt* ctx,void* map,uint8) {
    for (int i = 0; i < sim.ao_count; ++i) {
        ctx->slavelist[i+2].outputs = static_cast<uint8_t*>(map)+i*8;
        ctx->slavelist[i+2].Obytes = 8;
        ctx->slavelist[i+2].Obits = 64;
    }
    ctx->grouplist[0].outputsWKC = uint16_t(sim.ao_count);
    return 8 * sim.ao_count;
}
boolean ecx_configdc(ecx_contextt*) { return TRUE; }
void ecx_dcsync01(ecx_contextt*,uint16,boolean,uint32,uint32,int32) {}
void ecx_dcsync0(ecx_contextt*,uint16,boolean,uint32,int32) {}
int ecx_send_processdata(ecx_contextt* ctx) {
    if (sim.reject_send) return 0;
    std::memcpy(sim.last_frame.data(),ctx->slavelist[2].outputs,8);
    return 1;
}
int ecx_receive_processdata(ecx_contextt*,int timeout) {
    if (sim.fail_receive) throw std::runtime_error("test receive fault");
    expect(timeout == sim.expected_receive_us,"lost configured receive timeout");
    ++sim.receives;
    return sim.wkc;
}
}

namespace {
void hardware_tests() {
    std::vector<double> zeros = {-.5,0,0,0}, substitute = {-.5,0,1.5,0};
    for (int fault = 0; fault < 14; ++fault) {
        sim = {};
        Hardware hw(adapter);
        rejects([&] { Hardware duplicate(adapter); });
        auto config = config_for(hw.scan());
        expect(sim.state == EC_STATE_PRE_OP && !sim.request_op, "scanning left PREOP");
        if (fault == 0) sim.product = 0xdeadbeef;
        if (fault == 1) sim.revision = 0x07ff0000;
        if (fault == 2) sim.corrupt_mapping = true;
        if (fault == 3) config["topology"]["modules"][1]["serial"] = 101000;
        if (fault == 4) std::swap(config["topology"]["channels"]["ao"][0],config["topology"]["channels"]["ao"][1]);
        if (fault == 5) sim.corrupt_readback = true;
        if (fault == 6) config["topology"]["confirmed"] = false;
        if (fault == 7) config["hardware"]["interface"] = "wrong-interface";
        if (fault == 8) config["topology"]["channels"]["ao"][0]["bus_id"] = "another-bus";
        if (fault == 9) config["id"] = "another-bus";
        if (fault >= 10) {
            const int port = (fault - 10) % 3;
            sim.port_links = uint16_t(1u << (4+port));
            if (fault == 13) for (auto& row : config["topology"]["modules"]) row["port_links"][port] = true;
        }
        rejects([&] { hw.configure(config,zeros,substitute); });
        expect(!sim.request_op && !sim.opened && sim.state == EC_STATE_INIT,"failed configuration retained NIC/output");
    }

    sim = {};
    Hardware hw(adapter);
    const auto config = config_for(hw.scan());
    hw.configure(config,zeros,substitute);
    expect(sim.state == EC_STATE_OPERATIONAL && sim.params[{0x8000,0x13}] == uint16_t(dac_raw(-.5)) &&
           sim.params[{0x8010,5}] == 2 && sim.params[{0x8020,0x13}] == uint16_t(dac_raw(1.5)) &&
           sim.watchdog_ticks == 6000 && sim.sm_control == 0x44 && sim.sm_enable == 1, "watchdog configuration");
    expect(hw.describe()["expected_wkc"] == 2 && hw.describe()["devices"].size() == 2,
           "configured metadata/readback");
    bool wrong_owner_rejected = false;
    std::thread other([&] { try { hw.exchange(zeros); } catch (const std::logic_error&) { wrong_owner_rejected = true; } });
    other.join();
    expect(wrong_owner_rejected,"master ownership");
    const auto now = monotonic_ns();
    const int before = sim.reads;
    expect(hw.management_read(2,0x1c32,1,2,now,now+1000000)["status"] == "needs_maintenance" &&
           sim.reads == before, "out-of-budget SDO accessed device");
    expect(hw.management_read(2,0x0814,-1,1,now,now+100000000)["value"] == json::array({0x44}),
           "single ESC access");
    const auto& first = hw.exchange({1,2,3,4});
    expect(first.wkc == 2 && !first.zero_ack && first.receive_ns >= first.send_ns, "PDO receipt");
    sim.fail_receive = true;
    rejects([&] { hw.exchange(zeros); });
    auto evidence = hw.failed_exchange();
    expect(evidence.send_ns > 0 && evidence.receive_ns == 0 && !evidence.wkc,
           "exception in receive lost send evidence or inherited previous WKC");
    sim.fail_receive = false;
    rejects([&] { hw.exchange({1}); });
    evidence = hw.failed_exchange();
    expect(!evidence.send_ns && !evidence.receive_ns && !evidence.wkc,"validation failure inherited send evidence");
    sim.reject_send = true;
    rejects([&] { hw.exchange(zeros); });
    sim.reject_send = false;
    expect(!hw.failed_exchange().send_ns && !hw.failed_exchange().wkc,"rejected send reported an on-wire exchange");
    rejects([&] { hw.set_timing(2000000,0); });
    hw.set_timing(2000000,310);
    sim.expected_receive_us = 310;
    expect(hw.management_read(2,0x1c32,1,2,now,now+100000000,true)["status"] == "error",
           "nonzero output admitted maintenance");
    sim.wkc = 0;
    expect(!hw.exchange(zeros).zero_ack, "lost frame reported zero receipt");
    sim.wkc = 2;
    expect(hw.exchange(zeros).zero_ack && hw.management_read(2,0x1c32,1,2,now,now+100000000,true)["value"] == 1,
           "zero receipt/maintenance");
    hw.exchange({1,2,3,4});
    expect(hw.close() && sim.last_frame[0] == dac_raw(-.5) && sim.last_frame[1] == 0 &&
           sim.state == EC_STATE_INIT && !sim.opened, "physical-zero exit sequence");
}

void watchdog_tests() {
    sim = {};
    sim.ao_count = 0;
    {
        Hardware without_outputs(adapter);
        expect(without_outputs.describe()["watchdog_readback"]["state"] == "unknown","unscanned topology reported no AO");
        without_outputs.scan();
        const auto summary = without_outputs.describe()["watchdog_readback"];
        expect(summary["state"] == "no_outputs" && summary["modules"].empty() && summary["min_timeout_ns"].is_null(),
               "no AO confused with unknown watchdogs");
    }
    sim = {};
    sim.ao_count = 2;
    sim.wkc = 4;
    Hardware bus(adapter);
    auto config = config_for(bus.scan());
    config["modules"]["terminal"]["watchdog_ms"] = 600;
    config["modules"]["second"]["watchdog_ms"] = 35;
    std::vector<double> zeros(8,0), fail(8,0);
    zeros[0] = fail[0] = -.5;
    fail[2] = 1.5;
    bus.configure(config,zeros,fail);
    const auto readback = [&] { return bus.describe().at("watchdog_readback"); };
    const auto read = [&](int pos,int reg,int sub,int size,bool maintenance=false) {
        auto now = monotonic_ns();
        return bus.management_read(pos,reg,sub,size,now,now+100000000ULL,maintenance);
    };
    auto summary = readback();
    expect(summary["min_timeout_ns"] == 35000000 && summary["modules"][0]["timeout_ns"] == 600000000 &&
           summary["modules"][1]["module_id"] == "second" && summary["modules"][1]["ticks"] == 350 &&
           summary["modules"][1]["sm2_activation"] == 1 && bus.describe()["watchdog"] == 600,
           "maintenance used maximum instead of shortest actual watchdog");
    sim.second_watchdog_ticks = 110; // 11 ms, shorter than 22 ms SDO admission.
    expect(read(3,0x0420,-1,2)["status"] == "ok","short timeout readback");
    bus.exchange(zeros);
    int count = sim.reads;
    expect(read(2,0x1c32,1,2,true)["status"] == "deferred" && sim.reads == count &&
           readback()["min_timeout_ns"] == 11000000,"short watchdog on another AO allowed SDO");
    sim.second_watchdog_ticks = 0;
    read(3,0x0420,-1,2);
    expect(readback()["state"] == "disabled" && readback()["min_timeout_ns"].is_null(),"zero watchdog marked enabled");
    sim.fail_watchdog_read = true;
    expect(read(3,0x0420,-1,2)["status"] == "error" && readback()["state"] == "unknown" &&
           readback()["modules"][1]["ticks"].is_null(),"failed read reused previous watchdog");
    sim.fail_watchdog_read = false;
    sim.second_watchdog_ticks = 6000;
    read(3,0x0420,-1,2);
    sim.sm_control = 4;
    read(3,0x0814,-1,1);
    expect(readback()["state"] == "disabled" && read(2,0x1c32,1,2,true)["status"] == "deferred",
           "disabled SM2 watchdog admitted a blocking operation");
    bus.close();
}

void esc_access_evidence_tests() {
    sim = {};
    {
        Hardware bus(adapter);
        sim.read_wkc[{2,0x0012}] = 0;
        sim.read_wkc[{1,0x0110}] = EC_NOFRAME;
        const auto discovery = bus.scan();
        const auto errors = bus.take_setup_access_errors();
        expect(discovery.at(1).at("alias").is_null() && discovery.at(0).at("port_links").is_null() &&
               errors.size()==2 && errors.at(0).at("raw_wkc")==EC_NOFRAME && errors.at(1).at("raw_wkc")==0 &&
               errors.at(0).at("station_address")==1 && errors.at(1).at("position")==2 &&
               errors.at(0).at("address")==0x0110 && errors.at(1).at("size")==2 &&
               errors.at(0).at("stage")=="discovery" && errors.at(0).at("operation")=="FPRD" &&
               !errors.at(0).at("occurred_ns").is_null() && bus.take_setup_access_errors().empty(),
               "best-effort scan collapsed raw WKC or lost register context");
        sim.read_wkc.clear();
        bus.scan();
        expect(bus.take_setup_access_errors().empty(),"new scan inherited earlier register evidence");
    }
    sim = {};
    const std::vector<double> zeros{-.5,0,0,0}, substitute{-.5,0,1.5,0};
    {
        Hardware bus(adapter);
        const auto config = config_for(bus.scan());
        sim.write_wkc[0x0814] = {2};
        sim.write_wkc[0x0816] = {1,EC_NOFRAME};
        rejects([&] { bus.configure(config,zeros,substitute); });
        const auto errors = bus.take_setup_access_errors();
        expect(!sim.opened && !sim.request_op && sim.state==EC_STATE_INIT && sim.sm_enable==1 &&
               errors.size()==2 && errors.at(0).at("raw_wkc")==2 && errors.at(1).at("raw_wkc")==EC_NOFRAME &&
               errors.at(0).at("stage")=="configure_watchdog" && errors.at(1).at("stage")=="restore_sm2_activation" &&
               errors.at(0).at("operation")=="FPWR" && errors.at(0).at("expected_wkc")==1 &&
               errors.at(0).at("address")==0x0814 && errors.at(1).at("address")==0x0816 &&
               errors.at(1).at("position")==2 && errors.at(1).at("size")==1,
               "configuration failure lost primary/recovery WKC or skipped protected close");
    }
    sim = {};
    Hardware bus(adapter);
    bus.configure(config_for(bus.scan()),zeros,substitute);
    auto read_al = [&] {
        const auto now = monotonic_ns();
        return bus.management_read(2,0x0130,-1,6,now,now+100000000);
    };
    for (int wkc : {int(EC_NOFRAME),0,2}) {
        sim.read_wkc[{2,0x0130}] = wkc;
        auto result = read_al();
        const auto& error = result.at("esc_access_errors").at(0);
        expect(result.at("status")=="error" && result.at("value").is_null() &&
               error.at("operation")=="FPRD" && error.at("stage")=="management" &&
               error.at("raw_wkc")==wkc && error.at("position")==2 &&
               error.at("address")==0x0130 && error.at("size")==6 && error.at("timeout_us")==500,
               "runtime FPRD error lost raw WKC or reported an unread value");
    }
    sim.read_wkc.clear();
    const auto result = read_al();
    expect(result.at("status")=="ok" && !result.contains("esc_access_errors") &&
           bus.take_setup_access_errors().empty(),"successful read or setup inherited runtime error evidence");
}
}

int main() {
    try { codec_tests(); hardware_tests(); watchdog_tests(); esc_access_evidence_tests(); }
    catch (const std::exception& e) { std::cerr << e.what() << '\n'; return 1; }
    return 0;
}
