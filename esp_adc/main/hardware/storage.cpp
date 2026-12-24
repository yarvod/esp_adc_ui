#include "hardware/storage.h"
#include "board_config.h"
#include "ds1302.h"
#include "driver/sdspi_host.h"
#include "driver/spi_common.h"
#include "ff.h" // Must precede diskio_sdmmc.h, which uses its types.
#include "diskio_sdmmc.h"
#include "esp_vfs_fat.h"
#include <algorithm>
#include <cerrno>
#include <cstdio>
#include <cstring>
#include <fcntl.h>
#include <memory>
#include <new>
#include <sys/stat.h>
#include <unistd.h>

namespace hardware {
static std::string path(const std::string &name) { return std::string(board::SD_MOUNT) + "/" + name; }
static bool truncate_file(const std::string &name, uint64_t size) {
    const int fd = ::open(path(name).c_str(), O_WRONLY);
    if (fd < 0) return false;
    const bool ok = ftruncate(fd, static_cast<off_t>(size)) == 0;
    return close(fd) == 0 && ok;
}
static daq::Result unavailable() { return daq::failure(daq::Error::NotReady, "SD card not mounted"); }
static daq::Result invalid_name() { return daq::failure(daq::Error::InvalidArgument, "Invalid filename"); }

class Storage::Reader : public daq::FileReader {
public:
    Reader(Storage &storage, std::string name, FILE *file, uint64_t size, uint64_t offset)
        : storage_(storage), name_(std::move(name)), file_(file), size_(size), remaining_(size - offset) {}
    ~Reader() override {
        platform::Lock lock(storage_.mutex_);
        fclose(file_);
        if (--storage_.readers_[name_] == 0) storage_.readers_.erase(name_);
    }
    uint64_t size() const override { return size_; }
    daq::Result read(char *buffer, size_t capacity, size_t &bytes) override {
        platform::Lock lock(storage_.mutex_);
        bytes = fread(buffer, 1, std::min<uint64_t>(capacity, remaining_), file_);
        if (ferror(file_) || (!bytes && remaining_)) return daq::failure(daq::Error::Io, "SD read failed");
        remaining_ -= bytes;
        return {};
    }
private:
    Storage &storage_;
    std::string name_;
    FILE *file_;
    uint64_t size_, remaining_;
};

daq::Result Storage::mount() {
    platform::Lock lock(mutex_);
    return mount_locked();
}
daq::Result Storage::unmount() {
    platform::Lock lock(mutex_);
    return unmount_locked();
}
daq::Result Storage::recover() {
    platform::Lock lock(mutex_);
    const auto released = unmount_locked();
    return released.ok() ? mount_locked() : released;
}
daq::Result Storage::mount_locked() {
    if (mounted_) return {};
    spi_bus_config_t bus{};
    bus.mosi_io_num = board::SD_MOSI;
    bus.miso_io_num = board::SD_MISO;
    bus.sclk_io_num = board::SD_CLK;
    bus.quadwp_io_num = bus.quadhd_io_num = -1;
    bus.data4_io_num = bus.data5_io_num = bus.data6_io_num = bus.data7_io_num = -1;
    bus.max_transfer_sz = 4096;
    if (!bus_initialized_) {
        if (spi_bus_initialize(SPI2_HOST, &bus, SPI_DMA_CH_AUTO) != ESP_OK)
            return daq::failure(daq::Error::Io, "SD SPI initialization failed");
        bus_initialized_ = true;
    }
    sdmmc_host_t host = SDSPI_HOST_DEFAULT();
    host.slot = SPI2_HOST;
    host.max_freq_khz = board::SD_FREQUENCY_KHZ;
    sdspi_device_config_t slot = SDSPI_DEVICE_CONFIG_DEFAULT();
    slot.gpio_cs = static_cast<gpio_num_t>(board::SD_CS);
    slot.host_id = SPI2_HOST;
    esp_vfs_fat_sdmmc_mount_config_t config{};
    config.format_if_mount_failed = false;
    config.max_files = 5;
    if (esp_vfs_fat_sdspi_mount(board::SD_MOUNT, &host, &slot, &config, &card_) != ESP_OK)
        return daq::failure(daq::Error::Io, "SD mount failed; check card and wiring");
    mounted_ = true;
    return {};
}
daq::Result Storage::unmount_locked() {
    if (!readers_.empty()) return daq::failure(daq::Error::Conflict, "Wait for active downloads before removing SD");
    if (mounted_) {
        if (esp_vfs_fat_sdcard_unmount(board::SD_MOUNT, card_) != ESP_OK)
            return daq::failure(daq::Error::Io, "SD unmount failed");
        mounted_ = false;
        card_ = nullptr;
    }
    if (bus_initialized_) {
        if (spi_bus_free(SPI2_HOST) != ESP_OK) return daq::failure(daq::Error::Io, "SD SPI release failed");
        bus_initialized_ = false;
    }
    return {};
}
daq::Result Storage::create(const std::string &filename) {
    if (!daq::valid_filename(filename)) return invalid_name();
    platform::Lock lock(mutex_);
    if (!mounted_) return unavailable();
    int fd = ::open(path(filename).c_str(), O_CREAT | O_EXCL | O_WRONLY, 0666);
    if (fd < 0) return daq::failure(errno == EEXIST ? daq::Error::Conflict : daq::Error::Io,
                                  errno == EEXIST ? "File already exists; choose another name" : "Cannot create recording file");
    if (close(fd) != 0) return daq::failure(daq::Error::Io, "SD file close failed");
    return {};
}
daq::Result Storage::append(const std::string &filename, const daq::Sample *samples, size_t count) {
    if (!daq::valid_filename(filename)) return invalid_name();
    platform::Lock lock(mutex_);
    if (!mounted_) return unavailable();
    FILE *file = fopen(path(filename).c_str(), "a");
    if (!file) return daq::failure(daq::Error::Io, "Cannot open recording file");
    struct stat before{};
    if (fstat(fileno(file), &before) != 0) {
        fclose(file);
        return daq::failure(daq::Error::Io, "Cannot checkpoint recording size");
    }
    if (filename == rollback_name_ && static_cast<uint64_t>(before.st_size) != rollback_size_) {
        // The previous batch may be partly stored: remove it before writing the same points again.
        fclose(file);
        if (static_cast<uint64_t>(before.st_size) < rollback_size_)
            return daq::failure(daq::Error::PartialWrite, "Recording file is shorter than expected; inspect the SD card");
        if (!truncate_file(filename, rollback_size_)) return daq::failure(daq::Error::Io, "SD write failed");
        file = fopen(path(filename).c_str(), "a");
        if (!file) return daq::failure(daq::Error::Io, "Cannot open recording file");
        before.st_size = static_cast<off_t>(rollback_size_);
    }
    bool ok = true;
    for (size_t i = 0; i < count && ok; ++i) {
        const auto &sample = samples[i];
        // Format the measurement's UTC time, not the time this batch reaches the SD card.
        const auto date = rtc::calendar(sample.timestamp_ms / 1000);
        ok = fprintf(file, "%04d-%02d-%02d %02d:%02d:%02d.%03d; %.1f; %.1f; %.1f\n",
                     date.year, date.month, date.day, date.hour, date.minute, date.second,
                     static_cast<int>(sample.timestamp_ms % 1000),
                     sample.millivolts[0], sample.millivolts[1], sample.millivolts[2]) > 0;
    }
    if (fflush(file) != 0) ok = false;
    if (fclose(file) != 0) ok = false;
    if (ok) {
        rollback_name_.clear();
        return {};
    }
    // A failed batch must not be appended again on top of a partially written batch.
    // The card often stops responding altogether, so the rollback is repeated before the next append.
    rollback_name_ = filename;
    rollback_size_ = static_cast<uint64_t>(before.st_size);
    truncate_file(filename, rollback_size_);
    return daq::failure(daq::Error::Io, "SD write failed");
}
namespace {
struct Listing { FF_DIR directory; FILINFO entry; }; // About 400 bytes; kept off the worker stack.
}
daq::Result Storage::list(std::vector<daq::FileInfo> &files) {
    platform::Lock lock(mutex_);
    if (!mounted_) return unavailable();
    // Directory entries already contain the size. POSIX readdir + stat searches the whole directory
    // again for every file, which blocked recording and timed out on cards with many recordings.
    const char root[] = {static_cast<char>('0' + ff_diskio_get_pdrv_card(card_)), ':', '/', '\0'};
    std::unique_ptr<Listing> listing(new (std::nothrow) Listing);
    if (!listing || f_opendir(&listing->directory, root) != FR_OK)
        return daq::failure(daq::Error::Io, "Cannot list SD directory");
    files.clear();
    FRESULT status;
    while ((status = f_readdir(&listing->directory, &listing->entry)) == FR_OK && listing->entry.fname[0]) {
        std::string name(listing->entry.fname);
        if ((listing->entry.fattrib & AM_DIR) || !daq::valid_filename(name)) continue;
        bool system = false;
        for (auto prefix : {"SYSTEM~", "FSEVE~", "SPOTL~", "TRASH~"})
            if (name.compare(0, strlen(prefix), prefix) == 0) system = true;
        if (!system) files.push_back({name, static_cast<uint64_t>(listing->entry.fsize)});
    }
    f_closedir(&listing->directory);
    return status == FR_OK ? daq::Result{} : daq::failure(daq::Error::Io, "Cannot list SD directory");
}
daq::Result Storage::remove(const std::string &filename) {
    if (!daq::valid_filename(filename)) return invalid_name();
    platform::Lock lock(mutex_);
    if (!mounted_) return unavailable();
    if (readers_.count(filename)) return daq::failure(daq::Error::Conflict, "File is being downloaded");
    if (unlink(path(filename).c_str()) == 0) return {};
    return daq::failure(errno == ENOENT ? daq::Error::NotFound : daq::Error::Io, "Cannot delete file");
}
daq::Result Storage::open(const std::string &filename, uint64_t offset, std::unique_ptr<daq::FileReader> &reader) {
    if (!daq::valid_filename(filename)) return invalid_name();
    reader.reset(); // Release an earlier lease before acquiring the storage mutex.
    platform::Lock lock(mutex_);
    if (!mounted_) return unavailable();
    int count = 0;
    for (const auto &entry : readers_) count += entry.second;
    if (count >= board::MAX_DOWNLOADS) return daq::failure(daq::Error::Conflict, "Too many active downloads");
    FILE *file = fopen(path(filename).c_str(), "rb");
    if (!file) return daq::failure(errno == ENOENT ? daq::Error::NotFound : daq::Error::Io, "Cannot open file");
    struct stat info{};
    if (fstat(fileno(file), &info) != 0 || !S_ISREG(info.st_mode) || info.st_size < 0) {
        fclose(file);
        return daq::failure(daq::Error::Io, "Cannot read file size");
    }
    const uint64_t size = static_cast<uint64_t>(info.st_size);
    if (offset > size || (offset && fseek(file, static_cast<long>(offset), SEEK_SET) != 0)) {
        fclose(file);
        return daq::failure(daq::Error::InvalidArgument, "Offset is outside the file");
    }
    ++readers_[filename];
    reader.reset(new Reader(*this, filename, file, size, offset));
    return {};
}
}
