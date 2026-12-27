/* Deterministic event replay for replay.py. No device I/O or RF timing model. */
#include <assert.h>
#include <inttypes.h>
#include <setjmp.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef int esp_err_t, TickType_t, SemaphoreHandle_t, StaticSemaphore_t, QueueHandle_t;
typedef int TaskHandle_t, RingbufHandle_t, esp_timer_handle_t, portMUX_TYPE, xfer_result_t;
#define CONFIG_BRIDGE_ROLE_WIRELESS_HOST 1
#define CONFIG_WLINK_PEER_TIMEOUT_MS 3000
#define BRIDGE_SWD_PROFILE 0
#define ESP_OK 0
#define ESP_ERR_INVALID_ARG -1
#define ESP_ERR_INVALID_STATE -2
#define ESP_NOW_ETH_ALEN 6
#define ESP_LOGD(...) ((void)0)
#define ESP_LOGI(...) ((void)0)
#define ESP_LOGW(...) ((void)0)
#define ESP_LOGE(...) ((void)0)
#define portMAX_DELAY 0xffffffffu
#define portMUX_INITIALIZER_UNLOCKED 0
#define portENTER_CRITICAL(m) assert((*(m))++ == 0)
#define portEXIT_CRITICAL(m) assert(--(*(m)) == 0)
#define pdTRUE 1
#define pdMS_TO_TICKS(n) ((n) / 10)
#define xSemaphoreCreateMutexStatic(storage) 2
#define xSemaphoreTake(lock, wait) ((void)0)
#define xSemaphoreGive(lock) ((void)0)
#define vTaskDelay(ticks) abort()
#define vTaskDelete(task) abort()
#define eub_abort() abort()
#define TUSB_DIR_IN 1
#define TUSB_DIR_OUT 0
#define tu_edpt_dir(ep) ((ep) >> 7)
#define TU_VERIFY(cond, result) do { if (!(cond)) return result; } while (0)
#include "bridge_priv.h"
#include "wireless_link_priv.h"
#include "eub_vendord.h"

static unsigned issues;
static void check(bool ok, const char *label) {
    printf("%s  %s\n", ok ? "PASS " : "ISSUE", label);
    issues += !ok;
}
static int64_t now;
static int64_t esp_timer_get_time(void) { return now; }
void status_led_notify_activity(status_led_activity_t act) {}
void bridge_dap_track_session(const uint8_t *data, size_t len) {}

/* All radio submissions succeed. Record destination and first response byte. */
typedef struct { const uint8_t *src_addr; } esp_now_recv_info_t;
static unsigned sends;
static uint8_t destination[6], answer;
static int wlink_add_peer(const uint8_t *mac) { return ESP_OK; }
static void wlink_set_tx_rate(const uint8_t *mac) {}
static int esp_now_send(const uint8_t *mac, const uint8_t *frame, size_t size) {
    assert(size > WLINK_HDR_LEN);
    memcpy(destination, mac, sizeof(destination));
    answer = frame[WLINK_HDR_LEN];
    sends++;
    return ESP_OK;
}
#include "link.inc"

/* One queue slot suffices here. Yield control whenever a worker would block. */
static jmp_buf idle;
static uint8_t slot[BRIDGE_SWD_PKT_SIZE + 2];
static bool occupied;
static unsigned executions;
static int xQueueSend(int q, const void *item, unsigned ticks) {
    if (occupied) return 0;
    memcpy(slot, item, sizeof(slot));
    occupied = true;
    return pdTRUE;
}
static int xQueueReceive(int q, void *item, unsigned ticks) {
    if (!occupied) longjmp(idle, 1);
    memcpy(item, slot, sizeof(slot));
    occupied = false;
    return pdTRUE;
}
static size_t debug_probe_swd_execute(const uint8_t *request, uint8_t *response) {
    executions++;
    response[0] = request[0];
    return 1;
}
#include "slave.inc"
_Static_assert(sizeof(slot) == sizeof(bridge_swd_req_t), "update test queue slot");
static void run_slave(uint8_t seq, uint8_t cmd) {
    uint8_t request[] = {cmd, 1};
    bridge_slave_swd_rx(WLINK_CHANNEL_SWD, 0, seq, request, sizeof(request));
    if (!setjmp(idle)) bridge_slave_swd_task(NULL);
}

/* Step the USB IN worker once, with an optional answer from the host RX path. */
static uint8_t reply[BRIDGE_SWD_PKT_SIZE];
static size_t ready;
static unsigned pushes, stalls, transfers, rearms;
static int last_in;
static bool stepped;
static int xRingbufferSend(int ring, const void *data, size_t len, unsigned ticks) {
    if (ready) return 0;
    assert(len <= sizeof(reply));
    memcpy(reply, data, len);
    ready = len;
    pushes++;
    return pdTRUE;
}
#include "host.inc"
static uint8_t *get_reply(size_t *len, TickType_t ticks) {
    if (stepped) longjmp(idle, 1);
    stepped = true;
    *len = ready;
    ready = 0;
    return *len ? reply : NULL;
}
static void release_reply(uint8_t *data) {}
static esp_err_t accept_out(const uint8_t *data, size_t len) { return ESP_OK; }
static const usb_device_ops_t *usb_device_get_ops(void) {
    static const usb_device_ops_t ops = {.probe_get_data_to_send = get_reply,
        .probe_process_data = accept_out, .probe_free_sent_data = release_reply};
    return &ops;
}
static void usbd_edpt_stall(int port, int ep) { stalls++; }
static void usbd_edpt_clear_stall(int port, int ep) {}
static bool eub_endpt_transfer(int port, int ep, uint8_t *data, uint16_t len) {
    if (ep == 3) rearms++;
    else { transfers++; last_in = ep; }
    return true;
}
#include "usb.inc"
static void mount_usb(void) {
    eub_vendord_reset(0);
    s_eub_vendord_itf.ep_out = 3;
    s_eub_vendord_itf.ep_in = 0x83;
    stalls = transfers = pushes = rearms = 0;
    ready = 0;
}
static void out(void) {
    assert(eub_vendord_xfer_cb(0, 3, 0, 2));
}
/* The relay starts a single wireless exchange after dequeuing an OUT. */
static void start_exchange(uint8_t seq) {
    s_host_swd_tx_seq = seq;
    s_host_swd_awaiting_response = true;
}
static void receive(uint8_t seq) {
    uint8_t response[] = {5, 1, 1};
    bridge_host_swd_rx(WLINK_CHANNEL_SWD, 0, seq, response, sizeof(response));
}
static void poll_in(void) {
    stepped = false;
    if (!setjmp(idle)) usb_send_task(NULL);
}

int main(void) {
    const uint8_t a[6] = {2, 0, 0, 0, 0, 1}, b[6] = {2, 0, 0, 0, 0, 2};
    const uint8_t beacon[] = {WLINK_MSG_BEACON, WLINK_ROLE_HOST, 0, 0};
    const uint8_t request[] = {WLINK_MSG_SWD, WLINK_ROLE_HOST, 7, 0, 0, 0xff};
    s_role = WLINK_ROLE_HOST;
    wlink_send(WLINK_CHANNEL_SWD, 0, 7, request + 4, 2);
    check(!sends || memcmp(destination, s_broadcast_mac, 6), "unpaired DAP stays off broadcast");
    s_role = WLINK_ROLE_SLAVE;
    wlink_register_rx(WLINK_CHANNEL_SWD, bridge_slave_swd_rx);
    now = 100000;
    wlink_recv_cb(&(esp_now_recv_info_t){a}, beacon, sizeof(beacon));
    assert(wlink_peer_ready() && !memcmp(s_peer_mac, a, 6));
    check(wlink_link_up(), "fresh beacon at even millisecond reports link up");
    now += 1000;
    assert(wlink_link_up());
    wlink_recv_cb(&(esp_now_recv_info_t){b}, request, sizeof(request));
    check(!occupied, "paired slave ignores another host's DAP request");
    if (!setjmp(idle)) bridge_slave_swd_task(NULL);

    run_slave(0, 2);
    unsigned prev_exec = executions, prev_send = sends;
    run_slave(0, 2);
    check(executions == prev_exec && sends == prev_send + 1, "immediate retry uses cached reply");
    run_slave(1, 0);
    prev_exec = executions;
    run_slave(0, 2);
    check(executions == prev_exec, "delayed retry after newer command does not run twice");
    /* Isolate the next scenario from any rejected or re-executed old request. */
    run_slave(255, 0);
    run_slave(0, 2);
    prev_send = sends;
    run_slave(0, 0);
    check(sends == prev_send || answer == 0, "restarted host gets no stale Connect reply to Info");
    prev_exec = executions;
    for (unsigned i = 1; i <= 256; i++) run_slave((uint8_t)i, 0);
    check(executions == prev_exec + 256, "ordinary in-order sequence wrap");

    eub_vendord_init();
    s_host_probe_started = true;
    mount_usb();
    out();
    start_exchange(3);
    receive(2);
    check(!pushes, "host rejects wrong sequence");
    receive(3);
    poll_in();
    receive(3);
    check(pushes == 1 && transfers == 1 && last_in == 0x83, "one submission for duplicate replies");
    out();
    usb_device_vendor_abort_pending();
    poll_in();
    check(stalls == 1, "isolated timeout stalls IN");

    mount_usb();
    out(); out();
    start_exchange(4);
    receive(4);
    poll_in();
    usb_device_vendor_abort_pending();
    now += EUB_VENDORD_IN_TIMEOUT_US + 1;
    poll_in();
    check(stalls == 1, "A succeeds, B times out, USB sees B failure");

    mount_usb();
    out(); out();
    usb_device_vendor_abort_pending();
    start_exchange(6);
    receive(6);
    poll_in();
    check(!transfers && stalls == 1, "A times out, B reply cannot pass A failure");

    mount_usb();
    out();
    start_exchange(7);
    eub_vendord_reset(0);
    receive(7);
    poll_in();
    check(!transfers, "late answer after USB reset is discarded");
    if (transfers) printf("       transfer submitted to mock endpoint 0x%02x\n", last_in);

    mount_usb();
    eub_vendord_xfer_cb(0, 3, 0, 0);
    check(rearms == 1, "empty OUT does not stop subsequent OUT transfers");
    printf("%u scenarios need attention (simulated dependencies)\n", issues);
    return issues ? 1 : 0;
}
