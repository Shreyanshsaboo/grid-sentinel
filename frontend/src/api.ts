/** Thin API client plus the live-update strategy.
 *
 * WebSocket messages are hints, never state: every push says "something
 * changed", and the client re-reads REST. That means the console behaves
 * identically when a host's proxy refuses the upgrade — it just polls instead.
 */

export type Incident = {
  id: string;
  kind: "span" | "dt" | "feeder";
  status: string;
  severity: "critical" | "high" | "medium" | "low";
  feeder_id: string;
  dt_id: string | null;
  span_from: string | null;
  span_to: string | null;
  nav: [number, number];
  pincode: string | null;
  pincode_inferred: boolean;
  ward: string | null;
  confidence: number;
  confidence_band: "high" | "medium" | "low";
  topology_source: string;
  corridor_length_m: number;
  affected_pole_count: number;
  monitored_dark_count: number;
  households_affected: number;
  detected_at: string;
  first_symptom_at: string;
  detect_latency_s: number | null;
  restored_fraction: number;
  restoration_disputed: boolean;
  crew_id: string | null;
  acknowledged_at: string | null;
  resolved_at: string | null;
  verified_at: string | null;
  closed_at: string | null;
  scheduled_outage_id: string | null;
  age_s: number | null;
};

export type Factor = { name: string; weight: number; detail: string };
export type CandidateSpan = {
  from_pole: string | null;
  to_pole: string;
  from: [number, number];
  to: [number, number];
  length_m: number;
  edge_confidence: number;
  source: string;
  posterior: number;
};
export type TimelineEntry = {
  at: string;
  kind: string;
  actor: string;
  message: string;
  payload: unknown;
};
export type IncidentDetail = Incident & {
  confidence_factors: Factor[];
  candidate_spans: CandidateSpan[];
  search_corridor: [number, number][];
  affected_poles: string[];
  affected_pole_points: [number, number][];
  ai_brief: Brief | null;
  notes: string | null;
  verify_latency_s: number | null;
  allowed_transitions: string[];
  timeline: TimelineEntry[];
};

export type Brief = {
  headline: string;
  dispatch_line: string;
  what_to_check: string[];
  equipment: string[];
  uncertainty: string;
  kannada: string;
  source: "model" | "template";
  model?: string | null;
  reason?: string;
  usage?: { input_tokens: number; output_tokens: number; est_cost_usd: number; latency_ms: number };
};

export type Transformer = {
  dt_id: string;
  feeder_id: string;
  lat: number;
  lon: number;
  capacity_kva: number;
  households_served: number;
  pole_count: number;
  dark_poles: number;
  topology_source: string;
  topology_confidence: number;
  ward: string;
  pincode: string;
};

export type DeviceAlert = {
  pole_id: string;
  device_id: string | null;
  kind: string;
  first_seen: string;
  last_seen: string;
  detail: Record<string, unknown>;
  lat: number | null;
  lon: number | null;
};

/** One injected fault, graded against the ticket the system raised for it.
 *  The simulator is the only thing that knows the real wiring; this is the
 *  only place the two are ever compared. */
export type SimFault = {
  fault_id: string;
  kind: "span" | "dt" | "feeder" | "lamp" | "scheduled";
  label: string;
  target: string;
  dt_id: string | null;
  upstream_pole: string | null;
  downstream_pole: string | null;
  scheduled_outage_id: string | null;
  age_s: number;
  repaired_at: number | null;
  repaired_s_ago: number | null;
  dark_poles: number;
  gasps: { sent: number; lost: number };
  expected: string;
  stage: string;
  stage_detail: string;
  repair_with: string | null;
  suppressed: { reason: string; explanation: string } | null;
  outcome: { verdict: string; explanation: string; error_m?: number; walk_m?: number };
  incident: {
    id: string;
    status: string;
    kind: string;
    span_from: string | null;
    span_to: string | null;
    dt_id: string | null;
    confidence: number;
    confidence_band: string;
    topology_source: string;
    corridor_length_m: number;
    affected_pole_count: number;
    monitored_dark_count: number;
    households_affected: number;
    detect_latency_s: number | null;
    restored_fraction: number;
    restoration_disputed: boolean;
    pole_overlap: number;
  } | null;
};

export type SimState = {
  devices: number;
  devices_online: number;
  devices_offline: number;
  poles_dark: number;
  queued_messages: number;
  active_faults: SimFault[];
  repaired_faults: SimFault[];
  debouncing: number;
  open_incidents: number;
  debounce_s: number;
  restore_hold_s: number;
  gasps_sent: number;
  gasps_lost: number;
};

export type Suppression = {
  at: string;
  reason: string;
  scope: string;
  target_id: string;
  pole_count: number;
  detail: Record<string, unknown> | null;
};

export type Health = {
  status: string;
  uptime_s: number;
  network: Record<string, number>;
  pole_states: Record<string, number>;
  detection: Record<string, number>;
  ingest: Record<string, number>;
  incidents: Record<string, number | null>;
  websocket_clients: number;
  simulator: { active_faults: { fault_id: string; kind: string; label: string; dark_poles: number }[] } | null;
  ai: { enabled: boolean; model: string; calls: number; fallbacks: number; grounding_rejects: number };
};

async function json<T>(res: Response): Promise<T> {
  if (!res.ok) {
    const body = await res.text();
    let detail = body;
    try {
      detail = JSON.parse(body).detail ?? body;
    } catch {
      /* plain text */
    }
    throw new Error(detail || `${res.status} ${res.statusText}`);
  }
  return res.json() as Promise<T>;
}

const get = <T,>(p: string) => fetch(p).then((r) => json<T>(r));
const post = <T,>(p: string, body?: unknown) =>
  fetch(p, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  }).then((r) => json<T>(r));

export const api = {
  incidents: (status = "") =>
    get<{ incidents: Incident[]; counts: Record<string, number>; debouncing: number }>(
      `/api/v1/incidents${status ? `?status=${status}` : ""}`,
    ),
  incident: (id: string) => get<IncidentDetail>(`/api/v1/incidents/${id}`),
  transition: (id: string, to: string, crew_id?: string, note?: string) =>
    post<{ message: string }>(`/api/v1/incidents/${id}/transition`, { to, crew_id, note }),
  close: (id: string) => post(`/api/v1/incidents/${id}/close`),
  brief: (id: string, refresh = false) =>
    post<Brief>(`/api/v1/incidents/${id}/brief${refresh ? "?refresh=true" : ""}`),
  ask: (id: string, question: string) =>
    post<{ answer: string; grounded: boolean; source: string }>(
      `/api/v1/incidents/${id}/ask`,
      { question },
    ),
  transformers: () => get<{ transformers: Transformer[] }>("/api/v1/network/transformers"),
  dtDetail: (id: string) =>
    get<{
      dt_id: string;
      topology_source: string;
      poles: { pole_id: string; lat: number; lon: number; status: string; has_device: boolean }[];
      spans: { from: [number, number]; to: [number, number]; source: string }[];
    }>(`/api/v1/network/dt/${id}`),
  deviceAlerts: () =>
    get<{ alerts: DeviceAlert[]; counts: Record<string, number>; returned: number }>(
      "/api/v1/device-alerts",
    ),
  suppressions: () => get<{ suppressed: Suppression[] }>("/api/v1/suppressions"),
  health: () => get<Health>("/api/v1/health"),
  sim: {
    span: (body: Record<string, unknown>) => post<any>("/api/v1/sim/fault/span", body),
    dt: () => post<any>("/api/v1/sim/fault/transformer", {}),
    feeder: () => post<any>("/api/v1/sim/fault/feeder", {}),
    storm: (faults: number, same_transformer = false) =>
      post<any>("/api/v1/sim/fault/storm", { faults, same_transformer }),
    deadDevice: () => post<any>("/api/v1/sim/noise/dead-device", {}),
    lampFault: () => post<any>("/api/v1/sim/noise/lamp-fault", {}),
    scheduled: (publish: boolean) =>
      post<any>("/api/v1/sim/scheduled-outage", { scope: "dt", publish }),
    repair: (fid: string) => post<any>(`/api/v1/sim/repair/${fid}`),
    fastForward: (seconds: number) =>
      post<any>(`/api/v1/sim/fast-forward?seconds=${seconds}`),
    reset: () => post<any>("/api/v1/sim/reset"),
    state: () => get<SimState>("/api/v1/sim/state"),
  },
};

/** Subscribe to change hints. Returns a cleanup function.
 *  `onChange` fires on every push AND on a polling interval, so the caller
 *  never has to care which transport is working. */
export function subscribe(onChange: () => void, onTransport: (t: string) => void) {
  let ws: WebSocket | null = null;
  let closed = false;
  let pollMs = 4000;

  const poll = setInterval(() => onChange(), pollMs);

  try {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ws`);
    ws.onopen = () => {
      onTransport("live");
      pollMs = 15000; // socket is doing the work; keep a slow safety poll
    };
    ws.onmessage = (e) => {
      const msg = JSON.parse(e.data);
      if (msg.type !== "ping" && msg.type !== "hello") onChange();
    };
    ws.onerror = () => onTransport("polling");
    ws.onclose = () => {
      if (!closed) onTransport("polling");
    };
  } catch {
    onTransport("polling");
  }

  return () => {
    closed = true;
    clearInterval(poll);
    ws?.close();
  };
}

export const fmt = {
  ago(iso: string | null): string {
    if (!iso) return "—";
    const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
    if (s < 60) return `${Math.round(s)}s ago`;
    if (s < 3600) return `${Math.round(s / 60)}m ago`;
    return `${Math.round(s / 3600)}h ago`;
  },
  dur(s: number | null): string {
    if (s === null || s === undefined) return "—";
    return s < 60 ? `${s.toFixed(0)}s` : `${(s / 60).toFixed(1)}m`;
  },
  coord(nav: [number, number]): string {
    return `${nav[0].toFixed(6)}, ${nav[1].toFixed(6)}`;
  },
};
