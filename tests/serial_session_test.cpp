// USB requests through SerialSession, Api and the real DaqService, with fake hardware.
// Needs the cJSON sources of ESP-IDF; mbedTLS and FreeRTOS are replaced by tests/fakes.
//   CJSON=~/esp/esp-idf/components/json/cJSON
//   clang -w -c $CJSON/cJSON.c -o cJSON.o
//   clang++ -std=c++17 -Wall -Wextra -Werror -pthread -Itests/fakes -Iesp_adc/main -I$CJSON tests/serial_session_test.cpp
//     esp_adc/main/transport/serial_session.cpp esp_adc/main/transport/api.cpp
//     esp_adc/main/application/daq_service.cpp cJSON.o -o serial_session_test
#include "transport/serial_session.h"
#include "cJSON.h"
#include "ports.h"
#include <cassert>
#include <iostream>

using transport::Api;
using transport::SerialSession;

static std::vector<std::string> frames; // Written by the session.
static daq::SystemInfo system_info() { return {123456, "brownout", 2, 100000, 50000}; }

struct Answer {
    int status = 0;
    std::shared_ptr<cJSON> json;
    const cJSON *body() const { return cJSON_GetObjectItemCaseSensitive(json.get(), "body"); }
    std::string text(const char *key) const {
        const char *value = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(body(), key));
        return value ? value : "";
    }
    double number(const char *key) const { return cJSON_GetNumberValue(cJSON_GetObjectItemCaseSensitive(body(), key)); }
    bool flag(const char *key) const { return cJSON_IsTrue(cJSON_GetObjectItemCaseSensitive(body(), key)); }
    std::string code() const {
        const char *value = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(cJSON_GetObjectItemCaseSensitive(body(), "error"), "code"));
        return value ? value : "";
    }
};
static std::string frame(const std::string &json) {
    std::string result = "@" + json;
    serial::finish_frame(result);
    return result;
}
static std::string decode(const std::string &text) {
    static const std::string digits = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    assert(text.size() % 4 == 0);
    std::string result;
    unsigned group = 0, bits = 0;
    for (const char c : text) {
        if (c == '=') break;
        group = group << 6 | static_cast<unsigned>(digits.find(c));
        if ((bits += 6) >= 8) result += static_cast<char>(group >> (bits -= 8) & 0xff);
    }
    return result;
}

struct Rig {
    FakeAdc adc;
    FakeClock clock;
    FakeStorage card;
    FakeNetwork network;
    FakeConfigStore store;
    application::DaqService service{adc, clock, card, network, &store};
    Api api{service, system_info};
    SerialSession session{api, [](const std::string &frame) { frames.push_back(frame); }};
    uint32_t now = 0;
    int id = 0;

    size_t send(const std::string &bytes) { // Number of answers.
        const size_t before = frames.size();
        session.receive(bytes.data(), bytes.size(), now);
        return frames.size() - before;
    }
    static Answer parse(const std::string &frame, int id) {
        // Exactly one line with a valid checksum and valid JSON.
        assert(frame.find('\n') == frame.size() - 1);
        std::string json;
        assert(serial::parse_frame(frame.substr(0, frame.size() - 1), json));
        Answer answer;
        answer.json.reset(cJSON_ParseWithOpts(json.c_str(), nullptr, true), cJSON_Delete);
        assert(answer.json && answer.body());
        assert(cJSON_GetNumberValue(cJSON_GetObjectItemCaseSensitive(answer.json.get(), "id")) == id);
        answer.status = static_cast<int>(cJSON_GetNumberValue(cJSON_GetObjectItemCaseSensitive(answer.json.get(), "status")));
        return answer;
    }
    std::string next(const std::string &method, const std::string &path, const std::string &body = "") {
        return frame("{\"id\":" + std::to_string(++id) + ",\"method\":\"" + method + "\",\"path\":\"" + path + "\"" +
                     (body.empty() ? "" : ",\"body\":" + body) + "}");
    }
    Answer ask(const std::string &method, const std::string &path, const std::string &body = "") {
        assert(send(next(method, path, body)) == 1);
        return parse(frames.back(), id);
    }
    Answer chunk(const std::string &name, uint64_t offset, uint64_t length) {
        return ask("GET", "/api/v1/files/" + name + "?offset=" + std::to_string(offset) + "&length=" + std::to_string(length));
    }
    std::string add_file(const std::string &name, size_t size) {
        std::string bytes;
        for (size_t i = 0; i < size; ++i) bytes += static_cast<char>(i * 7 + i / 256);
        return card.raw[name] = bytes;
    }
};

static void test_requests() {
    Rig rig;
    auto answer = rig.ask("GET", "/api/v1/status");
    assert(answer.status == 200 && answer.text("device") == "esp_adc" && answer.number("api_version") == 1);
    assert(answer.text("reset_reason") == "brownout" && answer.number("brownouts") == 2 && answer.number("uptime_ms") == 123456);
    answer = rig.ask("GET", "/api/v1/adc");
    assert(answer.status == 503 && answer.code() == "not_ready");
    rig.service.collect_sample();
    answer = rig.ask("GET", "/api/v1/adc");
    assert(answer.status == 200 && answer.number("adc1_mv") == 200 && answer.number("timestamp_ms") == double(rig.clock.now));

    assert(rig.ask("GET", "/api/v1/missing").status == 404 && rig.ask("GET", "").status == 404);
    assert(rig.ask("POST", "/api/v1/status").status == 405 && rig.ask("PATCH", "/api/v1/status").status == 405);
    assert(rig.ask("OPTIONS", "/api/v1/status").status == 204);
    assert(rig.ask("PUT", "/api/v1/adc/gain", "{\"gain\":3}").number("gain") == 3 && rig.adc.value == 3);
    for (const std::string body : {"{\"gain\":9}", "{\"gain\":1.5}", "{\"gain\":\"1\"}", "{}"})
        assert(rig.ask("PUT", "/api/v1/adc/gain", body).code() == "invalid_argument");
    for (const std::string body : {"null", "[]", "1", "\"{}\""})
        assert(rig.ask("PUT", "/api/v1/adc/gain", body).code() == "invalid_json");
    assert(rig.adc.value == 3);
    assert(rig.ask("PUT", "/api/v1/rtc", "{\"utc\":\"2026-10-12T16:00:00\"}").text("utc") == "2026-10-12T16:00:00Z");
    assert(rig.ask("PUT", "/api/v1/rtc", "{\"utc\":\"yesterday\"}").status == 400);
    assert(rig.ask("GET", "/api/v1/config").number("sample_interval_ms") == 10);
    assert(rig.ask("PUT", "/api/v1/config", "{\"gain\":1}").status == 400);
    assert(rig.ask("GET", "/api/v1/wifi").text("ssid") == "esp");
}
static void test_damaged_requests() {
    Rig rig;
    const auto start = rig.next("POST", "/api/v1/recording/start", "{\"filename\":\"a.txt\"}");
    auto damaged = start;
    damaged[12] ^= 4;
    // No answer and no effect: the client repeats the request.
    assert(rig.send(damaged) == 0 && rig.card.data.empty());
    assert(rig.send(start.substr(0, 20) + "\n") == 0 && rig.send("I (1) boot\n") == 0);
    assert(rig.send(std::string(5000, '@') + "\n") == 0);
    assert(rig.send("noise\n" + start) == 1 && rig.parse(frames.back(), rig.id).status == 200 && rig.card.data.count("a.txt"));
    // A correct checksum around something that is not a request.
    for (const std::string json : {"{", "[]", "null", "{\"method\":\"GET\"}", "{\"id\":\"1\"}", "{\"id\":-1}", "{\"id\":1.5}"})
        assert(rig.send(frame(json)) == 0);
    // An answer needs only an id.
    assert(rig.send(frame("{\"id\":900}")) == 1 && rig.parse(frames.back(), 900).status == 404);
    // Bytes may arrive one at a time, and several requests at once.
    size_t answers = 0;
    for (const char c : rig.next("GET", "/api/v1/ip")) answers += rig.send(std::string(1, c));
    assert(answers == 1 && rig.parse(frames.back(), rig.id).text("ip") == "192.168.4.1");
    const auto first = rig.next("GET", "/api/v1/ip"), second = rig.next("GET", "/api/v1/recording");
    assert(rig.send(first + second) == 2 && rig.parse(frames.back(), rig.id).flag("recording"));
}
static void test_repeated_request() {
    Rig rig;
    const auto start = rig.next("POST", "/api/v1/recording/start", "{\"filename\":\"once.txt\"}");
    assert(rig.send(start) == 1 && rig.parse(frames.back(), rig.id).status == 200);
    const auto answer = frames.back();
    // The answer got lost: the same bytes return the same answer without executing anything.
    assert(rig.send(start) == 1 && frames.back() == answer);
    assert(rig.send(start + start) == 2 && frames.back() == answer && rig.card.data.size() == 1);
    // A damaged line in between does not matter, a new id does.
    assert(rig.send("@{\"id\"\n" + start) == 1 && frames.back() == answer);
    assert(rig.ask("POST", "/api/v1/recording/start", "{\"filename\":\"once.txt\"}").code() == "conflict");

    rig.clock.advance(10);
    rig.service.collect_sample();
    const auto stop = rig.next("POST", "/api/v1/recording/stop");
    assert(rig.send(stop) == 1 && rig.parse(frames.back(), rig.id).number("written") == 1);
    const auto remove = rig.next("DELETE", "/api/v1/files/once.txt");
    assert(rig.send(remove + remove) == 2 && rig.parse(frames.back(), rig.id).status == 200 && rig.card.data.empty());
    assert(rig.ask("DELETE", "/api/v1/files/once.txt").code() == "not_found");
}
static void test_recording() {
    Rig rig;
    auto answer = rig.ask("POST", "/api/v1/recording/start"); // Without a body the RTC names the file.
    assert(answer.status == 200 && answer.flag("recording") && answer.text("filename") == "data_20261012_153045_000.txt");
    const auto name = answer.text("filename");
    for (int i = 0; i < 5; ++i) { rig.clock.advance(10); rig.service.collect_sample(); }
    assert(rig.ask("DELETE", "/api/v1/files/" + name).code() == "conflict");
    assert(rig.ask("POST", "/api/v1/sd/unmount").code() == "conflict");
    rig.card.fail_write = true;
    assert(rig.ask("POST", "/api/v1/recording/stop").code() == "io_error");
    rig.card.fail_write = false;
    answer = rig.ask("POST", "/api/v1/recording/stop");
    assert(answer.status == 200 && !answer.flag("recording") && answer.number("written") == 5 && answer.number("dropped") == 0);
    assert(rig.ask("POST", "/api/v1/recording/start", "{\"filename\":\"../a\"}").code() == "invalid_argument");
    assert(rig.ask("POST", "/api/v1/recording/start", "{\"filename\":5}").code() == "invalid_argument");
    const auto files = rig.ask("GET", "/api/v1/files");
    const auto *item = cJSON_GetArrayItem(cJSON_GetObjectItemCaseSensitive(files.body(), "files"), 0);
    assert(item && cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(item, "name")) == name);
    answer = rig.ask("GET", "/api/v1/files/" + name);
    assert(decode(answer.text("data")) == rig.card.content(name) && !rig.card.readers);
}
static void test_file_list() {
    Rig rig;
    for (const int count : {0, 1, 2, 500}) {
        while (static_cast<int>(rig.card.raw.size()) < count)
            rig.add_file("data_20261012_153045_" + std::to_string(1000 + rig.card.raw.size()) + ".txt", rig.card.raw.size());
        const auto answer = rig.ask("GET", "/api/v1/files");
        const auto *files = cJSON_GetObjectItemCaseSensitive(answer.body(), "files");
        assert(answer.status == 200 && cJSON_IsArray(files) && cJSON_GetArraySize(files) == count);
        auto expected = rig.card.raw.begin();
        for (const cJSON *item = files->child; item; item = item->next, ++expected) {
            assert(cJSON_GetArraySize(item) == 2);
            assert(cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(item, "name")) == expected->first);
            assert(cJSON_GetNumberValue(cJSON_GetObjectItemCaseSensitive(item, "size")) == expected->second.size());
        }
    }
    rig.card.active = false;
    assert(rig.ask("GET", "/api/v1/files").code() == "not_ready");
}
static void test_download() {
    Rig rig;
    for (const size_t size : {size_t{0}, size_t{1}, size_t{2}, size_t{3}, size_t{board::SERIAL_CHUNK}, size_t{10000}}) {
        for (const uint64_t length : {uint64_t{1000000}, uint64_t{1000}, uint64_t{997}}) {
            const auto bytes = rig.add_file("file.bin", size);
            rig.card.opens = 0;
            std::string received;
            do {
                const auto answer = rig.chunk("file.bin", received.size(), length);
                assert(answer.status == 200 && answer.number("offset") == received.size() && answer.number("size") == size);
                const auto data = decode(answer.text("data"));
                assert(data.size() == std::min<uint64_t>({length, board::SERIAL_CHUNK, size - received.size()}));
                received += data;
                assert(rig.card.readers == (received.size() < size)); // Closed together with the last chunk.
            } while (received.size() < size);
            assert(received == bytes && rig.card.opens == 1);
        }
    }
    const std::string path = "/api/v1/files/file.bin";
    assert(rig.chunk("file.bin", 10000, 10).text("data").empty());
    assert(rig.chunk("file.bin", 10001, 10).code() == "invalid_argument");
    for (const std::string query : {"?length=0", "?length=x", "?offset=-1", "?offset="})
        assert(rig.ask("GET", path + query).code() == "invalid_argument");
    assert(rig.ask("GET", "/api/v1/files/missing.bin").code() == "not_found");
    assert(!rig.card.readers);
}
static void test_open_file() {
    Rig rig;
    const auto bytes = rig.add_file("a.bin", 9000);
    rig.add_file("b.bin", 9000);
    const auto open = [&] { // A download that has just sent its first 1000 bytes.
        rig.session.release_idle(rig.now += 10000);
        assert(!rig.card.readers);
        assert(rig.chunk("a.bin", 0, 1000).status == 200 && rig.card.readers == 1);
        rig.card.opens = 0;
    };
    // A repeated request is answered from the cache; the next chunk continues without a gap.
    open();
    const auto request = rig.next("GET", "/api/v1/files/a.bin?offset=1000&length=1000");
    assert(rig.send(request) == 1);
    const auto answer = frames.back();
    assert(rig.send(request) == 1 && frames.back() == answer && rig.send(request) == 1 && frames.back() == answer);
    assert(decode(rig.parse(answer, rig.id).text("data")) == bytes.substr(1000, 1000));
    assert(decode(rig.chunk("a.bin", 2000, 1000).text("data")) == bytes.substr(2000, 1000) && !rig.card.opens);
    // Monitoring between chunks does not close the file.
    rig.service.collect_sample();
    for (const std::string path : {"/api/v1/adc", "/api/v1/status", "/api/v1/files", "/api/v1/recording", "/api/v1/missing"})
        rig.ask("GET", path);
    assert(rig.card.readers == 1);
    assert(decode(rig.chunk("a.bin", 3000, 1000).text("data")) == bytes.substr(3000, 1000) && !rig.card.opens);
    // The same chunk under a new id, another position or another file: opened again, one reader at most.
    assert(decode(rig.chunk("a.bin", 3000, 1000).text("data")) == bytes.substr(3000, 1000) && rig.card.opens == 1);
    assert(decode(rig.chunk("a.bin", 7000, 1000).text("data")) == bytes.substr(7000, 1000) && rig.card.opens == 2);
    assert(rig.chunk("b.bin", 0, 1000).status == 200 && rig.card.opens == 3 && rig.card.readers == 1);
    assert(rig.chunk("missing.bin", 1000, 1000).status == 404 && !rig.card.readers);
    // A malformed chunk request releases the file as well.
    open();
    assert(rig.chunk("a.bin", 1000, 0).status == 400 && !rig.card.readers);

    // Commands that need the card for themselves.
    open();
    assert(rig.ask("POST", "/api/v1/sd/unmount").status == 200 && !rig.card.active);
    assert(rig.chunk("a.bin", 1000, 1000).code() == "not_ready");
    assert(rig.ask("POST", "/api/v1/sd/mount").status == 200);
    open();
    assert(rig.ask("DELETE", "/api/v1/files/a.bin").status == 200 && !rig.card.exists("a.bin"));
    assert(rig.chunk("a.bin", 1000, 1000).code() == "not_found");
    rig.add_file("a.bin", 9000);
    open();
    assert(rig.ask("POST", "/api/v1/recording/start").status == 200 && !rig.card.readers);
    assert(rig.ask("POST", "/api/v1/recording/stop").status == 200);

    // A read error closes the file, so that a repetition starts from a clean state.
    open();
    rig.card.fail_read = true;
    assert(rig.chunk("a.bin", 1000, 1000).code() == "io_error" && !rig.card.readers);
    rig.card.fail_read = false;
    assert(decode(rig.chunk("a.bin", 1000, 1000).text("data")) == bytes.substr(1000, 1000));

    // An abandoned download releases the card after 3 s without a chunk, also when the timer wraps.
    for (const uint32_t start : {rig.now + 10000, UINT32_MAX - 1000}) {
        rig.now = start - 10000;
        open();
        rig.session.release_idle(start + 2999);
        assert(rig.card.readers == 1);
        rig.now = start + 2999; // The next chunk starts the period again.
        assert(rig.chunk("a.bin", 1000, 1000).status == 200 && !rig.card.opens);
        rig.ask("GET", "/api/v1/adc"); // Monitoring does not.
        rig.session.release_idle(start + 5998);
        assert(rig.card.readers == 1);
        rig.session.release_idle(start + 5999);
        assert(!rig.card.readers);
        assert(decode(rig.chunk("a.bin", 2000, 1000).text("data")) == bytes.substr(2000, 1000) && rig.card.opens == 1);
    }
}

int main() {
    test_requests();
    test_damaged_requests();
    test_repeated_request();
    test_recording();
    test_file_list();
    test_download();
    test_open_file();
    std::cout << "USB request, recording and download checks passed\n";
}
