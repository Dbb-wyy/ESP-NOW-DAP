/*
 * SPDX-FileCopyrightText: 2020-2025 Espressif Systems (Shanghai) CO LTD
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include "sdkconfig.h"

#include <inttypes.h>

#if CONFIG_DEBUG_PROBE_IFACE_SWD

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/ringbuf.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "debug_probe.h"
#include "debug_probe_priv.h"
#include "DAP_config.h"
#include "DAP.h"

static const char *TAG = "eub_swd";

#define SWD_RCVBUF_SIZE     1024
#define SWD_SNDBUF_SIZE     1024
static RingbufHandle_t s_swd_rcvbuf = NULL;
static RingbufHandle_t s_swd_sndbuf = NULL;

static TaskHandle_t s_swd_task_handle = NULL;

esp_err_t debug_probe_init(void) __attribute__((alias("swd_init")));
esp_err_t debug_probe_process_data(const uint8_t *data, size_t len) __attribute__((alias("swd_process_data")));
int debug_probe_get_proto_caps(void *dest) __attribute__((alias("swd_get_proto_caps")));
void debug_probe_handle_esp32_tdi_bootstrapping(bool rebooting) __attribute__((alias("swd_handle_esp32_tdi_bootstrapping")));
uint8_t *debug_probe_get_data_to_send(size_t *len, TickType_t timeout) __attribute__((alias("swd_get_data_to_send")));
void debug_probe_free_sent_data(uint8_t *data) __attribute__((alias("swd_free_sent_data")));
esp_err_t debug_probe_handle_command(uint8_t cmd, uint16_t wValue,
                                     const uint8_t **out_data, size_t *out_len)
    __attribute__((alias("swd_handle_command")));

static int swd_get_proto_caps(void *dest)
{
    return 0;
}

static void swd_handle_esp32_tdi_bootstrapping(bool rebooting)
{
    // Nothing to do for SWD
}

// Process data received from transport (USB/UART/etc)
static esp_err_t swd_process_data(const uint8_t *data, size_t len)
{
    if (!data || !len || len > DAP_PACKET_SIZE || !s_swd_rcvbuf) {
        return ESP_ERR_INVALID_ARG;
    }
    BaseType_t res = xRingbufferSend(s_swd_rcvbuf, data, len, pdMS_TO_TICKS(1000));
    if (res != pdTRUE) {
        ESP_LOGE(TAG, "Cannot write to SWD receive buffer (free %zu of %d)!",
                 xRingbufferGetCurFreeSize(s_swd_rcvbuf), SWD_RCVBUF_SIZE);
        return ESP_FAIL;
    }

    return ESP_OK;
}

static uint8_t *swd_get_data_to_send(size_t *len, TickType_t timeout)
{
    uint8_t *data = xRingbufferReceive(s_swd_sndbuf, len, timeout);
    if (data && *len > 0) {
        ESP_LOG_BUFFER_HEXDUMP(TAG, data, *len, ESP_LOG_DEBUG);
    }
    return data;
}

static void swd_free_sent_data(uint8_t *data)
{
    vRingbufferReturnItem(s_swd_sndbuf, data);
}

static esp_err_t swd_send_data(const void *buf, const size_t size)
{
    if (xRingbufferSend(s_swd_sndbuf, buf, size, pdMS_TO_TICKS(1000)) != pdTRUE) {
        ESP_LOGE(TAG, "Cannot write to SWD send buffer (free %zu of %d)!",
                 xRingbufferGetCurFreeSize(s_swd_sndbuf), SWD_SNDBUF_SIZE);
        return ESP_FAIL;
    }
    return ESP_OK;
}

esp_err_t swd_handle_command(uint8_t cmd, uint16_t wValue,
                             const uint8_t **out_data, size_t *out_len)
{
    // Function to handle the TUSB_REQ_TYPE_VENDOR control requests from the host,
    // called by the tusb_control_xfer_cb function in eub_vendord.c.
    // The SWD backend exposes no vendor control commands.
    (void)cmd;
    (void)wValue;
    if (out_data != NULL) {
        *out_data = NULL;
    }
    if (out_len != NULL) {
        *out_len = 0;
    }
    return ESP_ERR_NOT_SUPPORTED;
}

void debug_probe_swd_init_direct(void)
{
    _Static_assert(DEBUG_PROBE_PACKET_SIZE == DAP_PACKET_SIZE,
                   "DEBUG_PROBE_PACKET_SIZE must equal DAP_PACKET_SIZE");
    DAP_Setup();
}

static void swd_task(void *pvParameters)
{
    size_t total_bytes = 0;
    uint8_t response[DAP_PACKET_SIZE];

    debug_probe_swd_init_direct();

    while (1) {
        uint8_t *request = xRingbufferReceive(s_swd_rcvbuf, &total_bytes, portMAX_DELAY);

        ESP_LOG_BUFFER_HEXDUMP("req", request, total_bytes, ESP_LOG_DEBUG);

        int64_t started_us = esp_timer_get_time();
        uint32_t resp_len = debug_probe_swd_execute(request, total_bytes, response, sizeof(response));
        int64_t busy_ms = (esp_timer_get_time() - started_us) / 1000;

        if (busy_ms >= 100) {
            /* One slow command explains a late answer, which the host relay reports as a
               lost one when its timeout is shorter than this. */
            ESP_LOGW(TAG, "DAP command 0x%02x (%u bytes) kept the DAP engine busy for %"
                     PRId64 " ms", request[0], (unsigned)total_bytes, busy_ms);
        }

        if (resp_len == 0) {
            response[0] = ID_DAP_Invalid;
            resp_len = 1;
        }

        ESP_LOG_BUFFER_HEXDUMP("res", response, resp_len, ESP_LOG_DEBUG);

        swd_send_data(response, resp_len);

        vRingbufferReturnItem(s_swd_rcvbuf, request);
    }

    vTaskDelete(NULL);
}

static esp_err_t swd_init(void)
{
    // USB mount calls are serialized and recur after re-enumeration.
    if (s_swd_task_handle) {
        return ESP_OK;
    }
    ESP_LOGI(TAG, "Initializing SWD debug probe");

    s_swd_rcvbuf = xRingbufferCreate(SWD_RCVBUF_SIZE, RINGBUF_TYPE_NOSPLIT);
    s_swd_sndbuf = xRingbufferCreate(SWD_SNDBUF_SIZE, RINGBUF_TYPE_NOSPLIT);
    if (!s_swd_rcvbuf || !s_swd_sndbuf) {
        ESP_LOGE(TAG, "Cannot allocate SWD buffers!");
        goto fail;
    }

    BaseType_t res = xTaskCreatePinnedToCore(swd_task,
                     "swd_task",
                     4 * 1024,
                     NULL,
                     DEBUG_PROBE_TASK_PRI,
                     &s_swd_task_handle,
                     esp_cpu_get_core_id());
    if (res != pdPASS) {
        ESP_LOGE(TAG, "Cannot create SWD task!");
        goto fail;
    }
    return ESP_OK;

fail:
    if (s_swd_rcvbuf) {
        vRingbufferDelete(s_swd_rcvbuf);
        s_swd_rcvbuf = NULL;
    }
    if (s_swd_sndbuf) {
        vRingbufferDelete(s_swd_sndbuf);
        s_swd_sndbuf = NULL;
    }
    s_swd_task_handle = NULL;
    return ESP_ERR_NO_MEM;
}

#endif /* CONFIG_DEBUG_PROBE_IFACE_SWD */
