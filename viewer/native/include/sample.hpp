#pragma once

#include <cstddef>
#include <cstdint>
#include <limits>
#include <type_traits>

namespace viewer {

constexpr uint16_t sample_version = 1;
constexpr size_t sample_max_bytes = (1024 * 1024) - 16; // Ring slot bytes minus its envelope.

enum class SampleHealth : uint8_t { unknown, healthy, degraded, fault, recovering };
enum class SampleConnection : uint8_t { unknown, disconnected, connecting, operational, stopping };
enum class SampleError : uint8_t {
    none, no_frame, wkc_mismatch, exchange_error, lease_lost, link_lost, stopping, management
};
enum class SampleReceipt : uint8_t { not_requested, pending, acknowledged, unknown };
enum class SampleTypedKind : uint8_t { counter = 1, temperature };

enum : uint32_t {
    sample_wkc_present = 1, sample_dc_present = 2,
    sample_safety_wkc_present = 4, sample_safety_attempted = 8
};
enum : uint16_t { ai_valid = 1, ai_status_present = 2, ai_voltage_present = 4, ai_engineering_present = 8 };
enum : uint32_t { ao_ack_valid = 1, ao_safety_present = 2 };
enum : uint16_t { typed_valid = 1, typed_period_present = 2, typed_frequency_present = 4 };

// The v1 payload uses little-endian integers and IEEE-754 binary64. The native
// target is x64. Run, bus and connection epoch are bound by the ring prefix.
#pragma pack(push, 1)
struct SampleHeader {
    char magic[4] = {'E', 'C', 'V', 'S'};
    uint16_t version = sample_version, header_bytes = 0;
    uint32_t total_bytes = 0, ai_count = 0, ao_count = 0, typed_count = 0;
    uint64_t cycle_seq = 0, scheduled_seq = 0, missed_slots = 0;
    uint64_t planned_ns = 0, send_ns = 0, receive_ns = 0, finished_ns = 0, published_ns = 0;
    uint64_t last_ack_seq = 0;
    int64_t dc_time_ns = 0;
    int32_t wkc = 0, expected_wkc = 0;
    uint32_t flags = 0;
    SampleHealth health = SampleHealth::unknown;
    SampleConnection connection = SampleConnection::unknown;
    SampleError error = SampleError::none;
    SampleReceipt output = SampleReceipt::unknown, safety = SampleReceipt::not_requested;
    uint8_t reserved[7] = {};
    uint64_t safety_cycle_seq = 0;
    uint64_t period_ns = 0, interval_ns = 0, parsing_ns = 0, management_ns = 0, command_ns = 0;
    uint64_t safety_send_ns = 0, safety_receive_ns = 0;
    int32_t safety_wkc = 0;
    uint32_t safety_reserved = 0;
};

struct SampleAi {
    int32_t raw = 0;
    uint32_t flags = 0, present = 0; // PDO flag bits and mapped status bits.
    uint16_t status = 0, state = 0;
    double voltage = 0.0, engineering = 0.0;
};

struct SampleAo {
    double requested = 0.0, drive = 0.0, confirmed = 0.0;
    uint32_t state = 0, reserved = 0;
    double last_ack_target = 0.0, safety_target = 0.0;
};

struct SampleTyped {
    SampleTypedKind kind = SampleTypedKind::counter;
    uint8_t width = 0;
    uint16_t state = 0;
    uint32_t flags = 0, present = 0, reserved = 0;
    int64_t raw = 0;
    uint64_t raw_bits = 0;
    int64_t counter_value = 0;
    double temperature = 0.0, resolution = 0.0;
    uint64_t period_ns = 0;
    double frequency_hz = 0.0;
};
#pragma pack(pop)

static_assert(sizeof(double) == 8 && std::numeric_limits<double>::is_iec559);
static_assert(std::is_trivially_copyable_v<SampleHeader> && sizeof(SampleHeader) == 200);
static_assert(offsetof(SampleHeader, total_bytes) == 8 && offsetof(SampleHeader, cycle_seq) == 24);
static_assert(offsetof(SampleHeader, dc_time_ns) == 96 && offsetof(SampleHeader, flags) == 112);
static_assert(offsetof(SampleHeader, health) == 116 && offsetof(SampleHeader, safety_cycle_seq) == 128);
static_assert(offsetof(SampleHeader, command_ns) == 168 && offsetof(SampleHeader, safety_send_ns) == 176);
static_assert(offsetof(SampleHeader, safety_wkc) == 192);
static_assert(std::is_trivially_copyable_v<SampleAi> && sizeof(SampleAi) == 32);
static_assert(offsetof(SampleAi, raw) == 0 && offsetof(SampleAi, voltage) == 16);
static_assert(std::is_trivially_copyable_v<SampleAo> && sizeof(SampleAo) == 48);
static_assert(offsetof(SampleAo, state) == 24 && offsetof(SampleAo, last_ack_target) == 32);
static_assert(offsetof(SampleAo, safety_target) == 40);
static_assert(std::is_trivially_copyable_v<SampleTyped> && sizeof(SampleTyped) == 72);
static_assert(offsetof(SampleTyped, raw) == 16 && offsetof(SampleTyped, counter_value) == 32);
static_assert(offsetof(SampleTyped, temperature) == 40 && offsetof(SampleTyped, period_ns) == 56);

// Zero indicates that the channel arrays cannot fit in a v1 ring slot.
size_t sample_size(size_t ai_count, size_t ao_count, size_t typed_count) noexcept;

// Caller owns the destination and the nonoverlapping channel arrays. The
// serializer performs no allocation and leaves too-small buffers unmodified.
size_t encode_sample(void* destination, size_t capacity, const SampleHeader& header,
                     const SampleAi* ai, size_t ai_count, const SampleAo* ao, size_t ao_count,
                     const SampleTyped* typed, size_t typed_count) noexcept;

} // namespace viewer
