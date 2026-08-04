/** Grid Sentinel — operator console.
 *
 * Three columns, fixed: the feed on the left, the map in the middle, the
 * selected incident on the right. Nothing moves position as data arrives, which
 * matters more than it sounds at 2 a.m. — an operator learns where things are
 * and should not have to re-find them because a ticket resolved itself.
 *
 * The header carries the only two numbers that belong above everything else:
 * how many outages are open, and how many households are dark.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import MapView, { TransformerLayerLegend } from "./components/MapView";
import IncidentList, { sortIncidents } from "./components/IncidentList";
import IncidentDetailPanel from "./components/IncidentDetail";
import SimulatorPanel from "./components/SimulatorPanel";
import NoisePanel from "./components/NoisePanel";
import type {
  DeviceAlert,
  Health,
  Incident,
  IncidentDetail,
  Suppression,
  Transformer,
} from "./api";
import { api, subscribe } from "./api";

type Tab = "incidents" | "noise" | "simulator";

export default function App() {
  const [incidents, setIncidents] = useState<Incident[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<IncidentDetail | null>(null);
  const [dtPoles, setDtPoles] = useState<any[]>([]);
  const [transformers, setTransformers] = useState<Transformer[]>([]);
  const [alerts, setAlerts] = useState<DeviceAlert[]>([]);
  const [suppressions, setSuppressions] = useState<Suppression[]>([]);
  const [health, setHealth] = useState<Health | null>(null);
  const [transport, setTransport] = useState("connecting");
  const [tab, setTab] = useState<Tab>("incidents");
  const [showClosed, setShowClosed] = useState(false);
  const selectedRef = useRef<string | null>(null);
  selectedRef.current = selectedId;

  const refresh = useCallback(async () => {
    try {
      const [inc, h] = await Promise.all([
        api.incidents(showClosed ? "" : "open"),
        api.health(),
      ]);
      setIncidents(inc.incidents);
      setHealth(h);
      const id = selectedRef.current;
      if (id && inc.incidents.some((i) => i.id === id)) {
        setDetail(await api.incident(id));
      } else if (id && !inc.incidents.some((i) => i.id === id)) {
        // The ticket left the current filter (usually: it closed itself).
        try {
          setDetail(await api.incident(id));
        } catch {
          setSelectedId(null);
          setDetail(null);
        }
      }
    } catch {
      /* transient; the next tick retries */
    }
  }, [showClosed]);

  const refreshNoise = useCallback(async () => {
    try {
      const [a, s] = await Promise.all([api.deviceAlerts(), api.suppressions()]);
      setAlerts(a.alerts);
      setSuppressions(s.suppressed);
    } catch {
      /* transient */
    }
  }, []);

  useEffect(() => {
    api.transformers().then((t) => setTransformers(t.transformers)).catch(() => {});
    refresh();
    refreshNoise();
    const stop = subscribe(() => {
      refresh();
      refreshNoise();
    }, setTransport);
    return stop;
  }, [refresh, refreshNoise]);

  const select = useCallback(async (id: string) => {
    setSelectedId(id);
    setTab("incidents");
    try {
      const d = await api.incident(id);
      setDetail(d);
      if (d.dt_id) {
        const dt = await api.dtDetail(d.dt_id);
        setDtPoles(dt.poles);
      } else {
        setDtPoles([]);
      }
    } catch {
      /* ignore */
    }
  }, []);

  const sorted = sortIncidents(incidents);
  const open = incidents.filter((i) => !["closed", "cancelled"].includes(i.status));
  const householdsDark = open.reduce((n, i) => n + i.households_affected, 0);
  const unacked = open.filter((i) => i.status === "detected").length;
  const disputed = open.filter((i) => i.restoration_disputed).length;

  return (
    <div className="flex h-full flex-col bg-ink-900">
      {/* ---- header -------------------------------------------------------- */}
      <header className="flex shrink-0 items-center gap-4 border-b border-edge bg-ink-800 px-4 py-2">
        <div className="flex items-baseline gap-2">
          <span className="text-[15px] font-semibold tracking-tight text-text">Grid Sentinel</span>
          <span className="text-[11px] text-dim">KSPDB · Subdivision 07</span>
        </div>

        <div className="flex items-center gap-5">
          <Stat
            value={open.length}
            label="open outages"
            tone={open.length > 0 ? (unacked > 0 ? "critical" : "warn") : "ok"}
          />
          <Stat
            value={householdsDark.toLocaleString()}
            label="households without power"
            tone={householdsDark > 0 ? "critical" : "ok"}
          />
          {disputed > 0 && <Stat value={disputed} label="restoration disputed" tone="critical" />}
        </div>

        <div className="ml-auto flex items-center gap-3 text-[11px] text-dim">
          {health && (
            <>
              <span title="Poles reporting loss of supply right now">
                {health.pole_states?.dark ?? 0} dark
              </span>
              <span title="Devices that have not spoken in over 30 minutes">
                {health.pole_states?.silent ?? 0} silent
              </span>
              <span title="Telemetry messages per second currently arriving">
                {Number(health.ingest?.ingest_rate_msg_s ?? 0).toFixed(0)} msg/s
              </span>
              {(health.incidents?.debouncing ?? 0) > 0 && (
                <span className="text-medium" title="Dark regions inside their debounce window">
                  {health.incidents.debouncing} debouncing
                </span>
              )}
            </>
          )}
          <span
            className={`flex items-center gap-1 ${transport === "live" ? "text-good" : "text-dim"}`}
            title={
              transport === "live"
                ? "WebSocket connected"
                : "WebSocket unavailable — polling every 4s instead"
            }
          >
            <span
              className={`h-1.5 w-1.5 rounded-full ${transport === "live" ? "bg-good" : "bg-dim"}`}
            />
            {transport}
          </span>
        </div>
      </header>

      {/* ---- body ---------------------------------------------------------- */}
      <div className="flex min-h-0 flex-1">
        {/* left rail */}
        <aside className="flex w-[330px] shrink-0 flex-col border-r border-edge bg-ink-800">
          <nav className="flex shrink-0 border-b border-edge">
            {(
              [
                ["incidents", `Incidents${open.length ? ` (${open.length})` : ""}`],
                ["noise", `Filtered${alerts.length ? ` (${alerts.length})` : ""}`],
                ["simulator", "Simulator"],
              ] as [Tab, string][]
            ).map(([k, label]) => (
              <button
                key={k}
                onClick={() => setTab(k)}
                className={`flex-1 border-b-2 px-2 py-2 text-[12px] transition-colors ${
                  tab === k
                    ? "border-low text-text"
                    : "border-transparent text-dim hover:text-text"
                }`}
              >
                {label}
              </button>
            ))}
          </nav>

          <div className="min-h-0 flex-1 overflow-y-auto">
            {tab === "incidents" && (
              <>
                <IncidentList incidents={sorted} selectedId={selectedId} onSelect={select} />
                <label className="flex cursor-pointer items-center gap-2 border-t border-edge px-3 py-2 text-[11px] text-dim hover:text-text">
                  <input
                    type="checkbox"
                    checked={showClosed}
                    onChange={(e) => setShowClosed(e.target.checked)}
                    className="accent-low"
                  />
                  show closed tickets
                </label>
              </>
            )}
            {tab === "noise" && <NoisePanel alerts={alerts} suppressions={suppressions} />}
            {tab === "simulator" && (
              <SimulatorPanel
                onChange={() => {
                  refresh();
                  refreshNoise();
                }}
              />
            )}
          </div>
        </aside>

        {/* map */}
        <main className="relative min-w-0 flex-1">
          <MapView
            incidents={incidents}
            selected={detail}
            dtPoles={dtPoles}
            onSelect={select}
          />
          <TransformerLayerLegend transformers={transformers} />
        </main>

        {/* right rail */}
        <aside className="w-[420px] shrink-0 border-l border-edge bg-ink-800">
          {detail ? (
            <IncidentDetailPanel
              incident={detail}
              onAction={() => {
                refresh();
                select(detail.id);
              }}
            />
          ) : (
            <EmptyDetail health={health} />
          )}
        </aside>
      </div>
    </div>
  );
}

function Stat({
  value,
  label,
  tone,
}: {
  value: string | number;
  label: string;
  tone: "ok" | "warn" | "critical";
}) {
  const color =
    tone === "critical" ? "text-critical" : tone === "warn" ? "text-medium" : "text-good";
  return (
    <div className="leading-none">
      <span className={`text-xl font-semibold ${color}`}>{value}</span>
      <span className="ml-1.5 text-[11px] text-dim">{label}</span>
    </div>
  );
}

function EmptyDetail({ health }: { health: Health | null }) {
  return (
    <div className="flex h-full flex-col justify-between p-4">
      <div>
        <h2 className="text-[13px] font-semibold text-text">No incident selected</h2>
        <p className="mt-1 text-[12px] leading-relaxed text-dim">
          Pick an incident from the feed, or open the <b>Simulator</b> tab and break something. The
          detection side does not know what you injected — it sees only the telemetry the devices
          would really have sent.
        </p>
      </div>
      {health && (
        <div className="space-y-1.5 text-[11px] text-dim">
          <div className="text-[11px] font-semibold uppercase tracking-wider">Network</div>
          <Row k="Poles" v={`${health.network.poles} (${health.network.poles_with_device} monitored)`} />
          <Row k="Transformers" v={`${health.network.dts}`} />
          <Row
            k="Pole ordering"
            v={`${health.network.dts_surveyed} surveyed · ${health.network.dts_inferred} inferred`}
          />
          <Row k="Feeders" v={`${health.network.feeders}`} />
          <div className="pt-2 text-[11px] font-semibold uppercase tracking-wider">Engine</div>
          <Row k="Detection pass" v={`${health.detection.last_pass_ms} ms (max ${health.detection.max_pass_ms})`} />
          <Row
            k="Detect latency p95"
            v={health.incidents.detect_latency_p95_s ? `${health.incidents.detect_latency_p95_s}s` : "—"}
          />
          <Row k="Messages archived" v={`${(health.ingest.archived ?? 0).toLocaleString()}`} />
          <Row k="Filtered as duplicate" v={`${health.ingest.filter_duplicate ?? 0}`} />
          <Row k="Filtered as out-of-order" v={`${health.ingest.filter_out_of_order ?? 0}`} />
          <Row k="Crew brief" v={health.ai.enabled ? health.ai.model : "deterministic (no API key)"} />
        </div>
      )}
    </div>
  );
}

function Row({ k, v }: { k: string; v: string }) {
  return (
    <div className="flex justify-between gap-3">
      <span>{k}</span>
      <span className="text-right text-text/80">{v}</span>
    </div>
  );
}
