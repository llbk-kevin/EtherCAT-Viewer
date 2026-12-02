#include "engine.hpp"

#include <windows.h>
#include <algorithm>
#include <atomic>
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

void wait_until(HANDLE timer, uint64_t when) {
    const auto now = monotonic_ns();
    if (when <= now) return;
    LARGE_INTEGER due; due.QuadPart = -static_cast<LONGLONG>((when-now+99)/100);
    if (!SetWaitableTimer(timer,&due,0,nullptr,nullptr,FALSE) || WaitForSingleObject(timer,INFINITE) != WAIT_OBJECT_0)
        throw std::runtime_error("scheduler timer failed");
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
                 key != L"--parent-pid" && key != L"--shutdown-log") || i+1 == argc ||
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
        if (!timer.value) timer.value = CreateWaitableTimerW(nullptr,FALSE,nullptr);
        if (!timer.value) throw std::runtime_error("creating scheduler timer failed");
        Engine engine(scope,port,slot_bytes,[](const std::string& name,Cancelled cancel) {
            return std::make_unique<Hardware>(name,std::move(cancel));
        });
        ipc.start();
        int code = 0;
        try { while (auto next = engine.step()) wait_until(timer.value,next); }
        catch (const std::exception& e) {
            engine.shutdown("engine_error");
            std::cerr << "ethercat-core: " << e.what() << "\n"; code = 1;
        }
        const bool received = ipc.flush_for(100);
        ipc.close();
        if (!log.empty()) {
            auto record=engine.shutdown_record();
            record["status_build_failures"]=ipc.status_build_failures();
            record["status_transport"]=ipc.terminal_status_delivery();
            record["control_delivery"]=received && record.value("control_event_queued",false) ? "received" : "unknown";
            record["ipc_error"]=ipc.io_error(); record["ipc_disconnected"]=ipc.disconnected();
            append_shutdown(log,std::move(record));
        }
        return code;
    } catch (const std::exception& e) {
        std::cerr << "ethercat-core: " << e.what() << "\n"; return 1;
    }
}
