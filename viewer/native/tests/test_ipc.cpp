#include "ipc.hpp"
#include <windows.h>
#include <atomic>
#include <chrono>
#include <cstring>
#include <iostream>
#include <stdexcept>
#include <thread>

using namespace viewer;
namespace {
void check(bool condition, const char* message) {
    if (!condition) throw std::runtime_error(message);
}
void rejected(const std::vector<uint8_t>& bytes) {
    try { decode_frame(bytes.data(), bytes.size()); }
    catch (const std::exception&) { return; }
    throw std::runtime_error("invalid frame accepted");
}
std::vector<uint8_t> command(const std::string& arg) {
    const std::string body = R"({"action":"x","args":{"v":)" + arg +
        R"(},"bus_id":"b","command_id":1,"connection_epoch":"e","deadline_ns":1,"run_id":"r","write_generation":1})";
    std::vector<uint8_t> raw(12 + body.size());
    std::memcpy(raw.data(), "ECVP\1\0\2\0", 8);
    const auto size = static_cast<uint32_t>(body.size());
    std::memcpy(raw.data() + 8, &size, 4);
    std::memcpy(raw.data() + 12, body.data(), size);
    return raw;
}
void codec_tests() {
    for (auto arg : {"18446744073709551616", "-9223372036854775809", "1e309", "NaN",
                     R"({"a":0,"a":1})", R"("\ud800")", R"({"\u200b":1})", R"({"\u0085":1})",
                     R"({" bad ":1})", R"("\xff")"}) rejected(command(arg));
    rejected(command(std::string(18, '[') + "0" + std::string(18, ']')));
    rejected(command(std::string("\"") + static_cast<char>(0xfc) + "\""));
    auto frame = command("18446744073709551615");
    check(decode_frame(frame.data(), frame.size()).payload["args"]["v"].get<uint64_t>() == UINT64_MAX, "precision");
    auto v = decode_frame(frame.data(), frame.size());
    auto encoded = encode_frame(v);
    check(decode_frame(encoded.data(), encoded.size()).payload == v.payload, "roundtrip");
    auto corrupt = frame;
    corrupt[4] = 2;
    rejected(corrupt);
    corrupt = frame;
    corrupt[6] = 9;
    rejected(corrupt);
    corrupt = frame;
    corrupt.push_back(32);
    rejected(corrupt);
    frame.pop_back();
    rejected(frame);
}

// The test process exits exactly when the real ring producer touches its source
// buffer, after the slot header but before the release store to the write cursor.
LONG CALLBACK stop_during_copy(EXCEPTION_POINTERS* e) {
    if (e->ExceptionRecord->ExceptionCode == STATUS_GUARD_PAGE_VIOLATION)
        TerminateProcess(GetCurrentProcess(), 37);
    return EXCEPTION_CONTINUE_SEARCH;
}
int peer(const std::wstring& token, uint32_t pid) {
    Scope scope{"实测", "总线", "old"};
    IpcEndpoint endpoint(token, {scope, 2, 64, 1}, pid);
    endpoint.start();
    bool audited_slow_status=false;
    uint64_t next = 1;
    auto until = monotonic_ns() + 20000000000ull;
    while (monotonic_ns() < until) {
        if (!endpoint.parent_alive() || endpoint.stop_requested()) {
            endpoint.close();
            if(audited_slow_status) {
                auto stats=endpoint.terminal_status_delivery();
                check(stats.at("accepted")==1 && stats.at("written")==1 &&
                      stats.at("written_peer_unconfirmed")==1 && stats.at("peer_confirmed")==0 &&
                      stats.at("last_written").at("status_revision")==17,"unacknowledged status not identified");
            }
            return 0;
        }
        if (endpoint.disconnected()) return 5;
        if (auto frame = endpoint.try_receive()) {
            auto& p = frame->payload;
            const auto& action = p.at("action");
            json result;
            std::shared_ptr<std::atomic<bool>> release_status;
            if (action == "produce") {
                uint64_t last = p["args"]["count"];
                for (uint64_t i = 0; i < last; ++i, ++next) endpoint.offer(next, &next, sizeof next);
                endpoint.notify_samples();
                result = {{"drops", endpoint.dropped_samples()}};
            } else if (action == "change") {
                scope.connection_epoch = "new";
                endpoint.change_scope(scope);
                check(!endpoint.ready(), "new epoch unexpectedly ready");
                next = 1;
                continue;
            } else if (action == "control") {
                result = {{"lease", endpoint.lease_ns()}, {"generation", endpoint.write_generation()},
                          {"emergency", endpoint.emergency_generation()}, {"clock", monotonic_ns()}};
                endpoint.acknowledge_emergency(endpoint.emergency_generation());
            } else if (action == "fill-events" || action == "priorities") {
                json event = {{"run_id", scope.run_id}, {"bus_id", scope.bus_id},
                    {"connection_epoch", scope.connection_epoch}, {"event_version", 1},
                    {"event_seq", 1}, {"cycle_seq", nullptr}, {"occurred_ns", monotonic_ns()},
                    {"name", "load"}, {"details", {{"text", std::string(64000, 'x')}}}};
                size_t accepted = 0;
                if (action == "priorities") {
                    auto started = std::make_shared<std::atomic<bool>>(false);
                    release_status = std::make_shared<std::atomic<bool>>(false);
                    auto snapshot = [event,started,release_status] {
                        started->store(true);
                        const auto cutoff=monotonic_ns()+1'000'000'000;
                        while (!release_status->load() && monotonic_ns()<cutoff) std::this_thread::yield();
                        check(release_status->load(),"priority test failed to release status renderer");
                        return Frame{FrameKind::event,event};
                    };
                    check(endpoint.try_send_status(snapshot,{scope,17,1,1,monotonic_ns()}),
                          "writer did not accept deferred status");
                    audited_slow_status=true;
                    const auto cutoff=monotonic_ns()+1'000'000'000;
                    while (!started->load() && monotonic_ns()<cutoff) std::this_thread::yield();
                    check(started->load() && !endpoint.try_send_status(std::move(snapshot),{scope,18,2,2,monotonic_ns()}),
                          "unbounded deferred status");
                    ++accepted; // The test client receives the first synthetic load event from the deferred task.
                }
                while (accepted < 200) {
                    event["event_seq"] = accepted + 1;
                    if (!endpoint.try_send({FrameKind::event, event})) break;
                    ++accepted;
                }
                check(accepted > 0 && accepted < 200, "event queue did not bound slow consumer");
                check(!endpoint.flush_for(20), "flush confirmed unread events");
                if (action == "priorities") {
                    event["name"] = "diagnostic";
                    event["details"] = {{"severity", "error"}};
                    event["event_seq"] = accepted + 1;
                    check(endpoint.try_send({FrameKind::event, std::move(event)}),
                          "normal backlog blocked a fault event");
                }
                endpoint.acknowledge_emergency(endpoint.emergency_generation());
                result = {{"accepted", accepted}};
            } else if (action == "finish") {
                check(endpoint.try_send_status([]() -> Frame { throw std::runtime_error("model render failure"); },
                                               {scope,23,4,3,monotonic_ns()}),
                      "failed to enqueue the status loss probe");
                const auto cutoff=monotonic_ns()+1'000'000'000;
                while (!endpoint.status_build_failures() && monotonic_ns()<cutoff) std::this_thread::yield();
                check(endpoint.status_build_failures()==1 && !endpoint.disconnected(),"status failure closed control pipe");
                result = {{"finished", true}};
            } else if (action == "partial") {
                auto page = VirtualAlloc(nullptr, 4096, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
                check(page != nullptr, "VirtualAlloc");
                std::memset(page, 21, 48);
                check(AddVectoredExceptionHandler(1, stop_during_copy) != nullptr, "guard handler");
                DWORD old;
                check(VirtualProtect(page, 4096, PAGE_READWRITE | PAGE_GUARD, &old) != FALSE, "guard");
                endpoint.offer(next, page, 48);
                throw std::runtime_error("copy did not reach test guard");
            } else throw std::runtime_error("unexpected test action");
            json payload = {{"run_id", scope.run_id}, {"bus_id", scope.bus_id},
                {"connection_epoch", scope.connection_epoch}, {"command_id", p.at("command_id")},
                {"state", "final"}, {"result", std::move(result)}};
            check(endpoint.try_send({FrameKind::result, std::move(payload)}), "result full");
            if (release_status) release_status->store(true);
            if (action == "finish") {
                const bool received=endpoint.flush_for(800);
                endpoint.close();
                auto stats=endpoint.terminal_status_delivery();
                check(stats.at("accepted")==1 && stats.at("assembly_or_encoding_failed")==1 &&
                      stats.at("written")==0 && stats.at("queued_unassembled")==0 &&
                      stats.at("last_build_failure").at("status_revision")==23,"failed renderer lost terminal evidence");
                return received ? 0 : 11;
            }
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(1));
    }
    return 10;
}
} // namespace
int wmain(int argc, wchar_t** argv) {
    try {
        if (argc == 4 && !std::wcscmp(argv[1], L"--peer")) return peer(argv[2], std::stoul(argv[3]));
        codec_tests();
        {
            Scope scope{"r","b","e"};
            auto token=std::to_wstring(GetCurrentProcessId())+L"_pending";
            IpcEndpoint buffered(token,{scope,2,64,1},GetCurrentProcessId());
            check(buffered.try_send_status([]() -> Frame { throw std::logic_error("unstarted writer invoked"); },
                                           {scope,7,8,9,10}),"could not queue isolated status");
            buffered.close();
            auto record=buffered.terminal_status_delivery();
            check(record.at("accepted")==1 && record.at("queued_unassembled")==1 && record.at("written")==0 &&
                  record.at("assembly_or_encoding_failed")==0 && record.at("last_accepted").at("cycle_seq")==9,
                  "queued status lost its scope or was misclassified as delivered");
        }
        const auto before = monotonic_ns();
        std::this_thread::sleep_for(std::chrono::milliseconds(1));
        check(monotonic_ns() > before, "clock");
        return 0;
    } catch (const std::exception& ex) {
        std::cerr << ex.what() << '\n';
        return 1;
    }
}
