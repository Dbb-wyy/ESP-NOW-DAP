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

/* Host-local diagnostic ABI. ESP32 is little-endian. All counters wrap at 2^32. */
typedef struct {
    uint32_t magic, version, size, uptime_ms, generation, link_up, configured_mbps;
    int32_t rssi_dbm;
    uint32_t mac_ok, mac_fail, tx_fail, rx_drop;
    uint32_t dap_ok, dap_fail, dap_retries, dap_total_us, dap_peak_us;
    uint32_t dap_wait_samples, dap_wait_total_us;
    uint32_t uart_drop, uart_retries, uart_timeout, uart_full, dap_reply_drop;
} wlink_diag_t;
void wlink_read_diag(wlink_diag_t *out);
/* LED task only. Samples counter deltas without resetting diagnostic totals. */
bool wlink_link_weak(void);
/* Called by the link task upon authenticated peer confirmation. */
void wlink_set_peer_observer(void (*observer)(uint32_t generation, unsigned line_expired,
                                         unsigned baud_expired, bool led_expired));
/* Installed before startup. Serialized with the target UART callbacks. */
void wlink_set_uart_reset_handler(void (*handler)(void));
/* Called synchronously, immediately before handing a frame to Wi-Fi. */
typedef struct { bool (*current)(uint32_t); uint32_t token; } wlink_guard_t;
esp_err_t wlink_send_dap(wlink_ticket_t ticket, const uint8_t *payload, size_t len,
                         const wlink_guard_t *guard);
esp_err_t wlink_send_serial(wlink_channel_t channel, uint8_t sub, const void *data, size_t len);
void wlink_report_transaction(bool success, unsigned attempts, int64_t elapsed_us);
#ifdef __cplusplus
}
#endif
