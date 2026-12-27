/*
 * SPDX-FileCopyrightText: 2020-2025 Espressif Systems (Shanghai) CO LTD
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include "debug_gpio.h"
#include "debug_probe.h"
#include "esp_err.h"
#include "esp_log.h"

#ifndef ARRAY_SIZE
#define ARRAY_SIZE(x) (sizeof(x) / sizeof(*(x)))
#endif

dedic_gpio_bundle_handle_t dedic_gpio_out_bundle;
dedic_gpio_bundle_handle_t dedic_gpio_io_bundle;
gpio_dev_t *const dedic_gpio_dev = GPIO_LL_GET_HW(GPIO_PORT_0);
uint32_t dedic_gpio_conf;

static int s_debug_gpio_init = 0;

static const char *TAG = "debug_gpio";

#if CONFIG_DEBUG_PROBE_IFACE_JTAG

void debug_probe_init_jtag_pins(void) {
    if (!s_debug_gpio_init) {
        gpio_config_t io_conf = {
            .mode = GPIO_MODE_OUTPUT,
            .pin_bit_mask = BIT64(GPIO_TDI) | BIT64(GPIO_TCK) | BIT64(GPIO_TMS),
            .pull_down_en = GPIO_PULLDOWN_DISABLE,
            .pull_up_en = GPIO_PULLUP_DISABLE,
            .intr_type = GPIO_INTR_DISABLE,
        };
        ESP_ERROR_CHECK(gpio_config(&io_conf));

        io_conf.mode = GPIO_MODE_INPUT;
        io_conf.pin_bit_mask = BIT64(GPIO_TDO);
        ESP_ERROR_CHECK(gpio_config(&io_conf));

        int bundle_out_gpios[] = {GPIO_TCK, GPIO_TDI, GPIO_TMS};
        int bundle_in_gpios[] = {GPIO_TDO};

        dedic_gpio_bundle_config_t out_bundle_config = {
            .gpio_array = bundle_out_gpios,
            .array_size = ARRAY_SIZE(bundle_out_gpios),
            .flags =
                {
                    .out_en = 1,
                },
        };

        dedic_gpio_bundle_config_t in_bundle_config = {
            .gpio_array = bundle_in_gpios,
            .array_size = ARRAY_SIZE(bundle_in_gpios),
            .flags =
                {
                    .in_en = 1,
                },
        };

        dedic_gpio_new_bundle(&out_bundle_config, &dedic_gpio_out_bundle);
        dedic_gpio_new_bundle(&in_bundle_config, &dedic_gpio_io_bundle);

        dedic_gpio_cpu_ll_write_mask(GPIO_TMS_MASK, GPIO_TMS_MASK);
        dedic_gpio_cpu_ll_write_mask(GPIO_TCK_MASK, 0);

        s_debug_gpio_init = 1;

        ESP_LOGI(TAG, "JTAG GPIO init done");
    }
}

#else

static void swd_release_pins(void) {
    if (dedic_gpio_io_bundle) {
        ESP_ERROR_CHECK_WITHOUT_ABORT(dedic_gpio_del_bundle(dedic_gpio_io_bundle));
        dedic_gpio_io_bundle = NULL;
    }
    if (dedic_gpio_out_bundle) {
        ESP_ERROR_CHECK_WITHOUT_ABORT(dedic_gpio_del_bundle(dedic_gpio_out_bundle));
        dedic_gpio_out_bundle = NULL;
    }
    gpio_reset_pin(GPIO_SWDIO);
    gpio_reset_pin(GPIO_SWCLK);
}

bool debug_probe_init_swd_pins(void) {
    if (s_debug_gpio_init) {
        return true;
    }
    const int out[] = {GPIO_SWCLK};
    const int io[] = {GPIO_SWDIO};
    const dedic_gpio_bundle_config_t out_config = {
        .gpio_array = out,
        .array_size = ARRAY_SIZE(out),
        .flags.out_en = 1,
    };
    const dedic_gpio_bundle_config_t io_config = {
        .gpio_array = io,
        .array_size = ARRAY_SIZE(io),
        .flags.in_en = 1,
    };

    if (gpio_reset_pin(GPIO_SWDIO) != ESP_OK ||
        gpio_reset_pin(GPIO_SWCLK) != ESP_OK ||
        gpio_set_pull_mode(GPIO_SWDIO, GPIO_PULLUP_ONLY) != ESP_OK) {
        swd_release_pins();
        return false;
    }
    debug_probe_mode_in_out_enable(GPIO_SWDIO);
    debug_probe_mode_out_enable(GPIO_SWCLK);

    // The hot path uses literal channel masks. Decline the connection if
    // another peripheral already occupies either channel on this CPU.
    uint32_t mask;
    if (dedic_gpio_new_bundle(&out_config, &dedic_gpio_out_bundle) != ESP_OK ||
        dedic_gpio_get_out_mask(dedic_gpio_out_bundle, &mask) != ESP_OK ||
        mask != GPIO_SWCLK_MASK ||
        dedic_gpio_new_bundle(&io_config, &dedic_gpio_io_bundle) != ESP_OK ||
        dedic_gpio_get_in_mask(dedic_gpio_io_bundle, &mask) != ESP_OK ||
        mask != GPIO_SWDIO_MASK) {
        ESP_LOGE(TAG, "Cannot allocate dedicated SWD GPIOs");
        swd_release_pins();
        return false;
    }
    dedic_gpio_conf = REG_READ(GPIO_FUNC0_OUT_SEL_CFG_REG + (GPIO_SWDIO * 4));
    s_debug_gpio_init = 1;
    ESP_LOGI(TAG, "SWD GPIO init done");
    return true;
}

void debug_probe_reset_pins(void) {
    if (s_debug_gpio_init) {
        swd_release_pins();
        s_debug_gpio_init = 0;
    }
}

#endif
