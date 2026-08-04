"""The one place an LLM earns its keep: the crew field brief.

WHERE THE MODEL IS *NOT*
------------------------
It does not localize the fault. Localization is a graph walk plus a likelihood
ratio: deterministic, sub-millisecond, free, identical on every run, and
explainable line by line to an operator who does not trust it yet. A language
model is none of those things, and asking one to reason about which span failed
would make the most safety-relevant number in the system unauditable. Every
figure in the brief below - span, coordinates, PIN, pole count, households,
confidence - is computed before the model is called and passed in as data.

WHERE IT IS
-----------
Between the system and the human at the other end of the radio. The incident
record has about thirty fields. What has to leave the control room is four
lines that a lineman on a two-wheeler at 2 a.m. can act on:

    where to go, what to take, what to check first, and what we are unsure of

and, in Karnataka, those four lines are read in Kannada while the operator
works in English. Compressing structured evidence into role-appropriate
instructions and rendering them in the reader's language is the only part of
this pipeline with no deterministic implementation worth writing. A phrase
table can translate words; it cannot decide that a 140 m corridor on an
inferred line means "start at the pole nearest the transformer and walk out",
or that an 11 m PCC pole with a snapped LT span needs a different vehicle than
a blown DT fuse.

WHAT KEEPS IT HONEST
--------------------
1. Structured output (`output_config.format`) - the response is always a valid
   brief object or it is not used at all.
2. A grounding check. Every pole, transformer, feeder and substation ID, and
   every PIN-shaped six-digit number, must appear in the payload we sent. If
   the model invents one we throw the whole response away and fall back to the
   template. Hallucinating an asset ID into a dispatch instruction is the
   failure that would end this feature's life in production, so it is checked
   rather than hoped for.
   It is a check over identifiers, not over arithmetic: a fabricated *quantity*
   ("about 400 households" when the record says 38) would pass. That gap is
   listed in DECISIONS.md rather than papered over, and it is bounded by the
   model having no numeric authority - the span, coordinates, confidence and
   impact are all rendered from the record on the same screen.
3. A deterministic template renderer that produces the same brief in plainer
   language, used whenever the key is missing, the model is slow, the response
   fails validation, or the request is refused. The console labels which one
   the operator is reading. The deployed demo has no key by default, so this
   path is what a reviewer sees, and it is a first-class output rather than an
   error state.
4. It is never on the critical path. Detection, ticketing and restoration
   verification all complete without it; the brief is generated after the
   ticket exists, and its absence degrades nothing.

COST (Claude Opus 5, $5 / $25 per Mtok)
---------------------------------------
~1,150 input tokens (the incident payload plus a 700-token system prompt that
carries a cache breakpoint) and ~400 output tokens per brief:
    uncached   1150/1e6*5 + 400/1e6*25  = $0.0158
    cached     the system prompt reads at 0.1x after the first call in 5 min
At the department's monsoon peak of 120 outages a day that is under $2/day,
against a two-hour truck roll per outage today.
"""

from __future__ import annotations

import json
import logging
import re
import time

from app.config import settings

log = logging.getLogger(__name__)

SYSTEM_PROMPT = """You write dispatch briefs for the Karnataka State Power \
Distribution Board control room. A fault-location system has already worked out \
where the fault is; your only job is to turn its output into instructions a line \
crew can act on in the dark.

Who reads this: a lineman with a two-wheeler, a ladder, and hand tools, who has \
worked these streets for years and does not need to be told what a distribution \
transformer is. He reads Kannada. The control room operator who dispatches him \
reads English.

Rules, in order of importance:

1. Never state a pole ID, transformer ID, feeder ID, coordinate, PIN code or \
count that is not present in the input. You have no knowledge of this network \
beyond what you are given. If a field is absent, leave it out rather than \
guessing at it.
2. Never contradict or re-derive the location. The span in the input is the \
answer. If confidence is low or a search corridor is given, say how far to \
search and where to start - do not offer an alternative theory of the fault.
3. Be concrete about what to bring. Base it only on the fault kind, the pole \
type, the span length and the corridor length you are given. A span fault on a \
PCC pole needs conductor, a come-along and a ladder; a transformer fault needs \
an HT fuse set and, if it is the transformer itself, a vehicle that can carry \
one. Say what you can justify from the data and no more.
4. Lead with the location. The first thing on the screen is where to go.
5. Short sentences. No preamble, no restating the question, no pleasantries. \
The operator is reading this while three phones are ringing.
6. `kannada` must carry the same instructions as `dispatch_line` and \
`what_to_check`, written for the lineman, not a word-for-word translation. \
Keep asset IDs and numerals in Latin script - they are read off a pole.
7. If the input says the pole ordering was inferred rather than surveyed, the \
brief must say plainly that the pole IDs may be off by one and the crew should \
trust the coordinates and the corridor over the ID."""

# Structured output contract. The response either matches this or is discarded.
BRIEF_SCHEMA = {
    "type": "object",
    "properties": {
        "headline": {
            "type": "string",
            "description": "One line, under 90 characters: what broke and where.",
        },
        "dispatch_line": {
            "type": "string",
            "description": "Two or three sentences telling the crew where to go and "
                           "how to find the fault on arrival.",
        },
        "what_to_check": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Two to four checks, most likely cause first.",
        },
        "equipment": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Materials and tools justified by the fault kind and pole type.",
        },
        "uncertainty": {
            "type": "string",
            "description": "What the system is unsure of and what the crew should do "
                           "about it. Empty string if the location is exact.",
        },
        "kannada": {
            "type": "string",
            "description": "The same instructions in Kannada, for the crew.",
        },
    },
    "required": ["headline", "dispatch_line", "what_to_check", "equipment",
                 "uncertainty", "kannada"],
    "additionalProperties": False,
}

ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string",
                   "description": "Two or three sentences. Plain language."},
        "grounded": {"type": "boolean",
                     "description": "False if the incident record does not contain "
                                    "what is needed to answer."},
    },
    "required": ["answer", "grounded"],
    "additionalProperties": False,
}

# --- deterministic fallback ---------------------------------------------------

KANNADA = {
    "span": "ವಿದ್ಯುತ್ ಮಾರ್ಗ ತುಂಡಾಗಿದೆ",
    "dt": "ಪರಿವರ್ತಕದಲ್ಲಿ ದೋಷ",
    "feeder": "ಫೀಡರ್ ಸ್ಥಗಿತ",
    "go_to": "ಸ್ಥಳಕ್ಕೆ ಹೋಗಿ",
    "between": "ಕಂಬಗಳ ನಡುವೆ",
    "poles_dark": "ಕಂಬಗಳಲ್ಲಿ ವಿದ್ಯುತ್ ಇಲ್ಲ",
    "households": "ಮನೆಗಳಿಗೆ ಪರಿಣಾಮ",
    "search": "ಈ ಅಂತರದಲ್ಲಿ ಮಾರ್ಗವನ್ನು ಪರಿಶೀಲಿಸಿ",
    "check_jumper": "ಜಂಪರ್ ಮತ್ತು ಸಂಪರ್ಕಗಳನ್ನು ಪರಿಶೀಲಿಸಿ",
    "check_fuse": "ಎಚ್‌ಟಿ ಫ್ಯೂಸ್ ಪರಿಶೀಲಿಸಿ",
    "uncertain": "ಕಂಬದ ಸಂಖ್ಯೆ ಒಂದು ಕಂಬದಷ್ಟು ವ್ಯತ್ಯಾಸವಾಗಬಹುದು; ಜಿಪಿಎಸ್ ನಿರ್ದೇಶಾಂಕಗಳನ್ನು ನಂಬಿ",
}

EQUIPMENT = {
    "span": ["LT conductor and jointing sleeves", "Come-along / wire tensioner",
             "Ladder", "Insulated gloves and line tester"],
    "dt": ["HT fuse set (DT rating)", "Insulated gloves and line tester",
           "Earthing rod"],
    "feeder": ["Coordinate with the 11 kV substation operator before any line work",
               "Insulated gloves and line tester"],
}


def render_template_brief(ctx: dict) -> dict:
    """Deterministic brief. No model, no key, no network.

    This is what the deployed demo shows by default, so it is written to be
    genuinely usable rather than to look like a degraded mode.
    """
    kind = ctx.get("fault_kind", "span")
    loc = ctx.get("location", {})
    imp = ctx.get("impact", {})
    unc = ctx.get("uncertainty", {})
    lat, lon = loc.get("nav_lat"), loc.get("nav_lon")
    pin = loc.get("pincode") or "unknown"
    corridor = unc.get("corridor_length_m") or 0

    if kind == "feeder":
        headline = f"Feeder {ctx.get('feeder_id')} down - {imp.get('households', 0)} households"
        where = (f"11 kV feeder {ctx.get('feeder_id')} has lost supply across "
                 f"{len(ctx.get('child_dt_ids') or [])} transformers. Start at the "
                 f"substation end at {lat}, {lon}.")
        checks = ["Confirm the feeder breaker status at the substation",
                  "Check for an obvious HT fault along the feeder route",
                  "Do not begin LT work until the feeder is confirmed isolated"]
    elif kind == "dt":
        headline = f"Transformer {ctx.get('dt_id')} down - {imp.get('households', 0)} households"
        where = (f"Go to distribution transformer {ctx.get('dt_id')} at {lat}, {lon} "
                 f"(PIN {pin}). Every pole under it is dark and nothing below it is lit, "
                 f"so the fault is at the transformer or its HT fuse.")
        checks = ["HT fuse on the transformer - most common cause of this pattern",
                  "LT side bushings and the main LT switch",
                  "Transformer oil level and any sign of a blown bushing"]
    else:
        span_from = loc.get("span_from") or "the transformer"
        span_to = loc.get("span_to")
        headline = f"LT span down: {span_from} to {span_to} - {imp.get('households', 0)} households"
        where = (f"Go to {lat}, {lon} (PIN {pin}), the span between pole {span_from} "
                 f"and pole {span_to}.")
        if corridor > 45:
            where += (f" The poles in between have no working device, so the break is "
                      f"somewhere along {corridor:.0f} m of line. Start at {span_from} "
                      f"and walk out towards {span_to}.")
        checks = ["The span itself for a snapped or dropped conductor",
                  f"The jumper connections at pole {span_to}",
                  "Tree contact or a fallen branch across the line"]

    equip = list(EQUIPMENT.get(kind, EQUIPMENT["span"]))
    pole_type = loc.get("pole_type") or ""
    if "11m" in pole_type or "Steel" in pole_type:
        equip.append(f"Taller ladder or pole-top kit ({pole_type})")

    uncertainty = ""
    if ctx.get("topology_source") != "surveyed":
        uncertainty = ("The pole ordering for this transformer was never surveyed, so it "
                       "was inferred from pole coordinates. The pole IDs may be off by "
                       "one - trust the coordinates and search the corridor.")
    elif corridor > 45:
        uncertainty = (f"The exact span is bracketed to {corridor:.0f} m because the poles "
                       f"in between have no device fitted.")

    kn = [
        f"{KANNADA.get(kind, KANNADA['span'])}. {KANNADA['go_to']}: {lat}, {lon} (PIN {pin}).",
        f"{imp.get('affected_poles', 0)} {KANNADA['poles_dark']}, "
        f"{imp.get('households', 0)} {KANNADA['households']}.",
    ]
    if corridor > 45:
        kn.append(f"{KANNADA['search']}: {corridor:.0f} m.")
    kn.append(KANNADA["check_fuse"] if kind == "dt" else KANNADA["check_jumper"])
    if uncertainty:
        kn.append(KANNADA["uncertain"])

    return {
        "headline": headline,
        "dispatch_line": where,
        "what_to_check": checks,
        "equipment": equip,
        "uncertainty": uncertainty,
        "kannada": " ".join(kn),
        "source": "template",
        "model": None,
    }


# --- grounding check ----------------------------------------------------------

ID_RE = re.compile(r"\b(?:P-\d{4,7}|D-\d{3,5}|F-\d{2}-\d{2}|SS-\d{2}|\d{6})\b")


def grounding_violations(text: str, ctx: dict) -> list[str]:
    """Every asset ID and PIN in the model's output must be in what we sent it.

    This is the check that decides whether the feature is safe to ship. A brief
    that says "check pole P-024431" when P-024431 is nowhere in the incident is
    worse than no brief at all, because a crew will drive to it.
    """
    allowed = set(ID_RE.findall(json.dumps(ctx)))
    return sorted({tok for tok in ID_RE.findall(text) if tok not in allowed})


# --- the model call -----------------------------------------------------------

class AIBriefService:
    def __init__(self, settings_obj=None):
        self.s = settings_obj or settings
        self._client = None
        self.stats = {"calls": 0, "fallbacks": 0, "grounding_rejects": 0,
                      "refusals": 0, "errors": 0, "input_tokens": 0,
                      "output_tokens": 0, "last_latency_ms": 0.0}

    @property
    def enabled(self) -> bool:
        return bool(self.s.anthropic_api_key)

    def _get_client(self):
        if self._client is None:
            from anthropic import AsyncAnthropic
            self._client = AsyncAnthropic(
                api_key=self.s.anthropic_api_key,
                timeout=self.s.ai_timeout_s,
                max_retries=1,
            )
        return self._client

    async def brief(self, ctx: dict) -> dict:
        """Generate a field brief. Always returns something usable."""
        if not self.enabled:
            out = render_template_brief(ctx)
            out["reason"] = "No ANTHROPIC_API_KEY configured; deterministic brief."
            return out
        try:
            data, usage = await self._call(SYSTEM_PROMPT, ctx, BRIEF_SCHEMA)
        except Exception as exc:                      # timeout, transport, refusal
            log.warning("AI brief unavailable (%s); using template", exc)
            self.stats["errors"] += 1
            self.stats["fallbacks"] += 1
            out = render_template_brief(ctx)
            out["reason"] = f"Model unavailable ({type(exc).__name__}); deterministic brief."
            return out

        bad = grounding_violations(json.dumps(data, ensure_ascii=False), ctx)
        if bad:
            # The model referred to an asset we never gave it. Discard the whole
            # response rather than trying to repair it.
            log.warning("AI brief rejected: ungrounded identifiers %s", bad)
            self.stats["grounding_rejects"] += 1
            self.stats["fallbacks"] += 1
            out = render_template_brief(ctx)
            out["reason"] = (f"Model output referenced identifiers not in the incident "
                             f"({', '.join(bad[:3])}); rejected and replaced with the "
                             f"deterministic brief.")
            return out

        data["source"] = "model"
        data["model"] = self.s.anthropic_model
        data["usage"] = usage
        return data

    async def answer(self, ctx: dict, question: str) -> dict:
        """Grounded Q&A over one incident. Cannot see anything else."""
        if not self.enabled:
            return {
                "answer": "The assistant needs an ANTHROPIC_API_KEY to answer free-text "
                          "questions. Every fact it would use is already on this page: "
                          "the span, the corridor, the confidence factors and the "
                          "affected pole list.",
                "grounded": False, "source": "template",
            }
        system = (SYSTEM_PROMPT + "\n\nYou are now answering one question from the control "
                  "room operator about this incident. Answer only from the incident record "
                  "below. If the record does not contain the answer, say so and set "
                  "grounded to false - do not reason about the network from general "
                  "knowledge.")
        payload = {"incident": ctx, "question": question[:600]}
        try:
            data, usage = await self._call(system, payload, ANSWER_SCHEMA)
        except Exception as exc:
            self.stats["errors"] += 1
            return {"answer": f"The assistant is unavailable ({type(exc).__name__}).",
                    "grounded": False, "source": "error"}
        bad = grounding_violations(data.get("answer", ""), payload)
        if bad:
            self.stats["grounding_rejects"] += 1
            return {"answer": "The assistant's answer referenced assets that are not part "
                              "of this incident, so it was discarded.",
                    "grounded": False, "source": "rejected"}
        data["source"] = "model"
        data["usage"] = usage
        return data

    async def _call(self, system: str, payload: dict, schema: dict) -> tuple[dict, dict]:
        client = self._get_client()
        t0 = time.perf_counter()
        msg = await client.messages.create(
            model=self.s.anthropic_model,
            max_tokens=self.s.ai_max_output_tokens,
            # The system prompt is stable across every call, so it carries a cache
            # breakpoint: after the first brief in a five-minute window the whole
            # prefix reads at a tenth of the input price.
            system=[{"type": "text", "text": system,
                     "cache_control": {"type": "ephemeral"}}],
            # `effort: low` keeps latency and spend down - this is a rendering task,
            # not a reasoning one - and `format` guarantees a parseable brief.
            output_config={"effort": "low",
                           "format": {"type": "json_schema", "schema": schema}},
            messages=[{"role": "user",
                       "content": json.dumps(payload, ensure_ascii=False)}],
        )
        elapsed = (time.perf_counter() - t0) * 1000
        self.stats["calls"] += 1
        self.stats["last_latency_ms"] = round(elapsed, 1)

        # Safety classifiers can decline; that is a normal 200, not an exception.
        if msg.stop_reason == "refusal":
            self.stats["refusals"] += 1
            raise RuntimeError("model declined the request")

        text = next((b.text for b in msg.content if b.type == "text"), None)
        if not text:
            raise RuntimeError("no text block in response")
        usage = {
            "input_tokens": msg.usage.input_tokens,
            "output_tokens": msg.usage.output_tokens,
            "cache_read_input_tokens": getattr(msg.usage, "cache_read_input_tokens", 0),
            "latency_ms": round(elapsed, 1),
            "est_cost_usd": round(
                msg.usage.input_tokens / 1e6 * 5 + msg.usage.output_tokens / 1e6 * 25, 5),
        }
        self.stats["input_tokens"] += msg.usage.input_tokens
        self.stats["output_tokens"] += msg.usage.output_tokens
        return json.loads(text), usage


def build_context(incident, graph) -> dict:
    """Everything the model is allowed to know about one incident.

    Deliberately small and deliberately pre-computed: no free-text notes, no
    other incidents, no operator identities, and every number already decided by
    the localizer.
    """
    span_to_pole = graph.poles.get(incident.span_to) if incident.span_to else None
    dt = graph.dts.get(incident.dt_id) if incident.dt_id else None
    return {
        "incident_id": incident.id,
        "fault_kind": incident.kind,
        "feeder_id": incident.feeder_id,
        "dt_id": incident.dt_id,
        "child_dt_ids": [],
        "topology_source": incident.topology_source,
        "location": {
            "span_from": incident.span_from,
            "span_to": incident.span_to,
            "nav_lat": incident.nav_lat,
            "nav_lon": incident.nav_lon,
            "pincode": incident.pincode,
            "pincode_inferred": incident.pincode_inferred,
            "ward": incident.ward,
            "pole_type": span_to_pole.pole_type if span_to_pole else None,
            "transformer_capacity_kva": dt.capacity_kva if dt else None,
        },
        "impact": {
            "affected_poles": incident.affected_pole_count,
            "poles_that_reported_dark": incident.monitored_dark_count,
            "households": incident.households_affected,
            "severity": incident.severity,
        },
        "uncertainty": {
            "confidence": incident.confidence,
            "confidence_band": incident.confidence_band,
            "corridor_length_m": incident.corridor_length_m,
            "candidate_span_count": len(incident.candidate_spans or []),
            "reasons": [f.get("detail") for f in (incident.confidence_factors or [])],
        },
        "detected_at": incident.detected_at.isoformat() if incident.detected_at else None,
        "status": incident.status,
    }
