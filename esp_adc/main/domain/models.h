#pragma once

#include <array>
#include <algorithm>
#include <cstdint>
#include <string>

namespace daq {
enum class Error { None, InvalidArgument, NotReady, Conflict, NotFound, Io, PartialWrite };
struct Result {
    Error error = Error::None;
    std::string message;
    bool ok() const { return error == Error::None; }
};
inline Result failure(Error error, const std::string &message) { return {error, message}; }
struct Sample {
    uint64_t timestamp_ms = 0;
    uint64_t sequence = 0;
    std::array<float, 3> millivolts{};
};
struct FileInfo {
    std::string name;
    uint64_t size = 0;
};
struct WifiSettings {
    std::string mode, ssid, password;
};
inline bool wifi_station_enabled(const std::string &mode) { return mode == "other" || mode == "both"; }
inline bool wifi_ap_enabled(const std::string &mode) { return mode == "own" || mode == "both"; }
inline Result validate_wifi(const WifiSettings &settings) {
    if ((settings.mode != "own" && settings.mode != "other" && settings.mode != "both") ||
        settings.ssid.empty() || settings.ssid.size() > 32 ||
        (!settings.password.empty() && (settings.password.size() < 8 || settings.password.size() > 63)))
        return failure(Error::InvalidArgument, "Wi-Fi mode must be own/other/both; SSID 1..32 bytes; password empty or 8..63 bytes");
    return {};
}
struct NetworkInfo {
    bool sta_enabled = false, sta_connected = false, ap_enabled = false;
    std::string sta_ip, ap_ip, sta_mac, ap_mac, ap_ssid;
    bool radio_off = false;        // Disabled after repeated brownout resets.
    float tx_power_dbm = 0;
    int rssi = 0, last_disconnect_reason = 0;
    uint32_t disconnects = 0;
};
struct SystemInfo {
    uint64_t uptime_ms = 0;
    std::string reset_reason;
    uint32_t brownouts = 0;        // Since power-on.
    uint32_t free_heap = 0, min_free_heap = 0;
};
struct RecordingStatus {
    bool active = false;
    std::string filename;
    std::string error;             // Also set while a recording is paused or retries the card.
    uint64_t written = 0;          // Points stored on the card since start or resume.
    uint64_t dropped = 0;          // Points lost because the card stayed unavailable.
};
struct Status {
    std::string ip;
    bool adc_ready = false, rtc_ready = false, sd_mounted = false;
    int gain = 1;
    RecordingStatus recording;
};
inline bool valid_filename(const std::string &name) {
    return !name.empty() && name.size() <= 32 && name[0] != '.' &&
           std::all_of(name.begin(), name.end(), [](char c) {
               return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
                      (c >= '0' && c <= '9') || c == '_' || c == '-' || c == '.';
           });
}
}
