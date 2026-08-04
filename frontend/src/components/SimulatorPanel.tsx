/** The simulator drawer.
 *
 * This is how the system gets evaluated, so every button says what it will do
 * and what to expect, and the response is echoed verbatim — including the
 * ground truth of which span was actually broken, so a reviewer can check the
 * answer against it without reading a log.
 */
import { useState } from "react";
import { api } from "../api";

type Result = { at: number; label: string; body: any };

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

export default function SimulatorPanel({ onChange }: { onChange: () => void }) {
  const [busy, setBusy] = useState(false);
  const [results, setResults] = useState<Result[]>([]);

  const run = async (label: string, fn: () => Promise<any>) => {
    setBusy(true);
    try {
      const body = await fn();
      setResults((r) => [{ at: Date.now(), label, body }, ...r].slice(0, 6));
      onChange();
    } catch (e) {
      setResults((r) =>
        [{ at: Date.now(), label, body: { error: String(e) } }, ...r].slice(0, 6),
      );
    } finally {
      setBusy(false);
    }
  };

  const activeFaults: { fault_id: string; label: string }[] = results
    .flatMap((r) =>
      r.body?.fault_id
        ? [{ fault_id: r.body.fault_id, label: r.label }]
        : (r.body?.injected ?? []).map((i: any) => ({ fault_id: i.fault_id, label: "span" })),
    )
    .filter((f, n, arr) => arr.findIndex((x) => x.fault_id === f.fault_id) === n);

  return (
    <div className="flex h-full flex-col overflow-y-auto bg-ink-800">
      <div className="border-b border-edge px-3 py-2">
        <h2 className="text-[13px] font-semibold text-text">Fault simulator</h2>
        <p className="mt-0.5 text-[11px] leading-snug text-dim">
          Injects real telemetry — including the 30% of dying gasps that never arrive and the
          firmware 1.2 devices that just go quiet. The detection side has no idea what you pressed.
        </p>
      </div>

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
        <div className="text-[10px] font-semibold uppercase tracking-wider text-dim">Repair</div>
        {activeFaults.length === 0 && (
          <div className="text-[11px] text-dim">Inject something first.</div>
        )}
        {activeFaults.map((f) => (
          <Btn
            key={f.fault_id}
            busy={busy}
            tone="danger"
            onClick={() => run(`repair ${f.fault_id}`, () => api.sim.repair(f.fault_id))}
          >
            Repair {f.fault_id} <span className="text-dim">({f.label})</span>
          </Btn>
        ))}
        <Btn busy={busy} tone="quiet" onClick={() => run("repair everything", () => api.sim.reset())}>
          Repair everything and revive all devices
        </Btn>
        <Btn
          busy={busy}
          tone="quiet"
          onClick={() => run("fast-forward heartbeats", () => api.sim.heartbeats())}
          title="Some evidence only arrives on the 15-minute heartbeat. This pulls it forward."
        >
          Fast-forward 16 minutes of heartbeats
        </Btn>
      </div>

      {results.length > 0 && (
        <div className="border-t border-edge px-3 py-3">
          <div className="mb-1.5 text-[10px] font-semibold uppercase tracking-wider text-dim">
            What the simulator actually did
          </div>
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
        </div>
      )}
    </div>
  );
}
