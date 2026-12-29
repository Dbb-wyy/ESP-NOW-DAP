#!/usr/bin/env python3
"""Read one wireless diagnostics snapshot from the S3 host over USB."""

import argparse
import errno
import json
import struct
import sys

VID = 0x303A
PID = 0x1002
MAGIC = 0x31444C57
VERSION = 1
SNAPSHOT = struct.Struct("<7Ii16I")
FIELDS = (
    "magic",
    "version",
    "size",
    "uptime_ms",
    "generation",
    "link_up",
    "configured_mbps",
    "rssi_dbm",
    "mac_ok",
    "mac_fail",
    "tx_fail",
    "rx_drop",
    "dap_ok",
    "dap_fail",
    "dap_retries",
    "dap_total_us",
    "dap_peak_us",
    "dap_wait_samples",
    "dap_wait_total_us",
    "uart_drop",
    "uart_retries",
    "uart_timeout",
    "uart_full",
    "dap_reply_drop",
)


class DiagnosticError(Exception):
    """A diagnostic read failed without producing a snapshot."""


def decode_snapshot(data):
    if len(data) != SNAPSHOT.size:
        raise DiagnosticError(
            f"USB diagnostics response contains {len(data)} bytes, expected {SNAPSHOT.size}."
        )

    snapshot = dict(zip(FIELDS, SNAPSHOT.unpack(bytes(data))))
    if snapshot["magic"] != MAGIC:
        raise DiagnosticError(
            "Unrecognized USB diagnostics signature. Check the S3 host firmware."
        )
    if snapshot["version"] != VERSION:
        raise DiagnosticError(
            f"Unsupported USB diagnostics version {snapshot['version']}; "
            f"this tool expects version {VERSION}."
        )
    if snapshot["size"] != SNAPSHOT.size:
        raise DiagnosticError(
            f"USB diagnostics header declares {snapshot['size']} bytes, "
            f"expected {SNAPSHOT.size}."
        )
    return snapshot


def usb_error_message(error):
    if error.errno == errno.ENODEV or error.backend_error_code == -4:
        return "The S3 host disconnected during the USB diagnostics read."
    if error.errno == errno.EPIPE or error.backend_error_code == -9:
        return (
            "The S3 host rejected the USB diagnostics request. "
            "Check that the S3 host firmware supports diagnostics version 1."
        )
    if error.errno in (errno.EACCES, errno.EPERM) or error.backend_error_code == -3:
        return "Unable to access USB device 303a:1002. Check your USB device permissions."
    return f"USB diagnostics failed: {error}"


def read_snapshot(usb_core):
    try:
        devices = list(usb_core.find(find_all=True, idVendor=VID, idProduct=PID))
        if not devices:
            raise DiagnosticError("No S3 host USB device (303a:1002) was found.")
        if len(devices) != 1:
            raise DiagnosticError(
                f"Found {len(devices)} USB devices with ID 303a:1002. "
                "Diagnostics requires exactly one matching S3 host."
            )

        # A device-recipient IN request uses endpoint zero without claiming a USB interface.
        data = devices[0].ctrl_transfer(0xC0, 0xD1, VERSION, 0, SNAPSHOT.size, timeout=1000)
    except usb_core.NoBackendError as error:
        raise DiagnosticError("PyUSB could not find a USB backend. Install libusb 1.0.") from error
    except usb_core.USBTimeoutError as error:
        raise DiagnosticError("The S3 host USB diagnostics read timed out.") from error
    except usb_core.USBError as error:
        raise DiagnosticError(usb_error_message(error)) from error

    return decode_snapshot(data)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args(argv)

    try:
        from usb import core as usb_core
    except ImportError:
        print("diag: PyUSB is required. Install the pyusb package for this Python.", file=sys.stderr)
        return 2

    try:
        snapshot = read_snapshot(usb_core)
    except DiagnosticError as error:
        print(f"diag: {error}", file=sys.stderr)
        return 2

    print(json.dumps(snapshot, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
