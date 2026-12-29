#!/usr/bin/env python3
"""Measure STM32F103 fixture frame integrity and concurrent OpenOCD read throughput."""
import argparse
import binascii
from contextlib import nullcontext
import csv
import hashlib
import json
import math
from pathlib import Path
import re
import statistics
import struct
import subprocess
import time

import serial

MAGIC = b"\xa5\x5a"
FRAME = 32
BAUD = 115200
SERIAL_READ_TIMEOUT = .002
WAVE_MIN_HZ = 28
WAVE_MAX_HZ = 32
NS_PER_SECOND = 1_000_000_000
NS_PER_MS = 1_000_000
SEQUENCE_MODULUS = 1 << 32
TARGET_PREFIX = ("stream_started", "down_valid", "down_gaps", "down_invalid",
                 "uart_error_events", "echo_started")
TARGET_DIAGNOSTICS = ("uart_ore", "uart_fe", "uart_ne", "rx_dropped_bytes", "echo_dropped_frames")
TARGET_FIELDS = {1: TARGET_PREFIX, 2: TARGET_PREFIX + TARGET_DIAGNOSTICS}
DEMO_MODES = {"idle": 0, "uart": 1, "swd": 2, "mixed": 3, "wave": 4, "mixed-wave": 5}
DEMO_ECHO = {"uart", "mixed"}
DEMO_WAVE = {"wave", "mixed-wave"}
DEMO_SWD = {"swd", "mixed", "mixed-wave"}
STREAM_COVERAGE_MODES = DEMO_WAVE | {"mixed"}
DEMO_SYMBOLS = ("stress_stats", "demo_mode", "demo_active")
DEMO_ELF = Path(__file__).resolve().parents[2] / "firmware_test/stm32f103/build/demo.elf"


def encode(sequence):
    body = MAGIC + bytes([1]) + struct.pack("<I", sequence) + bytes([0x24]) * 23
    return body + struct.pack("<H", binascii.crc_hqx(body, 0xffff))


class FrameDecoder:
    def __init__(self, wave=False):
        self.wave = wave
        self.wave_samples = []
        self.buffer = bytearray()
        self.stream = []
        self.echoes = []
        self.bad_crc = 0
        self.bad_type = 0
        self.bad_payload = 0
        self.unframed_bytes = 0

    def feed(self, chunk):
        self.buffer.extend(chunk)
        while self.buffer:
            pos = self.buffer.find(MAGIC)
            if pos < 0:
                # Keep a possible first magic byte across serial reads.
                discard = len(self.buffer) - self.buffer.endswith(MAGIC[:1])
                self.unframed_bytes += discard
                del self.buffer[:discard]
                break
            self.unframed_bytes += pos
            del self.buffer[:pos]
            if len(self.buffer) < FRAME:
                break

            pkt = self.buffer[:FRAME]
            expected_crc, = struct.unpack_from("<H", pkt, FRAME - 2)
            if binascii.crc_hqx(pkt[:-2], 0xffff) != expected_crc:
                self.bad_crc += 1
                # Length is uncertain after a failed checksum. Search inside the candidate.
                del self.buffer[0]
                continue

            kind = pkt[2]
            if self.wave and kind == 4:
                if pkt[13:-2] != b"\x21" * 17:
                    self.bad_payload += 1
                else:
                    self.wave_samples.append(struct.unpack_from("<IIH", pkt, 3))
            elif self.wave or kind not in (2, 3):
                self.bad_type += 1
            elif pkt[7:-2] != bytes([kind ^ 0x25]) * 23:
                self.bad_payload += 1
            else:
                sequence, = struct.unpack_from("<I", pkt, 3)
                (self.stream if kind == 2 else self.echoes).append(sequence)
            del self.buffer[:FRAME]


def write_wave(out, samples, *, keep_raw=True):
    if keep_raw:
        with (out / "wave.csv").open("w", newline="") as file:
            writer = csv.writer(file)
            writer.writerow(("sequence", "target_ms", "rpm"))
            writer.writerows(samples)
    if len(samples) >= 2:
        elapsed_ms = (samples[-1][1] - samples[0][1]) % SEQUENCE_MODULUS
        if elapsed_ms:
            return 1000 * (len(samples) - 1) / elapsed_ms
    return None


def stream_metrics(stream):
    # Unwrap relative to the high-water mark. Reordered arrivals can fill an earlier gap.
    seen = set()
    highest = None
    previous = None
    duplicates = reordered = non_increasing = 0
    for raw in stream:
        if highest is None:
            sequence = raw
            highest = sequence
        else:
            half_range = SEQUENCE_MODULUS // 2
            sequence = highest + (raw - highest + half_range) % SEQUENCE_MODULUS - half_range
        if previous is not None and sequence <= previous:
            non_increasing += 1
        previous = sequence
        if sequence in seen:
            duplicates += 1
            continue
        if sequence < highest:
            reordered += 1
        highest = max(highest, sequence)
        seen.add(sequence)
    return dict(stream=len(stream), stream_unique=len(seen),
                stream_gaps=(highest - min(seen) + 1 - len(seen)) if seen else 0,
                stream_duplicates=duplicates, stream_reordered=reordered,
                stream_non_increasing=non_increasing)


def checked_stream_metrics(stream, counts):
    metrics = stream_metrics(stream)
    # A fresh fixture numbers frames from zero, then increments stream_started.
    # A sample beyond the final snapshot may belong to a previous boot.
    conflict = bool(stream and "stream_started" in counts and max(stream) >= counts["stream_started"])
    if conflict:
        for key in ("stream_unique", "stream_gaps", "stream_duplicates", "stream_reordered"):
            metrics[key] = None
    return dict(metrics, stream_counter_conflict=conflict)


def echo_metrics(echoes, sent):
    seen = set()
    highest = -1
    duplicates = reordered = unexpected = 0
    for sequence in echoes:
        if sequence >= sent:
            unexpected += 1
        elif sequence in seen:
            duplicates += 1
        else:
            reordered += sequence < highest
            highest = max(highest, sequence)
            seen.add(sequence)
    return dict(echoes=len(echoes), echo_unique=len(seen), echo_missing=sent - len(seen),
                echo_duplicates=duplicates, echo_reordered=reordered, echo_unexpected=unexpected,
                echo_coverage=len(seen) / sent if sent else None)


def decode_target_stats(raw, version):
    fields = TARGET_FIELDS[version]
    counters = struct.unpack(f"<{len(fields)}I", raw)
    return counters[:len(TARGET_PREFIX)], dict(zip(fields, counters))


def openocd(args, out, commands, log_name):
    command = ["/usr/bin/openocd", "-f", "interface/cmsis-dap.cfg",
               "-c", f"adapter serial {args.probe}", "-c", "transport select swd",
               "-f", "target/stm32f1x.cfg", "-c", "adapter speed 20000",
               "-c", "gdb_port disabled", "-c", "tcl_port disabled",
               "-c", "telnet_port disabled", "-c", "stm32f1x.cpu configure -event examine-end {}",
               "-c", "init"]
    for item in (*commands, "shutdown"):
        command += ["-c", item]
    with (out / log_name).open("w") as log:
        return subprocess.Popen(command, cwd=out, stdout=log, stderr=subprocess.STDOUT)


def stop(process):
    if process is not None and process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def demo_symbols(elf):
    if not elf.is_file() or not elf.with_suffix(".bin").is_file():
        raise ValueError(f"Expected both {elf} and {elf.with_suffix('.bin')}")
    listing = subprocess.run(["arm-none-eabi-nm", "--defined-only", str(elf)], check=True,
                             capture_output=True, text=True).stdout
    symbols = {}
    for line in listing.splitlines():
        match = re.fullmatch(r"([0-9a-fA-F]+) [BbDd] (\w+)", line.strip())
        if match and match[2] in DEMO_SYMBOLS:
            address = int(match[1], 16)
            if address < 0x20000000 or address + (44 if match[2] == "stress_stats" else 4) > 0x20005000 or address % 4:
                raise ValueError(f"Invalid SRAM address for {match[2]} in {elf}")
            symbols[match[2]] = f"0x{address:08x}"
    missing = set(DEMO_SYMBOLS) - symbols.keys()
    if missing:
        raise ValueError(f"Missing symbols in {elf}: {', '.join(sorted(missing))}")
    return symbols


def check_demo_image(args, out, log_name):
    # OpenOCD verify_image can overwrite live SRAM with its target CRC routine.
    expected = args.elf.with_suffix(".bin").read_bytes()
    if not 0 < len(expected) <= 65536:
        raise ValueError("Invalid F103 image length")
    path = out / (log_name + ".flash")
    process = openocd(args, out, [f"dump_image {path.name} 0x08000000 {len(expected)}"],
                      log_name + ".check")
    try:
        if process.wait(timeout=15) or path.read_bytes() != expected:
            raise RuntimeError("Flash differs from demo.bin, refusing to write RAM")
    finally:
        stop(process)


def set_demo_mode(args, out, mode, log_name):
    mode_address = args.demo_symbols["demo_mode"]
    active_address = args.demo_symbols["demo_active"]
    check_demo_image(args, out, log_name)
    steps = []
    for value in (0, mode) if mode else (0,):
        steps += [
            f"mww {mode_address} {value}",
            f"for {{set attempt 0}} {{$attempt < 100}} {{incr attempt}} {{"
            f"if {{[lindex [read_memory {active_address} 32 1] 0] == {value}}} {{break}}; sleep 10}}",
            f'if {{$attempt == 100}} {{error "demo_active did not reach {value}"}}',
        ]
    marker = f"DEMO_MODE_ACK_{mode}"
    # One Tcl command aborts all subsequent steps if verification or a write fails.
    # The marker confirms OpenOCD reached the end.
    process = openocd(args, out, ["; ".join((*steps, f"echo {marker}"))], log_name)
    try:
        if process.wait(timeout=30) == 0 and marker in (out / log_name).read_text().splitlines():
            return
    except subprocess.TimeoutExpired:
        pass
    finally:
        stop(process)
    raise RuntimeError(f"Could not confirm demo mode {mode}. See {out / log_name}")


def read_stats(args, out):
    size = len(TARGET_FIELDS[args.stats_version]) * 4
    process = openocd(args, out, [f"dump_image stats.bin {args.stats} {size}"], "stats.log")
    try:
        if process.wait(timeout=15) == 0:
            return decode_target_stats((out / "stats.bin").read_bytes(), args.stats_version)
    except (subprocess.TimeoutExpired, FileNotFoundError, struct.error):
        pass
    finally:
        stop(process)
    return (), {}


def stream_receive_timing(received, seconds, mode, swd_start, swd_end):
    # Allow one frame interval at each edge, plus UART serialization (8N1),
    # the target UART event task's 10 ms delay and the host's read timeout.
    frame_period = 1 / WAVE_MIN_HZ if mode in DEMO_WAVE else .010
    jitter = frame_period + FRAME * 10 / BAUD + .010 + SERIAL_READ_TIMEOUT
    first = received[0] if received else None
    last = received[-1] if received else None
    coverage = last - first if received else 0
    max_gap = max((right - left for left, right in zip(received, received[1:])), default=0)
    # A gap may use the allowance on either side of an expected receive time.
    metrics = dict(stream_first_rx_seconds=first, stream_last_rx_seconds=last,
                   stream_rx_coverage_seconds=coverage, stream_rx_max_gap_seconds=max_gap,
                   stream_rx_edge_tolerance_seconds=jitter,
                   stream_rx_coverage_ok=(coverage > 0 and first <= jitter
                                          and seconds - last <= jitter and max_gap <= 2 * jitter))
    if mode in DEMO_SWD:
        end = min(seconds, swd_end) if swd_end is not None else None
        overlapping = []
        if swd_start is not None and end is not None:
            overlapping = [sample for sample in received if swd_start <= sample <= end]
        metrics.update(stream_swd_overlap_seconds=(overlapping[-1] - overlapping[0]
                                                   if overlapping else 0),
                       stream_swd_overlap_ok=(bool(overlapping)
                                              and overlapping[0] - swd_start <= jitter
                                              and end - overlapping[-1] <= jitter))
    return metrics


def capture(args, out):
    mode = getattr(args, "mode", None)
    sends = mode is None or mode in DEMO_ECHO
    decoder = FrameDecoder(wave=mode in DEMO_WAVE)
    stream_samples = None
    if mode in STREAM_COVERAGE_MODES:
        stream_samples = decoder.wave_samples if decoder.wave else decoder.stream
    stream_received = []
    all_bytes = bytearray()
    sent = slot = 0
    swd = swd_start = swd_end = None
    swd_timed_out = False
    uart = None
    if sends or mode in DEMO_WAVE:
        uart = serial.Serial(port=None, baudrate=BAUD, timeout=SERIAL_READ_TIMEOUT,
                             write_timeout=.3, exclusive=True)
        uart.port = args.port
        uart.dtr = True
        uart.rts = False
    with uart if uart is not None else nullcontext():
        if uart is not None:
            if mode is not None:
                # Drain queued CDC data while the previous stream is stopped.
                set_demo_mode(args, out, 0, "prepare.log")
                time.sleep(.35)
            uart.reset_input_buffer()
        if mode is not None:
            set_demo_mode(args, out, DEMO_MODES[mode], "mode.log")
        start = time.monotonic_ns()
        period = max(1, round(args.period_ms * NS_PER_MS))
        send_duration = max(1, round(args.seconds * NS_PER_SECOND))
        send_slots = (send_duration + period - 1) // period if sends else 0
        send_end = start + send_duration
        capture_end = send_end + round(args.drain_ms * NS_PER_MS)
        try:
            while (now := time.monotonic_ns()) < capture_end:
                if now < send_end:
                    if swd is None and args.reads and (not sends or sent >= 10):
                        swd_start = (now - start) / NS_PER_SECOND
                        swd = openocd(args, out, [f"dump_image block{i}.bin 0x08000000 32768"
                                                  for i in range(args.reads)], "swd.log")
                        now = time.monotonic_ns()
                    if sends and start + slot * period <= now < send_end:
                        # Drop expired time slots and issue at most one write per loop.
                        slot = (now - start) // period + 1
                        if uart.write(encode(sent)) != FRAME:
                            raise OSError("Incomplete UART frame write")
                        sent += 1
                if swd is not None and swd_end is None and swd.poll() is not None:
                    swd_end = (time.monotonic_ns() - start) / NS_PER_SECOND
                if uart is not None:
                    chunk = uart.read(uart.in_waiting or 1)
                    all_bytes.extend(chunk)
                    if stream_samples is None or not chunk:
                        decoder.feed(chunk)
                        continue
                    arrived = time.monotonic_ns()
                    before = len(stream_samples)
                    decoder.feed(chunk)
                    # A read batch has one PC receipt timestamp, including frames
                    # completed by combining this read with a previous fragment.
                    if arrived <= send_end and len(stream_samples) > before:
                        stream_received.append((arrived - start) / NS_PER_SECOND)
                else:
                    time.sleep(max(0, min(.01, (capture_end - now) / NS_PER_SECOND)))

            if swd is not None and swd_end is None:
                try:
                    swd.wait(timeout=max(0, 35 + (send_end - time.monotonic_ns()) / NS_PER_SECOND))
                    swd_end = (time.monotonic_ns() - start) / NS_PER_SECOND
                except subprocess.TimeoutExpired:
                    swd_timed_out = True
        finally:
            stop(swd)
            (out / "serial.raw").write_bytes(all_bytes)

    swd_timing = dict(swd_start_seconds=swd_start, swd_end_seconds=swd_end,
                      swd_within_send_window=(swd_end <= args.seconds) if swd_end is not None else None,
                      swd_timed_out=swd_timed_out)
    if mode in STREAM_COVERAGE_MODES:
        swd_timing.update(stream_receive_timing(stream_received, args.seconds, mode, swd_start, swd_end))
    return decoder, sent, send_slots, swd, swd_timing


def integrity_issues(result, expected=None):
    """Separate a completed measurement from a clean run of the requested load."""
    issues = [key for key in ("send_slots_missed", "stream_gaps", "stream_duplicates",
                              "stream_reordered", "bad_frames", "echo_missing",
                              "echo_duplicates", "echo_reordered", "echo_unexpected")
              if result[key]]
    if result.get("stream_counter_conflict"):
        issues.append("stream_counter_conflict")
    counts = result["target_counters_named"]
    mode = result["profile"].get("mode")
    if mode is None or mode in DEMO_ECHO:
        if not result["sent"] or not result["stream"]:
            issues.append("no_traffic")
    elif mode in DEMO_WAVE:
        rate = result["wave_rate_hz"]
        if rate is None or not WAVE_MIN_HZ <= rate <= WAVE_MAX_HZ:
            issues.append("wave_rate")
        if counts.get("echo_started"):
            issues.append("unexpected_echo")
    elif any(counts.values()):
        issues.append("unexpected_uart_traffic")
    if mode in STREAM_COVERAGE_MODES:
        if not result.get("stream_rx_coverage_ok"):
            issues.append("stream_rx_coverage")
        if mode in DEMO_SWD and not result.get("stream_swd_overlap_ok"):
            issues.append("stream_swd_overlap")
    if mode is not None and result["unframed_bytes"]:
        issues.append("unframed_uart")
    if counts.get("down_valid") != result["sent"]:
        issues.append("down_valid")
    issues.extend(key for key in ("down_gaps", "down_invalid", "uart_error_events",
                                  "rx_dropped_bytes", "echo_dropped_frames") if counts.get(key))
    reads = result["profile"]["reads"]
    if reads:
        if result["blocks"] != reads or result["swd_rc"] != 0 or len(result["hashes"]) != 1:
            issues.append("swd_read")
        if not result["swd_within_send_window"]:
            issues.append("swd_window")
        if expected and result["hashes"] != [expected]:
            issues.append("swd_hash")
    return issues


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", help="CDC port, or - for idle/SWD-only mode")
    parser.add_argument("out", type=Path)
    parser.add_argument("--probe", default="ECDA3B94B2F0")
    parser.add_argument("--mode", choices=DEMO_MODES, help="test a mode of the single F103 demo image")
    parser.add_argument("--elf", type=Path, help="demo ELF with matching sibling .bin")
    parser.add_argument("--stats", help="legacy stress_stats address from fixture ELF")
    parser.add_argument("--stats-version", type=int, choices=TARGET_FIELDS,
                        help="counter layout, 1 for the legacy image and 2 for the interrupt fixture")
    parser.add_argument("--seconds", type=float, default=20, help="measurement window in seconds")
    parser.add_argument("--period-ms", type=float, default=10)
    parser.add_argument("--drain-ms", type=float, help="additional receive-only time in milliseconds")
    parser.add_argument("--reads", type=int, help="number of 32 KiB SWD dumps when enabled")
    parser.add_argument("--expect-sha256", help="known-good SHA-256 for the complete 32 KiB read")
    parser.add_argument("--keep-raw", action="store_true", help="keep full captures, wave CSV and OpenOCD logs")
    parser.add_argument("--strict", action="store_true", help="also fail on UART defects and missed load")
    args = parser.parse_args()
    if args.mode is None:
        if args.stats is None:
            parser.error("--stats is required without --mode")
        if args.elf is not None:
            parser.error("--elf requires --mode")
        args.stats_version = args.stats_version or 1
    else:
        if args.stats is not None or args.stats_version not in (None, 2):
            parser.error("--mode derives the stats address and uses layout version 2")
        if (args.port == "-") != (args.mode not in DEMO_ECHO | DEMO_WAVE):
            parser.error("use - as the port for idle/SWD-only, and a CDC port for UART modes")
        if args.mode in DEMO_ECHO and args.period_ms != 10:
            parser.error("the demo UART modes use a fixed 10 ms send period")
        if args.mode not in DEMO_SWD and args.reads not in (None, 0):
            parser.error("--reads requires a mode with SWD")
        if args.mode in DEMO_SWD and args.reads == 0:
            parser.error("SWD modes require at least one read")
        args.stats_version = 2
    if args.reads is None:
        args.reads = 8 if args.mode is None or args.mode in DEMO_SWD else 0
    if args.drain_ms is None:
        args.drain_ms = 500 if args.mode is None or args.mode in DEMO_ECHO else 0
    if args.expect_sha256:
        if not args.reads or not re.fullmatch("[0-9a-fA-F]{64}", args.expect_sha256):
            parser.error("--expect-sha256 needs --reads > 0 and a 64-digit hex digest")
        args.expect_sha256 = args.expect_sha256.lower()
    if not math.isfinite(args.seconds) or args.seconds <= 0:
        parser.error("--seconds must be finite and positive")
    if not math.isfinite(args.period_ms) or args.period_ms <= 0:
        parser.error("--period-ms must be finite and positive")
    if not math.isfinite(args.drain_ms) or args.drain_ms < 0:
        parser.error("--drain-ms must be finite and nonnegative")
    if args.reads < 0:
        parser.error("--reads must be nonnegative")

    if args.mode is not None:
        args.elf = (args.elf or DEMO_ELF).resolve()
        try:
            args.demo_symbols = demo_symbols(args.elf)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            parser.error(str(error))
        args.stats = args.demo_symbols["stress_stats"]

    out = args.out.resolve()
    out.mkdir(parents=True)
    try:
        decoder, sent, send_slots, swd, swd_timing = capture(args, out)
        stats, counters = read_stats(args, out)
    finally:
        if args.mode is not None:
            set_demo_mode(args, out, 0, "quiet.log")
    readbacks = []
    for index in range(args.reads):
        path = out / f"block{index}.bin"
        data = path.read_bytes() if path.exists() else None
        readbacks.append(dict(file=path.name, size=len(data) if data is not None else None,
                              sha256=hashlib.sha256(data).hexdigest() if data is not None else None))
    digests = [item["sha256"] for item in readbacks if item["size"] == 32768]
    rates = [float(rate) for rate in re.findall(r"\(([\d.]+) KiB/s\)",
             (out / "swd.log").read_text())] if swd is not None else []
    stream = decoder.stream
    if args.mode in DEMO_WAVE:
        stream = [sample[0] for sample in decoder.wave_samples]
    result = dict(sent=sent, send_slots=send_slots, send_slots_missed=send_slots - sent,
                  **checked_stream_metrics(stream, counters), **echo_metrics(decoder.echoes, sent),
                  bad_frames=decoder.bad_crc + decoder.bad_type + decoder.bad_payload,
                  bad_crc=decoder.bad_crc, bad_type=decoder.bad_type, bad_payload=decoder.bad_payload,
                  unframed_bytes=decoder.unframed_bytes, buffered_bytes=len(decoder.buffer),
                  target_counters=stats, target_counters_named=counters,
                  blocks=len(digests), readbacks=readbacks, hashes=sorted(set(digests)),
                  swd_median=statistics.median(rates) if rates else None,
                  swd_rc=swd.returncode if swd is not None else None, **swd_timing,
                  profile=dict(baud=BAUD, seconds=args.seconds, period_ms=args.period_ms,
                               drain_ms=args.drain_ms, reads=args.reads, stats_version=args.stats_version))
    if args.mode is not None:
        result["profile"]["mode"] = args.mode
    if args.mode in DEMO_WAVE:
        result["wave_rate_hz"] = write_wave(out, decoder.wave_samples, keep_raw=args.keep_raw)
    result["expected_sha256"] = args.expect_sha256
    result["integrity_issues"] = integrity_issues(result, args.expect_sha256)
    (out / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    needs_stream = args.mode is None or args.mode in DEMO_ECHO | DEMO_WAVE
    failed = ((needs_stream and not stream) or not stats or len(digests) != args.reads
              or len(set(digests)) > 1 or (swd is not None and swd.returncode))
    if not args.keep_raw:
        # Without a trusted hash, retain all differing samples for comparison.
        reference = args.expect_sha256
        if reference is None and len(set(digests)) == 1:
            reference = digests[0]
        for item in readbacks:
            if item["size"] == 32768 and item["sha256"] == reference:
                (out / item["file"]).unlink()
        # Image checks all succeeded if the run reached this point.
        for path in out.glob("*.log.flash"):
            path.unlink()
        (out / "stats.bin").unlink(missing_ok=True)
        if not failed and not result["integrity_issues"]:
            (out / "serial.raw").unlink(missing_ok=True)
            for path in out.iterdir():
                if path.name.endswith((".log", ".log.check")):
                    path.unlink()
    print(json.dumps(result), flush=True)
    if failed:
        raise SystemExit(1)
    mandatory_issues = {"swd_hash", "wave_rate"}
    if mandatory_issues.intersection(result["integrity_issues"]) or (args.strict and result["integrity_issues"]):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
