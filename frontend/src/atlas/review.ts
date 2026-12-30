// The weekly review of the world map: every text and choice of its cards, as pure functions. The data comes from
// GET /api/atlas/review; names and addresses come from outside and are only ever shown as text.

export type Verdict = "ok" | "error" | "unsure";
export type Capacity = {
  id: number;
  product: string;
  value: number | null;
  value_low: number | null;
  value_high: number | null;
  unit: string;
  year: number | null;
  basis: string;
  process: string;
  times_next: number | null;
};
export type Source = { url: string; publisher: string; read_on: string; reliability: number };
export type Card = {
  review_id: number;
  id: number;
  name: string;
  operator: string | null;
  city: string;
  country: string;
  lat: number | null;
  lon: number | null;
  precision: string;
  status: string;
  kind: string;
  capacities: Capacity[];
  sources: Source[];
  verdict: Verdict | null;
};
export type Review = { week: string; answered: number; sites: Card[]; notices: string[] };

export const STATUS: Record<string, string> = { operating: "en service", idled: "à l'arrêt", closed: "fermée", project: "en projet" };
export const PRECISION: Record<string, string> = {
  exact: "Position exacte",
  city: "Placé à la ville",
  region: "Placé à la région",
  country: "Placé au pays : pas de point",
};
export const BASIS: Record<string, string> = {
  capacity: "capacité",
  production: "production",
  intake: "consommation",
  storage: "stockage",
  planned: "capacité prévue",
};
const ZOOM: Record<string, number> = { exact: 11, city: 8, region: 5 };

/** Tonnes a year in one of each mass unit: the factors of `goulot/atlas/units.py`, compared by a test. */
export const MASS_TONNES: Record<string, number> = {
  "t/y": 1,
  "kt/y": 1_000,
  "10kt/y": 10_000,
  "Mt/y": 1_000_000,
  "t/d": 365,
  "kt/d": 365_000,
  "lb/y": 0.00045359237,
  "MMlb/y": 453.59237,
  "Blb/y": 453_592.37,
  "st/y": 0.90718474,
  "st/d": 0.90718474 * 365,
};
const UNIT_WORDS: Record<string, string> = {
  "b/d": "barils/jour",
  "kb/d": "milliers de barils/jour",
  "MMb/d": "millions de barils/jour",
  "bcm/y": "milliards de m³/an",
  TWh: "TWh",
};
const MONTHS = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre", "décembre"];

/** Every fixed word of the section; the sentences made from the data are below. */
export const WORDS = {
  title: "Carte mondiale",
  nothing: "Rien à relire cette semaine.",
  showAddresses: "Voir les adresses",
  copyAddress: "Copier l'adresse",
  copyName: "Copier le nom et la ville",
  copied: "Copié",
  ok: "Juste",
  error: "Erreur",
  unsure: "Je ne sais pas",
  whatIsWrong: "Qu'est-ce qui est faux ?",
  note: "Ce que tu as trouvé (facultatif)",
  confirm: "Confirmer",
  cancel: "Annuler",
  failed: "Erreur.",
};
export const NOTE_CHARS = 500;
const SITE_WRONG = "Le site : il n'existe pas, est fermé ou est mal placé";
const SETTLE_MS = 400;

/** An answer cannot be taken back: a click is not one when it is the second of a double click, or lands on a card
 * that has just arrived under the pointer. A key press gives a click of detail 0, and is always taken. */
export const swallowedClick = (detail: number, sinceArrivalMs: number) => detail > 1 || (detail === 1 && sinceArrivalMs < SETTLE_MS);

const own = <T>(table: Record<string, T>, key: string): T | undefined => (Object.hasOwn(table, key) ? table[key] : undefined);
const word = (table: Record<string, string>, key: string) => own(table, key) ?? key;

// --- the site ---------------------------------------------------------------------------------------------
export function operatorLine(card: Card): string | null {
  const operator = card.operator?.trim();
  return operator && operator.toLowerCase() !== card.name.trim().toLowerCase() ? operator : null;
}

const town = (card: Card) => [card.city, card.country].filter(Boolean).join(", ");

export const placeLine = (card: Card) => `${town(card)} · ${word(STATUS, card.status)}`;

/** What the map says to someone who cannot see it. */
export const mapLabel = (card: Card) => `Carte : ${town(card)}`;

/** One line to paste into one's own search engine. */
export const copyLine = (card: Card) => [card.name, card.city, card.country].filter(Boolean).join(", ");

export function pointOf(card: Card): { lat: number; lon: number; zoom: number } | null {
  const zoom = own(ZOOM, card.precision);
  return zoom === undefined || card.lat === null || card.lon === null ? null : { lat: card.lat, lon: card.lon, zoom };
}

export const precisionWords = (card: Card) => word(PRECISION, card.precision);

// --- the volumes ------------------------------------------------------------------------------------------
const digits = new Intl.NumberFormat("fr-FR", { maximumSignificantDigits: 3 });

/** A figure and its unit, apart: masses go to the scale of their rounded size in tonnes. */
function scaled(value: number, unit: string): [string, string] {
  const factor = own(MASS_TONNES, unit);
  if (factor === undefined) return [digits.format(value), word(UNIT_WORDS, unit)];
  const tonnes = Number((value * factor).toPrecision(3));
  if (tonnes < 10_000) return [digits.format(tonnes), "t/an"];
  if (tonnes < 1_000_000) return [digits.format(tonnes / 1_000), "kt/an"];
  return [digits.format(tonnes / 1_000_000), "Mt/an"];
}

const hasFigure = (c: Capacity) => c.value !== null || c.value_low !== null || c.value_high !== null;

export function volumeWords(c: Capacity): string {
  const one = (v: number) => scaled(v, c.unit).join(" ");
  if (c.value !== null) return one(c.value);
  if (c.value_low !== null && c.value_high !== null) {
    const [low, lowUnit] = scaled(c.value_low, c.unit);
    const [high, highUnit] = scaled(c.value_high, c.unit);
    return lowUnit === highUnit ? `entre ${low} et ${high} ${highUnit}` : `entre ${low} ${lowUnit} et ${high} ${highUnit}`;
  }
  if (c.value_low !== null) return `au moins ${one(c.value_low)}`;
  return c.value_high === null ? "" : `au plus ${one(c.value_high)}`;
}

/** One line per figure. Figures that compare (all masses, or one same unit) go together, the greatest first. */
export function capacityLines(capacities: Capacity[]): { id: number; text: string; warning: string | null }[] {
  const family = (c: Capacity) => (own(MASS_TONNES, c.unit) === undefined ? c.unit : "mass");
  const size = (c: Capacity) => (c.value ?? c.value_high ?? c.value_low ?? 0) * (own(MASS_TONNES, c.unit) ?? 1);
  const figures = capacities.filter(hasFigure);
  const families = [...new Set(figures.map(family))];
  return figures
    .sort((a, b) => families.indexOf(family(a)) - families.indexOf(family(b)) || size(b) - size(a))
    .map((c) => ({
      id: c.id,
      text: `${c.product.charAt(0).toUpperCase()}${c.product.slice(1)} : ${volumeWords(c)}, ${word(BASIS, c.basis)}${c.year === null ? "" : ` de ${c.year}`}`,
      warning: c.times_next === null ? null : `${c.times_next.toLocaleString("fr-FR")} fois le volume de l'usine suivante sur la carte : à vérifier en premier.`,
    }));
}

/** The products without any figure, on one line: a registry often names a product a second time, without volume. */
export function unknownVolumes(capacities: Capacity[]): string | null {
  const known = new Set(capacities.filter(hasFigure).map((c) => c.product));
  const unknown = [...new Set(capacities.map((c) => c.product))].filter((p) => !known.has(p));
  return unknown.length > 0 ? `Fabrique${known.size > 0 ? " aussi" : ""}, volume inconnu : ${unknown.join(", ")}` : null;
}

// --- the sources ------------------------------------------------------------------------------------------
function dayWords(iso: string): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso);
  const month = m ? MONTHS[Number(m[2]) - 1] : undefined;
  if (!m || !month) return iso;
  const day = Number(m[3]);
  return `${day === 1 ? "1er" : day} ${month} ${m[1]}`;
}

/** Each address once, whoever published it and whenever it was read. */
export const addresses = (sources: Source[]) => [...new Set(sources.map((s) => s.url))];

/** One line per publisher, with its number of pages and the latest day it was read. */
export function sourceLines(sources: Source[]): { publisher: string; text: string }[] {
  return [...new Set(sources.map((s) => s.publisher))].map((publisher) => {
    const theirs = sources.filter((s) => s.publisher === publisher);
    const urls = addresses(theirs);
    const latest = theirs.map((s) => s.read_on).sort().at(-1)!;
    const pages = urls.length > 1 ? `, ${urls.length} pages` : "";
    return { publisher, text: `${publisher}${pages}, lu le ${dayWords(latest)}` };
  });
}

// --- the question and the week ----------------------------------------------------------------------------
/** What « Erreur » offers: the site, or one of the figures shown, in the words of its line. */
export function wrongChoices(card: Card): { id: "site" | number; text: string }[] {
  return [{ id: "site", text: SITE_WRONG }, ...capacityLines(card.capacities).map(({ id, text }) => ({ id, text }))];
}

export function question(kind: string): string {
  const subject = kind === "plant" || kind === "refinery" ? "Cette usine existe-t-elle" : "Ce site existe-t-il";
  return `${subject} bien à cet endroit, avec ces produits et ces volumes ?`;
}

export const progressWords = (review: Review) => `${review.answered} sur ${review.sites.length} cette semaine`;

export const currentCard = (review: Review) => review.sites.find((s) => s.verdict === null) ?? null;

export function endWords(review: Review): string {
  const errors = review.sites.filter((s) => s.verdict === "error").length;
  const found = errors === 0 ? "Aucune erreur." : `${errors} erreur${errors > 1 ? "s" : ""}.`;
  return `Relecture de la semaine terminée. ${found}`;
}

/** « site » or the id of the one figure that is wrong; only an error names either. */
export function answerBody(verdict: Verdict, wrong: "site" | number = "site", note = "") {
  return { verdict, capacity_id: verdict === "error" && wrong !== "site" ? wrong : null, note };
}

// --- what the section holds -------------------------------------------------------------------------------
/** `gone`: this Mac has no map, the section shows nothing at all. */
export type Screen = { gone: boolean; review: Review | null; banner: string | null };

export function afterAnswer(screen: Screen, reviewId: number, verdict: Verdict): Screen {
  if (!screen.review) return screen;
  const sites = screen.review.sites.map((s) => (s.review_id === reviewId ? { ...s, verdict } : s));
  return { ...screen, banner: null, review: { ...screen.review, sites, answered: screen.review.answered + 1 } };
}

/** `status` is 0 when no answer came. `reread`: the card was already answered elsewhere, the review is read again. */
export function afterError(screen: Screen, call: "read" | "answer", status: number, message: string): { screen: Screen; reread: boolean } {
  if (call === "read" && status === 404) return { screen: { ...screen, gone: true }, reread: false };
  if (call === "answer" && status === 409) return { screen, reread: true };
  // Before a first reading, only a 503 is said: the server gives it when there is a map that does not answer.
  if (call === "read" && !screen.review && status !== 503) return { screen, reread: false };
  return { screen: { ...screen, banner: message }, reread: false };
}
