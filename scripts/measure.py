#!/usr/bin/env python3
"""Measure the five performance targets from `02-data-and-systems.md` §7.

Runs against a live instance. Everything printed here is measured on the spot;
nothing is asserted from a spreadsheet.

    python scripts/measure.py --base-url http://localhost:8000

    | Metric                                    | Target        |
    |-------------------------------------------|---------------|
    | Fault occurrence -> localized ticket in UI | < 120 s (p95) |
    | Ingest throughput sustained                | >= 500 msg/s  |
    | Ingest burst tolerated without data loss   | 5,000 in 10 s |
    | Operator console load, incident list       | < 2 s         |
    | Restoration -> ticket auto-verified        | < 120 s       |
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import httpx


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


class Generator:
    """Produces messages the ingest filters will *accept*.

    This matters more than it looks. `seq` is monotonic per device, so a naive
    generator that reuses or interleaves sequence numbers gets almost everything
    rejected as duplicate or out-of-order - and then the throughput figure is
    measuring the rejection path, which is far cheaper than the real one. Each
    generator owns a disjoint slice of poles and advances each pole's seq by
    exactly one, so every message goes all the way through validation, dedupe,
    the state update and the archive queue.
    """

    def __init__(self, poles: list[str], start_seq: int | None = None):
        self.poles = poles
        # Seed from the wall clock so a second run against the same instance
        # does not send sequence numbers the server has already seen and get
        # them all correctly rejected as out-of-order.
        self.seq = dict.fromkeys(poles, start_seq or int(time.time()))

    def batch(self, n: int) -> list[dict]:
        now = time.time()
        out = []
        for i in range(n):
            pole = self.poles[i % len(self.poles)]
            self.seq[pole] += 1
            out.append({
                "device_id": f"KSPDB-LOAD-{pole}",
                "pole_id": pole,
                "event": "heartbeat", "energized": True,
                "ts": iso(now), "seq": self.seq[pole],
                "battery_mv": 3600, "rssi": -80, "fw": "1.4.2",
            })
        return out


def measure_console(client: httpx.Client, base: str, n: int = 20) -> dict:
    """Target: operator console incident list < 2 s."""
    times = []
    for _ in range(n):
        t0 = time.perf_counter()
        r = client.get(f"{base}/api/v1/incidents?status=open")
        r.raise_for_status()
        times.append((time.perf_counter() - t0) * 1000)
    static = None
    try:
        t0 = time.perf_counter()
        client.get(f"{base}/").raise_for_status()
        static = round((time.perf_counter() - t0) * 1000, 1)
    except Exception:
        pass
    return {
        "target": "< 2000 ms",
        "incident_list_ms": {
            "median": round(statistics.median(times), 1),
            "p95": round(sorted(times)[int(0.95 * (len(times) - 1))], 1),
            "max": round(max(times), 1),
        },
        "console_html_ms": static,
        "meets_target": max(times) < 2000,
    }


def measure_sustained(client: httpx.Client, base: str, poles: list[str],
                      seconds: int = 20, batch: int = 200,
                      concurrency: int = 4) -> dict:
    """Target: >= 500 msg/s sustained."""
    stop = time.time() + seconds
    sent = accepted = 0
    latencies: list[float] = []
    # Disjoint pole slices per worker so sequence numbers never interleave.
    slices = [poles[i::concurrency] for i in range(concurrency)]

    def worker(idx: int) -> tuple[int, int, list[float]]:
        gen = Generator(slices[idx], start_seq=int(time.time()) + idx * 1_000_000)
        s = a = 0
        lat: list[float] = []
        with httpx.Client(timeout=30) as c:
            while time.time() < stop:
                payload = gen.batch(batch)
                t0 = time.perf_counter()
                r = c.post(f"{base}/api/v1/telemetry/batch", json=payload)
                lat.append((time.perf_counter() - t0) * 1000)
                if r.status_code == 200:
                    a += r.json()["accepted"]
                s += batch
        return s, a, lat

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for s, a, lat in pool.map(worker, range(concurrency)):
            sent += s
            accepted += a
            latencies.extend(lat)
    elapsed = time.time() - t0

    return {
        "target": ">= 500 msg/s",
        "duration_s": round(elapsed, 1),
        "messages_sent": sent,
        "messages_accepted": accepted,
        "accept_rate": round(accepted / max(1, sent), 3),
        "throughput_msg_s": round(sent / elapsed, 1),
        "accepted_throughput_msg_s": round(accepted / elapsed, 1),
        "batch_post_latency_ms": {
            "median": round(statistics.median(latencies), 1),
            "p95": round(sorted(latencies)[int(0.95 * (len(latencies) - 1))], 1),
        },
        # The target is about messages the system actually processes, so it is
        # scored on the accepted rate, not on how fast we can be told "no".
        "meets_target": accepted / elapsed >= 500 and accepted / max(1, sent) > 0.95,
    }


def measure_burst(client: httpx.Client, base: str, poles: list[str],
                  total: int = 5000, window_s: int = 10) -> dict:
    """Target: 5,000 messages in 10 s with no data loss.

    "No loss" is checked two ways: every message is accounted for in the
    response (accepted or explicitly rejected with a reason), and the archive
    queue never sheds a row.
    """
    before = client.get(f"{base}/api/v1/health").json()["ingest"]
    gen = Generator(poles)
    t0 = time.perf_counter()
    sent = accepted = accounted = 0
    reasons: dict[str, int] = {}
    for chunk_start in range(0, total, 500):
        n = min(500, total - chunk_start)
        r = client.post(f"{base}/api/v1/telemetry/batch", json=gen.batch(n))
        r.raise_for_status()
        body = r.json()
        sent += n
        accepted += body["accepted"]
        accounted += body["accepted"] + body["rejected"]
        for k, v in body.get("reasons", {}).items():
            reasons[k] = reasons.get(k, 0) + v
    elapsed = time.perf_counter() - t0

    time.sleep(2)  # let the archive writer drain
    after = client.get(f"{base}/api/v1/health").json()["ingest"]
    dropped = after["archive_dropped"] - before["archive_dropped"]

    return {
        "target": "5,000 messages in 10 s, no loss",
        "messages": sent,
        "accepted": accepted,
        "elapsed_s": round(elapsed, 2),
        "effective_rate_msg_s": round(sent / elapsed, 1),
        "accounted_for": accounted,
        "unaccounted": sent - accounted,
        "archive_rows_dropped": dropped,
        "rejection_reasons": reasons,
        "archive_queue_depth_after": after["queue_depth"],
        "archive_queue_high_water_all_time": after["max_queue_depth"],
        "meets_target": (elapsed <= window_s and sent == accounted
                         and dropped == 0 and accepted == sent),
    }


def measure_detect_and_verify(client: httpx.Client, base: str,
                              trials: int = 5) -> dict:
    """Targets: fault -> ticket visible < 120 s (p95); restoration -> verified < 120 s."""
    detect, verify = [], []
    details = []
    for _ in range(trials):
        # Start from a quiet network. Overlapping trials are the reason an
        # earlier version of this harness mis-attributed incidents to faults and
        # reported phantom misses: two open tickets, and "the newest fresh one"
        # is not necessarily yours.
        client.post(f"{base}/api/v1/sim/reset")
        deadline = time.time() + 120
        while time.time() < deadline:
            h = client.get(f"{base}/api/v1/health").json()
            open_now = client.get(f"{base}/api/v1/incidents?status=open").json()["incidents"]
            # Quiet means both: no open ticket, and no pole still reporting dark.
            if not open_now and h["pole_states"].get("dark", 0) == 0:
                break
            time.sleep(1)
        time.sleep(3)

        t_fault = time.time()
        inj = client.post(f"{base}/api/v1/sim/fault/span", json={"min_downstream": 6}).json()
        fault_id = inj["fault_id"]
        truth = inj["broke"]

        inc_id = None
        while time.time() - t_fault < 150:
            open_now = client.get(f"{base}/api/v1/incidents?status=open").json()["incidents"]
            # Attribute by transformer as well as time: this is the incident for
            # the fault we just injected, not merely a recent one.
            mine = [i for i in open_now
                    if i["dt_id"] == truth["dt_id"]
                    and datetime.fromisoformat(i["detected_at"]).timestamp() >= t_fault - 1]
            if mine:
                inc_id = max(mine, key=lambda i: i["affected_pole_count"])["id"]
                break
            time.sleep(0.5)
        if inc_id is None:
            details.append({"fault": truth, "detected": False})
            client.post(f"{base}/api/v1/sim/repair/{fault_id}")
            continue
        t_detect = time.time() - t_fault
        detect.append(t_detect)
        inc = client.get(f"{base}/api/v1/incidents/{inc_id}").json()

        # --- restoration ---
        t_repair = time.time()
        client.post(f"{base}/api/v1/sim/repair/{fault_id}")
        verified = False
        while time.time() - t_repair < 150:
            row = client.get(f"{base}/api/v1/incidents/{inc_id}").json()
            if row["status"] in ("verified", "closed"):
                verified = True
                break
            time.sleep(0.5)
        t_verify = time.time() - t_repair
        if verified:
            verify.append(t_verify)

        details.append({
            "true_span": f"{truth['upstream_pole']} -> {truth['downstream_pole']}",
            "reported_span": f"{inc['span_from']} -> {inc['span_to']}",
            "exact": inc["span_from"] == truth["upstream_pole"]
                     and inc["span_to"] == truth["downstream_pole"],
            "in_corridor": any(s["from_pole"] == truth["upstream_pole"]
                               and s["to_pole"] == truth["downstream_pole"]
                               for s in inc["candidate_spans"]),
            "topology": inc["topology_source"],
            "confidence": inc["confidence"],
            "detect_s": round(t_detect, 1),
            "verify_s": round(t_verify, 1) if verified else None,
        })

    def p95(xs):
        return round(sorted(xs)[int(0.95 * (len(xs) - 1))], 1) if xs else None

    return {
        "trials": trials,
        "fault_to_ticket": {
            "target": "< 120 s p95",
            "detected": len(detect),
            "median_s": round(statistics.median(detect), 1) if detect else None,
            "p95_s": p95(detect),
            "meets_target": bool(detect) and p95(detect) < 120,
        },
        "restoration_to_verified": {
            "target": "< 120 s",
            "verified": len(verify),
            "median_s": round(statistics.median(verify), 1) if verify else None,
            "p95_s": p95(verify),
            "meets_target": bool(verify) and p95(verify) < 120,
        },
        "per_trial": details,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://localhost:8000")
    ap.add_argument("--trials", type=int, default=5)
    ap.add_argument("--sustained-seconds", type=int, default=20)
    ap.add_argument("--skip-load", action="store_true")
    args = ap.parse_args()
    base = args.base_url.rstrip("/")

    with httpx.Client(timeout=60) as client:
        health = client.get(f"{base}/api/v1/health").json()
        dt_id = client.get(f"{base}/api/v1/network/transformers").json()["transformers"][0]["dt_id"]
        poles = [p["pole_id"] for p in
                 client.get(f"{base}/api/v1/network/dt/{dt_id}").json()["poles"]][:200]

        out = {
            "measured_at": iso(time.time()),
            "base_url": base,
            "network": health["network"],
            "console": measure_console(client, base),
            "detection_and_restoration": measure_detect_and_verify(client, base, args.trials),
        }
        if not args.skip_load:
            out["ingest_burst"] = measure_burst(client, base, poles)
            out["ingest_sustained"] = measure_sustained(
                client, base, poles, seconds=args.sustained_seconds)
        out["engine_after"] = client.get(f"{base}/api/v1/health").json()["detection"]

    print(json.dumps(out, indent=2))
    targets = [
        ("console load < 2 s", out["console"]["meets_target"]),
        ("fault -> ticket < 120 s p95",
         out["detection_and_restoration"]["fault_to_ticket"]["meets_target"]),
        ("restoration -> verified < 120 s",
         out["detection_and_restoration"]["restoration_to_verified"]["meets_target"]),
    ]
    if not args.skip_load:
        targets += [("ingest >= 500 msg/s", out["ingest_sustained"]["meets_target"]),
                    ("burst 5,000 / 10 s no loss", out["ingest_burst"]["meets_target"])]
    print("\n" + "=" * 52)
    for name, ok in targets:
        print(f"  {'PASS' if ok else 'FAIL'}  {name}")
    print("=" * 52)


if __name__ == "__main__":
    main()
