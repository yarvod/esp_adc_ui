// clang++ -std=c++17 -Wall -Wextra -Werror -Iesp_adc/main tests/rtc_driver_test.cpp -o rtc_driver_test
#include "ds1302.h"
#include <array>
#include <cassert>
#include <iostream>
#include <vector>

// Emulate GPIO edges, including the read turnaround after command bit 7.
static std::array<uint8_t, 8> registers{0x45, 0x30, 0x15, 0x12, 0x10, 0x02, 0x26, 0x80};
static bool selected = false, clock_high = false, output = false, data = false;
static uint8_t command = 0, byte = 0;
static int bits = 0, read_bit = -1;
static std::vector<uint8_t> written;
static int charger = -1;

static void mode(int pin, bool value) { if (pin == rtc::DAT_PIN) output = value; }
static void write_pin(int pin, bool value) {
    if (pin == rtc::DAT_PIN) { data = value; return; }
    if (pin == rtc::RST_PIN) {
        if (value) {
            assert(!clock_high);
            selected = true;
            command = byte = 0;
            bits = 0;
            read_bit = -1;
            written.clear();
        } else if (selected) {
            if (command == 0x8e && written.size() == 1) registers[7] = written[0];
            if (command == 0x90 && written.size() == 1) charger = written[0];
            if (command == 0xbe && written.size() == 8 && !(registers[7] & 0x80)) {
                for (int i = 0; i < 8; ++i) registers[i] = written[i];
            }
            selected = false;
        }
        return;
    }
    if (pin != rtc::CLK_PIN) return;
    const bool rising = !clock_high && value, falling = clock_high && !value;
    clock_high = value;
    if (!selected) return;
    if (rising && (!command || !(command & 1))) {
        assert(output);
        byte |= static_cast<uint8_t>(data) << bits;
        if (++bits == 8) {
            if (!command) command = byte;
            else written.push_back(byte);
            bits = 0;
            byte = 0;
        }
    }
    if (falling && command == 0xbf) { assert(!output); ++read_bit; }
}
static int read_pin(int pin) {
    assert(pin == rtc::DAT_PIN && !output && selected && read_bit >= 0);
    return (registers[(read_bit / 8) % 8] >> (read_bit % 8)) & 1;
}
static void delay_us(uint32_t) {}

// Emulated time: the DS1302 shows rtc_ms, the ESP timer is an ordinary millisecond counter.
constexpr uint64_t START = 1791819045000ULL; // 2026-10-12T15:30:45Z
constexpr uint32_t SAMPLE_MS = 10;
static void show(uint64_t rtc_ms) {
    const auto c = rtc::calendar(rtc_ms / 1000);
    const auto bcd = [](int n) { return static_cast<uint8_t>(n / 10 * 16 + n % 10); };
    registers = {bcd(c.second), bcd(c.minute), bcd(c.hour), bcd(c.day), bcd(c.month),
                 static_cast<uint8_t>((rtc_ms / 86400000 + 4) % 7 + 1), bcd(c.year - 2000), 0x80};
}
static uint64_t distance(uint64_t a, uint64_t b) { return a > b ? a - b : b - a; }
// A good read: only the decoded second reaches the clock.
static void observe(rtc::Clock &clock, uint64_t rtc_ms, uint64_t now) { clock.observe(true, rtc_ms / 1000, now, now); }
// Lock to the second edges, then return the current ESP time.
static uint64_t running_clock(rtc::Clock &clock, uint32_t poll_ms) {
    uint64_t now = 0;
    for (; now < 2500; now += poll_ms) observe(clock, START + 370 + now, now);
    return now;
}

static void test_driver() {
    rtc::Calendar c;
    assert(rtc::parse("2024-02-29T23:59:59", c));
    assert(!rtc::parse("2023-02-29T23:59:59", c));
    assert(!rtc::parse("2026-10-12T24:00:00", c));
    assert(!rtc::parse("2100-01-01T00:00:00", c));
    assert(!rtc::parse("2026-10-12T12:00:00junk", c));
    assert(!rtc::parse("2026-10-12 12:00:00", c));
    assert(!rtc::parse("2026-10-12T-1:00:00", c));
    for (int year = 2000; year <= 2099; ++year) {
        for (int month = 1; month <= 12; ++month) {
            for (int day = 1; day <= rtc::days_in_month(year, month); ++day) {
                rtc::Calendar expected{year, month, day, 23, 59, 59};
                auto actual = rtc::calendar(rtc::epoch_seconds(expected));
                assert(actual.year == year && actual.month == month && actual.day == day);
                assert(actual.hour == 23 && actual.minute == 59 && actual.second == 59);
            }
        }
    }
    assert(rtc::epoch_seconds({2000, 1, 1, 0, 0, 0}) == 946684800ULL);
    assert(rtc::epoch_seconds({2040, 2, 29, 12, 0, 0}) == 2214129600ULL);
    rtc::Ds1302 device(mode, write_pin, read_pin, delay_us);
    device.begin();
    assert(charger == 0 && registers[7] == 0x80);
    assert(device.read(c) && c.year == 2026 && c.hour == 15 && c.second == 45);
    registers[2] = 0x92; // midnight in 12-hour format
    assert(device.read(c) && c.hour == 0);
    registers[2] = 0xb2; // noon
    assert(device.read(c) && c.hour == 12);
    registers[0] = 0x80;
    assert(!device.read(c)); // halted oscillator
    registers.fill(0xff);
    assert(!device.read(c)); // disconnected data line
    assert(device.set({2040, 2, 29, 12, 0, 0}));
    assert(charger == 0 && registers[7] == 0x80 && registers[2] == 0x12);
}
static void test_clock() {
    rtc::Ds1302 device(mode, write_pin, read_pin, delay_us);
    device.begin();
    assert(device.set({2040, 2, 29, 12, 0, 0}));
    rtc::Clock clock(device);
    assert(clock.timestamp(50) == 0); // Not read yet.
    clock.refresh(100);
    clock.refresh(100);
    const uint64_t base = 2214129600000ULL;
    assert(clock.timestamp(100) == base);
    assert(clock.timestamp(125) == base + 25);
    clock.refresh(1099);
    assert(clock.timestamp(1099) == base + 999);
    registers[0] = 1;
    clock.refresh(1110);
    // The second changed between the reads at 1099 and 1110: the running clock agrees, so it does not jump.
    assert(clock.timestamp(1110) == base + 1010);
    assert(clock.timestamp(1120) == base + 1020);
    // The DS1302 stops or disconnects: the ESP timer carries on, but not forever.
    clock.refresh(2700);
    assert(clock.timestamp(2700) == base + 2600);
    registers.fill(0xff);
    clock.refresh(2800);
    assert(clock.timestamp(2800) == base + 2700);
    assert(clock.timestamp(1110 + rtc::Clock::HOLDOVER_MS) == base + 1010 + rtc::Clock::HOLDOVER_MS);
    assert(clock.timestamp(1111 + rtc::Clock::HOLDOVER_MS) == 0);
    // Without a first second edge the oscillator may be stopped, so the time is not trusted for long.
    assert(clock.set({2026, 10, 12, 15, 30, 45}, 3000));
    assert(clock.timestamp(3000) == START);
    assert(clock.timestamp(3000 + rtc::Clock::UNCONFIRMED_MS) != 0);
    assert(clock.timestamp(3001 + rtc::Clock::UNCONFIRMED_MS) == 0);
    for (uint64_t now = 3020; now < 8000; now += 20) clock.refresh(now);
    assert(clock.timestamp(8000) == 0); // Still reads the same second.
    assert(!clock.set({2026, 2, 29, 0, 0, 0}, 9000) && clock.timestamp(9000) == 0);
}
static void test_monotonic() {
    // Both crystals are off by up to 100 ppm in either direction.
    rtc::Ds1302 device(mode, write_pin, read_pin, delay_us);
    for (const uint32_t poll : {10, 20, 30, 50, 70, 100, 200}) {
        for (const int ppm : {-100, 0, 100}) {
            rtc::Clock clock(device);
            uint64_t last = 0;
            for (uint64_t now = 0; now < 300000; now += SAMPLE_MS) {
                const uint64_t rtc_ms = START + 370 + now + static_cast<int64_t>(now) * ppm / 1000000;
                if (now % poll == 0) observe(clock, rtc_ms, now);
                const uint64_t timestamp = clock.timestamp(now);
                assert(timestamp > last || (!timestamp && now < poll)); // The first read may wait for a second one.
                if (now > 1100) assert(distance(timestamp, rtc_ms) <= poll + 1);
                last = timestamp;
            }
        }
    }
}
static void test_step() {
    // Somebody else set the DS1302, or it lost power: follow it once it keeps ticking.
    rtc::Ds1302 device(mode, write_pin, read_pin, delay_us);
    for (const int64_t step : {3600000LL, -3600000LL, 5000LL, -5000LL, 2000LL, 365LL * 86400000}) {
        for (const uint32_t poll : {20, 100}) {
            rtc::Clock clock(device);
            const uint64_t changed = running_clock(clock, poll);
            for (uint64_t now = changed; now < changed + 6000; now += SAMPLE_MS) {
                const uint64_t rtc_ms = START + 370 + now + step;
                if (now % poll == 0) observe(clock, rtc_ms, now);
                const uint64_t timestamp = clock.timestamp(now);
                if (now < changed + rtc::Clock::STEP_CONFIRM_MS) assert(timestamp && distance(timestamp, rtc_ms - step) <= poll);
                if (now > changed + 4000) assert(distance(timestamp, rtc_ms) <= poll);
            }
        }
    }
}
static void test_holdover() {
    rtc::Ds1302 device(mode, write_pin, read_pin, delay_us);
    for (const bool disconnected : {false, true}) {
        rtc::Clock clock(device);
        const uint64_t lost = running_clock(clock, 20), rtc_ms = START + 370 + lost;
        uint64_t last = clock.timestamp(lost - 1), now = lost;
        for (; now < lost + rtc::Clock::HOLDOVER_MS - 1000; now += SAMPLE_MS) {
            if (disconnected) registers.fill(0xff);
            else show(rtc_ms); // Oscillator stopped, registers still readable.
            clock.refresh(now);
            const uint64_t timestamp = clock.timestamp(now);
            assert(timestamp > last && distance(timestamp, START + 370 + now) <= 20);
            last = timestamp;
        }
        assert(clock.timestamp(lost + rtc::Clock::HOLDOVER_MS + 1) == 0);
        // The module answers again, with the right time.
        now = lost + 90000;
        for (const uint64_t end = now + 3000; now < end; now += 20) observe(clock, START + 370 + now, now);
        assert(distance(clock.timestamp(now), START + 370 + now) <= 20);
    }
}
static void test_preempted_reads() {
    // The sampling task interrupts every read for 5-30 ms, before or after the DS1302 latches its registers.
    // Such a read is only less precise: the clock never runs ahead, never steps back and never jumps.
    rtc::Ds1302 device(mode, write_pin, read_pin, delay_us);
    uint32_t random = 7;
    const auto next = [&](uint32_t limit) { random = random * 1664525U + 1013904223U; return (random >> 8) % limit; };
    for (const uint32_t poll : {20, 50, 100, 200}) {
        for (int run = 0; run < 20; ++run) {
            rtc::Clock clock(device);
            const uint64_t phase = START + next(1000);
            uint64_t started = 0, latched = next(30), finished = latched + 5, last = 0, last_lag = 0;
            for (uint64_t now = 0; now < 60000; ++now) {
                if (now == finished) {
                    clock.observe(true, (phase + latched) / 1000, started, finished);
                    started = finished + poll;
                    const uint32_t delay = 5 + next(26);
                    latched = started + next(delay + 1);
                    finished = started + delay;
                }
                if (now % SAMPLE_MS || now < 1100 + 2 * poll) continue; // After the first edge.
                const uint64_t timestamp = clock.timestamp(now), rtc_ms = phase + now;
                assert(timestamp > last && timestamp <= rtc_ms);
                const uint64_t lag = rtc_ms - timestamp;
                assert(lag <= poll + 2 * 30);
                if (last) assert(lag <= last_lag && last_lag - lag <= poll + 2 * 30);
                last = timestamp;
                last_lag = lag;
            }
        }
    }
}
static void test_random_noise() {
    // Every twentieth read is damaged, for ten minutes.
    rtc::Ds1302 device(mode, write_pin, read_pin, delay_us);
    rtc::Clock clock(device);
    uint32_t random = 1;
    const auto next = [&] { random = random * 1664525U + 1013904223U; return random >> 8; };
    uint64_t now = running_clock(clock, 20), last = clock.timestamp(now - 1);
    for (const uint64_t end = now + 600000; now < end; now += SAMPLE_MS) {
        const uint64_t rtc_ms = START + 370 + now;
        if (now % 20 == 0) {
            if (next() % 20) observe(clock, rtc_ms, now);
            else {
                show(rtc_ms);
                switch (next() % 5) {
                    case 0: { const int bit = next() % 64; registers[bit / 8] ^= 1 << bit % 8; break; } // Flipped bit.
                    case 1: registers[next() % 7] = 0x1f; break;            // Invalid BCD.
                    case 2: registers[1 + next() % 2] = next() % 10; break; // Another minute or hour.
                    case 3: registers.fill(next() % 2 ? 0 : 0xff); break;   // Stuck line.
                    case 4: registers[0] ^= 1; break;                       // Neighbouring second.
                }
                clock.refresh(now);
            }
        }
        const uint64_t timestamp = clock.timestamp(now);
        assert(timestamp > last && distance(timestamp, rtc_ms) <= 20);
        last = timestamp;
    }
}
static void test_single_noisy_read() {
    // Every bit of the DS1302 burst, flipped once at every moment of an odd and an even second.
    rtc::Ds1302 device(mode, write_pin, read_pin, delay_us);
    int failures = 0;
    for (const uint32_t poll : {10, 20, 100, 200}) {
        rtc::Clock clean(device);
        const uint64_t start = running_clock(clean, poll);
        for (uint64_t noisy_at = start; noisy_at < start + 2000; noisy_at += poll) {
            for (int bit = 0; bit < 64; ++bit) {
                rtc::Clock clock = clean;
                uint64_t last = clock.timestamp(noisy_at - 1);
                for (uint64_t now = noisy_at; now < noisy_at + 1200; now += SAMPLE_MS) {
                    const uint64_t rtc_ms = START + 370 + now;
                    if (now == noisy_at) {
                        show(rtc_ms);
                        registers[bit / 8] ^= 1 << bit % 8;
                        clock.refresh(now);
                    } else if (now % poll == 0) observe(clock, rtc_ms, now);
                    const uint64_t timestamp = clock.timestamp(now);
                    if (timestamp <= last || distance(timestamp, rtc_ms) > poll) {
                        if (++failures <= 5)
                            std::cerr << "Poll " << poll << " ms: register " << bit / 8 << " bit " << bit % 8 << " flipped at second "
                                      << (START + 370 + noisy_at) % 60000 / 1000.0 << "; " << now - noisy_at << " ms later the clock is "
                                      << static_cast<int64_t>(timestamp - rtc_ms) << " ms off and advanced by "
                                      << static_cast<int64_t>(timestamp - last) << " ms\n";
                        break;
                    }
                    last = timestamp;
                }
            }
            observe(clean, START + 370 + noisy_at, noisy_at);
        }
    }
    if (failures) std::cerr << failures << " single noisy reads moved or froze the clock\n";
    assert(!failures);
}

static void test_noisy_start() {
    // The very first read after a reset is damaged: an interrupted recording must not continue with a wrong date.
    rtc::Ds1302 device(mode, write_pin, read_pin, delay_us);
    for (int bit = 0; bit < 64; ++bit) {
        for (const uint64_t noisy_at : {0, 40}) {
            rtc::Clock clock(device);
            for (uint64_t now = 0; now < 5000; now += SAMPLE_MS) {
                const uint64_t rtc_ms = START + 370 + now;
                if (now == noisy_at) {
                    show(rtc_ms);
                    registers[bit / 8] ^= 1 << bit % 8;
                    clock.refresh(now);
                } else if (now % 20 == 0) observe(clock, rtc_ms, now);
                const uint64_t timestamp = clock.timestamp(now);
                assert(!timestamp || distance(timestamp, rtc_ms) <= 1000); // Seconds are not aligned yet.
                if (now > 3000) assert(distance(timestamp, rtc_ms) <= 20);
            }
        }
    }
}

int main() {
    test_driver();
    test_clock();
    test_step();
    test_holdover();
    test_preempted_reads();
    test_monotonic();
    test_single_noisy_read();
    test_random_noise();
    test_noisy_start();
    std::cout << "RTC driver, calendar and noise checks passed\n";
}
