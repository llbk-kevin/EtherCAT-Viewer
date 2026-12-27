#pragma once

#include "json.hpp"
#include "module_codec.hpp"

#include <array>
#include <cstddef>
#include <cstdint>
#include <limits>
#include <memory>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

namespace viewer {

enum class FaultSource { bus, web, tcp };

struct CardLayout {
    std::string id;
    std::vector<std::size_t> outputs;
};

// Frozen presentation data, without tokens, waveform tables or live Control references.
struct ControlSnapshot {
    struct Card { std::shared_ptr<const CardLayout> layout; bool armed, claimed; };
    struct Wave { std::size_t channel; const char* shape; double frequency; std::optional<double> peak; };
    bool tcp = false;
    std::vector<double> targets, confirmed;
    std::vector<std::size_t> web_channels;
    std::vector<std::string> manual_zero_channels;
    std::vector<Card> cards;
    std::vector<Wave> waves;
    json render() const;
};

// Called exclusively on the thread that owns Hardware. Core supplies command
// admission, clock, connection readiness and the PDO result.
class Control {
public:
    void configure(const json& bus_config);
    void runtime_config(const json& bus_config, std::uint64_t period_ns);
    void validate_period(std::uint64_t period_ns) const;
    json command(std::string_view action, const json& args, std::uint64_t write_generation,
                 std::uint64_t now_ns, std::uint64_t period_ns);

    void tick(std::uint64_t now_ns) noexcept;
    void ack(bool wait_for_hardware = false) noexcept;
    void commit_grants() noexcept;
    void uncertain() noexcept;
    void pause(std::uint64_t now_ns) noexcept;
    void recover(std::uint64_t now_ns) noexcept;
    void zero(bool manual = true) noexcept;
    bool zero_interlocked(std::size_t i) const noexcept;
    bool take_interlock_change() noexcept {
        bool changed = interlock_changed_; interlock_changed_ = false; return changed;
    }
    void apply_policy(FaultSource source, std::string_view card = {}) noexcept;
    void decode_ai(const std::vector<AnalogSample>& samples) noexcept;
    void decode_ai(const std::vector<double>& raw_volts) noexcept;

    const std::vector<double>& ai_volts() const noexcept { return ai_volts_; }
    const std::vector<double>& targets() const noexcept { return targets_; }
    const std::vector<double>& drives() const noexcept { return drives_; }
    const std::vector<double>& confirmed() const noexcept { return confirmed_; }
    const std::vector<double>& confirmed_targets() const noexcept { return confirmed_targets_; }
    const std::vector<double>& zero_drive() const noexcept { return zero_drive_; }
    const std::vector<double>& bus_failure_drive() const noexcept { return bus_failure_drive_; }
    const std::vector<double>& zero_drives() const noexcept { return zero_drive_; }
    const std::vector<double>& bus_failure_drives() const noexcept { return bus_failure_drive_; }
    bool confirmation_known() const noexcept { return confirmation_known_; }
    bool has_confirmation() const noexcept { return has_confirmation_; }
    bool paused() const noexcept { return pause_ns_.has_value(); }
    // Which output requests the latest tick superseded with a web-loss policy.
    bool web_policy_applied() const noexcept { return web_policy_applied_; }
    bool web_policy_replaced(std::size_t index) const noexcept {
        return index < web_policy_replaced_.size() && web_policy_replaced_[index];
    }
    bool stale_owner(std::uint64_t generation) const noexcept;
    json snapshot() const;
    ControlSnapshot capture() const;

private:
    enum class WaveKind { off, sine, triangle, square, table };
    enum class PolicyKind { zero, hold, value, continue_wave };

    struct Profile {
        double gain = 1.0;
        double offset = 0.0;
        double physical(double volts) const noexcept;
        double drive(double volts) const noexcept;
    };
    struct Policy {
        PolicyKind kind = PolicyKind::zero;
        double target = 0.0;
        double drive = 0.0;
    };
    struct Wave {
        WaveKind kind = WaveKind::off;
        double peak = 0.0;
        double rate = 0.0;
        std::uint64_t start_ns = 0;
        double start_position = 0.0;
        bool varying = false;
        std::vector<double> table;

        double position(std::uint64_t now_ns) const noexcept;
        double sample(std::uint64_t now_ns) const noexcept;
        double frequency() const noexcept;
    };
    struct Channel {
        std::string id;
        Profile profile;
        std::array<Policy, 3> policy;
        Wave wave, previous_wave;
        std::uint64_t web_generation = 0;
        bool pending_web_grant = false;
        bool pending_wave = false;
        bool protected_target = false;
        bool protected_zero = false;
        // Independent of the one-exchange protection flags and waveform state.
        bool manual_zero = false;
    };
    struct Card {
        std::shared_ptr<const CardLayout> layout;
        std::string token;
        bool active = true, armed = false, claimed = false;
        bool pending_arm = false, pending_claim = false;
    };

    static Profile read_profile(const json& profiles, const std::string& id);
    static Policy read_policy(const json& rules, const Channel& channel, FaultSource source);
    std::size_t channel_index(const json& args) const;
    std::vector<std::size_t> channel_indices(const json& args) const;
    Card read_card(const json& args, std::vector<bool>& reserved) const;
    Card* find_card(std::string_view id) noexcept;
    const Card* card_owner(std::size_t channel) const noexcept;
    void bridge_command(std::string_view action, const json& args, std::uint64_t generation,
                        std::uint64_t now_ns, std::uint64_t period_ns);
    void save_wave(std::size_t index) noexcept;
    void set_target(std::size_t index, double target, double drive) noexcept;
    void zero_channel(std::size_t index) noexcept;
    bool apply_channel_policy(std::size_t index, FaultSource source) noexcept;
    void apply_web_policy(bool report) noexcept;
    void revoke_cards() noexcept;

    std::vector<std::string> ai_ids_;
    std::vector<Profile> ai_profiles_;
    std::vector<Channel> ao_;
    std::vector<Card> cards_;
    std::vector<double> ai_volts_, targets_, drives_, confirmed_, confirmed_targets_;
    std::vector<double> confirmed_drives_, zero_drive_, bus_failure_drive_;
    std::vector<bool> web_policy_replaced_;
    std::uint64_t bridge_generation_ = 0, web_wait_ns_ = 0;
    std::optional<std::uint64_t> web_lost_at_, pause_ns_;
    std::optional<std::size_t> pending_card_;
    bool confirmation_known_ = false, has_confirmation_ = false;
    bool web_policy_applied_ = false;
    bool interlock_changed_ = false;
};

} // namespace viewer
