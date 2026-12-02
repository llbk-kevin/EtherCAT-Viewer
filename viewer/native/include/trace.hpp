#pragma once

#include "ipc.hpp"
#include "soem_pdo_trace.h"
#include <filesystem>
#include <stdexcept>
#include <string_view>
#include <type_traits>

namespace viewer {

// ECVT v1 is independent of the shared ECVS wire format. All times use the
// same QPC nanoseconds as the samples. Missing stages have their validity bit clear.
enum TracePhase : uint32_t {
    step_entered=1u<<0, schedule_checked=1u<<1, pdo_attempted=1u<<2, decode_finished=1u<<3,
    offer_returned=1u<<4, offer_published=1u<<5, tail_checked=1u<<6, step_returned=1u<<7,
    step_threw=1u<<8, wait_checked=1u<<9, wait_bypassed=1u<<10, timer_set_entered=1u<<11,
    timer_set_returned=1u<<12, timer_set_ok=1u<<13, wait_returned=1u<<14, wait_ok=1u<<15,
    ordinary_exchange_error=1u<<16, step_finished=1u<<17,
    hybrid_wait=1u<<18, early_timer=1u<<19, spin_only=1u<<20, spin_entered=1u<<21,
    spin_completed=1u<<22, wait_priority_abort=1u<<23, timer_before_tail=1u<<24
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

struct SoemTraceStep {
    TraceStep step;
    soem_pdo_trace_t soem{};
};
static_assert(std::is_trivially_copyable_v<SoemTraceStep> && sizeof(SoemTraceStep)==480);
static_assert(offsetof(SoemTraceStep,soem)==320);

struct TraceSlot {
    TraceStep* step=nullptr;
    soem_pdo_trace_t* soem=nullptr;
};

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
    TimingTrace(const std::filesystem::path& target, size_t capacity, Scope initial_scope, bool soem_trace=false);
    TraceSlot begin_step() noexcept;
    // Called after zero/INIT, bounded control drain and pipe close.
    void write(bool high_resolution_timer, const json& shutdown_record, int exit_code, uint32_t spin_tail_us=0) const;
private:
    std::filesystem::path target_;
    Scope initial_;
    std::vector<TraceStep> rows_;
    std::vector<SoemTraceStep> soem_rows_;
    uint64_t qpc_hz_=0;
    size_t used_=0;
    uint64_t dropped_=0;
};

constexpr uint32_t max_spin_tail_us=900;
constexpr uint64_t spin_priority_poll_ns=25'000;
uint32_t parse_spin_tail_us(std::wstring_view value);
bool parse_soem_trace(std::wstring_view value, bool timing_trace);

// set_timer takes a negative relative due time in 100 ns units. A wait return
// always timestamps the OS wait itself, including when a spin follows it.
template<class Clock, class SetTimer, class Wait>
void timer_wait_ns(uint64_t remaining, TraceStep* row, Clock& clock, SetTimer& set_timer, Wait& wait) {
    const auto due=-static_cast<int64_t>(remaining/100+(remaining%100!=0));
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

template<class Clock, class SetTimer, class Wait>
void wait_until_ns(uint64_t target, TraceStep* row, Clock clock, SetTimer set_timer, Wait wait) {
    const auto now=clock();
    if (row) { row->wait_checked_ns=now; row->phases|=wait_checked; }
    if (target<=now) {
        if (row) row->phases|=wait_bypassed;
        return;
    }
    timer_wait_ns(target-now,row,clock,set_timer,wait);
}

template<class Clock, class SetTimer, class Wait, class Priority, class Pause>
void wait_for_pdo_ns(uint64_t target, uint32_t tail_us, TraceStep* row, Clock clock, SetTimer set_timer,
                     Wait wait, Priority priority, Pause pause) {
    if (!tail_us) return wait_until_ns(target,row,clock,set_timer,wait);
    if (tail_us>max_spin_tail_us) throw std::invalid_argument("spin tail exceeds 900 microseconds");
    const uint64_t tail_ns=uint64_t(tail_us)*1000;
    auto now=clock();
    if (row) { row->wait_checked_ns=now; row->phases|=wait_checked|hybrid_wait; }
    if (target<=now) {
        if (row) row->phases|=wait_bypassed;
        return;
    }
    auto interrupted=[&]() {
        if (!priority(now)) return false;
        if (row) row->phases|=wait_priority_abort;
        return true;
    };
    if (interrupted()) return;
    now=clock();
    if (now>=target) {
        if (row) row->phases|=wait_bypassed;
        return;
    }
    if (target-now>tail_ns) {
        if (row) row->phases|=early_timer;
        timer_wait_ns(target-now-tail_ns,row,clock,set_timer,wait);
        now=clock();
        if (interrupted() || now>=target) return;
        if (target-now>tail_ns) {
            // An unexpectedly early timer signal cannot extend the busy-wait
            // budget. The owner will recalculate the still-pending deadline.
            if (row) row->phases|=timer_before_tail;
            return;
        }
    } else if (row) row->phases|=spin_only;

    if (row) row->phases|=spin_entered;
    auto checked=now;
    while (now<target) {
        pause();
        now=clock();
        if (now>=target || now-checked>=spin_priority_poll_ns) {
            if (interrupted()) return;
            checked=now;
        }
    }
    if (row) row->phases|=spin_completed;
}

} // namespace viewer
