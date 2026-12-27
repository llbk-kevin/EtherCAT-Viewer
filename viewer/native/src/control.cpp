#include "control.hpp"

#include <algorithm>
#include <cmath>
#include <stdexcept>
#include <unordered_set>
#include <utility>

namespace viewer {
namespace {

constexpr double ns_per_second = 1'000'000'000.0;
constexpr std::uint64_t ns_per_ms = 1'000'000;
constexpr std::size_t max_channels = 65'536;
// Each enabled card has a distinct TCP port in [1024, 65535], excluding 8765.
constexpr std::size_t max_cards = 65'535 - 1'024;

const json& field(const json& object, const char* key) {
    if (!object.is_object()) throw std::invalid_argument("配置或命令参数必须为对象");
    const auto item = object.find(key);
    static const json missing;
    return item == object.end() ? missing : *item;
}

const json& object_at(const json& object, const std::string& key) {
    if (!object.is_object()) throw std::invalid_argument("配置必须为对象");
    const auto item = object.find(key);
    static const json empty = json::object();
    if (item == object.end()) return empty;
    if (!item->is_object()) throw std::invalid_argument("配置字段必须为对象");
    return *item;
}

const json& array_at(const json& object, const char* key) {
    const auto& result = field(object, key);
    if (!result.is_array()) throw std::invalid_argument("配置或命令字段必须为数组");
    return result;
}

bool boolean(const json& value) {
    if (!value.is_boolean()) throw std::invalid_argument("必须提供布尔值");
    return value.get<bool>();
}

std::string_view string_value(const json& value) {
    if (!value.is_string()) throw std::invalid_argument("必须提供有效文本或 ID");
    return value.get_ref<const std::string&>();
}

std::size_t bounded_integer(const json& value, std::size_t first, std::size_t last) {
    if (!value.is_number_integer() || (!value.is_number_unsigned() && value.get<std::int64_t>() < 0)) {
        throw std::invalid_argument("整数参数无效");
    }
    const auto index = value.get<std::uint64_t>();
    if (index < first || index > last) throw std::invalid_argument("整数参数超出范围");
    return static_cast<std::size_t>(index);
}

double finite(const json& value, double lo, double hi, const char* error) {
    if (!value.is_number()) throw std::invalid_argument(error);
    const auto number = value.get<double>();
    if (!std::isfinite(number) || number < lo || number > hi) throw std::invalid_argument(error);
    return number;
}

double voltage(const json& value) {
    return finite(value, -10.0, 10.0, "电压必须为 −10 至 +10 V 的有限数值");
}

double check_drive(double drive) {
    if (!std::isfinite(drive) || drive < -10.0 || drive > 10.0) {
        throw std::invalid_argument("目标经校准后超出 DAC ±10 V，原输出保持");
    }
    return drive;
}

double frequency_limit(std::uint64_t period_ns) {
    if (period_ns < ns_per_ms || period_ns > 50 * ns_per_ms || period_ns % ns_per_ms != 0) {
        throw std::invalid_argument("通信周期必须为 1–50 ms 的整数");
    }
    return std::min(100.0, 250.0 * ns_per_ms / static_cast<double>(period_ns));
}

double table_rate(const json& value) {
    return finite(value, std::numeric_limits<double>::denorm_min(), 13'000'000.0, "波形更新率无效");
}

void check_frequency(double frequency, std::uint64_t period_ns) {
    if (frequency > frequency_limit(period_ns)) {
        throw std::invalid_argument("波形频率超过当前周期上限，原任务保持");
    }
}

double voltage_from_raw(std::int16_t raw) noexcept {
    return static_cast<double>(raw) * 10.0 / (raw < 0 ? 32768.0 : 32767.0);
}

} // namespace

double Control::Profile::physical(double volts) const noexcept { return volts * gain + offset; }
double Control::Profile::drive(double volts) const noexcept { return (volts - offset) / gain; }

double Control::Wave::position(std::uint64_t now_ns) const noexcept {
    const auto elapsed = now_ns > start_ns ? now_ns - start_ns : 0;
    return start_position + static_cast<double>(elapsed) * rate / ns_per_second;
}

double Control::Wave::sample(std::uint64_t now_ns) const noexcept {
    if (kind == WaveKind::table) {
        if (!varying) return table.front();
        const auto index = static_cast<std::size_t>(std::fmod(position(now_ns), static_cast<double>(table.size())));
        return table[index];
    }
    const auto phase = std::fmod(position(now_ns), 1.0);
    if (kind == WaveKind::sine) {
        constexpr double two_pi = 6.283185307179586476925;
        return peak * std::sin(two_pi * phase);
    }
    if (kind == WaveKind::triangle) return peak * (1.0 - 4.0 * std::abs(std::fmod(phase + 0.25, 1.0) - 0.5));
    return phase < 0.5 ? peak : -peak;
}

double Control::Wave::frequency() const noexcept {
    if (kind == WaveKind::off) return 0.0;
    if (kind == WaveKind::table) return varying ? rate / static_cast<double>(table.size()) : 0.0;
    return rate;
}

Control::Profile Control::read_profile(const json& profiles, const std::string& id) {
    const auto& settings = object_at(object_at(profiles, id), "calibration");
    const auto& enabled = field(settings, "enabled");
    const auto& gain = field(settings, "gain");
    const auto& offset = field(settings, "offset");
    constexpr auto max = std::numeric_limits<double>::max();
    const Profile profile{
        gain.is_null() ? 1.0 : finite(gain, 0.000001, 1'000'000.0, "校准增益必须在有效范围内"),
        offset.is_null() ? 0.0 : finite(offset, -max, max, "校准偏移必须为有限数值")
    };
    return !enabled.is_null() && boolean(enabled) ? profile : Profile{};
}

Control::Policy Control::read_policy(const json& rules, const Channel& channel, FaultSource source) {
    const char* name = source == FaultSource::bus ? "bus" : source == FaultSource::web ? "web" : "tcp";
    const auto& rule = object_at(object_at(rules, name), channel.id);
    const auto& action = field(rule, "action");
    const auto method = action.is_null() ? (source == FaultSource::web ? "continue" : "zero") : string_value(action);
    const auto& configured_voltage = field(rule, "voltage");
    const auto target = configured_voltage.is_null() ? 0.0 : voltage(configured_voltage);
    const auto drive = check_drive(channel.profile.drive(target));
    if (method == "zero") return {PolicyKind::zero, 0.0, check_drive(channel.profile.drive(0.0))};
    if (method == "hold") return {PolicyKind::hold, 0.0, check_drive(channel.profile.drive(0.0))};
    if (method == "value") return {PolicyKind::value, target, drive};
    if (method == "continue" && source == FaultSource::web) return {PolicyKind::continue_wave, 0.0, 0.0};
    throw std::invalid_argument("失联动作无效");
}

void Control::configure(const json& bus_config) {
    Control prepared;
    const auto& topology = object_at(object_at(bus_config, "topology"), "channels");
    const auto& profiles = object_at(bus_config, "channels");
    const auto& faults = object_at(bus_config, "faults");
    const auto& rules = object_at(faults, "policies");
    const auto& wait = field(faults, "web_wait_ms");
    if (!wait.is_null()) prepared.web_wait_ns_ = bounded_integer(wait, 0, 3'600'000) * ns_per_ms;
    const auto read_rows = [&topology](const char* name) -> const json& {
        const auto& rows = field(topology, name);
        if (!rows.is_null() && (!rows.is_array() || rows.size() > max_channels)) {
            throw std::invalid_argument("拓扑通道列表无效");
        }
        return rows;
    };
    const auto& ai = read_rows("ai");
    const auto& ao = read_rows("ao");
    std::vector<std::string> ids;
    ids.reserve(ai.size() + ao.size());
    for (const auto& row : ai) {
        prepared.ai_ids_.emplace_back(string_value(field(row, "id")));
        ids.push_back(prepared.ai_ids_.back());
        prepared.ai_profiles_.push_back(read_profile(profiles, ids.back()));
    }
    for (const auto& row : ao) {
        Channel channel;
        channel.id = string_value(field(row, "id"));
        ids.push_back(channel.id);
        for (const auto& prior : ao_) if (prior.id == channel.id && prior.manual_zero) {
            channel.manual_zero = prepared.interlock_changed_ = true;
            break;
        }
        channel.profile = read_profile(profiles, channel.id);
        const auto zero = check_drive(channel.profile.drive(0.0));
        for (const auto source : {FaultSource::bus, FaultSource::web, FaultSource::tcp}) {
            channel.policy[static_cast<std::size_t>(source)] = read_policy(rules, channel, source);
        }
        prepared.zero_drive_.push_back(zero);
        prepared.bus_failure_drive_.push_back(channel.policy[static_cast<std::size_t>(FaultSource::bus)].drive);
        prepared.ao_.push_back(std::move(channel));
    }
    std::sort(ids.begin(), ids.end());
    if ((!ids.empty() && ids.front().empty()) || std::adjacent_find(ids.begin(), ids.end()) != ids.end()) {
        throw std::invalid_argument("电压通道 ID 缺失或重复");
    }
    prepared.ai_volts_.resize(prepared.ai_profiles_.size(), std::numeric_limits<double>::quiet_NaN());
    const auto count = prepared.ao_.size();
    prepared.targets_.resize(count);
    prepared.drives_ = prepared.zero_drive_;
    prepared.confirmed_.resize(count);
    prepared.confirmed_targets_.resize(count);
    prepared.confirmed_drives_ = prepared.zero_drive_;
    prepared.web_policy_replaced_.resize(count);
    *this = std::move(prepared);
}

void Control::validate_period(std::uint64_t period_ns) const {
    const auto limit = frequency_limit(period_ns);
    for (const auto& channel : ao_) {
        if (channel.wave.frequency() > limit) throw std::invalid_argument("波形频率超过新周期上限，原任务保持");
    }
}

void Control::runtime_config(const json& bus_config, std::uint64_t period_ns) {
    validate_period(period_ns);
    Control prepared;
    prepared.configure(bus_config);
    if (prepared.ai_ids_ != ai_ids_ || prepared.ao_.size() != ao_.size()) {
        throw std::invalid_argument("拓扑变化需要断开并重新核对");
    }
    for (std::size_t i = 0; i < ao_.size(); ++i) {
        const auto& old = ao_[i];
        const auto& next = prepared.ao_[i];
        if (old.id != next.id || old.profile.gain != next.profile.gain || old.profile.offset != next.profile.offset
            || old.policy[0].kind != next.policy[0].kind || old.policy[0].target != next.policy[0].target) {
            throw std::invalid_argument("输出校准或总线故障策略变化需要清零并重连");
        }
    }
    ai_profiles_.swap(prepared.ai_profiles_);
    web_wait_ns_ = prepared.web_wait_ns_;
    for (std::size_t i = 0; i < ao_.size(); ++i) ao_[i].policy = prepared.ao_[i].policy;
}

std::size_t Control::channel_index(const json& args) const {
    const auto& id = field(args, "channel_id");
    if (!id.is_null()) {
        const auto text = string_value(id);
        const auto found = std::find_if(ao_.begin(), ao_.end(), [text](const Channel& c) { return c.id == text; });
        if (found == ao_.end()) throw std::invalid_argument("指定的输出通道不属于当前总线");
        return static_cast<std::size_t>(found - ao_.begin());
    }
    if (field(args, "internal") != true) throw std::invalid_argument("必须指定稳定通道 ID");
    return bounded_integer(field(args, "channel"), 1, ao_.size()) - 1;
}

std::vector<std::size_t> Control::channel_indices(const json& args) const {
    std::vector<std::size_t> indices;
    const auto& ids = field(args, "channel_ids");
    const auto& numeric = field(args, "channels");
    const bool stable_ids = !ids.is_null();
    const auto& selection = stable_ids ? ids : numeric;
    if (!stable_ids && field(args, "internal") != true) throw std::invalid_argument("必须指定稳定通道 ID");
    if (selection.is_null()) {
        for (std::size_t i = 0; i < ao_.size(); ++i) indices.push_back(i);
    } else {
        if (!selection.is_array() || selection.size() > ao_.size()) throw std::invalid_argument("输出通道列表无效");
        for (const auto& value : selection) {
            indices.push_back(stable_ids ? channel_index(json{{"channel_id", value}})
                                         : bounded_integer(value, 1, ao_.size()) - 1);
        }
    }
    std::sort(indices.begin(), indices.end());
    if (indices.empty() || std::adjacent_find(indices.begin(), indices.end()) != indices.end()) {
        throw std::invalid_argument("输出通道缺失或重复");
    }
    return indices;
}

Control::Card Control::read_card(const json& args, std::vector<bool>& reserved) const {
    Card card;
    auto layout = std::make_shared<CardLayout>();
    layout->id = string_value(field(args, "id"));
    if (layout->id.empty() || layout->id.size() > 256 || layout->id=="web" || layout->id=="locked")
        throw std::invalid_argument("虚拟卡 ID 无效");
    const auto& outputs = array_at(args, "outputs");
    if (outputs.size() > ao_.size()) throw std::invalid_argument("虚拟卡可写输出数量无效");
    for (const auto& value : outputs) {
        const auto index = bounded_integer(value, 0, ao_.size() - 1);
        if (reserved[index]) throw std::invalid_argument("虚拟卡可写输出重复");
        reserved[index] = true;
        layout->outputs.push_back(index);
    }
    card.layout = std::move(layout);
    return card;
}

Control::Card* Control::find_card(std::string_view id) noexcept {
    const auto found = std::find_if(cards_.begin(), cards_.end(), [id](const Card& c) { return c.active && c.layout->id == id; });
    return found == cards_.end() ? nullptr : &*found;
}

const Control::Card* Control::card_owner(std::size_t channel) const noexcept {
    for (const auto& card : cards_) {
        if (card.active && card.armed && std::find(card.layout->outputs.begin(), card.layout->outputs.end(), channel) != card.layout->outputs.end()) {
            return &card;
        }
    }
    return nullptr;
}

void Control::save_wave(std::size_t index) noexcept {
    auto& channel = ao_[index];
    if (!channel.pending_wave) std::swap(channel.wave, channel.previous_wave);
    channel.pending_wave = true;
}

void Control::set_target(std::size_t index, double target, double drive) noexcept {
    targets_[index] = target;
    drives_[index] = drive;
}

void Control::zero_channel(std::size_t index) noexcept {
    auto& channel = ao_[index];
    channel.wave.kind = WaveKind::off;
    channel.pending_wave = false;
    channel.protected_target = true;
    channel.protected_zero = true;
    set_target(index, 0.0, zero_drive_[index]);
}

void Control::revoke_cards() noexcept {
    bridge_generation_ = 0;
    pending_card_.reset();
    for (auto& card : cards_) {
        card.active = card.armed = card.claimed = card.pending_arm = card.pending_claim = false;
    }
}

json Control::command(std::string_view action, const json& args, std::uint64_t write_generation,
                      std::uint64_t now_ns, std::uint64_t period_ns) {
    if (action == "zero") {
        zero();
        return nullptr;
    }
    if (!write_generation) throw std::invalid_argument("控制代次已失效");
    if (action == "web_presence") {
        if (boolean(field(args, "present"))) web_lost_at_.reset();
        else if (!web_lost_at_) web_lost_at_ = now_ns;
        return nullptr;
    }
    if (action.substr(0, 7) == "bridge_") {
        bridge_command(action, args, write_generation, now_ns, period_ns);
        return nullptr;
    }
    if (action == "arm" || action == "lock_channel") {
        const auto indices = channel_indices(args);
        for (const auto index : indices) {
            if (action == "arm" && (card_owner(index) || (ao_[index].web_generation && ao_[index].web_generation != write_generation))) {
                throw std::invalid_argument("输出通道已归其他控制方");
            }
            if (action == "lock_channel" && ao_[index].web_generation != write_generation) {
                throw std::invalid_argument("只能锁定当前网页控制代次拥有的通道");
            }
        }
        for (const auto index : indices) {
            auto& channel = ao_[index];
            if (action == "arm") {
                if (!channel.web_generation) {
                    zero_channel(index);
                    channel.web_generation = write_generation;
                    channel.pending_web_grant = true;
                    if (channel.manual_zero) interlock_changed_ = true;
                }
            } else {
                zero_channel(index);
                channel.manual_zero = interlock_changed_ = true;
                channel.web_generation = 0;
                channel.pending_web_grant = false;
            }
        }
        return nullptr;
    }
    if (action != "set_output" && action != "wave" && action != "stop_wave") {
        throw std::invalid_argument("未知控制命令");
    }
    const auto index = channel_index(args);
    auto& channel = ao_[index];
    if (channel.web_generation != write_generation || channel.pending_web_grant) {
        throw std::invalid_argument("请先允许网页控制此通道");
    }
    if (action == "stop_wave") {
        zero_channel(index);
    } else if (action == "set_output") {
        const auto target = voltage(field(args, "voltage"));
        const auto drive = check_drive(channel.profile.drive(target));
        save_wave(index);
        channel.wave.kind = WaveKind::off;
        set_target(index, target, drive);
    } else {
        const auto shape = string_value(field(args, "shape"));
        Wave wave;
        if (shape == "sine") wave.kind = WaveKind::sine;
        else if (shape == "triangle") wave.kind = WaveKind::triangle;
        else if (shape == "square") wave.kind = WaveKind::square;
        else throw std::invalid_argument("请选择正弦波、三角波或方波");
        wave.peak = finite(field(args, "peak"), 0.0, 10.0, "峰值必须在 0–10 V 内");
        wave.rate = finite(field(args, "frequency"), 0.01, frequency_limit(period_ns), "频率超出当前周期上限");
        wave.start_ns = now_ns;
        check_drive(channel.profile.drive(-wave.peak));
        check_drive(channel.profile.drive(wave.peak));
        save_wave(index);
        channel.wave = std::move(wave);
    }
    return nullptr;
}

void Control::bridge_command(std::string_view action, const json& args, std::uint64_t generation,
                             std::uint64_t now_ns, std::uint64_t period_ns) {
    if (bridge_generation_ && bridge_generation_ != generation) {
        throw std::invalid_argument("TCP 控制代次已失效");
    }
    if (action == "bridge_setup" || action == "bridge_add") {
        std::vector<bool> reserved(ao_.size());
        if (action == "bridge_setup") {
            if (bridge_generation_) throw std::invalid_argument("请先停止当前虚拟卡");
            const auto& definitions = array_at(args, "cards");
            if (definitions.empty() || definitions.size() > max_cards) throw std::invalid_argument("虚拟卡数量无效");
            std::vector<Card> prepared;
            prepared.reserve(definitions.size());
            std::unordered_set<std::string_view> ids;
            ids.reserve(definitions.size());
            for (const auto& definition : definitions) {
                if (!ids.insert(string_value(field(definition, "id"))).second) {
                    throw std::invalid_argument("虚拟卡 ID 重复");
                }
                prepared.push_back(read_card(definition, reserved));
            }
            cards_.swap(prepared);
        } else {
            for (const auto& card : cards_) {
                if (card.active) {
                    for (const auto index : card.layout->outputs) reserved[index] = true;
                }
            }
            auto card = read_card(field(args, "definition"), reserved);
            if (find_card(card.layout->id)) throw std::invalid_argument("虚拟卡 ID 重复");
            const auto unused = std::find_if(cards_.begin(), cards_.end(), [](const Card& entry) { return !entry.active; });
            if (unused != cards_.end()) {
                *unused = std::move(card);
            } else {
                if (cards_.size() == max_cards) throw std::invalid_argument("虚拟卡数量超出范围");
                cards_.push_back(std::move(card));
            }
        }
        bridge_generation_ = generation;
        return;
    }
    const auto remove = [this](Card& card) noexcept {
        for (const auto index : card.layout->outputs) {
            if (!ao_[index].web_generation) {
                zero_channel(index);
                ao_[index].manual_zero = interlock_changed_ = true;
            }
        }
        if (pending_card_ && &card == &cards_[*pending_card_]) pending_card_.reset();
        card.active = card.armed = card.claimed = card.pending_arm = card.pending_claim = false;
    };
    if (action == "bridge_stop") {
        for (auto& card : cards_) {
            if (card.active) remove(card);
        }
        bridge_generation_ = 0;
        return;
    }
    auto* card = find_card(string_value(field(args, "card")));
    if (action == "bridge_disable" || action == "bridge_remove") {
        if (card) remove(*card);
        if (std::none_of(cards_.begin(), cards_.end(), [](const Card& entry) { return entry.active; })) {
            bridge_generation_ = 0;
        }
        return;
    }
    if (!card) throw std::invalid_argument("虚拟卡未登记");
    if (action == "bridge_authorize") {
        if (card->layout->outputs.empty()) throw std::invalid_argument("只读虚拟卡没有可授权的输出");
        if (card->claimed || pending_card_) throw std::invalid_argument("请先断开该卡的控制客户端并完成待确认授权");
        for (const auto index : card->layout->outputs) {
            if (ao_[index].web_generation && ao_[index].web_generation != generation) {
                throw std::invalid_argument("输出通道仍属于其他控制代次");
            }
        }
        for (const auto index : card->layout->outputs) {
            zero_channel(index);
            ao_[index].web_generation = 0;
            ao_[index].pending_web_grant = false;
        }
        card->armed = true;
        card->pending_arm = true;
        for (auto i : card->layout->outputs) if (ao_[i].manual_zero) interlock_changed_ = true;
        pending_card_ = static_cast<std::size_t>(card - cards_.data());
        return;
    }
    const auto token = string_value(field(args, "token"));
    if (action == "bridge_claim") {
        if (!card->armed || pending_card_ || card->claimed || token.empty() || token.size() > 128) {
            throw std::invalid_argument("虚拟卡未授权、已有控制连接或令牌无效");
        }
        card->token = token;
        card->claimed = true;
        card->pending_claim = true;
        pending_card_ = static_cast<std::size_t>(card - cards_.data());
        return;
    }
    if (!card->claimed || card->token != token || (card->pending_claim && action != "bridge_release")) {
        throw std::invalid_argument("该连接没有虚拟卡控制权");
    }
    if (action == "bridge_release") {
        const auto& safe = field(args, "safe");
        if (!safe.is_null() && boolean(safe)) {
            for (const auto index : card->layout->outputs) {
                zero_channel(index);
                ao_[index].manual_zero = interlock_changed_ = true;
            }
            card->armed = card->claimed = card->pending_arm = card->pending_claim = false;
            if (pending_card_ && card == &cards_[*pending_card_]) pending_card_.reset();
        } else {
            apply_policy(FaultSource::tcp, card->layout->id);
        }
        return;
    }

    if (action == "bridge_output") {
        struct Change {
            std::size_t index;
            double target, drive;
        };
        const auto& changes = array_at(args, "changes");
        if (changes.empty() || changes.size() > card->layout->outputs.size()) throw std::invalid_argument("可写输出数量无效");
        std::vector<Change> prepared;
        const auto require_writable = [&](const json& entry) {
            const auto index = bounded_integer(field(entry, "index"), 0, ao_.size() - 1);
            if (std::find(card->layout->outputs.begin(), card->layout->outputs.end(), index) == card->layout->outputs.end()) {
                throw std::invalid_argument("超出该虚拟卡的可写输出范围");
            }
            return index;
        };
        for (const auto& entry : changes) {
            const auto index = require_writable(entry);
            if (std::any_of(prepared.begin(), prepared.end(), [index](const Change& other) { return index == other.index; })) {
                throw std::invalid_argument("输出通道重复");
            }
            const auto target = voltage(field(entry, "voltage"));
            prepared.push_back({index, target, check_drive(ao_[index].profile.drive(target))});
        }
        for (const auto& change : prepared) {
            save_wave(change.index);
            ao_[change.index].wave.kind = WaveKind::off;
            set_target(change.index, change.target, change.drive);
        }
        return;
    }

    if (action != "bridge_table" && action != "bridge_rate") {
        throw std::invalid_argument("未知桥接控制命令");
    }
    struct TableChange {
        std::size_t index;
        Wave wave;
    };
    std::vector<TableChange> prepared;
    std::optional<double> shared_rate;
    if (action == "bridge_table") {
        const auto& changes = array_at(args, "changes");
        if (changes.empty() || changes.size() > card->layout->outputs.size()) throw std::invalid_argument("可写输出数量无效");
        for (const auto& entry : changes) {
            const auto index = bounded_integer(field(entry, "index"), 0, ao_.size() - 1);
            if (std::find(card->layout->outputs.begin(), card->layout->outputs.end(), index) == card->layout->outputs.end()) {
                throw std::invalid_argument("超出该虚拟卡的可写输出范围");
            }
            if (std::any_of(prepared.begin(), prepared.end(), [index](const TableChange& other) { return index == other.index; })) {
                throw std::invalid_argument("输出通道重复");
            }
            Wave wave;
            wave.kind = WaveKind::table;
            wave.rate = table_rate(field(entry, "rate"));
            if (shared_rate && *shared_rate != wave.rate) throw std::invalid_argument("同卡波形表必须共享输出时钟");
            shared_rate = wave.rate;
            const auto& entries = array_at(entry, "table");
            if (entries.empty() || entries.size() > 65'536) throw std::invalid_argument("波形表需要 1–65536 个电压值");
            wave.table.reserve(entries.size());
            for (const auto& item : entries) {
                const auto target = voltage(item);
                check_drive(ao_[index].profile.drive(target));
                if (!wave.table.empty() && wave.table.front() != target) wave.varying = true;
                wave.table.push_back(target);
            }
            prepared.push_back({index, std::move(wave)});
        }
    } else {
        shared_rate = table_rate(field(args, "rate"));
    }
    for (const auto index : card->layout->outputs) {
        if (ao_[index].wave.kind == WaveKind::table &&
            std::none_of(prepared.begin(), prepared.end(), [index](const TableChange& other) { return index == other.index; })) {
            prepared.push_back({index, ao_[index].wave});
        }
    }
    for (auto& change : prepared) {
        auto& wave = change.wave;
        wave.start_position = action == "bridge_rate" ? wave.position(now_ns) : 0.0;
        wave.start_ns = now_ns;
        wave.rate = *shared_rate;
        check_frequency(wave.frequency(), period_ns);
    }
    for (auto& change : prepared) {
        save_wave(change.index);
        ao_[change.index].wave = std::move(change.wave);
    }
}

void Control::tick(std::uint64_t now_ns) noexcept {
    if (web_policy_applied_) {
        std::fill(web_policy_replaced_.begin(), web_policy_replaced_.end(), false);
        web_policy_applied_ = false;
    }
    if (web_lost_at_ && now_ns >= *web_lost_at_ && now_ns - *web_lost_at_ >= web_wait_ns_) {
        apply_web_policy(true);
        web_lost_at_.reset();
    }
    if (pause_ns_) return;
    for (std::size_t i = 0; i < ao_.size(); ++i) {
        const auto& channel = ao_[i];
        if (channel.wave.kind != WaveKind::off) {
            const auto target = channel.wave.sample(now_ns);
            set_target(i, target, channel.profile.drive(target));
        }
    }
}

bool Control::zero_interlocked(std::size_t i) const noexcept {
    // Hardware may prepare a grant; software still owns a zero lock until
    // all affected substitutes are verified. A missed PDO cancels preparation.
    if (!ao_[i].manual_zero || ao_[i].pending_web_grant) return false;
    if (pending_card_) {
        const auto& card = cards_[*pending_card_];
        if (card.pending_arm) for (auto channel : card.layout->outputs) if (i == channel) return false;
    }
    return true;
}

void Control::ack(bool wait_for_hardware) noexcept {
    for (std::size_t i = 0; i < ao_.size(); ++i) {
        auto& channel = ao_[i];
        if (!has_confirmation_ || drives_[i] != confirmed_drives_[i]) {
            confirmed_[i] = channel.profile.physical(voltage_from_raw(dac_raw(drives_[i])));
        }
        confirmed_targets_[i] = targets_[i];
        confirmed_drives_[i] = drives_[i];
        channel.pending_wave = channel.protected_target = channel.protected_zero = false;
    }
    confirmation_known_ = has_confirmation_ = true;
    if (!wait_for_hardware) commit_grants();
}

void Control::commit_grants() noexcept {
    for (auto& channel : ao_) if (channel.pending_web_grant) {
        channel.manual_zero = false;
        channel.pending_web_grant = false;
    }
    if (pending_card_) {
        auto& card = cards_[*pending_card_];
        if (card.pending_arm) for (auto index : card.layout->outputs) ao_[index].manual_zero = false;
        card.pending_arm = card.pending_claim = false;
        pending_card_.reset();
    }
}

void Control::uncertain() noexcept {
    confirmation_known_ = false;
}

void Control::pause(std::uint64_t now_ns) noexcept {
    uncertain();
    if (pause_ns_) return;
    pause_ns_ = now_ns;
    for (std::size_t i = 0; i < ao_.size(); ++i) {
        auto& channel = ao_[i];
        if (channel.pending_wave) {
            std::swap(channel.wave, channel.previous_wave);
            channel.pending_wave = false;
        }
        if (channel.manual_zero) zero_channel(i);
        else if (!channel.protected_target) set_target(i, confirmed_[i], confirmed_drives_[i]);
        if (channel.pending_web_grant) {
            if (channel.manual_zero) interlock_changed_ = true;
            channel.pending_web_grant = false;
            channel.web_generation = 0;
        }
    }
    if (pending_card_) {
        auto& card = cards_[*pending_card_];
        if (card.pending_arm) {
            for (auto i : card.layout->outputs) if (ao_[i].manual_zero) interlock_changed_ = true;
            card.armed = false;
        }
        if (card.pending_claim) card.claimed = false;
        card.pending_arm = card.pending_claim = false;
        pending_card_.reset();
    }
}

void Control::recover(std::uint64_t now_ns) noexcept {
    if (!pause_ns_ || now_ns < *pause_ns_) return;
    const auto paused_at = *pause_ns_;
    for (auto& channel : ao_) {
        auto& wave = channel.wave;
        if (wave.kind == WaveKind::off) continue;
        wave.start_position = wave.position(paused_at);
        wave.start_ns = now_ns;
    }
    pause_ns_.reset();
}

void Control::zero(bool manual) noexcept {
    for (std::size_t i = 0; i < ao_.size(); ++i) {
        zero_channel(i);
        if (manual) ao_[i].manual_zero = interlock_changed_ = true;
        ao_[i].web_generation = 0;
        ao_[i].pending_web_grant = false;
    }
    revoke_cards();
    pause_ns_.reset();
}

bool Control::apply_channel_policy(std::size_t index, FaultSource source) noexcept {
    auto& channel = ao_[index];
    const auto& rule = channel.policy[static_cast<std::size_t>(source)];
    if (rule.kind == PolicyKind::continue_wave) return false;
    channel.web_generation = 0;
    channel.pending_web_grant = false;
    if (rule.kind == PolicyKind::zero || channel.protected_zero || channel.manual_zero) {
        zero_channel(index);
        return true;
    }
    channel.wave.kind = WaveKind::off;
    channel.pending_wave = false;
    channel.protected_target = true;
    if (rule.kind == PolicyKind::hold) set_target(index, confirmed_[index], confirmed_drives_[index]);
    else set_target(index, rule.target, rule.drive);
    return true;
}

void Control::apply_web_policy(bool report) noexcept {
    for (std::size_t i = 0; i < ao_.size(); ++i) {
        if (!ao_[i].web_generation) continue;
        const bool replaced = apply_channel_policy(i, FaultSource::web);
        if (report && replaced) {
            web_policy_replaced_[i] = true;
            web_policy_applied_ = true;
        }
    }
}

void Control::apply_policy(FaultSource source, std::string_view card_id) noexcept {
    if (source == FaultSource::bus) {
        for (std::size_t i = 0; i < ao_.size(); ++i) apply_channel_policy(i, source);
        revoke_cards();
        pause_ns_.reset();
    } else if (source == FaultSource::web) {
        apply_web_policy(false);
    } else {
        for (auto& card : cards_) {
            if (card.active && card.armed && (card_id.empty() || card.layout->id == card_id)) {
                for (const auto index : card.layout->outputs) apply_channel_policy(index, source);
                card.armed = card.claimed = card.pending_arm = card.pending_claim = false;
                if (pending_card_ && &card == &cards_[*pending_card_]) pending_card_.reset();
            }
        }
    }
}

bool Control::stale_owner(std::uint64_t generation) const noexcept {
    return (bridge_generation_ && bridge_generation_ != generation)
        || std::any_of(ao_.begin(), ao_.end(), [generation](const Channel& c) {
            return c.web_generation && c.web_generation != generation;
        });
}

void Control::decode_ai(const std::vector<AnalogSample>& samples) noexcept {
    const auto count = std::min(ai_volts_.size(), samples.size());
    for (std::size_t i = 0; i < count; ++i) {
        ai_volts_[i] = samples[i].valid ? ai_profiles_[i].physical(voltage_from_raw(samples[i].raw))
                                      : std::numeric_limits<double>::quiet_NaN();
    }
    std::fill(ai_volts_.begin() + count, ai_volts_.end(), std::numeric_limits<double>::quiet_NaN());
}

void Control::decode_ai(const std::vector<double>& raw_volts) noexcept {
    const auto count = std::min(ai_volts_.size(), raw_volts.size());
    for (std::size_t i = 0; i < count; ++i) {
        ai_volts_[i] = std::isfinite(raw_volts[i]) ? ai_profiles_[i].physical(raw_volts[i])
                                                 : std::numeric_limits<double>::quiet_NaN();
    }
    std::fill(ai_volts_.begin() + count, ai_volts_.end(), std::numeric_limits<double>::quiet_NaN());
}

ControlSnapshot Control::capture() const {
    ControlSnapshot view;
    view.tcp = bridge_generation_ != 0;
    view.targets = targets_;
    view.confirmed = confirmed_;
    for (const auto& card : cards_) {
        if (card.active) view.cards.push_back({card.layout,card.armed && !card.pending_arm,card.claimed && !card.pending_claim});
    }
    for (std::size_t i = 0; i < ao_.size(); ++i) {
        const auto& channel = ao_[i];
        if (channel.web_generation && !channel.pending_web_grant) view.web_channels.push_back(i);
        if (channel.manual_zero) view.manual_zero_channels.push_back(channel.id);
        const auto& wave = channel.wave;
        if (wave.kind == WaveKind::off) continue;
        const char* shape = "table";
        if (wave.kind == WaveKind::sine) shape = "sine";
        if (wave.kind == WaveKind::triangle) shape = "triangle";
        if (wave.kind == WaveKind::square) shape = "square";
        view.waves.push_back({i,shape,wave.frequency(),wave.kind == WaveKind::table ? std::nullopt : std::optional<double>{wave.peak}});
    }
    return view;
}

json ControlSnapshot::render() const {
    std::vector<std::string> owners(targets.size(),"locked");
    bool armed = !web_channels.empty();
    for (auto i : web_channels) owners[i] = "web";
    auto card_map = json::object();
    for (const auto& card : cards) {
        const auto& layout = *card.layout;
        card_map[layout.id] = {{"outputs",layout.outputs},{"armed",card.armed},{"token",card.claimed}};
        if (card.armed) {
            for (auto i : layout.outputs) owners[i] = layout.id;
            armed |= !layout.outputs.empty();
        }
    }
    auto active = json::array(), tasks = json::object();
    for (const auto& wave : waves) {
        active.push_back(wave.channel);
        tasks[std::to_string(wave.channel)] = {{"shape",wave.shape},{"frequency",wave.frequency},
                                              {"peak",wave.peak ? json(*wave.peak) : json(nullptr)}};
    }
    return {{"armed",armed},{"control_mode",tcp ? "TCP" : "WEB"},{"output_owners",std::move(owners)},
            {"web_channels",web_channels},{"manual_zero_channels",manual_zero_channels},
            {"bridge_cards",std::move(card_map)},{"targets",targets},{"ao",confirmed},
            {"wave",std::move(active)},{"wave_tasks",std::move(tasks)}};
}

json Control::snapshot() const { return capture().render(); }

} // namespace viewer
