#!/usr/bin/env python3
"""Measure p01 fixture frame integrity and concurrent OpenOCD read throughput."""
import argparse
import binascii
import hashlib
import json
from pathlib import Path
import re
import statistics
import struct
import subprocess
import time

import serial

MAGIC = b"\xa5\x5a"
FRAME = 32


def encode(sequence):
    body = MAGIC + bytes([1]) + struct.pack("<I", sequence) + bytes([0x24]) * 23
    return body + struct.pack("<H", binascii.crc_hqx(body, 0xffff))


def openocd(args, out, commands):
    command = ["/usr/bin/openocd", "-f", "interface/cmsis-dap.cfg",
               "-c", f"adapter serial {args.probe}", "-c", "transport select swd",
               "-f", "target/stm32f1x.cfg", "-c", "adapter speed 20000",
               "-c", "gdb_port disabled", "-c", "tcl_port disabled",
               "-c", "telnet_port disabled", "-c", "stm32f1x.cpu configure -event examine-end {}",
               "-c", "init"]
    for item in (*commands, "shutdown"):
        command += ["-c", item]
    with (out / ("swd.log" if len(commands) > 1 else "stats.log")).open("w") as log:
        return subprocess.Popen(command, cwd=out, stdout=log, stderr=subprocess.STDOUT)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port")
    parser.add_argument("out", type=Path)
    parser.add_argument("--probe", default="ECDA3B94B2F0")
    parser.add_argument("--stats", required=True, help="stress_stats address from fixture ELF")
    parser.add_argument("--seconds", type=float, default=20)
    parser.add_argument("--period-ms", type=float, default=10)
    parser.add_argument("--reads", type=int, default=8)
    args = parser.parse_args()
    out = args.out.resolve()
    out.mkdir(parents=True)
    incoming = bytearray()
    all_bytes = bytearray()
    stream, echoes = [], []
    invalid = sent = 0
    p = None
    uart = serial.Serial(port=None, baudrate=115200, timeout=.002, write_timeout=.3, exclusive=True)
    uart.port = args.port
    uart.dtr = True
    uart.rts = False
    with uart:
        uart.reset_input_buffer()
        now = time.monotonic()
        end, next_send = now + args.seconds, now
        try:
            while time.monotonic() < end or (p is not None and p.poll() is None):
                now = time.monotonic()
                if now > end + 35:
                    raise TimeoutError("OpenOCD did not finish")
                if p is None and args.reads and sent >= 10:
                    p = openocd(args, out, [f"dump_image block{i}.bin 0x08000000 32768"
                                           for i in range(args.reads)])
                if now >= next_send:
                    uart.write(encode(sent))
                    sent += 1
                    next_send = now + args.period_ms / 1000
                chunk = uart.read(uart.in_waiting or 1)
                all_bytes.extend(chunk)
                incoming.extend(chunk)
                while len(incoming) >= FRAME:
                    pos = incoming.find(MAGIC)
                    if pos < 0:
                        del incoming[:-1]
                        break
                    del incoming[:pos]
                    if len(incoming) < FRAME:
                        break
                    pkt = incoming[:FRAME]
                    if pkt[2] not in (2, 3) or binascii.crc_hqx(pkt[:-2], 0xffff) != int.from_bytes(pkt[-2:], "little"):
                        invalid += 1
                        del incoming[0]
                        continue
                    sequence, = struct.unpack_from("<I", pkt, 3)
                    (stream if pkt[2] == 2 else echoes).append(sequence)
                    del incoming[:FRAME]
        finally:
            if p is not None and p.poll() is None:
                p.terminate()
                p.wait(timeout=5)
            (out / "serial.raw").write_bytes(all_bytes)
    stats_proc = openocd(args, out, [f"dump_image stats.bin {args.stats} 24"])
    stats = ()
    if stats_proc.wait(timeout=15) == 0:
        stats = struct.unpack("<6I", (out / "stats.bin").read_bytes())
    blocks = [(out / f"block{i}.bin").read_bytes() for i in range(args.reads)
              if (out / f"block{i}.bin").exists()]
    digests = [hashlib.sha256(block).hexdigest() for block in blocks if len(block) == 32768]
    rates = [float(rate) for rate in re.findall(r"\(([\d.]+) KiB/s\)",
             (out / "swd.log").read_text())] if p else []
    result = dict(sent=sent, stream=len(stream), stream_gaps=sum(max(0, b-a-1) for a,b in zip(stream,stream[1:])),
                  stream_non_increasing=sum(b <= a for a,b in zip(stream,stream[1:])),
                  echo_unique=len(set(echoes) & set(range(sent))), bad_frames=invalid,
                  target_counters=stats, blocks=len(digests), hashes=sorted(set(digests)),
                  swd_median=statistics.median(rates) if rates else None, swd_rc=p.returncode if p else None)
    (out / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result), flush=True)
    if not stream or not stats or len(digests) != args.reads or len(set(digests)) > 1 or (p and p.returncode):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
