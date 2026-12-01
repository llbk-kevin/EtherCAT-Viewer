#include "sample.hpp"

#include <cstring>

namespace viewer {

size_t sample_size(size_t ai_count, size_t ao_count, size_t typed_count) noexcept {
    size_t remaining = sample_max_bytes - sizeof(SampleHeader);
    if (ai_count > remaining / sizeof(SampleAi)) return 0;
    remaining -= ai_count * sizeof(SampleAi);
    if (ao_count > remaining / sizeof(SampleAo)) return 0;
    remaining -= ao_count * sizeof(SampleAo);
    if (typed_count > remaining / sizeof(SampleTyped)) return 0;
    remaining -= typed_count * sizeof(SampleTyped);
    return sample_max_bytes - remaining;
}

size_t encode_sample(void* destination, size_t capacity, const SampleHeader& header,
                     const SampleAi* ai, size_t ai_count, const SampleAo* ao, size_t ao_count,
                     const SampleTyped* typed, size_t typed_count) noexcept {
    const auto total = sample_size(ai_count, ao_count, typed_count);
    if (!destination || !total || total > capacity || (!ai && ai_count) ||
        (!ao && ao_count) || (!typed && typed_count) || !header.cycle_seq)
        return 0;
    auto wire_header = header;
    std::memcpy(wire_header.magic, "ECVS", 4);
    wire_header.version = sample_version;
    wire_header.header_bytes = sizeof(SampleHeader);
    wire_header.total_bytes = static_cast<uint32_t>(total);
    wire_header.ai_count = static_cast<uint32_t>(ai_count);
    wire_header.ao_count = static_cast<uint32_t>(ao_count);
    wire_header.typed_count = static_cast<uint32_t>(typed_count);
    std::memset(wire_header.reserved, 0, sizeof(wire_header.reserved));
    wire_header.safety_reserved = 0;

    auto* out = static_cast<uint8_t*>(destination);
    std::memcpy(out, &wire_header, sizeof wire_header);
    out += sizeof wire_header;
    if (ai_count) {
        std::memcpy(out, ai, ai_count * sizeof(*ai));
        out += ai_count * sizeof(*ai);
    }
    if (ao_count) {
        std::memcpy(out, ao, ao_count * sizeof(*ao));
        out += ao_count * sizeof(*ao);
    }
    if (typed_count) std::memcpy(out, typed, typed_count * sizeof(*typed));
    return total;
}

} // namespace viewer
