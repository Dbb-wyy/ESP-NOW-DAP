// SPDX-License-Identifier: Apache-2.0
#pragma once
#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include <stdbool.h>

/* The single execution owner advances the high-water mark before executing. */
typedef struct {
    uint32_t generation, id;
    uint8_t request[64], response[64];
    size_t request_len, response_len;
} dap_cache_t;
typedef enum { DAP_REJECT, DAP_RUN, DAP_REPLAY } dap_action_t;
static inline dap_action_t dap_accept(dap_cache_t *c, uint32_t live, uint32_t generation,
                                      uint32_t id, const uint8_t *data, size_t len)
{
    if (!generation || generation != live || !id || !len || len > sizeof(c->request))
        return DAP_REJECT;
    if (generation == c->generation) {
        if (id < c->id) return DAP_REJECT;
        if (id == c->id)
            return c->response_len && len == c->request_len && !memcmp(data, c->request, len)
                ? DAP_REPLAY : DAP_REJECT;
    }
    c->generation = generation;
    c->id = id;
    c->response_len = 0;
    c->request_len = len;
    memcpy(c->request, data, len);
    return DAP_RUN;
}
typedef struct { int32_t mean, deviation; } dap_rtt_t;
static inline void dap_sample(dap_rtt_t *r, int32_t us)
{
    if (!r->mean) {
        r->mean = us;
        r->deviation = us / 2;
        return;
    }
    int32_t delta = us - r->mean;
    r->mean += delta / 8;
    r->deviation += ((delta < 0 ? -delta : delta) - r->deviation) / 4;
}
static inline int32_t dap_wait_us(const dap_rtt_t *r, unsigned attempt, int32_t limit)
{
    int32_t wait = r->mean ? r->mean + 4 * r->deviation : 30000;
    if (wait < 15000) wait = 15000;
    while (attempt-- && wait < limit) wait *= 2;
    return wait > limit ? limit : wait;
}

static inline bool dap_reply_valid(const uint8_t *req, size_t len, const uint8_t *p, size_t n)
{
    if (!len || !n || n > 64) return false;
    if (p[0] == 0xff) return n == 1;
    if (p[0] != req[0] || n < 2) return false;
    switch (p[0]) {
    case 0: return len >= 2 && n == 2u + p[1];  /* Info */
    case 5: {
        if (len < 3 || n < 3 || p[1] > req[2] || (n - 3) % 4) return false;
        /* A failed posted AP read can have a different data count. Forward the
         * actual status. A success must include every requested read word. */
        if (p[2] != 1) return true;
        if (!req[2] || p[1] != req[2]) return false;
        size_t in = 3, out = 3;
        for (unsigned i = 0; i < p[1]; i++) {
            if (in >= len) return false;
            uint8_t flags = req[in++];
            if ((flags & 0x12) == 2) out += 4;
            else in += 4;
        }
        return in <= len && out == n;
    }
    case 6: {
        if (len < 5 || n < 4) return false;
        size_t count = p[1] + 256u * p[2];
        size_t asked = req[2] + 256u * req[3];
        return count <= asked && (p[3] != 1 || count == asked) &&
               n == 4 + ((req[4] & 2) ? 4 * count : 0);
    }
    case 0x0a: return n == 3;  /* ResetTarget */
    case 0x1d: return true;    /* SWD_Sequence, validated by the probe */
    default: return n == 2;
    }
}
