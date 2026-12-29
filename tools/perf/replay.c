// SPDX-License-Identifier: Apache-2.0
/* Run both production bridge roles against a synchronous lossy test radio.
 * Only the RTOS, time, hardware and USB connection are simulated. */
#include <assert.h>
#include <setjmp.h>
#include <stdio.h>
#include <string.h>
#include "bridge_priv.h"
#include "usb_device.h"
#include "debug_probe.h"
#include "wireless_link_priv.h"
#include "uart_window.h"
#include "dap_transaction.h"

/* Deterministic lossy transport for the production UART window. */
static void serial_window(void)
{
    uart_window_t w = {.generation = 7};
    uart_slot_t a = {.generation = 7, .size = 32, .type = WL_SERIAL, .data = {1}};
    uart_slot_t cmd = {.generation = 7, .size = 2, .type = WL_CONTROL, .sub = 1};
    uint32_t now = UINT32_MAX - 9;
    assert(uart_push(&w, &a, now));
    a.data[0] = 2;
    assert(uart_push(&w, &a, now) && w.count == 1);
    uart_slot_t *s = uart_due(&w, now);
    assert(s && s->size == 64 && s->data[0] == 1 && s->data[32] == 2);
    assert(!uart_push(&w, &cmd, now));
    assert(!uart_ack(&w, 7, 1)); /* ACK before submission */
    for (unsigned i = 1; i <= UART_WINDOW; i++) {
        if (i > 1) assert(uart_push(&w, &a, now));
        s = uart_due(&w, now);
        assert(s && s->id == i);
        s->attempts++;
        s->last_tx = now;
    }
    assert(!uart_push(&w, &a, now) && !uart_due(&w, now + 29));
    assert(uart_wait_ms(uart_at(&w, 0), now + 29) == 1);
    assert(!uart_ack(&w, 6, 3) && !uart_ack(&w, 7, 5));
    /* First packet lost, later packets arrive out of order. No receiver
     * progress on a full queue. A missing ACK causes a duplicate only. */
    uint32_t last = 0;
    unsigned executions = 0;
    assert(!uart_in_order(last, 2, 0) && !uart_in_order(last, 3, 0));
    assert(uart_in_order(last, 1, 0)); /* enqueue failed, don't advance */
    for (unsigned i = 1; i <= UART_WINDOW; i++) {
        s = uart_due(&w, now + 30);
        assert(s && s->id == i && uart_in_order(last, s->id, s->sub));
        last = s->id;
        executions++;
        assert(!uart_in_order(last, s->id, WL_RESUME));
        assert(uart_ack(&w, 7, i) && !uart_ack(&w, 7, i));
    }
    assert(executions == UART_WINDOW && !w.count);
    assert(uart_push(&w, &cmd, now) && !uart_push(&w, &a, now));
    s = uart_due(&w, now);
    s->attempts = UART_TRIES;
    s->last_tx = now;
    assert(!uart_expired(s, now + 29) && uart_expired(s, now + 30));
    uart_abandon_head(&w);
    assert(uart_push(&w, &a, now + 30));
    s = uart_due(&w, now + 30);
    assert(s->id == 6 && uart_in_order(last, 6, s->sub));
    assert(!uart_in_order(6, 5, WL_RESUME));
    s->attempts++;
    assert(uart_push(&w, &a, now + 100));
    assert(uart_expired(s, now + 330));
    uart_abandon_head(&w);
    assert(w.count == 1 && !uart_expired(uart_at(&w, 0), now + 330));
    assert(uart_in_order(last, 7, uart_at(&w, 0)->sub));
    assert(!uart_ack(&w, 7, 6));
    /* Repeated queue wrap and cumulative ACK loss, then peer reboot. */
    w = (uart_window_t){.generation = 8};
    assert(!uart_push(&w, &a, 0));
    a.generation = 8;
    for (unsigned i = 0; i < 3000; i++) {
        for (unsigned j = 0; j < 3; j++) {
            assert(uart_push(&w, &a, i));
            s = uart_due(&w, i);
            assert(s && s->id == i * 3 + j + 1);
            s->last_tx = i;
            s->attempts++;
        }
        assert(!uart_ack(&w, 7, s->id));
        assert(uart_ack(&w, 8, s->id) && !w.count);
    }
    w.last_id = UINT32_MAX;
    assert(!uart_push(&w, &a, 0));
    wl_header_t h = {WL_CONTROL, WL_HOST, WL_RESUME | 1, 2, 12, 13, 45};
    assert(wl_valid(&h));
    h.sub |= 2;
    assert(!wl_valid(&h));
    h.type = WL_DAP;
    assert(!wl_valid(&h));
    h.type = WL_SERIAL;
    h.sub = WL_RESUME;
    assert(wl_valid(&h));
    puts("PASS UART window: batching, barriers, loss, ACKs, ordering, expiry, resume, wrap, reboot");
}

static void protocol(void)
{
    const uint8_t host[6] = {2}, slave[6] = {4}, other[6] = {6};
    const uint8_t all[6] = {255,255,255,255,255,255};
    uint8_t frame[WL_MTU + 1] = {0};
    wl_header_t h = {WL_DAP, WL_HOST, 0, 1, 0x102, 0x304, 0x12345678}, got;
    wl_encode(frame, &h);
    const uint8_t wire[] = {0xd2,0,WL_VERSION,5,1,0,1,0, 2,1,0,0,0,0,0,0,
                           4,3,0,0,0,0,0,0, 0x78,0x56,0x34,0x12};
    assert(sizeof(wire) == WL_HEADER && !memcmp(frame, wire, sizeof(wire)));
    for (unsigned n = 0; n <= sizeof(frame); n++)
        assert(wl_decode(&got, frame, n, WL_SLAVE) == (n == WL_HEADER+1));
    assert(!wl_decode(&got, frame, WL_HEADER+1, WL_HOST));
    wl_header_t ack = {WL_SERIAL_ACK, WL_SLAVE, 0, 0, 0x304, 0x102, h.id};
    wl_encode(frame, &ack);
    assert(wl_decode(&got, frame, WL_HEADER, WL_HOST) && got.id == ack.id);
    assert(!wl_decode(&got, frame, WL_HEADER + 1, WL_HOST));
    assert(WL_VERSION == EXPECTED_WL_VERSION && WL_DAP_LIMIT == EXPECTED_DAP_SIZE);
    assert(DEBUG_PROBE_PACKET_SIZE == EXPECTED_DAP_SIZE);
    for (unsigned version = 2; version <= 6; version++) {
        frame[2] = version;
        assert(wl_decode(&got, frame, WL_HEADER, WL_HOST) == (version == EXPECTED_WL_VERSION));
    }
    wl_encode(frame, &h);
    for (unsigned i = 0; i < 6; i++) {
        frame[i] ^= 0x80;
        assert(!wl_decode(&got, frame, WL_HEADER+1, WL_SLAVE));
        frame[i] ^= 0x80;
    }
    assert(!wl_route(&h, host, all, slave, NULL, 9));
    assert(!wl_route(&h, host, slave, slave, NULL, 9));
    assert(!wl_route(&h, other, slave, slave, host, 9));
    assert(!wl_route(&h, host, all, slave, host, 9));
    assert(wl_route(&h, host, slave, slave, host, 9));
    wl_header_t hello = {WL_HELLO, WL_HOST, 0, 0, h.sender, 0, 9};
    assert(wl_valid(&hello) && wl_route(&hello, host, all, slave, NULL, 9));
    assert(!wl_route(&hello, host, all, slave, NULL, 10));
    wl_session_t s = {h.receiver, 0, h.sender, 42, false};
    assert(!wl_data_matches(&s, &h) && !wl_accept_pong(&s, &hello));
    wl_header_t pong = {WL_PONG, WL_HOST, 0, 0, h.sender, h.receiver, 41};
    assert(!wl_accept_pong(&s, &pong));
    pong.id++;
    assert(wl_accept_pong(&s, &pong) && !wl_accept_pong(&s, &pong));
    assert(!s.confirmed && wl_data_matches(&s, &h));
    pong.sub = 2;
    assert(!wl_valid(&pong));
    pong.sub = 1;
    s.challenge = ++pong.id;
    assert(wl_valid(&pong) && wl_accept_pong(&s, &pong) && s.confirmed);
    pong.sub = 0;
    assert(!wl_live(0, 200, 200, 3000) && wl_live(1, 200, 200, 3000));
    assert(!wl_live(1, 3200, 200, 3000) && wl_live(1, 2, UINT32_MAX-1, 5));
    s.challenge = ++pong.id;
    s.candidate = ++pong.sender;
    assert(wl_accept_pong(&s, &pong) && !s.confirmed && !wl_data_matches(&s, &h));
    h.sender++;
    s.local++;
    assert(!wl_data_matches(&s, &h));
    for (unsigned n = 0; n <= WL_PAYLOAD + 1; n++) {
        h.size = n;
        h.type = WL_DAP;
        assert(wl_valid(&h) == (n && n <= EXPECTED_DAP_SIZE));
        wl_encode(frame, &h);
        assert(wl_decode(&got, frame, WL_HEADER + n, WL_SLAVE) == (n && n <= EXPECTED_DAP_SIZE));
        h.type = WL_SERIAL;
        assert(wl_valid(&h) == (n && n <= WL_PAYLOAD));
        h.type = WL_CONTROL;
        assert(wl_valid(&h) == (n == 4));
        h.sub = 1;
        assert(wl_valid(&h) == (n == 2));
        h.sub = 2 | WL_RESUME;
        assert(wl_valid(&h) == (n == 1));
        h.role = WL_SLAVE;
        assert(!wl_valid(&h));
        h.role = WL_HOST;
        h.sub = 0;
    }
    wl_rate_t r = {.index = 3};
    unsigned expected[] = {24,12,12,6,6,1,1,1};
    for (unsigned i = 0; i < 8; i++) assert(wl_rate_update(&r, false) == expected[i]);
    for (unsigned i = 1; i < 128; i++) assert(wl_rate_update(&r, true) == 1);
    assert(wl_rate_update(&r, true) == 6);
    dap_rtt_t timing = {0};
    assert(dap_wait_us(&timing, 0, 250000) == 30000);
    dap_sample(&timing, 1000);
    assert(dap_wait_us(&timing, 0, 250000) == 15000);
    assert(dap_wait_us(&timing, 5, 250000) == 250000);
    dap_cache_t c = {0};
    assert(dap_accept(&c, 1, 1, UINT32_MAX, wire, 1) == DAP_RUN);
    assert(dap_accept(&c, 1, 1, UINT32_MAX, wire, 1) == DAP_REJECT);
    assert(dap_accept(&c, 1, 1, 0, wire, 1) == DAP_REJECT);
    assert(dap_accept(&c, 1, 1, 1, wire, 1) == DAP_REJECT);
    assert(dap_accept(&c, 2, 2, 1, wire, 1) == DAP_RUN);
    uint8_t read[] = {5,0,1,2}, answer[] = {5,1,1,0,0,0,0};
    assert(dap_reply_valid(read, sizeof(read), answer, 7));
    assert(!dap_reply_valid(read, sizeof(read), answer, 3));
    answer[1] = 0; answer[2] = 2;
    assert(dap_reply_valid(read, sizeof(read), answer, 3));
    puts("PASS framing, source, pairing, liveness, reboot, rate, RTO and response bounds");
}

static int64_t now;
static unsigned session, usb = 1, registrations;
static wlink_rx_cb_t callbacks[2];
static void (*worker)(void *);
static jmp_buf idle;
static bool in_slave;
static unsigned executions, sends, lost_req, lost_resp, copies, resets;
static bool wrong, reboot, cancelled, wait_reply, cancel_before_tx;
static wlink_ticket_t current;
static uint8_t write_cmd[] = {5, 0, 1, 0, 1, 2, 3, 4}, out[DEBUG_PROBE_PACKET_SIZE];
static struct queue {
    size_t size;
    unsigned capacity, count;
    uint8_t data[8][DEBUG_PROBE_PACKET_SIZE + sizeof(wlink_ticket_t) + sizeof(size_t)];
} q[2];
static unsigned queues;

int64_t esp_timer_get_time(void) { return now; }
void vTaskDelay(TickType_t n) { now += 10000LL*n; }
QueueHandle_t xQueueCreate(unsigned count, size_t size)
{
    assert(queues < 2 && count <= 8 && size <= sizeof(q[0].data[0]));
    q[queues].size = size;
    q[queues].capacity = count;
    return &q[queues++];
}
int xQueueSend(QueueHandle_t queue, const void *data, TickType_t wait)
{
    assert(!wait);
    if (queue->count == queue->capacity) return 0;
    memcpy(queue->data[queue->count++], data, queue->size);
    return 1;
}
int xQueueReceive(QueueHandle_t queue, void *data, TickType_t ticks)
{
    if (queue->count) {
        memcpy(data, queue->data[0], queue->size);
        --queue->count;
        if (queue->count) memmove(queue->data, queue->data+1, sizeof(queue->data[0])*queue->count);
        return 1;
    }
    if (in_slave) longjmp(idle, 1);
    vTaskDelay(ticks);
    return 0;
}
int xTaskCreatePinnedToCore(void (*fn)(void *), const char *name, int size,
                           void *param, int priority, void *handle, int core)
{
    worker = fn;
    return pdPASS;
}
static void drain(void)
{
    in_slave = true;
    if (!setjmp(idle)) worker(NULL);
    in_slave = false;
}
esp_err_t wlink_register_rx(wlink_channel_t c, wlink_rx_cb_t cb)
{
    if (c == WLINK_CHANNEL_SWD) {
        assert(registrations < 2);
        callbacks[registrations++] = cb;
    }
    return ESP_OK;
}
bool wlink_peer_ready(void) { return session != 0; }
void wlink_read_diag(wlink_diag_t *out) { *out = (wlink_diag_t){.rssi_dbm = -70}; }
uint32_t wlink_generation(void) { return session; }
bool usb_device_vendor_current(uint32_t g) { return g == usb; }
void wlink_report_transaction(bool ok, unsigned attempts, int64_t time) {}
void bridge_dap_track_session(const uint8_t *data, size_t n) {}
void bridge_on_link_serial(wlink_channel_t c, uint8_t s, wlink_ticket_t t, const uint8_t *p, size_t n) {}
void status_led_set_link_ops(const status_led_link_ops_t *ops) {}
void status_led_notify_activity(status_led_activity_t act) {}
void status_led_notify_serial_session(bool active) {}
const status_led_link_ops_t k_bridge_led_link_ops = {0};
void debug_probe_swd_init_direct(void) {}
esp_err_t wlink_init(wlink_role_t role) { return ESP_OK; }
esp_err_t bridge_local_target_start(void) { return ESP_OK; }
esp_err_t target_uart_set_baudrate(uint32_t baud) { return ESP_OK; }
esp_err_t bridge_apply_line_state(bool dtr, bool rts) { return ESP_OK; }
size_t debug_probe_swd_execute(const uint8_t *req, size_t n, uint8_t *p, size_t cap)
{
    assert(in_slave && n && cap >= 3);
    p[0] = req[0];
    if (req[0] == 3) { resets++; p[1] = 0; return 2; }
    executions++;
    if (req[0] == 0) { p[1] = 1; p[2] = 1; return 3; }
    if (req[0] == 6) {
        assert(n == EXPECTED_DAP_SIZE && cap == EXPECTED_DAP_SIZE);
        assert(req[2] == (EXPECTED_DAP_SIZE - 4) / 4 && !req[3] && req[4] == 3);
        p[1] = req[2];
        p[2] = 0;
        p[3] = 1;
        memset(p + 4, 0xac, cap - 4);
        return cap;
    }
    assert(n == sizeof(write_cmd) && !memcmp(write_cmd, req, n));
    p[1] = wait_reply ? 0 : 1;
    p[2] = wait_reply ? 2 : 1;
    return 3;
}

esp_err_t wlink_send_dap(wlink_ticket_t t, const uint8_t *data, size_t n, const wlink_guard_t *guard)
{
    now += 500;
    if (t.generation != session) return ESP_ERR_INVALID_STATE;
    if (cancel_before_tx) { usb++; cancel_before_tx = false; }
    assert((guard == NULL) == in_slave);
    if (guard && !guard->current(guard->token)) return ESP_ERR_INVALID_STATE;
    if (in_slave) {
        if (reboot) { session++; reboot = false; return ESP_OK; }
        if (cancelled) { usb++; cancelled = false; }
        if (lost_resp) { lost_resp--; return ESP_OK; }
        if (wrong) {
            wlink_ticket_t stale = t;
            stale.id++;
            callbacks[0](WLINK_CHANNEL_SWD, 0, stale, data, n);
            uint8_t wrong_op[] = {2,1};
            callbacks[0](WLINK_CHANNEL_SWD, 0, t, wrong_op, sizeof(wrong_op));
            return ESP_OK;
        }
        callbacks[0](WLINK_CHANNEL_SWD, 0, t, data, n);
        return ESP_OK;
    }
    sends++;
    current = t;
    if (lost_req) { lost_req--; return ESP_OK; }
    for (unsigned i = 0; i <= copies; i++) callbacks[1](WLINK_CHANNEL_SWD, 0, t, data, n);
    drain();
    return ESP_OK;
}
static size_t exchange(void) { return bridge_probe_exchange(write_cmd, sizeof(write_cmd), out, usb); }
int main(void)
{
    protocol();
    serial_window();
    const uint8_t *diag;
    size_t diag_len;
    assert(usb_diag_valid(0xc0, 1, 0, 96));
    assert(!usb_diag_valid(0x40, 1, 0, 96) && !usb_diag_valid(0xc1, 1, 0, 96));
    assert(!usb_diag_valid(0xc0, 1, 1, 96) && !usb_diag_valid(0xc0, 1, 0, 95));
    assert(!usb_diag_valid(0xc0, 1, 0, 97) && !usb_diag_valid(0xc0, 2, 0, 96));
    assert(!bridge_probe_handle_command(0xd1, 1, &diag, &diag_len));
    assert(diag_len == 96 && !memcmp(diag, "WLD1", 4) && diag[28] == 186);
    assert(bridge_probe_handle_command(0xd1, 2, &diag, &diag_len) == ESP_ERR_NOT_SUPPORTED);
    assert(!diag && !diag_len);
    assert(!bridge_host_init() && !bridge_slave_init() && worker && registrations == 2);
    assert(exchange() == 3 && !out[1] && out[2] == 8 && !sends && !executions);
    assert(dap_link_error(0, out) == 2 && !out[0] && !out[1]);
    assert(dap_link_error(2, out) == 2 && out[0] == 2 && !out[1]);
    assert(dap_link_error(6, out) == 4 && !out[1] && !out[2] && out[3] == 8);
    assert(dap_link_error(0x10, out) == 1 && out[0] == 0xff);
    session = 1;
    cancel_before_tx = true;
    assert(!exchange() && !sends && !executions);
    lost_req = lost_resp = 1;
    assert(exchange() == 3 && out[2] == 1 && sends == 3 && executions == 1);
    wlink_ticket_t first = current;
    uint8_t info[] = {0,0xfe};
    callbacks[1](WLINK_CHANNEL_SWD, 0, first, info, sizeof(info));
    drain();
    assert(executions == 1 && !q[0].count);
    copies = 12;
    assert(exchange() == 3 && executions == 2 && q[0].count == 3);
    copies = 0;
    callbacks[1](WLINK_CHANNEL_SWD, 0, first, write_cmd, sizeof(write_cmd));
    drain();
    assert(executions == 2);
    for (unsigned i = 0; i < 300; i++) assert(exchange() == 3);
    assert(executions == 302);
    wait_reply = true;
    unsigned before = sends;
    assert(exchange() == 3 && out[2] == 2 && sends == before+1);
    wait_reply = false;
    wrong = true;
    assert(exchange() == 3 && out[2] == 8 && executions == 304);
    wrong = false;
    lost_resp = 5;
    assert(exchange() == 3 && out[2] == 8 && executions == 305 && !lost_resp);
    cancelled = true;
    assert(!exchange() && executions == 306);
    reboot = true;
    before = sends;
    assert(exchange() == 3 && out[2] == 8 && executions == 307 && sends == before+1);
    callbacks[1](WLINK_CHANNEL_SWD, 0, first, write_cmd, sizeof(write_cmd));
    drain();
    assert(executions == 307);
    assert(bridge_probe_exchange(info, sizeof(info), out, usb) == 3 && !out[0] && resets == 1);
    session++;
    callbacks[1](WLINK_CHANNEL_SWD, 0, (wlink_ticket_t){session, 1}, info, sizeof(info));
    drain();
    assert(executions == 309 && resets == 2);
    uint8_t block[EXPECTED_DAP_SIZE + 1] = {6, 0, (EXPECTED_DAP_SIZE - 4) / 4, 0, 3};
    assert(!bridge_probe_exchange(block, sizeof block, out, usb));
    before = executions;
    lost_resp = 1;
    assert(bridge_probe_exchange(block, EXPECTED_DAP_SIZE, out, usb) == EXPECTED_DAP_SIZE);
    assert(executions == before + 1 && !lost_resp);
    for (unsigned i = 4; i < sizeof out; i++) assert(out[i] == 0xac);
    printf("PASS wire v%u: one execution for a retried %u-byte DAP exchange\n",
           EXPECTED_WL_VERSION, EXPECTED_DAP_SIZE);
    puts("PASS host + slave: dropped requests and responses, retries, queue overflow, stale IDs,");
    puts("     300 writes, WAIT, wrong reply, lost result, USB cancellation and peer reboot");
}
