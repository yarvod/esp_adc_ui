#include "application/daq_service.h"
#include "ds1302.h"
#include "freertos/task.h"
#include <algorithm>
#include <cstdio>

namespace application {
static_assert(board::RECORD_BUFFER_SIZE > daq::MAX_FLUSH_SAMPLES, "Leave room for points arriving during a write");

void DaqService::reset_window_locked() {
    sums_.fill(0);
    averaged_ = record_counter_ = 0;
    filter_ready_ = false;
    ++generation_;
}
void DaqService::reset_pipeline() {
    platform::Lock lock(pipeline_mutex_);
    reset_window_locked();
    faulty_ = sample_ready_ = false;
}
bool DaqService::recording_busy() const {
    platform::Lock lock(pipeline_mutex_);
    return recording_.active || buffered_;
}
daq::AcquisitionConfig DaqService::config() const {
    platform::Lock lock(pipeline_mutex_);
    return config_;
}
daq::Result DaqService::initialize_config() {
    platform::Lock control(control_mutex_);
    daq::AcquisitionConfig loaded;
    const auto result = config_store_ ? config_store_->load(loaded) : daq::Result{};
    const auto applied = apply_config(loaded, false);
    config_saved_ = result.ok() && config_store_;
    return applied.ok() ? result : applied;
}
daq::Result DaqService::apply_config(const daq::AcquisitionConfig &value, bool persist) {
    const auto valid = daq::validate_config(value);
    if (!valid.ok()) return valid;
    if (recording_busy()) return daq::failure(daq::Error::Conflict, "Stop and flush recording before changing acquisition config");
    if (restart_pending_) return daq::failure(daq::Error::Conflict, "Wi-Fi restart pending");
    if (persist && config_saved_ && value == config()) return {};
    const int old_gain = adc_.gain();
    const auto gain = adc_.set_gain(value.gain);
    if (!gain.ok()) return gain;
    if (persist && config_store_) {
        const auto saved = config_store_->save(value);
        if (!saved.ok()) {
            adc_.set_gain(old_gain);
            reset_pipeline();
            return saved;
        }
        config_saved_ = true;
    }
    {
        platform::Lock lock(pipeline_mutex_);
        config_ = value;
    }
    sample_interval_ms_ = value.sample_interval_ms;
    clock_.set_poll_interval(value.rtc_poll_interval_ms);
    reset_pipeline();
    return {};
}
daq::Result DaqService::configure(const daq::AcquisitionConfig &value) {
    platform::Lock control(control_mutex_);
    return apply_config(value, true);
}
void DaqService::flush_due() {
    platform::Lock control(control_mutex_);
    uint64_t now;
    {
        platform::Lock lock(pipeline_mutex_);
        now = clock_.monotonic_ms(); // Under the lock: never earlier than buffered_since_ms_.
        if (!recording_.active || !buffered_) return;
        if (buffered_ < config_.flush_samples && now - buffered_since_ms_ < config_.flush_interval_ms) return;
    }
    if (write_failed_ && now < retry_at_ms_) return;
    flush();
}
// Requires control_mutex_. Sampling continues while the card is being written.
daq::Result DaqService::flush() {
    size_t remaining;
    {
        platform::Lock lock(pipeline_mutex_);
        remaining = buffered_;
        if (remaining && unsafe_write_) return daq::failure(daq::Error::PartialWrite, recording_.error);
    }
    if (remaining && write_failed_) storage_.recover(); // The write below reports the outcome.
    while (remaining) {
        const daq::Sample *samples;
        size_t count;
        {
            platform::Lock lock(pipeline_mutex_);
            samples = &buffer_[head_];
            count = std::min(remaining, buffer_.size() - head_);
        }
        // The file name changes only under control_mutex_.
        const auto result = storage_.append(recording_.filename, samples, count);
        const uint64_t now = clock_.monotonic_ms();
        platform::Lock lock(pipeline_mutex_);
        if (!result.ok()) {
            write_failed_ = true;
            retry_at_ms_ = now + WRITE_RETRY_MS;
            recording_.error = result.message;
            if (result.error != daq::Error::PartialWrite)
                recording_.error += recording_.active ? "; retrying" : "; unsaved points are kept, stop again to retry";
            else {
                unsafe_write_ = true;
                recording_.active = paused_ = false; // The next good sample must not clear this error.
            }
            return result;
        }
        head_ = (head_ + count) % buffer_.size();
        buffered_ -= count;
        buffered_since_ms_ = now;
        recording_.written += count;
        remaining -= count;
        if (write_failed_) {
            write_failed_ = false;
            recording_.error.clear();
        }
    }
    return {};
}
void DaqService::collect_sample() {
    daq::Sample sample;
    const uint32_t generation = generation_.load();
    const auto read = adc_.read(sample.millivolts);
    sample.timestamp_ms = clock_.timestamp_ms();
    const uint64_t now = clock_.monotonic_ms();
    platform::Lock lock(pipeline_mutex_);
    if (generation != generation_) return;
    if (!read.ok() || !sample.timestamp_ms) {
        if (!faulty_) fault_since_ms_ = now;
        faulty_ = true;
        if (now - fault_since_ms_ < FAULT_GRACE_MS) return;
        reset_window_locked();
        sample_ready_ = false;
        if (recording_.active) {
            paused_ = true;
            recording_.error = (read.ok() ? std::string("RTC unavailable") : read.message) +
                               "; recording paused and resumes automatically";
        }
        return;
    }
    faulty_ = false;
    if (paused_) {
        paused_ = false;
        recording_.error.clear();
    }
    for (int i = 0; i < 3; ++i) sums_[i] += sample.millivolts[i];
    if (++averaged_ < config_.average_samples) return;
    for (int i = 0; i < 3; ++i) {
        const float mean = sums_[i] / averaged_;
        filtered_[i] = filter_ready_ ? filtered_[i] + config_.ema_alpha * (mean - filtered_[i]) : mean;
        sample.millivolts[i] = filtered_[i];
    }
    sums_.fill(0);
    averaged_ = 0;
    filter_ready_ = true;
    sample.sequence = ++sequence_;
    latest_ = sample;
    sample_ready_ = true;
    if (!recording_.active || record_counter_++ % config_.record_every != 0) return;
    if (buffered_ == buffer_.size()) {
        ++recording_.dropped;
        return;
    }
    if (!buffered_) buffered_since_ms_ = now;
    buffer_[(head_ + buffered_++) % buffer_.size()] = sample;
}
daq::Result DaqService::latest(daq::Sample &sample) const {
    platform::Lock lock(pipeline_mutex_);
    if (!sample_ready_) return daq::failure(daq::Error::NotReady, "ADS1115 or RTC sample unavailable");
    sample = latest_;
    return {};
}
daq::RecordingStatus DaqService::recording() const {
    platform::Lock lock(pipeline_mutex_);
    return recording_;
}
daq::Status DaqService::status() {
    daq::Status result;
    result.ip = network_.ip();
    result.adc_ready = adc_.ready();
    result.rtc_ready = clock_.timestamp_ms() != 0;
    result.sd_mounted = storage_.mounted();
    result.gain = adc_.gain();
    result.recording = recording();
    return result;
}
// Requires control_mutex_ and an empty buffer.
void DaqService::begin_recording(const std::string &filename) {
    write_failed_ = unsafe_write_ = false;
    platform::Lock lock(pipeline_mutex_);
    recording_ = {};
    recording_.active = true;
    recording_.filename = filename;
    paused_ = false;
    // Keep the last snapshot: starting a recording must not interrupt monitoring.
    reset_window_locked();
}
daq::Result DaqService::start_recording(const std::string &filename) {
    platform::Lock control(control_mutex_);
    if (recording().active) return daq::failure(daq::Error::Conflict, "Recording already active");
    if (restart_pending_) return daq::failure(daq::Error::Conflict, "Wi-Fi restart pending");
    if (recording_busy()) return daq::failure(daq::Error::Conflict, "Previous recording has unsaved samples; retry stop before starting");
    if (!adc_.ready()) return daq::failure(daq::Error::NotReady, "ADS1115 unavailable");
    const uint64_t now = clock_.timestamp_ms();
    if (!now) return daq::failure(daq::Error::NotReady, "Set RTC time before recording");
    std::string name = filename;
    if (name.empty()) {
        const auto c = rtc::calendar(now / 1000);
        char text[40];
        snprintf(text, sizeof(text), "data_%04d%02d%02d_%02d%02d%02d_%03d.txt", c.year, c.month, c.day,
                 c.hour, c.minute, c.second, static_cast<int>(now % 1000));
        name = text;
    }
    if (!daq::valid_filename(name)) return daq::failure(daq::Error::InvalidArgument, "Invalid filename");
    const auto created = storage_.create(name);
    if (!created.ok()) return created;
    // Writing flash stops both cores for a moment: do it before the first point is due.
    if (config_store_) config_store_->set_active_recording(name);
    begin_recording(name);
    return {};
}
// A reset (brownout, watchdog, power loss) must not silently end a recording.
daq::Result DaqService::resume_recording() {
    platform::Lock control(control_mutex_);
    const std::string name = config_store_ ? config_store_->active_recording() : "";
    if (name.empty()) return daq::failure(daq::Error::NotFound, "No interrupted recording");
    std::unique_ptr<daq::FileReader> existing;
    const auto opened = storage_.open(name, 0, existing);
    if (!opened.ok()) {
        // Keep the marker unless the file is really gone: the card may be mounted on the next boot.
        if (opened.error == daq::Error::NotFound) config_store_->set_active_recording("");
        return opened;
    }
    existing.reset();
    begin_recording(name);
    return {};
}
daq::Result DaqService::stop_recording() {
    platform::Lock control(control_mutex_);
    {
        platform::Lock lock(pipeline_mutex_);
        recording_.active = false;
        if (paused_) recording_.error.clear();
        paused_ = false;
    }
    if (config_store_ && !config_store_->active_recording().empty()) config_store_->set_active_recording("");
    return flush();
}
daq::Result DaqService::set_time(const std::string &utc) {
    platform::Lock control(control_mutex_);
    if (recording().active) return daq::failure(daq::Error::Conflict, "Stop recording before setting RTC");
    const auto result = clock_.set_utc(utc);
    if (result.ok()) reset_pipeline();
    return result;
}
daq::Result DaqService::set_gain(int value) {
    platform::Lock control(control_mutex_);
    auto updated = config();
    updated.gain = value;
    return apply_config(updated, true);
}
daq::Result DaqService::configure_wifi(const daq::WifiSettings &settings) {
    platform::Lock control(control_mutex_);
    if (recording_busy()) return daq::failure(daq::Error::Conflict, "Stop and flush recording before changing Wi-Fi");
    const auto result = network_.configure(settings);
    if (result.ok()) restart_pending_ = true;
    return result;
}
daq::Result DaqService::mount_sd() {
    platform::Lock control(control_mutex_);
    return storage_.mount();
}
daq::Result DaqService::unmount_sd() {
    platform::Lock control(control_mutex_);
    if (recording_busy()) return daq::failure(daq::Error::Conflict, "Stop and flush recording before removing SD");
    return storage_.unmount();
}
daq::Result DaqService::files(std::vector<daq::FileInfo> &files) { return storage_.list(files); }
daq::Result DaqService::delete_file(const std::string &filename) {
    platform::Lock control(control_mutex_);
    if (recording_busy() && filename == recording_.filename)
        return daq::failure(daq::Error::Conflict, "Cannot delete active recording");
    return storage_.remove(filename);
}
daq::Result DaqService::download(const std::string &filename, uint64_t offset, std::unique_ptr<daq::FileReader> &reader) {
    platform::Lock control(control_mutex_);
    // Continuing a transfer must not turn every chunk into an extra SD write.
    if (!offset && filename == recording_.filename) {
        const auto flushed = flush();
        if (!flushed.ok()) return flushed;
    }
    // Reader pins the card and file, but does not keep any mutex locked during transfer.
    return storage_.open(filename, offset, reader);
}
static void sampling_task(void *context) {
    auto &service = *static_cast<DaqService *>(context);
    TickType_t due = xTaskGetTickCount();
    uint32_t last_interval = 0;
    while (true) {
        const TickType_t now = xTaskGetTickCount();
        const uint32_t interval = service.sample_interval_ms();
        if (interval != last_interval) due = now;
        last_interval = interval;
        if (static_cast<int32_t>(now - due) >= 0) {
            due += pdMS_TO_TICKS(interval);
            // After a stall continue from now; do not run a burst of overdue samples.
            if (static_cast<int32_t>(now - due) >= 0) due = now + pdMS_TO_TICKS(interval);
            service.collect_sample();
        }
        // Wake at least every 10 ms to notice a new interval. Always sleep for a tick,
        // even when conversions are late, so lower-priority tasks on this core can run.
        const int32_t left = static_cast<int32_t>(due - xTaskGetTickCount());
        vTaskDelay(left < 1 ? 1 : std::min<TickType_t>(left, pdMS_TO_TICKS(10)));
    }
}
static void writer_task(void *context) {
    auto &service = *static_cast<DaqService *>(context);
    while (true) {
        service.flush_due();
        vTaskDelay(pdMS_TO_TICKS(20));
    }
}
void start_sampling(DaqService &service) {
    // Wi-Fi runs on core 0. Keep the measurement on core 1 above HTTP, USB and SD work,
    // so that neither network traffic nor a slow card changes the sampling interval.
    configASSERT(xTaskCreatePinnedToCore(sampling_task, "sampling", 4096, &service, 10, nullptr, 1) == pdPASS);
    configASSERT(xTaskCreatePinnedToCore(writer_task, "sd_writer", 6144, &service, 4, nullptr, 0) == pdPASS);
}
}
