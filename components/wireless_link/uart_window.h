// SPDX-License-Identifier: Apache-2.0
#pragma once
#include "wireless_link_priv.h"

/* One owner (link_tx). Only the application window is pipelined. The radio
 * still has exactly one physical submission outstanding, shared with DAP. */
enum { UART_WINDOW = 4, UART_RTO_MS = 30, UART_LIMIT_MS = 300, UART_TRIES = 6 };
typedef struct {
    uint32_t generation, id, born, last_tx;
    unsigned attempts;
    uint8_t type, sub, data[WL_PAYLOAD];
    uint16_t size;
} uart_slot_t;
typedef struct {
    uart_slot_t slots[UART_WINDOW];
    uint32_t generation, last_id;
    unsigned first, count;
    bool resume;
} uart_window_t;

static inline uart_slot_t *uart_at(uart_window_t *w, unsigned i)
{
    return &w->slots[(w->first + i) % UART_WINDOW];
}

static inline bool uart_can_append(uart_window_t *w, const uart_slot_t *item)
{
    if (!w->count || item->type != WL_SERIAL) return false;
    uart_slot_t *tail = uart_at(w, w->count - 1);
    return tail->type == WL_SERIAL && !tail->attempts &&
           tail->generation == item->generation && tail->size + item->size <= WL_PAYLOAD;
}

/* Never coalesce across line changes, nor change the bytes of a retry. */
static inline bool uart_push(uart_window_t *w, const uart_slot_t *item, uint32_t now)
{
    if (!w->generation || w->generation != item->generation) return false;
    if (uart_can_append(w, item)) {
        uart_slot_t *tail = uart_at(w, w->count - 1);
        memcpy(tail->data + tail->size, item->data, item->size);
        tail->size += item->size;
        return true;
    }
    if (w->count == UART_WINDOW || w->last_id == UINT32_MAX ||
        (w->count && (item->type == WL_CONTROL || uart_at(w, 0)->type == WL_CONTROL)))
        return false;
    uart_slot_t *s = uart_at(w, w->count++);
    *s = *item;
    s->id = ++w->last_id;
    s->born = now;
    if (w->resume) s->sub |= WL_RESUME;
    w->resume = false;
    return true;
}

static inline bool uart_ack(uart_window_t *w, uint32_t gen, uint32_t id)
{
    if (!w->count || gen != w->generation || id < uart_at(w, 0)->id) return false;
    unsigned n = id - uart_at(w, 0)->id + 1;
    if (n > w->count || !uart_at(w, n - 1)->attempts) return false;
    w->first = (w->first + n) % UART_WINDOW;
    w->count -= n;
    return true;
}

static inline bool uart_expired(const uart_slot_t *s, uint32_t now)
{
    return now - s->born >= UART_LIMIT_MS ||
           (s->attempts >= UART_TRIES && now - s->last_tx >= UART_RTO_MS);
}

/* Only abandon the expired head. Its successor can bridge that exact gap
 * even if the peer received the old head but the ACK was lost. */
static inline void uart_abandon_head(uart_window_t *w)
{
    w->first = (w->first + 1) % UART_WINDOW;
    if (--w->count) uart_at(w, 0)->sub |= WL_RESUME;
    else w->resume = true;
}

static inline uint32_t uart_wait_ms(const uart_slot_t *s, uint32_t now)
{
    uint32_t age = now - s->born, elapsed = now - s->last_tx;
    if (age >= UART_LIMIT_MS || !s->attempts || elapsed >= UART_RTO_MS) return 0;
    uint32_t left = UART_LIMIT_MS - age, retry = UART_RTO_MS - elapsed;
    return left < retry ? left : retry;
}

static inline uart_slot_t *uart_due(uart_window_t *w, uint32_t now)
{
    for (unsigned i = 0; i < w->count; i++) {
        uart_slot_t *s = uart_at(w, i);
        /* Retransmit only the oldest gap. Later frames cannot advance
         * the receiver until that gap is filled. */
        if (!s->attempts || (i == 0 && now - s->last_tx >= UART_RTO_MS))
            return s->attempts < UART_TRIES ? s : NULL;
    }
    return NULL;
}

/* A gap blocks all newer frames until the missing frame arrives or the
 * sender explicitly abandons an expired frame. Duplicates never execute. */
static inline bool uart_in_order(uint32_t last, uint32_t id, uint8_t sub)
{
    return id > last && (id == last + 1 || (sub & WL_RESUME));
}
