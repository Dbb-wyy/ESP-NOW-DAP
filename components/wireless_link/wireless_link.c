// SPDX-License-Identifier: Apache-2.0
#include "sdkconfig.h"
#if !CONFIG_BRIDGE_ROLE_WIRED
#include <inttypes.h>
#include <stdatomic.h>
#include <stdio.h>
#include "esp_idf_version.h"
#include "esp_log.h"
#include "esp_timer.h"
#include "esp_wifi.h"
#include "esp_now.h"
#include "esp_mac.h"
#include "esp_random.h"
#include "esp_system.h"
#include "esp_netif.h"
#include "esp_event.h"
#include "nvs_flash.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/queue.h"
#include "freertos/semphr.h"
#include "wireless_link.h"
#include "wireless_link_priv.h"
#include "uart_window.h"
#include "wlink_pair.h"

_Static_assert(WL_MTU <= ESP_NOW_MAX_DATA_LEN, "Wireless frames must fit ESP-NOW v1");

static const char *TAG = "wlink";
static const uint8_t broadcast[6] = {255,255,255,255,255,255};
static uint8_t peer[6], own[6];
static bool learned;
static wlink_role_t role;
static wl_session_t session;
static atomic_uint generation, ready_generation, last_live;
static _Atomic(wlink_rx_cb_t) handlers[WLINK_CHANNEL_COUNT];
static SemaphoreHandle_t tx_lock, tx_idle;
static QueueHandle_t rx_queue, uart_queue, serial_tx, serial_ack_tx, serial_ack_rx;
static atomic_int feedback;
static atomic_uint rate;
static atomic_uint mac_ok, mac_fail, rejected, rx_drop, tx_fail;
static atomic_uint dap_ok, dap_fail, retransmits, slowest, uart_drop;
#if CONFIG_BRIDGE_ROLE_WIRELESS_HOST
static atomic_uint dap_total_us, dap_peak_us, dap_wait_samples, dap_wait_total_us;
#endif
static atomic_int rssi, beacon_rssi;
static uint32_t serial_last;
static atomic_uint expired_line_state, expired_baud;
static atomic_bool expired_led;
static atomic_uint serial_retry, serial_timeout, serial_duplicate, serial_rx_busy;
static atomic_uint serial_full, serial_stale, serial_exhausted, serial_unhandled;
static atomic_uint serial_unsent_bytes, serial_unknown_bytes;
static atomic_uint serial_busy, serial_merged, serial_gap, serial_old_ack, serial_peak, serial_lost_bytes;
static TaskHandle_t serial_task;
static atomic_bool need_idle, need_lock;

static void wake_serial(atomic_bool *flag)
{
    if (atomic_load(flag) && atomic_exchange(flag, false)) xTaskNotifyGive(serial_task);
}

static wl_rate_t adaptive = { .index = 3 };

typedef struct {
    uint8_t src[6], dst[6], bytes[WL_MTU];
    int8_t rssi;
    uint16_t size;
} rx_frame_t;

typedef struct {
    wlink_ticket_t ticket;
    uint8_t type, sub, data[WL_PAYLOAD];
    uint16_t size;
} serial_frame_t;

static uint32_t now_ms(void)
{
    return (uint32_t)(esp_timer_get_time() / 1000);
}

uint32_t wlink_generation(void) { return atomic_load(&generation); }
bool wlink_peer_ready(void)
{
    unsigned ready = atomic_load(&ready_generation);
    return ready && ready == wlink_generation();
}
bool wlink_link_up(void)
{
    uint32_t live = atomic_load(&ready_generation);
    uint32_t stamp = atomic_load(&last_live);
    return wl_live(live, now_ms(), stamp, CONFIG_WLINK_PEER_TIMEOUT_MS);
}

bool wlink_link_weak(void)
{
    /* One reader (the LED task). Never take the transmit lock or reset counters. */
    static unsigned last_mac, last_dap, last_uart, last_fail;
    static uint32_t sampled, warning, previous_generation;
    static bool weak;
    uint32_t now = now_ms(), gen = wlink_generation();
    if (gen != previous_generation || now - sampled >= 1000) {
        unsigned mac = mac_fail, dap = retransmits, uart = serial_retry;
        unsigned failures = dap_fail + serial_timeout;
        if (gen != previous_generation) {
            weak = false;
            previous_generation = gen;
        } else if (mac - last_mac >= 3 || dap - last_dap >= 3 ||
                   uart - last_uart >= 3 || failures != last_fail) {
            weak = true;
            warning = now;
        }
        sampled = now;
        last_mac = mac;
        last_dap = dap;
        last_uart = uart;
        last_fail = failures;
    }
    if (weak && now - warning >= 4000) weak = false;
    return weak;
}

/* Installed once before starting the radio. */
static void (*uart_reset)(void);
void wlink_set_uart_reset_handler(void (*handler)(void))
{
    uart_reset = handler;
}

static void (*peer_observer)(uint32_t, unsigned, unsigned, bool);
void wlink_set_peer_observer(void (*observer)(uint32_t, unsigned, unsigned, bool))
{
    peer_observer = observer;
}

static unsigned initial_rate(void)
{
#if CONFIG_WLINK_TX_RATE_24M
    return 24;
#elif CONFIG_WLINK_TX_RATE_6M
    return 6;
#elif CONFIG_WLINK_TX_RATE_12M
    return 12;
#elif CONFIG_WLINK_TX_RATE_11M
    return 11;
#elif CONFIG_WLINK_TX_RATE_54M
    return 54;
#else
    return 1;
#endif
}

static esp_err_t apply_rate(unsigned mbps)
{
    esp_now_rate_config_t cfg = {.phymode = WIFI_PHY_MODE_11G};
    switch (mbps) {
    case 1: cfg.phymode = WIFI_PHY_MODE_11B; cfg.rate = WIFI_PHY_RATE_1M_L; break;
    case 11: cfg.phymode = WIFI_PHY_MODE_11B; cfg.rate = WIFI_PHY_RATE_11M_S; break;
    case 6: cfg.rate = WIFI_PHY_RATE_6M; break;
    case 12: cfg.rate = WIFI_PHY_RATE_12M; break;
    case 24: cfg.rate = WIFI_PHY_RATE_24M; break;
    case 54: cfg.rate = WIFI_PHY_RATE_54M; break;
    default: return ESP_ERR_INVALID_ARG;
    }
    esp_err_t err = esp_now_set_peer_rate_config(peer, &cfg);
    if (err == ESP_OK) {
        rate = mbps;
        ESP_LOGI(TAG, "ESP-NOW transmit rate for " MACSTR ": %u Mbps", MAC2STR(peer), mbps);
    }
    return err;
}

#if ESP_IDF_VERSION >= ESP_IDF_VERSION_VAL(5, 5, 0)
static void on_sent(const esp_now_send_info_t *info, esp_now_send_status_t status)
{
    const uint8_t *dest = info ? info->des_addr : NULL;
#else
static void on_sent(const uint8_t *dest, esp_now_send_status_t status)
{
#endif
    if (dest && memcmp(dest, broadcast, 6)) {
        const bool ok = status == ESP_NOW_SEND_SUCCESS;
        if (ok) mac_ok++;
        else mac_fail++;
        feedback = ok ? 1 : -1;
    }
    xSemaphoreGive(tx_idle);
    wake_serial(&need_idle);
}

/* Only one physical TX at a time, including discovery. The callback releases
 * the slot. Wait for it before changing PHY settings or starting another TX. */
static esp_err_t transmit(uint8_t type, uint8_t sub, wlink_ticket_t ticket,
                          uint64_t destination, const void *data, size_t len,
                          const wlink_guard_t *guard)
{
    /* UART ACKs and data yield while a DAP transaction is using the radio slot. */
    const TickType_t timeout =
        type == WL_SERIAL || type == WL_CONTROL || type == WL_SERIAL_ACK
            ? 0 : pdMS_TO_TICKS(30) + 1;
    if (len > WL_PAYLOAD || (len && !data)) return ESP_ERR_INVALID_ARG;
#if CONFIG_BRIDGE_ROLE_WIRELESS_HOST
    const int64_t started = type == WL_DAP ? esp_timer_get_time() : 0;
#endif
    /* Arm before trying so completion between try and sleep is remembered. */
    if (!timeout) need_lock = true;
    if (xSemaphoreTake(tx_lock, timeout) != pdTRUE) return ESP_ERR_TIMEOUT;
    if (!timeout) need_lock = false;
    esp_err_t err = ESP_ERR_INVALID_STATE;
    bool unicast = type != WL_HELLO;
    if (type >= WL_SERIAL) {
        if (!ticket.generation || ticket.generation != generation) goto finish;
        if (role == WLINK_ROLE_HOST && !session.confirmed) goto finish;
        destination = session.remote;

    }
    wl_header_t header = {type, role, sub, len, session.local, destination, ticket.id};
    if (!wl_valid(&header)) goto finish;
    if (!timeout) need_idle = true;
    if (xSemaphoreTake(tx_idle, timeout) != pdTRUE) {
        err = ESP_ERR_TIMEOUT;
        goto finish;
    }
#if CONFIG_BRIDGE_ROLE_WIRELESS_HOST
    /* Only successful acquisitions, before PHY rate selection or submission. */
    if (type == WL_DAP) {
        dap_wait_total_us += (uint32_t)(esp_timer_get_time() - started);
        dap_wait_samples++;
    }
#endif
    if (!timeout) need_idle = false;
    int previous = atomic_exchange(&feedback, 0);
#if !CONFIG_WLINK_ADAPTIVE
    (void)previous;
    (void)adaptive;
#else
    if (previous) {
        unsigned new_rate = wl_rate_update(&adaptive, previous > 0);
        if (new_rate != rate && apply_rate(new_rate) != ESP_OK)
            ESP_LOGW(TAG, "rate update failed");
    }
#endif
    uint8_t buf[WL_MTU];
    wl_encode(buf, &header);
    if (len) memcpy(buf + WL_HEADER, data, len);
    if (guard && !guard->current(guard->token))
        err = ESP_ERR_INVALID_STATE;
    else
        err = esp_now_send(unicast ? peer : broadcast, buf, WL_HEADER + len);
    if (err != ESP_OK) xSemaphoreGive(tx_idle);
finish:
    if (err != ESP_OK && (timeout || err != ESP_ERR_TIMEOUT)) tx_fail++;
    xSemaphoreGive(tx_lock);
    wake_serial(&need_lock);
    return err;
}

esp_err_t wlink_send_dap(wlink_ticket_t ticket, const uint8_t *data, size_t len,
                         const wlink_guard_t *guard)
{
    return transmit(WL_DAP, 0, ticket, 0, data, len, guard);
}

esp_err_t wlink_send_serial(wlink_channel_t channel, uint8_t sub, const void *data, size_t len)
{
    if ((channel != WLINK_CHANNEL_SERIAL && channel != WLINK_CHANNEL_SERIAL_CMD) ||
        !data || !len) return ESP_ERR_INVALID_ARG;
    wlink_ticket_t ticket = {.generation = wlink_generation()};
    if (!ticket.generation) {
        serial_stale++;
        uart_drop++;
        serial_lost_bytes += len;
        return ESP_ERR_INVALID_STATE;
    }
    uint8_t type = channel == WLINK_CHANNEL_SERIAL ? WL_SERIAL : WL_CONTROL;
    const uint8_t *src = data;
    while (len) {
        size_t n = len < WL_PAYLOAD ? len : WL_PAYLOAD;
        /* Never wait for Wi-Fi inside the USB/target UART callback. */
        uart_slot_t item = {.type = type, .sub = sub, .generation = ticket.generation, .size = n};
        memcpy(item.data, src, n);
        if (!xQueueSend(serial_tx, &item, 0)) {
            serial_full++;
            serial_lost_bytes += len;
            uart_drop++;
            return ESP_ERR_NO_MEM;
        }
        unsigned depth = uxQueueMessagesWaiting(serial_tx);
        unsigned peak = serial_peak;
        while (depth > peak && !atomic_compare_exchange_weak(&serial_peak, &peak, depth)) {}
        xTaskNotifyGive(serial_task);
        src += n;
        len -= n;
    }
    return ESP_OK;
}

static void serial_discard(const uart_slot_t *s)
{
    if (s->attempts) serial_unknown_bytes += s->size;
    else serial_unsent_bytes += s->size;
    uart_drop++;
}

static void serial_sender(void *arg)
{
    static uart_window_t w;  /* keep the payloads off the task stack */
    wlink_ticket_t pending = {0}, ack;
    uart_slot_t item;
    for (;;) {
        uint32_t gen = wlink_generation(), now = now_ms();
        if (w.generation != gen) {
            serial_stale += w.count;
            for (unsigned i = 0; i < w.count; i++) serial_discard(uart_at(&w, i));
            memset(&w, 0, sizeof(w));
            w.generation = gen;
            pending = (wlink_ticket_t){0};
        }
        if (xQueueReceive(serial_ack_rx, &ack, 0) &&
            !uart_ack(&w, ack.generation, ack.id)) serial_old_ack++;
        if (xQueueReceive(serial_ack_tx, &ack, 0) && ack.generation == gen)
            pending = ack;
        while (w.count && uart_expired(uart_at(&w, 0), now)) {
            const uart_slot_t *head = uart_at(&w, 0);
            if (head->type == WL_CONTROL && (head->sub & ~WL_RESUME) == 1)
                expired_line_state++;
            if (head->type == WL_CONTROL && (head->sub & ~WL_RESUME) == 0)
                expired_baud++;
            if (head->type == WL_CONTROL && (head->sub & ~WL_RESUME) == 2)
                expired_led = true;
            serial_discard(head);
            serial_timeout++;
            uart_abandon_head(&w);
        }
        while (xQueuePeek(serial_tx, &item, 0)) {
            if (item.generation != gen) {
                if (item.generation == wlink_generation()) break;
                serial_stale++;
                serial_discard(&item);
            } else if (w.last_id == UINT32_MAX) {
                serial_exhausted++;
                serial_discard(&item);
            } else {
                unsigned before = w.count;
                if (!uart_push(&w, &item, now)) break;
                if (before == w.count) serial_merged++;
            }
            xQueueReceive(serial_tx, &item, 0);
        }

        uart_slot_t *s = uart_due(&w, now);
        if (!pending.id && !s) {
            /* Queue producers, session changes and cumulative ACKs wake us.
             * An outstanding application frame also has a retry deadline. */
            TickType_t wait = portMAX_DELAY;
            if (w.count) wait = pdMS_TO_TICKS(uart_wait_ms(uart_at(&w, 0), now)) + 1;
            ulTaskNotifyTake(pdTRUE, wait);
            continue;
        }
        wlink_ticket_t t = pending.id ? pending : (wlink_ticket_t){gen, s->id};
        esp_err_t err = pending.id
            ? transmit(WL_SERIAL_ACK, 0, t, 0, NULL, 0, NULL)
            : transmit(s->type, s->sub, t, 0, s->data, s->size, NULL);
        if (err == ESP_OK) {
            if (pending.id) {
                pending.id = 0;
            } else {
                if (s->attempts++) serial_retry++;
                s->last_tx = now_ms();
            }
            continue;
        }
        if (err == ESP_ERR_TIMEOUT) serial_busy++;
        else if (pending.id) pending.id = 0; /* peer retries if this ACK was lost */
        /* Normal contention ends in on_sent()/unlock, not at the next tick.
         * Bound the wait even if Wi-Fi fails to deliver a completion. */
        ulTaskNotifyTake(pdTRUE, 1);
    }
}

static void on_receive(const esp_now_recv_info_t *info, const uint8_t *p, int len)
{
    if (!info || !info->src_addr || !info->des_addr || !p || len < WL_HEADER ||
        len > WL_MTU || p[0] != 0xd2 || p[1] || p[2] != WL_VERSION) return;
    rx_frame_t item = {.size = len, .rssi = info->rx_ctrl ? info->rx_ctrl->rssi : 0};
    memcpy(item.src, info->src_addr, 6);
    memcpy(item.dst, info->des_addr, 6);
    memcpy(item.bytes, p, len);
    if (xQueueSend(rx_queue, &item, 0) != pdTRUE) rx_drop++;
}

/* Only the UART worker calls this. A change may arrive during an old
   callback, so do not drive GPIO directly from the discovery worker. */
static void uart_deliver(const serial_frame_t *r)
{
    static uint32_t seen;
    uint32_t current = wlink_generation();
    if (seen != current) {
        if (seen && uart_reset) uart_reset();
        seen = current;
    }
    if (!r->size) return; /* Local wakeup, not a wire frame. */
    if (r->ticket.generation != current) {
        serial_stale++;
        uart_drop++;
        return;
    }
    wlink_channel_t ch = r->type == WL_SERIAL ? WLINK_CHANNEL_SERIAL : WLINK_CHANNEL_SERIAL_CMD;
    wlink_rx_cb_t cb = handlers[ch];
    if (cb) cb(ch, r->sub, r->ticket, r->data, r->size);
    else { serial_unhandled++; uart_drop++; }
}

static void uart_worker(void *arg)
{
    serial_frame_t r;
    while (true) {
        if (xQueueReceive(uart_queue, &r, portMAX_DELAY)) uart_deliver(&r);
    }
}

static esp_err_t add_peer(const uint8_t *mac, bool encrypted)
{
    esp_now_peer_info_t r = {.channel = CONFIG_WLINK_CHANNEL, .ifidx = WIFI_IF_STA, .encrypt = encrypted};
    memcpy(r.peer_addr, mac, 6);
    if (encrypted) memcpy(r.lmk, link_lmk, sizeof(r.lmk));
    return esp_now_add_peer(&r);
}

/* Only the link worker mutates the session. Remote boot changes are committed
 * under tx_lock so a queued response cannot cross over into the new session. */
static void discover(const rx_frame_t *rx, const wl_header_t *h)
{
    if (!learned) {
        if (add_peer(rx->src, true) != ESP_OK) return;
        memcpy(peer, rx->src, 6);
        learned = true;
        /* Announce immediately so the remote can install its encrypted peer. */
        transmit(WL_HELLO, 0, (wlink_ticket_t){0, LINK_GROUP}, 0, NULL, 0, NULL);
        if (apply_rate(initial_rate()) != ESP_OK) ESP_LOGW(TAG, "rate setting failed");
    }
    beacon_rssi = rx->rssi;
    session.candidate = h->sender;
    do { session.challenge = esp_random(); } while (!session.challenge);
    transmit(WL_PING, 0, (wlink_ticket_t){0, session.challenge}, h->sender, NULL, 0, NULL);
}

static void dispatch(const rx_frame_t *rx)
{
    wl_header_t h;
    if (!wl_decode(&h, rx->bytes, rx->size, role) ||
        !wl_route(&h, rx->src, rx->dst, own, learned ? peer : NULL, LINK_GROUP)) {
        rejected++;
        return;
    }
    if (h.type == WL_HELLO) {
        discover(rx, &h);
        return;
    }
    if (h.receiver != session.local) {
        rejected++;
        return;
    }
    if (h.type == WL_PING) {
        transmit(WL_PONG, h.sender == session.remote, (wlink_ticket_t){0, h.id},
                 h.sender, NULL, 0, NULL);
        return;
    }
    if (h.type == WL_PONG) {
        bool changed = h.sender != session.remote;
        xSemaphoreTake(tx_lock, portMAX_DELAY);
        bool was_ready = session.confirmed;
        bool accepted = wl_accept_pong(&session, &h);
        if (accepted) {
            rssi = rx->rssi;
            last_live = now_ms();
            if (changed) {
                serial_last = 0;
                generation++;
            }
            ready_generation = session.confirmed ? atomic_load(&generation) : 0;
        }
        xSemaphoreGive(tx_lock);
        wake_serial(&need_lock);
        if (accepted && session.confirmed && peer_observer)
            peer_observer(wlink_generation(), expired_line_state, expired_baud,
                          atomic_exchange(&expired_led, false));
        if (accepted && changed) {
            /* A full queue already guarantees a wakeup. The UART task handles
               the change after old in-flight work, before any new commands. */
            if (uart_reset) {
                const serial_frame_t wake = {0};
                xQueueSend(uart_queue, &wake, 0);
            }
            xTaskNotifyGive(serial_task);
            /* Prompt another challenge now that we can answer with READY. */
            transmit(WL_HELLO, 0, (wlink_ticket_t){0, LINK_GROUP}, 0, NULL, 0, NULL);
        }
        if (accepted && session.confirmed && (changed || !was_ready))
            ESP_LOGI(TAG, "Peer discovered: " MACSTR " v2 session=%u", MAC2STR(peer), (unsigned)generation);
        return;
    }
    if (!wl_data_matches(&session, &h)) {
        rejected++;
        return;
    }
    rssi = rx->rssi;
    const uint8_t *data = rx->bytes + WL_HEADER;
    wlink_ticket_t ticket = {generation, h.id};
    if (h.type == WL_DAP) {
        wlink_rx_cb_t cb = handlers[WLINK_CHANNEL_SWD];
        if (cb) cb(WLINK_CHANNEL_SWD, 0, ticket, data, h.size);
        else rx_drop++;
        return;
    }
    if (h.type == WL_SERIAL_ACK) {
        xQueueOverwrite(serial_ack_rx, &ticket);
        xTaskNotifyGive(serial_task);
        return;
    }
    if (!uart_in_order(serial_last, h.id, h.sub)) {
        if (h.id <= serial_last) serial_duplicate++;
        else serial_gap++;
        if (!serial_last) return;
        ticket.id = serial_last;
        xQueueOverwrite(serial_ack_tx, &ticket);
        xTaskNotifyGive(serial_task);
        return;
    }
    serial_frame_t msg = {.type = h.type, .sub = h.sub & ~WL_RESUME, .ticket = ticket, .size = h.size};
    memcpy(msg.data, data, h.size);
    if (xQueueSend(uart_queue, &msg, 0) != pdTRUE) {
        serial_rx_busy++;
        return;
    }
    serial_last = h.id;
    xQueueOverwrite(serial_ack_tx, &ticket);
    xTaskNotifyGive(serial_task);
}

void wlink_report_transaction(bool success, unsigned attempts, int64_t elapsed_us)
{
    if (success) {
        dap_ok++;
        if (role == WLINK_ROLE_HOST) last_live = now_ms();
    } else {
        dap_fail++;
    }
#if CONFIG_BRIDGE_ROLE_WIRELESS_HOST
    /* The host DAP worker is the sole writer. Unlike slowest, this peak
       survives the periodic console report. */
    dap_total_us += (uint32_t)elapsed_us;
    if (elapsed_us > dap_peak_us) dap_peak_us = (uint32_t)elapsed_us;
#endif
    if (attempts > 1) retransmits += attempts - 1;
    unsigned peak = atomic_load(&slowest);
    while (elapsed_us > peak &&
           !atomic_compare_exchange_weak(&slowest, &peak, (unsigned)elapsed_us)) {}
}

#if CONFIG_BRIDGE_ROLE_WIRELESS_HOST
void wlink_read_diag(wlink_diag_t *out)
{
    /* Independent atomic samples. No radio lock, feedback consumption or reset. */
    *out = (wlink_diag_t){
        .uptime_ms = now_ms(), .generation = wlink_generation(), .link_up = wlink_link_up(),
        .configured_mbps = rate, .rssi_dbm = rssi,
        .mac_ok = mac_ok, .mac_fail = mac_fail, .tx_fail = tx_fail, .rx_drop = rx_drop,
        .dap_ok = dap_ok, .dap_fail = dap_fail, .dap_retries = retransmits,
        .dap_total_us = dap_total_us, .dap_peak_us = dap_peak_us,
        .dap_wait_samples = dap_wait_samples, .dap_wait_total_us = dap_wait_total_us,
        .uart_drop = uart_drop, .uart_retries = serial_retry, .uart_timeout = serial_timeout,
        .uart_full = serial_full,
    };
}
#endif

static void report(void)
{
#if CONFIG_WLINK_STATS
    ESP_LOGI(TAG, "v2 gen=%u up=%d rate=%u unicast_dbm=%d beacon_dbm=%d mac_ok=%u mac_fail=%u "
             "tx_err=%u rx_drop=%u rejected=%u uart_drop=%u dap_ok=%u dap_fail=%u retry=%u peak_us=%u "
             "heap_min=%u link_stack_min=%u uart_retry=%u uart_timeout=%u uart_duplicate=%u uart_rx_busy=%u",
             (unsigned)generation, wlink_link_up(), (unsigned)rate, (int)rssi, (int)beacon_rssi,
             (unsigned)mac_ok, (unsigned)mac_fail, (unsigned)tx_fail, (unsigned)rx_drop,
             (unsigned)rejected, (unsigned)uart_drop, (unsigned)dap_ok, (unsigned)dap_fail,
             (unsigned)retransmits, atomic_exchange(&slowest, 0),
             (unsigned)esp_get_minimum_free_heap_size(), (unsigned)uxTaskGetStackHighWaterMark(NULL),
             (unsigned)serial_retry, (unsigned)serial_timeout,
             (unsigned)serial_duplicate, (unsigned)serial_rx_busy);
    ESP_LOGI(TAG, "uart_full=%u uart_rejected_bytes=%u uart_unsent_bytes=%u uart_unknown_bytes=%u "
             "uart_stale=%u uart_exhausted=%u "
             "uart_no_handler=%u uart_busy=%u uart_merged=%u uart_gap=%u uart_old_ack=%u uart_peak=%u",
             (unsigned)serial_full, (unsigned)serial_lost_bytes, (unsigned)serial_unsent_bytes,
             (unsigned)serial_unknown_bytes, (unsigned)serial_stale,
             (unsigned)serial_exhausted, (unsigned)serial_unhandled, (unsigned)serial_busy,
             (unsigned)serial_merged, (unsigned)serial_gap, (unsigned)serial_old_ack, (unsigned)serial_peak);
#endif
}

static void link_worker(void *arg)
{
    uint32_t beacon_ms = now_ms() - 1000, stats_ms = now_ms();
    uint32_t jitter = 0;
#if CONFIG_WLINK_DEBUG_LINK_TEST && CONFIG_BRIDGE_ROLE_WIRELESS_SLAVE
    uint32_t test_ms = now_ms(), count = 0;
#endif
    rx_frame_t item;
    while (true) {
        uint32_t now = now_ms();
        if (now - beacon_ms >= (wlink_link_up() ? 1000u : 250u) + jitter) {
            transmit(WL_HELLO, 0, (wlink_ticket_t){0, LINK_GROUP}, 0, NULL, 0, NULL);
            beacon_ms = now;
            jitter = esp_random() % 60;
        }
#if CONFIG_WLINK_DEBUG_LINK_TEST && CONFIG_BRIDGE_ROLE_WIRELESS_SLAVE
        if (wlink_link_up() && now - test_ms >= 1000u) {
            char line[40];
            int n = snprintf(line, sizeof(line), "connected %" PRIu32 "\r\n", ++count);
            ESP_LOGI(TAG, "connected %" PRIu32, count);
            if (n > 0 && (size_t)n < sizeof(line))
                wlink_send_serial(WLINK_CHANNEL_SERIAL, 0, line, n);
            test_ms = now;
        }
#endif
        if (now - stats_ms >= 5000u) {
            report();
            stats_ms = now;
        }
        if (xQueueReceive(rx_queue, &item, pdMS_TO_TICKS(50))) dispatch(&item);
    }
}

esp_err_t wlink_register_rx(wlink_channel_t ch, wlink_rx_cb_t cb)
{
    if ((unsigned)ch >= WLINK_CHANNEL_COUNT || !cb) return ESP_ERR_INVALID_ARG;
    handlers[ch] = cb;
    return ESP_OK;
}

esp_err_t wlink_init(wlink_role_t identity)
{
    if (identity != WLINK_ROLE_HOST && identity != WLINK_ROLE_SLAVE) return ESP_ERR_INVALID_ARG;
    if (role) return ESP_ERR_INVALID_STATE;
    role = identity;
    rx_queue = xQueueCreate(16, sizeof(rx_frame_t));
    uart_queue = xQueueCreate(12, sizeof(serial_frame_t));
    serial_tx = xQueueCreate(12, sizeof(uart_slot_t));
    serial_ack_tx = xQueueCreate(1, sizeof(wlink_ticket_t));
    serial_ack_rx = xQueueCreate(1, sizeof(wlink_ticket_t));
    tx_lock = xSemaphoreCreateMutex();
    tx_idle = xSemaphoreCreateBinary();
    if (!rx_queue || !uart_queue || !serial_tx || !serial_ack_tx || !serial_ack_rx || !tx_lock || !tx_idle) return ESP_ERR_NO_MEM;
    xSemaphoreGive(tx_idle);
    esp_err_t err = nvs_flash_init();
    if (err != ESP_OK) return err;
    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());
    if (!esp_netif_create_default_wifi_sta()) return ESP_FAIL;
    wifi_init_config_t cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&cfg));
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_ps(WIFI_PS_NONE));
    ESP_ERROR_CHECK(esp_wifi_start());
    ESP_ERROR_CHECK(esp_wifi_set_channel(CONFIG_WLINK_CHANNEL, WIFI_SECOND_CHAN_NONE));
    ESP_ERROR_CHECK(esp_wifi_get_mac(WIFI_IF_STA, own));
    do { esp_fill_random(&session.local, sizeof(session.local)); } while (!session.local);
    ESP_ERROR_CHECK(esp_now_init());
    ESP_ERROR_CHECK(add_peer(broadcast, false));
    ESP_ERROR_CHECK(esp_now_register_send_cb(on_sent));
    ESP_ERROR_CHECK(esp_now_register_recv_cb(on_receive));
    if (xTaskCreate(uart_worker, "link_uart", 4096, NULL, 4, NULL) != pdPASS ||
        xTaskCreate(serial_sender, "link_tx", 4096, NULL, 3, &serial_task) != pdPASS ||
        xTaskCreate(link_worker, "wlink", 5120, NULL, 8, NULL) != pdPASS) return ESP_ERR_NO_MEM;
    ESP_LOGI(TAG, "Link up as %s, mac " MACSTR ", channel %d (wire v%d, DAP %d B)",
             role == WLINK_ROLE_HOST ? "HOST" : "SLAVE", MAC2STR(own), CONFIG_WLINK_CHANNEL, WL_VERSION, WL_DAP_LIMIT);
    return ESP_OK;
}
#endif
