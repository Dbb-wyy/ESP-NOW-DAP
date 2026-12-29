// SPDX-License-Identifier: Apache-2.0
#pragma once
#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include <string.h>

enum {
    WL_HELLO = 0, WL_PING, WL_PONG, WL_SERIAL, WL_CONTROL, WL_DAP, WL_SERIAL_ACK,
#if defined(CONFIG_WLINK_DAP_192)
    WL_VERSION = 6, WL_DAP_LIMIT = 192,
#elif defined(CONFIG_WLINK_DAP_128)
    WL_VERSION = 5, WL_DAP_LIMIT = 128,
#else
    WL_VERSION = 4, WL_DAP_LIMIT = 64,
#endif
    WL_RESUME = 0x80,
    WL_HEADER = 28, WL_MTU = 250, WL_PAYLOAD = WL_MTU - WL_HEADER,
    WL_HOST = 1, WL_SLAVE = 2
};
_Static_assert(WL_DAP_LIMIT <= WL_PAYLOAD, "DAP payload must fit in a single wireless frame");

typedef struct {
    uint8_t type, role, sub;
    uint16_t size;
    uint64_t sender, receiver;
    uint32_t id;
} wl_header_t;

static inline bool wl_valid(const wl_header_t *h)
{
    if (!h->sender || !h->id || (h->role != WL_HOST && h->role != WL_SLAVE) ||
        (h->type != WL_CONTROL && h->type != WL_SERIAL && h->type != WL_PONG && h->sub) || h->size > WL_PAYLOAD) return false;
    if (h->type == WL_HELLO) return !h->size && !h->receiver;
    if (!h->receiver) return false;
    switch (h->type) {
    case WL_PING: return !h->size;
    case WL_PONG: return !h->size && h->sub <= 1;
    case WL_SERIAL: return h->size > 0 && !(h->sub & ~WL_RESUME);
    case WL_CONTROL:
        return h->role == WL_HOST && (((h->sub & ~WL_RESUME) == 0 && h->size == 4) ||
                                      ((h->sub & ~WL_RESUME) == 1 && h->size == 2) ||
                                      ((h->sub & ~WL_RESUME) == 2 && h->size == 1));
    case WL_SERIAL_ACK: return !h->size;
    case WL_DAP: return h->size > 0 && h->size <= WL_DAP_LIMIT;
    default: return false;
    }
}

static inline void wl_put(uint8_t *p, uint64_t value, unsigned length)
{
    for (unsigned i = 0; i < length; i++) p[i] = (uint8_t)(value >> (8 * i));
}
static inline uint64_t wl_get(const uint8_t *p, unsigned length)
{
    uint64_t v = 0;
    for (unsigned i = 0; i < length; i++) v |= (uint64_t)p[i] << (8 * i);
    return v;
}
static inline void wl_encode(uint8_t *p, const wl_header_t *h)
{
    p[0] = 0xd2;
    p[1] = 0;   /* V1 rejects role NONE before learning a peer. */
    p[2] = WL_VERSION;
    p[3] = h->type;
    p[4] = h->role;
    p[5] = h->sub;
    wl_put(p + 6, h->size, 2);
    wl_put(p + 8, h->sender, 8);
    wl_put(p + 16, h->receiver, 8);
    wl_put(p + 24, h->id, 4);
}
static inline bool wl_decode(wl_header_t *h, const uint8_t *p, size_t n, uint8_t own_role)
{
    if (n < WL_HEADER || n > WL_MTU || p[0] != 0xd2 || p[1] || p[2] != WL_VERSION ||
        p[4] == own_role || wl_get(p + 6, 2) != n - WL_HEADER) return false;
    *h = (wl_header_t){p[3], p[4], p[5], n - WL_HEADER, wl_get(p + 8, 8),
                       wl_get(p + 16, 8), wl_get(p + 24, 4)};
    return wl_valid(h);
}
/* Only discovery may use broadcast. A peer is not authorized by a HELLO. */
static inline bool wl_route(const wl_header_t *h, const uint8_t *src, const uint8_t *dst,
                            const uint8_t *own, const uint8_t *peer, uint32_t group)
{
    static const uint8_t all[6] = {255, 255, 255, 255, 255, 255};
    if ((src[0] & 1) || !memcmp(src, own, 6) || (peer && memcmp(src, peer, 6))) return false;
    if (h->type == WL_HELLO) return h->id == group && !memcmp(dst, all, 6);
    return peer && !memcmp(dst, own, 6);
}
static inline bool wl_live(uint32_t generation, uint32_t now, uint32_t stamp, uint32_t timeout)
{
    return generation && now - stamp < timeout;
}
typedef struct {
    uint64_t local, remote, candidate;
    uint32_t challenge;
    bool confirmed;
} wl_session_t;
static inline bool wl_accept_pong(wl_session_t *s, const wl_header_t *h)
{
    if (h->type != WL_PONG || h->receiver != s->local || !s->challenge ||
        h->id != s->challenge || h->sender != s->candidate) return false;
    /* Even a first PONG proves the sender's boot identity, but it does
     * not guarantee the peer has received a PONG of its own yet. */
    s->confirmed = h->sub == 1;
    s->remote = h->sender;
    s->challenge = 0;
    return true;
}
static inline bool wl_data_matches(const wl_session_t *s, const wl_header_t *h)
{
    return s->remote && h->type >= WL_SERIAL && h->receiver == s->local &&
           h->sender == s->remote;
}
typedef struct { unsigned index, good, bad; } wl_rate_t;
static inline unsigned wl_rate_update(wl_rate_t *r, bool success)
{
    static const unsigned rates[] = {1, 6, 12, 24};
    if (success) {
        r->bad = 0;
        if (++r->good >= 128) {
            if (r->index < 3) r->index++;
            r->good = 0;
        }
    } else {
        r->good = 0;
        if (++r->bad >= 2) {
            if (r->index) r->index--;
            r->bad = 0;
        }
    }
    return rates[r->index];
}
