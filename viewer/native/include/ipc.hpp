#pragma once

#include "json.hpp"

#include <array>
#include <cstddef>
#include <cstdint>
#include <functional>
#include <memory>
#include <optional>
#include <string>
#include <vector>

namespace viewer {

struct Scope {
    std::string run_id, bus_id, connection_epoch;
};

struct RingLayout {
    Scope scope;
    uint32_t capacity, slot_bytes;
    uint64_t first_cycle_seq = 1;
};

enum class FrameKind : uint16_t { hello = 1, command, result, query, event };
struct Frame {
    FrameKind kind;
    json payload;
};
// Owns the frozen values needed to construct one complete status EVENT.
using StatusTask = std::function<Frame()>;
struct StatusStamp {
    Scope scope;
    uint64_t revision = 0, event_seq = 0, cycle_seq = 0, captured_ns = 0;
};

constexpr size_t frame_header_bytes = 12;
constexpr size_t ring_header_bytes = 320;
constexpr size_t slot_header_bytes = 16;
// Control header "<4sHH": ECVH, version 1, 64 bytes. Each offset is an aligned
// little-endian uint64. The manager writes all words except emergency_ack.
namespace control_offset {
constexpr size_t emergency = 8;
constexpr size_t lease_ns = 16;
constexpr size_t stop = 24;
constexpr size_t emergency_ack = 32;
constexpr size_t write_generation = 40;
constexpr size_t received_frames = 48;
}
uint32_t frame_body_length(const uint8_t* header, size_t size);
std::vector<uint8_t> encode_frame(const Frame& frame);
Frame decode_frame(const uint8_t* bytes, size_t size);
uint64_t monotonic_ns();
std::wstring ring_name(const std::wstring& token, const Scope& scope);

// 单个通信执行线程调用 try_receive、try_send 和 offer。管道线程独立处理编解码及等待。
class IpcEndpoint {
public:
    IpcEndpoint(std::wstring token, RingLayout layout, uint32_t parent_pid);
    ~IpcEndpoint();
    IpcEndpoint(const IpcEndpoint&) = delete;
    IpcEndpoint& operator=(const IpcEndpoint&) = delete;

    void start();
    // Connection setup only. A new mapping starts at sequence 1. Wait for ready()
    // after the matching HELLO acknowledgement before acting on new commands.
    void change_scope(Scope scope);
    bool ready() const;
    bool disconnected() const;
    std::string io_error() const;
    bool parent_alive() const;
    uint64_t emergency_generation() const;
    uint64_t write_generation() const;
    void acknowledge_emergency(uint64_t generation);
    uint64_t lease_ns() const;
    bool stop_requested() const;
    std::optional<Frame> try_receive();
    bool try_send(Frame frame);
    bool try_send_status(StatusTask task, StatusStamp stamp);
    uint64_t status_build_failures() const;
    // Final delivery evidence after close() has joined the pipe writer.
    json terminal_status_delivery() const;
    // Teardown only. True when all accepted RESULT/EVENT frames have completed
    // WriteFile and the manager has counted their receipt. Durable storage is separate.
    bool flush_for(uint32_t milliseconds);
    bool offer(uint64_t seq, const void* data, size_t size);
    uint64_t dropped_samples() const;
    void notify_samples();
    void close();  // Cancel pipe I/O and join its threads. Object destruction releases mappings.

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

} // namespace viewer
