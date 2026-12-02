#include "engine.hpp"
#include "trace.hpp"

#include <windows.h>
#include <algorithm>
#include <atomic>
#include <exception>
#include <filesystem>
#include <iostream>
#include <map>
#include <stdexcept>

namespace {
using namespace viewer;
namespace fs = std::filesystem;

std::atomic<bool> console_stop{false};
HANDLE cleanup_done = nullptr;
BOOL WINAPI stop_handler(DWORD event) {
    if (event != CTRL_C_EVENT && event != CTRL_BREAK_EVENT && event != CTRL_CLOSE_EVENT &&
        event != CTRL_SHUTDOWN_EVENT && event != CTRL_LOGOFF_EVENT) return FALSE;
    console_stop.store(true);
    if (event != CTRL_C_EVENT && event != CTRL_BREAK_EVENT && cleanup_done)
        WaitForSingleObject(cleanup_done,4000);
    return TRUE;
}

std::string utf8(const std::wstring& text) {
    int n = WideCharToMultiByte(CP_UTF8,WC_ERR_INVALID_CHARS,text.data(),int(text.size()),nullptr,0,nullptr,nullptr);
    if (!n) throw std::invalid_argument("invalid or empty command-line argument");
    std::string out(n,'\0');
    if (!WideCharToMultiByte(CP_UTF8,WC_ERR_INVALID_CHARS,text.data(),int(text.size()),out.data(),n,nullptr,nullptr))
        throw std::invalid_argument("invalid Unicode argument");
    return out;
}

struct Port final : EnginePort {
    IpcEndpoint& ipc;
    explicit Port(IpcEndpoint& endpoint) : ipc(endpoint) {}
    bool ready() const override { return ipc.ready(); }
    bool disconnected() const override { return ipc.disconnected(); }
    bool parent_alive() const override { return ipc.parent_alive(); }
    bool stop_requested() const override { return console_stop.load() || ipc.stop_requested(); }
    uint64_t emergency_generation() const override { return ipc.emergency_generation(); }
    void acknowledge_emergency(uint64_t n) override { ipc.acknowledge_emergency(n); }
    uint64_t lease_ns() const override { return ipc.lease_ns(); }
    uint64_t write_generation() const override { return ipc.write_generation(); }
    std::optional<Frame> receive() override { return ipc.try_receive(); }
    bool send(Frame frame) override { return ipc.try_send(std::move(frame)); }
    bool send_status(StatusTask task, StatusStamp stamp) override {
        return ipc.try_send_status(std::move(task),std::move(stamp));
    }
    uint64_t status_build_failures() const override { return ipc.status_build_failures(); }
    void change_scope(Scope s) override { ipc.change_scope(std::move(s)); }
    bool offer(uint64_t n,const void* data,size_t len) override { return ipc.offer(n,data,len); }
    void notify_samples() override { ipc.notify_samples(); }
};

struct Handle {
    HANDLE value;
    ~Handle() { if (value && value != INVALID_HANDLE_VALUE) CloseHandle(value); }
};

fs::path log_path(const std::wstring& name) {
    fs::path p(name);
    if (!p.is_absolute() || p.root_name().native().size() != 2 || p.filename() != L"backend-shutdown.jsonl")
        throw std::invalid_argument("shutdown log requires a local absolute backend-shutdown.jsonl path");
    auto parent = fs::canonical(p.parent_path());
    if (parent.root_name().native().size() != 2 || GetDriveTypeW(parent.root_path().c_str()) != DRIVE_FIXED ||
        fs::is_symlink(fs::symlink_status(p)))
        throw std::invalid_argument("invalid shutdown log target");
    return parent / p.filename();
}

void append_shutdown(const fs::path& path, json record) {
    SYSTEMTIME t{}; GetSystemTime(&t);
    char timestamp[32]{};
    std::snprintf(timestamp,sizeof timestamp,"%04u-%02u-%02uT%02u:%02u:%02u.%03uZ",
                  t.wYear,t.wMonth,t.wDay,t.wHour,t.wMinute,t.wSecond,t.wMilliseconds);
    record["time"] = timestamp; record["pid"] = GetCurrentProcessId();
    auto line = record.dump()+"\n";
    Handle file{CreateFileW(path.c_str(),FILE_APPEND_DATA,FILE_SHARE_READ|FILE_SHARE_WRITE|FILE_SHARE_DELETE,
                nullptr,OPEN_ALWAYS,FILE_ATTRIBUTE_NORMAL,nullptr)};
    DWORD written = 0;
    if (file.value == INVALID_HANDLE_VALUE || !WriteFile(file.value,line.data(),DWORD(line.size()),&written,nullptr) ||
        written != line.size() || !FlushFileBuffers(file.value)) throw std::runtime_error("writing shutdown log failed");
}

void wait_until(HANDLE timer, uint64_t when, TraceStep* trace, uint32_t spin_tail_us, const Engine& engine) {
    auto arm=[timer](int64_t relative_due) {
        LARGE_INTEGER due; due.QuadPart=relative_due;
        return SetWaitableTimer(timer,&due,0,nullptr,nullptr,FALSE)!=FALSE;
    };
    auto wait=[timer]{return WaitForSingleObject(timer,INFINITE)==WAIT_OBJECT_0;};
    if (spin_tail_us && engine.is_pdo_deadline(when)) {
        wait_for_pdo_ns(when,spin_tail_us,trace,monotonic_ns,arm,wait,
            [&engine](uint64_t now){return engine.wait_priority_requested(now);},[]{YieldProcessor();});
    } else wait_until_ns(when,trace,monotonic_ns,arm,wait);
}
} // namespace

int wmain(int argc, wchar_t* argv[]) {
    using namespace viewer;
    try {
        if (argc == 2 && std::wstring(argv[1]) == L"--version") {
            std::cout << "ethercat-core protocol 1, PySOEM 1.1.13 / SOEM f8cb60b, MSVC " << _MSC_FULL_VER << "\n";
            return 0;
        }
        std::map<std::wstring,std::wstring> args;
        for (int i=1;i<argc;i+=2) {
            const std::wstring key = argv[i];
            if ((key != L"--token" && key != L"--run-id" && key != L"--bus-id" &&
                 key != L"--parent-pid" && key != L"--shutdown-log" && key != L"--timing-trace" &&
                 key != L"--trace-capacity" && key != L"--spin-tail-us" && key != L"--soem-trace") || i+1 == argc ||
                !args.emplace(key,argv[i+1]).second) throw std::invalid_argument("invalid native core arguments");
        }
        const auto run = utf8(args.at(L"--run-id")), bus_id = utf8(args.at(L"--bus-id"));
        const auto& pid_text = args.at(L"--parent-pid");
        if (pid_text.empty() || pid_text.find_first_not_of(L"0123456789") != std::wstring::npos)
            throw std::invalid_argument("invalid parent PID");
        auto pid = std::stoull(pid_text);
        if (!pid || pid > UINT32_MAX || pid == GetCurrentProcessId()) throw std::invalid_argument("invalid parent PID");
        fs::path log;
        if (args.count(L"--shutdown-log")) log = log_path(args.at(L"--shutdown-log"));
        const Scope scope{run,bus_id,run};
        const uint32_t spin_tail_us=args.count(L"--spin-tail-us") ? parse_spin_tail_us(args.at(L"--spin-tail-us")) : 0;
        size_t capacity=TimingTrace::default_capacity;
        if (args.count(L"--trace-capacity")) {
            const auto& value=args.at(L"--trace-capacity");
            if (!args.count(L"--timing-trace") || value.empty() || value.find_first_not_of(L"0123456789")!=std::wstring::npos)
                throw std::invalid_argument("trace capacity requires --timing-trace and an unsigned integer");
            capacity=std::stoull(value);
        }
        std::unique_ptr<TimingTrace> trace;
        const bool timing=args.count(L"--timing-trace")!=0;
        const bool soem=args.count(L"--soem-trace") && parse_soem_trace(args.at(L"--soem-trace"),timing);
        if (timing) trace=std::make_unique<TimingTrace>(args.at(L"--timing-trace"),capacity,scope,soem);
        constexpr uint32_t slots = 1024, slot_bytes = 32768;
        IpcEndpoint ipc(args.at(L"--token"),{scope,slots,slot_bytes},uint32_t(pid));
        Port port(ipc);
        Handle done{CreateEventW(nullptr,TRUE,FALSE,nullptr)};
        if (!done.value) throw std::runtime_error("creating console cleanup event failed");
        cleanup_done = done.value;
        struct ConsoleHandler {
            ~ConsoleHandler() { SetEvent(cleanup_done); SetConsoleCtrlHandler(stop_handler,FALSE); }
        } handler;
        SetConsoleCtrlHandler(stop_handler,TRUE);
        Handle timer{CreateWaitableTimerExW(nullptr,nullptr,CREATE_WAITABLE_TIMER_HIGH_RESOLUTION,TIMER_ALL_ACCESS)};
        const bool high_resolution=timer.value!=nullptr;
        if (!timer.value) timer.value = CreateWaitableTimerW(nullptr,FALSE,nullptr);
        if (!timer.value) throw std::runtime_error("creating scheduler timer failed");
        json record;
        std::exception_ptr run_error, cleanup_error, record_error;
        {
            Engine engine(scope,port,slot_bytes,[](const std::string& name,Cancelled cancel) {
                return std::make_unique<Hardware>(name,std::move(cancel));
            });
            try {
                ipc.start();
                for (;;) {
                    const auto slot=trace ? trace->begin_step() : TraceSlot{};
                    const auto next=engine.step(slot.step,slot.soem);
                    if (!next) break;
                    wait_until(timer.value,next,slot.step,spin_tail_us,engine);
                }
            } catch (...) {
                run_error=std::current_exception();
                try { engine.shutdown("engine_error"); }
                catch (...) { cleanup_error=std::current_exception(); }
            }
            try { record=engine.shutdown_record(); }
            catch (...) { record_error=std::current_exception(); }
        } // Release any device left in an interrupted shutdown before draining IPC or doing file I/O.
        const bool received = ipc.flush_for(100);
        ipc.close();
        int code = 0;
        if (!record.is_object()) {
            record={{"event","native_cleanup_incomplete"},{"run_id",run},{"bus_id",bus_id},{"reason",nullptr},
                    {"was_online",nullptr},{"zero_requested",nullptr},{"zero_acknowledged",nullptr},{"control_event_queued",false}};
            code=1;
        }
        auto report_error=[&](const char* field,const std::exception_ptr& error) {
            if (!error) return;
            code=1;
            try { std::rethrow_exception(error); }
            catch (const std::exception& e) { record[field]=e.what(); }
            catch (...) { record[field]="unknown exception"; }
            std::cerr<<"ethercat-core: "<<field<<": "<<record.at(field).get_ref<const std::string&>()<<"\n";
        };
        report_error("engine_error",run_error);
        report_error("shutdown_error",cleanup_error);
        report_error("shutdown_record_error",record_error);
        if (!log.empty() || trace) {
            record["status_build_failures"]=ipc.status_build_failures();
            record["status_transport"]=ipc.terminal_status_delivery();
            record["control_delivery"]=received && record.value("control_event_queued",false) ? "received" : "unknown";
            record["ipc_error"]=ipc.io_error(); record["ipc_disconnected"]=ipc.disconnected();
            if (!log.empty()) try { append_shutdown(log,record); }
            catch (const std::exception& e) { std::cerr<<"ethercat-core: "<<e.what()<<"\n"; code=1; }
            if (trace) trace->write(high_resolution,record,code,spin_tail_us);
        }
        return code;
    } catch (const std::exception& e) {
        std::cerr << "ethercat-core: " << e.what() << "\n"; return 1;
    }
}
