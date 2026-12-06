"""CPU per process inside the container while a session runs.

    docker compose exec agent python -m app.diag.proc_cpu --seconds 180

Samples /proc once a second and prints, per process: role, average and peak
CPU% (100% = one core) and CPU seconds used. Roles: worker (main), agent job
(LiveKit job/idle processes), video (crm-view publisher), chromium, driver
(Playwright's node), other. Linux only; reads nothing but /proc.
"""
from __future__ import annotations

import argparse
import json
import os
import time

HZ = os.sysconf("SC_CLK_TCK")


def role(cmd: str) -> str:
    if "app.voice.video_process" in cmd:
        return "video"
    if "app.diag" in cmd:
        return "diag"
    if "app.voice.worker" in cmd:
        return "worker"
    if "multiprocessing" in cmd or "livekit" in cmd and "python" in cmd:
        return "agent job"
    if "chrom" in cmd or "headless_shell" in cmd:
        return "chromium"
    if "node" in cmd and "playwright" in cmd:
        return "driver"
    return "other"


def snapshot() -> dict[int, tuple[float, str]]:
    out = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/stat") as f:
                fields = f.read().rsplit(")", 1)[1].split()
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode(errors="ignore").strip()
        except OSError:
            continue
        out[int(pid)] = ((int(fields[11]) + int(fields[12])) / HZ, cmd)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=120)
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--json", action="store_true", help="print one JSON summary instead of a table")
    a = ap.parse_args()
    prev, t_prev = snapshot(), time.monotonic()
    stats: dict[int, dict] = {}
    end = t_prev + a.seconds
    while time.monotonic() < end:
        time.sleep(a.interval)
        cur, t = snapshot(), time.monotonic()
        dt = t - t_prev
        for pid, (cpu, cmd) in cur.items():
            if pid not in prev or pid == os.getpid():
                continue
            pct = 100 * (cpu - prev[pid][0]) / dt
            s = stats.setdefault(pid, {"role": role(cmd), "cmd": cmd[:70], "samples": [], "cpu_s": 0.0})
            s["samples"].append(pct)
            s["cpu_s"] += cpu - prev[pid][0]
        prev, t_prev = cur, t
    rows = []
    for pid, s in stats.items():
        if not s["cpu_s"]:
            continue
        n = len(s["samples"])
        rows.append({"pid": pid, "role": s["role"], "avg_pct": round(s["cpu_s"] / (n * a.interval) * 100, 1),
                     "peak_pct": round(max(s["samples"]), 1), "cpu_s": round(s["cpu_s"], 1), "cmd": s["cmd"]})
    rows.sort(key=lambda r: -r["cpu_s"])
    by_role: dict[str, float] = {}
    for r in rows:
        by_role[r["role"]] = round(by_role.get(r["role"], 0) + r["cpu_s"], 1)
    if a.json:
        print(json.dumps({"seconds": a.seconds, "by_role_cpu_s": by_role, "processes": rows[:15]}))
        return
    print(f"{'pid':>7} {'role':<10} {'avg%':>6} {'peak%':>6} {'cpu s':>7}  command")
    for r in rows[:15]:
        print(f"{r['pid']:>7} {r['role']:<10} {r['avg_pct']:>6} {r['peak_pct']:>6} {r['cpu_s']:>7}  {r['cmd']}")
    print("CPU seconds by role:", by_role)


if __name__ == "__main__":
    main()
