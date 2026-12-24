#pragma once
// In-memory hardware for host tests of the application service and the API.
#include "domain/ports.h"
#include "ds1302.h"
#include <atomic>
#include <cstring>
#include <functional>
#include <map>

struct FakeAdc : daq::AdcPort {
    bool available = true;
    int value = 1;
    std::array<float, 3> raw{100, 200, 300};
    std::function<void()> on_read;
    bool ready() const override { return available; }
    int gain() const override { return value; }
    daq::Result set_gain(int gain) override { value = gain; return {}; }
    daq::Result read(std::array<float, 3> &values) override {
        if (on_read) on_read();
        values = raw;
        return available ? daq::Result{} : daq::failure(daq::Error::NotReady, "ADC disconnected");
    }
};
struct FakeClock : daq::ClockPort {
    std::atomic<uint64_t> now{1791819045000ULL}, ticks{0};
    uint32_t poll_ms = 20;
    std::function<void()> after_ticks_read;
    void advance(uint32_t ms) {
        if (now) now += ms;
        ticks += ms;
    }
    uint64_t monotonic_ms() const override {
        const uint64_t value = ticks;
        if (after_ticks_read) after_ticks_read();
        return value;
    }
    void set_poll_interval(uint32_t value) override { poll_ms = value; }
    uint64_t timestamp_ms() override { return now; }
    daq::Result set_utc(const std::string &utc) override {
        rtc::Calendar c;
        if (!rtc::parse(utc.c_str(), c)) return daq::failure(daq::Error::InvalidArgument, "Invalid UTC");
        now = rtc::epoch_seconds(c) * 1000;
        return {};
    }
};
struct FakeStorage : daq::StoragePort {
    bool active = true, fail_write = false, partial_write = false, fail_read = false;
    bool stuck = false; // Like a card after a voltage drop: writes fail until it is mounted again.
    int append_calls = 0, recover_calls = 0, opens = 0, readers = 0;
    std::map<std::string, std::vector<daq::Sample>> data;
    std::map<std::string, std::string> raw; // Files with arbitrary bytes.
    std::function<void()> on_append;
    struct Reader : daq::FileReader {
        FakeStorage &owner;
        const std::string bytes;
        size_t position;
        Reader(FakeStorage &owner, std::string bytes, uint64_t offset)
            : owner(owner), bytes(std::move(bytes)), position(offset) { ++owner.readers; }
        ~Reader() override { --owner.readers; }
        uint64_t size() const override { return bytes.size(); }
        daq::Result read(char *buffer, size_t capacity, size_t &count) override {
            if (owner.fail_read) return daq::failure(daq::Error::Io, "Read failed");
            count = std::min({capacity, bytes.size() - position, size_t{1000}}); // Short reads are legal.
            memcpy(buffer, bytes.data() + position, count);
            position += count;
            return {};
        }
    };
    std::string content(const std::string &name) const {
        const auto file = raw.find(name);
        if (file != raw.end()) return file->second;
        std::string text;
        for (const auto &sample : data.at(name))
            text += std::to_string(sample.timestamp_ms) + "; " + std::to_string(sample.sequence) + "\n";
        return text;
    }
    bool exists(const std::string &name) const { return data.count(name) || raw.count(name); }
    bool mounted() const override { return active; }
    daq::Result mount() override { active = true; return {}; }
    daq::Result unmount() override {
        if (readers) return daq::failure(daq::Error::Conflict, "Downloading");
        active = false;
        return {};
    }
    daq::Result create(const std::string &name) override {
        if (!active) return daq::failure(daq::Error::NotReady, "SD removed");
        if (exists(name)) return daq::failure(daq::Error::Conflict, "Exists");
        data[name] = {};
        return {};
    }
    daq::Result append(const std::string &name, const daq::Sample *samples, size_t count) override {
        ++append_calls;
        if (on_append) on_append();
        if (partial_write) return daq::failure(daq::Error::PartialWrite, "Unsafe partial write");
        if (fail_write || stuck) return daq::failure(daq::Error::Io, "Write failed");
        data[name].insert(data[name].end(), samples, samples + count);
        return {};
    }
    daq::Result recover() override {
        ++recover_calls;
        stuck = false;
        return {};
    }
    daq::Result list(std::vector<daq::FileInfo> &files) override {
        if (!active) return daq::failure(daq::Error::NotReady, "SD removed");
        files.clear();
        for (const auto &file : data) files.push_back({file.first, content(file.first).size()});
        for (const auto &file : raw) files.push_back({file.first, file.second.size()});
        return {};
    }
    daq::Result remove(const std::string &name) override {
        if (readers) return daq::failure(daq::Error::Conflict, "Downloading");
        if (!exists(name)) return daq::failure(daq::Error::NotFound, "No file");
        data.erase(name);
        raw.erase(name);
        return {};
    }
    daq::Result open(const std::string &name, uint64_t offset, std::unique_ptr<daq::FileReader> &reader) override {
        reader.reset();
        if (!active) return daq::failure(daq::Error::NotReady, "SD removed");
        if (!exists(name)) return daq::failure(daq::Error::NotFound, "No file");
        const auto bytes = content(name);
        if (offset > bytes.size()) return daq::failure(daq::Error::InvalidArgument, "Offset is outside the file");
        ++opens;
        reader.reset(new Reader(*this, bytes, offset));
        return {};
    }
};
struct FakeNetwork : daq::NetworkPort {
    std::string ip() const override { return "192.168.4.1"; }
    daq::WifiSettings settings() const override { return {"own", "esp", "12345678"}; }
    daq::Result configure(const daq::WifiSettings &) override { return {}; }
};
struct FakeConfigStore : daq::ConfigStorePort {
    daq::AcquisitionConfig saved;
    bool exists = false, fail_save = false;
    int writes = 0;
    std::string recording;
    std::function<void()> on_marker;
    daq::Result load(daq::AcquisitionConfig &config) override {
        if (!exists) return daq::failure(daq::Error::NotFound, "No config");
        config = saved;
        return {};
    }
    daq::Result save(const daq::AcquisitionConfig &config) override {
        ++writes;
        if (fail_save) return daq::failure(daq::Error::Io, "NVS failed");
        saved = config;
        exists = true;
        return {};
    }
    std::string active_recording() override { return recording; }
    void set_active_recording(const std::string &name) override {
        recording = name;
        if (on_marker) on_marker();
    }
};
