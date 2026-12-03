#pragma once

#include "hardware.hpp"
#include "ipc.hpp"

#include <functional>
#include <memory>

namespace viewer {
struct TraceStep;

// The engine runs on the thread that constructs every BusDevice. The transport
// seam also lets tests drive the production state machine with a virtual clock.
class EnginePort {
public:
    virtual ~EnginePort() = default;
    virtual bool ready() const = 0;
    virtual bool disconnected() const = 0;
    virtual bool parent_alive() const = 0;
    virtual bool stop_requested() const = 0;
    virtual uint64_t emergency_generation() const = 0;
    virtual void acknowledge_emergency(uint64_t) = 0;
    virtual uint64_t lease_ns() const = 0;
    virtual uint64_t write_generation() const = 0;
    virtual std::optional<Frame> receive() = 0;
    virtual bool send(Frame) = 0;
    virtual bool send_status(StatusTask, StatusStamp) = 0;
    virtual uint64_t status_build_failures() const = 0;
    virtual void change_scope(Scope) = 0;
    virtual bool offer(uint64_t seq, const void* data, size_t bytes) = 0;
    virtual void notify_samples() = 0;
};

using Cancelled = std::function<bool()>;
using DeviceFactory = std::function<std::unique_ptr<BusDevice>(const std::string&, Cancelled)>;

class Engine {
public:
    Engine(Scope scope, EnginePort& port, size_t slot_bytes, DeviceFactory factory,
           std::function<uint64_t()> clock = monotonic_ns);
    ~Engine();
    Engine(const Engine&) = delete;
    Engine& operator=(const Engine&) = delete;

    // Complete due protection, at most one scheduled PDO, one command, and
    // one management item. An ESC read can travel with the scheduled PDO.
    // Returns the next wake time, or zero after cleanup.
    uint64_t step(TraceStep* trace = nullptr, soem_pdo_trace_t* soem_trace = nullptr);
    bool is_pdo_deadline(uint64_t wake_ns) const;
    bool wait_priority_requested(uint64_t now_ns) const;
    void shutdown(const std::string& reason);
    json status() const;
    json shutdown_record() const;

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

} // namespace viewer
