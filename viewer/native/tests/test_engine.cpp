#include "engine.hpp"
#include "trace.hpp"
#include <fstream>
#include "sample.hpp"

#include <algorithm>
#include <cmath>
#include <cstring>
#include <deque>
#include <fcntl.h>
#include <io.h>
#include <iostream>
#include <stdexcept>

using namespace viewer;
namespace {
constexpr uint64_t ms = 1'000'000;
void expect(bool condition, const char* assertion) {
    if (!condition) throw std::runtime_error(assertion);
}
const json arr = json::array(), obj = json::object();

json esc_error(const char* stage, int address, int size, int wkc, uint64_t now) {
    return {{"operation","FPRD"},{"stage",stage},{"position",1},{"station_address",0x1001},
            {"address",address},{"size",size},{"timeout_us",500},{"raw_wkc",wkc},
            {"expected_wkc",1},{"occurred_ns",now}};
}

json descriptor() {
    return {{"position",1},{"vendor",2},{"product",4134},{"revision",1},{"serial",nullptr},{"alias",0},
            {"pdo",obj},{"kind","ao"},{"channel_count",1},{"port_links",{true,false,false,false}},{"issues",arr}};
}
json configuration() {
    auto module = descriptor(); module["id"] = "module";
    return {{"id","bus"},{"name","模型总线"},{"channels",obj},{"modules",obj},
            {"hardware",{{"period_ms",1},{"interface","adapter"},{"receive_timeout_us",400},{"sync","sm"}}},
            {"faults",{{"consecutive",3},{"duration_ms",500},{"auto_reconnect",true},{"policies",
                {{"web",obj},{"tcp",obj},{"bus",{{"AO",{{"action","value"},{"voltage",-0.5}}}}}}}}},
            {"topology",{{"issues",arr},{"confirmed",true},{"fingerprint","model"},
                {"modules",json::array({module})},{"channels",{{"ai",arr},{"ao",json::array({json{{"id","AO"}}})},
                {"typed",arr}}}}}};
}

struct FakePort final : EnginePort {
    Scope scope{"run","bus","run"};
    uint64_t now = ms, heartbeat = ms, generation = 1, urgent = 0, urgent_ack = 0;
    bool alive = true, stop = false, result_full = false, hello = true, delay_rotated_hello=false;
    bool reject_sample=false, throw_on_offer=false;
    unsigned notifications = 0;
    std::deque<Frame> commands;
    std::vector<Frame> results, significant;
    bool hold_status = false;
    StatusTask delayed_status;
    std::function<void(const Frame&)> on_event;
    std::function<bool(const Frame&)> reject_event;
    SampleHeader latest{};
    SampleAo last_ao{};
    std::vector<uint8_t> last_wire;
    bool ready() const override { return hello; }
    bool disconnected() const override { return false; }
    bool parent_alive() const override { return alive; }
    bool stop_requested() const override { return stop; }
    uint64_t emergency_generation() const override { return urgent; }
    void acknowledge_emergency(uint64_t n) override { urgent_ack = n; }
    uint64_t lease_ns() const override { return heartbeat; }
    uint64_t write_generation() const override { return generation; }
    std::optional<Frame> receive() override {
        if (commands.empty()) return {};
        auto f = std::move(commands.front()); commands.pop_front(); return f;
    }
    bool send(Frame f) override {
        if (f.kind == FrameKind::result) {
            if (result_full) return false;
            results.push_back(std::move(f));
        } else if (f.payload.at("name") != "status") {
            if (reject_event && reject_event(f)) return false;
            if (on_event) on_event(f);
            significant.push_back(std::move(f));
        }
        return true;
    }
    void change_scope(Scope s) override { scope = std::move(s); if(delay_rotated_hello) hello=false; }
    bool send_status(StatusTask task, StatusStamp) override {
        if (!hold_status) return send(task());
        if (delayed_status) return false;
        delayed_status=std::move(task);
        return true;
    }
    uint64_t status_build_failures() const override { return 0; }
    bool offer(uint64_t seq,const void* p,size_t n) override {
        if (throw_on_offer) throw std::runtime_error("model sampling failure");
        expect(n >= sizeof latest,"short sample");
        const auto* data=static_cast<const uint8_t*>(p); last_wire.assign(data,data+n);
        std::memcpy(&latest,p,sizeof latest);
        expect(latest.cycle_seq == seq && latest.total_bytes == n,"ring identity mismatch");
        if (latest.ao_count)
            std::memcpy(&last_ao,static_cast<const uint8_t*>(p)+sizeof latest+latest.ai_count*sizeof(SampleAi),sizeof last_ao);
        return !reject_sample;
    }
    void notify_samples() override { ++notifications; }
};


struct DeviceTrace {
    json raw = json::array({descriptor()});
    json scan_errors = arr, configure_errors = arr;
    std::deque<int> replies;
    std::vector<double> drives;
    std::vector<double> last_drives;
    size_t output_count = 1;
    std::vector<bool> closes;
    int opens = 0, configurations=0, counter_requests = 0, counter_cycles = 0, parameter_reads = 0;
    bool counter_pending = false, esc_nonop = false, needs_window = true, close_ack = true, scan_fails=false;
    bool configure_fails = false;
    std::optional<IdentityVerificationFailure> identity_failure;
    bool interrupt_close = false;
    bool* device_destroyed = nullptr;
    std::optional<int> al_read_wkc;
    std::function<void(json&)> on_management_read;
    std::function<bool(const std::vector<uint8_t>&)> on_interlocks;
    std::function<void(PdoEscRead&)> on_attached_read;
    std::function<void(json&)> on_attached_result;
    std::vector<PdoEscRead> attached_reads;
    unsigned standalone_esc_reads = 0;
    uint64_t last_send = 0;
};

struct FakeBus final : BusDevice {
    DeviceTrace& trace; FakePort& port;
    CycleData cycle;
    ExchangeEvidence failed;
    json setup_errors = arr;
    FakeBus(DeviceTrace& t,FakePort& p) : trace(t),port(p) { ++trace.opens; cycle.expected_wkc = 3; }
    ~FakeBus() override { if (trace.device_destroyed) *trace.device_destroyed = true; }
    json scan() override {
        setup_errors=trace.scan_errors;
        if(trace.scan_fails) throw std::runtime_error("model scan failure");
        return trace.raw;
    }
    void configure(const json&,const std::vector<double>& zero,const std::vector<double>& fail) override {
        ++trace.configurations;
        expect(zero==std::vector<double>(trace.output_count,0) && fail==std::vector<double>(trace.output_count,-0.5),
               "calibrated configuration");
        setup_errors=trace.configure_errors;
        if (trace.identity_failure)
            throw IdentityVerificationError(*trace.identity_failure, "model identity verification failure");
        if(trace.configure_fails) throw std::runtime_error("model configuration failure");
    }
    json take_setup_access_errors() override {
        auto result = std::move(setup_errors);
        setup_errors = arr;
        return result;
    }
    const CycleData& exchange(const std::vector<double>& drive, TraceExchange* times=nullptr,
                              soem_pdo_trace_t* raw=nullptr, PdoEscRead* read=nullptr) override {
        failed={};
        trace.last_drives=drive;
        trace.drives.push_back(drive.at(0)); int wkc = 3;
        if (!trace.replies.empty()) { wkc = trace.replies.front(); trace.replies.pop_front(); }
        if (wkc == -999) throw std::runtime_error("model exchange error");
        if (raw) {
            raw->flags|=SOEM_PDO_TRACE_ACTIVE;
            ++raw->tx_count;
            raw->tx_result[0]=wkc==-998 ? -1 : 0;
        }
        cycle.send_ns = std::max(port.now,trace.last_send+20); trace.last_send=cycle.send_ns;
        if (times) {
            times->send_begin_ns=cycle.send_ns; times->send_end_ns=cycle.send_ns+2; times->send_result=1;
            times->receive_begin_ns=cycle.send_ns+3;
            times->phases=send_entered|send_returned|receive_entered;
            port.now=cycle.send_ns+10;
            if (wkc!=-998) {
                times->receive_end_ns=port.now; times->wkc=wkc==-997 ? 3 : wkc; times->phases|=receive_returned;
            }
        }
        if(wkc==-998 || wkc==-997) {
            failed.send_ns=cycle.send_ns;
            if(wkc==-997) { failed.receive_ns=cycle.send_ns+10; failed.wkc=3; }
            throw std::runtime_error("model failed after send");
        }
        cycle.receive_ns = cycle.send_ns+10; cycle.wkc = wkc;
        if (read) {
            read->attempt_ns = read->send_ns = cycle.send_ns;
            read->receive_ns = cycle.receive_ns;
            if (wkc < 0) {
                read->status = PdoEscStatus::unknown;
            } else {
                read->wkc = read->address == 0x0130 ? trace.al_read_wkc.value_or(1) : 1;
                read->status = read->wkc == 1 ? PdoEscStatus::ok : PdoEscStatus::error;
                if (read->status == PdoEscStatus::ok) read->bytes = esc_values(read->address);
            }
            if (trace.on_attached_read) trace.on_attached_read(*read);
            if (read->receive_ns > cycle.receive_ns) {
                cycle.receive_ns = read->receive_ns;
                port.now = std::max(port.now,read->receive_ns);
            }
            trace.attached_reads.push_back(*read);
        }
        if (trace.counter_pending && wkc == 3) ++trace.counter_cycles;
        return cycle;
    }
    ExchangeEvidence failed_exchange() const noexcept override { return failed; }
    void set_timing(uint64_t,int) override {}
    bool zero_interlocks(const std::vector<uint8_t>& mask) override {
        return !trace.on_interlocks || trace.on_interlocks(mask);
    }
    void request_counter(const std::string&,int64_t) override {
        ++trace.counter_requests; trace.counter_pending = true; trace.counter_cycles = 0;
    }
    void cancel_counters(const std::string&) override { trace.counter_pending = false; }
    json counter_status() const override {
        return {{"CNT",{{"state",trace.counter_cycles >= 3 ? "complete" : "pending"},{"actual",123}}}};
    }
    json describe() const override {
        return {{"expected_wkc",3},{"dc_enabled",false},{"watchdog_readback",{{"state","enabled"},
            {"min_timeout_ns",uint64_t(600*ms)},{"modules",json::array({json{{"state","enabled"},{"position",1},
            {"timeout_ns",600*ms}}})}}}};
    }
    std::array<uint8_t,16> esc_values(int address) const {
        if (address == 0x0130) return {uint8_t(trace.esc_nonop ? 4 : 8)};
        if (address == 0x0814) return {0x44};
        if (address == 0x0400) return {0xc2,0x09}; // (2498+2)*40ns = 100 us
        if (address == 0x0420) return {0x70,0x17}; // 6000 ticks = 600 ms
        return {};
    }
    json attached_management_result(const PdoEscRead& read) override {
        const char* status = read.status == PdoEscStatus::ok ? "ok" :
            read.status == PdoEscStatus::deferred || read.status == PdoEscStatus::not_attempted ? "deferred" : "error";
        const auto time = read.receive_ns ? read.receive_ns : port.now;
        json value = read.status == PdoEscStatus::ok ?
            json(std::vector<int>(read.bytes.begin(),read.bytes.begin()+read.size)) : json(nullptr);
        json result = {{"status",status},{"value",std::move(value)},{"transport","pdo_fprd"},
                       {"position",read.position},{"address",read.address},{"sub",nullptr},{"size",read.size},
                       {"time_ns",time},{"queued_ns",read.queued_ns},{"deadline_ns",read.deadline_ns},
                       {"raw_wkc",read.wkc ? json(*read.wkc) : json(nullptr)},
                       {"deadline_missed",time > read.deadline_ns},{"device_ns",read.receive_ns && read.send_ns ?
                        read.receive_ns-read.send_ns : 0},{"wait_ns",time >= read.queued_ns ? time-read.queued_ns : 0}};
        if (read.reason) result["reason"]=read.reason;
        if (read.status == PdoEscStatus::error || read.status == PdoEscStatus::unknown) {
            auto evidence = esc_error("management",read.address,read.size,read.wkc.value_or(-1),time);
            if (!read.wkc) evidence["raw_wkc"] = nullptr;
            result["access_errors"] = json::array({std::move(evidence)});
            result["error"] = "model ESC read failure";
        }
        if (trace.on_attached_result) trace.on_attached_result(result);
        return result;
    }
    json management_read(int position,int addr,int sub,int size,uint64_t queued,uint64_t deadline,bool maintenance) override {
        ++trace.parameter_reads;
        if (sub < 0) ++trace.standalone_esc_reads;
        bool deferred = sub>=0 && trace.needs_window && !maintenance;
        const auto bytes = esc_values(addr);
        json value = sub<0 ? json(std::vector<int>(bytes.begin(),bytes.begin()+size)) : json(0);
        json result = {{"status",deferred ? "needs_maintenance" : "ok"},{"value",deferred ? json(nullptr) : value},
                {"time_ns",port.now},{"size",size},{"sub",sub<0 ? json(nullptr) : json(sub)},{"position",position},
                {"address",addr},{"queued_ns",queued},{"deadline_ns",deadline},{"device_ns",0},{"wait_ns",0}};
        if (addr == 0x0130 && trace.al_read_wkc) {
            result["status"] = "error";
            result["value"] = nullptr;
            result["error"] = "model ESC read failure";
            result["access_errors"] = json::array({esc_error("management",addr,size,*trace.al_read_wkc,port.now)});
        }
        if (trace.on_management_read) trace.on_management_read(result);
        return result;
    }
    bool close(bool safe) override {
        trace.closes.push_back(safe);
        if (trace.interrupt_close) throw InterruptedClose{};
        trace.counter_pending = false;
        return trace.close_ack;
    }
    struct InterruptedClose {};
};

struct Fixture {
    FakePort port;
    DeviceTrace hw;
    uint64_t serial = 0;
    Engine engine;
    Fixture():engine(port.scope,port,32768,[this](const std::string&,Cancelled) {
        return std::make_unique<FakeBus>(hw,port);
    },[this]{return port.now;}) {}
    Frame make(std::string action,json args=obj) {
        return {FrameKind::command,{{"run_id","run"},{"bus_id","bus"},{"connection_epoch",port.scope.connection_epoch},
            {"command_id",++serial},{"write_generation",port.generation},{"deadline_ns",port.now+3'000*ms},
            {"action",std::move(action)},{"args",std::move(args)}}};
    }
    void send(Frame f) { port.commands.push_back(std::move(f)); engine.step(); }
    void tick(unsigned n=1) {
        for (unsigned i=0;i<n;++i) { port.now+=ms; port.heartbeat=port.now; engine.step(); }
    }
    const json& result(uint64_t id) const {
        for (auto i=port.results.rbegin();i!=port.results.rend();++i)
            if (i->payload.at("command_id") == id) return i->payload.at("result");
        throw std::runtime_error("command result missing");
    }
    void open(const json& config = configuration()) {
        send(make("configure",{{"config",config}}));
        expect(result(serial).at("ok") == true,"configure failed");
        auto connect = make("connect",{{"interface","adapter"}}); auto old = port.scope.connection_epoch;
        send(connect);
        expect(result(serial).at("ok")==true && result(serial).at("result").at("connection")=="OP","connect");
        expect(port.results.back().payload.at("connection_epoch")==old && port.scope.connection_epoch!=old,"connect epoch");
        tick(1010);
        expect(engine.status().at("ready") == true,"ready guard");
    }
    void arm() {
        send(make("arm",{{"channel_ids",{"AO"}}})); tick();
        expect(result(serial).at("ok")==true,"arm ack");
    }
};

void wire_fixture() {
    Fixture f;
    f.send(f.make("configure",{{"config",configuration()}}));
    f.send(f.make("connect",{{"interface","adapter"}}));
    _setmode(_fileno(stdout),_O_BINARY);
    auto record=[&] {
        uint32_t len=static_cast<uint32_t>(f.port.last_wire.size());
        std::cout.write(reinterpret_cast<const char*>(&len),sizeof len);
        std::cout.write(reinterpret_cast<const char*>(f.port.last_wire.data()),len);
    };
    f.tick(); record(); f.tick();
    expect(f.port.latest.safety_cycle_seq==1 && f.port.latest.safety_wkc==3 &&
           (f.port.latest.flags&sample_safety_wkc_present) && !(f.port.latest.flags&sample_safety_attempted),
           "historical safety receipt lost its identity");
    record();
    f.tick(1010); f.arm(); f.send(f.make("set_output",{{"channel_id","AO"},{"voltage",1}})); f.tick();
    f.hw.replies={-1,1,1,3}; f.tick(); record(); f.tick(2); record();
}

void test_startup_reason_follows_readiness() {
    Fixture f;
    f.send(f.make("configure",{{"config",configuration()}}));
    f.send(f.make("connect",{{"interface","adapter"}}));
    f.tick(1000);
    auto state=f.engine.status();
    expect(!state.at("ready").get<bool>() && state.at("reason")=="等待连续有效的零输出周期",
           "startup reason disappeared before one second of good PDO");
    f.tick();
    state=f.engine.status();
    expect(state.at("ready")==true && state.at("reason")=="","initial OP remained stuck on the startup reason");
    f.port.now+=4*ms; f.port.heartbeat=f.port.now; f.engine.step();
    state=f.engine.status();
    expect(state.at("ready")==false && state.at("reason")=="","missed slots resurrected the startup reason");

    Fixture protected_bus;
    protected_bus.send(protected_bus.make("configure",{{"config",configuration()}}));
    protected_bus.send(protected_bus.make("connect",{{"interface","adapter"}}));
    protected_bus.tick(10);
    protected_bus.send(protected_bus.make("zero"));
    protected_bus.tick(1010);
    state=protected_bus.engine.status();
    expect(state.at("ready")==true && state.at("reason")=="人工清零已请求","readiness erased an independent protection reason");
}

void test_frozen_status_survives_reconfiguration_and_shutdown() {
    StatusTask held;
    json captured;
    uint64_t same_cycle_revision=0;
    {
        Fixture f;
        f.open(); f.arm();
        auto cfg=configuration();
        cfg["revision"]=19; cfg["name"]="captured configuration";
        f.send(f.make("runtime_config",{{"config",cfg}}));
        f.send(f.make("set_output",{{"channel_id","AO"},{"voltage",1}})); f.tick();
        f.send(f.make("wave",{{"channel_id","AO"},{"shape","sine"},{"frequency",1},{"peak",0.5}})); f.tick();
        f.send(f.make("bridge_setup",{{"cards",json::array({json{{"id","read-only-card"},{"outputs",arr}}})}})); f.tick();
        f.port.hold_status=true;
        for (unsigned i=0;i<60 && !f.port.delayed_status;++i) f.tick();
        expect(bool(f.port.delayed_status),"periodic status did not enqueue a writer job");
        captured=f.engine.status();
        cfg["name"]="newer capture at same clock and PDO"; cfg["revision"]=20;
        auto update=f.make("runtime_config",{{"config",cfg}});
        f.send(update);
        const auto& updated=f.result(f.serial).at("result");
        same_cycle_revision=updated.at("status_revision");
        expect(updated.at("cycle_seq")==captured.at("cycle_seq") &&
               updated.at("status_captured_ns")==captured.at("status_captured_ns") &&
               same_cycle_revision>captured.at("status_revision").get<uint64_t>(),
               "two synchronous captures at the same cycle/clock lost ordering");
        auto query=update.payload;
        for(auto k:{"write_generation","deadline_ns","action","args"}) query.erase(k);
        f.send({FrameKind::query,query});
        expect(f.result(f.serial).at("result").at("status_revision")==same_cycle_revision,
               "query replay updated the original captured state revision");
        f.tick(110);
        const auto backlog=f.engine.status();
        expect(backlog.at("status_enqueue_drops")>=2 &&
               backlog.at("last_status_drop_epoch")==captured.at("connection_epoch") &&
               backlog.at("last_status_drop_event_seq")>captured.at("event_seq") &&
               backlog.at("last_status_drop_cycle_seq")>captured.at("cycle_seq"),"missing status loss watermark");
        f.send(f.make("zero")); auto zero_id=f.serial; f.tick();
        expect(f.result(zero_id).at("ok")==true && f.hw.drives.back()==0,"status backlog blocked protective receipt");
        f.send(f.make("disconnect"));
        cfg["name"]="changed"; cfg["revision"]=20;
        f.send(f.make("configure",{{"config",cfg}})); f.send(f.make("scan",{{"interface","adapter"}}));
        expect(f.engine.status().at("connection_epoch")!=captured.at("connection_epoch"),"model did not rotate");
        held=std::move(f.port.delayed_status);
    }
    // All Engine, Control, device and transport objects have now been destroyed.
    auto event=held();
    expect(event.kind==FrameKind::event && event.payload.at("name")=="status" &&
           event.payload.at("connection_epoch")==captured.at("connection_epoch") &&
           event.payload.at("event_seq")==captured.at("event_seq"),"deferred status changed original event identity");
    auto actual=event.payload.at("details");
    expect(actual.at("status_revision").get<uint64_t>()<same_cycle_revision &&
           actual.at("status_revision").get<uint64_t>()<captured.at("status_revision").get<uint64_t>() &&
           actual.at("event_seq").get<uint64_t>()+1==event.payload.at("event_seq"),
           "delayed publication can supersede a later synchronous capture");
    expect(actual.at("status_config_revision")==19 && actual.at("bus_name")=="captured configuration" &&
           actual.at("bridge_cards").contains("read-only-card") && actual.at("wave_tasks").contains("0") &&
           actual.contains("status_owner_capture_ns") && actual.contains("status_queue_wait_ns") &&
           actual.contains("status_assembly_ns"),"missing frozen control state or timing");
    for (const auto key : {"synchronous_status_cost_ns","status_owner_capture_ns","status_queue_wait_ns",
                           "status_assembly_ns","status_assembled_ns","status_cost_ns","event_seq","status_revision"}) {
        actual.erase(key); captured.erase(key);
    }
    expect(actual==captured,"deferred state differs from the full status at the captured PDO");
}

void test_fault_and_recovery() {
    Fixture f; f.open(); f.arm();
    f.send(f.make("set_output",{{"channel_id","AO"},{"voltage",1}})); f.tick();
    expect(f.result(f.serial).at("ok")==true && f.hw.drives.back()==1,"set output ack");
    auto set = f.make("set_output",{{"channel_id","AO"},{"voltage",2}});
    f.send(set); f.hw.replies.push_back(-1); f.tick();
    expect(f.result(f.serial).at("outcome")=="unknown","lost reply incorrectly acknowledged");
    expect(f.port.latest.error==SampleError::no_frame && f.port.latest.wkc==-1 &&
           f.port.latest.output==SampleReceipt::unknown && f.port.last_ao.requested==2 &&
           std::abs(f.port.last_ao.confirmed-1)<0.001,"missing source evidence after no-frame");
    f.tick(100);
    expect(f.engine.status().at("health")=="RECOVERING","100 cycles span only 99 ms");
    f.tick();
    expect(f.engine.status().at("health")=="NORMAL","failed to finish recovery observation");
    f.hw.replies={1,1,1,3}; f.tick(3);
    expect(f.engine.status().at("connection")=="FAULT" && f.hw.drives.back()==-0.5 &&
           !f.hw.closes.back(),"threshold did not apply policy before closing");
    expect(f.port.latest.wkc==1 && f.port.latest.output==SampleReceipt::unknown &&
           f.port.latest.safety==SampleReceipt::acknowledged,"safety hid failed ordinary WKC");
    expect(f.port.latest.safety_wkc==3 && f.port.latest.safety_send_ns>f.port.latest.receive_ns &&
           f.port.latest.safety_receive_ns>f.port.latest.safety_send_ns && f.port.last_ao.last_ack_target!= -0.5 &&
           f.port.last_ao.safety_target==-0.5 && (f.port.latest.flags&sample_safety_attempted),"ordinary/safety wire times");
    const auto status = f.engine.status();
    expect(std::abs(status.at("ordinary_output_confirmation").at("last_ack").at(0).get<double>()-1)<0.001 &&
           status.at("last_exchange_confirmation").at("last_ack").at(0)==-0.5 &&
           status.at("last_exchange_confirmation").at("safety_requested").at(0)==-0.5 &&
           status.at("output_confirmation").at("state")=="unknown","ordinary/safety/live receipt mismatch");
    auto before=f.port.scope.connection_epoch; f.tick(1002);
    expect(f.port.scope.connection_epoch!=before && f.hw.drives.back()==0 &&
           f.engine.status().at("output_owners").at(0)=="locked","reconnect replayed an old target");
    f.send(set);
    expect(f.result(set.payload.at("command_id")).at("outcome")=="unknown","lost original finalized result");
}

void test_every_new_master_starts_zero_locked() {
    enum class Prior { authorized, untouched, zeroed };
    for (const auto prior : {Prior::authorized,Prior::untouched,Prior::zeroed}) {
        std::vector<uint8_t> staged;
        Fixture f;
        f.hw.on_interlocks=[&](const std::vector<uint8_t>& mask) {
            if (f.hw.configurations<f.hw.opens) staged.push_back(mask.at(0));
            return true;
        };
        f.open();
        expect(staged==std::vector<uint8_t>{1} && f.engine.status().at("manual_zero_channels")==json::array({"AO"}),
               "new master entered OP with the saved nonzero substitute before authorization");
        if (prior==Prior::authorized) f.arm();
        if (prior==Prior::zeroed) {
            f.send(f.make("zero")); f.engine.step();
            expect(f.result(f.serial).at("ok")==true,"explicit zero on a never-authorized channel failed");
        }
        f.hw.replies={1,1,1,3}; f.tick(3);
        const double target=prior==Prior::authorized ? -0.5 : 0;
        expect(f.port.latest.safety==SampleReceipt::acknowledged && f.port.last_ao.safety_target==target &&
               f.hw.drives.back()==target,"nonzero bus policy did not follow confirmed ownership");
        const auto old=f.port.scope.connection_epoch;
        f.tick(2010);
        expect(f.port.scope.connection_epoch!=old && staged==std::vector<uint8_t>{1,1} &&
               f.engine.status().at("ready")==true && f.engine.status().at("manual_zero_channels")==json::array({"AO"}),
               "replacement master inherited authorization or staged the nonzero policy");
        f.send(f.make("set_output",{{"channel_id","AO"},{"voltage",1.25}}));
        expect(f.result(f.serial).at("ok")==false,"new master accepted an output without fresh authorization");
        f.hw.replies={1,1,1,-1}; f.tick(3);
        const auto status=f.engine.status();
        expect(f.hw.drives.back()==0 && f.port.last_ao.safety_target==0 && f.port.latest.safety==SampleReceipt::unknown &&
               status.at("safety_receipt").at("state")=="unknown" && status.at("output_confirmation").at("state")=="unknown",
               "missing protection frame restored a nonzero value or claimed the replacement master's zero was confirmed");
    }
}

void test_acknowledged_manual_zero_survives_later_link_failure() {
    for (bool global : {true,false}) {
        Fixture f; f.open(); f.arm();
        f.send(f.make("set_output",{{"channel_id","AO"},{"voltage",1}})); f.tick();
        expect(f.result(f.serial).at("ok")==true && f.hw.drives.back()==1,"manual protection needs a live output");
        const auto start=f.hw.drives.size();
        f.send(global ? f.make("zero") : f.make("lock_channel",{{"channel_ids",{"AO"}}}));
        f.tick();
        expect(f.result(f.serial).at("ok")==true && f.port.latest.output==SampleReceipt::acknowledged &&
               f.hw.drives.back()==0 && f.engine.status().at("output_owners").at(0)=="locked",
               "manual zero did not reach the bus and revoke ownership");
        f.tick(2);
        f.hw.replies={1,1,1,3}; f.tick(3);
        expect(f.engine.status().at("connection")=="FAULT" && f.port.latest.output==SampleReceipt::unknown &&
               (f.port.latest.flags&sample_safety_attempted) && f.port.latest.safety==SampleReceipt::acknowledged &&
               f.port.last_ao.safety_target==0 &&
               std::all_of(f.hw.drives.begin()+start,f.hw.drives.end(),[](double v){return v==0;}),
               global ? "bus fallback defeated acknowledged global zero" : "bus fallback defeated acknowledged channel lock");
    }
}

void test_interlock_receipts_and_reconnect() {
    Fixture f; f.open(); f.arm();
    f.send(f.make("set_output",{{"channel_id","AO"},{"voltage",1}})); f.tick();
    const auto before=f.hw.drives.size();
    std::vector<uint8_t> masks;
    f.hw.on_interlocks=[&](const std::vector<uint8_t>& mask) {
        masks.push_back(mask.at(0));
        return masks.size()!=1; // Simulate another channel awaiting the next PDO.
    };
    f.send(f.make("lock_channel",{{"channel_ids",{"AO"}}}));
    expect(masks.empty() && f.hw.drives.back()==1,"hardware lock preceded the first zero PDO");
    const auto responses=f.port.results.size();
    f.tick();
    expect(masks==std::vector<uint8_t>{1} && f.hw.drives.size()==before+1 && f.hw.drives.back()==0 &&
           f.port.latest.output==SampleReceipt::acknowledged && f.port.results.size()==responses &&
           f.engine.status().at("zero_interlock_pending")==true && f.engine.status().at("ready")==false,
           "a PDO ACK completed the command before all substitute values were verified");
    f.tick();
    expect(masks==std::vector<uint8_t>{1,1} && f.result(f.serial).at("ok")==true &&
           f.engine.status().at("zero_interlock_pending")==false,"verified channel lock never completed");
    f.send(f.make("link_fault")); f.tick(2010);
    expect(f.hw.opens==2 && masks==std::vector<uint8_t>{1,1,1} && f.engine.status().at("ready")==true,
           "automatic reconnect dropped or repeatedly programmed the saved lock");
    f.arm();
    expect(masks==std::vector<uint8_t>{1,1,1,0},"confirmed reauthorization did not restore the hardware policy");

    masks.clear();
    f.send(f.make("zero")); f.hw.replies={1,3}; f.tick();
    expect(masks.empty() && f.result(f.serial).at("outcome")=="unknown",
           "failed zero PDO allowed a substitute write or confirmed the command");
    f.tick(2);
    expect(masks==std::vector<uint8_t>{1,1} && f.result(f.serial).at("outcome")=="unknown",
           "a later successful lock replaced the original unknown receipt");
}

void test_wkc_loss_during_interlock_reauthorization() {
    for (bool tcp : {false,true}) for (bool link_failure : {true,false}) {
        Fixture f; f.open();
        f.send(f.make("zero")); f.engine.step();
        expect(f.result(f.serial).at("ok")==true,"initial manual zero was not acknowledged");
        ++f.port.generation;
        if (tcp) {
            f.send(f.make("bridge_setup",{{"cards",json::array({json{{"id","card"},{"outputs",{0}}}})}})); f.tick();
            expect(f.result(f.serial).at("ok")==true,"card registration failed");
        }
        std::vector<uint8_t> masks;
        f.hw.on_interlocks=[&](const std::vector<uint8_t>& mask) {
            masks.push_back(mask.at(0));
            return masks.size()>1;
        };
        f.send(tcp ? f.make("bridge_authorize",{{"card","card"}}) : f.make("arm",{{"channel_ids",{"AO"}}}));
        const auto grant=f.serial;
        f.tick();
        const auto waiting=f.engine.status();
        expect(masks==std::vector<uint8_t>{0} && waiting.at("zero_interlock_pending")==true &&
               f.port.latest.output==SampleReceipt::acknowledged && f.hw.drives.back()==0,
               "test did not reach a partially restored substitute after the zero PDO");
        expect(waiting.at("output_owners").at(0)=="locked" && waiting.at("manual_zero_channels")==json::array({"AO"}),
               "authorization became visible before all hardware substitutes were verified");
        if (link_failure) {
            f.hw.replies={1,1,1,3}; f.tick(3);
            expect(f.engine.status().at("connection")=="FAULT" && f.hw.drives.back()==0 &&
                   f.port.latest.safety==SampleReceipt::acknowledged && f.port.last_ao.safety_target==0,
                   "link failure applied a nonzero policy before reauthorization completed");
            expect(masks.back()==1 && !f.engine.status().at("zero_interlock_pending").get<bool>(),
                   "fault left partially restored, nonzero hardware substitutes in place");
        } else {
            f.hw.replies={1,3}; f.tick(1010);
            expect(f.engine.status().at("ready")==true && masks.back()==1,
                   "recovery did not reapply the hardware lock after an interrupted grant");
            f.send(tcp ? f.make("bridge_claim",{{"card","card"},{"token","late"}})
                       : f.make("set_output",{{"channel_id","AO"},{"voltage",1.25}}));
            f.tick();
            expect(f.result(f.serial).at("ok")==false && f.hw.drives.back()==0,
                   "recovery activated a grant whose final PDO was never acknowledged");
        }
        expect(f.result(grant).at("ok")==false && f.engine.status().at("output_owners").at(0)=="locked" &&
               f.engine.status().at("manual_zero_channels")==json::array({"AO"}),
               "failed reauthorization removed the previous manual lock");
    }
}

void test_interlock_readback_failure_revokes_grant() {
    Fixture f; f.open();
    f.send(f.make("zero")); f.engine.step(); // The protective PDO is due immediately.
    expect(f.result(f.serial).at("ok")==true && f.engine.status().at("ready")==true,"zero lock precondition failed");
    ++f.port.generation;
    f.hw.on_interlocks=[](const std::vector<uint8_t>&) -> bool { throw std::runtime_error("substitute mismatch"); };
    f.send(f.make("arm",{{"channel_ids",{"AO"}}})); f.tick();
    const auto status=f.engine.status();
    expect(f.port.latest.output==SampleReceipt::acknowledged && f.result(f.serial).at("outcome")=="unknown" &&
           status.at("connection")=="FAULT" && status.at("recovery_intent")=="zero_interlock_failure" &&
           status.at("desired_connected")==false && status.at("output_owners").at(0)=="locked" &&
           status.at("manual_zero_channels")==json::array({"AO"}) && f.hw.drives.back()==0 &&
           f.hw.closes==std::vector<bool>{true},"failed substitute readback granted control or skipped zero cleanup");
}

void test_ledger_and_priority() {
    Fixture f; f.open(); f.arm();
    auto set=f.make("set_output",{{"channel_id","AO"},{"voltage",2}});
    f.send(set); f.send(set);
    expect(f.port.results.back().payload.at("state")=="started","duplicate in-flight command");
    auto conflict=set; conflict.payload["args"]["voltage"]=3; f.send(conflict);
    expect(f.result(f.serial).at("error")=="id_conflict","changed duplicate accepted");
    f.port.result_full=true; f.tick(); f.port.result_full=false;
    auto query=set.payload; for(auto field:{"args","action","deadline_ns","write_generation"}) query.erase(field);
    f.send({FrameKind::query,query});
    expect(f.result(f.serial).at("ok")==true && f.engine.status().at("lost_results")==1,"QUERY after full result queue");
    auto stale=f.make("set_output",{{"channel_id","AO"},{"voltage",3}});
    f.port.generation++; f.port.urgent++;
    f.send(stale);
    expect(f.result(f.serial).at("error")=="stale_generation" && f.port.urgent_ack==1 &&
           f.hw.drives.back()==0,"priority zero before old write");
    auto expired=f.make("zero"); expired.payload["deadline_ns"]=f.port.now; f.send(expired);
    expect(f.result(f.serial).at("error")=="deadline_expired","protective deadline");
    auto q=f.make("zero"); q.payload["connection_epoch"]="run"; q.payload["write_generation"]=1; f.send(q); f.tick();
    expect(f.result(f.serial).at("ok")==true,"protective old epoch rejected");
    auto missing=f.make("web_presence",{{"present",true}}); f.send(missing);
    for(unsigned i=0;i<260;++i) f.send(f.make("web_presence",{{"present",true}}));
    f.send(missing);
    expect(f.result(missing.payload.at("command_id")).at("error")=="expired_id","evicted ID replay");
}

void test_lease_counter_and_exit() {
    Fixture f; f.open();
    f.send(f.make("counter_preset",{{"channel_id","CNT"},{"value",123}})); auto id=f.serial;
    f.tick(2); expect(f.hw.counter_pending && f.hw.counter_cycles==2,"premature preset receipt");
    f.tick(); expect(f.result(id).at("result").at("counter").at("actual")==123,"counter held through release ack");
    f.send(f.make("counter_clear",{{"channel_id","CNT"}})); id=f.serial;
    f.port.now+=2100*ms;
    expect(f.engine.step()==0 && f.hw.closes.back() && !f.hw.counter_pending,"lease loss while outputs all locked");
    expect(f.result(id).at("outcome")=="unknown" && f.engine.shutdown_record().at("reason")=="service_lease_lost",
           "cleanup evidence");
    f.port.heartbeat=f.port.now; f.tick(3); expect(f.hw.opens==1,"orphan reconnected");
    Fixture parent; parent.open(); parent.hw.close_ack=false; parent.port.alive=false;
    expect(parent.engine.step()==0 && parent.engine.shutdown_record().at("protection").at("state")=="unknown" &&
           parent.engine.shutdown_record().at("reason")=="parent_exit","parent exit faked a zero receipt");
}

void test_review_and_maintenance() {
    Fixture f; auto cfg=configuration(); cfg["topology"]["confirmed"]=false;
    f.send(f.make("configure",{{"config",cfg}}));
    f.send(f.make("scan",{{"interface","adapter"}}));
    expect(f.engine.status().at("connection")=="REVIEW","scan omitted review");
    auto changed=configuration(); changed["topology"]["modules"][0]["serial"]=1234;
    f.send(f.make("confirm_topology",{{"config",changed}})); expect(f.result(f.serial).at("ok")==false,"wrong serial accepted");
    f.send(f.make("confirm_topology",{{"config",configuration()}})); expect(f.result(f.serial).at("ok")==true,"confirm");
    f.send(f.make("connect",{{"interface","adapter"}})); f.tick(1010);
    f.send(f.make("maintenance_read",{{"target","parameter"}}));
    expect(f.result(f.serial).at("ok")==true && f.hw.drives.back()==0,"explicit zero maintenance window");
    auto part=f.make("maintenance_read",{{"target","parameter"},{"path","faults/policies/bus/module:AO1"}});
    f.send(part);
    auto r=f.result(f.serial).at("result").at("readback");
    expect(r.at("status")=="partial" && r.at("part_index")==0 && r.at("part_count")==2 &&
           r.at("values").is_null() && r.at("last_success_ns").is_null(),"incomplete composite published as fresh");
    f.send(f.make("maintenance_read",part.payload.at("args"))); r=f.result(f.serial).at("result").at("readback");
    expect(r.at("status")=="ok" && r.at("part_index")==1 && r.at("values").size()==2 && r.at("signed")==true,
           "composite maintenance fields lost their ordering");
    f.arm(); changed=configuration(); changed["modules"]={{"module",{{"watchdog_ms",270}}}};
    f.send(f.make("runtime_config",{{"config",changed}})); expect(f.result(f.serial).at("ok")==false,"live module change");
    f.send(f.make("set_output",{{"channel_id","AO"},{"voltage",1}})); f.tick();
    expect(f.hw.drives.back()==1,"rejected config corrupted existing owner");
    f.hw.replies={-999,3}; f.tick();
    expect(!(f.port.latest.flags & sample_wkc_present) && f.port.latest.error==SampleError::exchange_error &&
           f.engine.status().at("connection")=="FAULT","exchange exception used prior WKC");
}

void test_scheduler_and_link_intent() {
    Fixture f; f.open();
    auto cfg=configuration(); cfg["hardware"]["period_ms"]=2;
    f.send(f.make("runtime_config",{{"config",cfg}})); f.tick(4);
    auto seq=f.port.latest.cycle_seq, slots=f.port.latest.scheduled_seq;
    f.port.now+=11*ms; f.port.heartbeat=f.port.now; f.engine.step();
    expect(f.port.latest.period_ns==2*ms && f.port.latest.cycle_seq==seq+1 &&
           f.port.latest.scheduled_seq>=slots+5 && f.port.latest.missed_slots>0,"late slots replayed as PDO cycles");
    auto bad_scope=f.make("disconnect"); bad_scope.payload["bus_id"]="other"; f.send(bad_scope);
    expect(f.result(f.serial).at("error")=="scope_mismatch" && f.hw.closes.empty(),"foreign protection crossed buses");
    f.hw.esc_nonop=true; f.tick(200);
    expect(f.engine.status().at("connection")=="FAULT" && f.engine.status().at("desired_connected")==true,
           "actual AL state did not fault the link");
    f.send(f.make("disconnect")); expect(f.result(f.serial).at("ok")==true,"manual disconnect from fault");
    auto attempt=f.hw.opens; f.tick(1600);
    expect(f.hw.opens==attempt && f.engine.status().at("reconnect_at_ns")==0,"manual disconnect failed to cancel retry");
    Fixture startup; startup.port.hello=false; startup.port.now+=10'001*ms;
    expect(startup.engine.step()==0 && startup.engine.shutdown_record().at("reason")=="handshake_timeout",
           "handshake grace failed");
}

void test_epoch_barrier_and_watchdog_gap() {
    Fixture f;
    f.port.delay_rotated_hello=true;
    f.send(f.make("configure",{{"config",configuration()}}));
    auto connect=f.make("connect",{{"interface","adapter"}}); f.send(connect); f.tick(200);
    expect(f.hw.configurations==0 && f.hw.drives.empty() && f.engine.status().at("connection")=="CONNECTING",
           "PDO or configuration before new ring handshake");
    f.port.hello=true; f.tick(1010);
    expect(f.result(connect.payload.at("command_id")).at("ok")==true && f.hw.configurations==1,"handshake did not resume OP");
    f.arm(); f.send(f.make("set_output",{{"channel_id","AO"},{"voltage",0.0006}})); f.tick();
    expect(f.engine.status().at("zero")=="有非零目标","small nonzero target reported as zero");
    auto mark=f.hw.drives.size(); f.port.now+=1200*ms; f.port.heartbeat=f.port.now; f.engine.step();
    expect(f.hw.drives.size()>mark && std::all_of(f.hw.drives.begin()+mark,f.hw.drives.end(),[](double v){return v==0;}) &&
           f.engine.status().at("connection")=="FAULT" && f.engine.status().at("ready")==false,
           "old drive sent after a stall exceeding the shortest watchdog");
    Fixture delay; delay.port.delay_rotated_hello=true;
    delay.send(delay.make("configure",{{"config",configuration()}}));
    auto c=delay.make("connect",{{"interface","adapter"}}); c.payload["deadline_ns"]=delay.port.now+20'000*ms; delay.send(c);
    delay.port.now+=10'001*ms; delay.port.heartbeat=delay.port.now;
    expect(delay.engine.step()==0 && !delay.hw.closes.empty() && delay.hw.configurations==0 &&
           delay.engine.shutdown_record().at("reason")=="epoch_handshake_timeout","orphaned PREOP during ring handshake");
}

void test_retired_protection_lookup() {
    Fixture f; f.open();
    auto original=f.port.scope.connection_epoch;
    for(int i=0;i<5;++i) {
        f.send(f.make("disconnect")); f.send(f.make("connect",{{"interface","adapter"}}));
        f.tick();
    }
    auto zero=f.make("zero"); zero.payload["connection_epoch"]=original;
    f.port.result_full=true; f.send(zero); f.tick(); f.port.result_full=false;
    auto q=zero.payload; for(auto k:{"write_generation","deadline_ns","action","args"}) q.erase(k);
    f.send({FrameKind::query,q});
    expect(f.result(f.serial).at("ok")==true,"retired protection unavailable after lost notification");
    q["connection_epoch"]="another-retired-epoch"; f.send({FrameKind::query,q});
    expect(f.result(f.serial).at("error")=="expired_id","retired query leaked another epoch's result");
}

void test_configure_disables_scheduled_reconnect() {
    Fixture f; f.open();
    f.send(f.make("link_fault"));
    const auto retry=f.engine.status().at("reconnect_at_ns").get<uint64_t>();
    expect(retry>f.port.now && f.hw.opens==1,"link fault did not schedule a retry");
    const auto epoch=f.port.scope.connection_epoch;
    auto cfg=configuration(); cfg["faults"]["auto_reconnect"]=false;
    f.send(f.make("configure",{{"config",cfg}}));
    expect(f.result(f.serial).at("ok")==true,"offline configure during retry backoff failed");
    f.port.now=retry; f.port.heartbeat=retry; f.engine.step(); f.tick();
    expect(f.hw.opens==1 && f.port.scope.connection_epoch==epoch && f.engine.status().at("reconnect_at_ns")==0,
           "disabling auto reconnect did not cancel the outstanding retry");
}

void test_retry_preserves_unacknowledged_epoch() {
    Fixture f; f.open();
    f.hw.replies={1,1,1,3}; f.tick(3);
    f.port.delay_rotated_hello=true; f.hw.scan_fails=true;
    f.tick(1001);
    expect(f.hw.opens==2 && !f.port.hello,"expected failed reconnect awaiting its HELLO");
    auto epoch=f.port.scope.connection_epoch;
    f.tick(9500);
    expect(f.hw.opens==2 && f.port.scope.connection_epoch==epoch,"automatic retries replaced an unacknowledged ring");
    f.tick(510);
    expect(f.engine.shutdown_record().at("reason")=="epoch_handshake_timeout","failed scan bypassed ring handshake timeout");
}

void test_priority_controls_and_maintenance_failure() {
    Fixture f; f.open();
    auto stale_arm=f.make("arm",{{"channel_ids",{"AO"}}});
    ++f.port.urgent; f.send(stale_arm);
    expect(f.result(f.serial).at("ok")==false && f.engine.status().at("armed")==false,
           "queued same-generation authorization defeated emergency zero");
    ++f.port.generation; f.arm();
    f.send(f.make("lock_channel",{{"channel_ids",{"AO"}}})); f.tick();
    f.send(f.make("bridge_setup",{{"cards",json::array({json{{"id","card"},{"outputs",{0}}}})}})); f.tick();
    f.send(f.make("bridge_authorize",{{"card","card"}})); f.tick();
    f.send(f.make("bridge_claim",{{"card","card"},{"token","t"}})); f.tick();
    f.send(f.make("bridge_output",{{"card","card"},{"token","t"},
        {"changes",json::array({json{{"index",0},{"voltage",1}}})}})); f.tick();
    expect(f.hw.drives.back()==1,"bridge write not sent");
    f.send(f.make("counter_preset",{{"channel_id","CNT"},{"value",123}})); auto counter=f.serial;
    f.send(f.make("bridge_release",{{"card","card"},{"token","t"},{"safe",true}})); auto release=f.serial;
    f.tick(); expect(f.hw.drives.back()==0 && f.result(release).at("ok")==true && f.hw.counter_pending,
                     "TCP loss was queued behind or cancelled an independent counter");
    f.tick(2); expect(f.result(counter).at("ok")==true,"independent counter did not finish");
    auto cfg=configuration(); cfg["faults"]["policies"]["tcp"]["AO"]={{"action","value"},{"voltage",-0.5}};
    f.send(f.make("runtime_config",{{"config",cfg}}));
    f.send(f.make("bridge_authorize",{{"card","card"}})); f.tick();
    f.send(f.make("bridge_claim",{{"card","card"},{"token","t2"}})); f.tick();
    f.send(f.make("bridge_release",{{"card","card"},{"token","t2"},{"safe",false}})); release=f.serial;
    f.send(f.make("bridge_stop")); auto stop=f.serial; f.tick();
    expect(f.result(release).at("ok")==false && f.result(release).at("result").at("policy_confirmed")==false &&
           f.result(stop).at("ok")==true && f.hw.drives.back()==0,
           "subsequent stop credited a never-sent TCP failure target");
    auto mark=f.hw.drives.size();
    f.hw.replies={3,-1,3};
    f.send(f.make("maintenance_read",{{"target","parameter"}}));
    expect(f.result(f.serial).at("ok")==false && f.engine.status().at("connection")=="FAULT" &&
           f.hw.drives.size()==mark+3 && std::all_of(f.hw.drives.begin()+mark,f.hw.drives.end(),[](double v){return v==0;}),
           "maintenance loss reactivated a nonzero bus failure policy");
}

void test_web_protection_replaces_a_pending_target() {
    Fixture f; f.open();
    auto cfg=configuration();
    cfg["faults"]["web_wait_ms"]=1;
    cfg["faults"]["policies"]["web"]["AO"]={{"action","zero"},{"voltage",0}};
    f.send(f.make("runtime_config",{{"config",cfg}})); f.arm();
    f.send(f.make("web_presence",{{"present",false}}));
    f.send(f.make("set_output",{{"channel_id","AO"},{"voltage",1}})); auto id=f.serial; f.tick();
    expect(f.result(id).at("ok")==false && f.result(id).at("outcome")=="rejected" &&
           f.hw.drives.back()==0 && f.port.latest.safety==SampleReceipt::acknowledged &&
           f.engine.status().at("safety_receipt").at("kind")=="web_policy","WKC was credited to a superseded web command");
}

void test_partial_exchange_evidence() {
    Fixture f; f.open(); f.hw.replies={-998,3}; f.tick();
    expect(f.port.latest.send_ns && !f.port.latest.receive_ns && !(f.port.latest.flags&sample_wkc_present) &&
           f.port.latest.safety_wkc==3 && f.port.latest.output==SampleReceipt::unknown,
           "failed receive inherited an old WKC or lost this attempt's send");
    Fixture decode; decode.open(); decode.hw.replies={-997,-998}; decode.tick();
    expect(decode.port.latest.wkc==3 && decode.port.latest.flags&sample_wkc_present &&
           decode.port.latest.error==SampleError::exchange_error && decode.port.latest.output==SampleReceipt::acknowledged &&
           decode.port.latest.safety_send_ns && !decode.port.latest.safety_receive_ns &&
           !(decode.port.latest.flags&sample_safety_wkc_present) && decode.port.latest.safety==SampleReceipt::unknown,
           "input parse failure changed observed ordinary or safety PDO evidence");
}

struct WaitModel {
    uint64_t now=ms, wake=ms, advance=25'000, interrupt_at=UINT64_MAX, priority_cost=0;
    int64_t due=0;
    unsigned waits=0, polls=0, pauses=0;
    bool arm_ok=true, wait_ok_result=true;
    TraceStep row{};
    void run(uint64_t target, uint32_t tail_us, bool tracing=true) {
        wait_for_pdo_ns(target,tail_us,tracing ? &row : nullptr,[&]{return now;},
            [&](int64_t relative){due=relative; return arm_ok;},
            [&]{++waits; now=wake; return wait_ok_result;},
            [&](uint64_t t){++polls; now+=priority_cost; return t>=interrupt_at;},
            [&]{expect(++pauses<100,"unbounded spin in virtual time"); now+=advance;});
    }
};

void test_hybrid_wait() {
    expect(parse_spin_tail_us(L"0")==0 && parse_spin_tail_us(L"400")==400 && parse_spin_tail_us(L"900")==900,
           "valid CLI spin tail rejected");
    for (auto invalid : {L"",L"-1",L"+4",L"1.5",L" 4",L"901",L"42949672960"}) {
        bool rejected=false;
        try { parse_spin_tail_us(invalid); } catch (const std::invalid_argument&) { rejected=true; }
        expect(rejected,"invalid CLI spin tail accepted");
    }
    const uint64_t target=2*ms;
    WaitModel off; off.wake=target+100; off.run(target,0);
    expect(off.due==-10'000 && off.waits==1 && off.polls==0 && off.pauses==0 &&
           off.row.wait_return_ns==off.wake && !(off.row.phases&hybrid_wait),"zero changed the original timer wait");
    WaitModel largest; largest.now=0; largest.wake=UINT64_MAX; largest.run(UINT64_MAX,0);
    expect(largest.due==-184'467'440'737'095'517LL,"largest timer interval wrapped during rounding");
    WaitModel exact; exact.now=0; exact.wake=UINT64_MAX-15; exact.run(exact.wake,0);
    expect(exact.due==-184'467'440'737'095'516LL,"exact 100 ns multiple received an extra timer tick");
    WaitModel early; early.wake=target-200'000; early.run(target,400);
    expect(early.due==-6'000 && early.waits==1 && early.pauses==8 && early.now==target &&
           early.row.wait_return_ns==early.wake && (early.row.phases&early_timer) &&
           (early.row.phases&spin_completed) && !(early.row.phases&spin_only),"early timer and subsequent spin were conflated");
    WaitModel direct; direct.now=target-400'000; direct.run(target,400);
    expect(direct.waits==0 && direct.pauses==16 && !direct.row.wait_return_ns && (direct.row.phases&spin_only) &&
           (direct.row.phases&spin_entered) && (direct.row.phases&spin_completed) &&
           !(direct.row.phases&(wait_bypassed|wait_returned|early_timer)),"direct spin recorded a fictitious kernel wait");
    WaitModel late; late.wake=target+1234; late.run(target,400);
    expect(late.pauses==0 && late.row.wait_return_ns==late.wake && !(late.row.phases&spin_entered),
           "an overdue wake intentionally spun");
    WaitModel past; past.now=target; past.run(target,400);
    expect(past.row.phases==(wait_checked|hybrid_wait|wait_bypassed) && !past.waits && !past.pauses,
           "past target armed a timer or spun");
    WaitModel crossed; crossed.now=target-100; crossed.priority_cost=200; crossed.run(target,400);
    expect(crossed.now>target && crossed.polls==1 && !crossed.waits && !crossed.pauses &&
           crossed.row.phases==(wait_checked|hybrid_wait|wait_bypassed),
           "deadline crossed during the priority check did not record a bypass");
    WaitModel too_early; too_early.wake=target-400'001; too_early.run(target,400);
    expect(too_early.waits==1 && !too_early.pauses && (too_early.row.phases&timer_before_tail) &&
           !(too_early.row.phases&spin_entered),"unexpectedly early timer wake exceeded the spin budget");
    WaitModel before; before.interrupt_at=before.now; before.run(target,400);
    expect(!before.waits && !before.pauses && (before.row.phases&wait_priority_abort),"urgent work slept before the timer");
    WaitModel pending; pending.wake=target-200'000; pending.interrupt_at=pending.wake; pending.run(target,400);
    expect(pending.waits==1 && !pending.pauses && (pending.row.phases&wait_priority_abort),"pending priority work entered spin");
    WaitModel preempted; preempted.now=target-100'000; preempted.advance=3*ms; preempted.run(target,400,false);
    expect(preempted.pauses==1 && preempted.now>target && preempted.polls==2,"overslept spin repeated an expired slot");
    for (bool fail_arm : {false,true}) {
        WaitModel failed; failed.arm_ok=!fail_arm; failed.wait_ok_result=false;
        bool threw=false;
        try { failed.run(target,400); } catch (const std::runtime_error&) { threw=true; }
        expect(threw && !failed.pauses && !(failed.row.phases&spin_entered) &&
               bool(failed.row.phases&wait_returned)==!fail_arm,"timer failure continued into a spin");
    }
}

void test_hybrid_wait_owner_boundaries() {
    Fixture idle;
    expect(!idle.engine.is_pdo_deadline(idle.engine.step()),"offline health poll used hybrid wait");
    idle.port.delay_rotated_hello=true;
    idle.send(idle.make("configure",{{"config",configuration()}}));
    idle.send(idle.make("connect",{{"interface","adapter"}}));
    expect(!idle.engine.is_pdo_deadline(idle.engine.step()),"pending handshake used hybrid wait");

    Fixture slower;
    auto config=configuration(); config["hardware"]["period_ms"]=5; slower.open(config);
    auto next=slower.engine.step();
    unsigned polls=0, pdos=0;
    for (int i=0;i<6;++i) {
        const auto seq=slower.port.latest.cycle_seq;
        const bool due=slower.engine.is_pdo_deadline(next);
        slower.port.now=slower.port.heartbeat=next;
        auto wake=slower.engine.step();
        expect(due==(slower.port.latest.cycle_seq==seq+1),"health-only poll selected a PDO spin");
        if (due) ++pdos; else ++polls;
        next=wake;
    }
    expect(pdos && polls,"model did not exercise both health polls and PDO targets");

    for (auto interrupt : {"zero","stop","parent","lease"}) {
        Fixture f; f.open(); f.arm();
        f.send(f.make("set_output",{{"channel_id","AO"},{"voltage",1}})); f.tick();
        expect(f.hw.drives.back()==1,"priority test did not start from a nonzero output");
        const auto target=f.engine.step(); const auto seq=f.port.latest.cycle_seq;
        expect(f.engine.is_pdo_deadline(target),"1 ms PDO deadline missing");
        f.port.now=target-250'000;
        unsigned pauses=0; TraceStep row{};
        wait_for_pdo_ns(target,400,&row,[&]{return f.port.now;},[](int64_t){return false;},[]{return false;},
            [&](uint64_t now){return f.engine.wait_priority_requested(now);},[&]{
                f.port.now+=5'000; ++pauses;
                if (std::string_view(interrupt)=="zero") f.port.urgent=1;
                else if (std::string_view(interrupt)=="stop") f.port.stop=true;
                else if (std::string_view(interrupt)=="parent") f.port.alive=false;
                else f.port.heartbeat=0;
            });
        expect(pauses==spin_priority_poll_ns/5000 && f.port.now<target && (row.phases&wait_priority_abort) &&
               (row.phases&spin_entered) && !(row.phases&spin_completed) && !f.port.urgent_ack &&
               f.port.latest.cycle_seq==seq,"spin delayed priority work, acknowledged it itself or sent an early PDO");
        const auto wake=f.engine.step();
        if (std::string_view(interrupt)=="zero")
            expect(wake && f.port.urgent_ack==1 && f.hw.drives.back()==0 && f.port.latest.cycle_seq==seq+1,
                   "engine did not perform the preempting zero");
        else expect(!wake && !f.hw.closes.empty() && f.hw.closes.back() && f.engine.shutdown_record().at("zero_acknowledged")==true,
                    "preempting shutdown did not release the bus");
    }
}

void test_trace_phase_boundaries() {
    Fixture f;
    f.send(f.make("configure",{{"config",configuration()}}));
    f.port.commands.push_back(f.make("connect",{{"interface","adapter"}}));
    TraceStep connect{};
    f.engine.step(&connect);
    expect(connect.entry_epoch==TraceEpoch{} && connect.end_epoch!=connect.entry_epoch &&
           !(connect.phases&pdo_attempted),"trace mixed original and rotated epoch");
    TraceStep first{};
    f.port.now+=5*ms; f.port.heartbeat=f.port.now;
    const auto wake=f.engine.step(&first);
    expect(first.entry_epoch==connect.end_epoch && first.pdo_epoch==first.entry_epoch && first.end_epoch==first.entry_epoch &&
           first.cycle_seq==1 && first.entry_skipped==5 && first.planned_ns==first.entry_deadline_ns+5*ms &&
           first.scheduled_seq==6 && first.next_wake_ns==wake && first.tail_next_ns==first.tail_deadline_ns,
           "trace original deadline, skipped slots or PDO identity incorrect");
    const auto& x=first.exchange;
    expect(x.phases==(send_entered|send_returned|receive_entered|receive_returned) && x.send_result==1 && x.wkc==3 &&
           x.send_begin_ns<x.send_end_ns && x.send_end_ns<x.receive_begin_ns && x.receive_begin_ns<x.receive_end_ns &&
           first.decode_end_ns>=x.receive_end_ns && first.offer_end_ns>=first.decode_end_ns &&
           (first.phases&offer_published) && (first.phases&step_returned),"trace combined or reordered pipeline phases");
    uint64_t stamp=first.step_exit_ns;
    int64_t relative=0;
    wait_until_ns(wake,&first,[&]{return ++stamp;},[&](int64_t due){relative=due; return true;},
                  [&]{stamp=wake+200; return true;});
    expect(relative<0 && first.wait_checked_ns<=first.timer_set_begin_ns && first.timer_set_begin_ns<first.timer_set_end_ns &&
           first.timer_set_end_ns<first.wait_return_ns && (first.phases&timer_set_ok) && (first.phases&wait_ok),
           "timer arm and wake were not recorded separately");
    TraceStep bypass{};
    wait_until_ns(7,&bypass,[]{return uint64_t{8};},[](int64_t){return false;},[]{return false;});
    expect(bypass.phases==(wait_checked|wait_bypassed),"past wake target reported a timer call");
    TraceStep wait_failure{};
    try { wait_until_ns(20,&wait_failure,[]{return uint64_t{8};},[](int64_t){return true;},[]{return false;}); }
    catch (const std::runtime_error&) {}
    expect((wait_failure.phases&wait_returned) && !(wait_failure.phases&wait_ok),"unsuccessful wait reported success");
    f.port.reject_sample=true;
    f.port.now=wake+ms;
    TraceStep full{};
    f.engine.step(&full);
    expect((full.phases&offer_returned) && !(full.phases&offer_published),"full ring reported a release");
    f.port.reject_sample=false; f.port.throw_on_offer=true;
    f.port.now+=2*ms;
    TraceStep failed_step{};
    try { f.engine.step(&failed_step); } catch (const std::runtime_error&) {}
    expect((failed_step.phases&step_threw) && (failed_step.phases&step_finished) &&
           !(failed_step.phases&step_returned) && !(failed_step.phases&offer_returned),"step failure lost partial trace");
    f.port.throw_on_offer=false; f.engine.shutdown("engine_error");

    Fixture bad; bad.open(); bad.port.now+=ms; bad.hw.replies={-998,3};
    TraceStep lost{}; soem_pdo_trace_t raw{};
    bad.engine.step(&lost,&raw);
    expect((lost.phases&ordinary_exchange_error) && (lost.exchange.phases&receive_entered) &&
           !(lost.exchange.phases&receive_returned) && lost.exchange.wkc==0 && bad.port.latest.safety_wkc==3 &&
           raw.flags==SOEM_PDO_TRACE_ACTIVE && raw.tx_count==1 && raw.tx_result[0]==-1,
           "later protective transfer overwrote a failed ordinary exchange");
}

void test_trace_file_and_limits() {
    namespace fs=std::filesystem;
    auto folder=fs::temp_directory_path()/(L"EtherCAT 时序 "+std::to_wstring(monotonic_ns()));
    expect(fs::create_directory(folder),"test trace directory already exists");
    auto path=folder/L"模型 trace.ecvt", race=folder/L"existing result.ecvt", v2=folder/L"句柄 trace.ecvt";
    struct Clean {
        fs::path path,race,v2,folder;
        ~Clean(){ std::error_code ec; fs::remove(path,ec); fs::remove(race,ec); fs::remove(v2,ec); fs::remove(folder,ec); }
    } clean{path,race,v2,folder};
    const Scope scope{"运行","总线","首次连接"};
    Fixture off; off.open(); off.engine.shutdown("requested");
    expect(!fs::exists(path),"disabled trace wrote a file");
    for(auto invalid_capacity : {size_t{0},TimingTrace::max_capacity+1}) {
        bool rejected=false;
        try { TimingTrace invalid(path,invalid_capacity,scope); } catch (const std::invalid_argument&) { rejected=true; }
        expect(rejected,"invalid trace capacity accepted");
    }
    TimingTrace trace(path,2,scope);
    auto legacy=trace.begin_step(); expect(!legacy.soem,"legacy trace exposed a raw SOEM record");
    legacy.step->phases=step_entered|step_threw|step_finished;
    expect(trace.begin_step().step->step_id==2 && !trace.begin_step().step && !trace.begin_step().step,"trace overran its fixed rows");
    expect(!fs::exists(path),"trace wrote before explicit terminal export");
    json shutdown;
    bool device_destroyed=false;
    {
        Fixture failure; failure.open();
        failure.hw.device_destroyed=&device_destroyed;
        failure.hw.interrupt_close=true;
        failure.port.alive=false;
        bool interrupted=false;
        try { failure.engine.step(); } catch (const FakeBus::InterruptedClose&) { interrupted=true; }
        expect(interrupted && !failure.hw.closes.empty() && failure.hw.closes.back(),
               "model did not interrupt a protective close");
        failure.engine.shutdown("engine_error"); // The original parent-exit shutdown already started.
        shutdown=failure.engine.shutdown_record();
        expect(!device_destroyed && !fs::exists(path),"trace was exported before device destruction");
    }
    expect(device_destroyed && !fs::exists(path),"device still owned when terminal export started");
    trace.write(false,shutdown,1,400);
    std::ifstream input(path,std::ios::binary);
    TraceHeader header{}; input.read(reinterpret_cast<char*>(&header),sizeof(header));
    expect(!std::memcmp(header.magic,"ECVT",4) && header.version==1 && header.header_bytes==48 && header.row_bytes==320 &&
           header.rows==2 && header.capacity==2 && header.dropped_steps==2 && header.first_dropped_step==3,
           "trace file header misreported limits");
    std::string text(header.metadata_bytes,'\0'); input.read(text.data(),text.size()); auto metadata=json::parse(text);
    std::array<TraceStep,2> rows{}; input.read(reinterpret_cast<char*>(rows.data()),sizeof(rows));
    char footer[4]; input.read(footer,4);
    expect(input.good() && !std::memcmp(footer,"DONE",4) && input.peek()==std::char_traits<char>::eof() &&
           rows[0].step_id==1 && (rows[0].phases&step_threw) && rows[1].step_id==2 &&
           metadata.at("initial_epoch")=="首次连接" && metadata.at("shutdown").at("reason")=="parent_exit" &&
           metadata.at("shutdown").at("event")=="native_cleanup_incomplete" &&
           metadata.at("shutdown").at("was_online")==true && metadata.at("shutdown").at("zero_requested")==true &&
           metadata.at("shutdown").at("zero_acknowledged").is_null() && metadata.at("shutdown").at("protection").is_null() &&
           metadata.at("shutdown").at("control_event_queued")==false &&
           !metadata.contains("soem_trace") && metadata.at("fields").size()==34 && metadata.at("spin_tail_us")==400 &&
           metadata.at("spin_priority_poll_ns")==spin_priority_poll_ns &&
           metadata.at("phase_bits").at(18)=="hybrid_wait" && metadata.at("phase_bits").at(24)=="timer_before_tail",
           "incomplete or ambiguous trace export");
    input.close();
    bool rejected=false; try { TimingTrace duplicate(path,1,scope); } catch (const std::invalid_argument&) { rejected=true; }
    expect(rejected,"existing trace accepted at startup");
    TimingTrace competing(race,1,scope);
    {std::ofstream other(race,std::ios::binary); other<<"previous";}
    rejected=false; try { competing.write(false,obj,0); } catch(const std::system_error&) { rejected=true; }
    std::ifstream old(race,std::ios::binary); std::string content; old>>content;
    expect(rejected && content=="previous","trace export overwrote a newly created file");

    expect(parse_soem_trace(L"1",true) && !parse_soem_trace(L"0",false),"SOEM trace CLI rejected valid flags");
    for (auto value : {L"1",L"",L"2",L"-1",L"01"}) {
        rejected=false;
        try { parse_soem_trace(value,std::wstring_view(value)!=L"1"); } catch(const std::invalid_argument&) { rejected=true; }
        expect(rejected,"SOEM trace enabled without a timing file or accepted a malformed flag");
    }
    TimingTrace enhanced(v2,2,scope,true);
    auto idle=enhanced.begin_step(), observed=enhanced.begin_step(), dropped=enhanced.begin_step();
    expect(idle.soem && observed.soem && !idle.soem->flags && !observed.soem->tx_count &&
           !dropped.step && !dropped.soem,"SOEM records were not fresh, bounded and paired with individual steps");
    observed.step->cycle_seq=11; observed.step->exchange.send_result=1;
    observed.soem->flags=SOEM_PDO_TRACE_ACTIVE|SOEM_PDO_TRACE_TX_OVERFLOW;
    observed.soem->tx_count=17; observed.soem->tx_result[15]=-1; observed.soem->tx_index[15]=4;
    enhanced.write(true,shutdown,0);
    std::ifstream input2(v2,std::ios::binary); TraceHeader h2{};
    input2.read(reinterpret_cast<char*>(&h2),sizeof(h2));
    expect(h2.version==2 && h2.row_bytes==480 && h2.header_bytes==48 && h2.rows==2 &&
           h2.dropped_steps==1 && h2.first_dropped_step==3,"raw SOEM trace did not identify its version/stride or loss");
    std::string text2(h2.metadata_bytes,'\0'); input2.read(text2.data(),text2.size());
    const auto meta=json::parse(text2);
    std::array<SoemTraceStep,2> stored{}; input2.read(reinterpret_cast<char*>(stored.data()),sizeof(stored));
    input2.read(footer,sizeof(footer));
    expect(input2.good() && !std::memcmp(footer,"DONE",4) && input2.peek()==std::char_traits<char>::eof() &&
           meta.at("row_struct")=="<32s32s32s21QII4QiiII4Q10IiHH16i16B" && meta.at("soem_trace").at("qpc_frequency_hz")>0 &&
           meta.at("fields").at(34)=="soem_last_match_qpc" && meta.at("fields").back()=="soem_tx_index_15" &&
           stored[0].step.step_id==1 && !stored[0].soem.flags && stored[1].step.cycle_seq==11 &&
           stored[1].step.exchange.send_result==1 && stored[1].soem.flags==(SOEM_PDO_TRACE_ACTIVE|SOEM_PDO_TRACE_TX_OVERFLOW) &&
           stored[1].soem.tx_count==17 && stored[1].soem.tx_result[15]==-1 && stored[1].soem.tx_index[15]==4,
           "ECVT v2 lost layout, raw submission evidence or distinction between inactive and overflowed records");
}

void test_setup_access_evidence() {
    Fixture f;
    f.send(f.make("configure",{{"config",configuration()}}));
    f.hw.scan_errors= json::array({esc_error("discovery",0x0110,2,-1,f.port.now)});
    f.hw.scan_fails=true;
    f.port.on_event=[&](const Frame& event) {
        if (event.payload.at("details").contains("access_errors"))
            expect(!f.hw.closes.empty() && f.hw.closes.back(),"setup diagnostic was published before protected close");
    };
    auto scan=f.make("scan",{{"interface","adapter"}});
    f.port.result_full=true;
    f.send(scan);
    f.port.result_full=false;
    auto query=scan.payload;
    for(auto field:{"args","action","deadline_ns","write_generation"}) query.erase(field);
    f.send({FrameKind::query,query});
    auto response=f.result(f.serial);
    const auto& report=response.at("setup_evidence");
    expect(response.at("ok")==false && report.at("setup_operation")=="scan" &&
           report.at("access_errors")==f.hw.scan_errors &&
           report.at("connection_epoch")==f.port.scope.connection_epoch &&
           query.at("connection_epoch")!=report.at("connection_epoch"),
           "failed scan lost register evidence in the queryable ledger or attributed it to the old epoch");
    f.port.on_event={};
    f.hw.scan_fails=false;
    const auto review=f.make("scan",{{"interface","adapter"}});
    f.send(review);
    expect(f.result(f.serial).at("ok")==true &&
           f.result(f.serial).at("result").at("connection")=="REVIEW" &&
           f.result(f.serial).at("setup_evidence").at("access_errors")==f.hw.scan_errors &&
           !f.result(f.serial).at("result").contains("access_errors"),
           "review receipt lost its own access failures or copied them to recurring status");
    f.hw.scan_errors=arr;
    f.send(f.make("scan",{{"interface","adapter"}}));
    expect(f.result(f.serial).at("ok")==true &&
           !f.result(f.serial).contains("setup_evidence"),
           "successful scan inherited rejected scan evidence");

    Fixture direct;
    direct.send(direct.make("configure",{{"config",configuration()}}));
    direct.hw.raw.at(0).at("issues").push_back("model scan failure");
    direct.hw.scan_errors=json::array({esc_error("discovery",0x0012,2,0,direct.port.now)});
    direct.send(direct.make("connect",{{"interface","adapter"}}));
    expect(direct.result(direct.serial).at("result").at("connection")=="REVIEW" &&
           direct.result(direct.serial).at("setup_evidence").at("access_errors")==direct.hw.scan_errors,
           "direct connect handed off to review without the current discovery failure evidence");

    for (bool delayed : {false,true}) {
        Fixture connect;
        connect.send(connect.make("configure",{{"config",configuration()}}));
        connect.hw.configure_fails=true;
        connect.hw.configure_errors=json::array({esc_error("verify_watchdog",0x0420,2,2,connect.port.now)});
        connect.port.delay_rotated_hello=delayed;
        connect.send(connect.make("connect",{{"interface","adapter"}}));
        if (delayed) {
            expect(connect.engine.status().at("connection")=="CONNECTING" && connect.hw.configurations==0,
                   "model did not delay hardware configuration until the epoch handshake");
            connect.port.hello=true;
            connect.tick();
        }
        const auto& denied=connect.result(connect.serial);
        const auto status=connect.engine.status();
        expect(denied.at("ok")==false && denied.at("setup_evidence").at("setup_operation")=="configure" &&
               denied.at("setup_evidence").at("access_errors")==connect.hw.configure_errors &&
               connect.hw.closes.size()==1 && connect.hw.closes.back() &&
               status.at("desired_connected")==true && status.at("reconnect_at_ns").get<uint64_t>()>connect.port.now &&
               status.at("recovery_intent")=="link_fault",
                "hardware configuration failure lost evidence, protection or existing link retry");
    }
}

void test_identity_rejection_does_not_reconnect(bool final_readback) {
    using Failure = IdentityVerificationFailure;
    for (const auto failure : {Failure::unreadable, Failure::changed}) {
        for (const auto delayed : {false,true}) {
            Fixture f;
            f.send(f.make("configure",{{"config",configuration()}}));
            f.hw.identity_failure = failure;
            if (final_readback) {
                const char* why = failure==Failure::unreadable ? "pdo_assignment_unreadable" : "pdo_assignment_changed";
                f.hw.configure_errors.push_back(json{{"operation","ecx_config_map_group"},{"stage","configure_mapping"},
                    {"occurred_ns",f.port.now},{"reason",why},{"failed_position",1},{"failed_direction","output"}});
            }
            if (failure==Failure::unreadable) {
                auto access = esc_error(final_readback ? "configure_readback" : "verify_identity",0x1c12,2,-1,f.port.now);
                access.update(json{{"operation","SDO read"},{"index",0x1c12},{"sub",1},
                                   {"expected_size",2},{"actual_size",nullptr},{"soem_size_out",2},{"soem_errors",arr}});
                f.hw.configure_errors.push_back(std::move(access));
            }
            f.port.delay_rotated_hello=delayed;
            const auto request=f.make("connect",{{"interface","adapter"}});
            f.send(request);
            if (delayed) {
                expect(f.engine.status().at("connection")=="CONNECTING" && f.hw.configurations==0,
                       "model did not wait for the new HELLO before attempting initial verification");
                f.port.hello=true;
                f.tick();
            }
            const auto denied=f.result(f.serial);
            const auto status=f.engine.status();
            const char* intent = failure==Failure::unreadable ? "identity_unverified" : "identity_changed";
            expect(!denied.at("ok").get<bool>() && denied.at("error")=="model identity verification failure" &&
                   status.at("connection")=="FAULT" && status.at("cycle_seq")==0 &&
                   status.at("desired_connected")==false && status.at("reconnect_at_ns")==0 &&
                   status.at("recovery_intent")==intent && f.hw.closes==std::vector<bool>{true} && f.hw.drives.empty(),
                   "identity verification did not leave the bus closed, locked and awaiting operator action");
            if (!f.hw.configure_errors.empty()) {
                const auto& evidence=denied.at("setup_evidence");
                expect(evidence.at("setup_operation")=="configure" && evidence.at("access_errors")==f.hw.configure_errors &&
                       evidence.at("connection_epoch")==f.port.scope.connection_epoch,
                       "identity rejection lost original mapping or SDO evidence or its setup epoch");
            } else {
                expect(!denied.contains("setup_evidence"),"confirmed change fabricated read error evidence");
            }
            auto query=request.payload;
            for (auto field : {"args","action","deadline_ns","write_generation"}) query.erase(field);
            f.send({FrameKind::query,std::move(query)});
            expect(f.result(f.serial)==denied,"identity rejection and evidence were not retained for QUERY");
            f.tick(1100);
            expect(f.hw.opens==1 && f.hw.configurations==1 && f.hw.drives.empty(),
                   "identity rejection silently reopened the interface or reattempted verification");
        }
    }
}

const json& management_event(const Fixture& f, const char* field) {
    for (auto i=f.port.significant.rbegin();i!=f.port.significant.rend();++i)
        if (i->payload.at("name")=="management" && i->payload.at("details").at("field")==field)
            return i->payload;
    throw std::runtime_error("management event missing");
}

const json& attached_fault_event(const Fixture& f) {
    for (auto i=f.port.significant.rbegin();i!=f.port.significant.rend();++i)
        if (i->payload.at("name")=="diagnostic" && i->payload.at("details").contains("attached_fault_evidence"))
            return i->payload;
    throw std::runtime_error("critical attached fault event missing");
}

void approach_next_al_read(Fixture& f) {
    const auto due=management_event(f,"al").at("details").at("time_ns").get<uint64_t>()+100*ms;
    while (f.port.now+ms < due) f.tick();
}

struct LateAl {
    Fixture f;
    unsigned attempts = 0;
    std::function<void(PdoEscRead&)> change;
    LateAl() {
        f.open();
        f.hw.on_attached_read = [this](PdoEscRead& read) {
            if (read.address != 0x0130) return;
            ++attempts;
            read.receive_ns = read.deadline_ns+attempts;
            if (change) change(read);
        };
    }
    void next() {
        const auto start = attempts;
        for (unsigned i=0; i<160 && attempts==start; ++i) f.tick();
        expect(attempts==start+1,"expected scheduled AL read");
    }
    json counts() const { return f.engine.status().at("management_deferred_events"); }
    json latest() const { return f.engine.status().at("management_status").at("state"); }
    const json& event() const { return management_event(f,"al"); }
    void reject_al() {
        f.port.reject_event=[](const Frame& frame) {
            return frame.payload.at("name")=="management" && frame.payload.at("details").at("field")=="al";
        };
    }
};

void test_deferred_management_window_and_transitions() {
    LateAl model;
    model.next();
    const auto first=model.event();
    const auto& raw=first.at("details");
    expect(raw.at("deferred_summary").at(0).at("count")==1 && raw.at("raw_wkc")==1 &&
           raw.at("value").is_null() && raw.at("raw_value").at(0)==8 &&
           first.at("cycle_seq")==model.f.port.latest.cycle_seq,"first late read was hidden or marked valid");
    model.next();
    const auto second_cycle=model.f.port.latest.cycle_seq;
    const auto second_time=model.latest().at("time_ns");
    expect(model.event()==first && second_time>first.at("occurred_ns") && model.counts().at("pending")==1 &&
           !model.latest().contains("deferred_summary"),"suppressed event also suppressed the real latest read");
    for (unsigned i=0; i<520 && model.event()==first; ++i) model.f.tick();
    const auto& interval=model.event();
    const auto& range=interval.at("details").at("deferred_summary").at(0);
    expect(range.at("count")==model.attempts-1 && range.at("count")>=3 &&
           range.at("first_cycle_seq")==second_cycle && range.at("last_cycle_seq")==interval.at("cycle_seq") &&
           range.at("first_occurred_ns")==second_time && range.at("last_occurred_ns")==interval.at("occurred_ns") &&
           range.at("max_lateness_ns")==model.attempts && range.at("signature_changes")==0 &&
           model.counts().at("reported")==model.attempts && model.counts().at("pending")==0,
           "periodic summary lost actual cycles, counts, times or worst lateness");
    model.next();
    const auto before_error=model.f.port.latest.cycle_seq;
    model.change=[](PdoEscRead& r) { r.status=PdoEscStatus::error; r.wkc=0; };
    model.next();
    const auto& error=model.event().at("details");
    expect(error.at("status")=="error" && error.at("raw_wkc")==0 &&
           error.at("deferred_summary").at(0).at("last_cycle_seq")==before_error &&
           model.event().at("cycle_seq")==model.f.port.latest.cycle_seq && model.counts().at("pending")==0,
           "error transition lost its identity or the earlier interval");
    model.change={}; model.next(); model.next();
    model.change=[](PdoEscRead& r) { r.receive_ns=r.send_ns+10; };
    model.next();
    expect(model.event().at("details").at("status")=="ok" &&
           model.event().at("details").at("deferred_summary").at(0).at("count")==1 &&
           model.event().at("details").at("freshness")=="fresh","recovery hid the preceding deferred interval");
    model.next();
    expect(!model.event().at("details").contains("deferred_summary") &&
           model.event().at("cycle_seq")==model.f.port.latest.cycle_seq,"ordinary successful read was coalesced");
}

void test_deferred_management_refusals_and_boundaries() {
    LateAl model;
    const auto original=model.event();
    model.reject_al();
    int wkc=1; const char* reason="model_no_room";
    model.change=[&](PdoEscRead& r) { r.status=PdoEscStatus::deferred; r.wkc=wkc; r.reason=reason; };
    model.next(); model.next();
    reason="model_changed_reason"; model.next();
    wkc=0; model.next();
    expect(model.event()==original && model.counts().at("observed")==4 && model.counts().at("pending")==4 &&
           model.counts().at("reported")==0 && model.counts().at("coalesced")==1 &&
           model.f.engine.status().at("lost_events")==3,"first result, reason or WKC transition did not try the queue");
    model.f.port.reject_event={};
    wkc=2; model.next();
    const auto& mixed=model.event().at("details").at("deferred_summary").at(0);
    expect(mixed.at("count")==5 && mixed.at("signature_changes")==3 && mixed.at("raw_wkc")==2 &&
           model.counts().at("pending")==0 && model.f.engine.status().at("lost_events")==3,
           "queue recovery lost deferred receipts or erased the original queue refusals");
    model.next();
    ++model.f.port.urgent;
    model.f.tick();
    expect(model.f.port.urgent_ack==model.f.port.urgent && model.f.port.latest.safety==SampleReceipt::acknowledged &&
           model.f.hw.drives.back()==0,"pending ordinary report delayed emergency zero");
    const auto epoch=model.f.port.scope.connection_epoch;
    model.f.send(model.f.make("disconnect")); model.f.send(model.f.make("scan",{{"interface","adapter"}}));
    expect(model.f.port.scope.connection_epoch!=epoch && model.event().at("connection_epoch")==epoch &&
           model.counts().at("reported")==6 && model.counts().at("unreported_at_rotation")==0,
           "scope rotation dropped pending rows or relabeled old cycles with the new epoch");

    LateAl retired;
    const auto old=retired.f.port.scope.connection_epoch;
    retired.reject_al(); retired.next(); retired.next();
    retired.f.send(retired.f.make("disconnect")); retired.f.send(retired.f.make("scan",{{"interface","adapter"}}));
    const auto totals=retired.counts();
    expect(totals.at("unreported_at_rotation")==2 && totals.at("pending")==0 &&
           totals.at("last_unreported_epoch").at("connection_epoch")==old &&
           totals.at("last_unreported_epoch").at("fields").at(0).at("count")==2,
           "persistent rejection during rotation erased or retagged evidence");

    LateAl stopping;
    stopping.next(); stopping.next(); stopping.reject_al();
    stopping.f.engine.shutdown("requested");
    const auto cleanup=stopping.f.engine.shutdown_record();
    expect(cleanup.at("zero_acknowledged")==true && cleanup.at("lost_events")==1 &&
           cleanup.at("management_deferred_events").at("pending")==1 &&
           cleanup.at("unreported_deferred").at("connection_epoch")==stopping.f.port.scope.connection_epoch &&
           cleanup.at("unreported_deferred").at("fields").at(0).at("last_cycle_seq")==stopping.f.port.latest.cycle_seq,
           "shutdown under queue pressure lost its unresolved interval or zero receipt");
}

void test_deferred_management_late_hazard() {
    for (const bool reject : {false,true}) {
        LateAl model; model.f.arm(); model.next(); model.next();
        const auto pending_cycle=model.f.port.latest.cycle_seq;
        model.f.port.reject_event=[reject](const Frame& frame) { return reject && frame.payload.at("name")=="management"; };
        model.f.port.on_event=[&](const Frame& frame) {
            if (frame.payload.at("details").contains("attached_fault_evidence"))
                expect(!model.f.hw.closes.empty() && model.f.hw.drives.back()==-0.5,"published AL evidence before protection");
        };
        model.change=[](PdoEscRead& r) { r.bytes[0]=4; };
        model.next();
        const auto& sample=model.f.port.latest;
        const auto& event=attached_fault_event(model.f);
        const auto& evidence=event.at("details").at("attached_fault_evidence");
        expect(model.f.engine.status().at("connection")=="FAULT" && sample.wkc==3 &&
               sample.output==SampleReceipt::acknowledged && sample.safety==SampleReceipt::acknowledged &&
               event.at("cycle_seq")==sample.cycle_seq && event.at("occurred_ns")==evidence.at("return_ns") &&
               event.at("details").at("wkc")==3 && evidence.at("raw_wkc")==1 && evidence.at("raw_value").at(0)==4 &&
               evidence.at("address")==0x0130 && evidence.at("send_ns")==sample.send_ns &&
               evidence.at("return_after_deadline")==true && evidence.at("return_lateness_ns")==model.attempts &&
               model.counts().at("observed")==2,"critical late AL evidence lost bytes, timing, cycle or separate PDO receipts");
        if (reject) {
            expect(model.event().at("cycle_seq")<pending_cycle && model.counts().at("pending")==1 &&
                   model.f.engine.status().at("lost_events")==1,"ordinary refusal counted the hazard as a repeated read");
        } else {
            const auto& raw=model.event().at("details");
            expect(raw.at("status")=="deferred" && raw.at("raw_value").at(0)==4 &&
                   raw.at("deferred_summary").at(0).at("last_cycle_seq")==pending_cycle,
                   "ordinary late AL read lost its raw result or included the hazard in the earlier interval");
        }
    }
}

void test_attached_management_freshness() {
    Fixture f; f.open();
    const auto first=management_event(f,"al");
    const auto success=first.at("details").at("last_success_ns");
    expect(f.hw.standalone_esc_reads==0 && first.at("details").at("transport")=="pdo_fprd" &&
           first.at("details").at("freshness")=="fresh" && first.at("details").at("read_round").get<unsigned>()>0,
           "ordinary ESC polling used a separate hardware exchange or lost its observation identity");
    std::vector<json> watchdog_parts;
    for (const auto& frame : f.port.significant) {
        const auto& event=frame.payload;
        if (event.at("name")=="management" && event.at("details").at("field")=="watchdog_ms")
            watchdog_parts.push_back(event.at("details"));
    }
    expect(watchdog_parts.size()==2 && watchdog_parts[0].at("status")=="partial" &&
           watchdog_parts[0].at("values").is_null() && watchdog_parts[0].at("part_index")==0 &&
           watchdog_parts[1].at("status")=="ok" && watchdog_parts[1].at("values").size()==2 &&
           watchdog_parts[1].at("part_index")==1 &&
           watchdog_parts[0].at("read_round")==watchdog_parts[1].at("read_round"),
           "composite watchdog polling changed ordering or published an incomplete result as fresh");

    f.hw.on_attached_read=[](PdoEscRead& read) {
        if (read.address==0x0130) {
            read.status=PdoEscStatus::deferred;
            read.wkc.reset();
            read.send_ns=read.receive_ns=0;
        }
    };
    f.tick(110);
    auto event=management_event(f,"al");
    auto details=event.at("details");
    expect(event.at("connection_epoch")==first.at("connection_epoch") &&
           event.at("cycle_seq").get<uint64_t>()>first.at("cycle_seq").get<uint64_t>() &&
           details.at("status")=="deferred" && details.at("freshness")=="stale" &&
           details.at("raw_value").is_null() && details.at("last_success_ns")==success &&
           f.hw.standalone_esc_reads==0 && f.engine.status().at("connection")=="OP",
           "no-room read advanced freshness, left its scope, retried standalone or disturbed ordinary PDO");

    f.hw.on_attached_read=[](PdoEscRead& read) {
        if (read.address==0x0130) read.receive_ns=read.deadline_ns+1;
    };
    f.tick(110);
    details=management_event(f,"al").at("details");
    expect(details.at("status")=="deferred" && details.at("deadline_missed")==true &&
           details.at("raw_value").at(0)==8 && details.at("value").is_null() &&
           details.at("last_success_ns")==success && f.engine.status().at("connection")=="OP",
           "late ESC receipt became fresh, lost raw evidence or changed PDO validity");
    f.hw.on_attached_read={};
    f.tick(110);
    details=management_event(f,"al").at("details");
    expect(details.at("status")=="ok" && details.at("freshness")=="fresh" &&
           details.at("last_success_ns").get<uint64_t>()>success.get<uint64_t>() &&
           f.hw.standalone_esc_reads==0,"in-scope attached read did not restore fresh management data");
}

void test_attached_watchdog_round_expires() {
    Fixture f;
    f.hw.on_attached_read=[](PdoEscRead& read) {
        if (read.address==0x0420) {
            read.status=PdoEscStatus::deferred;
            read.wkc.reset();
            read.send_ns=read.receive_ns=0;
        }
    };
    f.open();
    const auto initial=management_event(f,"watchdog_ms").at("details");
    expect(initial.at("part_index")==1 && initial.at("status")=="deferred" &&
           initial.at("last_success_ns").is_null(),"model did not defer the second watchdog part");
    f.tick(10'100);
    const auto expired=management_event(f,"watchdog_ms").at("details");
    expect(expired.at("read_round").get<uint64_t>()>initial.at("read_round").get<uint64_t>() &&
           expired.at("last_success_ns").is_null(),"stalled watchdog part did not restart its expired round");
    f.hw.on_attached_read={};
    f.tick(120);
    const auto last=management_event(f,"watchdog_ms").at("details");
    const auto first=std::find_if(f.port.significant.begin(),f.port.significant.end(),[&](const Frame& frame) {
        const auto& event=frame.payload;
        const auto& details=event.at("details");
        return event.at("name")=="management" && details.at("field")=="watchdog_ms" &&
               details.at("part_index")==0 && details.at("read_round")==last.at("read_round");
    });
    expect(first!=f.port.significant.end() && last.at("status")=="ok" && last.at("part_index")==1 &&
           last.at("last_success_ns")==first->payload.at("details").at("time_ns") &&
           last.at("last_success_ns").get<uint64_t>()<last.at("time_ns").get<uint64_t>(),
           "watchdog completion used the expired divider or dated both parts from the last reply");
}

void test_attached_management_protection() {
    Fixture f; f.open(); f.arm();
    approach_next_al_read(f);
    const auto target=f.make("set_output",{{"channel_id","AO"},{"voltage",1}});
    f.send(target);
    f.hw.esc_nonop=true;
    f.port.on_event=[&](const Frame& event) {
        if (event.payload.at("name")=="management" && event.payload.at("details").at("field")=="al")
            expect(!f.hw.closes.empty() && f.hw.drives.back()==-0.5,"attached AL evidence preceded protection");
    };
    f.tick();
    const auto& sample=f.port.latest;
    const auto& receipt=f.result(f.serial);
    const auto& management=management_event(f,"al");
    expect(f.engine.status().at("connection")=="FAULT" && f.engine.status().at("recovery_intent")=="link_fault" &&
           sample.wkc==3 && sample.error==SampleError::none && sample.output==SampleReceipt::acknowledged &&
           sample.safety==SampleReceipt::acknowledged && sample.safety_cycle_seq==sample.cycle_seq &&
           management.at("cycle_seq")==sample.cycle_seq && f.hw.drives.at(f.hw.drives.size()-2)==1 &&
           f.hw.drives.back()==-0.5,
           "trusted AL fault did not protect the same PDO or preserve the ordinary WKC receipt");
    expect(receipt.at("outcome")=="unknown" &&
           receipt.at("result").at("output_confirmation").at("last_ack")==json::array({1}) &&
           receipt.at("result").at("safety_receipt").at("requested")==json::array({-0.5}),
           "ordinary success raced ahead of protection or the known target was described as unconfirmed");

    Fixture watchdog;
    watchdog.hw.on_attached_result=[](json& result) {
        if (result.at("address")==0x0814)
            result["watchdog_readback"]={{"state","disabled"}};
    };
    watchdog.port.on_event=[&](const Frame& event) {
        if (event.payload.at("name")=="management" && event.payload.at("details").at("field")=="sm2_control")
            expect(!watchdog.hw.closes.empty() && watchdog.hw.drives.back()==0,
                   "watchdog failure was published before the zero protection exchange");
    };
    watchdog.send(watchdog.make("configure",{{"config",configuration()}}));
    watchdog.send(watchdog.make("connect",{{"interface","adapter"}}));
    watchdog.tick(30);
    expect(watchdog.engine.status().at("connection")=="FAULT" &&
           watchdog.engine.status().at("recovery_intent")=="watchdog_changed" &&
           watchdog.engine.status().at("desired_connected")==false &&
           watchdog.port.latest.safety==SampleReceipt::acknowledged,
           "trusted attached watchdog change did not force zero and lock out reconnect");

    Fixture late;
    late.port.reject_event=[](const Frame& frame) { return frame.payload.at("name")=="management"; };
    late.hw.on_attached_read=[](PdoEscRead& read) {
        if (read.address==0x0814) {
            read.receive_ns=read.deadline_ns+1;
            read.bytes[0]=0;
            read.verified_watchdog_timeout_ns=0;
        }
    };
    late.hw.on_attached_result=[](json& result) {
        if (result.at("address")==0x0814) result["watchdog_readback"]={{"state","unknown"}};
    };
    late.send(late.make("configure",{{"config",configuration()}}));
    late.send(late.make("connect",{{"interface","adapter"}}));
    late.tick(30);
    const auto& late_sample=late.port.latest;
    const auto evidence=late.engine.status().at("management_status").at("diagnostic");
    const auto& fault=attached_fault_event(late);
    const auto& raw=fault.at("details").at("attached_fault_evidence");
    expect(late.port.urgent==0 && late.engine.status().at("connection")=="FAULT" &&
           late.engine.status().at("recovery_intent")=="watchdog_changed" &&
           late.engine.status().at("desired_connected")==false && late.hw.drives.back()==0 &&
           late_sample.wkc==3 && late_sample.output==SampleReceipt::acknowledged &&
           late_sample.safety==SampleReceipt::acknowledged && evidence.at("status")=="deferred" &&
           evidence.at("watchdog_readback").at("state")=="unknown" &&
           evidence.at("verified_watchdog_timeout_ns")==0 && evidence.at("raw_value").at(0)==0 &&
           fault.at("cycle_seq")==late_sample.cycle_seq && fault.at("occurred_ns")==raw.at("return_ns") &&
           raw.at("raw_wkc")==1 && raw.at("watchdog_timeout_ns")==0 && raw.at("address")==0x0814 &&
           raw.at("raw_value").at(0)==0 && raw.at("send_ns")==late_sample.send_ns &&
           raw.at("return_after_deadline")==true && raw.at("return_lateness_ns")==1,
           "credible late watchdog failure was suppressed by stale management presentation or changed ordinary WKC");
}

void test_attached_management_obeys_pdo_and_urgent_boundaries() {
    Fixture mismatch; mismatch.open();
    approach_next_al_read(mismatch);
    mismatch.hw.replies={1};
    mismatch.tick();
    const auto& valid_read=management_event(mismatch,"al");
    expect(valid_read.at("cycle_seq")==mismatch.port.latest.cycle_seq &&
           valid_read.at("details").at("status")=="ok" && mismatch.port.latest.wkc==1 &&
           mismatch.port.latest.output==SampleReceipt::unknown &&
           mismatch.port.latest.error==SampleError::wkc_mismatch &&
           mismatch.engine.status().at("health")=="TOLERATING",
           "a valid FPRD masked an independently bad PDO WKC");

    Fixture urgent; urgent.open(); urgent.arm();
    approach_next_al_read(urgent);
    const auto prior=management_event(urgent,"al").at("cycle_seq");
    urgent.send(urgent.make("set_output",{{"channel_id","AO"},{"voltage",1}}));
    bool signaled=false, formatted=false, evidence_after_close=false;
    urgent.hw.on_attached_result=[&](json&) { formatted=true; };
    urgent.port.on_event=[&](const Frame& event) {
        if (event.payload.at("details").contains("attached_fault_evidence")) {
            const auto& raw=event.payload.at("details").at("attached_fault_evidence");
            evidence_after_close=!urgent.hw.closes.empty() && urgent.hw.drives.back()==0 &&
                raw.at("raw_value").at(0)==4 && raw.at("raw_wkc")==1 && raw.at("cause")=="link_fault";
        }
    };
    urgent.hw.on_attached_read=[&](PdoEscRead& read) {
        if (read.address==0x0130 && !signaled) {
            ++urgent.port.urgent;
            read.bytes[0]=4;
            signaled=true;
        }
    };
    urgent.tick();
    expect(signaled && !formatted && evidence_after_close && urgent.port.urgent_ack==urgent.port.urgent &&
           urgent.hw.drives.back()==0 && urgent.engine.status().at("connection")=="FAULT" &&
           urgent.result(urgent.serial).at("outcome")=="unknown" &&
           management_event(urgent,"al").at("cycle_seq")==prior,
           "urgent AL fault lost its evidence, superseded urgent zero, or became an ordinary management update");
    ++urgent.port.generation;
    urgent.send(urgent.make("arm",{{"channel_ids",{"AO"}}}));
    expect(urgent.result(urgent.serial).at("ok")==false,"new authorization bypassed a concurrently captured AL fault");

    Fixture watchdog;
    watchdog.hw.on_attached_read=[&](PdoEscRead& read) {
        if (read.address==0x0814) {
            read.verified_watchdog_timeout_ns=0;
            read.bytes[0]=0;
            ++watchdog.port.urgent;
        }
    };
    watchdog.send(watchdog.make("configure",{{"config",configuration()}}));
    watchdog.send(watchdog.make("connect",{{"interface","adapter"}}));
    watchdog.tick(30);
    expect(watchdog.port.urgent_ack!=0 && watchdog.port.urgent_ack==watchdog.port.urgent &&
           watchdog.engine.status().at("connection")=="FAULT" &&
           watchdog.engine.status().at("recovery_intent")=="watchdog_changed" &&
           watchdog.engine.status().at("desired_connected")==false && watchdog.hw.drives.back()==0 &&
           attached_fault_event(watchdog).at("details").at("attached_fault_evidence").at("watchdog_timeout_ns")==0 &&
           attached_fault_event(watchdog).at("details").at("attached_fault_evidence").at("priority_at_read")==true,
           "urgent zero discarded a trusted disabled watchdog or allowed automatic reconnect");

    for (const bool parent_exit : {false,true}) {
        Fixture stopping; stopping.open();
        approach_next_al_read(stopping);
        stopping.hw.on_attached_read=[&](PdoEscRead& read) {
            if (read.address==0x0130) {
                read.bytes[0]=4;
                if (parent_exit) stopping.port.alive=false;
                else stopping.port.heartbeat=0;
            }
        };
        stopping.tick();
        const auto cleanup=stopping.engine.shutdown_record();
        expect(cleanup.at("reason")== (parent_exit ? "parent_exit" : "service_lease_lost") &&
               cleanup.at("zero_requested")==true && cleanup.at("zero_acknowledged")==true &&
               cleanup.at("attached_fault_evidence").at("raw_value").at(0)==4 &&
               cleanup.at("cycle_seq")==stopping.port.latest.cycle_seq && stopping.hw.closes==std::vector<bool>{true},
               "parent or lease exit discarded the captured hazard or lost final zero cleanup evidence");
    }
}

void test_runtime_access_evidence() {
    Fixture f; f.open(); f.arm();
    f.hw.al_read_wkc=0;
    f.tick(150);
    auto status=f.engine.status();
    auto current=status.at("management_status").at("state");
    expect(status.at("connection")=="OP" && current.at("status")=="error" &&
           current.at("access_errors").at(0).at("raw_wkc")==0,
           "single management failure lost evidence or was treated as a link fault");
    f.hw.al_read_wkc.reset();
    f.tick(150);
    current=f.engine.status().at("management_status").at("state");
    expect(current.at("status")=="ok" && !current.contains("access_errors"),
           "successful management read inherited earlier register evidence");

    f.port.on_event=[&](const Frame& event) {
        auto& details=event.payload.at("details");
        if (event.payload.at("name")=="management" && details.at("field")=="al")
            expect(!f.hw.closes.empty() && f.hw.drives.back()==-0.5,"AL fault evidence preceded output protection");
    };
    f.hw.esc_nonop=true;
    f.tick(150);
    expect(f.engine.status().at("connection")=="FAULT","test AL transition did not execute protection");

    Fixture post; post.open(); post.arm();
    post.hw.al_read_wkc=-1;
    post.send(post.make("link_fault"));
    const auto& after=post.port.significant.back().payload.at("details");
    expect(after.at("access_stage")=="post_protection" &&
           after.at("device_diagnostic").at("reads").at(0).at("access_errors").at(0).at("raw_wkc")==-1 &&
           post.hw.drives.back()==-0.5,"post-protection register access lost the separate raw result");
}

void open_fault_topology(Fixture& f,int stations) {
    auto config=configuration();
    auto& modules=config["topology"]["modules"];
    for (int position=1;position<=stations;++position) {
        auto row=descriptor();
        row["position"]=position;
        row["id"]=position==1 ? "module" : "station"+std::to_string(position);
        if (position!=1) row["kind"]="counter";
        if (position==1 || position==5 || position==7)
            row["pdo"][std::to_string(0x1c12)]=json::array({json{{"index",0x7000},{"subindex",1},{"bits",16}}});
        if (position==1) modules[0]=std::move(row);
        else modules.push_back(std::move(row));
    }
    // The snapshot sorts by physical position, regardless of configuration row order.
    std::reverse(modules.begin()+1,modules.end());
    f.hw.raw=modules;
    f.open(config);
}

const json& fault_diagnostic(const Fixture& f,const char* field) {
    for (auto event=f.port.significant.rbegin();event!=f.port.significant.rend();++event)
        if (event->payload.at("name")=="diagnostic" && event->payload.at("details").contains(field))
            return event->payload;
    throw std::runtime_error("fault diagnostic is missing");
}

const json& fault_snapshot(const Fixture& f) {
    return fault_diagnostic(f,"device_diagnostic").at("details").at("device_diagnostic");
}

void test_partial_grant_fault_rollback_receipts() {
    enum class Failure { none, first_pdo, second_pdo, readback };
    for (auto failure : {Failure::none,Failure::first_pdo,Failure::second_pdo,Failure::readback}) {
        Fixture f;
        auto config=configuration();
        f.hw.output_count=4;
        f.hw.raw[0]["channel_count"]=4;
        config["topology"]["modules"][0]["channel_count"]=4;
        for (const auto id : {"AO2","AO3","AO4"}) {
            config["topology"]["channels"]["ao"].push_back({{"id",id}});
            config["faults"]["policies"]["bus"][id]={{"action","value"},{"voltage",-0.5}};
        }
        f.open(config);
        f.send(f.make("arm",{{"channel_ids",{"AO4"}}})); f.tick();
        expect(f.result(f.serial).at("ok")==true,"independent channel authorization failed");
        // Two substitutes have changed when WKC drops. AO3 has not been written yet.
        std::vector<uint8_t> hardware{1,1,1,0};
        std::vector<size_t> writes;
        f.hw.on_interlocks=[&](const std::vector<uint8_t>& mask) {
            expect(mask.size()==hardware.size(),"substitute mask omitted a channel");
            const auto item=std::mismatch(hardware.begin(),hardware.end(),mask.begin(),mask.end());
            if (item.first==hardware.end()) return true;
            writes.push_back(f.hw.drives.size());
            *item.first=*item.second;
            if (failure==Failure::readback && *item.second) throw std::runtime_error("rollback readback missing");
            return hardware==mask;
        };
        f.send(f.make("arm",{{"channel_ids",{"AO","AO2","AO3"}}})); f.tick(2);
        expect(hardware==std::vector<uint8_t>{0,0,1,0} && f.engine.status().at("zero_interlock_pending")==true,
               "grant was not interrupted after two partial substitute writes");
        const auto start=f.hw.drives.size();
        f.hw.replies={1,1,1,failure==Failure::first_pdo ? -1 : 3,failure==Failure::second_pdo ? -1 : 3};
        f.tick(3);
        const auto status=f.engine.status();
        const auto& receipt=fault_diagnostic(f,"safety_receipt").at("details").at("safety_receipt");
        const bool verified=failure==Failure::none;
        const bool pdo_ok=verified || failure==Failure::readback;
        expect(!f.result(f.serial).at("ok").get<bool>() && f.hw.closes==std::vector<bool>{false} &&
               f.hw.last_drives==std::vector<double>{0,0,0,-0.5} && status.at("output_confirmation").at("state")=="unknown",
               "fault restored an incomplete grant, erased the independent policy or claimed a live terminal state");
        expect(receipt.at("state")== (pdo_ok ? "acknowledged" : "unknown") && status.at("safety_receipt")==receipt &&
               receipt.at("interlock_state")== (verified ? "verified" : "unknown") &&
               receipt.contains("interlock_error")==!verified && status.at("zero_interlock_pending")==!verified,
               "PDO and substitute verification were conflated in fault evidence");
        std::vector<size_t> expected{start-1,start};
        if (failure!=Failure::first_pdo) expected.push_back(start+4);
        if (verified) expected.push_back(start+5);
        expect(writes==expected && (!verified || hardware==std::vector<uint8_t>{1,1,1,0}),
               "substitute rollback skipped a channel or wrote without an individual successful protection PDO");
    }
}

void test_fault_snapshot_order_and_receipts() {
    Fixture f; open_fault_topology(f,8); f.arm();
    f.hw.on_management_read=[&](json& row) {
        expect(f.hw.drives.back()==-0.5 && f.hw.closes.empty() && row.at("sub").is_null(),
               "fault snapshot must follow the protection PDO and precede close using register reads");
        expect(row.at("deadline_ns")==f.port.now+2*ms,"register item was given the wrong deadline");
    };
    f.hw.replies={1,1,1,1}; f.tick(3);
    const auto& evidence=fault_diagnostic(f,"device_diagnostic");
    const auto& fault=fault_diagnostic(f,"safety_receipt");
    const auto& safety=fault.at("details").at("safety_receipt");
    expect(evidence.at("cycle_seq")==f.port.latest.cycle_seq && evidence.at("cycle_seq")==fault.at("cycle_seq") &&
           evidence.at("connection_epoch")==fault.at("connection_epoch") && evidence.at("run_id")==fault.at("run_id") &&
           evidence.at("bus_id")==fault.at("bus_id"),"fault snapshot lost the originating scope or cycle");
    expect(safety.at("wkc")==1 && safety.at("expected_wkc")==3 && safety.at("state")=="unknown" &&
           f.port.latest.safety_wkc==1 && f.port.latest.safety==SampleReceipt::unknown &&
           f.hw.closes==std::vector<bool>{false},"register replies promoted an unacknowledged protection PDO");
    const auto& snapshot=fault_snapshot(f);
    const auto& rows=snapshot.at("reads");
    expect(snapshot.at("attempted")==20 && rows.size()==20 && snapshot.at("stop_reason").is_null(),
           "eight-station fault snapshot did not finish every register");
    const std::vector<int> order{1,5,7,2,3,4,6,8};
    for (size_t index=0;index<order.size();++index) {
        const auto& row=rows.at(index);
        expect(row.at("position")==order[index] && row.at("address")==0x0130 && row.at("expected_size")==6 &&
               row.at("actual_size")==6 && row.at("raw_wkc")==1 && row.at("al_state")==8,
               "AL slots must cover every station before reading supplemental output registers");
    }
    const std::vector<int> registers{0x0814,0x0400,0x0420,0x0440}, sizes{4,2,2,4};
    for (size_t index=8;index<rows.size();++index) {
        const size_t station=(index-8)/4, field=(index-8)%4;
        expect(rows.at(index).at("position")==order[station] && rows.at(index).at("address")==registers[field] &&
               rows.at(index).at("actual_size")==sizes[field],"output register order or size differs from the snapshot plan");
    }
}

void test_fault_snapshot_limits() {
    Fixture large; open_fault_topology(large,40);
    large.send(large.make("link_fault"));
    const auto& capped=fault_snapshot(large);
    const auto& rows=capped.at("reads");
    expect(capped.at("attempted")==32 && capped.at("planned")==52 && rows.size()==52 &&
           rows.at(31).at("position")==32 && rows.at(31).at("status")=="ok" &&
           rows.at(32).at("position")==33 && rows.at(32).at("status")=="skipped" &&
           rows.at(39).at("position")==40 && rows.at(40).at("address")==0x0814 &&
           rows.back().at("skip_reason")=="read_limit" && rows.back().at("value").is_null() &&
           large.hw.closes==std::vector<bool>{false},"fault access cap truncated the topology or left its unread results implicit");

    Fixture budget; open_fault_topology(budget,8);
    budget.hw.on_management_read=[&](json&) { budget.port.now+=2*ms; };
    budget.send(budget.make("link_fault"));
    const auto& total=fault_snapshot(budget);
    expect(total.at("attempted")==10 && total.at("finished_ns")==total.at("deadline_ns") &&
           total.at("deadline_missed")==false && total.at("stop_reason")=="total_deadline" &&
           total.at("reads").at(10).at("status")=="skipped" && budget.hw.closes==std::vector<bool>{false},
           "fault snapshot started another access after the total deadline");

    Fixture overrun; open_fault_topology(overrun,8);
    overrun.hw.on_management_read=[&](json&) { overrun.port.now+=3*ms; };
    overrun.send(overrun.make("link_fault"));
    const auto& late=fault_snapshot(overrun);
    const auto& first=late.at("reads").at(0);
    expect(late.at("attempted")==1 && late.at("stop_reason")=="item_deadline" && first.at("deadline_missed")==true &&
           first.at("engine_access_returned_ns").get<uint64_t>()-first.at("engine_access_started_ns").get<uint64_t>()==3*ms &&
           late.at("reads").at(1).at("skip_reason")=="item_deadline" && overrun.hw.closes==std::vector<bool>{false},
           "late register response was hidden or another access followed the overrun");
}

void test_fault_snapshot_priority() {
    for (const char* cause : {"manual_zero","requested","parent_exit","service_lease_lost"}) {
        Fixture f; open_fault_topology(f,8); f.hw.close_ack=false;
        f.hw.replies={1};
        f.hw.on_management_read=[&](json&) {
            const std::string_view reason=cause;
            if (reason=="manual_zero") ++f.port.urgent;
            else if (reason=="requested") f.port.stop=true;
            else if (reason=="parent_exit") f.port.alive=false;
            else f.port.heartbeat=0;
        };
        f.send(f.make("link_fault"));
        const auto& snapshot=fault_snapshot(f);
        const auto& receipt=fault_diagnostic(f,"safety_receipt").at("details").at("safety_receipt");
        expect(snapshot.at("attempted")==1 && snapshot.at("stop_reason")==cause &&
               snapshot.at("reads").at(1).at("skip_reason")==cause && f.hw.closes==std::vector<bool>{true} &&
               receipt.at("state")=="unknown" && receipt.at("wkc")==1,
               "priority interruption must stop reads and request zero during close, retaining the original receipt");
        if (std::string_view(cause)=="manual_zero") {
            f.engine.step();
            expect(f.port.urgent_ack==f.port.urgent,"existing priority generation was not acknowledged after fault close");
        }
    }
}

void test_fault_snapshot_invalid_responses() {
    Fixture f; open_fault_topology(f,8);
    f.hw.on_management_read=[](json& row) {
        if (row.at("address")!=0x0130) return;
        if (row.at("position")==1) throw std::runtime_error("model read exception");
        if (row.at("position")==5) row["value"]={8,0,0,0,0};
        if (row.at("position")==7) row["value"]={8,0,0,300,0,0};
        if (row.at("position")==2) row["value"]={0x14,0,0,0,0x1b,0};
    };
    f.send(f.make("link_fault"));
    const auto& snapshot=fault_snapshot(f);
    const auto& rows=snapshot.at("reads");
    expect(snapshot.at("attempted")==20 && rows.at(0).at("status")=="error" && rows.at(0).at("raw_wkc").is_null() &&
           rows.at(0).at("error")=="model read exception" && rows.at(1).at("status")=="invalid_response" &&
           rows.at(1).at("actual_size")==5 && rows.at(1).at("value").is_null() && !rows.at(1).contains("al_state") &&
           rows.at(2).at("status")=="invalid_response" && rows.at(2).at("raw_value").at(3)==300 &&
           rows.at(3).at("al_state")==4 && rows.at(3).at("al_error")==true && rows.at(3).at("al_status_code")==0x1b &&
           f.hw.closes==std::vector<bool>{false},"invalid AL data was decoded or stopped later station evidence and cleanup");
}
} // namespace

int main(int argc, char* argv[]) {
    try {
        if (argc==2 && std::string_view(argv[1])=="--wire-fixture") { wire_fixture(); return 0; }
        test_startup_reason_follows_readiness();
        test_frozen_status_survives_reconfiguration_and_shutdown();
        test_fault_and_recovery(); test_ledger_and_priority(); test_lease_counter_and_exit();
        test_every_new_master_starts_zero_locked();
        test_acknowledged_manual_zero_survives_later_link_failure();
        test_interlock_receipts_and_reconnect(); test_interlock_readback_failure_revokes_grant();
        test_wkc_loss_during_interlock_reauthorization();
        test_review_and_maintenance(); test_scheduler_and_link_intent();
        test_epoch_barrier_and_watchdog_gap(); test_priority_controls_and_maintenance_failure();
        test_retired_protection_lookup();
        test_configure_disables_scheduled_reconnect();
        test_retry_preserves_unacknowledged_epoch();
        test_web_protection_replaces_a_pending_target();
        test_partial_exchange_evidence();
        test_hybrid_wait(); test_hybrid_wait_owner_boundaries();
        test_trace_phase_boundaries(); test_trace_file_and_limits();
        test_setup_access_evidence(); test_identity_rejection_does_not_reconnect(false);
        test_identity_rejection_does_not_reconnect(true); test_attached_management_freshness();
        test_attached_watchdog_round_expires();
        test_deferred_management_window_and_transitions(); test_deferred_management_refusals_and_boundaries();
        test_deferred_management_late_hazard();
        test_attached_management_protection(); test_attached_management_obeys_pdo_and_urgent_boundaries();
        test_runtime_access_evidence();
        test_partial_grant_fault_rollback_receipts();
        test_fault_snapshot_order_and_receipts(); test_fault_snapshot_limits();
        test_fault_snapshot_priority(); test_fault_snapshot_invalid_responses();
        std::cout<<"native engine state machine passed\n"; return 0;
    } catch (const std::exception& e) { std::cerr<<e.what()<<"\n"; return 1; }
}
