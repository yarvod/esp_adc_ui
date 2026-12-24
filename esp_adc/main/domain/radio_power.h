#pragma once
#include <cstdint>

namespace daq {
// Weak USB power collapses during Wi-Fi transmit bursts and the brownout detector
// restarts the ESP32. Every such restart lowers the transmit power; if the board still
// cannot run its radio, Wi-Fi stays off and the device remains usable over USB.
// The structure lives in RTC memory: it survives restarts, not a power cycle, so fixing
// the power supply and replugging the board returns it to normal power.
struct RadioPower {
    uint32_t magic, level, rapid, brownouts, check;
};
constexpr uint32_t RADIO_POWER_MAGIC = 0x52505731;
constexpr uint32_t RADIO_POWER_LEVELS = 4;
constexpr uint32_t RADIO_RAPID_LIMIT = 6;      // Consecutive brownouts before Wi-Fi is left off.
constexpr uint32_t RADIO_STABLE_MS = 60000;    // A longer run is not part of a restart loop.

inline uint32_t radio_power_check(const RadioPower &p) {
    return ~(p.magic ^ (p.level * 0x9e3779b1U) ^ (p.rapid * 0x85ebca6bU) ^ (p.brownouts * 0xc2b2ae35U));
}
inline bool radio_power_valid(const RadioPower &p) {
    return p.magic == RADIO_POWER_MAGIC && p.level < RADIO_POWER_LEVELS && p.check == radio_power_check(p);
}
inline void radio_power_boot(RadioPower &p, bool brownout) {
    if (!radio_power_valid(p)) p = {RADIO_POWER_MAGIC, 0, 0, 0, 0};
    if (brownout) {
        if (p.level + 1 < RADIO_POWER_LEVELS) ++p.level;
        ++p.rapid;
        ++p.brownouts;
    } else {
        p.rapid = 0;
    }
    p.check = radio_power_check(p);
}
inline void radio_power_stable(RadioPower &p) {
    p.rapid = 0;
    p.check = radio_power_check(p);
}
inline bool radio_allowed(const RadioPower &p) { return p.rapid < RADIO_RAPID_LIMIT; }
// Units of 0.25 dBm, values from the esp_wifi_set_max_tx_power mapping table: 13, 11, 8.5 and 5 dBm.
inline int8_t radio_tx_power(const RadioPower &p) {
    constexpr int8_t levels[RADIO_POWER_LEVELS] = {52, 44, 34, 20};
    return levels[p.level < RADIO_POWER_LEVELS ? p.level : RADIO_POWER_LEVELS - 1];
}
}
