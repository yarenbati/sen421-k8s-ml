"""Preliminary Docker startup/memory profile; host-side Python standard library only.

Run from the project root: python3 scripts/profile_container.py
Creates fresh, uniquely named test containers and removes only those containers.
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import statistics
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
import uuid

REVISION = "714eb0fa89d2f80546fda750413ed43d93601a13"
TEXT = "This film was surprisingly good. " * 30
MIB = 1024 ** 2
PROFILER_VERSION = "2.0"
# Docker's streaming renderer adds CSI cursor/erase sequences even with JSON
# templates. Strip only terminal presentation; malformed JSON still fails.
ANSI_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def clean_stats_line(line):
    return ANSI_CSI.sub("", line).strip()


def command(*args, check=True, timeout=30):
    result = subprocess.run(args, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=timeout)
    if check and result.returncode:
        raise RuntimeError(f"Command failed: {args!r}\n{result.stderr[-2000:]}")
    return result


def docker(*args, **kwargs):
    return command("docker", *args, **kwargs)


def save(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def memory_mib(text):
    match = re.fullmatch(r"\s*([0-9.]+)\s*([A-Za-z]+)\s*", text)
    factors = {"b": 1, "kb": 1000, "mb": 1000**2, "gb": 1000**3,
               "kib": 1024, "mib": MIB, "gib": 1024**3, "tib": 1024**4}
    if not match or match[2].lower() not in factors:
        raise ValueError(f"Unknown Docker memory value: {text!r}")
    return float(match[1]) * factors[match[2].lower()] / MIB


class Sampler:
    def __init__(self, cid, directory, started):
        self.started, self.phase = started, "startup"
        self.rows, self.errors, self.lock = [], [], threading.Lock()
        self.closing = False
        self.control_lines, self.blank_lines = 0, 0
        self.errfile = (directory / "stats_stderr.txt").open("w", encoding="utf-8")
        self.outfile = (directory / "stats.jsonl").open("w", encoding="utf-8")
        self.rawfile = (directory / "stats_raw.jsonl").open("w", encoding="utf-8")
        self.process = subprocess.Popen(
            ["docker", "stats", "--no-trunc", "--format", "{{json .}}", cid],
            stdout=subprocess.PIPE, stderr=self.errfile, text=True,
            encoding="utf-8", errors="replace")
        self.thread = threading.Thread(target=self.read, daemon=True)
        self.thread.start()

    def set_phase(self, phase):
        with self.lock:
            self.phase = phase

    def read(self):
        for line in self.process.stdout:
            with self.lock:
                observed = {"elapsed_s": round(time.perf_counter() - self.started, 4),
                            "phase": self.phase}
            # JSON encoding preserves the original control characters as escapes.
            self.rawfile.write(json.dumps({**observed, "line": line}) + "\n")
            self.rawfile.flush()
            cleaned = clean_stats_line(line)
            if ANSI_CSI.search(line):
                self.control_lines += 1
            if not cleaned:
                self.blank_lines += 1
                continue
            try:
                raw = json.loads(cleaned)
                used, limit = raw["MemUsage"].split(" / ", 1)
                with self.lock:
                    row = {**observed, "memory_mib": memory_mib(used),
                           "limit_mib": memory_mib(limit),
                           "cpu_percent": float(raw["CPUPerc"].rstrip("%")),
                           "docker_stats": raw}
                    self.rows.append(row)
                self.outfile.write(json.dumps(row) + "\n")
                self.outfile.flush()
            except (ValueError, KeyError, TypeError) as exc:
                self.errors.append(f"{type(exc).__name__}: {exc}; raw_line={line[:180]!r}")
        if not self.closing:
            self.errors.append("Docker statistics stream ended before the measurement finished")

    def close(self):
        self.closing = True
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.thread.join(timeout=5)
        if self.thread.is_alive():
            raise RuntimeError("Docker statistics reader did not stop")
        self.outfile.close()
        self.rawfile.close()
        self.errfile.close()

    def summary(self):
        phases = {}
        for phase in ("startup", "idle", "load"):
            rows = [r for r in self.rows if r["phase"] == phase]
            phases[phase] = {"samples": len(rows), "sampled_memory_max_mib":
                             max((r["memory_mib"] for r in rows), default=None)}
        times = [r["elapsed_s"] for r in self.rows]
        return {"phases": phases, "total_samples": len(self.rows),
                "max_observed_gap_s": max((b-a for a, b in zip(times, times[1:])), default=None),
                "lines_with_terminal_controls": self.control_lines,
                "blank_or_control_only_lines_ignored": self.blank_lines,
                "parse_errors": self.errors}


def wait_ready(url, timeout):
    opener = build_opener(ProxyHandler({}))
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        try:
            with opener.open(url + "/ready", timeout=1) as response:
                body = json.load(response)
                if response.status == 200 and body.get("status") == "ready":
                    if body.get("app_version") != "v1":
                        raise RuntimeError("Unexpected application version")
                    return
        except (URLError, TimeoutError, OSError, ValueError):
            pass
        time.sleep(0.25)
    raise RuntimeError("Readiness deadline exceeded; inspect server.log")


def generate_load(url, seconds, clients, directory):
    started = time.perf_counter()
    deadline = started + seconds
    payload = json.dumps({"text": TEXT}).encode("utf-8")

    def worker(index):
        opener, rows = build_opener(ProxyHandler({})), []
        while time.perf_counter() < deadline:
            begin = time.perf_counter()
            row = {"client": index, "started_s": round(begin-started, 5),
                   "ok": False, "http_status": None}
            try:
                request = Request(url + "/predict", data=payload,
                                  headers={"Content-Type": "application/json"}, method="POST")
                with opener.open(request, timeout=30) as response:
                    row["http_status"] = response.status
                    result = json.load(response)
                if (row["http_status"] != 200 or result.get("model_revision") != REVISION
                        or result.get("app_version") != "v1"
                        or result.get("label") not in {"POSITIVE", "NEGATIVE"}
                        or not isinstance(result.get("score"), (int, float))
                        or not 0 <= result["score"] <= 1):
                    raise ValueError("Unexpected inference response")
                row["ok"] = True
            except HTTPError as exc:
                row["http_status"], row["error"] = exc.code, str(exc)
                exc.close()
            except (URLError, TimeoutError, OSError, ValueError, TypeError) as exc:
                row["error"] = str(exc)
            row["latency_ms"] = round((time.perf_counter()-begin)*1000, 3)
            rows.append(row)
        return rows

    with ThreadPoolExecutor(max_workers=clients) as pool:
        groups = list(pool.map(worker, range(clients)))
    rows = sorted((r for group in groups for r in group), key=lambda r: r["started_s"])
    with (directory / "requests.jsonl").open("w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row) + "\n")
    latencies = [r["latency_ms"] for r in rows if r["ok"]]
    return {"requested_seconds": seconds, "actual_seconds_including_drain":
            round(time.perf_counter()-started, 3), "clients": clients,
            "requests": len(rows), "errors": sum(not r["ok"] for r in rows),
            "success_latency_median_ms": statistics.median(latencies) if latencies else None,
            "success_latency_max_ms": max(latencies, default=None)}


def read_cgroup(cid, filename, directory, suffix):
    result = docker("exec", cid, "cat", "/sys/fs/cgroup/" + filename, check=False)
    (directory / (filename.replace(".", "_") + suffix + ".txt")).write_text(
        result.stdout if result.returncode == 0 else result.stderr, encoding="utf-8")
    if result.returncode:
        return None
    if filename == "memory.peak":
        return int(result.stdout.strip())
    return {key: int(value) for key, value in
            (line.split() for line in result.stdout.splitlines() if line.strip())}


def run_once(args, image_id, number, session):
    directory = session / f"run_{number:02d}"
    directory.mkdir()
    name = f"sen421-profile-{session.name[-8:]}-{number}"
    result = {"run": number, "container_name": name, "valid": False}
    cid, sampler = None, None
    try:
        cid = docker("create", "--name", name, "--label", "sen421.purpose=memory-profile",
                     "--cpus=1", "--memory=1536m", "--memory-swap=1536m",
                     "-p", f"127.0.0.1:{args.port}:8000", image_id).stdout.strip()
        if not re.fullmatch(r"[0-9a-f]{64}", cid):
            raise RuntimeError("Unexpected created container ID")
        result["container_id"] = cid
        created = json.loads(docker("inspect", cid).stdout)[0]
        result["configuration"] = {"image": created["Image"], "user": created["Config"]["User"],
            "nano_cpus": created["HostConfig"]["NanoCpus"],
            "memory_bytes": created["HostConfig"]["Memory"],
            "memory_swap_bytes": created["HostConfig"]["MemorySwap"]}
        started = time.perf_counter()
        docker("start", cid)
        sampler = Sampler(cid, directory, started)
        url = f"http://127.0.0.1:{args.port}"
        wait_ready(url, args.ready_timeout)
        result["start_command_to_first_ready_s"] = round(time.perf_counter()-started, 4)
        sampler.set_phase("idle")
        time.sleep(args.idle_seconds)
        cpu_before = read_cgroup(cid, "cpu.stat", directory, "_before_load")
        sampler.set_phase("load")
        result["load"] = generate_load(url, args.load_seconds, args.clients, directory)
        sampler.set_phase("final_probes")
        peak = read_cgroup(cid, "memory.peak", directory, "_after_load")
        cpu_after = read_cgroup(cid, "cpu.stat", directory, "_after_load")
        events = read_cgroup(cid, "memory.events", directory, "_after_load")
        result["cgroup_lifetime_peak_mib_including_probes"] = peak / MIB if peak is not None else None
        result["memory_events"] = events
        result["cpu_counter_delta"] = ({key: cpu_after[key]-cpu_before[key]
                                        for key in cpu_before if key in cpu_after}
                                       if cpu_before is not None and cpu_after is not None else None)
        state = json.loads(docker("inspect", cid).stdout)[0]["State"]
        result["state_before_stop"] = state
        result["valid"] = (state["Running"] and not state.get("OOMKilled", False)
                           and result["load"]["requests"] > 0 and result["load"]["errors"] == 0
                           and (events is None or events.get("oom_kill", 0) == 0))
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        cleanup_errors = []
        if sampler is not None:
            try:
                sampler.close()
                result["sampling"] = sampler.summary()
                if sampler.errors or any(result["sampling"]["phases"][p]["samples"] == 0
                                         for p in ("idle", "load")):
                    result["valid"] = False
            except Exception as exc:
                cleanup_errors.append(f"Statistics cleanup: {exc}")
                result["valid"] = False
        if cid is not None and re.fullmatch(r"[0-9a-f]{64}", cid):
            try:
                logs = docker("logs", cid, check=False)
                (directory / "server.log").write_text(logs.stdout + logs.stderr, encoding="utf-8")
                docker("stop", "--time", "10", cid, check=False)
                final = docker("inspect", cid, check=False)
                if final.returncode == 0:
                    result["state_after_stop"] = json.loads(final.stdout)[0]["State"]
            except Exception as exc:
                cleanup_errors.append(f"Container logs/stop: {exc}")
            finally:
                try:
                    removed = docker("rm", "--force", cid, check=False)
                    result["container_removed"] = removed.returncode == 0
                    if removed.returncode:
                        cleanup_errors.append(removed.stderr[-1000:])
                except Exception as exc:
                    cleanup_errors.append(f"Container removal: {exc}")
                    result["container_removed"] = False
        if cleanup_errors:
            result["cleanup_errors"] = cleanup_errors
            result["valid"] = False
        save(directory / "summary.json", result)
    return result


def aggregate(runs, key):
    values = [r[key] for r in runs if r.get("valid") and r.get(key) is not None]
    return {"n": len(values), "mean": statistics.mean(values) if values else None,
            "sample_stdev": statistics.stdev(values) if len(values) > 1 else None,
            "min": min(values, default=None), "max": max(values, default=None)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="sen421-ml:v1")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--clients", type=int, default=4)
    parser.add_argument("--load-seconds", type=float, default=30)
    parser.add_argument("--idle-seconds", type=float, default=5)
    parser.add_argument("--ready-timeout", type=float, default=120)
    parser.add_argument("--port", type=int, default=18080)
    parser.add_argument("--output", type=Path, default=Path("results/preliminary/container_profile"))
    args = parser.parse_args()
    if (not 1 <= args.runs <= 10 or not 1 <= args.clients <= 16
            or args.load_seconds <= 0 or args.idle_seconds <= 0
            or args.ready_timeout <= 0 or not 1024 <= args.port <= 65535):
        parser.error("Use 1-10 runs, 1-16 clients, positive times, and port 1024-65535")
    info = json.loads(docker("info", "--format", "{{json .}}").stdout)
    existing = docker("ps", "--filter", "name=^/sen421-api$", "--format", "{{.Names}}").stdout.strip()
    if existing:
        raise RuntimeError("First stop the existing API: docker stop sen421-api")
    image_id = docker("image", "inspect", args.image, "--format", "{{.Id}}").stdout.strip()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    session = args.output / stamp
    session.mkdir(parents=True, exist_ok=False)
    git = command("git", "rev-parse", "HEAD", check=False)
    status = command("git", "status", "--porcelain", check=False)
    metadata = {"created_utc": datetime.now(timezone.utc).isoformat(),
        "profiler_version": PROFILER_VERSION,
        "image_tag": args.image, "image_id": image_id,
        "git_commit": git.stdout.strip() if git.returncode == 0 else None,
        "git_status_porcelain": status.stdout,
        "profiler_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "host_python": sys.version, "arguments": {k: str(v) if isinstance(v, Path) else v
                                                  for k, v in vars(args).items()},
        "docker": {k: info.get(k) for k in ("ServerVersion", "KernelVersion", "OSType",
                   "Architecture", "NCPU", "MemTotal", "CgroupVersion")},
        "workload": {"text": TEXT, "max_tokens_in_application": 128,
                     "model_revision": REVISION, "pattern": "closed_loop_no_think_time"},
        "limitations": ["Preliminary one-container profile; not final Kubernetes results.",
            "Fresh processes reuse host filesystem cache; image pull and create are excluded from startup timing.",
            "CLI memory samples are rounded and phase attribution uses observation time.",
            "cgroup peak includes file cache, kernel memory, and small docker exec probes.",
            "The host-side load generator and Docker share the same computer."]}
    save(session / "metadata.json", metadata)
    print(f"Profiler version: {PROFILER_VERSION}", flush=True)
    print(f"Results: {session.resolve()}", flush=True)
    runs = []
    try:
        for number in range(1, args.runs+1):
            print(f"Run {number}/{args.runs}: fresh container, startup, idle, load...", flush=True)
            result = run_once(args, image_id, number, session)
            runs.append(result)
            save(session / "summary.json", {"complete": False, "runs": runs})
            print(f"Run {number}: valid={result['valid']}; ready_s="
                  f"{result.get('start_command_to_first_ready_s')}; cgroup_peak_mib="
                  f"{result.get('cgroup_lifetime_peak_mib_including_probes')}; "
                  f"requests={result.get('load', {}).get('requests')}; "
                  f"errors={result.get('load', {}).get('errors')}", flush=True)
            if not result["valid"]:
                print(f"Stopped after an invalid run. Inspect {session / f'run_{number:02d}' / 'summary.json'}")
                break
    finally:
        summary = {"complete": len(runs) == args.runs and all(r["valid"] for r in runs),
                   "runs": runs, "startup_s": aggregate(runs, "start_command_to_first_ready_s"),
                   "cgroup_lifetime_peak_mib": aggregate(runs, "cgroup_lifetime_peak_mib_including_probes")}
        save(session / "summary.json", summary)
    print(json.dumps({"complete": summary["complete"], "startup_s": summary["startup_s"],
                      "cgroup_lifetime_peak_mib": summary["cgroup_lifetime_peak_mib"],
                      "summary_file": str((session / 'summary.json').resolve())}, indent=2))
    return 0 if summary["complete"] else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("Interrupted. Inspect saved results and any container cleanup messages.", file=sys.stderr)
        raise SystemExit(130)
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
