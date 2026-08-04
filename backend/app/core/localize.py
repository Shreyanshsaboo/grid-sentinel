"""Fault localization.

THE PHYSICS
-----------
The LT network is radial: every pole has exactly one path back to its
transformer. When a span fails, everything electrically downstream of it goes
dark and everything upstream stays lit. Our sensors report on nodes; the fault
is on an edge. Localization is therefore the problem of finding the frontier
between the live region and the dark region from partial node reports.

WHAT WE ACTUALLY OBSERVE IN THE FIRST TWO MINUTES
-------------------------------------------------
Almost nothing except dying gasps. A pole that loses supply sends one
`power_lost` from its reserve capacitor and then goes quiet; that succeeds ~70%
of the time, never on firmware 1.2.x, and never from the ~4% of the fleet whose
modem is already dead. A pole that is *fine* sends nothing at all until its next
15-minute heartbeat. So within the detection window:

    a gasp is proof of darkness
    a heartbeat after the outage started is proof of light
    silence is not evidence of anything on its own

That third line is the whole false-positive story. If silence counted as
darkness, 4% of 5,600 poles would be a permanent fake outage.

BUT SILENCE IS NOT *NOTHING*, EITHER
------------------------------------
Silence is weak evidence, and used correctly it is what places the boundary.
Consider a candidate cut edge (u -> v) where v gasped and u did not. Could the
fault actually be one span higher, on (parent(u) -> u)? Only if u is dark too.
And if u were dark, every monitored pole hanging off u would also be dark, and
each of them would have had its own ~70% chance to gasp. Their collective
silence is therefore evidence against the higher cut:

    L(cut is above u) / L(cut is at u->v)  =  PROD over monitored p in
                                              subtree(u) \\ subtree(v)  (1 - g_p)

where g_p is that pole's gasp probability (0 for firmware 1.2.x, 0 for a device
that was already silent before the outage, 0.70 otherwise). One silent monitored
pole leaves the higher cut 30% as likely; three leave it 3%.

THE ALGORITHM, PER TRANSFORMER
------------------------------
 1. Confirmed dark  = poles currently reporting `power_lost`.
    Confirmed live   = poles that have reported energized since the outage began.
    Everything else  = unknown.

 2. Constraint propagation on the tree, both rules exact on a radial line:
        dark flows DOWN  - every descendant of a dark pole is dark
        live flows UP    - every ancestor of a live pole is live

 3. Contradiction handling. A pole reporting dark while a pole below it reports
    live is physically impossible. Either its own lamp circuit / sensor failed
    (isolated dark pole => device alert, never a ticket) or we inferred its
    parent wrongly (=> flagged, confidence reduced).

 4. Clustering into incidents by connectivity - tree edges always, plus
    geometric adjacency where the topology was inferred rather than surveyed -
    gated on the dark onsets being simultaneous.

 5. The cut. Take the LCA of every gasping pole in the cluster: that is the
    smallest subtree consistent with the observations, i.e. the maximum
    likelihood dark region. Then walk *up* from it, accumulating the silence
    likelihood ratio above, and keep every edge whose relative likelihood stays
    above TAU. One surviving edge is an exact span. Several is a search
    corridor, and we tell the operator its length in metres.

 6. Escalation. A cluster covering a whole transformer with no live pole under
    it is a DT fault. Several DT faults on one feeder inside a short window is a
    feeder fault, reported as one incident.

CONFIDENCE
----------
The posterior over the surviving corridor edges is a real number, not a
vibe: P(primary) = 1 / (1 + sum of the relative likelihoods of the alternatives).
It is then multiplied by factors for topology provenance, dark-region coherence
and corroboration. Every factor carries the sentence shown to the operator.

COMPLEXITY
----------
O(P) per transformer touched, P = its pole count, plus O(P*k) for the geometric
clustering pass on inferred transformers. Only transformers whose poles changed
state are re-evaluated, so one outage costs microseconds rather than a sweep.

KNOWN FAILURE CASES
-------------------
- Every monitored pole in the dark region fails to gasp (all firmware 1.2.x, or
  a very small cluster): nothing is detected until the missed heartbeats accrue,
  which takes ~30 minutes. Documented, not fixed - the fix is a firmware fleet
  upgrade, which is the department's call.
- Inferred topology attaching a spur to the wrong pole: the corridor still
  contains the true span most of the time, but the primary span can be one pole
  off. Measured in ARCHITECTURE.md.
- Two faults on the same transformer, simultaneous and within CLUSTER_RADIUS of
  each other, merge into one incident. Deliberate: a crew sent to one end of a
  60 m corridor finds both breaks, whereas a control room handed thirty tickets
  for one wire stops reading them.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from app.core.geo import distance_m
from app.core.state import DARK, LIVE, StateStore
from app.core.topology import SURVEYED, NetworkGraph

MERGE_WINDOW_S = 600.0        # dark onsets this far apart are separate faults
FEEDER_WINDOW_S = 180.0       # DT faults this close on one feeder are a feeder fault
FEEDER_MIN_DTS = 3
FEEDER_MIN_FRACTION = 0.6
GASP_P = 0.70                 # firmware >= 1.3 dying-gasp delivery rate
TAU = 0.06                    # keep corridor edges above this relative likelihood
LAMP_TAU = 0.25               # below this, a lone dark pole is its own lamp circuit
MAX_CORRIDOR_EDGES = 8
# A heartbeat only proves the line is energized if it was received *after* the
# outage started, with a margin: a heartbeat sent a second before the wire
# snapped is still in flight when the first dying gasp arrives, and treating it
# as proof of light would put the boundary in the wrong place.
LIVE_EVIDENCE_LAG_S = 10.0

KIND_SPAN = "span"
KIND_DT = "dt"
KIND_FEEDER = "feeder"


@dataclass
class CandidateSpan:
    from_pole: str | None          # None = the transformer itself
    to_pole: str
    from_lat: float
    from_lon: float
    to_lat: float
    to_lon: float
    length_m: float
    edge_confidence: float
    source: str                    # surveyed | inferred | learned
    posterior: float = 0.0         # P(the fault is on this span)

    def as_dict(self) -> dict:
        return {
            "from_pole": self.from_pole,
            "to_pole": self.to_pole,
            "from": [self.from_lat, self.from_lon],
            "to": [self.to_lat, self.to_lon],
            "length_m": round(self.length_m, 1),
            "edge_confidence": self.edge_confidence,
            "source": self.source,
            "posterior": round(self.posterior, 3),
        }


@dataclass
class Factor:
    """One named contribution to the confidence score. The operator sees these."""

    name: str
    weight: float
    detail: str

    def as_dict(self) -> dict:
        return {"name": self.name, "weight": round(self.weight, 3), "detail": self.detail}


@dataclass
class FaultHypothesis:
    kind: str
    dt_id: str | None
    feeder_id: str
    span_from: str | None
    span_to: str | None
    nav_lat: float
    nav_lon: float
    pincode: str
    ward: str
    pincode_inferred: bool
    candidate_spans: list[CandidateSpan]
    corridor: list[list[float]]
    corridor_length_m: float
    affected_poles: list[str]
    confirmed_dark: list[str]
    monitored_dark: int
    households: int
    confidence: float
    band: str
    factors: list[Factor]
    topology_source: str
    first_symptom_at: float
    fragments: int = 1
    child_dt_ids: list[str] = field(default_factory=list)

    @property
    def signature(self) -> str:
        """Stable identity used to match this hypothesis to an open ticket."""
        if self.kind == KIND_FEEDER:
            return f"feeder:{self.feeder_id}"
        if self.kind == KIND_DT:
            return f"dt:{self.dt_id}"
        return f"span:{self.dt_id}:{self.span_to}"


@dataclass
class SensorAlert:
    pole_id: str
    device_id: str
    kind: str          # impossible_dark | weak_signal
    detail: dict


@dataclass
class LocalizationResult:
    hypotheses: list[FaultHypothesis] = field(default_factory=list)
    sensor_alerts: list[SensorAlert] = field(default_factory=list)
    contradictions: list[dict] = field(default_factory=list)
    evaluated_dts: int = 0
    micros: float = 0.0


class Localizer:
    def __init__(self, graph: NetworkGraph, state: StateStore, cluster_radius_m: float = 55.0):
        self.g = graph
        self.state = state
        self.cluster_radius_m = cluster_radius_m

    # -- public --------------------------------------------------------------

    def run(self, dt_ids: list[str] | None = None, now: float | None = None) -> LocalizationResult:
        now = now or time.time()
        t0 = time.perf_counter()
        res = LocalizationResult()
        targets = dt_ids if dt_ids is not None else list(self.g.dt_poles)
        for dt_id in targets:
            if dt_id in self.g.dt_poles:
                res.evaluated_dts += 1
                self._run_dt(dt_id, now, res)
        self._escalate_feeders(res)
        if dt_ids is None:
            # Only on the full sweep: this walks every pole, and nothing about
            # it is urgent - a modem that has been quiet for half an hour can
            # wait another twelve seconds.
            self._sweep_silent_devices(now, res)
        res.micros = (time.perf_counter() - t0) * 1e6
        return res

    def _sweep_silent_devices(self, now: float, res: LocalizationResult) -> None:
        """Devices that stopped talking while their line is, as far as we know, fine.

        This is never an outage - silence is not evidence of darkness, and that
        asymmetry is most of our false-positive protection. But it is not
        nothing either. A pole whose modem is dead is a pole we are blind to,
        and the next fault underneath it gets localized with one less piece of
        evidence and a wider search corridor. It belongs on a maintenance list,
        and this is that list.

        A pole that is reporting DARK is excluded: it is talking to us, and its
        darkness is the outage path's business, not the fleet-health path's.
        """
        threshold = self.state.silence_threshold_s
        for pole_id, st in self.state.states.items():
            if not st.has_device or st.status == DARK or not st.last_msg_at:
                continue
            quiet_s = now - st.last_msg_at
            if quiet_s <= threshold:
                continue
            res.sensor_alerts.append(SensorAlert(
                pole_id=pole_id,
                device_id=st.device_id,
                kind="silent_device",
                detail={
                    "reason": (f"no message for {quiet_s / 60:.0f} minutes "
                               f"({quiet_s / 60 / 15:.0f} missed heartbeats). Nothing "
                               f"downstream reported loss of supply, so the line is "
                               f"probably fine and the modem is not."),
                    "dt_id": self.g.poles[pole_id].dt_id if pole_id in self.g.poles else None,
                    "quiet_s": round(quiet_s),
                    "battery_mv": st.battery_mv,
                    "rssi": st.rssi,
                    "fw": st.fw,
                },
            ))

    # -- evidence primitives -------------------------------------------------

    def _gasp_prob(self, pole_id: str, onset: float) -> float:
        """P(this pole would have told us it lost supply | it is dark).

        Zero for a pole with no device, for firmware 1.2.x (which never sends
        `power_lost`), and for a device that had already gone quiet before the
        outage - a dead modem cannot report anything, so its silence carries no
        information and must not be allowed to move the boundary.
        """
        st = self.state.states.get(pole_id)
        if st is None or not st.has_device:
            return 0.0
        if st.fw.startswith("1.2"):
            return 0.0
        if st.last_msg_at < onset - self.state.silence_threshold_s:
            return 0.0
        return GASP_P

    def _reported_live_since(self, pole_id: str, onset: float) -> bool:
        st = self.state.states.get(pole_id)
        return bool(st and st.status == LIVE and st.last_msg_at >= onset + LIVE_EVIDENCE_LAG_S)

    def _dark_since(self, pole_id: str) -> float | None:
        st = self.state.states.get(pole_id)
        return st.dark_since if st and st.status == DARK else None

    # -- per transformer -----------------------------------------------------

    def _run_dt(self, dt_id: str, now: float, res: LocalizationResult) -> None:
        pole_ids = self.g.dt_poles[dt_id]
        gasped = {p for p in pole_ids if self.state.states.get(p)
                  and self.state.states[p].status == DARK}
        if not gasped:
            return

        # ---- contradictions: a dark pole with a pole below it reporting light
        sensor_faults: set[str] = set()
        for p in gasped:
            onset = self._dark_since(p) or now
            live_below = [d for d in self.g.descendants(p, include_self=False)
                          if self._reported_live_since(d, onset)]
            if not live_below:
                continue
            if self._is_isolated_dark(p, gasped, dt_id):
                # Dark pole, lit poles below it, no other dark pole anywhere
                # near: its own lamp circuit or sensor failed. Not an outage.
                sensor_faults.add(p)
                st = self.state.states.get(p)
                res.sensor_alerts.append(SensorAlert(
                    pole_id=p,
                    device_id=st.device_id if st else "",
                    kind="impossible_dark",
                    detail={
                        "reason": "reports dark while poles downstream of it report live",
                        "dt_id": dt_id,
                        "live_below": live_below[:5],
                        "battery_mv": st.battery_mv if st else None,
                        "rssi": st.rssi if st else None,
                    },
                ))
            else:
                res.contradictions.append({
                    "dt_id": dt_id,
                    "pole_id": p,
                    "type": "topology_conflict",
                    "topology_source": self.g.dt_topology_source.get(dt_id, "unknown"),
                    "live_below": live_below[:5],
                })

        gasped -= sensor_faults
        if not gasped:
            return

        for cluster in self._cluster(dt_id, gasped):
            if len(cluster) == 1 and self._is_lamp_fault(next(iter(cluster)), now, res, dt_id):
                continue
            hyp = self._hypothesis(dt_id, cluster, now, res)
            if hyp is not None:
                res.hypotheses.append(hyp)

    def _is_lamp_fault(self, pole_id: str, now: float, res: LocalizationResult,
                       dt_id: str) -> bool:
        """One pole dark, nothing else. Line fault, or the pole's own lamp circuit?

        The two hypotheses make different predictions about the poles below it.
        If the span above this pole had failed, every pole downstream would be
        dark too, and each monitored one had its own ~70% chance to gasp. Their
        collective silence is the discriminator:

            L(line fault) / L(lamp circuit) = PROD (1 - g_p) over monitored
                                              poles downstream of this one

        Two silent monitored poles below leave the line-fault hypothesis 9% as
        likely as a failed lamp circuit, which is not something we should be
        waking a crew for. Zero poles below means the two hypotheses are
        genuinely indistinguishable right now, and we raise a low-confidence
        incident rather than sit on it.
        """
        onset = self._dark_since(pole_id) or now
        below = self.g.descendants(pole_id, include_self=False)
        monitored_below = [p for p in below if self._gasp_prob(p, onset) > 0]
        support = 1.0
        for p in monitored_below:
            support *= (1.0 - self._gasp_prob(p, onset))
        if not monitored_below or support >= LAMP_TAU:
            return False
        st = self.state.states.get(pole_id)
        res.sensor_alerts.append(SensorAlert(
            pole_id=pole_id,
            device_id=st.device_id if st else "",
            kind="impossible_dark",
            detail={
                "reason": (f"reports dark, but {len(monitored_below)} monitored poles downstream "
                           f"of it stayed silent instead of reporting their own loss of supply "
                           f"(a line fault here is {support:.1%} as likely as a failure of this "
                           f"pole's own lamp circuit or service fuse)"),
                "dt_id": dt_id,
                "monitored_below": len(monitored_below),
                "line_fault_relative_likelihood": round(support, 4),
                "battery_mv": st.battery_mv if st else None,
                "rssi": st.rssi if st else None,
            },
        ))
        return True

    def _is_isolated_dark(self, pid: str, gasped: set[str], dt_id: str) -> bool:
        """True when this dark pole has no dark company anywhere near it.

        Geometry, not the tree, because on an inferred transformer a 'dark pole
        with live children' is ambiguous between a broken sensor and a
        mis-inferred parent, and only geometry breaks the tie.
        """
        grid = self.g.dt_grids.get(dt_id)
        if grid is None:
            return True
        p = self.g.poles[pid]
        for other, _d in grid.neighbours(p.lat, p.lon, k=6, max_m=self.cluster_radius_m * 1.6):
            if other != pid and other in gasped:
                return False
        return True

    # -- clustering ----------------------------------------------------------

    def _cluster(self, dt_id: str, gasped: set[str]) -> list[set[str]]:
        """Group gasping poles into one set per physical fault."""
        parent = {p: p for p in gasped}

        def find(a: str) -> str:
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        def union(a: str, b: str) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[ra] = rb

        def simultaneous(a: str, b: str) -> bool:
            ta, tb = self._dark_since(a), self._dark_since(b)
            if ta is None or tb is None:
                return True
            return abs(ta - tb) <= MERGE_WINDOW_S

        # Tree connectivity: two gasping poles on the same root-to-leaf path
        # with only dark poles between them belong to the same fault.
        for p in gasped:
            cur = self.g.parent.get(p)
            hops = 0
            while cur is not None and hops < 40:
                if cur in parent:
                    if simultaneous(p, cur):
                        union(p, cur)
                    break
                hops += 1
                cur = self.g.parent.get(cur)

        # Geometry, but only where we guessed the tree. On a surveyed transformer
        # the tree is the truth and merging by distance would destroy real detail.
        if self.g.dt_topology_source.get(dt_id) != SURVEYED:
            grid = self.g.dt_grids.get(dt_id)
            if grid is not None:
                for p in gasped:
                    pole = self.g.poles[p]
                    for other, _d in grid.neighbours(pole.lat, pole.lon, k=6,
                                                     max_m=self.cluster_radius_m):
                        if other in parent and other != p and simultaneous(p, other):
                            union(p, other)

        groups: dict[str, set[str]] = {}
        for p in gasped:
            groups.setdefault(find(p), set()).add(p)
        return list(groups.values())

    # -- hypothesis construction --------------------------------------------

    def _lca(self, poles: set[str]) -> str | None:
        """Lowest common ancestor in our tree. None means the transformer."""
        it = iter(poles)
        cur = next(it)
        for p in it:
            cur = self._lca2(cur, p)
            if cur is None:
                return None
        return cur

    def _lca2(self, a: str, b: str) -> str | None:
        da, db = self.g.depth.get(a, 0), self.g.depth.get(b, 0)
        while da > db and a is not None:
            a = self.g.parent.get(a)
            da -= 1
        while db > da and b is not None:
            b = self.g.parent.get(b)
            db -= 1
        guard = 0
        while a != b and guard < 1000:
            if a is None or b is None:
                return None
            a, b = self.g.parent.get(a), self.g.parent.get(b)
            guard += 1
        return a if a == b else None

    def _hypothesis(self, dt_id: str, cluster: set[str], now: float,
                    res: LocalizationResult) -> FaultHypothesis | None:
        dt = self.g.dts.get(dt_id)
        if dt is None:
            return None
        pole_ids = self.g.dt_poles[dt_id]
        topo_src = self.g.dt_topology_source.get(dt_id, "inferred")
        onset = min((self._dark_since(p) for p in cluster if self._dark_since(p) is not None),
                    default=now)

        # ---- 5a. maximum-likelihood dark region: the LCA of every gasp -------
        root = self._lca(cluster)
        fragments = 1
        conflict_poles: list[str] = []
        if root is not None:
            subtree = self.g.descendants(root)
            conflict_poles = [p for p in subtree if self._reported_live_since(p, onset)]
            if conflict_poles:
                # Poles under our chosen root are demonstrably lit, so the tree
                # is wrong here. Retreat to the topmost gasping poles, each of
                # which is individually defensible, and say the tree disagreed.
                topmost = sorted(
                    (p for p in cluster if not any(a in cluster for a in self.g.ancestors(p))),
                    key=lambda p: -len([d for d in self.g.descendants(p) if d in cluster]),
                )
                fragments = max(1, len(topmost))
                root = topmost[0] if topmost else root

        if root is None:
            # Gasps span more than one root of this transformer: the transformer
            # itself, or its HT fuse, is the only common cause.
            return self._dt_hypothesis(dt, cluster, onset, now, topo_src, "multiple_roots")

        # ---- 5b. walk up while silence still permits a higher cut ------------
        corridor_edges, rel_likelihoods, stopped_by = self._corridor(root, onset)

        # ---- 6. transformer-wide? --------------------------------------------
        # Impact is reported for the maximum-likelihood dark region, not the
        # worst case: the corridor communicates the uncertainty separately.
        affected = set(self.g.descendants(root)) | cluster
        # ...but the DT-vs-span decision uses the *widest* region the corridor
        # still allows. If the corridor ran all the way to the transformer and
        # nothing under it is lit, blaming a span would be false precision: the
        # transformer or its HT fuse is the simpler explanation.
        widest = set(self.g.descendants(corridor_edges[-1][1])) | affected
        any_live = any(self._reported_live_since(p, onset) for p in pole_ids)
        if (not any_live and stopped_by == "transformer"
                and len(widest) >= max(3, 0.8 * len(pole_ids))):
            return self._dt_hypothesis(dt, widest, onset, now, topo_src, "all_poles_dark")

        # ---- assemble --------------------------------------------------------
        total = sum(rel_likelihoods)
        spans: list[CandidateSpan] = []
        for (parent_id, child_id), rel in zip(corridor_edges, rel_likelihoods, strict=False):
            s = self._span(parent_id, child_id)
            s.posterior = rel / total if total else 0.0
            spans.append(s)
        primary = spans[0]

        # Corridor runs upstream->downstream; its ends are the bracket we can defend.
        corridor_pts = [[spans[-1].from_lat, spans[-1].from_lon]] + \
                       [[s.to_lat, s.to_lon] for s in reversed(spans)]
        corridor_len = sum(s.length_m for s in spans)

        monitored_dark = len(cluster)
        households = self._households(dt, len(affected), len(pole_ids), False)
        pin_pole = self.g.poles.get(primary.to_pole)
        pincode = (pin_pole.pincode if pin_pole else dt.pincode) or dt.pincode
        ward = (pin_pole.ward if pin_pole else dt.ward) or dt.ward

        conf, band, factors = self._confidence(
            kind=KIND_SPAN, topo_src=topo_src, spans=spans, primary_posterior=primary.posterior,
            fragments=fragments, cluster=cluster, affected=affected, onset=onset,
            span_from=primary.from_pole, span_to=primary.to_pole,
            conflict_poles=conflict_poles, stopped_by=stopped_by,
        )

        return FaultHypothesis(
            kind=KIND_SPAN,
            dt_id=dt_id,
            feeder_id=dt.feeder_id,
            span_from=primary.from_pole,
            span_to=primary.to_pole,
            nav_lat=round((primary.from_lat + primary.to_lat) / 2, 6),
            nav_lon=round((primary.from_lon + primary.to_lon) / 2, 6),
            pincode=pincode,
            ward=ward,
            pincode_inferred=bool(pin_pole.pincode_inferred) if pin_pole else True,
            candidate_spans=spans,
            corridor=corridor_pts,
            corridor_length_m=round(corridor_len, 1),
            affected_poles=sorted(affected),
            confirmed_dark=sorted(cluster),
            monitored_dark=monitored_dark,
            households=households,
            confidence=conf,
            band=band,
            factors=factors,
            topology_source=topo_src,
            first_symptom_at=onset,
            fragments=fragments,
        )

    def _corridor(self, root: str, onset: float) -> tuple[list[tuple[str | None, str]], list[float], str]:
        """Candidate cut edges from the most likely upwards, with their relative
        likelihoods.

        Element 0 is the maximum-likelihood cut: the edge immediately above the
        smallest subtree that contains every gasp. Each further element moves the
        cut one span upstream, and is kept only while the accumulated silence of
        the monitored poles it would newly darken leaves it plausible.
        """
        edges: list[tuple[str | None, str]] = [(self.g.parent.get(root), root)]
        rels: list[float] = [1.0]
        rel = 1.0
        cur = root
        covered = set(self.g.descendants(root))
        stopped_by = "transformer"
        for _ in range(MAX_CORRIDOR_EDGES):
            u = self.g.parent.get(cur)
            if u is None:
                stopped_by = "transformer"
                break
            # Poles that would newly be dark if the cut were one span higher.
            newly = [p for p in self.g.descendants(u) if p not in covered]
            if any(self._reported_live_since(p, onset) for p in newly):
                stopped_by = "live_pole"      # hard stop: proof that u is energized
                break
            for p in newly:
                rel *= (1.0 - self._gasp_prob(p, onset))
            if rel < TAU:
                stopped_by = "silence"        # too many silent monitored poles
                break
            covered.update(newly)
            edges.append((self.g.parent.get(u), u))
            rels.append(rel)
            cur = u
        return edges, rels, stopped_by

    def _dt_hypothesis(self, dt, affected: set[str], onset: float, now: float,
                       topo_src: str, why: str) -> FaultHypothesis:
        pole_ids = self.g.dt_poles[dt.dt_id]
        confirmed = sorted(p for p in affected
                           if self.state.states.get(p) and self.state.states[p].status == DARK)
        detail = {
            "all_poles_dark": "Every pole under this transformer is dark and none below it is lit.",
            "multiple_roots": "Poles on separate lines out of this transformer went dark together.",
        }[why]
        factors = [
            Factor("scope", 1.0, detail),
            Factor("corroboration", 1.0 if len(confirmed) >= 5 else 0.85,
                   f"{len(confirmed)} poles reported loss of supply."),
        ]
        if topo_src != SURVEYED:
            factors.append(Factor("topology", 1.0,
                                  "A transformer-level answer does not depend on pole ordering, "
                                  "so the missing survey does not affect this one."))
        conf = 1.0
        for f in factors:
            conf *= f.weight
        conf = min(0.97, conf)
        return FaultHypothesis(
            kind=KIND_DT,
            dt_id=dt.dt_id,
            feeder_id=dt.feeder_id,
            span_from=None, span_to=None,
            nav_lat=dt.lat, nav_lon=dt.lon,
            pincode=dt.pincode, ward=dt.ward, pincode_inferred=False,
            candidate_spans=[], corridor=[[dt.lat, dt.lon]], corridor_length_m=0.0,
            affected_poles=sorted(set(pole_ids) | affected),
            confirmed_dark=confirmed,
            monitored_dark=len(confirmed),
            households=dt.households_served,
            confidence=round(conf, 3),
            band="high" if conf >= 0.72 else "medium",
            factors=factors,
            topology_source=topo_src,
            first_symptom_at=onset,
        )

    def _span(self, parent_id: str | None, child_id: str) -> CandidateSpan:
        child = self.g.poles[child_id]
        if parent_id is None:
            dt = self.g.dts[child.dt_id]
            flat, flon = dt.lat, dt.lon
        else:
            p = self.g.poles[parent_id]
            flat, flon = p.lat, p.lon
        return CandidateSpan(
            from_pole=parent_id,
            to_pole=child_id,
            from_lat=flat, from_lon=flon,
            to_lat=child.lat, to_lon=child.lon,
            length_m=distance_m(flat, flon, child.lat, child.lon),
            edge_confidence=self.g.edge_conf.get(child_id, 0.5),
            source=self.g.edge_source.get(child_id, "inferred"),
        )

    def _households(self, dt, affected: int, total: int, dt_wide: bool) -> int:
        if total <= 0:
            return 0
        if dt_wide:
            return dt.households_served
        return int(round(dt.households_served * affected / total))

    # -- confidence ----------------------------------------------------------

    def _confidence(self, *, kind: str, topo_src: str, spans: list[CandidateSpan],
                    primary_posterior: float, fragments: int, cluster: set[str],
                    affected: set[str], onset: float, span_from: str | None,
                    span_to: str | None, conflict_poles: list[str],
                    stopped_by: str) -> tuple[float, str, list[Factor]]:
        """Multiplicative, and every term is a sentence the operator can read."""
        factors: list[Factor] = []

        n = len(spans)
        if n == 1:
            factors.append(Factor("boundary", 0.98,
                                  "The fault is bracketed to a single span: the pole above it is "
                                  "confirmed live and the pole below it confirmed dark."))
        else:
            total_m = sum(s.length_m for s in spans)
            # The corridor still brackets the fault even when it is several spans
            # long, so a low posterior on the single best span must not collapse
            # the whole score. Calibrated against "the crew arrives within one
            # span of the break", which is the claim we actually make on screen.
            factors.append(Factor("boundary", 0.45 + 0.55 * primary_posterior,
                                  f"{n} spans are consistent with the reports because the poles "
                                  f"between them have no working device. Search the {total_m:.0f} m "
                                  f"corridor; the highlighted span is {primary_posterior:.0%} likely."))

        if topo_src == SURVEYED:
            factors.append(Factor("topology", 1.0,
                                  "Pole ordering for this transformer is surveyed, so the span "
                                  "identity is exact."))
        else:
            edge_conf = sum(s.edge_confidence for s in spans) / max(1, len(spans))
            factors.append(Factor("topology", 0.62 + 0.35 * edge_conf,
                                  f"Pole ordering was inferred from pole coordinates "
                                  f"(edge confidence {edge_conf:.2f}). The location is good to "
                                  f"about one pole; the pole IDs may be off by one."))

        n_conf = len(cluster)
        if n_conf >= 5:
            factors.append(Factor("corroboration", 1.0,
                                  f"{n_conf} poles independently reported loss of supply."))
        elif n_conf >= 2:
            factors.append(Factor("corroboration", 0.9,
                                  f"Only {n_conf} poles reported loss of supply."))
        else:
            factors.append(Factor("corroboration", 0.65,
                                  "One pole reported loss of supply and nothing else has "
                                  "corroborated it yet."))

        if fragments > 1:
            factors.append(Factor("coherence", 1.0 / (1.0 + 0.20 * (fragments - 1)),
                                  f"The dark region did not form one subtree on the inferred "
                                  f"topology ({fragments} pieces); grouped by geometry instead."))
        if conflict_poles:
            factors.append(Factor("conflict", 0.7,
                                  f"{len(conflict_poles)} pole(s) inside the presumed dark region "
                                  f"are still reporting power. The recorded topology is wrong here."))
        if stopped_by == "silence" and len(spans) >= MAX_CORRIDOR_EDGES:
            factors.append(Factor("reach", 0.8,
                                  "The corridor was truncated at its length limit; the fault may "
                                  "be further upstream."))

        conf = 1.0
        for f in factors:
            conf *= f.weight
        conf = max(0.05, min(0.98, conf))
        band = "high" if conf >= 0.72 else ("medium" if conf >= 0.50 else "low")
        return round(conf, 3), band, factors

    # -- feeder escalation ---------------------------------------------------

    def _escalate_feeders(self, res: LocalizationResult) -> None:
        """Several transformers on one feeder dying together is one HT fault."""
        by_feeder: dict[str, list[FaultHypothesis]] = {}
        for h in res.hypotheses:
            if h.kind == KIND_DT:
                by_feeder.setdefault(h.feeder_id, []).append(h)

        for feeder_id, hyps in by_feeder.items():
            dts_on_feeder = self.g.feeder_dts.get(feeder_id, [])
            if len(hyps) < FEEDER_MIN_DTS or len(hyps) < FEEDER_MIN_FRACTION * len(dts_on_feeder):
                continue
            times = [h.first_symptom_at for h in hyps]
            if max(times) - min(times) > FEEDER_WINDOW_S:
                continue

            feeder = self.g.feeders.get(feeder_id)
            nav_lat = feeder.substation_lat if feeder else sum(
                self.g.dts[h.dt_id].lat for h in hyps) / len(hyps)
            nav_lon = feeder.substation_lon if feeder else sum(
                self.g.dts[h.dt_id].lon for h in hyps) / len(hyps)
            affected: list[str] = []
            confirmed: list[str] = []
            households = 0
            for h in hyps:
                affected.extend(h.affected_poles)
                confirmed.extend(h.confirmed_dark)
                households += h.households
            factors = [
                Factor("scope", 1.0,
                       f"{len(hyps)} of {len(dts_on_feeder)} transformers on {feeder_id} lost "
                       f"supply within {max(times) - min(times):.0f}s of each other. The only "
                       f"common element is the 11 kV feeder."),
                Factor("corroboration", 1.0, f"{len(confirmed)} poles reported loss of supply."),
            ]
            conf = min(0.97, 0.80 + 0.03 * len(hyps))
            for h in hyps:
                res.hypotheses.remove(h)
            res.hypotheses.append(FaultHypothesis(
                kind=KIND_FEEDER,
                dt_id=None,
                feeder_id=feeder_id,
                span_from=None, span_to=None,
                nav_lat=round(nav_lat, 6), nav_lon=round(nav_lon, 6),
                pincode=next((h.pincode for h in hyps if h.pincode), ""),
                ward=next((h.ward for h in hyps if h.ward), ""),
                pincode_inferred=False,
                candidate_spans=[], corridor=[[nav_lat, nav_lon]], corridor_length_m=0.0,
                affected_poles=sorted(set(affected)),
                confirmed_dark=sorted(set(confirmed)),
                monitored_dark=len(set(confirmed)),
                households=households,
                confidence=round(conf, 3), band="high", factors=factors,
                topology_source="surveyed",
                first_symptom_at=min(times),
                child_dt_ids=[h.dt_id for h in hyps if h.dt_id],
            ))
