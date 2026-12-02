#pragma once

#include "ipc.hpp"
#include <filesystem>
#include <stdexcept>
#include <type_traits>

namespace viewer {

// ECVT v1 is independent of the shared ECVS wire format. All times use the
// same QPC nanoseconds as the samples. Missing stages have their validity bit clear.
enum TracePhase : uint32_t {
    step_entered=1u<<0, schedule_checked=1u<<1, pdo_attempted=1u<<2, decode_finished=1u<<3,
    offer_returned=1u<<4, offer_published=1u<<5, tail_checked=1u<<6, step_returned=1u<<7,
    step_threw=1u<<8, wait_checked=1u<<9, wait_bypassed=1u<<10, timer_set_entered=1u<<11,
    timer_set_returned=1u<<12, timer_set_ok=1u<<13, wait_returned=1u<<14, wait_ok=1u<<15,
    ordinary_exchange_error=1u<<16, step_finished=1u<<17
};
enum ExchangePhase : uint32_t {
    send_entered=1u<<0, send_returned=1u<<1, receive_entered=1u<<2, receive_returned=1u<<3
};

using TraceEpoch = std::array<char,32>; // NUL-filled = initial_epoch in the file header; otherwise the 32 hex digits.
struct TraceExchange {
    uint64_t send_begin_ns=0, send_end_ns=0, receive_begin_ns=0, receive_end_ns=0;
    int32_t send_result=0, wkc=0;
    uint32_t phases=0, reserved=0;
};
struct TraceStep {
    TraceEpoch entry_epoch{}, pdo_epoch{}, end_epoch{};
    uint64_t step_id=0, cycle_seq=0, scheduled_seq=0, period_ns=0;
    uint64_t step_enter_ns=0, schedule_check_ns=0, entry_deadline_ns=0, entry_skipped=0, planned_ns=0;
    uint64_t decode_end_ns=0, offer_end_ns=0, tail_check_ns=0, tail_deadline_ns=0, tail_skipped=0, tail_next_ns=0;
    uint64_t step_exit_ns=0, next_wake_ns=0, wait_checked_ns=0, timer_set_begin_ns=0, timer_set_end_ns=0, wait_return_ns=0;
    uint32_t phases=0, reserved=0;
    TraceExchange exchange{};
};
static_assert(std::is_trivially_copyable_v<TraceStep> && sizeof(TraceExchange)==48 && sizeof(TraceStep)==320);
static_assert(offsetof(TraceStep,step_id)==96 && offsetof(TraceStep,phases)==264 && offsetof(TraceStep,exchange)==272);

struct TraceHeader {
    char magic[4]={'E','C','V','T'};
    uint16_t version=1, header_bytes=48;
    uint32_t row_bytes=sizeof(TraceStep), metadata_bytes=0;
    uint64_t capacity=0, rows=0, dropped_steps=0, first_dropped_step=0;
};
static_assert(std::is_trivially_copyable_v<TraceHeader> && sizeof(TraceHeader)==48);

class TimingTrace {
public:
    static constexpr size_t default_capacity=65536, max_capacity=131072;
    TimingTrace(const std::filesystem::path& target, size_t capacity, Scope initial_scope);
    TraceStep* begin_step() noexcept;
    // Called after zero/INIT, bounded control drain and pipe close.
    void write(bool high_resolution_timer, const json& shutdown_record, int exit_code) const;
private:
    std::filesystem::path target_;
    Scope initial_;
    std::vector<TraceStep> rows_;
    size_t used_=0;
    uint64_t dropped_=0;
};

// set_timer takes a negative relative due time in 100 ns units. The caller
// supplies the real Win32 operations or deterministic substitutes for tests.
template<class Clock, class SetTimer, class Wait>
void wait_until_ns(uint64_t target, TraceStep* row, Clock clock, SetTimer set_timer, Wait wait) {
    const auto now=clock();
    if (row) { row->wait_checked_ns=now; row->phases|=wait_checked; }
    if (target<=now) {
        if (row) row->phases|=wait_bypassed;
        return;
    }
    const auto due=-static_cast<int64_t>((target-now+99)/100);
    if (row) { row->timer_set_begin_ns=clock(); row->phases|=timer_set_entered; }
    const bool armed=set_timer(due);
    if (row) {
        row->timer_set_end_ns=clock(); row->phases|=timer_set_returned;
        if (armed) row->phases|=timer_set_ok;
    }
    if (!armed) throw std::runtime_error("scheduler timer setup failed");
    const bool woke=wait();
    if (row) {
        row->wait_return_ns=clock(); row->phases|=wait_returned;
        if (woke) row->phases|=wait_ok;
    }
    if (!woke) throw std::runtime_error("scheduler timer wait failed");
}

} // namespace viewer
