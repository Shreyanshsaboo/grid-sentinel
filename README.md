# Grid Sentinel

**Live demo:** <https://grid-sentinel-as2f.onrender.com/>
· **Repository:** <https://github.com/Shreyanshsaboo/grid-sentinel>
· **Demo video (5 min):** <https://drive.google.com/file/d/1Ac9fNDYC-wlom3QMAYT0ekEvguPzuiTK/view?usp=sharing>

> The free tier sleeps after inactivity. The first request takes 40 to 60
> seconds to wake it. It is not broken; wait, then reload. The video exists for
> exactly this reason.

Fault localization and outage ticketing for a distribution board whose pole
devices report **one bit**: *am I energized*.

There is no sensor on the wire. No current, no voltage, no direction of flow.
From pole-by-pole liveness and pole-by-pole GPS, Grid Sentinel works out **which
span of low-tension wire broke**, groups every dark pole behind that break into
**one ticket** with coordinates and a PIN code, refuses to raise tickets for dead
modems and planned load shedding, and closes the ticket only when the telemetry
says the lights are back on, not when someone clicks a button.

The control room's problem was a two-hour hunt for the break. This turns it into
a coordinate, in under a minute.

---

## Run it

```bash
git clone https://github.com/Shreyanshsaboo/grid-sentinel.git && cd grid-sentinel
docker compose up
```

Then open **<http://localhost:8000>**. Nothing else to install, no migration
step, no seed command: the container builds the console, brings up Postgres and
seeds a 5,641-pole synthetic network on boot. First build takes 2 to 4 minutes.

If something already owns port 8000, use `HOST_PORT=8080 docker compose up`.

**No API key is needed, for anything.** The one LLM feature degrades to a
deterministic template and says so on screen.

## See it work, in thirty seconds

Open the **Simulator** tab in the left rail, press *"Snap an LT span"*, then
press *"skip the wait"*.

A card appears at the top of that tab showing three things side by side:

- **What was really broken.** The span, the poles that truly went dark, and how
  many dying gasps actually made it out of the fleet. Only the simulator knows
  this; it reads a ground-truth wiring file the detector never touches.
- **What the system concluded.** The ticket id, the span it named, its
  confidence, and how long it took to get there, from telemetry alone.
- **How far apart those two are.** `exact span`, `inside corridor`, or
  `off target`, with the distance in metres a crew would actually walk.

Press *Repair this fault* on the card and watch the same ticket verify itself
from restoration telemetry and close. Nobody clicks "done" anywhere in that
sequence.

*"Skip the wait"* exists because two waits in this pipeline are deliberate: a
dark region has to persist before it becomes a ticket, and restoration has to
hold before it is believed. The button ages those two clocks and delivers the
telemetry already in flight. It moves clocks, never evidence; nothing is
asserted that the devices were not about to send anyway. Ignore it and wait out
the real 40 seconds if you prefer. The result is identical.

Everything in this section works identically on the live demo. The Simulator tab
is there and nothing is disabled in the deployed build.

The live demo is a single shared instance. If you arrive and the board already
has open tickets, a previous reviewer was there before you: press **Reset** in
the Simulator tab to repair every fault, revive every modem, and start from a
quiet network.

Or drive it from a shell. Set `BASE` once and every line below works against
either the container or the deployed URL:

```bash
BASE=http://localhost:8000     # or https://grid-sentinel-as2f.onrender.com

# Break a span. The response tells you the ground truth, so you can mark
# your own homework. The detector never sees it.
curl -sX POST $BASE/api/v1/sim/fault/span \
     -H 'content-type: application/json' -d '{"topology":"surveyed"}'

# Skip the debounce, then read the scoreboard: every injected fault, the
# ticket it produced, and how far that ticket's answer is from the truth.
curl -sX POST "$BASE/api/v1/sim/fast-forward?seconds=120"
curl -s $BASE/api/v1/sim/state

curl -sX POST $BASE/api/v1/sim/repair/SIM-0001    # closes itself
curl -sX POST "$BASE/api/v1/sim/fast-forward?seconds=60"

curl -sX POST $BASE/api/v1/sim/reset              # back to a quiet network
```

Repairing one fault closes one ticket. *"Repair everything"* is a separate,
clearly marked button that clears the whole board at once. Use the per-fault
button when you want to work a single outage while others stay open.

**Or run the whole acceptance checklist at once:**

```bash
pip install httpx && python3 scripts/demo.py --base-url $BASE
```

That drives every scenario the assignment's self-check asks for (one span fault,
three simultaneous faults, a dead modem, a scheduled outage, an auto-verified
repair, and a crew who claims a fix while the poles are still dark) and prints
PASS/FAIL for each. It takes 4 to 6 minutes, most of it deliberate waiting.

## What it does, and what it measures about itself

Every number below was produced by a script in this repo, on the network in
`data/`, against a ground-truth wiring file the detector never reads.

| What | Measured | How to reproduce |
|---|---|---|
| Navigation point within one span of the real break | **79.4%** surveyed / **66.3%** inferred topology, over 400 injected faults | `python scripts/eval_localization.py --trials 400` |
| Exact parent pole reconstructed where the department never recorded the wiring | **72.4%** | `python scripts/eval_topology.py` |
| False outage tickets from a modem dying with the line healthy | **0** in 100 trials | `python scripts/eval_localization.py` |
| Lamp-circuit failures suppressed instead of dispatched | **100%** | `python scripts/eval_localization.py` |
| Fault → localized ticket visible in the UI | **45.5 s p95** (target < 120 s), 10 of 10 detected | `python scripts/measure.py --base-url ...` |
| Repair → ticket auto-verified from telemetry | **45.6 s p95** (target < 120 s), 10 of 10 verified | `python scripts/measure.py --base-url ...` |
| Ingest sustained / burst | **127,919 msg/s**; 5,000-message burst in 0.09 s with nothing shed | `python scripts/measure.py --base-url ...` |
| Operator console, incident list | **2.5 ms p95** (target < 2 s) | `python scripts/measure.py --base-url ...` |

Every trial behind the four performance rows is in
[`docs/measurements.json`](docs/measurements.json), including the two extra
tickets that run produced and why.

**Where the 45.5 s does not hold.** Sub-minute detection rides on *dying gasps*,
the one message a pole gets out as its supply collapses. A capable device manages
one about 70% of the time, and 8% of the fitted fleet runs firmware 1.2.x, which
never sends the message at all, so roughly two poles in three are heard from. A
further 457 poles of the 5,641 have no device fitted and are silent by nature.
When a small fault produces no gasp at all there is no fast signal left,
and the region is only confirmed dark at the next heartbeat, so it can take
several minutes to ticket. `measure.py` reports the p95 of ten controlled trials.
`/api/v1/health` on the live instance reports a lifetime p95 over every ticket it
has ever raised, stragglers included, so expect that number to read higher. The
floor is the fleet's physics, not the detector, and beating it by ticketing on a
single unconfirmed gasp is the false-positive trade I chose not to make.

The interesting half of the problem is that **60% of transformers have no
recorded pole ordering**, because the department never digitised which pole feeds
which. Grid Sentinel infers the tree from geometry, tells the operator when it is
looking at an inferred answer, reports a *search corridor in metres* instead of a
false-precision pole ID, and learns real wiring constraints from every outage it
resolves. That is
[the centre of ARCHITECTURE.md](ARCHITECTURE.md#the-missing-topology-the-central-problem).

## Where the LLM belongs, and where it does not

The brief warns that reaching for an LLM to do the localization is a choice it
will interrogate hard. It should be. Here is the line I drew and why.

### Not in the localization

Finding the fault is a graph walk and a likelihood ratio. It is deterministic,
sub-millisecond, free, identical on every run, and explainable line by line to an
operator who does not trust it yet. A language model is none of those five
things.

The deeper objection is testability. `eval_localization.py` replays 400 injected
faults against ground truth and reports a single accuracy number, which is how I
know the localizer is 79.4% accurate on surveyed topology rather than merely
plausible. A model in that position produces a different answer to the same
telemetry on two different days, so that number stops meaning anything, and the
most safety-relevant output in the system, the coordinate a crew drives to,
becomes unauditable. Every figure the model does see (span, coordinates, PIN,
pole count, households, confidence) is computed before it is called and passed in
as data it may format but not revise.

### In the gap between a record and a radio

The incident record has about thirty fields. What actually has to leave the
control room is four lines a lineman on a two-wheeler at 2 a.m. can act on:
where to go, what to take, what to check first, and what we are unsure of. In
Karnataka those four lines are read in Kannada while the operator dispatching
them works in English.

Compressing structured evidence into role-appropriate instructions, in the
reader's language, is the only step in this pipeline with no deterministic
implementation worth writing. A phrase table can translate words. It cannot
decide that a 140 m corridor on an inferred line means "start at the pole nearest
the transformer and walk out", or that an 11 m PCC pole with a snapped LT span
needs a different vehicle than a blown DT fuse.

That is one surface, on one screen, behind two endpoints:
`POST /api/v1/incidents/{id}/brief` writes the field brief, and
`POST /api/v1/incidents/{id}/ask` answers an operator's free-text question about
that same incident and can see nothing else.

### What keeps it honest

1. **Structured output.** The response either matches the brief schema or it is
   not used.
2. **A grounding check.** Every pole, transformer, feeder and substation ID, and
   every PIN-shaped six-digit number in the output, must appear in the payload we
   sent. If the model invents one, the whole response is discarded and the
   template runs instead. A brief that says "check pole P-024431" when that pole
   is nowhere in the incident is worse than no brief, because a crew will drive
   to it.
   The honest limit: this checks identifiers, not arithmetic. A fabricated
   *quantity* ("about 400 households" when the record says 38) would pass. That
   gap is written down in [DECISIONS.md](DECISIONS.md) rather than papered over,
   and it is bounded by the model having no numeric authority, since the span,
   coordinates, confidence and impact all render from the record on the same
   screen.
3. **A deterministic template renderer** that produces the same brief in plainer
   language whenever the key is missing, the model is slow, the response fails
   validation, or the request is refused. The console labels which one the
   operator is reading. The deployed demo ships without a key, so this is the
   path a reviewer sees, and it is written to be genuinely usable rather than to
   look like an error state.
4. **It is never on the critical path.** Detection, ticketing and restoration
   verification all complete without it. The brief is generated after the ticket
   exists, and its absence degrades nothing.

### What it costs

Claude Opus 5, at $5 and $25 per million input and output tokens. About 1,150
input tokens per brief (the incident payload plus a 700-token system prompt
carrying a cache breakpoint) and about 400 output tokens, so $0.0158 uncached,
and the system prompt reads at a tenth of that after the first call in a
five-minute window. At the department's monsoon peak of 120 outages a day, under
$2 a day, against a two-hour truck roll per outage today.

The full argument, including what happens when the model is unavailable or wrong,
is in [ARCHITECTURE.md](ARCHITECTURE.md#the-ai-feature).

## The documents

| File | What is in it |
|---|---|
| [ARCHITECTURE.md](ARCHITECTURE.md) | The technical heart. Data flow diagram, ingest, schema, **the localization algorithm in enough detail to reimplement**, noise handling, the API table, UI reasoning, the AI feature, measured performance, and how this scales to thirty subdivisions. |
| [DEPLOYMENT.md](DEPLOYMENT.md) | Run it, deploy it, every environment variable, and a troubleshooting section listing the failures I actually hit. |
| [DECISIONS.md](DECISIONS.md) | Every meaningful decision, what I rejected, and my assumptions, plus what I know is fragile and what I would do with two more weeks. |
| [AI-WORKFLOW.md](AI-WORKFLOW.md) | Which AI tools, what I delegated versus wrote, four cases where the AI was confidently wrong and how I caught it, and my best prompts. |

## Repository layout

```
backend/app/
  core/localize.py     THE CORE. Likelihood-based fault localization.
  core/topology.py     The radial forest, and inferring it where it was never recorded.
  core/state.py        Pole liveness. Silence is "unknown", never "dark".
  core/ingest.py       Dedupe, ordering, stale retries, clock skew.
  core/incidents.py    Ticket lifecycle and telemetry-verified restoration.
  core/scheduled.py    Planned-shutdown suppression, by scope rather than time.
  core/engine.py       The 3-second detection loop.
  ai/brief.py          The one LLM feature, with its grounding check and fallback.
  sim/                 Network generator and the physics-correct fault simulator.
  api/                 REST + WebSocket.
frontend/src/          The operator console.
scripts/
  demo.py              The acceptance checklist, PASS/FAIL.
  eval_localization.py Localization accuracy against ground truth.
  eval_topology.py     Inferred-wiring accuracy against ground truth.
  measure.py           The five performance targets in the brief.
data/                  Committed synthetic network. ground_truth_topology.csv is
                       read ONLY by the simulator and the eval scripts.
backend/tests/         57 tests, concentrated on the localizer.
```

## Development

```bash
cd backend && python -m pytest -q       # 57 tests
ruff check backend/ scripts/            # clean
```

Full local-without-Docker instructions are in
[DEPLOYMENT.md](DEPLOYMENT.md#local-development-without-docker).

## One more thing worth knowing

**The known-broken list is in
[DECISIONS.md](DECISIONS.md#what-i-know-is-wrong-or-fragile), and it is honest.**
The confidence bands separate weakly, the cold start assumes every pole is lit,
and the console is cramped below 1400 px. Those are written down rather than
hoped past.
