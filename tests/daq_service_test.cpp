// clang++ -std=c++17 -Wall -Wextra -Werror -pthread -Itests/fakes -Iesp_adc/main
//     tests/daq_service_test.cpp esp_adc/main/application/daq_service.cpp -o daq_service_test
#include "application/daq_service.h"
#include "transport/http_protocol.h"
#include "freertos/task.h"
#include "ports.h"
#include <cassert>
#include <chrono>
#include <future>
#include <iostream>
#include <limits>
#include <thread>

using namespace daq;
using application::DaqService;
using namespace std::chrono_literals;

struct Rig {
    FakeAdc adc;
    FakeClock clock;
    FakeStorage card;
    FakeNetwork network;
    FakeConfigStore store;
    DaqService service{adc, clock, card, network, &store};
    void sample(int count = 1, uint32_t interval_ms = 10) {
        while (count--) { clock.advance(interval_ms); service.collect_sample(); }
    }
    void run(int count) { // Both firmware tasks, one after the other.
        while (count--) { sample(); service.flush_due(); }
    }
    size_t rows(const std::string &name) { return card.data[name].size(); }
};
// Every point exactly once, in order.
static bool contiguous(const std::vector<Sample> &rows) {
    for (size_t i = 1; i < rows.size(); ++i)
        if (rows[i].sequence != rows[i - 1].sequence + 1 || rows[i].timestamp_ms <= rows[i - 1].timestamp_ms) return false;
    return true;
}

static void test_validation() {
    assert(wifi_station_enabled("both") && wifi_ap_enabled("both"));
    assert(wifi_station_enabled("other") && !wifi_ap_enabled("other"));
    assert(!wifi_station_enabled("own") && wifi_ap_enabled("own"));
    assert(validate_wifi({"both", "router", "12345678"}).ok());
    assert(!validate_wifi({"invalid", "router", "12345678"}).ok());
    assert(!validate_wifi({"both", "router", "123"}).ok());
    assert(protocol::route("/api/v1/files/test.txt") == protocol::Route::File);
    assert(protocol::route("/api/v1/filesOther") == protocol::Route::Unknown);
    assert(!valid_filename("../bad") && !valid_filename(".."));
    assert(!valid_filename("a/b.txt") && !valid_filename(".hidden"));
    assert(valid_filename("data_20261012_153045_123.txt"));
}
static void test_recording_ownership() {
    FakeAdc adc;
    FakeClock clock;
    FakeStorage storage;
    FakeNetwork network;
    DaqService service(adc, clock, storage, network);
    Sample sample;
    assert(service.latest(sample).error == Error::NotReady);
    service.collect_sample();
    assert(service.latest(sample).ok() && sample.timestamp_ms == clock.now && sample.sequence == 1);

    // A device has one recording, with concurrent callers receiving explicit conflicts.
    std::atomic<int> accepted{0};
    std::vector<std::thread> clients;
    for (int i = 0; i < 8; ++i) clients.emplace_back([&, i] {
        auto result = service.start_recording("client_" + std::to_string(i) + ".txt");
        if (result.ok()) ++accepted;
        else assert(result.error == Error::Conflict);
    });
    for (auto &thread : clients) thread.join();
    assert(accepted == 1 && storage.data.size() == 1);
    const auto filename = service.recording().filename;
    assert(service.set_time("2026-10-12T16:00:00").error == Error::Conflict);
    assert(service.set_gain(2).error == Error::Conflict);
    assert(service.configure_wifi({"own", "esp", "12345678"}).error == Error::Conflict);
    assert(service.unmount_sd().error == Error::Conflict);
    assert(service.delete_file(filename).error == Error::Conflict);
    for (int i = 0; i < 5; ++i) { clock.advance(10); service.collect_sample(); }
    assert(storage.append_calls == 0); // Sampling itself never touches the card.
    assert(service.stop_recording().ok() && storage.data[filename].size() == 5);

    std::unique_ptr<FileReader> reader;
    assert(service.download(filename, 0, reader).ok());
    assert(service.unmount_sd().error == Error::Conflict);
    assert(service.delete_file(filename).error == Error::Conflict);
    service.collect_sample();
    assert(service.latest(sample).ok()); // Reader does not monopolize snapshots.
    reader.reset();
    assert(service.unmount_sd().ok());
    assert(service.start_recording("no_card.txt").error == Error::NotReady);
    assert(service.mount_sd().ok());

    // Failed writes keep the pending buffer; retries cannot start another file.
    assert(service.start_recording("retry.txt").ok());
    service.collect_sample();
    storage.fail_write = true;
    assert(service.stop_recording().error == Error::Io);
    assert(service.start_recording("new.txt").error == Error::Conflict);
    assert(service.unmount_sd().error == Error::Conflict);
    storage.fail_write = false;
    assert(service.stop_recording().ok());
    assert(storage.data["retry.txt"].size() == 1);
    assert(service.recording().error.empty());

    // A conversion started before a clock change cannot enter the new recording.
    std::promise<void> began, resume;
    auto gate = resume.get_future();
    adc.on_read = [&] { began.set_value(); gate.wait(); };
    std::thread conversion([&] { service.collect_sample(); });
    began.get_future().wait();
    assert(service.set_time("2026-10-12T17:00:00").ok());
    assert(service.start_recording("new_epoch.txt").ok());
    resume.set_value();
    conversion.join();
    adc.on_read = nullptr;
    assert(service.latest(sample).error == Error::NotReady);
    assert(service.stop_recording().ok() && storage.data["new_epoch.txt"].empty());
    assert(service.configure_wifi({"own", "esp", "12345678"}).ok());
    assert(service.start_recording("before_restart.txt").error == Error::Conflict);
}
static void test_sensor_loss() {
    // Losing the ADC or the RTC never ends a recording and never changes the points already taken.
    for (const bool lose_adc : {true, false}) {
        Rig rig;
        auto &service = rig.service;
        Sample sample;
        assert(service.start_recording("loss.txt").ok());
        rig.sample(3);
        const auto fail = [&](bool lost) {
            if (lose_adc) rig.adc.available = !lost;
            else rig.clock.now = lost ? 0 : 1791819045000ULL + rig.clock.ticks;
        };
        // One failed read costs one point.
        fail(true);
        rig.sample();
        assert(service.recording().active && service.recording().error.empty() && service.latest(sample).ok());
        fail(false);
        rig.sample();
        assert(service.recording().active && service.recording().error.empty());

        fail(true);
        rig.sample(); // Starts the grace period.
        rig.sample(DaqService::FAULT_GRACE_MS / 10 - 1);
        assert(service.recording().active && service.recording().error.empty() && service.latest(sample).ok());
        rig.sample();
        assert(service.recording().active && !service.recording().error.empty());
        assert(service.latest(sample).error == Error::NotReady); // Clients see no stale values.
        rig.run(1000);
        assert(service.recording().active && !service.recording().error.empty());
        assert(rig.rows("loss.txt") == 4 && service.recording().written == 4); // Flushed during the pause.

        fail(false);
        rig.sample(6);
        assert(service.recording().active && service.recording().error.empty() && service.latest(sample).ok());
        assert(service.stop_recording().ok() && service.recording().error.empty());
        assert(rig.rows("loss.txt") == 10 && contiguous(rig.card.data["loss.txt"]) && !service.recording().dropped);

        // Stopping during a pause leaves no error behind.
        assert(service.start_recording("paused.txt").ok());
        fail(true);
        rig.sample(300);
        assert(!service.recording().error.empty());
        assert(service.stop_recording().ok());
        assert(!service.recording().active && service.recording().error.empty());
    }
}
static void test_partial_write() {
    Rig rig;
    assert(rig.service.start_recording("partial.txt").ok());
    rig.sample();
    rig.card.partial_write = true;
    assert(rig.service.stop_recording().error == Error::PartialWrite);
    assert(rig.service.stop_recording().error == Error::PartialWrite);
    assert(rig.card.append_calls == 1); // Retrying cannot duplicate uncertain rows.
}
static void test_write_retry() {
    Rig rig;
    auto &service = rig.service;
    assert(service.start_recording("retry.txt").ok());
    rig.run(50);
    assert(rig.card.append_calls == 0);
    rig.card.fail_write = true;
    rig.run(100);
    assert(rig.card.append_calls == 1 && rig.card.recover_calls == 0);
    assert(service.recording().active && !service.recording().error.empty() && !service.recording().written);
    // No retry before the pause is over, however often the writer task runs.
    const uint64_t failed_at = 1010;
    while (rig.clock.ticks + 10 < failed_at + DaqService::WRITE_RETRY_MS) rig.run(1);
    assert(rig.card.append_calls == 1);
    rig.run(1);
    assert(rig.card.append_calls == 2 && rig.card.recover_calls == 1 && service.recording().active);
    // This card answers again only after recover().
    rig.card.fail_write = false;
    rig.card.stuck = true;
    rig.run(200);
    assert(rig.card.append_calls == 3 && rig.card.recover_calls == 2);
    assert(service.recording().active && service.recording().error.empty());
    assert(service.recording().written == rig.card.data["retry.txt"].size());
    rig.run(300);
    assert(service.stop_recording().ok() && rig.card.recover_calls == 2);
    const auto &stored = rig.card.data["retry.txt"];
    assert(stored.size() == static_cast<size_t>(rig.clock.ticks / 10) && contiguous(stored));
    assert(service.recording().written == stored.size() && !service.recording().dropped);
}
static void test_wrapped_buffer() {
    // The batch crosses the end of the ring buffer and the card fails between its two parts.
    Rig rig;
    auto &service = rig.service;
    assert(service.start_recording("first.txt").ok());
    rig.sample(board::RECORD_BUFFER_SIZE - 100);
    assert(service.stop_recording().ok() && rig.rows("first.txt") == board::RECORD_BUFFER_SIZE - 100u);
    assert(service.start_recording("wrapped.txt").ok());
    rig.sample(300);
    rig.card.append_calls = 0;
    rig.card.on_append = [&] { rig.card.fail_write = rig.card.append_calls == 2; };
    assert(service.stop_recording().error == Error::Io);
    assert(rig.rows("wrapped.txt") == 100 && service.recording().written == 100);
    assert(service.stop_recording().ok() && service.recording().error.empty());
    assert(rig.rows("wrapped.txt") == 300 && contiguous(rig.card.data["wrapped.txt"]));
    assert(service.recording().written == 300);
}
static void test_overflow() {
    Rig rig;
    auto &service = rig.service;
    assert(service.start_recording("overflow.txt").ok());
    rig.card.fail_write = true;
    rig.run(board::RECORD_BUFFER_SIZE);
    assert(!service.recording().dropped);
    rig.run(50);
    assert(service.recording().active && service.recording().dropped == 50 && !service.recording().written);
    Sample sample;
    assert(service.latest(sample).ok() && sample.sequence == board::RECORD_BUFFER_SIZE + 50u); // Monitoring goes on.
    rig.card.fail_write = false;
    while (!service.recording().written) rig.run(1);
    const uint64_t dropped = service.recording().dropped;
    rig.run(10);
    assert(service.stop_recording().ok() && service.recording().dropped == dropped);
    auto rows = rig.card.data["overflow.txt"];
    assert(rows.size() == board::RECORD_BUFFER_SIZE + 10u && service.recording().written == rows.size());
    // The oldest points survive, followed by one gap of the reported size.
    assert(rows[board::RECORD_BUFFER_SIZE].sequence == rows[board::RECORD_BUFFER_SIZE - 1].sequence + dropped + 1);
    rows.resize(board::RECORD_BUFFER_SIZE);
    assert(contiguous(rows));
    // A new recording starts with clean counters.
    assert(service.start_recording("next.txt").ok() && !service.recording().dropped && !service.recording().written);
}
static void test_resume() {
    Rig rig;
    assert(rig.service.resume_recording().error == Error::NotFound);
    // The flash write for the marker blocks both cores: it precedes the first point.
    rig.store.on_marker = [&] { assert(!rig.service.recording().active && rig.card.exists("run.txt")); };
    assert(rig.service.start_recording("run.txt").ok() && rig.store.recording == "run.txt");
    rig.store.on_marker = nullptr;
    rig.run(150);
    const size_t before = rig.rows("run.txt");
    assert(before > 0 && before < 150);

    DaqService rebooted(rig.adc, rig.clock, rig.card, rig.network, &rig.store);
    rig.card.active = false; // The card did not start: keep the marker for the next boot.
    assert(rebooted.resume_recording().error == Error::NotReady && rig.store.recording == "run.txt");
    assert(!rebooted.recording().active);
    rig.card.active = true;
    assert(rebooted.resume_recording().ok() && !rig.card.readers);
    assert(rebooted.recording().active && rebooted.recording().filename == "run.txt");
    assert(rebooted.start_recording("other.txt").error == Error::Conflict && rig.card.data.size() == 1);
    for (int i = 0; i < 20; ++i) { rig.clock.advance(10); rebooted.collect_sample(); }
    assert(rebooted.stop_recording().ok() && rebooted.recording().written == 20);
    const auto &rows = rig.card.data["run.txt"];
    assert(rows.size() == before + 20);
    for (size_t i = 1; i < rows.size(); ++i) assert(rows[i].timestamp_ms > rows[i - 1].timestamp_ms);

    // A recording that did not start leaves no marker.
    assert(rebooted.start_recording("run.txt").error == Error::Conflict && rig.store.recording.empty());
    // A normal stop is final, and a deleted file is not tried on every boot.
    assert(rig.store.recording.empty() && rebooted.resume_recording().error == Error::NotFound);
    rig.store.recording = "deleted.txt";
    assert(rebooted.resume_recording().error == Error::NotFound && rig.store.recording.empty());
    assert(!rebooted.recording().active);
}
static void test_slow_card() {
    Rig rig;
    auto &service = rig.service;
    auto config = service.config();
    config.flush_samples = 10;
    assert(service.configure(config).ok() && service.start_recording("slow.txt").ok());
    rig.sample(10);
    // The card is busy until sampling has finished, or for 5 s if sampling waits for the card.
    std::promise<void> began, sampled;
    auto done = sampled.get_future();
    std::atomic<bool> blocked{false};
    rig.card.on_append = [&] { began.set_value(); blocked = done.wait_for(5s) != std::future_status::ready; };
    std::thread writer([&] { service.flush_due(); });
    began.get_future().wait();
    rig.sample(200);
    Sample sample;
    assert(service.latest(sample).ok() && sample.sequence == 210 && service.recording().active);
    sampled.set_value();
    writer.join();
    assert(!blocked && service.recording().written == 10);
    rig.card.on_append = nullptr;
    assert(service.stop_recording().ok()); // Stop stores everything still buffered.
    assert(rig.rows("slow.txt") == 210 && contiguous(rig.card.data["slow.txt"]) && !service.recording().dropped);
}
static void test_parallel_tasks() {
    constexpr uint64_t POINTS = 5000;
    Rig rig;
    auto &service = rig.service;
    auto config = service.config();
    config.flush_samples = 7;
    assert(service.configure(config).ok() && service.start_recording("parallel.txt").ok());
    std::atomic<bool> running{true};
    std::thread writer([&] { while (running) service.flush_due(); });
    std::thread client([&] {
        Sample sample;
        uint64_t last = 0;
        while (running) {
            if (service.latest(sample).ok()) { assert(sample.sequence >= last); last = sample.sequence; }
            assert(service.status().recording.active);
        }
    });
    for (uint64_t i = 0; i < POINTS; ++i) {
        rig.sample();
        if (i % 64 == 0) std::this_thread::sleep_for(50us);
    }
    running = false;
    writer.join();
    client.join();
    assert(service.stop_recording().ok());
    const auto &rows = rig.card.data["parallel.txt"];
    assert(rows.size() == service.recording().written && rows.size() + service.recording().dropped == POINTS);
    for (size_t i = 1; i < rows.size(); ++i) assert(rows[i].sequence > rows[i - 1].sequence);
}
static void test_download() {
    Rig rig;
    auto &service = rig.service;
    assert(service.start_recording("live.txt").ok());
    rig.sample(5);
    std::unique_ptr<FileReader> reader;
    const auto rest = [&] {
        std::string text;
        char buffer[64];
        size_t count = 0;
        while (reader->read(buffer, sizeof(buffer), count).ok() && count) text.append(buffer, count);
        return text;
    };
    // The first chunk includes the buffered points of the active recording.
    assert(service.download("live.txt", 0, reader).ok() && rig.rows("live.txt") == 5);
    const auto text = rig.card.content("live.txt");
    assert(reader->size() == text.size() && rest() == text);
    // Later chunks do not write to the card, and report the size of the whole file.
    rig.sample(5);
    const int writes = rig.card.append_calls;
    assert(service.download("live.txt", 10, reader).ok() && rig.card.append_calls == writes);
    assert(reader->size() == text.size() && rest() == text.substr(10));
    assert(service.download("live.txt", text.size(), reader).ok() && rest().empty());
    assert(service.download("live.txt", text.size() + 1, reader).error == Error::InvalidArgument);
    assert(service.download("missing.txt", 0, reader).error == Error::NotFound && !reader);
    assert(service.recording().active && service.stop_recording().ok() && rig.rows("live.txt") == 10);
}
static void test_config() {
    FakeAdc sensor;
    FakeClock time;
    FakeStorage card;
    FakeNetwork network;
    FakeConfigStore store;
    Sample sample;
    DaqService configured(sensor, time, card, network, &store);
    assert(configured.initialize_config().error == Error::NotFound);
    auto config = configured.config();
    config.average_samples = 3;
    config.ema_alpha = 1;
    config.record_every = 2;
    config.flush_samples = 2;
    config.rtc_poll_interval_ms = 100;
    assert(configured.configure(config).ok());
    assert(store.writes == 1 && time.poll_ms == 100);
    assert(configured.configure(config).ok() && store.writes == 1); // No flash wear on unchanged PUT.
    assert(configured.start_recording("average.txt").ok());
    assert(configured.configure(config).error == Error::Conflict);
    for (int i = 1; i <= 9; ++i) {
        sensor.raw = {float(i), float(i * 2), float(i * 3)};
        time.advance(10);
        configured.collect_sample();
        configured.flush_due();
        if (i < 3) assert(configured.latest(sample).error == Error::NotReady);
        if (i < 9) assert(card.data["average.txt"].empty());
    }
    const auto &rows = card.data["average.txt"];
    assert(rows.size() == 2 && rows[0].millivolts[0] == 2 && rows[1].millivolts[0] == 8);
    assert(rows[1].timestamp_ms == time.now && rows[1].sequence == 3);
    assert(configured.latest(sample).ok() && sample.millivolts[2] == 24);
    assert(configured.stop_recording().ok());

    // EMA is applied once per completed averaging window.
    config.ema_alpha = 0.5f;
    assert(configured.configure(config).ok());
    sensor.raw = {10, 10, 10};
    for (int i = 0; i < 3; ++i) configured.collect_sample();
    sensor.raw = {20, 20, 20};
    for (int i = 0; i < 3; ++i) configured.collect_sample();
    assert(configured.latest(sample).ok() && sample.millivolts[0] == 15);

    // Deadline flush does not require another ADC point or advancing RTC.
    config.average_samples = config.record_every = 1;
    config.flush_samples = 860;
    config.flush_interval_ms = 100;
    config.sample_interval_ms = 60000;
    assert(configured.configure(config).ok());
    assert(configured.start_recording("deadline.txt").ok());
    configured.collect_sample();
    time.ticks += 99;
    configured.flush_due();
    assert(card.data["deadline.txt"].empty());
    ++time.ticks;
    configured.flush_due();
    assert(card.data["deadline.txt"].size() == 1);
    assert(configured.stop_recording().ok());

    // Both config and the compatibility gain endpoint survive a simulated reboot.
    assert(configured.set_gain(3).ok() && store.saved.gain == 3);
    DaqService rebooted(sensor, time, card, network, &store);
    assert(rebooted.initialize_config().ok());
    assert(rebooted.config() == configured.config() && rebooted.sample_interval_ms() == 60000);
    auto invalid = configured.config();
    const int writes = store.writes;
    invalid.sample_interval_ms = 11;
    assert(!configured.configure(invalid).ok() && store.writes == writes);
    invalid = configured.config();
    invalid.ema_alpha = std::numeric_limits<float>::quiet_NaN();
    assert(!configured.configure(invalid).ok());
    store.fail_save = true;
    auto changed = configured.config();
    changed.gain = 5;
    assert(configured.configure(changed).error == Error::Io);
    assert(configured.config().gain == 3 && sensor.gain() == 3 && store.saved.gain == 3);
}
static void test_tasks() {
    Rig rig;
    application::start_sampling(rig.service);
    assert(fake_tasks.size() == 2 && fake_tasks[0].name == "sampling" && fake_tasks[1].name == "sd_writer");
    // The card must not share a core and priority with the measurement.
    assert(fake_tasks[0].core == 1 && fake_tasks[1].core == 0 && fake_tasks[0].priority > fake_tasks[1].priority);

    struct Finished {};
    std::vector<TickType_t> conversions;
    fake_ticks = 0;
    fake_delay = [&](TickType_t ticks) {
        assert(ticks >= 1); // Lower-priority tasks always get time.
        fake_ticks += ticks;
        if (fake_ticks >= 100) throw Finished{};
    };
    rig.adc.on_read = [&] {
        conversions.push_back(fake_ticks);
        if (conversions.size() == 5) fake_ticks += 35; // A stalled conversion.
    };
    const auto run = [&] { try { fake_tasks[0].run(fake_tasks[0].context); } catch (const Finished &) {} };
    run();
    // Overdue points are skipped: no burst after the stall.
    assert((conversions == std::vector<TickType_t>{0, 10, 20, 30, 40, 76, 86, 96}));
    // A new interval applies at once, not after the previous long one.
    auto config = rig.service.config();
    config.sample_interval_ms = 60000;
    assert(rig.service.configure(config).ok());
    rig.adc.on_read = [&] { conversions.push_back(fake_ticks); };
    fake_delay = [&](TickType_t ticks) {
        fake_ticks += ticks;
        if (fake_ticks == 200) { config.sample_interval_ms = 50; assert(rig.service.configure(config).ok()); }
        if (fake_ticks >= 320) throw Finished{};
    };
    conversions.clear();
    fake_ticks = 100;
    run();
    assert((conversions == std::vector<TickType_t>{100, 200, 250, 300}));

    // The writer task stores a batch without any other call.
    config.flush_samples = 1;
    assert(rig.service.configure(config).ok() && rig.service.start_recording("task.txt").ok());
    rig.sample();
    fake_delay = [&](TickType_t) { throw Finished{}; };
    try { fake_tasks[1].run(fake_tasks[1].context); } catch (const Finished &) {}
    assert(rig.rows("task.txt") == 1);
    fake_delay = nullptr;
}
static void test_flush_race() {
    // The first point arrives between the writer's clock read and its lock, one tick later.
    // Its age is then negative, which must not count as an expired deadline.
    Rig rig;
    assert(rig.service.start_recording("race.txt").ok());
    std::future<void> sampler;
    rig.clock.after_ticks_read = [&] {
        rig.clock.after_ticks_read = nullptr;
        sampler = std::async(std::launch::async, [&] { rig.sample(1, 1); });
        sampler.wait_for(200ms); // Times out when the writer reads the clock under the lock.
    };
    rig.service.flush_due();
    sampler.get();
    assert(rig.card.append_calls == 0);
}
static void test_partial_write_while_paused() {
    // The reason for a stopped recording must survive the return of the sensor.
    Rig rig;
    auto config = rig.service.config();
    config.flush_interval_ms = 5000;
    assert(rig.service.configure(config).ok() && rig.service.start_recording("lost.txt").ok());
    rig.sample();
    rig.adc.available = false;
    rig.sample(300);
    rig.card.partial_write = true;
    rig.clock.advance(5000);
    rig.service.flush_due();
    assert(!rig.service.recording().active && !rig.service.recording().error.empty());
    rig.adc.available = true;
    rig.sample();
    assert(!rig.service.recording().active && !rig.service.recording().error.empty());
}

int main() {
    test_validation();
    test_recording_ownership();
    test_sensor_loss();
    test_partial_write();
    test_write_retry();
    test_wrapped_buffer();
    test_overflow();
    test_resume();
    test_slow_card();
    test_parallel_tasks();
    test_download();
    test_config();
    test_tasks();
    test_flush_race();
    test_partial_write_while_paused();
    std::cout << "Acquisition config, averaging, persistence, concurrency and recording checks passed\n";
}
