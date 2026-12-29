/*
 * SPDX-FileCopyrightText: 2021-2025 Espressif Systems (Shanghai) CO LTD
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include <stdlib.h>

#include "eub_abort.h"
#include "status_led.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

void __attribute__((noreturn)) eub_abort(void)
{
    /* All callers are USB tasks. Give a running renderer time to show the fault. */
#if CONFIG_BRIDGE_LED_ENABLE && CONFIG_BRIDGE_WS2812_GPIO >= 0
    status_led_notify_fault();
    vTaskDelay(pdMS_TO_TICKS(1000));
#endif
    abort();
}
