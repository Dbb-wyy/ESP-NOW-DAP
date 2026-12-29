/*
 * SPDX-FileCopyrightText: 2026 Dbb
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/*
 * Role independent bridge logic: the status LED hooks, the DTR/RTS handling of
 * the roles that own the target pins, the serial uplink seen by the USB device
 * component and the public start-up sequence. The role files add what is
 * specific to wired, wireless host and wireless slave.
 */

#include <inttypes.h>
#include <string.h>

#include "sdkconfig.h"
#include "esp_err.h"
#include "esp_log.h"
#include "esp_timer.h"

#include "bridge.h"
#include "bridge_priv.h"
#include "status_led.h"
#include "target_uart.h"

#if BRIDGE_LOCAL_TARGET
#include "debug_probe.h"
#endif
#if BRIDGE_HAS_USB
#include "usb_device.h"
#endif
#if BRIDGE_WIRELESS
#include "wireless_link.h"
#endif
#include "freertos/semphr.h"

static const char *TAG = "bridge";

/* The wireless roles tunnel CMSIS-DAP, which only exists in the SWD build. */
#if BRIDGE_WIRELESS && defined(CONFIG_DEBUG_PROBE_IFACE_JTAG)
#error "The wireless bridge roles require 'END-config -> Role configuration -> Debug interface -> CMSIS-DAP SWD' (CONFIG_DEBUG_PROBE_IFACE_SWD)."
#endif

/* ================================================================ DAP session */

#define BRIDGE_DAP_ID_CONNECT    0x02u
#define BRIDGE_DAP_ID_DISCONNECT 0x03u

void bridge_dap_track_session(const uint8_t *data, size_t len)
{
    if (len == 0) {
        return;
    }

    if (data[0] == BRIDGE_DAP_ID_CONNECT) {
        status_led_notify_swd_session(true);
    } else if (data[0] == BRIDGE_DAP_ID_DISCONNECT) {
        status_led_notify_swd_session(false);
    }
}

/* ========================================================== local target side */

#if BRIDGE_LOCAL_TARGET

static esp_timer_handle_t s_state_change_timer;
static SemaphoreHandle_t line_lock;
static int64_t release_due_us;

static void bridge_state_change_timer_cb(void *arg)
{
    (void)arg;
    /* A one-shot can be dequeued before esp_timer_stop(). Serialize the
       final check and write with cancellation of any older release. */
    xSemaphoreTake(line_lock, portMAX_DELAY);
    if (release_due_us && esp_timer_get_time() >= release_due_us) {
        release_due_us = 0;
        target_uart_set_boot_reset_pins(true, true);
    }
    xSemaphoreGive(line_lock);
}

static esp_err_t bridge_init_state_change_timer(void)
{
    if (s_state_change_timer) {
        return ESP_OK;
    }

    if (!line_lock) line_lock = xSemaphoreCreateMutex();
    if (!line_lock) return ESP_ERR_NO_MEM;
    const esp_timer_create_args_t timer_args = {
        .callback = bridge_state_change_timer_cb,
        .name = "bridge_state_change",
    };
    return esp_timer_create(&timer_args, &s_state_change_timer);
}

/* Pure mapping, no I/O: the DTR/RTS to BOOT/RST transformation follows the auto reset
   circuitry of the ESP development boards, see the ESP USB Bridge schematics. */
static void bridge_line_state_map(bool dtr, bool rts, bool *boot, bool *rst)
{
    /* defaults for ((dtr && rts) || (!dtr && !rts)) */
    *rst = true;
    *boot = true;

    if (!dtr && rts) {
        *rst = false;
        *boot = true;
    } else if (dtr && !rts) {
        *rst = true;
        *boot = false;
    }
}

/* Postpone the BOOT=1/RST=1 assignment until no other state change happens in the
   meantime. This is a patch for esptool, which emits DTR=0 & RTS=1 followed by
   DTR=1 & RTS=0 with a temporary DTR=1 & RTS=1 in between. */
static esp_err_t bridge_line_state_defer_defaults(void)
{
    release_due_us = esp_timer_get_time() + 10000;
    esp_err_t err = esp_timer_start_once(s_state_change_timer, 10000);
    if (err != ESP_OK) {
        release_due_us = 0;
        target_uart_set_boot_reset_pins(true, true);
    }
    return err;
}

/* Orchestration: stop the pending deferral, map, drive the pins, then restore the
   default baudrate and hold TDI low while the target leaves reset. */
esp_err_t bridge_apply_line_state(bool dtr, bool rts)
{
    xSemaphoreTake(line_lock, portMAX_DELAY);
    esp_timer_stop(s_state_change_timer);
    release_due_us = 0;
    if (dtr && rts) {
        esp_err_t err = bridge_line_state_defer_defaults();
        xSemaphoreGive(line_lock);
        return err;
    }
    xSemaphoreGive(line_lock);

    bool boot;
    bool rst;
    bridge_line_state_map(dtr, rts, &boot, &rst);

    ESP_LOGI(TAG, "DTR = %d, RTS = %d -> BOOT = %d, RST = %d", dtr, rts, boot, rst);

    target_uart_set_boot_reset_pins(boot, rst);

    if (!rst) {
        const uint32_t default_baud = 115200;
        esp_err_t err = target_uart_set_baudrate(default_baud);
        if (err != ESP_OK) {
            ESP_LOGE(TAG, "Cannot restore the default baudrate: %s", esp_err_to_name(err));
            return err;
        }
    }

    /* On ESP32, TDI is on GPIO12, which is also a strapping pin that selects the flash
       voltage. It must be held low while the target leaves reset. */
    if (boot) {
        bridge_probe_handle_esp32_tdi_bootstrapping(!rst);
    }

    return ESP_OK;
}

#if BRIDGE_ROLE_ID == BRIDGE_ROLE_SLAVE_ID
static void bridge_release_lines(void)
{
    /* A new host boot invalidates all pending control edges. A temporary
       radio fade in the same session must not touch either pin. */
    bridge_apply_line_state(false, false);
}
#endif

void bridge_on_uart_data(const uint8_t *data, size_t len)
{
    status_led_notify_activity(STATUS_LED_ACT_SERIAL);

#if BRIDGE_WIRELESS
    wlink_send_serial(WLINK_CHANNEL_SERIAL, 0, data, len);
#else
    usb_device_target_data_received(data, len);
#endif
}

esp_err_t bridge_local_target_start(void)
{
    esp_err_t err = bridge_init_state_change_timer();
    if (err != ESP_OK) {
        return err;
    }

    err = target_uart_init();
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "UART transport init failed: %s", esp_err_to_name(err));
        return err;
    }

    return target_uart_register_rx_cb(bridge_on_uart_data);
}

#endif /* BRIDGE_LOCAL_TARGET */

/* ============================================================ wireless handlers */

#if BRIDGE_WIRELESS

/*
 * The status LED pulls the link state instead of being told about it, so nothing has to
 * hook into the ESP-NOW callbacks. A session survives heartbeat timeouts so that
 * a brief fade does not invalidate the duplicate cache.
 */
const status_led_link_ops_t k_bridge_led_link_ops = {
    .link_up = wlink_link_up,
    .link_weak = wlink_link_weak,
};

void bridge_on_link_serial(wlink_channel_t channel, uint8_t sub, wlink_ticket_t ticket,
                           const uint8_t *payload, size_t len)
{
    (void)channel;
    (void)sub;
    if (ticket.generation != wlink_generation()) return;
#if BRIDGE_ROLE_ID == BRIDGE_ROLE_HOST_ID
    usb_device_target_data_received(payload, len);
#else
    if (target_uart_send(payload, len) == ESP_OK && len)
        status_led_notify_activity(STATUS_LED_ACT_DOWNLINK);
#endif
}

#if BRIDGE_ROLE_ID == BRIDGE_ROLE_HOST_ID
/* Serialize only control producers (USB task and link worker). The queue
   pushes below never wait for Wi-Fi. DAP and UART data do not take this lock. */
static SemaphoreHandle_t cdc_lock;
static bool cdc_dtr, resync_led, release_requested, retry_release, retry_baud;
static uint32_t cdc_baud, release_generation;

static esp_err_t send_baud(void)
{
    esp_err_t err = wlink_send_serial(WLINK_CHANNEL_SERIAL_CMD, BRIDGE_SERCMD_LINE_CODING,
                                      &cdc_baud, sizeof(cdc_baud));
    retry_baud = err != ESP_OK;
    return err;
}
#endif

static void bridge_peer_confirmed(uint32_t gen, unsigned expired, unsigned baud_expired, bool led_expired)
{
    static uint32_t previous;
    bool changed = previous != gen;
    if (changed) {
        previous = gen;
        status_led_notify_swd_session(false);
    }
#if BRIDGE_ROLE_ID == BRIDGE_ROLE_HOST_ID
    static unsigned last_expired, last_baud_expired;
    xSemaphoreTake(cdc_lock, portMAX_DELAY);
    bool refresh = resync_led || led_expired || expired != last_expired || (changed && cdc_dtr);
    /* Never synthesize a low edge. Repair only an explicit USB request to
       release both pins, and only within the same remote boot. */
    if (gen != release_generation) release_requested = retry_release = false;
    if (release_requested && (retry_release || expired != last_expired)) {
        const uint8_t lines[2] = {cdc_dtr, cdc_dtr};
        retry_release = wlink_send_serial(WLINK_CHANNEL_SERIAL_CMD, BRIDGE_SERCMD_LINE_STATE,
                                           lines, sizeof(lines)) != ESP_OK;
    }
    if (cdc_baud && (changed || retry_baud || baud_expired != last_baud_expired))
        send_baud();
    if (refresh) {
        const uint8_t dtr = cdc_dtr;
        resync_led = wlink_send_serial(WLINK_CHANNEL_SERIAL_CMD, BRIDGE_SERCMD_LED_SESSION,
                                        &dtr, sizeof(dtr)) != ESP_OK;
    }
    last_expired = expired;
    last_baud_expired = baud_expired;
    xSemaphoreGive(cdc_lock);
#else
    (void)expired;
    (void)baud_expired;
    (void)led_expired;
    if (changed) status_led_notify_serial_session(false);
#endif
}
#endif /* BRIDGE_WIRELESS */

/* ================================================================ USB uplink */

#if BRIDGE_HAS_USB

esp_err_t bridge_serial_send(const uint8_t *data, size_t len)
{
    if (len) status_led_notify_activity(STATUS_LED_ACT_DOWNLINK);

#if BRIDGE_ROLE_ID == BRIDGE_ROLE_HOST_ID
    if (!wlink_peer_ready()) {
        ESP_LOGD(TAG, "No peer yet, %u serial bytes dropped", (unsigned)len);
        return ESP_OK;  /* not an error: the peer may simply not be up yet */
    }
    return wlink_send_serial(WLINK_CHANNEL_SERIAL, 0, data, len);
#else
    return target_uart_send(data, len);
#endif
}

esp_err_t bridge_serial_set_baudrate(uint32_t baud)
{
#if BRIDGE_ROLE_ID == BRIDGE_ROLE_HOST_ID
    xSemaphoreTake(cdc_lock, portMAX_DELAY);
    cdc_baud = baud;
    retry_baud = true;
    esp_err_t err = wlink_peer_ready() ? send_baud() : ESP_OK;
    xSemaphoreGive(cdc_lock);
    return err;
#else
    return target_uart_set_baudrate(baud);
#endif
}

static void bridge_usb_closed(void)
{
    status_led_notify_swd_session(false);
    status_led_notify_serial_session(false);
#if BRIDGE_ROLE_ID == BRIDGE_ROLE_HOST_ID
    xSemaphoreTake(cdc_lock, portMAX_DELAY);
    if (cdc_dtr) resync_led = true;
    cdc_dtr = false;
    cdc_baud = 0;
    release_requested = retry_release = retry_baud = false;
    xSemaphoreGive(cdc_lock);
#endif
}

esp_err_t bridge_serial_set_line_state(bool dtr, bool rts)
{
    status_led_notify_serial_session(dtr);
#if BRIDGE_ROLE_ID == BRIDGE_ROLE_HOST_ID
    xSemaphoreTake(cdc_lock, portMAX_DELAY);
    cdc_dtr = dtr;
    release_requested = dtr == rts;
    release_generation = wlink_generation();
    const uint8_t payload[2] = { dtr, rts };
    bool ready = wlink_peer_ready();
    esp_err_t err = ready ? wlink_send_serial(WLINK_CHANNEL_SERIAL_CMD, BRIDGE_SERCMD_LINE_STATE,
                                              payload, sizeof(payload)) : ESP_OK;
    resync_led = !ready || err != ESP_OK;
    retry_release = release_requested && resync_led;
    /* The slave restores 115200 when RST is asserted. Do not reapply an
       older pre-reset baud after a session change. */
    if (!dtr && rts && ready && err == ESP_OK) cdc_baud = 0;
    xSemaphoreGive(cdc_lock);
    return err;
#else
    return bridge_apply_line_state(dtr, rts);
#endif
}

/*
 * The USB device side knows nothing about the roles: it calls back into this table.
 * Wired and wireless host differ only in what serial_send/set_baudrate/set_line_state
 * do; the probe callbacks are the same entry points the vendor bulk path uses.
 */
static const usb_device_ops_t k_bridge_usb_ops = {
    .usb_closed = bridge_usb_closed,
    .serial_send = bridge_serial_send,
    .serial_set_baudrate = bridge_serial_set_baudrate,
    .serial_set_line_state = bridge_serial_set_line_state,
    .probe_init = bridge_probe_init,
#if BRIDGE_ROLE_ID == BRIDGE_ROLE_HOST_ID
    .probe_exchange = bridge_probe_exchange,
#else
    .probe_process_data = bridge_probe_process_data,
    .probe_get_data_to_send = bridge_probe_get_data_to_send,
    .probe_free_sent_data = bridge_probe_free_sent_data,
#endif
    .probe_handle_command = bridge_probe_handle_command,
    .probe_get_proto_caps = bridge_probe_get_proto_caps,
    .probe_handle_esp32_tdi_bootstrapping = bridge_probe_handle_esp32_tdi_bootstrapping,
};

#endif /* BRIDGE_HAS_USB */

/* ================================================================== SWD engine */

#if BRIDGE_LOCAL_TARGET

/*
 * A wired bridge reaches its DAP engine through the USB vendor interface, so this
 * branch is where its SWD traffic and session edges show up. The wireless slave
 * already notifies from the link receive path; repeating it here is harmless and
 * keeps the wired role on the same code.
 */
esp_err_t bridge_probe_init(void)
{
    return debug_probe_init();
}

esp_err_t bridge_probe_process_data(const uint8_t *data, size_t len)
{
    status_led_notify_activity(STATUS_LED_ACT_SWD);
    bridge_dap_track_session(data, len);
    return debug_probe_process_data(data, len);
}

uint8_t *bridge_probe_get_data_to_send(size_t *len, TickType_t timeout)
{
    uint8_t *data = debug_probe_get_data_to_send(len, timeout);

    if (data != NULL) {
        status_led_notify_activity(STATUS_LED_ACT_SWD);
    }

    return data;
}

void bridge_probe_free_sent_data(uint8_t *data)
{
    debug_probe_free_sent_data(data);
}

esp_err_t bridge_probe_handle_command(uint8_t cmd, uint16_t wValue,
                                      const uint8_t **out_data, size_t *out_len)
{
    return debug_probe_handle_command(cmd, wValue, out_data, out_len);
}

int bridge_probe_get_proto_caps(void *dest)
{
    return debug_probe_get_proto_caps(dest);
}

void bridge_probe_handle_esp32_tdi_bootstrapping(bool rebooting)
{
    debug_probe_handle_esp32_tdi_bootstrapping(rebooting);
}

#endif /* BRIDGE_LOCAL_TARGET */

/* ============================================================ public entry point */

esp_err_t bridge_start(void)
{
    esp_err_t err = ESP_OK;
#if BRIDGE_WIRELESS
#if BRIDGE_ROLE_ID == BRIDGE_ROLE_HOST_ID
    cdc_lock = xSemaphoreCreateMutex();
    if (!cdc_lock) return ESP_ERR_NO_MEM;
#else
    wlink_set_uart_reset_handler(bridge_release_lines);
#endif
    wlink_set_peer_observer(bridge_peer_confirmed);
#endif
#if BRIDGE_HAS_USB
    err = usb_device_register_ops(&k_bridge_usb_ops);
    if (err != ESP_OK) {
        return err;
    }
#endif

#if BRIDGE_ROLE_ID == BRIDGE_ROLE_WIRED_ID
    err = bridge_wired_init();
    if (err == ESP_OK) {
        err = usb_device_start();
    }
#elif BRIDGE_ROLE_ID == BRIDGE_ROLE_HOST_ID
    err = bridge_host_init();
    if (err == ESP_OK) {
        err = usb_device_start();
    }
    if (err == ESP_OK) {
        ESP_LOGI(TAG, "ESP USB Bridge running as wireless host (USB <-> ESP-NOW)");
    }
#else
    err = bridge_slave_init();
    if (err == ESP_OK) {
        ESP_LOGI(TAG, "ESP USB Bridge running as wireless slave (UART + SWD over ESP-NOW)");
    }
#endif

    return err;
}
