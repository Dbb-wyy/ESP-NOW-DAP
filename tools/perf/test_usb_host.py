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
static size_t job_size, response_len = 2;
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
#define usbd_edpt_busy(port, ep) (blocked == (ep))
#define usbd_edpt_stalled(port, ep) halted[(ep)]
static bool usbd_edpt_xfer(int p, int ep, uint8_t *buf, size_t n) {
    assert(p == 0 && !halted[ep] && ep != blocked);
    if (reject == ep) return false;
    if (ep == OUT) {
        assert(!dma && !out && n == 64);
        out = buf;
        ++arms;
    } else {
        assert(!out && !dma && ep == IN && n == response_len);
        dma = buf;
        ++submits;
    }
    return true;
}
static void usbd_edpt_stall(int p, int ep) {
    assert(!p && ep == IN);
    halted[ep] = true;
    dma = NULL;
    ++stalls;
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
static void request(uint8_t cmd, uint32_t len, int result) {
    assert(out);
    *out = cmd;
    out = NULL;
    assert(eub_vendord_xfer_cb(0, OUT, result, len));
}
static size_t exchange(const uint8_t *req, size_t n, uint8_t *buf, uint32_t gen) {
    assert(!out && !dma && n && n <= 64 && usb_device_vendor_current(gen));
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
    assert(eub_vendord_xfer_cb(0, IN, 0, response_len));
    assert(out);
}
static void recover(void) {
    assert(halted[IN] && out && !dma);
    halted[IN] = false;
    usb_dap_halt_changed(IN, false);
}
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
    response_len = 65;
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
        subprocess.run(["cc", "-std=c11", "-Wall", "-Werror", "-no-pie", "-g",
                        "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                        "-I", tmp, "-I.", "-Iinclude", str(source), "-o", str(binary)],
                       cwd=USB, check=True)
        subprocess.run([str(binary)], timeout=3, check=True)


if __name__ == "__main__":
    test_usb_host()
    print("PASS wireless USB DAP ordering, transfer lifetime, reset and STALL recovery")
