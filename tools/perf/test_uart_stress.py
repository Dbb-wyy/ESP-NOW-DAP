import contextlib
import io
import json
from pathlib import Path
import struct
import sys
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


def wave_packet(sequence, target_ms):
    body = stress.MAGIC + b"\x04" + struct.pack("<IIH", sequence, target_ms, 2400) + b"\x21" * 17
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

    def test_wave_accepts_little_endian_fields_and_checks_fill(self):
        valid = wave_packet(300, 10000)
        invalid = valid[:-3] + b"\x00"
        invalid += struct.pack("<H", stress.binascii.crc_hqx(invalid, 0xffff))
        decoder = stress.FrameDecoder(wave=True)
        decoder.feed(valid[:11])
        decoder.feed(valid[11:] + invalid + packet(3, 0))
        self.assertEqual(decoder.wave_samples, [(300, 10000, 2400)])
        self.assertEqual(decoder.bad_payload, 1)
        self.assertEqual(decoder.bad_type, 1)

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


    def wave_result(self, received, *, swd_start=None, swd_end=None):
        seconds = 20
        mode = "wave" if swd_start is None else "mixed-wave"
        reads = 0 if mode == "wave" else 8
        # A short, uninterrupted sequence can still report an exact 30 Hz target rate.
        counters = {"down_valid": 0, "stream_started": 610}
        return dict(sent=0, send_slots_missed=0,
                    **stress.checked_stream_metrics(list(range(len(received))), counters),
                    **stress.echo_metrics([], 0), bad_frames=0, unframed_bytes=0,
                    wave_rate_hz=30, target_counters_named=counters,
                    profile={"mode": mode, "seconds": seconds, "reads": reads},
                    blocks=reads, swd_rc=0, hashes=["abc"] if reads else [],
                    swd_within_send_window=swd_end is not None and swd_end <= seconds,
                    **stress.stream_receive_timing(received, seconds, mode, swd_start, swd_end))

    def test_short_continuous_wave_fails_requested_coverage(self):
        result = self.wave_result([7, 7 + 1 / 30, 7 + 2 / 30])
        self.assertEqual(result["stream_gaps"], 0)
        self.assertEqual(stress.integrity_issues(result), ["stream_rx_coverage"])

    def test_wave_silence_between_early_and_late_batches_fails_coverage(self):
        result = self.wave_result([.02, .05, 19.95, 19.98])
        self.assertGreater(result["stream_rx_coverage_seconds"], 19.9)
        self.assertEqual(stress.integrity_issues(result), ["stream_rx_coverage"])

    def test_wave_covers_measurement_and_actual_swd_interval(self):
        received = [.02 + index / 30 for index in range(600)]
        result = self.wave_result(received, swd_start=.012, swd_end=6.4)
        self.assertEqual(stress.integrity_issues(result, "abc"), [])
        self.assertAlmostEqual(result["stream_first_rx_seconds"], .02)
        self.assertAlmostEqual(result["stream_last_rx_seconds"], 19.9866666667)
        self.assertAlmostEqual(result["stream_swd_overlap_seconds"], 191 / 30)

    def test_swd_completion_does_not_imply_overlap_with_received_wave(self):
        received = [8 + index / 30 for index in range(360)]
        result = self.wave_result(received, swd_start=.012, swd_end=6.4)
        self.assertEqual(result["stream_swd_overlap_seconds"], 0)
        self.assertEqual(stress.integrity_issues(result), ["stream_rx_coverage", "stream_swd_overlap"])

    def test_wave_coverage_does_not_extend_swd_window(self):
        received = [.02 + index / 30 for index in range(600)]
        result = self.wave_result(received, swd_start=.012, swd_end=20.2)
        self.assertTrue(result["stream_swd_overlap_ok"])
        self.assertEqual(stress.integrity_issues(result), ["swd_window"])


class DemoModeTests(unittest.TestCase):
    def test_mode_transition_checks_image_and_waits_for_both_acknowledgments(self):
        args = SimpleNamespace(elf=Path("/test firmware/demo.elf"),
                               demo_symbols={"demo_mode": "0x2000000c", "demo_active": "0x20000008"})
        with tempfile.TemporaryDirectory() as out, patch.object(stress, "openocd") as openocd:
            out = Path(out)
            (out / "mode.log").write_text("DEMO_MODE_ACK_5\n")
            openocd.return_value.wait.return_value = 0
            args.elf = out / "demo.elf"
            args.elf.with_suffix(".bin").write_bytes(b"demo")
            (out / "mode.log.flash").write_bytes(b"wrong")
            with self.assertRaisesRegex(RuntimeError, "Flash differs"):
                stress.set_demo_mode(args, out, 5, "mode.log")
            self.assertEqual(openocd.call_count, 1)
            (out / "mode.log.flash").write_bytes(b"demo")
            stress.set_demo_mode(args, out, 5, "mode.log")
            commands, = openocd.call_args.args[2]
        self.assertLess(commands.index("mww 0x2000000c 0"), commands.index("0] == 0"))
        self.assertLess(commands.index("0] == 0"), commands.index("mww 0x2000000c 5"))
        self.assertLess(commands.index("mww 0x2000000c 5"), commands.index("0] == 5"))

    def test_failed_capture_requests_idle(self):
        with tempfile.TemporaryDirectory() as out:
            argv = ["uart_stress.py", "unused", str(Path(out) / "capture"), "--mode", "wave"]
            with patch.object(sys, "argv", argv), \
                    patch.object(stress, "demo_symbols", return_value={"stress_stats": "0x200001a8"}), \
                    patch.object(stress, "capture", side_effect=OSError("read failed")), \
                    patch.object(stress, "set_demo_mode") as set_mode:
                with self.assertRaisesRegex(OSError, "read failed"):
                    stress.main()
        self.assertEqual(set_mode.call_args.args[2:], (0, "quiet.log"))

    def test_strict_wave_rejects_short_capture_at_correct_target_rate(self):
        decoder = stress.FrameDecoder(wave=True)
        for sequence, target_ms in enumerate((0, 33, 67, 100)):
            decoder.feed(wave_packet(sequence, target_ms))
        timing = stress.stream_receive_timing([1, 1.033, 1.067, 1.1], 20, "wave", None, None)
        with tempfile.TemporaryDirectory() as out:
            output = Path(out) / "capture"
            argv = ["uart_stress.py", "unused", str(output), "--mode", "wave", "--strict"]
            with patch.object(sys, "argv", argv), \
                    patch.object(stress, "demo_symbols", return_value={"stress_stats": "0x200001a8"}), \
                    patch.object(stress, "capture", return_value=(decoder, 0, 0, None, timing)), \
                    patch.object(stress, "read_stats", return_value=((610, 0), {"stream_started": 610,
                                                                               "down_valid": 0})), \
                    patch.object(stress, "set_demo_mode"), contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as exit_error:
                    stress.main()

            self.assertEqual(exit_error.exception.code, 2)
            result = json.loads((output / "result.json").read_text())
            self.assertEqual(result["wave_rate_hz"], 30)
            self.assertEqual(result["integrity_issues"], ["stream_rx_coverage"])

    def test_wave_csv_and_rate_across_timestamp_wrap(self):
        samples = [(0, 0xffffffec, 600), (1, 13, 640), (2, 47, 680)]
        with tempfile.TemporaryDirectory() as out:
            out = Path(out)
            self.assertAlmostEqual(stress.write_wave(out, samples), 2000 / 67)
            self.assertEqual((out / "wave.csv").read_text().splitlines(),
                             ["sequence,target_ms,rpm", "0,4294967276,600", "1,13,640", "2,47,680"])


class CaptureTests(unittest.TestCase):
    def test_wave_never_writes_to_the_serial_port(self):
        now = 0

        def read(_size):
            nonlocal now
            now += 2_000_000
            return b""

        args = SimpleNamespace(mode="wave", port="unused", seconds=.01, period_ms=10, drain_ms=0, reads=0)
        serial = MagicMock(in_waiting=0, read=Mock(side_effect=read))
        with tempfile.TemporaryDirectory() as out, \
                patch.object(stress.serial, "Serial", return_value=serial), \
                patch.object(stress.time, "monotonic_ns", side_effect=lambda: now), \
                patch.object(stress, "set_demo_mode") as set_mode:
            _, sent, slots, swd, _ = stress.capture(args, Path(out))

        self.assertEqual((sent, slots, swd), (0, 0, None))
        serial.write.assert_not_called()
        self.assertEqual(set_mode.call_args.args[2:], (4, "mode.log"))


    def test_coverage_timestamps_only_valid_wave_frames_in_measurement_window(self):
        now = 0
        first = wave_packet(0, 0)
        bad = bytearray(wave_packet(3, 100))
        bad[-1] ^= 1
        reads = iter([(2, first[:10]), (16, first[10:]), (49, wave_packet(1, 33)),
                      (82, wave_packet(2, 66)), (96, bad), (105, wave_packet(3, 100)), (130, b"")])

        def read(_size):
            nonlocal now
            now, data = next(reads)
            return data

        args = SimpleNamespace(mode="wave", port="unused", seconds=.1, period_ms=10,
                               drain_ms=20, reads=0)
        serial = MagicMock(in_waiting=0, read=Mock(side_effect=read))
        with tempfile.TemporaryDirectory() as out, \
                patch.object(stress.serial, "Serial", return_value=serial), \
                patch.object(stress.time, "monotonic_ns", side_effect=lambda: now * 1_000_000), \
                patch.object(stress.time, "sleep"), patch.object(stress, "set_demo_mode"):
            decoder, _, _, _, timing = stress.capture(args, Path(out))

        self.assertEqual(len(decoder.wave_samples), 4)
        self.assertEqual(decoder.bad_crc, 1)
        self.assertEqual(timing["stream_first_rx_seconds"], .016)
        self.assertEqual(timing["stream_last_rx_seconds"], .082)
        self.assertTrue(timing["stream_rx_coverage_ok"])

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
