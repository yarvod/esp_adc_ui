#pragma once
#include "transport/serial_session.h"

namespace transport {
// API over the USB-UART bridge of the board. Works without Wi-Fi.
daq::Result start_serial_api(Api &api);
}
