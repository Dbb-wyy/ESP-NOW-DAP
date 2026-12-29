"""Exercise the real status LED renderer with a simulated clock and strip."""

from pathlib import Path
import subprocess
import tempfile


LED = Path(__file__).resolve().parents[2] / "components" / "status_led"

STUBS = r"""
#pragma once
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#define CONFIG_BRIDGE_WS2812_GPIO 48
#define CONFIG_BRIDGE_LED_BRIGHTNESS 16
#define CONFIG_BRIDGE_LED_ACT_WINDOW_MS 1000
#define CONFIG_BRIDGE_LED_SESSION_TIMEOUT_MS 1500
#define CONFIG_BRIDGE_LED_BLINK_PERIOD_MS 1000
#define CONFIG_BRIDGE_LED_BLINK_ON_MS 500
#define CONFIG_BRIDGE_LED_BREATH_PERIOD_MS 1500
#define CONFIG_BRIDGE_LED_BREATH_MIN_CODE 2
#define CONFIG_BRIDGE_LED_BREATH_MAX_CODE 24
#define CONFIG_TARGET_UART_GPIO_TXD 1
#define CONFIG_TARGET_UART_GPIO_RXD 2
#define CONFIG_TARGET_UART_GPIO_BOOT 3
#define CONFIG_TARGET_UART_GPIO_RST 4
#define CONFIG_DEBUG_PROBE_GPIO_TCK 5
#define CONFIG_DEBUG_PROBE_GPIO_TMS 6
#define CONFIG_DEBUG_PROBE_IFACE_JTAG 0
#define SOC_GPIO_PIN_COUNT 49

typedef int esp_err_t;
#define ESP_OK 0
#define ESP_ERR_INVALID_ARG -1
#define ESP_ERR_NO_MEM -2
#define ESP_LOGI(tag, ...) ((void)(tag))
#define ESP_LOGE(tag, ...) ((void)(tag))

typedef unsigned TickType_t;
typedef unsigned portMUX_TYPE;
#define portMUX_INITIALIZER_UNLOCKED 0u
#define portENTER_CRITICAL(lock) assert(++*(lock) == 1)
#define portEXIT_CRITICAL(lock) assert((*(lock))-- == 1)
#define pdMS_TO_TICKS(ms) (ms)
#define pdPASS 1

extern unsigned now;
#define esp_timer_get_time() ((uint64_t)now * 1000)
#define xTaskGetTickCount() now
typedef void (*task_fn)(void *);
extern task_fn render_task;
#define xTaskCreate(fn, name, size, arg, priority, task) (render_task = fn, pdPASS)
void vTaskDelayUntil(TickType_t *wake, TickType_t ticks);

typedef unsigned *led_strip_handle_t;
typedef struct {
    int strip_gpio_num, max_leds, led_model, color_component_format;
    struct { bool invert_out; } flags;
} led_strip_config_t;
typedef struct {
    int clk_src, resolution_hz, mem_block_symbols;
    struct { bool with_dma; } flags;
} led_strip_rmt_config_t;

#define LED_MODEL_WS2812 0
#define LED_STRIP_COLOR_COMPONENT_FMT_GRB 0
#define RMT_CLK_SRC_DEFAULT 0

extern unsigned strip, rgb;
#define led_strip_new_rmt_device(cfg, rmt, out) \
    (assert((cfg)->strip_gpio_num == 48 && (rmt)->resolution_hz == 10000000), \
     *(out) = &strip, ++strip, ESP_OK)
#define led_strip_clear(handle) assert((handle) == &strip), (void)(rgb = 0)
#define led_strip_set_pixel(handle, slot, red, green, blue) \
    assert((handle) == &strip && (slot) == 0), \
    (void)(rgb = ((unsigned)(red) << 16) | ((unsigned)(green) << 8) | (blue))
#define led_strip_refresh(handle) assert((handle) == &strip)
#define led_strip_del(handle) assert((handle) == &strip), (void)--strip
"""

TEST = r"""
#include <setjmp.h>
#include <stdio.h>
#include <string.h>
#include "status_led.h"

unsigned now, strip, rgb;
task_fn render_task;
static bool connected, weak;
static bool link_up(void) { return connected; }
static bool link_weak(void) { assert(connected); return weak; }

static const status_led_link_ops_t link_ops = {
    .link_up = link_up,
    .link_weak = link_weak,
};

#if CONFIG_BRIDGE_LED_ENABLE
static jmp_buf finished;
static bool breath_only, wired;

static void show(unsigned expected) {
    if (rgb != expected) {
        fprintf(stderr, "at %u ms: got #%06x, expected #%06x\n", now, rgb, expected);
    }
    assert(rgb == expected);
}

static void events(void) {
    switch (now) {
    case 600: connected = true; break;
    case 1000:
        status_led_notify_swd_session(true);
        status_led_notify_activity(STATUS_LED_ACT_SWD);
        break;
    case 1090: status_led_notify_activity(STATUS_LED_ACT_SWD); break;
    case 1290:
        status_led_notify_swd_session(false);
        status_led_notify_activity(STATUS_LED_ACT_SWD);
        break;
    case 1300: status_led_notify_activity(STATUS_LED_ACT_SERIAL); break;
    case 1310: status_led_notify_activity(STATUS_LED_ACT_DOWNLINK); break;
    case 1490: status_led_notify_serial_session(true); break;
    case 1500: status_led_notify_activity(STATUS_LED_ACT_SERIAL); break;
    case 1700: status_led_notify_swd_session(true); break;
    case 1800: weak = true; break;
    case 2010: status_led_notify_activity(STATUS_LED_ACT_SWD); break;
    case 2190: status_led_notify_serial_session(false); break;
    case 2200:
        weak = false;
        status_led_notify_swd_session(false);
        status_led_notify_activity(STATUS_LED_ACT_SWD);
        break;
    case 2210: status_led_notify_activity(STATUS_LED_ACT_DOWNLINK); break;
    case 2800: status_led_notify_activity(STATUS_LED_ACT_SERIAL); break;
    case 3300:
        connected = false;
        status_led_set_local(true);
        break;
    case 3700: status_led_notify_swd_session(true); break;
    case 5210: status_led_notify_fault(); break;
    case 5360: status_led_notify_activity(STATUS_LED_ACT_DOWNLINK); break;
    }
}

static void check_breath(void) {
    enum { frames = 150 };
    static unsigned first_cycle[frames];
    const unsigned frame = now / 10;
    const unsigned phase = frame % frames;
    const unsigned code = (rgb >> 8) & 255;

    assert(code >= 2 && code <= 24);
    show(code * (wired ? 0x010101 : 0x000100));
    if (phase == 0) {
        assert(code == 2);
    } else if (phase == frames / 2) {
        assert(code == 24);
    } else if (phase == 30 || phase == 120) {
        assert(code == 10);
    }

    if (frame < frames) {
        first_cycle[phase] = code;
        if (phase > 0 && phase <= frames / 2) {
            assert(code >= first_cycle[phase - 1] &&
                   code <= first_cycle[phase - 1] + 1);
        } else if (phase > frames / 2) {
            assert(code == first_cycle[frames - phase]);
        }
    } else {
        assert(code == first_cycle[phase]);
    }
    if (frame == 2 * frames) {
        longjmp(finished, 1);
    }
}

void vTaskDelayUntil(TickType_t *wake, TickType_t ticks) {
    assert(ticks == 10);
    if (breath_only) {
        check_breath();
        *wake += ticks;
        now = *wake;
        return;
    }

    switch (now) {
    case 0: show(0x100500); break;
    case 500: show(0); break;
    case 900: show(0x000a00); break;
    case 1000:
    case 1070:
    case 1200:
    case 1270: show(0x000010); break;
    case 1080:
    case 1090:
    case 1190:
    case 1280:
    case 2190:
    case 3700:
    case 5190: show(0x000004); break;
    case 1290:
    case 1300:
    case 2200:
    case 3210:
        show(0x000200);
        break;
    case 5200: show(0x020202); break;
    case 1310:
    case 1390:
    case 1480:
    case 1680:
    case 2210:
    case 2290:
    case 3200: show(0x000404); break;
    case 1400:
    case 1600:
    case 2300:
    case 2800: show(0x001010); break;
    case 1700:
    case 1900:
    case 1990:
    case 2180: show(0x030004); break;
    case 1800:
    case 1890:
    case 2000:
    case 2090: show(0x101000); break;
    case 2100: show(0x0b0010); break;
    case 3600: show(0x0e0e0e); break;
    case 5210:
    case 5330:
    case 5460: show(0x100000); break;
    case 5340:
    case 5360: show(0); break;
    case 5470: longjmp(finished, 1);
    }

    *wake += ticks;
    now = *wake;
    events();
}
#endif

int main(int argc, char **argv) {
    status_led_set_link_ops(&link_ops);
    assert(status_led_init() == ESP_OK);

#if CONFIG_BRIDGE_LED_ENABLE
    assert(strip == 1 && render_task != NULL);
    if (argc == 2) {
        breath_only = true;
        wired = strcmp(argv[1], "wired") == 0;
        connected = !wired;
        status_led_set_local(wired);
    }
    if (!setjmp(finished)) {
        render_task(NULL);
        assert(false);
    }
#else
    (void)argc;
    (void)argv;
    status_led_set_local(true);
    status_led_notify_swd_session(true);
    status_led_notify_serial_session(true);
    status_led_notify_activity(STATUS_LED_ACT_DOWNLINK);
    status_led_notify_fault();
    assert(strip == 0 && render_task == NULL);
#endif
    return 0;
}
"""


def test_status_led():
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        for name in ("esp_err.h", "esp_log.h", "esp_timer.h", "freertos/FreeRTOS.h",
                     "freertos/task.h", "sdkconfig.h", "soc/soc_caps.h", "led_strip.h"):
            header = folder / name
            header.parent.mkdir(exist_ok=True)
            header.touch()
        (folder / "stubs.h").write_text(STUBS)
        (folder / "test.c").write_text(TEST)
        for enabled in (1, 0):
            binary = folder / f"test-{enabled}"
            subprocess.run(
                ["cc", "-std=c11", "-Wall", "-Wextra", "-Werror", "-no-pie", "-g",
                 "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                 f"-DCONFIG_BRIDGE_LED_ENABLE={enabled}", "-I", tmp, "-I", str(LED / "include"),
                 "-include", str(folder / "stubs.h"), str(LED / "status_led.c"),
                 str(folder / "test.c"), "-lm", "-o", str(binary)],
                check=True,
            )
            subprocess.run([binary], timeout=3, check=True)
            if enabled:
                for role in ("wireless", "wired"):
                    subprocess.run([binary, role], timeout=3, check=True)


if __name__ == "__main__":
    test_status_led()
    print("PASS status LED breathing, patterns, session transitions, pulse rate and disabled stubs")
