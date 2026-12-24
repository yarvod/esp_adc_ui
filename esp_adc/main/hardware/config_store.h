#pragma once
#include "domain/ports.h"

namespace hardware {
daq::Result initialize_nvs();
class ConfigStore : public daq::ConfigStorePort {
public:
    daq::Result load(daq::AcquisitionConfig &config) override;
    daq::Result save(const daq::AcquisitionConfig &config) override;
    std::string active_recording() override;
    void set_active_recording(const std::string &filename) override;
};
}
