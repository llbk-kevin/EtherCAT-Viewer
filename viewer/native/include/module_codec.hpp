#pragma once

#include <array>
#include <cstddef>
#include <cstdint>
#include <optional>
#include <vector>

namespace viewer {

enum class ModuleKind { unsupported, coupler, ai, ao, counter, temperature };
struct ModuleType {
    ModuleKind kind;
    const char* name;
    const char* kind_name;
    unsigned channels;
};
ModuleType module_type(uint32_t vendor, uint32_t product);
bool supported_revision(ModuleKind kind, uint32_t revision);
int16_t dac_raw(double volts);

struct PdoEntry {
    uint16_t index;
    uint8_t sub, width;
    uint32_t offset;
};

// Bits 0–15 correspond to the device's status subindices 1–16. The two
// limit fields span two bits each. present distinguishes absent from false.
struct AnalogSample {
    int16_t raw = 0;
    uint16_t flags = 0, present = 0;
    std::optional<uint16_t> status; // Compact PDO status word, when mapped.
    bool valid = false;
};
struct TypedSample {
    ModuleKind kind = ModuleKind::unsupported;
    int64_t raw = 0;                 // Signed native counts or temperature digits.
    uint64_t raw_bits = 0;           // Unmodified PDO word.
    uint16_t flags = 0, present = 0; // Same numbering as the physical object.
    uint8_t width = 0;
    bool valid = false;
    double resolution = 0;
    std::optional<double> value;     // Null for invalid data. Use raw for exact counts.
    std::optional<uint64_t> period_ns;
    std::optional<double> frequency_hz;
};

enum class PresetPhase { idle, clear, set, release, complete, cancelled, timed_out, feedback_lost };
struct CounterPreset {
    PresetPhase phase = PresetPhase::idle;
    int64_t value = 0, actual = 0;
    uint64_t deadline_ns = 0;
};

class ModuleCodec {
public:
    ModuleCodec(ModuleKind kind, const std::vector<PdoEntry>& inputs, size_t input_bytes,
                const std::vector<PdoEntry>& outputs, size_t output_bytes);
    void set_temperature_options(unsigned channel, unsigned presentation);
    void set_counter_scale(unsigned channel, uint32_t period_ns, uint32_t frequency);
    void write_voltage(uint8_t* output, const double* drive) const;
    void read_voltage(const uint8_t* input, bool acknowledged, AnalogSample* values) const;
    void write_counter(uint8_t* output, uint64_t now_ns);
    void read_typed(const uint8_t* input, bool acknowledged, TypedSample* values);
    void request_counter(unsigned channel, int64_t value, uint64_t now_ns);
    void cancel_counters();
    const CounterPreset& preset(unsigned channel) const;

private:
    struct Channel {
        PdoEntry value{}, output{}, request{}, compact{}, extra_invalid{}, extra_toggle{}, sync{}, period{}, frequency{};
        std::array<PdoEntry, 17> status{};
        unsigned presentation = 0;
        uint32_t period_scale = 100, frequency_scale = 100;
        CounterPreset preset{};
    };
    ModuleKind kind_;
    size_t output_bytes_;
    std::array<Channel, 4> channels_{};
    void map_field(const PdoEntry& entry, bool output);
};

} // namespace viewer
