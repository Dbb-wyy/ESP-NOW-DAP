"""Exercise the real CMSIS-DAP parser, executor and SWD GPIO lifecycle on a PC."""

from pathlib import Path
import subprocess
import tempfile


PROBE = Path(__file__).resolve().parents[2] / "components" / "debug_probe"

STUBS = r"""
#include <assert.h>
#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
#define CONFIG_DEBUG_PROBE_IFACE_SWD 1
#define CONFIG_ESP_DEFAULT_CPU_FREQ_MHZ 160
#define CONFIG_DEBUG_PROBE_GPIO_TCK 4
#define CONFIG_DEBUG_PROBE_GPIO_TMS 5
#define CONFIG_DEBUG_PROBE_GPIO_TDI 3
#define CONFIG_DEBUG_PROBE_GPIO_TDO 9
typedef int esp_err_t, TickType_t, gpio_dev_t;
#define ESP_OK 0
#define ESP_LOGE(tag, ...) ((void)tag)
#define ESP_LOGI(tag, ...) ((void)tag)
#define ESP_ERROR_CHECK_WITHOUT_ABORT(expr) assert((expr) == ESP_OK)
#define GPIO_LL_GET_HW(port) NULL
#define GPIO_PULLUP_ONLY 1
#define REG_READ(addr) 0
#define REG_WRITE(addr, value) ((void)0)
#define esp_timer_get_time() 0
extern unsigned actions, live, fail_at;
extern unsigned attempts, buffers, tasks;
typedef void *RingbufHandle_t, *TaskHandle_t;
typedef int BaseType_t;
#define ESP_FAIL -1
#define ESP_ERR_INVALID_ARG -2
#define ESP_ERR_NOT_SUPPORTED -3
#define ESP_ERR_NO_MEM -4
#define ESP_LOG_BUFFER_HEXDUMP(...) ((void)0)
#define ESP_LOGW(...) ((void)0)
#define pdTRUE 1
#define pdPASS 1
#define xRingbufferReceive(...) NULL
#define xRingbufferSend(...) pdTRUE
#define vRingbufferReturnItem(...) ((void)0)
#define vTaskDelete(...) ((void)0)
#define xRingbufferCreate(...) (++attempts == fail_at ? NULL : (++buffers, &buffers))
#define vRingbufferDelete(buffer) ((void)--buffers)
#define xTaskCreatePinnedToCore(fn, name, size, arg, priority, task, core) \
    (++attempts == fail_at ? 0 : (++tasks, *(task) = &tasks, pdPASS))

typedef unsigned *dedic_gpio_bundle_handle_t;
typedef struct {
    const int *gpio_array;
    size_t array_size;
    struct { int in_en, out_en; } flags;
} dedic_gpio_bundle_config_t;
static inline int dedic_gpio_new_bundle(const dedic_gpio_bundle_config_t *c, unsigned **out) {
    unsigned id = c->flags.in_en ? 2 : 1;
    assert(c->array_size == 1 && c->gpio_array[0] == (id == 2 ? 5 : 4));
    assert(!(live & id));
    ++actions;
    if (fail_at == id) return -1;
    static unsigned ids[] = {0, 1, 2};
    *out = &ids[id];
    live |= id;
    return 0;
}
static inline int dedic_gpio_del_bundle(unsigned *handle) {
    unsigned id = *handle;
    assert(live & id);
    live &= ~id;
    ++actions;
    return 0;
}
#define dedic_gpio_get_out_mask(id, mask) (*(mask) = 1, 0)
#define dedic_gpio_get_in_mask(id, mask) (*(mask) = (fail_at == 3 ? 2 : 1), 0)
static inline int gpio_reset_pin(int pin) {
    assert(pin == 4 || pin == 5);
    ++actions;
    return 0;
}
#define gpio_set_pull_mode(...) 0
#define gpio_set_direction(...) ((void)++actions)
#define gpio_ll_output_enable(...) ((void)++actions)
#define gpio_ll_output_disable(...) ((void)++actions)
#define gpio_ll_input_enable(...) ((void)++actions)
#define gpio_ll_input_disable(...) ((void)++actions)
#define gpio_ll_set_level(...) ((void)++actions)
#define dedic_gpio_cpu_ll_read_in() 0
#define dedic_gpio_cpu_ll_write_mask(...) ((void)++actions)
"""

TEST = r"""
#include <stdlib.h>
#include "DAP_config.h"
#include "DAP.h"
#include "debug_probe.h"
unsigned actions, live, fail_at, attempts, buffers, tasks;
static uint8_t reply[DAP_PACKET_SIZE];
static uint8_t drain_status;
static unsigned transfers;
uint8_t SWD_Transfer(uint32_t request, uint32_t *data) {
    ++actions;
    if (drain_status) {
        ++transfers;
        if (transfers == 1) assert(request == 3 && !data);
        else {
            assert((request == (DP_RDBUFF | DAP_TRANSFER_RnW) || request == 3) && data);
            return drain_status;
        }
    }
    if (data && (request & DAP_TRANSFER_RnW)) *data = 0;
    return DAP_TRANSFER_OK;
}
void SWD_Sequence(uint32_t info, const uint8_t *src, uint8_t *dst) {
    ++actions;
    size_t bits = info & SWD_SEQUENCE_CLK;
    size_t bytes = bits ? (bits + 7) / 8 : 8;
    if (info & SWD_SEQUENCE_DIN) memset(dst, 0xac, bytes);
    else assert(src[bytes - 1] == 0);
}
void SWJ_Sequence(uint32_t count, const uint8_t *data) {
    ++actions;
    assert(data[(count - 1) / 8] == 0);
}

static void reject(const uint8_t *req, size_t len, size_t cap) {
    unsigned before = actions;
    DAP_Data_t state = DAP_Data;
    memset(reply, 0xa5, sizeof reply);
    uint8_t *input = malloc(len);
    if (len) memcpy(input, req, len);
    assert(!debug_probe_swd_execute(input, len, reply, cap));
    free(input);
    assert(actions == before && !memcmp(&state, &DAP_Data, sizeof state));
    for (unsigned i = 0; i < sizeof reply; i++) assert(reply[i] == 0xa5);
}
static void check(const uint8_t *req, size_t len, size_t expected) {
    for (size_t n = 0; n < len; n++) reject(req, n, sizeof reply);
    reject(req, len, expected - 1);
    assert(debug_probe_swd_execute(req, len, reply, expected) == expected);
    assert(reply[0] == req[0]);
}
#define CHECK(size, ...) check((uint8_t[]){__VA_ARGS__}, sizeof((uint8_t[]){__VA_ARGS__}), size)
int main(void) {
    // First allocation, second allocation, and task creation failures must
    // each leave the next mount free to retry without leaked buffers.
    for (fail_at = 3; fail_at; --fail_at) {
        attempts = 0;
        assert(debug_probe_init() == ESP_ERR_NO_MEM);
        assert(!buffers && !tasks);
    }
    for (unsigned i = 0; i < 100; ++i) assert(debug_probe_init() == ESP_OK);
    assert(buffers == 2 && tasks == 1);
    debug_probe_swd_init_direct();
    for (unsigned i = 0; i < 256; i++) {
        uint8_t info[] = {0, i};
        size_t n = debug_probe_swd_execute(info, 2, reply, 64);
        assert(n >= 2 && n == 2U + reply[1]);
        check(info, 2, n);
    }
    CHECK(4, 0, 0xf0);
    assert(reply[2] == 1 && reply[3] == 0);
    CHECK(3, 0, 0xfe);
    assert(reply[2] == 1);
    CHECK(4, 0, 0xff);
    assert(reply[2] == DAP_PACKET_SIZE && !reply[3]);
    CHECK(2, 9, 0, 0);
    CHECK(2, 3);
    for (fail_at = 3; fail_at; --fail_at) {
        CHECK(2, 2, 1);
        assert(!reply[1] && !live);
    }
    CHECK(2, 2, 1);
    assert(reply[1] == 1 && live == 3);
    unsigned before = actions;
    CHECK(2, 2, 0);
    assert(actions == before);
    CHECK(2, 1, 0, 1);
    CHECK(3, 10);
    CHECK(2, 4, 0, 0, 0, 0, 0);
    // The AP read has already been posted. Failure while draining it must
    // consume the entire command without executing the current or later ops.
    const uint8_t flags[] = {0, DAP_TRANSFER_MATCH_MASK, 0x12, 0x13, 2, 3};
    const uint8_t errors[] = {DAP_TRANSFER_WAIT, DAP_TRANSFER_FAULT};
    for (unsigned i = 0; i < sizeof flags; i++) {
        for (unsigned j = 0; j < sizeof errors; j++) {
            uint8_t cmd[] = {5, 0, 4, 3, flags[i], 2, 2, 0, 0, 2, 2};
            size_t length = i < 4 ? sizeof cmd : sizeof cmd - 4;
            transfers = 0;
            drain_status = errors[j];
            uint32_t n = DAP_ProcessCommand(cmd, reply);
            assert((n >> 16) == length && (n & 65535) == 3);
            assert(reply[0] == 5 && reply[1] == 1 && reply[2] == drain_status);
            assert(transfers == 2);
            drain_status = 0;
        }
    }
    CHECK(2, 8, 0, 0, 0, 0, 255);
    CHECK(2, 0x10, 0, 0, 0, 0, 0, 0);
    CHECK(2, 0x11, 1, 2, 3, 4);
    CHECK(2, 0x13, 0);
    CHECK(2, 0x12, 9, 0, 0);
    check((uint8_t[34]){0x12}, 34, 2);
    CHECK(12, 0x1d, 3, 9, 0, 0, 0x80, 0x89);
    CHECK(11, 5, 0, 4, 3, 2, 0x20, 0, 0, 0, 255, 0x12, 0, 0, 0, 0);
    CHECK(7, 5, 0, 2, 2, 0, 1, 2, 3, 255);
    CHECK(64, 6, 0, 15, 0, 3);
    check((uint8_t[61]){6, 0, 14, 0, 1}, 61, 4);
    uint8_t reads[19] = {5, 0, 15};
    memset(reads + 3, 2, 16);
    check(reads, 18, 63);
    reads[2]++;
    reject(reads, 19, 64);
    reject((uint8_t[5]){6, 0, 255, 255, 2}, 5, 64);
    reject((uint8_t[5]){6, 0, 255, 255, 0}, 5, 64);
    reject((uint8_t[10]){0x1d, 8, 128, 128, 128, 128, 128, 128, 128, 128}, 10, 64);
    reject((uint8_t[3]){0x7f, 1, 3}, 3, 64);
    reject((uint8_t[DAP_PACKET_SIZE + 1]){3}, DAP_PACKET_SIZE + 1, sizeof reply);
    const unsigned block_reads = (DAP_PACKET_SIZE - 4) / 4;
    const unsigned block_writes = (DAP_PACKET_SIZE - 5) / 4;
    CHECK(DAP_PACKET_SIZE, 6, 0, block_reads, 0, 3);
    check((uint8_t[DAP_PACKET_SIZE]){6, 0, block_writes, 0, 1}, 5 + 4 * block_writes, 4);
    uint8_t padded_write[DAP_PACKET_SIZE] = {5, 0, (DAP_PACKET_SIZE - 3) / 5};
    check(padded_write, 3 + 5 * padded_write[2], 3);
    assert(debug_probe_swd_execute(padded_write, sizeof padded_write, reply, sizeof reply) == 3);
    reject((uint8_t[]){6, 0, block_reads + 1, 0, 3}, 5, sizeof reply);
    reject((uint8_t[DAP_PACKET_SIZE]){6, 0, block_writes + 1, 0, 1}, DAP_PACKET_SIZE, sizeof reply);
    uint8_t transfer[3 + (DAP_PACKET_SIZE - 3) / 4 + 1] = {5, 0, (DAP_PACKET_SIZE - 3) / 4};
    memset(transfer + 3, 2, sizeof transfer - 3);
    check(transfer, sizeof transfer - 1, 3 + 4 * transfer[2]);
    transfer[2]++;
    reject(transfer, sizeof transfer, sizeof reply);
    uint8_t sequence[3 + (DAP_PACKET_SIZE - 2) / 8] = {0x1d, sizeof sequence - 2};
    memset(sequence + 2, 0x80, sizeof sequence - 2);
    sequence[sizeof sequence - 1] |= 48;
    check(sequence, sizeof sequence, DAP_PACKET_SIZE);
    sequence[sizeof sequence - 1] = 0x80;
    reject(sequence, sizeof sequence, sizeof reply);
    assert(debug_probe_swd_execute((uint8_t[64]){3}, 64, reply, 64) == 2);
    assert(!live);
    before = actions;
    CHECK(2, 3);
    assert(actions == before);
}
"""


def run_guard(defines):
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        for name in ("sdkconfig.h", "esp_timer.h", "esp_err.h", "esp_log.h",
                     "freertos/FreeRTOS.h", "freertos/task.h", "freertos/ringbuf.h",
                     "driver/dedic_gpio.h", "driver/gpio.h",
                     "hal/gpio_ll.h", "hal/dedic_gpio_cpu_ll.h", "soc/gpio_reg.h"):
            header = folder / name
            header.parent.mkdir(exist_ok=True)
            header.touch()
        (folder / "stubs.h").write_text(STUBS)
        (folder / "test.c").write_text(TEST)
        binary = folder / "test"
        subprocess.run(["cc", *defines, "-std=c11", "-Werror", "-no-pie", "-g",
                        "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                        "-I", tmp, "-I.", "-Iinclude", "-IDAP/Config", "-IDAP/Include",
                        "-include", str(folder / "stubs.h"), "DAP/Source/DAP.c",
                        "swd.c", "swd_guard.c", "debug_gpio.c", str(folder / "test.c"),
                        "-o", str(binary)], cwd=PROBE, check=True)
        subprocess.run([str(binary)], timeout=3, check=True)


def test_guard():
    run_guard([])
    run_guard(["-DCONFIG_WLINK_DAP_128=1"])
    run_guard(["-DCONFIG_WLINK_DAP_192=1"])


if __name__ == "__main__":
    test_guard()
    print("PASS 64/128/192-byte CMSIS-DAP packet bounds and SWD GPIO lifecycle")
