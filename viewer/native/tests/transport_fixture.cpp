#include "ipc.hpp"
#include "sample.hpp"

#include <array>
#include <chrono>
#include <iostream>
#include <optional>
#include <stdexcept>
#include <thread>

namespace {

using namespace viewer;
using namespace std::chrono_literals;

void require(bool ready, const char* message) {
    if (!ready) throw std::runtime_error(message);
}

template <class Condition>
void wait_until(const IpcEndpoint& endpoint, Condition ready) {
    const auto deadline = std::chrono::steady_clock::now() + 5s;
    while (!ready()) {
        require(endpoint.parent_alive() && !endpoint.disconnected(), "fixture peer disconnected");
        require(std::chrono::steady_clock::now() < deadline, "fixture operation timed out");
        std::this_thread::sleep_for(1ms);
    }
}

bool offer(IpcEndpoint& endpoint, uint64_t seq) {
    const bool ack = seq != 2;
    SampleHeader sample;
    sample.cycle_seq = seq;
    sample.scheduled_seq = seq + 1;
    sample.missed_slots = 1;
    sample.planned_ns = seq * 1000000;
    sample.send_ns = sample.planned_ns + 10;
    sample.receive_ns = sample.send_ns + 30;
    sample.finished_ns = sample.receive_ns + 15;
    sample.published_ns = sample.finished_ns + 5;
    sample.last_ack_seq = ack ? seq : seq - 1;
    sample.wkc = ack ? 8 : -1;
    sample.expected_wkc = 8;
    sample.flags = sample_wkc_present | sample_dc_present;
    sample.dc_time_ns = -50;
    sample.health = ack ? SampleHealth::healthy : SampleHealth::degraded;
    sample.connection = SampleConnection::operational;
    sample.error = ack ? SampleError::none : SampleError::no_frame;
    sample.output = ack ? SampleReceipt::acknowledged : SampleReceipt::unknown;
    sample.safety = SampleReceipt::acknowledged;
    sample.safety_cycle_seq = 1;
    sample.flags |= sample_safety_wkc_present;
    if (seq == 1) sample.flags |= sample_safety_attempted;
    sample.safety_send_ns = 1000041;
    sample.safety_receive_ns = 1000051;
    sample.safety_wkc = 8;
    sample.period_ns = 1000000;
    sample.interval_ns = seq > 1 ? 1000000 : 0;
    sample.parsing_ns = 15;
    sample.management_ns = 4;
    sample.command_ns = 3;

    SampleAi ai;
    ai.raw = -123;
    ai.flags = 2;
    ai.present = 19;
    ai.status = 7;
    ai.state = ai_status_present;
    if (ack) {
        ai.state |= ai_valid | ai_voltage_present | ai_engineering_present;
        ai.voltage = -0.5;
        ai.engineering = 6.25;
    }

    SampleAo ao;
    ao.requested = 0.5;
    ao.drive = 0.55;
    ao.confirmed = 0.500244140625;
    ao.state = ao_ack_valid | ao_safety_present;
    ao.last_ack_target = 0.5;
    ao.safety_target = 0.0;

    std::array<SampleTyped, 2> typed;
    auto& counter = typed[0];
    counter.kind = SampleTypedKind::counter;
    counter.width = 64;
    counter.state = typed_valid | typed_period_present | typed_frequency_present;
    counter.raw = -(int64_t{1} << 62) + 37;
    counter.raw_bits = UINT64_MAX - 64;
    counter.counter_value = (int64_t{1} << 62) + 123;
    counter.period_ns = 1000;
    counter.frequency_hz = 1234.5;

    auto& temperature = typed[1];
    temperature.kind = SampleTypedKind::temperature;
    temperature.width = 16;
    temperature.resolution = 0.1;

    std::array<uint8_t, 512 - slot_header_bytes> buffer;
    auto size = encode_sample(buffer.data(), buffer.size(), sample, &ai, 1, &ao, 1, typed.data(), typed.size());
    require(size == sample_size(1, 1, typed.size()), "fixture serialization failed");
    return endpoint.offer(seq, buffer.data(), size);
}

Frame receipt(const Frame& frame, const IpcEndpoint& endpoint,
              uint64_t initial_generation, uint64_t initial_lease) {
    const auto& p = frame.payload;
    return {FrameKind::result,
            {{"run_id", p.at("run_id")}, {"bus_id", p.at("bus_id")},
             {"connection_epoch", p.at("connection_epoch")}, {"command_id", p.at("command_id")},
             {"state", "final"}, {"result", {{"status", "fixture_ok"},
                 {"initial_generation", initial_generation}, {"initial_lease", initial_lease},
                 {"write_generation", endpoint.write_generation()}, {"lease_ns", endpoint.lease_ns()}}}}};
}

void serve(const std::wstring& token, uint32_t parent_pid) {
    Scope scope{u8"传输实测", u8"总线", "old"};
    IpcEndpoint endpoint(token, {scope, 2, 512, 1}, parent_pid);
    endpoint.start();
    wait_until(endpoint, [&] { return endpoint.ready(); });
    const auto initial_generation = endpoint.write_generation();
    const auto initial_lease = endpoint.lease_ns();
    require(initial_generation >= 1 && initial_lease > 0, "fixture control page initialized after HELLO");
    require(offer(endpoint, 1) && offer(endpoint, 2) && !offer(endpoint, 3), "fixture ring should be full");
    endpoint.notify_samples();

    std::optional<Frame> retired_result;
    while (!endpoint.stop_requested()) {
        if (auto next = endpoint.try_receive()) {
            const auto& payload = next->payload;
            if (payload.at("connection_epoch") != scope.connection_epoch) {
                require(next->kind == FrameKind::query, "stale command reached the native pipe");
                require(retired_result &&
                        payload.at("connection_epoch") == retired_result->payload.at("connection_epoch") &&
                        payload.at("command_id") == retired_result->payload.at("command_id"),
                        "wrong retained result query");
                require(endpoint.try_send(*retired_result), "fixture response queue is full");
            } else {
                auto result = receipt(*next, endpoint, initial_generation, initial_lease);
                require(endpoint.try_send(result), "fixture response queue is full");
                if (next->kind == FrameKind::command && payload.at("action") == "change_scope") {
                    retired_result = std::move(result);
                    scope.connection_epoch = "new";
                    endpoint.change_scope(scope);
                    wait_until(endpoint, [&] { return endpoint.ready(); });
                    require(offer(endpoint, 1), "new scope should be writable");
                    endpoint.notify_samples();
                }
            }
        }
        const auto emergency = endpoint.emergency_generation();
        if (emergency) endpoint.acknowledge_emergency(emergency);
        if (!endpoint.parent_alive() || endpoint.disconnected()) return;
        std::this_thread::sleep_for(1ms);
    }
    require(endpoint.lease_ns() != 0 && endpoint.write_generation() == 2, "fixture lease was not refreshed");
    require(endpoint.emergency_generation() == 1, "fixture emergency was not sent");
    require(offer(endpoint, 2), "terminal sample omitted");
    require(endpoint.try_send({FrameKind::event,
                               {{"run_id", scope.run_id}, {"bus_id", scope.bus_id},
                                {"connection_epoch", scope.connection_epoch}, {"event_version", 1},
                                {"event_seq", 1}, {"cycle_seq", 2}, {"occurred_ns", monotonic_ns()},
                                {"name", "shutdown"}, {"details", {{"fixture", true}}}}}),
            "terminal event omitted");
    require(endpoint.flush_for(500), "terminal event was not received before pipe shutdown");
}

} // namespace

int wmain(int argc, wchar_t** argv) {
    if (argc != 3) return 2;
    try {
        serve(argv[1], static_cast<uint32_t>(std::stoul(argv[2])));
        return 0;
    } catch (const std::exception& exc) {
        std::cerr << exc.what() << '\n';
        return 1;
    }
}
