import { NODE_TYPE } from "../chain/types";
import type { IconName } from "./icons";

// Map conventions (docs/SPEC.md, section 8, « Carte »). Color is never the only code: each kind of site has its own
// icon, on a disc with a dark 1.5 px outline. Okabe-Ito palette, readable with red-green color blindness; vermilion is
// kept for alerts only.

export const VERMILION = "#D55E00";
export const GREY = "#6B6B6B";
export const OUTLINE = "#1A1A1A";
export const FLOW = "#3D3D3D";
export const COUNTRY = "#0072B2";

export type LegendKey = "plant" | "port" | "mine" | "recycler" | "passage" | "trader" | "country" | "flow" | "event" | "zone" | "hotspot";
export type SiteKind = "plant" | "refinery" | "port" | "airport" | "mine" | "well" | "recycler" | "passage" | "distributor" | "warehouse" | "storage" | "company" | "platform" | "terminal" | "other";

const WHITE = "#FFFFFF";

/** One color per trade, one icon per kind; « ink » is the icon's color, light or dark, whichever reads on the disc. */
export const KIND: Record<SiteKind, { legend: LegendKey | null; icon: IconName; color: string; ink: string }> = {
  plant: { legend: "plant", icon: "factory", color: "#0072B2", ink: WHITE },
  refinery: { legend: "plant", icon: "refinery", color: "#0072B2", ink: WHITE },
  port: { legend: "port", icon: "cargo-ship", color: "#56B4E9", ink: OUTLINE },
  airport: { legend: "port", icon: "plane", color: "#56B4E9", ink: OUTLINE },
  mine: { legend: "mine", icon: "shovel", color: "#000000", ink: WHITE },
  well: { legend: "mine", icon: "derrick", color: "#000000", ink: WHITE },
  recycler: { legend: "recycler", icon: "recycle", color: "#009E73", ink: WHITE },
  passage: { legend: "passage", icon: "barge", color: "#CC79A7", ink: OUTLINE },
  distributor: { legend: "trader", icon: "truck", color: GREY, ink: WHITE },
  warehouse: { legend: "trader", icon: "warehouse", color: GREY, ink: WHITE },
  storage: { legend: "trader", icon: "tank", color: GREY, ink: WHITE },
  company: { legend: "trader", icon: "office", color: GREY, ink: WHITE },
  platform: { legend: "mine", icon: "platform", color: "#000000", ink: WHITE },
  terminal: { legend: "port", icon: "tanker", color: "#56B4E9", ink: OUTLINE },
  other: { legend: null, icon: "dot", color: GREY, ink: WHITE },
};

/** The kinds of site of the world map (`atlas_sites.kind`). */
export const ATLAS_KIND: Record<string, SiteKind> = {
  plant: "plant",
  refinery: "refinery",
  liquefaction: "refinery",
  mine: "mine",
  field: "well",
  platform: "platform",
  storage: "storage",
  export_terminal: "terminal",
  lng_terminal: "terminal",
  fsru: "terminal",
};

/** Sites of Ma chaîne take the icon of their role. */
export const ROLE_KIND: Record<string, SiteKind> = {
  producer: "plant",
  processor: "plant",
  port: "port",
  distributor: "distributor",
  warehouse: "warehouse",
};

const TYPE_KIND: Record<string, SiteKind> = {
  plant: "plant",
  port: "port",
  mine: "mine",
  recycler: "recycler",
  chokepoint: "passage",
  waterway: "passage",
  distributor: "distributor",
  company: "company",
};

/** Kinds that a chain has no type for: the name of the site tells them (its product too, for a well). */
const BY_NAME: { kind: SiteKind; label: string; from: string[]; pattern: RegExp }[] = [
  { kind: "airport", label: "Aéroport", from: ["port", "distributor", "other"], pattern: /a[ée]roport|\bairport\b/i },
  { kind: "refinery", label: "Raffinerie", from: ["plant"], pattern: /\braffinerie|\brefinery\b/i },
  { kind: "well", label: "Puits de pétrole ou de gaz", from: ["mine"], pattern: /\b(p[ée]trol\w*|gaz|gas|oil|crude)\b/i },
  { kind: "warehouse", label: "Entrepôt", from: ["distributor", "other"], pattern: /\bentrep[ôo]t|\bwarehouse\b/i },
  { kind: "storage", label: "Stockage", from: ["port", "distributor", "other"], pattern: /\bstockage|\bd[ée]p[ôo]t|\bstorage\b/i },
];

export type SiteNode = { node_type: string; name?: string; product?: string };

function byName(n: SiteNode) {
  const text = n.node_type === "mine" ? `${n.name ?? ""} ${n.product ?? ""}` : (n.name ?? "");
  return BY_NAME.find((r) => r.from.includes(n.node_type) && r.pattern.test(text));
}

export function kindOf(n: SiteNode): SiteKind {
  return byName(n)?.kind ?? TYPE_KIND[n.node_type] ?? "other";
}

export function kindLabel(n: SiteNode): string {
  return byName(n)?.label ?? NODE_TYPE[n.node_type] ?? n.node_type;
}

export const LEGEND: { key: LegendKey; label: string }[] = [
  { key: "plant", label: "Usine, raffinerie" },
  { key: "port", label: "Port, aéroport" },
  { key: "mine", label: "Mine, puits" },
  { key: "recycler", label: "Recycleur" },
  { key: "passage", label: "Détroit, fleuve" },
  { key: "trader", label: "Distributeur, entrepôt, entreprise" },
  { key: "country", label: "Pays producteur" },
  { key: "flow", label: "Flux" },
  { key: "event", label: "Événement" },
  { key: "zone", label: "Zone d'alerte" },
  { key: "hotspot", label: "Point chaud mondial" },
];

export const EVENT_LOOK: Record<string, { filled: boolean; dashed: boolean; color: string; label: string }> = {
  ongoing: { filled: true, dashed: false, color: VERMILION, label: "en cours" },
  preparing: { filled: false, dashed: true, color: VERMILION, label: "en préparation" },
  early: { filled: false, dashed: true, color: GREY, label: "signal précoce" },
  ended: { filled: false, dashed: false, color: GREY, label: "terminé" },
};

/** Ring around what an event touches, red or orange: the server judges the level (`event_level`). The word goes with
 * it everywhere, and the red ring is the thicker one: color is never the only code. */
export type Level = "serious" | "worrying";
export const LEVEL: Record<Level, string> = { serious: "grave", worrying: "préoccupant" };

/** The worst level among the events that touch a site: those linked to it, and those whose alert zone covers it. */
export function siteLevel(
  site: { node_key: string; exposed_by: string[] },
  events: { id: string; node_keys: string[]; level: Level | "" }[],
  zones: { id: string; event_id: string | null }[],
): Level | "" {
  const around = new Set(zones.filter((z) => site.exposed_by.includes(z.id)).map((z) => z.event_id));
  const levels = events.filter((e) => e.node_keys.includes(site.node_key) || around.has(e.id)).map((e) => e.level);
  return levels.includes("serious") ? "serious" : levels.includes("worrying") ? "worrying" : "";
}

/** Where an event is drawn: nowhere when the ring of its site already tells it (« ring »), as a dot at the corner of the
 * icon of a site at the same place, or as a dot of its own. */
export function eventSpot(
  event: { lat: number; lon: number; node_keys: string[]; level: Level | "" },
  sites: { node_key: string | null; lat: number; lon: number }[],
): "ring" | "corner" | "alone" {
  const here = sites.filter((s) => Math.abs(s.lat - event.lat) < 0.01 && Math.abs(s.lon - event.lon) < 0.01);
  if (event.level && here.some((s) => s.node_key !== null && event.node_keys.includes(s.node_key))) return "ring";
  return here.length > 0 ? "corner" : "alone";
}

/** What is too close on the screen for a sign each gets one for all, at their middle: once done, no two signs are
 * closer than `gap` pixels. Zooming in parts them, except those of one same spot. */
export function groupNear<T extends { lat: number; lon: number }>(items: T[], project: (lon: number, lat: number) => { x: number; y: number }, gap: number): { x: number; y: number; items: T[] }[] {
  let groups: { x: number; y: number; items: T[] }[] = [];
  for (const item of items) {
    let added = { ...project(item.lon, item.lat), items: [item] };
    // Merging moves the sign, which can bring it near another one: again until none is near.
    for (;;) {
      const { x, y } = added;
      const other = groups.find((g) => Math.hypot(g.x - x, g.y - y) < gap);
      if (!other) break;
      const [n, m] = [other.items.length, added.items.length];
      added = { x: (other.x * n + added.x * m) / (n + m), y: (other.y * n + added.y * m) / (n + m), items: [...other.items, ...added.items] };
      groups = groups.filter((g) => g !== other);
    }
    groups.push(added);
  }
  return groups;
}

export const MODE_DASH: Record<string, "sea" | "solid" | "dotted"> = {
  sea: "sea",
  river: "sea",
  pipeline: "solid",
  road: "dotted",
  rail: "dotted",
  unknown: "dotted",
};

export function legendOf(n: SiteNode): LegendKey | null {
  return KIND[kindOf(n)].legend;
}

/** Icons of a legend entry: those the map shows, or the usual one when it shows none. */
export function kindsShown(key: LegendKey, nodes: SiteNode[]): SiteKind[] {
  const all = (Object.keys(KIND) as SiteKind[]).filter((k) => KIND[k].legend === key);
  const present = new Set(nodes.map(kindOf));
  const shown = all.filter((k) => present.has(k));
  return shown.length > 0 ? shown : all.slice(0, 1);
}

export function counts(nodes: SiteNode[], extra: Partial<Record<LegendKey, number>>): Record<LegendKey, number> {
  const out = Object.fromEntries(LEGEND.map((l) => [l.key, 0])) as Record<LegendKey, number>;
  for (const n of nodes) {
    const key = legendOf(n);
    if (key) out[key] += 1;
  }
  for (const [k, v] of Object.entries(extra)) out[k as LegendKey] += v ?? 0;
  return out;
}

const HIDDEN_KEY = "goulot.map.hidden";

/** Legend choices are a per-viewer convenience: storage may be missing or refuse, the map works without it. */
export function loadHidden(): Set<LegendKey> {
  try {
    const raw = window.localStorage.getItem(HIDDEN_KEY);
    const parsed: unknown = raw ? JSON.parse(raw) : [];
    const known = new Set(LEGEND.map((l) => l.key));
    return new Set(Array.isArray(parsed) ? parsed.filter((k): k is LegendKey => known.has(k as LegendKey)) : []);
  } catch {
    return new Set();
  }
}

export function saveHidden(hidden: Set<LegendKey>): void {
  try {
    window.localStorage.setItem(HIDDEN_KEY, JSON.stringify([...hidden]));
  } catch {
    // private window or blocked storage: the choice lasts for this page only
  }
}

/** Country fill: one blue, more opaque for a larger world share. */
export function countryOpacity(share: number, max: number): number {
  if (max <= 0) return 0.12;
  return Math.round((0.12 + 0.43 * Math.min(share / max, 1)) * 100) / 100;
}
