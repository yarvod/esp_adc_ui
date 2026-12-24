#include "transport/serial_session.h"
#include "transport/http_protocol.h"
#include "board_config.h"
#include "cJSON.h"
#include "mbedtls/base64.h"
#include <algorithm>
#include <cmath>
#include <new>

namespace transport {
static Method method(const char *name) {
    const std::string text = name ? name : "";
    if (text == "GET") return Method::Get;
    if (text == "PUT") return Method::Put;
    if (text == "POST") return Method::Post;
    if (text == "DELETE") return Method::Delete;
    if (text == "OPTIONS") return Method::Options;
    return Method::Other;
}
SerialSession::SerialSession(Api &api, Write write)
    : api_(api), write_(write), reader_(board::SERIAL_RX_BUFFER) {}
void SerialSession::receive(const char *data, size_t size, uint32_t now_ms) {
    for (size_t i = 0; i < size; ++i)
        if (reader_.push(data[i], line_)) process(line_, now_ms);
}
void SerialSession::release_idle(uint32_t now_ms) {
    if (file_ && now_ms - file_used_ms_ >= DOWNLOAD_IDLE_MS) file_.reset();
}
Response SerialSession::handle(Method method, const std::string &target, const std::string &body, uint32_t now_ms) {
    uint64_t offset;
    const bool file_request = target.compare(0, 14, "/api/v1/files/") == 0;
    if (file_ && method == Method::Get && target.substr(0, target.find('?')) == file_path_ &&
        protocol::query_number(target, "offset", 0, offset) && offset == file_position_) {
        Response response;
        response.file = std::move(file_);
        response.offset = offset;
        return next_chunk(std::move(response), target, now_ms);
    }
    // Another file or position, or a command which may need the card for itself.
    if (file_request || method != Method::Get) file_.reset();
    auto response = api_.handle(method, target, body);
    return response.file ? next_chunk(std::move(response), target, now_ms) : std::move(response);
}
// Every chunk is a separate request, so monitoring and recording control interleave with a download,
// and a lost chunk costs one repetition instead of the whole file.
Response SerialSession::next_chunk(Response response, const std::string &target, uint32_t now_ms) {
    uint64_t length;
    if (!protocol::query_number(target, "length", board::SERIAL_CHUNK, length) || !length)
        return error_response(400, "invalid_argument", "length must be a positive integer");
    const uint64_t size = response.file->size();
    const size_t wanted = std::min<uint64_t>({length, board::SERIAL_CHUNK, size - response.offset});
    std::unique_ptr<unsigned char[]> data(new (std::nothrow) unsigned char[wanted + 1]);
    if (!data) return error_response(503, "busy", "Download buffer unavailable; retry later");
    size_t bytes = 0;
    while (bytes < wanted) {
        size_t count = 0;
        const auto result = response.file->read(reinterpret_cast<char *>(data.get()) + bytes, wanted - bytes, count);
        if (!result.ok() || !count) return error_response(500, "io_error", "SD read failed");
        bytes += count;
    }
    if (response.offset + bytes < size) {
        file_ = std::move(response.file);
        file_path_ = target.substr(0, target.find('?'));
        file_position_ = response.offset + bytes;
        file_used_ms_ = now_ms;
    }
    Response chunk;
    chunk.body = "{\"offset\":" + std::to_string(response.offset) + ",\"size\":" + std::to_string(size) + ",\"data\":\"";
    const size_t start = chunk.body.size();
    size_t encoded = 0;
    chunk.body.resize(start + 4 * ((bytes + 2) / 3) + 1); // mbedTLS also writes a terminating zero.
    if (mbedtls_base64_encode(reinterpret_cast<unsigned char *>(&chunk.body[start]), chunk.body.size() - start,
                              &encoded, data.get(), bytes) != 0)
        return error_response(500, "io_error", "Cannot encode file data");
    chunk.body.resize(start + encoded);
    chunk.body += "\"}";
    return chunk;
}
void SerialSession::process(const std::string &line, uint32_t now_ms) {
    std::string json;
    if (!serial::parse_frame(line, json)) return; // The client repeats a request without an answer.
    if (json == last_request_) {
        write_(last_frame_);
        return;
    }
    std::string body, target;
    double id;
    Method verb;
    {
        std::unique_ptr<cJSON, decltype(&cJSON_Delete)> request(
            cJSON_ParseWithLength(json.c_str(), json.size() + 1), cJSON_Delete);
        const auto *number = cJSON_GetObjectItemCaseSensitive(request.get(), "id");
        if (!cJSON_IsNumber(number) || number->valuedouble < 0 || number->valuedouble != std::floor(number->valuedouble)) return;
        id = number->valuedouble;
        verb = method(cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(request.get(), "method")));
        const char *path = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(request.get(), "path"));
        target = path ? path : "";
        if (const auto *item = cJSON_GetObjectItemCaseSensitive(request.get(), "body")) {
            std::unique_ptr<char, decltype(&cJSON_free)> text(cJSON_PrintUnformatted(item), cJSON_free);
            if (text) body = text.get();
        }
    }
    // Free the previous answer first: a file list and a file chunk are the largest allocations here.
    std::string().swap(last_frame_);
    last_request_.clear();
    auto response = handle(verb, target, body, now_ms);
    char prefix[64];
    snprintf(prefix, sizeof(prefix), "@{\"id\":%.0f,\"status\":%d,\"body\":", id, response.status);
    // Reuse the body: a second copy of a long file list may not fit into memory.
    std::string frame = std::move(response.body);
    if (frame.empty()) frame = "{}";
    frame.insert(0, prefix);
    frame += '}';
    serial::finish_frame(frame);
    write_(frame);
    if (frame.size() > CACHED_FRAME) return; // Only lists are that long; reading one again is harmless.
    last_frame_.swap(frame);
    last_request_.swap(json);
}
}
