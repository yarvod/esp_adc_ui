#pragma once
#include <cstdint>
#include <cstdio>
#include <string>

// USB frames share the UART with ordinary log lines. One frame is one text line:
//   @{"id":7,"method":"GET","path":"/api/v1/adc"}*89ABCDEF\n
//   @{"id":7,"status":200,"body":{...}}*01234567\n
// The CRC-32 (the zlib one) covers the JSON between '@' and '*'. JSON escapes line breaks,
// therefore a damaged line is discarded and the next one is read correctly.
namespace serial {
constexpr char FRAME_START = '@';
inline uint32_t crc32(const char *data, size_t size) {
    uint32_t crc = 0xffffffffU;
    for (size_t i = 0; i < size; ++i) {
        crc ^= static_cast<uint8_t>(data[i]);
        for (int bit = 0; bit < 8; ++bit) crc = (crc >> 1) ^ (0xedb88320U & (0U - (crc & 1)));
    }
    return ~crc;
}
// Appends "*CRC\n" to a string which starts with '@'.
inline void finish_frame(std::string &frame) {
    char tail[11];
    snprintf(tail, sizeof(tail), "*%08lX\n", static_cast<unsigned long>(crc32(frame.data() + 1, frame.size() - 1)));
    frame += tail;
}
// Checks one line without its line break; returns false for logs and damaged frames.
inline bool parse_frame(const std::string &line, std::string &json) {
    if (line.size() < 11 || line[0] != FRAME_START || line[line.size() - 9] != '*') return false;
    uint32_t expected = 0;
    for (size_t i = line.size() - 8; i < line.size(); ++i) {
        const char c = line[i];
        const int digit = c >= '0' && c <= '9' ? c - '0' : c >= 'A' && c <= 'F' ? c - 'A' + 10 : -1;
        if (digit < 0) return false;
        expected = expected << 4 | static_cast<uint32_t>(digit);
    }
    const size_t size = line.size() - 10;
    if (crc32(line.data() + 1, size) != expected) return false;
    json = line.substr(1, size);
    return true;
}
class LineReader {
public:
    explicit LineReader(size_t limit) : limit_(limit) {}
    // Returns true when `line` holds a complete line. An oversized line is skipped entirely.
    bool push(char c, std::string &line) {
        if (c == '\n') {
            const bool complete = !overflow_ && !buffer_.empty();
            if (complete) line.swap(buffer_);
            buffer_.clear();
            overflow_ = false;
            return complete;
        }
        if (c == '\r' || overflow_) return false;
        if (buffer_.size() >= limit_) { overflow_ = true; return false; }
        buffer_ += c;
        return false;
    }
private:
    const size_t limit_;
    std::string buffer_;
    bool overflow_ = false;
};
}
