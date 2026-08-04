# Decision log

Newest first. Each entry: what I chose, what I rejected, and why. Assumptions I
made where the brief was ambiguous are marked **ASSUMPTION** — those are the
ones to argue with.

---

## 25. Cancelling a ticket suppresses its dark region until the poles come back

**Chose:** remember the cancelled region — its pole set and signature — and
filter any later hypothesis that matches it, with one line in the Filtered tab
saying which cancellation is doing the filtering. The record is dropped as soon
as any of those poles reports supply back.

**Rejected:** treating cancel as "drop the ticket", which is what it did first.

**Why.** The poles are still dark after a cancellation — that is the normal
case, because the usual reason to cancel is darkness the operator can explain
and the system cannot. The next detection pass re-localized the same region,
`_find_match` looked only at *open* tickets, found nothing, and raised the
identical fault under a new id forty seconds later. Cancel, watch it come back,
cancel again. An operator judgement that does not stick is worse than no button
at all.

The expiry matters as much as the suppression: the ruling was about one stretch
of darkness, not about that wire forever. Once the region reports supply back
the record goes, and a genuine fault there tomorrow raises a ticket normally.
Both directions have tests, and the suppression is logged once per cancellation
rather than once per pass so decision 11 — everything suppressed is visible,
with a sentence — does not turn the Filtered tab into a heartbeat.

**ASSUMPTION:** cancelling means "this dark region is not a dispatch", not "this
particular ticket is untidy". If the department wants the second meaning, this
is the entry to argue with.

## 24. Scheduled-outage scope is scored over the whole scope, not per hypothesis

**Chose:** compare the published shutdown's scope against how much of that
scope is dark *right now*.

**Rejected:** comparing it against the size of the individual hypothesis, which
is what I shipped first.

**Why.** Decision 12 says suppression must match the *scope* of the planned
work, and it does — but I applied the test one hypothesis at a time. A
transformer-wide shutdown does not reliably produce a single clean dark subtree:
poles gasp at slightly different moments, and a few sit behind a mis-inferred
parent, so the localizer correctly reports one large cluster plus a couple of
small fragments. The large cluster matched the scope and was suppressed; a
five-pole fragment *of the same planned shutdown* failed the scope test, was
labelled "right time, wrong shape", and became a ticket.

So the system cried wolf during exactly the event the mechanism exists to stay
quiet through. Found by `scripts/demo.py`, which is the reason that script
scores PASS/FAIL rather than printing output for a human to skim: a published
52-pole shutdown produced one suppression record and one five-pole false ticket,
and the run failed.

The half that had to survive the fix is the one decision 12 is about — a real
fault during a published window still darkens only its own stretch of line, so
the scope stays mostly lit and it is still ticketed. Both directions have tests.

## 23. Restoration is judged on the poles that reported darkness, not on every affected pole

**Chose:** the denominator of the restored fraction is the poles that actually
gasped, plus any other affected pole that later reports supply back.

**Rejected:** the whole monitored affected set, which is what I shipped first.

**Why.** Only ~70% of poles manage a dying gasp. The rest are *inferred* dark
because they hang below one that did — and a pole that never reported darkness
has nothing to send when supply returns. Its device was already quiet, so the
next thing we hear from it is an ordinary heartbeat, up to 15 minutes later.
Counting those poles in the denominator let poles that produced no evidence of
darkness veto the restoration of poles that did: measured against a live
instance, tickets sat at a restored fraction of **0.72** with every pole in the
area demonstrably energized, and would not verify until a full heartbeat interval
had passed. That fails the brief's 120 s restoration target for no good reason.

The fix is the asymmetry the localizer is already built on — *a gasp is proof of
dark, a heartbeat is proof of light, silence is not evidence* — applied to
restoration as well. Poles outside the gasp set that do report in are added to
both sides of the ratio, so they can only help, never block. A pole that gasped
and stays dark still blocks, which is the half that matters. Two tests pin both
halves.

**Known gap:** the gasp set is in memory and not persisted, so a ticket carried
across a restart falls back to the old whole-set behaviour and waits for
heartbeats. Persisting it needs a schema column, and this system has no migration
path on purpose (decision 6); I judged a slow verify after a mid-outage restart
to be a better trade than a column that breaks an existing volume.

## 22. Open tickets are rebuilt in memory on restart, not just counted

**Chose:** `load_open()` reconstructs the `LiveIncident` working objects from
their database rows.

**Rejected:** what was there — reading the rows only to advance the id counter.

**Why.** Open tickets live in memory during a run and are mirrored to the
database. Reloading only the rows made every ticket that outlived a restart a
zombie: the restoration check iterates the in-memory set, so nothing ever
examined them, and they could not close *even after the poles came back*.
Worse, `_find_match` also iterates that set, so new evidence for the same
snapped wire raised a **second** ticket beside the first. I found this because a
measurement run kept stalling on a ticket that would not clear, which is the
second time in this project that a harness caught a product bug rather than a
measurement bug.

The one thing not reconstructed is `confirmed_dark` (see decision 23) — it is
only meaningful inside the debounce window, which a ticket that exists is past.

## 21. Measurement harness attributed incidents to faults by timestamp alone

**Chose:** attribute by transformer *and* freshness, and drain the network
between trials.

**Rejected:** publishing the first set of numbers I measured.

**Why.** My first performance run reported 4 of 8 faults "undetected". They were
not — the harness picked "the newest fresh open incident", and when two trials
overlapped it attributed trial N's incident to trial N+1 and then declared
N+1 a miss. The system was correct and my ruler was wrong. Fixed by matching on
`dt_id` and waiting for a quiet network between trials. I am recording this
because a harness that quietly under-reports is worse than no harness, and
because the first numbers are the ones people quote.

## 20. `dying_gasps_sent` in the simulator response was measuring the wrong thing

**Chose:** report gasps *scheduled* and *lost*, from the simulator's own
counters.

**Rejected:** the count of messages `tick()` happened to return at injection.

**Why.** Gasps are scheduled 0.2–2.5 s in the future to model real radio delay,
so `tick()` at injection time returns almost none of them. The endpoint was
reporting `dying_gasps_sent: 0` for faults that produced 30 gasps. Harmless to
the system, actively misleading to a reviewer driving the API.

## 19. Host port is parameterised (`HOST_PORT`)

**Chose:** `"${HOST_PORT:-8000}:8000"` in compose.

**Why.** I hit `Bind for 0.0.0.0:8000 failed: port is already allocated` on my
own machine, from an unrelated project. A reviewer with anything on 8000 would
have hit a hard failure on the very first command of the acceptance gate. One
line of compose and a troubleshooting entry.

## 18. The console is served by the API process, in one container

**Chose:** multi-stage Docker build; Vite output copied into the Python image
and served by FastAPI's `StaticFiles`, with an SPA fallback route.

**Rejected:** separate frontend and backend services with nginx in front.

**Why.** Same origin removes CORS, mixed-content and "which URL do I open"
failures in one move, and it makes the public deploy a single container on any
free tier. The cost is that the frontend cannot scale independently of the API,
which for one subdivision it never needs to.

## 17. One uvicorn worker, deliberately

**Chose:** `--workers 1`, and said so in the Dockerfile.

**Why.** Pole liveness is process-local state. A second worker would hold a
second, divergent copy of the network and the two would raise duplicate,
disagreeing tickets. The path to scale is sharding by subdivision, not workers;
ARCHITECTURE.md sets out where the seams are. Making this explicit in the
Dockerfile is cheaper than a future engineer discovering it in production.

## 16. Debounce scales with evidence instead of being one number

**Chose:** 12 s for ≥25 poles, 40 s for 2–24, **15 minutes** for a single dark
pole that has monitored poles below it.

**Rejected:** one global debounce.

**Why.** The discriminator between "the span above this pole snapped" and "this
pole's lamp circuit failed" is a heartbeat from a pole below it — and that only
arrives on the 15-minute heartbeat interval. Waiting is what makes the case
decidable. The cost is a 15-minute detection latency for outages affecting ~4
households; the benefit is that lamp-circuit failures stop generating crew
dispatches. **ASSUMPTION:** the department would rather wait 15 minutes on a
four-household outage than send a crew to a working line.

## 15. Two simultaneous faults on one transformer within 55 m are merged

**Chose:** merge, and document it.

**Rejected:** splitting them into two tickets.

**Why.** The FAQ says this is my judgement to defend. On an inferred tree, one
fault frequently *looks* like several — the dark region does not form a clean
subtree when a few poles are attached to the wrong branch, so the gasping poles
arrive as two or three disconnected fragments. Geometric merging is what puts
them back together. Measured over 400 injected faults, one fault produces exactly
one incident **88.5%** of the time on surveyed topology and **82.0%** on inferred
(`docs/eval.json`); the residual is mostly over-splitting, which merging reduces.

The cost is the mirror case: two genuinely separate breaks on one transformer,
simultaneous and within 55 m, are reported as one. A crew sent to one end of a
60 m corridor walks past both breaks; a control room handed thirty tickets for
one wire stops reading them. I optimised for the second failure because it is the
one the brief calls out as worse than no system at all. **I have not separately
quantified how often two real breaks get merged** — it needs a targeted
two-fault harness I did not write, so treat the trade-off as argued rather than
measured.

Faults on *different* transformers are never merged, and neither are faults more
than 10 minutes apart.

## 14. Confidence means "within one span of the point on your screen"

**Chose:** calibrate the score against that specific claim, and print the claim
next to the number.

**Rejected:** calibrating against "the pole IDs are exactly right".

**Why.** Exact pole IDs are not what a crew acts on — they drive to a
coordinate. On inferred topology the IDs are frequently off by one while the
location is right, and a score that punished that would be pessimistic about a
usable answer. Measured aggregate calibration: 0.797 predicted vs 79.4% actual
(surveyed), 0.615 vs 66.3% (inferred).

**Known weakness:** per-band separation is poor in the middle. Measured over 400
faults, the high band runs 82.4% correct on surveyed topology and the low band
40.0%, so the bands order correctly and the low band is honestly bad — but the
medium band (72.7% surveyed, 68.0% inferred) carries most of the mass and is not
sharply separated from either neighbour. On inferred topology the high band is
nearly empty (n=16), which is arguably correct: you cannot be very sure about a
line whose wiring you guessed. I chose
to document that rather than tune the weights until the bands looked good on
the same data I measured them with.

## 13. Silence is never darkness — and a dead modem's silence carries no weight

**Chose:** silence is `UNKNOWN`; the likelihood walk assigns gasp probability
**0** to poles with no device, firmware 1.2.x, and devices already silent before
the outage.

**Why.** ~4% of the fleet is offline at any moment. If silence counted as
darkness, that is a permanent 225-pole fake outage. The subtler half is the
second clause: a dead modem *cannot* gasp, so its silence must not be treated as
"a pole that should have spoken and didn't", or the boundary gets dragged
upstream by devices that were never going to report. This is what lets the
corridor extend freely through unmonitored poles while refusing to extend
through poles that owed us a message.

## 12. Scheduled outages: scope must match, not just the time window

**Chose:** suppress only when the dark region covers ≥70% of the scope of the
published work.

**Rejected:** suppressing everything inside the window.

**Why.** The brief warns that treating the feed as gospel causes missed real
faults. A published shutdown of transformer D-0112 darkens all of D-0112; if 14
of its 78 poles go dark during that window, that is a snapped wire that picked a
bad afternoon. Window-only suppression would blind the control room for 2.5
hours at a stretch. A window is also only marked `confirmed_by_telemetry` once
the target actually goes dark, so a cancelled shutdown suppresses nothing.

## 11. Everything suppressed is visible, with a sentence

**Chose:** a `suppressed_events` table and a **Filtered** tab in the console.

**Why.** "We suppressed it" and "we never noticed" look identical from an
incident feed, and the second one destroys trust permanently. If an operator
ever asks "why didn't you tell me about that outage", the answer should be a row
they can read, not a log line an engineer has to find.

## 10. Restoration verification has no override

**Chose:** `close()` raises unless the ticket is `verified`, and `verified` can
only be set by the engine observing telemetry.

**Rejected:** an operator override with a confirmation dialog.

**Why.** The brief is unambiguous: *"If a lineman marks it fixed and the poles
are still dark, the system should not believe him."* An override is a button
that gets pressed at 3 a.m. by someone who wants the list to be shorter. If the
telemetry is wrong, the right fix is a device alert on the poles that are lying,
which the system already raises. **ASSUMPTION:** no legitimate workflow needs to
close a ticket while the poles are dark. If one exists (a permanently
decommissioned line, say), it should be an explicit `cancelled` with a reason —
which the lifecycle already supports.

## 9. The AI writes the brief, never the location

**Chose:** an LLM converts a fully-computed incident into a four-line crew
dispatch in English and Kannada, plus grounded Q&A over that one incident.

**Rejected:** an LLM anywhere in localization; and also rejected "no LLM at
all".

**Why.** The brief warns that reaching for an LLM to do the localization will be
interrogated hard, and it is right to: a graph traversal is deterministic,
instant, free and explainable, and a model is none of those. But the job does
not end at finding the span. Thirty structured fields have to become four lines
a lineman can act on, in the language he reads, at 2 a.m. Compressing structured
evidence into role-appropriate instructions and rendering them in Kannada is the
one part of this pipeline with no deterministic implementation worth writing.

Guardrails, because the model is writing dispatch instructions: structured
output, a **grounding check that discards the entire response if it mentions an
asset ID we did not send it**, refusal handling, a deterministic template
fallback, and no position on the critical path. Cost is $0.0158 per brief, under
$2/day at monsoon peak.

## 8. The deployed demo works with no API key

**Chose:** the deterministic template renderer is a first-class output, written
to be genuinely usable, and the console labels which renderer produced the brief.

**Why.** G4 says the reviewer must be able to open the public URL with no API
key of their own. A submission that shows "AI unavailable" everywhere counts as
broken. So the fallback is not an error state — it is the default.

## 7. WebSocket pushes are hints, never state

**Chose:** every push says "incident X changed"; the client re-reads REST.

**Why.** The brief calls out WebSockets behind a proxy as a classic deployment
failure. With hints-only, a refused upgrade costs freshness and nothing else —
the console polls every 4 s and behaves identically. The header shows which
transport is live so the failure is visible rather than silent.

## 6. `create_all` on startup instead of Alembic

**Chose:** create tables on boot, guarded by a `meta` row.

**Rejected:** Alembic.

**Why.** G2 forbids a manual migration step, and the schema never migrates in
place during this exercise. A migration tool a reviewer has to invoke is exactly
the failure the gate guards against. The moment this had real history to
preserve, Alembic goes in — that is one file and a `command.upgrade` call at
startup.

## 5. The network model lives in memory, not in the database

**Chose:** adjacency dicts, rebuilt from CSV in 0.12 s at boot.

**Rejected:** recursive CTEs; a graph database.

**Why.** The access pattern is one query — "everything downstream of this pole" —
run thousands of times per detection pass. As dicts that is a stack walk in
microseconds. As a recursive CTE it is a round trip per hypothesis and the
detection loop spends its entire budget on I/O. Rebuild-on-boot is fast enough
that there is no persistence problem to solve. What *is* persisted is what the
system **learned** from outages, which is the part that cannot be recomputed.

## 4. Ground truth is a separate file the detector never reads

**Chose:** `data/ground_truth_topology.csv`, read only by the simulator and the
eval scripts.

**Why.** If the simulator darkened "everything downstream according to the
inferred tree", the evaluation would be circular and every accuracy number
meaningless. The simulator darkens the poles that would *really* go dark. This
one file is why the numbers in ARCHITECTURE.md can be trusted, and it is why the
72.4% topology accuracy figure exists at all.

## 3. The localizer is a likelihood argument, not a graph rule

**Chose:** LCA of the gasping poles as the maximum-likelihood cut, then an
upward walk weighted by the silence likelihood ratio ∏(1 − gₚ).

**Rejected:** "cut at the topmost dark pole" as a bare rule.

**Why.** The bare rule is the MLE, but it gives no principled way to decide how
far a corridor should extend when the boundary poles are silent, and no
principled confidence. The likelihood formulation answers both with the same
arithmetic: how far up the corridor goes, and what the posterior is on each
candidate span. It also produced the lamp-circuit discriminator for free — the
same ratio, applied downward.

## 2. Poles per DT capped at a 1.4 km radius

**Chose:** stop laying a run once it exceeds 1,400 m from the transformer.

**Why.** My first generated network had lines running 3 km from their
transformer, which the brief says does not happen (voltage drop). Getting the
synthetic network's *shape* wrong would have quietly invalidated every
downstream measurement, because the topology inference exploits exactly that
geometry.

## 1. Stack: Python/FastAPI + React/Leaflet + Postgres

**Chose:** what I am fastest in, per the brief's explicit permission.

**Rejected:** anything requiring a new runtime in the container.

**Why.** The interesting work here is the algorithm and the product judgement,
not the framework. Libraries used: FastAPI, SQLAlchemy 2.0 (async), Pydantic,
React, Leaflet + CARTO free basemap tiles (no API key), Tailwind. No graph
library — the forest is 40 lines of dicts and a KD-tree would have been a
dependency for nothing. No geocoding service: PIN codes for the ~3% of poles
missing one come from the nearest pole that has one, which is free, offline, and
more accurate inside a subdivision than a reverse-geocode round trip.

---

# What I would do with two more weeks

In the order I would do it.

1. **Fix the confidence bands.** Aggregate calibration is good; band separation
   is not. I would fit the factor weights on a held-out set of injected faults
   rather than the one I measured on, and probably replace the multiplicative
   factors with a small logistic model over the same features. The factors stay
   as the explanation.
2. **Make the corridor a proper posterior over spans rather than a truncated
   walk.** τ = 0.06 is a cutoff I chose; a normalised distribution over all
   plausible cut edges would be cleaner and would let the UI show a heat-weighted
   corridor instead of a uniform one.
3. **Use the learned topology properly.** The constraint harvesting works and is
   tested, but the graph is only re-inferred on demand. It should re-infer on a
   schedule, report how much the tree changed, and show the operator "this
   transformer's wiring is now 84% confident, up from 61% — from 9 observed
   outages". That is the artefact that justifies the survey budget.
4. **A real backfill path.** Right now a six-hour-old retry is archived and
   dropped from state. It should be replayable into a shadow state store so we
   can answer "what did the network look like at 02:14" for a post-incident
   review.
5. **Crew-facing surface.** The brief exists but has nowhere to go. An SMS or
   WhatsApp send with the Kannada text and a maps link is a day's work and is
   the difference between a console and a system.
6. **Load-test the burst path against a real broker.** My 127k msg/s is one
   process on one laptop. The number that matters is what happens when 4,000
   gasps arrive through Kafka with the consumer lagging.

# What I know is wrong or fragile

- **Per-band confidence separation** (above). The most-quoted number in the UI is
  the least-well-calibrated thing in the system.
- **The single-pole 15-minute hold is untested against real operator patience.**
  It is the right engineering answer and it may be the wrong product answer.
- **Topology re-inference is not incremental.** It rebuilds the whole forest.
  Fine at 5,641 poles, wrong at 1.15M.
- **`assume_all_live()` at boot is a fiction.** On a cold start the system
  asserts every pole is energized with a randomised last-heard timestamp, and it
  takes one heartbeat interval for reality to assert itself. A real deployment
  should start in an explicit `UNKNOWN` state and refuse to raise tickets for the
  first 15 minutes. I chose the fiction so a reviewer sees a working screen
  immediately, which is a demo decision leaking into the product.
- **The telemetry archive has no partitioning.** The pruning hook deletes by id
  and would be far too slow at production volume.
- **The AI grounding check is a regex over asset-ID shapes.** It catches
  invented pole and PIN codes, which is the failure that matters, but it would
  not catch a fabricated *quantity* ("about 400 households" when the record says
  38). Numeric grounding is the obvious next check.
- **No authentication at all.** Deliberate, per the brief — but the simulator
  endpoints are open on the public URL, so anyone can inject a fault into the
  demo. `SIMULATOR_ENABLED=false` turns them off for a production-shaped deploy.
- **The console is not responsive below ~1400 px.** Optimised for a control-room
  monitor; cramped on a laptop.
