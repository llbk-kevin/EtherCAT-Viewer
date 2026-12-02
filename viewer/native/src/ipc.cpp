#include "ipc.hpp"
#include <variant>

#include <windows.h>
#include <bcrypt.h>
#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstring>
#include <limits>
#include <mutex>
#include <stdexcept>
#include <system_error>
#include <thread>

namespace viewer {
namespace {

constexpr uint32_t max_payload = 4u << 20;
constexpr size_t max_ring_bytes = 128u << 20;

void require(bool condition, const char* message) {
    if (!condition) throw std::invalid_argument(message);
}

template<class T>
T read_at(const uint8_t* p, size_t offset) {
    T result;
    std::memcpy(&result, p + offset, sizeof(result));
    return result;
}

template<class T>
void write_at(uint8_t* p, size_t offset, T value) {
    std::memcpy(p + offset, &value, sizeof(value));
}

void valid_layout(uint64_t capacity, uint64_t slot_bytes, uint64_t first) {
    require(capacity >= 1 && capacity <= (1u << 20) && slot_bytes >= 24 &&
            slot_bytes <= (1u << 20) && slot_bytes % 8 == 0 && first != 0 &&
            ring_header_bytes + capacity * slot_bytes <= max_ring_bytes, "invalid_ring_layout");
}

struct Range { uint32_t first, last; };
constexpr Range printable_ranges[] = {
#include "unicode_printable.inc"
};

void validate_text(const std::string& text, bool identifier) {
    if (identifier) {
        require(!text.empty() && text.front() != ' ' && text.back() != ' ', "invalid_identifier");
    }
    size_t length = 0;
    for (size_t i = 0; i < text.size();) {
        const uint8_t lead = static_cast<uint8_t>(text[i++]);
        uint32_t cp = lead;
        if (lead >= 0x80) {
            require(lead >= 0xc2 && lead <= 0xf4, "invalid_utf8");
            const unsigned more = lead < 0xe0 ? 1 : lead < 0xf0 ? 2 : 3;
            require(text.size() - i >= more, "invalid_utf8");
            cp &= 0x7f >> (more + 1);
            for (unsigned j = 0; j < more; ++j) {
                const auto tail = static_cast<uint8_t>(text[i++]);
                require((tail & 0xc0) == 0x80, "invalid_utf8");
                cp = (cp << 6) | (tail & 0x3f);
            }
            require((more != 2 || cp >= 0x800) && (more != 3 || cp >= 0x10000) &&
                    !(cp >= 0xd800 && cp <= 0xdfff) && cp <= 0x10ffff, "invalid_utf8");
        }
        require(++length <= (identifier ? 128u : 65536u), "string_too_long");
        if (identifier) {
            auto it = std::lower_bound(std::begin(printable_ranges), std::end(printable_ranges), cp,
                [](const Range& range, uint32_t value) { return range.last < value; });
            require(it != std::end(printable_ranges) && it->first <= cp, "invalid_identifier");
        }
    }
}

// SAX limits apply before the next container is constructed. Decimal integer tokens that
// overflow uint64/int64 must not silently become doubles in nlohmann's lexer.
struct ContractSax : nlohmann::json_sax<json> {
    json result;
    std::vector<json*> parents;
    std::string field;

    json* append(json value) {
        require(parents.size() <= 16, "json_too_deep");
        if (parents.empty()) {
            result = std::move(value);
            return &result;
        }
        auto& parent = *parents.back();
        if (parent.is_array()) {
            require(parent.size() < 65536, "array_too_long");
            parent.push_back(std::move(value));
            return &parent.back();
        }
        auto& item = parent[field];
        item = std::move(value);
        return &item;
    }
    bool null() override { append(nullptr); return true; }
    bool boolean(bool v) override { append(v); return true; }
    bool number_integer(number_integer_t v) override { append(v); return true; }
    bool number_unsigned(number_unsigned_t v) override { append(v); return true; }
    bool number_float(number_float_t v, const string_t& lexeme) override {
        require(std::isfinite(v) && lexeme.find_first_of(".eE") != std::string::npos, "invalid_number");
        append(v);
        return true;
    }
    bool string(string_t& s) override { validate_text(s, false); append(std::move(s)); return true; }
    bool binary(binary_t&) override { return false; }
    bool start_object(std::size_t) override { parents.push_back(append(json::object())); return true; }
    bool key(string_t& key) override {
        validate_text(key, true);
        require(parents.back()->size() < 4096, "object_too_large");
        require(!parents.back()->contains(key), "duplicate_field");
        field = std::move(key);
        return true;
    }
    bool end_object() override { parents.pop_back(); return true; }
    bool start_array(std::size_t) override { parents.push_back(append(json::array())); return true; }
    bool end_array() override { parents.pop_back(); return true; }
    bool parse_error(std::size_t, const std::string&, const nlohmann::detail::exception&) override { return false; }
};

void consume(size_t& remaining, size_t bytes) {
    require(bytes <= remaining, "payload_too_large");
    remaining -= bytes;
}

void valid_object_tree(const json& value, size_t& remaining, unsigned depth = 0) {
    require(depth <= 16, "json_too_deep");
    if (value.is_object()) {
        require(value.size() <= 4096, "object_too_large");
        consume(remaining, 2 + (value.empty() ? 0 : value.size() - 1));
        for (const auto& item : value.items()) {
            validate_text(item.key(), true);
            consume(remaining, item.key().size() + 3);
            valid_object_tree(item.value(), remaining, depth + 1);
        }
    } else if (value.is_array()) {
        require(value.size() <= 65536, "array_too_long");
        consume(remaining, 2 + (value.empty() ? 0 : value.size() - 1));
        for (const auto& item : value) valid_object_tree(item, remaining, depth + 1);
    } else if (value.is_string()) {
        const auto& text = value.get_ref<const std::string&>();
        consume(remaining, 2 + text.size());
        validate_text(text, false);
    } else {
        consume(remaining, 1);
        if (value.is_number_float()) require(std::isfinite(value.get<double>()), "invalid_number");
        require(!value.is_binary() && !value.is_discarded(), "invalid_json_type");
    }
}

uint64_t integer(const json& p, const char* key, uint64_t minimum = 0) {
    const auto& value = p.at(key);
    require(value.is_number_unsigned() || (value.is_number_integer() && value.get<int64_t>() >= 0),
            "invalid_integer");
    auto n = value.get<uint64_t>();
    require(n >= minimum, "invalid_integer");
    return n;
}

void id_field(const json& p, const char* key) {
    const auto& v = p.at(key);
    require(v.is_string(), "invalid_identifier");
    validate_text(v.get_ref<const std::string&>(), true);
}

void validate(FrameKind kind, const json& p) {
    require(p.is_object(), "object_required");
    id_field(p, "run_id");
    id_field(p, "bus_id");
    id_field(p, "connection_epoch");
    switch (kind) {
    case FrameKind::hello:
        require(p.size() == 10, "invalid_fields");
        require(integer(p, "protocol_version") == 1 && integer(p, "event_version") == 1 &&
                integer(p, "ring_layout_version") == 1, "version_mismatch");
        valid_layout(integer(p, "capacity"), integer(p, "slot_bytes"), integer(p, "first_cycle_seq"));
        integer(p, "clock_hz", 1);
        break;
    case FrameKind::command:
        require(p.size() == 8 && p.at("args").is_object(), "invalid_fields");
        integer(p, "command_id", 1);
        integer(p, "write_generation", 1);
        integer(p, "deadline_ns", 1);
        id_field(p, "action");
        break;
    case FrameKind::result: {
        require(p.size() == 6, "invalid_fields");
        integer(p, "command_id", 1);
        const auto& state = p.at("state");
        require(state == "pending" || state == "started" || state == "final", "invalid_state");
        require(state == "final" ? p.at("result").is_object() : p.at("result").is_null(), "unexpected_result");
        break;
    }
    case FrameKind::query:
        require(p.size() == 4, "invalid_fields");
        integer(p, "command_id", 1);
        break;
    case FrameKind::event:
        require(p.size() == 9 && p.at("details").is_object(), "invalid_fields");
        require(integer(p, "event_version") == 1, "version_mismatch");
        integer(p, "event_seq", 1);
        if (!p.at("cycle_seq").is_null()) integer(p, "cycle_seq", 1);
        integer(p, "occurred_ns");
        id_field(p, "name");
        break;
    default: throw std::invalid_argument("invalid_frame_kind");
    }
}

json scope_json(const Scope& scope) {
    json result = {{"run_id", scope.run_id}, {"bus_id", scope.bus_id}, {"connection_epoch", scope.connection_epoch}};
    for (const auto& item : result.items()) id_field(result, item.key().c_str());
    return result;
}

using Digest = std::array<uint8_t, 32>;
Digest scope_digest(const Scope& scope) {
    std::string bytes = scope_json(scope).dump();
    Digest out{};
    const NTSTATUS status = BCryptHash(BCRYPT_SHA256_ALG_HANDLE, nullptr, 0,
        reinterpret_cast<PUCHAR>(bytes.data()), static_cast<ULONG>(bytes.size()), out.data(), static_cast<ULONG>(out.size()));
    if (status < 0) throw std::runtime_error("BCryptHash SHA-256 failed");
    return out;
}

bool valid_token(const std::wstring& token) {
    return !token.empty() && token.size() <= 64 && std::all_of(token.begin(), token.end(), [](wchar_t c) {
        return (c >= L'a' && c <= L'z') || (c >= L'A' && c <= L'Z') ||
               (c >= L'0' && c <= L'9') || c == L'_' || c == L'-';
    });
}

} // namespace

uint32_t frame_body_length(const uint8_t* header, size_t size) {
    require(header && size == frame_header_bytes, "invalid_frame_header");
    require(!std::memcmp(header, "ECVP", 4) && read_at<uint16_t>(header, 4) == 1, "version_mismatch");
    const auto kind = read_at<uint16_t>(header, 6);
    require(kind >= 1 && kind <= 5, "invalid_frame_kind");
    const auto count = read_at<uint32_t>(header, 8);
    require(count >= 2 && count <= max_payload, "invalid_frame_length");
    return count;
}

std::vector<uint8_t> encode_frame(const Frame& frame) {
    validate(frame.kind, frame.payload);
    size_t remaining = max_payload;
    valid_object_tree(frame.payload, remaining);
    std::string body = frame.payload.dump();
    require(body.size() <= max_payload, "payload_too_large");
    std::vector<uint8_t> bytes(frame_header_bytes + body.size());
    std::memcpy(bytes.data(), "ECVP", 4);
    write_at<uint16_t>(bytes.data(), 4, 1);
    write_at<uint16_t>(bytes.data(), 6, static_cast<uint16_t>(frame.kind));
    write_at<uint32_t>(bytes.data(), 8, static_cast<uint32_t>(body.size()));
    std::memcpy(bytes.data() + frame_header_bytes, body.data(), body.size());
    return bytes;
}

Frame decode_frame(const uint8_t* bytes, size_t size) {
    require(bytes && size >= frame_header_bytes, "invalid_frame_header");
    const auto count = frame_body_length(bytes, frame_header_bytes);
    require(count == size - frame_header_bytes, "invalid_frame_length");
    auto body = bytes + frame_header_bytes;
    require(body[0] != 0xef && std::memchr(body, 0, count) == nullptr, "invalid_json");
    ContractSax sax;
    require(json::sax_parse(body, bytes + size, &sax), "invalid_json");
    auto kind = static_cast<FrameKind>(read_at<uint16_t>(bytes, 6));
    validate(kind, sax.result);
    return {kind, std::move(sax.result)};
}

uint64_t monotonic_ns() {
    static const auto frequency = [] {
        LARGE_INTEGER result;
        if (!QueryPerformanceFrequency(&result) || result.QuadPart <= 0) throw std::runtime_error("QPC frequency");
        return static_cast<uint64_t>(result.QuadPart);
    }();
    LARGE_INTEGER result;
    QueryPerformanceCounter(&result);
    const auto ticks = static_cast<uint64_t>(result.QuadPart);
    return (ticks / frequency) * 1000000000ull + (ticks % frequency) * 1000000000ull / frequency;
}

std::wstring ring_name(const std::wstring& token, const Scope& scope) {
    require(valid_token(token), "invalid_ipc_token");
    auto name = L"Local\\ecv-" + token + L"-ring-";
    constexpr wchar_t hex[] = L"0123456789abcdef";
    const auto tag = scope_digest(scope);
    for (size_t i = 0; i < 8; ++i) {
        name += hex[tag[i] >> 4];
        name += hex[tag[i] & 15];
    }
    return name;
}

namespace {

[[noreturn]] void win_error(const char* action) {
    throw std::system_error(static_cast<int>(GetLastError()), std::system_category(), action);
}

class Handle {
public:
    explicit Handle(HANDLE value, const char* action) : value_(value) {
        if (value_ == nullptr || value_ == INVALID_HANDLE_VALUE) win_error(action);
    }
    ~Handle() { CloseHandle(value_); }
    Handle(const Handle&) = delete;
    Handle& operator=(const Handle&) = delete;
    operator HANDLE() const { return value_; }
private:
    HANDLE value_;
};

HANDLE unique_kernel_object(HANDLE h, const char* action) {
    if (!h) win_error(action);
    if (GetLastError() == ERROR_ALREADY_EXISTS) {
        CloseHandle(h);
        throw std::runtime_error("ipc_name_already_exists");
    }
    return h;
}

class Mapping {
public:
    Mapping(const std::wstring& name, size_t size)
        : mapping_(unique_kernel_object(CreateFileMappingW(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE,
              0, static_cast<DWORD>(size), name.c_str()), "CreateFileMappingW"), "mapping"),
          bytes_(static_cast<uint8_t*>(MapViewOfFile(mapping_, FILE_MAP_ALL_ACCESS, 0, 0, size))) {
        if (!bytes_) win_error("MapViewOfFile");
    }
    ~Mapping() { UnmapViewOfFile(bytes_); }
    uint8_t* data() const { return bytes_; }
    uint64_t load(size_t offset) const {
        return static_cast<uint64_t>(InterlockedCompareExchange64(word(offset), 0, 0));
    }
    void store(size_t offset, uint64_t v) { InterlockedExchange64(word(offset), static_cast<LONG64>(v)); }
    void increment(size_t offset) { InterlockedIncrement64(word(offset)); }
private:
    volatile LONG64* word(size_t offset) const { return reinterpret_cast<volatile LONG64*>(bytes_ + offset); }
    Handle mapping_;
    uint8_t* bytes_;
};

class SampleRing {
public:
    SampleRing(const std::wstring& token, const RingLayout& l)
        : layout(l), mapping_(ring_name(token, l.scope), checked_size(l)) {
        auto p = mapping_.data();
        // Fault in the newly created pages before the first scheduled PDO.
        std::memset(p, 0, checked_size(l));
        std::memcpy(p, "ECVR", 4);
        write_at<uint16_t>(p, 4, 1);
        write_at<uint16_t>(p, 6, static_cast<uint16_t>(ring_header_bytes));
        write_at(p, 8, l.capacity);
        write_at(p, 12, l.slot_bytes);
        write_at(p, 16, l.first_cycle_seq);
        const auto digest = scope_digest(l.scope);
        std::memcpy(p + 24, digest.data(), digest.size());
        mapping_.store(192, l.first_cycle_seq - 1);
    }

    bool offer(uint64_t seq, const void* data, size_t size) {
        const auto previous = mapping_.load(192);
        require(seq != 0 && seq - 1 == previous, "unexpected_sequence");
        require(size <= layout.slot_bytes - slot_header_bytes && (!size || data), "invalid_slot_payload");
        const auto written = mapping_.load(64);
        const auto read = mapping_.load(128);
        require(read <= written && written - read <= layout.capacity, "invalid_ring_cursor");
        mapping_.store(192, seq);
        if (written - read == layout.capacity) {
            mapping_.increment(256);
            return false;
        }
        auto slot = mapping_.data() + ring_header_bytes + (written % layout.capacity) * layout.slot_bytes;
        write_at(slot, 0, seq);
        write_at(slot, 8, static_cast<uint32_t>(size));
        write_at<uint32_t>(slot, 12, 0);
        if (size) std::memcpy(slot + slot_header_bytes, data, size);
        mapping_.store(64, written + 1);
        return true;
    }
    uint64_t dropped() const { return mapping_.load(256); }
    const RingLayout layout;
private:
    static size_t checked_size(const RingLayout& l) {
        valid_layout(l.capacity, l.slot_bytes, l.first_cycle_seq);
        return ring_header_bytes + static_cast<size_t>(l.capacity) * l.slot_bytes;
    }
    Mapping mapping_;
};

// One producer and one consumer per queue. Frame movement never waits for a pipe operation.
template<size_t Capacity, class Item = Frame>
class FrameQueue {
public:
    bool push(Item&& frame) {
        const size_t index = write_.load(std::memory_order_relaxed);
        const size_t next = (index + 1) % slots_.size();
        if (next == read_.load(std::memory_order_acquire)) return false;
        slots_[index].emplace(std::move(frame));
        write_.store(next, std::memory_order_release);
        return true;
    }
    std::optional<Item> pop() {
        const size_t index = read_.load(std::memory_order_relaxed);
        if (index == write_.load(std::memory_order_acquire)) return {};
        auto result = std::move(slots_[index]);
        slots_[index].reset();
        read_.store((index + 1) % slots_.size(), std::memory_order_release);
        return result;
    }
private:
    std::array<std::optional<Item>, Capacity + 1> slots_;
    alignas(64) std::atomic<size_t> write_{0};
    alignas(64) std::atomic<size_t> read_{0};
};

Frame make_hello(const RingLayout& layout) {
    auto p = scope_json(layout.scope);
    p.update(json{{"protocol_version", 1}, {"event_version", 1}, {"ring_layout_version", 1},
                  {"capacity", layout.capacity}, {"slot_bytes", layout.slot_bytes},
                  {"first_cycle_seq", layout.first_cycle_seq}, {"clock_hz", 1000000000}});
    return {FrameKind::hello, std::move(p)};
}

std::wstring object_base(const std::wstring& token) {
    require(valid_token(token), "invalid_ipc_token");
    return L"Local\\ecv-" + token;
}

// Overlapped storage and caller buffers must survive cancellation completion.
bool finish_io(HANDLE file, HANDLE stop, OVERLAPPED& op, DWORD& transferred) {
    if (GetLastError() != ERROR_IO_PENDING) return false;
    HANDLE events[] = {stop, op.hEvent};
    if (WaitForMultipleObjects(2, events, FALSE, INFINITE) != WAIT_OBJECT_0 + 1) {
        CancelIoEx(file, &op);
        GetOverlappedResult(file, &op, &transferred, TRUE);
        return false;
    }
    return GetOverlappedResult(file, &op, &transferred, FALSE) != FALSE;
}

bool transfer(HANDLE pipe, HANDLE stop, HANDLE done, bool write, uint8_t* bytes, size_t size) {
    size_t pos = 0;
    while (pos < size && WaitForSingleObject(stop, 0) == WAIT_TIMEOUT) {
        OVERLAPPED op{};
        op.hEvent = done;
        ResetEvent(done);
        DWORD n = 0;
        const auto remaining = static_cast<DWORD>(size - pos);
        BOOL ok = write ? WriteFile(pipe, bytes + pos, remaining, &n, &op)
                        : ReadFile(pipe, bytes + pos, remaining, &n, &op);
        if (!ok && !finish_io(pipe, stop, op, n)) return false;
        if (n == 0) return false;
        pos += n;
    }
    return pos == size;
}

} // namespace

struct IpcEndpoint::Impl {
    struct PendingStatus {
        StatusTask task;
        std::shared_ptr<const StatusStamp> stamp;
    };
    const std::wstring token, base;
    const uint32_t parent_pid;
    Handle parent;
    Mapping control;
    Handle samples, stop, outgoing, room, connected, flushed, pipe;
    std::shared_ptr<SampleRing> ring, handshaking_ring;
    std::thread reader, writer;
    FrameQueue<8> incoming;
    FrameQueue<32> replies;
    FrameQueue<16> critical_events;
    FrameQueue<16,std::variant<Frame,PendingStatus>> events;
    std::atomic<bool> status_outstanding{false};
    std::atomic<uint64_t> status_failures{0};
    std::atomic<uint64_t> last_status_wire{0};
    uint64_t accepted_statuses = 0; // Owner only.
    std::shared_ptr<const StatusStamp> last_status_accepted;
    // Writer-only state. The terminal report reads it after close/join.
    uint64_t statuses_started = 0, statuses_assembled = 0, status_writes_started = 0, status_writes_completed = 0;
    std::shared_ptr<const StatusStamp> last_status_failed, last_status_written;
    uint64_t accepted_frames = 0;  // Only the communication executor enqueues and flushes.
    std::atomic<uint64_t> written_frames{0};
    std::atomic<bool> is_ready{false}, broken{false}, closing{false};
    mutable std::mutex error_lock;
    std::string failure;
    std::mutex handshake;
    Frame hello;
    std::optional<Frame> sent_hello;
    uint64_t revision = 1, sent_revision = 0;
    bool ever_ready = false, started = false;

    Impl(std::wstring name, const RingLayout& layout, uint32_t pid)
        : token(std::move(name)), base(object_base(token)), parent_pid(pid),
          parent(OpenProcess(SYNCHRONIZE, FALSE, pid), "OpenProcess(parent)"), control(base + L"-control", 64),
          samples(unique_kernel_object(CreateEventW(nullptr, FALSE, FALSE, (base + L"-samples").c_str()),
                                      "CreateEventW(samples)"), "samples"),
          stop(CreateEventW(nullptr, TRUE, FALSE, nullptr), "CreateEventW(stop)"),
          outgoing(CreateEventW(nullptr, FALSE, FALSE, nullptr), "CreateEventW(outgoing)"),
          room(CreateEventW(nullptr, FALSE, FALSE, nullptr), "CreateEventW(room)"),
          connected(CreateEventW(nullptr, TRUE, FALSE, nullptr), "CreateEventW(connected)"),
          flushed(CreateEventW(nullptr, FALSE, FALSE, nullptr), "CreateEventW(flushed)"),
          pipe(CreateNamedPipeW((L"\\\\.\\pipe\\ecv-" + token).c_str(),
                PIPE_ACCESS_DUPLEX | FILE_FLAG_OVERLAPPED | FILE_FLAG_FIRST_PIPE_INSTANCE,
                PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
                1, 65536, 65536, 0, nullptr), "CreateNamedPipeW"),
          ring(std::make_shared<SampleRing>(token, layout)), hello(make_hello(layout)) {
        std::memcpy(control.data(), "ECVH", 4);
        write_at<uint16_t>(control.data(), 4, 1);
        write_at<uint16_t>(control.data(), 6, 64);
    }
    ~Impl() { close(); }

    bool wait(HANDLE event) const {
        HANDLE handles[] = {stop, parent, event};
        return WaitForMultipleObjects(3, handles, FALSE, INFINITE) == WAIT_OBJECT_0 + 2;
    }
    void failed(const char* detail) {
        if (!closing.load()) {
            std::lock_guard<std::mutex> lock(error_lock);
            if (!broken.load()) failure = detail;
            broken.store(true);
        }
        is_ready.store(false);
        SetEvent(stop);
    }
    void close() {
        closing.store(true);
        SetEvent(stop);
        if (reader.joinable()) reader.join();
        if (writer.joinable()) writer.join();
        is_ready.store(false);
        if (started) DisconnectNamedPipe(pipe);
    }
    bool connect(HANDLE done) {
        OVERLAPPED op{};
        op.hEvent = done;
        DWORD n = 0;
        if (!ConnectNamedPipe(pipe, &op) && GetLastError() != ERROR_PIPE_CONNECTED &&
            !finish_io(pipe, stop, op, n)) return false;
        ULONG client = 0;
        // A second local process with the same user token must not acquire output control.
        return GetNamedPipeClientProcessId(pipe, &client) && client == parent_pid &&
               WaitForSingleObject(parent, 0) == WAIT_TIMEOUT;
    }
    void read_loop() {
        Handle done(CreateEventW(nullptr, TRUE, FALSE, nullptr), "CreateEventW(read)");
        if (!connect(done)) return;
        SetEvent(connected);
        for (;;) {
            std::array<uint8_t, frame_header_bytes> header{};
            if (!transfer(pipe, stop, done, false, header.data(), header.size())) return;
            const auto count = frame_body_length(header.data(), header.size());
            std::vector<uint8_t> bytes(header.size() + count);
            std::copy(header.begin(), header.end(), bytes.begin());
            if (!transfer(pipe, stop, done, false, bytes.data() + header.size(), count)) return;
            auto frame = decode_frame(bytes.data(), bytes.size());
            {
                std::lock_guard<std::mutex> lock(handshake);
                if (frame.kind == FrameKind::hello) {
                    require(sent_hello && frame.payload == sent_hello->payload, "hello_mismatch");
                    is_ready.store(sent_revision == revision);
                    sent_hello.reset();
                    handshaking_ring.reset();
                    ever_ready = true;
                    SetEvent(outgoing);
                    continue;
                }
                require(ever_ready && (frame.kind == FrameKind::command || frame.kind == FrameKind::query),
                        "unexpected_client_frame");
                // An old in-flight request can reach the ledger for a scoped rejection. New-scope
                // requests cannot execute until the reader acknowledged that exact new mapping.
                require(is_ready.load() || frame.payload.at("connection_epoch") != hello.payload.at("connection_epoch"),
                        "hello_required");
            }
            while (!incoming.push(std::move(frame))) {
                if (!wait(room)) return;
            }
        }
    }
    void write_loop() {
        Handle done(CreateEventW(nullptr, TRUE, FALSE, nullptr), "CreateEventW(write)");
        if (!wait(connected)) return;
        bool last_was_reply = false;
        std::optional<std::vector<uint8_t>> status_bytes;
        std::shared_ptr<const StatusStamp> assembling_status;
        while (WaitForSingleObject(stop, 0) == WAIT_TIMEOUT) {
            std::optional<Frame> next;
            bool writing_status = false;
            {
                std::lock_guard<std::mutex> lock(handshake);
                if (!sent_hello && sent_revision != revision) {
                    next = hello;
                    sent_hello = next;
                    handshaking_ring = ring;
                    sent_revision = revision;
                }
            }
            if (!next && is_ready.load()) {
                // Even a continuous command stream must leave room on the wire for faults.
                if (last_was_reply) next = critical_events.pop();
                if (!next) next = replies.pop();
                if (!next && !last_was_reply) next = critical_events.pop();
                if (!next && status_bytes) writing_status = true;
                else if (!next) {
                    if (auto item = events.pop()) {
                        if (auto* pending = std::get_if<PendingStatus>(&*item)) {
                            ++statuses_started;
                            assembling_status=std::move(pending->stamp);
                            try {
                                status_bytes = encode_frame(pending->task());
                                ++statuses_assembled;
                            }
                            catch (const std::exception&) {
                                last_status_failed=std::move(assembling_status);
                                status_failures.fetch_add(1,std::memory_order_release);
                                status_outstanding.store(false,std::memory_order_release);
                                SetEvent(flushed);
                            }
                            // A RESULT, fault or new HELLO may have arrived while rendering.
                            // Recheck priority before beginning the non-preemptible pipe write.
                            continue;
                        }
                        next = std::move(std::get<Frame>(*item));
                    }
                }
                if (next) last_was_reply = next->kind == FrameKind::result;
            }
            if (!next && !writing_status) {
                if (!wait(outgoing)) return;
                continue;
            }
            auto bytes = writing_status ? std::move(*status_bytes) : encode_frame(*next);
            if (writing_status) ++status_writes_started;
            if (!transfer(pipe, stop, done, true, bytes.data(), bytes.size())) return;
            if (writing_status || next->kind != FrameKind::hello) {
                const auto ordinal=written_frames.fetch_add(1, std::memory_order_release)+1;
                if (writing_status) {
                    ++status_writes_completed;
                    last_status_written=std::move(assembling_status);
                    last_status_wire.store(ordinal,std::memory_order_release);
                    status_bytes.reset();
                    status_outstanding.store(false,std::memory_order_release);
                }
                SetEvent(flushed);
            }
        }
    }
    void start() {
        require(!started && WaitForSingleObject(stop, 0) == WAIT_TIMEOUT, "endpoint_already_started");
        started = true;
        reader = std::thread([this] {
            try { read_loop(); failed("pipe_read_or_peer_closed"); }
            catch (const std::exception& ex) { failed(ex.what()); }
        });
        try {
            writer = std::thread([this] {
                try { write_loop(); failed("pipe_write_or_peer_closed"); }
                catch (const std::exception& ex) { failed(ex.what()); }
            });
        } catch (...) { close(); throw; }
    }
    bool flush_for(uint32_t milliseconds) {
        const uint64_t deadline = GetTickCount64() + milliseconds;
        HANDLE handles[] = {stop, parent, flushed};
        for (;;) {
            const auto expected = accepted_frames - status_failures.load(std::memory_order_acquire);
            const bool all_written = written_frames.load(std::memory_order_acquire) == expected;
            if (all_written && control.load(control_offset::received_frames) == expected) return true;
            const auto now = GetTickCount64();
            if (now >= deadline) return false;
            // A manager receipt updates the control page without a per-frame kernel event.
            const auto limit = all_written ? 2u : INFINITE - 1u;
            const auto wait_ms = static_cast<DWORD>(std::min<uint64_t>(deadline - now, limit));
            const auto result = WaitForMultipleObjects(3, handles, FALSE, wait_ms);
            if (result != WAIT_TIMEOUT && result != WAIT_OBJECT_0 + 2) {
                const auto final_count = accepted_frames - status_failures.load(std::memory_order_acquire);
                return written_frames.load(std::memory_order_acquire) == final_count &&
                       control.load(control_offset::received_frames) == final_count;
            }
        }
    }
    void change_scope(Scope scope) {
        auto next_layout = ring->layout;
        next_layout.scope = std::move(scope);
        next_layout.first_cycle_seq = 1;
        auto next = std::make_shared<SampleRing>(token, next_layout);
        auto next_hello = make_hello(next_layout);
        std::lock_guard<std::mutex> lock(handshake);
        is_ready.store(false);
        ring.swap(next);
        hello = std::move(next_hello);
        ++revision;
        SetEvent(outgoing);
    }
};

IpcEndpoint::IpcEndpoint(std::wstring token, RingLayout layout, uint32_t parent_pid)
    : impl_(std::make_unique<Impl>(std::move(token), layout, parent_pid)) {}
IpcEndpoint::~IpcEndpoint() = default;
void IpcEndpoint::start() { impl_->start(); }
void IpcEndpoint::change_scope(Scope scope) { impl_->change_scope(std::move(scope)); }
bool IpcEndpoint::ready() const { return impl_->is_ready.load(); }
bool IpcEndpoint::disconnected() const { return impl_->broken.load(); }
std::string IpcEndpoint::io_error() const {
    std::lock_guard<std::mutex> lock(impl_->error_lock);
    return impl_->failure;
}
bool IpcEndpoint::parent_alive() const { return WaitForSingleObject(impl_->parent, 0) == WAIT_TIMEOUT; }
uint64_t IpcEndpoint::emergency_generation() const { return impl_->control.load(control_offset::emergency); }
uint64_t IpcEndpoint::lease_ns() const { return impl_->control.load(control_offset::lease_ns); }
bool IpcEndpoint::stop_requested() const { return impl_->control.load(control_offset::stop) != 0; }
void IpcEndpoint::acknowledge_emergency(uint64_t generation) { impl_->control.store(control_offset::emergency_ack, generation); }
uint64_t IpcEndpoint::write_generation() const { return impl_->control.load(control_offset::write_generation); }
std::optional<Frame> IpcEndpoint::try_receive() {
    auto frame = impl_->incoming.pop();
    if (frame) SetEvent(impl_->room);
    return frame;
}
bool IpcEndpoint::try_send(Frame frame) {
    require(frame.kind == FrameKind::result || frame.kind == FrameKind::event, "unexpected_server_frame");
    if (impl_->broken.load()) return false;
    bool added;
    if (frame.kind == FrameKind::result) {
        added = impl_->replies.push(std::move(frame));
    } else {
        const auto& name = frame.payload.at("name");
        added = name == "diagnostic" || name == "shutdown" ? impl_->critical_events.push(std::move(frame))
                                                          : impl_->events.push(std::move(frame));
    }
    if (added) {
        ++impl_->accepted_frames;
        SetEvent(impl_->outgoing);
    }
    return added;
}
bool IpcEndpoint::try_send_status(StatusTask task, StatusStamp stamp) {
    if (impl_->broken.load() || impl_->status_outstanding.load(std::memory_order_acquire) ||
        impl_->control.load(control_offset::received_frames) < impl_->last_status_wire.load(std::memory_order_acquire))
        return false;
    auto key=std::make_shared<const StatusStamp>(std::move(stamp));
    impl_->status_outstanding.store(true,std::memory_order_release);
    if (!impl_->events.push(Impl::PendingStatus{std::move(task),key})) {
        impl_->status_outstanding.store(false,std::memory_order_release);
        return false;
    }
    ++impl_->accepted_statuses;
    impl_->last_status_accepted=std::move(key);
    ++impl_->accepted_frames;
    SetEvent(impl_->outgoing);
    return true;
}
uint64_t IpcEndpoint::status_build_failures() const { return impl_->status_failures.load(std::memory_order_acquire); }
json IpcEndpoint::terminal_status_delivery() const {
    require(impl_->closing.load() && !impl_->writer.joinable(), "writer_must_be_joined");
    const auto stamp = [](const std::shared_ptr<const StatusStamp>& s) -> json {
        if (!s) return nullptr;
        auto p=scope_json(s->scope);
        p.update(json{{"status_revision",s->revision},{"event_seq",s->event_seq},
                      {"cycle_seq",s->cycle_seq},{"captured_ns",s->captured_ns}});
        return p;
    };
    const auto watermark=impl_->control.load(control_offset::received_frames);
    const auto ordinal=impl_->last_status_wire.load();
    // Admission permits at most one written STATUS not covered by the peer's watermark.
    // A partially written frame has unknown remote delivery and is counted separately.
    const bool valid_watermark=watermark<=impl_->written_frames.load();
    const uint64_t unconfirmed=ordinal>watermark ? 1 : 0;
    return {{"accepted",impl_->accepted_statuses},{"assembly_started",impl_->statuses_started},
            {"assembled",impl_->statuses_assembled},{"assembly_or_encoding_failed",impl_->status_failures.load()},
            {"write_started",impl_->status_writes_started},{"written",impl_->status_writes_completed},
            {"queued_unassembled",impl_->accepted_statuses-impl_->statuses_started},
            {"assembled_waiting_to_write",impl_->statuses_assembled-impl_->status_writes_started},
            {"incomplete_write_delivery_unknown",impl_->status_writes_started-impl_->status_writes_completed},
            {"written_peer_unconfirmed",valid_watermark ? json(unconfirmed) : json(nullptr)},
            {"peer_confirmed",valid_watermark ? json(impl_->status_writes_completed-unconfirmed) : json(nullptr)},
            {"peer_received_frames",watermark},{"last_status_wire_ordinal",ordinal},
            {"last_accepted",stamp(impl_->last_status_accepted)},{"last_written",stamp(impl_->last_status_written)},
            {"last_build_failure",stamp(impl_->last_status_failed)}};
}
bool IpcEndpoint::flush_for(uint32_t milliseconds) { return impl_->flush_for(milliseconds); }
bool IpcEndpoint::offer(uint64_t seq, const void* data, size_t size) { return impl_->ring->offer(seq, data, size); }
uint64_t IpcEndpoint::dropped_samples() const { return impl_->ring->dropped(); }
void IpcEndpoint::notify_samples() { SetEvent(impl_->samples); }
void IpcEndpoint::close() { impl_->close(); }

} // namespace viewer
