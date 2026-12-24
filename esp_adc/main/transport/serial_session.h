#pragma once
#include "transport/api.h"
#include "transport/serial_protocol.h"

namespace transport {
// Request/response protocol of the USB connection, independent of the UART driver.
class SerialSession {
public:
    using Write = void (*)(const std::string &frame);
    SerialSession(Api &api, Write write);
    void receive(const char *data, size_t size, uint32_t now_ms);
    void release_idle(uint32_t now_ms); // Call regularly: an abandoned download must not block SD removal.
private:
    Api &api_;
    Write write_;
    serial::LineReader reader_;
    std::string line_;
    // A client repeats a request when the answer was damaged. Answer from here instead of
    // executing it again: starting a recording twice would otherwise report a conflict.
    static constexpr size_t CACHED_FRAME = 8192;
    std::string last_request_, last_frame_;
    // The file stays open between consecutive chunks: seeking to the end of a large file
    // follows its whole FAT chain and takes longer than sending a chunk.
    static constexpr uint32_t DOWNLOAD_IDLE_MS = 3000;
    std::unique_ptr<daq::FileReader> file_;
    std::string file_path_;
    uint64_t file_position_ = 0;
    uint32_t file_used_ms_ = 0;
    void process(const std::string &line, uint32_t now_ms);
    Response handle(Method method, const std::string &target, const std::string &body, uint32_t now_ms);
    Response next_chunk(Response response, const std::string &target, uint32_t now_ms);
};
}
