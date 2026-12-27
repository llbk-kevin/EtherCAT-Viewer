#include "hardware.hpp"
#include "trace.hpp"
#include "ipc.hpp"

// The audited Windows SOEM headers include Winsock. Include them before
// windows.h, and only in this translation unit.
#include <ethercat.h>
#include <windows.h>
#include <algorithm>
#include <array>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <regex>
#include <set>
#include <stdexcept>
#include <thread>
#include <type_traits>
#include <utility>
#include <variant>

namespace viewer {
namespace {
constexpr int startup_sdo_timeout = 700000;
// The sole hardware owner binds a fresh step record only for its ordinary
// process-data calls. No pointer escapes into subsequent protection/management.
class PortTraceBinding {
    ecx_portt* bound_;
public:
    PortTraceBinding(ecx_portt& port, soem_pdo_trace_t* record) noexcept : bound_(record ? &port : nullptr) {
        if (bound_) bound_->pdo_trace=record;
    }
    ~PortTraceBinding() { if (bound_) bound_->pdo_trace=nullptr; }
    PortTraceBinding(const PortTraceBinding&)=delete;
    PortTraceBinding& operator=(const PortTraceBinding&)=delete;
};
void check(bool ok, const std::string& message) {
    if (!ok) throw std::runtime_error(message);
}
std::string hex(uint32_t value, int digits) {
    char text[16];
    std::snprintf(text, sizeof(text), "0x%0*X", digits, value);
    return text;
}
json soem_error_details(const ec_errort& error) {
    json raw = {{"type",static_cast<int>(error.Etype)},{"position",error.Slave},
                {"index",error.Index},{"sub",error.SubIdx}};
    if (error.Etype==EC_ERR_TYPE_SDO_ERROR) raw["abort_code"] = static_cast<uint32_t>(error.AbortCode);
    if (error.Etype==EC_ERR_TYPE_PACKET_ERROR || error.Etype==EC_ERR_TYPE_MBX_ERROR ||
        error.Etype==EC_ERR_TYPE_EMERGENCY) raw["error_code"] = error.ErrorCode;
    return raw;
}

struct SdoFailure {
    uint8_t sub;
    uint64_t started_ns;
    std::optional<int> size_out;
    std::optional<uint32_t> expected_value, actual_value;
    std::vector<ec_errort> errors;
};

struct DeviceAccessFailure {
    const char* operation;
    const char* stage;
    uint16_t position, station_address, address;
    int size, timeout_us, raw_wkc;
    uint64_t occurred_ns;
    std::optional<SdoFailure> sdo = std::nullopt;

    json details() const {
        json row = {{"operation",operation},{"stage",stage},{"position",position},{"station_address",station_address},
                    {"address",address},{"size",size},{"timeout_us",timeout_us},{"raw_wkc",raw_wkc},
                    {"expected_wkc",1},{"occurred_ns",occurred_ns}};
        if (!sdo) return row;
        // SOEM leaves the input capacity in psize on some failed reads.
        // Preserve it separately from the observed length.
        const bool size_reported = sdo->size_out && (raw_wkc > 0 || *sdo->size_out != size);
        row.update(json{{"index",address},{"sub",sdo->sub},{"expected_size",size},
                        {"actual_size",size_reported ? json(*sdo->size_out) : json(nullptr)},
                        {"soem_size_out",sdo->size_out ? json(*sdo->size_out) : json(nullptr)},
                        {"mailbox_send_timeout_us",EC_TIMEOUTTXM},
                        {"access_started_ns",sdo->started_ns},{"device_ns",occurred_ns-sdo->started_ns},
                        {"soem_errors",json::array()}});
        if (sdo->expected_value && sdo->actual_value) {
            row["expected_value"] = *sdo->expected_value;
            row["actual_value"] = *sdo->actual_value;
        }
        for (const auto& error : sdo->errors) {
            auto raw = soem_error_details(error);
            raw["object_matched"] = error.Index==address && error.SubIdx==sdo->sub;
            row["soem_errors"].push_back(std::move(raw));
        }
        return row;
    }
};
class DeviceAccessError final : public std::runtime_error {
public:
    DeviceAccessError(const std::string& message, DeviceAccessFailure failure)
        : std::runtime_error(message), failure(std::move(failure)) {}
    DeviceAccessFailure failure;
};

bool serial_object_absent(const DeviceAccessFailure& failure) {
    constexpr uint32_t missing_object = 0x06020000, missing_subindex = 0x06090011;
    if (failure.raw_wkc != 0 || !failure.sdo || failure.sdo->errors.empty()) return false;
    return std::all_of(failure.sdo->errors.begin(),failure.sdo->errors.end(),[&](const ec_errort& error) {
        if (error.Etype != EC_ERR_TYPE_SDO_ERROR || error.Slave != failure.position ||
            error.Index != failure.address || error.SubIdx != failure.sdo->sub) return false;
        const auto abort = static_cast<uint32_t>(error.AbortCode);
        return abort == missing_object || abort == missing_subindex;
    });
}

[[noreturn]] void identity_unreadable(size_t position, const char* field, const std::exception& error) {
    throw IdentityVerificationError(IdentityVerificationFailure::unreadable,
        "无法核对从站 " + std::to_string(position) + " 的 " + field + "，读取失败：" + error.what());
}

struct ImageDirection {
    size_t expected_bytes, actual_bytes, actual_bits;
    unsigned start_bit;
    std::optional<size_t> offset;

    bool size_matches() const {
        return expected_bytes == actual_bytes && actual_bits == expected_bytes*8 && start_bit == 0;
    }
    bool within_group(size_t group_bytes) const {
        return !actual_bytes || (offset && actual_bytes <= group_bytes && *offset <= group_bytes-actual_bytes);
    }
    json details() const {
        return {{"expected_bytes",expected_bytes},{"actual_bytes",actual_bytes},{"actual_bits",actual_bits},
                {"start_bit",start_bit},{"image_offset_bytes",offset ? json(*offset) : json(nullptr)}};
    }
};
struct ImageSlave {
    uint16_t position, station_address;
    const char* name;
    std::string module_id;
    ImageDirection input, output;
};
struct ProcessImageReport {
    int mapped_bytes;
    size_t capacity_bytes, soem_input_bytes, soem_output_bytes;
    uint64_t started_ns, occurred_ns;
    size_t expected_bytes = 0;
    const char* failure = nullptr;
    std::optional<uint16_t> failed_position;
    const char* failed_direction = nullptr;
    std::vector<ec_errort> soem_errors;
    std::vector<ImageSlave> slaves;
    std::optional<int> required_frames;

    json details() const {
        json row = {{"operation","ecx_config_map_group"},{"stage","configure_mapping"},
                    {"reason",failure ? failure : "soem_reported_error"},{"group",0},
                    {"mapped_image_bytes",mapped_bytes},{"image_capacity_bytes",capacity_bytes},
                    {"expected_image_bytes",expected_bytes},{"soem_input_bytes",soem_input_bytes},
                    {"soem_output_bytes",soem_output_bytes},{"access_started_ns",started_ns},
                    {"occurred_ns",occurred_ns},{"device_ns",occurred_ns-started_ns},
                    {"failed_position",failed_position ? json(*failed_position) : json(nullptr)},
                    {"failed_direction",failed_direction ? json(failed_direction) : json(nullptr)},
                    {"slaves",json::array()},{"soem_errors",json::array()}};
        if (required_frames) {
            row["required_pdo_frames"]=*required_frames;
            row["pdo_slot_capacity"]=EC_MAXBUF;
        }
        if (failure && std::string_view(failure)=="segment_table_full") row["segment_capacity"]=EC_MAXIOSEGMENTS;
        for (const auto& slave : slaves) {
            row["slaves"].push_back({{"position",slave.position},{"station_address",slave.station_address},
                                    {"name",slave.name},{"module_id",slave.module_id},
                                    {"input",slave.input.details()},{"output",slave.output.details()}});
        }
        for (const auto& error : soem_errors) row["soem_errors"].push_back(soem_error_details(error));
        return row;
    }
};

int bounded(int value, int low, int high, const char* name) {
    check(value >= low && value <= high, std::string(name) + " outside supported range");
    return value;
}
// Same GUID object name as the P0/P1 Python BusLock, including case.
class BusLock {
public:
    explicit BusLock(const std::string& interface_name) {
        static const std::regex pattern(R"(^\\Device\\NPF_\{([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\}$)",
                                        std::regex_constants::icase);
        std::smatch match;
        check(std::regex_match(interface_name, match, pattern), "expected a Windows NPF adapter GUID");
        std::string name = "Local\\EtherCAT-Viewer-";
        for (char c : match[1].str()) name += static_cast<char>(std::toupper(static_cast<unsigned char>(c)));
        handle = CreateMutexA(nullptr, FALSE, name.c_str());
        auto error = GetLastError();
        if (!handle || error == ERROR_ALREADY_EXISTS) {
            close();
            throw std::runtime_error("EtherCAT adapter already in use or inaccessible");
        }
    }
    ~BusLock() { close(); }
    void close() {
        if (handle) CloseHandle(handle);
        handle = nullptr;
    }
private:
    HANDLE handle = nullptr;
};

struct MasterStorage {
    ecx_contextt ctx{};
    ecx_portt port{};
    ec_slavet slaves[EC_MAXSLAVE]{};
    ec_groupt groups[1]{};
    int count = 0;
    uint8 esi[EC_MAXEEPBUF]{};
    uint32 bitmap[EC_MAXEEPBITMAP]{};
    ec_eringt errors{};
    ec_idxstackT indices{};
    boolean has_error = FALSE;
    int64 dc_time = 0;
    ec_SMcommtypet sm_types[EC_MAX_MAPT]{};
    ec_PDOassignt assignments[EC_MAX_MAPT]{};
    ec_PDOdesct descriptors[EC_MAX_MAPT]{};
    ec_eepromSMt sm{};
    ec_eepromFMMUt fmmu{};

    MasterStorage() {
        ctx.port = &port;
        ctx.slavelist = slaves;
        ctx.slavecount = &count;
        ctx.maxslave = EC_MAXSLAVE;
        ctx.grouplist = groups;
        ctx.maxgroup = 1;
        ctx.esibuf = esi;
        ctx.esimap = bitmap;
        ctx.elist = &errors;
        ctx.idxstack = &indices;
        ctx.ecaterror = &has_error;
        ctx.DCtime = &dc_time;
        ctx.SMcommtype = sm_types;
        ctx.PDOassign = assignments;
        ctx.PDOdesc = descriptors;
        ctx.eepSM = &sm;
        ctx.eepFMMU = &fmmu;
    }
};

json entries_json(const std::vector<PdoEntry>& entries) {
    auto result = json::array();
    for (const auto& e : entries)
        result.push_back({{"index", e.index}, {"sub", e.sub}, {"width", e.width}, {"offset", e.offset}});
    return result;
}
size_t image_bytes(const std::vector<PdoEntry>& fields) {
    if (fields.empty()) return 0;
    const auto bits = fields.back().offset + fields.back().width;
    check(bits % 8 == 0 && bits <= UINT16_MAX, "unsupported process image length");
    return bits / 8;
}
enum class WatchdogState { unknown, disabled, enabled, no_outputs };
const char* watchdog_state_name(WatchdogState state) {
    switch (state) {
    case WatchdogState::enabled: return "enabled";
    case WatchdogState::disabled: return "disabled";
    case WatchdogState::no_outputs: return "no_outputs";
    default: return "unknown";
    }
}
struct WatchdogReading {
    std::optional<uint8_t> control, activation;
    std::optional<uint16_t> divider, ticks;
    WatchdogState state() const {
        if ((control && !(*control & 0x40)) || (activation && !(*activation & 1)) || (ticks && !*ticks))
            return WatchdogState::disabled;
        return control && activation && divider && ticks ? WatchdogState::enabled : WatchdogState::unknown;
    }
    uint64_t timeout_ns() const { return uint64_t(*divider + 2U) * 40 * *ticks; }
    // Some callers read the complete SM, others poll individual ESC registers.
    // A failed register access invalidates only the fields it would have read.
    bool observe(int address, int size, const uint8_t* data) {
        bool touched = false;
        const auto previous_divider = divider;
        auto read = [&](int reg, auto& dest) {
            using Value = typename std::decay_t<decltype(dest)>::value_type;
            if (reg < address || reg + int(sizeof(Value)) > address + size) return;
            touched = true;
            if (!data) { dest.reset(); return; }
            Value current;
            std::memcpy(&current,data+(reg-address),sizeof(current));
            dest = current;
        };
        read(0x0400,divider);
        if (divider != previous_divider) ticks.reset();
        read(0x0420,ticks);
        read(0x0814,control);
        read(0x0816,activation);
        return touched;
    }
};
template<class T> json nullable(std::optional<T> value) {
    return value ? json(*value) : json(nullptr);
}
class AttachedEscBinding {
    ecx_portt& port;
    PdoEscRead* read;
    const WatchdogReading* watchdog;
    std::optional<ecv_pdo_esc_read_t> wire;
    uint64_t hz=0;

    uint64_t nanoseconds(uint64_t ticks) const noexcept {
        return ticks/hz*1'000'000'000ULL + ticks%hz*1'000'000'000ULL/hz;
    }
public:
    AttachedEscBinding(ecx_portt& p, PdoEscRead* r, uint16_t station, const WatchdogReading* wd)
        : port(p),read(r),watchdog(wd) {
        if (!read) return;
        PdoEscRead fresh;
        fresh.position=read->position; fresh.address=read->address; fresh.size=read->size;
        fresh.queued_ns=read->queued_ns; fresh.deadline_ns=read->deadline_ns;
        fresh.station_address=station; fresh.attempt_ns=monotonic_ns();
        *read=fresh;
        if (!station || read->address<0 || read->address>UINT16_MAX || read->size<1 ||
            read->size>int(read->bytes.size()) || read->size>65536-read->address) {
            read->status=PdoEscStatus::error; read->reason="invalid_register"; return;
        }
        if (read->attempt_ns>=read->deadline_ns || port.redstate!=ECT_RED_NONE) {
            read->status=PdoEscStatus::deferred; read->reason="deadline_or_redundant_port"; return;
        }
        static const uint64_t frequency=[] {
            LARGE_INTEGER f{};
            return QueryPerformanceFrequency(&f) ? uint64_t(f.QuadPart) : uint64_t{0};
        }();
        hz=frequency;
        if (!hz || hz>UINT64_MAX/1'000'000'000ULL) {
            read->status=PdoEscStatus::deferred; read->reason="qpc_unavailable"; return;
        }
        auto& w=wire.emplace();
        w.station=station; w.address=static_cast<uint16_t>(read->address); w.size=static_cast<uint16_t>(read->size);
        const uint64_t sec=read->deadline_ns/1'000'000'000ULL;
        const uint64_t frac=read->deadline_ns%1'000'000'000ULL*hz/1'000'000'000ULL;
        w.deadline_qpc=sec>(UINT64_MAX-frac)/hz ? UINT64_MAX : sec*hz+frac;
        port.pdo_esc_read=&w;
    }
    AttachedEscBinding(const AttachedEscBinding&)=delete;
    AttachedEscBinding& operator=(const AttachedEscBinding&)=delete;
    ~AttachedEscBinding() {
        if (!wire) return;
        port.pdo_esc_read=nullptr;
        const auto& w=*wire;
        read->send_ns=nanoseconds(w.send_qpc); read->receive_ns=nanoseconds(w.receive_qpc);
        if (w.state==ECV_ESC_PENDING || w.state==ECV_ESC_LATE) {
            read->status=PdoEscStatus::deferred;
            read->reason=w.state==ECV_ESC_LATE ? "deadline_before_append" : "no_eligible_segment_space";
            return;
        }
        if (w.state==ECV_ESC_RECEIVED || w.state==ECV_ESC_INVALID) {
            read->captured=w.captured; read->declared=w.declared;
            read->caplen=w.caplen; read->wirelen=w.wirelen;
        }
        if (w.state!=ECV_ESC_RECEIVED) {
            read->status=PdoEscStatus::unknown;
            read->reason=w.state==ECV_ESC_INVALID ? "invalid_attached_datagram" : "no_attached_reply";
            return;
        }
        read->wkc=w.wkc;
        if (w.wkc!=1) { read->status=PdoEscStatus::error; read->reason="attached_wkc_mismatch"; return; }
        read->status=PdoEscStatus::ok;
        std::copy_n(w.data,read->size,read->bytes.begin());
        if (watchdog) {
            auto candidate=*watchdog;
            if (candidate.observe(read->address,read->size,read->bytes.data())) {
                if (candidate.state()==WatchdogState::disabled) read->verified_watchdog_timeout_ns=0;
                if (candidate.state()==WatchdogState::enabled) read->verified_watchdog_timeout_ns=candidate.timeout_ns();
            }
        }
    }
};
struct SlaveModule {
    ModuleType type;
    uint16_t position;
    std::vector<PdoEntry> inputs, outputs;
    std::optional<ModuleCodec> codec;
    std::string id;
    size_t first_channel = 0;
    unsigned sync_mode = 0;
    std::array<std::string, 2> cancel_reasons;
    WatchdogReading watchdog;
};

std::string filter_name(uint32_t enabled, uint32_t code) {
    if (!enabled) return "off";
    check(code < 10, "unknown EL3104 filter code");
    if (code <= 1) return code == 0 ? "fir50" : "fir60";
    return "iir" + std::to_string(code - 1);
}
uint32_t filter_code(const std::string& name) {
    if (name == "fir50") return 0;
    if (name == "fir60") return 1;
    check(name.size() == 4 && name.substr(0, 3) == "iir" && name[3] >= '1' && name[3] <= '8',
          "unknown EL3104 filter selection");
    return name[3] - '0' + 1;
}
bool dc_mode(unsigned mode) { return mode == 2 || mode == 3; }
double calibrated_drive(double target, const json& profile) {
    dac_raw(target);
    auto calibration = profile.value("calibration", json::object());
    if (calibration.value("enabled", false)) {
        double gain = calibration.value("gain", 1.0), offset = calibration.value("offset", 0.0);
        check(std::isfinite(gain) && gain > 0 && std::isfinite(offset), "invalid output calibration");
        target = (target - offset) / gain;
    }
    dac_raw(target);
    return target;
}
}

struct Hardware::Impl {
    std::thread::id owner = std::this_thread::get_id();
    std::function<bool()> cancelled;
    const std::string interface_name;
    BusLock lock;
    MasterStorage m;
    bool opened = false, scanned = false, configured = false, ready = false, startup = false;
    std::vector<uint8_t> image;
    std::vector<SlaveModule> modules;
    std::vector<double> zeros;
    struct Substitute {
        uint16_t station, index;
        size_t channel;
        uint16_t normal_raw, zero_raw;
        bool locked, zero_ack = false;
        uint64_t verified_ns = 0;
    };
    std::vector<uint8_t> initial_locks;
    std::vector<Substitute> substitutes;
    bool used_interlock_budget = false;
    bool sync_substitutes(const std::vector<uint8_t>& locked);
    CycleData cycle;
    ExchangeEvidence evidence;
    std::vector<std::variant<DeviceAccessFailure,ProcessImageReport>> setup_access_errors;
    json descriptors = json::array(), devices = json::array(), parameters = json::object();
    json details = json::array(), mapping = json::object(), watchdog = nullptr;
    int receive_us = 2000;
    uint64_t period_ns = 10000000;
    uint64_t last_acknowledged_send_ns = 0;

    Impl(const std::string& ifname, std::function<bool()> stop)
        : cancelled(std::move(stop)), interface_name(ifname), lock(ifname) {
        if (ecx_init(&m.ctx, ifname.c_str()) <= 0) {
            // This pinned Windows ecx_setupnic creates the three critical
            // sections before pcap_open; ecx_close skips them on null socket.
            DeleteCriticalSection(&m.port.getindex_mutex);
            DeleteCriticalSection(&m.port.tx_mutex);
            DeleteCriticalSection(&m.port.rx_mutex);
            throw std::runtime_error("Npcap could not open the selected physical adapter");
        }
        opened = true;
    }

    void owner_check() const {
        if (std::this_thread::get_id() != owner) throw std::logic_error("wrong SOEM owner thread");
    }
    void check_stop() const {
        if (startup && cancelled && cancelled()) throw std::runtime_error("EtherCAT setup interrupted");
    }
    void drain_soem_errors(std::vector<ec_errort>* captured = nullptr) {
        ec_errort error{};
        while (ecx_poperror(&m.ctx,&error)) if (captured) captured->push_back(error);
    }
    [[noreturn]] void fail_access(DeviceAccessFailure failure, const std::string& message) {
        if (startup) setup_access_errors.push_back(failure);
        throw DeviceAccessError(message,std::move(failure));
    }
    [[noreturn]] void fail_sdo(DeviceAccessFailure failure) {
        auto& sdo = *failure.sdo;
        drain_soem_errors(&sdo.errors);
        const auto unrelated = [&](const ec_errort& error) {
            const bool object = error.Index == failure.address && error.SubIdx == sdo.sub;
            const bool mailbox = error.Index == 0 && error.SubIdx == 0 &&
                (error.Etype == EC_ERR_TYPE_MBX_ERROR || error.Etype == EC_ERR_TYPE_EMERGENCY);
            return error.Slave != failure.position || (!object && !mailbox);
        };
        sdo.errors.erase(std::remove_if(sdo.errors.begin(),sdo.errors.end(),unrelated),sdo.errors.end());
        auto message = "slave " + std::to_string(failure.position) + " " + failure.operation +
            " " + hex(failure.address,4) + ":" + hex(sdo.sub,2) + " (" + failure.stage +
            "): WKC " + std::to_string(failure.raw_wkc) + "/1";
        if (sdo.size_out && (failure.raw_wkc > 0 || *sdo.size_out != failure.size))
            message += ", size " + std::to_string(*sdo.size_out) + "/" + std::to_string(failure.size);
        if (sdo.actual_value) message += ", readback mismatch";
        for (const auto& error : sdo.errors) {
            if (error.Etype == EC_ERR_TYPE_SDO_ERROR) {
                message += ", CoE abort " + hex(static_cast<uint32_t>(error.AbortCode),8);
                break;
            }
        }
        fail_access(std::move(failure),message);
    }
    uint32_t sdo(uint16_t pos, uint16_t index, uint8_t sub, int size, const char* stage = "configure",
                 int timeout = startup_sdo_timeout, std::optional<uint32_t> expected_value = std::nullopt) {
        check_stop();
        // The ring belongs to this owner's SOEM context. Separate any
        // existing errors from the records generated by this one call.
        drain_soem_errors();
        uint32_t data = 0;
        int actual = size;
        // Always provide 4 bytes of storage, even for expedited 1/2-byte requests.
        const auto started = monotonic_ns();
        const int wkc = ecx_SDOread(&m.ctx, pos, index, sub, FALSE, &actual, &data, timeout);
        const auto occurred = monotonic_ns();
        const bool complete = wkc == 1 && actual == size;
        if (!complete || (expected_value && data != *expected_value)) {
            auto value = complete ? std::optional<uint32_t>(data) : std::nullopt;
            fail_sdo({"SDO read",stage,pos,m.slaves[pos].configadr,index,size,timeout,wkc,occurred,
                      SdoFailure{sub,started,actual,expected_value,value,{}}});
        }
        drain_soem_errors();
        return data;
    }
    void checked_write(uint16_t pos, uint16_t index, uint8_t sub, uint32_t value, int size,
                       int timeout = startup_sdo_timeout) {
        check_stop();
        drain_soem_errors();
        const auto started = monotonic_ns();
        const int wkc = ecx_SDOwrite(&m.ctx, pos, index, sub, FALSE, size, &value, timeout);
        const auto occurred = monotonic_ns();
        if (wkc != 1)
            fail_sdo({"SDO write","configure",pos,m.slaves[pos].configadr,index,size,timeout,wkc,occurred,
                      SdoFailure{sub,started,std::nullopt,std::nullopt,std::nullopt,{}}});
        drain_soem_errors();
        sdo(pos,index,sub,size,"configure_readback",timeout,value);
    }
    void check_fixed_wkc(int wkc, const char* operation, const char* stage, uint16_t pos,
                         uint16_t address, int size, int timeout) {
        if (wkc == 1) return;
        fail_access({operation,stage,pos,m.slaves[pos].configadr,address,size,timeout,wkc,monotonic_ns()},
                    "slave " + std::to_string(pos) + " " + operation + " " + hex(address,4) + " (" + stage +
                    ", " + std::to_string(size) + " bytes): WKC " + std::to_string(wkc) + "/1");
    }
    void fprd(uint16_t pos, uint16_t address, int size, void* data, const char* stage, int timeout = 2000) {
        check_stop();
        int wkc = ecx_FPRD(&m.port,m.slaves[pos].configadr,address,static_cast<uint16_t>(size),data,timeout);
        check_fixed_wkc(wkc,"FPRD",stage,pos,address,size,timeout);
    }
    void fpwr(uint16_t pos, uint16_t address, int size, uint32_t value, const char* stage, int timeout = 2000) {
        check_stop();
        int wkc = ecx_FPWR(&m.port,m.slaves[pos].configadr,address,static_cast<uint16_t>(size),&value,timeout);
        check_fixed_wkc(wkc,"FPWR",stage,pos,address,size,timeout);
    }
    void restore_sm2_activation(uint16_t pos, uint8_t value) {
        // This recovery write must also run when cancellation is pending.
        int wkc = ecx_FPWR(&m.port,m.slaves[pos].configadr,0x0816,1,&value,2000);
        check_fixed_wkc(wkc,"FPWR","restore_sm2_activation",pos,0x0816,1,2000);
    }
    std::vector<PdoEntry> read_mapping(uint16_t pos, uint16_t assignment, const char* stage) {
        std::vector<PdoEntry> fields;
        uint32_t offset = 0;
        const int count = bounded(sdo(pos, assignment, 0, 1, stage), 1, 16, "PDO assignment count");
        for (int i = 1; i <= count; ++i) {
            auto index = static_cast<uint16_t>(bounded(sdo(pos, assignment, static_cast<uint8_t>(i), 2, stage),
                                                         0x1600, 0x1bff, "PDO index"));
            const int entries = bounded(sdo(pos, index, 0, 1, stage), 1, 64, "PDO entry count");
            for (int j = 1; j <= entries; ++j) {
                auto word = sdo(pos, index, static_cast<uint8_t>(j), 4, stage);
                auto width = static_cast<uint8_t>(word);
                check(width > 0, "zero-width PDO entry");
                fields.push_back({static_cast<uint16_t>(word >> 16), static_cast<uint8_t>(word >> 8), width, offset});
                offset += width;
            }
        }
        return fields;
    }
    json discover(const char* stage, bool verify_identity = false) {
        owner_check();
        check(opened && !configured, "scan requires an open, unconfigured master");
        startup = true;
        check_stop();
        if (ecx_config_init(&m.ctx, FALSE) <= 0) {
            check_stop();
            if (verify_identity)
                throw IdentityVerificationError(IdentityVerificationFailure::unreadable,
                                                "无法核对物理身份，未发现 EtherCAT 从站");
            throw std::runtime_error("未发现 EtherCAT 从站");
        }
        // Two ESC reads, a serial read and up to two PDO assignment failures
        // per slave, plus the image report, a configuration error and possible recovery.
        setup_access_errors.reserve(size_t(m.count) * 5 + 3);
        ecx_statecheck(&m.ctx, 0, EC_STATE_PRE_OP, 200000);
        ecx_readstate(&m.ctx);
        descriptors = json::array();
        modules.clear();
        for (uint16_t pos = 1; pos <= m.count; ++pos) {
            check_stop();
            const auto& s = m.slaves[pos];
            // The fixed SOEM SII reader returns a zero-initialized value on failure.
            // None of the supported identities has a zero vendor, product or revision.
            if (verify_identity && (!s.eep_man || !s.eep_id || !s.eep_rev))
                throw IdentityVerificationError(IdentityVerificationFailure::unreadable,
                    "无法核对从站 " + std::to_string(pos) + " 的 SII 厂商、型号和 Revision，发现值不完整");
            auto type = module_type(s.eep_man, s.eep_id);
            modules.push_back(SlaveModule{type, pos});
            auto& module = modules.back();
            json row = {{"position", pos}, {"slave_position", pos}, {"kind", type.kind_name},
                        {"name", type.kind == ModuleKind::unsupported ? s.name : type.name},
                        {"vendor", s.eep_man}, {"product", s.eep_id}, {"revision", s.eep_rev},
                        {"channel_count", type.channels}, {"serial", nullptr}, {"alias", nullptr},
                        {"port_links", nullptr}, {"serial_unique_candidate", false}, {"pdo", json::object()},
                        {"issues", json::array()}, {"state", hex(s.state, 2)}, {"al_status", hex(s.ALstatuscode, 4)}};
            if (s.mbx_l && (s.mbx_proto & ECT_MBXPROT_COE)) {
                try {
                    auto serial = sdo(pos, 0x1018, 4, 4, stage);
                    row["serial"] = serial;
                    row["serial_unique_candidate"] = serial > 0xffff;
                } catch (const DeviceAccessError& e) {
                    check_stop();
                    // Serial is optional if the device explicitly reports that it does not expose the object.
                    if (verify_identity && !serial_object_absent(e.failure))
                        identity_unreadable(pos,"序列号",e);
                }
            }
            uint16_t value{};
            try { fprd(pos, 0x0012, 2, &value, stage); row["alias"] = value; }
            catch (const DeviceAccessError& e) {
                check_stop();
                if (verify_identity) identity_unreadable(pos,"站点别名",e);
            }
            try {
                fprd(pos, 0x0110, 2, &value, stage);
                row["port_links"] = json::array();
                for (int port = 0; port < 4; ++port) row["port_links"].push_back(bool(value & (0x10U << port)));
            } catch (const DeviceAccessError& e) {
                check_stop();
                if (verify_identity) identity_unreadable(pos,"端口链路",e);
            }
            if (type.kind != ModuleKind::unsupported && !supported_revision(type.kind, s.eep_rev))
                row["issues"].push_back("当前型号的 Revision 尚未核对：" + hex(s.eep_rev, 8));
            if ((s.state & 0xf) != EC_STATE_PRE_OP) row["issues"].push_back("从站未进入 PREOP");
            for (uint16_t assignment : {uint16_t(0x1c12), uint16_t(0x1c13)}) {
                bool output = assignment == 0x1c12;
                bool needed = type.kind == ModuleKind::counter || (output ? type.kind == ModuleKind::ao :
                                  type.kind == ModuleKind::ai || type.kind == ModuleKind::temperature);
                if (!needed) continue;
                try {
                    auto& fields = output ? module.outputs : module.inputs;
                    fields = read_mapping(pos, assignment, stage);
                    row["pdo"][std::to_string(assignment)] = entries_json(fields);
                } catch (const std::exception& e) {
                    check_stop();
                    if (verify_identity) identity_unreadable(pos,"PDO 映射",e);
                    row["issues"].push_back(e.what());
                }
            }
            descriptors.push_back(std::move(row));
        }
        scanned = true;
        startup = false;
        return descriptors;
    }
    void state_request(uint16_t state) {
        m.slaves[0].state = state;
        check(ecx_writestate(&m.ctx, 0) == m.count, "AL state request was not acknowledged by all slaves");
    }
    bool all_in(uint16_t target) {
        ecx_readstate(&m.ctx);
        for (int p = 1; p <= m.count; ++p)
            if (m.slaves[p].state != target || m.slaves[p].ALstatuscode != 0) return false;
        return m.count > 0;
    }
    std::string state_error(const std::string& state) {
        std::string msg = "未进入 " + state;
        ecx_readstate(&m.ctx);
        for (int p = 1; p <= m.count; ++p) {
            const auto& s = m.slaves[p];
            msg += " [" + std::to_string(p) + " " + s.name + " state=" + hex(s.state,2) + " AL=" + hex(s.ALstatuscode,4) + "]";
        }
        return msg;
    }

    void bind(const json& top);
    void configure_analog(SlaveModule& module, const json& config, const json& options,
                          const std::vector<double>& fail_drive, json& detail);
    void configure_typed(SlaveModule& module, const json& options);
    void configure_watchdog(SlaveModule& module, int target);
    std::pair<WatchdogState,uint64_t> watchdog_limit() const;
    json watchdog_readback() const;
    void configure(const json& config, const std::vector<double>& zero_drive, const std::vector<double>& fail_drive);
    const CycleData& exchange(const std::vector<double>& drive, TraceExchange* trace = nullptr,
                              soem_pdo_trace_t* soem_trace = nullptr, PdoEscRead* attached = nullptr);
    bool close(bool safe);
};

void Hardware::Impl::bind(const json& top) {
    check(top.at("confirmed") == true && top.at("issues").empty() &&
          !top.value("identity_review_required", false), "current topology needs confirmation");
    const auto& saved = top.at("modules");
    const auto& catalog = top.at("channels");
    check(saved.is_array() && saved.size() == modules.size() && !modules.empty() &&
          modules.front().type.kind == ModuleKind::coupler, "physical topology size/coupler mismatch");
    std::set<std::string> ids;
    size_t ai = 0, ao = 0, typed = 0;
    int station = 0, slot = 0;
    std::string station_id;
    for (size_t i = 0; i < modules.size(); ++i) {
        auto& mod = modules[i];
        const auto& actual = descriptors[i];
        const auto& row = saved.at(i);
        check(mod.type.kind != ModuleKind::unsupported && actual.at("issues").empty(),
              "unsupported/unverified module at position " + std::to_string(i+1));
        const auto& ports = actual.at("port_links");
        check(ports.is_array() && ports.size() == 4 && ports.at(3) == false,
              "unverified physical port topology");
        for (const char* key : {"position","slave_position","vendor","product","revision","kind",
                                "channel_count","pdo","serial","alias","port_links"}) {
            check(row.at(key) == actual.at(key), "actual/saved mismatch at slave " +
                  std::to_string(i+1) + " field " + key);
        }
        mod.id = row.at("id").get<std::string>();
        check(!mod.id.empty() && row.at("module_id") == mod.id && ids.insert(mod.id).second,
              "invalid or duplicated module identity");
        if (mod.type.kind == ModuleKind::coupler) {
            ++station;
            station_id = mod.id;
            slot = 0;
        } else ++slot;
        check(row.at("station_id") == station_id && row.at("station_index") == station && row.at("slot") == slot,
              "station/slot identity mismatch");
        const bool is_ai = mod.type.kind == ModuleKind::ai, is_ao = mod.type.kind == ModuleKind::ao;
        size_t& next = is_ai ? ai : is_ao ? ao : typed;
        mod.first_channel = next;
        const char* prefix = is_ai ? "AI" : is_ao ? "AO" : mod.type.kind == ModuleKind::counter ? "CNT" : "RTD";
        const auto& channels = catalog.at(is_ai ? "ai" : is_ao ? "ao" : "typed");
        for (unsigned n = 1; n <= mod.type.channels; ++n) {
            const auto& ch = channels.at(next++);
            check(ch.at("id") == mod.id + ":" + prefix + std::to_string(n) &&
                  ch.at("bus_id") == top.at("bus_id") && ch.at("module_id") == mod.id && ch.at("station_id") == station_id &&
                  ch.at("slave_position") == i+1 && ch.at("station_index") == station &&
                  ch.at("channel") == n && ch.at("kind") == mod.type.kind_name &&
                  ch.at("direction") == (is_ao ? "output" : "input"), "stable channel catalog mismatch");
        }
        mod.codec.emplace(mod.type.kind, mod.inputs, image_bytes(mod.inputs), mod.outputs, image_bytes(mod.outputs));
    }
    check(catalog.at("ai").size() == ai && catalog.at("ao").size() == ao &&
          catalog.at("typed").size() == typed, "extra channels in confirmed topology");
    cycle.ai.resize(ai);
    cycle.typed.resize(typed);
    check(ao == zeros.size(), "calibrated zero vector length mismatch");
}

void Hardware::Impl::configure_analog(SlaveModule& mod, const json& config, const json& options,
                                      const std::vector<double>& fail_drive, json& detail) {
    const uint16_t p = mod.position;
    const bool ai = mod.type.kind == ModuleKind::ai;
    const uint16_t sync_obj = ai ? 0x1c33 : 0x1c32;
    for (uint16_t i = 0; i < 4; ++i) {
        for (uint8_t sub : {1, 2, 7})
            check(sdo(p, 0x8000 + i*16, sub, 1) == 0, "analog scaling/encoding/user calibration is nondefault");
    }
    const auto supported = sdo(p, sync_obj, 4, 2), minimum = sdo(p, sync_obj, 5, 4);
    auto sync = config.at("hardware").at("sync").get<std::string>();
    std::string filter = options.value("filter", std::string("current"));
    unsigned mode = sdo(p, sync_obj, 1, 2);
    if (sync != "current") {
        if (sync == "freerun") mode = 0;
        else if (sync == "sm") mode = 1;
        else if (sync == "dc") mode = ai ? (supported & 8 ? 3 : 2) : (supported & 4 ? 2 : 3);
        else throw std::runtime_error("unknown synchronization mode");
        check((supported & (1U << mode)) != 0 && period_ns >= minimum, "unsupported sync mode or cycle");
        if (sync != "dc") ecx_dcsync0(&m.ctx, p, FALSE, 0, 0);
        if (sync == "sm" || sync == "dc") filter = "off";
        if (sync == "freerun" && filter == "current") filter = "fir50";
    }
    if (ai && filter != "current") {
        const uint32_t code = filter == "off" ? 0 : filter_code(filter);
        checked_write(p, 0x8000, 6, 0, 1);
        if (filter != "off") {
            checked_write(p, 0x8000, 0x15, code, 2);
            checked_write(p, 0x8000, 6, 1, 1);
        }
    }
    if (sync != "current") checked_write(p, sync_obj, 1, mode, 2);
    else mode = sdo(p, sync_obj, 1, 2);
    check(mode <= 3, "unknown device sync mode");
    mod.sync_mode = mode;
    cycle.dc_enabled |= dc_mode(mode);
    detail.update(json{{"sync_mode",mode},{"supported_modes",supported},{"minimum_cycle_ns",minimum}});
    parameters[mod.id + "/sync"] = mode == 0 ? "freerun" : mode == 1 ? "sm" : "dc";
    if (ai) {
        const auto enabled = sdo(p, 0x8000, 6, 1), index = sdo(p, 0x8000, 0x15, 2);
        detail["filter_enabled"] = enabled;
        detail["filter_index"] = index;
        parameters["modules/" + mod.id + "/filter"] = filter_name(enabled, index);
        return;
    }
    auto& outputs = detail["outputs"] = json::array();
    const auto& profiles = config.at("channels");
    const auto& policies = config.at("faults").at("policies").at("bus");
    for (uint16_t i = 0; i < 4; ++i) {
        const auto channel = mod.id + ":AO" + std::to_string(i + 1);
        const auto profile = profiles.value(channel, json::object());
        const auto policy = policies.value(channel, json::object());
        const std::string action = policy.value("action", std::string("zero"));
        check(action == "hold" || action == "zero" || action == "value", "unknown bus watchdog policy");
        const double physical = action == "value" ? policy.at("voltage").get<double>() : 0.0;
        const auto n = mod.first_channel + i;
        const auto zero = calibrated_drive(0, profile), substitute = calibrated_drive(physical, profile);
        check(dac_raw(zero) == dac_raw(zeros[n]) &&
              (action == "hold" || dac_raw(substitute) == dac_raw(fail_drive[n])),
              "engine drive value disagrees with physical calibration/watchdog policy");
        auto raw = dac_raw(substitute);
        const uint16_t index = 0x8000 + i*16;
        // Hold already holds the acknowledged zero. Only configured nonzero
        // substitutes need a different terminal setting while manually locked.
        if (action == "value" && raw != dac_raw(zero)) {
            const bool locked = n < initial_locks.size() && initial_locks[n];
            substitutes.push_back({p,index,n,static_cast<uint16_t>(raw),
                                  static_cast<uint16_t>(dac_raw(zero)),locked});
            if (locked) raw = dac_raw(zero);
        }
        checked_write(p, index, 0x13, static_cast<uint16_t>(raw), 2);
        checked_write(p, index, 5, action == "hold" ? 2 : 0, 1);
        if (!substitutes.empty() && substitutes.back().channel == n)
            substitutes.back().verified_ns = monotonic_ns();
        const auto actual = action == "value" && raw == dac_raw(zero) ? "zero" : action;
        outputs.push_back({{"channel",i+1},{"watchdog_action",actual},{"default_raw",raw},{"zero_command_v",zero}});
        parameters["faults/policies/bus/" + channel] = {{"action", actual}, {"voltage", actual == "zero" ? 0.0 : physical}};
    }
}

void Hardware::Impl::configure_typed(SlaveModule& mod, const json& options) {
    const uint16_t p = mod.position;
    ecx_dcsync0(&m.ctx, p, FALSE, 0, 0);
    const bool counter = mod.type.kind == ModuleKind::counter;
    if (counter) checked_write(p, 0x1c32, 1, 0, 2);
    checked_write(p, 0x1c33, 1, 0, 2);
    const auto prefix = "modules/" + mod.id + "/";
    if (counter) {
        auto modes = options.value("counter_modes", json::array({"encoder","encoder"}));
        check(modes.is_array() && modes.size() == 2, "invalid EL5152 modes");
        for (uint16_t n = 0; n < 2; ++n) {
            uint16_t index = 0x8000 + n*16;
            check(modes[n] == "counter" || modes[n] == "encoder", "unknown EL5152 mode");
            checked_write(p, index, 3, modes[n] == "counter" ? 1 : 0, 1);
            check(sdo(p,index,10,1) == 0, "EL5152 micro-increment enabled");
            auto period = sdo(p, index, 0x14, 2);
            auto frequency = sdo(p, index, 0x13, 2);
            mod.codec->set_counter_scale(n, period, frequency);
        }
        parameters[prefix + "counter_modes"] = modes;
    } else {
        auto sensors = options.value("sensor_types", json::array({0,0}));
        auto wires = options.value("wire_modes", json::array({0,0}));
        check(sensors.is_array() && sensors.size() == 2 && wires.is_array() && wires.size() == 2,
              "invalid EL3202 configuration");
        int filter = bounded(options.value("filter",0), 0, 11, "EL3202 filter");
        for (uint16_t n = 0; n < 2; ++n) {
            uint16_t index = 0x8000 + n*16;
            for (uint8_t sub : {1,5,10}) check(sdo(p,index,sub,1) == 0, "EL3202 nondefault scaling/encoding");
            mod.codec->set_temperature_options(n, sdo(p,index,2,1));
            checked_write(p,index,0x19,bounded(sensors.at(n).get<int>(),0,7,"RTD sensor"),2);
            checked_write(p,index,0x1a,bounded(wires.at(n).get<int>(),0,1,"RTD wire mode"),2);
            checked_write(p,index,6,1,1);
        }
        checked_write(p,0x8000,0x15,filter,2);
        parameters[prefix + "sensor_types"] = sensors;
        parameters[prefix + "wire_modes"] = wires;
        parameters[prefix + "filter"] = filter;
    }
}

void Hardware::Impl::configure_watchdog(SlaveModule& mod, int target) {
    const uint16_t p = mod.position;
    std::array<uint8_t,8> sm{};
    fprd(p,0x0810,8,sm.data(),"configure_watchdog");
    check(sm[2] == 8 && !sm[3] && (sm[4] & 4), "unexpected EL4134 SM2 direction/size");
    if (!(sm[4] & 0x40)) {
        fpwr(p,0x0816,1,sm[6] & 0xfe,"configure_watchdog");
        try { fpwr(p,0x0814,1,sm[4] | 0x40,"configure_watchdog"); }
        catch (...) {
            // Restore the original SM activation even when cancellation arrived during configuration.
            try { restore_sm2_activation(p,sm[6]); }
            catch (const DeviceAccessError&) { /* Both raw results are retained; propagate the original failure. */ }
            throw;
        }
        restore_sm2_activation(p,sm[6]);
    }
    std::array<uint8_t,8> active{};
    fprd(p,0x0810,8,active.data(),"verify_watchdog");
    mod.watchdog.observe(0x0810,8,active.data());
    check((active[4] & 0x40) && (active[6] & 1), "SM2 watchdog or SM activation readback failed");
    mapping["sm2"].push_back({{"original",sm[4]},{"active",active[4]}});
    uint16_t divider{}, ticks{};
    fprd(p,0x0400,2,&divider,"configure_watchdog",4000);
    mod.watchdog.divider = divider;
    fprd(p,0x0420,2,&ticks,"configure_watchdog",4000);
    mod.watchdog.ticks = ticks;
    uint32_t tick_ns = (uint32_t(divider) + 2) * 40;
    double ms = double(tick_ns) * ticks / 1e6;
    if (std::abs(ms - target) > 1) {
        uint64_t requested = uint64_t(target) * 1000000 / tick_ns;
        check(requested > 0 && requested <= UINT16_MAX, "EL4134 watchdog out of register range");
        mod.watchdog.ticks.reset();
        fpwr(p,0x0420,2,static_cast<uint32_t>(requested),"configure_watchdog",4000);
        fprd(p,0x0420,2,&ticks,"verify_watchdog",4000);
        mod.watchdog.ticks = ticks;
        ms = double(tick_ns) * ticks / 1e6;
    }
    check(ticks > 0 && std::abs(ms - target) <= 1, "EL4134 watchdog time readback failed");
    mapping["watchdogs_ms"].push_back(ms);
    if (watchdog.is_null() || ms > watchdog.get<double>()) watchdog = ms;
    parameters["modules/" + mod.id + "/watchdog_ms"] = static_cast<int>(std::lround(ms));
}

std::pair<WatchdogState,uint64_t> Hardware::Impl::watchdog_limit() const {
    auto aggregate = scanned ? WatchdogState::no_outputs : WatchdogState::unknown;
    uint64_t shortest = UINT64_MAX;
    for (const auto& mod : modules) {
        if (mod.type.kind == ModuleKind::unsupported) aggregate = WatchdogState::unknown;
        if (mod.type.kind != ModuleKind::ao) continue;
        const auto state = mod.watchdog.state();
        if (state == WatchdogState::disabled) return {state,0};
        if (state == WatchdogState::unknown) aggregate = state;
        else {
            shortest = (std::min)(shortest,mod.watchdog.timeout_ns());
            if (aggregate == WatchdogState::no_outputs) aggregate = WatchdogState::enabled;
        }
    }
    return {aggregate,aggregate == WatchdogState::enabled ? shortest : 0};
}

json Hardware::Impl::watchdog_readback() const {
    auto [state,minimum] = watchdog_limit();
    json rows = json::array();
    for (const auto& mod : modules) if (mod.type.kind == ModuleKind::ao) {
        const auto& wd = mod.watchdog;
        const auto module_state = wd.state();
        rows.push_back({{"module_id",mod.id},{"position",mod.position},{"state",watchdog_state_name(module_state)},
                        {"sm2_control",nullable(wd.control)},{"sm2_activation",nullable(wd.activation)},
                        {"divider",nullable(wd.divider)},{"ticks",nullable(wd.ticks)},
                        {"timeout_ns",module_state == WatchdogState::enabled ? json(wd.timeout_ns()) : json(nullptr)}});
    }
    return {{"state",watchdog_state_name(state)},{"min_timeout_ns",minimum ? json(minimum) : json(nullptr)},
            {"modules",std::move(rows)}};
}

void Hardware::Impl::configure(const json& config, const std::vector<double>& zero_drive,
                               const std::vector<double>& fail_drive) {
    owner_check();
    check(opened && scanned && !configured, "configure requires a fresh PREOP scan");
    const auto& top = config.at("topology");
    const auto& bus = config.at("hardware");
    const auto& configured_iface = bus.at("interface").get_ref<const std::string&>();
    check(!interface_name.empty() && _stricmp(interface_name.c_str(),configured_iface.c_str()) == 0 &&
          interface_name.size() == configured_iface.size(), "configuration belongs to another physical adapter");
    check(config.at("id").is_string() && !config.at("id").get_ref<const std::string&>().empty() &&
          top.at("bus_id") == config.at("id"), "configuration belongs to another bus");
    // Repeat discovery under this master's lock. The physical chain may have
    // changed while the operator reviewed the earlier descriptors.
    const auto previous = std::move(descriptors);
    discover("verify_identity",true);
    if (previous.size() != descriptors.size())
        throw IdentityVerificationError(IdentityVerificationFailure::changed,
            "从站数量与扫描时不同（" + std::to_string(previous.size()) + " → " +
            std::to_string(descriptors.size()) + "）");
    for (size_t i = 0; i < descriptors.size(); ++i)
        for (auto key : {"vendor","product","revision","alias","serial","pdo","port_links"}) {
            const auto& before = previous[i].at(key);
            const auto& after = descriptors[i].at(key);
            if (before == after) continue;
            const auto field = "从站 " + std::to_string(i+1) + " 的 " + key;
            const bool incomplete_pdo = before.is_object() && before.size() != after.size();
            if (before.is_null() || after.is_null() || incomplete_pdo)
                throw IdentityVerificationError(IdentityVerificationFailure::unreadable,
                                                "无法核对" + field + "，缺少可比较的读回值");
            throw IdentityVerificationError(IdentityVerificationFailure::changed,
                                            field + " 与扫描时不同，物理身份已变化");
        }
    configured = startup = true;
    zeros = zero_drive;
    check(zeros.size() == fail_drive.size(), "watchdog drive vector length mismatch");
    for (double v : zeros) dac_raw(v);
    for (double v : fail_drive) dac_raw(v);
    bind(top);
    period_ns = uint64_t(bounded(bus.at("period_ms").get<int>(),1,50,"period_ms")) * 1000000;
    receive_us = bounded(bus.value("receive_timeout_us",2000),100,20000,"receive_timeout_us");
    mapping = {{"ai",json::array()},{"ao",json::array()},{"sm2",json::array()},
               {"watchdogs_ms",json::array()},{"channels",top.at("channels")},{"fingerprint",top.at("fingerprint")}};
    const auto& options = config.at("modules");
    std::set<std::string> sync_modes;
    for (auto& mod : modules) {
        if (mod.type.kind == ModuleKind::coupler) continue;
        check_stop();
        json detail = {{"id",mod.id},{"position",mod.position},{"name",mod.type.name},
                       {"kind",mod.type.kind_name},{"sync_mode",0},{"supported_modes",1}};
        auto settings = options.value(mod.id,json::object());
        if (mod.type.kind == ModuleKind::ai || mod.type.kind == ModuleKind::ao) {
            configure_analog(mod,config,settings,fail_drive,detail);
            sync_modes.insert(parameters.at(mod.id + "/sync").get<std::string>());
            bool output = mod.type.kind == ModuleKind::ao;
            mapping[mod.type.kind_name].push_back(entries_json(output ? mod.outputs : mod.inputs));
        } else configure_typed(mod,settings);
        details.push_back(std::move(detail));
    }
    if (!sync_modes.empty()) parameters["hardware/sync"] = sync_modes.size() == 1 ? *sync_modes.begin() : "mixed";

    // SOEM's mapping API takes a bare pointer, with no capacity argument.
    // Each of Ibits/Obits is uint16_t. Reserve that full upper bound before
    // the mapper forms any pointers; validate exact images before the first PDO.
    image.resize(modules.size() * 2 * ((UINT16_MAX + 7u) / 8u));
    check_stop();
    m.ctx.manualstatechange = 1;
    drain_soem_errors();
    const auto map_started = monotonic_ns();
    const int size = ecx_config_map_group(&m.ctx,image.data(),0);
    ProcessImageReport report{size,image.size(),m.groups[0].Ibytes,m.groups[0].Obytes,map_started,monotonic_ns()};
    drain_soem_errors(&report.soem_errors);

    report.slaves.reserve(modules.size());
    const auto base = reinterpret_cast<uintptr_t>(image.data());
    const auto describe_direction = [&](const uint8_t* ptr, size_t bytes, size_t bits, unsigned startbit,
                                        const std::vector<PdoEntry>& fields) {
        const auto address = reinterpret_cast<uintptr_t>(ptr);
        std::optional<size_t> offset;
        if (address >= base && address-base <= image.size()) offset = address-base;
        return ImageDirection{image_bytes(fields),bytes,bits,startbit,offset};
    };
    for (const auto& mod : modules) {
        const auto& s = m.slaves[mod.position];
        auto input = describe_direction(s.inputs,s.Ibytes,s.Ibits,s.Istartbit,mod.inputs);
        auto output = describe_direction(s.outputs,s.Obytes,s.Obits,s.Ostartbit,mod.outputs);
        report.expected_bytes += input.expected_bytes + output.expected_bytes;
        report.slaves.push_back({mod.position,s.configadr,mod.type.name,mod.id,input,output});
    }
    const auto report_slot = setup_access_errors.size();
    const auto retain_report = [&] {
        if (report.failure || !report.soem_errors.empty())
            setup_access_errors.emplace(setup_access_errors.begin()+report_slot,std::move(report));
    };
    const auto reject_group = [&](const char* reason, const char* message) {
        report.failure = reason;
        throw std::runtime_error(std::string(message) + ": mapped " + std::to_string(size) +
            " bytes, expected " + std::to_string(report.expected_bytes) + ", capacity " + std::to_string(image.size()));
    };
    const auto mark_slave_failure = [&](const ImageSlave& slave, const char* direction, const char* reason) {
        report.failure = reason;
        report.failed_position = slave.position;
        report.failed_direction = direction;
    };
    const auto reject_slave = [&](const ImageSlave& slave, const char* direction, const char* reason,
                                  const std::string& message) {
        mark_slave_failure(slave,direction,reason);
        throw std::runtime_error("slave " + std::to_string(slave.position) + " " + slave.name +
                                 " " + direction + ": " + message);
    };
    const auto verify_direction = [&](const ImageSlave& slave, const ImageDirection& direction, const char* name) {
        if (!direction.size_matches())
            reject_slave(slave,name,"slave_size_mismatch","actual process image/PDO size mismatch: expected " +
                         std::to_string(direction.expected_bytes) + " bytes/" + std::to_string(direction.expected_bytes*8) +
                         " bits, mapped " + std::to_string(direction.actual_bytes) + " bytes/" +
                         std::to_string(direction.actual_bits) + " bits, start bit " + std::to_string(direction.start_bit));
        if (!direction.within_group(size_t(size)))
            reject_slave(slave,name,"slave_pointer_outside_group","SOEM process image pointer outside group");
    };
    const auto verify_mapping = [&](const ImageSlave& slave, const char* direction, uint16_t assignment,
                                    const std::vector<PdoEntry>& expected) {
        if (expected.empty()) return;
        std::vector<PdoEntry> actual;
        try { actual = read_mapping(slave.position,assignment,"configure_readback"); }
        catch (const std::runtime_error& e) {
            check_stop();
            mark_slave_failure(slave,direction,"pdo_assignment_unreadable");
            identity_unreadable(slave.position,"PDO 映射",e);
        }
        if (entries_json(actual) == entries_json(expected)) return;
        mark_slave_failure(slave,direction,"pdo_assignment_changed");
        throw IdentityVerificationError(IdentityVerificationFailure::changed,
            "从站 " + std::to_string(slave.position) + " 的 PDO 映射 " + hex(assignment,4) + " 在配置期间发生变化");
    };
    try {
        if (m.port.pdo_map_segment_overflow)
            reject_group("segment_table_full","SOEM process image exceeds its segment table capacity");
        if (size==0 && report.expected_bytes==0 && !m.groups[0].Ibytes && !m.groups[0].Obytes &&
            report.soem_errors.empty())
            reject_group("no_cyclic_process_data","confirmed topology has no cyclic process image to enter OP");
        if (size <= 0 || size_t(size) > image.size())
            reject_group("group_size_invalid","SOEM group process image size mismatch");
        const int required=ecv_pdo_frame_count(&m.groups[0],FALSE);
        if (required>EC_MAXBUF) {
            report.required_frames=required;
            reject_group("pdo_slot_capacity","SOEM cannot retain all frames in one ordinary PDO exchange");
        }
        for (auto& mod : modules) {
            const auto& slave = report.slaves.at(mod.position-1);
            verify_direction(slave,slave.input,"input");
            verify_direction(slave,slave.output,"output");
            // CoE mapping must still match the descriptor used to compile the codec.
            verify_mapping(slave,"input",0x1c13,mod.inputs);
            verify_mapping(slave,"output",0x1c12,mod.outputs);
            if (mod.type.kind == ModuleKind::ao) {
                int target = options.value(mod.id,json::object()).value("watchdog_ms",600);
                configure_watchdog(mod,bounded(target,10,20000,"watchdog_ms"));
            }
        }
        if (report.expected_bytes != size_t(size))
            reject_group("group_size_mismatch","unexpected unassigned group process data");
        const auto& group=m.groups[0];
        if (uint64_t(group.Obytes)+group.Ibytes!=size_t(size) ||
            (group.Obytes && group.outputs!=image.data()) ||
            (group.Ibytes && group.inputs!=image.data()+group.Obytes))
            reject_group("group_range_mismatch","SOEM input/output ranges do not match the mapped image");
        if (required<1) {
            report.required_frames=required;
            reject_group("invalid_segment_layout","SOEM segment ranges do not represent the mapped process image");
        }
    } catch (...) {
        retain_report();
        throw;
    }
    retain_report();
    cycle.expected_wkc = m.groups[0].outputsWKC*2 + m.groups[0].inputsWKC;
    check(cycle.expected_wkc > 0,"invalid expected process-data WKC");
    if (cycle.dc_enabled) {
        check(ecx_configdc(&m.ctx) != FALSE, "no usable DC clock");
        for (auto& mod : modules) if (dc_mode(mod.sync_mode)) {
            bool ai = mod.type.kind == ModuleKind::ai;
            unsigned generation = m.slaves[mod.position].eep_rev >> 16;
            int shift = ai && generation >= 18 ? -100000 : 0;
            uint32_t sync1 = ai ? (generation >= 18 ? 25000 : 5000) : 100000;
            ecx_dcsync01(&m.ctx,mod.position,TRUE,static_cast<uint32_t>(period_ns),sync1,shift);
            for (auto& detail : details) if (detail.at("position") == mod.position)
                detail["dc"] = {{"sync0_shift_ns",shift},{"sync1_delta_ns",sync1},{"cycle_ns",period_ns}};
        }
    }
    ready = true;
    state_request(EC_STATE_SAFE_OP);
    ecx_statecheck(&m.ctx,0,EC_STATE_SAFE_OP,2000000);
    if (!all_in(EC_STATE_SAFE_OP)) throw std::runtime_error(state_error("SAFEOP"));
    uint64_t next = 0;
    const auto zero_cycle = [&]() {
        check_stop();
        auto now = monotonic_ns();
        if (next > now) std::this_thread::sleep_for(std::chrono::nanoseconds(next-now));
        check_stop();
        exchange(zeros);
        int64_t phase = 0;
        if (cycle.dc_enabled && cycle.dc_present) {
            const int64_t period = static_cast<int64_t>(period_ns);
            const int64_t advance = (std::min)(period/4,int64_t{1000000});
            phase = ((cycle.dc_time_ns % period + advance + period + period/2) % period) - period/2;
        }
        next = cycle.send_ns + period_ns - phase;
    };
    const auto warm = monotonic_ns() + (cycle.dc_enabled ? 250000000ULL : 30000000ULL);
    do { zero_cycle(); } while (monotonic_ns() < warm);
    const auto watchdog_error = [&]() {
        ecx_readstate(&m.ctx);
        for (int p = 1; p <= m.count; ++p)
            if ((m.slaves[p].state & EC_STATE_ERROR) && m.slaves[p].ALstatuscode == 0x001b) return true;
        return false;
    };
    if (watchdog_error()) {
        state_request(EC_STATE_SAFE_OP | EC_STATE_ACK);
        ecx_statecheck(&m.ctx,0,EC_STATE_SAFE_OP,200000);
        zero_cycle();
    }
    state_request(EC_STATE_OPERATIONAL);
    const auto deadline = monotonic_ns() + 3000000000ULL;
    bool acknowledged_watchdog = false;
    do {
        zero_cycle();
        if (ecx_statecheck(&m.ctx,0,EC_STATE_OPERATIONAL,2000) == EC_STATE_OPERATIONAL &&
            cycle.zero_ack && all_in(EC_STATE_OPERATIONAL)) {
            for (const auto& mod : modules) {
                const auto& s = m.slaves[mod.position];
                const auto& row = top.at("modules").at(mod.position-1);
                json device = {{"name",s.name},{"vendor",hex(s.eep_man,8)},{"product",hex(s.eep_id,8)},
                               {"revision",hex(s.eep_rev,8)},{"state",hex(s.state,2)},{"al_status",hex(s.ALstatuscode,4)}};
                for (auto key : {"module_id","station_id","station_index","slot","position","slave_position","kind","label"})
                    device[key] = row.at(key);
                devices.push_back(std::move(device));
            }
            startup = false;
            return;
        }
        if (!acknowledged_watchdog && watchdog_error()) {
            acknowledged_watchdog = true;
            state_request(EC_STATE_SAFE_OP | EC_STATE_ACK);
            zero_cycle();
            state_request(EC_STATE_OPERATIONAL);
        }
    } while (monotonic_ns() < deadline);
    throw std::runtime_error(state_error("OP"));
}

const CycleData& Hardware::Impl::exchange(const std::vector<double>& drive, TraceExchange* trace,
                                          soem_pdo_trace_t* soem_trace, PdoEscRead* attached) {
    owner_check();
    evidence = {};
    cycle.zero_ack = false;
    cycle.dc_present = false;
    cycle.wkc = EC_NOFRAME;
    cycle.send_ns = cycle.receive_ns = 0;
    if (!opened || !ready || drive.size() != zeros.size()) throw std::invalid_argument("invalid PDO exchange");
    used_interlock_budget = false;
    for (auto& item : substitutes) item.zero_ack = false;
    const auto now = monotonic_ns();
    for (auto& mod : modules) {
        auto* output = m.slaves[mod.position].outputs;
        if (mod.type.kind == ModuleKind::ao) mod.codec->write_voltage(output,drive.data()+mod.first_channel);
        if (mod.type.kind == ModuleKind::counter) mod.codec->write_counter(output,now);
    }
    {
        const bool station_valid=attached && attached->position>0 && attached->position<=m.count;
        const auto* module=station_valid ? &modules[attached->position-1] : nullptr;
        AttachedEscBinding esc(m.port,attached,station_valid ? m.slaves[attached->position].configadr : 0,
                               module && module->type.kind==ModuleKind::ao ? &module->watchdog : nullptr);
        PortTraceBinding binding(m.port,soem_trace);
        const auto send_started = monotonic_ns();
        if (trace) { trace->send_begin_ns=send_started; trace->phases|=send_entered; }
        const int sent=ecx_send_processdata(&m.ctx);
        if (trace) {
            trace->send_end_ns=monotonic_ns(); trace->send_result=sent; trace->phases|=send_returned;
        }
        if (sent<=0) throw std::runtime_error("SOEM did not submit PDO process data");
        evidence.send_ns = cycle.send_ns = send_started;
        if (trace) { trace->receive_begin_ns=monotonic_ns(); trace->phases|=receive_entered; }
        cycle.wkc = ecx_receive_processdata(&m.ctx,receive_us);
        evidence.wkc = cycle.wkc;
        evidence.receive_ns = cycle.receive_ns = monotonic_ns();
        if (trace) {
            trace->receive_end_ns=cycle.receive_ns; trace->wkc=cycle.wkc; trace->phases|=receive_returned;
        }
    }
    cycle.dc_present = m.port.pdo_dc_valid!=0;
    cycle.dc_time_ns = cycle.dc_present ? m.dc_time : 0;
    const bool ack = cycle.wkc == cycle.expected_wkc;
    if (ack) last_acknowledged_send_ns = cycle.send_ns;
    cycle.zero_ack = ack && drive == zeros;
    for (auto& item : substitutes)
        item.zero_ack = ack && drive[item.channel] == zeros[item.channel];
    for (auto& mod : modules) {
        auto* input = m.slaves[mod.position].inputs;
        if (mod.type.kind == ModuleKind::ai)
            mod.codec->read_voltage(input,ack,cycle.ai.data()+mod.first_channel);
        if (mod.type.kind == ModuleKind::temperature || mod.type.kind == ModuleKind::counter)
            mod.codec->read_typed(input,ack,cycle.typed.data()+mod.first_channel);
    }
    evidence = {}; // The caller receives the completed CycleData directly.
    return cycle;
}

bool Hardware::Impl::sync_substitutes(const std::vector<uint8_t>& locked) {
    owner_check();
    if (!ready) { initial_locks = locked; return true; }
    check(locked.size() == zeros.size(), "manual zero mask size mismatch");
    for (auto& item : substitutes) {
        const bool target = locked.at(item.channel) != 0;
        if (item.locked == target) continue;
        if (used_interlock_budget) return false;
        check(item.zero_ack, "该输出尚无本轮零目标回执，禁止改变硬件替代值");
        const auto [state,minimum] = watchdog_limit();
        const auto now = monotonic_ns();
        check(state==WatchdogState::enabled && last_acknowledged_send_ns && now>=last_acknowledged_send_ns &&
              now-last_acknowledged_send_ns + 25'000'000 + period_ns < minimum,
              "输出看门狗余量不足，无法确认锁定替代值");
        // Before restoring a non-zero value, a partial write must also cause
        // close() to retry the zero substitute. A failed read is never an ACK.
        item.locked = false;
        item.verified_ns = 0;
        used_interlock_budget = true;
        checked_write(item.station,item.index,0x13,target ? item.zero_raw : item.normal_raw,2,5000);
        sdo(item.station,item.index,5,1,"interlock_readback",5000,0u);
        item.locked = target;
        item.verified_ns = monotonic_ns();
    }
    return true;
}

bool Hardware::zero_interlocks(const std::vector<uint8_t>& locked) {
    return impl_->sync_substitutes(locked);
}

std::vector<VerifiedSubstitute> Hardware::verified_substitutes() const {
    impl_->owner_check();
    std::vector<VerifiedSubstitute> values;
    values.reserve(impl_->substitutes.size());
    for (const auto& item : impl_->substitutes) {
        if (item.verified_ns)
            values.push_back({item.channel,item.locked ? item.zero_raw : item.normal_raw,item.verified_ns});
    }
    return values;
}

bool Hardware::Impl::close(bool safe) {
    owner_check();
    if (!opened) return false;
    startup = false;
    bool ack = false;
    for (auto& mod : modules) if (mod.codec) mod.codec->cancel_counters();
    if (safe && ready) {
        try {
            ack = exchange(zeros).zero_ack && all_in(EC_STATE_OPERATIONAL);
            if (ack && !substitutes.empty()) {
                const std::vector<uint8_t> locked(zeros.size(), 1);
                while (!sync_substitutes(locked)) {
                    if (!exchange(zeros).zero_ack) { ack=false; break; }
                }
            }
        }
        catch (...) { ack = false; }
    }
    if (m.count > 0) {
        try { state_request(EC_STATE_INIT); }
        catch (...) { ack = false; }
    }
    ecx_close(&m.ctx);
    opened = ready = false;
    lock.close();
    return ack;
}

Hardware::Hardware(std::string ifname, std::function<bool()> cancelled)
    : impl_(std::make_unique<Impl>(ifname,std::move(cancelled))) {}
Hardware::~Hardware() {
    if (impl_->opened) impl_->close(true);
}
json Hardware::scan() {
    impl_->owner_check();
    impl_->setup_access_errors.clear();
    return impl_->discover("discovery");
}
void Hardware::configure(const json& config, const std::vector<double>& zero_drive,
                         const std::vector<double>& bus_failure_drive) {
    impl_->owner_check();
    impl_->setup_access_errors.clear();
    check(impl_->opened && impl_->scanned && !impl_->configured, "configure requires a fresh PREOP scan");
    try { impl_->configure(config,zero_drive,bus_failure_drive); }
    catch (...) { impl_->close(true); throw; }
}
const CycleData& Hardware::exchange(const std::vector<double>& drive, TraceExchange* trace, soem_pdo_trace_t* soem_trace,
                                    PdoEscRead* attached) {
    return impl_->exchange(drive,trace,soem_trace,attached);
}
ExchangeEvidence Hardware::failed_exchange() const noexcept {
    if (impl_->owner != std::this_thread::get_id()) return {};
    return impl_->evidence;
}
void Hardware::set_timing(uint64_t period_ns, int receive_timeout_us) {
    impl_->owner_check();
    check(impl_->opened && impl_->ready, "timing update requires a configured master");
    check(period_ns >= 1000000 && period_ns <= 50000000 && period_ns % 1000000 == 0,
          "period must be an integer 1–50 ms");
    bounded(receive_timeout_us,100,20000,"receive_timeout_us");
    if (period_ns != impl_->period_ns) {
        check(!impl_->cycle.dc_enabled, "changing a DC period requires zero and reconnect");
        for (const auto& detail : impl_->details)
            check(period_ns >= detail.value("minimum_cycle_ns",uint64_t{0}), "period below device minimum");
    }
    impl_->period_ns = period_ns;
    impl_->receive_us = receive_timeout_us;
}
bool Hardware::close(bool safe) { return impl_->close(safe); }
void Hardware::request_counter(const std::string& id, int64_t value) {
    impl_->owner_check();
    check(impl_->opened && impl_->ready, "counter requires a configured master");
    for (auto& mod : impl_->modules) if (mod.type.kind == ModuleKind::counter) {
        for (unsigned i = 0; i < 2; ++i) if (id == mod.id + ":CNT" + std::to_string(i+1)) {
            mod.codec->request_counter(i,value,monotonic_ns());
            mod.cancel_reasons[i].clear();
            return;
        }
    }
    throw std::invalid_argument("unknown configured counter channel");
}
void Hardware::cancel_counters(const std::string& reason) {
    impl_->owner_check();
    for (auto& mod : impl_->modules) if (mod.type.kind == ModuleKind::counter && mod.codec) {
        for (unsigned i = 0; i < 2; ++i) {
            const auto phase = mod.codec->preset(i).phase;
            if (phase == PresetPhase::clear || phase == PresetPhase::set || phase == PresetPhase::release)
                mod.cancel_reasons[i] = reason;
        }
        mod.codec->cancel_counters();
    }
}
json Hardware::counter_status() const {
    impl_->owner_check();
    auto result = json::object();
    for (const auto& mod : impl_->modules) if (mod.type.kind == ModuleKind::counter && mod.codec) {
        for (unsigned i = 0; i < 2; ++i) {
            const auto& request = mod.codec->preset(i);
            if (request.phase == PresetPhase::idle) continue;
            json row = {{"state","pending"},{"value",request.value},{"error",""}};
            if (request.phase == PresetPhase::complete) {
                row["state"] = "complete";
                row["actual"] = request.actual;
            } else if (request.phase == PresetPhase::feedback_lost) {
                row["state"] = "failed";
                row["execution"] = "unknown";
                row["error"] = "预置请求已发送，计数反馈无效，设备执行结果未知。已撤销请求位。";
            } else if (request.phase == PresetPhase::cancelled || request.phase == PresetPhase::timed_out) {
                row["state"] = "failed";
                row["error"] = request.phase == PresetPhase::timed_out ? "计数预置回执超时，已撤销请求位" : mod.cancel_reasons[i];
            }
            result[mod.id + ":CNT" + std::to_string(i+1)] = std::move(row);
        }
    }
    return result;
}
json Hardware::describe() const {
    impl_->owner_check();
    return {{"devices",impl_->devices},{"hardware_details",impl_->details},{"mapping",impl_->mapping},
            {"parameter_values",impl_->parameters},{"expected_wkc",impl_->cycle.expected_wkc},
            {"watchdog",impl_->watchdog},{"watchdog_readback",impl_->watchdog_readback()},
            {"dc_enabled",impl_->cycle.dc_enabled}};
}
json Hardware::take_setup_access_errors() {
    impl_->owner_check();
    auto result = json::array();
    for (const auto& failure : impl_->setup_access_errors) {
        result.push_back(std::visit([](const auto& evidence) { return evidence.details(); },failure));
    }
    impl_->setup_access_errors.clear();
    return result;
}
json Hardware::attached_management_result(const PdoEscRead& r) {
    impl_->owner_check();
    const uint64_t now=monotonic_ns();
    const auto elapsed=[](uint64_t end,uint64_t start){return start && end>=start ? end-start : uint64_t{0};};
    const bool complete=r.status==PdoEscStatus::ok && r.wkc==1 && r.size>0 && size_t(r.size)<=r.bytes.size();
    const bool deferred=r.status==PdoEscStatus::deferred || r.status==PdoEscStatus::not_attempted;
    const bool late=now>r.deadline_ns || r.receive_ns>r.deadline_ns;
    const auto occurred=r.receive_ns ? r.receive_ns : now;
    const char* reason=r.reason ? r.reason : (deferred ? "not_attempted" : "attached_read_unknown");
    json result={{"position",r.position},{"station_address",r.station_address},{"address",r.address},{"sub",nullptr},
        {"size",r.size},{"queued_ns",r.queued_ns},{"deadline_ns",r.deadline_ns},{"deadline_missed",late},
        {"expected_budget_ns",0},{"transport","pdo_fprd"},{"shared_receive_timeout_us",impl_->receive_us},
        {"attempt_ns",r.attempt_ns},{"access_started_ns",r.send_ns ? json(r.send_ns) : json(nullptr)},
        {"send_ns",r.send_ns ? json(r.send_ns) : json(nullptr)},{"receive_ns",r.receive_ns ? json(r.receive_ns) : json(nullptr)},
        {"wait_ns",elapsed(r.send_ns ? r.send_ns : r.attempt_ns,r.queued_ns)},{"device_ns",elapsed(r.receive_ns,r.send_ns)},
        {"time_ns",occurred},{"total_ns",elapsed(occurred,r.queued_ns)},{"duration_ms",double(elapsed(occurred,r.attempt_ns))/1e6},
        {"raw_wkc",nullable(r.wkc)},{"expected_wkc",1},{"copied_ecat_bytes",nullable(r.captured)},
        {"pcap_caplen",nullable(r.caplen)},{"pcap_wirelen",nullable(r.wirelen)},
        {"declared_ecat_payload_bytes",nullable(r.declared)},{"actual_size",r.wkc ? json(r.size) : json(nullptr)},
        {"status",complete ? "ok" : deferred ? "deferred" : "error"},{"value",nullptr},{"error",nullptr}};
    if (complete) result["value"]=std::vector<uint8_t>(r.bytes.begin(),r.bytes.begin()+r.size);
    else {
        result["reason"]=reason;
        if (!deferred) {
            result["error"]=reason;
            result["access_errors"]=json::array({json{{"operation","FPRD"},{"stage","pdo_attached"},
                {"position",r.position},{"station_address",r.station_address},{"address",r.address},{"size",r.size},
                {"raw_wkc",nullable(r.wkc)},{"expected_wkc",1},{"occurred_ns",occurred},{"reason",reason}}});
        }
    }
    if (!deferred && r.position>0 && size_t(r.position)<=impl_->modules.size() && r.address>=0 &&
        r.address<=UINT16_MAX && r.size>0 && size_t(r.size)<=r.bytes.size()) {
        auto& module=impl_->modules[r.position-1];
        // Invalidate only touched fields on failure or expiration. The candidate
        // from the raw exchange remains separately available to urgent protection.
        if (module.type.kind==ModuleKind::ao && module.watchdog.observe(r.address,r.size,complete && !late ? r.bytes.data() : nullptr))
            result["watchdog_readback"]=impl_->watchdog_readback();
    }
    return result;
}

json Hardware::management_read(int position, int address, int sub, int size,
                               uint64_t queued_ns, uint64_t deadline_ns, bool maintenance) {
    impl_->owner_check();
    check(impl_->ready && impl_->opened, "management requires a configured master");
    bounded(position,1,impl_->m.count,"slave position");
    bounded(address,0,UINT16_MAX,"register address");
    bounded(sub,-1,UINT8_MAX,"SDO subindex");
    bounded(size,1,sub < 0 ? 16 : 4,"read length");
    const bool mailbox = sub >= 0;
    const auto started = monotonic_ns();
    const uint64_t reserve = mailbox ? 22000000 : 500000;
    json result = {{"position",position},{"address",address},{"sub",mailbox ? json(sub) : json(nullptr)},
                   {"size",size},{"queued_ns",queued_ns},{"deadline_ns",deadline_ns},{"expected_budget_ns",reserve},
                   {"wait_ns",started >= queued_ns ? started-queued_ns : 0},{"device_ns",0},
                   {"value",nullptr},{"error",nullptr}};
    const auto before = monotonic_ns();
    const bool fits = deadline_ns >= before && deadline_ns-before >= reserve;
    const auto [wd_state,minimum] = impl_->watchdog_limit();
    const uint64_t last_ack = impl_->last_acknowledged_send_ns;
    const uint64_t elapsed = last_ack && before >= last_ack ? before - last_ack : UINT64_MAX;
    const bool watchdog_fits = wd_state == WatchdogState::no_outputs ||
        (wd_state == WatchdogState::enabled && elapsed < minimum &&
         reserve + impl_->period_ns < minimum-elapsed);
    if (maintenance && !impl_->cycle.zero_ack) {
        result["status"] = "error";
        result["error"] = "维护读取需要当前已回执的校准零值";
    } else if (!fits) {
        result["status"] = mailbox && !maintenance ? "needs_maintenance" : "deferred";
    } else if (mailbox && !watchdog_fits) {
        result["status"] = maintenance ? "deferred" : "needs_maintenance";
        result["error"] = "AO 看门狗的已确认剩余时间不足以容纳 SDO 和下个 PDO 周期";
    } else {
        result["access_started_ns"] = before;
        result["wait_ns"] = before >= queued_ns ? before-queued_ns : 0;
        try {
            if (mailbox) {
                auto value = impl_->sdo(static_cast<uint16_t>(position),static_cast<uint16_t>(address),
                                        static_cast<uint8_t>(sub),size,maintenance ? "maintenance" : "management",2000);
                result["device_ns"] = monotonic_ns()-before;
                result["value"] = value;
            } else {
                std::array<uint8_t,16> bytes{};
                impl_->fprd(static_cast<uint16_t>(position),static_cast<uint16_t>(address),size,bytes.data(),
                            maintenance ? "maintenance" : "management",500);
                result["device_ns"] = monotonic_ns()-before;
                auto& mod = impl_->modules[position-1];
                if (mod.type.kind == ModuleKind::ao && mod.watchdog.observe(address,size,bytes.data()))
                    result["watchdog_readback"] = impl_->watchdog_readback();
                result["value"] = json::array();
                for (int i = 0; i < size; ++i) result["value"].push_back(bytes[i]);
            }
            result["status"] = "ok";
        } catch (const std::exception& e) {
            if (auto failure = dynamic_cast<const DeviceAccessError*>(&e))
                result["access_errors"] = json::array({failure->failure.details()});
            auto& mod = impl_->modules[position-1];
            if (!mailbox && mod.type.kind == ModuleKind::ao && mod.watchdog.observe(address,size,nullptr))
                result["watchdog_readback"] = impl_->watchdog_readback();
            result["device_ns"] = monotonic_ns()-before;
            result["status"] = "error";
            result["error"] = e.what();
        }
    }
    const auto end = monotonic_ns();
    result["time_ns"] = end;
    result["duration_ms"] = double(end-started)/1e6;
    result["total_ns"] = end >= queued_ns ? end-queued_ns : 0;
    result["deadline_missed"] = end > deadline_ns;
    return result;
}
} // namespace viewer
