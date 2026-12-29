// SPDX-License-Identifier: Apache-2.0
#pragma once
#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#include "esp_err.h"
#ifdef __cplusplus
extern "C" {
#endif
typedef enum { WLINK_ROLE_NONE, WLINK_ROLE_HOST, WLINK_ROLE_SLAVE } wlink_role_t;
typedef enum {
    WLINK_CHANNEL_SERIAL, WLINK_CHANNEL_SERIAL_CMD, WLINK_CHANNEL_SWD,
    WLINK_CHANNEL_COUNT
} wlink_channel_t;

/* Retries must use the original ticket. A new peer boot invalidates old tickets. */
typedef struct { uint32_t generation, id; } wlink_ticket_t;
typedef void (*wlink_rx_cb_t)(wlink_channel_t, uint8_t, wlink_ticket_t,
                              const uint8_t *, size_t);
esp_err_t wlink_init(wlink_role_t role);
esp_err_t wlink_register_rx(wlink_channel_t channel, wlink_rx_cb_t cb);
uint32_t wlink_generation(void);
bool wlink_peer_ready(void);
bool wlink_link_up(void);
/* LED task only. Samples counter deltas without resetting diagnostic totals. */
bool wlink_link_weak(void);
/* Called by the link task upon authenticated peer confirmation. */
void wlink_set_peer_observer(void (*observer)(uint32_t generation, unsigned expired));
/* Called synchronously, immediately before handing a frame to Wi-Fi. */
typedef struct { bool (*current)(uint32_t); uint32_t token; } wlink_guard_t;
esp_err_t wlink_send_dap(wlink_ticket_t ticket, const uint8_t *payload, size_t len,
                         const wlink_guard_t *guard);
esp_err_t wlink_send_serial(wlink_channel_t channel, uint8_t sub, const void *data, size_t len);
void wlink_report_transaction(bool success, unsigned attempts, int64_t elapsed_us);
#ifdef __cplusplus
}
#endif
