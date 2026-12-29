/*
 * SPDX-FileCopyrightText: 2026 Espressif Systems (Shanghai) CO LTD
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include <stdbool.h>
#include <stdint.h>

#include "esp_err.h"

/*
 * Addressable (WS2812) bridge status LED. With CONFIG_BRIDGE_LED_ENABLE
 * disabled, all entry points are stubs and no GPIO is claimed.
 *
 * Call status_led_init() once from app_main. The notification functions are
 * safe from any task, including USB and Wi-Fi callbacks. The rendering task
 * owns the strip and pulls wireless state through status_led_link_ops_t.
 */

#ifdef __cplusplus
extern "C" {
#endif

/** Activity events, sent only for data actually relayed. */
typedef enum {
    STATUS_LED_ACT_SWD = 0,    /*!< CMSIS-DAP traffic during an open debug session */
    STATUS_LED_ACT_SERIAL,     /*!< serial traffic during an open serial session */
    STATUS_LED_ACT_DOWNLINK,   /*!< PC-to-target serial data, grants a fallback session */
    STATUS_LED_ACT_MAX,
} status_led_activity_t;

/** Link state source. Callbacks run in the LED task and must not block. */
typedef struct {
    bool (*link_up)(void);    /*!< true while the peer is reachable */
    bool (*link_weak)(void);  /*!< optional, true when the connected link is weak */
} status_led_link_ops_t;

/**
 * @brief Validate CONFIG_BRIDGE_WS2812_GPIO, claim the pin and start rendering.
 *
 * @return ESP_OK when the pin is unassigned (-1) or accepted and the task is running.
 * @return ESP_ERR_INVALID_ARG when the number is outside the chip's GPIO range or
 *         already used by another bridge function (TX/RX/BOOT/RST, TCK/TMS).
 * @return ESP_ERR_NO_MEM / the RMT error when the strip could not be created.
 */
esp_err_t status_led_init(void);

/**
 * @brief Register the link state source. The pointer must outlive the caller's use of
 *        the LED; every current caller passes a static const structure.
 */
void status_led_set_link_ops(const status_led_link_ops_t *ops);

/** Declare a local wired bridge. Its idle state breathes white. */
void status_led_set_local(bool local);

/**
 * Report actual traffic. SWD and SERIAL events pulse only within a session.
 * DOWNLINK also opens or refreshes the configured fallback serial window.
 */
void status_led_notify_activity(status_led_activity_t act);

/**
 * Open or close a CMSIS-DAP session. A configured nonzero timeout also closes
 * the session after that much silence.
 */
void status_led_notify_swd_session(bool active);

/**
 * Open or close the explicit serial session. Closing also clears the fallback
 * window. Later PC-to-target data may open a new fallback window.
 */
void status_led_notify_serial_session(bool active);

/** Latch the fatal fault indication until reboot. */
void status_led_notify_fault(void);

#ifdef __cplusplus
}
#endif
