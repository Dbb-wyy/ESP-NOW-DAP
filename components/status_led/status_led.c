/*
 * SPDX-FileCopyrightText: 2026 Espressif Systems (Shanghai) CO LTD
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include "status_led.h"

#include <math.h>
#include <stdbool.h>
#include <stddef.h>

#include "esp_log.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "sdkconfig.h"
#include "soc/soc_caps.h"

static const char *TAG = "status_led";

/*
 * The gate is CONFIG_BRIDGE_LED_ENABLE, deliberately not the pin:
 * CONFIG_BRIDGE_WS2812_GPIO depends on it, so the pin symbol is *undefined*
 * when the LED is disabled. Testing
 * "#if CONFIG_BRIDGE_WS2812_GPIO >= 0" would then be a comparison of 0 against
 * 0 and would compile the enabled implementation anyway.
 */
#if CONFIG_BRIDGE_LED_ENABLE

#include "led_strip.h"

#define STATUS_LED_PIN CONFIG_BRIDGE_WS2812_GPIO

/* Sample the animation at 100 Hz. Only changed colours reach the strip. */
#define STATUS_LED_TICK_MS 10

#define STATUS_LED_LINK_POLL_MS 100
#define STATUS_LED_TASK_STACK 3072
#define STATUS_LED_TASK_PRIO 2

#define STATUS_LED_FAULT_PERIOD_MS 250
#define STATUS_LED_WEAK_PERIOD_MS 2000
#define STATUS_LED_WEAK_FLASH_MS 100
#define STATUS_LED_WEAK_SECOND_FLASH_MS 200
#define STATUS_LED_PULSE_INTERVAL_MS 200
#define STATUS_LED_PULSE_MS 80
#define STATUS_LED_SESSION_LEVEL 64

typedef enum {
    LED_STATUS_IDLE,
    LED_STATUS_SWD,
    LED_STATUS_SERIAL,
    LED_STATUS_SWD_AND_SERIAL,
    LED_STATUS_LINK_DOWN,
    LED_STATUS_FAULT,
} led_status_t;

enum {
    LED_SESSION_SWD = 1u << 0,
    LED_SESSION_SERIAL = 1u << 1,
};

static led_strip_handle_t s_strip;
static portMUX_TYPE s_input_lock = portMUX_INITIALIZER_UNLOCKED;

/* Tasks update these inputs under the same lock. Strip I/O and link callbacks
   run outside it. A pending activity bit survives a short burst between frames. */
static struct {
    const status_led_link_ops_t *ops;
    bool local;
    bool fault;
    bool swd;
    bool serial;
    bool serial_fallback;
    uint32_t swd_ms;
    uint32_t downlink_ms;
    unsigned pending;
} s_input;

/* Last colour handed to the strip, so an unchanged frame costs nothing at all.
 */
static uint8_t s_shown[3];
static bool s_shown_valid;

#if STATUS_LED_PIN >= 0
/* Pins the rest of the firmware drives. A collision would make the status LED
   fight a functional signal (the C3 in-package flash pins are exactly this
   failure), so a hit is reported as a configuration error instead of being
   driven anyway. */
static const struct {
    const char *name;
    int pin;
} s_used_pins[] = {
    {"CONFIG_TARGET_UART_GPIO_TXD", CONFIG_TARGET_UART_GPIO_TXD},
    {"CONFIG_TARGET_UART_GPIO_RXD", CONFIG_TARGET_UART_GPIO_RXD},
    {"CONFIG_TARGET_UART_GPIO_BOOT", CONFIG_TARGET_UART_GPIO_BOOT},
    {"CONFIG_TARGET_UART_GPIO_RST", CONFIG_TARGET_UART_GPIO_RST},
    {"CONFIG_DEBUG_PROBE_GPIO_TCK", CONFIG_DEBUG_PROBE_GPIO_TCK},
    {"CONFIG_DEBUG_PROBE_GPIO_TMS", CONFIG_DEBUG_PROBE_GPIO_TMS},
#if CONFIG_DEBUG_PROBE_IFACE_JTAG
    {"CONFIG_DEBUG_PROBE_GPIO_TDI", CONFIG_DEBUG_PROBE_GPIO_TDI},
    {"CONFIG_DEBUG_PROBE_GPIO_TDO", CONFIG_DEBUG_PROBE_GPIO_TDO},
#endif
};
#endif /* STATUS_LED_PIN >= 0 */

static uint32_t now_ms(void) { return (uint32_t)(esp_timer_get_time() / 1000); }

typedef struct {
    bool local;
    bool up;
    bool weak;
} led_link_state_t;

static led_link_state_t led_sample_link(void) {
    portENTER_CRITICAL(&s_input_lock);
    const bool local = s_input.local;
    const status_led_link_ops_t *ops = s_input.ops;
    portEXIT_CRITICAL(&s_input_lock);

    const bool up = local || (ops != NULL && ops->link_up != NULL &&
                              ops->link_up());
    const bool weak = up && !local && ops != NULL && ops->link_weak != NULL &&
                      ops->link_weak();
    return (led_link_state_t){.local = local, .up = up, .weak = weak};
}

typedef struct {
    bool fault;
    unsigned sessions;
    unsigned activity;
    uint32_t now;
} led_session_state_t;

static led_session_state_t led_sample_sessions(bool link_up, bool take_pulse) {
    portENTER_CRITICAL(&s_input_lock);
    const uint32_t now = now_ms();

#if CONFIG_BRIDGE_LED_SESSION_TIMEOUT_MS > 0
    if (s_input.swd && now - s_input.swd_ms >= CONFIG_BRIDGE_LED_SESSION_TIMEOUT_MS) {
        s_input.swd = false;
    }
#endif
    if (s_input.serial_fallback &&
        now - s_input.downlink_ms >= CONFIG_BRIDGE_LED_ACT_WINDOW_MS) {
        s_input.serial_fallback = false;
    }

    const unsigned sessions = (s_input.swd ? LED_SESSION_SWD : 0u) |
        ((s_input.serial || s_input.serial_fallback) ? LED_SESSION_SERIAL : 0u);
    s_input.pending &= sessions;

    led_session_state_t state = {
        .fault = s_input.fault,
        .sessions = sessions,
        .now = now,
    };
    if (!link_up || state.fault) {
        s_input.pending = 0;
    } else if (take_pulse) {
        state.activity = s_input.pending;
        s_input.pending = 0;
    }
    portEXIT_CRITICAL(&s_input_lock);
    return state;
}

/* Evaluate a full cosine cycle and round to the nearest WS2812 channel code. */
static uint8_t breath_level(uint32_t elapsed) {
    const uint32_t period = CONFIG_BRIDGE_LED_BREATH_PERIOD_MS;
    const uint32_t phase = elapsed % period;
    const uint32_t ramp = phase <= period / 2 ? phase : period - phase;
    const float angle = 6.283185307f * (float)ramp / (float)period;
    const float level = 0.5f * (1.0f - cosf(angle));
    const unsigned min_code = CONFIG_BRIDGE_LED_BREATH_MIN_CODE;
    const unsigned max_code = CONFIG_BRIDGE_LED_BREATH_MAX_CODE;

    return (uint8_t)(min_code + (max_code - min_code) * level + 0.5f);
}

static void led_write(uint8_t red, uint8_t green, uint8_t blue) {
    if (s_shown_valid && s_shown[0] == red && s_shown[1] == green &&
        s_shown[2] == blue) {
        return;
    }

    s_shown[0] = red;
    s_shown[1] = green;
    s_shown[2] = blue;
    s_shown_valid = true;

    if (s_strip == NULL) {
        return;
    }

    if (red == 0 && green == 0 && blue == 0) {
        led_strip_clear(s_strip);
        return;
    }

    led_strip_set_pixel(s_strip, 0, red, green, blue);
    led_strip_refresh(s_strip);
}

static void led_write_scaled(uint8_t red, uint8_t green, uint8_t blue,
                             uint32_t level) {
    const uint8_t src[3] = {red, green, blue};
    /* level * brightness; 65025 = 255 * 255 is one full strip code. */
    const uint32_t gain = level * (uint32_t)CONFIG_BRIDGE_LED_BRIGHTNESS;
    uint8_t scaled[3];

    for (unsigned i = 0; i < 3; i++) {
        scaled[i] = (uint8_t)(((uint32_t)src[i] * gain + 32512u) / 65025u);
    }

    led_write(scaled[0], scaled[1], scaled[2]);
}

static bool led_weak_flash(uint32_t phase) {
    return phase < STATUS_LED_WEAK_FLASH_MS ||
        (phase >= STATUS_LED_WEAK_SECOND_FLASH_MS &&
         phase < STATUS_LED_WEAK_SECOND_FLASH_MS + STATUS_LED_WEAK_FLASH_MS);
}

static led_status_t led_status(led_link_state_t link, led_session_state_t session) {
    if (session.fault) {
        return LED_STATUS_FAULT;
    }
    if (!link.up) {
        return LED_STATUS_LINK_DOWN;
    }
    if (session.sessions == (LED_SESSION_SWD | LED_SESSION_SERIAL)) {
        return LED_STATUS_SWD_AND_SERIAL;
    }
    if (session.sessions == LED_SESSION_SWD) {
        return LED_STATUS_SWD;
    }
    if (session.sessions == LED_SESSION_SERIAL) {
        return LED_STATUS_SERIAL;
    }
    return LED_STATUS_IDLE;
}

static void led_draw(led_status_t status, bool local, bool weak_flash,
                     bool pulse, uint32_t elapsed) {
    const uint32_t activity_level = pulse ? 255 : STATUS_LED_SESSION_LEVEL;

    if (status == LED_STATUS_FAULT) {
        const bool on = elapsed % STATUS_LED_FAULT_PERIOD_MS <
                        STATUS_LED_FAULT_PERIOD_MS / 2;
        led_write_scaled(255, 0, 0, on ? 255 : 0);
        return;
    }
    if (status == LED_STATUS_LINK_DOWN) {
        const bool on = elapsed % CONFIG_BRIDGE_LED_BLINK_PERIOD_MS <
                        CONFIG_BRIDGE_LED_BLINK_ON_MS;
        led_write_scaled(255, 80, 0, on ? 255 : 0);
        return;
    }
    if (weak_flash) {
        led_write_scaled(255, 255, 0, 255);
        return;
    }

    switch (status) {
    case LED_STATUS_SWD_AND_SERIAL:
        led_write_scaled(180, 0, 255, activity_level);
        break;
    case LED_STATUS_SWD:
        led_write_scaled(0, 0, 255, activity_level);
        break;
    case LED_STATUS_SERIAL:
        led_write_scaled(0, 255, 255, activity_level);
        break;
    default: {
        const uint8_t level = breath_level(elapsed);
        const uint8_t white = local ? level : 0;
        led_write(white, level, white);
        break;
    }
    }
}

static void status_led_task(void *arg) {
    (void)arg;

    TickType_t wake = xTaskGetTickCount();
    const TickType_t tick = pdMS_TO_TICKS(STATUS_LED_TICK_MS);
    const uint32_t start = now_ms();
    uint32_t last_link_poll = start - STATUS_LED_LINK_POLL_MS;
    uint32_t weak_since = start;
    uint32_t state_since = start;
    uint32_t last_pulse = start - STATUS_LED_PULSE_INTERVAL_MS;
    unsigned pulse_sessions = 0;
    led_link_state_t link = {0};
    led_status_t status = LED_STATUS_LINK_DOWN;

    for (;;) {
        const uint32_t now = now_ms();
        if (now - last_link_poll >= STATUS_LED_LINK_POLL_MS) {
            last_link_poll = now;
            const led_link_state_t sampled = led_sample_link();
            if (sampled.weak && !link.weak) {
                weak_since = now;
            }
            link = sampled;
        }

        const bool weak_flash = link.weak &&
            led_weak_flash((now - weak_since) % STATUS_LED_WEAK_PERIOD_MS);
        const bool take_pulse = !weak_flash &&
            now - last_pulse >= STATUS_LED_PULSE_INTERVAL_MS;
        const led_session_state_t session = led_sample_sessions(link.up, take_pulse);
        const led_status_t next = led_status(link, session);
        if (next != status) {
            state_since = session.now;
            status = next;
        }

        pulse_sessions &= session.sessions;
        if (status == LED_STATUS_LINK_DOWN || status == LED_STATUS_FAULT ||
            session.now - last_pulse >= STATUS_LED_PULSE_MS) {
            pulse_sessions = 0;
        }
        if (session.activity != 0) {
            last_pulse = session.now;
            pulse_sessions = session.activity;
        }

        led_draw(status, link.local, weak_flash, pulse_sessions != 0,
                 session.now - state_since);
        vTaskDelayUntil(&wake, tick > 0 ? tick : 1);
    }
}

esp_err_t status_led_init(void) {
    const int pin = STATUS_LED_PIN;

    if (pin < 0) {
        ESP_LOGI(TAG, "No WS2812 status LED configured "
                      "(CONFIG_BRIDGE_WS2812_GPIO=-1), the LED stays off");
        return ESP_OK;
    }

    if (pin >= SOC_GPIO_PIN_COUNT) {
        ESP_LOGE(TAG,
                 "CONFIG_BRIDGE_WS2812_GPIO=%d is outside the GPIO range of "
                 "this chip (0..%d)",
                 pin, SOC_GPIO_PIN_COUNT - 1);
        return ESP_ERR_INVALID_ARG;
    }

#if STATUS_LED_PIN >= 0
    for (size_t i = 0; i < sizeof(s_used_pins) / sizeof(s_used_pins[0]); i++) {
        if (s_used_pins[i].pin == pin) {
            ESP_LOGE(TAG, "CONFIG_BRIDGE_WS2812_GPIO=%d collides with %s", pin,
                     s_used_pins[i].name);
            return ESP_ERR_INVALID_ARG;
        }
    }
#endif

    led_strip_config_t strip_cfg = {
        .strip_gpio_num = pin,
        .max_leds = 1,
        .led_model = LED_MODEL_WS2812,
        .color_component_format = LED_STRIP_COLOR_COMPONENT_FMT_GRB,
        .flags = {.invert_out = false},
    };
    led_strip_rmt_config_t rmt_cfg = {
        .clk_src = RMT_CLK_SRC_DEFAULT,
        /* 10 MHz gives 100 ns per tick, fine enough for the 0.4 us / 0.8 us
           WS2812 bit. */
        .resolution_hz = 10 * 1000 * 1000,
        .mem_block_symbols = 48,
        .flags = {.with_dma = false},
    };

    esp_err_t err = led_strip_new_rmt_device(&strip_cfg, &rmt_cfg, &s_strip);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "Cannot create the RMT LED strip on GPIO%d: %s", pin,
                 esp_err_to_name(err));
        s_strip = NULL;
        return err;
    }

    led_strip_clear(s_strip);

    if (xTaskCreate(status_led_task, "status_led", STATUS_LED_TASK_STACK, NULL,
                    STATUS_LED_TASK_PRIO, NULL) != pdPASS) {
        ESP_LOGE(TAG, "Cannot start the status LED task");
        led_strip_del(s_strip);
        s_strip = NULL;
        return ESP_ERR_NO_MEM;
    }

    ESP_LOGI(TAG, "WS2812 status LED on GPIO%d (brightness %d, idle codes %d..%d, %d ms)",
             pin, CONFIG_BRIDGE_LED_BRIGHTNESS, CONFIG_BRIDGE_LED_BREATH_MIN_CODE,
             CONFIG_BRIDGE_LED_BREATH_MAX_CODE, CONFIG_BRIDGE_LED_BREATH_PERIOD_MS);
    return ESP_OK;
}

void status_led_set_link_ops(const status_led_link_ops_t *ops) {
    portENTER_CRITICAL(&s_input_lock);
    s_input.ops = ops;
    portEXIT_CRITICAL(&s_input_lock);
}

void status_led_set_local(bool local) {
    portENTER_CRITICAL(&s_input_lock);
    s_input.local = local;
    portEXIT_CRITICAL(&s_input_lock);
}

void status_led_notify_activity(status_led_activity_t act) {
    portENTER_CRITICAL(&s_input_lock);
    switch (act) {
    case STATUS_LED_ACT_SWD:
        if (s_input.swd) {
#if CONFIG_BRIDGE_LED_SESSION_TIMEOUT_MS > 0
            s_input.swd_ms = now_ms();
#endif
            s_input.pending |= LED_SESSION_SWD;
        }
        break;
    case STATUS_LED_ACT_DOWNLINK:
        s_input.downlink_ms = now_ms();
        s_input.serial_fallback = true;
        s_input.pending |= LED_SESSION_SERIAL;
        break;
    case STATUS_LED_ACT_SERIAL:
        if (s_input.serial || s_input.serial_fallback) {
            s_input.pending |= LED_SESSION_SERIAL;
        }
        break;
    default:
        break;
    }
    portEXIT_CRITICAL(&s_input_lock);
}

void status_led_notify_swd_session(bool active) {
    portENTER_CRITICAL(&s_input_lock);
    s_input.swd = active;
#if CONFIG_BRIDGE_LED_SESSION_TIMEOUT_MS > 0
    if (active) {
        s_input.swd_ms = now_ms();
    }
#endif
    if (!active) {
        s_input.pending &= ~LED_SESSION_SWD;
    }
    portEXIT_CRITICAL(&s_input_lock);
}

void status_led_notify_serial_session(bool active) {
    portENTER_CRITICAL(&s_input_lock);
    s_input.serial = active;
    if (!active) {
        s_input.serial_fallback = false;
        s_input.pending &= ~LED_SESSION_SERIAL;
    }
    portEXIT_CRITICAL(&s_input_lock);
}

void status_led_notify_fault(void) {
    portENTER_CRITICAL(&s_input_lock);
    s_input.fault = true;
    portEXIT_CRITICAL(&s_input_lock);
}

#else /* !CONFIG_BRIDGE_LED_ENABLE */

void status_led_set_link_ops(const status_led_link_ops_t *ops) {
    /* No pin is claimed and no renderer runs, so there is nothing to feed. */
    (void)ops;
}

void status_led_set_local(bool local) { (void)local; }

void status_led_notify_activity(status_led_activity_t act) { (void)act; }

void status_led_notify_swd_session(bool active) { (void)active; }

void status_led_notify_serial_session(bool active) { (void)active; }

void status_led_notify_fault(void) {}

esp_err_t status_led_init(void) {
    /* No pin is claimed, so there is nothing to validate and nothing to touch.
     */
    ESP_LOGI(TAG, "Status LED disabled (CONFIG_BRIDGE_LED_ENABLE=n), no LED "
                  "pin is reserved or driven");
    return ESP_OK;
}

#endif /* CONFIG_BRIDGE_LED_ENABLE */
