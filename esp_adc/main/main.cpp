#include "application/daq_service.h"
#include "hardware/adc.h"
#include "hardware/clock.h"
#include "hardware/network.h"
#include "hardware/storage.h"
#include "hardware/config_store.h"
#include "transport/api.h"
#include "transport/http_api.h"
#include "transport/serial_api.h"
#include "esp_log.h"
#include "freertos/task.h"

#ifdef DAQ_HTTP_SMOKE_TEST
void start_http_smoke_test(const char *host);
#endif

static bool report(const daq::Result &result) {
    if (!result.ok()) ESP_LOGW("main", "%s", result.message.c_str());
    return result.ok();
}

extern "C" void app_main() {
    // Composition root: hardware adapters -> application service -> API -> USB and HTTP transports.
    static hardware::Network network;
    static hardware::Adc adc;
    static hardware::Clock clock;
    static hardware::Storage storage;
    static hardware::ConfigStore config_store;
    static application::DaqService service(adc, clock, storage, network, &config_store);
    static transport::Api api(service, hardware::system_info);
    static transport::HttpApi http(api);

    report(hardware::initialize_nvs());
    const auto configured = service.initialize_config();
    if (configured.error != daq::Error::NotFound) report(configured);
    network.load();
    // USB first: it must stay available when the card, the sensors or Wi-Fi do not start.
    report(transport::start_serial_api(api));
    clock.initialize();
    adc.initialize();
    const bool interrupted = !config_store.active_recording().empty();
    bool mounted = report(storage.mount());
    // A card can need a moment after a voltage drop, and an interrupted recording depends on it.
    for (int attempt = 0; interrupted && !mounted && attempt < 3; ++attempt) {
        vTaskDelay(pdMS_TO_TICKS(300));
        mounted = report(storage.mount());
    }
    if (interrupted && report(service.resume_recording()))
        ESP_LOGW("main", "Continuing the interrupted recording %s", service.recording().filename.c_str());
    const auto config = service.config();
    ESP_LOGI("main", "Config: sample=%lu ms average=%lu EMA=%.2f record_every=%lu flush=%lu/%lu ms RTC=%lu ms gain=%ld",
             static_cast<unsigned long>(config.sample_interval_ms), static_cast<unsigned long>(config.average_samples),
             config.ema_alpha, static_cast<unsigned long>(config.record_every), static_cast<unsigned long>(config.flush_samples),
             static_cast<unsigned long>(config.flush_interval_ms), static_cast<unsigned long>(config.rtc_poll_interval_ms),
             static_cast<long>(config.gain));
    application::start_sampling(service);
    // The radio is the largest load: start it last, after the card has finished its own start-up.
    report(network.initialize());
    report(http.start(board::HTTP_PORT));
#ifdef DAQ_HTTP_SMOKE_TEST
    start_http_smoke_test("127.0.0.1");
#endif
}
