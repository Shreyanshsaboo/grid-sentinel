# How I actually built this

Short version: I used Claude Code as the implementer for most of the code and
almost all of the plumbing, and kept the *arguments* (what counts as evidence,
where the boundary is, what the operator is told) for myself.

Reviewing that output is where the time actually went. I read it back against the
intent that produced it, and a fair amount did not survive: some of it was wrong,
and more of it met the letter of what I asked while missing the point of it.
Those I rewrote. The four bugs below are the ones that got past a first reading
and had to be caught by something that runs.

The failure mode I was watching for was not bad syntax. It was **plausible code
that made the system look better than it was**, and every one of the four bugs
below is an instance of it.

---

## Tools

| Tool | Used for |
|---|---|
| **Claude Code (Opus)** | The bulk of the implementation. Whole modules from a spec I wrote in prose: the ingest filters, the SQLAlchemy models, the FastAPI routes, the React console, the Dockerfile, the simulator's message scheduling. Also every "convert this into a table / rename this consistently / make this ruff-clean" chore. |
| **Claude (chat)** | Thinking out loud before writing anything. The likelihood formulation for the corridor came out of an argument with it about whether silence was evidence. I was wrong first, it pushed back, and the ∏(1 - g_p) ratio is the result. |
| **Claude, as a reviewer of my own code** | Pasting a function back in and asking "what does this do when every device downstream is dead?" This is how I found the dead-modem asymmetry in the likelihood ratio. |
| **Copilot-style completion in the editor** | Nothing worth reporting. Fine for the fifth `_iso()` helper, useless for anything with a decision in it. |

## What I delegated, what I wrote, and where I drew the line

**Delegated wholesale.** Anything where correctness is checkable by reading it
once, and being wrong is loud:

- The ingest filters (`core/ingest.py`), from a table of the six failure modes in
  the brief. I specified the rules; the code is Claude's.
- Schema, routes, serializers, the WebSocket hub, the batch archive writer.
- The entire operator console. I described the information hierarchy in a
  paragraph (two numbers in the header, feed sorted by severity not recency,
  coordinates in monospace with a copy button) and reviewed the result as a
  user, not as a reader of TSX.
- The Dockerfile, compose file, and the first draft of every document here.
- The synthetic network generator's geometry, from my description of what a real
  LT line looks like.

**Wrote or rewrote myself.** Anything where being wrong is *quiet*:

- **`core/localize.py`.** The likelihood argument is mine, line by line: what
  counts as proof of dark, what counts as proof of light, why silence is worth
  ∏(1 - g_p) rather than nothing or everything, why `g_p = 0` for a dead modem,
  and where the corridor stops. Claude wrote plenty of the surrounding mechanics
  (the LCA walk, the union-find) and I checked each against a case I could
  reason about on paper.
- **Every threshold**, and the reason next to it: 55 m clustering, τ = 0.06,
  0.85 restoration, the four-branch debounce. Claude will happily produce a
  number. It will not tell you it is the wrong *shape* of decision: that a
  single global debounce cannot distinguish a lamp circuit from a snapped span
  at all, and that the fix is to wait 15 minutes on exactly one branch.
- **The confidence factors' sentences.** These are the product.
- **The evaluation harnesses.** I do not delegate the ruler. (I still got them
  wrong twice, see below, but wrong in ways I could find.)
- **Every number in ARCHITECTURE.md**, each one re-measured after the last code
  change rather than carried forward from an earlier draft.

The line, stated once: **I delegate implementation, not judgement, and never the
measurement.**

A concrete example of where that line sits. I asked for restoration to be judged
over "the poles in the outage". Valid, implementable, implemented, and wrong,
because only ~70% of poles manage a dying gasp and the silent ones have nothing
to send when supply returns. The code did exactly what I said; what I said did
not mean what I wanted. My *first* correction was wrong too (see below).

## Four times the AI was confidently wrong

Every one of these made the system look **better** than it was, which is the only
direction that matters. Three of the four were caught by an eval harness rather
than by reading, which is why the harnesses exist.

### 1. Cold-start seeding fabricated 5,641 pieces of evidence

`StateStore.assume_all_live()` needs a `last_msg_at` per pole so the console is
not blank on boot. The generated version stamped **every pole with the current
time**.

That is 5,641 poles all claiming they proved they were energized one second ago.
The localizer's rule is *a report after outage onset is proof of light*, so the
entire network was permanently, provably lit, and the upward corridor walk
hard-stopped instantly at every pole. Localization looked pin-sharp.

**Caught by** the corridor being suspiciously exact on inferred transformers,
where I knew the tree was ~72% right and a one-span answer was not credible.
**Fix:** spread the seeded timestamps uniformly over the past heartbeat interval,
and treat a pole as proof of light only if it reported *after* the outage began
with a 10 s margin. It is written down in DECISIONS.md as a fiction I am
knowingly shipping.

### 2. The eval harness warmed every heartbeat to `now`

The same mistake, one level up, and I made this one myself with Claude's help:
`fresh_world()` in `scripts/eval_localization.py` initially gave every device a
heartbeat at `now` before injecting the fault. Every pole had just spoken, so the
live/dark boundary was directly observable and the "hard" 60% inferred case
scored nearly as well as the surveyed case.

**Caught by** the gap between the two columns being far too small. Inferred
topology is 72% accurate and cannot produce surveyed-quality localization. If two
numbers that must differ come out equal, the measurement is wrong.
**Fix:** spread the warm-up heartbeats uniformly over the 15-minute interval,
which is what a real fleet looks like at any instant. The accuracy numbers fell
several points and became believable. The comment explaining this is still in the
function.

### 3. A heartbeat *just before* the first gasp counted as proof of light

Subtle, and it moved whole outages onto the wrong side of the DT/span test. A
pole heartbeats; two seconds later the wire snaps somewhere above it. Its
heartbeat is still in flight when the first gasp lands. Taken literally as "this
pole reported energized after the outage began", the transformer appears to have
a live pole under it, so a genuine transformer fault was reported as a span fault
somewhere down the line.

**Caught by** DT-fault recall in `eval_localization.py` sitting well below 100%
when it should be near-perfect. A transformer fault darkens everything and is
the easy case.
**Fix:** a 10 s margin on the "proof of light" test. One constant, one comment,
one class of wrong answer gone.

### 4. The performance harness invented "undetected" faults

The first version of `scripts/measure.py` attributed incidents to faults by
timestamp alone: "the newest open ticket is mine". With trials overlapping, trial
N's ticket got attributed to trial N+1, and N+1 was then recorded as a miss. It
reported **4 of 8 faults undetected**. The system was correct and the ruler was
broken.

**Caught by** doing the thing that has caught most of these: not believing a bad
number until I could see the mechanism. I opened the incident it claimed was
missing and it was there, correct, with the right span.
**Fix:** attribute by `dt_id` *and* freshness, and drain the network between
trials. That in turn exposed that `sim/reset` was asynchronous. Restoration
messages from the previous trial were still in flight and were erasing the next
fault, so reset became synchronous. Two bugs, both in the measurement apparatus,
both flattering-then-damning.

### And four the AI did not write, that the harnesses found anyway

These are the ones a reviewer would have hit, and none of them was visible by
reading the code. Each needed something to actually run the system and check.

- **Open tickets did not survive a restart.** `load_open()` reloaded the database
  rows but never rebuilt the in-memory tickets, so after a restart a ticket could
  never verify or close, and new evidence for the same wire raised a *second*
  ticket beside it. Found because a measurement run kept stalling on a ticket
  that would not clear.
- **Restoration was judged over poles that never reported darkness.** Only ~70%
  of poles manage a dying gasp; the rest are *inferred* dark. Those have nothing
  to send when supply returns, so they held the restored fraction at 0.72 and
  kept tickets open for a full heartbeat interval after the wire was fixed. The
  fix is the same asymmetry the localizer already rests on: only the poles that
  reported darkness owe us a restoration message. My *first* fix for this was
  itself wrong: it put gasping poles in the denominator without also watching
  them for restoration, so poles the refined hypothesis had dropped could never
  reach the numerator. The live instance caught that too.
- **A fragment of a planned shutdown was ticketed as a real fault.** Scope
  coverage was scored per hypothesis. A transformer-wide shutdown does not
  produce one clean dark subtree, so a five-pole fragment of the planned work
  failed the scope test and became a ticket, crying wolf during exactly the
  event the mechanism exists to stay quiet through.
- **So was the tail of one.** Supply comes back over ~30 s, so as a shutdown
  ends the shrinking remnant drops below the scope fraction and looks like a
  fresh fault.

All four have named regression tests. The last two were found by
`scripts/demo.py`, which is the reason that script prints PASS/FAIL and exits
non-zero rather than printing output for a human to skim. I would have read
"1 ticket, 3 suppressions" as success.

## Roughly how much is AI-generated

**About 70% of the lines, and a much smaller share of the decisions.** By area:

| Area | AI-written |
|---|---|
| Frontend | ~90% |
| API routes, models, serializers | ~85% |
| Ingest, simulator, network generator | ~75% |
| Docs (first drafts, then heavily rewritten) | ~50% |
| `core/localize.py`, `core/topology.py` | ~40%, and none of the reasoning |
| Thresholds, confidence factors, eval design | ~0% |

The column measures who typed the lines, which is the least interesting thing
about them. The two rows that matter are the last two.

What I would want to be asked instead is why `g_p` is zero for a device that was
already silent, and I can answer that without looking at the file.

## The prompts I think are my best work

**On where the LLM belongs.** This is the one that produced the feature I
shipped, because it forced the answer to be a *place*, not a technology:

> Here is the incident record: 31 fields, all computed deterministically. Do not
> write code yet. Argue both sides of this: is there any point in this pipeline
> where a language model does something a deterministic implementation cannot do
> *better*? Rule out anything where being wrong is unfalsifiable. I am
> specifically not asking you to use an LLM; "nowhere" is an acceptable answer
> and I want it argued, not conceded.

The answer that survived was: nowhere in the arithmetic, but the last hop,
thirty fields into four lines a lineman reads in Kannada at 2 a.m., has no
deterministic implementation worth writing.

**On the missing topology**, before writing any inference code:

> 60% of transformers have no pole ordering. I have coordinates for every pole
> and the transformer location. Give me five *different* approaches, and for each
> one the specific geometry that breaks it. Do not rank them. I want the failure
> cases first, because I have to describe them to an operator.

"Two branches of the same transformer down opposite sides of one road" came out
of that and is still the dominant error mode in `eval_topology.py`. Asking for
failure modes before implementations meant the turn-angle penalty existed in the
first version rather than the third.

**On my own code, the most useful review prompt I have:**

> This function decides whether a dark pole is a line fault or a failed lamp
> circuit. Walk through what it does when every monitored pole downstream has a
> dead modem. Then when there are no monitored poles downstream at all. Do not
> suggest improvements, just tell me what happens.

Forbidding suggestions is the important half. Asked for improvements, the model
rewrites the function and buries the answer. Asked only to trace, it said the
ratio was an empty product equal to 1 in both cases, but that those two cases
deserve different treatment, because "nothing could have reported" and "nothing
was there to report" are different states of knowledge. That distinction is why
`g_p = 0` for dead modems and why a leaf-pole lamp failure is reported as a
low-confidence incident instead of being suppressed.

## What I would tell the next person

The AI was fastest at the parts where I already knew what right looked like, and
most dangerous at the parts where I did not, because there it produces something
that runs, reads well, and is quietly wrong in the flattering direction. Every
bug in this repo that mattered either made a number look better or made a
failure look like success. None of them made the system crash, and none was
visible by reading the code.

The defence is not more careful reading. It is having something that runs the
system and disagrees with you: an eval harness that scores against ground truth,
a performance harness that attributes results honestly, and an acceptance script
that exits non-zero. Be suspicious of a good number, not only a bad one, and
write the check so that "looks fine" is not an available answer.
