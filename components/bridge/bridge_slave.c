/*
 * SPDX-FileCopyrightText: 2026 Dbb
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Wireless slave role: the target side. The ESP-NOW link is the only host
 * interface; the DAP engine, the target UART and the BOOT/RST lines all live
 * here. Requests are answered in order and cached by sequence number, so a
 * retransmission never runs a DAP command twice.
 */

#include <inttypes.h>
#include <string.h>

#include "sdkconfig.h"
#include "esp_err.h"
#include "esp_log.h"
#include "esp_cpu.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"

#include "bridge_priv.h"
#include "bridge_swd_profile.h"
#include "debug_probe.h"
#include "status_led.h"
#include "target_uart.h"

#if BRIDGE_ROLE_ID == BRIDGE_ROLE_SLAVE_ID

static const char *TAG = "bridge";

typedef struct {
    uint8_t seq;
    uint8_t len;
    uint8_t data[BRIDGE_SWD_PKT_SIZE];
#if BRIDGE_SWD_PROFILE
    int64_t received_us;
#endif
} bridge_swd_req_t;

static QueueHandle_t s_swd_req_q;

/* The Wi-Fi callback queues requests. The pinned worker owns execution.
 * Track queued/in-flight sequences and publish the cache under the same lock. */
static bool s_swd_pending[UINT8_MAX + 1];
static portMUX_TYPE s_swd_mux = portMUX_INITIALIZER_UNLOCKED;
static uint8_t s_swd_last_seq;
static bool s_swd_last_valid;
static uint8_t s_swd_last_resp[BRIDGE_SWD_PKT_SIZE];
static size_t s_swd_last_resp_len;

static void bridge_slave_swd_rx(wlink_channel_t channel, uint8_t sub, uint8_t seq,
                                const uint8_t *payload, size_t len)
{
    (void)channel;
    (void)sub;

    if (len == 0 || len > BRIDGE_SWD_PKT_SIZE) {
        ESP_LOGW(TAG, "DAP request seq %u has an unusable length (%u bytes), dropped",
                 seq, (unsigned)len);
        return;
    }

    bridge_swd_req_t req = { .seq = seq, .len = (uint8_t)len };
    memcpy(req.data, payload, len);
#if BRIDGE_SWD_PROFILE
    req.received_us = esp_timer_get_time();
#endif

    uint8_t cached[BRIDGE_SWD_PKT_SIZE];
    size_t cached_len = 0;

    portENTER_CRITICAL(&s_swd_mux);
    const bool pending = s_swd_pending[seq];
    const bool completed = s_swd_last_valid && seq == s_swd_last_seq;
    if (!pending && completed) {
        cached_len = s_swd_last_resp_len;
        memcpy(cached, s_swd_last_resp, cached_len);
    } else if (!pending) {
        s_swd_pending[seq] = true;
    }
    portEXIT_CRITICAL(&s_swd_mux);

    if (cached_len) {
        wlink_send(WLINK_CHANNEL_SWD, 0, seq, cached, cached_len);
        return;
    }

    if (pending || completed) {
        return;
    }

    if (xQueueSend(s_swd_req_q, &req, 0) != pdTRUE) {
        portENTER_CRITICAL(&s_swd_mux);
        s_swd_pending[seq] = false;
        portEXIT_CRITICAL(&s_swd_mux);
        ESP_LOGW(TAG, "SWD request seq %u dropped: request queue full", seq);
    }
}

static void bridge_slave_swd_task(void *arg)
{
    (void)arg;
    bridge_swd_req_t req;
    uint8_t response[BRIDGE_SWD_PKT_SIZE];

#if BRIDGE_SWD_PROFILE
    static bridge_swd_profile_t profile;
#endif
    while (1) {
#if BRIDGE_SWD_PROFILE
        if (xQueueReceive(s_swd_req_q, &req, pdMS_TO_TICKS(2000)) != pdTRUE) {
            bridge_swd_profile_report(&profile, "slave");
#else
        if (xQueueReceive(s_swd_req_q, &req, portMAX_DELAY) != pdTRUE) {
#endif
            continue;
        }

        status_led_notify_activity(STATUS_LED_ACT_SWD);
        bridge_dap_track_session(req.data, req.len);
        const int64_t started = esp_timer_get_time();
        const size_t len = debug_probe_swd_execute(req.data, response);
        const int64_t finished = esp_timer_get_time();
        const int64_t elapsed_ms = (finished - started) / 1000;
        if (elapsed_ms >= BRIDGE_SWD_SLOW_MS) {
            ESP_LOGW(TAG, "DAP request seq %u (cmd 0x%02x) took %" PRId64 " ms",
                     req.seq, req.data[0], elapsed_ms);
        }

        portENTER_CRITICAL(&s_swd_mux);
        s_swd_last_seq = req.seq;
        s_swd_last_valid = true;
        s_swd_last_resp_len = len <= sizeof(response) ? len : 0;
        if (s_swd_last_resp_len) {
            memcpy(s_swd_last_resp, response, len);
        }
        s_swd_pending[req.seq] = false;
        portEXIT_CRITICAL(&s_swd_mux);

#if BRIDGE_SWD_PROFILE
        const int64_t sending = esp_timer_get_time();
        bridge_swd_profile_add(&profile, (bridge_swd_sample_t) {
            req.seq, req.data[0], started - req.received_us, finished - started, sending - finished,
        });
#endif
        if (len == 0 || len > sizeof(response)) {
            ESP_LOGW(TAG, "DAP request seq %u produced an invalid response length (%zu)", req.seq, len);
        } else if (wlink_send(WLINK_CHANNEL_SWD, 0, req.seq, response, len) != ESP_OK) {
            ESP_LOGW(TAG, "Cannot send DAP response seq %u", req.seq);
        }
    }
}

static void bridge_on_link_sercmd(wlink_channel_t channel, uint8_t sub, uint8_t seq,
                                  const uint8_t *payload, size_t len)
{
    (void)channel;
    (void)seq;
    if (sub == BRIDGE_SERCMD_LINE_CODING && len >= sizeof(uint32_t)) {
        uint32_t baud = 0;
        memcpy(&baud, payload, sizeof(baud));
        if (target_uart_set_baudrate(baud) != ESP_OK) {
            ESP_LOGW(TAG, "Remote baudrate %" PRIu32 " rejected", baud);
        }
    } else if (sub == BRIDGE_SERCMD_LINE_STATE && len >= 2) {
        /* The BOOT/RST pins are on this side, so the mapping happens here. */
        bridge_apply_line_state(payload[0] != 0, payload[1] != 0);
    }
}

esp_err_t bridge_slave_init(void)
{
    esp_err_t err = wlink_init(WLINK_ROLE_SLAVE);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "Wireless link init failed: %s", esp_err_to_name(err));
        return err;
    }

    /* From here on the status LED can tell an unpaired link from a paired one. */
    status_led_set_link_ops(&k_bridge_led_link_ops);

    err = wlink_register_rx(WLINK_CHANNEL_SERIAL, bridge_on_link_serial);
    if (err != ESP_OK) {
        return err;
    }

    /*
     * The queue has to exist before the receive callback is registered: a request that
     * arrives in between would be dropped, which is exactly the "first SWD access after
     * a fresh power-up fails" symptom.
     */
    if (!s_swd_req_q) {
        s_swd_req_q = xQueueCreate(BRIDGE_SWD_REQ_QUEUE_DEPTH, sizeof(bridge_swd_req_t));
        if (!s_swd_req_q) {
            ESP_LOGE(TAG, "Cannot allocate the SWD request queue");
            return ESP_ERR_NO_MEM;
        }
    }

    err = wlink_register_rx(WLINK_CHANNEL_SERIAL_CMD, bridge_on_link_sercmd);
    if (err != ESP_OK) {
        return err;
    }

    err = bridge_local_target_start();
    if (err != ESP_OK) {
        return err;
    }

    /* DAP uses CPU-local dedicated GPIO. Initialize and execute on the same core. */
    _Static_assert(BRIDGE_SWD_PKT_SIZE == DEBUG_PROBE_PACKET_SIZE, "SWD packet size mismatch");
    debug_probe_swd_init_direct();
    if (xTaskCreatePinnedToCore(bridge_slave_swd_task, "swd_link", 4 * 1024, NULL,
                                BRIDGE_TASK_PRI, NULL, esp_cpu_get_core_id()) != pdPASS) {
        ESP_LOGE(TAG, "Cannot start the SWD link worker");
        return ESP_ERR_NO_MEM;
    }

    err = wlink_register_rx(WLINK_CHANNEL_SWD, bridge_slave_swd_rx);
    if (err != ESP_OK) {
        return err;
    }

    ESP_LOGI(TAG, "Wireless slave ready: UART + CMSIS-DAP SWD over ESP-NOW");
    return ESP_OK;
}

#endif /* BRIDGE_ROLE_ID == BRIDGE_ROLE_SLAVE_ID */
