#include "transport/http_api.h"
#include "board_config.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/task.h"
#include "lwip/sockets.h"
#include <new>
#include <strings.h>

namespace transport {
static const char *status_text(int status) {
    switch (status) {
        case 200: return "200 OK";
        case 204: return "204 No Content";
        case 400: return "400 Bad Request";
        case 404: return "404 Not Found";
        case 405: return "405 Method Not Allowed";
        case 408: return "408 Request Timeout";
        case 409: return "409 Conflict";
        case 413: return "413 Content Too Large";
        case 503: return "503 Service Unavailable";
        default: return "500 Internal Server Error";
    }
}
// The server functions send every header separately. On a kept connection such small packets wait
// for each other's delayed acknowledgements, about 200 ms per response. Send the head as one piece.
static bool send_all(httpd_req_t *request, const char *data, size_t size) {
    while (size) {
        const int sent = httpd_send(request, data, size);
        if (sent <= 0) return false;
        data += sent;
        size -= sent;
    }
    return true;
}
static bool send_head(httpd_req_t *request, int status, const char *type, uint64_t length, bool close, const std::string &extra) {
    std::string head;
    head.reserve(384 + extra.size());
    head = std::string("HTTP/1.1 ") + status_text(status) + "\r\nContent-Type: " + type +
        "\r\nContent-Length: " + std::to_string(length) + "\r\nCache-Control: no-store\r\n" +
        (close ? "Connection: close\r\n" : "") +
        "Access-Control-Allow-Origin: *\r\n"
        "Access-Control-Allow-Methods: GET, PUT, POST, DELETE, OPTIONS\r\n"
        "Access-Control-Allow-Headers: Content-Type\r\n" + extra + "\r\n";
    return send_all(request, head.data(), head.size());
}
static bool send(httpd_req_t *request, const Response &response, bool close) {
    const std::string allow = response.allow ? std::string("Allow: ") + response.allow + "\r\n" : "";
    return send_head(request, response.status, "application/json", response.body.size(), close, allow) &&
        send_all(request, response.body.data(), response.body.size());
}
static bool send_file(httpd_req_t *request, const Response &response, bool close) {
    // The buffer belongs on the heap: on the stack it would enlarge every request of the worker.
    std::unique_ptr<char[]> buffer(new (std::nothrow) char[board::DOWNLOAD_CHUNK]);
    if (!buffer) return send(request, error_response(503, "busy", "Download buffer unavailable; retry later"), close);
    uint64_t remaining = response.file->size() - response.offset;
    if (!send_head(request, 200, "application/octet-stream", remaining, close,
                   "Content-Disposition: attachment; filename=\"" + response.filename + "\"\r\nX-File-Size: " +
                   std::to_string(response.file->size()) + "\r\nX-File-Offset: " + std::to_string(response.offset) +
                   "\r\nAccess-Control-Expose-Headers: X-File-Size, X-File-Offset\r\n")) return false;
    while (remaining) {
        size_t bytes = 0;
        const auto result = response.file->read(buffer.get(), board::DOWNLOAD_CHUNK, bytes);
        // The promised length cannot be sent any more: closing the connection tells the client.
        if (!result.ok() || !bytes || !send_all(request, buffer.get(), bytes)) return false;
        remaining -= bytes;
        taskYIELD();
    }
    return true;
}
static bool close_requested(httpd_req_t *request) {
    char value[16];
    return httpd_req_get_hdr_value_str(request, "Connection", value, sizeof(value)) == ESP_OK && !strcasecmp(value, "close");
}
static Method method(int value) {
    switch (value) {
        case HTTP_GET: return Method::Get;
        case HTTP_PUT: return Method::Put;
        case HTTP_POST: return Method::Post;
        case HTTP_DELETE: return Method::Delete;
        case HTTP_OPTIONS: return Method::Options;
        default: return Method::Other;
    }
}
static int closed_session_recv(httpd_handle_t, int, char *, size_t, int) {
    // Report intentional EOF to HTTPD when it reclaims a completed, shut-down
    // session. Calling lwIP recv instead would log ENOTCONN for every response.
    return 0;
}
static void wake_server(void *) {}
static esp_err_t opened(httpd_handle_t, int socket) {
    const int enabled = 1;
    setsockopt(socket, IPPROTO_TCP, TCP_NODELAY, &enabled, sizeof(enabled));
    return ESP_OK;
}

struct HttpApi::Work {
    httpd_req_t *request = nullptr;
    HttpApi *api = nullptr;
    std::string target, body;
};

esp_err_t HttpApi::accept(httpd_req_t *request) {
    auto &self = *static_cast<HttpApi *>(request->user_ctx);
    if (request->content_len > board::HTTP_MAX_BODY) {
        send(request, error_response(413, "body_too_large", "Maximum JSON body is 1024 bytes"), true);
        return ESP_FAIL;
    }
    std::unique_ptr<Work> work(new (std::nothrow) Work);
    if (!work) return ESP_FAIL;
    work->api = &self;
    work->target = request->uri;
    if (httpd_req_async_handler_begin(request, &work->request) != ESP_OK) return ESP_FAIL;
    Work *pointer = work.get();
    if (xQueueSend(self.queue_, &pointer, 0) != pdTRUE) {
        send(work->request, error_response(503, "busy", "HTTP work queue full; retry later"), true);
        httpd_req_async_handler_complete(work->request);
        return ESP_FAIL;
    }
    work.release();
    return ESP_OK;
}
void HttpApi::worker(void *context) {
    auto &self = *static_cast<HttpApi *>(context);
    UBaseType_t reported_free = board::HTTP_TASK_STACK_SIZE;
    while (true) {
        Work *pointer;
        if (xQueueReceive(self.queue_, &pointer, portMAX_DELAY) != pdTRUE) continue;
        std::unique_ptr<Work> work(pointer);
        const httpd_handle_t server = work->request->handle;
        const int socket = httpd_req_to_sockfd(work->request);
        const bool close = close_requested(work->request);
        if (!self.serve(*work, close) || close) {
            // Shut down while this async request still owns the session; the HTTP task
            // releases it after completion. No delayed close can target a reused fd.
            httpd_sess_set_recv_override(server, socket, closed_session_recv);
            shutdown(socket, SHUT_RDWR);
        }
        // Every asynchronous request must be completed, including send/read failures.
        httpd_req_async_handler_complete(work->request);
        // The server sleeps in select() without this session, which was busy until now.
        // Without a wake-up the next request on a kept connection would never be read.
        httpd_queue_work(server, wake_server, nullptr);
        const UBaseType_t free_stack = uxTaskGetStackHighWaterMark(nullptr);
        if (free_stack + 128 < reported_free) {
            ESP_LOGI("http", "Worker stack minimum free: %u bytes", static_cast<unsigned>(free_stack));
            reported_free = free_stack;
        }
    }
}
daq::Result HttpApi::start(int port) {
    queue_ = xQueueCreate(board::HTTP_QUEUE_LENGTH, sizeof(Work *));
    if (!queue_) return daq::failure(daq::Error::Io, "No memory for the HTTP queue");
    httpd_config_t config = HTTPD_DEFAULT_CONFIG();
    config.server_port = port;
    config.max_open_sockets = board::HTTP_MAX_CONNECTIONS;
    config.max_uri_handlers = 5;
    config.stack_size = board::HTTP_TASK_STACK_SIZE;
    config.lru_purge_enable = true;
    config.open_fn = opened;
    config.recv_wait_timeout = board::HTTP_TIMEOUT_SECONDS;
    config.send_wait_timeout = board::HTTP_TIMEOUT_SECONDS;
    // Clients that left without closing (lost Wi-Fi) must not occupy a connection.
    config.keep_alive_enable = true;
    config.keep_alive_idle = 10;
    config.keep_alive_interval = 5;
    config.keep_alive_count = 3;
    config.uri_match_fn = httpd_uri_match_wildcard;
    if (httpd_start(&server_, &config) != ESP_OK) return daq::failure(daq::Error::Io, "HTTP server did not start");
    for (auto method : {HTTP_GET, HTTP_PUT, HTTP_POST, HTTP_DELETE, HTTP_OPTIONS}) {
        httpd_uri_t route{};
        route.uri = "/*";
        route.method = method;
        route.handler = accept;
        route.user_ctx = this;
        if (httpd_register_uri_handler(server_, &route) != ESP_OK) return daq::failure(daq::Error::Io, "HTTP routes not registered");
    }
    for (int i = 0; i < board::HTTP_WORKERS; ++i)
        if (xTaskCreate(worker, "http_worker", board::HTTP_TASK_STACK_SIZE, this, 2, nullptr) != pdPASS)
            return daq::failure(daq::Error::Io, "No memory for HTTP workers");
    ESP_LOGI("http", "HTTP API listening on port %d with %d workers", port, board::HTTP_WORKERS);
    return {};
}
bool HttpApi::serve(Work &work, bool close) {
    auto *request = work.request;
    // Receiving a slow request body also belongs to a worker, never the HTTP accept task.
    work.body.resize(request->content_len);
    const int64_t deadline = esp_timer_get_time() + board::HTTP_TIMEOUT_SECONDS * 1000000LL;
    size_t offset = 0;
    while (offset < work.body.size()) {
        const int received = esp_timer_get_time() < deadline
            ? httpd_req_recv(request, &work.body[offset], work.body.size() - offset) : 0;
        if (received <= 0) {
            send(request, error_response(408, "request_timeout", "Incomplete JSON request body"), true);
            return false;
        }
        offset += received;
    }
    const auto response = api_.handle(method(request->method), work.target, work.body);
    return response.file ? send_file(request, response, close) : send(request, response, close);
}
}
