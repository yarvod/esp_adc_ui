#pragma once
#include <cstdint>

namespace daq {
// Decides when the station connects. No ESP-IDF calls, so the timing is covered by host tests.
//
// A failed attempt scans every channel. The ESP32 has one radio: while it scans, its own access
// point is off the air. Reconnecting in a tight loop therefore makes the access point unusable.
class WifiPolicy {
public:
    enum class Action { None, Connect, Disconnect, StartFallbackAp, StopFallbackAp };
    static constexpr uint32_t FIRST_RETRY_MS = 1000;
    static constexpr uint32_t MAX_RETRY_MS = 30000;
    static constexpr uint32_t BUSY_AP_RETRY_MS = 60000; // Someone works through our access point.
    static constexpr uint32_t CONNECT_TIMEOUT_MS = 20000;
    static constexpr uint32_t ADDRESS_TIMEOUT_MS = 20000;
    static constexpr uint32_t FALLBACK_AFTER_MS = 30000;
    static constexpr uint32_t FALLBACK_LINGER_MS = 10000;

    // station: connect to a router; fallback: no own access point is configured,
    // so provide one while the router is unavailable.
    WifiPolicy(bool station, bool fallback) : station_(station), fallback_(fallback) {}

    void started(uint32_t now) {
        if (state_ != State::Stopped) return; // The driver repeats this event when an interface restarts.
        state_ = State::Waiting;
        since_ = offline_since_ = now;
        failures_ = 0;
    }
    void associated(uint32_t now) { enter(State::Associated, now); }
    void online(uint32_t now) {
        failures_ = 0;
        enter(State::Online, now);
    }
    void address_lost(uint32_t now) {
        if (state_ != State::Online) return;
        offline_since_ = now;
        enter(State::Associated, now);
    }
    void disconnected(uint32_t now) {
        if (state_ == State::Waiting) return; // Already accounted for by a timeout.
        if (state_ == State::Online) offline_since_ = now;
        ++failures_;
        enter(State::Waiting, now);
    }
    Action poll(uint32_t now, unsigned access_point_clients) {
        if (!station_ || state_ == State::Stopped) return Action::None;
        const uint32_t elapsed = now - since_;
        switch (state_) {
            case State::Waiting:
                // Change the mode only between attempts.
                if (fallback_ && !fallback_active_ && now - offline_since_ >= FALLBACK_AFTER_MS) {
                    fallback_active_ = true;
                    return Action::StartFallbackAp;
                }
                if (elapsed < retry_delay(access_point_clients)) break;
                enter(State::Connecting, now);
                return Action::Connect;
            case State::Connecting:
                if (elapsed < CONNECT_TIMEOUT_MS) break;
                disconnected(now);
                return Action::Disconnect;
            case State::Associated: // Joined the router, but DHCP has not answered.
                if (elapsed < ADDRESS_TIMEOUT_MS) break;
                disconnected(now);
                return Action::Disconnect;
            case State::Online:
                if (fallback_active_ && !access_point_clients && elapsed >= FALLBACK_LINGER_MS) {
                    fallback_active_ = false;
                    return Action::StopFallbackAp;
                }
                break;
            case State::Stopped: break;
        }
        return Action::None;
    }
    void fallback_failed(uint32_t now) { // Try again after another FALLBACK_AFTER_MS.
        fallback_active_ = false;
        offline_since_ = now;
    }
    bool is_online() const { return state_ == State::Online; }
    bool fallback_active() const { return fallback_active_; }
    uint32_t retry_delay(unsigned access_point_clients) const {
        if (!failures_) return 0;
        const uint32_t shift = failures_ - 1 < 5 ? failures_ - 1 : 5;
        const uint32_t delay = FIRST_RETRY_MS << shift;
        // Two quick attempts cover a short dropout; after that keep the access point on the air.
        if (access_point_clients && failures_ > 2) return BUSY_AP_RETRY_MS;
        return delay < MAX_RETRY_MS ? delay : MAX_RETRY_MS;
    }
private:
    enum class State { Stopped, Waiting, Connecting, Associated, Online };
    void enter(State state, uint32_t now) { state_ = state; since_ = now; }
    const bool station_, fallback_;
    State state_ = State::Stopped;
    uint32_t since_ = 0, offline_since_ = 0, failures_ = 0;
    bool fallback_active_ = false;
};
}
