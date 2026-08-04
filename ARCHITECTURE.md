# Architecture

How a dying gasp from a pole becomes a crew standing at the right span.

- [Data flow](#data-flow)
- [Ingest](#ingest)
- [Storage and the internal model](#storage-and-the-internal-model)
- [The missing topology — the central problem](#the-missing-topology--the-central-problem)
- [The localization algorithm](#the-localization-algorithm)
- [Noise handling and the false-positive story](#noise-handling-and-the-false-positive-story)
- [Ticket lifecycle and restoration](#ticket-lifecycle-and-restoration)
- [API surface](#api-surface)
- [UI reasoning](#ui-reasoning)
- [The AI feature](#the-ai-feature)
- [Measured performance](#measured-performance)
- [Scaling from one subdivision to thirty](#scaling-from-one-subdivision-to-thirty)

---

## Data flow

```mermaid
flowchart TB
    subgraph field["Field"]
        DEV["34,900 pole devices<br/>heartbeat / power_lost / boot / power_restored"]
    end

    subgraph ingestbox["Ingest — never blocks"]
        HTTP["POST /api/v1/telemetry(/batch)<br/>FastAPI"]
        FILTER["Filters<br/>seq dedupe · out-of-order · 6h stale retry · clock skew"]
        STATE[("Pole state — in memory<br/>live / dark / silent / no_device")]
        Q["Bounded queue"]
        WRITER["Batch writer<br/>1,000 rows or 250 ms"]
    end

    subgraph engine["Detection engine — every 3 s, dirty transformers only"]
        LOC["Localizer<br/>constraint propagation → LCA → likelihood corridor"]
        SUP["Suppression<br/>scheduled outages · dead sensors · debounce"]
        INC["Incident manager<br/>match · raise · verify · close"]
    end

    subgraph store["Postgres"]
        DB[("telemetry · incidents · incident_events<br/>suppressed_events · device_alerts<br/>scheduled_outages · topology_observations")]
    end

    subgraph model["Network model — built once at boot"]
        TOPO["Radial forest<br/>40% surveyed · 60% inferred from geometry"]
    end

    subgraph out["Operator"]
        WS["WebSocket hints"]
        UI["Console<br/>feed · map · incident detail"]
        AI["Crew field brief<br/>Claude · deterministic fallback"]
    end

    SIM["Fault simulator<br/>reads ground-truth wiring"] -.->|"synthetic telemetry"| HTTP
    FEED["/scheduled-outages<br/>(mocked department feed)"] --> SUP

    DEV -->|HTTPS| HTTP --> FILTER
    FILTER --> STATE
    FILTER --> Q --> WRITER --> DB
    STATE -->|dirty transformers| LOC
    TOPO --> LOC
    LOC --> SUP --> INC
    INC --> DB
    INC --> WS --> UI
    DB --> UI
    INC -->|on demand| AI --> UI
```

The important property of this picture: **the path from a message to a decision
never touches the database.** Liveness lives in a dict, detection reads that
dict, and the durable write happens behind a queue. A feeder trip that produces
4,000 gasps in two seconds costs 4,000 dict updates before the next detection
pass sees all of them.

---

## Ingest

**Volume.** 34,900 devices heartbeating every 15 minutes is ~39 msg/s steady
state. That is not the interesting number. The interesting number is the burst:
a feeder trip produces a few thousand dying gasps inside a couple of seconds,
and those are the entire evidence base for the incident about to be raised.

**The split.** Two endpoints (`/telemetry`, `/telemetry/batch`) feed one
pipeline that separates work by what is allowed to fail:

| Stage | Behaviour under load |
|---|---|
| Validate + update in-memory state | Synchronous. **Never dropped.** |
| Append to the durable archive | Bounded queue, batched writer. Sheds rows if the queue fills, and counts what it shed. |

Losing an audit row degrades forensics. Losing a gasp loses the outage. The
queue depth and the shed count are both on `/api/v1/health`, so the trade-off is
visible rather than silent.

**The filters,** and why each exists:

| Problem in the brief | What we do |
|---|---|
| At-least-once delivery, duplicates happen | `(device_id, seq)`: a repeated `seq` is dropped as `duplicate`. |
| Messages arrive out of order | `seq` is the ordering key *within* a device. A lower `seq` is refused, so a `power_lost` overtaken by its own `power_restored` cannot resurrect a dark state. |
| `seq` resets to 0 on boot | A `boot` event is accepted despite going backwards, and increments a boot counter. A non-boot backwards jump is accepted only if the device clock says it is genuinely newer by >60 s (a reboot we missed). |
| Retries for up to 6 hours from a device that was offline | Anything older than `stale_message_max_age_s` is archived and **never applied**. It is history, not news. |
| Clock skew up to ±90 s, not monotonic across devices | `ts` is never used for ordering. Our own `received_at` orders across devices; `seq` orders within one. `ts` is kept for display and to compute a per-device skew estimate (an EWMA, exposed on `/api/v1/poles/{id}`). |
| ~9% of poles have no device | They exist in the graph with `status = no_device` and are permanently `UNKNOWN` evidence. The localizer is built around that rather than treating it as missing data. |

**Production adaptation.** In the real deployment, devices publish over NB-IoT
to an MQTT broker. The change is to replace the HTTP handler with an MQTT
subscriber and the process-local `deque` with a Kafka topic partitioned on
`pole_id`; everything from `StateStore.apply` inwards is unchanged, because it
already takes a normalized message and a receive timestamp. Partitioning on
`pole_id` matters: `seq` ordering is only meaningful per device, so a device's
messages must land on one partition.

---

## Storage and the internal model

**Schema** (`backend/app/models.py`). Portable types only — `JSON` not `JSONB`,
no arrays, no server-side defaults — so the same schema runs on Postgres under
`docker compose` and on SQLite in a single-container deploy.

| Table | Holds | Why it exists |
|---|---|---|
| `telemetry` | Every message, accepted or rejected, with the rejection reason and measured clock skew | Answers "why did you think that pole was dark?" and makes the ingest filters auditable |
| `incidents` | One row per physical fault: span, corridor, candidate spans with posteriors, confidence factors, impact, every lifecycle timestamp | The ticket |
| `incident_events` | Append-only audit trail, one row per state change or piece of evidence | "Fixed" is a claim; this is the record of who claimed it and what the telemetry said |
| `suppressed_events` | Dark regions we deliberately did **not** ticket, with a sentence explaining the decision | The false-positive story, made inspectable. "We suppressed it" and "we never noticed" must not look the same |
| `device_alerts` | Poles whose device we believe is broken while the line is fine | Kept out of the incident feed on purpose |
| `scheduled_outages` | Mirror of the department's feed, plus whether telemetry ever confirmed the window | The feed is a claim; `confirmed_by_telemetry` is the evidence |
| `topology_observations` | Dark set and live set from each resolved outage on an un-surveyed transformer | Free survey data — see below |
| `pole_state` | Periodic snapshot of in-memory liveness | So a restart is not blind |

**The network model is not in the database.** It is a radial forest built once
at boot from the CSV export and held in memory:

```python
parent:  dict[pole_id, pole_id | None]   # None => hangs off the transformer
children: dict[pole_id, list[pole_id]]
depth, subtree_size, dt_grids            # derived
edge_conf, edge_source                   # per edge: how sure, and where it came from
```

**Why a forest of dicts and not a graph database or a recursive CTE.** The
access pattern is one query — "everything downstream of this pole" — run
thousands of times per detection pass. As adjacency dicts that is a stack walk
over 5,641 nodes and takes microseconds. As a recursive CTE it is a round trip
per hypothesis, and the detection loop would spend its whole budget in the
database. The forest is rebuilt from CSV in **0.12 s**, so there is no
persistence problem to solve: on restart we rebuild rather than reload.

The one thing that *is* persisted about topology is what we **learned** — see
the next section.

---

## The missing topology — the central problem

`parent_pole_id` and `seq_on_line` are present for ~40% of transformers and
blank for the rest. Localization needs an edge to blame and an edge needs a
tree. Four things we do about it, in order of how much they matter:

### 1. Infer the tree from geometry, and never pretend we did not

For a transformer with no recorded ordering, we grow a tree outward from the
transformer with a **directional Prim**. The cost of hanging pole *v* off pole
*u* is:

```
cost(u → v) = d(u,v)
            × (1 + 2.2 · (1 − cos θ))       θ = turn angle vs. how the line entered u
            × 1.55  if u already has a child        (branching is rare)
            × 1.35  if v is closer to the transformer than u
            × learned discount / hard constraint    (see 3)
```

A plain Euclidean MST does badly here: at a street corner, or where two parallel
streets pass within 25 m, it jumps the tree to the wrong street. The turn term
is what stops it — a real LT line entering a pole leaves it in nearly the same
direction. The branching term stops a starburst near the transformer.

Complexity: k-nearest-neighbour candidates from a uniform spatial grid, then a
lazy-reinsertion Prim, so **O(n·k·log(n·k)) per transformer**. Full rebuild of
the subdivision: **0.12 s**.

**Measured accuracy** (`scripts/eval_topology.py`, scored against
`data/ground_truth_topology.csv`, which the detection system never reads):

| | Result (3,287 poles on 38 inferred transformers) |
|---|---|
| Exact parent reconstructed | **72.4%** |
| Parent exactly right, or off by one pole along the true line | **75.8%** |
| Attached to a different branch entirely | **20.3%** |
| Median error of the span midpoint we would report | **0.0 m** (p90 24.2 m) |
| Surveyed transformers, same test | 100.0% — the sanity check that the harness measures what it claims |
| Where it goes wrong | Two branches of the same transformer running down opposite sides of one road; and the pole where a spur leaves the main run, which is routinely attached one pole early or late |

Edge confidence orders the errors correctly but weakly: split into equal thirds
by `edge_conf`, the lowest third is 69.7% exact and the highest 77.3%. The score
is a margin-over-runner-up that lands almost entirely between 0.45 and 0.55, so
it separates less than I would like — reported rather than tuned away.

72.4% sounds bad for a wiring diagram. It is much better than that for
*localization*, because the errors are local: a pole attached to its true
grandparent instead of its true parent still puts the fault within one span.
The end-to-end numbers are below.

### 2. Every edge carries provenance and a confidence, all the way to the screen

`edge_source` is `surveyed` / `inferred` / `learned`; `edge_conf` is derived
from the margin between the chosen parent and the runner-up. Those propagate
into the incident's confidence factors, so an operator looking at an
inferred-topology incident sees, in words:

> *Pole ordering was inferred from pole coordinates (edge confidence 0.61). The
> location is good to about one pole; the pole IDs may be off by one.*

and the console tells them to **trust the coordinates over the pole IDs**. The
map draws the corridor dashed instead of solid. We never report a pole ID we
guessed as though it were surveyed.

### 3. Learn the wiring from outages, because every outage is free survey data

When an incident closes on an un-surveyed transformer, the dark set *D* and the
live set *L* are recorded. Two facts fall out, and the first is not a heuristic:

1. **No pole in *D* can be an ancestor of any pole in *L*.** If it were, *L*
   would be dark too. This is stored as a forbidden-edge constraint and
   *enforced* on the next inference run.
2. Poles that repeatedly go dark together are probably on the same branch. This
   is a hint and only discounts edge cost.

A subdivision with 12–18 outages a day accumulates constraints quickly, and the
tree improves without anyone visiting a pole. `test_an_outage_teaches_the_system_about_the_wiring`
pins this down.

### 4. Specify the survey, and be honest about what it buys

The department should walk the 60% and record `parent_pole_id`. It is one
field, collectable by the same lineman who is already at the pole, on a phone.
At ~70 poles per transformer and ~250 un-surveyed transformers in this
subdivision, that is ~17,500 rows. The measured value of doing it is the gap
between the two columns below. We do not need the survey to ship, and we say so
— but the gap is the number to put in front of whoever funds it.

### What the system does in the 40% case versus the 60% case

Measured end-to-end over **400 injected faults**, 200 in each column
(`scripts/eval_localization.py --trials 400`; raw output committed at
[`docs/eval.json`](docs/eval.json)):

| | Surveyed (40%) | Inferred (60%) |
|---|---|---|
| Navigation point within **one span** (50 m) of the true break | **79.4%** | **66.3%** |
| Within 100 m | 93.9% | 84.5% |
| True span present in the reported corridor | 86.7% | 67.4% |
| Named the exact span | 47.8% | 40.3% |
| Exactly one incident raised per fault | 88.5% | 82.0% |
| Nothing detected at all | 5 / 200 | 4 / 200 |
| Mean reported confidence | 0.797 | 0.615 |
| What the operator is told | "the span between P-024430 and P-024431" | "somewhere in this 105 m corridor; the pole IDs may be off by one" |

Transformer faults are identified as transformer faults **94.0%** of the time
(50 trials) and feeder faults as feeder faults **100%** (20 trials) — the coarse
cases are the easy ones, which is the right way round.

The confidence numbers track the accuracy numbers (0.797 vs 79.4%; 0.615 vs
66.3%), which is the property that matters: **the score means what it says.**

---

## The localization algorithm

### What we actually observe in the first two minutes

Almost nothing except dying gasps.

- A pole losing supply sends **one** `power_lost` from its reserve capacitor and
  then goes quiet. That succeeds ~70% of the time, never on firmware 1.2.x
  (~8% of the fleet), and never from the ~4% whose modem is already dead.
- A pole that is *fine* sends nothing at all until its next 15-minute heartbeat.

So:

```
a gasp                      = proof of darkness
a heartbeat after onset     = proof of light
silence                     = not evidence of anything, on its own
```

That third line is the whole false-positive story. If silence counted as
darkness, 4% of 5,641 poles would be a permanent fake outage.

### But silence is not *nothing* either

This is the core idea. Consider a candidate cut edge `u → v` where *v* gasped
and *u* did not. Could the fault be one span higher, on `parent(u) → u`? Only if
*u* is dark. And if *u* were dark, every monitored pole hanging off *u* would
also be dark, and each had its own ~70% chance to gasp. Their collective silence
is evidence against the higher cut:

```
L(cut is above u)             ∏  (1 − g_p)      over monitored poles p in
───────────────────────  =                      subtree(u) \ subtree(v)
L(cut is at u → v)
```

where `g_p` is that pole's gasp probability — **0** for a pole with no device,
**0** for firmware 1.2.x, **0** for a device that was already silent before the
outage (a dead modem cannot report, so its silence carries no information), and
0.70 otherwise. One silent monitored pole leaves the higher cut 30% as likely;
three leave it 3%.

Getting `g_p = 0` right for dead and device-less poles is what lets the corridor
extend freely through unmonitored poles while refusing to extend through poles
that *should* have spoken. That is the answer to "a pole with no device is on the
fault boundary. Now what?" — the corridor grows to cover it, and we report a
stretch of line with its length in metres instead of a point we cannot justify.

### The steps, per transformer

1. **Evidence.** Confirmed dark = currently reporting `power_lost`. Confirmed
   live = reported energized **after** the outage began (with a 10 s margin: a
   heartbeat sent a second before the wire snapped is still in flight when the
   first gasp lands, and counting it as proof of light puts the boundary in the
   wrong place — this was a real bug, see DECISIONS.md). Everything else:
   unknown.

2. **Constraint propagation**, both rules exact on a radial line:
   `dark flows down` (every descendant of a dark pole is dark) and
   `live flows up` (every ancestor of a live pole is live).

3. **Contradictions.** A pole reporting dark while a pole below it reports live
   is physically impossible. Either its own lamp circuit failed, or we inferred
   its parent wrongly. Geometry breaks the tie: an isolated dark pole with no
   dark company within ~88 m is a broken sensor; one with dark neighbours is a
   topology error, which is flagged and costs confidence.

4. **Clustering into incidents.** Union-find over the gasping poles using tree
   connectivity always, plus geometric adjacency (55 m) **only where the
   topology was inferred** — on a surveyed transformer the tree is the truth and
   merging by distance would destroy real detail. Both gated on the dark onsets
   being within 10 minutes of each other.

5. **The cut.** Take the **LCA of every gasping pole in the cluster**: that is
   the smallest subtree consistent with the observations, i.e. the
   maximum-likelihood dark region. Then walk *up*, accumulating the silence
   likelihood ratio above, keeping every edge whose relative likelihood stays
   above τ = 0.06, and hard-stopping at any pole that has proved it is
   energized. One surviving edge is an exact span. Several is a search corridor,
   reported with its length in metres and a posterior per candidate span.

6. **Escalation.** A cluster covering a whole transformer with no live pole
   under it is a **transformer fault** (span-level precision there would be
   false precision — the transformer or its HT fuse is the simpler explanation).
   Three or more transformer faults on one feeder within 180 s, covering ≥60% of
   its transformers, collapse into one **feeder fault** and the child tickets are
   absorbed.

**Complexity:** O(P) per transformer touched, plus O(P·k) for the geometric
clustering pass on inferred transformers. Only transformers whose poles changed
state are re-evaluated, with a full sweep every fifth pass to catch
time-based transitions. Measured: **0.08–0.4 ms** for a typical pass, **46 ms**
worst case (a full sweep during a feeder outage).

### Confidence

The posterior over the surviving corridor edges is a real number, not a vibe:

```
P(primary span) = 1 / (1 + Σ relative likelihood of the alternatives)
```

multiplied by factors for topology provenance, dark-region coherence,
corroboration and any detected contradiction. **Every factor carries the
sentence shown to the operator** — a score nobody can interrogate gets ignored.

Confidence is calibrated against the claim we actually make on screen:
*the fault is within one span of the point you are being sent to.* Aggregate
calibration is good (mean 0.797 vs 79.4% measured on surveyed; 0.615 vs 66.3% on
inferred). Per band, measured over the same 400 faults:

| Band | Surveyed | Inferred |
|---|---|---|
| high (≥ 0.72) | 82.4% correct (n=142) | 75.0% (n=16) |
| medium (0.50–0.72) | 72.7% (n=33) | 68.0% (n=147) |
| low (< 0.50) | 40.0% (n=5) | 44.4% (n=18) |

The bands order correctly and the low band is genuinely bad, which is what a low
band is for. They are not sharply separated in the middle, and the high band is
nearly empty on inferred topology — you cannot be very sure about a line whose
wiring you guessed. Documented rather than tuned away; see DECISIONS.md.

### Known failure cases

| Case | What happens | Frequency |
|---|---|---|
| Every monitored pole in the dark region fails to gasp | Nothing detected until missed heartbeats accrue (~30 min). Only a firmware fleet upgrade fixes this properly. | ~2–3% of injected faults |
| Several consecutive boundary poles fail to gasp | The corridor is truncated by τ and the primary span lands one or more poles low. | Included in the 79.4% / 66.3% above |
| Inferred topology attaches a spur to the wrong pole | Corridor still contains the true span 67% of the time; the primary can be one pole off. | The 60% case |
| Two faults on one transformer, simultaneous **and** within 55 m | Merged into one incident. Deliberate, and the frequency is *not* measured — see DECISIONS.md #15. | Rare |
| A pole's lamp circuit fails and it is a leaf | Indistinguishable from the final span snapping. Reported as a low-confidence single-pole incident rather than swallowed. | Documented in the UI |

---

## Noise handling and the false-positive story

Four independent mechanisms. None of them is "raise the threshold".

**1. Silence is never darkness.** A pole that stops talking becomes `silent`, an
*unknown*, and only the tree constraints can make it dark. Measured: **0 false
outage tickets in 100 trials** of killing a modem with the line healthy.

**2. The impossible-dark discriminator.** One pole reports dark and nothing
else does. Line fault, or its own lamp circuit? The two hypotheses make
different predictions about the poles below it, and the likelihood ratio decides:

```
L(line fault) / L(lamp circuit) = ∏ (1 − g_p)   over monitored poles downstream
```

Two silent monitored poles below leave a line fault 9% as likely as a failed
lamp circuit. Measured: **100% of lamp-circuit failures suppressed** — 94%
immediately from this ratio, the rest after the hold below. When a pole below
does heartbeat, that is *proof*, and the pole becomes a device alert.

**3. Debounce that scales with evidence.** Not one number:

| Situation | Wait | Why |
|---|---|---|
| ≥25 poles dark | 12 s | Nothing benign darkens 25 poles at once |
| 2–24 poles | 40 s | Long enough to ride out an auto-recloser operation |
| 1 pole, nothing downstream | 40 s | Nothing more will ever arrive to help |
| **1 pole, monitored poles downstream** | **15 min** | The discriminating evidence — a heartbeat from below proving the line is fine — only arrives on the heartbeat interval. Waiting is what makes it decidable. |

A single-pole outage therefore has a 15-minute detection latency instead of 40
seconds. For ~4 households, that is the right trade.

**4. Scheduled outages: consumed, not trusted.** The brief is explicit that ~1
in 10 shutdowns is cancelled without the feed being updated and that windows
overrun by 20–40 minutes. So:

- **Scope must match.** A published shutdown of transformer D-0112 darkens *all*
  of D-0112. If 14 of its 78 poles go dark during that window, that is not the
  planned work — that is a snapped wire that picked a bad afternoon, and it gets
  a ticket. Suppressing on the time window alone would blind the control room
  for two and a half hours at a stretch.
- **The feed is not evidence that anything happened.** A window is only marked
  `confirmed_by_telemetry` once the target actually goes dark, so a cancelled
  shutdown suppresses nothing.
- **Overrun is bounded.** Suppression continues for 40 minutes past the
  published end, then escalates into a real incident that says how far it has
  overrun. At some point "planned" becomes "nobody has come back".

Everything suppressed lands in `suppressed_events` with a sentence, and the
console shows it under a **Filtered** tab. "We suppressed it" and "we never
noticed" must never look the same to an operator.

---

## Ticket lifecycle and restoration

```
detected → acknowledged → crew_assigned → resolved → verified → closed
                                              ↓
                                    restoration_disputed
```

`verified` is not a button. The engine computes, on every pass, the share of
**monitored poles in the dark region that have reported energized on their own
radio since the incident was detected**. At ≥85%, held for 30 s (a flapping
recloser can put poles back for a few seconds), the ticket verifies and closes
itself — with an audit line saying whether a crew had claimed it or not.

**A lineman who marks a ticket resolved while the poles are still dark gets it
back.** The status moves to `resolved`, `restoration_disputed` is set, and the
console shows:

> *A crew reported this fixed, but the poles are still dark. Only 0% of the
> monitored poles have reported supply back. This ticket will not close until
> the telemetry agrees.*

`close()` raises on any ticket that is not `verified`. There is no override, and
that is the point. Tests: `test_a_crew_marking_it_fixed_while_the_poles_are_dark_is_disputed`,
`test_restoration_is_verified_from_telemetry_without_anyone_clicking`.

Evidence keeps arriving after a ticket exists. Each pass re-localizes and matches
its hypotheses against open tickets by signature first, then by overlap of the
affected pole set (Jaccard ≥ 0.30). A matched ticket is **updated** — span,
corridor, confidence and impact all improve as the picture fills in — rather
than a second ticket being raised for the same wire.

---

## API surface

Generated OpenAPI at **`/docs`** (Swagger) and **`/openapi.json`**. It is
generated from the route signatures and Pydantic models, not hand-maintained.

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/v1/telemetry` | One device message. Payload exactly as specified in the brief. |
| `POST` | `/api/v1/telemetry/batch` | Up to a few thousand messages. Use under load. |
| `GET` | `/api/v1/incidents` | Incident list. `?status=open` or a comma list; `?feeder_id=`. Returns only what the feed renders. |
| `GET` | `/api/v1/incidents/{id}` | Full record: candidate spans with posteriors, corridor polyline, confidence factors, affected poles, audit trail, allowed transitions. |
| `POST` | `/api/v1/incidents/{id}/transition` | `{to, actor, crew_id?, note?}`. Rejects illegal transitions with 409. |
| `POST` | `/api/v1/incidents/{id}/close` | 409 unless telemetry has verified restoration. |
| `POST` | `/api/v1/incidents/{id}/brief` | Crew field brief. `?refresh=true` to regenerate. |
| `POST` | `/api/v1/incidents/{id}/ask` | `{question}` — answered only from that incident's record. |
| `GET` | `/api/v1/network/summary` | Counts, topology provenance, live pole-state histogram. |
| `GET` | `/api/v1/network/transformers` | Transformer layer for the map, with dark-pole counts. |
| `GET` | `/api/v1/network/dt/{id}` | One transformer's poles and spans, with per-edge provenance. |
| `GET` | `/api/v1/poles/{id}` | One pole: state, last message age, seq, battery, RSSI, measured clock skew, inferred parent and its confidence. |
| `GET` | `/api/v1/device-alerts` | Devices we believe are broken. Never outages. |
| `GET` | `/api/v1/suppressions` | Dark regions we deliberately did not ticket, with the reason. |
| `GET` | `/scheduled-outages?from=&to=` | The mocked department feed, in the upstream response shape. |
| `GET` | `/api/v1/scheduled-outages/state` | Our view of it, including what telemetry confirmed. |
| `GET` | `/api/v1/health` | Everything: network stats, pole states, detection timings, ingest counters and filter breakdown, incident metrics, AI usage. |
| `WS` | `/ws` | Change hints. Never state. |
| `POST` | `/api/v1/sim/fault/{span,transformer,feeder,storm}` | Inject. Empty body works. |
| `POST` | `/api/v1/sim/noise/{dead-device,lamp-fault,revive-device}` | Inject noise. |
| `POST` | `/api/v1/sim/scheduled-outage` | Published or unpublished shutdown. |
| `POST` | `/api/v1/sim/repair/{fault_id}` | Repair and emit restoration telemetry. |
| `POST` | `/api/v1/sim/heartbeats?seconds=` | Fast-forward the heartbeat schedule. |
| `POST` | `/api/v1/sim/reset` | Repair everything, revive every device. |

**Realtime.** The WebSocket carries hints (`{"type": "incident_updated", ...}`),
never state — the client re-reads REST on every push. That is what makes the
socket optional: if a host's proxy refuses the upgrade, the console falls back
to polling every 4 s and nothing else changes. The header shows which transport
is live. This is a deliberate response to the brief's warning that WebSockets
behind a proxy are a classic deployment failure.

---

## UI reasoning

**What the operator sees first**, in order:

1. **Two numbers in the header:** open outages, and households without power.
   Not messages/sec, not uptime. Those are the two numbers that decide what to
   do next.
2. **The incident feed**, sorted by *(restoration disputed → severity → age)*.
   Deliberately **not** newest-first: during a storm the newest ticket is rarely
   the one that matters most. The row shows only what decides "do I open this?"
   — what broke, how many households, how confident, how long it has been
   sitting.
3. **The detail panel leads with coordinates in monospace, a copy button, and a
   maps link.** A lineman is on the phone waiting for exactly that string.
4. **Confidence is never a bare number.** Each factor is written out as a
   sentence. `82%` alone is noise; *"5 spans are consistent with the reports
   because the poles between them have no working device — search the 175 m
   corridor"* is an instruction.

**What is deliberately not on screen:**

- **Every pole, always.** 5,641 dots is a grey haze that hides the one thing
  that matters. Poles render only for the transformer under the selected
  incident, where they answer a real question: how far does the dark region
  reach?
- **Device alerts in the incident feed.** They are in a separate **Filtered**
  tab with the suppressed outages. Mixing "your sensor is broken" into "houses
  are dark" is how an operator learns to skim.
- **Charts, trends, MTTR dashboards.** Out of scope, and they would compete for
  the space the location needs.
- **A resolve-and-close button.** `resolved` never closes anything.

**Inferred topology is carried by shape, not colour alone.** The search corridor
is drawn dashed and labelled in metres; a known span is solid. A colour-only
distinction fails for the ~8% of men with red-green colour blindness, at 2 a.m.,
on a badly calibrated control-room monitor.

**The decision I expect to be wrong:** the fixed three-column layout. It is
excellent on a control-room monitor and cramped below ~1400 px. I optimised for
the stated environment — a desk at 2 a.m. — over the laptop a reviewer will
actually open it on. If real operators turn out to work from laptops, the map
should collapse to a strip and the detail panel should become a drawer.

Second candidate: sorting by severity rather than recency. If operators triage
by "what just happened", the ordering fights them, and it should become a
user preference rather than a fixed rule.

---

## The AI feature

**The crew field brief** (`backend/app/ai/brief.py`).

### Where the model is *not*

It does not localize the fault. Localization is a graph walk plus a likelihood
ratio: deterministic, sub-millisecond, free, identical on every run, and
explainable line by line to an operator who does not trust it yet. A language
model is none of those things, and asking one to decide which span failed would
make the most safety-relevant number in the system unauditable. **Every figure
in the brief is computed before the model is called and passed in as data.**

### Where it is

Between the system and the human at the other end of the radio. The incident
record has about thirty fields. What has to leave the control room is four lines
a lineman on a two-wheeler at 2 a.m. can act on — *where to go, what to take,
what to check first, what we are unsure of* — and in Karnataka those four lines
are read in **Kannada** while the operator works in English.

Compressing structured evidence into role-appropriate instructions and rendering
them in the reader's language is the only part of this pipeline with no
deterministic implementation worth writing. A phrase table can translate words;
it cannot decide that a 140 m corridor on an inferred line means *"start at the
pole nearest the transformer and walk out"*, or that an 11 m steel pole needs a
different kit than a blown DT fuse.

The same endpoint backs a grounded **Q&A box** — the operator asks a question in
English and it is answered from that incident's record only.

### What keeps it honest

1. **Structured output.** `output_config.format` with a JSON schema: the
   response is a valid brief or it is not used.
2. **A grounding check.** Every asset ID and PIN code in the output must appear
   in the payload we sent. If the model invents one, the entire response is
   discarded and the template renders instead — a hallucinated pole ID in a
   dispatch instruction is the failure that would end this feature's life in
   production, so it is checked rather than hoped for. The rejection is counted
   on `/api/v1/health`. It checks *identifiers*, not arithmetic: a fabricated
   quantity would pass, which is in DECISIONS.md as a known gap.
3. **`stop_reason: "refusal"` is handled** before the content is read.
4. **A deterministic template renderer** produces the same brief in plainer
   language whenever the key is missing, the model is slow, the response fails
   validation, or the request is refused. The console labels which one the
   operator is reading. **The deployed demo has no key by default, so this is
   what a reviewer sees** — it is a first-class output, not an error state.
5. **Never on the critical path.** Detection, ticketing and restoration
   verification all complete without it. The brief is generated after the ticket
   exists and its absence degrades nothing.

### Cost

Claude Opus 5 (`claude-opus-5`, $5 / $25 per Mtok), `effort: low`, ~1,150 input
tokens (incident payload plus a ~700-token system prompt carrying a cache
breakpoint) and ~400 output tokens:

| | Per brief |
|---|---|
| Uncached | **$0.0158** |
| System prompt cached (after the first call in a 5-minute window) | **$0.0128** |

At the department's monsoon peak of 120 outages a day: **under $2/day**, against
a two-hour truck roll per outage today. The measured per-call token counts,
latency and cost are shown in the console under each brief.

### When the model is unavailable or wrong

| Failure | Behaviour |
|---|---|
| No API key | Template brief. Console says "deterministic". |
| Timeout (12 s) / network / 5xx | Template brief, with the reason shown. |
| Refusal | Template brief. |
| Invents an asset ID | Response discarded, template brief, reason names the invented IDs. |
| Model is subtly wrong but grounded | This is the residual risk. Mitigated by the model having no numeric authority — it cannot move the span, the coordinates or the confidence, because those are rendered from the record on the same screen. |

---

## Measured performance

`python scripts/measure.py --base-url http://localhost:8010 --trials 10
--sustained-seconds 25` — run against the Docker stack on an M-series laptop
(4 CPU / 8 GB allocated to Docker). Raw output, including every trial, is
committed at [`docs/measurements.json`](docs/measurements.json). These are the
numbers from that file and nothing else.

| Metric | Target | Measured | |
|---|---|---|---|
| Fault → localized ticket visible | < 120 s p95 | **45.5 s p95**, 44.6 s median, **10 of 10 faults detected** | ✅ |
| Restoration → auto-verified | < 120 s | **45.6 s p95**, 42.3 s median, **10 of 10 verified** | ✅ |
| Ingest throughput sustained | ≥ 500 msg/s | **127,919 msg/s accepted** (3.2 M messages in 25 s, 4 clients, accept rate 1.00) | ✅ |
| Ingest burst without data loss | 5,000 in 10 s | **5,000 in 0.09 s**, 0 rejected, 0 archive rows shed, queue high-water 5,005 | ✅ |
| Operator console, incident list | < 2 s | **2.5 ms p95** (3.7 ms max); console HTML 10.9 ms | ✅ |

Detection latency is dominated by the debounce: the two fastest trials came in
at 14.9 s (large dark regions, 12 s hold) and the rest sit just above the 40 s
hold. The localizer's own contribution is the `last_pass_ms: 0.13` in the same
file.

Localization quality on those ten live trials — a small sample next to the 400
in `eval_localization.py`, but measured end-to-end through HTTP rather than
in-process: **8 of 10** put the true span inside the reported corridor, **4 of
10** named it exactly. The two misses were both on inferred topology.

Three caveats I would rather state than have found:

- **The run raised 12 tickets for 10 injected faults.** Both extras came from
  transient dark regions left by simulator messages still in flight across a
  `sim/reset` boundary, and both self-verified and closed within ~40 s of being
  raised. The system behaved correctly on the telemetry it was handed — three
  poles reported loss of supply and nothing contradicted them for 40 seconds —
  but it is an artefact of injecting faults back-to-back, not something a real
  network produces, and I would rather show the count than quietly filter it.

- **The throughput number is not the bottleneck it looks like.** It is measured
  on one machine with the client and server sharing a CPU, and the archive
  writer batching to a local Postgres. The real ceiling in production is the
  broker and the database, not this process.
- **Detection latency is dominated by the debounce, not the algorithm.** The
  localizer runs in well under a millisecond; the wait is the deliberate 12–40 s
  hold. That is a product decision, not a performance limit.

---

## Scaling from one subdivision to thirty

**What extends unchanged.** The localizer is per-transformer and stateless
across transformers, so thirty subdivisions is thirty times the same work with
no new coupling. The ingest filters are per-device. The schema has no
subdivision-shaped assumptions.

**What breaks, and where.** In order:

1. **One process holds all pole state in memory.** That is the hard limit. 38,400
   poles is comfortable; 1.15M across thirty subdivisions is not, and a second
   uvicorn worker would hold a second, divergent copy. This is why the container
   runs **one worker on purpose**. The fix is to shard by subdivision — pole
   state is already partitioned by transformer, and a transformer never spans
   two subdivisions — with a consistent-hash router in front. That is a
   deployment change, not a rewrite.
2. **The process-local ingest queue.** Replace with Kafka partitioned on
   `pole_id`. Everything from `StateStore.apply` inwards is untouched.
3. **The `telemetry` table.** 39 msg/s × 30 is ~1,200 rows/s, ~100M rows/day.
   That needs TimescaleDB or partition-by-day with a retention policy; the
   pruning hook is already there but it is a placeholder.
4. **The WebSocket hub.** In-process. Thirty subdivisions means Redis pub/sub or
   a dedicated fan-out service.
5. **Topology inference at boot.** 0.12 s for 5,641 poles is ~25 s for 1.15M —
   fine at boot, wrong to do on every deploy of every shard. It should become a
   job that writes the forest to a table and is invalidated by asset changes or
   new outage observations.

**What I would not change:** the in-memory forest and the dict-based liveness.
Those are the reason detection is sub-millisecond, and sharding preserves them.
