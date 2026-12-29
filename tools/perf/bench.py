#!/usr/bin/env python3
"""Performance bench for the ESP-NOW_DAP wireless bridge (Plan_v3 T1.1).

One command per case, producing the metrics defined in `docs/archive/v1/perf.md` §1 (D1):

  rtt               one 64 B DAP round trip        -> microseconds
  bulk-read         dump_image <len> bytes         -> KiB/s (real bytes)
  bulk-write-ram    load_image <len> bytes to RAM  -> KiB/s (real bytes)
  flash-program     program <elf> verify reset     -> seconds end to end

Every case records a parameter snapshot (git HEAD, sdkconfig key items, board
ids, toolchain), the raw samples, n/min/p50/mean/p95/max, the classification of
each failure (hang vs DAP dead vs target error) and, on request, retries.
Exit 0 requires a complete first pass. Partial, failed and retry-recovered
runs, failed gates and unavailable relative baselines exit 2. Only complete
first passes can replace a baseline. Bulk rates use OpenOCD's transfer time.
The separate effective rate includes verification, recovery and retries.

This tool is not part of the firmware build and does not touch `main/` or
`components/`.

Examples
--------
  tools/perf/bench.py --check
  tools/perf/bench.py rtt --swd-khz 2000 --reps 30
  tools/perf/bench.py bulk-read --swd-khz 2000 --len 32768 --reps 5
  tools/perf/bench.py bulk-write-ram --swd-khz 2000 --len 32768 --reps 5
  tools/perf/bench.py flash-program --target f4x \
      --elf test/shaobing_gimbalchangeauthor.elf --reps 10
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import pathlib
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime

REPO = pathlib.Path(__file__).resolve().parents[2]
OPENOCD = shutil.which("openocd") or "/usr/bin/openocd"
TARGET_CFG = {"f1x": "target/stm32f1x.cfg", "f4x": "target/stm32f4x.cfg"}
DEFAULT_ADDR = {"f1x": "0x20001000", "f4x": "0x20000000"}
DEFAULT_LEN = {"f1x": 8192, "f4x": 32768}
DEFAULT_READ_ADDR = {"f1x": "0x08000000", "f4x": "0x08000000"}

HANG_KINDS = {"hang_after_target", "hang_during_program", "hang_before_target", "dap_dead"}

# Relative gate rules, applied against perf_out/baseline.json (--save-baseline).
# Absolute floors come from docs/archive/v1/perf.md §4 (Plan_v3 T4.1); they are written
# here as data so the tool and the doc cannot drift apart silently.
GATE_RULES = {
    "rtt": {"metric": "p99", "op": "<=", "factor": 0.8,
            "abs": 2100.0},
    "bulk-read": {"metric": "p50", "op": ">=", "factor": 1.3,
                  "abs": None},
    "bulk-write-ram": {"metric": "p50", "op": ">=", "factor": 1.3,
                       "abs": None},
    "flash-program": {"metric": "p50", "op": "<=", "factor": None,
                      "abs": 4.5},
}
BASELINE = "perf_out/baseline.json"

RE_DUMP = re.compile(r"dumped (\d+) bytes in (\d+(?:\.\d+)?)s \((\d+(?:\.\d+)?) KiB/s\)")
RE_LOAD = re.compile(r"downloaded (\d+) bytes in (\d+(?:\.\d+)?)s \((\d+(?:\.\d+)?) KiB/s\)")
RE_RTT = re.compile(r"(?m)^\s*RTT_US=(\d+)\s*$")
RE_WROTE = re.compile(r"wrote (\d+) bytes from file .* in (\d+(?:\.\d+)?)s \((\d+(?:\.\d+)?) KiB/s\)")
RE_VERIFIED = re.compile(r"verified (\d+) bytes in (\d+(?:\.\d+)?)s \((\d+(?:\.\d+)?) KiB/s\)")


# --------------------------------------------------------------------------- #
# process helpers
# --------------------------------------------------------------------------- #

def run_oc(arglist: list[str], timeout: float, dry_run: bool = False) -> dict:
    """Run one openocd invocation; always returns a dict, never raises."""
    cmd = [OPENOCD] + arglist
    if dry_run:
        return {"cmd": cmd, "rc": None, "out": "", "wall_s": 0.0,
                "timed_out": False, "dry_run": True}

    t0 = time.monotonic()
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, errors="replace")
    except OSError as exc:
        return {"cmd": cmd, "rc": None, "out": str(exc), "wall_s": time.monotonic() - t0,
                "timed_out": False, "dry_run": False}
    timed_out = False
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
    wall = time.monotonic() - t0
    return {"cmd": cmd, "rc": proc.returncode, "out": out or "",
            "wall_s": round(wall, 3), "timed_out": timed_out,
            "dry_run": False}


def classify(run: dict) -> str:
    """Turn one openocd run into a status word (ok / hang / error kinds)."""
    out = run["out"]
    if run["timed_out"]:
        if "Programming Started" in out and "Programming Finished" not in out:
            return "hang_during_program"
        return "hang_after_target" if "TARGET_OK" in out else "hang_before_target"
    if "CMSIS-DAP command CMD_INFO failed" in out:
        return "dap_dead"
    if "unable to find a matching CMSIS-DAP device" in out \
            or "could not open device" in out:
        return "dap_dead"
    if "Pipe error" in out:
        return "pipe_error"
    if "failed erasing sectors" in out:
        return "target_error_erase"
    if "error executing stm32x flash" in out or "flash write failed" in out:
        return "target_error_write"
    if "timeout waiting for algorithm" in out:
        return "algorithm_timeout"
    if "Error: Error setting register" in out:
        return "swd_margin_error"
    if re.search(r"(?i)verify failed|verification failed|verify error|verify mismatch", out):
        return "verify_failed"
    if run["rc"] != 0 or re.search(r"(?m)^\s*Error\s*:", out):
        return "error"
    return "ok"


def openocd_args(args) -> list[str]:
    """Interface/target selection plus the knobs that must precede `init`."""
    out = ["-f", "interface/cmsis-dap.cfg", "-f", TARGET_CFG[args.target]]
    if getattr(args, "adapter_serial", None):
        out += ["-c", f"adapter serial {args.adapter_serial}"]
    if getattr(args, "vid_pid", None):
        out += ["-c", f"cmsis_dap_vid_pid {args.vid_pid}"]
    out += ["-c", f"adapter speed {args.swd_khz}"]
    return out


def with_script(args, script: list[str]) -> list[str]:
    out = openocd_args(args)
    for line in script:
        out += ["-c", line]
    return out


# --------------------------------------------------------------------------- #
# snapshot / helpers
# --------------------------------------------------------------------------- #

def sh(cmd: list[str], timeout: float = 10) -> str:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (p.stdout + p.stderr).strip()
    except Exception as exc:  # noqa: BLE001 - snapshot must never fail the run
        return f"<{type(exc).__name__}: {exc}>"


def sdkconfig_keys() -> dict:
    """A few Kconfig values that change the measured numbers.

    Every `sdkconfig.r_*` that exists on disk is recorded, so an A/B run with
    a non-default slave variant (slave_s3, slave_c3, *_ch11, ...) cannot be
    silently mislabelled as the default host/slave_c6 pair.
    """
    keys = ["CONFIG_IDF_TARGET=", "CONFIG_BRIDGE_ROLE_", "CONFIG_WLINK_CHANNEL=",
            "CONFIG_WLINK_TX_RATE_", "CONFIG_WLINK_ADAPTIVE=", "CONFIG_WLINK_STATS=",
            "CONFIG_WLINK_PEER_WAIT_MS=", "CONFIG_WLINK_PEER_TIMEOUT_MS=", "CONFIG_WLINK_SWD_TIMEOUT_MS=",
            "CONFIG_WLINK_SWD_RETRIES=", "CONFIG_WLINK_SWD_VERBOSE_LOG=",
            "CONFIG_COMPILER_OPTIMIZATION_", "CONFIG_LOG_DEFAULT_LEVEL="]
    found = {}
    for path in sorted(REPO.glob("sdkconfig.r_*")):
        if not path.is_file():
            continue
        vals = []
        for line in path.read_text(errors="replace").splitlines():
            if line.startswith("#"):
                continue
            if any(line.startswith(k) for k in keys):
                vals.append(line.strip())
        found[path.name.replace("sdkconfig.r_", "")] = sorted(vals)
    return found


def boards() -> dict:
    usb = [l.strip() for l in sh(["lsusb"]).splitlines()
           if "303a:1002" in l or "1a86:55d3" in l]
    by_id = {}
    by_id_dir = pathlib.Path("/dev/serial/by-id")
    if by_id_dir.is_dir():
        for link in sorted(by_id_dir.iterdir()):
            by_id[link.name] = os.path.realpath(link)
    return {"usb_matches": usb, "serial_by_id": by_id}


BY_ID_DIR = pathlib.Path("/dev/serial/by-id")


def resolve_serial(spec: str) -> str:
    """Map a console spec to a stable /dev/serial/by-id path.

    The ttyACM numbers change with every enumeration, so accept any of: a full
    path, the by-id link name, a fragment of that name, or a tty name (looked up
    through the by-id links) and hand back the symlink whenever one matches.
    """
    if not spec:
        return spec

    links = {}
    if BY_ID_DIR.is_dir():
        for link in sorted(BY_ID_DIR.iterdir()):
            links[link.name] = os.path.realpath(link)

    # Prefer a stable by-id link even when the caller passed /dev/ttyACM0:
    # tty numbers change on every enumeration, so the symlink is the provenance
    # we actually want in the JSON.
    if spec in links:
        return str(BY_ID_DIR / spec)
    for name in links:
        if spec in name:
            return str(BY_ID_DIR / name)

    if spec.startswith("tty"):
        wanted = os.path.realpath(f"/dev/{spec}")
        for name, real in links.items():
            if real == wanted:
                return str(BY_ID_DIR / name)

    return spec


def sha256_of(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot(args) -> dict:
    elf = pathlib.Path(args.elf) if args.elf else None
    if elf and not elf.is_absolute():
        elf = REPO / elf
    info = {
        "when": datetime.now().astimezone().isoformat(timespec="seconds"),
        "repo": str(REPO),
        "git_head": sh(["git", "-C", str(REPO), "rev-parse", "HEAD"]),
        "git_describe": sh(["git", "-C", str(REPO), "describe", "--tags", "--always"]),
        "git_dirty": sh(["git", "-C", str(REPO), "status", "--porcelain",
                         "--untracked-files=no"]),
        "openocd": sh([OPENOCD, "--version"]).splitlines()[:1],
        "python": f"{sys.version.split()[0]} ({sys.executable})",
        "uname": sh(["uname", "-smr"]),
        "target_cfg": TARGET_CFG[args.target],
        "swd_khz": args.swd_khz,
        "boards": boards(),
        "sdkconfig": sdkconfig_keys(),
        "elf": None,
    }
    if elf and elf.exists():
        info["elf"] = {"path": str(elf.relative_to(REPO)) if elf.is_relative_to(REPO) else str(elf),
                       "bytes": elf.stat().st_size, "sha256": sha256_of(elf)}
    return info


def percentile(ordered: list[float], q: float) -> float:
    """Nearest-rank-ish percentile; q in [0, 1]. ordered must be sorted."""
    if not ordered:
        raise ValueError("empty sample list")
    idx = int(round(q * (len(ordered) - 1)))
    return ordered[max(0, min(len(ordered) - 1, idx))]


def stats(values: list[float]) -> dict:
    if not values:
        return {"n": 0}
    ordered = sorted(values)
    return {
        "n": len(values),
        "min": round(ordered[0], 3),
        "p50": round(statistics.median(ordered), 3),
        "mean": round(statistics.fmean(ordered), 3),
        "p95": round(percentile(ordered, 0.95), 3),
        "p99": round(percentile(ordered, 0.99), 3),
        "max": round(ordered[-1], 3),
    }


def pulse_rts(port: str, seconds: float = 0.02) -> str:
    """Reset the host board through its console CH340 (no DTR/RTS default pull)."""
    try:
        import serial  # pyserial, provided by the conda env
    except ImportError:
        return "no pyserial"
    try:
        with serial.Serial(port, 115200, timeout=1) as ser:
            ser.dtr = False
            ser.rts = True
            time.sleep(seconds)
            ser.rts = False
        return f"rts pulse on {port}"
    except Exception as exc:  # noqa: BLE001
        return f"rts pulse failed: {type(exc).__name__}: {exc}"


# --------------------------------------------------------------------------- #
# cases
# --------------------------------------------------------------------------- #

def _rtt_script(args) -> list[str]:
    script = ["init", "halt"]
    script.append('puts "TARGET_OK"')
    interval = f'if {{$i > 0}} {{sleep {args.interval_ms}}}; ' if args.interval_ms else ''
    script.append(f'for {{set i 0}} {{$i < {args.reps}}} {{incr i}} {{'
                  f' {interval}puts "RTT_US=[lindex [time {{mdw {args.addr} 1}} 1] 0]" }}')
    script += ["shutdown"]
    return script


def case_rtt(args) -> dict:
    return _run_single_session(args, "rtt", _rtt_script(args), [RE_RTT])


def case_bulk_read(args) -> dict:
    with tempfile.TemporaryDirectory(prefix="bench-") as folder:
        dumps = [pathlib.Path(folder) / f"{i}.bin" for i in range(args.reps)]
        script = ["init", "halt", 'puts "TARGET_OK"']
        script += [f"dump_image {{{path}}} {args.addr} {args.len}" for path in dumps]
        if len(dumps) == 1 and not args.expect_sha256:
            script.append(f"verify_image {{{dumps[0]}}} {args.addr} bin")
        script.append("shutdown")
        return _run_single_session(args, "bulk-read", script, [RE_DUMP],
                                   dumps=dumps, expected=args.expect_sha256)


def case_bulk_write_ram(args) -> dict:
    with tempfile.TemporaryDirectory(prefix="bench-") as folder:
        payload = pathlib.Path(folder) / "payload.bin"
        payload.write_bytes(bytes((i * 7 + 13) & 0xFF for i in range(args.len)))
        script = ["init", "halt", 'puts "TARGET_OK"']
        for _ in range(args.reps):
            script += [f"load_image {{{payload}}} {args.addr} bin",
                       f"verify_image {{{payload}}} {args.addr} bin"]
        script.append("shutdown")
        return _run_single_session(args, "bulk-write-ram", script, [RE_LOAD])


def _recover(args, entry: dict) -> None:
    if args.recover and args.host_console and entry["status"] in HANG_KINDS:
        entry["recover"] = pulse_rts(args.host_console)
        time.sleep(3)


def _result(case: str, requested: int, runs: list[dict], samples: list[float]) -> dict:
    # Retrying RTT or bulk restarts the entire session. Flash repetitions
    # each use an independent process and have independent retry budgets.
    failures = [r for r in runs if r["status"] != "ok"]
    first = sum(r["attempt"] == 1 and r["status"] == "ok" for r in runs)
    final = len(runs) - len(failures)
    total = requested if case == "flash-program" else 1
    if len(samples) == requested:
        status = "recovered" if failures else "complete"
    elif samples or any(0 < r.get("samples", 0) < requested for r in runs):
        status = "partial"
    else:
        status = "failed"
    streak = longest = 0
    for run in runs:
        streak = 0 if run["status"] == "ok" else streak + 1
        longest = max(streak, longest)
    return {"case": case, "status": status, "samples": samples, "ok": len(samples),
            "requested": requested, "runs": runs, "failures": failures,
            "attempts": len(runs), "longest_failed_attempts": longest,
            "sessions": {"first_ok": first, "final_ok": final, "requested": total,
                         "first_rate": first / total, "final_rate": final / total}}


def case_flash_program(args) -> dict:
    elf = REPO / args.elf
    runs, samples = [], []
    for rep in range(1, args.reps + 1):
        for attempt in range(1, args.retries + 2):
            script = ["init", f"program {{{elf}}} verify reset", "shutdown"]
            run = run_oc(with_script(args, script), args.timeout, args.dry_run)
            kind = classify(run)
            if kind == "ok" and not re.search(r"Programming Finished.*Verified OK",
                                              run["out"], re.DOTALL):
                kind = "missing_verification"
            entry = {"rep": rep, "attempt": attempt, "status": kind,
                     "wall_s": run["wall_s"], "rc": run["rc"], "timed_out": run["timed_out"]}
            for name, pattern in (("write", RE_WROTE), ("verify", RE_VERIFIED)):
                match = pattern.search(run["out"])
                if match:
                    entry[f"{name}_kibs"] = float(match.group(3))
                    entry[f"{name}_s"] = float(match.group(2))
                    entry[f"{name}_bytes"] = int(match.group(1))
            runs.append(entry)
            print(f"[flash {rep}/{args.reps}] attempt {attempt}: {kind} "
                  f"wall={run['wall_s']}s", file=sys.stderr, flush=True)
            if kind == "ok":
                samples.append(run["wall_s"])
                break
            entry["detail"] = run["out"][-600:]
            if attempt <= args.retries or rep < args.reps:
                _recover(args, entry)
    return _result("flash-program", args.reps, runs, samples)


def _check_readback(dumps: list[pathlib.Path], size: int, expected: str | None,
                    entry: dict) -> str:
    digests = entry["sha256"] = []
    for path in dumps:
        if not path.is_file() or path.stat().st_size != size:
            return "bad_dump_length"
        digests.append(sha256_of(path))
    reference = expected or digests[0]
    if any(digest != reference for digest in digests):
        return "verify_failed"
    entry["verification"] = ("expected_sha256" if expected else
                             "repeat" if len(dumps) > 1 else "verify_image")
    return "ok"


def _run_single_session(args, case: str, script: list[str], patterns: list[re.Pattern],
                        *, dumps=None, expected=None) -> dict:
    """Use only a complete attempt for statistics. Retain diagnostic samples
    from failed attempts separately, even if a later attempt succeeds."""
    runs = []
    samples = []
    for attempt in range(1, args.retries + 2):
        for path in dumps or ():
            path.unlink(missing_ok=True)  # Never reuse a previous attempt's file.
        run = run_oc(with_script(args, script), args.timeout, args.dry_run)
        out = run["out"]
        kind = classify(run)
        matches = [m for pat in patterns for m in pat.finditer(out)]
        values = [float(m.group(1 if case == "rtt" else 3)) for m in matches]
        entry = {"attempt": attempt, "rc": run["rc"], "timed_out": run["timed_out"],
                 "wall_s": run["wall_s"], "samples": len(values)}
        if kind == "ok":
            if "TARGET_OK" not in out:
                kind = "target_not_ready"
            elif len(values) != args.reps:
                kind = "sample_count"
            elif not all(math.isfinite(v) and v > 0 for v in values):
                kind = "invalid_sample"
            elif case != "rtt" and any(int(m.group(1)) != args.len for m in matches):
                kind = "bad_byte_count"
            elif case == "bulk-read":
                kind = _check_readback(dumps, args.len, expected, entry) if dumps else "missing_dump"
            if kind == "ok" and (case == "bulk-write-ram" or entry.get("verification") == "verify_image"):
                verified = [int(m.group(1)) for m in RE_VERIFIED.finditer(out)]
                if verified != [args.len] * args.reps:
                    kind = "missing_verification"
        entry["status"] = kind
        runs.append(entry)
        print(f"[{case}] attempt {attempt}: {kind} {len(values)}/{args.reps} "
              f"wall={run['wall_s']}s", file=sys.stderr, flush=True)
        if kind == "ok":
            samples = values
            break
        entry["detail"] = out[-600:]
        entry["observed"] = [v for v in values if math.isfinite(v)]
        if attempt <= args.retries:
            _recover(args, entry)
    return _result(case, args.reps, runs, samples)


# --------------------------------------------------------------------------- #
# output
# --------------------------------------------------------------------------- #

def summarise(result: dict) -> dict:
    unit = {"rtt": "us", "bulk-read": "KiB/s", "bulk-write-ram": "KiB/s",
            "flash-program": "s"}[result["case"]]
    result["unit"] = unit
    st = stats(result["samples"])
    result["stats"] = st
    return result


def write_outputs(result: dict, snapshot_data: dict, args, started: float) -> dict:
    elapsed = time.monotonic() - started
    payload = {**result, "started": snapshot_data["when"],
               "duration_s": round(elapsed, 6), "params": vars(args), "snapshot": snapshot_data}
    if result["case"] in ("bulk-read", "bulk-write-ram"):
        verified = result["ok"] * args.len
        payload["verified_bytes"] = verified
        payload["effective_kibs"] = round(verified / 1024 / elapsed, 3) if elapsed else None
    if args.gate:
        payload["gate"] = [
            {"name": name, "status": "NO_BASELINE" if ok is None else "PASS" if ok else "FAIL",
             "detail": detail}
            for name, ok, detail in gate_report(payload, load_baseline())
        ]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    out_dir = REPO / args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    base = out_dir / f"{stamp}-{result['case']}"
    json_path, md_path = base.with_suffix(".json"), base.with_suffix(".md")
    json_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    md_path.write_text(render_markdown(payload), encoding="utf-8")
    print(f"\nJSON: {json_path}\nMD  : {md_path}")
    return payload


def render_markdown(payload: dict) -> str:
    st, unit = payload["stats"], payload["unit"]
    s = payload["snapshot"]
    lines = [f"# bench · {payload['case']}", "",
             f"- when: `{payload['started']}`",
             f"- duration: {payload['duration_s']} s",
             f"- git: `{s.get('git_head', '?')[:12]}`"
             + (" (dirty)" if s.get("git_dirty") else ""),
             f"- openocd: `{(s.get('openocd') or ['?'])[0]}`",
             f"- target: `{s.get('target_cfg')}` @ {s.get('swd_khz')} kHz",
             f"- params: `{json.dumps(payload['params'], ensure_ascii=False)}`", ""]
    if st.get("n"):
        lines += ["| n | min | p50 | mean | p95 | p99 | max | unit |",
                  "|---|---|---|---|---|---|---|---|",
                  f"| {st['n']} | {st['min']} | {st['p50']} | {st['mean']} | "
                  f"{st['p95']} | {st.get('p99')} | {st['max']} | {unit} |", ""]
    else:
        lines += ["_no samples_", ""]
    sessions = payload["sessions"]
    lines += [f"- Outcome **{payload['status']}**",
              f"- Accepted samples {payload['ok']}/{payload['requested']}",
              f"- First-pass sessions {sessions['first_ok']}/{sessions['requested']} "
              f"({sessions['first_rate']:.1%})",
              f"- Final sessions {sessions['final_ok']}/{sessions['requested']} "
              f"({sessions['final_rate']:.1%})",
              f"- Longest run of failed attempts {payload['longest_failed_attempts']}"]
    if "verified_bytes" in payload:
        lines.append(f"- Verified {payload['verified_bytes']} bytes, "
                     f"{payload['effective_kibs']} KiB/s including retries and verification")
    for check in payload.get("gate", []):
        lines.append(f"- **{check['status']}** {check['name']} ({check['detail']})")
    lines += ["", "| rep | attempt | status | wall s | rc | samples |",
              "|---|---|---|---|---|---|"]
    for r in payload["runs"]:
        lines.append(f"| {r.get('rep', 1)} | {r['attempt']} | `{r['status']}` | "
                     f"{r['wall_s']} | {r['rc']} | {r.get('samples', '-')} |")
    lines.append("")
    fails = payload.get("failures") or []
    if fails:
        kinds = {}
        for f in fails:
            kinds[f.get("status", "?")] = kinds.get(f.get("status", "?"), 0) + 1
        lines += [f"failures: {kinds}", ""]
    elf = s.get("elf")
    if elf:
        lines += [f"- elf: `{elf['path']}` {elf['bytes']} B sha256 `{elf['sha256'][:16]}…`", ""]
    sdk = s.get("sdkconfig") or {}
    for variant, vals in sdk.items():
        lines.append(f"- `sdkconfig.r_{variant}`: " + ", ".join(f"`{v}`" for v in vals))
    return "\n".join(lines) + "\n"


def do_check(args) -> int:
    snap = snapshot(args)
    print("== environment ==")
    for key in ("git_head", "git_describe", "openocd", "python", "uname", "target_cfg", "swd_khz"):
        print(f"{key:12s} {snap[key]}")
    print("== boards ==")
    usb = snap["boards"]["usb_matches"]
    dap = [line for line in usb if "303a:1002" in line]
    console = [line for line in usb if "1a86:55d3" in line]
    for line in usb:
        print(" ", line)
    for name, real in snap["boards"]["serial_by_id"].items():
        print(f"  {name} -> {real}")
    if not dap:
        print("== verdict == no CMSIS-DAP (303a:1002) attached")
        return 1
    if not pathlib.Path(OPENOCD).exists():
        print("== verdict == MISSING openocd")
        return 1
    if not console:
        print("== verdict == DAP ready, but no host console CH340 (1a86:55d3) -- "
              "--recover will not work")
        return 0
    print("== verdict == ready")
    return 0


# --------------------------------------------------------------------------- #
# gate / baseline
# --------------------------------------------------------------------------- #

def load_baseline(*, strict=False) -> dict:
    path = REPO / BASELINE
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        return data
    except (OSError, ValueError) as exc:
        if strict:
            raise
        print(f"warning: cannot read {path}: {exc}", file=sys.stderr)
        return {}


def save_baseline(payload: dict) -> None:
    path = REPO / BASELINE
    if not _complete(payload):
        raise ValueError("incomplete measurements cannot be saved as a baseline")
    data = load_baseline(strict=True)
    data[payload["case"]] = {
        "when": payload["started"],
        "stats": payload["stats"],
        "unit": payload["unit"],
        "swd_khz": payload["snapshot"].get("swd_khz"),
        "target_cfg": payload["snapshot"].get("target_cfg"),
        "git_head": payload["snapshot"].get("git_head"),
        "params": payload.get("params", {}),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        tmp.write(json.dumps(data, indent=2) + "\n")
    pathlib.Path(tmp.name).replace(path)
    print(f"baseline updated: {path.relative_to(REPO)}")


def _complete(payload: dict) -> bool:
    count = payload.get("requested", 0)
    return (payload.get("status") == "complete" and not payload.get("failures")
            and count > 0 and count == payload.get("ok") == payload["stats"].get("n"))


def _baseline_value(payload: dict, baseline: dict, metric: str) -> float | None:
    record = baseline.get(payload["case"])
    if not isinstance(record, dict) or not isinstance(record.get("stats"), dict):
        return None
    value = record["stats"].get(metric)
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        return None
    previous = record.get("params", {})
    if not isinstance(previous, dict) or record.get("unit") != payload.get("unit"):
        return None
    if record["stats"].get("n", 0) != previous.get("reps"):
        return None
    keys = ("target", "addr", "swd_khz")
    if payload["case"].startswith("bulk-"):
        keys += ("len",)
    if any(previous.get(k) != payload["params"].get(k) for k in keys):
        return None
    if previous.get("interval_ms", 0) != payload["params"].get("interval_ms", 0):
        return None
    return value


def gate_report(payload: dict, baseline: dict) -> list[tuple[str, bool | None, str]]:
    """None means there is no comparable baseline. It never counts as a pass."""
    if not _complete(payload):
        return [("samples", False, "a complete first pass is required")]
    rule = GATE_RULES[payload["case"]]
    metric, op = rule["metric"], rule["op"]
    current = payload["stats"].get(metric)
    if not current or not math.isfinite(current) or current < 0:
        return [(metric, False, "invalid measurement")]
    checks = []
    if rule["abs"] is not None:
        limit = rule["abs"]
        checks.append((f"{metric} {op} {limit}", current <= limit if op == "<=" else current >= limit,
                       f"{metric}={current}, absolute"))
    if rule["factor"] is not None:
        base = _baseline_value(payload, baseline, metric)
        if base is None:
            checks.append((metric, None, "missing, invalid or incompatible baseline"))
        else:
            limit = base * rule["factor"]
            checks.append((f"{metric} {op} {limit:.3f}", current <= limit if op == "<=" else current >= limit,
                           f"{metric}={current}, {rule['factor']}x baseline {base}"))
    return checks


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #

def main(argv: list[str]) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--swd-khz", type=int, default=2000,
                        help="SWD clock in kHz (default 2000)")
    common.add_argument("--target", choices=sorted(TARGET_CFG), default="f4x")
    common.add_argument("--reps", type=int, default=None)
    common.add_argument("--interval-ms", type=int, default=0,
                        help="pause between RTT samples, outside the timed operation")
    common.add_argument("--expect-sha256", type=str.lower,
                        help="require this SHA-256 for every bulk-read sample")
    common.add_argument("--timeout", type=float, default=120.0,
                        help="per openocd invocation timeout (s)")
    common.add_argument("--retries", type=int, default=1,
                        help="extra attempts after a hang/error (default 1)")
    common.add_argument("--recover", action="store_true",
                        help="pulse RTS on the host console after a hang/dap_dead")
    common.add_argument("--host-console-serial", default="54E2053871",
                        help="USB serial of the host board console (looked up by-id)")
    common.add_argument("--host-console", default=None,
                        help="host console tty (default: auto from by-id)")
    common.add_argument("--adapter-serial", help="USB serial of the CMSIS-DAP interface")
    common.add_argument("--vid-pid", default="0x303a 0x1002")
    common.add_argument("--dry-run", action="store_true")
    common.add_argument("--out-dir", default="perf_out")
    common.add_argument("--gate", action="store_true",
                        help="compare this run against perf_out/baseline.json "
                             "and the absolute thresholds in GATE_RULES")
    common.add_argument("--save-baseline", action="store_true",
                        help="record this run's stats into perf_out/baseline.json")

    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="case", required=False)
    ap.add_argument("--check", action="store_true", help="print environment only")
    for name in ("rtt", "bulk-read", "bulk-write-ram", "flash-program"):
        p = sub.add_parser(name, parents=[common])
        p.add_argument("--addr", default=None)
        p.add_argument("--len", type=int, default=None)
        p.add_argument("--elf", default=None,
                       help="ELF to flash (required by flash-program)")
    args = ap.parse_args(argv)

    if getattr(args, "check", False):
        return do_check(argparse.Namespace(elf=None, target="f4x", swd_khz=2000))
    if args.case is None:
        ap.print_help()
        return 1
    if args.case == "flash-program" and not args.elf:
        ap.error("flash-program requires an explicit --elf <image.elf> "
                 "(the image sha256 is part of the provenance)")

    # defaults that depend on target / case
    defaults = {"rtt": 30, "bulk-read": 5, "bulk-write-ram": 5, "flash-program": 10}
    if args.reps is None:
        args.reps = defaults[args.case]
    if args.addr is None:
        args.addr = DEFAULT_READ_ADDR[args.target] if args.case == "rtt" \
            else DEFAULT_ADDR[args.target] if args.case == "bulk-write-ram" \
            else DEFAULT_READ_ADDR[args.target]
    if args.len is None:
        args.len = DEFAULT_LEN[args.target]
    if (args.reps <= 0 or args.len <= 0 or args.swd_khz <= 0 or args.retries < 0
            or args.timeout <= 0 or not math.isfinite(args.timeout)):
        ap.error("reps, len, swd-khz and timeout must be positive, retries must be nonnegative")
    if args.interval_ms < 0 or (args.interval_ms and args.case != "rtt"):
        ap.error("--interval-ms must be nonnegative and is only supported for rtt")
    if args.expect_sha256 is not None and (
            args.case != "bulk-read" or not re.fullmatch("[0-9a-f]{64}", args.expect_sha256)):
        ap.error("--expect-sha256 requires bulk-read and 64 hexadecimal digits")
    if args.dry_run:
        sample = {
            "rtt": _rtt_script(args),
            "bulk-read": ["init", "halt", "puts \"TARGET_OK\"",
                          f"dump_image /tmp/x.bin {args.addr} {args.len}", "shutdown"],
            "bulk-write-ram": ["init", "halt", "puts \"TARGET_OK\"",
                               f"load_image /tmp/payload.bin {args.addr} bin",
                               f"verify_image /tmp/payload.bin {args.addr} bin", "shutdown"],
            "flash-program": ["init", f"program {args.elf} verify reset", "shutdown"],
        }[args.case]
        if args.case == "bulk-read" and args.reps == 1 and not args.expect_sha256:
            sample.insert(-1, f"verify_image /tmp/x.bin {args.addr} bin")
        print("openocd " + " ".join(shlex.quote(x) for x in with_script(args, sample)))
        print(f"# reps={args.reps} timeout={args.timeout}s retries={args.retries}")
        return 0

    args.host_console = resolve_serial(args.host_console) if args.host_console else None
    if not args.host_console:
        for name, real in boards()["serial_by_id"].items():
            if args.host_console_serial in name:
                args.host_console = real

    snap = snapshot(args)
    started = time.monotonic()
    runner = {"rtt": case_rtt, "bulk-read": case_bulk_read,
              "bulk-write-ram": case_bulk_write_ram,
              "flash-program": case_flash_program}[args.case]
    result = summarise(runner(args))
    print(f"case={result['case']} unit={result['unit']} "
          f"status={result['status']} n={result['ok']}/{result['requested']} "
          f"attempts={result['attempts']}")
    sessions = result["sessions"]
    print(f"  sessions first={sessions['first_rate']:.1%} final={sessions['final_rate']:.1%} "
          f"longest failed attempts={result['longest_failed_attempts']}")
    if result["stats"].get("n"):
        st = result["stats"]
        print(f"  min={st['min']} p50={st['p50']} mean={st['mean']} "
              f"p95={st['p95']} p99={st.get('p99')} max={st['max']} "
              f"{result['unit']}")
    if result.get("failures"):
        print(f"  failures: {[f.get('status') for f in result['failures']]}")
    payload = write_outputs(result, snap, args, started)
    if "effective_kibs" in payload:
        print(f"  effective {payload['effective_kibs']} KiB/s (includes retries and verification)")
    for check in payload.get("gate", []):
        print(f"  [{check['status']}] {check['name']}: {check['detail']}")
    if not _complete(payload) or any(c["status"] != "PASS" for c in payload.get("gate", [])):
        return 2
    if args.save_baseline:
        try:
            save_baseline(payload)
        except (OSError, ValueError) as exc:
            print(f"baseline unchanged: {exc}", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
