/** The incident feed.
 *
 * Ordering is the product decision here. Not newest-first: at 2 a.m. during a
 * storm the newest ticket is rarely the one that matters most. Order is
 *   1. restoration disputed  (a crew says fixed, the poles say otherwise)
 *   2. severity              (households without power)
 *   3. age                   (oldest unattended first)
 * so the thing an operator should touch next is always at the top.
 *
 * Each row carries only what decides "do I open this?": what broke, how many
 * households, how sure we are, and how long it has been sitting. Everything
 * else is one click away.
 */
import type { Incident } from "../api";
import { fmt } from "../api";

const SEVERITY_ORDER = { critical: 0, high: 1, medium: 2, low: 3 } as const;
const SEVERITY_BAR: Record<string, string> = {
  critical: "bg-critical",
  high: "bg-high",
  medium: "bg-medium",
  low: "bg-low",
};
const BAND: Record<string, { label: string; cls: string }> = {
  high: { label: "high confidence", cls: "text-good border-good/40 bg-good/10" },
  medium: { label: "medium confidence", cls: "text-medium border-medium/40 bg-medium/10" },
  low: { label: "low confidence", cls: "text-high border-high/40 bg-high/10" },
};
const STATUS_LABEL: Record<string, string> = {
  detected: "NEW",
  acknowledged: "ACK",
  crew_assigned: "CREW OUT",
  resolved: "AWAITING VERIFY",
  verified: "VERIFIED",
  closed: "CLOSED",
  cancelled: "CANCELLED",
};

export function sortIncidents(items: Incident[]): Incident[] {
  return [...items].sort((a, b) => {
    if (a.restoration_disputed !== b.restoration_disputed) return a.restoration_disputed ? -1 : 1;
    const s = SEVERITY_ORDER[a.severity] - SEVERITY_ORDER[b.severity];
    if (s !== 0) return s;
    return (b.age_s ?? 0) - (a.age_s ?? 0);
  });
}

function kindLabel(i: Incident): string {
  if (i.kind === "feeder") return `11 kV feeder ${i.feeder_id}`;
  if (i.kind === "dt") return `Transformer ${i.dt_id}`;
  return `LT span → ${i.span_to}`;
}

export default function IncidentList({
  incidents,
  selectedId,
  onSelect,
}: {
  incidents: Incident[];
  selectedId: string | null;
  onSelect: (id: string) => void;
}) {
  if (incidents.length === 0) {
    return (
      <div className="px-4 py-10 text-center text-sm text-dim">
        <div className="mb-1 text-2xl">✓</div>
        No open incidents.
        <div className="mt-1 text-xs">The subdivision is fully energized.</div>
      </div>
    );
  }
  return (
    <ul className="divide-y divide-edge/60">
      {incidents.map((i) => {
        const active = i.id === selectedId;
        const band = BAND[i.confidence_band];
        return (
          <li key={i.id}>
            <button
              onClick={() => onSelect(i.id)}
              aria-current={active}
              className={`relative w-full px-3 py-2.5 text-left transition-colors ${
                active ? "bg-ink-600" : "hover:bg-ink-700"
              }`}
            >
              <span
                className={`absolute left-0 top-0 h-full w-[3px] ${SEVERITY_BAR[i.severity]}`}
                aria-hidden
              />
              <div className="flex items-baseline justify-between gap-2">
                <span className="truncate text-[13px] font-semibold text-text">{kindLabel(i)}</span>
                <span className="shrink-0 font-mono text-[10px] text-dim">{fmt.ago(i.detected_at)}</span>
              </div>

              <div className="mt-1 flex flex-wrap items-center gap-x-2.5 gap-y-1 text-[11px] text-dim">
                <span className="font-semibold text-text">
                  {i.households_affected.toLocaleString()} households
                </span>
                <span>{i.affected_pole_count} poles</span>
                {i.pincode && <span className="font-mono">PIN {i.pincode}</span>}
              </div>

              <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                <span
                  className={`rounded border px-1.5 py-px text-[10px] font-medium ${
                    i.status === "detected"
                      ? "border-critical/50 bg-critical/15 text-critical"
                      : i.status === "resolved"
                        ? "border-medium/50 bg-medium/15 text-medium"
                        : "border-edge bg-ink-800 text-dim"
                  }`}
                >
                  {STATUS_LABEL[i.status] ?? i.status}
                </span>
                <span className={`rounded border px-1.5 py-px text-[10px] ${band.cls}`}>
                  {Math.round(i.confidence * 100)}% · {band.label}
                </span>
                {i.topology_source !== "surveyed" && (
                  <span className="rounded border border-medium/40 bg-medium/10 px-1.5 py-px text-[10px] text-medium">
                    inferred line
                  </span>
                )}
                {i.corridor_length_m > 45 && (
                  <span className="rounded border border-edge bg-ink-800 px-1.5 py-px text-[10px] text-dim">
                    search {Math.round(i.corridor_length_m)} m
                  </span>
                )}
                {i.restoration_disputed && (
                  <span className="rounded border border-critical bg-critical/20 px-1.5 py-px text-[10px] font-semibold text-critical">
                    telemetry disagrees
                  </span>
                )}
              </div>
            </button>
          </li>
        );
      })}
    </ul>
  );
}
