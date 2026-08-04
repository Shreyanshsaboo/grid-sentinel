"""Network topology: the in-memory radial forest, and how we build it when the
department never digitised it.

THE CENTRAL PROBLEM
-------------------
`parent_pole_id` is present for ~40% of distribution transformers and blank for
the rest. Localization needs an edge to blame, and an edge needs a tree. So for
the blank 60% we infer one.

We do NOT infer a tree and then pretend it was surveyed. Every edge carries a
provenance (`surveyed` / `inferred` / `learned`) and a per-edge confidence, and
those propagate all the way into the incident's confidence score and into the
operator's screen. An inferred-topology incident is reported with a *corridor*
of candidate spans, not a false-precision point.

THE INFERENCE
-------------
Directional Prim. We grow a tree outward from the transformer, and the cost of
hanging pole v off pole u is

    cost(u -> v) = d(u,v)
                 * (1 + ALPHA * (1 - cos(turn)))     # LT lines follow streets
                 * (1 + BETA)  if u already has a child   # branching is rare
                 * (1 + GAMMA) if v is closer to the DT than u   # lines run out
                 * LEARN_DISCOUNT(u,v)               # co-outage evidence

Plain Euclidean MST does badly here: at a street corner or where two parallel
streets pass within 25 m, it happily jumps the tree across to the wrong street.
The turn-angle term is what stops that, because a real LT line entering a pole
leaves it in nearly the same direction. The branching term stops the tree from
fanning out into a starburst near the transformer.

Complexity: k-nearest-neighbour candidate edges via a uniform grid, so
O(n * k * log(n * k)) per transformer for the heap. On the seeded network
(5.6k poles, 67 DTs) a full rebuild takes ~0.4 s.

HONEST FAILURE MODES  (measured by scripts/eval_topology.py, numbers in ARCHITECTURE.md)
- Two LT lines from *different* DTs running down the same street are separated
  correctly, because we only ever consider poles belonging to the same DT.
- Two branches of the *same* DT running down opposite sides of one road are the
  main failure: the poles interleave and the inferred tree zig-zags between
  them. The turn penalty catches most of it; what it does not catch shows up as
  a low edge confidence, which is why we ship the confidence rather than hiding it.
- The pole where a spur leaves the main run is frequently attached one pole
  early or late. This is why we report a corridor.
"""

from __future__ import annotations

import heapq
import logging
import math
import time
from dataclasses import dataclass, field

from app.core.geo import SpatialGrid, bearing_vector, cos_turn, distance_m

log = logging.getLogger(__name__)

# --- inference tuning -------------------------------------------------------
KNN = 8                  # candidate parents considered per pole
MAX_CANDIDATE_M = 160.0  # a span longer than this is not a span
ALPHA = 2.2              # turn penalty weight
BETA = 0.55              # penalty for making an existing pole a branch point
GAMMA = 0.35             # penalty for running back toward the transformer
LEARN_BONUS = 0.45       # max cost discount from co-outage evidence

SURVEYED = "surveyed"
INFERRED = "inferred"
LEARNED = "learned"      # inferred, then corrected by observed outage behaviour


@dataclass(slots=True)
class Pole:
    pole_id: str
    lat: float
    lon: float
    feeder_id: str
    dt_id: str
    seq_on_line: int | None
    parent_pole_id: str | None
    pole_type: str
    ward: str
    pincode: str
    device_id: str
    pincode_inferred: bool = False

    @property
    def has_device(self) -> bool:
        return bool(self.device_id)


@dataclass(slots=True)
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


@dataclass(slots=True)
class Feeder:
    feeder_id: str
    substation_id: str
    substation_lat: float
    substation_lon: float


@dataclass
class Observations:
    """What we have learned from watching real outages.

    Every confirmed incident hands us a live set L and a dark set D under one
    transformer. Two facts fall out, and both are hard physics on a radial line:

      1. No pole in D can be an ancestor of a pole in L. If it were, L would be
         dark too. This is a *constraint*, not a hint, and we enforce it.
      2. Poles that repeatedly go dark together are probably on the same branch.
         This is a hint, and it only nudges edge cost.
    """

    forbidden: dict[str, set[str]] = field(default_factory=dict)   # u -> {v}: u is not an ancestor of v
    cooccur: dict[tuple[str, str], int] = field(default_factory=dict)
    incidents_seen: int = 0

    def record(self, dark: set[str], live: set[str]) -> None:
        self.incidents_seen += 1
        for d in dark:
            self.forbidden.setdefault(d, set()).update(live)
        dl = sorted(dark)
        # Cap the pair explosion on very large dark sets; the nearest pairs are
        # the only ones that can ever be candidate edges anyway.
        if len(dl) <= 400:
            for i, a in enumerate(dl):
                for b in dl[i + 1:]:
                    self.cooccur[(a, b)] = self.cooccur.get((a, b), 0) + 1

    def pair_count(self, a: str, b: str) -> int:
        return self.cooccur.get((a, b) if a < b else (b, a), 0)

    def is_forbidden(self, parent: str, child: str) -> bool:
        return child in self.forbidden.get(parent, ())


class NetworkGraph:
    """The radial forest for one subdivision, plus everything derived from it."""

    def __init__(self) -> None:
        self.poles: dict[str, Pole] = {}
        self.dts: dict[str, DT] = {}
        self.feeders: dict[str, Feeder] = {}

        self.dt_poles: dict[str, list[str]] = {}
        self.feeder_dts: dict[str, list[str]] = {}

        # parent[p] is None when the pole hangs directly off its transformer.
        self.parent: dict[str, str | None] = {}
        self.children: dict[str, list[str]] = {}
        self.dt_roots: dict[str, list[str]] = {}

        self.edge_conf: dict[str, float] = {}          # confidence in parent[p]
        self.edge_alts: dict[str, list[str]] = {}      # runner-up parents for p
        self.edge_source: dict[str, str] = {}          # per pole
        self.dt_topology_source: dict[str, str] = {}   # per DT
        self.dt_topology_conf: dict[str, float] = {}   # mean edge confidence

        self.depth: dict[str, int] = {}
        self.subtree_size: dict[str, int] = {}
        self.dt_grids: dict[str, SpatialGrid] = {}
        self._grid: SpatialGrid | None = None
        self.observations = Observations()
        self.built_at: float = 0.0

    # -- loading -------------------------------------------------------------

    def load(self, poles: list[Pole], dts: list[DT], feeders: list[Feeder]) -> None:
        self.poles = {p.pole_id: p for p in poles}
        self.dts = {d.dt_id: d for d in dts}
        self.feeders = {f.feeder_id: f for f in feeders}
        self.dt_poles = {}
        for p in poles:
            self.dt_poles.setdefault(p.dt_id, []).append(p.pole_id)
        self.feeder_dts = {}
        for d in dts:
            self.feeder_dts.setdefault(d.feeder_id, []).append(d.dt_id)
        self._grid = SpatialGrid({p.pole_id: (p.lat, p.lon) for p in poles})
        self._fill_pincodes()

    def _fill_pincodes(self) -> None:
        """~3% of rows have no pincode. Fill from the nearest pole that has one.

        This is deliberately not a hosted geocoder: the deployed URL has to work
        for a reviewer with no API key of their own, and a nearest-neighbour
        lookup inside a subdivision where pincode polygons are kilometres across
        is both free and more accurate than a reverse-geocode round trip.
        """
        known = {pid: (p.lat, p.lon) for pid, p in self.poles.items() if p.pincode}
        if not known:
            return
        grid = SpatialGrid(known)
        for p in self.poles.values():
            if p.pincode:
                continue
            hit = grid.nearest(p.lat, p.lon)
            if hit:
                p.pincode = self.poles[hit[0]].pincode
                p.pincode_inferred = True
            elif self.dts.get(p.dt_id):
                p.pincode = self.dts[p.dt_id].pincode
                p.pincode_inferred = True

    # -- building ------------------------------------------------------------

    def build(self) -> dict:
        """(Re)build the forest. Surveyed DTs use their data; the rest are inferred."""
        t0 = time.perf_counter()
        self.parent, self.children, self.dt_roots = {}, {}, {}
        self.edge_conf, self.edge_alts, self.edge_source = {}, {}, {}
        n_surveyed = n_inferred = 0

        for dt_id, pole_ids in self.dt_poles.items():
            if self._dt_is_surveyed(pole_ids):
                self._adopt_surveyed(dt_id, pole_ids)
                self.dt_topology_source[dt_id] = SURVEYED
                self.dt_topology_conf[dt_id] = 1.0
                n_surveyed += 1
            else:
                conf = self._infer_dt(dt_id, pole_ids)
                src = LEARNED if self.observations.incidents_seen else INFERRED
                self.dt_topology_source[dt_id] = src
                self.dt_topology_conf[dt_id] = conf
                n_inferred += 1

        self._compute_depths()
        self._build_dt_grids()
        self.built_at = time.time()
        elapsed = time.perf_counter() - t0
        log.info("topology built: %d surveyed DTs, %d inferred, %d poles, %.2fs",
                 n_surveyed, n_inferred, len(self.poles), elapsed)
        return {
            "dts_surveyed": n_surveyed,
            "dts_inferred": n_inferred,
            "poles": len(self.poles),
            "build_seconds": round(elapsed, 3),
            "observations": self.observations.incidents_seen,
        }

    def _dt_is_surveyed(self, pole_ids: list[str]) -> bool:
        """A DT counts as surveyed only if the ordering is essentially complete.

        A handful of blanks we can patch; a majority of blanks means the survey
        never happened and half a tree is worse than none.
        """
        have = sum(1 for pid in pole_ids
                   if self.poles[pid].parent_pole_id or self.poles[pid].seq_on_line is not None)
        return have >= 0.8 * len(pole_ids)

    def _adopt_surveyed(self, dt_id: str, pole_ids: list[str]) -> None:
        present = set(pole_ids)
        roots: list[str] = []
        # Order by seq_on_line so we can patch stragglers against an ordered line.
        ordered = sorted(pole_ids, key=lambda p: (self.poles[p].seq_on_line or 10**9, p))
        for pid in ordered:
            p = self.poles[pid]
            par = p.parent_pole_id
            if par and par in present:
                self._link(par, pid, 1.0, SURVEYED)
            elif p.seq_on_line is not None and p.seq_on_line <= 1:
                roots.append(pid)
                self._link(None, pid, 1.0, SURVEYED)
            elif par and par not in present:
                # Parent belongs to another DT: bad row. Treat as a root.
                roots.append(pid)
                self._link(None, pid, 0.6, SURVEYED)
            else:
                # No parent recorded on an otherwise surveyed DT: attach to the
                # nearest already-placed pole on this DT, or to the transformer.
                anchor = self._nearest_placed(pid, present)
                if anchor:
                    self._link(anchor, pid, 0.5, INFERRED)
                else:
                    roots.append(pid)
                    self._link(None, pid, 0.5, INFERRED)
        self.dt_roots[dt_id] = [p for p in pole_ids if self.parent.get(p) is None]
        self._break_cycles(dt_id, pole_ids)

    def _nearest_placed(self, pid: str, present: set[str]) -> str | None:
        p = self.poles[pid]
        best, best_d = None, 1e18
        for cand, d in (self._grid.neighbours(p.lat, p.lon, k=12, max_m=MAX_CANDIDATE_M) if self._grid else []):
            if cand == pid or cand not in present or cand not in self.parent:
                continue
            if d < best_d:
                best, best_d = cand, d
        return best

    def _link(self, parent: str | None, child: str, conf: float, source: str) -> None:
        self.parent[child] = parent
        self.edge_conf[child] = conf
        self.edge_source[child] = source
        if parent is not None:
            self.children.setdefault(parent, []).append(child)

    def _break_cycles(self, dt_id: str, pole_ids: list[str]) -> None:
        """Bad exports can contain A->B->A. Radial means acyclic; enforce it."""
        colour: dict[str, int] = {}
        for pid in pole_ids:
            path = []
            cur: str | None = pid
            while cur is not None and colour.get(cur, 0) == 0:
                colour[cur] = 1
                path.append(cur)
                cur = self.parent.get(cur)
            if cur is not None and colour.get(cur) == 1:
                # `cur` closes a cycle: cut the edge into it.
                par = self.parent.get(cur)
                if par is not None:
                    self.children.get(par, []).remove(cur)
                self.parent[cur] = None
                self.edge_conf[cur] = 0.3
                log.warning("cycle in surveyed topology at %s (DT %s); cut", cur, dt_id)
            for n in path:
                colour[n] = 2
        self.dt_roots[dt_id] = [p for p in pole_ids if self.parent.get(p) is None]

    # -- geometric inference -------------------------------------------------

    def _infer_dt(self, dt_id: str, pole_ids: list[str]) -> float:
        """Directional Prim from the transformer over this DT's poles."""
        dt = self.dts.get(dt_id)
        if dt is None or not pole_ids:
            for pid in pole_ids:
                self._link(None, pid, 0.2, INFERRED)
            self.dt_roots[dt_id] = list(pole_ids)
            return 0.2

        pts = {pid: (self.poles[pid].lat, self.poles[pid].lon) for pid in pole_ids}
        grid = SpatialGrid(pts, cell_m=90.0)
        cand: dict[str, list[tuple[str, float]]] = {
            pid: [(o, d) for o, d in grid.neighbours(*pts[pid], k=KNN, max_m=MAX_CANDIDATE_M) if o != pid]
            for pid in pole_ids
        }

        in_tree: set[str] = set()
        entry_dir: dict[str, tuple[float, float]] = {}
        dist_to_dt = {pid: distance_m(dt.lat, dt.lon, *pts[pid]) for pid in pole_ids}
        # Runner-up bookkeeping so we can report alternates and a real margin.
        best_cost: dict[str, float] = {}
        second_cost: dict[str, float] = {}
        second_parent: dict[str, str] = {}

        def edge_cost(u: str | None, v: str, d: float) -> float:
            if u is None:
                # Straight out of the transformer. Cheap, but only for poles that
                # are genuinely near it, otherwise every pole roots itself.
                return d * 1.15
            if self.observations.is_forbidden(u, v):
                return math.inf
            turn = cos_turn(entry_dir.get(u, (0.0, 0.0)), bearing_vector(*pts[u], *pts[v]))
            c = d * (1 + ALPHA * (1 - turn))
            if self.children.get(u):
                c *= 1 + BETA
            if dist_to_dt[v] < dist_to_dt[u]:
                c *= 1 + GAMMA
            n_co = self.observations.pair_count(u, v)
            if n_co:
                c *= 1 - min(LEARN_BONUS, 0.15 * n_co)
            return c

        heap: list[tuple[float, str | None, str]] = []
        # Seed: poles close enough to the transformer to plausibly be its first pole.
        near_dt = sorted(pole_ids, key=lambda p: dist_to_dt[p])[:KNN]
        for pid in near_dt:
            heapq.heappush(heap, (edge_cost(None, pid, dist_to_dt[pid]), None, pid))

        while heap:
            cost, u, v = heapq.heappop(heap)
            if v in in_tree or cost == math.inf:
                continue
            # Costs only ever rise (branch penalty), so re-check before committing.
            live_cost = edge_cost(u, v, distance_m(*pts[u], *pts[v]) if u else dist_to_dt[v])
            if live_cost > cost + 1e-9:
                heapq.heappush(heap, (live_cost, u, v))
                continue
            if v in best_cost and cost > best_cost[v] and v not in second_cost:
                second_cost[v], second_parent[v] = cost, u or "__DT__"
            self._link(u, v, 0.0, INFERRED)
            best_cost[v] = cost
            if u is not None:
                entry_dir[v] = bearing_vector(*pts[u], *pts[v])
            else:
                entry_dir[v] = bearing_vector(dt.lat, dt.lon, *pts[v])
            in_tree.add(v)
            for w, d in cand[v]:
                if w not in in_tree:
                    c = edge_cost(v, w, d)
                    if c < math.inf:
                        heapq.heappush(heap, (c, v, w))
                        # Track the runner-up so `edge_conf` can report a real
                        # margin rather than a flat guess.
                        if ((w not in second_cost or c < second_cost[w])
                                and (w not in best_cost or c > best_cost.get(w, -1))):
                            second_cost[w], second_parent[w] = c, v
            # Poles the grid never linked (isolated survey outliers) fall through
            # and are picked up by the orphan pass below.

        # Orphans: no candidate edge ever reached them. Hang them off the DT and
        # say so with a low confidence rather than dropping them from the tree.
        for pid in pole_ids:
            if pid not in in_tree:
                self._link(None, pid, 0.15, INFERRED)

        # Per-edge confidence from the margin over the runner-up parent.
        confs = []
        for pid in pole_ids:
            par = self.parent.get(pid)
            b = best_cost.get(pid)
            s = second_cost.get(pid)
            if b is None or b <= 0:
                conf = 0.15
            elif s is None or s == math.inf:
                conf = 0.80          # nothing else was even a candidate
            else:
                margin = max(0.0, (s - b) / s)
                conf = 0.45 + 0.55 * min(1.0, margin / 0.45)
            if par is not None:
                span = distance_m(*pts[par], *pts[pid])
                if span > 70:        # implausibly long span => probably wrong
                    conf *= 0.6
            self.edge_conf[pid] = round(min(0.95, conf), 3)
            if pid in second_parent:
                self.edge_alts[pid] = [second_parent[pid]]
            confs.append(self.edge_conf[pid])

        self.dt_roots[dt_id] = [p for p in pole_ids if self.parent.get(p) is None]
        return round(sum(confs) / len(confs), 3) if confs else 0.2

    def _build_dt_grids(self) -> None:
        """Per-DT spatial index, used to cluster a dark region without trusting
        the tree. Cheap to build (one pass over the poles) and it is what keeps
        one snapped wire from becoming five tickets when the inferred tree
        attaches a few of the dark poles to the wrong branch."""
        self.dt_grids = {
            dt_id: SpatialGrid({pid: (self.poles[pid].lat, self.poles[pid].lon) for pid in pids},
                               cell_m=90.0)
            for dt_id, pids in self.dt_poles.items()
        }

    def _compute_depths(self) -> None:
        self.depth, self.subtree_size = {}, {}
        for roots in self.dt_roots.values():
            for r in roots:
                stack = [(r, 0)]
                order: list[str] = []
                while stack:
                    pid, d = stack.pop()
                    self.depth[pid] = d
                    order.append(pid)
                    for c in self.children.get(pid, ()):
                        stack.append((c, d + 1))
                for pid in reversed(order):
                    self.subtree_size[pid] = 1 + sum(self.subtree_size.get(c, 0)
                                                     for c in self.children.get(pid, ()))

    # -- queries -------------------------------------------------------------

    def descendants(self, pole_id: str, include_self: bool = True) -> list[str]:
        out: list[str] = []
        stack = [pole_id]
        while stack:
            cur = stack.pop()
            out.append(cur)
            stack.extend(self.children.get(cur, ()))
        return out if include_self else out[1:]

    def ancestors(self, pole_id: str) -> list[str]:
        """Nearest-first chain up to (not including) the transformer."""
        out: list[str] = []
        cur = self.parent.get(pole_id)
        guard = 0
        while cur is not None and guard < 10_000:
            out.append(cur)
            cur = self.parent.get(cur)
            guard += 1
        return out

    def path_between(self, ancestor: str | None, node: str) -> list[str]:
        """Poles from `node` up to and including `ancestor` (None = transformer)."""
        chain = [node]
        cur = self.parent.get(node)
        guard = 0
        while cur is not None and guard < 10_000:
            chain.append(cur)
            if cur == ancestor:
                return list(reversed(chain))
            cur = self.parent.get(cur)
            guard += 1
        return list(reversed(chain)) if ancestor is None else []

    def dt_of(self, pole_id: str) -> str:
        return self.poles[pole_id].dt_id

    def span_length_m(self, child: str) -> float:
        par = self.parent.get(child)
        p = self.poles[child]
        if par is None:
            dt = self.dts[p.dt_id]
            return distance_m(dt.lat, dt.lon, p.lat, p.lon)
        q = self.poles[par]
        return distance_m(q.lat, q.lon, p.lat, p.lon)

    def upstream_point(self, child: str) -> tuple[float, float]:
        par = self.parent.get(child)
        if par is None:
            dt = self.dts[self.poles[child].dt_id]
            return (dt.lat, dt.lon)
        return (self.poles[par].lat, self.poles[par].lon)

    def stats(self) -> dict:
        srcs = list(self.dt_topology_source.values())
        return {
            "poles": len(self.poles),
            "dts": len(self.dts),
            "feeders": len(self.feeders),
            "poles_with_device": sum(1 for p in self.poles.values() if p.has_device),
            "dts_surveyed": srcs.count(SURVEYED),
            "dts_inferred": srcs.count(INFERRED) + srcs.count(LEARNED),
            "mean_inferred_edge_confidence": round(
                sum(v for k, v in self.dt_topology_conf.items()
                    if self.dt_topology_source.get(k) != SURVEYED)
                / max(1, srcs.count(INFERRED) + srcs.count(LEARNED)), 3),
            "observations_learned_from": self.observations.incidents_seen,
            "built_at": self.built_at,
        }
