"""Offline regression tests. Run with python3 -B tools/perf/test_diag.py."""

from array import array
import contextlib
import errno
import io
import json
import struct
import sys
import types
import unittest
from unittest import mock

if __package__:
    from . import diag
else:
    import diag


EXPECTED = {
    "magic": 0x31444C57,
    "version": 1,
    "size": 96,
    "uptime_ms": 123456,
    "generation": 2,
    "link_up": 1,
    "configured_mbps": 24,
    "rssi_dbm": -63,
    "mac_ok": 11,
    "mac_fail": 12,
    "tx_fail": 13,
    "rx_drop": 14,
    "dap_ok": 15,
    "dap_fail": 16,
    "dap_retries": 17,
    "dap_total_us": 0xFFFFFFFF,
    "dap_peak_us": 19,
    "dap_wait_samples": 20,
    "dap_wait_total_us": 21,
    "uart_drop": 22,
    "uart_retries": 23,
    "uart_timeout": 24,
    "uart_full": 25,
    "dap_reply_drop": 26,
}


def payload(**overrides):
    values = {**EXPECTED, **overrides}
    return array("B", struct.pack("<7Ii16I", *values.values()))


class MockUSBError(OSError):
    def __init__(self, number=None, backend_error_code=None):
        super().__init__(number, "test USB error")
        self.backend_error_code = backend_error_code


class MockUSBTimeoutError(MockUSBError):
    pass


class MockNoBackendError(ValueError):
    pass


class DiagTests(unittest.TestCase):
    def setUp(self):
        self.device = mock.Mock(spec_set=["ctrl_transfer"])
        self.device.ctrl_transfer.return_value = payload()
        self.usb_core = types.SimpleNamespace(
            find=mock.Mock(return_value=iter([self.device])),
            USBError=MockUSBError,
            USBTimeoutError=MockUSBTimeoutError,
            NoBackendError=MockNoBackendError,
        )
        usb = types.ModuleType("usb")
        usb.core = self.usb_core
        patch = mock.patch.dict(sys.modules, {"usb": usb, "usb.core": self.usb_core})
        patch.start()
        self.addCleanup(patch.stop)

    def run_cli(self, *args):
        output = io.StringIO()
        errors = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = diag.main(args)
        return code, output.getvalue(), errors.getvalue()

    def assert_cli_error(self, message):
        code, output, errors = self.run_cli()
        self.assertEqual(code, 2)
        self.assertEqual(output, "")
        self.assertIn(message, errors)

    def test_reads_only_device_recipient_control_transfer(self):
        code, output, errors = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual(errors, "")
        self.assertEqual(json.loads(output), EXPECTED)
        self.usb_core.find.assert_called_once_with(find_all=True, idVendor=0x303A, idProduct=0x1002)
        self.assertEqual(
            self.device.mock_calls,
            [mock.call.ctrl_transfer(0xC0, 0xD1, 1, 0, 96, timeout=1000)],
        )

    def test_returns_snapshot_when_wireless_link_is_down(self):
        self.device.ctrl_transfer.return_value = payload(link_up=0)
        code, output, errors = self.run_cli()
        self.assertEqual(code, 0)
        self.assertEqual(errors, "")
        self.assertEqual(json.loads(output), {**EXPECTED, "link_up": 0})

    def test_rejects_short_packet(self):
        self.device.ctrl_transfer.return_value = payload()[:32]
        self.assert_cli_error("contains 32 bytes, expected 96")

    def test_rejects_unrecognized_magic(self):
        self.device.ctrl_transfer.return_value = payload(magic=0)
        self.assert_cli_error("Unrecognized USB diagnostics signature")

    def test_rejects_unsupported_version(self):
        self.device.ctrl_transfer.return_value = payload(version=2)
        self.assert_cli_error("Unsupported USB diagnostics version 2")

    def test_rejects_wrong_header_size(self):
        self.device.ctrl_transfer.return_value = payload(size=92)
        self.assert_cli_error("declares 92 bytes, expected 96")

    def test_reports_usb_disconnect(self):
        self.device.ctrl_transfer.side_effect = MockUSBError(backend_error_code=-4)
        self.assert_cli_error("disconnected")

    def test_reports_request_stalled_by_old_firmware(self):
        self.device.ctrl_transfer.side_effect = MockUSBError(errno.EPIPE)
        self.assert_cli_error("firmware supports diagnostics version 1")

    def test_reports_timeout(self):
        self.device.ctrl_transfer.side_effect = MockUSBTimeoutError()
        self.assert_cli_error("timed out")

    def test_reports_permissions(self):
        self.device.ctrl_transfer.side_effect = MockUSBError(errno.EACCES)
        self.assert_cli_error("USB device permissions")

    def test_reports_missing_device(self):
        self.usb_core.find.return_value = iter([])
        self.assert_cli_error("No S3 host USB device")
        self.device.ctrl_transfer.assert_not_called()

    def test_refuses_to_read_from_multiple_matching_devices(self):
        other = mock.Mock(spec_set=["ctrl_transfer"])
        self.usb_core.find.return_value = iter([self.device, other])
        self.assert_cli_error("Found 2 USB devices")
        self.device.ctrl_transfer.assert_not_called()
        other.ctrl_transfer.assert_not_called()

    def test_reports_missing_libusb(self):
        self.usb_core.find.side_effect = MockNoBackendError()
        self.assert_cli_error("Install libusb 1.0")

    def test_reports_missing_pyusb(self):
        with mock.patch.dict(sys.modules, {"usb": None, "usb.core": None}):
            self.assert_cli_error("PyUSB is required")
        self.usb_core.find.assert_not_called()


if __name__ == "__main__":
    unittest.main()
