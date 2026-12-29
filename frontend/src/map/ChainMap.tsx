import * as maplibregl from "maplibre-gl";
import "maplibre-gl/dist/maplibre-gl.css";
import workerUrl from "maplibre-gl/dist/maplibre-gl-worker.mjs?url";
import { useEffect, useMemo, useRef, useState } from "react";
import { clip, CONFIDENCE, COORD_SOURCE, safeHref, type CoordSource } from "../chain/types";
import { GLYPH } from "./icons";
import {
  COUNTRY,
  counts,
  countryOpacity,
  EVENT_LOOK,
  eventSpot,
  groupNear,
  FLOW,
  KIND,
  kindLabel,
  kindOf,
  kindsShown,
  LEGEND,
  legendOf,
  LEVEL,
  loadHidden,
  MODE_DASH,
  OUTLINE,
  ROLE_KIND,
  saveHidden,
  siteLevel,
  VERMILION,
  type LegendKey,
  type Level,
  type SiteKind,
} from "./style";

// The worker is served by Goulot itself (worker-src 'self'); tiles and style come from OpenFreeMap, the only
// external host of the CSP (img-src, connect-src). No eval, no inline script, no HTML built from data: every text
// from the chain or an event is set with textContent.
maplibregl.setWorkerUrl(workerUrl);
export const TILE_STYLE = "https://tiles.openfreemap.org/styles/positron";

export type MapNode = {
  node_key: string;
  node_type: string;
  name: string;
  product: string;
  country_iso2: string;
  global_share_pct: number | null;
  confidence: "high" | "medium" | "low";
  coord_source: CoordSource;
  added_by: "" | "goulot";
  lat: number;
  lon: number;
  exposed_by: string[];
};
export type MapFlow = { from: string; to: string; mode: string; via: string[]; approximate: boolean; coords: number[][]; exposed_by: string[] };
export type MapEvent = {
  id: string;
  letter: string;
  title: string;
  place: string;
  status: "ongoing" | "preparing" | "early" | "ended";
  status_label: string;
  lat: number | null;
  lon: number | null;
  nodes: string[];
  node_keys: string[];
  level: Level | "";
};
export type MapZone = {
  id: string;
  kind: "event" | "hotspot";
  event_id: string | null;
  label: string; // external text (event or source): shown as text only
  status: string;
  date: string;
  lat: number;
  lon: number;
  rings: number[][][];
  sources: { title: string; url: string; publisher: string }[];
};
export type MapData = {
  nodes: MapNode[];
  flows: MapFlow[];
  countries: { type: "FeatureCollection"; features: { type: "Feature"; properties: { iso2: string; share: number }; geometry: unknown }[] };
  bounds: [number, number, number, number] | null;
  zones: MapZone[];
  events: MapEvent[];
};
/** A site of Ma chaîne: passed only while the vault is open, never used to frame the view. `node_key` is the site of the
 * typical chain it was taken from, if any. */
export type MineSite = { id: string; name: string; role: string; city: string; country_iso2: string; lat: number; lon: number; node_key: string | null };

type Picked = { kind: "node"; key: string } | { kind: "event"; id: string } | { kind: "mine"; id: string } | { kind: "zone"; id: string } | { kind: "zones"; id: string; ids: string[] } | { kind: "sites"; id: string; ids: string[] };

const pickKey = (p: Picked) => `${p.kind}:${p.kind === "node" ? p.key : p.id}`;
const SVG = "http://www.w3.org/2000/svg";
const countryName = (() => {
  try {
    const names = new Intl.DisplayNames(["fr"], { type: "region" });
    return (iso: string) => (iso === "unknown" ? "pays inconnu" : (names.of(iso) ?? iso));
  } catch {
    return (iso: string) => iso;
  }
})();

function svgNode(tag: string, attributes: Record<string, string>): SVGElement {
  const el = document.createElementNS(SVG, tag);
  for (const [name, value] of Object.entries(attributes)) el.setAttribute(name, value);
  return el;
}

/** Legend square of an area: a producing country, an alert zone. */
function svgSquare(fill: string, stroke: string, width: number, dashed: boolean): SVGElement {
  const svg = svgNode("svg", { viewBox: "0 0 24 24", "aria-hidden": "true" });
  const el = svgNode("rect", { x: "4", y: "4", width: "16", height: "16", fill, stroke, "stroke-width": String(width) });
  if (dashed) el.setAttribute("stroke-dasharray", "3 2");
  svg.appendChild(el);
  return svg;
}

/** The disc under a site's icon. */
function disc(fill: string, stroke: string, width: number, dashed: boolean): SVGElement {
  const svg = svgNode("svg", { viewBox: "-2 -2 28 28", width: "28", height: "28", "aria-hidden": "true" });
  const circle = svgNode("circle", { cx: "12", cy: "12", r: String(13.9 - width / 2), fill, stroke, "stroke-width": String(width) });
  if (dashed) circle.setAttribute("stroke-dasharray", "3.4 2.2");
  svg.appendChild(circle);
  return svg;
}

/** An event: a small dot without a sign, half the size of a site, filled, hollow or dashed after its state. */
function eventDot(status: string): SVGElement {
  const look = EVENT_LOOK[status] ?? EVENT_LOOK.early;
  const svg = svgNode("svg", { class: "map-dot", viewBox: "0 0 14 14", "aria-hidden": "true" });
  const circle = look.filled
    ? svgNode("circle", { cx: "7", cy: "7", r: "6.2", fill: look.color, stroke: OUTLINE, "stroke-width": "1.5" })
    : svgNode("circle", { cx: "7", cy: "7", r: "5.6", fill: "#FFFFFF", stroke: look.color, "stroke-width": "2.4" });
  if (look.dashed) circle.setAttribute("stroke-dasharray", "3.2 1.9");
  svg.appendChild(circle);
  return svg;
}

/** The icon of a kind of site: on a white, dashed disc when the place is approximate, thick black outline for Ma chaîne. */
function siteDisc(kind: SiteKind, approximate: boolean, mine: boolean): SVGElement {
  const look = KIND[kind];
  const ink = approximate ? OUTLINE : look.ink;
  const svg = approximate ? disc("#FFFFFF", look.color, 2.2, true) : disc(look.color, mine ? "#000000" : OUTLINE, mine ? 3 : 1.5, false);
  for (const d of GLYPH[look.icon].fill) svg.appendChild(svgNode("path", { d, fill: ink, "fill-rule": "evenodd" }));
  for (const d of GLYPH[look.icon].line) {
    svg.appendChild(svgNode("path", { d, fill: "none", stroke: ink, "stroke-width": "1.9", "stroke-linecap": "round", "stroke-linejoin": "round" }));
  }
  return svg;
}

function siteMarker(kind: SiteKind, approximate: boolean, mine: boolean): HTMLButtonElement {
  const button = document.createElement("button");
  button.type = "button";
  button.className = mine ? "map-marker mine" : "map-marker";
  button.appendChild(siteDisc(kind, approximate, mine));
  if (mine) {
    const badge = document.createElement("span");
    badge.className = "map-badge";
    badge.textContent = "moi";
    button.appendChild(badge);
  }
  return button;
}

function eventMarker(e: MapEvent): HTMLButtonElement {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "map-marker event";
  button.appendChild(eventDot(e.status));
  return button;
}

/** Diagonal hatching of the alert zones, so that a zone is told by its texture as well as its color. */
function hatchImage(): ImageData | null {
  try {
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 12;
    const ctx = canvas.getContext("2d");
    if (!ctx) return null;
    ctx.strokeStyle = VERMILION;
    ctx.lineWidth = 2;
    ctx.beginPath();
    for (const o of [-12, 0, 12]) {
      ctx.moveTo(o, 12);
      ctx.lineTo(o + 12, 0);
    }
    ctx.stroke();
    return ctx.getImageData(0, 0, 12, 12);
  } catch {
    return null;
  }
}

// Smallest distance on the screen, in pixels, between two signs of the same sort.
const SITE_GAP = 36;
const ZONE_GAP = 64;

function siteSign(count: number): HTMLButtonElement {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "map-marker group";
  button.textContent = String(count);
  return button;
}

const ZONE_KIND: Record<MapZone["kind"], string> = { event: "Zone d'alerte", hotspot: "Point chaud mondial" };

/** One small sign for the zones of a spot, with their number: the texts are in the tooltip and in the detail. */
function zoneSign(group: MapZone[]): HTMLButtonElement {
  const button = document.createElement("button");
  button.type = "button";
  button.className = group.some((z) => z.kind === "event") ? "map-zone-sign" : "map-zone-sign hotspot";
  button.textContent = group.length > 1 ? `⚠ ${group.length}` : "⚠";
  return button;
}

function zoneRows(group: MapZone[]): string[] {
  if (group.length === 1) return [`⚠ ${group[0].label}`, ZONE_KIND[group[0].kind], `${group[0].status} · depuis le ${group[0].date}`];
  const more = group.length - 5;
  return [`${group.length} alertes ici : clique pour la liste`, ...group.slice(0, 5).map((z) => `⚠ ${clip(z.label, 70)}`), ...(more > 0 ? [`et ${more} de plus`] : [])];
}

/** Tooltip on hover or focus, detail on click: the same for every marker. */
function wire(map: maplibregl.Map, tip: maplibregl.Popup, el: HTMLButtonElement, at: [number, number], label: string, rows: string[], onClick: () => void) {
  el.setAttribute("aria-label", label);
  const open = () => tip.setLngLat(at).setDOMContent(lines(rows)).addTo(map);
  el.addEventListener("mouseenter", open);
  el.addEventListener("focus", open);
  el.addEventListener("mouseleave", () => tip.remove());
  el.addEventListener("blur", () => tip.remove());
  el.addEventListener("click", onClick);
}

const newTip = () => new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: 16, className: "map-tip", maxWidth: "320px" });

function lines(rows: string[]): HTMLElement {
  const box = document.createElement("div");
  rows.forEach((row, i) => {
    const p = document.createElement(i === 0 ? "strong" : "div");
    p.textContent = row;
    box.appendChild(p);
  });
  return box;
}

const currentEvents = (n: MapNode, events: MapEvent[]) => events.filter((e) => e.node_keys.includes(n.node_key) && e.status !== "ended");

function nodeRows(n: MapNode, events: MapEvent[]): string[] {
  const current = currentEvents(n, events);
  return [
    clip(n.name, 80),
    `${kindLabel(n)}${n.product ? ` · ${clip(n.product, 60)}` : ""}`,
    countryName(n.country_iso2),
    n.global_share_pct !== null ? `Part mondiale : ${n.global_share_pct} %` : "Part mondiale inconnue",
    `Confiance : ${CONFIDENCE[n.confidence]}`,
    `Position : ${COORD_SOURCE[n.coord_source]}${n.added_by === "goulot" ? " · route probable, ajoutée par Goulot" : ""}`,
    current.length ? `Événements : ${current.map((e) => `${e.letter} ${clip(e.title, 50)} (${e.status_label.toLowerCase()}${e.level ? `, ${LEVEL[e.level]}` : ""})`).join(" ; ")}` : "Aucun événement en cours",
  ];
}

function eventRows(e: MapEvent): string[] {
  return [`${e.letter} · ${clip(e.title, 80)}`, `${e.status_label}${e.level ? ` · ${LEVEL[e.level]}` : ""}`, e.place ? clip(e.place, 80) : "", e.nodes.length ? `Maillons : ${e.nodes.map((n) => clip(n, 40)).join(", ")}` : ""].filter(Boolean);
}

export function ChainMap(props: {
  data: MapData;
  mine?: MineSite[] | null;
  selectedEvent?: string | null;
  onEvent?: (id: string) => void;
  onShowInGraph?: (nodeKey: string) => void;
}) {
  const box = useRef<HTMLDivElement | null>(null);
  const mapRef = useRef<maplibregl.Map | null>(null);
  const [ready, setReady] = useState(false);
  const [hidden, setHidden] = useState<Set<LegendKey>>(() => loadHidden());
  const [picked, setPicked] = useState<Picked | null>(null);
  const [zoom, setZoom] = useState(0); // by half steps: the signs of the alert zones are regrouped at each
  const { data } = props;

  const flows = useMemo(
    () => ({
      type: "FeatureCollection" as const,
      features: data.flows.map((f) => ({
        type: "Feature" as const,
        geometry: { type: "LineString" as const, coordinates: f.coords },
        properties: { dash: MODE_DASH[f.mode] ?? "dotted", exposed: f.exposed_by.length > 0 },
      })),
    }),
    [data.flows],
  );
  const legendCounts = useMemo(
    () =>
      counts(data.nodes, {
        country: data.countries.features.length,
        flow: data.flows.length,
        event: data.events.filter((e) => e.lat !== null).length,
        zone: data.zones.filter((z) => z.kind === "event").length,
        hotspot: data.zones.filter((z) => z.kind === "hotspot").length,
      }),
    [data],
  );

  // The map itself, built once per data set. The default view frames the typical chain only.
  useEffect(() => {
    if (!box.current) return;
    const map = new maplibregl.Map({ container: box.current, style: TILE_STYLE, center: [20, 30], zoom: 1.2, attributionControl: { compact: true } });
    mapRef.current = map;
    map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "top-right");
    const zoomed = () => setZoom(Math.round(map.getZoom() * 2) / 2);
    map.on("zoomend", zoomed);
    map.on("load", () => {
      const max = Math.max(0, ...data.countries.features.map((f) => f.properties.share));
      map.addSource("countries", {
        type: "geojson",
        data: {
          ...data.countries,
          features: data.countries.features.map((f) => ({ ...f, properties: { ...f.properties, opacity: countryOpacity(f.properties.share, max) } })),
        } as maplibregl.GeoJSONSourceSpecification["data"],
      });
      map.addLayer({ id: "countries", type: "fill", source: "countries", paint: { "fill-color": COUNTRY, "fill-opacity": ["get", "opacity"] } });
      map.addSource("zones", {
        type: "geojson",
        data: {
          type: "FeatureCollection",
          features: data.zones.map((z) => ({ type: "Feature", properties: { id: z.id, kind: z.kind }, geometry: { type: "MultiPolygon", coordinates: z.rings.map((r) => [r]) } })),
        } as maplibregl.GeoJSONSourceSpecification["data"],
      });
      const hatch = hatchImage();
      if (hatch) map.addImage("hatch", hatch);
      map.addLayer({ id: "zones", type: "fill", source: "zones", paint: { "fill-color": VERMILION, "fill-opacity": 0.18 } });
      if (hatch) map.addLayer({ id: "zones-hatch", type: "fill", source: "zones", paint: { "fill-pattern": "hatch", "fill-opacity": 0.7 } });
      map.addLayer({ id: "zones-line", type: "line", source: "zones", paint: { "line-color": VERMILION, "line-width": 2, "line-dasharray": [3, 2] } });
      map.addSource("flows", { type: "geojson", data: flows as maplibregl.GeoJSONSourceSpecification["data"] });
      const base = { "line-color": FLOW, "line-width": 2 };
      map.addLayer({ id: "flows-sea", type: "line", source: "flows", filter: ["==", ["get", "dash"], "sea"], paint: { ...base, "line-dasharray": [4, 3] } });
      map.addLayer({ id: "flows-solid", type: "line", source: "flows", filter: ["==", ["get", "dash"], "solid"], paint: base });
      map.addLayer({
        id: "flows-dotted",
        type: "line",
        source: "flows",
        filter: ["==", ["get", "dash"], "dotted"],
        layout: { "line-cap": "round" },
        paint: { ...base, "line-dasharray": [0.1, 2.2] },
      });
      map.addLayer({ id: "flows-exposed", type: "line", source: "flows", filter: ["==", ["get", "exposed"], true], paint: { "line-color": VERMILION, "line-width": 4.5 } });
      if (data.bounds) {
        const [w, s, e, n] = data.bounds;
        if (e - w < 0.5 && n - s < 0.5) map.jumpTo({ center: [(w + e) / 2, (s + n) / 2], zoom: 4 });
        else map.fitBounds([[w, s], [e, n]], { padding: 48, maxZoom: 5, animate: false });
      }
      zoomed();
      setReady(true);
    });
    return () => {
      setReady(false);
      map.remove();
      mapRef.current = null;
    };
  }, [data, flows]);

  // Legend filter: layers and markers follow it.
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !ready) return;
    const show = (layer: string, key: LegendKey) => map.setLayoutProperty(layer, "visibility", hidden.has(key) ? "none" : "visible");
    show("countries", "country");
    ["flows-sea", "flows-solid", "flows-dotted", "flows-exposed"].forEach((l) => show(l, "flow"));
    const kinds = [...(hidden.has("zone") ? [] : ["event"]), ...(hidden.has("hotspot") ? [] : ["hotspot"])];
    for (const layer of ["zones", "zones-hatch", "zones-line"]) {
      if (map.getLayer(layer)) map.setFilter(layer, ["in", ["get", "kind"], ["literal", kinds]]);
    }
    saveHidden(hidden);
  }, [hidden, ready]);

  // Markers: buttons, reachable with the keyboard; hover or focus shows a summary, a click opens the detail.
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !ready) return;
    const markers: maplibregl.Marker[] = [];
    const tip = newTip();
    const nodes = data.nodes.filter((n) => {
      const key = legendOf(n);
      return !key || !hidden.has(key);
    });
    const events = hidden.has("event")
      ? []
      : data.events.flatMap((e) => (e.lat === null || e.lon === null ? [] : [{ e, lat: e.lat, lon: e.lon, spot: eventSpot({ ...e, lat: e.lat, lon: e.lon }, [...nodes, ...(props.mine ?? [])]) }]));
    // Picked in the list, an event told by the ring of its sites is shown on them.
    const told = events.find(({ e, spot }) => spot === "ring" && picked?.kind === "event" && picked.id === e.id)?.e;
    const chosen = picked?.kind === "event" ? data.events.find((e) => e.id === picked.id) : undefined; // for a group: its dots are not drawn
    const add = (el: HTMLButtonElement, lon: number, lat: number, label: string, rows: string[], pick: Picked, offset: [number, number] = [0, 0]) => {
      wire(map, tip, el, [lon, lat], label, rows, () => {
        setPicked(pick);
        if (pick.kind === "event") props.onEvent?.(pick.id);
      });
      if (picked && pickKey(picked) === pickKey(pick)) el.classList.add("selected");
      markers.push(new maplibregl.Marker({ element: el, offset }).setLngLat([lon, lat]).addTo(map));
    };
    // Unticking « Événement » also takes the rings away: whoever dislikes the blink can stop it.
    const levelOf = (n: MapNode | undefined): Level | "" => (n && !hidden.has("event") ? siteLevel(n, data.events, data.zones) : "");
    const addEvent = ({ e, lat, lon, spot }: (typeof events)[number]) => {
      const el = eventMarker(e);
      if (e.level && spot === "alone") el.classList.add("ringed", e.level);
      const label = `Événement ${e.letter}, ${e.status_label}${e.level ? `, ${LEVEL[e.level]}` : ""} : ${clip(e.title, 80)}`;
      add(el, lon, lat, label, eventRows(e), { kind: "event", id: e.id }, spot === "corner" ? [-12, -12] : undefined);
    };
    const alone = new Set<MapNode>(); // sites drawn with their own icon at this zoom
    // Drawn first, a lone event never covers the icon of a site; at its corner, it is above it.
    events.filter(({ spot }) => spot === "alone").forEach(addEvent);
    const exposing = (n: MapNode) => data.zones.filter((z) => n.exposed_by.includes(z.id));
    // Sites that would cover each other share one sign. Those of Ma chaîne stay out of it: a click on it moves the view,
    // which must never tell where they are.
    for (const group of groupNear(nodes, (lon, lat) => map.project([lon, lat]), SITE_GAP)) {
      const [n] = group.items;
      if (group.items.length > 1) {
        const levels = group.items.map(levelOf);
        const level = levels.includes("serious") ? "serious" : levels.includes("worrying") ? "worrying" : "";
        const { lng, lat } = map.unproject([group.x, group.y]);
        const el = siteSign(group.items.length);
        if (level) el.classList.add("ringed", level);
        else if (group.items.some((x) => exposing(x).length > 0)) el.classList.add("exposed");
        if (group.items.some((x) => chosen?.node_keys.includes(x.node_key) || (picked?.kind === "node" && picked.key === x.node_key))) el.classList.add("selected");
        const touched = level ? [`Touché par un événement ${LEVEL[level]}`] : [];
        const more = group.items.length - 6;
        const rows = [`${group.items.length} sites ici : clique pour les voir`, ...touched, ...group.items.slice(0, 6).map((x) => clip(x.name, 60)), ...(more > 0 ? [`et ${more} de plus`] : [])];
        wire(map, tip, el, [lng, lat], `${group.items.length} sites${level ? `, événement ${LEVEL[level]}` : ""} : ${group.items.map((x) => clip(x.name, 60)).join(" ; ")}`, rows, () => {
          tip.remove();
          const [w, e] = [Math.min(...group.items.map((x) => x.lon)), Math.max(...group.items.map((x) => x.lon))];
          const [so, no] = [Math.min(...group.items.map((x) => x.lat)), Math.max(...group.items.map((x) => x.lat))];
          // Zooming would not part them (one same spot, or nearly): their list instead.
          if (e - w < 0.02 && no - so < 0.02) setPicked({ kind: "sites", id: n.node_key, ids: group.items.map((x) => x.node_key) });
          else map.fitBounds([[w, so], [e, no]], { padding: 70, maxZoom: 13 });
        });
        markers.push(new maplibregl.Marker({ element: el }).setLngLat([lng, lat]).addTo(map));
        continue;
      }
      alone.add(n);
      const approximate = n.coord_source === "country" || n.coord_source === "none";
      const inZones = exposing(n);
      const rows = [...nodeRows(n, data.events), ...(inZones.length ? [`Dans une zone d'alerte : ${inZones.map((z) => z.label).join(" ; ")}`] : [])];
      const el = siteMarker(kindOf(n), approximate, false);
      const level = levelOf(n);
      if (level) el.classList.add("ringed", level);
      else if (inZones.length) el.classList.add("exposed");
      if (told?.node_keys.includes(n.node_key)) el.classList.add("selected");
      add(el, n.lon, n.lat, `${rows[0]}, ${rows[1]}${level ? `, événement ${LEVEL[level]}` : ""}${inZones.length ? ", dans une zone d'alerte" : ""}`, rows, { kind: "node", key: n.node_key });
    }
    for (const s of props.mine ?? []) {
      const level = levelOf(data.nodes.find((n) => n.node_key === s.node_key));
      const rows = [clip(s.name, 80), `Site de Ma chaîne${s.city ? ` · ${clip(s.city, 60)}` : ""}`, countryName(s.country_iso2), ...(level ? [`Touché par un événement ${LEVEL[level]}`] : [])];
      const el = siteMarker(ROLE_KIND[s.role] ?? "distributor", false, true);
      if (level) el.classList.add("ringed", level);
      add(el, s.lon, s.lat, `${rows[0]}, site de Ma chaîne${level ? `, événement ${LEVEL[level]}` : ""}`, rows, { kind: "mine", id: s.id });
    }
    // One dot at the corner of an icon; within a group of sites, the event is told by the list and by the zone sign.
    const near = (a: { lat: number; lon: number }, b: { lat: number; lon: number }) => Math.abs(a.lat - b.lat) < 0.01 && Math.abs(a.lon - b.lon) < 0.01;
    events.filter((x) => x.spot === "corner" && ([...alone].some((n) => near(n, x)) || (props.mine ?? []).some((m) => near(m, x)))).forEach(addEvent);
    return () => {
      tip.remove();
      markers.forEach((m) => m.remove());
    };
    // props.onEvent is a callback from the parent; markers do not depend on its identity.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, hidden, ready, props.mine, picked, zoom]);

  // Alert zones: one sign per spot of the screen, beside its centre, so that signs never pile up.
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !ready) return;
    const tip = newTip();
    const shown = data.zones.filter((z) => !hidden.has(z.kind === "event" ? "zone" : "hotspot"));
    const markers = groupNear(shown, (lon, lat) => map.project([lon, lat]), ZONE_GAP).map(({ x, y, items: group }) => {
      const { lng, lat } = map.unproject([x, y]);
      const at: [number, number] = [lng, lat];
      const el = zoneSign(group);
      const [first] = group;
      const label = group.length === 1 ? `${ZONE_KIND[first.kind]} : ${first.label}, ${first.status}, ${first.date}` : `${group.length} alertes : ${group.map((z) => z.label).join(" ; ")}`;
      wire(map, tip, el, at, label, zoneRows(group), () => setPicked(group.length === 1 ? { kind: "zone", id: first.id } : { kind: "zones", id: first.id, ids: group.map((z) => z.id) }));
      return new maplibregl.Marker({ element: el, offset: [22, -20] }).setLngLat(at).addTo(map);
    });
    return () => {
      tip.remove();
      markers.forEach((m) => m.remove());
    };
  }, [data.zones, hidden, ready, zoom]);

  // An event chosen in the list is shown; a site of Ma chaîne never moves the view (the tiles would tell where).
  useEffect(() => {
    const event = data.events.find((e) => e.id === props.selectedEvent);
    if (mapRef.current && ready && event && event.lat !== null && event.lon !== null) {
      mapRef.current.flyTo({ center: [event.lon, event.lat], zoom: Math.max(mapRef.current.getZoom(), 4) });
      setPicked({ kind: "event", id: event.id });
    }
  }, [props.selectedEvent, data.events, ready]);

  const toggle = (key: LegendKey) =>
    setHidden((current) => {
      const next = new Set(current);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });

  const detail = picked ? (
    <Detail
      picked={picked}
      data={data}
      mine={props.mine ?? []}
      onClose={() => setPicked(null)}
      onZone={(id) => setPicked({ kind: "zone", id })}
      onNode={(key) => setPicked({ kind: "node", key })}
      onEvent={(id) => {
        setPicked({ kind: "event", id });
        props.onEvent?.(id);
      }}
      onShowInGraph={props.onShowInGraph}
    />
  ) : null;

  return (
    <div className="chain-map">
      <fieldset className="map-legend">
        <legend>Légende : décocher pour masquer</legend>
        {LEGEND.map((l) => (
          <label key={l.key} className={legendCounts[l.key] === 0 ? "muted" : undefined}>
            <input type="checkbox" checked={!hidden.has(l.key)} onChange={() => toggle(l.key)} />
            <LegendSwatch k={l.key} kinds={kindsShown(l.key, data.nodes)} /> {l.label} <span className="mono">({legendCounts[l.key]})</span>
          </label>
        ))}
        {props.mine && props.mine.length > 0 && (
          <span className="map-legend-note">
            <LegendSwatch k="me" kinds={[]} /> Site de Ma chaîne (coffre ouvert)
          </span>
        )}
        {(Object.keys(LEVEL) as Level[])
          .filter((level) => data.events.some((e) => e.level === level))
          .map((level) => (
            <span key={level} className="map-legend-note">
              <span className="map-swatch" aria-hidden="true">
                <span className={`map-ring ringed ${level}`} />
              </span>
              Touché par un événement {LEVEL[level]}
            </span>
          ))}
        <span className="map-legend-note">Rond blanc en pointillés : position approximative · trait vermillon : flux exposé</span>
      </fieldset>
      <div className="map" ref={box} role="region" aria-label="Carte de la chaîne : sites, flux, pays producteurs et événements" />
      {detail}
    </div>
  );
}

function LegendSwatch(props: { k: LegendKey | "me"; kinds: SiteKind[] }) {
  const ref = useRef<HTMLSpanElement | null>(null);
  const kinds = props.kinds.join(" ");
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (kinds) el.replaceChildren(...kinds.split(" ").map((k) => siteDisc(k as SiteKind, false, false)));
    else if (props.k === "me") el.replaceChildren(siteDisc("plant", false, true));
    else if (props.k === "event") el.replaceChildren(eventDot("ongoing"));
    else if (props.k === "zone" || props.k === "hotspot") el.replaceChildren(svgSquare("#F7D4BC", VERMILION, 2, props.k === "hotspot"));
    else if (props.k === "country") el.replaceChildren(svgSquare("#7FB2D6", "#7FB2D6", 1, false));
    else {
      const svg = svgNode("svg", { viewBox: "0 0 24 24", "aria-hidden": "true" });
      svg.appendChild(svgNode("line", { x1: "2", y1: "12", x2: "22", y2: "12", stroke: FLOW, "stroke-width": "2.5", "stroke-dasharray": "4 3" }));
      el.replaceChildren(svg);
    }
  }, [props.k, kinds]);
  return <span className="map-swatch" ref={ref} aria-hidden="true" />;
}

function Detail(props: { picked: Picked; data: MapData; mine: MineSite[]; onClose: () => void; onZone: (id: string) => void; onNode: (key: string) => void; onEvent: (id: string) => void; onShowInGraph?: (key: string) => void }) {
  const { picked, data } = props;
  let rows: string[] = [];
  let nodeKey: string | null = null;
  let events: MapEvent[] = [];
  if (picked.kind === "node") {
    const n = data.nodes.find((x) => x.node_key === picked.key);
    if (n) {
      rows = nodeRows(n, data.events);
      nodeKey = n.node_key;
      events = currentEvents(n, data.events);
    }
  } else if (picked.kind === "event") {
    const e = data.events.find((x) => x.id === picked.id);
    if (e) rows = eventRows(e);
  } else if (picked.kind === "zone") {
    const z = data.zones.find((x) => x.id === picked.id);
    if (z) return <ZoneDetail zone={z} event={data.events.find((e) => e.id === z.event_id) ?? null} onClose={props.onClose} />;
  } else if (picked.kind === "zones") {
    const rows = data.zones.filter((z) => picked.ids.includes(z.id)).map((z) => ({ id: z.id, text: clip(z.label, 120), note: `${ZONE_KIND[z.kind].toLowerCase()} · ${z.status} · depuis le ${z.date}` }));
    return <PickList title={`⚠ ${rows.length} alertes à cet endroit`} rows={rows} onPick={props.onZone} onClose={props.onClose} />;
  } else if (picked.kind === "sites") {
    const rows = data.nodes.filter((n) => picked.ids.includes(n.node_key)).map((n) => ({ id: n.node_key, text: clip(n.name, 80), note: `${kindLabel(n)} · ${countryName(n.country_iso2)}` }));
    return <PickList title={`${rows.length} sites à cet endroit`} rows={rows} onPick={props.onNode} onClose={props.onClose} />;
  } else {
    const s = props.mine.find((x) => x.id === picked.id);
    if (s) rows = [clip(s.name, 80), "Site de Ma chaîne", s.city ? clip(s.city, 60) : "", countryName(s.country_iso2)].filter(Boolean);
  }
  if (rows.length === 0) return null;
  return (
    <div className={picked.kind === "mine" ? "map-detail pv" : "map-detail"} role="dialog" aria-label="Détail" onKeyDown={(e) => e.key === "Escape" && props.onClose()}>
      <h3>{rows[0]}</h3>
      {rows.slice(1).map((r) => (
        <p key={r}>{r}</p>
      ))}
      <div className="row">
        {nodeKey && props.onShowInGraph && (
          <button className="primary" onClick={() => props.onShowInGraph?.(nodeKey!)}>
            Voir dans le graphe
          </button>
        )}
        {events.map((e) => (
          <button key={e.id} onClick={() => props.onEvent(e.id)}>
            Voir l'événement {e.letter}
          </button>
        ))}
        <button onClick={props.onClose} autoFocus>
          Fermer
        </button>
      </div>
    </div>
  );
}

function PickList(props: { title: string; rows: { id: string; text: string; note: string }[]; onPick: (id: string) => void; onClose: () => void }) {
  return (
    <div className="map-detail" role="dialog" aria-label={props.title} onKeyDown={(e) => e.key === "Escape" && props.onClose()}>
      <h3>{props.title}</h3>
      <ul className="plain map-list">
        {props.rows.map((r) => (
          <li key={r.id}>
            <button onClick={() => props.onPick(r.id)}>
              {r.text} <span className="muted">· {r.note}</span>
            </button>
          </li>
        ))}
      </ul>
      <div className="row">
        <button onClick={props.onClose} autoFocus>
          Fermer
        </button>
      </div>
    </div>
  );
}

function ZoneDetail(props: { zone: MapZone; event: MapEvent | null; onClose: () => void }) {
  const { zone, event } = props;
  return (
    <div className="map-detail" role="dialog" aria-label="Détail de la zone d'alerte" onKeyDown={(e) => e.key === "Escape" && props.onClose()}>
      <h3>⚠ {zone.label}</h3>
      <p>
        {zone.kind === "event" ? "Zone d'alerte d'un événement de la chaîne" : "Point chaud mondial : il ne change pas le verdict par lui-même"} · {zone.status} ·
        depuis le {zone.date}
      </p>
      {event && (
        <p>
          Événement {event.letter} : {clip(event.title, 160)}
          {event.nodes.length > 0 && ` · maillons : ${event.nodes.map((n) => clip(n, 40)).join(", ")}`}
        </p>
      )}
      <p className="eyebrow">Sources</p>
      <ul className="plain">
        {zone.sources.map((s, i) => {
          const href = safeHref(s.url);
          return (
            <li key={`${s.url}-${i}`}>
              {href ? (
                <a href={href} target="_blank" rel="noopener noreferrer" className="source">
                  {clip(s.title || s.publisher, 120)}
                </a>
              ) : (
                clip(s.title || s.publisher, 120)
              )}
              {s.publisher && <span className="muted"> · {clip(s.publisher, 60)}</span>}
            </li>
          );
        })}
      </ul>
      <div className="row">
        <button onClick={props.onClose} autoFocus>
          Fermer
        </button>
      </div>
    </div>
  );
}
