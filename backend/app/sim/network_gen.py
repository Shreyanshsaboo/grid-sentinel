"""Synthetic network generator.

Produces three CSVs that stand in for what the department hands over on day one,
plus one file that they could never hand over:

  data/poles.csv                 the asset export  (60% of DTs have no ordering)
  data/transformers.csv          the DT registry
  data/feeders.csv               feeder -> substation mapping
  data/ground_truth_topology.csv the REAL parent of every pole

`ground_truth_topology.csv` is deliberately NOT loaded by the detection system.
Only the fault simulator reads it, because the simulator has to model the physics
correctly (when a span fails, exactly the true downstream poles go dark). It is
also what `scripts/eval_topology.py` scores our geometric inference against.

Geometry is built the way LT lines are actually built: a main run leaving the
transformer and following a street, with spurs turning off at junctions. That
matters, because our topology inference exploits exactly that regularity, and
generating the network from a different process than the one we infer with is
the only way the accuracy numbers in ARCHITECTURE.md mean anything.
"""

from __future__ import annotations

import csv
import math
import random
from dataclasses import dataclass, field
from pathlib import Path

from app.core.geo import distance_m, metres_per_degree

# South Bengaluru. Real pincodes so the reviewer sees plausible values on screen.
CENTRE_LAT, CENTRE_LON = 12.9352, 77.6120
PINCODES = [
    "560076", "560078", "560068", "560102", "560100",
    "560062", "560061", "560069", "560034", "560029",
]

POLE_TYPES = ["LT-8m-PCC", "LT-9m-PCC", "LT-8m-Steel", "LT-9m-Steel", "LT-11m-PCC"]


@dataclass
class GenConfig:
    seed: int = 20260729
    n_substations: int = 2
    feeders_per_substation: tuple[int, int] = (3, 5)
    dts_per_feeder: tuple[int, int] = (6, 11)
    # Poles per DT: brief says 9..240, median ~70.
    poles_per_dt_min: int = 9
    poles_per_dt_max: int = 240
    poles_per_dt_median: int = 70
    span_m: tuple[float, float] = (30.0, 42.0)
    max_main_run_poles: int = 40          # ~1.4 km at 35 m spacing
    max_radius_m: float = 1400.0          # voltage drop limit on an LT line
    branches_per_dt: tuple[int, int] = (1, 5)
    frac_dts_without_topology: float = 0.60
    frac_poles_without_device: float = 0.09
    frac_poles_without_pincode: float = 0.03
    frac_devices_fw_12: float = 0.08      # firmware 1.2.x: never sends power_lost
    gps_noise_m: float = 4.0              # surveyed GPS is accurate to about +-4 m


@dataclass
class Pole:
    pole_id: str
    lat: float
    lon: float
    feeder_id: str
    dt_id: str
    true_parent: str | None      # None => fed directly by the DT
    hop: int
    order: int                   # DFS order from the DT, monotonic along any path
    pole_type: str
    ward: str
    pincode: str
    device_id: str
    fw: str


@dataclass
class DT:
    dt_id: str
    feeder_id: str
    substation_id: str
    lat: float
    lon: float
    capacity_kva: int
    households_served: int
    ward: str
    pincode: str
    poles: list[Pole] = field(default_factory=list)
    topology_known: bool = True


def _offset(lat: float, lon: float, heading_deg: float, dist_m: float) -> tuple[float, float]:
    mlat, mlon = metres_per_degree(lat)
    rad = math.radians(heading_deg)
    return (lat + (dist_m * math.cos(rad)) / mlat, lon + (dist_m * math.sin(rad)) / mlon)


def _poles_for_dt(rng: random.Random, cfg: GenConfig) -> int:
    """Log-normal-ish draw with the median and bounds the brief specifies."""
    v = rng.lognormvariate(math.log(cfg.poles_per_dt_median), 0.62)
    return int(max(cfg.poles_per_dt_min, min(cfg.poles_per_dt_max, round(v))))


def _build_dt_poles(rng: random.Random, cfg: GenConfig, dt: DT, n_poles: int, start_idx: int) -> list[Pole]:
    """Lay out one LT network: a main run from the DT plus recursive spurs."""
    poles: list[Pole] = []
    counter = [start_idx]
    order = [0]

    def new_pole(lat: float, lon: float, parent: str | None, hop: int) -> Pole:
        counter[0] += 1
        order[0] += 1
        pid = f"P-{counter[0]:06d}"
        # Surveyed GPS wobble.
        mlat, mlon = metres_per_degree(lat)
        lat_n = lat + rng.gauss(0, cfg.gps_noise_m / 3) / mlat
        lon_n = lon + rng.gauss(0, cfg.gps_noise_m / 3) / mlon
        has_device = rng.random() > cfg.frac_poles_without_device
        fw = "1.2.7" if (has_device and rng.random() < cfg.frac_devices_fw_12) else rng.choice(
            ["1.4.2", "1.4.2", "1.4.1", "1.3.6"]
        )
        p = Pole(
            pole_id=pid,
            lat=round(lat_n, 6),
            lon=round(lon_n, 6),
            feeder_id=dt.feeder_id,
            dt_id=dt.dt_id,
            true_parent=parent,
            hop=hop,
            order=order[0],
            pole_type=rng.choice(POLE_TYPES),
            ward=dt.ward,
            pincode="" if rng.random() < cfg.frac_poles_without_pincode else dt.pincode,
            device_id=f"KSPDB-SD07-{dt.dt_id[2:]}-{counter[0] % 10000:04d}" if has_device else "",
            fw=fw if has_device else "",
        )
        poles.append(p)
        return p

    def run(from_lat: float, from_lon: float, parent: str | None, heading: float,
            count: int, hop: int) -> list[Pole]:
        """Lay up to `count` poles along a street, returning the poles created.

        Stops early at `max_radius_m`: an LT line beyond ~1.4 km from its
        transformer would have unacceptable voltage drop, so it does not exist.
        """
        made: list[Pole] = []
        lat, lon, h = from_lat, from_lon, heading
        cur_parent = parent
        cur_hop = hop
        for _ in range(count):
            # Streets drift gently and occasionally turn a corner.
            h += rng.gauss(0, 5.0)
            if rng.random() < 0.07:
                h += rng.choice([-1, 1]) * rng.uniform(55, 90)
            step = rng.uniform(*cfg.span_m)
            lat, lon = _offset(lat, lon, h, step)
            if distance_m(dt.lat, dt.lon, lat, lon) > cfg.max_radius_m:
                break
            p = new_pole(lat, lon, cur_parent, cur_hop)
            made.append(p)
            cur_parent = p.pole_id
            cur_hop += 1
        return made

    main_len = min(cfg.max_main_run_poles, max(6, int(n_poles * 0.5)))
    main_heading = rng.uniform(0, 360)
    main = run(dt.lat, dt.lon, None, main_heading, main_len, 1)
    if not main:  # degenerate: heading walked straight out of the radius
        main = run(dt.lat, dt.lon, None, main_heading + 180, main_len, 1)

    # Big DTs need more spurs, otherwise the main run would exceed the radius.
    remaining = n_poles - len(main)
    trunk_pool = list(main)
    attempts = 0
    while remaining > 1 and trunk_pool and attempts < 40:
        attempts += 1
        # Spurs leave from along a run, not from its very first or last pole.
        lo = max(0, len(trunk_pool) // 6)
        hi = max(lo + 1, int(len(trunk_pool) * 0.9))
        anchor = trunk_pool[rng.randrange(lo, hi)]
        blen = max(2, min(remaining, 25, int(remaining * rng.uniform(0.25, 0.6))))
        # A spur turns off the street it leaves from.
        anchor_heading = main_heading + rng.gauss(0, 25)
        bh = anchor_heading + rng.choice([-1, 1]) * rng.uniform(55, 120)
        made = run(anchor.lat, anchor.lon, anchor.pole_id, bh, blen, anchor.hop + 1)
        remaining -= len(made)
        if made and rng.random() < 0.3 and len(made) > 4:
            trunk_pool = made  # allow a sub-spur off this spur
        elif not made:
            trunk_pool = main  # that direction was outside the radius; retry elsewhere

    # Renumber `order` as a DFS from the DT so it is monotonic along every path.
    children: dict[str | None, list[str]] = {}
    by_id = {p.pole_id: p for p in poles}
    for p in poles:
        children.setdefault(p.true_parent, []).append(p.pole_id)
    seq = [0]
    stack = list(reversed(children.get(None, [])))
    while stack:
        pid = stack.pop()
        seq[0] += 1
        by_id[pid].order = seq[0]
        for c in reversed(children.get(pid, [])):
            stack.append(c)
    return poles


def generate(cfg: GenConfig | None = None) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """Return (poles_export, transformers, feeders, ground_truth) as row dicts."""
    cfg = cfg or GenConfig()
    rng = random.Random(cfg.seed)

    dts: list[DT] = []
    feeders: list[dict] = []
    pole_counter = 20000
    dt_counter = 100

    for s in range(cfg.n_substations):
        ss_id = f"SS-{s + 1:02d}"
        ss_lat, ss_lon = _offset(CENTRE_LAT, CENTRE_LON, rng.uniform(0, 360), rng.uniform(0, 2500))
        n_feeders = rng.randint(*cfg.feeders_per_substation)
        for f in range(n_feeders):
            feeder_id = f"F-{s + 1:02d}-{f + 1:02d}"
            feeders.append({
                "feeder_id": feeder_id,
                "substation_id": ss_id,
                "substation_lat": round(ss_lat, 6),
                "substation_lon": round(ss_lon, 6),
                "voltage_kv": 11,
            })
            # Each feeder runs out from the substation in its own direction.
            f_heading = (360.0 / n_feeders) * f + rng.gauss(0, 12)
            n_dts = rng.randint(*cfg.dts_per_feeder)
            dist = rng.uniform(250, 500)
            ward_no = rng.randint(1, 198)
            pincode = rng.choice(PINCODES)
            for _ in range(n_dts):
                dist += rng.uniform(300, 800)
                lat, lon = _offset(ss_lat, ss_lon, f_heading + rng.gauss(0, 10), dist)
                dt_counter += 1
                dt_id = f"D-{dt_counter:04d}"
                if rng.random() < 0.3:
                    ward_no = rng.randint(1, 198)
                    pincode = rng.choice(PINCODES)
                cap = rng.choice([100, 160, 250, 250, 400, 500])
                dt = DT(
                    dt_id=dt_id,
                    feeder_id=feeder_id,
                    substation_id=ss_id,
                    lat=round(lat, 6),
                    lon=round(lon, 6),
                    capacity_kva=cap,
                    households_served=0,
                    ward=f"W-{ward_no:03d}",
                    pincode=pincode,
                )
                n_poles = _poles_for_dt(rng, cfg)
                dt.poles = _build_dt_poles(rng, cfg, dt, n_poles, pole_counter)
                pole_counter += len(dt.poles) + 3
                # ~4.5 households per pole, scaled a little by transformer size.
                dt.households_served = int(len(dt.poles) * rng.uniform(3.5, 5.5) * (cap / 250) ** 0.3)
                dt.topology_known = rng.random() >= cfg.frac_dts_without_topology
                dts.append(dt)

    poles_export: list[dict] = []
    ground_truth: list[dict] = []
    for dt in dts:
        for p in dt.poles:
            ground_truth.append({
                "pole_id": p.pole_id,
                "dt_id": p.dt_id,
                "true_parent_pole_id": p.true_parent or "",
                "true_seq_on_line": p.order,
                "hop": p.hop,
                "fw": p.fw,
            })
            poles_export.append({
                "pole_id": p.pole_id,
                "lat": p.lat,
                "lon": p.lon,
                "feeder_id": p.feeder_id,
                "dt_id": p.dt_id,
                # This is the whole point: for 60% of DTs these two are blank.
                "seq_on_line": p.order if dt.topology_known else "",
                "parent_pole_id": (p.true_parent or "") if dt.topology_known else "",
                "pole_type": p.pole_type,
                "ward": p.ward,
                "pincode": p.pincode,
                "device_id": p.device_id,
            })

    transformers = [{
        "dt_id": dt.dt_id,
        "feeder_id": dt.feeder_id,
        "substation_id": dt.substation_id,
        "lat": dt.lat,
        "lon": dt.lon,
        "capacity_kva": dt.capacity_kva,
        "households_served": dt.households_served,
        "ward": dt.ward,
        "pincode": dt.pincode,
    } for dt in dts]

    return poles_export, transformers, feeders, ground_truth


def write_csvs(out_dir: Path, cfg: GenConfig | None = None) -> dict[str, int]:
    out_dir.mkdir(parents=True, exist_ok=True)
    poles, transformers, feeders, truth = generate(cfg)
    for name, rows in [
        ("poles.csv", poles),
        ("transformers.csv", transformers),
        ("feeders.csv", feeders),
        ("ground_truth_topology.csv", truth),
    ]:
        with (out_dir / name).open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
    return {
        "poles": len(poles),
        "transformers": len(transformers),
        "feeders": len(feeders),
        "poles_with_device": sum(1 for p in poles if p["device_id"]),
        "dts_without_topology": sum(1 for t in transformers
                                    if not any(p["parent_pole_id"] or p["seq_on_line"]
                                               for p in poles if p["dt_id"] == t["dt_id"])),
    }


if __name__ == "__main__":
    import json
    import sys

    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[3] / "data"
    print(json.dumps(write_csvs(target), indent=2))
    print(f"written to {target}")
