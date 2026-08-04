#!/usr/bin/env python3
"""Score the inferred wiring against the wiring that actually exists.

For ~60% of transformers the department never recorded `parent_pole_id`, so we
infer the tree from pole coordinates (`app/core/topology.py`). This script asks
the only question that matters about that inference: *how often is the parent we
guessed the parent the line really has?*

    python scripts/eval_topology.py                 # the number in ARCHITECTURE.md
    python scripts/eval_topology.py --json          # machine-readable

Ground truth lives in `data/ground_truth_topology.csv`. That file is written by
the generator and read **only** by the simulator and by this script - never by
`app/core/*` detection code. Grep for `load_ground_truth` if you want to check.

Why "exact parent" is not the whole story, and what else is reported here:

  - Localization does not need the wiring diagram to be right. It needs the
    *break* to land within a span of where we send the crew. A pole attached to
    its true grandparent instead of its true parent is a wrong edge and a
    correct dispatch. `hop_distance` measures that: 0 = exact, 1 = off by one
    pole along the true line, and so on.
  - A wrong edge that we *knew* was shaky costs the operator far less than a
    wrong edge we were confident about, because confidence reaches the screen.
    `by_confidence_band` checks that the score is honest.
  - `end_to_end` in ARCHITECTURE.md (scripts/eval_localization.py) is what the
    operator actually experiences. This script explains *why* that number is
    what it is.
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.core.geo import distance_m                              # noqa: E402
from app.core.registry import build_graph, load_ground_truth     # noqa: E402
from app.core.topology import SURVEYED                           # noqa: E402

def hop_bucket(hops: int | None) -> str:
    """Collapse the hop histogram into the distinctions that change a dispatch."""
    if hops is None:
        return "wrong_branch"
    if hops <= 0:
        return "exact"
    if hops == 1:
        return "off_by_1_pole"
    if hops <= 3:
        return "off_by_2_3_poles"
    return "same_line_far_off"


def true_chain(pole_id: str, truth: dict[str, dict]) -> list[str]:
    """The true path from `pole_id` up to the transformer, root last."""
    out, seen, cur = [], set(), pole_id
    while cur is not None and cur not in seen:
        seen.add(cur)
        out.append(cur)
        cur = truth.get(cur, {}).get("parent")
    return out


def hop_distance(guessed: str | None, actual: str | None, pole_id: str,
                 truth: dict[str, dict]) -> int | None:
    """How far the guessed parent sits from the true parent along the true line.

    0 means exact. 1 means we attached the pole to its true grandparent, or to
    the pole its true parent also feeds - either way the fault we report is one
    span from the fault that happened. None means the guess is not on the true
    upstream path at all (a different branch), which is the failure that
    actually moves a crew to the wrong street.
    """
    if guessed == actual:
        return 0
    chain = true_chain(pole_id, truth)          # [self, parent, grandparent, ...]
    if guessed is None:
        # We hung it off the transformer; the true root is the last chain entry.
        return len(chain) - 1 if len(chain) > 1 else None
    try:
        return chain.index(guessed) - 1
    except ValueError:
        return None


def run(data_dir: Path) -> dict:
    t0 = time.perf_counter()
    g = build_graph(data_dir)
    build_s = time.perf_counter() - t0
    truth = load_ground_truth(data_dir / "ground_truth_topology.csv")

    buckets: dict[str, dict] = {}
    per_dt: dict[str, list[bool]] = defaultdict(list)

    for pole_id, pole in g.poles.items():
        t = truth.get(pole_id)
        if t is None:
            continue
        source = g.dt_topology_source.get(pole.dt_id, "inferred")
        key = "surveyed" if source == SURVEYED else "inferred"
        b = buckets.setdefault(key, {
            "poles": 0, "exact": 0, "hops": Counter(), "conf": [],
            "scored": [], "span_error_m": [], "root_confusions": 0,
        })
        actual = t["parent"]
        guessed = g.parent.get(pole_id)
        ok = guessed == actual
        b["poles"] += 1
        b["exact"] += ok
        per_dt[pole.dt_id].append(ok)

        hops = hop_distance(guessed, actual, pole_id, truth)
        b["hops"][hop_bucket(hops)] += 1
        if guessed is None and actual is not None:
            b["root_confusions"] += 1

        conf = g.edge_conf.get(pole_id, 0.0)
        b["conf"].append(conf)
        b["scored"].append((conf, ok))

        # How far the midpoint of the span we would report sits from the
        # midpoint of the span that really feeds this pole. This is the number
        # that becomes a navigation error when this pole is the fault boundary.
        if actual is not None:
            gp = g.poles.get(guessed) if guessed else g.dts.get(pole.dt_id)
            ap = g.poles[actual]
            if gp is not None:
                b["span_error_m"].append(distance_m(
                    (gp.lat + pole.lat) / 2, (gp.lon + pole.lon) / 2,
                    (ap.lat + pole.lat) / 2, (ap.lon + pole.lon) / 2))

    out = {
        "network": g.stats(),
        "forest_build_seconds": round(build_s, 3),
        "buckets": {k: _summarize(v) for k, v in sorted(buckets.items())},
        "worst_transformers": _worst(per_dt, g),
    }
    inf = buckets.get("inferred")
    if inf:
        out["headline"] = {
            "exact_parent_on_inferred_transformers": _pct(inf["exact"], inf["poles"]),
            "within_one_pole": _pct(
                inf["hops"]["exact"] + inf["hops"]["off_by_1_pole"], inf["poles"]),
            "on_a_different_branch_entirely": _pct(
                inf["hops"]["wrong_branch"], inf["poles"]),
            "note": ("The first number is the one quoted in ARCHITECTURE.md. The second "
                     "is the one that matters for dispatch, because a parent that is off "
                     "by one pole still puts the crew on the right stretch of line."),
        }
    return out


ORDER = ["exact", "off_by_1_pole", "off_by_2_3_poles", "same_line_far_off", "wrong_branch"]


def _calibration(scored: list[tuple[float, bool]], parts: int = 3) -> dict:
    """Does a higher edge confidence actually mean a more-often-correct edge?

    Fixed bands are useless here: `edge_conf` on an inferred transformer is a
    margin-over-runner-up score that lands almost entirely between 0.45 and 0.55,
    so any band boundary picked by hand puts ~99% of poles on one side. Splitting
    the observed distribution into equal-sized groups asks the question the
    boundaries were trying to ask, and reports the range each group covers so the
    reader can see how narrow the spread really is.
    """
    if len(scored) < parts * 10:
        return {}
    ranked = sorted(scored, key=lambda x: x[0])
    size = len(ranked) // parts
    names = ["lowest third", "middle third", "highest third"][:parts]
    out = {}
    for i, name in enumerate(names):
        chunk = ranked[i * size:(i + 1) * size if i < parts - 1 else len(ranked)]
        out[name] = {
            "edge_confidence": f"{chunk[0][0]:.3f}-{chunk[-1][0]:.3f}",
            "poles": len(chunk),
            "exact_parent": _pct(sum(1 for _, ok in chunk if ok), len(chunk)),
        }
    return out


def _summarize(b: dict) -> dict:
    n = max(1, b["poles"])
    errs = sorted(b["span_error_m"]) or [0.0]
    return {
        "poles": b["poles"],
        "exact_parent": _pct(b["exact"], n),
        "hop_distance_from_true_parent": {
            k: f"{b['hops'][k]} ({_pct(b['hops'][k], n)})" for k in ORDER if b["hops"][k]
        },
        "mean_edge_confidence": round(statistics.mean(b["conf"] or [0]), 3),
        "by_confidence_third": _calibration(b["scored"]),
        "reported_span_midpoint_error_m": {
            "median": round(statistics.median(errs), 1),
            "p90": round(errs[int(0.9 * (len(errs) - 1))], 1),
            "max": round(max(errs), 1),
        },
        "hung_off_the_transformer_but_should_not_be": b["root_confusions"],
    }


def _worst(per_dt: dict[str, list[bool]], g) -> list[dict]:
    rows = [
        {"dt_id": dt, "poles": len(hits), "exact_parent": _pct(sum(hits), len(hits)),
         "mean_edge_confidence": g.dt_topology_conf.get(dt)}
        for dt, hits in per_dt.items()
        if g.dt_topology_source.get(dt) != SURVEYED and len(hits) >= 20
    ]
    rows.sort(key=lambda r: float(r["exact_parent"].rstrip("%")))
    return rows[:5]


def _pct(n: int, d: int) -> str:
    return f"{100 * n / max(1, d):.1f}%"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", type=Path, default=ROOT / "data")
    ap.add_argument("--json", action="store_true", help="print JSON only")
    args = ap.parse_args()
    result = run(args.data)

    if args.json:
        print(json.dumps(result, indent=2))
        return

    net = result["network"]
    print(f"\nNetwork: {net['poles']} poles, {net['dts']} transformers "
          f"({net['dts_surveyed']} surveyed, {net['dts_inferred']} inferred), "
          f"forest built in {result['forest_build_seconds']}s\n")
    for name, b in result["buckets"].items():
        print(f"  {name:<10} {b['poles']:>5} poles   exact parent {b['exact_parent']:>6}"
              f"   mean edge confidence {b['mean_edge_confidence']}")
        for label, count in b["hop_distance_from_true_parent"].items():
            print(f"             {label:<20} {count}")
        for band, row in b["by_confidence_third"].items():
            print(f"             {band:<20} conf {row['edge_confidence']:<14}"
                  f"{row['poles']:>5} poles   exact {row['exact_parent']:>6}")
        err = b["reported_span_midpoint_error_m"]
        print(f"             span midpoint error  median {err['median']} m, "
              f"p90 {err['p90']} m")
    if "headline" in result:
        h = result["headline"]
        print(f"\n  exact parent, inferred transformers : "
              f"{h['exact_parent_on_inferred_transformers']}")
        print(f"  parent correct or off by one pole    : {h['within_one_pole']}")
        print(f"  attached to a different branch       : "
              f"{h['on_a_different_branch_entirely']}\n")
    print("  Worst inferred transformers:")
    for r in result["worst_transformers"]:
        print(f"    {r['dt_id']}  {r['poles']:>4} poles  exact {r['exact_parent']:>6}"
              f"  edge conf {r['mean_edge_confidence']}")
    print()


if __name__ == "__main__":
    main()
