// SPDX-License-Identifier: Apache-2.0
#include <inttypes.h>
#include <string.h>
#include "sdkconfig.h"
#include "bridge_priv.h"
#if BRIDGE_ROLE_ID == BRIDGE_ROLE_SLAVE_ID
#include "esp_log.h"
#include "esp_cpu.h"
#include "esp_timer.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "debug_probe.h"
#include "target_uart.h"
#include "dap_transaction.h"
#include "bridge_swd_profile.h"

static const char *TAG = "bridge";
typedef struct {
    wlink_ticket_t ticket;
    size_t len;
    uint8_t data[BRIDGE_SWD_PKT_SIZE];
} command_t;
static QueueHandle_t s_swd_req_q;

static void bridge_slave_swd_rx(wlink_channel_t channel, uint8_t sub, wlink_ticket_t ticket,
                                const uint8_t *data, size_t len)
{
    if (!len || len > BRIDGE_SWD_PKT_SIZE) return;
    command_t cmd = {.ticket = ticket, .len = len};
    memcpy(cmd.data, data, len);
    if (!xQueueSend(s_swd_req_q, &cmd, 0))
        ESP_LOGW(TAG, "SWD queue full, id=%" PRIu32, ticket.id);
}

static void bridge_slave_swd_task(void *arg)
{
    static dap_cache_t cache;
    command_t cmd;
#if BRIDGE_SWD_PROFILE
    static bridge_swd_profile_t profile;
    const TickType_t wait = pdMS_TO_TICKS(1000);
#else
    const TickType_t wait = portMAX_DELAY;
#endif
    while (true) {
        if (!xQueueReceive(s_swd_req_q, &cmd, wait)) {
#if BRIDGE_SWD_PROFILE
            bridge_swd_profile_report(&profile, "slave");
#endif
            continue;
        }
        wlink_ticket_t t = cmd.ticket;
        uint32_t prior = cache.generation;
        dap_action_t action = dap_accept(&cache, wlink_generation(), t.generation,
                                         t.id, cmd.data, cmd.len);
        if (action == DAP_REJECT) continue;
        if (action == DAP_RUN) {
            if (prior && prior != t.generation) {
                const uint8_t off = 3;
                debug_probe_swd_execute(&off, 1, cache.response, sizeof(cache.response));
                debug_probe_swd_init_direct();
                bridge_dap_track_session(&off, 1);
            }
            if (wlink_generation() != t.generation) continue;
            int64_t start = esp_timer_get_time();
            size_t n = debug_probe_swd_execute(cmd.data, cmd.len, cache.response, sizeof(cache.response));
            bool valid = n && n <= sizeof(cache.response);
            if (!valid) {
                cache.response[0] = 0xff;
                n = 1;
            } else if (cmd.data[0] != 2 || cache.response[1] == 1) {
                bridge_dap_track_session(cmd.data, cmd.len);
            }
            cache.response_len = n;
            status_led_notify_activity(STATUS_LED_ACT_SWD);
            int64_t end = esp_timer_get_time();
            wlink_report_transaction(valid, 1, end - start);
            if (end - start > BRIDGE_SWD_SLOW_MS * 1000)
                ESP_LOGW(TAG, "slow SWD id=%" PRIu32 " us=%" PRId64, t.id, end - start);
#if BRIDGE_SWD_PROFILE
            bridge_swd_profile_add(&profile, (bridge_swd_sample_t){t.id, cmd.data[0], start, end, esp_timer_get_time()});
#endif
        }
        BRIDGE_SWD_PKT_LOG("DAP id=%" PRIu32 " cached=%u", t.id, action == DAP_REPLAY);
        if (wlink_send_dap(t, cache.response, cache.response_len, NULL) != ESP_OK)
            ESP_LOGW(TAG, "response not submitted, id=%" PRIu32, t.id);
    }
}

static void bridge_on_link_sercmd(wlink_channel_t channel, uint8_t sub, wlink_ticket_t ticket,
                                  const uint8_t *payload, size_t len)
{
    (void)channel;
    if (ticket.generation != wlink_generation()) return;
    if (sub == BRIDGE_SERCMD_LINE_CODING && len >= sizeof(uint32_t)) {
        uint32_t baud = 0;
        memcpy(&baud, payload, sizeof(baud));
        if (target_uart_set_baudrate(baud) != ESP_OK) {
            ESP_LOGW(TAG, "Remote baudrate %" PRIu32 " rejected", baud);
        }
    } else if (sub == BRIDGE_SERCMD_LINE_STATE && len >= 2) {
        /* The BOOT/RST pins are on this side, so the mapping happens here. */
        status_led_notify_serial_session(payload[0] != 0);
        bridge_apply_line_state(payload[0] != 0, payload[1] != 0);
    } else if (sub == BRIDGE_SERCMD_LED_SESSION && len == 1) {
        status_led_notify_serial_session(payload[0] != 0);
    }
}

esp_err_t bridge_slave_init(void)
{
    esp_err_t err = bridge_local_target_start();
    if (err != ESP_OK) return err;
    s_swd_req_q = xQueueCreate(BRIDGE_SWD_REQ_QUEUE_DEPTH, sizeof(command_t));
    if (!s_swd_req_q) return ESP_ERR_NO_MEM;
    ESP_ERROR_CHECK(wlink_register_rx(WLINK_CHANNEL_SERIAL, bridge_on_link_serial));
    ESP_ERROR_CHECK(wlink_register_rx(WLINK_CHANNEL_SERIAL_CMD, bridge_on_link_sercmd));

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

    status_led_set_link_ops(&k_bridge_led_link_ops);
    err = wlink_init(WLINK_ROLE_SLAVE);
    if (err != ESP_OK) return err;
    ESP_LOGI(TAG, "Wireless slave ready: UART + CMSIS-DAP SWD over ESP-NOW");
    return ESP_OK;
}

#endif /* BRIDGE_ROLE_ID == BRIDGE_ROLE_SLAVE_ID */
