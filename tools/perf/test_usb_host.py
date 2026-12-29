"""Replay wireless DAP USB callbacks on a PC using a simulated DWC2 and worker."""

from pathlib import Path
import subprocess
import tempfile

USB = Path(__file__).resolve().parents[2] / "components" / "usb_device"

TEST = r"""
#include <assert.h>
#include <setjmp.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#define CONFIG_BRIDGE_ROLE_WIRELESS_HOST 1
typedef int TickType_t, esp_err_t, xfer_result_t, StaticQueue_t;
typedef void *QueueHandle_t;
#include "usb_device.h"
#include "eub_vendord.h"
#define portMAX_DELAY (-1)
#define pdTRUE 1
#define XFER_RESULT_SUCCESS 0
#define TUSB_XFER_BULK 2
#define OUT 3
#define IN 0x83
static int64_t now;
#define esp_timer_get_time() now
static int blocked, reject, arms, submits, calls, stalls;
static bool halted[256], reset_during_exchange, queued;
static uint8_t *dma, *out, *slot;
static size_t job_size, response_len = 2, expected_len;
static const uint8_t *expected_request;
static void (*deferred)(void *);
static void *token;
static jmp_buf wait;
static QueueHandle_t xQueueCreateStatic(int n, size_t size, uint8_t *data, StaticQueue_t *storage) {
    assert(n == 1);
    slot = data;
    job_size = size;
    return storage;
}
static void xQueueOverwrite(QueueHandle_t q, void *job) {
    assert(q);
    memcpy(slot, job, job_size);
    queued = true;
}
static int xQueueReceive(QueueHandle_t q, void *job, int timeout) {
    assert(q);
    if (!queued) {
        if (timeout == portMAX_DELAY || deferred) longjmp(wait, 1);
        return 0;
    }
    memcpy(job, slot, job_size);
    queued = false;
    return pdTRUE;
}
static bool usbd_open_edpt_pair(int p, const uint8_t *d, int count, int type,
                                uint8_t *o, uint8_t *i) {
    assert(p == 0 && count == 2 && type == 2 && d);
    *o = OUT;
    *i = IN;
    return true;
}
#define usbd_edpt_busy(port, ep) (blocked == (ep) || ((ep) == OUT ? out != NULL : dma != NULL))
#define usbd_edpt_stalled(port, ep) halted[(ep)]
static size_t in_size(void) {
#if defined(CONFIG_WLINK_DAP_128) || defined(CONFIG_WLINK_DAP_192)
    if (response_len == 64) return 65;
#ifdef CONFIG_WLINK_DAP_192
    if (response_len == 128) return 129;
#endif
#endif
    return response_len;
}
static bool usbd_edpt_xfer(int p, int ep, uint8_t *buf, size_t n) {
    assert(p == 0 && !halted[ep] && ep != blocked);
    if (reject == ep) return false;
    if (ep == OUT) {
        assert(!dma && !out && n == 64);
        out = buf;
        ++arms;
    } else {
        assert(!out && !dma && ep == IN && n == in_size());
        if (n > response_len) assert(buf[response_len] == 0);
        dma = buf;
        ++submits;
    }
    return true;
}
static void usbd_edpt_stall(int p, int ep) {
    assert(!p && (ep == IN || ep == OUT));
    halted[ep] = true;
    if (ep == OUT) {
        out = NULL;
    } else {
        dma = NULL;
        ++stalls;
    }
}
static void usbd_edpt_clear_stall(int p, int ep) { assert(!p); halted[ep] = false; }
static void usbd_defer_func(void (*fn)(void *), void *arg, bool isr) {
    assert(!isr && !deferred);
    deferred = fn;
    token = arg;
}
static const usb_device_ops_t *usb_device_get_ops(void);
#include "eub_dap_host.inc"

static void reset(void) {
    out = dma = NULL;
    halted[IN] = halted[OUT] = false;
    eub_vendord_reset(0);
}
static void mount(void) {
    reset();
    assert(usb_dap_open(0, (uint8_t[]){0}, 2));
}
static void packet(const uint8_t *data, uint32_t len, int result) {
    assert(out);
    if (len && len <= 64) memcpy(out, data, len);
    out = NULL;
    assert(eub_vendord_xfer_cb(0, OUT, result, len));
}
static void request(uint8_t cmd, uint32_t len, int result) {
    packet((uint8_t[64]){cmd}, len, result);
}
static size_t exchange(const uint8_t *req, size_t n, uint8_t *buf, uint32_t gen) {
    assert(!out && !dma && n && n <= USB_DAP_PACKET_SIZE && usb_device_vendor_current(gen));
    if (expected_len) assert(n == expected_len && !memcmp(req, expected_request, n));
    ++calls;
    if (reset_during_exchange) {
        mount();
        request(3, 1, 0);
        assert(!usb_device_vendor_current(gen) && req[0] == 2);
        reset_during_exchange = false;
    }
    buf[0] = req[0];
    return response_len;
}
static const usb_device_ops_t *usb_device_get_ops(void) {
    static const usb_device_ops_t ops = {.probe_exchange = exchange};
    return &ops;
}
static void worker(void) {
    assert(!deferred);
    if (!setjmp(wait)) usb_send_task(NULL);
}
static void deliver(void) {
    assert(deferred);
    deferred(token);
    deferred = NULL;
}
static void finish(void) {
    assert(dma);
    dma = NULL;
    assert(eub_vendord_xfer_cb(0, IN, 0, in_size()));
    assert(out);
}
static void recover(void) {
    assert(halted[IN] && out && !dma);
    halted[IN] = false;
    usb_dap_halt_changed(IN, false);
}
#if defined(CONFIG_WLINK_DAP_128) || defined(CONFIG_WLINK_DAP_192)
static void recover_partial(void) {
    assert(halted[OUT] && halted[IN] && !dma && !out);
    usbd_edpt_clear_stall(0, IN);
    usb_dap_halt_changed(IN, false);
    assert(!out);
    usbd_edpt_clear_stall(0, OUT);
    usb_dap_halt_changed(OUT, false);
    assert(out);
}
static void complete_request(const uint8_t *data, size_t len, size_t reply_len) {
    int before = calls;
    expected_request = data;
    expected_len = len;
    response_len = reply_len;
    packet(data, len > 64 ? 64 : len, 0);
    for (size_t offset = 64; offset < len; offset += 64) {
        assert(out && calls == before);
        if (offset == 64) { worker(); deliver(); }
        assert(out && calls == before);
        packet(data + offset, len - offset > 64 ? 64 : len - offset, 0);
    }
    assert(!out);
    worker(); deliver();
    assert(calls == before + 1 && dma[0] == data[0]);
    finish();
    expected_len = 0;
}
static size_t make_transfer(uint8_t *req, unsigned writes, unsigned reads) {
    req[0] = 0x05;
    req[1] = 0;
    req[2] = writes + reads;
    size_t used = 3;
    for (unsigned i = 0; i < writes; ++i) {
        req[used++] = 0;
        for (unsigned j = 0; j < 4; ++j) req[used++] = i + j;
    }
    for (unsigned i = 0; i < reads; ++i) req[used++] = 0x02;
    return used;
}
static void test_split(void) {
    uint8_t req[USB_DAP_PACKET_SIZE];
    complete_request(req, make_transfer(req, 12, 0), 63);
    complete_request(req, make_transfer(req, 12, 1), 64);
    complete_request(req, make_transfer(req, 12, 2), 65);
    complete_request(req, make_transfer(req, 24, 4), 127);
    complete_request(req, make_transfer(req, 25, 0), 128);

#ifdef CONFIG_WLINK_DAP_192
    complete_request(req, make_transfer(req, 25, 1), 129);
    complete_request(req, make_transfer(req, 37, 4), 192);
    uint8_t big[189] = {0x06, 0, 46};
    complete_request(big, sizeof(big), 4);
    complete_request((uint8_t[]){0x06, 0, 47, 0, 2}, 5, 192);
    int prior = calls;
    packet(big, 64, 0);
    packet(big + 64, 64, 0);
    packet(big + 128, 60, 0);
    recover_partial();
    packet(big, 64, 0);
    worker(); deliver();
    now += DAP_OUT_TIMEOUT_US - 1;
    packet(big + 64, 64, 0);
    now++;
    usb_dap_complete(token);
    recover_partial();
    assert(calls == prior);
#endif
    uint8_t block[69] = {0x06, 0, 16};
    for (unsigned i = 5; i < sizeof(block); ++i) block[i] = i;
    complete_request(block, sizeof(block), 4);
    complete_request((uint8_t[]){0x06, 0, 15, 0, 0x02}, 5, 64);
    complete_request((uint8_t[]){0x06, 0, 31, 0, 0x02}, 5, 128);

    /* The eighth sequence's control byte is the first byte of packet two. */
    uint8_t sequence[65] = {0x1d, 8};
    sequence[56] = 48;
    sequence[63] = 0x88;
    complete_request(sequence, 64, 3);
    sequence[56] = 56;
    sequence[64] = 0x88;
    complete_request(sequence, 65, 3);

    int before = calls;
    reject = OUT;
    packet(block, 64, 0);
    assert(!out && calls == before);
    reject = 0;
    worker(); deliver();
    assert(out && calls == before);
    now += DAP_OUT_TIMEOUT_US;
    usb_dap_complete(token);
    assert(!eub_vendord_xfer_cb(0, OUT, 0, 5));
    recover_partial();

    packet(block, 64, 0);
    packet(block + 64, 4, 0);
    recover_partial();
    packet(block, 64, 0);
    packet(block + 64, 0, 0);
    recover_partial();
    packet(block, 64, 0);
    packet(block + 64, 5, 1);
    recover_partial();
    packet(block, 64, 0);
    now += DAP_OUT_TIMEOUT_US;
    packet(block + 64, 5, 0);
    recover_partial();

    packet(block, 64, 0);
    usb_dap_halt_changed(IN, false);
    recover_partial();
    packet(block, 64, 0);
    worker();
    mount();
    deliver();
    assert(out && !dma && !halted[IN] && !halted[OUT] && calls == before);
    complete_request(block, sizeof(block), 4);
}
#endif
int main(void) {
    eub_vendord_init();
    blocked = OUT;
    mount();
    worker(); deliver();
    assert(!out && !arms);
    blocked = 0;
    usb_dap_complete(token);
    assert(arms == 1);
    request(1, 0, 0);
    request(1, 65, 0);
    request(1, 2, 1);
    assert(arms == 4 && !calls && !queued);
    reject = OUT;
    request(1, 0, 0);
    reject = 0;
    worker(); deliver();
    assert(out);

    request(2, 64, 0);
    assert(!out && !eub_vendord_xfer_cb(0, OUT, 0, 1));
    worker(); deliver();
    usb_dap_complete(token);
    assert(!out && submits == 1 && dma[0] == 2);
    finish();
    response_len = 0;
    request(3, 1, 0);
    worker(); deliver();
    assert(stalls == 1);
    request(4, 2, 0);
    assert(!queued && calls == 2 && submits == 1);
    recover();
    response_len = USB_DAP_PACKET_SIZE + 1;
    request(5, 1, 0);
    worker(); deliver(); recover();

    response_len = 64;
    request(2, 1, 0);
    worker();
    void *old = token;
    mount();
    request(3, 1, 0);
    deliver();
    assert(!dma && !out && !usb_device_vendor_current((uintptr_t)old));
    worker(); deliver();
    usb_dap_complete(old);
    assert(dma[0] == 3);
    finish();
    request(2, 1, 0);
    reset_during_exchange = true;
    worker(); deliver();
    assert(dma[0] == 3);
    finish();

    request(2, 1, 0);
    reset();
    int before = calls;
    worker();
    assert(calls == before && !out && !dma && !deferred);
    mount();
    request(2, 1, 0);
    worker(); deliver();
    now += 2000001;
    usb_dap_complete(token);
    recover();
    reject = IN;
    request(3, 1, 0);
    worker(); deliver(); recover();
    reject = 0;
    request(4, 1, 0);
    worker(); deliver();
    dma = NULL;
    assert(eub_vendord_xfer_cb(0, IN, 1, 0));
    recover();
    request(5, 1, 0);
    worker(); deliver();
    usb_dap_halt_changed(IN, false);
    assert(out && !dma);
    request(6, 1, 0);
    worker();
    usb_dap_halt_changed(IN, false);
    deliver();
    assert(out && !dma);
    out = NULL;
    halted[OUT] = true;
    usb_dap_halt_changed(OUT, true);
    worker(); deliver();
    assert(!out);
    halted[OUT] = false;
    usb_dap_halt_changed(OUT, false);
    assert(out);
    request(7, 1, 0);
    worker(); deliver(); finish();
    request(8, 1, 0);
    worker(); deliver();
    mount();
    usb_dap_complete(token);
    assert(!dma && out && !halted[IN]);
    request(9, 1, 0);
    worker(); deliver(); finish();
#if defined(CONFIG_WLINK_DAP_128) || defined(CONFIG_WLINK_DAP_192)
    test_split();
#endif
}
"""


def test_usb_host():
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        (folder / "freertos").mkdir()
        for header in ("freertos/queue.h", "freertos/FreeRTOS.h", "esp_err.h", "sdkconfig.h"):
            (folder / header).touch()
        source = folder / "test.c"
        source.write_text(TEST)
        binary = folder / "test"
        for defines in ([], ["-DCONFIG_WLINK_DAP_128=1"],
                        ["-DCONFIG_WLINK_DAP_192=1"]):
            subprocess.run(["cc", "-std=c11", "-Wall", "-Werror", "-no-pie", "-g",
                            "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                            *defines, "-I", tmp, "-I.", "-Iinclude",
                            str(source), "-o", str(binary)], cwd=USB, check=True)
            subprocess.run([str(binary)], timeout=3, check=True)


if __name__ == "__main__":
    test_usb_host()
    print("PASS wireless USB DAP ordering, transfer lifetime, reset and STALL recovery")
