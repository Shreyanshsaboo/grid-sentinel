/** Everything we decided NOT to show as an outage.
 *
 * This tab exists because "we suppressed it" and "we never noticed" look
 * identical from the incident feed, and the second one destroys trust. If an
 * operator ever asks "why didn't you tell me about that outage", the answer is
 * a row in here with a sentence explaining the decision.
 *
 * Two very different things live under "not an outage", and they are separated
 * because they deserve different reactions:
 *
 *   A pole contradicting itself (dark, with lit poles below it) is one
 *   device's lamp circuit. It is a work order, and there are usually a handful.
 *
 *   A modem that has stopped talking is a blind spot. Never an outage, but
 *   there are a few hundred across a subdivision at any moment, and what the
 *   operator needs is the number, not the list. So the number is the headline
 *   and the list is truncated underneath it.
 */
import type { DeviceAlert, Suppression } from "../api";
import { fmt } from "../api";

function AlertRow({ a }: { a: DeviceAlert }) {
  return (
    <li className="rounded border border-edge bg-ink-800 px-2.5 py-2">
      <div className="flex items-baseline justify-between">
        <span className="font-mono text-[12px] text-text">{a.pole_id}</span>
        <span className="text-[10px] text-dim">{fmt.ago(a.last_seen)}</span>
      </div>
      <div className="mt-0.5 text-[11.5px] leading-snug text-text/80">
        {String(a.detail?.reason ?? a.kind)}
      </div>
      {a.detail?.battery_mv !== undefined && a.detail?.battery_mv !== null && (
        <div className="mt-1 font-mono text-[10px] text-dim">
          battery {String(a.detail.battery_mv)} mV · rssi {String(a.detail.rssi)} dBm
        </div>
      )}
    </li>
  );
}

export default function NoisePanel({
  alerts,
  counts,
  suppressions,
}: {
  alerts: DeviceAlert[];
  counts: Record<string, number>;
  suppressions: Suppression[];
}) {
  const contradictions = alerts.filter((a) => a.kind === "impossible_dark");
  const silent = alerts.filter((a) => a.kind === "silent_device");
  const silentTotal = counts.silent_device ?? silent.length;
  const contradictionTotal = counts.impossible_dark ?? contradictions.length;

  return (
    <div className="h-full overflow-y-auto">
      <div className="border-b border-edge px-3 py-2.5">
        <h2 className="text-[13px] font-semibold text-text">Suppressed and filtered</h2>
        <p className="mt-0.5 text-[11px] leading-snug text-dim">
          Dark poles that are not outages. Nothing here raised a ticket, and each row says why.
        </p>
      </div>

      <section className="px-3 py-3">
        <h3 className="mb-2 text-[11px] font-semibold uppercase tracking-wider text-dim">
          Contradictory reports ({contradictionTotal})
        </h3>
        {contradictions.length === 0 && (
          <div className="text-[12px] text-dim">
            None right now. A pole reporting dark while the poles below it report light appears
            here instead of waking a crew.
          </div>
        )}
        <ul className="space-y-1.5">
          {contradictions.map((a) => (
            <AlertRow key={a.pole_id} a={a} />
          ))}
        </ul>
      </section>

      <section className="border-t border-edge px-3 py-3">
        <h3 className="mb-1 text-[11px] font-semibold uppercase tracking-wider text-dim">
          Blind spots ({silentTotal})
        </h3>
        <p className="mb-2 text-[11px] leading-snug text-dim">
          Modems that have stopped reporting while their line looks fine. Never an outage,
          because silence is not evidence of darkness, but a fault under one of these poles is localized
          with less evidence and a wider search corridor.
        </p>
        <ul className="space-y-1.5">
          {silent.slice(0, 12).map((a) => (
            <AlertRow key={a.pole_id} a={a} />
          ))}
        </ul>
        {silentTotal > silent.slice(0, 12).length && (
          <div className="mt-1.5 text-[11px] text-dim">
            …and {silentTotal - Math.min(12, silent.length)} more. This is a maintenance backlog,
            not a control-room queue.
          </div>
        )}
      </section>

      <section className="border-t border-edge px-3 py-3">
        <h3 className="mb-2 text-[11px] font-semibold uppercase tracking-wider text-dim">
          Suppressed outages ({suppressions.length})
        </h3>
        {suppressions.length === 0 && (
          <div className="text-[12px] text-dim">
            Nothing suppressed. Run a published load-shedding window in the simulator to see this
            path.
          </div>
        )}
        <ul className="space-y-1.5">
          {suppressions.map((s, n) => (
            <li key={n} className="rounded border border-edge bg-ink-800 px-2.5 py-2">
              <div className="flex items-baseline justify-between">
                <span className="font-mono text-[12px] text-text">{s.target_id}</span>
                <span className="text-[10px] text-dim">{fmt.ago(s.at)}</span>
              </div>
              <div className="mt-0.5 text-[11.5px] leading-snug text-text/80">
                {String(s.detail?.explanation ?? s.reason)}
              </div>
              {Boolean(s.detail?.reason_text) && (
                <div className="mt-1 text-[10px] text-dim">
                  Published reason: {String(s.detail?.reason_text)}
                </div>
              )}
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}
