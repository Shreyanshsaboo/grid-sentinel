/** Everything we decided NOT to show as an outage.
 *
 * This tab exists because "we suppressed it" and "we never noticed" look
 * identical from the incident feed, and the second one destroys trust. If an
 * operator ever asks "why didn't you tell me about that outage", the answer is
 * a row in here with a sentence explaining the decision.
 */
import type { DeviceAlert, Suppression } from "../api";
import { fmt } from "../api";

export default function NoisePanel({
  alerts,
  suppressions,
}: {
  alerts: DeviceAlert[];
  suppressions: Suppression[];
}) {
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
          Faulty devices ({alerts.length})
        </h3>
        {alerts.length === 0 && <div className="text-[12px] text-dim">None right now.</div>}
        <ul className="space-y-1.5">
          {alerts.map((a) => (
            <li key={a.pole_id} className="rounded border border-edge bg-ink-800 px-2.5 py-2">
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
          ))}
        </ul>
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
