#pragma once
#include <cstdint>
#include <cstring>
#include <string>

namespace protocol {
constexpr char API_PREFIX[] = "/api/v1";
constexpr int API_VERSION = 1;
enum class Route { Status, Config, Ip, Adc, Gain, Rtc, Wifi, Recording, Start, Stop, Files, File, Mount, Unmount, Unknown };
inline Route route(const std::string &path) {
    if (path == "/" || path == "/api/v1/status") return Route::Status;
    if (path == "/api/v1/config") return Route::Config;
    if (path == "/api/v1/ip") return Route::Ip;
    if (path == "/api/v1/adc") return Route::Adc;
    if (path == "/api/v1/adc/gain") return Route::Gain;
    if (path == "/api/v1/rtc") return Route::Rtc;
    if (path == "/api/v1/wifi") return Route::Wifi;
    if (path == "/api/v1/recording") return Route::Recording;
    if (path == "/api/v1/recording/start") return Route::Start;
    if (path == "/api/v1/recording/stop") return Route::Stop;
    if (path == "/api/v1/files") return Route::Files;
    if (path.compare(0, 14, "/api/v1/files/") == 0 && path.size() > 14) return Route::File;
    if (path == "/api/v1/sd/mount") return Route::Mount;
    if (path == "/api/v1/sd/unmount") return Route::Unmount;
    return Route::Unknown;
}
// Reads a non-negative integer from "path?key=1&other=2". False means a malformed value.
inline bool query_number(const std::string &target, const char *key, uint64_t fallback, uint64_t &value) {
    value = fallback;
    size_t position = target.find('?');
    while (position != std::string::npos) {
        const size_t start = position + 1, end = target.find('&', start);
        const std::string item = target.substr(start, end == std::string::npos ? end : end - start);
        position = end;
        if (item.compare(0, strlen(key), key) != 0 || item[strlen(key)] != '=') continue;
        const std::string digits = item.substr(strlen(key) + 1);
        if (digits.empty() || digits.size() > 15 || digits.find_first_not_of("0123456789") != std::string::npos) return false;
        value = 0;
        for (char digit : digits) value = value * 10 + (digit - '0');
        return true;
    }
    return true;
}
inline const char *allowed(Route route) {
    switch (route) {
        case Route::Config: case Route::Gain: case Route::Rtc: case Route::Wifi: return "GET, PUT, OPTIONS";
        case Route::Start: case Route::Stop: case Route::Mount: case Route::Unmount: return "POST, OPTIONS";
        case Route::File: return "GET, DELETE, OPTIONS";
        case Route::Unknown: return "OPTIONS";
        default: return "GET, OPTIONS";
    }
}
}
