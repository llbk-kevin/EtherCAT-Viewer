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
bool parse_soem_trace(std::wstring_view value, bool timing_trace) {
    if (value==L"0") return false;
    if (value!=L"1") throw std::invalid_argument("--soem-trace requires 0 or 1");
    if (!timing_trace) throw std::invalid_argument("--soem-trace 1 requires --timing-trace");
    return true;
}

TimingTrace::TimingTrace(const fs::path& target, size_t capacity, Scope scope, bool soem_trace)
    : target_(new_trace_path(target)), initial_(std::move(scope)) {
    capacity=checked_capacity(capacity);
    if (soem_trace) {
        LARGE_INTEGER hz;
        if (!QueryPerformanceFrequency(&hz) || hz.QuadPart<=0) throw std::runtime_error("missing SOEM trace QPC frequency");
        qpc_hz_=static_cast<uint64_t>(hz.QuadPart);
        soem_rows_.resize(capacity);
    } else rows_.resize(capacity);
    // Touch every committed page before an adapter can be opened.
    SYSTEM_INFO system{}; GetSystemInfo(&system);
    void* data=soem_trace ? static_cast<void*>(soem_rows_.data()) : static_cast<void*>(rows_.data());
    auto* pages=static_cast<volatile unsigned char*>(data);
    const auto size=capacity*(soem_trace ? sizeof(SoemTraceStep) : sizeof(TraceStep));
    for (size_t i=0;i<size;i+=system.dwPageSize) pages[i]=0;
    pages[size-1]=0;
}
TraceSlot TimingTrace::begin_step() noexcept {
    if (used_==rows_.size()+soem_rows_.size()) { ++dropped_; return {}; }
    TraceSlot slot;
    if (soem_rows_.empty()) slot.step=&rows_[used_];
    else {
        slot.step=&soem_rows_[used_].step;
        slot.soem=&soem_rows_[used_].soem;
    }
    slot.step->step_id=++used_;
    return slot;
}
void TimingTrace::write(bool high_resolution_timer, const json& shutdown_record, int exit_code, uint32_t spin_tail_us) const {
    TraceHeader header;
    const bool with_soem=!soem_rows_.empty();
    if (with_soem) { header.version=2; header.row_bytes=sizeof(SoemTraceStep); }
    header.capacity=rows_.size()+soem_rows_.size(); header.rows=used_; header.dropped_steps=dropped_;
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
    if (with_soem) {
        metadata["row_struct"]="<32s32s32s21QII4QiiII4Q10IiHH16i16B";
        auto& fields=metadata.at("fields");
        for (auto name : {"last_match_qpc","last_wait_begin_qpc","last_wait_end_qpc","max_timeout_elapsed_qpc",
                          "flags","tx_count","rx_zero","rx_negative","rx_positive","rx_wrong_index","rx_wrong_ethertype",
                          "rx_bad_length","rx_wrong_cmd","rx_pcap_errors","rx_last_negative","rx_match","rx_timeout"})
            fields.push_back(std::string("soem_")+name);
        for (auto prefix : {"soem_tx_result_","soem_tx_index_"})
            for (unsigned i=0;i<SOEM_PDO_TRACE_TX_CAPACITY;++i) fields.push_back(prefix+std::to_string(i));
        metadata["soem_trace"]={
            {"offset",offsetof(SoemTraceStep,soem)},{"size",sizeof(soem_pdo_trace_t)},{"format","<4Q10IiHH16i16B"},
            {"qpc_frequency_hz",qpc_hz_},{"clock","raw_QPC_ticks"},
            {"flags",{{"active",SOEM_PDO_TRACE_ACTIVE},{"tx_overflow",SOEM_PDO_TRACE_TX_OVERFLOW},
                      {"last_match_buffered",SOEM_PDO_TRACE_LAST_MATCH_BUFFERED},{"rx_truncated",SOEM_PDO_TRACE_RX_TRUNCATED},
                      {"rx_length_mismatch",SOEM_PDO_TRACE_RX_LENGTH_MISMATCH},{"rx_bad_envelope",SOEM_PDO_TRACE_RX_BAD_ENVELOPE}}},
            {"validity","ACTIVE clear means no observation. QPC zero means no timestamp. Counts describe this ordinary PDO handle only."},
            {"send_result","Base send_result is the outer SOEM return; only the recorded pcap_sendpacket returns describe raw submission. Neither confirms a wire or terminal result."},
            {"tx_slots","Only indices below min(tx_count,16) are valid; TX_OVERFLOW means later sends have no individual result."},
            {"rx_counts","rx_zero, rx_negative and rx_positive count pcap_next_ex returns by sign. rx_last_negative is defined only with rx_negative>0. rx_pcap_errors counts PCAP_ERROR (-1)."}
        };
    }
    const auto text=metadata.dump();
    if (text.size()>UINT32_MAX) throw std::runtime_error("timing trace header too large");
    header.metadata_bytes=static_cast<uint32_t>(text.size());
    File file{CreateFileW(target_.c_str(),GENERIC_WRITE,0,nullptr,CREATE_NEW,FILE_ATTRIBUTE_NORMAL,nullptr)};
    if (file.handle==INVALID_HANDLE_VALUE)
        throw std::system_error(GetLastError(),std::system_category(),"creating new timing trace");
    if (GetFileType(file.handle)!=FILE_TYPE_DISK) throw std::runtime_error("timing trace requires a regular file");
    file.put(&header,sizeof(header)); file.put(text.data(),text.size());
    if (with_soem) file.put(soem_rows_.data(),used_*sizeof(SoemTraceStep));
    else file.put(rows_.data(),used_*sizeof(TraceStep));
    file.put("DONE",4);
    if (!FlushFileBuffers(file.handle)) throw std::system_error(GetLastError(),std::system_category(),"flushing timing trace");
}
} // namespace viewer
