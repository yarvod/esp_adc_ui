// clang++ -std=c++17 -Wall -Wextra -Werror -Iesp_adc/main tests/wifi_policy_test.cpp -o wifi_policy_test
#include "domain/radio_power.h"
#include "domain/wifi_policy.h"
#include <cassert>
#include <functional>
#include <iostream>
#include <vector>

using daq::RadioPower;
using daq::WifiPolicy;
using Action = WifiPolicy::Action;

// Runs the supervisor loop and records every action with its time.
struct Supervisor {
    struct Event { uint32_t at; Action action; };
    WifiPolicy policy;
    uint32_t now;
    unsigned clients = 0;
    std::vector<Event> events;
    std::function<void()> on_connect = [] {};
    Supervisor(bool station, bool fallback, uint32_t start = 0) : policy(station, fallback), now(start) { policy.started(now); }
    void run(uint32_t duration, uint32_t step = 100) {
        for (uint32_t passed = 0; passed < duration; passed += step, now += step) {
            const auto action = policy.poll(now, clients);
            if (action == Action::None) continue;
            events.push_back({now, action});
            if (action == Action::Connect) on_connect();
        }
    }
    std::vector<uint32_t> times(Action action) const {
        std::vector<uint32_t> result;
        for (const auto &event : events) if (event.action == action) result.push_back(event.at);
        return result;
    }
};
static std::vector<uint32_t> gaps(const std::vector<uint32_t> &times) {
    std::vector<uint32_t> result;
    for (size_t i = 1; i < times.size(); ++i) result.push_back(times[i] - times[i - 1]);
    return result;
}

static void test_backoff() {
    Supervisor wifi(true, false);
    wifi.on_connect = [&] { wifi.policy.disconnected(wifi.now); }; // The router is not found.
    wifi.run(130000);
    const auto attempts = wifi.times(Action::Connect);
    assert(attempts[0] == 0); // The first attempt is immediate.
    assert((gaps(attempts) == std::vector<uint32_t>{1000, 2000, 4000, 8000, 16000, 30000, 30000, 30000}));
    assert(wifi.events.size() == attempts.size()); // No fallback AP next to a configured one.

    // A connection resets the backoff.
    wifi.events.clear();
    wifi.on_connect = [&] { wifi.policy.associated(wifi.now); wifi.policy.online(wifi.now); };
    wifi.run(60000);
    assert(wifi.policy.is_online() && wifi.events.size() == 1);
    wifi.on_connect = [&] { wifi.policy.disconnected(wifi.now); };
    wifi.policy.disconnected(wifi.now);
    assert(!wifi.policy.is_online() && wifi.policy.retry_delay(0) == 1000);
    // Joining without an address is not a success.
    wifi.policy.poll(wifi.now + 1000, 0);
    wifi.policy.associated(wifi.now + 1000);
    wifi.policy.disconnected(wifi.now + 2000);
    assert(wifi.policy.retry_delay(0) == 2000);
}
static void test_busy_access_point() {
    Supervisor wifi(true, false);
    wifi.clients = 1;
    wifi.on_connect = [&] { wifi.policy.disconnected(wifi.now); };
    wifi.run(200000);
    // Two quick attempts, then scans leave the access point usable.
    assert((gaps(wifi.times(Action::Connect)) == std::vector<uint32_t>{1000, 2000, 60000, 60000, 60000}));
    // The clients leave: return to the normal schedule.
    wifi.events.clear();
    wifi.clients = 0;
    wifi.run(30000);
    assert(wifi.events.size() == 1 && wifi.events[0].action == Action::Connect);
}
static void test_timeouts() {
    // The driver reports nothing at all after connect().
    Supervisor wifi(true, false);
    wifi.run(19900);
    assert(wifi.events.size() == 1);
    wifi.run(200);
    assert(wifi.events.size() == 2 && wifi.events[1].action == Action::Disconnect && wifi.events[1].at == 20000);
    wifi.policy.disconnected(wifi.now); // The event caused by our own disconnect() counts once.
    assert(wifi.policy.retry_delay(0) == 1000);
    // Joined, but DHCP does not answer.
    wifi.on_connect = [&] { wifi.policy.associated(wifi.now); };
    wifi.run(21900);
    assert((wifi.times(Action::Connect) == std::vector<uint32_t>{0, 21000}));
    assert((wifi.times(Action::Disconnect) == std::vector<uint32_t>{20000, 41000}));
    assert(wifi.policy.retry_delay(0) == 2000);
    // The address is lost later: wait for DHCP again, then reconnect.
    wifi.on_connect = [&] { wifi.policy.associated(wifi.now); wifi.policy.online(wifi.now); };
    wifi.run(10000);
    assert(wifi.policy.is_online());
    wifi.events.clear();
    wifi.on_connect = [] {};
    const uint32_t lost = wifi.now;
    wifi.policy.address_lost(lost);
    assert(!wifi.policy.is_online());
    wifi.run(21100);
    assert((wifi.times(Action::Disconnect) == std::vector<uint32_t>{lost + 20000}));
    assert((wifi.times(Action::Connect) == std::vector<uint32_t>{lost + 21000}));
    wifi.policy.address_lost(wifi.now); // Not online: nothing to lose.
    assert(wifi.policy.poll(wifi.now, 0) == Action::None);
}
static void test_repeated_start() {
    // The driver repeats STA_START when an interface restarts, for example with the fallback AP.
    // Before the first start nothing happens.
    WifiPolicy stopped(true, true);
    assert(stopped.poll(100000, 0) == Action::None && !stopped.is_online());

    // Waiting: neither the delay nor its start changes.
    Supervisor wifi(true, false);
    wifi.on_connect = [&] { wifi.policy.disconnected(wifi.now); };
    wifi.run(15100); // Attempts at 0, 1, 3, 7 and 15 s.
    assert(wifi.events.size() == 5 && wifi.policy.retry_delay(0) == 16000);
    for (int i = 0; i < 10; ++i) {
        wifi.policy.started(wifi.now);
        assert(wifi.policy.retry_delay(0) == 16000);
        wifi.run(1000);
    }
    assert(wifi.events.size() == 5);
    wifi.on_connect = [] {};
    wifi.run(6000);
    assert(wifi.events.size() == 6 && wifi.events[5].at == 31000);

    // Connecting: no second connect(), and the timeout still counts from the attempt.
    for (int i = 0; i < 19; ++i) { wifi.policy.started(wifi.now); wifi.run(1000); }
    assert(wifi.events.size() == 6);
    wifi.run(1000);
    assert(wifi.events.size() == 7 && wifi.events[6].action == Action::Disconnect && wifi.events[6].at == 51000);
    assert(wifi.policy.retry_delay(0) == 30000);

    // Associated and online.
    wifi.on_connect = [&] { wifi.policy.associated(wifi.now); };
    wifi.run(30000);
    assert(wifi.events.size() == 8);
    wifi.policy.started(wifi.now);
    assert(wifi.policy.poll(wifi.now, 0) == Action::None);
    wifi.policy.online(wifi.now);
    wifi.policy.started(wifi.now);
    assert(wifi.policy.is_online());
    wifi.run(60000);
    assert(wifi.policy.is_online() && wifi.events.size() == 8);

    // It does not postpone the fallback AP either.
    Supervisor offline(true, true);
    offline.on_connect = [&] { offline.policy.disconnected(offline.now); };
    for (int i = 0; i < 35; ++i) { offline.policy.started(offline.now); offline.run(1000); }
    assert((offline.times(Action::StartFallbackAp) == std::vector<uint32_t>{30000}));
}
static void test_fallback() {
    Supervisor wifi(true, true);
    wifi.on_connect = [&] { wifi.policy.disconnected(wifi.now); };
    wifi.run(29900);
    assert(wifi.times(Action::StartFallbackAp).empty() && !wifi.policy.fallback_active());
    wifi.run(200);
    assert((wifi.times(Action::StartFallbackAp) == std::vector<uint32_t>{30000}) && wifi.policy.fallback_active());
    // Attempts to reach the router continue, with a client on the access point less often.
    wifi.run(40000);
    assert((wifi.times(Action::Connect) == std::vector<uint32_t>{0, 1000, 3000, 7000, 15000, 31000, 61000}));
    wifi.clients = 1;
    wifi.events.clear();
    wifi.run(180000);
    assert((gaps(wifi.times(Action::Connect)) == std::vector<uint32_t>{60000, 60000}));
    assert(wifi.times(Action::StartFallbackAp).empty()); // Started once.

    // The router returns: keep the access point while somebody uses it, and at least for 10 s.
    wifi.on_connect = [&] { wifi.policy.associated(wifi.now); wifi.policy.online(wifi.now); };
    wifi.run(60000);
    assert(wifi.policy.is_online());
    wifi.run(30000);
    assert(wifi.times(Action::StopFallbackAp).empty() && wifi.policy.fallback_active());
    wifi.clients = 0;
    wifi.events.clear();
    wifi.run(100);
    assert(wifi.events.size() == 1 && wifi.events[0].action == Action::StopFallbackAp && !wifi.policy.fallback_active());
    wifi.run(100000);
    assert(wifi.events.size() == 1);

    // The next outage counts its own 30 s and ends 10 s after the recovery.
    wifi.events.clear();
    wifi.on_connect = [&] { wifi.policy.disconnected(wifi.now); };
    const uint32_t lost = wifi.now;
    wifi.policy.disconnected(lost);
    wifi.run(32000);
    assert((wifi.times(Action::StartFallbackAp) == std::vector<uint32_t>{lost + 30000}));
    wifi.on_connect = [&] { wifi.policy.associated(wifi.now); wifi.policy.online(wifi.now); };
    wifi.run(60000);
    const uint32_t online = wifi.times(Action::Connect).back();
    assert((wifi.times(Action::StopFallbackAp) == std::vector<uint32_t>{online + 10000}));

    // A long connection attempt is not interrupted by the change of mode.
    Supervisor silent(true, true);
    silent.run(60000);
    const auto start = silent.times(Action::StartFallbackAp);
    assert(start.size() == 1 && start[0] >= 30000 && start[0] <= 50000);
    for (const uint32_t attempt : silent.times(Action::Connect)) assert(start[0] < attempt || start[0] >= attempt + 20000);
}
static void test_modes_and_overflow() {
    Supervisor access_point(false, false); // Mode "own".
    access_point.run(200000);
    assert(access_point.events.empty());
    // The millisecond counter wraps after 49.7 days.
    Supervisor wifi(true, true, UINT32_MAX - 5000);
    wifi.on_connect = [&] { wifi.policy.disconnected(wifi.now); };
    wifi.run(32000);
    assert((gaps(wifi.times(Action::Connect)) == std::vector<uint32_t>{1000, 2000, 4000, 8000, 16000}));
    assert((wifi.times(Action::StartFallbackAp) == std::vector<uint32_t>{UINT32_MAX - 5000 + 30000}));
}
static void test_radio_power() {
    // RTC memory holds garbage after power-on.
    for (const uint32_t garbage : std::vector<uint32_t>{0, 0xffffffff, 0xa5a5a5a5, daq::RADIO_POWER_MAGIC}) {
        RadioPower power{garbage, garbage, garbage, garbage, garbage};
        daq::radio_power_boot(power, false);
        assert(daq::radio_power_valid(power) && !power.level && !power.rapid && !power.brownouts);
        assert(daq::radio_allowed(power) && daq::radio_tx_power(power) == 52);
    }
    RadioPower power{};
    daq::radio_power_boot(power, false);
    // Every quick brownout lowers the power one step, the sixth one leaves the radio off.
    int8_t last = daq::radio_tx_power(power);
    for (uint32_t i = 1; i <= 8; ++i) {
        daq::radio_power_boot(power, true);
        const int8_t level = daq::radio_tx_power(power);
        assert(daq::radio_power_valid(power) && power.brownouts == i);
        assert(i < daq::RADIO_POWER_LEVELS ? level < last : level == last);
        assert(level >= 8 && level <= 84); // Accepted by esp_wifi_set_max_tx_power.
        assert(daq::radio_allowed(power) == (i < 6));
        last = level;
    }
    // Any other restart tries the radio again, at the lowest power, and keeps the counter for the user.
    daq::radio_power_boot(power, false);
    assert(daq::radio_allowed(power) && daq::radio_tx_power(power) == last && power.brownouts == 8);
    // Rare brownouts, each after a minute of stable work, never switch the radio off.
    for (int i = 0; i < 20; ++i) {
        daq::radio_power_boot(power, true);
        assert(daq::radio_allowed(power));
        daq::radio_power_stable(power);
        assert(daq::radio_power_valid(power));
    }
    static_assert(daq::RADIO_STABLE_MS == 60000, "Documented recovery time");
}

static void test_damaged_radio_power() {
    RadioPower power{};
    daq::radio_power_boot(power, true);
    // One damaged bit makes the whole record untrusted.
    for (int bit = 0; bit < 160; ++bit) {
        RadioPower damaged = power;
        uint32_t *words[] = {&damaged.magic, &damaged.level, &damaged.rapid, &damaged.brownouts, &damaged.check};
        *words[bit / 32] ^= 1U << bit % 32;
        assert(!daq::radio_power_valid(damaged));
    }
}

void test_failed_fallback() {
    WifiPolicy policy(true, true);
    policy.started(0);
    uint32_t now = 0;
    auto wait_for_fallback = [&](uint32_t limit) {
        for (const uint32_t end = now + limit; now < end; now += 100) {
            const auto action = policy.poll(now, 0);
            if (action == Action::StartFallbackAp) return true;
            if (action == Action::Connect) policy.disconnected(now);
        }
        return false;
    };
    assert(wait_for_fallback(60000) && now >= WifiPolicy::FALLBACK_AFTER_MS);
    policy.fallback_failed(now); // The driver refused: the access point must be requested again.
    assert(!policy.fallback_active());
    const uint32_t failed = now;
    assert(wait_for_fallback(90000) && now - failed >= WifiPolicy::FALLBACK_AFTER_MS);
    assert(policy.fallback_active());
}
int main() {
    test_backoff();
    test_busy_access_point();
    test_timeouts();
    test_repeated_start();
    test_fallback();
    test_failed_fallback();
    test_modes_and_overflow();
    test_radio_power();
    test_damaged_radio_power();
    std::cout << "Wi-Fi reconnect, fallback access point and radio power checks passed\n";
}
