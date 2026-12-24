#pragma once
#include "freertos/FreeRTOS.h"
#include <atomic>
#include <functional>
#include <string>
#include <vector>
// Tasks are only recorded. A test runs one itself on a fake tick counter and leaves its endless
// loop by throwing from fake_delay.
struct FakeTask { void (*run)(void *); std::string name; void *context; int priority, core; };
inline std::vector<FakeTask> fake_tasks;
inline std::atomic<TickType_t> fake_ticks{0};
inline std::function<void(TickType_t)> fake_delay;
inline TickType_t xTaskGetTickCount() { return fake_ticks; }
inline void vTaskDelay(TickType_t ticks) { if (fake_delay) fake_delay(ticks); }
inline int xTaskCreatePinnedToCore(void (*run)(void *), const char *name, int, void *context, int priority, void *, int core) {
    fake_tasks.push_back({run, name, context, priority, core});
    return pdPASS;
}
