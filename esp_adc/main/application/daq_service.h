#pragma once
#include "domain/ports.h"
#include "platform/mutex.h"
#include "board_config.h"
#include <array>
#include <atomic>

namespace application {
class DaqService {
public:
    // A shorter sensor or clock failure only skips points; a longer one is reported as a pause.
    static constexpr uint32_t FAULT_GRACE_MS = 2000;
    static constexpr uint32_t WRITE_RETRY_MS = 2000;

    DaqService(daq::AdcPort &adc, daq::ClockPort &clock, daq::StoragePort &storage, daq::NetworkPort &network,
               daq::ConfigStorePort *config_store = nullptr)
        : adc_(adc), clock_(clock), storage_(storage), network_(network), config_store_(config_store) {}
    daq::Result initialize_config();
    daq::Result resume_recording();
    daq::AcquisitionConfig config() const;
    daq::Result configure(const daq::AcquisitionConfig &config);
    uint32_t sample_interval_ms() const { return sample_interval_ms_.load(); }
    void collect_sample(); // Sampling task: never waits for the SD card.
    void flush_due();      // Writer task: the only place that writes periodically.
    daq::Result latest(daq::Sample &sample) const;
    daq::Status status();
    daq::RecordingStatus recording() const;
    daq::Result start_recording(const std::string &filename);
    daq::Result stop_recording();
    daq::Result set_time(const std::string &utc);
    uint64_t timestamp_ms() { return clock_.timestamp_ms(); }
    int gain() const { return adc_.gain(); }
    daq::Result set_gain(int value);
    daq::WifiSettings wifi() const { return network_.settings(); }
    daq::NetworkInfo network_info() const { return network_.info(); }
    daq::Result configure_wifi(const daq::WifiSettings &settings);
    daq::Result mount_sd();
    daq::Result unmount_sd();
    daq::Result files(std::vector<daq::FileInfo> &files);
    daq::Result delete_file(const std::string &filename);
    daq::Result download(const std::string &filename, uint64_t offset, std::unique_ptr<daq::FileReader> &reader);
private:
    daq::AdcPort &adc_;
    daq::ClockPort &clock_;
    daq::StoragePort &storage_;
    daq::NetworkPort &network_;
    daq::ConfigStorePort *config_store_;
    // Lock order: control -> pipeline. Control serializes API operations and SD/NVS access and
    // may be held for a long time. Pipeline guards the data below for microseconds, never across I/O.
    mutable platform::Mutex control_mutex_, pipeline_mutex_;

    // Guarded by control_mutex_.
    bool config_saved_ = false;
    bool restart_pending_ = false;
    bool unsafe_write_ = false;
    bool write_failed_ = false;
    uint64_t retry_at_ms_ = 0;

    // Guarded by pipeline_mutex_.
    daq::AcquisitionConfig config_;
    std::array<double, 3> sums_{};
    std::array<float, 3> filtered_{};
    uint32_t averaged_ = 0, record_counter_ = 0;
    bool filter_ready_ = false;
    bool faulty_ = false, paused_ = false;
    uint64_t fault_since_ms_ = 0;
    daq::Sample latest_;
    bool sample_ready_ = false;
    uint64_t sequence_ = 0;
    daq::RecordingStatus recording_;
    // Ring buffer. The writer reads filled slots without the lock: sampling only fills free ones.
    std::array<daq::Sample, board::RECORD_BUFFER_SIZE> buffer_{};
    size_t head_ = 0, buffered_ = 0;
    uint64_t buffered_since_ms_ = 0;

    std::atomic<uint32_t> sample_interval_ms_{10};
    std::atomic<uint32_t> generation_{0};

    bool recording_busy() const;
    void begin_recording(const std::string &filename);
    daq::Result flush();
    daq::Result apply_config(const daq::AcquisitionConfig &config, bool persist);
    void reset_window_locked();
    void reset_pipeline();
};
void start_sampling(DaqService &service);
}
