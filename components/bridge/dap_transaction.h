// SPDX-License-Identifier: Apache-2.0
#pragma once
#include "debug_probe.h"
#include <stdint.h>
#include <stddef.h>
#include <string.h>
#include <stdbool.h>

/* The single execution owner advances the high-water mark before executing. */
typedef struct {
    uint32_t generation, id;
    uint8_t request[DEBUG_PROBE_PACKET_SIZE], response[DEBUG_PROBE_PACKET_SIZE];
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

/* A radio outage is a probe error, not a USB endpoint fault. Return no
 * confirmed writes or data. The target may have acted before the reply was
 * lost. No sampled pin state can be safely synthesized for SWJ_Pins. */
static inline size_t dap_link_error(uint8_t op, uint8_t *out)
{
    out[0] = op;
    out[1] = 0;
    switch (op) {
    case 0x00: /* Info: no information available */
    case 0x02: /* Connect: port disabled */
        return 2;
    case 0x05: /* Transfer: zero confirmed, DAP_TRANSFER_ERROR */
        out[2] = 8;
        return 3;
    case 0x06: /* TransferBlock */
        out[2] = 0;
        out[3] = 8;
        return 4;
    case 0x0a: /* ResetTarget: DAP_ERROR, no reset sequence confirmed */
        out[1] = 0xff;
        out[2] = 0;
        return 3;
    case 0x01: case 0x03: case 0x04: case 0x08: case 0x09:
    case 0x11: case 0x12: case 0x13: case 0x1d:
        out[1] = 0xff;
        return 2;
    default:
        out[0] = 0xff;
        return 1;
    }
}

static inline bool dap_reply_valid(const uint8_t *req, size_t len, const uint8_t *p, size_t n)
{
    if (!len || !n || n > DEBUG_PROBE_PACKET_SIZE) return false;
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
