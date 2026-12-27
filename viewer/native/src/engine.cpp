#include "engine.hpp"
#include "trace.hpp"
#include "control.hpp"
#include "sample.hpp"

#include <windows.h>
#include <bcrypt.h>

#include <algorithm>
#include <array>
#include <cmath>
#include <deque>
#include <limits>
#include <map>
#include <stdexcept>
#include <utility>

#ifdef interface
#undef interface
#endif

namespace viewer {
namespace {

constexpr uint64_t ms = 1'000'000, second = 1000 * ms;
constexpr uint64_t lease_timeout = 2 * second;
constexpr uint64_t watchdog_read_max_age = 10 * second;
constexpr uint64_t deferred_report_interval = 500 * ms;
constexpr char waiting_for_zero_cycles[] = "等待连续有效的零输出周期";
constexpr size_t ledger_capacity = 256, history_epochs = 4;

struct SetupAccessError : std::runtime_error {
    SetupAccessError(const char* message, json report)
        : std::runtime_error(message), report(std::move(report)) {}
    json report;
};

void require(bool condition, const std::string& error) {
    if (!condition) throw std::invalid_argument(error);
}
void require(bool condition, const char* error) {
    if (!condition) throw std::invalid_argument(error);
}

int integer(const json& object, const char* key, int lo, int hi, int fallback) {
    if (!object.contains(key)) return fallback;
    const auto& field = object.at(key);
    require(field.is_number_integer() && field >= lo && field <= hi, std::string("invalid ") + key);
    return field.get<int>();
}

std::string new_epoch() {
    std::array<unsigned char,16> bytes;
    if (BCryptGenRandom(nullptr, bytes.data(), ULONG(bytes.size()), BCRYPT_USE_SYSTEM_PREFERRED_RNG) < 0)
        throw std::runtime_error("无法创建连接代次");
    static constexpr char digits[] = "0123456789abcdef";
    std::string epoch;
    for (const auto b : bytes) { epoch += digits[b >> 4]; epoch += digits[b & 15]; }
    return epoch;
}

using Digest = std::array<unsigned char,32>;
Digest fingerprint(const json& frame) {
    const auto bytes = frame.dump();
    Digest result;
    if (BCryptHash(BCRYPT_SHA256_ALG_HANDLE, nullptr, 0,
                   reinterpret_cast<PUCHAR>(const_cast<char*>(bytes.data())), ULONG(bytes.size()),
                   result.data(), ULONG(result.size())) < 0) throw std::runtime_error("命令摘要失败");
    return result;
}

json identity(const Scope& s) {
    return {{"run_id",s.run_id},{"bus_id",s.bus_id},{"connection_epoch",s.connection_epoch}};
}

bool same_hardware(const json& topology, const json& actual) {
    if (!topology.value("confirmed",false) || !topology.at("issues").empty() ||
        !actual.is_array() || actual.empty() || !topology.contains("modules") ||
        topology.at("modules").size() != actual.size()) return false;
    for (size_t i = 0; i < actual.size(); ++i) {
        const auto& found = actual.at(i);
        const auto& saved = topology.at("modules").at(i);
        if (!found.at("issues").empty() || found.at("kind") == "unsupported") return false;
        for (const char* key : {"position","vendor","product","revision","serial","alias","pdo","kind",
                                "port_links","channel_count"})
            if (!saved.contains(key) || saved.at(key) != found.at(key)) return false;
    }
    return true;
}

struct Observation {
    std::array<uint8_t,1000> window{};
    std::array<unsigned,3> count{};
    size_t head = 0, used = 0;
    uint64_t first = 0, consecutive = 0, latest = 0;
    bool stable = false;

    void observe(uint8_t validity, uint64_t now) noexcept {
        if (used == window.size()) --count[window[head]];
        else ++used;
        window[head] = validity;
        ++count[validity];
        head = (head + 1) % window.size();
        latest = now;
        if (validity == 1) {
            if (!consecutive++) first = now;
        } else first = consecutive = 0;
        stable = consecutive >= 100 && now - first >= 100 * ms;
    }
    json stats() const {
        return {{"valid",count[1]},{"invalid",count[0]},{"unknown",count[2]},{"ready",stable},
                {"observed",used},{"window_size",window.size()},{"consecutive",consecutive},
                {"duration_ns",consecutive ? latest-first : 0}};
    }
};

struct Key { std::string epoch; uint64_t id; };
struct Record {
    uint64_t id;
    Digest digest;
    std::string state = "started";
    std::string result; // bounded serialized immutable reply for QUERY/duplicate.
    std::string retired_scope;
};
struct Ledger {
    std::string epoch;
    uint64_t high_water = 0;
    std::deque<Record> records;
    size_t stored_bytes = 0;
    Record* find(uint64_t id) {
        for (auto& entry : records) if (entry.id == id) return &entry;
        return nullptr;
    }
    bool evict() {
        auto it = std::find_if(records.begin(),records.end(),[](const Record& r){return r.state == "final";});
        if (it == records.end()) return false;
        stored_bytes -= it->result.size();
        records.erase(it);
        return true;
    }
};

struct Pending {
    Key key;
    uint64_t generation, deadline;
    std::string action, counter;
    std::string card;
    std::vector<size_t> outputs;
};

struct Read {
    int position, address, sub, size;
    std::string category, field, path;
    size_t group = 0, part = 0;
};
using JsonRef = std::shared_ptr<const json>;
JsonRef freeze(json value) { return std::make_shared<const json>(std::move(value)); }

bool same_deferred(const json& a, const json& b) {
    for (const auto key : {"status","part_index","read_round","reason","error","raw_wkc","raw_value",
                           "freshness","last_success_ns","deadline_missed","watchdog_readback",
                           "verified_watchdog_timeout_ns","maintenance_pending"}) {
        const auto left = a.find(key), right = b.find(key);
        if ((left == a.end()) != (right == b.end()) || (left != a.end() && *left != *right)) return false;
    }
    return true;
}

struct DeferredBatch {
    uint64_t count = 0, first_cycle = 0, last_cycle = 0, first_ns = 0, last_ns = 0, max_lateness = 0;
    uint64_t changes = 0;
    JsonRef last;

    void add(JsonRef details, uint64_t cycle, uint64_t occurred, bool repeat) {
        if (!count) { first_cycle = cycle; first_ns = occurred; }
        else if (!repeat && !same_deferred(*last,*details)) ++changes;
        ++count; last_cycle = cycle; last_ns = occurred;
        max_lateness = std::max(max_lateness,details->at("lateness_ns").get<uint64_t>());
        last = std::move(details);
    }
    json summary() const {
        json result = {{"count",count},{"first_cycle_seq",first_cycle},{"last_cycle_seq",last_cycle},
            {"first_occurred_ns",first_ns},{"last_occurred_ns",last_ns},{"max_lateness_ns",max_lateness},
            {"signature_changes",changes}};
        for (const auto key : {"path","field","category","position","part_index","address","read_round",
                               "reason","error","raw_wkc","raw_value","freshness","deadline_missed"}) {
            if (const auto value = last->find(key); value != last->end()) result[key] = *value;
        }
        return result;
    }
};

struct ReadGroup {
    size_t count = 0, next_part = 0;
    uint64_t due = 0, updated = 0, round = 1, retry_after = 0;
    uint64_t first_part_ns = 0;
    bool maintenance = false;
    json values = json::array(), last_values = nullptr;
    // One slot per registered register/subindex. Never retain a list of retries.
    std::vector<DeferredBatch> deferred;
    uint64_t pending_events = 0, report_due = 0, event_cycle = 0, event_ns = 0;
    JsonRef event;
};
struct ReadSelection {
    size_t index, part;
    uint64_t cycle, round;
    TraceEpoch epoch;
};
struct ReadOutcome {
    json details;
    uint64_t occurred_ns;
    const char* fault_message = nullptr;
    const char* fault_cause = nullptr;
};
struct ReadHazard {
    const char* message = nullptr;
    const char* cause = nullptr;
};
struct AttachedFaultEvidence {
    PdoEscRead read;
    uint64_t round;
    size_t part;
    const char* cause;
    const char* stop_cause;
    bool priority;
};

bool recognized_al(unsigned al_status) {
    const auto state = al_status & 15;
    return state==1 || state==2 || state==3 || state==4 || state==8;
}

ReadHazard trusted_read_hazard(const PdoEscRead& read, uint64_t watchdog_required_ns, bool fresh_watchdog_round) {
    if (read.status!=PdoEscStatus::ok || read.wkc!=1 || !read.send_ns || !read.receive_ns) return {};
    if (read.address==0x0130 && read.size==6) {
        const auto al = unsigned(read.bytes[0]) | unsigned(read.bytes[1]) << 8;
        const auto code = unsigned(read.bytes[4]) | unsigned(read.bytes[5]) << 8;
        if (recognized_al(al) && ((al & 31)!=8 || code))
            return {"从站退出 OP 或报告 AL 错误","link_fault"};
    }
    if (read.verified_watchdog_timeout_ns && (!*read.verified_watchdog_timeout_ns ||
            (fresh_watchdog_round && *read.verified_watchdog_timeout_ns<watchdog_required_ns)))
        return {"运行中输出看门狗未启用或不足以覆盖容错窗口","watchdog_changed"};
    return {};
}

json attached_fault_details(const AttachedFaultEvidence& evidence) {
    const auto& read = evidence.read;
    const bool received = read.status==PdoEscStatus::ok && read.wkc==1 && read.send_ns && read.receive_ns &&
        read.size>0 && size_t(read.size)<=read.bytes.size();
    return {{"transport","pdo_fprd"},{"cause",evidence.cause},{"position",read.position},
            {"station_address",read.station_address},{"address",read.address},{"size",read.size},
            {"read_round",evidence.round},{"part_index",evidence.part},
            {"send_ns",read.send_ns},{"return_ns",read.receive_ns},{"deadline_ns",read.deadline_ns},
            {"priority_at_read",evidence.priority},{"return_after_deadline",read.receive_ns ? json(read.receive_ns>read.deadline_ns) : json(nullptr)},
            {"return_lateness_ns",read.receive_ns ? json(read.receive_ns-std::min(read.receive_ns,read.deadline_ns)) : json(nullptr)},
            {"raw_wkc",read.wkc ? json(*read.wkc) : json(nullptr)},
            {"raw_value",received ? json(std::vector<uint8_t>(read.bytes.begin(),read.bytes.begin()+read.size)) : json(nullptr)},
            {"watchdog_timeout_ns",read.verified_watchdog_timeout_ns ? json(*read.verified_watchdog_timeout_ns) : json(nullptr)}};
}

bool watchdog_round_expired(const Read& job, const ReadGroup& group, uint64_t now) {
    return job.field=="watchdog_ms" && group.next_part && group.first_part_ns &&
           now >= group.first_part_ns && now-group.first_part_ns >= watchdog_read_max_age;
}

void restart_read_round(ReadGroup& group, uint64_t now) {
    group.values = json::array();
    group.next_part = 0;
    group.first_part_ns = 0;
    ++group.round;
    group.due = now;
    group.retry_after = 0;
}
json unattempted_management(const Read& job, uint64_t queued, uint64_t deadline, uint64_t now,
                            const char* error = nullptr) {
    return {{"status",error ? "error" : "unavailable"},{"error",error ? json(error) : json(nullptr)},
            {"value",nullptr},{"position",job.position},{"address",job.address},
            {"sub",job.sub<0 ? json(nullptr) : json(job.sub)},{"size",job.size},{"queued_ns",queued},
            {"deadline_ns",deadline},{"time_ns",now},{"wait_ns",now >= queued ? now-queued : 0},
            {"device_ns",error ? json(nullptr) : json(0)}};
}
struct FaultRegister {
    const char* field;
    int address, size;
};
struct FaultRead {
    int position;
    FaultRegister reg;
};
constexpr size_t fault_read_limit = 32;
constexpr uint64_t fault_read_window = 20 * ms, fault_item_window = 2 * ms;

struct FaultAttempt {
    uint64_t started_ns = 0, deadline_ns = 0, returned_ns = 0;
    json result;
};
struct FaultSnapshot {
    uint64_t started_ns = 0, deadline_ns = 0, finished_ns = 0;
    const char* stop_reason = nullptr;
    bool priority = false;
    size_t attempted = 0;
    std::array<FaultAttempt,fault_read_limit> attempts;
};
struct Scaling { bool enabled; double v1, y1, slope; };
struct Watchdog {
    int position;
    uint64_t timeout_ns, timer_read_ns, sm_read_ns;
    bool sm_enabled = true;
};

const char* receipt_name(SampleReceipt r) {
    switch (r) {
    case SampleReceipt::acknowledged: return "acknowledged";
    case SampleReceipt::pending: return "pending";
    case SampleReceipt::not_requested: return "not_requested";
    default: return "unknown";
    }
}
struct DeferredCounters {
    uint64_t observed = 0, coalesced = 0, reported = 0, retired = 0;
    JsonRef last_unreported_epoch = freeze(nullptr);
    json render() const {
        return {{"observed",observed},{"coalesced",coalesced},{"reported",reported},
                {"pending",observed-reported-retired},{"unreported_at_rotation",retired},
                {"last_unreported_epoch",*last_unreported_epoch}};
    }
};

// Only these owned values and immutable revisions cross the owner/writer boundary.
// The SOEM device, event queues, live Control, command ledger and clock stay in Impl.
struct StatusFields {
    Scope scope;
    std::vector<double> last_request, last_ack_targets, effective_ack_targets, safety_targets;
    Observation observation;
    std::string connection = "DISCONNECTED", health = "NORMAL", intent = "manual_disconnect";
    std::string reason, last_error, interface_name, zero_status = "等待连接";
    uint64_t output_generation_floor = 0;
    int expected = 0;
    SampleReceipt safety = SampleReceipt::not_requested;
    JsonRef config = freeze(nullptr), discovery = freeze(json::array()), hardware = freeze(json::object());
    JsonRef watchdog_readback = freeze(nullptr), protection = freeze(nullptr);
    std::map<std::string,JsonRef> management_status;
    DeferredCounters deferred_counts;
    SampleHeader last;
    bool desired = false, dc_enabled = false;
    bool interlock_pending = false;
    uint64_t period = 10 * ms, seq = 0, scheduled = 0, missed = 0, bad_since = 0;
    uint64_t ack_seq = 0, effective_ack_seq = 0, safety_seq = 0, emergency = 0, retry_at = 0;
    uint64_t event_seq = 0, lost_events = 0, lost_results = 0, lost_status = 0, drops = 0;
    uint64_t errors = 0, connection_errors = 0, session = 0, bad = 0, status_cost = 0;
    uint64_t last_status_drop_event = 0, last_status_drop_cycle = 0;
    uint64_t status_capture_failures = 0;
    std::string last_status_drop_epoch;
    int64_t dc_error = 0;
    explicit StatusFields(Scope s) : scope(std::move(s)) {}

    json cycle_identity(uint64_t n) const {
        if (!n) return nullptr;
        auto v = identity(scope); v["cycle_seq"] = n; return v;
    }
    json confirmation(bool ordinary = false) const {
        const bool latest_is_safety = !ordinary && safety_seq && seq == safety_seq;
        uint64_t ack = ordinary ? ack_seq : effective_ack_seq;
        return {{"requested",seq ? json(latest_is_safety ? safety_targets : last_request) : json(nullptr)},
                {"attempt_cycle",cycle_identity(seq)},
                {"last_ack",ack ? json(ordinary ? last_ack_targets : effective_ack_targets) : json(nullptr)},
                {"last_ack_cycle",cycle_identity(ack)},{"state",receipt_name(latest_is_safety ? safety : last.output)},
                {"safety_requested",!ordinary && safety_seq ? json(safety_targets) : json(nullptr)},
                {"safety_cycle",cycle_identity(ordinary ? 0 : safety_seq)},
                {"safety_state",receipt_name(ordinary ? SampleReceipt::not_requested : safety)}};
    }
};

struct StatusSnapshot : StatusFields {
    ControlSnapshot controls;
    bool connected, is_ready;
    uint64_t now, assembly_failures, revision;
    std::vector<VerifiedSubstitute> substitute_reads;
    json render() const;
};

} // namespace

struct Engine::Impl : StatusFields {
    EnginePort& port;
    TraceEpoch current_trace_epoch{};
    const size_t payload_limit;
    DeviceFactory make_device;
    std::function<uint64_t()> clock;
    Control control;
    std::unique_ptr<BusDevice> bus;
    std::deque<Ledger> ledgers;
    Ledger retired{"retired-protection"};
    std::optional<Pending> pending;
    std::deque<Pending> protections;
    json shutdown_data;
    bool shutdown_was_online = false, shutdown_close_started = false;
    JsonRef shutdown_protection;
    std::optional<AttachedFaultEvidence> shutdown_read;
    std::vector<Read> reads;
    std::vector<ReadGroup> groups;
    std::vector<FaultRead> fault_reads;
    size_t read_cursor = 0;
    std::vector<SampleAi> ai;
    std::vector<SampleAo> ao;
    std::vector<SampleTyped> typed;
    std::vector<Scaling> scaling;
    std::vector<Watchdog> watchdogs;
    std::vector<uint8_t> reachable;
    uint64_t min_watchdog = 0, watchdog_refreshed = 0;
    bool watchdog_known = true;
    std::vector<uint8_t> bytes;
    bool stopped = false, handshook = false, need_zero = false;
    std::vector<uint8_t> lock_mask;
    void capture_locks() {
        for (size_t i=0; i<lock_mask.size(); ++i)
            lock_mask[i] = control.zero_interlocked(i) ? 1 : 0;
    }
    bool autoreconnect = true, dirty_samples = false;
    uint64_t birth, next = 0, next_notify = 0, next_status = 0;
    uint64_t good_since = 0, last_good = 0;
    uint64_t last_send = 0;
    uint64_t safety_send = 0, safety_receive = 0;
    int32_t safety_wkc = 0;
    bool safety_wkc_known = false;
    uint64_t scope_opened = 0;
    uint64_t active_deadline = 0, active_generation = 0;
    bool waiting_hello = false;
    mutable uint64_t status_revision = 0; // Single owner, globally increasing within this run.
    uint64_t next_management = 0;
    uint64_t next_deferred_report = UINT64_MAX;
    uint64_t management_cost = 0, command_cost = 0, max_bad_time = 500 * ms;
    unsigned max_bad = 10, retry_index = 0;
    int64_t dc_integral = 0;

    Impl(Scope s, EnginePort& p, size_t slot, DeviceFactory factory, std::function<uint64_t()> timer)
        : StatusFields(std::move(s)), port(p), payload_limit(slot > slot_header_bytes ? slot-slot_header_bytes : 0),
          make_device(std::move(factory)), clock(std::move(timer)), birth(clock()) {
        ledgers.push_back({scope.connection_epoch});
    }
    bool online() const { return bus && connection == "OP"; }
    bool ready(uint64_t now) const { return online() && !interlock_pending && health == "NORMAL" && good_since && now-good_since >= second; }
    bool lease_ok(uint64_t now) const {
        auto stamp = port.lease_ns();
        return stamp && (stamp >= now || now-stamp < lease_timeout);
    }
    const char* stop_reason(uint64_t now) const {
        if (!port.parent_alive()) return "parent_exit";
        if (port.stop_requested()) return "requested";
        if (port.disconnected()) return "ipc_disconnected";
        if (!handshook && now-birth >= 10*second) return "handshake_timeout";
        if (waiting_hello && !port.ready() && now-scope_opened >= 10*second) return "epoch_handshake_timeout";
        if (handshook && !lease_ok(now)) return "service_lease_lost";
        return nullptr;
    }
    bool interrupted(uint64_t now) const { return stop_reason(now) || port.emergency_generation() != emergency; }
    bool interrupted() const { return interrupted(clock()); }
    bool command_expired() const {
        return active_deadline && (clock()>=active_deadline || port.write_generation()!=active_generation);
    }
    bool emit(const char* name, json details, uint64_t occurred, uint64_t anchor = 0) {
        auto p = identity(scope);
        p.update(json{{"event_version",1},{"event_seq",++event_seq},{"occurred_ns",occurred},
                      {"cycle_seq",anchor ? json(anchor) : json(nullptr)},{"name",name},{"details",std::move(details)}});
        if (!port.send({FrameKind::event,std::move(p)})) {
            if (std::string_view(name) == "status") ++lost_status;
            else ++lost_events;
            return false;
        }
        return true;
    }
    StatusSnapshot capture_status(uint64_t now) const;
    void publish_status(uint64_t now);
    json status() const;
    Ledger* ledger(const std::string& epoch) {
        for (auto& l : ledgers) if (l.epoch == epoch) return &l;
        return nullptr;
    }
    Record* lookup(const Key& key) {
        if(auto* l=ledger(key.epoch)) return l->find(key.id);
        auto* row=retired.find(key.id);
        return row && row->retired_scope==key.epoch ? row : nullptr;
    }
    void reply(const Key& key, const std::string& state, json result) {
        auto p = identity(scope);
        p["connection_epoch"] = key.epoch; p["command_id"] = key.id; p["state"] = state; p["result"] = std::move(result);
        if (!port.send({FrameKind::result,std::move(p)})) ++lost_results;
    }
    static json response(const char* outcome, const std::string& error, json data = nullptr,
                         json setup_evidence = nullptr) {
        json receipt = {{"ok",error.empty()},{"outcome",outcome},{"error",error.empty() ? json(nullptr) : json(error)},
                        {"result",std::move(data)}};
        // Setup evidence belongs to this command, outside the live status snapshot.
        if (!setup_evidence.is_null()) receipt["setup_evidence"] = std::move(setup_evidence);
        return receipt;
    }
    void finish(const Key& key, json result) {
        auto* l = ledger(key.epoch);
        if (!l) l = &retired;
        if (!l || !l->find(key.id)) throw std::logic_error("active command ledger missing");
        auto encoded = result.dump();
        if (encoded.size() > 3*1024*1024) {
            result = response("unknown","命令结果超出可查询范围");
            encoded = result.dump();
        }
        while (l->stored_bytes + encoded.size() > 8*1024*1024 && l->evict()) {}
        auto* record = l->find(key.id);
        record->state = "final"; record->result = std::move(encoded); l->stored_bytes += record->result.size();
        reply(key,"final",std::move(result));
    }
    void end_pending(const char* outcome, const std::string& error, json data = nullptr, json setup_evidence = nullptr) {
        if (!pending) return;
        auto item = std::move(*pending);
        pending.reset();
        if (!item.counter.empty() && !error.empty() && bus) bus->cancel_counters(error);
        finish(item.key,response(outcome,error,std::move(data),std::move(setup_evidence)));
    }
    void end_protections(bool ok, const std::string& error);
    std::vector<size_t> affected_outputs(const std::string& action, const json& args) const;
    void rotate() {
        require(!pending && protections.empty(),"scope changed with a pending PDO");
        flush_deferred(clock(),true);
        const auto outstanding = deferred_counts.observed-deferred_counts.reported-deferred_counts.retired;
        auto undelivered = outstanding ? freeze(unreported_deferred()) : JsonRef{};
        if (dirty_samples) { port.notify_samples(); dirty_samples = false; }
        auto s = scope; s.connection_epoch = new_epoch(); port.change_scope(s); scope = std::move(s);
        if (outstanding) {
            deferred_counts.last_unreported_epoch = std::move(undelivered);
            deferred_counts.retired += outstanding;
        }
        next_deferred_report = UINT64_MAX;
        // new_epoch() returns exactly 32 hexadecimal digits; the initial epoch is stored in metadata.
        std::copy_n(scope.connection_epoch.data(),current_trace_epoch.size(),current_trace_epoch.begin());
        waiting_hello = !port.ready(); scope_opened = clock();
        ledgers.push_back({scope.connection_epoch});
        if (ledgers.size() > history_epochs+1) {
            retired.high_water = std::max(retired.high_water,ledgers.front().high_water);
            ledgers.pop_front();
        }
        seq = scheduled = missed = ack_seq = effective_ack_seq = safety_seq = last_send = last_good = good_since = bad_since = bad = 0;
        output_generation_floor = 0;
        safety_send=safety_receive=0; safety_wkc_known=false; safety_wkc=0;
        observation = {}; last = {}; safety = SampleReceipt::not_requested; protection = freeze(nullptr);
        dc_error = dc_integral = 0;
        expected = 0; dc_enabled = false; management_cost = command_cost = 0;
        watchdogs.clear(); min_watchdog=watchdog_refreshed=0; watchdog_known=true;
        management_status.clear(); reads.clear(); groups.clear(); fault_reads.clear(); read_cursor = 0;
        next_status = 0;
    }
    void apply_config(const json& candidate, bool live);
    void build_reads();
    json connect(const std::string& interface);
    void enter_op();
    json scan(const std::string& interface);
    void schedule_retry();
    void safe_close(bool safe, json* setup_errors = nullptr);
    json report_setup_access(const char* operation, const char* error = nullptr);
    json fail_connect_setup(const char* operation, const std::exception& error);
    void zero(const std::string& why);
    void shutdown(std::string cause);
    void fault(const std::string& message, const char* cause, uint64_t occurred, uint64_t anchor,
               bool pending_acknowledged = false, const AttachedFaultEvidence* attached = nullptr);
    void capture_fault_snapshot(FaultSnapshot& snapshot);
    json fault_snapshot_details(FaultSnapshot& snapshot) const;
    json safety_exchange(const char* kind, bool track = true);
    void handle(const Frame& f, uint64_t now);
    void execute(const Key&, const json& command, uint64_t now);
    std::optional<ReadSelection> cycle(uint64_t now, TraceStep* trace, soem_pdo_trace_t* soem_trace);
    void encode_channels(const CycleData* data, bool ok);
    std::optional<ReadSelection> select_management(uint64_t now);
    bool current_management(const ReadSelection& selection) const;
    bool management_reachable(const Read& job) const;
    ReadOutcome apply_management(const Read& job, json result, uint64_t occurred, bool attached = false);
    void publish_management(const Read& job, ReadOutcome result, uint64_t anchor, bool ordinary);
    void report_management(ReadGroup& group, uint64_t now);
    void flush_deferred(uint64_t now, bool all);
    json unreported_deferred() const;
    void read_one(const Read& job, uint64_t deadline, bool maintenance);
    json maintenance(const json& args, uint64_t deadline);
    uint64_t step(TraceStep* trace, soem_pdo_trace_t* soem_trace);
};

json StatusSnapshot::render() const {
    auto out = controls.render();
    out.update(identity(scope));
    const json top = config->is_object() ? config->at("topology") : json::object();
    auto management = json::object();
    for (const auto& [category, item] : management_status) management[category] = *item;
    out.update(json{{"mode","LIVE"},{"connection",connection},{"health",health},
        {"reason",is_ready && reason == waiting_for_zero_cycles ? "" : reason},
        {"last_error",last_error},{"zero",zero_status},{"ready",is_ready},{"cycle_seq",seq},{"session",session},
        {"scheduled_seq",scheduled},{"missed_slots",missed},{"missed",missed},{"period_ms",period/ms},
        {"bus_name",config->is_object() ? config->value("name",std::string()) : ""},{"interface",interface_name},
        {"topology",top},{"channels",top.value("channels",json::object())},{"fingerprint",top.value("fingerprint","")},
        {"discovery",*discovery},{"devices",hardware->value("devices",json::array())},
        {"mapping",hardware->value("mapping",json::object())},{"hardware_details",hardware->value("hardware_details",json::array())},
        {"watchdog_ms",hardware->value("watchdog",json(nullptr))},{"dc_enabled",dc_enabled},
        {"watchdog_readback",*watchdog_readback},
        {"parameter_readback",{{"values",hardware->value("parameter_values",json::object())},{"connected",connected}}},
        {"expected_wkc",expected ? json(expected) : json(nullptr)},
        {"wkc",last.flags & sample_wkc_present ? json(last.wkc) : json(nullptr)},{"errors",errors},
        {"event_seq",event_seq},{"lost_events",lost_events},{"lost_results",lost_results},
        {"dropped",lost_status+assembly_failures+status_capture_failures},
        {"source_drops",drops},{"emergency_seq",emergency},{"output_generation_floor",output_generation_floor},
        {"recovery_intent",intent},{"desired_connected",desired},
        {"reconnect_at_ns",retry_at},{"connection_errors",connection_errors},{"recovery",observation.stats()},
        {"bad_count",bad},{"bad_duration_ms",bad ? double(now-bad_since)/ms : 0},
        {"zero_interlock_pending",interlock_pending},
        {"management_status",std::move(management)},{"management_deferred_events",deferred_counts.render()},
        {"status_cost_ns",status_cost},
        {"status_captured_ns",now},{"status_revision",revision},{"status_enqueue_drops",lost_status},
        {"status_build_failures",assembly_failures},
        {"status_capture_failures",status_capture_failures},
        {"last_status_drop_epoch",last_status_drop_epoch},{"last_status_drop_event_seq",last_status_drop_event},
        {"last_status_drop_cycle_seq",last_status_drop_cycle},
        {"status_config_revision",config->is_object() ? config->value("revision",json(nullptr)) : json(nullptr)},
        {"dc_error_ns",dc_enabled && seq ? json(dc_error) : json(nullptr)},
        {"output_confirmation",confirmation()},{"ordinary_output_confirmation",confirmation(true)},
        {"last_protection",*protection},{"safety_receipt",*protection}});
    for (const auto& item : substitute_reads) {
        const auto id = top.at("channels").at("ao").at(item.channel).at("id").get<std::string>();
        out["parameter_readback"]["substitute_reads"][id] = {{"raw",item.raw},{"time_ns",item.time_ns}};
    }
    if (!connected) {
        out["last_exchange_confirmation"] = out["output_confirmation"];
        auto& current = out["output_confirmation"]; current["state"] = "unknown";
        if (safety_seq && safety_seq == seq) {
            // The last exchange is historical after INIT. Preserve that full
            // receipt above, independently of the currently unknown terminals.
            current.update(json{{"safety_cycle",nullptr},{"safety_state","not_requested"},{"safety_requested",nullptr}});
        }
    }
    return out;
}

StatusSnapshot Engine::Impl::capture_status(uint64_t now) const {
    return {*this,control.capture(),online(),ready(now),now,port.status_build_failures(),++status_revision,
            online() ? bus->verified_substitutes() : std::vector<VerifiedSubstitute>{}};
}

json Engine::Impl::status() const {
    const auto start = monotonic_ns();
    auto result = capture_status(clock()).render();
    result["synchronous_status_cost_ns"] = monotonic_ns()-start;
    return result;
}

void Engine::Impl::publish_status(uint64_t now) {
    const auto envelope_seq=++event_seq;
    const auto start = monotonic_ns();
    auto snapshot = capture_status(now);
    // Preserve the existing status field: events observed before this publication.
    snapshot.event_seq=envelope_seq-1;
    StatusStamp stamp{scope,snapshot.revision,envelope_seq,seq,now};
    const auto captured = monotonic_ns();
    auto render = [snapshot=std::move(snapshot),start,captured,envelope_seq]() {
        const auto assembling = monotonic_ns();
        auto details = snapshot.render();
        const auto assembled = monotonic_ns();
        details["status_owner_capture_ns"] = captured-start;
        details["status_queue_wait_ns"] = assembling-captured;
        details["status_assembly_ns"] = assembled-assembling;
        details["status_assembled_ns"] = assembled;
        auto payload = identity(snapshot.scope);
        payload.update(json{{"event_version",1},{"event_seq",envelope_seq},{"occurred_ns",snapshot.now},
                            {"cycle_seq",nullptr},{"name","status"},{"details",std::move(details)}});
        return Frame{FrameKind::event,std::move(payload)};
    };
    if (!port.send_status(std::move(render),std::move(stamp))) {
        ++lost_status;
        last_status_drop_epoch=scope.connection_epoch;
        last_status_drop_event=event_seq;
        last_status_drop_cycle=seq;
    }
    status_cost = monotonic_ns()-start;
}

void Engine::Impl::apply_config(const json& candidate, bool live) {
    require(candidate.at("id") == scope.bus_id,"配置的总线身份不匹配");
    const auto& settings = candidate.at("hardware");
    const auto& faults = candidate.at("faults");
    const auto& top = candidate.at("topology");
    require(top.is_object() && settings.is_object() && faults.is_object(),"总线配置格式错误");
    if (top.contains("bus_id") && !top.at("bus_id").get_ref<const std::string&>().empty())
        require(top.at("bus_id") == scope.bus_id,"拓扑的总线身份不匹配");
    const auto period_ns = uint64_t(integer(settings,"period_ms",1,50,10))*ms;
    const auto timeout = integer(settings,"receive_timeout_us",100,20'000,2000);
    const auto consecutive = integer(faults,"consecutive",1,10'000,10);
    const auto duration = integer(faults,"duration_ms",1,10'000,500);
    const auto reconnect = faults.value("auto_reconnect",true);
    for (const auto& module : top.at("modules")) if (module.at("kind")=="ao") {
        const auto options=candidate.at("modules").value(module.at("id").get<std::string>(),json::object());
        require(integer(options,"watchdog_ms",10,20000,600)>=duration+std::max(50,int(2*period_ns/ms)),
                "模块看门狗不足以覆盖容错窗口");
    }
    const auto& catalog = top.at("channels");
    for (auto group : {"ai","ao","typed"}) require(catalog.at(group).is_array(),"通道目录不完整");
    const auto count = sample_size(catalog.at("ai").size(),catalog.at("ao").size(),catalog.at("typed").size());
    require(count && count <= payload_limit,"采样通道数量超出当前共享内存槽容量");
    std::vector<Scaling> maps;
    for (const auto& row : catalog.at("ai")) {
        auto profile = candidate.at("channels").value(row.at("id").get<std::string>(),json::object());
        auto e = profile.value("engineering",json::object());
        double v1 = e.value("voltage1",0.0), v2 = e.value("voltage2",10.0);
        double y1 = e.value("value1",0.0), y2 = e.value("value2",100.0);
        require(v2 != v1 && std::isfinite((y2-y1)/(v2-v1)),"工程量映射无效");
        maps.push_back({e.value("enabled",false),v1,y1,(y2-y1)/(v2-v1)});
    }
    json saved = candidate;
    if (live && online()) {
        auto old_hw = config->at("hardware"), new_hw = settings;
        for (auto key : {"period_ms","receive_timeout_us"}) { old_hw.erase(key); new_hw.erase(key); }
        require(old_hw == new_hw && top == config->at("topology") && candidate.at("modules") == config->at("modules"),
                "硬件、模块或拓扑变化需要断开并重新核对");
        for (const auto& row : catalog.at("ao")) {
            auto id = row.at("id").get<std::string>();
            auto profile = [](const json& cfg,const std::string& ch) {
                return cfg.at("channels").value(ch,json::object()).value("calibration",json(nullptr));
            };
            require(profile(candidate,id) == profile(*config,id),"输出校准变化需要断开并重连");
        }
        require(candidate.at("faults").at("policies").at("bus") == config->at("faults").at("policies").at("bus"),
                "总线故障策略变化需要清零并重连");
        require(ao.empty() || (watchdog_known && min_watchdog>=uint64_t(duration)*ms+std::max<uint64_t>(50*ms,2*period_ns)),
                "实测最短输出看门狗不足以覆盖新容错窗口");
        Control prepared = control;
        prepared.runtime_config(candidate,period_ns);
        bus->set_timing(period_ns,timeout);
        control = std::move(prepared);
    } else {
        control.configure(candidate);
        ai.resize(catalog.at("ai").size()); ao.resize(catalog.at("ao").size());
        typed.resize(catalog.at("typed").size()); bytes.resize(count);
        last_request.resize(ao.size()); last_ack_targets.resize(ao.size());
        effective_ack_targets.resize(ao.size()); safety_targets.resize(ao.size());
        for (size_t i = 0; i < typed.size(); ++i)
            typed[i].kind = catalog.at("typed").at(i).at("kind") == "counter" ?
                SampleTypedKind::counter : SampleTypedKind::temperature;
    }
    if (period_ns != period) { dc_integral = 0; next = clock()+period_ns; }
    scaling = std::move(maps); config = freeze(std::move(saved)); period = period_ns;
    autoreconnect = reconnect; max_bad = unsigned(consecutive); max_bad_time = uint64_t(duration)*ms;
    if (!autoreconnect && retry_at) {
        retry_at = retry_index = 0;
        desired = false;
        intent = "reconnect_disabled";
    }
}

void Engine::Impl::build_reads() {
    reads.clear(); groups.clear(); fault_reads.clear(); read_cursor = 0;
    std::map<std::pair<std::string,std::string>,size_t> by_path;
    std::vector<int> output_stations, other_stations;
    const auto rx_assignment = std::to_string(0x1c12);
    const auto now = clock();
    auto add = [&](int p, const char* cat, std::string field, int address, int sub, int size, std::string path) {
        auto [it,inserted] = by_path.emplace(std::make_pair(cat,path),groups.size());
        if (inserted) { groups.emplace_back(); groups.back().due = now; }
        auto& g = groups[it->second];
        reads.push_back({p,address,sub,size,cat,std::move(field),std::move(path),it->second,g.count++});
    };
    for (const auto& row : config->at("topology").at("modules")) {
        int p = row.at("position");
        const auto& pdo = row.at("pdo");
        const auto outputs = pdo.find(rx_assignment);
        auto& stations = outputs != pdo.end() && outputs->is_array() && !outputs->empty() ?
                         output_stations : other_stations;
        stations.push_back(p);
        auto id = row.at("id").get<std::string>(), kind = row.at("kind").get<std::string>();
        auto prefix = std::to_string(p)+"/";
        add(p,"state","al",0x0130,-1,6,prefix+"al");
        struct Block { const char* name; int reg, size; };
        for (auto block : {Block{"esc",0x0000,8},Block{"link",0x0110,2},Block{"errors",0x0300,14},
                           Block{"lost_link",0x0310,4},Block{"watchdog",0x0440,4}})
            add(p,"diagnostic",block.name,block.reg,-1,block.size,prefix+block.name);
        if (kind == "ai" || kind == "ao") {
            int sync = kind == "ai" ? 0x1c33 : 0x1c32;
            add(p,"parameter","sync",sync,1,2,id+"/sync");
            for (auto b : {Block{"sync_error",0x20,1},Block{"missed_events",0x0b,2},
                           Block{"cycle_exceeded",0x0c,2},Block{"short_shift",0x0d,2}})
                add(p,"diagnostic",b.name,sync,b.reg,b.size,prefix+b.name);
            if (kind == "ai") {
                add(p,"parameter","ai_filter",0x8000,6,1,"modules/"+id+"/filter");
                add(p,"parameter","ai_filter",0x8000,0x15,2,"modules/"+id+"/filter");
            } else {
                add(p,"diagnostic","sm2_control",0x0814,-1,3,prefix+"sm2_control");
                for (int address : {0x0400,0x0420})
                    add(p,"parameter","watchdog_ms",address,-1,2,"modules/"+id+"/watchdog_ms");
                for (int i=0;i<4;++i) {
                    auto path = "faults/policies/bus/"+id+":AO"+std::to_string(i+1);
                    add(p,"parameter","policy",0x8000+i*16,5,1,path);
                    add(p,"parameter","policy",0x8000+i*16,0x13,2,path);
                }
            }
        } else if (kind == "counter" || kind == "temperature") {
            for (int i=0;i<2;++i) {
                int address = 0x8000 + i*16;
                if (kind == "counter") add(p,"parameter","counter_modes",address,3,1,"modules/"+id+"/counter_modes");
                else {
                    add(p,"parameter","sensor_types",address,0x19,2,"modules/"+id+"/sensor_types");
                    add(p,"parameter","wire_modes",address,0x1a,2,"modules/"+id+"/wire_modes");
                }
            }
            if (kind == "temperature") add(p,"parameter","filter",0x8000,0x15,2,"modules/"+id+"/filter");
        }
    }
    std::sort(output_stations.begin(),output_stations.end());
    std::sort(other_stations.begin(),other_stations.end());
    constexpr FaultRegister al{"al",0x0130,6};
    for (int p : output_stations) fault_reads.push_back({p,al});
    for (int p : other_stations) fault_reads.push_back({p,al});
    for (int p : output_stations) {
        for (const auto& reg : {FaultRegister{"sm2",0x0814,4},FaultRegister{"watchdog_divider",0x0400,2},
                               FaultRegister{"watchdog_timeout",0x0420,2},FaultRegister{"watchdog",0x0440,4}})
            fault_reads.push_back({p,reg});
    }
    reachable.assign(config->at("topology").at("modules").size(),1);
    for (auto& group : groups) group.deferred.resize(group.count);
    next_management = now;
}

void Engine::Impl::zero(const std::string& why) {
    control.zero(false); need_zero = true; reason = why;
    if (bus) bus->cancel_counters(why);
    end_pending("unknown",why);
    end_protections(false,why);
}

void Engine::Impl::safe_close(bool safe, json* setup_errors) {
    if (!bus) return;
    const bool operated = online();
    bool ok = false;
    std::string error;
    try { ok = bus->close(safe); }
    catch (const std::exception& ex) { error = ex.what(); }
    if (setup_errors) *setup_errors = bus->take_setup_access_errors();
    bus.reset();
    if (safe && operated) {
        protection = freeze({{"kind","close_zero"},{"requested",std::vector<double>(ao.size(),0.0)},
                      {"state",ok ? "acknowledged" : "unknown"},{"occurred_ns",clock()},{"error",error}});
        zero_status = ok ? "零目标已收到 WKC 确认" : "输出状态无法确认";
        // Close uses unnumbered transfers. Its receipt belongs to lifecycle
        // evidence and cannot change the last numbered attempt or safety cycle.
    }
    good_since = 0;
}

json Engine::Impl::report_setup_access(const char* operation, const char* error) {
    json errors;
    if (error) safe_close(true,&errors);
    else errors = bus->take_setup_access_errors();
    if (errors.empty()) return nullptr;
    const auto occurred = errors.front().at("occurred_ns").get<uint64_t>();
    auto report = identity(scope);
    report.update(json{{"setup_operation",operation},{"access_errors",std::move(errors)}});
    auto details = report;
    details.update(json{{"category","connection"},{"severity",error ? "error" : "warning"},
                        {"message",error ? error : "设备核对期间有寄存器或对象访问失败"}});
    emit("diagnostic",std::move(details),occurred);
    return report;
}

json Engine::Impl::scan(const std::string& interface) {
    require(!online(),"请先断开当前总线再扫描");
    require(!config->is_null(),"请先配置总线");
    desired = false; retry_at = 0; intent = "manual_scan";
    zero("重新扫描，撤销旧控制"); safe_close(true); rotate();
    interface_name = interface;
    hardware = freeze(json::object()); watchdog_readback = freeze(nullptr); discovery = freeze(json::array());
    try {
        bus = make_device(interface,[this]{return interrupted() || command_expired();});
        discovery = freeze(bus->scan());
        require(!command_expired(),"扫描命令已过期或控制代次已撤销");
        connection = "REVIEW"; health = "NORMAL"; reason = "请核对发现的站组、模块和通道";
        zero_status = "扫描阶段，尚未进入输出运行";
        return report_setup_access("scan");
    } catch (const std::exception& e) {
        auto evidence = report_setup_access("scan",e.what());
        connection = health = "FAULT"; last_error = reason = e.what();
        if (!evidence.is_null()) throw SetupAccessError(e.what(),std::move(evidence));
        throw;
    }
}

void Engine::Impl::schedule_retry() {
    static constexpr std::array<unsigned,5> backoff{1,2,5,10,30};
    retry_at = 0;
    if (desired && autoreconnect && !interrupted()) {
        retry_at = clock()+backoff[retry_index]*second;
        if (retry_index+1 < backoff.size()) ++retry_index;
    }
}

json Engine::Impl::fail_connect_setup(const char* operation, const std::exception& error) {
    auto evidence = report_setup_access(operation,error.what());
    ++connection_errors;
    connection = health = "FAULT";
    reason = last_error = error.what();
    if (command_expired()) {
        intent = "command_cancelled";
        desired = false;
        retry_at = 0;
    } else if (const auto* identity = dynamic_cast<const IdentityVerificationError*>(&error)) {
        intent = identity->failure == IdentityVerificationFailure::unreadable ? "identity_unverified" : "identity_changed";
        desired = false;
        retry_at = 0;
    } else {
        intent = "link_fault";
        schedule_retry();
    }
    return evidence;
}

json Engine::Impl::connect(const std::string& interface) {
    require(!online() && !config->is_null(),"请先配置并断开当前总线");
    require(!bus || interface_name == interface,"所选网卡与本次扫描不一致");
    auto selected = config->at("hardware").value("interface",std::string());
    require(selected.empty() || selected == interface,"所选网卡与配置不一致");
    zero("连接代次更新"); rotate(); interface_name = interface;
    desired = true; intent = "connected"; retry_at = 0; connection = "CONNECTING"; health = "RECOVERING";
    hardware = freeze(json::object()); watchdog_readback = freeze(nullptr); zero_status = "输出状态无法确认";
    const char* operation = "scan";
    json scan_evidence;
    try {
        if (!bus) {
            discovery = freeze(json::array()); bus = make_device(interface,[this]{return interrupted() || command_expired();});
            discovery = freeze(bus->scan());
            require(!command_expired(),"连接命令已过期或控制代次已撤销");
            scan_evidence = report_setup_access(operation);
        }
        if (!same_hardware(config->at("topology"),*discovery)) {
            connection = "REVIEW"; health = "NORMAL"; desired = false; reason = "拓扑需要人工核对，输出保持锁定";
            return scan_evidence;
        }
        if (port.ready()) {
            operation = "configure";
            enter_op();
        }
        return nullptr;
    } catch (const std::exception& e) {
        auto evidence = fail_connect_setup(operation,e);
        if (!evidence.is_null()) throw SetupAccessError(e.what(),std::move(evidence));
        throw;
    }
}

void Engine::Impl::enter_op() {
    control.configure(*config);
    // A replacement process has no record of the previous manual locks.
    // Start every OP session interlocked. Only a newly acknowledged grant
    // can enable that channel's configured nonzero bus-failure substitute.
    control.zero();
    lock_mask.resize(ao.size());
    capture_locks();
    bus->zero_interlocks(lock_mask);
    control.take_interlock_change();
    interlock_pending = false;
    bus->configure(*config,control.zero_drive(),control.bus_failure_drive());
    require(!interrupted() && !command_expired(),"设备配置完成前命令已过期或收到保护请求");
    hardware = freeze(bus->describe());
    watchdog_readback = freeze(hardware->value("watchdog_readback",json(nullptr))); expected = hardware->at("expected_wkc");
    require(expected > 0,"设备返回无效期望 WKC");
    const auto& wd=*watchdog_readback;
    const auto now=clock();
    if (!ao.empty()) {
        require(wd.value("state","")=="enabled" && wd.contains("min_timeout_ns") &&
                wd.at("min_timeout_ns").is_number_unsigned(),"不能确认所有输出的硬件看门狗");
        min_watchdog=wd.at("min_timeout_ns");
        const auto& modules=config->at("topology").at("modules");
        const auto count=std::count_if(modules.begin(),modules.end(),[](const json& row){return row.at("kind")=="ao";});
        require(min_watchdog>=max_bad_time+std::max<uint64_t>(50*ms,2*period) && wd.at("modules").size()==count,
                "输出看门狗目录不完整或回读值不足以覆盖容错窗口");
        for(const auto& row:wd.at("modules")) {
            require(row.at("state")=="enabled","输出看门狗未启用");
            watchdogs.push_back({row.at("position"),row.at("timeout_ns"),now,now});
        }
        watchdog_refreshed=now;
    }
    dc_enabled = hardware->value("dc_enabled",false);
    build_reads();
    report_setup_access("configure");
    next = clock(); ++session; health = session == 1 ? "NORMAL" : "RECOVERING"; connection = "OP";
    reason = waiting_for_zero_cycles; retry_index = 0; need_zero = true;
}

std::vector<size_t> Engine::Impl::affected_outputs(const std::string& action, const json& args) const {
    std::vector<size_t> indices;
    if (action.compare(0,7,"bridge_")==0) {
        const auto cards=control.snapshot().at("bridge_cards");
        for (const auto& entry : cards.items()) {
            if (action=="bridge_stop" || (args.contains("card") && args.at("card")==entry.key()))
                for(const auto& i:entry.value().at("outputs")) indices.push_back(i.get<size_t>());
        }
    } else {
        auto& catalog=config->at("topology").at("channels").at("ao");
        for(size_t i=0;i<catalog.size();++i) {
            const auto& id=catalog[i].at("id");
            if ((args.contains("channel_id") && args.at("channel_id")==id) ||
                (args.contains("channel") && args.at("channel")==i+1)) indices.push_back(i);
            else for (auto key:{"channel_ids","channels"}) {
                auto fields=args.find(key);
                if(fields!=args.end() && fields->is_array() &&
                   std::find(fields->begin(),fields->end(),key==std::string_view("channels")?json(i+1):id)!=fields->end()) {
                    indices.push_back(i); break;
                }
            }
            if (args.value("internal",false) && (action=="arm" || action=="lock_channel") &&
                !args.contains("channels") && !args.contains("channel_ids")) indices.push_back(i);
        }
    }
    return indices;
}

void Engine::Impl::end_protections(bool ok, const std::string& error) {
    while (!protections.empty()) {
        auto key=std::move(protections.front()); protections.pop_front();
        if (ok) finish(key.key,response("completed","",status()));
        else if (key.action=="bridge_release")
            finish(key.key,response("unknown","",{{"policy_registered",true},{"policy_confirmed",false},
                                                  {"output_confirmation",confirmation(true)}}));
        else finish(key.key,response("unknown",error));
    }
}

void Engine::Impl::handle(const Frame& f, uint64_t now) {
    const auto& p = f.payload;
    Key key{p.at("connection_epoch"), p.at("command_id")};
    auto reject = [&](const std::string& error) { reply(key,"final",response("rejected",error)); };
    if (p.at("run_id") != scope.run_id || p.at("bus_id") != scope.bus_id) return reject("scope_mismatch");
    Ledger* l = ledger(key.epoch);
    if (f.kind == FrameKind::query) {
        auto* row = lookup(key);
        if (!row) return reject(!l || key.id <= l->high_water ? "expired_id" : "unknown_id");
        return reply(key,row->state,row->result.empty() ? json(nullptr) : json::parse(row->result));
    }
    const std::string action = p.at("action");
    bool protective = action == "zero" || action == "disconnect";
    if (!l) {
        if (!protective) return reject("stale_epoch");
        l = &retired;
    }
    auto digest = fingerprint(p);
    if (auto* row = l->find(key.id)) {
        if (row->digest != digest) return reject("id_conflict");
        return reply(key,row->state,row->result.empty() ? json(nullptr) : json::parse(row->result));
    }
    if (key.id <= l->high_water) return reject("expired_id");
    l->high_water = key.id;
    if (l->records.size() >= ledger_capacity && !l->evict()) return reject("ledger_full");
    l->records.push_back({key.id,digest});
    if(l==&retired) l->records.back().retired_scope=key.epoch;
    try {
        now = clock(); // Include frame validation and fingerprint time in the admission deadline.
        require(now < p.at("deadline_ns").get<uint64_t>(),"deadline_expired");
        require(protective || key.epoch == scope.connection_epoch,"stale_epoch");
        require(protective || port.ready(),"epoch_handshake_pending");
        require(protective || p.at("write_generation").get<uint64_t>() == port.write_generation(),"stale_generation");
        require(protective || (lease_ok(now) && !interrupted()),"service_lease_lost");
        const auto& args = p.at("args");
        if (!protective) {
            require(!args.contains("bus_id") || args.at("bus_id") == scope.bus_id,"scope_mismatch");
            if (action != "command_result")
                require(!args.contains("connection_epoch") || args.at("connection_epoch") == scope.connection_epoch,
                        "stale_epoch");
        }
        if (!protective) { active_generation=p.at("write_generation"); active_deadline=p.at("deadline_ns"); }
        execute(key,p,now);
    } catch (SetupAccessError& e) {
        finish(key,response("rejected",e.what(),nullptr,std::move(e.report)));
    } catch (const std::exception& e) {
        finish(key,response("rejected",e.what()));
    }
    active_deadline=0;
}

void Engine::Impl::execute(const Key& key, const json& p, uint64_t now) {
    const auto& action = p.at("action").get_ref<const std::string&>();
    const auto& args = p.at("args");
    uint64_t gen = p.at("write_generation"), deadline = p.at("deadline_ns");
    json scan_evidence;
    if (action == "command_result") {
        auto* l = ledger(args.at("connection_epoch").get<std::string>());
        const uint64_t id = args.at("command_id");
        auto* row = lookup({args.at("connection_epoch"),id});
        json value = {{"state",row ? row->state : (!l || id <= l->high_water ? "expired_id" : "unknown_id")},
                      {"response",row && !row->result.empty() ? json::parse(row->result) : json(nullptr)}};
        return finish(key,response("completed","",std::move(value)));
    }
    if (action == "zero") {
        output_generation_floor = std::max(output_generation_floor,port.write_generation());
        if (connection=="CONNECTING") {
            desired=false; retry_at=0; safe_close(true); connection="DISCONNECTED"; health="NORMAL";
        }
        control.zero();
        zero("人工清零已请求");
        require(online(),"当前离线，输出状态无法确认");
        pending = Pending{key,gen,deadline,action,{}};
        next = std::min(next,now);
        return;
    }
    if (action == "disconnect") {
        desired = false; retry_at = 0; intent = "manual_disconnect";
        zero("已请求断开"); safe_close(true); connection = "DISCONNECTED"; health = "NORMAL";
    } else if (action == "link_fault" || action == "runtime_fault") {
        fault(args.value("reason",std::string("报告运行故障")),action.c_str(),now,0);
    } else if (action == "web_presence") {
        control.command(action,args,gen,now,period);
    } else {
        const bool releases=action=="bridge_stop" || action=="bridge_remove" || action=="bridge_disable" ||
                            action=="bridge_release" || action=="lock_channel" || action=="stop_wave";
        require(releases || (!pending && protections.empty()),"已有控制命令正在等待回执");
        if (action == "configure" || action == "runtime_config") {
            require(!bus || (action == "runtime_config" && online()),"硬件配置需要断开后应用");
            apply_config(args.at("config"),action == "runtime_config");
        } else if (action == "set_period") {
            require(!config->is_null() && (!bus || online()),"请先完成总线配置");
            auto cfg = *config; cfg["hardware"]["period_ms"] = args.at("period_ms"); apply_config(cfg,online());
        } else if (action == "scan") {
            scan_evidence = scan(args.at("interface"));
        } else if (action == "connect") {
            scan_evidence = connect(args.at("interface"));
            if (connection=="CONNECTING") { pending=Pending{key,gen,deadline,action,{}}; return; }
        } else if (action == "confirm_topology") {
            require(bus && connection == "REVIEW","请先扫描并核对物理拓扑");
            const auto& cfg = args.at("config");
            require(cfg.at("hardware").at("interface") == interface_name,"确认的网卡不匹配");
            require(same_hardware(cfg.at("topology"),*discovery),"确认的身份与本次扫描结果不匹配");
            if (args.contains("fingerprint"))
                require(args.at("fingerprint") == cfg.at("topology").at("fingerprint"),"确认的拓扑指纹不匹配");
            apply_config(cfg,false); reason = "拓扑已确认，可以建立零输出连接";
            auto value = status(); value["bus_config"] = *config;
            return finish(key,response("completed","",std::move(value)));
        } else if (action == "maintenance_read") {
            auto value = maintenance(args,deadline);
            return finish(key,response("completed","",std::move(value)));
        } else if (action == "counter_preset" || action == "counter_clear" || action == "encoder_preset") {
            require(gen>output_generation_floor,"清零后需重新取得控制代次");
            require(ready(now),"等待通信稳定后再预置计数");
            auto id = args.at("channel_id").get<std::string>();
            int64_t value = 0;
            if (action != "counter_clear") {
                require(args.at("value").is_number_integer() && args.at("value") >= INT32_MIN &&
                        args.at("value") <= INT32_MAX,"预置计数超出有符号整数范围");
                value = args.at("value");
            }
            bus->request_counter(id,value);
            pending = Pending{key,gen,std::min(deadline,now+lease_timeout),action,id};
            return;
        } else {
            require(releases || ready(now),"等待通信连续正常 1 秒");
            require(releases || gen>output_generation_floor,"清零后需重新取得控制代次");
            require(releases || watchdog_known,"等待输出看门狗回读确认");
            auto outputs=affected_outputs(action,args);
            auto card=args.value("card",std::string{});
            control.command(action,args,gen,now,period);
            if (online()) {
                Pending op{key,gen,deadline,action,{},std::move(card),std::move(outputs)};
                if (releases) {
                    // A protection request may preempt overlapping prior work.
                    // Counter handshakes and other virtual cards keep progressing.
                    auto overlaps=[&](const Pending& earlier) {
                        return (!op.card.empty() && earlier.card==op.card) ||
                            (action=="bridge_stop" && earlier.action.compare(0,7,"bridge_")==0) ||
                            std::any_of(op.outputs.begin(),op.outputs.end(),[&](size_t i){
                                return std::find(earlier.outputs.begin(),earlier.outputs.end(),i)!=earlier.outputs.end();
                            });
                    };
                    if(pending && pending->counter.empty() && overlaps(*pending))
                        end_pending("rejected","控制目标在发送前已被优先保护取代");
                    for(auto it=protections.begin();it!=protections.end();) {
                        if(!overlaps(*it)) { ++it; continue; }
                        finish(it->key,response("rejected","保护目标在发送前已被后续保护取代",
                             {{"superseded_by",key.id},{"policy_confirmed",false},{"occurred_ns",now}}));
                        it=protections.erase(it);
                    }
                    protections.push_back(std::move(op));
                } else pending=std::move(op);
                return;
            }
        }
    }
    finish(key,response("completed","",status(),std::move(scan_evidence)));
}

json Engine::Impl::safety_exchange(const char* kind, bool track) {
    int wkc = 0; bool present = false, ok = false;
    uint64_t send = 0, receive = 0;
    std::string error;
    if (online()) {
        try {
            const auto& c = bus->exchange(control.drives());
            wkc = c.wkc; present = true; send = c.send_ns; receive = c.receive_ns;
            ok = expected > 0 && wkc == expected;
        } catch (const std::exception& e) {
            error=e.what();
            const auto evidence=bus->failed_exchange();
            send=evidence.send_ns; receive=evidence.receive_ns;
            if(evidence.wkc) { present=true; wkc=*evidence.wkc; ok=expected>0 && wkc==expected; }
        }
    }
    if (ok) {
        control.ack();
        watchdog_refreshed=send ? send : clock();
    } else control.uncertain();
    auto state = ok ? SampleReceipt::acknowledged : SampleReceipt::unknown;
    if (track && seq) {
        safety = state; safety_seq = seq;
        safety_send=send; safety_receive=receive; safety_wkc_known=present; safety_wkc=wkc;
        std::copy(control.targets().begin(),control.targets().end(),safety_targets.begin());
        if (ok) {
            effective_ack_seq = seq;
            std::copy(safety_targets.begin(),safety_targets.end(),effective_ack_targets.begin());
        }
    }
    protection = freeze({{"kind",kind},{"requested",control.targets()},{"state",receipt_name(state)},
                  {"wkc",present ? json(wkc) : json(nullptr)},{"expected_wkc",expected},{"error",error},
                  {"send_ns",send ? json(send) : json(nullptr)},{"return_ns",receive ? json(receive) : json(nullptr)},
                  {"occurred_ns",clock()}});
    return *protection;
}

void Engine::Impl::capture_fault_snapshot(FaultSnapshot& snapshot) {
    snapshot.started_ns = clock();
    snapshot.deadline_ns = snapshot.started_ns+fault_read_window;
    const auto priority_requested = [&](uint64_t now) {
        const char* reason = stop_reason(now);
        if (!reason && port.emergency_generation() != emergency) reason = "manual_zero";
        if (!reason) return false;
        snapshot.priority = true;
        snapshot.stop_reason = reason;
        return true;
    };
    const auto limit = std::min(fault_reads.size(),snapshot.attempts.size());
    while (snapshot.attempted < limit) {
        const auto now = clock();
        if (priority_requested(now)) break;
        if (now >= snapshot.deadline_ns) { snapshot.stop_reason = "total_deadline"; break; }
        const auto& job = fault_reads[snapshot.attempted];
        auto& attempt = snapshot.attempts[snapshot.attempted++];
        attempt.started_ns = now;
        attempt.deadline_ns = std::min(snapshot.deadline_ns,now+fault_item_window);
        try {
            attempt.result = bus->management_read(job.position,job.reg.address,-1,job.reg.size,now,attempt.deadline_ns);
        } catch (const std::exception& error) {
            attempt.result = {{"status","error"},{"error",error.what()},{"value",nullptr}};
        } catch (...) {
            attempt.result = {{"status","error"},{"error","固定寄存器读取发生未知异常"},{"value",nullptr}};
        }
        attempt.returned_ns = clock();
        if (priority_requested(attempt.returned_ns)) break;
        if (attempt.returned_ns > attempt.deadline_ns) {
            snapshot.stop_reason = attempt.returned_ns > snapshot.deadline_ns ? "total_deadline" : "item_deadline";
            break;
        }
        if (attempt.result.is_object() && attempt.result.value("status","") == "deferred") {
            snapshot.stop_reason = "insufficient_access_budget";
            break;
        }
    }
    if (!snapshot.stop_reason && snapshot.attempted < fault_reads.size()) snapshot.stop_reason = "read_limit";
    snapshot.finished_ns = clock();
}

json Engine::Impl::fault_snapshot_details(FaultSnapshot& snapshot) const {
    json rows = json::array();
    const auto stop_reason = snapshot.stop_reason ? json(snapshot.stop_reason) : json(nullptr);
    for (size_t index=0; index<fault_reads.size(); ++index) {
        const auto& job = fault_reads[index];
        json row;
        if (index >= snapshot.attempted) {
            row = {{"status","skipped"},{"skip_reason",stop_reason},{"value",nullptr},
                   {"raw_wkc",nullptr},{"actual_size",nullptr}};
        } else {
            const auto& attempt = snapshot.attempts[index];
            row = std::move(snapshot.attempts[index].result);
            if (!row.is_object())
                row = {{"status","error"},{"error","固定寄存器读取缺少结果"},{"value",nullptr}};
            const auto status = row.value("status","error");
            const bool received = status == "ok"; // Fixed-position Hardware accepts exactly WKC 1.
            if (!row.contains("raw_wkc")) {
                row["raw_wkc"] = received ? json(1) : json(nullptr);
                auto errors = row.find("access_errors");
                if (errors != row.end() && errors->is_array() && !errors->empty()) {
                    const auto raw = errors->front().find("raw_wkc");
                    if (raw != errors->front().end()) row["raw_wkc"] = *raw;
                }
            }
            const auto bytes = row.value("value",json(nullptr));
            row["actual_size"] = bytes.is_array() ? json(bytes.size()) : json(nullptr);
            row["engine_access_started_ns"] = attempt.started_ns;
            row["engine_access_returned_ns"] = attempt.returned_ns;
            row["deadline_ns"] = attempt.deadline_ns;
            row["deadline_missed"] = attempt.returned_ns > attempt.deadline_ns || row.value("deadline_missed",false);
            if (status == "deferred") {
                row["status"] = "skipped";
                row["skip_reason"] = "insufficient_access_budget";
            }
            if (received) {
                const bool valid = bytes.is_array() && bytes.size() == size_t(job.reg.size) &&
                    std::all_of(bytes.begin(),bytes.end(),[](const json& byte) {
                        return byte.is_number_integer() && byte >= 0 && byte <= 255;
                    });
                if (!valid) {
                    row["status"] = "invalid_response";
                    row["error"] = "固定寄存器回读长度或字节无效";
                    row["raw_value"] = bytes;
                    row["value"] = nullptr;
                } else if (job.reg.address == 0x0130) {
                    const unsigned al = bytes.at(0).get<unsigned>() | bytes.at(1).get<unsigned>() << 8;
                    row["al_state"] = al & 0x0f;
                    row["al_error"] = bool(al & 0x10);
                    row["al_status_code"] = bytes.at(4).get<unsigned>() | bytes.at(5).get<unsigned>() << 8;
                }
            }
        }
        row.update(json{{"position",job.position},{"field",job.reg.field},{"address",job.reg.address},
                        {"expected_size",job.reg.size},{"expected_wkc",1}});
        rows.push_back(std::move(row));
    }
    return {{"started_ns",snapshot.started_ns},{"deadline_ns",snapshot.deadline_ns},
            {"finished_ns",snapshot.finished_ns},{"deadline_missed",snapshot.finished_ns > snapshot.deadline_ns},
            {"attempted",snapshot.attempted},{"planned",fault_reads.size()},{"stop_reason",stop_reason},
            {"reads",std::move(rows)}};
}

void Engine::Impl::fault(const std::string& message, const char* cause, uint64_t occurred, uint64_t anchor,
                         bool pending_acknowledged, const AttachedFaultEvidence* attached) {
    auto ordinary = confirmation(true);
    auto owners = control.snapshot().at("output_owners");
    // Protect before queueing any notification or issuing a diagnostic read.
    if (bus) bus->cancel_counters(message);
    bool force_zero=interrupted() || std::string_view(cause)=="watchdog_interval_exceeded" ||
        std::string_view(cause)=="watchdog_changed" || std::string_view(cause)=="maintenance_zero_failure" ||
        std::string_view(cause)=="zero_interlock_failure";
    if (force_zero) control.zero();
    else control.apply_policy(FaultSource::bus);
    auto protected_output = safety_exchange(force_zero ? "fault_zero" : "fault_policy",anchor!=0);
    // A fault can interrupt a multi-channel grant between two SDOs. Undo
    // partially restored substitutes without overwriting other channels'
    // chosen fault actions. A PDO receipt alone cannot certify this rollback.
    if (control.take_interlock_change() || interlock_pending) {
        capture_locks();
        interlock_pending = true;
        std::string error;
        try {
            for (size_t step=0; step<=lock_mask.size() && online() && !interrupted(); ++step) {
                if (protected_output.at("state")!="acknowledged") break;
                if (bus->zero_interlocks(lock_mask)) {
                    interlock_pending=false;
                    break;
                }
                if (step<lock_mask.size())
                    protected_output=safety_exchange("fault_interlock",anchor!=0);
            }
        } catch (const std::exception& e) { error=e.what(); }
        protected_output["interlock_state"]=interlock_pending ? "unknown" : "verified";
        if (interlock_pending)
            protected_output["interlock_error"]=error.empty() ? "硬件锁零替代值未确认" : error;
        protection=freeze(protected_output);
    }
    std::optional<FaultSnapshot> following;
    if (online() && !fault_reads.empty()) {
        following.emplace();
        try { capture_fault_snapshot(*following); }
        catch (...) {
            following->stop_reason = "capture_error";
            following->finished_ns = clock();
        }
    }
    const bool priority_zero = (following && following->priority) || interrupted();
    if (priority_zero) control.zero();
    safe_close(priority_zero || std::string_view(cause)=="zero_interlock_failure");
    if (pending_acknowledged)
        end_pending("unknown","本轮输出目标已有 WKC 回执，随后执行了故障保护",
                    {{"output_confirmation",ordinary},{"safety_receipt",protected_output}});
    else end_pending("unknown","故障时控制目标缺少回执");
    end_protections(false,"保护策略已取代在途的控制请求");
    reason = last_error = message; intent = cause; connection = health = "FAULT";
    zero_status = "已请求故障保护；断开后当前输出状态无法确认";
    json details = {{"category","runtime"},{"severity","error"},{"message",message},{"owners",owners},
         {"wkc",anchor && (last.flags & sample_wkc_present) ? json(last.wkc) : json(nullptr)},{"expected_wkc",expected},
         {"timing",anchor ? json{{"planned_ns",last.planned_ns},{"send_ns",last.send_ns},{"return_ns",last.receive_ns},
                    {"finished_ns",last.finished_ns}} : json(nullptr)},{"output_confirmation",ordinary},
         {"safety_receipt",protected_output},{"recovery_intent",intent}};
    if (attached) details["attached_fault_evidence"] = attached_fault_details(*attached);
    emit("diagnostic",std::move(details),occurred,anchor);
    if (following)
        emit("diagnostic",{{"category","runtime"},{"severity","info"},{"message","保护动作后的从站状态读取"},
                          {"access_stage","post_protection"},{"device_diagnostic",fault_snapshot_details(*following)}},
             following->finished_ns,anchor);
    if (intent == "link_fault" || intent == "watchdog_interval_exceeded") schedule_retry();
    else { desired = false; retry_at = 0; }
}

void Engine::Impl::encode_channels(const CycleData* data, bool ok) {
    if (data) control.decode_ai(data->ai);
    for (size_t i=0;i<ai.size();++i) {
        auto& out = ai[i]; out = {};
        if (!ok) continue;
        const auto& in = data->ai[i];
        out.raw = in.raw; out.flags = in.flags; out.present = in.present;
        if (in.status) { out.state |= ai_status_present; out.status = *in.status; }
        double v = control.ai_volts()[i];
        if (!in.valid || !std::isfinite(v)) continue;
        out.state |= ai_valid | ai_voltage_present; out.voltage = v;
        const auto& e = scaling[i];
        if (e.enabled) {
            out.engineering = e.y1+(v-e.v1)*e.slope;
            if (std::isfinite(out.engineering)) out.state |= ai_engineering_present;
        }
    }
    for (size_t i=0;i<ao.size();++i) {
        auto& out = ao[i];
        out.requested = last_request[i]; out.drive = control.drives()[i];
        out.confirmed = control.confirmed()[i]; out.state = ack_seq ? ao_ack_valid : 0;
    }
    for (size_t i=0;i<typed.size();++i) {
        auto& out = typed[i]; auto kind = out.kind; out = {}; out.kind = kind;
        if (!ok) continue;
        const auto& in = data->typed[i];
        out.width = in.width; out.raw = in.raw; out.raw_bits = in.raw_bits;
        out.flags = in.flags; out.present = in.present; out.resolution = in.resolution;
        if (in.valid) out.state |= typed_valid;
        if (kind == SampleTypedKind::counter) out.counter_value = in.raw;
        else if (in.value) out.temperature = *in.value;
        if (in.period_ns) { out.state |= typed_period_present; out.period_ns = *in.period_ns; }
        if (in.frequency_hz) { out.state |= typed_frequency_present; out.frequency_hz = *in.frequency_hz; }
    }
}

std::optional<ReadSelection> Engine::Impl::cycle(uint64_t now, TraceStep* trace, soem_pdo_trace_t* soem_trace) {
    last = {}; last.cycle_seq = ++seq; last.scheduled_seq = ++scheduled; last.missed_slots = missed;
    last.period_ns = period; last.planned_ns = next;
    if (trace) {
        trace->pdo_epoch=current_trace_epoch; trace->cycle_seq=seq; trace->scheduled_seq=scheduled;
        trace->period_ns=period; trace->planned_ns=next; trace->phases|=pdo_attempted;
    }
    last.management_ns = std::exchange(management_cost,0); last.command_ns = std::exchange(command_cost,0);
    const bool watchdog_gap = min_watchdog && watchdog_refreshed && now-watchdog_refreshed>=min_watchdog;
    if (watchdog_gap) {
        output_generation_floor=std::max(output_generation_floor,port.write_generation());
        zero("未按时刷新输出看门狗，撤销全部控制并请求校准零值");
        good_since=0;
    }
    control.tick(now);
    const bool web_protection=control.web_policy_applied();
    const bool replaces_pending=web_protection && pending &&
        std::any_of(pending->outputs.begin(),pending->outputs.end(),[&](size_t i){return control.web_policy_replaced(i);});
    std::copy(control.targets().begin(),control.targets().end(),last_request.begin());
    const auto select_started = clock();
    const auto selected = need_zero || web_protection || interlock_pending || !protections.empty() ? std::nullopt :
        select_management(select_started);
    const auto* read = selected ? &reads[selected->index] : nullptr;
    const bool esc_read = read && read->sub < 0;
    PdoEscRead attached;
    PdoEscRead* request = nullptr;
    if (esc_read) {
        attached.position = read->position;
        attached.address = read->address;
        attached.size = read->size;
        attached.queued_ns = groups[read->group].due;
        // DC can advance the next slot by at most one tenth of a period.
        attached.deadline_ns = next+period-(dc_enabled ? period/10 : 0);
        if (management_reachable(*read)) request = &attached;
    }
    if (selected) management_cost += clock()-select_started;
    const CycleData* data = nullptr;
    std::string exception;
    try {
        data = &bus->exchange(control.drives(),trace ? &trace->exchange : nullptr,soem_trace,request);
        last.wkc = data->wkc; last.flags |= sample_wkc_present;
        last.send_ns = data->send_ns; last.receive_ns = data->receive_ns;
        if (data->dc_enabled && data->dc_present && data->wkc==expected) {
            last.flags |= sample_dc_present;
            last.dc_time_ns = data->dc_time_ns;
        }
        require(data->expected_wkc == expected && data->ai.size() == ai.size() && data->typed.size() == typed.size(),
                "运行中 PDO 映射或期望 WKC 发生变化");
    } catch (const std::exception& e) {
        exception = e.what(); if (exception.empty()) exception = "设备交换异常";
        if (trace) trace->phases|=ordinary_exchange_error;
        if(!data) {
            const auto evidence=bus->failed_exchange();
            last.send_ns=evidence.send_ns; last.receive_ns=evidence.receive_ns;
            if(evidence.wkc) { last.flags|=sample_wkc_present; last.wkc=*evidence.wkc; }
        }
        data = nullptr;
    }
    auto after = clock();
    const auto occurred = last.receive_ns ? last.receive_ns : after;
    if (last.send_ns) {
        last.interval_ns = last_send ? last.send_ns-last_send : 0;
        last_send = last.send_ns;
    }
    last.expected_wkc = expected;
    const bool output_ack = (last.flags & sample_wkc_present) && expected>0 && last.wkc == expected;
    const bool ok = data && output_ack;
    last.output = output_ack ? SampleReceipt::acknowledged : SampleReceipt::unknown;
    last.error = ok ? SampleError::none : !exception.empty() ? SampleError::exchange_error :
                 last.wkc < 0 ? SampleError::no_frame : SampleError::wkc_mismatch;
    if (output_ack) {
        control.ack(true); effective_ack_seq = seq;
        std::copy(last_request.begin(),last_request.end(),effective_ack_targets.begin());
    } else control.uncertain();
    ack_seq = effective_ack_seq;
    std::copy(effective_ack_targets.begin(),effective_ack_targets.end(),last_ack_targets.begin());
    last.last_ack_seq = ack_seq;
    encode_channels(data,ok);
    const auto decoded = clock();
    if (trace) { trace->decode_end_ns=decoded; trace->phases|=decode_finished; }
    last.parsing_ns = decoded-std::min(decoded,last.receive_ns ? last.receive_ns : after);
    last.finished_ns = clock();
    if (need_zero || web_protection) {
        safety = last.output; safety_seq = seq;
        safety_send=last.send_ns; safety_receive=last.receive_ns; safety_wkc=last.wkc;
        safety_wkc_known=(last.flags & sample_wkc_present)!=0;
        std::copy(last_request.begin(),last_request.end(),safety_targets.begin());
        protection = freeze({{"kind",web_protection ? "web_policy" : "zero_request"},{"state",receipt_name(safety)},{"requested",last_request},
                      {"wkc",last.flags & sample_wkc_present ? json(last.wkc) : json(nullptr)},
                      {"send_ns",last.send_ns},{"return_ns",last.receive_ns},{"occurred_ns",occurred}});
        if(need_zero) need_zero = !output_ack;
    }
    if(replaces_pending) end_pending("rejected","网页失联保护已在发送前取代原控制目标",
                                     {{"cycle",cycle_identity(seq)},{"safety_receipt",*protection}});
    if(web_protection) emit("diagnostic",{{"category","runtime"},{"severity","warning"},{"message","已执行网页失联策略"},
                                          {"safety_receipt",*protection}},occurred,seq);
    // A device exchange owns its image until the next exchange. The ordinary
    // PDO evidence above is complete before an attached read can request protection.
    const bool current_read = esc_read && current_management(*selected);
    const bool priority = current_read && interrupted();
    const auto raw_hazard = current_read && request ?
        trusted_read_hazard(attached,max_bad_time+std::max<uint64_t>(50*ms,2*period),
            !watchdog_round_expired(*read,groups[read->group],attached.receive_ns)) : ReadHazard{};
    const char* stop_with_evidence = priority && raw_hazard.cause ? stop_reason(clock()) : nullptr;
    std::optional<ReadOutcome> management;
    if (current_read && !priority) {
        const auto started = clock();
        json result;
        try {
            result = request ? bus->attached_management_result(attached) :
                unattempted_management(*read,attached.queued_ns,attached.deadline_ns,started);
        } catch (const std::exception& e) {
            result = unattempted_management(*read,attached.queued_ns,attached.deadline_ns,clock(),e.what());
        }
        if (attached.verified_watchdog_timeout_ns)
            result["verified_watchdog_timeout_ns"] = *attached.verified_watchdog_timeout_ns;
        management.emplace(apply_management(*read,std::move(result),attached.receive_ns ? attached.receive_ns : clock(),true));
        management_cost += clock()-started;
    }
    if (stop_with_evidence) {
        // Retain only the fixed-size input until the ordinary frame is offered.
        // Shutdown then performs the first protection before formatting it.
        shutdown_read = AttachedFaultEvidence{attached,selected->round,selected->part,
                                              raw_hazard.cause,stop_with_evidence,true};
    } else if (watchdog_gap) {
        ++errors; observation.observe(2,now);
        last.error=SampleError::link_lost;
        fault("PDO 间隔超过已回读的最短输出看门狗","watchdog_interval_exceeded",occurred,seq);
    } else if (raw_hazard.cause || (management && management->fault_cause)) {
        if (!ok) {
            ++errors;
            observation.observe(last.error == SampleError::wkc_mismatch ? 0 : 2,now);
        }
        const auto cause = raw_hazard.cause ? raw_hazard.cause : management->fault_cause;
        const AttachedFaultEvidence evidence{attached,selected->round,selected->part,cause,nullptr,priority};
        const auto ticket = port.emergency_generation();
        fault(raw_hazard.cause ? raw_hazard.message : management->fault_message,cause,
              raw_hazard.cause ? attached.receive_ns : management->occurred_ns,seq,output_ack,&evidence);
        if (raw_hazard.cause && ticket != emergency && !stop_reason(clock())) {
            emergency = ticket;
            output_generation_floor = std::max(output_generation_floor,port.write_generation());
            port.acknowledge_emergency(ticket);
        }
    } else if (!ok) {
        ++errors; if (!bad++) bad_since = now; good_since = 0;
        observation.observe((last.error == SampleError::wkc_mismatch) ? 0 : 2,now);
        health = "TOLERATING"; zero_status = "本轮输出目标缺少回执，输出状态无法确认";
        reason = exception.empty() ? "WKC 异常 "+std::to_string(last.wkc)+"/"+std::to_string(expected) : exception;
        if (!exception.empty() || bad >= max_bad || now-bad_since >= max_bad_time) {
            fault(reason,"link_fault",occurred,seq);
        } else {
            control.pause(last_good ? last_good : now);
            if (pending && pending->action == "bridge_release") {
                end_pending("unknown","",{{"policy_registered",true},{"policy_confirmed",false},
                                          {"output_confirmation",confirmation(true)}});
            } else end_pending("unknown","本轮输出目标缺少回执，设备可能已收到请求");
            if (bad == 1) emit("diagnostic",{{"category","runtime"},{"severity","warning"},{"message",reason},
                {"wkc",last.wkc},{"expected_wkc",expected},{"output_confirmation",confirmation(true)},
                {"timing",{{"send_ns",last.send_ns},{"return_ns",last.receive_ns},{"planned_ns",last.planned_ns},
                           {"finished_ns",last.finished_ns}}}},occurred,seq);
        }
    } else {
        bad = bad_since = 0; last_good = now; if (!good_since) good_since = now;
        watchdog_refreshed = last.send_ns ? last.send_ns : now;
        observation.observe(1,now);
        if (health != "NORMAL") {
            health = "RECOVERING";
            if (observation.stable) {
                health = "NORMAL";
                if (reason != waiting_for_zero_cycles) reason.clear();
                control.recover(now);
                emit("diagnostic",{{"category","runtime"},{"severity","info"},{"message","连续有效周期通过恢复观察"}},
                     occurred,seq);
            }
        }
        if (!reason.empty() && reason == waiting_for_zero_cycles && ready(now)) reason.clear();
        const auto& targets = control.targets();
        zero_status = std::any_of(targets.begin(),targets.end(),[](double v){return v!=0.0;}) ?
                      "有非零目标" : "零目标已收到 WKC 确认";
        if (control.take_interlock_change()) {
            capture_locks();
            interlock_pending = true;
        }
        if (interlock_pending && !interrupted()) {
            const auto started = clock();
            try {
                interlock_pending = !bus->zero_interlocks(lock_mask);
            } catch (const std::exception& e) {
                control.zero();
                fault(std::string("锁零替代值无法确认，已撤权并请求零输出：")+e.what(),
                      "zero_interlock_failure",clock(),seq,true);
            }
            management_cost += clock()-started;
        }
        if (pending && !interlock_pending && !interrupted()) {
            control.commit_grants();
            if (pending->counter.empty()) end_pending("completed","",status());
            else {
                auto counters = bus->counter_status();
                auto it = counters.find(pending->counter);
                if (it != counters.end() && it->at("state") == "complete") {
                    auto value = status(); value["counter"] = *it; end_pending("completed","",std::move(value));
                } else if (it != counters.end() && it->at("state") == "failed") {
                    end_pending("unknown",it->value("error",std::string("设备未确认预置")));
                }
            }
        }
    }
    if(!protections.empty() && (!ok || !interlock_pending) && !interrupted())
        end_protections(ok,"本轮保护目标缺少回执，设备可能已收到请求");
    if (management) {
        const auto started = clock();
        publish_management(*read,std::move(*management),seq,!raw_hazard.cause && !watchdog_gap && online());
        management_cost += clock()-started;
    }
    last.health = health == "NORMAL" ? SampleHealth::healthy : health == "TOLERATING" ? SampleHealth::degraded :
                  health == "RECOVERING" ? SampleHealth::recovering : SampleHealth::fault;
    last.connection = online() ? SampleConnection::operational : SampleConnection::disconnected;
    last.safety = safety; last.safety_cycle_seq = safety_seq;
    last.safety_send_ns=safety_send; last.safety_receive_ns=safety_receive; last.safety_wkc=safety_wkc;
    if(safety_wkc_known) last.flags|=sample_safety_wkc_present;
    if(safety_seq==seq) last.flags|=sample_safety_attempted;
    for(size_t i=0;i<ao.size();++i) {
        ao[i].last_ack_target=last_ack_targets[i];
        if(safety_seq) { ao[i].safety_target=safety_targets[i]; ao[i].state|=ao_safety_present; }
    }
    int64_t correction = 0;
    if (ok && dc_enabled && (last.flags & sample_dc_present)) {
        auto step = static_cast<int64_t>(period), target = -std::min<int64_t>(step/4,ms);
        auto phase = (last.dc_time_ns % step - target + step/2) % step;
        if (phase < 0) phase += step;
        dc_error = phase-step/2;
        dc_integral = std::clamp(dc_integral+dc_error,-step*100,step*100);
        correction = std::clamp(-dc_error/100-dc_integral/20000,-step/10,step/10);
    }
    next += static_cast<uint64_t>(static_cast<int64_t>(period)+correction);
    last.published_ns = clock();
    const auto n = encode_sample(bytes.data(),bytes.size(),last,ai.data(),ai.size(),ao.data(),ao.size(),
                                 typed.data(),typed.size());
    if (!n) throw std::logic_error("configured sample layout failed to encode");
    const bool published=port.offer(seq,bytes.data(),n);
    if (trace) {
        trace->offer_end_ns=clock(); trace->phases|=offer_returned;
        if (published) trace->phases|=offer_published;
    }
    if (!published) ++drops;
    dirty_samples = true;
    return !esc_read ? selected : std::nullopt;
}

bool Engine::Impl::management_reachable(const Read& job) const {
    return job.category != "diagnostic" || reachable.at(job.position-1);
}

ReadOutcome Engine::Impl::apply_management(const Read& job, json r, uint64_t timestamp, bool attached) {
    auto& g = groups[job.group];
    auto state = r.at("status").get<std::string>();
    ReadOutcome outcome{nullptr,timestamp};
    if(job.category=="state" && state=="ok") {
        const auto& raw=r.at("value");
        const unsigned al = raw.is_array() && raw.size()==6 ?
            raw.at(0).get<unsigned>() | raw.at(1).get<unsigned>() << 8 : 0;
        if(!recognized_al(al)) {
            state="error"; r["error"]="从站没有返回可识别的 AL 状态";
        } else {
            unsigned code = raw.at(4).get<unsigned>() | raw.at(5).get<unsigned>() << 8;
            if ((al & 31) != 8 || code) {
                outcome.fault_message = "从站退出 OP 或报告 AL 错误";
                outcome.fault_cause = "link_fault";
            }
        }
    }
    const bool late = attached && r.value("deadline_missed",false);
    const bool expired = watchdog_round_expired(job,g,timestamp);
    const bool received = state == "ok";
    r["raw_value"] = r.at("value");
    if ((late || expired) && received) {
        state = "deferred";
        r["value"] = nullptr;
        r["error"] = expired ? "看门狗复合读回已过期，需重新读取各组成项" : "PDO 附读超过本轮截止时间";
    }
    if(job.category=="state" && (state=="ok" || state=="error")) reachable.at(job.position-1)=state=="ok";
    r["read_round"] = g.round;
    if (expired) {
        restart_read_round(g,timestamp);
    } else if (state == "ok") {
        if (job.field=="watchdog_ms" && !g.next_part) g.first_part_ns=timestamp;
        g.values.push_back(r.at("value"));
        if (++g.next_part == g.count) {
            g.updated = g.first_part_ns ? g.first_part_ns : timestamp;
            g.last_values = std::move(g.values);
            g.next_part = 0; g.first_part_ns = 0; g.maintenance = false;
        } else state = "partial";
    } else if (state == "needs_maintenance" || state == "error" || state=="unavailable") {
        // Repeat a composite from its first component after changing access mode.
        g.next_part = 0; g.first_part_ns = 0; g.maintenance = state == "needs_maintenance";
    }
    if (!expired && (state == "ok" || state == "error" || state == "needs_maintenance" || state=="unavailable")) {
        g.values = json::array(); ++g.round;
    }
    r["values"] = state == "ok" ? g.last_values : json(nullptr);
    r["status"] = state;
    r.update(json{{"path",job.path},{"category",job.category},{"field",job.field},
                  {"part_count",g.count},{"part_index",job.part},{"signed",job.field == "policy" && job.sub == 0x13},
                  {"freshness",state == "ok" ? "fresh" : g.updated ? "stale" : "unknown"},
                  {"last_success_ns",g.updated ? json(g.updated) : json(nullptr)},{"last_success_values",g.last_values},
                  {"maintenance_pending",g.maintenance}});
    if (!expired) {
        if (state == "ok" || state == "error" || state=="unavailable")
            g.due = timestamp+(job.category == "state" ? 100*ms : 5*second);
        else if (state == "partial" || state == "needs_maintenance") g.due = timestamp;
        g.retry_after = state == "deferred" ? timestamp+100*ms : 0;
    }
    if(r.contains("watchdog_readback")) {
        const auto& snapshot=r.at("watchdog_readback");
        const auto wd_state=snapshot.at("state").get<std::string>();
        const auto timeout = wd_state=="enabled" ? snapshot.at("min_timeout_ns").get<uint64_t>() : 0;
        const bool unsafe = wd_state=="disabled" ||
            (!expired && wd_state=="enabled" && timeout<max_bad_time+std::max<uint64_t>(50*ms,2*period));
        if (!late && !expired) {
            watchdog_readback=freeze(snapshot);
            watchdog_known=wd_state=="enabled" || wd_state=="no_outputs";
            if(wd_state=="enabled") min_watchdog=timeout;
        } else if (wd_state=="unknown" || unsafe) {
            watchdog_readback=freeze(snapshot);
            watchdog_known=false;
        }
        if (unsafe && (!late || received)) {
            outcome.fault_message = "运行中输出看门狗未启用或不足以覆盖容错窗口";
            outcome.fault_cause = "watchdog_changed";
        }
    }
    if(!outcome.fault_cause && state=="ok" && r.contains("watchdog_readback") &&
       (job.field=="sm2_control" || job.field=="watchdog_ms")) {
        auto it=std::find_if(watchdogs.begin(),watchdogs.end(),[&](const Watchdog& wd){return wd.position==job.position;});
        if(it!=watchdogs.end()) {
            for(const auto& module:r.at("watchdog_readback").at("modules")) if(module.at("position")==job.position) {
                it->sm_enabled=module.at("state")=="enabled";
                if(it->sm_enabled) it->timeout_ns=module.at("timeout_ns");
            }
            if(job.field=="sm2_control") it->sm_read_ns=timestamp;
            else it->timer_read_ns=g.updated;
        }
    }
    if (state == "deferred") {
        // Time by which the owner had classified the observation, before fault protection or publication.
        const auto observed = std::max(timestamp,clock()), deadline = r.at("deadline_ns").get<uint64_t>();
        r["lateness_ns"] = observed-std::min(observed,deadline);
    }
    outcome.details = std::move(r);
    return outcome;
}

void Engine::Impl::publish_management(const Read& job, ReadOutcome outcome, uint64_t anchor, bool ordinary) {
    auto details = freeze(std::move(outcome.details));
    management_status[job.category] = details;
    auto& group = groups[job.group];
    const bool deferred = ordinary && !outcome.fault_cause && details->at("status") == "deferred";
    const bool repeat = deferred && group.event && same_deferred(*group.event,*details);
    if (deferred) {
        ++deferred_counts.observed;
        ++group.pending_events;
        group.deferred[job.part].add(details,anchor,outcome.occurred_ns,repeat);
    }
    if (!group.pending_events) {
        group.event.reset();
        emit("management",*details,outcome.occurred_ns,anchor);
        return;
    }
    group.event = std::move(details);
    group.event_cycle = anchor;
    group.event_ns = outcome.occurred_ns;
    const auto now = clock();
    if (repeat && now < group.report_due) {
        ++deferred_counts.coalesced;
        next_deferred_report = std::min(next_deferred_report,group.report_due);
        return;
    }
    report_management(group,now);
}

void Engine::Impl::report_management(ReadGroup& group, uint64_t now) {
    // Carry the closed interval on the newest real read, including a recovery or error.
    // This uses one queue slot and cannot replay an older part over the newer field state.
    auto row = *group.event;
    auto& summary = row["deferred_summary"] = json::array();
    for (const auto& batch : group.deferred) if (batch.count) summary.push_back(batch.summary());
    group.report_due = now+deferred_report_interval;
    if (emit("management",std::move(row),group.event_ns,group.event_cycle)) {
        deferred_counts.reported += group.pending_events;
        group.pending_events = 0;
        for (auto& batch : group.deferred) batch = {};
    } else {
        next_deferred_report = std::min(next_deferred_report,group.report_due);
    }
}

void Engine::Impl::flush_deferred(uint64_t now, bool all) {
    if (!all && now < next_deferred_report) return;
    next_deferred_report = UINT64_MAX;
    bool sent = false;
    for (auto& group : groups) {
        if (!group.pending_events) continue;
        if (all || (!sent && group.report_due <= now)) {
            report_management(group,now);
            sent = true;
        }
        if (group.pending_events) next_deferred_report = std::min(next_deferred_report,group.report_due);
    }
}

json Engine::Impl::unreported_deferred() const {
    auto rows = json::array();
    for (const auto& group : groups)
        for (const auto& batch : group.deferred) if (batch.count) rows.push_back(batch.summary());
    return {{"connection_epoch",scope.connection_epoch},{"fields",std::move(rows)}};
}

void Engine::Impl::read_one(const Read& job, uint64_t deadline, bool maintenance_mode) {
    const auto queued = groups[job.group].due;
    json result;
    try {
        result = management_reachable(job) ?
            bus->management_read(job.position,job.address,job.sub,job.size,queued,deadline,maintenance_mode) :
            unattempted_management(job,queued,deadline,clock());
    } catch (const std::exception& e) {
        result = unattempted_management(job,queued,deadline,clock(),e.what());
    }
    auto outcome = apply_management(job,std::move(result),clock());
    if (outcome.fault_cause) fault(outcome.fault_message,outcome.fault_cause,outcome.occurred_ns,seq);
    publish_management(job,std::move(outcome),seq,!maintenance_mode && online());
}

bool Engine::Impl::current_management(const ReadSelection& selected) const {
    if (selected.cycle != seq || selected.epoch != current_trace_epoch || selected.index >= reads.size()) return false;
    const auto& job = reads[selected.index];
    const auto& group = groups[job.group];
    return selected.part == job.part && selected.part == group.next_part && selected.round == group.round;
}

std::optional<ReadSelection> Engine::Impl::select_management(uint64_t now) {
    if (!online() || now < next_management || reads.empty() || interrupted(now)) return std::nullopt;
    uint64_t earliest = now+100*ms;
    for (size_t i=0;i<reads.size();++i) {
        const auto index = read_cursor;
        read_cursor = (read_cursor+1)%reads.size();
        const auto& job = reads[index];
        auto& g = groups[job.group];
        if (watchdog_round_expired(job,g,now)) restart_read_round(g,now);
        if (g.maintenance || job.part != g.next_part) continue;
        auto available = std::max(g.due,g.retry_after);
        if (now < available) { earliest = std::min(earliest,available); continue; }
        next_management = now+std::min(period,5*ms);
        return ReadSelection{index,job.part,seq,g.round,current_trace_epoch};
    }
    next_management = earliest;
    return std::nullopt;
}

json Engine::Impl::maintenance(const json& args, uint64_t deadline) {
    const auto start = clock();
    auto target = args.value("target",std::string("parameter"));
    require(target == "diagnostic" || target == "parameter","维护读取类型无效");
    require(ready(start),"等待设备通信稳定后再进入零输出维护窗口");
    deadline = std::min(deadline,start+50*ms);
    require(deadline >= start+25*ms,"命令剩余时间不足以进入零输出维护窗口");
    auto it = std::find_if(reads.begin(),reads.end(),[&](const Read& r){
        auto& g = groups[r.group];
        return r.category == target && g.maintenance && r.part == g.next_part &&
               (!args.contains("path") || args.at("path") == r.path);
    });
    require(it != reads.end(),"没有与请求匹配的待维护读取");
    // The fixed SOEM mailbox send+receive reserve is 22 ms. Also cover a
    // second PDO timeout on each side and one complete scheduled period.
    auto exchange_budget=uint64_t(config->at("hardware").value("receive_timeout_us",2000))*1000;
    auto needed=22*ms+2*exchange_budget+period;
    require(watchdog_known,"输出看门狗回读未知，无法核准维护窗口");
    for(const auto& wd:watchdogs)
        require(wd.sm_enabled && wd.timeout_ns>needed && start-wd.timer_read_ns<watchdog_read_max_age &&
                start-wd.sm_read_ns<watchdog_read_max_age,
                "输出看门狗回读过期或最短超时不能覆盖本次维护读取");
    zero("维护读取期间输出保持锁定");
    const auto before = safety_exchange("maintenance_zero_before",false);
    if (before.at("state") != "acknowledged" || before.at("error")!="") {
        fault("进入维护前未确认零目标","maintenance_zero_failure",clock(),seq);
        throw std::runtime_error("未收到零目标回执，维护读取已取消");
    }
    require(!interrupted(),"收到优先保护请求，维护读取已取消");
    read_one(*it,deadline,true);
    const auto after = safety_exchange("maintenance_zero_after");
    if (safety != SampleReceipt::acknowledged || after.at("error")!="") {
        fault("退出维护时未确认零目标","maintenance_zero_failure",clock(),seq);
        throw std::runtime_error("维护完成后输出状态无法确认");
    }
    auto readback = *management_status.at(target);
    emit("diagnostic",{{"category","connection"},{"severity","info"},{"message","零输出维护窗口已结束"},
                       {"maintenance",readback},{"before",before},{"after",after}},clock(),seq);
    return {{"target",target},{"readback",std::move(readback)},{"protection",after}};
}

void Engine::Impl::shutdown(std::string cause) {
    if (stopped) return;
    intent = std::move(cause);
    const auto& why = intent;
    stopped = true; desired = false; retry_at = 0;
    shutdown_was_online = online();
    control.zero();
    if (bus) {
        // Hardware::close always cancels its handshake bits before the final
        // physical-zero exchange. A failed status/cancellation report must
        // never skip the final INIT and NIC release.
        try { bus->cancel_counters(why); } catch (const std::exception& e) { last_error = e.what(); }
        shutdown_close_started = shutdown_was_online;
        safe_close(true);
        if (shutdown_was_online) shutdown_protection = protection;
    }
    connection = "DISCONNECTED"; health = "NORMAL"; reason = why;
    end_pending("unknown",why);
    end_protections(false,why);
    if (dirty_samples) { port.notify_samples(); dirty_samples = false; }
    flush_deferred(clock(),true);
    shutdown_data = identity(scope);
    shutdown_data.update(json{{"event","native_cleanup"},{"reason",why},{"session",session},{"cycle_seq",seq},
        {"occurred_ns",clock()},{"was_online",shutdown_was_online},{"protection",*protection},{"zero",zero_status},
        {"zero_requested",shutdown_was_online},{"zero_acknowledged",shutdown_was_online ? json(protection->at("state") == "acknowledged") : json(nullptr)},
        {"source_drops",drops},{"lost_results",lost_results},{"lost_events",lost_events},
        {"management_deferred_events",deferred_counts.render()},{"unreported_deferred",unreported_deferred()},
        {"status_enqueue_drops",lost_status},{"status_capture_failures",status_capture_failures},
        {"status_build_failures",port.status_build_failures()}});
    if (shutdown_read) shutdown_data["attached_fault_evidence"] = attached_fault_details(*shutdown_read);
    const bool queued=emit("shutdown",shutdown_data,clock());
    shutdown_data["control_event_queued"]=queued;
}

uint64_t Engine::Impl::step(TraceStep* trace, soem_pdo_trace_t* soem_trace) {
    if (stopped) return 0;
    auto now = clock();
    if (trace) { trace->step_enter_ns=now; trace->phases|=step_entered; }
    if (port.ready()) handshook = true;
    if (auto why = stop_reason(now)) { shutdown(why); return 0; }
    auto generation = port.emergency_generation();
    if (generation != emergency) {
        emergency = generation;
        output_generation_floor = std::max(output_generation_floor,port.write_generation());
        control.zero();
        zero("优先清零已请求"); port.acknowledge_emergency(generation);
        if (connection=="CONNECTING") {
            desired=false; retry_at=0; safe_close(true); connection="DISCONNECTED"; health="NORMAL";
        }
        if (online()) next = now;
    }
    if (!handshook) return now+ms;
    if (pending && now >= pending->deadline) {
        if (!pending->counter.empty()) end_pending("unknown","计数预置已超出截止时间，已撤销请求位");
        else {
            output_generation_floor = std::max(output_generation_floor,port.write_generation());
            zero("待完成控制命令已超出截止时间，已请求清零锁定");
        }
        if(connection=="CONNECTING") {
            desired=false; retry_at=0; safe_close(true); connection="DISCONNECTED"; health="NORMAL";
        }
    }
    if (waiting_hello && port.ready()) waiting_hello=false;
    if (connection=="CONNECTING" && !waiting_hello && port.ready()) {
        try {
            require(!pending || pending->generation==port.write_generation(),"stale_generation");
            if(pending) { active_generation=pending->generation; active_deadline=pending->deadline; }
            enter_op(); end_pending("completed","",status());
        } catch(const std::exception& e) {
            auto evidence = fail_connect_setup("configure",e);
            end_pending("rejected",reason,nullptr,std::move(evidence));
        }
        active_deadline=0;
        now=clock();
        if (interrupted()) return now;
    }
    if (online() && (control.stale_owner(port.write_generation()) ||
        (pending && pending->action != "zero" && pending->generation != port.write_generation()))) {
        fault("控制租约代次失效","control_lease_lost",now,0);
    }
    const bool operational=online();
    if (trace && operational) {
        trace->schedule_check_ns=now; trace->entry_deadline_ns=next; trace->phases|=schedule_checked;
    }
    bool ran = operational && now >= next;
    std::optional<ReadSelection> mailbox;
    if (ran) {
        // Missing slots are counted, never replayed. Preserve a normally late
        // wake-up as the same slot until at least one complete period elapsed.
        uint64_t skipped = (now-next)/period;
        if (trace) trace->entry_skipped=skipped;
        if (skipped) {
            next += skipped*period; missed += skipped; scheduled += skipped;
            observation.observe(2,now);
            good_since = 0;
        }
        mailbox=cycle(now,trace,soem_trace);
    }
    if (shutdown_read) {
        shutdown(shutdown_read->stop_cause);
        return 0;
    }
    now = clock();
    if (interrupted()) return now;
    if (auto frame = port.receive()) {
        handle(*frame,now); command_cost += clock()-now;
    }
    now=clock();
    if (!bus && retry_at && now >= retry_at && desired && autoreconnect && port.ready() && lease_ok(now) && !interrupted()) {
        try { connect(interface_name); } catch (const std::exception&) { /* connect retained evidence and backoff */ }
    }
    now = clock();
    if (interrupted()) return now;
    if (mailbox && online() && last.error == SampleError::none && now < next && current_management(*mailbox)) {
        read_one(reads[mailbox->index],next,false);
        management_cost += clock()-now;
    }
    now = clock();
    if (dirty_samples && (now >= next_notify || !online())) {
        port.notify_samples(); dirty_samples = false; next_notify = now+5*ms;
    }
    if (now >= next_status && port.ready()) {
        try { publish_status(now); }
        catch (const std::exception&) {
            ++status_capture_failures;
            last_status_drop_event=event_seq;
            last_status_drop_cycle=seq;
            last_status_drop_epoch=scope.connection_epoch;
        }
        next_status = now+50*ms;
    }
    if (now >= next_deferred_report && !interrupted()) {
        const auto started = clock();
        flush_deferred(started,false);
        management_cost += clock()-started;
    }
    // After any overrun, advance past elapsed deadlines before sleeping.
    now = clock();
    if (trace && ran && online()) {
        trace->tail_check_ns=now; trace->tail_deadline_ns=next; trace->phases|=tail_checked;
    }
    if (ran && online() && next <= now) {
        auto skipped = (now-next)/period+1;
        if (trace) trace->tail_skipped=skipped;
        next += skipped*period; scheduled += skipped; missed += skipped; observation.observe(2,now);
        good_since = 0;
    }
    if (trace && (trace->phases & tail_checked)) trace->tail_next_ns=next;
    return online() ? std::min(next,now+ms) : now+ms;
}

Engine::Engine(Scope scope, EnginePort& port, size_t slot_bytes, DeviceFactory factory,
               std::function<uint64_t()> clock)
    : impl_(std::make_unique<Impl>(std::move(scope),port,slot_bytes,std::move(factory),std::move(clock))) {}
Engine::~Engine() {
    if (!impl_->stopped) try { impl_->shutdown("engine_exit"); } catch (...) {}
}
uint64_t Engine::step(TraceStep* trace, soem_pdo_trace_t* soem_trace) {
    if (!trace) return impl_->step(nullptr,nullptr);
    trace->entry_epoch=impl_->current_trace_epoch;
    try {
        trace->next_wake_ns=impl_->step(trace,soem_trace);
        trace->phases|=step_returned;
    } catch (...) {
        trace->end_epoch=impl_->current_trace_epoch; trace->step_exit_ns=impl_->clock();
        trace->phases|=step_finished|step_threw;
        throw;
    }
    trace->end_epoch=impl_->current_trace_epoch; trace->step_exit_ns=impl_->clock(); trace->phases|=step_finished;
    return trace->next_wake_ns;
}
void Engine::shutdown(const std::string& reason) { impl_->shutdown(reason); }
bool Engine::is_pdo_deadline(uint64_t wake_ns) const {
    return !impl_->stopped && impl_->online() && wake_ns==impl_->next;
}
bool Engine::wait_priority_requested(uint64_t now_ns) const {
    return impl_->interrupted(now_ns);
}
json Engine::status() const { return impl_->status(); }
json Engine::shutdown_record() const {
    const auto& state = *impl_;
    if (!state.stopped || state.shutdown_data.contains("zero_acknowledged")) return state.shutdown_data;
    // Destruction may still attempt a final zero. Only a receipt from this shutdown
    // can establish its outcome. A previous ordinary or protective PDO cannot.
    auto record = identity(state.scope);
    record.update(json{{"event","native_cleanup_incomplete"},{"reason",state.intent},
        {"session",state.session},{"cycle_seq",state.seq},{"was_online",state.shutdown_was_online},
        {"zero_requested",state.shutdown_close_started ? json(true) : json(nullptr)},
        {"protection",state.shutdown_protection ? *state.shutdown_protection : json(nullptr)},
        {"zero_acknowledged",state.shutdown_protection ? json(state.shutdown_protection->at("state")=="acknowledged") : json(nullptr)},
        {"control_event_queued",false}});
    return record;
}

} // namespace viewer
