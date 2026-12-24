#include "transport/api.h"
#include "transport/http_protocol.h"
#include "ds1302.h"
#include "cJSON.h"
#include <cmath>

namespace transport {
using Json = std::unique_ptr<cJSON, decltype(&cJSON_Delete)>;
static Json object() { return Json(cJSON_CreateObject(), cJSON_Delete); }
static std::string print(const cJSON *json) {
    std::unique_ptr<char, decltype(&cJSON_free)> text(cJSON_PrintUnformatted(json), cJSON_free);
    return text ? text.get() : "";
}
Response error_response(int status, const char *code, const std::string &message) {
    auto body = object();
    auto *detail = cJSON_AddObjectToObject(body.get(), "error");
    cJSON_AddStringToObject(detail, "code", code);
    cJSON_AddStringToObject(detail, "message", message.c_str());
    Response response;
    response.status = status;
    response.body = print(body.get());
    return response;
}
static Response failed(const daq::Result &result) {
    switch (result.error) {
        case daq::Error::InvalidArgument: return error_response(400, "invalid_argument", result.message);
        case daq::Error::NotReady: return error_response(503, "not_ready", result.message);
        case daq::Error::Conflict: return error_response(409, "conflict", result.message);
        case daq::Error::NotFound: return error_response(404, "not_found", result.message);
        default: return error_response(500, "io_error", result.message);
    }
}
static cJSON *recording_json(const daq::RecordingStatus &status) {
    auto *result = cJSON_CreateObject();
    cJSON_AddBoolToObject(result, "recording", status.active);
    cJSON_AddStringToObject(result, "filename", status.filename.c_str());
    cJSON_AddStringToObject(result, "error", status.error.c_str());
    cJSON_AddNumberToObject(result, "written", static_cast<double>(status.written));
    cJSON_AddNumberToObject(result, "dropped", static_cast<double>(status.dropped));
    return result;
}
static bool string_field(const cJSON *body, const char *key, std::string &value, bool optional = false) {
    auto *item = cJSON_GetObjectItemCaseSensitive(body, key);
    if (!item && optional) { value.clear(); return true; }
    if (!cJSON_IsString(item)) return false;
    value = item->valuestring;
    return true;
}
static cJSON *config_json(const daq::AcquisitionConfig &config) {
    auto *body = cJSON_CreateObject();
    cJSON_AddNumberToObject(body, "sample_interval_ms", config.sample_interval_ms);
    cJSON_AddNumberToObject(body, "average_samples", config.average_samples);
    cJSON_AddNumberToObject(body, "ema_alpha", config.ema_alpha);
    cJSON_AddNumberToObject(body, "record_every", config.record_every);
    cJSON_AddNumberToObject(body, "flush_samples", config.flush_samples);
    cJSON_AddNumberToObject(body, "flush_interval_ms", config.flush_interval_ms);
    cJSON_AddNumberToObject(body, "rtc_poll_interval_ms", config.rtc_poll_interval_ms);
    cJSON_AddNumberToObject(body, "gain", config.gain);
    return body;
}
static daq::Result parse_config(const cJSON *body, daq::AcquisitionConfig &config) {
    const char *keys[] = {"sample_interval_ms", "average_samples", "ema_alpha", "record_every",
                          "flush_samples", "flush_interval_ms", "rtc_poll_interval_ms", "gain"};
    if (cJSON_GetArraySize(body) != 8)
        return daq::failure(daq::Error::InvalidArgument, "Supply all 8 config fields; read GET /api/v1/config first");
    double values[8];
    for (int i = 0; i < 8; ++i) {
        const auto *item = cJSON_GetObjectItemCaseSensitive(body, keys[i]);
        if (!cJSON_IsNumber(item) || !std::isfinite(item->valuedouble) || item->valuedouble < 0 ||
            item->valuedouble > 60000 || (i != 2 && item->valuedouble != std::floor(item->valuedouble)))
            return daq::failure(daq::Error::InvalidArgument, std::string("Invalid config field: ") + keys[i]);
        values[i] = item->valuedouble;
    }
    config = {static_cast<uint32_t>(values[0]), static_cast<uint32_t>(values[1]), static_cast<float>(values[2]),
              static_cast<uint32_t>(values[3]), static_cast<uint32_t>(values[4]), static_cast<uint32_t>(values[5]),
              static_cast<uint32_t>(values[6]), static_cast<int32_t>(values[7])};
    return daq::validate_config(config);
}


Response Api::handle(Method method, const std::string &target, const std::string &body) {
    const std::string path = target.substr(0, target.find('?'));
    const auto route = protocol::route(path);
    if (route == protocol::Route::Unknown) return error_response(404, "not_found", "Unknown API endpoint");
    if (method == Method::Options) {
        Response response;
        response.status = 204;
        return response;
    }
    const bool put = method == Method::Put;
    const bool post = method == Method::Post;
    const bool remove = method == Method::Delete;
    using R = protocol::Route;
    const bool permitted =
        (method == Method::Get && route != R::Start && route != R::Stop && route != R::Mount && route != R::Unmount) ||
        (put && (route == R::Config || route == R::Gain || route == R::Rtc || route == R::Wifi)) ||
        (post && (route == R::Start || route == R::Stop || route == R::Mount || route == R::Unmount)) ||
        (remove && route == R::File);
    if (!permitted) {
        auto response = error_response(405, "method_not_allowed", "Method not allowed for this endpoint");
        response.allow = protocol::allowed(route);
        return response;
    }
    Json payload(nullptr, cJSON_Delete);
    if (put || post) {
        const std::string text = body.empty() ? "{}" : body;
        if (text.find('\0') == std::string::npos)
            payload.reset(cJSON_ParseWithLengthOpts(text.c_str(), text.size() + 1, nullptr, true));
        if (!cJSON_IsObject(payload.get())) return error_response(400, "invalid_json", "Body must be a JSON object");
    }
    auto response = object();
    switch (route) {
        case R::Status: {
            auto status = service_.status();
            cJSON_AddStringToObject(response.get(), "device", "esp_adc");
            cJSON_AddNumberToObject(response.get(), "api_version", protocol::API_VERSION);
            cJSON_AddStringToObject(response.get(), "ip", status.ip.c_str());
            cJSON_AddBoolToObject(response.get(), "adc_ready", status.adc_ready);
            cJSON_AddBoolToObject(response.get(), "rtc_ready", status.rtc_ready);
            cJSON_AddBoolToObject(response.get(), "sd_mounted", status.sd_mounted);
            cJSON_AddNumberToObject(response.get(), "gain", status.gain);
            const auto config = service_.config();
            cJSON_AddNumberToObject(response.get(), "sample_hz", 1000.0 / config.sample_interval_ms);
            cJSON_AddNumberToObject(response.get(), "output_hz", 1000.0 / config.sample_interval_ms / config.average_samples);
            cJSON_AddItemToObject(response.get(), "recording", recording_json(status.recording));
            const auto system = system_();
            cJSON_AddNumberToObject(response.get(), "uptime_ms", static_cast<double>(system.uptime_ms));
            cJSON_AddStringToObject(response.get(), "reset_reason", system.reset_reason.c_str());
            cJSON_AddNumberToObject(response.get(), "brownouts", system.brownouts);
            cJSON_AddNumberToObject(response.get(), "free_heap", system.free_heap);
            cJSON_AddNumberToObject(response.get(), "min_free_heap", system.min_free_heap);
            break;
        }
        case R::Config: {
            if (put) {
                daq::AcquisitionConfig config;
                auto result = parse_config(payload.get(), config);
                if (result.ok()) result = service_.configure(config);
                if (!result.ok()) return failed(result);
            }
            response.reset(config_json(service_.config()));
            break;
        }
        case R::Ip:
            cJSON_AddStringToObject(response.get(), "ip", service_.status().ip.c_str());
            break;
        case R::Adc: {
            daq::Sample sample;
            if (const auto result = service_.latest(sample); !result.ok()) return failed(result);
            cJSON_AddNumberToObject(response.get(), "timestamp_ms", sample.timestamp_ms);
            cJSON_AddNumberToObject(response.get(), "sequence", sample.sequence);
            for (int i = 0; i < 3; ++i) {
                char key[16];
                snprintf(key, sizeof(key), "adc%d_mv", i);
                cJSON_AddNumberToObject(response.get(), key, sample.millivolts[i]);
            }
            break;
        }
        case R::Gain:
            if (put) {
                auto *value = cJSON_GetObjectItemCaseSensitive(payload.get(), "gain");
                if (!cJSON_IsNumber(value) || value->valuedouble < 0 || value->valuedouble > 5 ||
                    value->valuedouble != std::floor(value->valuedouble)) {
                    return error_response(400, "invalid_argument", "gain must be an integer 0..5");
                }
                if (const auto result = service_.set_gain(static_cast<int>(value->valuedouble)); !result.ok()) return failed(result);
            }
            cJSON_AddNumberToObject(response.get(), "gain", service_.gain());
            break;
        case R::Rtc: {
            if (put) {
                std::string utc;
                if (!string_field(payload.get(), "utc", utc)) {
                    return error_response(400, "invalid_argument", "utc must be a string");
                }
                if (const auto result = service_.set_time(utc); !result.ok()) return failed(result);
            }
            const uint64_t now = service_.timestamp_ms();
            if (!now) return failed(daq::failure(daq::Error::NotReady, "RTC unavailable or not set"));
            auto c = rtc::calendar(now / 1000);
            char utc[80];
            snprintf(utc, sizeof(utc), "%04d-%02d-%02dT%02d:%02d:%02dZ", c.year, c.month, c.day, c.hour, c.minute, c.second);
            cJSON_AddStringToObject(response.get(), "utc", utc);
            cJSON_AddNumberToObject(response.get(), "timestamp_ms", now);
            break;
        }
        case R::Wifi: {
            if (put) {
                daq::WifiSettings settings;
                if (!string_field(payload.get(), "mode", settings.mode) || !string_field(payload.get(), "ssid", settings.ssid) ||
                    !string_field(payload.get(), "password", settings.password)) {
                    return error_response(400, "invalid_argument", "mode, ssid and password must be strings");
                }
                if (const auto result = service_.configure_wifi(settings); !result.ok()) return failed(result);
                cJSON_AddStringToObject(response.get(), "message", "Wi-Fi settings saved; restarting in 1 second");
            } else {
                auto settings = service_.wifi();
                cJSON_AddStringToObject(response.get(), "mode", settings.mode.c_str());
                cJSON_AddStringToObject(response.get(), "ssid", settings.ssid.c_str());
                cJSON_AddStringToObject(response.get(), "ip", service_.status().ip.c_str());
                const auto network = service_.network_info();
                cJSON_AddBoolToObject(response.get(), "radio_off", network.radio_off);
                cJSON_AddNumberToObject(response.get(), "tx_power_dbm", network.tx_power_dbm);
                auto *station = cJSON_AddObjectToObject(response.get(), "station");
                cJSON_AddBoolToObject(station, "enabled", network.sta_enabled);
                cJSON_AddBoolToObject(station, "connected", network.sta_connected);
                cJSON_AddStringToObject(station, "ip", network.sta_ip.c_str());
                cJSON_AddStringToObject(station, "mac", network.sta_mac.c_str());
                cJSON_AddNumberToObject(station, "rssi", network.rssi);
                cJSON_AddNumberToObject(station, "disconnects", network.disconnects);
                cJSON_AddNumberToObject(station, "last_disconnect_reason", network.last_disconnect_reason);
                auto *ap = cJSON_AddObjectToObject(response.get(), "access_point");
                cJSON_AddBoolToObject(ap, "enabled", network.ap_enabled);
                cJSON_AddStringToObject(ap, "ip", network.ap_ip.c_str());
                cJSON_AddStringToObject(ap, "mac", network.ap_mac.c_str());
                cJSON_AddStringToObject(ap, "ssid", network.ap_ssid.c_str());
            }
            break;
        }
        case R::Start: {
            std::string filename;
            if (!string_field(payload.get(), "filename", filename, true)) {
                return error_response(400, "invalid_argument", "filename must be a string");
            }
            if (const auto result = service_.start_recording(filename); !result.ok()) return failed(result);
            response.reset(recording_json(service_.recording()));
            cJSON_AddStringToObject(response.get(), "message", "Recording started");
            break;
        }
        case R::Stop:
            if (const auto result = service_.stop_recording(); !result.ok()) return failed(result);
            response.reset(recording_json(service_.recording()));
            cJSON_AddStringToObject(response.get(), "message", "Recording stopped");
            break;
        case R::Recording:
            response.reset(recording_json(service_.recording()));
            break;
        case R::Mount: case R::Unmount:
            if (const auto result = route == R::Mount ? service_.mount_sd() : service_.unmount_sd(); !result.ok())
                return failed(result);
            cJSON_AddStringToObject(response.get(), "message", route == R::Mount ? "SD card mounted" : "SD card unmounted; safe to remove");
            break;
        case R::Files: {
            std::vector<daq::FileInfo> files;
            if (const auto result = service_.files(files); !result.ok()) return failed(result);
            // Written directly: a JSON tree of a card with many files takes several times more memory.
            // The storage lists only valid_filename() names, which need no escaping.
            Response list;
            size_t size = 16;
            for (const auto &file : files) size += file.name.size() + 48;
            list.body.reserve(size);
            list.body = "{\"files\":[";
            for (const auto &file : files) {
                if (list.body.back() != '[') list.body += ',';
                list.body += "{\"name\":\"" + file.name + "\",\"size\":" + std::to_string(file.size) + '}';
            }
            list.body += "]}";
            return list;
        }
        case R::File: {
            const std::string filename = path.substr(14);
            if (remove) {
                if (const auto result = service_.delete_file(filename); !result.ok()) return failed(result);
                cJSON_AddStringToObject(response.get(), "message", "File deleted");
                break;
            }
            Response download;
            if (!protocol::query_number(target, "offset", 0, download.offset))
                return error_response(400, "invalid_argument", "offset must be a non-negative integer");
            if (const auto result = service_.download(filename, download.offset, download.file); !result.ok()) return failed(result);
            download.filename = filename;
            return download;
        }
        case R::Unknown: break;
    }
    Response result;
    result.body = print(response.get());
    if (result.body.empty()) return error_response(503, "busy", "Not enough memory for the response; retry later");
    return result;
}
}
