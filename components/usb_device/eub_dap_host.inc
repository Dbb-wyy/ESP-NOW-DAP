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

#if defined(CONFIG_WLINK_DAP_192)
#define USB_DAP_PACKET_SIZE 192
#elif defined(CONFIG_WLINK_DAP_128)
#define USB_DAP_PACKET_SIZE 128
#else
#define USB_DAP_PACKET_SIZE EUB_VENDORD_EPSIZE
#endif

#if USB_DAP_PACKET_SIZE > EUB_VENDORD_EPSIZE
#define DAP_OUT_TIMEOUT_US 250000LL
enum {
    DAP_TRANSFER = 0x05,
    DAP_TRANSFER_BLOCK = 0x06,
    DAP_SWD_SEQUENCE = 0x1d,
    DAP_RNW = 0x02,
    DAP_MATCH_VALUE = 0x10,
    DAP_MATCH_MASK = 0x20,
    DAP_TRANSFER_RESERVED = 0xc0,  /* bit 7 is timestamp, unsupported here */
    DAP_SEQUENCE_CLOCKS = 0x3f,
    DAP_SEQUENCE_DIN = 0x80,
};
#endif

typedef struct {
    uint32_t generation;
    uint16_t len;  /* zero schedules a deferred OUT check */
    uint8_t request[USB_DAP_PACKET_SIZE];
} dap_job_t;

static StaticQueue_t s_job_queue;
static uint8_t s_job_storage[sizeof(dap_job_t)];
static QueueHandle_t s_jobs;
static _Atomic uint32_t s_pending;
static uint32_t s_next_generation;

typedef enum { DAP_CLOSED, DAP_RETRY_OUT, DAP_ARMED, DAP_PARTIAL, DAP_EXCHANGE, DAP_IN } dap_phase_t;
static dap_phase_t s_phase;
static uint8_t s_port, s_ep_out, s_ep_in;
static _Alignas(4) uint8_t s_out[USB_DAP_PACKET_SIZE];
static _Alignas(4) uint8_t s_in[USB_DAP_PACKET_SIZE];
static size_t s_in_len, s_out_received;
static int64_t s_in_deadline;
#define DAP_IN_TIMEOUT_US 2000000LL
#if USB_DAP_PACKET_SIZE > EUB_VENDORD_EPSIZE
static int64_t s_out_deadline;
#endif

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

static void usb_dap_dispatch(dap_phase_t phase, uint16_t len)
{
    if (++s_next_generation == 0) {
        ++s_next_generation;
    }
    dap_job_t job = { .generation = s_next_generation, .len = len };
    memcpy(job.request, s_out, len);
    s_phase = phase;
    atomic_store(&s_pending, job.generation);
    /* OUT is not armed again while pending. Only cancelled work can be replaced. */
    xQueueOverwrite(s_jobs, &job);
}

static void usb_dap_arm(void)
{
    bool partial = s_phase == DAP_PARTIAL;
    uint8_t *buffer = s_out + (partial ? s_out_received : 0);
    if (!usbd_edpt_stalled(s_port, s_ep_out) && !usbd_edpt_busy(s_port, s_ep_out) &&
        usbd_edpt_xfer(s_port, s_ep_out, buffer, EUB_VENDORD_EPSIZE)) {
        if (!partial) {
            s_phase = DAP_ARMED;
            atomic_store(&s_pending, 0);
        }
    } else if (!partial && s_phase != DAP_RETRY_OUT) {
        usb_dap_dispatch(DAP_RETRY_OUT, 0);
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

#if USB_DAP_PACKET_SIZE > EUB_VENDORD_EPSIZE
/* The wireless SWD guard accepts three command types that can cross the USB
 * packet boundary. Return the complete request size when known, a minimum
 * size beyond len if more bytes are needed, or zero for an invalid shape. */
static size_t usb_dap_request_bound(size_t len)
{
    if (s_out[0] == DAP_TRANSFER_BLOCK) {
        size_t count = s_out[2] + 256U * s_out[3];
        bool read = s_out[4] & DAP_RNW;
        size_t max_count = (USB_DAP_PACKET_SIZE - (read ? 4 : 5)) / 4;
        if (!count || count > max_count || (s_out[4] & 0xf0U)) {
            return 0;
        }
        return read ? 5 : 5 + 4 * count;
    }

    bool transfer = s_out[0] == DAP_TRANSFER;
    if (!transfer && s_out[0] != DAP_SWD_SEQUENCE) {
        return 1;
    }
    size_t in = transfer ? 3 : 2;
    size_t out = in;
    unsigned count = s_out[in - 1];
    if (!count) {
        return 0;
    }
    for (; count; --count) {
        if (in + count > sizeof(s_out) || out > sizeof(s_in)) {
            return 0;
        }
        if (in >= len) {
            return in + count;
        }
        uint8_t flags = s_out[in++];
        if (transfer) {
            bool read = flags & DAP_RNW;
            if ((flags & DAP_TRANSFER_RESERVED) ||
                (flags & (read ? DAP_MATCH_MASK : DAP_MATCH_VALUE))) {
                return 0;
            }
            if (read && !(flags & DAP_MATCH_VALUE)) {
                out += 4;
            } else {
                in += 4;
            }
        } else {
            if (flags & ~(DAP_SEQUENCE_CLOCKS | DAP_SEQUENCE_DIN)) {
                return 0;
            }
            unsigned bits = flags & DAP_SEQUENCE_CLOCKS;
            size_t bytes = bits ? (bits + 7U) / 8U : 8U;
            if (flags & DAP_SEQUENCE_DIN) {
                out += bytes;
            } else {
                in += bytes;
            }
        }
    }
    return in <= sizeof(s_out) && out <= sizeof(s_in) ? in : 0;
}

static void usb_dap_partial_fail(void)
{
    atomic_store(&s_pending, 0);
    s_phase = DAP_RETRY_OUT;
    /* Cancel the pending continuation and require USB recovery before a
     * late fragment can be interpreted as the start of another DAP command. */
    if (!usbd_edpt_stalled(s_port, s_ep_out)) {
        usbd_edpt_stall(s_port, s_ep_out);
    }
    if (!usbd_edpt_stalled(s_port, s_ep_in)) {
        usbd_edpt_stall(s_port, s_ep_in);
    }
}
#endif

/* TinyUSB forwards SET/CLEAR_FEATURE after applying the endpoint change.
   A host that clears IN to abandon a read must not get that read on reconnect. */
static void usb_dap_halt_changed(uint8_t ep, bool halted)
{
    if (s_phase == DAP_CLOSED) {
        return;
    }
#if USB_DAP_PACKET_SIZE > EUB_VENDORD_EPSIZE
    if (s_phase == DAP_PARTIAL && (ep == s_ep_in || ep == s_ep_out)) {
        usb_dap_partial_fail();
        return;
    }
#endif
    if (ep == s_ep_in && (s_phase == DAP_EXCHANGE || s_phase == DAP_IN)) {
        atomic_store(&s_pending, 0);
        if (!halted && s_phase == DAP_IN) {
            /* A bare CLEAR resets toggles, but does not flush an active DWC2 IN. */
            usbd_edpt_stall(s_port, s_ep_in);
            usbd_edpt_clear_stall(s_port, s_ep_in);
        }
        usb_dap_arm();
    } else if (ep == s_ep_out && halted && s_phase == DAP_ARMED) {
        usb_dap_dispatch(DAP_RETRY_OUT, 0);
    } else if (ep == s_ep_out && !halted && s_phase == DAP_RETRY_OUT) {
        usb_dap_arm();
    }
}

static bool eub_vendord_xfer_cb(uint8_t port, uint8_t ep, xfer_result_t result, uint32_t bytes)
{
    if (port != s_port || s_phase == DAP_CLOSED) {
        return false;
    }
#if USB_DAP_PACKET_SIZE > EUB_VENDORD_EPSIZE
    if (ep == s_ep_out && s_phase == DAP_PARTIAL) {
        size_t len = s_out_received + bytes;
        if (result != XFER_RESULT_SUCCESS || !bytes || bytes > EUB_VENDORD_EPSIZE ||
            esp_timer_get_time() >= s_out_deadline) {
            usb_dap_partial_fail();
        } else {
            size_t required = usb_dap_request_bound(len);
            if (required > len && required <= sizeof(s_out) && bytes == EUB_VENDORD_EPSIZE) {
                /* Keep the original deadline across all OUT fragments. */
                s_out_received = len;
                usb_dap_arm();
            } else if (required && required <= len) {
                usb_dap_dispatch(DAP_EXCHANGE, len);
            } else {
                usb_dap_partial_fail();
            }
        }
        return true;
    }
#endif
    if (ep == s_ep_out && s_phase == DAP_ARMED) {
        if (result != XFER_RESULT_SUCCESS || bytes == 0 || bytes > EUB_VENDORD_EPSIZE ||
            usbd_edpt_stalled(port, s_ep_in)) {
            usb_dap_arm();
        } else {
#if USB_DAP_PACKET_SIZE > EUB_VENDORD_EPSIZE
            if (bytes == EUB_VENDORD_EPSIZE) {
                size_t required = usb_dap_request_bound(bytes);
                if (!required) {
                    usb_dap_partial_fail();
                    return true;
                }
                if (required > bytes) {
                    s_out_received = bytes;
                    s_out_deadline = esp_timer_get_time() + DAP_OUT_TIMEOUT_US;
                    usb_dap_dispatch(DAP_PARTIAL, 0);
                    usb_dap_arm();
                    return true;
                }
            }
#endif
            usb_dap_dispatch(DAP_EXCHANGE, bytes);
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
#if USB_DAP_PACKET_SIZE > EUB_VENDORD_EPSIZE
    } else if (s_phase == DAP_PARTIAL) {
        if (esp_timer_get_time() >= s_out_deadline) {
            usb_dap_partial_fail();
        } else {
            usb_dap_arm();
        }
#endif
    } else if (s_phase == DAP_EXCHANGE) {
#if USB_DAP_PACKET_SIZE > EUB_VENDORD_EPSIZE
        /* Terminate a shorter, packet-aligned reply with one padding byte. */
        if (s_in_len && s_in_len < sizeof(s_in) && s_in_len % EUB_VENDORD_EPSIZE == 0) {
            s_in[s_in_len++] = 0;
        }
#endif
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
