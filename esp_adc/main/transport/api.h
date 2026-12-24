#pragma once
#include "application/daq_service.h"
#include <memory>
#include <string>

namespace transport {
enum class Method { Get, Put, Post, Delete, Options, Other };

struct Response {
    int status = 200;
    std::string body;                          // JSON; empty for 204 and for files.
    const char *allow = nullptr;               // Set together with 405.
    std::unique_ptr<daq::FileReader> file;     // File download: the transport reads and closes it.
    std::string filename;
    uint64_t offset = 0;
};
Response error_response(int status, const char *code, const std::string &message);

// API v1 without a transport: HTTP and USB serial produce identical answers.
class Api {
public:
    Api(application::DaqService &service, daq::SystemInfo (*system)()) : service_(service), system_(system) {}
    Response handle(Method method, const std::string &target, const std::string &body);
private:
    application::DaqService &service_;
    daq::SystemInfo (*system_)();
};
}
