// SPDX-License-Identifier: Apache-2.0
#include <inttypes.h>
#include <string.h>
#include "sdkconfig.h"
#include "bridge_priv.h"
#if BRIDGE_ROLE_ID == BRIDGE_ROLE_HOST_ID
#include <stdatomic.h>
#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/queue.h"
#include "freertos/task.h"
#include "usb_device.h"
#include "dap_transaction.h"
#include "bridge_swd_profile.h"

static const char *TAG = "bridge";
typedef struct {
    wlink_ticket_t ticket;
    size_t size;
    uint8_t data[BRIDGE_SWD_PKT_SIZE];
} reply_t;

static QueueHandle_t replies;
static atomic_uint reply_drops;

static void receive_reply(wlink_channel_t channel, uint8_t sub, wlink_ticket_t ticket,
                          const uint8_t *payload, size_t size)
{
    if (!size || size > BRIDGE_SWD_PKT_SIZE) return;
    reply_t msg = {.ticket = ticket, .size = size};
    memcpy(msg.data, payload, size);
    if (xQueueSend(replies, &msg, 0) != pdTRUE) {
        reply_drops++;
        ESP_LOGW(TAG, "reply queue full, id=%" PRIu32, ticket.id);
    }
}

esp_err_t bridge_host_init(void)
{
    replies = xQueueCreate(4, sizeof(reply_t));
    if (!replies) return ESP_ERR_NO_MEM;
    ESP_ERROR_CHECK(wlink_register_rx(WLINK_CHANNEL_SWD, receive_reply));
    ESP_ERROR_CHECK(wlink_register_rx(WLINK_CHANNEL_SERIAL, bridge_on_link_serial));
    status_led_set_link_ops(&k_bridge_led_link_ops);
    return wlink_init(WLINK_ROLE_HOST);
}

esp_err_t bridge_probe_init(void)
{
    return replies ? ESP_OK : ESP_ERR_INVALID_STATE;
}

/* Only the vendor sender calls this, one OUT at a time. Reset changes the
 * USB generation immediately. Never retry a transaction against a new peer. */
size_t bridge_probe_exchange(const uint8_t *req, size_t len, uint8_t *out, uint32_t usb_generation)
{
    static uint32_t last_id;
    static dap_rtt_t rtt;
    static uint32_t rtt_generation;
#if BRIDGE_SWD_PROFILE
    static bridge_swd_profile_t profile;
    static int64_t last_end;
    if (esp_timer_get_time() - last_end > 1000000)
        bridge_swd_profile_report(&profile, "host");
#endif
    if (!len || len > BRIDGE_SWD_PKT_SIZE) return 0;
    const wlink_guard_t guard = {usb_device_vendor_current, usb_generation};
    if (last_id == UINT32_MAX) return dap_link_error(req[0], out);
    const int64_t start = esp_timer_get_time();
    const int64_t deadline = start + 1500000;
    while (!wlink_peer_ready()) {
        if (!usb_device_vendor_current(usb_generation) ||
            esp_timer_get_time() - start >= 1000LL * CONFIG_WLINK_PEER_WAIT_MS) {
            wlink_report_transaction(false, 0, esp_timer_get_time() - start);
            return usb_device_vendor_current(usb_generation) ? dap_link_error(req[0], out) : 0;
        }
        vTaskDelay(1);
    }
    wlink_ticket_t ticket = {wlink_generation(), ++last_id};
    if (rtt_generation != ticket.generation) {
        rtt = (dap_rtt_t){0};
        rtt_generation = ticket.generation;
    }
    reply_t msg;
    while (xQueueReceive(replies, &msg, 0)) {}
    unsigned attempts = 0;
    while (attempts < CONFIG_WLINK_SWD_RETRIES && esp_timer_get_time() < deadline) {
        if (!usb_device_vendor_current(usb_generation) || ticket.generation != wlink_generation()) break;
        int32_t wait = dap_wait_us(&rtt, attempts, CONFIG_WLINK_SWD_TIMEOUT_MS * 1000);
        attempts++;
        const int64_t sent = esp_timer_get_time();
        BRIDGE_SWD_PKT_LOG("DAP send id=%" PRIu32 " attempt=%u", ticket.id, attempts);
        esp_err_t err = wlink_send_dap(ticket, req, len, &guard);
        if (err != ESP_OK) {
            vTaskDelay(1);
            continue;
        }
        int64_t until = sent + wait;
        if (until > deadline) until = deadline;
        while (usb_device_vendor_current(usb_generation) && ticket.generation == wlink_generation()) {
            int64_t remaining = until - esp_timer_get_time();
            if (remaining <= 0) break;
            if (remaining > 20000) remaining = 20000;
            TickType_t ticks = pdMS_TO_TICKS(remaining / 1000) + 1;
            if (!xQueueReceive(replies, &msg, ticks)) continue;
            if (msg.ticket.id != ticket.id || msg.ticket.generation != ticket.generation ||
                !dap_reply_valid(req, len, msg.data, msg.size)) continue;
            if (!usb_device_vendor_current(usb_generation)) return 0;
            if (ticket.generation != wlink_generation()) break;
            int64_t now = esp_timer_get_time();
#if BRIDGE_SWD_PROFILE
            last_end = now;
            bridge_swd_profile_add(&profile, (bridge_swd_sample_t){ticket.id, req[0], start, sent, now});
#endif
            if (attempts == 1) dap_sample(&rtt, now - sent);
            memcpy(out, msg.data, msg.size);
            if (out[0] != 0xff && (out[0] != 2 || out[1] == 1))
                bridge_dap_track_session(req, len);
            status_led_notify_activity(STATUS_LED_ACT_SWD);
            wlink_report_transaction(true, attempts, now - start);
            BRIDGE_SWD_PKT_LOG("DAP id=%" PRIu32 " attempts=%u", ticket.id, attempts);
            return msg.size;
        }
    }
    wlink_report_transaction(false, attempts, esp_timer_get_time() - start);
    ESP_LOGW(TAG, "DAP id=%" PRIu32 " op=%02x attempts=%u result unknown", ticket.id, req[0], attempts);
    return usb_device_vendor_current(usb_generation) ? dap_link_error(req[0], out) : 0;
}

esp_err_t bridge_probe_handle_command(uint8_t cmd, uint16_t wValue,
                                      const uint8_t **out_data, size_t *out_len)
{
    /* EP0 is serialized. Keep the response alive until the transfer completes. */
    static wlink_diag_t snapshot;
    _Static_assert(sizeof(snapshot) == USB_DIAG_BYTES, "diagnostic ABI size");
    if (cmd == USB_DIAG_REQUEST && wValue == USB_DIAG_VERSION && out_data && out_len) {
        wlink_read_diag(&snapshot);
        snapshot.magic = 0x31444c57u; /* WLD1 */
        snapshot.version = USB_DIAG_VERSION;
        snapshot.size = sizeof(snapshot);
        snapshot.dap_reply_drop = reply_drops;
        *out_data = (const uint8_t *)&snapshot;
        *out_len = sizeof(snapshot);
        return ESP_OK;
    }
    if (out_data != NULL) {
        *out_data = NULL;
    }
    if (out_len != NULL) {
        *out_len = 0;
    }
    return ESP_ERR_NOT_SUPPORTED;
}

int bridge_probe_get_proto_caps(void *dest)
{
    (void)dest;
    return 0;
}

void bridge_probe_handle_esp32_tdi_bootstrapping(bool rebooting)
{
    (void)rebooting;  /* the JTAG/SWD pins are on the slave */
}

#endif /* BRIDGE_ROLE_ID == BRIDGE_ROLE_HOST_ID */
