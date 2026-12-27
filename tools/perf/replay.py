"""Run bridge scenarios on a PC with Python and a C11 compiler. No hardware I/O."""

import argparse
from pathlib import Path
import subprocess
import tempfile


HERE = Path(__file__).resolve().parent
COMPONENTS = HERE.parents[1] / "components"


def section(file: str, start: str, stop: str) -> str:
    """Compile the implementation under review, keeping compiler diagnostics usable."""
    source = (COMPONENTS / file).read_text()
    i = source.index(start)
    j = source.index(stop, i + len(start))
    line = source.count("\n", 0, i) + 1
    return f'#line {line} "{file}"\n' + source[i:j] + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--strict", action="store_true", help="exit 1 if a scenario reports ISSUE")
    args = parser.parse_args()
    link = "wireless_link/wireless_link.c"
    usb = "usb_device/eub_vendord.c"
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        # Stub types live in replay.c. Use the actual protocol headers and structs.
        (folder / "freertos").mkdir()
        for header in ("esp_err.h", "sdkconfig.h", "freertos/FreeRTOS.h"):
            (folder / header).touch()
        (folder / "link.inc").write_text(
            section(link, "static const uint8_t s_broadcast_mac", "#if CONFIG_WLINK_DEBUG")
            + section(link, "static void wlink_learn_peer", "static void wlink_beacon_cb")
            + section(link, "esp_err_t wlink_register_rx", "#if CONFIG_WLINK_DEBUG")
            + section(link, "bool wlink_peer_ready", "static const char *wlink_msg_type_str")
        )
        (folder / "slave.inc").write_text(
            section("bridge/bridge_slave.c", "typedef struct {", "static void bridge_on_link_sercmd")
        )
        (folder / "host.inc").write_text(
            section("bridge/bridge_host.c", "typedef struct {", "static void bridge_host_swd_relay_task")
        )
        (folder / "usb.inc").write_text(
            section(usb, "typedef struct {", "static uint16_t eub_vendord_open")
            + section(usb, "static bool eub_vendord_xfer_cb", "void eub_vendord_start")
        )
        includes = ["bridge", "status_led/include", "wireless_link", "wireless_link/include",
                    "usb_device", "usb_device/include"]
        binary = folder / "replay"
        subprocess.run(["cc", "-std=c11", "-Werror", "-I", tmp,
                        *[f"-I{COMPONENTS / path}" for path in includes],
                        str(HERE / "replay.c"), "-o", str(binary)], check=True)
        result = subprocess.run([str(binary)], timeout=10)
        if result.returncode not in (0, 1):
            result.check_returncode()
        return result.returncode if args.strict else 0


if __name__ == "__main__":
    raise SystemExit(main())
