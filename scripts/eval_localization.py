#!/usr/bin/env python3
"""Measure the localizer against ground truth.

Runs N randomised fault injections through the real simulator and the real
localizer, and scores the answers against `ground_truth_topology.csv` - which
the localizer never sees. Every accuracy number in ARCHITECTURE.md comes from
this script; run it and you get the same numbers.

    python scripts/eval_localization.py --trials 400

Scored separately for surveyed transformers (40% of the network, where we have
the pole ordering) and inferred ones (60%, where we guessed it), because those
are two different products and averaging them hides the interesting half.
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.core.geo import distance_m                      # noqa: E402
from app.core.ingest import normalize                    # noqa: E402
from app.core.localize import KIND_DT, KIND_FEEDER, KIND_SPAN, Localizer  # noqa: E402
from app.core.registry import build_graph, load_ground_truth  # noqa: E402
from app.core.state import StateStore                    # noqa: E402
from app.core.topology import SURVEYED                   # noqa: E402
from app.sim.simulator import Simulator                  # noqa: E402


def fresh_world(data_dir: Path, seed: int, graph=None):
    g = graph or build_graph(data_dir)
    truth = load_ground_truth(data_dir / "ground_truth_topology.csv")
    state = StateStore()
    state.prime(g.poles)
    state.assume_all_live()
    sim = Simulator(g.poles, g.dt_poles, g.feeder_dts, truth, seed=seed)
    # Warm the state the way 15 minutes of uptime would: every online device has
    # heartbeated once, at a uniformly random point in the last heartbeat
    # interval. Getting this wrong flatters the algorithm badly - if every pole
    # has just spoken, the live/dark boundary is trivially visible, which is
    # never true in the first two minutes of a real outage.
    now = time.time()
    for dev in sim.devices.values():
        if not dev.online:
            continue
        at = now - sim.rng.uniform(0, 900.0)
        state.apply(normalize(sim._msg(dev, "heartbeat", True, at), at), at)
    return g, truth, state, sim


def deliver(sim: Simulator, state: StateStore, now: float, tick: bool = False) -> None:
    """Push every pending simulator message into the state store.

    `tick=True` also runs the heartbeat scheduler up to `now`, which is how the
    slow evidence (a pole proving it is alive by heartbeating) reaches the
    localizer without waiting 15 real minutes.
    """
    raws = (sim.tick(now) if tick else []) + sim.drain()
    for raw in raws:
        msg = normalize(raw, now)
        if msg:
            state.apply(msg, now)


def run(data_dir: Path, trials: int, seed: int) -> dict:
    graph = build_graph(data_dir)
    rng = random.Random(seed)
    surveyed_dts = [d for d, s in graph.dt_topology_source.items() if s == SURVEYED]
    inferred_dts = [d for d, s in graph.dt_topology_source.items() if s != SURVEYED]

    buckets: dict[str, dict] = {
        "surveyed": _bucket(), "inferred": _bucket(),
    }
    dt_hits = feeder_hits = dt_trials = feeder_trials = 0
    lamp_trials = lamp_false_tickets = 0
    dead_trials = dead_false_tickets = 0

    for i in range(trials):
        bucket_name = "surveyed" if i % 2 == 0 else "inferred"
        pool = surveyed_dts if bucket_name == "surveyed" else inferred_dts
        g, truth, state, sim = fresh_world(data_dir, seed + i, graph=graph)
        dt_id = rng.choice(pool)
        pick = sim.random_span_target(dt_id, min_downstream=3)
        if pick is None:
            continue
        _, target = pick
        now = time.time()
        sim.inject_span_fault(target, now)
        deliver(sim, state, now + 3)
        res = Localizer(g, state).run([dt_id], now=now + 3)

        b = buckets[bucket_name]
        b["trials"] += 1
        spans = [h for h in res.hypotheses if h.kind == KIND_SPAN]
        b["incidents"].append(len(res.hypotheses))
        if not res.hypotheses:
            b["missed"] += 1
            continue
        if len(res.hypotheses) > 1:
            b["over_split"] += 1

        h = max(res.hypotheses, key=lambda x: len(x.affected_poles))
        if h.kind != KIND_SPAN:
            b["wrong_kind"] += 1
            continue
        true_parent = sim.true_parent(target)
        true_mid = (
            (g.poles[true_parent].lat + g.poles[target].lat) / 2,
            (g.poles[true_parent].lon + g.poles[target].lon) / 2,
        )
        err = distance_m(true_mid[0], true_mid[1], h.nav_lat, h.nav_lon)
        b["nav_error_m"].append(err)
        b["confidence"].append(h.confidence)
        b["corridor_m"].append(h.corridor_length_m)
        b["corridor_spans"].append(len(h.candidate_spans))
        exact = (h.span_from == true_parent and h.span_to == target)
        in_set = any(s.from_pole == true_parent and s.to_pole == target
                     for s in h.candidate_spans)
        b["exact"] += exact
        b["in_corridor"] += in_set
        b["within_50m"] += err <= 50
        b["within_100m"] += err <= 100
        # Confidence is calibrated against the claim we actually make to the
        # operator: "the fault is within one span of the point on your screen".
        b["correct_by_conf"].append((h.confidence, err <= 50))
        true_dark = sim.true_downstream(target)
        got = set(h.affected_poles)
        b["dark_recall"].append(len(got & true_dark) / max(1, len(true_dark)))
        b["dark_precision"].append(len(got & true_dark) / max(1, len(got)))

    # --- transformer and feeder faults ---
    for i in range(max(10, trials // 8)):
        g, truth, state, sim = fresh_world(data_dir, seed + 5000 + i, graph=graph)
        dt_id = rng.choice(list(g.dt_poles))
        now = time.time()
        sim.inject_dt_fault(dt_id, now)
        deliver(sim, state, now + 3)
        res = Localizer(g, state).run([dt_id], now=now + 3)
        dt_trials += 1
        dt_hits += any(h.kind == KIND_DT and h.dt_id == dt_id for h in res.hypotheses)

    for i in range(max(6, trials // 20)):
        g, truth, state, sim = fresh_world(data_dir, seed + 9000 + i, graph=graph)
        feeder_id = rng.choice(list(g.feeder_dts))
        now = time.time()
        sim.inject_feeder_fault(feeder_id, now)
        deliver(sim, state, now + 3)
        res = Localizer(g, state).run(g.feeder_dts[feeder_id], now=now + 3)
        feeder_trials += 1
        feeder_hits += any(h.kind == KIND_FEEDER and h.feeder_id == feeder_id
                           for h in res.hypotheses)

    # --- noise: a lamp circuit failing at one pole is not an outage ---
    # Split by whether anything is downstream. A lamp failure on a mid-line pole
    # is distinguishable (the poles below it stayed silent instead of gasping);
    # on a leaf pole it is genuinely indistinguishable from the last span
    # snapping, and we say so rather than pretending otherwise.
    leaf_trials = leaf_tickets = lamp_needed_hold = 0
    for i in range(max(20, trials // 4)):
        g, truth, state, sim = fresh_world(data_dir, seed + 13000 + i, graph=graph)
        pid = rng.choice([p for p in g.poles if g.poles[p].device_id])
        has_monitored_below = any(g.poles[c].device_id
                                  for c in g.descendants(pid, include_self=False))
        now = time.time()
        sim.inject_lamp_fault(pid, now)
        deliver(sim, state, now + 3)
        res = Localizer(g, state).run([g.poles[pid].dt_id], now=now + 3)
        if has_monitored_below:
            lamp_trials += 1
            if res.hypotheses:
                # Not resolvable from the gasp alone. This is exactly why a
                # single-pole outage is held for one heartbeat interval before
                # it is allowed to become a ticket: within 15 minutes the poles
                # below it heartbeat and prove the line is fine.
                for dev in sim.devices.values():
                    if dev.online and dev.energized:
                        dev.next_heartbeat = min(dev.next_heartbeat, now + 60)
                deliver(sim, state, now + 960, tick=True)
                res = Localizer(g, state).run([g.poles[pid].dt_id], now=now + 960)
                lamp_false_tickets += len(res.hypotheses) > 0
                lamp_needed_hold += 1
        else:
            leaf_trials += 1
            leaf_tickets += len(res.hypotheses) > 0

    # --- noise: a modem dying with the line healthy is not an outage ---
    for i in range(max(20, trials // 4)):
        g, truth, state, sim = fresh_world(data_dir, seed + 17000 + i, graph=graph)
        pid = rng.choice([p for p in g.poles if g.poles[p].device_id])
        now = time.time()
        sim.kill_device(pid, now)
        deliver(sim, state, now + 3)
        res = Localizer(g, state).run([g.poles[pid].dt_id], now=now + 3)
        dead_trials += 1
        dead_false_tickets += len(res.hypotheses) > 0

    out = {
        "network": graph.stats(),
        "span_faults": {k: _summarize(v) for k, v in buckets.items()},
        "dt_faults": {"trials": dt_trials,
                      "identified_as_dt_fault": f"{100 * dt_hits / max(1, dt_trials):.1f}%"},
        "feeder_faults": {"trials": feeder_trials,
                          "identified_as_feeder_fault":
                              f"{100 * feeder_hits / max(1, feeder_trials):.1f}%"},
        "false_positives": {
            "lamp_fault_with_poles_below": {
                "trials": lamp_trials,
                "suppressed_immediately": _pct(lamp_trials - lamp_needed_hold, lamp_trials),
                "needed_the_15_min_hold": lamp_needed_hold,
                "false_outage_tickets_after_hold": lamp_false_tickets,
                "suppressed_overall": _pct(lamp_trials - lamp_false_tickets, lamp_trials)},
            "lamp_fault_on_leaf_pole": {
                "trials": leaf_trials, "raised_low_confidence_ticket": leaf_tickets,
                "note": "indistinguishable from the final span failing; reported, not suppressed"},
            "dead_modem_line_healthy": {
                "trials": dead_trials, "false_outage_tickets": dead_false_tickets},
        },
    }
    return out


def _bucket() -> dict:
    return {"trials": 0, "exact": 0, "in_corridor": 0, "within_50m": 0, "within_100m": 0,
            "missed": 0, "over_split": 0, "wrong_kind": 0, "nav_error_m": [],
            "confidence": [], "corridor_m": [], "corridor_spans": [], "incidents": [],
            "dark_recall": [], "dark_precision": [], "correct_by_conf": []}


def _pct(n: int, d: int) -> str:
    return f"{100 * n / max(1, d):.1f}%"


def _summarize(b: dict) -> dict:
    n = max(1, b["trials"] - b["missed"] - b["wrong_kind"])
    errs = sorted(b["nav_error_m"]) or [0.0]
    calib = Counter()
    for conf, ok in b["correct_by_conf"]:
        band = ("high(>=0.72)" if conf >= 0.72
                else "medium(0.50-0.72)" if conf >= 0.50 else "low(<0.50)")
        calib[(band, ok)] += 1
    calibration = {}
    for band in ["high(>=0.72)", "medium(0.50-0.72)", "low(<0.50)"]:
        ok, bad = calib[(band, True)], calib[(band, False)]
        if ok + bad:
            calibration[band] = {"n": ok + bad, "span_correct": _pct(ok, ok + bad)}
    return {
        "trials": b["trials"],
        "exact_span": _pct(b["exact"], n),
        "true_span_in_reported_corridor": _pct(b["in_corridor"], n),
        "nav_within_50m": _pct(b["within_50m"], n),
        "nav_within_100m": _pct(b["within_100m"], n),
        "nav_error_m": {
            "median": round(statistics.median(errs), 1),
            "p90": round(errs[int(0.9 * (len(errs) - 1))], 1),
            "max": round(max(errs), 1),
        },
        "incidents_per_fault": {
            "mean": round(statistics.mean(b["incidents"] or [0]), 2),
            "exactly_one": _pct(sum(1 for x in b["incidents"] if x == 1), max(1, len(b["incidents"]))),
        },
        "undetected": b["missed"],
        "corridor_spans_median": round(statistics.median(b["corridor_spans"] or [0]), 1),
        "corridor_length_m_median": round(statistics.median(b["corridor_m"] or [0]), 1),
        "affected_set_recall": round(statistics.mean(b["dark_recall"] or [0]), 3),
        "affected_set_precision": round(statistics.mean(b["dark_precision"] or [0]), 3),
        "mean_confidence": round(statistics.mean(b["confidence"] or [0]), 3),
        "confidence_calibration": calibration,
    }


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--trials", type=int, default=300)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--data", type=Path, default=ROOT / "data")
    args = ap.parse_args()
    t0 = time.perf_counter()
    result = run(args.data, args.trials, args.seed)
    result["wall_seconds"] = round(time.perf_counter() - t0, 1)
    print(json.dumps(result, indent=2))
