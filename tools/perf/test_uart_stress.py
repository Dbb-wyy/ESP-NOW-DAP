from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

import uart_stress as stress


def packet(kind, sequence, fill=None):
    if fill is None:
        fill = kind ^ 0x25
    body = stress.MAGIC + bytes([kind]) + struct.pack("<I", sequence) + bytes([fill]) * 23
    return body + struct.pack("<H", stress.binascii.crc_hqx(body, 0xffff))


class FrameDecoderTests(unittest.TestCase):
    def test_chunked_stream_and_echo_with_noise(self):
        decoder = stress.FrameDecoder()
        wire = b"noise" + packet(2, 7) + packet(3, 4) + stress.MAGIC[:1]
        for start in range(0, len(wire), 2):
            decoder.feed(wire[start:start + 2])
        self.assertEqual(decoder.stream, [7])
        self.assertEqual(decoder.echoes, [4])
        self.assertEqual(decoder.unframed_bytes, 5)
        self.assertEqual(decoder.buffer, stress.MAGIC[:1])

    def test_crc_type_and_payload_failure_are_separate(self):
        decoder = stress.FrameDecoder()
        bad_crc = bytearray(packet(3, 1))
        bad_crc[-1] ^= 1
        decoder.feed(bad_crc + packet(9, 2) + packet(2, 3, fill=0) + packet(2, 4))
        self.assertEqual(decoder.bad_crc, 1)
        self.assertEqual(decoder.bad_type, 1)
        self.assertEqual(decoder.bad_payload, 1)
        self.assertEqual(decoder.stream, [4])
        self.assertEqual(decoder.echoes, [])

    def test_resynchronizes_when_a_frame_loses_a_byte(self):
        decoder = stress.FrameDecoder()
        damaged = packet(2, 1)
        decoder.feed(damaged[:10] + damaged[11:] + packet(2, 2))
        self.assertEqual(decoder.bad_crc, 1)
        self.assertEqual(decoder.stream, [2])


class MetricsTests(unittest.TestCase):
    def test_stream_gap_can_be_filled_and_duplicate_does_not_add_gaps(self):
        result = stress.stream_metrics([10, 13, 11, 13, 15])
        self.assertEqual(result, dict(stream=5, stream_unique=4, stream_gaps=2,
                                     stream_duplicates=1, stream_reordered=1,
                                     stream_non_increasing=1))

    def test_old_frames_across_reset_invalidate_gap_estimate(self):
        result = stress.checked_stream_metrics([2619, 2759, 0, 1, 2212], {"stream_started": 2227})
        self.assertTrue(result["stream_counter_conflict"])
        self.assertIsNone(result["stream_gaps"])
        self.assertIsNone(result["stream_reordered"])

    def test_stream_wrap_and_late_sequence(self):
        result = stress.stream_metrics([0xfffffffe, 0, 0xffffffff, 1, 0])
        self.assertEqual(result["stream_gaps"], 0)
        self.assertEqual(result["stream_unique"], 4)
        self.assertEqual(result["stream_reordered"], 1)
        self.assertEqual(result["stream_duplicates"], 1)

    def test_stream_empty_and_first_observation(self):
        self.assertEqual(stress.stream_metrics([])["stream_gaps"], 0)
        self.assertEqual(stress.stream_metrics([123])["stream_gaps"], 0)

    def test_echo_coverage_ignores_duplicates_and_unsent_sequences(self):
        result = stress.echo_metrics([1, 3, 0, 3, 5, 5], 5)
        self.assertEqual(result, dict(echoes=6, echo_unique=3, echo_missing=2,
                                     echo_duplicates=1, echo_reordered=1,
                                     echo_unexpected=2, echo_coverage=0.6))

    def test_both_counter_layouts_preserve_prefix(self):
        legacy = struct.pack("<6I", *range(6))
        new = struct.pack("<11I", *range(11))
        prefix, named = stress.decode_target_stats(legacy, 1)
        self.assertEqual(prefix, tuple(range(6)))
        self.assertEqual(named["echo_started"], 5)
        self.assertNotIn("uart_ore", named)
        new_prefix, new_named = stress.decode_target_stats(new, 2)
        self.assertEqual(prefix, new_prefix)
        self.assertEqual(new_named["uart_ore"], 6)
        self.assertEqual(new_named["uart_fe"], 7)
        self.assertEqual(new_named["uart_ne"], 8)
        self.assertEqual(new_named["rx_dropped_bytes"], 9)
        self.assertEqual(new_named["echo_dropped_frames"], 10)


class IntegrityTests(unittest.TestCase):
    def test_successful_swd_does_not_mask_uart_loss(self):
        result = dict(sent=2, send_slots_missed=0, **stress.stream_metrics([10, 11]),
                      **stress.echo_metrics([0, 1], 2), bad_frames=0,
                      target_counters_named={"down_valid": 2}, profile={"reads": 8},
                      blocks=8, swd_rc=0, swd_within_send_window=True, hashes=["abc"])
        self.assertEqual(stress.integrity_issues(result, "abc"), [])
        result.update(stream_gaps=2, echo_missing=1)
        result["target_counters_named"].update(down_valid=1, uart_error_events=3)
        self.assertEqual(stress.integrity_issues(result, "abc"),
                         ["stream_gaps", "echo_missing", "down_valid", "uart_error_events"])
        self.assertIn("swd_hash", stress.integrity_issues(result, "bad"))


class CaptureTests(unittest.TestCase):
    def test_delayed_reader_skips_slots_without_drift_or_swd_extension(self):
        now_ms = 0
        write_times = []

        def read(_size):
            nonlocal now_ms
            now_ms += 35 if now_ms == 36 else 3
            return b""

        def write(data):
            write_times.append(now_ms)
            return len(data)

        def wait(timeout):
            nonlocal now_ms
            now_ms = 220
            swd.returncode = 0
            return 0

        args = SimpleNamespace(port="unused", seconds=.16, period_ms=10, drain_ms=30, reads=1)
        serial = MagicMock(in_waiting=0, read=Mock(side_effect=read), write=Mock(side_effect=write))
        swd = Mock(returncode=None, wait=Mock(side_effect=wait))
        swd.poll.side_effect = lambda: swd.returncode
        with tempfile.TemporaryDirectory() as out, \
                patch.object(stress.serial, "Serial", return_value=serial), \
                patch.object(stress.time, "monotonic_ns", side_effect=lambda: now_ms * 1_000_000), \
                patch.object(stress, "openocd", return_value=swd) as openocd:
            _, sent, slots, _, timing = stress.capture(args, Path(out))

        self.assertEqual(openocd.call_args.args[-1], "swd.log")
        self.assertEqual(write_times, [0, 12, 21, 30, 71, 80, 92, 101, 110, 122, 131, 140, 152])
        self.assertEqual(slots, 16)
        self.assertEqual(slots - sent, 3)
        self.assertFalse(timing["swd_within_send_window"])
        self.assertEqual(timing["swd_end_seconds"], .22)
        self.assertFalse(timing["swd_timed_out"])


if __name__ == "__main__":
    unittest.main()
