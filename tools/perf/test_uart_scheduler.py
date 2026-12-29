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
"""
TEST = r"""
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
    puts("PASS UART scheduler: lock/idle wake, DAP, ACK priority, RX full, retry, timeout, reboot");
}
"""


def main():
    # Include the exact production functions. Leave PHY setup, discovery and IDF startup out.
    src = (LINK / "wireless_link.c").read_text()
    parts = [("static const char *TAG", "static unsigned initial_rate"),
             ("#if ESP_IDF_VERSION", "static void on_receive"),
             ("static void dispatch(", "static void report(void)")]
    body = "\n".join(src[src.index(a):src.index(b)] for a, b in parts)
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
