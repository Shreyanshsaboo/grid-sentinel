/** The simulator drawer.
 *
 * This is how the system gets evaluated, so the panel is built around the one
 * question a reviewer is actually asking: *did it find the right wire?*
 *
 * Everything on the board comes from `GET /api/v1/sim/state`, never from what
 * this component happens to remember. That is a correctness property, not a
 * refactor: the panel unmounts whenever the operator looks at the incident feed,
 * and a repair button that lives in component state disappears with it — leaving
 * "repair everything" as the only reachable way out, which closes every ticket
 * on the board at once.
 *
 * Each injected fault shows three things side by side:
 *   what was really broken (only the simulator knows this),
 *   what the system concluded (it has only the telemetry),
 *   and the distance between the two.
 */
import { useCallback, useEffect, useState } from "react";
import type { SimFault, SimState } from "../api";
import { api, fmt } from "../api";

type Result = { at: number; label: string; body: any };

/** Verdict styling. `in_corridor` is deliberately not red: a corridor that
 *  contains the answer is a correct, honest result — it is what the system
 *  promises when half the network has no surveyed pole ordering. */
const VERDICT: Record<string, { label: string; cls: string }> = {
  exact: { label: "exact span", cls: "border-good/50 bg-good/10 text-good" },
  in_corridor: { label: "inside corridor", cls: "border-good/40 bg-good/10 text-good" },
  correctly_quiet: { label: "correctly ignored", cls: "border-good/40 bg-good/10 text-good" },
  off_target: { label: "off target", cls: "border-critical/50 bg-critical/15 text-critical" },
  false_positive: {
    label: "false positive",
    cls: "border-critical/50 bg-critical/15 text-critical",
  },
  pending: { label: "waiting", cls: "border-edge bg-ink-800 text-dim" },
};

/** The lifecycle, as the operator's own status names. */
const STAGES = ["watching", "detected", "acknowledged", "crew_assigned", "resolved", "closed"];
const STAGE_LABEL: Record<string, string> = {
  watching: "dark",
  detected: "ticketed",
  acknowledged: "ack",
  crew_assigned: "crew",
  resolved: "fixed?",
  verified: "verified",
  closed: "closed",
  no_ticket: "no ticket",
};

function Btn({
  children,
  onClick,
  busy,
  tone = "normal",
  title,
}: {
  children: React.ReactNode;
  onClick: () => void;
  busy: boolean;
  tone?: "normal" | "danger" | "quiet";
  title?: string;
}) {
  const cls =
    tone === "danger"
      ? "border-critical/40 bg-critical/10 text-critical hover:bg-critical/20"
      : tone === "quiet"
        ? "border-edge bg-ink-700 text-dim hover:text-text"
        : "border-low/40 bg-low/10 text-low hover:bg-low/20";
  return (
    <button
      onClick={onClick}
      disabled={busy}
      title={title}
      className={`rounded border px-2 py-1.5 text-left text-[12px] disabled:opacity-40 ${cls}`}
    >
      {children}
    </button>
  );
}

/** The detected → closed strip. Shows how far this fault's ticket has travelled
 *  without making the reviewer read a status name and map it to a stage. */
function StageStrip({ stage }: { stage: string }) {
  const normalized = stage === "verified" ? "closed" : stage;
  const at = STAGES.indexOf(normalized);
  return (
    <div className="mt-1.5 flex items-center gap-1">
      {STAGES.map((s, n) => (
        <div key={s} className="flex flex-1 items-center gap-1">
          <div
            className={`h-1 flex-1 rounded-full ${
              at < 0 ? "bg-ink-600" : n < at ? "bg-good/50" : n === at ? "bg-low" : "bg-ink-600"
            }`}
            title={STAGE_LABEL[s] ?? s}
          />
        </div>
      ))}
      <span className="ml-1 w-16 shrink-0 text-right text-[10px] text-dim">
        {STAGE_LABEL[stage] ?? stage}
      </span>
    </div>
  );
}

function FaultCard({
  fault,
  busy,
  onRepair,
  onOpenIncident,
}: {
  fault: SimFault;
  busy: boolean;
  onRepair: (id: string) => void;
  onOpenIncident: (id: string) => void;
}) {
  const v = VERDICT[fault.outcome.verdict] ?? VERDICT.pending;
  const inc = fault.incident;
  return (
    <div className="rounded border border-edge bg-ink-900 p-2.5">
      <div className="flex items-baseline justify-between gap-2">
        <span className="font-mono text-[11px] text-text">{fault.fault_id}</span>
        <span className={`rounded border px-1.5 py-px text-[10px] ${v.cls}`}>{v.label}</span>
      </div>

      {/* Ground truth — the half of the comparison detection never sees. */}
      <div className="mt-1.5 text-[11.5px] leading-snug text-text/90">
        <span className="text-dim">Broke: </span>
        <span className="font-mono">{fault.label}</span>
        <span className="text-dim">
          {" "}
          · {fault.dark_poles} poles truly dark · {fault.gasps.sent} gasps sent,{" "}
          {fault.gasps.lost} lost
        </span>
      </div>

      {/* What the system concluded, from telemetry alone. */}
      {inc ? (
        <div className="mt-1 text-[11.5px] leading-snug">
          <span className="text-dim">System said: </span>
          <button
            onClick={() => onOpenIncident(inc.id)}
            className="font-mono text-low underline decoration-dotted underline-offset-2 hover:text-text"
            title="Open this ticket in the incident panel"
          >
            {inc.id}
          </button>
          <span className="font-mono text-text/90">
            {" "}
            {inc.kind === "span"
              ? `${inc.span_from ?? "DT"} → ${inc.span_to}`
              : (inc.dt_id ?? inc.kind)}
          </span>
          <span className="text-dim">
            {" "}
            · {Math.round(inc.confidence * 100)}% · {inc.affected_pole_count} poles
            {inc.detect_latency_s !== null && ` · found in ${fmt.dur(inc.detect_latency_s)}`}
          </span>
        </div>
      ) : (
        <div className="mt-1 text-[11.5px] text-dim">
          <span>System said: </span>
          {fault.suppressed ? "suppressed, no ticket" : "no ticket"}
        </div>
      )}

      <div className="mt-1 text-[11px] leading-snug text-dim">{fault.outcome.explanation}</div>
      {fault.outcome.error_m !== undefined && fault.outcome.error_m > 0 && (
        <div className="mt-0.5 font-mono text-[10px] text-dim">
          {fault.outcome.error_m} m from the real break
          {fault.outcome.walk_m !== fault.outcome.error_m &&
            ` · ${fault.outcome.walk_m} m worst-case walk`}
        </div>
      )}

      <StageStrip stage={fault.stage} />
      <div className="mt-0.5 text-[10px] text-dim">{fault.stage_detail}</div>

      {fault.repair_with && (
        <button
          onClick={() => onRepair(fault.fault_id)}
          disabled={busy}
          className="mt-2 w-full rounded border border-good/40 bg-good/10 px-2 py-1 text-[11.5px] text-good hover:bg-good/20 disabled:opacity-40"
        >
          Repair this fault
        </button>
      )}
    </div>
  );
}

export default function SimulatorPanel({
  onChange,
  onOpenIncident,
  results,
  setResults,
}: {
  onChange: () => void;
  onOpenIncident: (id: string) => void;
  results: Result[];
  setResults: (fn: (r: Result[]) => Result[]) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [state, setState] = useState<SimState | null>(null);
  const [showLog, setShowLog] = useState(false);

  const poll = useCallback(async () => {
    try {
      setState(await api.sim.state());
    } catch {
      /* transient; the next tick retries */
    }
  }, []);

  useEffect(() => {
    poll();
    const t = setInterval(poll, 3000);
    return () => clearInterval(t);
  }, [poll]);

  const run = async (label: string, fn: () => Promise<any>) => {
    setBusy(true);
    try {
      const body = await fn();
      setResults((r) => [{ at: Date.now(), label, body }, ...r].slice(0, 8));
    } catch (e) {
      setResults((r) => [{ at: Date.now(), label, body: { error: String(e) } }, ...r].slice(0, 8));
    } finally {
      setBusy(false);
      await poll();
      onChange();
    }
  };

  const active = state?.active_faults ?? [];
  const repaired = state?.repaired_faults ?? [];

  return (
    <div className="flex h-full flex-col overflow-y-auto bg-ink-800">
      <div className="border-b border-edge px-3 py-2">
        <h2 className="text-[13px] font-semibold text-text">Fault simulator</h2>
        <p className="mt-0.5 text-[11px] leading-snug text-dim">
          Injects real telemetry — including the 30% of dying gasps that never arrive and the
          firmware 1.2 devices that just go quiet. The detection side has no idea what you
          pressed; the board below is the only place the two are ever compared.
        </p>
        {state && (
          <div className="mt-1.5 flex flex-wrap gap-x-3 gap-y-0.5 font-mono text-[10px] text-dim">
            <span>{state.poles_dark} poles dark</span>
            <span>{state.devices_offline} modems offline</span>
            <span>{state.open_incidents} open tickets</span>
            {state.debouncing > 0 && (
              <span className="text-medium">{state.debouncing} debouncing</span>
            )}
          </div>
        )}
      </div>

      {/* ---- the board -------------------------------------------------- */}
      <div className="border-b border-edge px-3 py-3">
        <div className="mb-2 flex items-baseline justify-between">
          <h3 className="text-[10px] font-semibold uppercase tracking-wider text-dim">
            Injected faults · truth vs. verdict
          </h3>
          <Btn
            busy={busy}
            tone="quiet"
            onClick={() => run("skip ahead 2 min", () => api.sim.fastForward(120))}
            title="Delivers telemetry that is still in flight and elapses the debounce and restoration holds. It moves clocks, never evidence."
          >
            skip the wait
          </Btn>
        </div>

        {active.length === 0 && repaired.length === 0 && (
          <div className="rounded border border-dashed border-edge px-2.5 py-3 text-[11.5px] leading-snug text-dim">
            Nothing injected yet. Break something below, then press <b>skip the wait</b> — the
            ticket, its confidence, and how far it lands from the real break all appear here.
          </div>
        )}

        <div className="space-y-2">
          {active.map((f) => (
            <FaultCard
              key={f.fault_id}
              fault={f}
              busy={busy}
              onRepair={(id) => run(`repair ${id}`, () => api.sim.repair(id))}
              onOpenIncident={onOpenIncident}
            />
          ))}
        </div>

        {repaired.length > 0 && (
          <>
            <div className="mb-1.5 mt-3 text-[10px] font-semibold uppercase tracking-wider text-dim">
              Repaired ({repaired.length})
            </div>
            <div className="space-y-2 opacity-75">
              {repaired.slice(0, 5).map((f) => (
                <FaultCard
                  key={f.fault_id}
                  fault={f}
                  busy={busy}
                  onRepair={() => {}}
                  onOpenIncident={onOpenIncident}
                />
              ))}
            </div>
          </>
        )}
      </div>

      {/* ---- injections --------------------------------------------------- */}
      <div className="grid gap-1.5 px-3 py-3">
        <div className="text-[10px] font-semibold uppercase tracking-wider text-dim">Faults</div>
        <Btn
          busy={busy}
          onClick={() => run("span fault (surveyed line)", () => api.sim.span({ topology: "surveyed" }))}
          title="Break a span on a transformer whose pole ordering is in the asset export."
        >
          Snap an LT span · surveyed line
        </Btn>
        <Btn
          busy={busy}
          onClick={() => run("span fault (inferred line)", () => api.sim.span({ topology: "inferred" }))}
          title="Break a span on one of the 60% of transformers with no recorded pole ordering."
        >
          Snap an LT span · <b>inferred</b> line
        </Btn>
        <Btn busy={busy} onClick={() => run("transformer fault", () => api.sim.dt())}>
          Fail a transformer / HT fuse
        </Btn>
        <Btn busy={busy} onClick={() => run("feeder fault", () => api.sim.feeder())}>
          Trip an 11 kV feeder
        </Btn>
        <Btn busy={busy} onClick={() => run("storm: 3 faults", () => api.sim.storm(3))}>
          Storm · 3 simultaneous faults
        </Btn>
        <Btn
          busy={busy}
          onClick={() => run("2 faults, one transformer", () => api.sim.storm(2, true))}
          title="The hard grouping case: two breaks on the same line at the same moment."
        >
          Storm · 2 faults on one transformer
        </Btn>
      </div>

      <div className="grid gap-1.5 border-t border-edge px-3 py-3">
        <div className="text-[10px] font-semibold uppercase tracking-wider text-dim">
          Noise · none of these should raise a ticket
        </div>
        <Btn busy={busy} tone="quiet" onClick={() => run("dead modem", () => api.sim.deadDevice())}>
          Kill a modem, leave the line live
        </Btn>
        <Btn busy={busy} tone="quiet" onClick={() => run("lamp circuit fault", () => api.sim.lampFault())}>
          Fail one pole's own lamp circuit
        </Btn>
        <Btn
          busy={busy}
          tone="quiet"
          onClick={() => run("scheduled outage (published)", () => api.sim.scheduled(true))}
        >
          Run a published load-shedding window
        </Btn>
        <Btn
          busy={busy}
          tone="quiet"
          onClick={() => run("unpublished shutdown", () => api.sim.scheduled(false))}
          title="A shutdown that the feed never announced. This one SHOULD be ticketed."
        >
          Unpublished shutdown <span className="text-medium">(should ticket)</span>
        </Btn>
      </div>

      <div className="grid gap-1.5 border-t border-edge px-3 py-3">
        <div className="text-[10px] font-semibold uppercase tracking-wider text-dim">
          Start over
        </div>
        <Btn
          busy={busy}
          tone="danger"
          onClick={() => run("repair everything", () => api.sim.reset())}
          title="Repairs every fault at once and closes every ticket on the board. Use the per-fault repair button above to close one."
        >
          Repair everything and revive all devices
        </Btn>
        <p className="text-[10.5px] leading-snug text-dim">
          This clears <b>every</b> open ticket. To close one outage on its own, use the repair
          button on its card above.
        </p>
      </div>

      {/* ---- raw responses, folded away ------------------------------------ */}
      {results.length > 0 && (
        <div className="border-t border-edge px-3 py-3">
          <button
            onClick={() => setShowLog((s) => !s)}
            className="mb-1.5 text-[10px] font-semibold uppercase tracking-wider text-dim hover:text-text"
          >
            {showLog ? "▾" : "▸"} Raw API responses ({results.length})
          </button>
          {showLog && (
            <div className="space-y-2">
              {results.map((r) => (
                <div key={r.at} className="rounded border border-edge bg-ink-900 p-2">
                  <div className="mb-1 flex items-baseline justify-between">
                    <span className="text-[11px] font-semibold text-text">{r.label}</span>
                    <span className="font-mono text-[10px] text-dim">
                      {new Date(r.at).toLocaleTimeString()}
                    </span>
                  </div>
                  {r.body?.expect && (
                    <div className="mb-1 text-[11px] leading-snug text-medium">{r.body.expect}</div>
                  )}
                  <pre className="overflow-x-auto whitespace-pre-wrap break-all font-mono text-[10px] leading-tight text-dim">
                    {JSON.stringify(
                      Object.fromEntries(
                        Object.entries(r.body ?? {}).filter(
                          ([k]) => !["expect", "repair_with", "restore_with"].includes(k),
                        ),
                      ),
                      null,
                      1,
                    )}
                  </pre>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
