#include "trace.hpp"

#include <windows.h>
#include <system_error>

namespace viewer {
namespace {
namespace fs=std::filesystem;

fs::path new_trace_path(const fs::path& target) {
    if (!target.is_absolute() || target.filename().empty() || target.filename()=="." || target.filename()==".." ||
        target.filename().native().find(L':')!=std::wstring::npos)
        throw std::invalid_argument("timing trace requires an absolute filename");
    auto path=fs::canonical(target.parent_path())/target.filename();
    if (fs::symlink_status(path).type()!=fs::file_type::not_found)
        throw std::invalid_argument("timing trace target already exists");
    return path;
}
size_t checked_capacity(size_t n) {
    if (!n || n>TimingTrace::max_capacity) throw std::invalid_argument("timing trace capacity must be 1..131072");
    return n;
}
struct File {
    HANDLE handle;
    ~File() { if (handle!=INVALID_HANDLE_VALUE) CloseHandle(handle); }
    void put(const void* data, size_t size) {
        if (!size) return;
        DWORD done=0;
        if (!WriteFile(handle,data,static_cast<DWORD>(size),&done,nullptr))
            throw std::system_error(GetLastError(),std::system_category(),"writing timing trace");
        if (done!=size) throw std::runtime_error("short timing trace write");
    }
};
}

uint32_t parse_spin_tail_us(std::wstring_view value) {
    const char* error="--spin-tail-us requires an unsigned integer from 0 through 900";
    if (value.empty()) throw std::invalid_argument(error);
    uint32_t result=0;
    for (const auto digit : value) {
        if (digit<L'0' || digit>L'9') throw std::invalid_argument(error);
        result=result*10+static_cast<unsigned>(digit-L'0');
        if (result>max_spin_tail_us) throw std::invalid_argument(error);
    }
    return result;
}

TimingTrace::TimingTrace(const fs::path& target, size_t capacity, Scope scope)
    : target_(new_trace_path(target)), initial_(std::move(scope)), rows_(checked_capacity(capacity)) {
    // Touch every committed page before an adapter can be opened.
    SYSTEM_INFO system{}; GetSystemInfo(&system);
    auto* pages=reinterpret_cast<volatile unsigned char*>(rows_.data());
    const auto size=rows_.size()*sizeof(TraceStep);
    for (size_t i=0;i<size;i+=system.dwPageSize) pages[i]=0;
    pages[size-1]=0;
}
TraceStep* TimingTrace::begin_step() noexcept {
    if (used_==rows_.size()) { ++dropped_; return nullptr; }
    auto& row=rows_[used_++];
    row.step_id=used_;
    return &row;
}
void TimingTrace::write(bool high_resolution_timer, const json& shutdown_record, int exit_code, uint32_t spin_tail_us) const {
    TraceHeader header;
    header.capacity=rows_.size(); header.rows=used_; header.dropped_steps=dropped_;
    header.first_dropped_step=dropped_ ? used_+1 : 0;
    json metadata={
        {"run_id",initial_.run_id},{"bus_id",initial_.bus_id},{"initial_epoch",initial_.connection_epoch},
        {"clock","QPC_ns"},{"timer",high_resolution_timer?"high_resolution":"fallback"},
        {"spin_tail_us",spin_tail_us},{"spin_priority_poll_ns",spin_priority_poll_ns},
        {"owner_thread_id",GetCurrentThreadId()},{"shutdown",shutdown_record},{"exit_code",exit_code},
        {"row_struct","<32s32s32s21QII4QiiII"},
        {"fields",{"entry_epoch","pdo_epoch","end_epoch","step_id","cycle_seq","scheduled_seq","period_ns",
            "step_enter_ns","schedule_check_ns","entry_deadline_ns","entry_skipped","planned_ns","decode_end_ns",
            "offer_end_ns","tail_check_ns","tail_deadline_ns","tail_skipped","tail_next_ns","step_exit_ns",
            "next_wake_ns","wait_checked_ns","timer_set_begin_ns","timer_set_end_ns","wait_return_ns","phases","reserved",
            "send_begin_ns","send_end_ns","receive_begin_ns","receive_end_ns","send_result","wkc","exchange_phases","exchange_reserved"}},
        {"phase_bits",{"step_entered","schedule_checked","pdo_attempted","decode_finished","offer_returned","offer_published",
            "tail_checked","step_returned","step_threw","wait_checked","wait_bypassed","timer_set_entered",
            "timer_set_returned","timer_set_ok","wait_returned","wait_ok","ordinary_exchange_error","step_finished",
            "hybrid_wait","early_timer","spin_only","spin_entered","spin_completed","wait_priority_abort","timer_before_tail"}},
        {"exchange_phase_bits",{"send_entered","send_returned","receive_entered","receive_returned"}}
    };
    const auto text=metadata.dump();
    if (text.size()>UINT32_MAX) throw std::runtime_error("timing trace header too large");
    header.metadata_bytes=static_cast<uint32_t>(text.size());
    File file{CreateFileW(target_.c_str(),GENERIC_WRITE,0,nullptr,CREATE_NEW,FILE_ATTRIBUTE_NORMAL,nullptr)};
    if (file.handle==INVALID_HANDLE_VALUE)
        throw std::system_error(GetLastError(),std::system_category(),"creating new timing trace");
    if (GetFileType(file.handle)!=FILE_TYPE_DISK) throw std::runtime_error("timing trace requires a regular file");
    file.put(&header,sizeof(header)); file.put(text.data(),text.size());
    file.put(rows_.data(),used_*sizeof(TraceStep)); file.put("DONE",4);
    if (!FlushFileBuffers(file.handle)) throw std::system_error(GetLastError(),std::system_category(),"flushing timing trace");
}
} // namespace viewer
