#include "control.hpp"

#include <cmath>
#include <iostream>
#include <limits>
#include <stdexcept>

using viewer::Control;
using viewer::FaultSource;
using viewer::json;

namespace {

constexpr std::uint64_t period = 10'000'000;
constexpr std::uint64_t t0 = 1'000'000'000;
constexpr std::uint64_t owner = 5;

void check(bool condition, const char* message) {
    if (!condition) throw std::runtime_error(message);
}

void near(double value, double expected, const char* message, double tolerance = 1e-10) {
    check(std::abs(value - expected) <= tolerance, message);
}

template <class Function>
void rejects(Function&& function, const char* message) {
    try {
        function();
    } catch (const std::invalid_argument&) {
        return;
    }
    throw std::runtime_error(message);
}

json configuration() {
    return {
        {"topology", {{"channels", {
            {"ai", {{{"id", "ai1"}}}},
            {"ao", {{{"id", "ao1"}}, {{"id", "ao2"}}, {{"id", "ao3"}}}},
            {"typed", {{{"id", "temp1"}}, {{"id", "encoder1"}}}}
        }}}},
        {"channels", {
            {"ai1", {{"calibration", {{"enabled", true}, {"gain", 1.5}, {"offset", 0.25}}}}},
            {"ao2", {{"calibration", {{"enabled", true}, {"gain", 0.5}, {"offset", 0.5}}}}}
        }},
        {"faults", {
            {"web_wait_ms", 3},
            {"policies", {
                {"bus", {{"ao1", {{"action", "hold"}}}, {"ao2", {{"action", "value"}, {"voltage", 1.25}}}}},
                {"web", {{"ao1", {{"action", "hold"}}}}},
                {"tcp", {{"ao2", {{"action", "value"}, {"voltage", 1.5}}}}}
            }}
        }}
    };
}

void set(Control& control, const char* channel, double value, std::uint64_t generation = owner) {
    control.command("set_output", {{"channel_id", channel}, {"voltage", value}}, generation, t0, period);
}

void arm(Control& control, const char* channel) {
    control.command("arm", {{"channel_ids", {channel}}}, owner, t0, period);
    control.ack();
}

void claim(Control& control, const char* card, const char* token) {
    control.command("bridge_authorize", {{"card", card}}, owner, t0, period);
    control.ack();
    control.command("bridge_claim", {{"card", card}, {"token", token}}, owner, t0, period);
    control.ack();
}

void test_voltage_and_confirmation() {
    Control control;
    control.configure(configuration());
    near(control.zero_drives()[1], -1.0, "physical zero must account for the calibration offset");
    check(viewer::dac_raw(control.zero_drives()[1]) != 0, "physical zero must not use the uncalibrated DAC zero code");
    check(viewer::dac_raw(10) == 32767 && viewer::dac_raw(-10) == -32768, "DAC endpoint codes");
    near(control.bus_failure_drives()[1], 1.5, "configured fallback target must use calibration");
    check(!control.has_confirmation() && !control.confirmation_known(), "a new connection has no PDO acknowledgement");
    arm(control, "ao1");
    arm(control, "ao2");
    for (const double edge : {-10.0, 10.0}) {
        set(control, "ao1", edge);
        near(control.drives()[0], edge, "uncalibrated endpoint is valid");
        control.ack();
        near(control.confirmed()[0], edge, "endpoint acknowledgement");
    }
    rejects([&] { set(control, "ao1", 10.0001); }, "above ten volts must be rejected");
    rejects([&] { set(control, "ao1", -10.0001); }, "below minus ten volts must be rejected");
    rejects([&] { set(control, "ao1", std::numeric_limits<double>::quiet_NaN()); }, "NaN must be rejected");
    rejects([&] { set(control, "ao2", 6.0); }, "out-of-range calibrated drive must be rejected");
    rejects([&] { set(control, "temp1", 0.0); }, "temperature is not a voltage output");
    rejects([&] { set(control, "encoder1", 0.0); }, "encoder is not a voltage output");
    rejects([&] { set(control, "ao1", 1.0, owner + 1); }, "expired generation must be rejected");
    check(control.stale_owner(owner + 1), "Core can detect owners from another generation");
    set(control, "ao2", -4.5);
    near(control.drives()[1], -10.0, "calibrated negative endpoint");
    control.ack();
    set(control, "ao2", 5.5);
    near(control.drives()[1], 10.0, "calibrated positive endpoint");
    control.uncertain();
    check(control.has_confirmation() && !control.confirmation_known(), "failed exchange preserves historical confirmation");
    near(control.confirmed_targets()[1], -4.5, "unacknowledged request must not replace last acknowledged request");
    control.pause(t0);
    near(control.targets()[1], -4.5, "tolerance uses last confirmed output, not the unacknowledged request");
    control.decode_ai(std::vector<viewer::AnalogSample>{{32767, 0, 0, {}, true}});
    near(control.ai_volts()[0], 15.25, "AI calibration uses signed raw range and gain/offset");
    control.decode_ai(std::vector<viewer::AnalogSample>{{0, 0, 0, {}, false}});
    check(std::isnan(control.ai_volts()[0]), "invalid AI never becomes a valid calibrated zero");
    control.zero();
    check(!control.snapshot().at("armed").get<bool>(), "global zero revokes all voltage owners");
    near(control.targets()[1], 0.0, "zero target is physical voltage");
    near(control.drives()[1], -1.0, "calibrated zero uses its drive voltage");
}

void test_wave_reject_and_recover() {
    Control control;
    control.configure(configuration());
    arm(control, "ao2");
    control.command("wave", {{"channel_id", "ao2"}, {"shape", "triangle"}, {"peak", 2}, {"frequency", 10}}, owner, t0, period);
    const auto last_good = t0 + 25'000'000;
    control.tick(last_good);
    near(control.targets()[1], 2.0, "triangle reaches peak at a quarter cycle");
    control.ack();
    rejects([&] {
        control.command("wave", {{"channel_id", "ao2"}, {"shape", "sine"}, {"peak", 5}, {"frequency", 10}}, owner, t0, period);
    }, "both waveform endpoints must fit the calibrated range");
    rejects([&] { control.validate_period(50'000'000); }, "changing the period cannot invalidate a live waveform");
    const auto before = control.snapshot();
    rejects([&] { set(control, "ao2", 8.0); }, "invalid static request must not replace active wave");
    check(control.snapshot() == before, "invalid wave or voltage must leave the task unchanged");
    set(control, "ao2", 1.25);
    control.pause(last_good);
    control.tick(t0 + 500'000'000);
    near(control.targets()[1], 2.0, "tolerance holds the acknowledged DAC output", 0.0002);
    control.recover(t0 + 500'000'000);
    control.tick(t0 + 500'000'000);
    near(control.targets()[1], 2.0, "resuming preserves phase of the original acknowledged wave");
    control.tick(t0 + 525'000'000);
    near(control.targets()[1], 0.0, "paused wave continues from preserved phase");
    control.command("stop_wave", {{"channel_id", "ao2"}}, owner, t0, period);
    control.pause(t0);
    control.recover(t0 + 100'000'000);
    control.tick(t0 + 100'000'000);
    near(control.targets()[1], 0.0, "a failed stop acknowledgement cannot restart an older waveform");
}

void test_bridge_ownership_and_clock() {
    Control control;
    control.configure(configuration());
    control.command("bridge_setup", {{"cards", {
        {{"id", "two"}, {"outputs", {0, 1}}},
        {{"id", "third"}, {"outputs", {2}}},
        {{"id", "read"}, {"outputs", json::array()}}
    }}}, owner, t0, period);
    rejects([&] {
        control.command("bridge_authorize", {{"card", "read"}}, owner, t0, period);
    }, "read-only card cannot gain output authorization");
    rejects([&] {
        control.command("bridge_add", {{"definition", {{"id", "overlap"}, {"outputs", {1}}}}}, owner, t0, period);
    }, "different cards cannot reserve the same AO");
    claim(control, "two", "t2");
    claim(control, "third", "t3");
    rejects([&] { arm(control, "ao1"); }, "TCP ownership excludes web output permission");
    rejects([&] {
        control.command("bridge_output", {{"card", "two"}, {"token", "t3"},
            {"changes", {{{"index", 0}, {"voltage", 2}}}}}, owner, t0, period);
    }, "card token cannot be used on a different card");
    rejects([&] {
        control.command("bridge_output", {{"card", "two"}, {"token", "t2"},
            {"changes", {{{"index", 2}, {"voltage", 2}}}}}, owner, t0, period);
    }, "card can only mutate its own outputs");

    control.command("bridge_table", {{"card", "two"}, {"token", "t2"}, {"changes", {
        {{"index", 0}, {"table", {1, 2, 3, 4}}, {"rate", 8}},
        {{"index", 1}, {"table", {-1, -2}}, {"rate", 8}}
    }}}, owner, t0, period);
    control.tick(t0);
    control.ack();
    const auto before = control.snapshot();
    rejects([&] {
        control.command("bridge_output", {{"card", "two"}, {"token", "t2"}, {"changes", {
            {{"index", 0}, {"voltage", 9}}, {{"index", 1}, {"voltage", 8}}
        }}}, owner, t0, period);
    }, "one invalid calibrated drive rejects the entire changeset");
    rejects([&] {
        control.command("bridge_rate", {{"card", "two"}, {"token", "t2"}, {"rate", 90}}, owner, t0, period);
    }, "rate change must validate both table frequencies atomically");
    check(control.snapshot() == before, "failed TCP commands preserve both waves");

    const auto reclock = t0 + 187'500'000;
    control.tick(reclock);
    near(control.targets()[0], 2.0, "first table phase before rate change");
    near(control.targets()[1], -2.0, "both tables share sample position");
    control.command("bridge_rate", {{"card", "two"}, {"token", "t2"}, {"rate", 4}}, owner, reclock, period);
    control.tick(reclock);
    near(control.targets()[0], 2.0, "changing table rate preserves the current index");
    near(control.targets()[1], -2.0, "changing table rate preserves second output index");
    control.tick(reclock + 125'000'000);
    near(control.targets()[0], 3.0, "fractional position is preserved across the rate change");
    near(control.targets()[1], -1.0, "same sample position wraps shorter table");
    control.ack();

    control.command("bridge_table", {{"card", "third"}, {"token", "t3"}, {"changes", {
        {{"index", 2}, {"table", {2, 2}}, {"rate", 13'000'000}}
    }}}, owner, t0, period);
    control.tick(t0);
    control.ack();
    near(control.targets()[2], 2.0, "constant table is accepted without a waveform frequency limit");
    control.command("bridge_release", {{"card", "two"}, {"token", "t2"}}, owner, t0, period);
    near(control.targets()[0], 0.0, "TCP release applies default zero");
    near(control.targets()[1], 1.5, "TCP release applies the configured target");
    near(control.targets()[2], 2.0, "TCP release leaves other cards alone");
    check(control.snapshot().at("output_owners") == json({"locked", "locked", "third"}), "release clears only that card's outputs");
    rejects([&] {
        control.command("bridge_output", {{"card", "two"}, {"token", "t2"},
            {"changes", {{{"index", 0}, {"voltage", 2}}}}}, owner, t0, period);
    }, "released clients cannot use a stale token");
}

void test_same_card_reauthorization_rejects_old_token() {
    Control control;
    control.configure(configuration());
    control.command("bridge_setup", {{"cards", {{{"id", "card"}, {"outputs", {1}}}}}}, owner, t0, period);
    claim(control, "card", "first");
    control.command("bridge_release", {{"card", "card"}, {"token", "first"}, {"safe", true}}, owner, t0, period);
    control.ack();
    claim(control, "card", "second");
    const auto write = [&](const char* token, double voltage) {
        control.command("bridge_output", {{"card", "card"}, {"token", token},
            {"changes", {{{"index", 1}, {"voltage", voltage}}}}}, owner, t0, period);
    };
    write("second", 2.0);
    control.ack();
    rejects([&] { write("first", 3.0); }, "late write from an earlier claim reached the reauthorized card");
    rejects([&] {
        control.command("bridge_release", {{"card", "card"}, {"token", "first"}, {"safe", true}}, owner, t0, period);
    }, "late release revoked the replacement claim");
    near(control.targets()[1], 2.0, "stale requests changed the current TCP target");
    control.apply_policy(FaultSource::bus);
    near(control.targets()[1], 1.25, "a new TCP grant restores the configured bus policy");
}

void test_extended_outputs_and_unacknowledged_tcp_grants() {
    Control control;
    control.configure(configuration());
    control.command("bridge_setup", {{"cards", {{{"id", "extended"}, {"outputs", {0, 1, 2}}}}}}, owner, t0, period);
    control.command("bridge_authorize", {{"card", "extended"}}, owner, t0, period);
    control.pause(t0);
    control.recover(t0 + period);
    rejects([&] {
        control.command("bridge_claim", {{"card", "extended"}, {"token", "lost"}}, owner, t0, period);
    }, "failed authorization cannot be used to claim an extended card");
    control.command("bridge_authorize", {{"card", "extended"}}, owner, t0, period);
    control.ack();
    control.command("bridge_claim", {{"card", "extended"}, {"token", "lost"}}, owner, t0, period);
    control.pause(t0);
    control.recover(t0 + period);
    control.command("bridge_claim", {{"card", "extended"}, {"token", "new"}}, owner, t0, period);
    control.ack();
    rejects([&] {
        control.command("bridge_output", {{"card", "extended"}, {"token", "lost"},
            {"changes", {{{"index", 2}, {"voltage", 2}}}}}, owner, t0, period);
    }, "failed claim cannot write after replacement claim is acknowledged");
    control.command("bridge_output", {{"card", "extended"}, {"token", "new"}, {"changes", {
        {{"index", 0}, {"voltage", 2}}, {{"index", 1}, {"voltage", 3}}, {{"index", 2}, {"voltage", 4}}
    }}}, owner, t0, period);
    control.ack();
    check(control.targets() == std::vector<double>({2.0, 3.0, 4.0}), "an extended card can use all mapped outputs");
}

void test_tcp_protection_can_supersede_pending_grants() {
    Control control;
    control.configure(configuration());
    control.command("bridge_setup", {{"cards", {
        {{"id", "closing"}, {"outputs", {1}}}, {{"id", "other"}, {"outputs", {2}}}
    }}}, owner, t0, period);
    claim(control, "other", "other-token");
    control.command("bridge_authorize", {{"card", "closing"}}, owner, t0, period);
    control.ack();
    control.command("bridge_claim", {{"card", "closing"}, {"token", "first"}}, owner, t0, period);
    rejects([&] {
        control.command("bridge_release", {{"card", "closing"}, {"token", "wrong"}}, owner, t0, period);
    }, "a pending claim still requires the correct token for release");
    control.command("bridge_release", {{"card", "closing"}, {"token", "first"}}, owner, t0, period);
    near(control.targets()[1], 1.5, "release before first PDO acknowledgement applies TCP fault policy");
    control.ack();
    check(control.snapshot().at("output_owners") == json({"locked", "locked", "other"}),
          "releasing a pending claim revokes that card only");
    check(control.snapshot().at("bridge_cards").at("other").at("token") == true, "other established token remains valid");

    control.command("bridge_authorize", {{"card", "closing"}}, owner, t0, period);
    control.ack();
    control.command("bridge_claim", {{"card", "closing"}, {"token", "second"}}, owner, t0, period);
    control.command("bridge_release", {{"card", "closing"}, {"token", "second"}, {"safe", true}}, owner, t0, period);
    near(control.targets()[1], 0.0, "safe release before first PDO acknowledgement uses zero");
    control.ack();
    control.command("bridge_authorize", {{"card", "closing"}}, owner, t0, period);
    control.command("bridge_disable", {{"card", "closing"}}, owner, t0, period);
    control.ack();
    check(!control.snapshot().at("bridge_cards").contains("closing"), "disable supersedes the pending arm");
    control.command("bridge_add", {{"definition", {{"id", "closing"}, {"outputs", {1}}}}}, owner, t0, period);
    control.command("bridge_authorize", {{"card", "closing"}}, owner, t0, period);
    control.command("bridge_stop", json::object(), owner, t0, period);
    control.ack();
    check(control.snapshot().at("bridge_cards").empty(), "bridge stop also supersedes the pending arm");
}

void test_web_loss_reports_only_replaced_outputs() {
    Control control;
    auto config = configuration();
    config["faults"]["policies"]["web"] = {
        {"ao1", {{"action", "zero"}}}, {"ao3", {{"action", "value"}, {"voltage", 0.5}}}
    };
    control.configure(config);
    control.command("arm", {{"channel_ids", {"ao1", "ao2", "ao3"}}}, owner, t0, period);
    control.ack();
    set(control, "ao1", 3.0);
    set(control, "ao2", 1.0);
    set(control, "ao3", 2.0);
    control.command("web_presence", {{"present", false}}, owner, t0, period);
    control.tick(t0 + 2'999'999);
    check(!control.web_policy_applied(), "no target is superseded before the web grace period ends");
    control.tick(t0 + 3'000'000);
    check(control.web_policy_applied(), "web loss reports a policy action in the applying tick");
    check(control.web_policy_replaced(0) && !control.web_policy_replaced(1) && control.web_policy_replaced(2),
          "only zero and configured-value replacements are marked");
    check(!control.web_policy_replaced(3), "querying outside the configured AO layout is safe");
    check(control.targets() == std::vector<double>({0.0, 1.0, 0.5}), "continue leaves the requested output intact");
    control.ack();
    check(control.web_policy_replaced(2), "protection report is still present while the PDO receipt is handled");
    control.tick(t0 + 4'000'000);
    check(!control.web_policy_applied() && !control.web_policy_replaced(0) && !control.web_policy_replaced(2),
          "the next tick clears the one-cycle protection report");
}

void test_channel_lock_is_distinct_from_zero_valued_commands() {
    Control control;
    auto config = configuration();
    auto& bus = config["faults"]["policies"]["bus"];
    bus["ao1"] = {{"action", "value"}, {"voltage", -0.25}};
    bus["ao3"] = {{"action", "value"}, {"voltage", 0.5}};
    control.configure(config);
    control.command("arm", {{"channel_ids", {"ao1", "ao2", "ao3"}}}, owner, t0, period);
    control.ack();
    set(control, "ao1", 1.0);
    set(control, "ao2", 2.0);
    control.command("wave", {{"channel_id", "ao3"}, {"shape", "square"}, {"peak", 2}, {"frequency", 10}}, owner, t0, period);
    control.tick(t0);
    control.ack();
    check(control.confirmed_targets() == std::vector<double>({1.0, 2.0, 2.0}), "all three outputs must start active");
    control.command("lock_channel", {{"channel_ids", {"ao2"}}}, owner, t0, period);
    control.ack();
    set(control, "ao1", 0.0);
    control.command("stop_wave", {{"channel_id", "ao3"}}, owner, t0, period);
    control.ack();
    check(control.confirmed_targets() == std::vector<double>({0.0, 0.0, 0.0}), "all three zero requests need an ACK");
    check(control.snapshot().at("output_owners") == json({"web", "locked", "web"}),
          "only the explicitly locked output should lose web ownership");
    control.apply_policy(FaultSource::bus);
    near(control.targets()[0], -0.25, "an ordinary zero does not override the bus policy");
    near(control.targets()[2], 0.5, "stopping a wave does not override the bus policy");
    near(control.targets()[1], 0.0, "a later bus fault must respect the acknowledged channel lock");
    near(control.drives()[1], -1.0, "the locked channel must retain its calibrated zero drive");
}

void test_only_acknowledged_reauthorization_restores_bus_policy() {
    Control control;
    auto config = configuration();
    config["faults"]["policies"]["bus"]["ao1"] = {{"action", "value"}, {"voltage", -0.25}};
    control.configure(config);
    control.zero();
    control.ack();
    arm(control, "ao1");
    set(control, "ao1", 1.0);
    control.ack();
    control.command("arm", {{"channel_ids", {"ao2"}}}, owner, t0, period);
    control.pause(t0);
    control.recover(t0 + period);
    control.ack();
    control.apply_policy(FaultSource::bus);
    near(control.targets()[0], -0.25, "confirmed web reauthorization must restore that channel's bus policy");
    near(control.targets()[1], 0.0, "a failed grant must not lift global zero after another channel was reauthorized");
}

void test_protection_and_runtime_configuration() {
    Control control;
    auto config = configuration();
    control.configure(config);
    control.command("arm", {{"channel_ids", {"ao1", "ao2"}}}, owner, t0, period);
    control.pause(t0);
    check(!control.snapshot().at("armed").get<bool>(), "missing PDO acknowledgement must undo new web grants");
    control.recover(t0 + period);
    arm(control, "ao1");
    arm(control, "ao2");
    set(control, "ao1", 2.0);
    control.ack();
    set(control, "ao2", 3.0);
    control.ack();
    control.command("web_presence", {{"present", false}}, owner, t0, period);
    control.tick(t0 + 2'999'999);
    check(control.snapshot().at("output_owners") == json({"web", "web", "locked"}), "web grace period is respected");
    control.tick(t0 + 3'000'000);
    check(control.snapshot().at("output_owners") == json({"locked", "web", "locked"}), "web hold revokes only governed outputs");
    check(control.web_policy_replaced(0) && !control.web_policy_replaced(1), "web hold is also a replacement");
    near(control.targets()[0], 2.0, "web hold takes last acknowledged physical output", 0.0002);
    near(control.targets()[1], 3.0, "default web rule continues an existing output");

    config["channels"]["ai1"]["calibration"]["offset"] = 2.0;
    control.runtime_config(config, period);
    control.decode_ai(std::vector<double>{1.0});
    near(control.ai_volts()[0], 3.5, "live update can change AI calibration");
    config["channels"]["ao2"]["calibration"]["offset"] = 0;
    rejects([&] { control.runtime_config(config, period); }, "AO calibration change requires reconnect");
    near(control.zero_drives()[1], -1.0, "rejected configuration leaves zero calibration intact");

    set(control, "ao2", 4.0);
    control.uncertain();
    control.apply_policy(FaultSource::bus);
    near(control.targets()[0], 2.0, "bus hold uses last acknowledged target", 0.0002);
    near(control.targets()[1], 1.25, "bus fault applies configured physical target");
    near(control.drives()[1], 1.5, "bus fault target uses calibrated drive");
    check(!control.snapshot().at("armed").get<bool>(), "bus fault revokes every owner");
    control.zero();
    control.apply_policy(FaultSource::bus);
    near(control.targets()[1], 0.0, "prior emergency zero takes priority over configured fallback");
}

} // namespace

int main() {
    try {
        test_voltage_and_confirmation();
        test_wave_reject_and_recover();
        test_bridge_ownership_and_clock();
        test_same_card_reauthorization_rejects_old_token();
        test_extended_outputs_and_unacknowledged_tcp_grants();
        test_tcp_protection_can_supersede_pending_grants();
        test_web_loss_reports_only_replaced_outputs();
        test_channel_lock_is_distinct_from_zero_valued_commands();
        test_only_acknowledged_reauthorization_restores_bus_policy();
        test_protection_and_runtime_configuration();
    } catch (const std::exception& exc) {
        std::cerr << exc.what() << '\n';
        return 1;
    }
    return 0;
}
