"""Loading the department's CSV exports into the in-memory graph."""

from __future__ import annotations

import csv
from pathlib import Path

from app.core.topology import DT, Feeder, NetworkGraph, Pole


def _int_or_none(v: str) -> int | None:
    v = (v or "").strip()
    return int(v) if v else None


def load_poles(path: Path) -> list[Pole]:
    out = []
    with path.open(newline="") as fh:
        for r in csv.DictReader(fh):
            out.append(Pole(
                pole_id=r["pole_id"].strip(),
                lat=float(r["lat"]),
                lon=float(r["lon"]),
                feeder_id=r["feeder_id"].strip(),
                dt_id=r["dt_id"].strip(),
                seq_on_line=_int_or_none(r.get("seq_on_line", "")),
                parent_pole_id=(r.get("parent_pole_id") or "").strip() or None,
                pole_type=(r.get("pole_type") or "").strip(),
                ward=(r.get("ward") or "").strip(),
                pincode=(r.get("pincode") or "").strip(),
                device_id=(r.get("device_id") or "").strip(),
            ))
    return out


def load_dts(path: Path) -> list[DT]:
    out = []
    with path.open(newline="") as fh:
        for r in csv.DictReader(fh):
            out.append(DT(
                dt_id=r["dt_id"].strip(),
                feeder_id=r["feeder_id"].strip(),
                substation_id=(r.get("substation_id") or "").strip(),
                lat=float(r["lat"]),
                lon=float(r["lon"]),
                capacity_kva=int(r.get("capacity_kva") or 0),
                households_served=int(r.get("households_served") or 0),
                ward=(r.get("ward") or "").strip(),
                pincode=(r.get("pincode") or "").strip(),
            ))
    return out


def load_feeders(path: Path) -> list[Feeder]:
    out = []
    with path.open(newline="") as fh:
        for r in csv.DictReader(fh):
            out.append(Feeder(
                feeder_id=r["feeder_id"].strip(),
                substation_id=(r.get("substation_id") or "").strip(),
                substation_lat=float(r.get("substation_lat") or 0),
                substation_lon=float(r.get("substation_lon") or 0),
            ))
    return out


def load_ground_truth(path: Path) -> dict[str, dict]:
    """Simulator-only. The detection system must never read this."""
    out: dict[str, dict] = {}
    with path.open(newline="") as fh:
        for r in csv.DictReader(fh):
            out[r["pole_id"].strip()] = {
                "parent": (r.get("true_parent_pole_id") or "").strip() or None,
                "dt_id": r["dt_id"].strip(),
                "fw": (r.get("fw") or "").strip(),
            }
    return out


def build_graph(data_dir: Path) -> NetworkGraph:
    g = NetworkGraph()
    g.load(
        load_poles(data_dir / "poles.csv"),
        load_dts(data_dir / "transformers.csv"),
        load_feeders(data_dir / "feeders.csv"),
    )
    g.build()
    return g
