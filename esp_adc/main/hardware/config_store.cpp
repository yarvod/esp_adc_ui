#include "hardware/config_store.h"
#include "nvs.h"
#include "nvs_flash.h"
#include "esp_log.h"
#include <type_traits>

namespace hardware {
namespace {
// Single versioned NVS value: no partially updated collection of keys.
struct StoredConfig { uint32_t version; daq::AcquisitionConfig config; };
static_assert(std::is_trivially_copyable<StoredConfig>::value, "NVS config must be plain data");
constexpr uint32_t VERSION = 1;
}
daq::Result initialize_nvs() {
    esp_err_t err = nvs_flash_init();
    if (err == ESP_ERR_NVS_NO_FREE_PAGES || err == ESP_ERR_NVS_NEW_VERSION_FOUND) {
        err = nvs_flash_erase();
        if (err == ESP_OK) err = nvs_flash_init();
    }
    return err == ESP_OK ? daq::Result{} : daq::failure(daq::Error::Io, std::string("NVS unavailable: ") + esp_err_to_name(err));
}
std::string ConfigStore::active_recording() {
    nvs_handle_t handle;
    if (nvs_open("recording", NVS_READONLY, &handle) != ESP_OK) return {};
    char name[33] = "";
    size_t size = sizeof(name);
    const auto err = nvs_get_str(handle, "active", name, &size);
    nvs_close(handle);
    return err == ESP_OK && daq::valid_filename(name) ? name : "";
}
void ConfigStore::set_active_recording(const std::string &filename) {
    nvs_handle_t handle;
    auto err = nvs_open("recording", NVS_READWRITE, &handle);
    if (err == ESP_OK) {
        err = nvs_set_str(handle, "active", filename.c_str());
        if (err == ESP_OK) err = nvs_commit(handle);
        nvs_close(handle);
    }
    // Recording itself does not depend on this marker, only its continuation after a reset.
    if (err != ESP_OK) ESP_LOGW("config", "Cannot store the active recording name: %s", esp_err_to_name(err));
}
daq::Result ConfigStore::load(daq::AcquisitionConfig &config) {
    nvs_handle_t handle;
    auto err = nvs_open("acquisition", NVS_READONLY, &handle);
    if (err == ESP_ERR_NVS_NOT_FOUND) return daq::failure(daq::Error::NotFound, "No saved acquisition config");
    if (err != ESP_OK) return daq::failure(daq::Error::Io, "Cannot open acquisition config");
    StoredConfig stored{};
    size_t size = sizeof(stored);
    err = nvs_get_blob(handle, "config", &stored, &size);
    nvs_close(handle);
    if (err == ESP_ERR_NVS_NOT_FOUND) return daq::failure(daq::Error::NotFound, "No saved acquisition config");
    if (err != ESP_OK || size != sizeof(stored) || stored.version != VERSION || !daq::validate_config(stored.config).ok())
        return daq::failure(daq::Error::Io, "Invalid saved acquisition config; using defaults");
    config = stored.config;
    return {};
}
daq::Result ConfigStore::save(const daq::AcquisitionConfig &config) {
    const auto valid = daq::validate_config(config);
    if (!valid.ok()) return valid;
    nvs_handle_t handle;
    auto err = nvs_open("acquisition", NVS_READWRITE, &handle);
    if (err != ESP_OK) return daq::failure(daq::Error::Io, "Cannot open acquisition config");
    const StoredConfig stored{VERSION, config};
    err = nvs_set_blob(handle, "config", &stored, sizeof(stored));
    if (err == ESP_OK) err = nvs_commit(handle);
    nvs_close(handle);
    return err == ESP_OK ? daq::Result{} : daq::failure(daq::Error::Io, "Cannot save acquisition config to NVS");
}
}
