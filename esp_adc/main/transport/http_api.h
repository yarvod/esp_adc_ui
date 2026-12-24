#pragma once
#include "transport/api.h"
#include "esp_http_server.h"
#include "freertos/queue.h"

namespace transport {
class HttpApi {
public:
    explicit HttpApi(Api &api) : api_(api) {}
    daq::Result start(int port);
private:
    struct Work;
    Api &api_;
    httpd_handle_t server_ = nullptr;
    QueueHandle_t queue_ = nullptr;
    static esp_err_t accept(httpd_req_t *request);
    static void worker(void *context);
    bool serve(Work &work, bool close); // False: the connection cannot carry another request.
};
}
