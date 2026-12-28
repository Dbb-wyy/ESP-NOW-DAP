#!/usr/bin/env python3
"""Measure p01 fixture frame integrity and concurrent OpenOCD read throughput."""
import argparse
import binascii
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
NS_PER_SECOND = 1_000_000_000
NS_PER_MS = 1_000_000
SEQUENCE_MODULUS = 1 << 32
TARGET_PREFIX = ("stream_started", "down_valid", "down_gaps", "down_invalid",
                 "uart_error_events", "echo_started")
TARGET_DIAGNOSTICS = ("uart_ore", "uart_fe", "uart_ne", "rx_dropped_bytes", "echo_dropped_frames")
TARGET_FIELDS = {1: TARGET_PREFIX, 2: TARGET_PREFIX + TARGET_DIAGNOSTICS}


def encode(sequence):
    body = MAGIC + bytes([1]) + struct.pack("<I", sequence) + bytes([0x24]) * 23
    return body + struct.pack("<H", binascii.crc_hqx(body, 0xffff))


class FrameDecoder:
    def __init__(self):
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
            if kind not in (2, 3):
                self.bad_type += 1
            elif pkt[7:-2] != bytes([kind ^ 0x25]) * 23:
                self.bad_payload += 1
            else:
                sequence, = struct.unpack_from("<I", pkt, 3)
                (self.stream if kind == 2 else self.echoes).append(sequence)
            del self.buffer[:FRAME]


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


def read_stats(args, out):
    size = len(TARGET_FIELDS[args.stats_version]) * 4
    process = openocd(args, out, [f"dump_image stats.bin {args.stats} {size}"], "stats.log")
    try:
        if process.wait(timeout=15) == 0:
            return decode_target_stats((out / "stats.bin").read_bytes(), args.stats_version)
    except (subprocess.TimeoutExpired, FileNotFoundError, struct.error):
        stop(process)
    return (), {}


def capture(args, out):
    decoder = FrameDecoder()
    all_bytes = bytearray()
    sent = slot = 0
    swd = swd_start = swd_end = None
    swd_timed_out = False
    uart = serial.Serial(port=None, baudrate=BAUD, timeout=.002, write_timeout=.3, exclusive=True)
    uart.port = args.port
    uart.dtr = True
    uart.rts = False
    with uart:
        uart.reset_input_buffer()
        start = time.monotonic_ns()
        period = max(1, round(args.period_ms * NS_PER_MS))
        send_duration = max(1, round(args.seconds * NS_PER_SECOND))
        send_slots = (send_duration + period - 1) // period
        send_end = start + send_duration
        capture_end = send_end + round(args.drain_ms * NS_PER_MS)
        try:
            while (now := time.monotonic_ns()) < capture_end:
                if now < send_end:
                    if swd is None and args.reads and sent >= 10:
                        swd_start = (now - start) / NS_PER_SECOND
                        swd = openocd(args, out, [f"dump_image block{i}.bin 0x08000000 32768"
                                                  for i in range(args.reads)], "swd.log")
                        now = time.monotonic_ns()
                    if start + slot * period <= now < send_end:
                        # Drop expired time slots and issue at most one write per loop.
                        slot = (now - start) // period + 1
                        if uart.write(encode(sent)) != FRAME:
                            raise OSError("Incomplete UART frame write")
                        sent += 1
                if swd is not None and swd_end is None and swd.poll() is not None:
                    swd_end = (time.monotonic_ns() - start) / NS_PER_SECOND
                chunk = uart.read(uart.in_waiting or 1)
                all_bytes.extend(chunk)
                decoder.feed(chunk)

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
    if not result["sent"] or not result["stream"]:
        issues.append("no_traffic")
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
    parser.add_argument("port")
    parser.add_argument("out", type=Path)
    parser.add_argument("--probe", default="ECDA3B94B2F0")
    parser.add_argument("--stats", required=True, help="stress_stats address from fixture ELF")
    parser.add_argument("--stats-version", type=int, choices=TARGET_FIELDS, default=1,
                        help="counter layout, 1 for the legacy image and 2 for the interrupt fixture")
    parser.add_argument("--seconds", type=float, default=20, help="fixed time window for host sends")
    parser.add_argument("--period-ms", type=float, default=10)
    parser.add_argument("--drain-ms", type=float, default=500, help="receive-only time after host sends")
    parser.add_argument("--reads", type=int, default=8)
    parser.add_argument("--expect-sha256", help="known-good SHA-256 for the complete 32 KiB read")
    parser.add_argument("--strict", action="store_true", help="also fail on UART defects and missed load")
    args = parser.parse_args()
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

    out = args.out.resolve()
    out.mkdir(parents=True)
    decoder, sent, send_slots, swd, swd_timing = capture(args, out)
    stats, counters = read_stats(args, out)
    blocks = [(out / f"block{i}.bin").read_bytes() for i in range(args.reads)
              if (out / f"block{i}.bin").exists()]
    digests = [hashlib.sha256(block).hexdigest() for block in blocks if len(block) == 32768]
    rates = [float(rate) for rate in re.findall(r"\(([\d.]+) KiB/s\)",
             (out / "swd.log").read_text())] if swd is not None else []
    result = dict(sent=sent, send_slots=send_slots, send_slots_missed=send_slots - sent,
                  **checked_stream_metrics(decoder.stream, counters), **echo_metrics(decoder.echoes, sent),
                  bad_frames=decoder.bad_crc + decoder.bad_type + decoder.bad_payload,
                  bad_crc=decoder.bad_crc, bad_type=decoder.bad_type, bad_payload=decoder.bad_payload,
                  unframed_bytes=decoder.unframed_bytes, buffered_bytes=len(decoder.buffer),
                  target_counters=stats, target_counters_named=counters,
                  blocks=len(digests), hashes=sorted(set(digests)),
                  swd_median=statistics.median(rates) if rates else None,
                  swd_rc=swd.returncode if swd is not None else None, **swd_timing,
                  profile=dict(baud=BAUD, seconds=args.seconds, period_ms=args.period_ms,
                               drain_ms=args.drain_ms, reads=args.reads, stats_version=args.stats_version))
    result["expected_sha256"] = args.expect_sha256
    result["integrity_issues"] = integrity_issues(result, args.expect_sha256)
    (out / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result), flush=True)
    if (not decoder.stream or not stats or len(digests) != args.reads or len(set(digests)) > 1
            or (swd is not None and swd.returncode)):
        raise SystemExit(1)
    if "swd_hash" in result["integrity_issues"] or (args.strict and result["integrity_issues"]):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
