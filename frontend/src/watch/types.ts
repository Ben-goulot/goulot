// Shapes returned by /api/markets, /api/materials/{id}/sheet and /api/reliability. Texts from sources or from
// the model are plain strings: always rendered as text, clipped with `clip`.

export type Verdict = {
  verdict: "ras" | "pot" | "ant" | "unverified";
  label: string;
  pressure: number;
  pressure_label: string;
  x_weeks: number | null;
  x_low: number | null;
  x_high: number | null;
  window_weeks: number | null;
  window_assumed: number;
  rules_only: number;
  break_in: number;
  explanation: string;
  created_at: string;
  event_ids: string[];
};

export type SeriesPayload = {
  name: string;
  rank: number;
  frequency: string;
  source?: string;
  unit?: string;
  points: { day: string; value: number }[];
  change_pct: number | null;
};

// Attribution required by the terms of service of each source (EIA, Census Bureau API), and the line that says when
// a figure is computed by Goulot rather than published by the source.
export const CENSUS_NOTICE = "This product uses the Census Bureau Data API but is not endorsed or certified by the Census Bureau.";

export const SOURCE_CREDIT: Record<string, string> = {
  eia: "Source : U.S. Energy Information Administration (EIA).",
  us_census_trade: "Prix unitaire calculé par Goulot (valeur ÷ quantité) à partir des données du Census Bureau. " + CENSUS_NOTICE,
  nbs_china_prices: "Source : Bureau national des statistiques de Chine (prix de marché des moyens de production).",
  shfe_ine: "Source : Shanghai Futures Exchange (prix de compensation du contrat le plus traité, choisi par Goulot).",
  czce: "Source : Zhengzhou Commodity Exchange (prix de compensation du contrat le plus traité, choisi par Goulot).",
  bls_ppi: "Source : U.S. Bureau of Labor Statistics.",
  eurostat: "Source : Eurostat.",
  fred: "Source : FRED, Federal Reserve Bank of St. Louis.",
  yahoo_chart: "Source : Yahoo Finance (dépannage, usage personnel).",
  stooq: "Source : Stooq (dépannage, usage personnel).",
  goulot: "Indice calculé par Goulot à partir des séries liées ; ce n'est pas une donnée publiée par une source.",
};

export function sourceCredit(source: string | undefined): string | null {
  return source ? SOURCE_CREDIT[source] ?? null : null;
}

const CURRENCY: Record<string, string> = { USD: "$", CNY: "yuans", EUR: "€" };
const QUANTITY: Record<string, string> = { bbl: "baril", t: "tonne", kg: "kg", mmbtu: "million de BTU", no: "unité" };
const INDEX_SOURCES = new Set(["goulot", "bls_ppi"]);

/** « $ par baril »: the currency and quantity of a price, said next to it. An index never passes for a price. */
export function unitLabel(series: { unit?: string; source?: string }): string {
  const [money, ...rest] = (series.unit ?? "").split("/");
  if (!money) return INDEX_SOURCES.has(series.source ?? "") ? "indice, sans devise" : "devise non indiquée par la source";
  const quantity = rest.join("/");
  return `${CURRENCY[money] ?? money}${quantity ? ` par ${QUANTITY[quantity.toLowerCase()] ?? quantity}` : ""}`;
}

export type Freshness = { last_ok_cycle: string | null; verified: boolean };

/** What a closed vault shows of a personal verdict: no X, « motif dans le coffre ». */
export type LockedPersonal = {
  verdict: "ras" | "pot" | "ant" | "unverified";
  label: string;
  window_weeks: number | null;
  reason: string;
};

export type MaterialWatch = {
  state: "active" | "late" | "pending" | "no_rules" | "chain_to_validate";
  last_cycle: string | null;
  hours_ago: number | null;
};

export type MarketRow = {
  id: string;
  name: string;
  cas: string;
  status: string;
  verdict: Verdict | null;
  personal: LockedPersonal | null;
  series: SeriesPayload | null;
  watch: MaterialWatch;
};

/** Watch state of a material, in words: whether it is watched at all, then how long ago it last was. */
export function watchLabel(w: MaterialWatch): { text: string; warn: boolean } {
  if (w.state === "chain_to_validate") return { text: "Chaîne à valider : pas de veille", warn: true };
  if (w.state === "no_rules") return { text: "Aucune règle de veille", warn: true };
  if (w.state === "pending") return { text: "Veille active · premier passage à venir", warn: false };
  const ago = w.hours_ago === 0 ? "il y a moins d'1 h" : `il y a ${w.hours_ago} h`;
  if (w.state === "late") return { text: `Veille en retard · dernière veille ${ago}`, warn: true };
  return { text: `Veille active · dernière veille ${ago}`, warn: false };
}

export type SheetEvent = {
  id: string;
  letter: string;
  title: string;
  place: string;
  status_label: string;
  status: "ongoing" | "preparing" | "early" | "ended";
  c_fait: number;
  lineages: number;
  nodes: string[];
  publishers: string[];
  first_seen: string;
  lat: number | null;
  lon: number | null;
  analysis_state: string;
  impact: { p10: number; p90: number; probability: number; unit: string } | null;
  headline: string;
  why?: string; // why it concerns the material, written by the code
  confirmation?: "confirmed" | "early_signal";
  severity_hint?: number;
};

/** One event behind the verdict: the situation as the analysis sums it up, and the sources read. */
export type SituationEvent = {
  id: string;
  letter: string;
  title: string;
  place: string;
  status_label: string;
  lineages: number;
  nodes: string[];
  headline: string;
  summary: string;
  analysed: boolean;
  severity: number | null;
  duration_low: number | null;
  duration_high: number | null;
  transmission: string[];
  buffers: string[];
  uncertainties: string[];
  confidence: number | null;
  triggers: { indicator: string; signal: string; implication: string }[];
  sources: { title: string; url: string; publisher: string; published_at: string | null; reliability: number }[];
};

/** The analyst's reading of a material (lot 10): model text, checked by the code, shown as text. */
export type AnalystReading = {
  created_at: string;
  trigger: "first" | "weekly" | "verdict" | "event";
  pending: boolean;
  verdict_changed_since: boolean;
  titles: Record<string, string>;
  note: {
    headline: string;
    situation: string;
    changes: { text: string; event_ids: string[] }[];
    main_signal: { text: string; event_ids: string[]; novelty: "new" | "reminder" | "unclear" | "none"; origin: string };
    set_aside: { event_id: string; why: string }[];
    counter_evidence: { text: string; event_ids: string[] }[];
    watch: { what: string; why: string; date: string; event_ids: string[] }[];
    confidence: { level: "low" | "medium" | "high"; basis: string; weak_points: string[] };
    verdict_doubt: { doubts: boolean; reason: string };
  };
};

export type WorldHotspot = { id: string; label: string; status: string; date: string; source_name: string; source_url: string; materials: string[] };

export type Sheet = {
  material: { id: string; name: string; cas: string; status: string; hs_codes: { code: string }[] };
  verdict: Verdict | null;
  personal: LockedPersonal | null;
  freshness: Freshness;
  events: SheetEvent[];
  situation: SituationEvent[];
  analyst: AnalystReading | null;
  series: SeriesPayload | null;
  links: {
    instrument_id: string;
    name: string;
    role: string;
    rank: number;
    validated: boolean;
    proposed_by: string;
    first_point: string | null;
    last_point: string | null;
    points: number;
    unit: string;
    status: string; // why the series is empty, in the code's own words; "" when it has points
    computed_on: string[];
  }[];
  upcoming: { date: string; what: string; source: string }[];
  sites: { name: string; lat: number; lon: number; type: string }[];
  margin: { trend: "up" | "down" | "flat"; change_pct_20: number; series: SeriesPayload | null } | null;
};

export type CaseSource = { ref: string; url: string; title: string; publisher: string; page_age: string; reliability: number };

export type CaseReaction = {
  instrument_id: string;
  name: string;
  frequency: string;
  base_day: string;
  raw: Record<string, number | null>;
  own: Record<string, number | null>;
  beta: number | null;
  factor: string | null;
  notes: string[];
};

export type PastCase = {
  id: number;
  case_id: string;
  title: string;
  event_type: string;
  first_report_date: string;
  end_date: string;
  place: string;
  country_iso2: string;
  node_type: string;
  affected: string[];
  capacity_share_pct: number | null;
  capacity_share_basis: string;
  direction: "tightening" | "loosening" | "ambiguous";
  duration_days: number | null;
  summary: string;
  confidence: "high" | "medium" | "low";
  status: "draft" | "verified" | "rejected";
  anomalies: string[];
  sources: CaseSource[];
  overlap: boolean;
  reactions: CaseReaction[];
};

export type CaseLibrary = {
  material: { id: string; name: string; cas: string };
  cases: PastCase[];
  summaries: {
    instrument_id: string;
    name: string;
    horizon: number;
    n: number;
    median: number | null;
    low: number | null;
    high: number | null;
    years: number[];
    excluded_overlap: number;
  }[];
  job: { id: string; state: string; step: number; message: string; cost_usd: number } | null;
};

export type ComparableRow = PastCase & { points: number; state: "kept" | "overlap" | "draft"; own_20: number | null };

export type Comparables = {
  event: { id: string; title: string; type: string; first_seen: string };
  summary: string;
  instrument_id: string | null;
  rows: ComparableRow[];
  band: { low: number; high: number; median: number } | null;
  estimate: { low: number; high: number; unit: string } | null;
  estimate_outside: boolean;
  threshold: number;
  as_of: string;
};

/** x position (0 to 1) of each value on a common scale that always shows zero. */
export function scale(values: number[]): (v: number) => number {
  const lo = Math.min(0, ...values);
  const hi = Math.max(0, ...values);
  const pad = Math.max(1, (hi - lo) * 0.1);
  return (v: number) => (v - (lo - pad)) / (hi - lo + 2 * pad);
}

export type LedgerAdvice = {
  seq: number;
  at: string;
  kind: string;
  verdict?: string;
  label?: string;
  pressure?: number;
  x_weeks?: number | null;
  instrument_id?: string;
  horizon?: string;
  move_p10?: number;
  move_p90?: number;
  probability?: number;
  day?: string;
  outcome: { result: string; observed_pct: number | null; on_index: boolean; lead_weeks: number | null; detail?: string } | null;
  material_id?: string | null;
  material_name?: string;
  material_deleted?: boolean;
  event_ids?: string[];
  announced?: string;
  deadline?: string | null;
  deadline_estimated?: boolean;
  observed?: string;
  good?: boolean | null;
  band?: { seq: number; p10: number; p90: number; probability: number; start: string; observed_pct: number | null; hit: boolean | null } | null;
  version?: string;
  hash?: string;
  prev_hash?: string;
};

export type Calibration = {
  resolved: number;
  show_brier: boolean;
  show_diagram: boolean;
  brier: number | null;
  base_brier: number | null;
  base_rate: number | null;
  bins: { p: number; observed: number; n: number }[];
  verdict: string;
};

export type AdviceDossier = {
  seq: number;
  knew: { id: string; title: string; place: string; first_seen: string; confirmed: boolean | null; sources: { title: string; url: string; publisher: string }[] }[];
  inputs_digest: boolean;
};

export type Replay = {
  seq: number;
  same: boolean;
  differences: string[];
  recorded: string;
  replayed: string;
  events: number;
  chain_nodes: number;
  caveat: string;
};

export type Reliability = {
  ledger: { ok: boolean; entries: number; head: string; problem: string; at_seq: number | null };
  indicators: {
    break_in: boolean;
    since: string | null;
    warnings_confirmed: { good: number; resolved: number; matured: number; on_index: number };
    false_alarms: number;
    calm_right: { good: number; resolved: number; matured: number; on_index: number };
    missed_rises: number;
    pressure_right: { good: number; resolved: number; matured: number; on_index: number };
    ranges_hit: { good: number; resolved: number; matured: number; on_index: number };
    average_lead_weeks: number | null;
    resolved: number;
  };
  advices: LedgerAdvice[];
  series: SeriesPayload | null;
  materials: { id: string; name: string; deleted: boolean }[];
  calibration: Calibration;
  version_changes: { day: string; version: string }[];
  today: string;
};

export const RANK_LABEL: Record<number, string> = {
  1: "cotation",
  2: "prix officiel",
  3: "prix douanier",
  4: "indice",
  5: "indice des intrants",
  6: "dépannage",
};

export const RESULT_LABEL: Record<string, string> = {
  confirmed: "confirmé",
  false_alarm: "fausse alerte",
  correct_calm: "calme juste",
  missed_rise: "hausse manquée",
  range_hit: "fourchette juste",
  range_missed: "fourchette manquée",
  right_direction: "bon sens",
  wrong_direction: "mauvais sens",
  no_effect: "sans effet",
  unresolved: "non résolu",
};

export function verdictClass(v: Verdict | null): string {
  if (!v) return "badge neutral";
  return { ant: "badge ant", pot: "badge pot", ras: "badge neutral", unverified: "badge unverified" }[v.verdict];
}

export function signed(n: number | null | undefined, digits = 1): string {
  if (n === null || n === undefined) return "—";
  const s = n.toFixed(digits).replace(".", ",");
  return n > 0 ? `+${s}` : s;
}

export const EVENT_TYPE_LABEL: Record<string, string> = {
  labor_action: "grève",
  armed_conflict: "conflit armé",
  civil_unrest: "troubles civils",
  extreme_weather: "météo extrême",
  natural_disaster: "catastrophe naturelle",
  industrial_outage: "arrêt industriel",
  maritime_disruption: "perturbation maritime",
  infrastructure_failure: "défaillance d'infrastructure",
  sanctions_trade_policy: "sanction ou mesure commerciale",
  export_restriction: "restriction d'exportation",
  regulatory_change: "changement réglementaire",
  cyber_incident: "cyberattaque",
  health_biosecurity: "crise sanitaire",
  other: "autre",
};

export const CONFIDENCE_LABEL: Record<string, string> = { high: "élevée", medium: "moyenne", low: "faible" };
