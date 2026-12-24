#pragma once
#include "domain/ports.h"
#include "platform/mutex.h"

namespace hardware {
class Network : public daq::NetworkPort {
public:
    void load(); // Settings and radio state; required before any transport can ask for them.
    // Returns once Wi-Fi is starting; the router is joined in the background.
    daq::Result initialize();
    std::string ip() const override;
    daq::WifiSettings settings() const override;
    daq::NetworkInfo info() const override;
    daq::Result configure(const daq::WifiSettings &settings) override;
private:
    mutable platform::Mutex mutex_;
    daq::WifiSettings settings_;
    bool restarting_ = false;
    bool radio_off_ = false;
};
daq::SystemInfo system_info();
}
