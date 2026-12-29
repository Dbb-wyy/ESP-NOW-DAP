"""Run the V2 bridge and USB/DAP regression tests without connecting any board."""
import argparse
from pathlib import Path
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
SRC = HERE.parents[1] / "components"

MOCK = """
#pragma once
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <assert.h>
typedef int esp_err_t;
typedef unsigned TickType_t;
typedef struct queue *QueueHandle_t;
#define pdTRUE 1
#define pdPASS 1
#define portMAX_DELAY UINT32_MAX
#define pdMS_TO_TICKS(t) ((t) / 10)
#define ESP_OK 0
#define ESP_ERR_NO_MEM -1
#define ESP_ERR_INVALID_STATE -2
#define ESP_ERR_NOT_SUPPORTED -3
#define ESP_FAIL -4
#define ESP_ERROR_CHECK(e) assert((e) == ESP_OK)
#define ESP_LOGW(tag,...) ((void)(tag))
#define ESP_LOGD(tag,...) ((void)(tag))
#define ESP_LOGE(tag,...) ((void)(tag))
#define ESP_LOGI(tag,...) ((void)(tag))
#define CONFIG_WLINK_SWD_RETRIES 5
#define CONFIG_WLINK_SWD_TIMEOUT_MS 250
#define CONFIG_WLINK_PEER_WAIT_MS 800
#define esp_cpu_get_core_id() 0
int64_t esp_timer_get_time(void);
QueueHandle_t xQueueCreate(unsigned, size_t);
int xQueueReceive(QueueHandle_t, void *, TickType_t);
int xQueueSend(QueueHandle_t, const void *, TickType_t);
int xTaskCreatePinnedToCore(void (*)(void *), const char *, int, void *, int, void *, int);
void vTaskDelay(TickType_t);
"""


def run_bridge(packet_size, version, defines):
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        (folder / "freertos").mkdir()
        for name in ("esp_err", "esp_cpu", "esp_log", "esp_timer", "freertos/FreeRTOS",
                     "freertos/task", "freertos/queue"):
            (folder / (name + ".h")).touch()
        (folder / "sdkconfig.h").write_text(MOCK)
        flags = ["cc", "-std=c11", "-Wall", "-Wextra", "-Wno-unused-parameter", "-Werror",
                 "-g", "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                 f"-DEXPECTED_DAP_SIZE={packet_size}", f"-DEXPECTED_WL_VERSION={version}",
                 *defines, "-I", tmp, "-I", str(SRC / "bridge"), "-I", str(SRC / "wireless_link")]
        for component in ("usb_device", "status_led", "debug_probe", "wireless_link", "target_uart"):
            flags += ["-I", str(SRC / component / "include")]
        objects = []
        for name, role in (("bridge_host", "HOST"), ("bridge_slave", "SLAVE"), ("replay", "HOST")):
            src = (HERE if name == "replay" else SRC / "bridge") / (name + ".c")
            obj = folder / (name + ".o")
            subprocess.run(flags + ["-DCONFIG_BRIDGE_ROLE_WIRELESS_" + role + "=1",
                                    "-c", src, "-o", obj], check=True)
            objects.append(obj)
        exe = folder / "replay"
        subprocess.run(flags + objects + ["-no-pie", "-o", exe], check=True)
        subprocess.run([exe], timeout=5, check=True)


def test_bridge():
    run_bridge(64, 4, [])
    run_bridge(128, 5, ["-DCONFIG_WLINK_DAP_128=1"])
    run_bridge(192, 6, ["-DCONFIG_WLINK_DAP_192=1"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strict", action="store_true", help="compatibility flag, now always strict")
    parser.parse_args()
    test_bridge()
    for test in ("test_uart_scheduler.py", "test_usb_host.py", "test_dap_guard.py", "test_bench.py",
                 "test_uart_stress.py", "test_status_led.py", "test_diag.py"):
        subprocess.run([sys.executable, "-B", HERE / test], check=True)
