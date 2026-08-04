# Demo video script — about 5:05

Word-for-word narration for the G6 demo video. Written to be spoken, not read:
short sentences, plain words, one idea at a time. About 780 words, which lands
near 5:05 at a natural pace.

`[CLICK]` lines are actions, not narration. Do them while the sentence next to
them is still coming out of your mouth.

The whole thing is choreographed so that **no waiting is dead air**. The faults
go in early and you talk over them while they mature. Nothing here needs a jump
cut.

---

## Before you press record

1. **Deploy first, then record against the public URL.** The address bar in the
   video is your evidence for G4 if the free tier is asleep at review time. Warm
   it with two page loads first.
2. **Just before recording**, clear the board and fill the Filtered tab. A blind
   spot needs `SILENCE_THRESHOLD_S` (1900 s) of silence to show up, and
   `fast-forward` ages it for you:
   ```bash
   curl -sX POST <BASE>/api/v1/sim/reset
   curl -sX POST <BASE>/api/v1/sim/noise/dead-device -d '{}' -H 'content-type: application/json'
   curl -sX POST '<BASE>/api/v1/sim/fast-forward?seconds=2100'
   ```
   Reset **first**, then kill the modem, then skip ahead. In that order — reset
   revives every dead modem.
3. **Leave `ANTHROPIC_API_KEY` unset**, on your recording machine and on the
   deploy. The 3:50 segment is written for the keyless path and says so out
   loud. Don't put a key on a public URL anyway — the simulator is open, so
   anyone who finds it could spend your tokens.
4. Pre-record about 15 seconds of `python scripts/demo.py --base-url <BASE>`
   finishing on its 6/6 PASS summary. You splice that in at the end.
5. Do Not Disturb on. Browser at 110% zoom, no bookmarks bar, window at least
   1400 px wide (the console is cramped below that — see DECISIONS.md). 1080p
   minimum: the reviewer has to be able to read a PIN code.
6. Rehearse once, end to end, with a stopwatch. The only step with real variance
   is whether both tickets have landed by 1:40.

---

## 0:00 – 0:32 · The problem

> [SCREEN: console, quiet network, nothing selected]

"A wire snaps somewhere in the city, and a few streets go dark.

Today the control room finds out when people start phoning in. Then it takes
about two hours to find the break. A lineman drives out and checks pole after
pole, working back from the dark houses.

Every pole here has a small device on it. It reports one thing. Am I getting
power, yes or no. There's no sensor on the wire itself.

In the next five minutes I'll break a wire. You'll watch this turn that one
signal into a place you can drive to."

## 0:32 – 0:52 · Break two wires

> [CLICK: Simulator tab → "Snap an LT span · surveyed line"]
> [CLICK: "Snap an LT span · inferred line"]

"I'm breaking two wires now.

The first one is on a transformer where the department wrote down which pole
feeds which. The second is on one where they never did. That second one is the
hard case. I'll come back to it.

The simulator shows me the real answer, so you can check my work. The detector
never sees it."

## 0:52 – 1:38 · The screen, while it waits

> [CLICK: Incidents tab. Stay on the map and list.]

"Now we wait about forty seconds. It won't raise a ticket the moment one pole
goes quiet. It waits to see if the darkness is real.

So while it waits, this is the screen. It's built for one person, at two in the
morning.

Two numbers across the top. Open outages, and households without power. That's
it. No graphs, no dials. There's a third one, but it only shows up when
something has gone wrong with a repair, and I'll show you that later.

Here's what it's doing underneath. Every pole sits on a tree, below its
transformer. When poles go dark, the break has to be right where the lit part
ends and the dark part starts. Forty dark poles behind one break is still one
break. So it's one ticket.

And there it is."

## 1:38 – 2:18 · The first ticket

> [CLICK: the first incident]

"One ticket. Not forty.

It's the wire between these two poles. Here's the location. Copy it, or open it
in maps, because the crew wants this on a phone. PIN code, ward, transformer.

Below that: households out, poles dark, and how many of those actually reported
in by themselves. Those last two numbers are different, and that matters in a
minute.

Then, why we think it's here. Confidence means one thing on this screen: the
break is within one span of that point. The reasons are written out in plain
words. And these are the next most likely spots, if the operator wants to argue
with the first one."

## 2:18 – 3:02 · The hard one

> [CLICK: Simulator tab → "Fail one pole's own lamp circuit"]
> [CLICK: "Run a published load-shedding window"]
> [CLICK: "Storm · 3 simultaneous faults"]
> [CLICK: back to Incidents → the second incident]

"I've just started some noise in the background, and three faults at once.

Now the second break. This is the real problem in this assignment.

For sixty percent of transformers, nobody ever wrote down which pole feeds
which. So the system works the layout out from the GPS coordinates instead. And
it tells the operator exactly that. Trust the coordinates, not the pole numbers.
The numbers could be off by one.

And when there's no working device between the last lit pole and the first dark
one, it doesn't invent a pole number. It says: search this much line, in metres,
and start walking from here.

A confident wrong pole number gets this system switched off by week two. A
hundred metres of line, honestly stated, doesn't."

## 3:02 – 3:36 · What it refuses to alert on

> [CLICK: Filtered tab]

"This tab exists for one reason. From the operator's chair, 'we hid it from you'
and 'we never noticed' look exactly the same.

At the top: one pole dark, everything below it still lit. That can't be a broken
wire. It's that pole's own lamp. So we say so, instead of sending a truck.

Next: poles we can't see. Their modems have stopped talking, but their lines are
fine. Silence is never proof of darkness.

At the bottom: the load shedding I started a minute ago, with the reason.

Three things went dark. No tickets. The count at the top hasn't moved."

## 3:36 – 3:50 · A crew says it's fixed

> [CLICK: Incidents tab — the storm's three tickets are in the list now]
> [CLICK: the second incident → Acknowledge → Assign crew → "Crew reports fixed"]

"Behind me, those three faults came in as three tickets. Not one, not thirty.

This one: acknowledge, assign a crew. Now a crew says it's fixed, while the
poles are still dark.

The system pushes back, in red. It won't close until the poles agree. Nothing on
this screen can override that.

And there's that third number at the top, the one I mentioned. It only appears
when this happens. The screen doesn't carry an alarm that sits at zero all
night."

## 3:50 – 4:52 · Repair, and the AI question

*The longest segment, on purpose. It's the argument the brief asks for, and it
runs while restoration verifies, so it costs you nothing.*

> [CLICK: Simulator → Repair both faults → back to the first incident → Crew brief]

"Now I'll actually repair both. And while that verifies, the AI question,
because you asked for one.

Start with where it isn't. No model goes anywhere near finding the fault. That's
a walk over a tree and some arithmetic. It's the same every time, it takes under
a millisecond, it costs nothing, and I can explain any answer line by line. A
language model is none of those things. And this is the one place where being
wrong is unrecoverable, because a truck drives to it.

There's one place a model does earn its place, and it's this panel. The ticket
has about thirty fields. What has to reach the crew is four lines: where to go,
what to carry, what to check first, and what we're unsure about. And here the
operator works in English while the crew reads Kannada.

What you're looking at is the version with no model at all, and the screen says
so. It's a template. It's a bit wooden. That Kannada is a phrase table with
numbers dropped into it. So a model isn't *needed* here. It's just better, at
the one spot where being wrong is cheap.

The model path is built and it's in the repo. If it names a pole we never sent
it, the whole answer gets thrown away and you get this template back. I'm
running without a key on purpose. So this is also what an operator sees when the
model is slow or down."

## 4:52 – 5:02 · It closes itself

> [SCREEN: the incident, now verified]

"And there it is. Verified.

Nobody clicked anything to make that happen. The poles reported their own power
back, on their own radios, and the ticket moved by itself. Closing is the only
human step, and it only unlocks once the poles agree."

## 5:02 – 5:12 · Close

> [SPLICE: the pre-recorded `scripts/demo.py` 6/6 PASS summary]

"That's the same set of checks from one command. One break, three at once, a
dead modem, load shedding, a repair, and the crew who claimed a fix. Six out of
six.

Clone it, `docker compose up`, and it fills itself with data. How it works, and
what's still broken, are both in the repo."

---

## If you overrun

Rehearse with a stopwatch. If you're past 5:30, cut in this order:

1. The storm sentence at 3:36. `demo.py` covers it at the end anyway.
2. The last paragraph of the first ticket, at 1:38 — the "next most likely
   spots" part. The hard one at 2:18 makes the same point better.
3. The middle paragraph of the AI segment, the "one place it earns its place"
   part. Keep the first paragraph — *where the model isn't* — no matter what
   else goes. That's the part they're actually testing.

**Never cut:** the hard one at 2:18, the Filtered tab, or the ticket closing
itself. Those are the three things the marking scheme pays for.

## Speaking notes

- Full stop, then breathe. Most of these sentences are short on purpose. If you
  run two together you'll sound rushed and you'll drift over time.
- Read the real numbers off the screen. Where the script says "a hundred metres"
  or "confidence", say what's actually rendered in front of you.
- If you fluff a line, stop, pause for two seconds, and say the sentence again
  from the start. That's a clean cut point in any editor.
