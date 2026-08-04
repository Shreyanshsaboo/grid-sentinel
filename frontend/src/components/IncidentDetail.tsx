/** The detail panel: everything needed to dispatch, in reading order.
 *
 *   1. Where to go, in big type, with a copy button and a maps link. This is
 *      the whole product — a lineman is standing there waiting for it.
 *   2. Why we believe it. The confidence number is never shown alone; each
 *      factor that produced it is written out in a sentence, because an
 *      operator who cannot interrogate a score learns to ignore it.
 *   3. The lifecycle buttons, with `resolved` deliberately not closing anything.
 *   4. The crew brief (LLM or template — always labelled which).
 *   5. The audit trail.
 */
import { useEffect, useState } from "react";
import type { Brief, IncidentDetail as Detail } from "../api";
import { api, fmt } from "../api";

function Section({ title, children, right }: { title: string; children: React.ReactNode; right?: React.ReactNode }) {
  return (
    <section className="border-t border-edge px-4 py-3">
      <div className="mb-2 flex items-center justify-between">
        <h3 className="text-[11px] font-semibold uppercase tracking-wider text-dim">{title}</h3>
        {right}
      </div>
      {children}
    </section>
  );
}

function CopyButton({ text, label }: { text: string; label: string }) {
  const [done, setDone] = useState(false);
  return (
    <button
      onClick={async () => {
        try {
          await navigator.clipboard.writeText(text);
        } catch {
          /* clipboard blocked (insecure origin) — the value is on screen anyway */
        }
        setDone(true);
        setTimeout(() => setDone(false), 1400);
      }}
      className="rounded border border-edge bg-ink-700 px-2 py-1 text-[11px] text-dim hover:bg-ink-600 hover:text-text"
    >
      {done ? "copied" : label}
    </button>
  );
}

/** Hides the whole right rail and hands the width back to the map. Shared with
 *  the empty state so the control sits in the same place either way. */
export function CollapseButton({ onClick }: { onClick: () => void }) {
  return (
    <button
      onClick={onClick}
      aria-label="Hide the detail panel"
      title="Hide this panel — the map takes the width"
      className="flex shrink-0 items-center gap-1 rounded border border-edge bg-ink-700 px-2 py-1 text-[11px] leading-none text-dim hover:bg-ink-600 hover:text-text"
    >
      hide
      <svg viewBox="0 0 24 24" className="h-3 w-3" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
        <path d="m9 6 6 6-6 6" />
      </svg>
    </button>
  );
}

const NEXT_LABEL: Record<string, string> = {
  acknowledged: "Acknowledge",
  crew_assigned: "Assign crew",
  resolved: "Crew reports fixed",
  cancelled: "Cancel ticket",
};

export default function IncidentDetailPanel({
  incident,
  onAction,
  onDismiss,
  onCollapse,
}: {
  incident: Detail;
  onAction: () => void;
  onDismiss: () => void;
  onCollapse: () => void;
}) {
  const [brief, setBrief] = useState<Brief | null>(incident.ai_brief);
  const [briefLoading, setBriefLoading] = useState(false);
  const [question, setQuestion] = useState("");
  const [answer, setAnswer] = useState<{ answer: string; source: string } | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    setBrief(incident.ai_brief);
    setAnswer(null);
    setError(null);
  }, [incident.id]);

  const act = async (fn: () => Promise<unknown>, key: string) => {
    setBusy(key);
    setError(null);
    try {
      await fn();
      onAction();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(null);
    }
  };

  const loadBrief = async (refresh = false) => {
    setBriefLoading(true);
    try {
      setBrief(await api.brief(incident.id, refresh));
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBriefLoading(false);
    }
  };

  const mapsUrl = `https://www.google.com/maps/search/?api=1&query=${incident.nav[0]},${incident.nav[1]}`;
  const inferred = incident.topology_source !== "surveyed";
  const restoredPct = Math.round(incident.restored_fraction * 100);
  const done = ["cancelled", "closed"].includes(incident.status);

  return (
    <div className="flex h-full flex-col overflow-y-auto">
      {/* --- 1. Where to go ------------------------------------------------ */}
      <div className="px-4 pb-3 pt-4">
        <div className="mb-1 flex items-center gap-2 text-[11px] uppercase tracking-wider text-dim">
          <span className="font-mono">{incident.id}</span>
          <span>·</span>
          <span>detected {fmt.ago(incident.detected_at)}</span>
          <span>·</span>
          <span>{fmt.dur(incident.detect_latency_s)} after first symptom</span>
          <div className="ml-auto flex shrink-0 items-center gap-1">
            <button
              onClick={onDismiss}
              aria-label="Clear this incident"
              title="Deselect this incident — clears it from the map"
              className="rounded border border-edge bg-ink-700 px-2 py-1 text-[11px] leading-none text-dim hover:bg-ink-600 hover:text-text"
            >
              ✕
            </button>
            <CollapseButton onClick={onCollapse} />
          </div>
        </div>

        <h2 className="text-lg font-semibold leading-tight text-text">
          {incident.kind === "feeder"
            ? `11 kV feeder ${incident.feeder_id} is down`
            : incident.kind === "dt"
              ? `Transformer ${incident.dt_id} has lost supply`
              : `LT span between ${incident.span_from ?? "the transformer"} and ${incident.span_to}`}
        </h2>

        {/* A finished ticket keeps its record, but nothing below is a dispatch
            any more — say so once, and give the operator the one button that
            takes it off their screen. */}
        {done && (
          <div className="mt-2 flex items-start justify-between gap-3 rounded-md border border-edge bg-ink-700/60 px-3 py-2">
            <p className="text-[12px] leading-snug text-dim">
              {incident.status === "cancelled"
                ? "Cancelled — no crew should be dispatched. The span has been cleared from the map."
                : "Closed — the poles have reported supply back. The span has been cleared from the map."}
            </p>
            <button
              onClick={onDismiss}
              className="shrink-0 rounded border border-edge bg-ink-700 px-2 py-1 text-[11px] text-dim hover:bg-ink-600 hover:text-text"
            >
              dismiss
            </button>
          </div>
        )}

        <div className="mt-2 rounded-md border border-edge bg-ink-800 p-3">
          <div className="flex items-start justify-between gap-3">
            <div>
              <div className="text-[11px] uppercase tracking-wider text-dim">Drive to</div>
              <div className="mt-0.5 font-mono text-base text-text">{fmt.coord(incident.nav)}</div>
              <div className="mt-1 text-[12px] text-dim">
                PIN {incident.pincode ?? "—"}
                {incident.pincode_inferred && (
                  <span className="ml-1 text-medium" title="This pole had no PIN in the asset export; taken from the nearest pole that did.">
                    (inferred)
                  </span>
                )}
                {incident.ward && ` · ward ${incident.ward}`}
                {incident.dt_id && ` · ${incident.dt_id}`}
              </div>
            </div>
            <div className="flex shrink-0 flex-col gap-1.5">
              <CopyButton text={fmt.coord(incident.nav)} label="copy" />
              <a
                href={mapsUrl}
                target="_blank"
                rel="noreferrer"
                className="rounded border border-edge bg-ink-700 px-2 py-1 text-center text-[11px] text-dim hover:bg-ink-600 hover:text-text"
              >
                open map
              </a>
            </div>
          </div>

          {incident.corridor_length_m > 45 && (
            <div className="mt-2.5 rounded border border-medium/40 bg-medium/10 px-2.5 py-2 text-[12px] text-medium">
              <b>Search {Math.round(incident.corridor_length_m)} m of line.</b> The poles between
              the last confirmed-live pole and the first confirmed-dark one have no working device,
              so {incident.candidate_spans.length} spans are still consistent with the reports.
              Start at {incident.candidate_spans[0]?.from_pole ?? "the transformer"} and walk out.
            </div>
          )}
          {inferred && (
            <div className="mt-2 text-[12px] text-medium">
              Pole ordering for this transformer was never surveyed — it was inferred from pole
              coordinates. <b>Trust the coordinates over the pole IDs</b>; the IDs may be off by one.
            </div>
          )}
        </div>

        <div className="mt-2.5 grid grid-cols-3 gap-2 text-center">
          {[
            ["Households", incident.households_affected.toLocaleString()],
            ["Poles dark", String(incident.affected_pole_count)],
            ["Reported in", String(incident.monitored_dark_count)],
          ].map(([k, v]) => (
            <div key={k} className="rounded border border-edge bg-ink-800 px-2 py-1.5">
              <div className="text-base font-semibold text-text">{v}</div>
              <div className="text-[10px] uppercase tracking-wide text-dim">{k}</div>
            </div>
          ))}
        </div>
      </div>

      {incident.restoration_disputed && (
        <div className="mx-4 rounded-md border border-critical bg-critical/15 px-3 py-2.5 text-[12px] text-critical">
          <b>A crew reported this fixed, but the poles are still dark.</b> Only {restoredPct}% of the
          monitored poles have reported supply back. This ticket will not close until the telemetry
          agrees.
        </div>
      )}

      {/* --- 2. Why we believe it ------------------------------------------ */}
      <Section
        title="Why we think it is here"
        right={
          <span className="font-mono text-[11px] text-dim">
            {Math.round(incident.confidence * 100)}% confidence
          </span>
        }
      >
        <p className="mb-2 text-[11px] text-dim">
          Confidence means: the fault is within one span of the point above.
        </p>
        <ul className="space-y-1.5">
          {incident.confidence_factors.map((f, n) => (
            <li key={n} className="flex gap-2 text-[12px] leading-snug">
              <span
                className={`mt-1 h-1.5 w-1.5 shrink-0 rounded-full ${
                  f.weight >= 0.95 ? "bg-good" : f.weight >= 0.8 ? "bg-medium" : "bg-high"
                }`}
              />
              <span className="text-text/90">{f.detail}</span>
            </li>
          ))}
        </ul>
        {incident.candidate_spans.length > 1 && (
          <div className="mt-2.5">
            <div className="mb-1 text-[11px] text-dim">Candidate spans, most likely first:</div>
            <div className="space-y-1">
              {incident.candidate_spans.slice(0, 5).map((s) => (
                <div
                  key={`${s.from_pole}-${s.to_pole}`}
                  className="flex items-center gap-2 font-mono text-[11px]"
                >
                  <div className="h-1.5 flex-1 overflow-hidden rounded bg-ink-600">
                    <div
                      className="h-full bg-low"
                      style={{ width: `${Math.max(3, s.posterior * 100)}%` }}
                    />
                  </div>
                  <span className="w-9 text-right text-dim">{Math.round(s.posterior * 100)}%</span>
                  <span className="w-40 truncate text-text/80">
                    {s.from_pole ?? "DT"} → {s.to_pole}
                  </span>
                </div>
              ))}
            </div>
          </div>
        )}
      </Section>

      {/* --- 3. Lifecycle -------------------------------------------------- */}
      <Section title="Ticket">
        {error && (
          <div className="mb-2 rounded border border-critical/50 bg-critical/10 px-2 py-1.5 text-[12px] text-critical">
            {error}
          </div>
        )}
        <div className="flex flex-wrap gap-1.5">
          {incident.allowed_transitions.map((t) => (
            <button
              key={t}
              disabled={busy !== null}
              onClick={() =>
                act(
                  () =>
                    api.transition(
                      incident.id,
                      t,
                      t === "crew_assigned" ? "CREW-07-B" : undefined,
                    ),
                  t,
                )
              }
              className={`rounded border px-2.5 py-1 text-[12px] disabled:opacity-40 ${
                t === "cancelled"
                  ? "border-edge bg-ink-700 text-dim hover:text-text"
                  : "border-low/40 bg-low/10 text-low hover:bg-low/20"
              }`}
            >
              {busy === t ? "…" : (NEXT_LABEL[t] ?? t)}
            </button>
          ))}
          {incident.status === "verified" && (
            <button
              disabled={busy !== null}
              onClick={() => act(() => api.close(incident.id), "close")}
              className="rounded border border-good/40 bg-good/10 px-2.5 py-1 text-[12px] text-good hover:bg-good/20"
            >
              Close ticket
            </button>
          )}
          {incident.status === "closed" && (
            <span className="text-[12px] text-good">
              Closed — restoration confirmed from telemetry
              {incident.verify_latency_s !== null && ` in ${fmt.dur(incident.verify_latency_s)}`}.
            </span>
          )}
        </div>
        <div className="mt-2 text-[11px] text-dim">
          Restoration is measured, not claimed: {restoredPct}% of the {incident.monitored_dark_count}{" "}
          monitored poles in this outage have reported supply back on their own radios.
        </div>
      </Section>

      {/* --- 4. Crew brief -------------------------------------------------- */}
      <Section
        title="Crew brief"
        right={
          <div className="flex items-center gap-1.5">
            {brief && (
              <span
                className={`rounded border px-1.5 py-px text-[10px] ${
                  brief.source === "model"
                    ? "border-low/40 bg-low/10 text-low"
                    : "border-edge bg-ink-800 text-dim"
                }`}
                title={
                  brief.source === "model"
                    ? `Written by ${brief.model}. Every figure was computed before the model was called.`
                    : "Deterministic template — no model was called."
                }
              >
                {brief.source === "model" ? brief.model : "deterministic"}
              </span>
            )}
            <button
              onClick={() => loadBrief(!!brief)}
              disabled={briefLoading}
              className="rounded border border-edge bg-ink-700 px-2 py-1 text-[11px] text-dim hover:text-text disabled:opacity-40"
            >
              {briefLoading ? "…" : brief ? "regenerate" : "generate"}
            </button>
          </div>
        }
      >
        {!brief && !briefLoading && (
          <p className="text-[12px] text-dim">
            Turns this incident into four lines a lineman can act on, in English and Kannada.
          </p>
        )}
        {brief && (
          <div className="space-y-2 text-[12.5px] leading-snug">
            <div className="font-semibold text-text">{brief.headline}</div>
            <p className="text-text/90">{brief.dispatch_line}</p>
            {brief.what_to_check.length > 0 && (
              <div>
                <div className="text-[11px] uppercase tracking-wide text-dim">Check first</div>
                <ul className="ml-4 list-disc text-text/90">
                  {brief.what_to_check.map((c, n) => (
                    <li key={n}>{c}</li>
                  ))}
                </ul>
              </div>
            )}
            {brief.equipment.length > 0 && (
              <div>
                <div className="text-[11px] uppercase tracking-wide text-dim">Take</div>
                <div className="text-text/90">{brief.equipment.join(" · ")}</div>
              </div>
            )}
            {brief.uncertainty && (
              <div className="rounded border border-medium/30 bg-medium/5 px-2 py-1.5 text-medium">
                {brief.uncertainty}
              </div>
            )}
            <div className="rounded border border-edge bg-ink-800 px-2 py-1.5">
              <div className="mb-0.5 text-[10px] uppercase tracking-wide text-dim">
                For the crew (Kannada)
              </div>
              <div className="text-text/90">{brief.kannada}</div>
            </div>
            {brief.reason && <div className="text-[11px] text-dim">{brief.reason}</div>}
            {brief.usage && (
              <div className="font-mono text-[10px] text-dim">
                {brief.usage.input_tokens} in / {brief.usage.output_tokens} out ·{" "}
                ${brief.usage.est_cost_usd.toFixed(4)} · {Math.round(brief.usage.latency_ms)} ms
              </div>
            )}
          </div>
        )}

        <form
          className="mt-3 flex gap-1.5"
          onSubmit={async (e) => {
            e.preventDefault();
            if (!question.trim()) return;
            setAnswer(null);
            setBusy("ask");
            try {
              setAnswer(await api.ask(incident.id, question));
            } catch (err) {
              setError(err instanceof Error ? err.message : String(err));
            } finally {
              setBusy(null);
            }
          }}
        >
          <input
            value={question}
            onChange={(e) => setQuestion(e.target.value)}
            placeholder="Ask about this incident…"
            className="flex-1 rounded border border-edge bg-ink-800 px-2 py-1.5 text-[12px] text-text placeholder:text-dim focus:border-low focus:outline-none"
          />
          <button
            disabled={busy === "ask"}
            className="rounded border border-edge bg-ink-700 px-2.5 py-1 text-[12px] text-dim hover:text-text disabled:opacity-40"
          >
            {busy === "ask" ? "…" : "ask"}
          </button>
        </form>
        {answer && (
          <div className="mt-2 rounded border border-edge bg-ink-800 px-2 py-1.5 text-[12px] text-text/90">
            {answer.answer}
            <div className="mt-1 text-[10px] text-dim">
              Answered only from this incident's record.
            </div>
          </div>
        )}
      </Section>

      {/* --- 5. Audit trail -------------------------------------------------- */}
      <Section title="Timeline">
        <ol className="space-y-2">
          {incident.timeline.map((e, n) => (
            <li key={n} className="flex gap-2 text-[12px]">
              <span className="mt-1 h-1.5 w-1.5 shrink-0 rounded-full bg-edge" />
              <div>
                <div className="text-text/90">{e.message}</div>
                <div className="text-[10px] text-dim">
                  {new Date(e.at).toLocaleTimeString()} · {e.actor}
                </div>
              </div>
            </li>
          ))}
        </ol>
      </Section>
    </div>
  );
}
