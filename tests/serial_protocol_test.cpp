// clang++ -std=c++17 -Wall -Wextra -Werror -Iesp_adc/main tests/serial_protocol_test.cpp -o serial_protocol_test
// Frames and lines only; requests and downloads are covered by serial_session_test.cpp.
#include "transport/http_protocol.h"
#include "transport/serial_protocol.h"
#include <cassert>
#include <iostream>
#include <vector>

static std::string frame(const std::string &json) {
    std::string result = serial::FRAME_START + json;
    serial::finish_frame(result);
    return result;
}
static std::string line(const std::string &json) {
    auto result = frame(json);
    assert(result.back() == '\n');
    result.pop_back();
    return result;
}
// Everything the receiver accepts from a stream of bytes.
static std::vector<std::string> receive(serial::LineReader &reader, const std::string &bytes) {
    std::vector<std::string> result;
    std::string text, json;
    for (const char c : bytes)
        if (reader.push(c, text) && serial::parse_frame(text, json)) result.push_back(json);
    return result;
}
using Frames = std::vector<std::string>;

static void test_crc() {
    // Reference values from Python's zlib.crc32.
    assert(serial::crc32("123456789", 9) == 0xCBF43926);
    assert(serial::crc32("", 0) == 0 && serial::crc32("a", 1) == 0xE8B7BE43);
    std::string bytes;
    for (int i = 0; i < 256; ++i) bytes += static_cast<char>(i);
    assert(serial::crc32(bytes.data(), bytes.size()) == 0x29058C73);
    assert(frame("{\"id\":7,\"method\":\"GET\",\"path\":\"/api/v1/adc\"}") ==
           "@{\"id\":7,\"method\":\"GET\",\"path\":\"/api/v1/adc\"}*2930DA71\n");
}
static void test_frames() {
    std::string json;
    for (const std::string text : {"{}", "{\"id\":1}", "a*b@c*00000000", "\xd0\xa4 \"\\n\""}) {
        json.clear();
        assert(serial::parse_frame(line(text), json) && json == text);
    }
    assert(serial::parse_frame(line(std::string(100000, 'x')), json) && json.size() == 100000);

    // Any damaged bit, lost or doubled character makes a frame invalid and leaves the output alone.
    const auto good = line("{\"id\":12,\"method\":\"POST\",\"path\":\"/api/v1/recording/start\",\"body\":{}}");
    json = "untouched";
    for (size_t i = 0; i < good.size(); ++i) {
        for (int bit = 0; bit < 8; ++bit) {
            auto bad = good;
            bad[i] = static_cast<char>(bad[i] ^ 1 << bit);
            assert(!serial::parse_frame(bad, json));
        }
        auto lost = good, doubled = good;
        lost.erase(i, 1);
        doubled.insert(i, 1, good[i]);
        assert(!serial::parse_frame(lost, json) && !serial::parse_frame(doubled, json));
        assert(!serial::parse_frame(good.substr(0, i), json) && (!i || !serial::parse_frame(good.substr(i), json)));
    }
    for (const std::string text : {"", "@", "@*00000000", "I (315) main: started", "@{}*0000000", "@{}*0000000g", "{}*A3066962"})
        assert(!serial::parse_frame(text, json));
    assert(json == "untouched");
}
static void test_stream() {
    serial::LineReader reader(2048);
    const auto one = frame("{\"id\":1}"), two = frame("{\"id\":2}");
    // Log lines, empty lines and Windows line breaks between frames.
    assert((receive(reader, "I (315) main: started\n" + one + "\n\r\nW (400) network: *@*\r\n" + two) == Frames{"{\"id\":1}", "{\"id\":2}"}));
    assert((receive(reader, one.substr(0, one.size() - 1) + "\r\n") == Frames{"{\"id\":1}"}));
    // Arbitrary pieces.
    assert(receive(reader, one.substr(0, 5)).empty() && receive(reader, one.substr(5, 6)).empty());
    assert((receive(reader, one.substr(11) + two) == Frames{"{\"id\":1}", "{\"id\":2}"}));
    // An interrupted frame or noise costs only its own line.
    assert((receive(reader, one.substr(0, 9) + two + one) == Frames{"{\"id\":1}"}));
    assert((receive(reader, std::string("\0\xff\x80@", 4) + one + two) == Frames{"{\"id\":2}"}));
}
static void test_long_lines() {
    std::string text;
    serial::LineReader reader(16);
    const std::string fits(16, 'a');
    for (const char c : fits) assert(!reader.push(c, text));
    assert(reader.push('\n', text) && text == fits);
    // An oversized line is skipped as a whole: its tail must not be taken for a new line.
    const auto small = frame("{}");
    assert(receive(reader, std::string(17, 'b') + small).empty());
    assert((receive(reader, small) == Frames{"{}"}));
    assert((receive(reader, std::string(100000, 'c') + "\n" + small + small) == Frames{"{}", "{}"}));
    assert(!reader.push('\n', text) && !reader.push('\r', text) && !reader.push('\n', text));
}
static void test_query() {
    uint64_t value;
    const std::string path = "/api/v1/files/a.txt";
    assert(protocol::query_number(path, "offset", 5, value) && value == 5);
    assert(protocol::query_number(path + "?offset=0", "offset", 5, value) && value == 0);
    assert(protocol::query_number(path + "?length=7&offset=4294967296", "offset", 0, value) && value == 4294967296ULL);
    assert(protocol::query_number(path + "?offsets=3&offset", "offset", 1, value) && value == 1);
    assert(protocol::query_number(path + "?&&length=7&", "length", 0, value) && value == 7);
    for (const std::string bad : {"", "-1", "+1", "1.5", "0x10", " 1", "abc", "1234567890123456"})
        assert(!protocol::query_number(path + "?offset=" + bad, "offset", 0, value));
}

int main() {
    test_crc();
    test_frames();
    test_stream();
    test_long_lines();
    test_query();
    std::cout << "Serial frame, line and query checks passed\n";
}
