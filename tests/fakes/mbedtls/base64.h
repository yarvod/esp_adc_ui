#pragma once
#include <cstddef>
constexpr int MBEDTLS_ERR_BASE64_BUFFER_TOO_SMALL = -0x002A;
// Same contract as mbedTLS: needs room for a terminating zero, which is not counted in *written.
inline int mbedtls_base64_encode(unsigned char *out, size_t capacity, size_t *written, const unsigned char *data, size_t size) {
    static const char digits[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    *written = 0;
    if (!size) return 0;
    const size_t needed = (size + 2) / 3 * 4;
    if (!out || capacity < needed + 1) {
        *written = needed + 1;
        return MBEDTLS_ERR_BASE64_BUFFER_TOO_SMALL;
    }
    for (size_t i = 0; i < size; i += 3) {
        const unsigned b = i + 1 < size ? data[i + 1] : 0, c = i + 2 < size ? data[i + 2] : 0;
        const unsigned group = unsigned(data[i]) << 16 | b << 8 | c;
        *out++ = digits[group >> 18];
        *out++ = digits[group >> 12 & 63];
        *out++ = i + 1 < size ? digits[group >> 6 & 63] : '=';
        *out++ = i + 2 < size ? digits[group & 63] : '=';
    }
    *out = 0;
    *written = needed;
    return 0;
}
