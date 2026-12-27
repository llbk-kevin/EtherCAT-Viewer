#include "hardware.hpp"
#include "trace.hpp"
#include "ipc.hpp"
#include <ethercat.h>
#include <algorithm>
#include <array>
#include <cmath>
#include <cstring>
#include <deque>
#include <initializer_list>
#include <iostream>
#include <limits>
#include <map>
#include <stdexcept>
#include <thread>
#include <tuple>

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
struct SdoReply {
    int wkc;
    std::optional<int> size_out;
    std::vector<ec_errort> errors;
};
using SdoKey = std::tuple<uint16_t,uint16_t,uint8_t>;
// Operation, slave, object, subindex, width, and the preceding PDO receive number.
using OpSdo = std::tuple<char,uint16_t,uint16_t,uint8_t,int,int>;
struct SimBus {
    bool opened = false, request_op = false, corrupt_mapping = false, corrupt_readback = false;
    ecx_portt* port=nullptr;
    int wkc = 2, reads = 0, receives = 0, expected_receive_us = 420, ao_count = 1;
    bool fail_watchdog_read = false;
    bool reject_send = false, fail_receive = false;
    int esc_wkc=1;
    bool invalid_esc=false, dc_observed=false;
    uint16_t state = EC_STATE_INIT;
    uint32_t product = 0x10263052, revision = 0x03fd0000;
    uint16_t watchdog_ticks = 0, second_watchdog_ticks = 0, port_links = 0;
    uint8_t sm_control = 4, sm_enable = 1;
    std::map<std::pair<int,int>,uint32_t> params, second_params;
    std::map<std::pair<uint16_t,uint16_t>,int> read_wkc;
    std::map<uint16_t,std::deque<int>> write_wkc;
    std::map<SdoKey,SdoReply> sdo_read_replies, sdo_write_replies;
    std::map<SdoKey,unsigned> sdo_read_counts;
    std::vector<OpSdo> op_sdos;
    std::deque<ec_errort> soem_errors;
    std::vector<ec_errort> map_errors;
    int map_calls = 0, map_output_bytes = 8, map_output_bits = 64, map_output_offset = 0;
    std::optional<int> map_image_bytes;
    bool map_segment_overflow=false, map_excess_frames=false;
    bool last_config_read = false;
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
int ecx_init(ecx_contextt* ctx, const char*) { sim.port=ctx->port; sim.opened = true; return 1; }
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
int ecx_FPRD(ecx_portt* port,uint16 pos,uint16 addr,uint16 size,void* data,int) {
    expect(!port->pdo_trace && !port->pdo_esc_read,"fixed register read inherited an ordinary PDO attachment");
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
boolean ecx_poperror(ecx_contextt*,ec_errort* error) {
    if (sim.soem_errors.empty()) return FALSE;
    *error = sim.soem_errors.front();
    sim.soem_errors.pop_front();
    return TRUE;
}
int ecx_SDOread(ecx_contextt*,uint16 pos,uint16 index,uint8 sub,boolean,int* size,void* data,int) {
    if (sim.state==EC_STATE_OPERATIONAL) sim.op_sdos.emplace_back('R',pos,index,sub,*size,sim.receives);
    ++sim.reads;
    const SdoKey key{pos,index,sub};
    ++sim.sdo_read_counts[key];
    if (auto it = sim.sdo_read_replies.find(key); it != sim.sdo_read_replies.end()) {
        const auto& reply = it->second;
        sim.soem_errors.insert(sim.soem_errors.end(),reply.errors.begin(),reply.errors.end());
        if (reply.size_out) *size = *reply.size_out;
        if (reply.wkc > 0) {
            const uint32_t payload = 0x12345678;
            std::memcpy(data,&payload,std::clamp(*size,0,4));
        }
        return reply.wkc;
    }
    uint32_t value = (pos == 3 ? sim.second_params : sim.params)[{index,sub}];
    if (index == 0x1018) value = 100000;
    if (index == 0x1c12) value = sub == 0 ? 1 : 0x1600;
    if (index == 0x1600)
        value = sub == 0 ? 4 : ((0x7000u+16u*(sub-1)) << 16) | (sim.corrupt_mapping ? 0x210 : 0x110);
    if (index == 0x1c32 && sub == 4) value = 7;
    if (index == 0x8000 && sub == 0x13 && sim.corrupt_readback) value ^= 1;
    std::memcpy(data,&value,*size);
    if (index == 0x8030 && sub == 5) sim.last_config_read = true;
    return 1;
}
int ecx_SDOwrite(ecx_contextt*,uint16 pos,uint16 index,uint8 sub,boolean,int size,const void* data,int) {
    if (sim.state==EC_STATE_OPERATIONAL) sim.op_sdos.emplace_back('W',pos,index,sub,size,sim.receives);
    if (auto it = sim.sdo_write_replies.find({pos,index,sub}); it != sim.sdo_write_replies.end()) {
        const auto& reply = it->second;
        sim.soem_errors.insert(sim.soem_errors.end(),reply.errors.begin(),reply.errors.end());
        return reply.wkc;
    }
    uint32_t value = 0;
    std::memcpy(&value,data,size);
    (pos == 3 ? sim.second_params : sim.params)[{index,sub}] = value;
    return 1;
}
int ecx_config_map_group(ecx_contextt* ctx,void* map,uint8) {
    ++sim.map_calls;
    sim.soem_errors.insert(sim.soem_errors.end(),sim.map_errors.begin(),sim.map_errors.end());
    for (int i = 0; i < sim.ao_count; ++i) {
        auto& slave = ctx->slavelist[i+2];
        slave.outputs = static_cast<uint8_t*>(map)+i*8+sim.map_output_offset;
        slave.Obytes = sim.map_output_bytes;
        slave.Obits = static_cast<uint16_t>(sim.map_output_bits);
    }
    ctx->grouplist[0].outputsWKC = uint16_t(sim.ao_count);
    ctx->grouplist[0].Obytes = sim.map_output_bytes*sim.ao_count;
    ctx->grouplist[0].outputs=static_cast<uint8_t*>(map);
    ctx->grouplist[0].nsegments=sim.map_excess_frames ? EC_MAXBUF+1 : 1;
    ctx->grouplist[0].IOsegment[ctx->grouplist[0].nsegments-1]=ctx->grouplist[0].Obytes;
    if (sim.map_excess_frames) {
        ctx->grouplist[0].Obytes=EC_MAXBUF+1;
        std::fill_n(ctx->grouplist[0].IOsegment,EC_MAXBUF+1,1);
    }
    if (sim.map_segment_overflow) {
        ctx->port->pdo_map_segment_overflow=1;
        return 0;
    }
    return sim.map_image_bytes.value_or(ctx->grouplist[0].Obytes);
}
boolean ecx_configdc(ecx_contextt*) { return TRUE; }
void ecx_dcsync01(ecx_contextt*,uint16,boolean,uint32,uint32,int32) {}
void ecx_dcsync0(ecx_contextt*,uint16,boolean,uint32,int32) {}
int ecx_send_processdata(ecx_contextt* ctx) {
    if (auto* read=ctx->port->pdo_esc_read) {
        read->state=ECV_ESC_APPENDED;
        LARGE_INTEGER stamp{}; QueryPerformanceCounter(&stamp); read->send_qpc=stamp.QuadPart;
    }
    if (auto* raw=ctx->port->pdo_trace) {
        raw->flags|=SOEM_PDO_TRACE_ACTIVE;
        ++raw->tx_count;
        raw->tx_result[0]=-1; // Independent of this model's outer SOEM return.
    }
    if (sim.reject_send) return 0;
    std::memcpy(sim.last_frame.data(),ctx->slavelist[2].outputs,8);
    return 1;
}
int ecx_receive_processdata(ecx_contextt* ctx,int timeout) {
    if (auto* raw=ctx->port->pdo_trace) ++raw->rx_zero;
    if (sim.fail_receive) throw std::runtime_error("test receive fault");
    ctx->port->pdo_dc_valid=sim.dc_observed;
    if (auto* read=ctx->port->pdo_esc_read) {
        if (sim.wkc!=EC_NOFRAME) {
            LARGE_INTEGER stamp{}; QueryPerformanceCounter(&stamp); read->receive_qpc=stamp.QuadPart;
            read->state=sim.invalid_esc ? ECV_ESC_INVALID : ECV_ESC_RECEIVED;
            read->wkc=static_cast<uint16_t>(sim.esc_wkc);
            if (read->address==0x0420) std::memcpy(read->data,&sim.watchdog_ticks,2);
            else read->data[0]=8;
        }
    }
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
    TraceExchange completed{}; soem_pdo_trace_t ordinary{};
    const auto& first = hw.exchange({1,2,3,4},&completed,&ordinary);
    expect(first.wkc == 2 && !first.zero_ack && first.receive_ns >= first.send_ns, "PDO receipt");
    expect(completed.phases==(send_entered|send_returned|receive_entered|receive_returned) &&
           completed.send_begin_ns==first.send_ns && completed.receive_end_ns==first.receive_ns &&
           completed.send_begin_ns<=completed.send_end_ns && completed.send_end_ns<=completed.receive_begin_ns &&
           completed.receive_begin_ns<=completed.receive_end_ns && completed.wkc==2 && completed.send_result==1 &&
           !sim.port->pdo_trace && ordinary.flags==SOEM_PDO_TRACE_ACTIVE && ordinary.tx_count==1 &&
           ordinary.tx_result[0]==-1 && ordinary.rx_zero==1,
           "trace did not bracket the real SOEM call sites");
    sim.fail_receive = true;
    TraceExchange receive_fault{}; soem_pdo_trace_t partial{};
    rejects([&] { hw.exchange(zeros,&receive_fault,&partial); });
    expect(receive_fault.phases==(send_entered|send_returned|receive_entered) && receive_fault.receive_end_ns==0 &&
           !sim.port->pdo_trace && partial.tx_count==1 && partial.rx_zero==1 && ordinary.tx_count==1,
           "throwing SOEM receive fabricated a return");
    auto evidence = hw.failed_exchange();
    expect(evidence.send_ns > 0 && evidence.receive_ns == 0 && !evidence.wkc,
           "exception in receive lost send evidence or inherited previous WKC");
    sim.fail_receive = false;
    rejects([&] { hw.exchange({1}); });
    evidence = hw.failed_exchange();
    expect(!evidence.send_ns && !evidence.receive_ns && !evidence.wkc,"validation failure inherited send evidence");
    sim.reject_send = true;
    TraceExchange send_fault{}; soem_pdo_trace_t send_only{};
    rejects([&] { hw.exchange(zeros,&send_fault,&send_only); });
    expect(send_fault.phases==(send_entered|send_returned) && send_fault.send_result==0 && send_fault.receive_begin_ns==0 &&
           !sim.port->pdo_trace && send_only.tx_count==1 && send_only.rx_zero==0,
           "rejected send fabricated a receive");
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
    expect(hw.close() && ordinary.tx_count==1 && partial.tx_count==1 && send_only.tx_count==1 &&
           sim.last_frame[0] == dac_raw(-.5) && sim.last_frame[1] == 0 &&
           sim.state == EC_STATE_INIT && !sim.opened, "physical-zero exit sequence");
}

void attached_hardware_tests() {
    sim={};
    Hardware bus(adapter);
    const std::vector<double> zeros{-.5,0,0,0}, substitute{-.5,0,1.5,0};
    bus.configure(config_for(bus.scan()),zeros,substitute);
    const int base_reads=sim.reads;
    auto request=[](int address,int size) {
        PdoEscRead r; r.position=2; r.address=address; r.size=size;
        r.queued_ns=monotonic_ns(); r.deadline_ns=r.queued_ns+1'000'000'000; return r;
    };
    auto wd=request(0x0420,2);
    sim.wkc=1; sim.dc_observed=true;
    const auto& first=bus.exchange(zeros,nullptr,nullptr,&wd);
    expect(first.wkc==1 && !first.zero_ack && first.dc_present && wd.wkc==1 && wd.status==PdoEscStatus::ok &&
           wd.receive_ns>=wd.send_ns && wd.send_ns>0 && wd.verified_watchdog_timeout_ns==600'000'000 &&
           !sim.port->pdo_esc_read,"independent attached watchdog reply or ordinary PDO receipt was lost");
    expect(bus.attached_management_result(wd).at("status")=="ok" && sim.reads==base_reads,
           "attached management formatting issued another device access");
    sim.wkc=2; sim.esc_wkc=0; sim.dc_observed=false;
    auto al=request(0x0130,6);
    const auto& second=bus.exchange(zeros,nullptr,nullptr,&al);
    expect(second.wkc==2 && second.zero_ack && !second.dc_present && !second.dc_time_ns &&
           al.wkc==0 && al.status==PdoEscStatus::error && bus.attached_management_result(al).at("value").is_null(),
           "bad attached WKC corrupted ordinary output confirmation or reused old DC/data");
    sim.invalid_esc=true; sim.esc_wkc=1;
    bus.exchange(zeros,nullptr,nullptr,&al);
    expect(al.status==PdoEscStatus::unknown && !al.wkc && !sim.port->pdo_esc_read,
           "malformed attached read inherited an earlier receipt");
    sim.invalid_esc=false; sim.fail_receive=true;
    rejects([&]{bus.exchange(zeros,nullptr,nullptr,&al);});
    expect(al.status==PdoEscStatus::unknown && !al.wkc && !al.receive_ns && !sim.port->pdo_esc_read,
           "throwing receive left an attached pointer or a fictitious reply");
    sim.fail_receive=false; sim.watchdog_ticks=0;
    bus.exchange(zeros,nullptr,nullptr,&wd);
    expect(wd.status==PdoEscStatus::ok && wd.verified_watchdog_timeout_ns==0,"raw unsafe watchdog not retained");
    wd.deadline_ns=wd.send_ns; // Delayed management consumer; do not refresh a stale part.
    auto late=bus.attached_management_result(wd);
    expect(late.at("deadline_missed")==true && late.at("value")==json::array({0,0}) &&
           bus.describe().at("watchdog_readback").at("state")=="unknown",
           "stale readback refreshed the watchdog cache or erased the unsafe raw evidence");
    bus.exchange(zeros,nullptr,nullptr,&wd);
    expect(wd.status==PdoEscStatus::deferred && !wd.wkc && !wd.verified_watchdog_timeout_ns &&
           bus.attached_management_result(wd).at("status")=="deferred" && sim.reads==base_reads,
           "expired job attached, claimed an ACK or issued a separate FPRD");
    expect(!bus.close() && !sim.port->pdo_esc_read && !sim.opened && sim.state==EC_STATE_INIT && sim.op_sdos.empty(),
           "unknown watchdog allowed a substitute write, confirmed close or retained an attachment or device");
}

const std::vector<double> interlock_zeros{-.5,0,0,0}, interlock_fallback{1,0,1.5,0};
const std::vector<uint8_t> lock_all{1,1,1,1}, unlock_all{0,0,0,0};

void configure_interlocks(Hardware& bus, const std::vector<uint8_t>& locks) {
    auto config=config_for(bus.scan());
    auto& policy=config["faults"]["policies"]["bus"];
    // AO1 has gain 2 and offset 1. Physical 3 V and 0 V use +1 V and -0.5 V drives.
    policy["terminal:AO1"]={{"action","value"},{"voltage",3.0}};
    policy["terminal:AO4"]={{"action","value"},{"voltage",0.0}};
    expect(bus.zero_interlocks(locks),"PREOP did not stage the saved manual locks");
    bus.configure(config,interlock_zeros,interlock_fallback);
    expect(sim.op_sdos.empty(),"setup deferred a substitute change until OP");
}

void expect_substitute_writes(int first_receipt, std::initializer_list<uint16_t> indices, uint16_t slave=2) {
    std::vector<OpSdo> expected;
    for (auto index : indices) {
        expected.emplace_back('W',slave,index,0x13,2,first_receipt);
        expected.emplace_back('R',slave,index,0x13,2,first_receipt);
        expected.emplace_back('R',slave,index,0x05,1,first_receipt);
        ++first_receipt;
    }
    expect(sim.op_sdos==expected,"each substitute needs its own PDO followed by value and mode verification");
    sim.op_sdos.clear();
}

void zero_interlock_tests() {
    sim={};
    const auto zero=uint16_t(dac_raw(-.5)), normal=uint16_t(dac_raw(1)), third=uint16_t(dac_raw(1.5));
    const std::vector<uint8_t> first{1,0,0,0};
    {
        Hardware bus(adapter);
        configure_interlocks(bus,unlock_all);
        const auto original=bus.verified_substitutes();
        expect(original.size()==2 && original[0].channel==0 && original[0].raw==normal &&
               original[1].channel==2 && original[1].raw==third && original[0].time_ns,
               "only paired readbacks may populate the two changeable substitutes");
        expect(sim.params[{0x8000,0x13}]==normal && sim.params[{0x8020,0x13}]==third,
               "unlocked setup lost a nonzero substitute");
        sim.wkc=1;
        expect(!bus.exchange(interlock_zeros).zero_ack,"missing WKC was acknowledged");
        rejects([&]{ bus.zero_interlocks(first); });
        sim.wkc=2;
        bus.exchange({1,0,0,0});
        rejects([&]{ bus.zero_interlocks(first); });
        expect(sim.op_sdos.empty(),"a missing WKC or a nonzero target permitted a substitute change");
        const auto& partial=bus.exchange({-.5,2,3,4});
        expect(partial.wkc==2 && !partial.zero_ack && bus.zero_interlocks(first),
               "a different live channel prevented the acknowledged AO1 lock");
        const auto locked=bus.verified_substitutes();
        expect(locked[0].raw==zero && locked[0].time_ns>=original[0].time_ns &&
               locked[1].raw==third && locked[1].time_ns==original[1].time_ns,
               "substitute readback did not advance independently by channel");
        expect_substitute_writes(sim.receives,{0x8000});
        expect(sim.params[{0x8000,0x13}]==zero && sim.params[{0x8020,0x13}]==third &&
               sim.params[{0x8010,5}]==2 && sim.last_frame[2]==dac_raw(3),
               "manual lock lost calibrated zero or disturbed an unrelated channel");
        expect(bus.exchange(interlock_zeros).zero_ack && bus.zero_interlocks(lock_all),"remaining locks did not finish");
        expect_substitute_writes(sim.receives,{0x8020});
        expect(bus.zero_interlocks(lock_all) && sim.op_sdos.empty() && sim.params[{0x8020,0x13}]==0,
               "repeating a confirmed mask reprogrammed the device");
        expect(bus.exchange(interlock_zeros).zero_ack && !bus.zero_interlocks(unlock_all),
               "two nonzero substitutes completed on one PDO");
        expect_substitute_writes(sim.receives,{0x8000});
        expect(sim.params[{0x8000,0x13}]==normal && sim.params[{0x8020,0x13}]==0,
               "partial reauthorization updated the wrong channel");
        expect(!bus.zero_interlocks(unlock_all) && sim.op_sdos.empty(),"a PDO receipt was used for two SDO writes");
        expect(bus.exchange(interlock_zeros).zero_ack && bus.zero_interlocks(unlock_all) &&
               sim.params[{0x8020,0x13}]==third,"second reauthorization did not restore the saved value");
        expect_substitute_writes(sim.receives,{0x8020});
        bus.exchange({1,2,3,4});
        const int before=sim.receives;
        expect(bus.close() && !sim.opened && sim.state==EC_STATE_INIT && sim.last_frame[0]==dac_raw(-.5) &&
               sim.params[{0x8000,0x13}]==zero && sim.params[{0x8020,0x13}]==0,"safe close left a nonzero substitute");
        expect_substitute_writes(before+1,{0x8000,0x8020});
    }
    Hardware reopened(adapter);
    configure_interlocks(reopened,first);
    expect(sim.params[{0x8000,0x13}]==zero && sim.params[{0x8020,0x13}]==third,
           "reconnect ignored the saved channel lock or locked an unrelated output");
    sim.wkc=1;
    expect(!reopened.close() && !sim.opened && sim.state==EC_STATE_INIT && sim.op_sdos.empty(),
           "failed final zero PDO permitted an SDO write or a successful close");
}

void zero_interlock_station_isolation() {
    sim={}; sim.ao_count=2; sim.wkc=4;
    Hardware bus(adapter);
    auto config=config_for(bus.scan());
    config["faults"]["policies"]["bus"]["second:AO3"]={{"action","value"},{"voltage",-2}};
    bus.configure(config,{-.5,0,0,0,0,0,0,0},{-.5,0,1.5,0,0,0,-2,0});
    expect(sim.second_params[{0x8020,0x13}]==uint16_t(dac_raw(-2)),"second terminal setup lost its substitute");
    bus.exchange({-.5,0,3,0,0,0,0,0});
    expect(bus.zero_interlocks({1,0,0,0,0,0,1,0}) && sim.params[{0x8020,0x13}]==uint16_t(dac_raw(1.5)) &&
           sim.second_params[{0x8020,0x13}]==0,"locking AO3 crossed terminals with the same object index");
    expect_substitute_writes(sim.receives,{0x8020},3);
    expect(bus.close(),"two-terminal safe close failed");
    expect_substitute_writes(sim.receives,{0x8020});
}

void zero_interlock_failure_tests() {
    for (int failure=0; failure<5; ++failure) {
        sim={};
        Hardware bus(adapter);
        configure_interlocks(bus,lock_all);
        expect(bus.exchange(interlock_zeros).zero_ack,"reauthorization needs an acknowledged zero");
        if (failure==0) sim.sdo_write_replies[{2,0x8000,0x13}]={0,std::nullopt,{}};
        if (failure==1) sim.sdo_read_replies[{2,0x8000,0x13}]={1,1,{}};
        if (failure==2) sim.corrupt_readback=true;
        if (failure==3) sim.sdo_read_replies[{2,0x8000,5}]={EC_NOFRAME,std::nullopt,{}};
        if (failure==4) sim.params[{0x8000,5}]=2;
        rejects([&]{ bus.zero_interlocks({0,1,1,1}); });
        const auto verified=bus.verified_substitutes();
        expect(verified.size()==1 && verified[0].channel==2,
               "an incomplete write or readback returned a valid substitute proof");
        expect(sim.op_sdos.size()==(failure==0 ? 1 : failure<3 ? 2 : 3) &&
               sim.params[{0x8000,0x13}]==uint16_t(dac_raw(failure==0 ? -.5 : 1)),
               "failed write was confused with an applied but unverified substitute");
        sim.sdo_write_replies.clear(); sim.sdo_read_replies.clear(); sim.corrupt_readback=false;
        sim.op_sdos.clear();
        const bool closed=bus.close();
        expect(closed==(failure!=4) && !sim.opened && sim.state==EC_STATE_INIT &&
               sim.params[{0x8000,0x13}]==uint16_t(dac_raw(-.5)),
               "safe close skipped the zero retry or reported success with a persistent mode mismatch");
        expect_substitute_writes(sim.receives,{0x8000});
    }
}

void partial_substitute_fault_and_master_replacement() {
    const auto zero=uint16_t(dac_raw(-.5));
    for (bool protection_ack : {true,false}) {
        sim={};
        {
            Hardware bus(adapter);
            configure_interlocks(bus,lock_all);
            expect(bus.exchange(interlock_zeros).zero_ack && !bus.zero_interlocks(unlock_all) &&
                   sim.params[{0x8000,0x13}]==uint16_t(dac_raw(1)) && sim.params[{0x8020,0x13}]==0,
                   "expected one partially restored substitute before the lost PDOs");
            expect_substitute_writes(sim.receives,{0x8000});
            sim.wkc=1;
            for (int i=0;i<3;++i) expect(!bus.exchange(interlock_zeros).zero_ack,"bad ordinary WKC acknowledged zero");
            sim.wkc=protection_ack ? 2 : EC_NOFRAME;
            expect(bus.exchange(interlock_zeros).zero_ack==protection_ack,"incorrect protection PDO receipt");
            if (protection_ack) {
                expect(bus.zero_interlocks(lock_all) && sim.params[{0x8000,0x13}]==zero,
                       "acknowledged protection did not roll back the partially restored substitute");
                expect_substitute_writes(sim.receives,{0x8000});
            } else {
                rejects([&]{ bus.zero_interlocks(lock_all); });
            }
            const auto receipts=sim.receives;
            expect(!bus.close(false) && !sim.opened && sim.state==EC_STATE_INIT &&
                   sim.receives==receipts && sim.op_sdos.empty(),
                   "fault close manufactured a zero ACK or changed the per-channel protection");
        }
        // Preserve the simulated terminal registers across the change of master.
        sim.wkc=2;
        Hardware replacement(adapter);
        configure_interlocks(replacement,lock_all);
        expect(sim.params[{0x8000,0x13}]==zero && sim.params[{0x8020,0x13}]==0 &&
               sim.last_frame[0]==dac_raw(-.5) && replacement.close(),
               "replacement master left the unconfirmed nonzero substitute in place");
    }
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
        const auto& error = result.at("access_errors").at(0);
        expect(result.at("status")=="error" && result.at("value").is_null() &&
               error.at("operation")=="FPRD" && error.at("stage")=="management" &&
               error.at("raw_wkc")==wkc && error.at("position")==2 &&
               error.at("address")==0x0130 && error.at("size")==6 && error.at("timeout_us")==500,
               "runtime FPRD error lost raw WKC or reported an unread value");
    }
    sim.read_wkc.clear();
    const auto result = read_al();
    expect(result.at("status")=="ok" && !result.contains("access_errors") &&
           bus.take_setup_access_errors().empty(),"successful read or setup inherited runtime error evidence");
}

ec_errort sdo_error(int pos, int index, int sub, uint32_t abort) {
    ec_errort error{};
    error.Slave = static_cast<uint16_t>(pos);
    error.Index = static_cast<uint16_t>(index);
    error.SubIdx = static_cast<uint8_t>(sub);
    error.Etype = EC_ERR_TYPE_SDO_ERROR;
    error.AbortCode = static_cast<int32_t>(abort);
    return error;
}

void sdo_access_evidence_tests() {
    constexpr uint32_t missing_object = 0x06020000, old_error = 0x08000000;
    sim = {};
    {
        Hardware bus(adapter);
        sim.soem_errors.push_back(sdo_error(2,0x1018,4,old_error));
        sim.sdo_read_replies[{2,0x1018,4}] = {0,std::nullopt,
            {sdo_error(2,0x1018,4,missing_object),sdo_error(1,0x1018,4,old_error),
             sdo_error(2,0x1018,3,old_error)}};
        sim.sdo_read_replies[{2,0x1600,1}] = {1,2,{}};
        const auto terminal = bus.scan().at(1);
        const auto errors = bus.take_setup_access_errors();
        const auto& serial = errors.at(0);
        const auto& mapping = errors.at(1);
        const auto& abort = serial.at("soem_errors").at(0);
        expect(errors.size()==2 && terminal.at("serial").is_null() && terminal.at("pdo").empty() &&
               terminal.at("issues").at(0).get<std::string>().find("0x1600:0x01")!=std::string::npos &&
               serial.at("position")==2 && serial.at("station_address")==2 && serial.at("index")==0x1018 &&
               serial.at("sub")==4 && serial.at("stage")=="discovery" && serial.at("operation")=="SDO read" &&
               serial.at("raw_wkc")==0 && serial.at("expected_wkc")==1 && serial.at("expected_size")==4 &&
               serial.at("soem_size_out")==4 && serial.at("actual_size").is_null() &&
               serial.at("timeout_us")==700000 && serial.at("mailbox_send_timeout_us")==EC_TIMEOUTTXM &&
               serial.at("occurred_ns").get<uint64_t>()-serial.at("access_started_ns").get<uint64_t>()==
                   serial.at("device_ns").get<uint64_t>() &&
               serial.at("soem_errors").size()==1 && abort.at("type")==int(EC_ERR_TYPE_SDO_ERROR) &&
               abort.at("abort_code")==missing_object && abort.at("object_matched")==true &&
               mapping.at("raw_wkc")==1 && mapping.at("expected_size")==4 && mapping.at("actual_size")==2 &&
               mapping.at("soem_errors").empty() && !mapping.contains("actual_value"),
               "scan SDO failure lost its raw evidence or consumed unverified mapping data");
        sim.sdo_read_replies.clear();
        const auto valid = bus.scan();
        expect(valid.at(1).at("issues").empty() && bus.take_setup_access_errors().empty() && sim.soem_errors.empty(),
               "successful scan inherited drained SOEM errors");
    }

    const std::vector<double> zeros{-.5,0,0,0}, substitute{-.5,0,1.5,0};
    sim = {};
    {
        Hardware bus(adapter);
        const auto config = config_for(bus.scan());
        auto packet = sdo_error(2,0x1c32,1,0);
        packet.Etype=EC_ERR_TYPE_PACKET_ERROR; packet.ErrorCode=1;
        sim.sdo_write_replies[{2,0x1c32,1}] = {2,std::nullopt,{packet}};
        rejects([&] { bus.configure(config,zeros,substitute); });
        const auto errors = bus.take_setup_access_errors();
        const auto& write = errors.at(0);
        const auto& error = write.at("soem_errors").at(0);
        expect(errors.size()==1 && write.at("operation")=="SDO write" && write.at("stage")=="configure" &&
               write.at("position")==2 && write.at("index")==0x1c32 && write.at("sub")==1 &&
               write.at("expected_size")==2 && write.at("actual_size").is_null() &&
               write.at("soem_size_out").is_null() && write.at("raw_wkc")==2 && write.at("timeout_us")==700000 &&
               error.at("type")==int(EC_ERR_TYPE_PACKET_ERROR) && error.at("error_code")==1 &&
               !error.contains("abort_code") && !sim.opened && !sim.request_op && sim.state==EC_STATE_INIT,
               "failed SDO write fabricated a returned length, lost packet evidence or skipped close");
    }
    sim = {};
    {
        Hardware bus(adapter);
        const auto config = config_for(bus.scan());
        sim.corrupt_readback=true;
        rejects([&] { bus.configure(config,zeros,substitute); });
        const auto errors = bus.take_setup_access_errors();
        const auto& readback = errors.at(0);
        expect(errors.size()==1 && readback.at("stage")=="configure_readback" && readback.at("operation")=="SDO read" &&
               readback.at("index")==0x8000 && readback.at("sub")==0x13 && readback.at("raw_wkc")==1 &&
               readback.at("actual_size")==2 &&
               readback.at("actual_value")!=readback.at("expected_value"),
               "verified SDO readback mismatch was confused with a failed write or uninitialized value");
    }
    sim = {};
    Hardware bus(adapter);
    bus.configure(config_for(bus.scan()),zeros,substitute);
    auto read = [&] {
        const auto now = monotonic_ns();
        return bus.management_read(2,0x1c32,1,2,now,now+100000000,true);
    };
    bus.exchange(zeros);
    sim.soem_errors.push_back(sdo_error(2,0x1c32,1,old_error));
    sim.sdo_read_replies[{2,0x1c32,1}] = {EC_NOFRAME,std::nullopt,{}};
    const auto failed = read();
    const auto& access = failed.at("access_errors").at(0);
    expect(failed.at("status")=="error" && failed.at("value").is_null() && access.at("stage")=="maintenance" &&
           access.at("raw_wkc")==EC_NOFRAME && access.at("timeout_us")==2000 &&
           access.at("actual_size").is_null() && access.at("soem_size_out")==2 && access.at("soem_errors").empty(),
           "runtime SDO timeout inherited a previous abort or reported unread data");
    sim.sdo_read_replies[{2,0x1c32,1}] = {1,2,{sdo_error(2,0x1c32,1,old_error)}};
    const auto restored = read();
    expect(restored.at("status")=="ok" && !restored.contains("access_errors") &&
           sim.soem_errors.empty() && bus.take_setup_access_errors().empty(),
           "successful SDO read left ring entries to contaminate the next access");
}

void identity_verification_tests() {
    using Failure = IdentityVerificationFailure;
    const std::vector<double> zeros{-.5,0,0,0}, substitute{-.5,0,1.5,0};
    const auto reject = [&](Hardware& bus, const json& config, Failure failure, const char* detail) {
        bool rejected = false;
        try { bus.configure(config,zeros,substitute); }
        catch (const IdentityVerificationError& e) {
            rejected = e.failure==failure && std::string(e.what()).find(detail)!=std::string::npos;
        }
        expect(rejected && !sim.opened && !sim.request_op && sim.state==EC_STATE_INIT &&
               sim.map_calls==0 && sim.receives==0,
               "identity rejection misclassified the evidence or attempted OP/PDO");
    };
    const SdoKey assignment{2,0x1c12,1};
    for (const auto& reply : {SdoReply{EC_NOFRAME,std::nullopt,{}}, SdoReply{1,1,{}}}) {
        sim = {};
        Hardware bus(adapter);
        const auto config = config_for(bus.scan());
        const auto reads = sim.sdo_read_counts.at(assignment);
        sim.sdo_read_replies[assignment] = reply;
        reject(bus,config,Failure::unreadable,"0x1C12:0x01");
        const auto errors = bus.take_setup_access_errors();
        const auto& row = errors.at(0);
        expect(errors.size()==1 && row.at("stage")=="verify_identity" && row.at("position")==2 &&
               row.at("index")==0x1c12 && row.at("sub")==1 && row.at("raw_wkc")==reply.wkc &&
               row.at("expected_size")==2 &&
               row.at("actual_size")== (reply.size_out ? json(*reply.size_out) : json(nullptr)) &&
               !row.contains("actual_value") && sim.sdo_read_counts.at(assignment)==reads+1,
               "unreadable PDO lost original access evidence or was silently retried");
    }
    sim = {};
    {
        Hardware bus(adapter);
        const auto config = config_for(bus.scan());
        sim.corrupt_mapping = true;
        reject(bus,config,Failure::changed,"pdo");
        expect(bus.take_setup_access_errors().empty(),"a valid different PDO fabricated a read failure");
    }
    sim = {};
    {
        Hardware bus(adapter);
        const auto config = config_for(bus.scan());
        sim.revision = 0;
        reject(bus,config,Failure::unreadable,"SII");
        expect(bus.take_setup_access_errors().empty(),"an incomplete SII value fabricated a register receipt");
    }
    sim = {};
    {
        Hardware bus(adapter);
        const auto config = config_for(bus.scan());
        sim.read_wkc[{2,0x0012}] = EC_NOFRAME;
        reject(bus,config,Failure::unreadable,"0x0012");
        const auto row = bus.take_setup_access_errors().at(0);
        expect(row.at("operation")=="FPRD" && row.at("stage")=="verify_identity" &&
               row.at("raw_wkc")==EC_NOFRAME,"failed alias read lost raw evidence");
    }
    const SdoKey serial{2,0x1018,4};
    for (const auto abort : {0x06020000U,0x06090011U}) {
        const SdoReply absent{0,std::nullopt,{sdo_error(2,0x1018,4,abort)}};
        sim = {};
        {
            Hardware bus(adapter);
            sim.sdo_read_replies[serial] = absent;
            const auto config = config_for(bus.scan());
            expect(config.at("topology").at("modules").at(1).at("serial").is_null(),"optional serial is present");
            bus.configure(config,zeros,substitute);
            const auto errors = bus.take_setup_access_errors();
            expect(sim.request_op && errors.size()==1 && errors.at(0).at("stage")=="verify_identity" &&
                   errors.at(0).at("soem_errors").at(0).at("abort_code")==abort,
                   "station with confirmed optional serial absence lost compatibility or its abort evidence");
        }
        sim = {};
        {
            Hardware bus(adapter);
            sim.sdo_read_replies[serial] = absent;
            const auto config = config_for(bus.scan());
            sim.sdo_read_replies[serial] = {EC_NOFRAME,std::nullopt,{}};
            reject(bus,config,Failure::unreadable,"0x1018:0x04");
        }
        sim = {};
        {
            Hardware bus(adapter);
            const auto config = config_for(bus.scan());
            sim.sdo_read_replies[serial] = absent;
            reject(bus,config,Failure::unreadable,"serial");
        }
    }
}

void final_pdo_identity_verification_tests() {
    using Failure = IdentityVerificationFailure;
    const std::vector<double> zeros{-.5,0,0,0}, substitute{-.5,0,1.5,0};
    const SdoKey assignment{2,0x1c12,1};
    for (const bool unreadable : {false,true}) {
        sim = {};
        bool injected = false;
        Hardware bus(adapter,[&] {
            if (sim.map_calls && !injected) {
                if (unreadable) sim.sdo_read_replies[assignment] = {EC_NOFRAME,std::nullopt,{}};
                else sim.corrupt_mapping = true;
                injected = true;
            }
            return false;
        });
        const auto config = config_for(bus.scan());
        bool rejected = false;
        try { bus.configure(config,zeros,substitute); }
        catch (const IdentityVerificationError& e) {
            rejected = e.failure==(unreadable ? Failure::unreadable : Failure::changed) &&
                       std::string(e.what()).find("0x1C12")!=std::string::npos;
        }
        expect(rejected && injected && !sim.opened && !sim.request_op && sim.state==EC_STATE_INIT &&
               sim.map_calls==1 && sim.receives==0 && sim.sdo_read_counts.at(assignment)==3,
               "final PDO recheck was misclassified, retried the read, or sent data before rejection");
        const auto errors = bus.take_setup_access_errors();
        const auto& map = errors.at(0);
        expect(errors.size()==(unreadable ? 2 : 1) && map.at("operation")=="ecx_config_map_group" &&
               map.at("reason")== (unreadable ? "pdo_assignment_unreadable" : "pdo_assignment_changed") &&
               map.at("failed_position")==2 && map.at("failed_direction")=="output" &&
               map.at("mapped_image_bytes")==8 && !map.contains("raw_wkc"),
               "final PDO recheck lost process image evidence or fabricated a frame count");
        if (unreadable) {
            const auto& readback = errors.at(1);
            expect(readback.at("stage")=="configure_readback" && readback.at("index")==0x1c12 &&
                   readback.at("sub")==1 && readback.at("raw_wkc")==EC_NOFRAME &&
                   readback.at("actual_size").is_null() && readback.at("expected_size")==2 &&
                   !readback.contains("actual_value"),"final PDO recheck lost the original SDO evidence");
        }
    }
}

void process_image_evidence_tests() {
    const std::vector<double> zeros{-.5,0,0,0}, substitute{-.5,0,1.5,0};
    for (bool coupler_only : {false,true}) {
        sim={}; sim.ao_count=coupler_only ? 0 : 1; sim.map_image_bytes=0;
        Hardware bus(adapter);
        const auto config=config_for(bus.scan());
        const std::vector<double> empty;
        rejects([&]{bus.configure(config,coupler_only ? empty : zeros,coupler_only ? empty : substitute);});
        const auto report=bus.take_setup_access_errors().at(0);
        expect(report.at("reason")==(coupler_only ? "no_cyclic_process_data" : "group_size_invalid") &&
               report.at("mapped_image_bytes")==0 && !sim.opened && !sim.request_op && !sim.receives,
               "failed zero-byte map confused with a verified topology without cyclic data");
    }
    for (bool table_full : {false,true}) {
        sim={};
        Hardware bus(adapter);
        const auto config=config_for(bus.scan());
        sim.map_segment_overflow=table_full; sim.map_excess_frames=!table_full;
        rejects([&]{bus.configure(config,zeros,substitute);});
        const auto report=bus.take_setup_access_errors().at(0);
        expect(!sim.opened && !sim.request_op && !sim.receives &&
               report.at("reason")== (table_full ? "segment_table_full" : "pdo_slot_capacity") &&
               (table_full ? report.at("mapped_image_bytes")==0 && report.at("segment_capacity")==EC_MAXIOSEGMENTS :
                report.at("required_pdo_frames")==EC_MAXBUF+1 && report.at("pdo_slot_capacity")==EC_MAXBUF),
               "unrepresentable mapping entered OP, sent PDOs or lost the exact capacity failure");
    }
    sim = {};
    {
        bool inserted_before_map = false;
        Hardware bus(adapter,[&] {
            if (sim.last_config_read && !inserted_before_map) {
                inserted_before_map = true;
                sim.soem_errors.push_back(sdo_error(2,0x1c12,0,0x08000000));
            }
            return false;
        });
        const auto config = config_for(bus.scan());
        sim.map_output_bytes = 6;
        sim.map_output_bits = 48;
        auto packet = sdo_error(2,0x1600,2,0);
        packet.Etype = EC_ERR_TYPE_PACKET_ERROR;
        packet.ErrorCode = 3;
        sim.map_errors = {sdo_error(2,0x1c12,0,0x06020000),packet};
        try {
            bus.configure(config,zeros,substitute);
            throw std::logic_error("undersized map entered OP");
        } catch (const std::runtime_error& e) {
            expect(std::string(e.what()).find("slave 2 EL4134 output")!=std::string::npos,
                   "process image rejection did not identify the actual slave and direction");
        }
        const auto errors = bus.take_setup_access_errors();
        const auto& map = errors.at(0);
        const auto& slaves = map.at("slaves");
        const auto& terminal = slaves.at(1);
        const auto& output = terminal.at("output");
        expect(inserted_before_map && errors.size()==1 && map.at("operation")=="ecx_config_map_group" &&
               map.at("reason")=="slave_size_mismatch" && map.at("failed_position")==2 &&
               map.at("failed_direction")=="output" && !map.contains("raw_wkc") && !map.contains("expected_wkc") &&
               map.at("mapped_image_bytes")==6 && map.at("expected_image_bytes")==8 &&
               map.at("image_capacity_bytes")==32768 && map.at("soem_input_bytes")==0 && map.at("soem_output_bytes")==6 &&
               slaves.size()==2 && slaves.at(0).at("name")=="EK1100" && terminal.at("module_id")=="terminal" &&
               terminal.at("station_address")==2 && terminal.at("input").at("actual_bytes")==0 &&
               output.at("expected_bytes")==8 && output.at("actual_bytes")==6 && output.at("actual_bits")==48 &&
               output.at("start_bit")==0 && output.at("image_offset_bytes")==0 &&
               map.at("soem_errors").size()==2 && map.at("soem_errors").at(0).at("abort_code")==0x06020000 &&
               map.at("soem_errors").at(1).at("error_code")==3 && sim.soem_errors.empty(),
               "process image report lost actual/expected sizes, mapper ring scope or image capacity");
        expect(!sim.opened && !sim.request_op && sim.state==EC_STATE_INIT && sim.receives==0 && sim.map_calls==1,
               "failed image validation exchanged PDO, retried setup or retained the NIC");
    }
    struct GroupCase { int bytes, offset; const char* reason; };
    for (const auto& fault : {GroupCase{0,0,"group_size_invalid"},GroupCase{40000,0,"group_size_invalid"},
                              GroupCase{9,0,"group_size_mismatch"},GroupCase{8,1,"slave_pointer_outside_group"}}) {
        sim = {};
        Hardware bus(adapter);
        const auto config = config_for(bus.scan());
        sim.map_image_bytes = fault.bytes;
        sim.map_output_offset = fault.offset;
        rejects([&] { bus.configure(config,zeros,substitute); });
        const auto errors = bus.take_setup_access_errors();
        const auto& map = errors.at(0);
        expect(errors.size()==1 && map.at("reason")==fault.reason && map.at("mapped_image_bytes")==fault.bytes &&
               map.at("expected_image_bytes")==8 && map.at("soem_errors").empty() &&
               !sim.opened && !sim.request_op && sim.receives==0 && sim.map_calls==1,
               "invalid image total or pointer did not retain its independent validation evidence");
    }
    sim = {};
    Hardware bus(adapter);
    const auto config = config_for(bus.scan());
    sim.map_errors = {sdo_error(2,0x1c00,0,0x06020000)};
    bus.configure(config,zeros,substitute);
    const auto errors = bus.take_setup_access_errors();
    expect(sim.request_op && errors.size()==1 && errors.at(0).at("reason")=="soem_reported_error" &&
           errors.at(0).at("failed_position").is_null() && errors.at(0).at("mapped_image_bytes")==8 &&
           errors.at(0).at("soem_errors").at(0).at("abort_code")==0x06020000 && sim.soem_errors.empty() &&
           bus.take_setup_access_errors().empty(),
           "successful validated image discarded mapper evidence or changed admission");
}
}

int main() {
    try { codec_tests(); hardware_tests(); attached_hardware_tests();
          zero_interlock_tests(); zero_interlock_station_isolation(); zero_interlock_failure_tests();
          partial_substitute_fault_and_master_replacement();
          watchdog_tests(); esc_access_evidence_tests(); sdo_access_evidence_tests();
          identity_verification_tests(); final_pdo_identity_verification_tests(); process_image_evidence_tests(); }
    catch (const std::exception& e) { std::cerr << e.what() << '\n'; return 1; }
    return 0;
}
