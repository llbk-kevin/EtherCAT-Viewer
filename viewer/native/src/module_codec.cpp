#include "module_codec.hpp"
#include <algorithm>
#include <cmath>
#include <cstring>
#include <set>
#include <stdexcept>

namespace viewer {
namespace {
constexpr uint16_t bad_analog_status = 0x6043;
void require(bool ok, const char* message) {
    if (!ok) throw std::invalid_argument(message);
}
uint32_t mask(unsigned width) {
    return width == 32 ? UINT32_MAX : (uint32_t{1} << width) - 1;
}
uint32_t extract(const uint8_t* data, const PdoEntry& field) {
    if (!field.width) return 0;
    const unsigned shift = field.offset % 8;
    uint64_t word = 0;
    std::memcpy(&word, data + field.offset / 8, (shift + field.width + 7) / 8);
    return static_cast<uint32_t>(word >> shift) & mask(field.width);
}
// The caller clears the complete output image once before inserting fields.
void insert(uint8_t* data, const PdoEntry& field, uint32_t value) {
    unsigned shift = field.offset % 8;
    uint64_t bits = uint64_t(value & mask(field.width)) << shift;
    for (unsigned i = 0; i < (shift + field.width + 7) / 8; ++i) {
        data[field.offset / 8 + i] |= static_cast<uint8_t>(bits);
        bits >>= 8;
    }
}
int64_t signed_value(uint32_t word, unsigned width) {
    const int64_t sign = int64_t{1} << (width - 1);
    return (word & sign) ? int64_t(word) - 2 * sign : int64_t(word);
}
bool active(PresetPhase phase) {
    return phase == PresetPhase::clear || phase == PresetPhase::set || phase == PresetPhase::release;
}
void get_flags(const uint8_t* input, const std::array<PdoEntry, 17>& fields,
               uint16_t& flags, uint16_t& present) {
    flags = present = 0;
    for (unsigned sub = 1; sub < fields.size(); ++sub) {
        if (fields[sub].width) {
            present |= static_cast<uint16_t>(mask(fields[sub].width) << (sub - 1));
            flags |= static_cast<uint16_t>(extract(input, fields[sub]) << (sub - 1));
        }
    }
}
void add_flag(const uint8_t* input, const PdoEntry& field, unsigned bit,
              uint16_t& flags, uint16_t& present) {
    if (field.width) {
        present |= static_cast<uint16_t>(1U << bit);
        flags |= static_cast<uint16_t>(extract(input, field) << bit);
    }
}
}

ModuleType module_type(uint32_t vendor, uint32_t product) {
    if (vendor == 2) {
        switch (product) {
        case 0x044c2c52: return {ModuleKind::coupler, "EK1100", "coupler", 0};
        case 0x0c203052: return {ModuleKind::ai, "EL3104", "ai", 4};
        case 0x10263052: return {ModuleKind::ao, "EL4134", "ao", 4};
        case 0x14203052: return {ModuleKind::counter, "EL5152", "counter", 2};
        case 0x0c823052: return {ModuleKind::temperature, "EL3202", "temperature", 2};
        }
    }
    return {ModuleKind::unsupported, "", "unsupported", 0};
}

bool supported_revision(ModuleKind kind, uint32_t revision) {
    if (revision & 0xffff) return false;
    const unsigned generation = revision >> 16;
    switch (kind) {
    case ModuleKind::coupler: return generation == 18;
    case ModuleKind::ai: return generation >= 16 && generation <= 20;
    case ModuleKind::ao: return generation >= 1016 && generation <= 1021;
    case ModuleKind::counter: return generation == 16 || generation == 20;
    case ModuleKind::temperature: return generation == 22;
    default: return false;
    }
}

int16_t dac_raw(double volts) {
    require(std::isfinite(volts) && volts >= -10 && volts <= 10, "DAC command outside +/-10 V");
    // Match Python round() at exact halfway codes, including negative values.
    const double scaled = volts * (volts < 0 ? 32768.0 : 32767.0) / 10.0;
    const double lower = std::floor(scaled);
    const double fraction = scaled - lower;
    const int base = static_cast<int>(lower);
    return static_cast<int16_t>(base + (fraction > .5 || (fraction == .5 && base % 2 != 0)));
}

ModuleCodec::ModuleCodec(ModuleKind kind, const std::vector<PdoEntry>& inputs, size_t input_bytes,
                         const std::vector<PdoEntry>& outputs, size_t output_bytes)
    : kind_(kind), output_bytes_(output_bytes) {
    require(kind != ModuleKind::unsupported, "unknown EtherCAT module");
    const auto verify = [&](const std::vector<PdoEntry>& entries, size_t bytes, bool output) {
        uint64_t offset = 0;
        std::set<std::pair<uint16_t, uint8_t>> seen;
        for (const auto& field : entries) {
            require(field.offset == offset && field.width > 0, "noncontiguous PDO layout");
            offset += field.width;
            require(offset <= bytes * 8, "PDO field exceeds process image");
            if (field.index == 0 && field.sub == 0) continue;
            require(seen.emplace(field.index, field.sub).second, "duplicate PDO field");
            map_field(field, output);
        }
        require(offset == bytes * 8, "PDO assignment and process image sizes differ");
    };
    verify(inputs, input_bytes, false);
    verify(outputs, output_bytes, true);
    if (kind == ModuleKind::coupler) {
        require(input_bytes == 0 && output_bytes == 0, "unexpected coupler PDO");
        return;
    }
    const unsigned count = kind == ModuleKind::ai || kind == ModuleKind::ao ? 4 : 2;
    for (unsigned i = 0; i < count; ++i) {
        const auto& channel = channels_[i];
        if (kind == ModuleKind::ao) require(channel.output.width == 16, "missing analog output");
        else require(channel.value.width != 0, "missing PDO measurement");
        if (kind == ModuleKind::counter) {
            require(channel.output.width == channel.value.width && channel.request.width == 1 &&
                    channel.status[3].width == 1, "incomplete counter PDO handshake");
        }
    }
}

void ModuleCodec::map_field(const PdoEntry& field, bool output) {
    const auto [index, sub, width, offset] = field;
    if (!output && kind_ == ModuleKind::temperature && (index == 0x1800 || index == 0x1801)) {
        require((sub == 7 || sub == 9) && width == 1, "unsupported RTD PDO status");
        auto& channel = channels_[index - 0x1800];
        (sub == 7 ? channel.extra_invalid : channel.extra_toggle) = field;
        return;
    }
    if (!output && kind_ == ModuleKind::counter) {
        if (index == 0x1c32 && sub == 0x20 && width == 1) {
            channels_[0].sync = channels_[1].sync = field;
            return;
        }
        if (index >= 0x1800 && index <= 0x1807 && sub == 9 && width == 1) return;
    }
    const unsigned base = output ? 0x7000 : 0x6000;
    const unsigned count = kind_ == ModuleKind::ai || kind_ == ModuleKind::ao ? 4 : 2;
    require(index >= base && index < base + 16 * count && (index-base) % 16 == 0,
            "unrecognized PDO object");
    auto& ch = channels_[(index-base)/16];
    if (output) {
        if (kind_ == ModuleKind::ao && sub == 1 && width == 16) ch.output = field;
        else if (kind_ == ModuleKind::counter && sub == 3 && width == 1) ch.request = field;
        else if (kind_ == ModuleKind::counter && sub == 0x11 && (width == 16 || width == 32)) ch.output = field;
        else throw std::invalid_argument("unknown output PDO field");
        return;
    }
    if (kind_ == ModuleKind::counter) {
        if (sub == 0x11 && (width == 16 || width == 32)) ch.value = field;
        else if (sub == 0x13 && width == 32) ch.frequency = field;
        else if (sub == 0x14 && width == 32) ch.period = field;
        else if ((sub == 3 || sub == 8 || sub == 9 || sub == 10 || sub == 14 || sub == 16) && width == 1)
            ch.status[sub] = field;
        else throw std::invalid_argument("unknown counter input PDO field");
        return;
    }
    require(kind_ == ModuleKind::ai || kind_ == ModuleKind::temperature, "unexpected input PDO");
    if (sub == 0x11 && width == 16) ch.value = field;
    else if (sub == 0 && (width == 8 || width == 16)) ch.compact = field;
    else if ((sub == 3 || sub == 5) && width == 2) ch.status[sub] = field;
    else if ((sub == 1 || sub == 2 || sub == 7 || sub == 14 || sub == 15 || sub == 16) && width == 1)
        ch.status[sub] = field;
    else throw std::invalid_argument("unknown analog input PDO field");
}

void ModuleCodec::write_voltage(uint8_t* output, const double* drive) const {
    std::array<int16_t, 4> raw{};
    for (size_t i = 0; i < raw.size(); ++i) raw[i] = dac_raw(drive[i]);
    std::memset(output, 0, output_bytes_);
    for (size_t i = 0; i < raw.size(); ++i) insert(output, channels_[i].output, raw[i]);
}

void ModuleCodec::read_voltage(const uint8_t* input, bool acknowledged, AnalogSample* values) const {
    for (size_t i = 0; i < 4; ++i) {
        const auto& ch = channels_[i];
        auto& row = values[i];
        row.raw = static_cast<int16_t>(signed_value(extract(input, ch.value), 16));
        get_flags(input, ch.status, row.flags, row.present);
        if (ch.compact.width) row.status = static_cast<uint16_t>(extract(input, ch.compact));
        row.valid = acknowledged && !((row.flags | row.status.value_or(0)) & bad_analog_status);
    }
}

void ModuleCodec::set_temperature_options(unsigned channel, unsigned presentation) {
    require(kind_ == ModuleKind::temperature && channel < 2 && presentation <= 2, "invalid RTD presentation");
    channels_[channel].presentation = presentation;
}

void ModuleCodec::set_counter_scale(unsigned channel, uint32_t period_ns, uint32_t frequency) {
    require(kind_ == ModuleKind::counter && channel < 2 && period_ns && frequency, "invalid counter scale");
    channels_[channel].period_scale = period_ns;
    channels_[channel].frequency_scale = frequency;
}

void ModuleCodec::request_counter(unsigned channel, int64_t value, uint64_t now_ns) {
    require(kind_ == ModuleKind::counter && channel < 2, "invalid counter channel");
    auto& ch = channels_[channel];
    require(!active(ch.preset.phase), "counter preset already pending");
    int64_t bound = int64_t{1} << (ch.output.width - 1);
    require(value >= -bound && value < bound, "counter preset outside signed PDO width");
    ch.preset = {PresetPhase::clear, value, 0, now_ns + 2000000000ULL};
}

void ModuleCodec::cancel_counters() {
    for (auto& ch : channels_) if (active(ch.preset.phase)) ch.preset.phase = PresetPhase::cancelled;
}
const CounterPreset& ModuleCodec::preset(unsigned channel) const {
    require(kind_ == ModuleKind::counter && channel < 2, "invalid counter channel");
    return channels_[channel].preset;
}
void ModuleCodec::write_counter(uint8_t* output, uint64_t now_ns) {
    std::memset(output, 0, output_bytes_);
    for (size_t i = 0; i < 2; ++i) {
        auto& ch = channels_[i];
        auto& request = ch.preset;
        if (active(request.phase) && now_ns >= request.deadline_ns) request.phase = PresetPhase::timed_out;
        if (request.phase == PresetPhase::set) {
            insert(output, ch.request, 1);
            insert(output, ch.output, static_cast<uint32_t>(request.value));
        }
    }
}

void ModuleCodec::read_typed(const uint8_t* input, bool acknowledged, TypedSample* values) {
    for (size_t i = 0; i < 2; ++i) {
        auto& ch = channels_[i];
        auto& row = values[i];
        row = {};
        row.kind = kind_;
        row.width = ch.value.width;
        row.raw_bits = extract(input, ch.value);
        row.raw = signed_value(static_cast<uint32_t>(row.raw_bits), row.width);
        get_flags(input, ch.status, row.flags, row.present);
        if (kind_ == ModuleKind::temperature) {
            if (ch.compact.width) {
                row.flags |= static_cast<uint16_t>(extract(input, ch.compact));
                row.present |= static_cast<uint16_t>(mask(ch.compact.width));
            }
            add_flag(input, ch.extra_invalid, 14, row.flags, row.present);
            add_flag(input, ch.extra_toggle, 15, row.flags, row.present);
            if (ch.presentation == 1 && (row.raw_bits & 0x8000)) row.raw = -int64_t(row.raw_bits & 0x7fff);
            // A value-only PDO cannot tell a disconnected probe from a real
            // zero reading. Retain the digits until status evidence is present.
            row.valid = acknowledged && (row.present & bad_analog_status) && !(row.flags & bad_analog_status);
            row.resolution = ch.presentation == 2 ? .01 : .1;
            if (row.valid) row.value = row.raw / (ch.presentation == 2 ? 100.0 : 10.0);
            continue;
        }
        if (!ch.status[14].width) add_flag(input, ch.sync, 13, row.flags, row.present);
        row.valid = acknowledged && !(row.flags & (1U << 13));
        if (row.valid) {
            row.value = static_cast<double>(row.raw);
            if (ch.period.width) row.period_ns = uint64_t(extract(input, ch.period)) * ch.period_scale;
            if (ch.frequency.width) row.frequency_hz = double(extract(input, ch.frequency)) / ch.frequency_scale;
        }
        auto& req = ch.preset;
        if (!row.valid) {
            // The high request may already have reached the device. Withdraw
            // it and require a new command; recovery must never reassert it.
            // Clear and release are already low and may wait for valid evidence.
            if (req.phase == PresetPhase::set) req.phase = PresetPhase::feedback_lost;
            continue;
        }
        bool done = (row.flags & 4) != 0;
        if (req.phase == PresetPhase::clear && !done) req.phase = PresetPhase::set;
        else if (req.phase == PresetPhase::set && done) {
            req.actual = row.raw;
            req.phase = PresetPhase::release;
        } else if (req.phase == PresetPhase::release && !done) req.phase = PresetPhase::complete;
    }
}
} // namespace viewer
