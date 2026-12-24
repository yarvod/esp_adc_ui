#include "hardware/network.h"
#include "board_config.h"
#include "domain/radio_power.h"
#include "domain/wifi_policy.h"
#include "esp_attr.h"
#include "esp_event.h"
#include "esp_heap_caps.h"
#include "esp_log.h"
#include "esp_mac.h"
#include "esp_netif.h"
#include "esp_system.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "nvs.h"
#include <atomic>
#include <cstring>
#if __has_include("wifi_config.local.h")
#include "wifi_config.local.h"
#define DAQ_LOCAL_WIFI_CONFIG 1
#endif

namespace hardware {
using WifiSettings = daq::WifiSettings;
using Policy = daq::WifiPolicy;
static const char *TAG = "network";
static RTC_NOINIT_ATTR daq::RadioPower radio_power;
static esp_netif_t *ap_netif = nullptr;
static esp_netif_t *sta_netif = nullptr;

enum class Signal : uint8_t { Started, Associated, Disconnected, GotIp, LostIp };
static QueueHandle_t signals = nullptr;
static std::atomic<bool> sta_online{false}, ap_active{false}, restarting{false};
static std::atomic<uint32_t> disconnects{0};
static std::atomic<int> last_reason{0};

static uint32_t now_ms() { return static_cast<uint32_t>(esp_timer_get_time() / 1000); }
// Wi-Fi problems must not reboot the device: measurements, SD recording and USB keep working.
static bool succeeded(esp_err_t err, const char *action) {
    if (err != ESP_OK) ESP_LOGE(TAG, "%s: %s", action, esp_err_to_name(err));
    return err == ESP_OK;
}
#define TRY_WIFI(call) do { if (!succeeded((call), #call)) return false; } while (0)
static std::string ip_to_string(const esp_netif_ip_info_t &ip) {
    char text[16];
    snprintf(text, sizeof(text), IPSTR, IP2STR(&ip.ip));
    return text;
}
static std::string preference(nvs_handle_t handle, const char *key, const std::string &fallback) {
    size_t size = 0;
    if (nvs_get_str(handle, key, nullptr, &size) != ESP_OK || !size) return fallback;
    std::string result(size, '\0');
    if (nvs_get_str(handle, key, &result[0], &size) != ESP_OK) return fallback;
    result.resize(strlen(result.c_str()));
    return result;
}
static esp_err_t save_settings(nvs_handle_t handle, const WifiSettings &settings) {
    esp_err_t err = nvs_set_str(handle, "wifi", settings.mode.c_str());
    if (err == ESP_OK) err = nvs_set_str(handle, "ssid", settings.ssid.c_str());
    if (err == ESP_OK) err = nvs_set_str(handle, "pwd", settings.password.c_str());
    return err;
}
#ifdef DAQ_LOCAL_WIFI_CONFIG
static void apply_local_settings(WifiSettings &settings) {
    const WifiSettings configured{"both", local_wifi::SSID, local_wifi::PASSWORD};
    if (!daq::validate_wifi(configured).ok()) {
        ESP_LOGE(TAG, "Invalid local Wi-Fi config; keeping saved settings");
        return;
    }
    nvs_handle_t handle;
    esp_err_t err = nvs_open("wifi-settings", NVS_READWRITE, &handle);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "Cannot open NVS for local Wi-Fi config");
        return;
    }
    uint32_t revision = 0;
    const bool applied = nvs_get_u32(handle, "local-revision", &revision) == ESP_OK && revision == local_wifi::REVISION;
    if (!applied) {
        err = save_settings(handle, configured);
        if (err == ESP_OK) err = nvs_set_u32(handle, "local-revision", local_wifi::REVISION);
        if (err == ESP_OK) err = nvs_commit(handle);
        if (err == ESP_OK) {
            settings = configured;
            ESP_LOGI(TAG, "Applied local Wi-Fi config: AP+STA, router '%s'", settings.ssid.c_str());
        } else ESP_LOGE(TAG, "Cannot save local Wi-Fi config: %s", esp_err_to_name(err));
    }
    nvs_close(handle);
}
#endif
static void wifi_event_handler(void *, esp_event_base_t base, int32_t id, void *data) {
    Signal signal;
    if (base == WIFI_EVENT && id == WIFI_EVENT_STA_START) signal = Signal::Started;
    else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_CONNECTED) signal = Signal::Associated;
    else if (base == WIFI_EVENT && id == WIFI_EVENT_STA_DISCONNECTED) {
        last_reason = static_cast<wifi_event_sta_disconnected_t *>(data)->reason;
        ++disconnects;
        sta_online = false;
        signal = Signal::Disconnected;
    } else if (base == IP_EVENT && id == IP_EVENT_STA_GOT_IP) {
        const auto *event = static_cast<ip_event_got_ip_t *>(data);
        ESP_LOGI(TAG, "Got IP: " IPSTR, IP2STR(&event->ip_info.ip));
        sta_online = true;
        signal = Signal::GotIp;
    } else if (base == IP_EVENT && id == IP_EVENT_STA_LOST_IP) {
        sta_online = false;
        signal = Signal::LostIp;
    } else if (base == WIFI_EVENT && (id == WIFI_EVENT_AP_START || id == WIFI_EVENT_AP_STOP)) {
        ap_active = id == WIFI_EVENT_AP_START;
        return;
    } else return;
    // The supervisor owns every reconnect decision; the event task never blocks.
    if (xQueueSend(signals, &signal, 0) != pdTRUE) ESP_LOGW(TAG, "Wi-Fi event queue full");
}
static bool configure_ap(const std::string &ssid, const std::string &password) {
    wifi_config_t config{};
    memcpy(config.ap.ssid, ssid.data(), ssid.size());
    config.ap.ssid_len = static_cast<uint8_t>(ssid.size());
    if (password.empty()) config.ap.authmode = WIFI_AUTH_OPEN;
    else {
        memcpy(config.ap.password, password.data(), password.size());
        config.ap.authmode = WIFI_AUTH_WPA2_PSK;
    }
    config.ap.max_connection = 4;
    config.ap.channel = 1; // In AP+STA the driver follows the router's channel.
    TRY_WIFI(esp_wifi_set_config(WIFI_IF_AP, &config));
    ESP_LOGI(TAG, "AP SSID: %s", ssid.c_str());
    return true;
}
static bool configure_station(const WifiSettings &settings) {
    wifi_config_t config{};
    memcpy(config.sta.ssid, settings.ssid.data(), settings.ssid.size());
    memcpy(config.sta.password, settings.password.data(), settings.password.size());
    config.sta.threshold.authmode = settings.password.empty() ? WIFI_AUTH_OPEN : WIFI_AUTH_WPA2_PSK;
    config.sta.sae_pwe_h2e = WPA3_SAE_PWE_BOTH;
    config.sta.pmf_cfg = { .capable = true, .required = false };
    // With several access points of one network, join the strongest instead of the first one heard.
    config.sta.scan_method = WIFI_ALL_CHANNEL_SCAN;
    config.sta.sort_method = WIFI_CONNECT_AP_BY_SIGNAL;
    TRY_WIFI(esp_wifi_set_config(WIFI_IF_STA, &config));
    return true;
}
static bool start_wifi(const WifiSettings &settings) {
    const bool use_sta = daq::wifi_station_enabled(settings.mode);
    const bool use_ap = daq::wifi_ap_enabled(settings.mode);
    wifi_init_config_t init = WIFI_INIT_CONFIG_DEFAULT();
    TRY_WIFI(esp_wifi_init(&init));
    TRY_WIFI(esp_wifi_set_storage(WIFI_STORAGE_RAM));
    // The AP interface is also created for a router-only setup, where it may become the fallback.
    ap_netif = esp_netif_create_default_wifi_ap();
    if (use_sta) {
        sta_netif = esp_netif_create_default_wifi_sta();
        succeeded(esp_netif_set_hostname(sta_netif, board::WIFI_HOSTNAME), "set hostname");
    }
    TRY_WIFI(esp_wifi_set_mode(use_sta && use_ap ? WIFI_MODE_APSTA : use_sta ? WIFI_MODE_STA : WIFI_MODE_AP));
    if (use_sta && !configure_station(settings)) return false;
    if (use_ap && !configure_ap(settings.mode == "both" ? board::WIFI_AP_SSID : settings.ssid,
                                settings.mode == "both" ? board::WIFI_AP_PASSWORD : settings.password)) return false;
    // 20 MHz: longer range and fewer retransmissions in a crowded band; bandwidth is not needed here.
    // Set it before the start: changing it later restarts the interfaces.
    if (use_sta) succeeded(esp_wifi_set_bandwidth(WIFI_IF_STA, WIFI_BW_HT20), "set STA bandwidth");
    if (use_ap) succeeded(esp_wifi_set_bandwidth(WIFI_IF_AP, WIFI_BW_HT20), "set AP bandwidth");
    TRY_WIFI(esp_wifi_start());
    // Modem sleep adds up to hundreds of milliseconds to every request.
    succeeded(esp_wifi_set_ps(WIFI_PS_NONE), "disable modem sleep");
    succeeded(esp_wifi_set_max_tx_power(daq::radio_tx_power(radio_power)), "limit transmit power");
    return true;
}
static unsigned access_point_clients() {
    static wifi_sta_list_t list; // Used only by the supervisor task.
    return ap_active && esp_wifi_ap_get_sta_list(&list) == ESP_OK ? list.num : 0;
}
static void supervise(void *context) {
    auto &policy = *static_cast<Policy *>(context);
    bool stable = false;
    while (!restarting) {
        Signal signal;
        if (xQueueReceive(signals, &signal, pdMS_TO_TICKS(200)) == pdTRUE) {
            const uint32_t now = now_ms();
            switch (signal) {
                case Signal::Started: policy.started(now); break;
                case Signal::Associated: policy.associated(now); break;
                case Signal::GotIp: policy.online(now); break;
                case Signal::LostIp: policy.address_lost(now); break;
                case Signal::Disconnected:
                    policy.disconnected(now);
                    ESP_LOGW(TAG, "Router disconnected: reason %d, next attempt in %lu ms", last_reason.load(),
                             static_cast<unsigned long>(policy.retry_delay(access_point_clients())));
                    break;
            }
        }
        const uint32_t now = now_ms();
        if (!stable && now >= daq::RADIO_STABLE_MS) {
            stable = true;
            daq::radio_power_stable(radio_power);
        }
        switch (policy.poll(now, access_point_clients())) {
            case Policy::Action::Connect: {
                const esp_err_t result = esp_wifi_connect();
                // ESP_ERR_WIFI_CONN: an attempt is already running; its event or the timeout follows.
                if (result != ESP_ERR_WIFI_CONN && !succeeded(result, "connect to router")) policy.disconnected(now);
                break;
            }
            case Policy::Action::Disconnect:
                ESP_LOGW(TAG, "Router did not answer in time; reconnecting");
                esp_wifi_disconnect();
                break;
            case Policy::Action::StartFallbackAp:
                ESP_LOGW(TAG, "Router unavailable; starting fallback AP '%s', still trying the router", board::WIFI_AP_SSID);
                if (succeeded(esp_wifi_set_mode(WIFI_MODE_APSTA), "start fallback AP")) {
                    configure_ap(board::WIFI_AP_SSID, board::WIFI_AP_PASSWORD);
                    succeeded(esp_wifi_set_bandwidth(WIFI_IF_AP, WIFI_BW_HT20), "set AP bandwidth");
                } else policy.fallback_failed(now);
                break;
            case Policy::Action::StopFallbackAp:
                ESP_LOGI(TAG, "Router connected; stopping fallback AP");
                succeeded(esp_wifi_set_mode(WIFI_MODE_STA), "stop fallback AP");
                break;
            case Policy::Action::None: break;
        }
    }
    vTaskDelete(nullptr);
}
static std::string interface_ip(esp_netif_t *interface) {
    esp_netif_ip_info_t info{};
    if (interface && esp_netif_get_ip_info(interface, &info) == ESP_OK && info.ip.addr)
        return ip_to_string(info);
    return "";
}
static std::string interface_mac(esp_mac_type_t type) {
    uint8_t mac[6];
    if (esp_read_mac(mac, type) != ESP_OK) return "";
    char text[18];
    snprintf(text, sizeof(text), "%02x:%02x:%02x:%02x:%02x:%02x", mac[0], mac[1], mac[2], mac[3], mac[4], mac[5]);
    return text;
}

void Network::load() {
    platform::Lock lock(mutex_);
    settings_ = {"own", board::WIFI_AP_SSID, board::WIFI_AP_PASSWORD};
    nvs_handle_t handle;
    if (nvs_open("wifi-settings", NVS_READONLY, &handle) == ESP_OK) {
        settings_.mode = preference(handle, "wifi", settings_.mode);
        settings_.ssid = preference(handle, "ssid", settings_.ssid);
        settings_.password = preference(handle, "pwd", settings_.password);
        nvs_close(handle);
    }
#ifdef DAQ_LOCAL_WIFI_CONFIG
    apply_local_settings(settings_);
#endif
    if (!daq::validate_wifi(settings_).ok()) settings_ = {"own", board::WIFI_AP_SSID, board::WIFI_AP_PASSWORD};
    daq::radio_power_boot(radio_power, esp_reset_reason() == ESP_RST_BROWNOUT);
    radio_off_ = !daq::radio_allowed(radio_power);
}
daq::Result Network::initialize() {
    const auto failed = [](const char *what) { return daq::failure(daq::Error::Io, what); };
    // The HTTP server needs the TCP/IP stack even if the radio stays off.
    if (!succeeded(esp_netif_init(), "start TCP/IP") ||
        !succeeded(esp_event_loop_create_default(), "start event loop")) return failed("TCP/IP stack unavailable");
    if (radio_power.brownouts)
        ESP_LOGE(TAG, "Supply voltage dropped %lu time(s): use a short USB cable, a 5 V / 1 A supply and a 470 uF capacitor",
                 static_cast<unsigned long>(radio_power.brownouts));
    if (radio_off_)
        return failed("Wi-Fi is off after repeated supply voltage drops; use USB, fix the power supply and replug the board");

    signals = xQueueCreate(16, sizeof(Signal));
    if (!signals) return failed("No memory for Wi-Fi events");
    if (!succeeded(esp_event_handler_register(WIFI_EVENT, ESP_EVENT_ANY_ID, wifi_event_handler, nullptr), "subscribe to Wi-Fi") ||
        !succeeded(esp_event_handler_register(IP_EVENT, ESP_EVENT_ANY_ID, wifi_event_handler, nullptr), "subscribe to IP"))
        return failed("Wi-Fi events unavailable");
    static Policy policy(daq::wifi_station_enabled(settings_.mode), settings_.mode == "other");
    if (!start_wifi(settings_)) return failed("Wi-Fi did not start");
    ESP_LOGI(TAG, "Mode '%s', transmit power up to %.1f dBm", settings_.mode.c_str(), daq::radio_tx_power(radio_power) / 4.0);
    if (xTaskCreatePinnedToCore(supervise, "wifi_supervisor", 4096, &policy, 5, nullptr, 0) != pdPASS)
        return failed("No memory for the Wi-Fi supervisor");
    return {};
}
std::string Network::ip() const {
    std::string address = sta_online ? interface_ip(sta_netif) : "";
    if (address.empty() && ap_active) address = interface_ip(ap_netif);
    return address.empty() ? "0.0.0.0" : address;
}
daq::NetworkInfo Network::info() const {
    daq::NetworkInfo result;
    const auto configured = settings();
    result.radio_off = radio_off_;
    if (!radio_off_) result.tx_power_dbm = daq::radio_tx_power(radio_power) / 4.0f;
    result.disconnects = disconnects;
    result.last_disconnect_reason = last_reason;
    result.sta_enabled = daq::wifi_station_enabled(configured.mode);
    result.ap_enabled = ap_active;
    result.sta_connected = sta_online;
    if (result.sta_enabled) result.sta_mac = interface_mac(ESP_MAC_WIFI_STA);
    if (result.sta_connected) {
        result.sta_ip = interface_ip(sta_netif);
        wifi_ap_record_t router{};
        if (esp_wifi_sta_get_ap_info(&router) == ESP_OK) result.rssi = router.rssi;
    }
    if (result.ap_enabled) {
        result.ap_mac = interface_mac(ESP_MAC_WIFI_SOFTAP);
        result.ap_ip = interface_ip(ap_netif);
        result.ap_ssid = configured.mode == "own" ? configured.ssid : board::WIFI_AP_SSID;
    }
    return result;
}
daq::WifiSettings Network::settings() const {
    platform::Lock lock(mutex_);
    return settings_;
}
static const char *reset_reason() {
    switch (esp_reset_reason()) {
        case ESP_RST_POWERON: return "power_on";
        case ESP_RST_SW: return "software";
        case ESP_RST_PANIC: return "panic";
        case ESP_RST_INT_WDT: case ESP_RST_TASK_WDT: case ESP_RST_WDT: return "watchdog";
        case ESP_RST_BROWNOUT: return "brownout";
        case ESP_RST_EXT: return "external";
        default: return "other";
    }
}
daq::SystemInfo system_info() {
    daq::SystemInfo result;
    result.uptime_ms = static_cast<uint64_t>(esp_timer_get_time() / 1000);
    result.reset_reason = reset_reason();
    result.brownouts = radio_power.brownouts;
    result.free_heap = heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    result.min_free_heap = heap_caps_get_minimum_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT);
    return result;
}
static void restart_task(void *) {
    // esp_restart() stops the radio first. The supervisor would take that for a lost router and reconnect.
    restarting = true;
    vTaskDelay(pdMS_TO_TICKS(1000));
    esp_restart();
}
daq::Result Network::configure(const WifiSettings &settings) {
    const auto valid = daq::validate_wifi(settings);
    if (!valid.ok()) return valid;
    platform::Lock lock(mutex_);
    if (restarting_) return daq::failure(daq::Error::Conflict, "Wi-Fi restart already pending");
    nvs_handle_t handle;
    esp_err_t err = nvs_open("wifi-settings", NVS_READWRITE, &handle);
    if (err == ESP_OK) {
        err = save_settings(handle, settings);
        if (err == ESP_OK) err = nvs_commit(handle);
        nvs_close(handle);
    }
    if (err != ESP_OK) return daq::failure(daq::Error::Io, "Cannot save Wi-Fi settings");
    if (xTaskCreate(restart_task, "wifi_restart", 2048, nullptr, 1, nullptr) != pdPASS)
        return daq::failure(daq::Error::Io, "Settings saved but restart could not be scheduled");
    restarting_ = true;
    return {};
}
}
