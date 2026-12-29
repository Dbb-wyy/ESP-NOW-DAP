// SPDX-License-Identifier: Apache-2.0
// Optional diagnostic for this project's default USB descriptors.
// DAP_Info is always remote in V1 and in V2's single-transaction profile.
#define _POSIX_C_SOURCE 200809L
#include <stdint.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <time.h>
#include <libusb-1.0/libusb.h>

static int64_t us(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (int64_t)t.tv_sec * 1000000 + t.tv_nsec/1000;
}

static libusb_device_handle *probe(libusb_context *ctx, const char *serial)
{
    libusb_device **list = NULL;
    libusb_device_handle *match = NULL;
    ssize_t n = libusb_get_device_list(ctx, &list);
    if (n < 0) return NULL;
    for (ssize_t i = 0; i < n; i++) {
        struct libusb_device_descriptor d;
        if (libusb_get_device_descriptor(list[i], &d) ||
            d.idVendor != 0x303a || d.idProduct != 0x1002) continue;
        libusb_device_handle *h = NULL;
        int err = libusb_open(list[i], &h);
        if (err) {
            fprintf(stderr, "open: %s\n", libusb_error_name(err));
            continue;
        }
        unsigned char id[64], product[64];
        int a = libusb_get_string_descriptor_ascii(h, d.iSerialNumber, id, sizeof(id));
        int b = libusb_get_string_descriptor_ascii(h, d.iProduct, product, sizeof(product));
        if (a == 12 && !strncasecmp((const char *)id, serial, 12) &&
            b == 9 && !memcmp(product, "CMSIS-DAP", 9)) {
            if (!match) { match = h; continue; }
            libusb_close(match);
            libusb_close(h);
            match = NULL;
            break;
        }
        libusb_close(h);
    }
    libusb_free_device_list(list, 1);
    return match;
}

int main(int argc, char **argv)
{
    char *end;
    long count = argc >= 3 ? strtol(argv[2], &end, 10) : 0;
    if ((argc != 4 && argc != 5) || strlen(argv[1]) != 12 || count < 1 || count > 100000 ||
        *end || (strcmp(argv[3], "v1") && strcmp(argv[3], "v2") &&
                 strcmp(argv[3], "v2-128") && strcmp(argv[3], "v2-192")) ||
        (argc == 5 && strcmp(argv[4], "--continuous"))) {
        fprintf(stderr, "usage: %s USB_SERIAL COUNT v1|v2|v2-128|v2-192 [--continuous]\n", argv[0]);
        return 2;
    }
    const unsigned packets = !strcmp(argv[3], "v1") ? 8 : 1;
    unsigned capacity = 64;
    if (!strcmp(argv[3], "v2-128")) capacity = 128;
    if (!strcmp(argv[3], "v2-192")) capacity = 192;
    libusb_context *ctx = NULL;
    if (libusb_init(&ctx)) return 3;
    libusb_device_handle *h = probe(ctx, argv[1]);
    int result = 4;
    if (!h) { fprintf(stderr, "Need one matching probe\n"); goto finish; }
    int err = libusb_claim_interface(h, 2);
    if (err) { fprintf(stderr, "claim: %s\n", libusb_error_name(err)); goto finish; }
    puts("sample,selector,descriptor_us,out_us,wait_us,dap_us,result");
    long successes = 0, run = 0, worst = 0;
    for (long i = 0; i < count; i++) {
        unsigned char reply[64] = {0}, cmd[] = {0, (i%2) ? 0xfe : 0xff};
        int transferred = 0;
        int64_t t0 = us();
        err = libusb_control_transfer(h, 0x80, LIBUSB_REQUEST_GET_DESCRIPTOR,
                                      LIBUSB_DT_DEVICE << 8, 0, reply, 18, 3000);
        int64_t t1 = us();
        if (err != 18 || reply[1] != 1 || reply[8] != 0x3a || reply[9] != 0x30) {
            fprintf(stderr, "descriptor[%ld]: %d\n", i+1, err);
            break;
        }
        err = libusb_bulk_transfer(h, 3, cmd, 2, &transferred, 3200);
        int64_t t2 = us();
        if (err || transferred != 2) {
            fprintf(stderr, "OUT[%ld]: %s n=%d\n", i+1, libusb_error_name(err), transferred);
            break;
        }
        err = libusb_bulk_transfer(h, 0x83, reply, sizeof(reply), &transferred, 3200);
        int64_t t3 = us();
        int ok = !err && transferred == ((i%2) ? 3 : 4) && !reply[0] &&
            ((i%2) ? (reply[1] == 1 && reply[2] == packets) :
                     (reply[1] == 2 && reply[2] == capacity && !reply[3]));
        int unavailable = !err && transferred == 2 && !reply[0] && !reply[1];
        printf("%ld,%02x,%" PRId64 ",%" PRId64 ",%" PRId64 ",%" PRId64 ",%s\n",
               i+1, cmd[1], t1-t0, t2-t1, t3-t2, t3-t1,
               ok ? "OK" : unavailable ? "NO_INFO" : err ? libusb_error_name(err) : "MISMATCH");
        fflush(stdout);
        if (ok) {
            successes++;
            run = 0;
        } else {
            if (++run > worst) worst = run;
            if (!unavailable) {
                if (err != LIBUSB_ERROR_PIPE) break;
                err = libusb_clear_halt(h, 0x83);
                if (err) { fprintf(stderr, "clear halt: %s\n", libusb_error_name(err)); break; }
            }
        }
        if (argc == 4 && i+1 < count) {
            struct timespec delay = {.tv_nsec = ok ? 400000000 : 200000000};
            nanosleep(&delay, NULL);
        }
    }
    fprintf(stderr, "ok=%ld/%ld longest_failure_run=%ld\n", successes, count, worst);
    result = successes == count ? 0 : 1;
    libusb_release_interface(h, 2);
finish:
    if (h) libusb_close(h);
    libusb_exit(ctx);
    return result;
}
