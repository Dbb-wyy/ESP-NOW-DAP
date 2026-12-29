"""Replay production UART scheduling, radio contention and RX dispatch without boards."""
from pathlib import Path
import subprocess
import tempfile

LINK = Path(__file__).resolve().parents[2] / "components/wireless_link"
MOCK = r"""
#include <assert.h>
#include <pthread.h>
#include <semaphore.h>
#include <stdio.h>
#include <stdatomic.h>
#define CONFIG_BRIDGE_ROLE_WIRELESS_HOST 1
#include "wireless_link.h"
#include "uart_window.h"
typedef unsigned TickType_t, TaskHandle_t;
typedef int *SemaphoreHandle_t;
typedef struct { unsigned size, count; unsigned char bytes[4][512]; } queue_t, *QueueHandle_t;
#define pdTRUE 1
#define portMAX_DELAY UINT32_MAX
#define pdMS_TO_TICKS(n) ((n)/10)
#define ESP_OK 0
#define ESP_ERR_INVALID_STATE -1
#define ESP_ERR_INVALID_ARG -2
#define ESP_ERR_TIMEOUT -3
#define ESP_ERR_NO_MEM -4
#define ESP_IDF_VERSION 1
#define ESP_IDF_VERSION_VAL(x,y,z) 1
#define CONFIG_WLINK_PEER_TIMEOUT_MS 3000
#define LINK_GROUP 123
#define ESP_NOW_SEND_SUCCESS 0
#define ESP_LOGI(...) ((void)0)
typedef int esp_now_send_status_t;
typedef struct { uint8_t *des_addr; } esp_now_send_info_t;
static unsigned clock_ms, signals;
static sem_t blocked, resume;
static bool finished;
static TickType_t wait_ticks;
static int64_t esp_timer_get_time(void) { return clock_ms * 1000LL; }
static void xTaskNotifyGive(TaskHandle_t t) { assert(t); signals++; }
static void ulTaskNotifyTake(int clear, TickType_t wait) {
    assert(clear);
    if (signals) { signals = 0; return; }
    wait_ticks = wait;
    assert(!sem_post(&blocked));
    assert(!sem_wait(&resume));
    if (finished) pthread_exit(NULL);
    signals = 0;
}
static int xSemaphoreTake(int *sem, TickType_t wait) {
    if (!*sem) { assert(!wait); return 0; }
    *sem = 0;
    return 1;
}
static void xSemaphoreGive(int *sem) { assert(!*sem); *sem = 1; }
static int xQueueSend(queue_t *q, const void *data, TickType_t wait) {
    assert(!wait && q->size <= 512);
    if (q->count == 4) return 0;
    memcpy(q->bytes[q->count++], data, q->size);
    return 1;
}
static int xQueuePeek(queue_t *q, void *data, TickType_t wait) {
    assert(!wait);
    if (!q->count) return 0;
    memcpy(data, q->bytes[0], q->size);
    return 1;
}
static int xQueueReceive(queue_t *q, void *data, TickType_t wait) {
    if (!xQueuePeek(q, data, wait)) return 0;
    --q->count;
    if (q->count) memmove(q->bytes, q->bytes+1, q->count * 512);
    return 1;
}
#define uxQueueMessagesWaiting(q) ((q)->count)
#define xQueueOverwrite(q,t) do { (q)->count = 0; assert(xQueueSend(q,t,0)); } while(0)
static wl_header_t sent[32];
static unsigned submits;
static int esp_now_send(const uint8_t *mac, const uint8_t *buf, size_t n) {
    assert(submits < 32 && wl_decode(&sent[submits], buf, n, WL_SLAVE));
    submits++;
    return 0;
}
#define discover(...) assert(0)
#define BRIDGE_ROLE_HOST_ID 1
#define BRIDGE_ROLE_SLAVE_ID 2
typedef int esp_timer_handle_t;
static int timer_error;
static bool pin_boot, pin_reset;
static unsigned pin_writes;
static void target_uart_set_boot_reset_pins(bool boot, bool reset) {
    pin_boot = boot; pin_reset = reset; pin_writes++;
}
#define esp_timer_start_once(timer, us) (timer_error)
#define esp_timer_stop(timer) ((void)0)
#define bridge_probe_handle_esp32_tdi_bootstrapping(...) ((void)0)
#define target_uart_set_baudrate(baud) ESP_OK
#define ESP_LOGE(...) ((void)0)
#define BRIDGE_ROLE_ID 1
#define status_led_notify_swd_session(...) ((void)0)
#define status_led_notify_serial_session(...) ((void)0)
"""
TEST = r"""
static void check_timer(void) {
    int mutex = 1;
    line_lock = &mutex;
    assert(!bridge_apply_line_state(false, true) && pin_boot && !pin_reset);
    assert(!bridge_apply_line_state(true, true));
    clock_ms += 10;
    assert(!bridge_apply_line_state(true, false));
    bridge_state_change_timer_cb(NULL); // old callback already dequeued
    assert(!pin_boot && pin_reset && pin_writes == 2);
    assert(!bridge_apply_line_state(true, true));
    clock_ms += 5;
    assert(!bridge_apply_line_state(true, true)); // arm a later deadline
    clock_ms += 5;
    bridge_state_change_timer_cb(NULL);
    assert(pin_writes == 2);
    clock_ms += 5;
    bridge_state_change_timer_cb(NULL);
    assert(pin_boot && pin_reset && pin_writes == 3);
    timer_error = ESP_ERR_INVALID_STATE;
    assert(bridge_apply_line_state(true, true) == timer_error);
    assert(pin_boot && pin_reset && pin_writes == 4 && mutex);
}
static unsigned released, controls;
static void release_lines(void) { released++; }
static void receive_line(wlink_channel_t c, uint8_t sub, wlink_ticket_t ticket,
                         const uint8_t *data, size_t len) {
    assert(c == WLINK_CHANNEL_SERIAL_CMD && ticket.generation == generation);
    controls++;
}
static void check_recovery(void) {
    int mutex = 1;
    cdc_lock = &mutex;
    queue_t queue = {sizeof(uart_slot_t)};
    serial_tx = &queue;
    generation = 7;
    ready_generation = 0;
    assert(bridge_serial_set_baudrate(230400) == ESP_OK && !queue.count);
    ready_generation = 7;
    bridge_peer_confirmed(7, 0, 0, false);
    uart_slot_t item;
    uint32_t baud;
    assert(xQueueReceive(&queue, &item, 0) && item.sub == BRIDGE_SERCMD_LINE_CODING);
    memcpy(&baud, item.data, 4);
    assert(baud == 230400);
    bridge_peer_confirmed(7, 0, 0, false);
    assert(!queue.count);
    bridge_peer_confirmed(7, 0, 1, false);
    assert(xQueueReceive(&queue, &item, 0) && item.sub == BRIDGE_SERCMD_LINE_CODING);
    ready_generation = generation = 8;
    bridge_peer_confirmed(8, 0, 1, false);
    assert(xQueueReceive(&queue, &item, 0) && item.generation == 8 && item.sub == 0);
    assert(!bridge_serial_set_line_state(false, true)); // assert reset
    assert(xQueueReceive(&queue, &item, 0) && item.sub == 1 && item.data[1]);
    bridge_peer_confirmed(8, 1, 1, false); // never repeat assertion
    assert(xQueueReceive(&queue, &item, 0) && item.sub == 2 && !queue.count);
    queue.count = 4;
    assert(bridge_serial_set_line_state(false, false) == ESP_ERR_NO_MEM);
    queue.count = 0;
    bridge_peer_confirmed(8, 1, 1, false);
    assert(xQueueReceive(&queue, &item, 0) && item.sub == 1 && !item.data[0] && !item.data[1]);
    assert(xQueueReceive(&queue, &item, 0) && item.sub == 2);
    bridge_peer_confirmed(8, 2, 1, false);
    assert(xQueueReceive(&queue, &item, 0) && item.sub == 1 && !item.data[0] && !item.data[1]);
    assert(xQueueReceive(&queue, &item, 0) && item.sub == 2 && !queue.count);
    bridge_peer_confirmed(8, 2, 1, true);
    assert(xQueueReceive(&queue, &item, 0) && item.sub == 2 && !queue.count);
    bridge_usb_closed();
    bridge_peer_confirmed(8, 3, 2, false);
    assert(xQueueReceive(&queue, &item, 0) && item.sub == 2 && !queue.count && mutex);
    wlink_set_uart_reset_handler(release_lines);
    handlers[WLINK_CHANNEL_SERIAL_CMD] = receive_line;
    serial_frame_t msg = {.type=WL_CONTROL,.ticket={8,1},.size=2};
    uart_deliver(&msg);
    assert(!released && controls == 1);
    generation = 9;
    uart_deliver(&msg); // stale frame wakes the worker even when the queue was full
    uart_deliver(&(serial_frame_t){0});
    assert(released == 1 && controls == 1);
    msg.ticket.generation = 9;
    uart_deliver(&msg);
    assert(released == 1 && controls == 2);
    generation = 10;
    uart_deliver(&(serial_frame_t){0});
    assert(released == 2 && controls == 2);
}
static void *run(void *arg) {
    assert(!sem_wait(&resume));
    serial_sender(NULL);
    return NULL;
}
static void pump(void) {
    assert(!sem_post(&resume));
    assert(!sem_wait(&blocked));
}
static void rx(unsigned type, unsigned id) {
    rx_frame_t f = {.size = WL_HEADER + (type == WL_SERIAL)};
    memcpy(f.src, peer, 6);
    memcpy(f.dst, own, 6);
    wl_header_t h = {type, WL_SLAVE, 0, f.size - WL_HEADER, session.remote, session.local, id};
    wl_encode(f.bytes, &h);
    dispatch(&f);
}
int main(void) {
    pthread_t worker;
    assert(!sem_init(&blocked, 0, 0) && !sem_init(&resume, 0, 0));
    assert(!pthread_create(&worker, NULL, run, NULL));
    int lock = 0, idle = 0;
    queue_t tx = {sizeof(uart_slot_t)}, in = {sizeof(wlink_ticket_t)};
    queue_t out = {sizeof(wlink_ticket_t)}, sink = {sizeof(serial_frame_t)};
    tx_lock = &lock; tx_idle = &idle; serial_task = 1;
    serial_tx = &tx; serial_ack_rx = &in; serial_ack_tx = &out; uart_queue = &sink;
    role = WL_HOST; generation = 1; learned = true; peer[0] = 2; own[0] = 4;
    session = (wl_session_t){.local=10,.remote=20,.confirmed=true};
    uint8_t bytes[WL_PAYLOAD] = {1};
    assert(!wlink_send_serial(WLINK_CHANNEL_SERIAL, 0, bytes, 32));
    pump();
    assert(need_lock && !submits && wait_ticks == 1);
    xSemaphoreGive(tx_lock); wake_serial(&need_lock);
    assert(signals); pump();
    assert(need_idle && !submits && wait_ticks == 1);
    on_sent(NULL, 0);
    assert(signals && !clock_ms); pump();
    assert(submits == 1 && sent[0].id == 1 && wait_ticks == 4);
    assert(!wlink_send_serial(WLINK_CHANNEL_SERIAL, 0, bytes, 32));
    rx(WL_SERIAL, 2); /* gap */
    rx(WL_SERIAL, 1); rx(WL_SERIAL, 1); rx(WL_SERIAL, 2);
    assert(serial_duplicate == 1 && serial_gap == 1 && sink.count == 2);
    pump(); assert(need_idle);
    on_sent(NULL, 0);
    /* A waiting DAP transaction gets the slot before link_tx runs. */
    assert(!wlink_send_dap((wlink_ticket_t){1, 42}, bytes, 1, NULL));
    pump(); assert(submits == 2 && sent[1].type == WL_DAP && need_idle);
    on_sent(NULL, 0); pump();
    assert(sent[2].type == WL_SERIAL_ACK && sent[2].id == 2);
    on_sent(NULL, 0); pump();
    assert(sent[3].type == WL_SERIAL && sent[3].id == 2);
    on_sent(NULL, 0); rx(WL_SERIAL_ACK, 2); pump();
    assert(wait_ticks == portMAX_DELAY && !serial_retry);
    rx(WL_SERIAL, 3); rx(WL_SERIAL, 4); rx(WL_SERIAL, 5);
    assert(serial_last == 4 && serial_rx_busy == 1);
    serial_frame_t discarded;
    assert(xQueueReceive(&sink, &discarded, 0));
    rx(WL_SERIAL, 5); pump();
    assert(sent[4].type == WL_SERIAL_ACK && sent[4].id == 5);
    on_sent(NULL, 0);
    assert(!wlink_send_serial(WLINK_CHANNEL_SERIAL, 0, bytes, 32));
    pump(); on_sent(NULL, 0);
    clock_ms = 30; pump(); on_sent(NULL, 0);
    assert(serial_retry == 1 && sent[5].id == sent[6].id);
    clock_ms = 301;
    assert(!wlink_send_serial(WLINK_CHANNEL_SERIAL, 0, bytes, 32));
    pump(); on_sent(NULL, 0);
    assert(serial_timeout == 1 && serial_unknown_bytes == 32 && sent[7].sub == WL_RESUME);
    generation++; session.remote++;
    pump(); assert(serial_stale == 1 && wait_ticks == portMAX_DELAY);
    for (unsigned i = 0; i < 4; i++) assert(!wlink_send_serial(WLINK_CHANNEL_SERIAL, 0, bytes, 8));
    assert(wlink_send_serial(WLINK_CHANNEL_SERIAL, 0, bytes, 16) == ESP_ERR_NO_MEM);
    pump();
    assert(serial_full == 1 && serial_lost_bytes == 16 && serial_merged == 3);
    assert(submits == 9 && sent[8].id == 1 && sent[8].size == 32);
    finished = true;
    assert(!sem_post(&resume) && !pthread_join(worker, NULL));
    /* Same cumulative counters used for diagnostics; polling never resets them. */
    assert(!wlink_link_weak());
    mac_fail += 2;
    clock_ms += 1000;
    assert(!wlink_link_weak());
    retransmits += 3;
    clock_ms += 1000;
    assert(wlink_link_weak());
    clock_ms += 3999;
    assert(wlink_link_weak());
    clock_ms++;
    assert(!wlink_link_weak());
    serial_timeout++;
    clock_ms += 1000;
    assert(wlink_link_weak());
    generation++;
    assert(!wlink_link_weak());
    wlink_diag_t first, second;
    wlink_report_transaction(true, 3, 4020);
    wlink_report_transaction(false, 1, 9130);
    feedback = -1;
    wlink_read_diag(&first);
    assert(atomic_exchange(&slowest, 0) == 9130); // Simulate console sampling.
    wlink_read_diag(&second);
    assert(!memcmp(&first, &second, sizeof first) && feedback == -1);
    assert(first.dap_ok == 1 && first.dap_fail == 1 && first.dap_retries == 5);
    assert(first.dap_peak_us == 9130 && first.dap_total_us == 13150);
    assert(first.dap_wait_samples == 1 && first.uart_full == 1);
    assert(first.generation == generation && first.mac_fail == mac_fail);
    check_recovery();
    check_timer();
    puts("PASS UART scheduler: lock/idle wake, DAP, ACK priority, RX full, retry, timeout, reboot");
}
"""


def main():
    # Include the exact production functions. Leave PHY setup, discovery and IDF startup out.
    src = (LINK / "wireless_link.c").read_text()
    parts = [("static const char *TAG", "static unsigned initial_rate"),
             ("#if ESP_IDF_VERSION", "static void on_receive"),
             ("static void uart_deliver(", "static void uart_worker("),
             ("static void dispatch(", "static void report(void)")]
    body = "\n".join(src[src.index(a):src.index(b)] for a, b in parts)
    bridge = (LINK.parent / "bridge" / "bridge.c").read_text()
    private = (LINK.parent / "bridge" / "bridge_priv.h").read_text()
    body += bridge[bridge.index("static esp_timer_handle_t s_state_change_timer;"):bridge.index("static esp_err_t bridge_init_state_change_timer(")]
    body += bridge[bridge.index("static void bridge_line_state_map("):bridge.index("void bridge_on_uart_data(")]
    body += "\n".join(line for line in private.splitlines() if line.startswith("#define BRIDGE_SERCMD_"))
    body += "\n" + bridge[bridge.index("static SemaphoreHandle_t cdc_lock;"):bridge.index("#endif", bridge.index("static SemaphoreHandle_t cdc_lock;"))]
    body += bridge[bridge.index("static void bridge_peer_confirmed("):bridge.index("#endif /* BRIDGE_WIRELESS */")]
    body += bridge[bridge.index("esp_err_t bridge_serial_set_baudrate("):bridge.index("/*\n * The USB device side")]
    with tempfile.TemporaryDirectory() as tmp:
        test = Path(tmp) / "uart.c"
        test.write_text(MOCK + body + TEST)
        (Path(tmp) / "esp_err.h").write_text("typedef int esp_err_t;\n")
        exe = Path(tmp) / "uart"
        subprocess.run(["cc", "-std=c11", "-pthread", "-fsanitize=address,undefined", "-no-pie",
                        "-fno-sanitize-recover=all", "-I", tmp, "-I", LINK, "-I", LINK / "include",
                        test, "-o", exe], check=True)
        subprocess.run([exe], timeout=5, check=True)


if __name__ == "__main__":
    main()
