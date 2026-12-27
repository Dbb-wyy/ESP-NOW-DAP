/*
 * SPDX-FileCopyrightText: 2026 Dbb
 * SPDX-License-Identifier: Apache-2.0
 *
 * Wireless host implementation of the EUB vendor driver. Only the TinyUSB
 * task touches endpoints or changes the state below. The worker takes an
 * immutable copy of OUT and posts completion back through the USB event queue.
 */

#include <stdatomic.h>
#include "freertos/queue.h"

typedef struct {
    uint32_t generation;
    uint8_t len;  /* zero schedules a deferred OUT rearm */
    uint8_t request[EUB_VENDORD_EPSIZE];
} dap_job_t;

static StaticQueue_t s_job_queue;
static uint8_t s_job_storage[sizeof(dap_job_t)];
static QueueHandle_t s_jobs;
static _Atomic uint32_t s_pending;
static uint32_t s_next_generation;

static enum { DAP_CLOSED, DAP_RETRY_OUT, DAP_ARMED, DAP_EXCHANGE, DAP_IN } s_phase;
static uint8_t s_port, s_ep_out, s_ep_in;
static _Alignas(4) uint8_t s_out[EUB_VENDORD_EPSIZE];
static _Alignas(4) uint8_t s_in[EUB_VENDORD_EPSIZE];
static size_t s_in_len;
static int64_t s_in_deadline;
#define DAP_IN_TIMEOUT_US 2000000LL

bool usb_device_vendor_current(uint32_t generation)
{
    return generation != 0 && generation == atomic_load(&s_pending);
}

static void eub_vendord_init(void)
{
    s_jobs = xQueueCreateStatic(1, sizeof(dap_job_t), s_job_storage, &s_job_queue);
}

static void eub_vendord_reset(uint8_t rhport)
{
    (void)rhport;
    atomic_store(&s_pending, 0);
    s_phase = DAP_CLOSED;
    s_ep_out = s_ep_in = 0;
    /* The stack cancelled DMA. Don't touch the worker's buffer or rewind IDs. */
}

static void usb_dap_dispatch(uint8_t len)
{
    if (++s_next_generation == 0) {
        ++s_next_generation;
    }
    dap_job_t job = { .generation = s_next_generation, .len = len };
    memcpy(job.request, s_out, len);
    s_phase = len ? DAP_EXCHANGE : DAP_RETRY_OUT;
    atomic_store(&s_pending, job.generation);
    /* OUT is not armed again while pending. Only cancelled work can be replaced. */
    xQueueOverwrite(s_jobs, &job);
}

static void usb_dap_arm(void)
{
    if (!usbd_edpt_stalled(s_port, s_ep_out) && !usbd_edpt_busy(s_port, s_ep_out) &&
        usbd_edpt_xfer(s_port, s_ep_out, s_out, sizeof(s_out))) {
        s_phase = DAP_ARMED;
        atomic_store(&s_pending, 0);
    } else if (s_phase != DAP_RETRY_OUT) {
        usb_dap_dispatch(0);
    }
}

static bool usb_dap_open(uint8_t port, const uint8_t *desc, uint8_t count)
{
    eub_vendord_reset(port);
    if (count != 2 || !usbd_open_edpt_pair(port, desc, count, TUSB_XFER_BULK, &s_ep_out, &s_ep_in) ||
        !s_ep_out || !s_ep_in) {
        return false;
    }
    s_port = port;
    usb_dap_arm();
    return true;
}

static void usb_dap_fail(void)
{
    /* Let the host acknowledge the error with CLEAR_FEATURE(HALT). Clearing
       it ourselves on a queued OUT could silently deliver B in place of A. */
    usbd_edpt_stall(s_port, s_ep_in);
    usb_dap_arm();
}

/* TinyUSB forwards SET/CLEAR_FEATURE after applying the endpoint change.
   A host that clears IN to abandon a read must not get that read on reconnect. */
static void usb_dap_halt_changed(uint8_t ep, bool halted)
{
    if (s_phase == DAP_CLOSED) {
        return;
    }
    if (ep == s_ep_in && (s_phase == DAP_EXCHANGE || s_phase == DAP_IN)) {
        atomic_store(&s_pending, 0);
        if (!halted && s_phase == DAP_IN) {
            /* A bare CLEAR resets toggles, but does not flush an active DWC2 IN. */
            usbd_edpt_stall(s_port, s_ep_in);
            usbd_edpt_clear_stall(s_port, s_ep_in);
        }
        usb_dap_arm();
    } else if (ep == s_ep_out && halted && s_phase == DAP_ARMED) {
        usb_dap_dispatch(0);
    } else if (ep == s_ep_out && !halted && s_phase == DAP_RETRY_OUT) {
        usb_dap_arm();
    }
}

static bool eub_vendord_xfer_cb(uint8_t port, uint8_t ep, xfer_result_t result, uint32_t bytes)
{
    if (port != s_port || s_phase == DAP_CLOSED) {
        return false;
    }
    if (ep == s_ep_out && s_phase == DAP_ARMED) {
        if (result != XFER_RESULT_SUCCESS || bytes == 0 || bytes > sizeof(s_out) ||
            usbd_edpt_stalled(port, s_ep_in)) {
            usb_dap_arm();
        } else {
            usb_dap_dispatch(bytes);
        }
        return true;
    }
    if (ep == s_ep_in && s_phase == DAP_IN) {
        if (result != XFER_RESULT_SUCCESS || bytes != s_in_len) {
            usb_dap_fail();
        } else {
            usb_dap_arm();
        }
        return true;
    }
    return false;
}

/* Runs in the TinyUSB task, serialized with reset, open and transfer callbacks. */
static void usb_dap_complete(void *arg)
{
    if (!usb_device_vendor_current((uint32_t)(uintptr_t)arg)) {
        return;
    }
    if (s_phase == DAP_RETRY_OUT) {
        usb_dap_arm();
    } else if (s_phase == DAP_EXCHANGE) {
        if (s_in_len == 0 || s_in_len > sizeof(s_in) || usbd_edpt_busy(s_port, s_ep_in) ||
            !usbd_edpt_xfer(s_port, s_ep_in, s_in, s_in_len)) {
            usb_dap_fail();
            return;
        }
        /* No next job can reuse s_in until completion, stall or bus reset. */
        s_phase = DAP_IN;
        s_in_deadline = esp_timer_get_time() + DAP_IN_TIMEOUT_US;
    } else if (s_phase == DAP_IN && esp_timer_get_time() >= s_in_deadline) {
        /* Debugger may have closed without reading its response. */
        usb_dap_fail();
    }
}

static void usb_send_task(void *arg)
{
    (void)arg;
    dap_job_t job = {0};
    for (;;) {
        /* Retry dropped deferred events and busy OUT without spinning inside TinyUSB. */
        TickType_t wait = usb_device_vendor_current(job.generation) ? 1 : portMAX_DELAY;
        if (xQueueReceive(s_jobs, &job, wait) == pdTRUE) {
            if (!job.len || !usb_device_vendor_current(job.generation)) {
                continue;
            }
            const usb_device_ops_t *ops = usb_device_get_ops();
            s_in_len = ops && ops->probe_exchange
                       ? ops->probe_exchange(job.request, job.len, s_in, job.generation)
                       : 0;
        }
        if (usb_device_vendor_current(job.generation)) {
            usbd_defer_func(usb_dap_complete, (void *)(uintptr_t)job.generation, false);
        }
    }
}
