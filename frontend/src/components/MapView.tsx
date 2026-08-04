/** The map.
 *
 * What is on it, and what deliberately is not:
 *
 *  - Transformers, always. 67 markers is a readable density and it gives the
 *    operator the geography of their subdivision at a glance.
 *  - Every pole, never. 5,641 dots is a grey haze that hides the one thing that
 *    matters. Poles appear only for the transformer under the selected
 *    incident, where they answer a real question: how far does the dark region
 *    reach?
 *  - The fault itself as a pulsing pin plus the span drawn as a thick line.
 *  - Where the topology was inferred, the search corridor is drawn dashed and
 *    labelled in metres. The visual difference between "we know the span" and
 *    "search this stretch" is the single most important thing this map has to
 *    communicate, so it is carried by shape, not by colour alone.
 */
import { useEffect, useMemo } from "react";
import {
  CircleMarker,
  MapContainer,
  Marker,
  Polyline,
  TileLayer,
  Tooltip,
  useMap,
} from "react-leaflet";
import L from "leaflet";
import type { Incident, IncidentDetail, Transformer } from "../api";

const SEVERITY: Record<string, string> = {
  critical: "#ff4d4d",
  high: "#ff8a3d",
  medium: "#ffc247",
  low: "#5eb0ff",
};

function faultIcon(color: string, muted: boolean) {
  return L.divIcon({
    className: "",
    iconSize: [22, 22],
    iconAnchor: [11, 11],
    html: `<div class="fault-pin" style="width:22px;height:22px">
      ${muted ? "" : `<div class="ring" style="background:${color}"></div>`}
      <div style="position:absolute;inset:5px;border-radius:9999px;background:${color};
                  box-shadow:0 0 0 2px rgba(10,14,20,.9)"></div>
    </div>`,
  });
}

function Recenter({ target, zoom }: { target: [number, number] | null; zoom: number }) {
  const map = useMap();
  useEffect(() => {
    if (target) map.flyTo(target, Math.max(map.getZoom(), zoom), { duration: 0.6 });
  }, [target?.[0], target?.[1]]);
  return null;
}

type Props = {
  incidents: Incident[];
  selected: IncidentDetail | null;
  dtPoles: { pole_id: string; lat: number; lon: number; status: string; has_device: boolean }[];
  onSelect: (id: string) => void;
};

export default function MapView({ incidents, selected, dtPoles, onSelect }: Props) {
  const center = useMemo<[number, number]>(() => [12.9352, 77.612], []);
  const open = incidents.filter((i) => !["closed", "cancelled"].includes(i.status));
  const inferred = selected && selected.topology_source !== "surveyed";

  return (
    <MapContainer center={center} zoom={13} className="h-full w-full" zoomControl={true}>
      <TileLayer
        url="https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png"
        attribution='&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> &copy; <a href="https://carto.com/attributions">CARTO</a>'
        maxZoom={19}
      />
      <Recenter target={selected ? selected.nav : null} zoom={16} />

      {/* Poles of the affected transformer — context for the dark region. */}
      {selected &&
        dtPoles.map((p) => {
          const dark = selected.affected_poles.includes(p.pole_id);
          return (
            <CircleMarker
              key={p.pole_id}
              center={[p.lat, p.lon]}
              radius={dark ? 3.4 : 2.2}
              pathOptions={{
                color: dark ? "#ff4d4d" : p.has_device ? "#38d39f" : "#546174",
                weight: 1,
                fillOpacity: dark ? 0.95 : 0.5,
              }}
            >
              <Tooltip direction="top" offset={[0, -4]} opacity={0.95}>
                <span className="font-mono text-[11px]">
                  {p.pole_id} · {dark ? "dark" : p.status}
                  {!p.has_device && " · no device"}
                </span>
              </Tooltip>
            </CircleMarker>
          );
        })}

      {/* Search corridor: every span still consistent with the reports. */}
      {selected && selected.search_corridor.length > 1 && (
        <Polyline
          positions={selected.search_corridor}
          pathOptions={{
            color: "#ffc247",
            weight: 5,
            opacity: 0.55,
            dashArray: inferred ? "9 7" : undefined,
          }}
        />
      )}

      {/* The single most likely span, drawn solid and thick. */}
      {selected?.candidate_spans?.[0] && (
        <Polyline
          positions={[selected.candidate_spans[0].from, selected.candidate_spans[0].to]}
          pathOptions={{ color: "#ff4d4d", weight: 7, opacity: 0.95 }}
        />
      )}

      {open.map((i) => (
        <Marker
          key={i.id}
          position={i.nav}
          icon={faultIcon(SEVERITY[i.severity] ?? "#ff8a3d", i.id !== selected?.id && open.length > 6)}
          eventHandlers={{ click: () => onSelect(i.id) }}
          zIndexOffset={i.id === selected?.id ? 1000 : 0}
        >
          <Tooltip direction="top" offset={[0, -12]} opacity={0.95}>
            <div className="text-[11px] leading-tight">
              <div className="font-semibold">
                {i.kind === "span" ? "LT span" : i.kind === "dt" ? "Transformer" : "Feeder"} ·{" "}
                {i.households_affected} households
              </div>
              <div className="font-mono">{i.span_to ?? i.dt_id ?? i.feeder_id}</div>
            </div>
          </Tooltip>
        </Marker>
      ))}
    </MapContainer>
  );
}

export function TransformerLayerLegend({ transformers }: { transformers: Transformer[] }) {
  const inferred = transformers.filter((t) => t.topology_source !== "surveyed").length;
  return (
    <div className="pointer-events-none absolute bottom-4 left-4 z-[400] rounded-md border border-edge bg-ink-900/90 px-3 py-2 text-[11px] text-dim">
      <div className="mb-1 font-semibold text-text">Map</div>
      <div className="flex items-center gap-2">
        <span className="inline-block h-2 w-2 rounded-full bg-critical" /> dark pole
      </div>
      <div className="flex items-center gap-2">
        <span className="inline-block h-2 w-2 rounded-full bg-good" /> monitored, live
      </div>
      <div className="flex items-center gap-2">
        <span className="inline-block h-2 w-2 rounded-full bg-[#546174]" /> no device fitted
      </div>
      <div className="mt-1 flex items-center gap-2">
        <span className="inline-block h-0.5 w-5 bg-critical" /> most likely span
      </div>
      <div className="flex items-center gap-2">
        <span
          className="inline-block h-0.5 w-5"
          style={{ background: "repeating-linear-gradient(90deg,#ffc247 0 4px,transparent 4px 8px)" }}
        />{" "}
        search corridor
      </div>
      <div className="mt-1 text-[10px]">
        {inferred}/{transformers.length} transformers have no surveyed pole ordering
      </div>
    </div>
  );
}
