#pragma once

#include "json.hpp"
#include "module_codec.hpp"
#include "soem_pdo_trace.h"
#include <array>
#include <functional>
#include <memory>
#include <optional>
#include <stdexcept>
#include <string>
#include <vector>

namespace viewer {

struct TraceExchange;
struct CycleData {
    int wkc = -1, expected_wkc = 0;
    uint64_t send_ns = 0, receive_ns = 0;
    int64_t dc_time_ns = 0;
    bool zero_ack = false, dc_enabled = false, dc_present = false;
    std::vector<AnalogSample> ai;
    std::vector<TypedSample> typed;
};

// Local SOEM call boundaries. A missing timestamp is zero. WKC is the
// observed receive return value, including its negative no-frame sentinel.
struct ExchangeEvidence {
    uint64_t send_ns = 0, receive_ns = 0;
    std::optional<int> wkc;
};

enum class PdoEscStatus { not_attempted, deferred, unknown, error, ok };
struct PdoEscRead {
    int position=0, address=0, size=0;
    uint64_t queued_ns=0, deadline_ns=0, attempt_ns=0, send_ns=0, receive_ns=0;
    PdoEscStatus status=PdoEscStatus::not_attempted;
    std::optional<int> wkc;
    std::array<uint8_t,16> bytes{};
    std::optional<uint64_t> verified_watchdog_timeout_ns;
    const char* reason=nullptr;
    uint16_t station_address=0;
    std::optional<uint16_t> captured, declared;
    std::optional<uint32_t> caplen, wirelen;
};

enum class IdentityVerificationFailure { unreadable, changed };

class IdentityVerificationError final : public std::runtime_error {
public:
    IdentityVerificationError(IdentityVerificationFailure failure, const std::string& message)
        : std::runtime_error(message), failure(failure) {}
    const IdentityVerificationFailure failure;
};

// Only successful, paired readbacks of :13 (raw DAC code) and :05 (mode).
// No SDO is issued when a status snapshot copies these records.
struct VerifiedSubstitute {
    size_t channel;
    uint16_t raw;
    uint64_t time_ns;
};

// The constructing thread owns the NIC, all SOEM access and destruction.
// Returned samples reference a preallocated image only until the next exchange.
class BusDevice {
public:
    virtual ~BusDevice() = default;
    virtual json scan() = 0;
    virtual void configure(const json&, const std::vector<double>&, const std::vector<double>&) = 0;
    virtual const CycleData& exchange(const std::vector<double>& drive, TraceExchange* trace = nullptr,
                                      soem_pdo_trace_t* soem_trace = nullptr, PdoEscRead* attached = nullptr) = 0;
    // Complete a previously selected read using only its ordinary PDO record.
    virtual json attached_management_result(const PdoEscRead& attached) = 0;
    // On the owner thread, collect immediately after an exception and before
    // any subsequent exchange, including protection or close.
    virtual ExchangeEvidence failed_exchange() const noexcept { return {}; }
    virtual void set_timing(uint64_t period_ns, int receive_timeout_us) = 0;
    // During setup, stage the saved lock mask. In OP change at most one
    // substitute value per acknowledged PDO, returning false if more remain.
    virtual bool zero_interlocks(const std::vector<uint8_t>&) { return true; }
    virtual std::vector<VerifiedSubstitute> verified_substitutes() const { return {}; }
    virtual void request_counter(const std::string& channel_id, int64_t value) = 0;
    virtual void cancel_counters(const std::string& reason) = 0;
    virtual json counter_status() const = 0;
    virtual json describe() const = 0;
    // Discovery/configuration may include best-effort or recovery register
    // and object dictionary accesses.
    // Only the hardware owner drains these after the operation or cleanup.
    virtual json take_setup_access_errors() { return json::array(); }
    virtual json management_read(int position, int address, int sub, int size,
                                 uint64_t queued_ns, uint64_t deadline_ns, bool maintenance = false) = 0;
    virtual bool close(bool safe = true) = 0;
};

class Hardware final : public BusDevice {
public:
    explicit Hardware(std::string ifname, std::function<bool()> cancelled = {});
    ~Hardware() override;
    Hardware(const Hardware&) = delete;
    Hardware& operator=(const Hardware&) = delete;

    json scan() override;
    void configure(const json& bus_config, const std::vector<double>& zero_drive,
                   const std::vector<double>& bus_failure_drive) override;
    const CycleData& exchange(const std::vector<double>& drive, TraceExchange* trace = nullptr,
                              soem_pdo_trace_t* soem_trace = nullptr, PdoEscRead* attached = nullptr) override;
    json attached_management_result(const PdoEscRead& attached) override;
    ExchangeEvidence failed_exchange() const noexcept override;
    void set_timing(uint64_t period_ns, int receive_timeout_us) override;
    bool zero_interlocks(const std::vector<uint8_t>& locked) override;
    std::vector<VerifiedSubstitute> verified_substitutes() const override;
    void request_counter(const std::string& channel_id, int64_t value) override;
    void cancel_counters(const std::string& reason) override;
    json counter_status() const override;
    json describe() const override;
    json take_setup_access_errors() override;
    // sub == -1 selects a fixed-position ESC read. All times use the same
    // monotonic QPC nanosecond domain as the pipe and shared sample ring.
    json management_read(int position, int address, int sub, int size,
                         uint64_t queued_ns, uint64_t deadline_ns, bool maintenance = false) override;
    bool close(bool safe = true) override;

private:
    struct Impl;
    std::unique_ptr<Impl> impl_;
};

} // namespace viewer
