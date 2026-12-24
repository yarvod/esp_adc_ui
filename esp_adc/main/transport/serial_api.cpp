#include "transport/serial_api.h"
#include "board_config.h"
#include "driver/uart.h"
#include "driver/uart_vfs.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "platform/mutex.h"
#include "freertos/task.h"
#include <algorithm>
#include <cstdarg>
#include <cstdio>

namespace transport {
constexpr uart_port_t PORT = UART_NUM_0;
static platform::Mutex *output = nullptr;
static bool line_open = false; // The last log fragment did not end with a line break.

static int write_log(const char *format, va_list arguments) {
    static char text[256]; // Guarded by `output`; keeps small task stacks free.
    platform::Lock lock(*output);
    const int length = vsnprintf(text, sizeof(text), format, arguments);
    if (length <= 0) return length;
    size_t size = std::min<size_t>(length, sizeof(text) - 1);
    if (static_cast<size_t>(length) > size) text[size - 1] = '\n';
    uart_write_bytes(PORT, text, size);
    line_open = text[size - 1] != '\n';
    return length;
}
static void write_frame(const std::string &frame) {
    platform::Lock lock(*output);
    if (line_open) uart_write_bytes(PORT, "\n", 1);
    line_open = false;
    uart_write_bytes(PORT, frame.data(), frame.size());
}
static void serve(void *context) {
    static SerialSession session(*static_cast<Api *>(context), write_frame);
    static char data[256];
    while (true) {
        // Wait for one byte, then take whatever has arrived: no fixed delay per request.
        const int first = uart_read_bytes(PORT, data, 1, pdMS_TO_TICKS(1000));
        const auto now = static_cast<uint32_t>(esp_timer_get_time() / 1000);
        session.release_idle(now);
        if (first != 1) continue;
        size_t available = 0;
        uart_get_buffered_data_len(PORT, &available);
        const int more = available ? uart_read_bytes(PORT, data + 1, std::min(available, sizeof(data) - 1), 0) : 0;
        session.receive(data, 1 + std::max(more, 0), now);
    }
}
daq::Result start_serial_api(Api &api) {
    static platform::Mutex mutex;
    output = &mutex;
    // Pins stay as configured for the console: UART0 on GPIO1/GPIO3, wired to the USB bridge.
    uart_wait_tx_idle_polling(PORT);
    if (uart_driver_install(PORT, board::SERIAL_RX_BUFFER, board::SERIAL_TX_BUFFER, 0, nullptr, 0) != ESP_OK ||
        uart_set_baudrate(PORT, board::SERIAL_BAUDRATE) != ESP_OK)
        return daq::failure(daq::Error::Io, "USB serial driver did not start");
    uart_vfs_dev_use_driver(PORT);
    // Logs come from many tasks; writing them under the same lock keeps API frames intact.
    esp_log_set_vprintf(write_log);
    if (xTaskCreate(serve, "usb_api", board::HTTP_TASK_STACK_SIZE, &api, 3, nullptr) != pdPASS)
        return daq::failure(daq::Error::Io, "No memory for the USB API");
    ESP_LOGI("usb", "API v1 available on USB serial at %d baud", board::SERIAL_BAUDRATE);
    return {};
}
}
