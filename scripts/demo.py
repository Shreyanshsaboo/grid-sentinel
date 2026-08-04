#!/usr/bin/env python3
"""Drive every item on the brief's self-check list against a running instance.

This is the script to run if you have five minutes and want to know whether the
system does what it claims. Each scenario is injected through the simulator's
public API, observed through the same REST endpoints the console uses, and
scored PASS/FAIL on the spot. Nothing here reads internal state, and nothing is
asserted from a constant.

    python scripts/demo.py --base-url http://localhost:8000

    -- one span fault      -> exactly one ticket, located, with a PIN code
    -- three faults at once-> three tickets, not one and not thirty
    -- dead modem          -> no ticket, ever
    -- scheduled outage    -> no ticket, and a stated reason for suppressing it
    -- repair              -> auto-verified from telemetry, nobody clicked anything
    -- resolved while dark -> the system pushes back and refuses to close

Exit code is 0 only if every scenario passes.

Timing note: detection is deliberately debounced (12-40 s depending on how many
poles went dark), and restoration verification holds for 30 s after 85% of the
monitored poles report back. So a full run takes ~4-6 minutes of mostly waiting.
`--quick` skips the two slowest scenarios.
"""

from __future__ import annotations

import argparse
import sys
import time

import httpx

PASS, FAIL, INFO = "PASS", "FAIL", "    "


class Demo:
    def __init__(self, base: str, verbose: bool = False):
        self.base = base.rstrip("/")
        self.c = httpx.Client(timeout=60, base_url=self.base)
        self.results: list[tuple[str, bool, str]] = []
        self.verbose = verbose

    # -- plumbing ------------------------------------------------------------

    def get(self, path: str, **kw) -> dict:
        r = self.c.get(path, **kw)
        r.raise_for_status()
        return r.json()

    def post(self, path: str, **kw):
        return self.c.post(path, **kw)

    def say(self, msg: str, marker: str = INFO) -> None:
        print(f"  {marker}  {msg}", flush=True)

    def score(self, name: str, ok: bool, detail: str) -> bool:
        self.results.append((name, ok, detail))
        print(f"  {PASS if ok else FAIL}  {name}\n        {detail}\n", flush=True)
        return ok

    def open_incidents(self) -> list[dict]:
        return self.get("/api/v1/incidents", params={"status": "open"})["incidents"]

    def quiesce(self, timeout: float = 90) -> None:
        """Return the network to a quiet state before a scenario.

        `sim/reset` is synchronous - it repairs every fault, revives every
        device and drains the outbox before returning - so the only thing left
        to wait for is the engine noticing and closing the tickets.
        """
        self.post("/api/v1/sim/reset")
        deadline = time.time() + timeout
        while time.time() < deadline:
            h = self.get("/api/v1/health")
            if not self.open_incidents() and h["pole_states"].get("dark", 0) == 0:
                time.sleep(2)
                return
            time.sleep(1.5)
        self.say("network did not go quiet within the timeout; results may be noisy")

    def wait_for_incident(self, dt_id: str, since: float, timeout: float = 120) -> dict | None:
        """Wait for a ticket on `dt_id` raised after `since`.

        Matching on the transformer as well as the timestamp matters: with two
        scenarios in flight, "the newest open ticket" is not necessarily the one
        this scenario caused. Getting this wrong is how an earlier version of the
        performance harness reported faults as undetected that had in fact been
        detected perfectly.
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            mine = [i for i in self.open_incidents()
                    if i["dt_id"] == dt_id and _ts(i["detected_at"]) >= since - 1]
            if mine:
                return max(mine, key=lambda i: i["affected_pole_count"])
            time.sleep(1)
        return None

    def wait_for_status(self, inc_id: str, statuses: tuple[str, ...],
                        timeout: float = 150) -> dict | None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            row = self.get(f"/api/v1/incidents/{inc_id}")
            if row["status"] in statuses:
                return row
            time.sleep(1)
        return None

    # -- scenarios -----------------------------------------------------------

    def scenario_one_span(self) -> tuple[bool, str | None, str | None]:
        """Self-check: 'Injected a span fault. Got exactly one ticket, correctly
        located, with a PIN code.'"""
        print("\n[1/6] One span fault -> exactly one ticket, located, with a PIN")
        self.quiesce()
        before = {i["id"] for i in self.open_incidents()}
        t0 = time.time()
        inj = self.post("/api/v1/sim/fault/span",
                        json={"topology": "surveyed", "min_downstream": 6}).json()
        truth = inj["broke"]
        self.say(f"broke {truth['upstream_pole']} -> {truth['downstream_pole']} "
                 f"on {truth['dt_id']} ({inj['truly_dark_poles']} poles truly dark, "
                 f"{inj.get('dying_gasps_sent', '?')} dying gasps arrived, "
                 f"{inj.get('dying_gasps_lost', '?')} never made it - "
                 f"that loss is the problem, not a bug)")

        inc = self.wait_for_incident(truth["dt_id"], t0)
        if inc is None:
            self.score("one span fault -> one ticket", False,
                       "no ticket appeared within 120 s. Check /api/v1/suppressions and "
                       "the debounce count on /api/v1/health.")
            return False, None, inj["fault_id"]

        new = [i for i in self.open_incidents() if i["id"] not in before]
        detail = self.get(f"/api/v1/incidents/{inc['id']}")
        exact = (inc["span_from"] == truth["upstream_pole"]
                 and inc["span_to"] == truth["downstream_pole"])
        in_corridor = any(s["from_pole"] == truth["upstream_pole"]
                          and s["to_pole"] == truth["downstream_pole"]
                          for s in detail["candidate_spans"])
        has_pin = bool(inc["pincode"])
        has_nav = inc["nav"] and all(v is not None for v in inc["nav"])

        self.say(f"ticket {inc['id']}: {inc['span_from']} -> {inc['span_to']}  "
                 f"{inc['nav'][0]:.6f},{inc['nav'][1]:.6f}  PIN {inc['pincode']}"
                 f"{' (inferred)' if inc['pincode_inferred'] else ''}")
        self.say(f"{inc['affected_pole_count']} poles / ~{inc['households_affected']} "
                 f"households, confidence {inc['confidence']:.2f} "
                 f"({inc['confidence_band']}), detected in {inc['detect_latency_s']:.0f} s")
        self.say(f"exact span: {exact}   true span inside the reported corridor: "
                 f"{in_corridor} ({len(detail['candidate_spans'])} candidates, "
                 f"{inc['corridor_length_m']:.0f} m)")
        if self.verbose:
            for f in detail["confidence_factors"]:
                self.say(f"  - {f.get('detail') or f}")

        ok = len(new) == 1 and has_pin and has_nav and (exact or in_corridor)
        self.score("one span fault -> exactly one ticket, located, with a PIN", ok,
                   f"{len(new)} new ticket(s); PIN {'present' if has_pin else 'MISSING'}; "
                   f"navigable coordinates {'present' if has_nav else 'MISSING'}; "
                   f"true span {'reported exactly' if exact else 'in corridor' if in_corridor else 'NOT FOUND'}")
        return ok, inc["id"], inj["fault_id"]

    def scenario_three_faults(self) -> bool:
        """Self-check: 'Injected three simultaneous faults. Got three tickets,
        not one and not thirty.'"""
        print("\n[2/6] Three simultaneous faults -> three tickets")
        self.quiesce()
        before = {i["id"] for i in self.open_incidents()}

        # Three *different* transformers, chosen explicitly rather than through
        # /sim/fault/storm. Storm picks its targets at random and can land two
        # breaks on one transformer within 55 m of each other, which the system
        # deliberately merges into one ticket (DECISIONS.md #15). That merge is
        # correct behaviour, so letting it happen here would fail the demo for
        # doing the right thing. The claim under test is that faults on separate
        # lines stay separate.
        # Skip any transformer covered by a planned shutdown that is live right
        # now - the seeded feed has one. A fault inside a published window is
        # only ticketed if the dark region does *not* match the scope of the
        # planned work, so whether it produces a ticket depends on how much of
        # that transformer went dark. That is scenario 4's subject, and letting
        # it decide the outcome here would make this scenario measure the wrong
        # thing.
        busy = set()
        for w in self.get("/api/v1/scheduled-outages/state")["windows"]:
            if w.get("active_now"):
                busy.add(w["target_id"])
        pool = [t for t in self.get("/api/v1/network/transformers")["transformers"]
                if t["pole_count"] >= 20
                and t["dt_id"] not in busy and t["feeder_id"] not in busy][:3]
        injected = []
        for t in pool:
            r = self.post("/api/v1/sim/fault/span",
                          json={"dt_id": t["dt_id"], "min_downstream": 4})
            if r.status_code != 200:
                continue
            body = r.json()
            injected.append({"dt_id": t["dt_id"], "fault_id": body["fault_id"],
                             **body["broke"], "truly_dark_poles": body["truly_dark_poles"]})
        inj = {"injected": injected}
        for f in inj["injected"]:
            self.say(f"broke {f['upstream_pole']} -> {f['downstream_pole']} on "
                     f"{f['dt_id']} ({f['truly_dark_poles']} poles dark)")
        want_dts = {f["dt_id"] for f in inj["injected"]}

        # Wait out the longest debounce, then let it settle. Three separate
        # transformers each raise on their own clock.
        deadline = time.time() + 120
        new: list[dict] = []
        while time.time() < deadline:
            new = [i for i in self.open_incidents() if i["id"] not in before]
            if len(new) >= len(inj["injected"]):
                break
            time.sleep(2)
        time.sleep(5)
        new = [i for i in self.open_incidents() if i["id"] not in before]
        got_dts = {i["dt_id"] for i in new}

        for i in new:
            # A cluster covering a whole transformer is reported as a transformer
            # fault and has no span - span-level precision there would be false
            # precision, so it prints as the transformer rather than "None -> None".
            where = (f"{i['span_from']} -> {i['span_to']}" if i["span_to"]
                     else f"{i['kind']} fault at {i['dt_id']}")
            self.say(f"ticket {i['id']} on {i['dt_id']}: {where}, "
                     f"{i['affected_pole_count']} poles")
        ok = len(new) == len(inj["injected"]) and got_dts >= want_dts
        self.score("three simultaneous faults -> three separate tickets", ok,
                   f"{len(inj['injected'])} faults injected on {len(want_dts)} transformers, "
                   f"{len(new)} tickets raised on {len(got_dts)}. "
                   f"(One ticket for all three would mean the grouping is too greedy; "
                   f"thirty would mean it is not grouping at all.)")
        for f in inj["injected"]:
            self.post(f"/api/v1/sim/repair/{f['fault_id']}")
        return ok

    def scenario_dead_modem(self) -> bool:
        """Self-check: 'Killed a device's telemetry with power still on. Did not
        get a fault ticket.'"""
        print("\n[3/6] Dead modem, line still energized -> no ticket")
        self.quiesce()
        before = {i["id"] for i in self.open_incidents()}
        killed = [self.post("/api/v1/sim/noise/dead-device", json={}).json()["pole_id"]
                  for _ in range(3)]
        self.say(f"killed the modems on {', '.join(killed)} - the line stays live, "
                 f"the devices simply stop talking")

        # A silent device is only *unknown*, never dark, so no amount of waiting
        # turns this into an outage. Wait past the longest debounce anyway, and
        # push a heartbeat round through so the rest of the fleet is heard from.
        self.post("/api/v1/sim/heartbeats", params={"seconds": 900})
        time.sleep(50)
        new = [i for i in self.open_incidents() if i["id"] not in before]
        health = self.get("/api/v1/health")
        silent = health["pole_states"].get("silent", 0)

        self.say(f"{silent} poles are currently silent across the network "
                 f"(~4% of the fleet is offline at any moment, by design)")
        self.say(f"open outage tickets attributable to them: {len(new)}")
        ok = len(new) == 0
        self.score("dead modem with power on -> no fault ticket", ok,
                   f"{len(new)} ticket(s) raised. Silence is treated as *unknown*, never as "
                   f"darkness - only a dying gasp or the tree constraints can make a pole "
                   f"dark. These poles surface under /api/v1/device-alerts once they pass "
                   f"the silence threshold, which is a maintenance job, not an outage.")
        for p in killed:
            self.post("/api/v1/sim/noise/revive-device", json={"pole_id": p})
        return ok

    def scenario_scheduled_outage(self) -> bool:
        """Self-check: 'Ran a scheduled outage. Did not get a fault ticket.'"""
        print("\n[4/6] Published load shedding -> suppressed, not ticketed")
        self.quiesce()
        before = {i["id"] for i in self.open_incidents()}
        sup_before = len(self.get("/api/v1/suppressions")["suppressed"])
        inj = self.post("/api/v1/sim/scheduled-outage",
                        json={"scope": "dt", "minutes": 60, "publish": True}).json()
        self.say(f"the department published {inj['scheduled_outage_id']}: "
                 f"{inj['scope']} {inj['target_id']} down for 60 minutes "
                 f"({inj['truly_dark_poles']} poles go dark, "
                 f"{inj.get('dying_gasps_sent', '?')} gasps arrive)")

        time.sleep(50)
        new = [i for i in self.open_incidents()
               if i["id"] not in before and i["dt_id"] == inj["target_id"]]
        sup = self.get("/api/v1/suppressions")["suppressed"]
        mine = [s for s in sup if s.get("target_id") in (inj["target_id"],
                                                         inj["scheduled_outage_id"])]
        if mine:
            self.say(f"suppressed with a stated reason: {mine[0]['detail']}")

        ok = len(new) == 0 and len(sup) > sup_before
        self.score("published scheduled outage -> no fault ticket", ok,
                   f"{len(new)} ticket(s), {len(sup) - sup_before} new suppression record(s). "
                   f"Suppression is by *scope*, not by time window: if only part of "
                   f"{inj['target_id']} had gone dark inside this window it would still be "
                   f"ticketed, because that is a snapped wire on a bad afternoon.")
        self.post(f"/api/v1/sim/repair/{inj['fault_id']}")
        return ok

    def scenario_auto_verify(self) -> bool:
        """Self-check: 'Repaired a fault. Ticket auto-verified from telemetry
        without me clicking resolved.'"""
        print("\n[5/6] Repair -> ticket verifies itself from telemetry")
        self.quiesce()
        t0 = time.time()
        # A large span deliberately, so the debounce takes the 12 s fast path.
        # With a small one, losing a few dying gasps can leave a single confirmed
        # dark pole with monitored poles below it - which is held for a full 15
        # minutes on purpose, because that wait is what distinguishes a snapped
        # span from a failed lamp circuit. Correct behaviour, wrong scenario to
        # demonstrate restoration with.
        inj = self.post("/api/v1/sim/fault/span", json={"min_downstream": 25}).json()
        inc = self.wait_for_incident(inj["broke"]["dt_id"], t0)
        if inc is None:
            return self.score("repair -> auto-verified without anyone clicking", False,
                              "the fault never produced a ticket, so there was nothing to verify")
        self.say(f"ticket {inc['id']} is open at status '{inc['status']}' - nobody has "
                 f"touched it, and nobody will")

        t_repair = time.time()
        self.post(f"/api/v1/sim/repair/{inj['fault_id']}")
        self.say("crew reconnects the span; devices boot and send power_restored")
        row = self.wait_for_status(inc["id"], ("verified", "closed"), timeout=150)
        if row is None:
            row = self.get(f"/api/v1/incidents/{inc['id']}")
            return self.score("repair -> auto-verified without anyone clicking", False,
                              f"still at '{row['status']}' after 150 s with "
                              f"{row['restored_fraction']:.0%} of monitored poles reporting back")

        took = time.time() - t_repair
        never_clicked = row["resolved_at"] is None
        line = next((e["message"] for e in row["timeline"]
                     if e["kind"] in ("verified", "closed")), "")
        self.say(f"status is now '{row['status']}' after {took:.0f} s, "
                 f"{row['restored_fraction']:.0%} of monitored poles reporting supply")
        self.say(f'audit trail says: "{line}"')
        ok = never_clicked
        self.score("repair -> auto-verified without anyone clicking", ok,
                   f"verified {took:.0f} s after the repair; no operator marked it resolved "
                   f"({'confirmed - resolved_at is empty' if never_clicked else 'resolved_at is set, which should not happen'})")
        return ok

    def scenario_disputed(self) -> bool:
        """Self-check: 'Marked a ticket resolved while the poles were still dark.
        The system pushed back.'"""
        print("\n[6/6] Crew marks it fixed while the poles are dark -> pushed back")
        self.quiesce()
        t0 = time.time()
        inj = self.post("/api/v1/sim/fault/span", json={"min_downstream": 25}).json()
        inc = self.wait_for_incident(inj["broke"]["dt_id"], t0)
        if inc is None:
            return self.score("resolved while dark -> disputed and not closed", False,
                              "the fault never produced a ticket")

        self.post(f"/api/v1/incidents/{inc['id']}/transition",
                  json={"to": "acknowledged", "actor": "Demo Operator"})
        self.post(f"/api/v1/incidents/{inc['id']}/transition",
                  json={"to": "crew_assigned", "actor": "Demo Operator", "crew_id": "CREW-11"})
        r = self.post(f"/api/v1/incidents/{inc['id']}/transition",
                      json={"to": "resolved", "actor": "CREW-11",
                            "note": "replaced the jumper"})
        pushback = r.json().get("message", "")
        self.say(f'CREW-11 reports it fixed. System: "{pushback}"')

        row = self.get(f"/api/v1/incidents/{inc['id']}")
        closed = self.post(f"/api/v1/incidents/{inc['id']}/close")
        self.say(f"operator then tries to close it: HTTP {closed.status_code} - "
                 f"{closed.json().get('detail', '')}")

        ok = (row["restoration_disputed"] and row["status"] == "resolved"
              and closed.status_code == 409)
        self.score("resolved while dark -> disputed, and close is refused", ok,
                   f"restoration_disputed={row['restoration_disputed']}, "
                   f"status='{row['status']}', restored_fraction="
                   f"{row['restored_fraction']:.0%}, close returned {closed.status_code}. "
                   f"There is no override: close() raises on any ticket telemetry has not "
                   f"verified.")

        # Now actually repair it, and watch the same ticket verify and close.
        self.post(f"/api/v1/sim/repair/{inj['fault_id']}")
        row = self.wait_for_status(inc["id"], ("verified", "closed"), timeout=150)
        if row:
            self.say(f"after the real repair the same ticket reached '{row['status']}' "
                     f"on its own")
        return ok

    # -- driver --------------------------------------------------------------

    def run(self, quick: bool = False) -> int:
        health = self.get("/api/v1/health")
        n = health["network"]
        print(f"\ngrid-sentinel demo against {self.base}")
        print(f"{n['poles']} poles, {n['dts']} transformers "
              f"({n['dts_surveyed']} surveyed, {n['dts_inferred']} with the pole ordering "
              f"inferred), {n['feeders']} feeders")
        print(f"AI crew brief: {'Claude ' + health['ai']['model'] if health['ai']['enabled'] else 'deterministic template (no API key set)'}")

        ok1, _inc_id, fault_id = self.scenario_one_span()
        if fault_id:
            self.post(f"/api/v1/sim/repair/{fault_id}")
        self.scenario_three_faults()
        self.scenario_dead_modem()
        self.scenario_scheduled_outage()
        if not quick:
            self.scenario_auto_verify()
            self.scenario_disputed()
        else:
            print("\n[5/6] [6/6] skipped (--quick)")
        self.quiesce()

        print("\n" + "=" * 72)
        for name, ok, _ in self.results:
            print(f"  {PASS if ok else FAIL}  {name}")
        failed = sum(1 for _, ok, _ in self.results if not ok)
        print("=" * 72)
        print(f"  {len(self.results) - failed}/{len(self.results)} scenarios passed\n")
        return 1 if failed else 0


def _ts(iso: str) -> float:
    from datetime import datetime
    return datetime.fromisoformat(iso).timestamp()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--base-url", default="http://localhost:8000")
    ap.add_argument("--quick", action="store_true",
                    help="skip the two restoration scenarios (~3 minutes faster)")
    ap.add_argument("-v", "--verbose", action="store_true",
                    help="print the confidence factors shown to the operator")
    args = ap.parse_args()
    demo = Demo(args.base_url, verbose=args.verbose)
    try:
        sys.exit(demo.run(quick=args.quick))
    except httpx.HTTPError as exc:
        print(f"\n  cannot reach {args.base_url}: {exc}\n"
              f"  Is the stack up? `docker compose up`, then retry.\n")
        sys.exit(2)


if __name__ == "__main__":
    main()
