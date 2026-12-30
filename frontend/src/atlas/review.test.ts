import { describe, expect, it } from "vitest";
import foundation from "../../../goulot/atlas/migrations/0001_foundation.sql?raw";
import units from "../../../goulot/atlas/units.py?raw";
import {
  afterAnswer,
  addresses,
  afterError,
  answerBody,
  BASIS,
  capacityLines,
  copyLine,
  currentCard,
  endWords,
  MASS_TONNES,
  NOTE_CHARS,
  operatorLine,
  placeLine,
  pointOf,
  PRECISION,
  progressWords,
  question,
  sourceLines,
  STATUS,
  swallowedClick,
  unknownVolumes,
  volumeWords,
  WORDS,
  wrongChoices,
  type Capacity,
  type Card,
  type Review,
  type Screen,
} from "./review";

const cap = (over: Partial<Capacity> = {}): Capacity => ({
  id: 1, product: "méthanol", value: 100, value_low: null, value_high: null, unit: "kt/y", year: 2023, basis: "production",
  process: "", times_next: null, ...over,
});
const card = (over: Partial<Card> = {}): Card => ({
  review_id: 1, id: 10, name: "Usine A", operator: "Example Chemical", city: "Rouen", country: "France", lat: 49.4, lon: 1.1,
  precision: "exact", status: "operating", kind: "plant", capacities: [cap()], sources: [], verdict: null, ...over,
});
const review = (sites: Card[], answered = 0): Review => ({ week: "2026-W53", answered, sites, notices: [] });
/** French numbers are grouped and tied to their unit with no-break spaces. */
const plain = (s: string) => s.replace(/[\u00a0\u202f]/g, " ");
const volume = (value: number, unit: string) => plain(volumeWords(cap({ value, unit })));

/** The values a CHECK of the migration allows for a column. */
function allowed(table: string, column: string): string[] {
  const block = new RegExp(`CREATE TABLE ${table} \\(([\\s\\S]*?)\\n\\);`).exec(foundation)?.[1] ?? "";
  const list = new RegExp(`\\b${column} TEXT NOT NULL CHECK \\(${column} IN \\(([^)]+)\\)`).exec(block)?.[1] ?? "";
  return [...list.matchAll(/'(\w+)'/g)].map((m) => m[1]);
}

describe("words of the card", () => {
  it("covers every value the map allows", () => {
    for (const [table, column, words] of [
      ["atlas_sites", "status", STATUS],
      ["atlas_sites", "precision", PRECISION],
      ["atlas_capacities", "basis", BASIS],
    ] as const) {
      const values = allowed(table, column);
      expect(values.length, column).toBeGreaterThan(2);
      expect(Object.keys(words).sort(), column).toEqual([...values].sort());
    }
  });
  it("asks about a plant, or about a site for the other kinds", () => {
    const plantWords = "Cette usine existe-t-elle bien à cet endroit, avec ces produits et ces volumes ?";
    const siteWords = "Ce site existe-t-il bien à cet endroit, avec ces produits et ces volumes ?";
    for (const kind of allowed("atlas_sites", "kind")) {
      expect(question(kind), kind).toBe(kind === "plant" || kind === "refinery" ? plantWords : siteWords);
    }
  });
  it("names the operator only when it is not the name, then the place and the state", () => {
    expect(operatorLine(card())).toBe("Example Chemical");
    expect(operatorLine(card({ operator: "usine a " }))).toBeNull();
    expect(operatorLine(card({ operator: null }))).toBeNull();
    expect(placeLine(card())).toBe("Rouen, France · en service");
    expect(placeLine(card({ city: "", status: "closed" }))).toBe("France · fermée");
    expect(placeLine(card({ status: "idled" }))).toBe("Rouen, France · à l'arrêt");
    expect(placeLine(card({ status: "project" }))).toBe("Rouen, France · en projet");
  });
  it("copies name, town and country in one line", () => {
    expect(copyLine(card())).toBe("Usine A, Rouen, France");
    expect(copyLine(card({ city: "" }))).toBe("Usine A, France");
  });
});

describe("volumes", () => {
  it("brings masses to one scale, with three significant digits and French separators", () => {
    expect(volume(7_390, "t/y")).toBe("7 390 t/an");
    expect(volume(36_200, "t/y")).toBe("36,2 kt/an");
    expect(volume(4_610_000, "t/y")).toBe("4,61 Mt/an");
    expect(volume(4.6136, "Mt/y")).toBe("4,61 Mt/an");
    expect(volume(12.345, "kt/y")).toBe("12,3 kt/an");
    expect(volume(1, "10kt/y")).toBe("10 kt/an");
    expect(volume(100, "t/d")).toBe("36,5 kt/an");
    expect(volume(10, "kt/d")).toBe("3,65 Mt/an");
    expect(volume(1, "MMlb/y")).toBe("454 t/an");
    expect(volume(1, "Blb/y")).toBe("454 kt/an");
    expect(volume(22_046, "lb/y")).toBe("10 t/an");
    expect(volume(100, "st/y")).toBe("90,7 t/an");
    expect(volume(100, "st/d")).toBe("33,1 kt/an");
  });
  it("changes scale on the rounded figure", () => {
    expect(volume(9_999, "t/y")).toBe("10 kt/an");
    expect(volume(999_999, "t/y")).toBe("1 Mt/an");
  });
  it("uses the mass factors of the map's own code", () => {
    const found = [...units.matchAll(/"([^"]+)": \("mass", ([^)]+)\)/g)];
    const factors = Object.fromEntries(found.map(([, unit, size]) => [unit, size.replaceAll("_", "").split("*").reduce((a, b) => a * Number(b), 1)]));
    expect(found.length).toBeGreaterThan(8);
    expect(MASS_TONNES).toEqual(factors);
  });
  it("keeps the number of the other units, with the unit in French, or as it is", () => {
    expect(volume(350_000, "b/d")).toBe("350 000 barils/jour");
    expect(volume(350, "kb/d")).toBe("350 milliers de barils/jour");
    expect(volume(1.2345, "MMb/d")).toBe("1,23 millions de barils/jour");
    expect(volume(16.5, "bcm/y")).toBe("16,5 milliards de m³/an");
    expect(volume(12, "TWh")).toBe("12 TWh");
    expect(volume(4, "mcm/d")).toBe("4 mcm/d");
    expect(volume(4, "constructor")).toBe("4 constructor"); // a unit is data, never a key of the tables
  });
  it("words a range", () => {
    const range = (low: number | null, high: number | null, unit = "kt/y") => plain(volumeWords(cap({ value: null, value_low: low, value_high: high, unit })));
    expect(range(10, 20)).toBe("entre 10 et 20 kt/an");
    expect(range(500, 2_000_000, "t/y")).toBe("entre 500 t/an et 2 Mt/an"); // each end on its own scale
    expect(range(12, null)).toBe("au moins 12 kt/an");
    expect(range(null, 20)).toBe("au plus 20 kt/an");
    expect(range(1, 2, "bcm/y")).toBe("entre 1 et 2 milliards de m³/an");
  });
});

describe("products", () => {
  const lines = (capacities: Capacity[]) => capacityLines(capacities).map((l) => plain(l.text));
  it("writes one line per figure, the greatest first within a unit", () => {
    expect(lines([
      cap({ id: 1, product: "benzène", value: 36_200, unit: "t/y", basis: "capacity", year: null }),
      cap({ id: 2, product: "gazole", value: 200, unit: "kb/d", basis: "intake" }),
      cap({ id: 3, product: "hydrogène", value: 4.61, unit: "Mt/y" }),
    ])).toEqual([
      "Hydrogène : 4,61 Mt/an, production de 2023",
      "Benzène : 36,2 kt/an, capacité",
      "Gazole : 200 milliers de barils/jour, consommation de 2023",
    ]);
    expect(lines([cap({ basis: "storage" }), cap({ basis: "planned", value: 1 })])).toEqual([
      "Méthanol : 100 kt/an, stockage de 2023",
      "Méthanol : 1 000 t/an, capacité prévue de 2023",
    ]);
  });
  it("says when a figure is far above the next one", () => {
    const [odd, usual] = capacityLines([cap({ times_next: 29 }), cap({ id: 2, value: 1 })]);
    expect(plain(odd.warning ?? "")).toBe("29 fois le volume de l'usine suivante sur la carte : à vérifier en premier.");
    expect(usual.warning).toBeNull();
    expect(odd.id).toBe(1);
  });
  it("writes that number in full, never rounded", () => {
    expect(plain(capacityLines([cap({ times_next: 1234 })])[0].warning ?? "")).toMatch(/^1 234 fois le volume/);
  });
  it("gathers the products without figure on one last line", () => {
    const none = { value: null, value_low: null, value_high: null };
    const capacities = [cap({ id: 1, ...none, product: "benzène" }), cap({ id: 2, ...none, product: "propylène" }), cap({ id: 3, ...none, product: "benzène" }), cap({ id: 4 })];
    expect(lines(capacities)).toHaveLength(1);
    expect(unknownVolumes(capacities)).toBe("Fabrique aussi, volume inconnu : benzène, propylène");
    expect(unknownVolumes([cap()])).toBeNull();
  });
  it("does not say « aussi » when no product of the site has a figure", () => {
    const none = { value: null, value_low: null, value_high: null };
    expect(unknownVolumes([cap({ ...none, product: "benzène" })])).toBe("Fabrique, volume inconnu : benzène");
  });
  it("does not show a product named twice as unknown when one of the two has a figure", () => {
    const capacities = [cap({ id: 1, value: null }), cap({ id: 2 })];
    expect(capacityLines(capacities).map((l) => l.id)).toEqual([2]);
    expect(unknownVolumes(capacities)).toBeNull();
    expect(capacityLines([cap({ value: null, value_low: 5 })])).toHaveLength(1); // « at least » is a figure
  });
});

describe("sources", () => {
  const source = (url: string, publisher: string, read_on = "2026-12-29") => ({ url, publisher, read_on, reliability: 0.9 });
  it("groups them by publisher, one line each, with their addresses", () => {
    const grouped = sourceLines([
      source("https://example.org/a", "US EPA, Chemical Data Reporting"),
      source("https://example.org/b", "Presse", "2026-12-01"),
      source("https://example.org/c", "Presse", "2027-01-03"),
      source("https://example.org/c", "Presse", "2026-12-02"),
    ]);
    expect(grouped.map((g) => g.text)).toEqual([
      "US EPA, Chemical Data Reporting, lu le 29 décembre 2026",
      "Presse, 2 pages, lu le 3 janvier 2027",
    ]);
    expect(sourceLines([source("u", "P", "2026-12-01")])[0].text).toBe("P, lu le 1er décembre 2026");
    expect(sourceLines([source("u", "P", "hier")])[0].text).toBe("P, lu le hier");
    expect(sourceLines([])).toEqual([]);
  });
  it("lists each address once over the whole card, whoever published it", () => {
    expect(addresses([source("u", "P"), source("v", "Q"), source("u", "Q", "2026-12-01")])).toEqual(["u", "v"]);
  });
});

describe("the week", () => {
  it("says where it stands, and which card is next", () => {
    const sites = [card({ review_id: 1, verdict: "ok" }), card({ review_id: 2 }), card({ review_id: 3 })];
    expect(progressWords(review(sites, 1))).toBe("1 sur 3 cette semaine");
    expect(currentCard(review(sites, 1))?.review_id).toBe(2);
    expect(currentCard(review([card({ verdict: "unsure" })], 1))).toBeNull();
  });
  it("says at the end how many errors were found", () => {
    const done = (...verdicts: Card["verdict"][]) => endWords(review(verdicts.map((verdict, i) => card({ review_id: i, verdict })), verdicts.length));
    expect(done("ok", "unsure")).toBe("Relecture de la semaine terminée. Aucune erreur.");
    expect(done("ok", "error")).toBe("Relecture de la semaine terminée. 1 erreur.");
    expect(done("error", "error", "ok")).toBe("Relecture de la semaine terminée. 2 erreurs.");
  });
  it("places a point according to its precision, or not at all", () => {
    expect(pointOf(card())).toEqual({ lat: 49.4, lon: 1.1, zoom: 11 });
    expect(pointOf(card({ precision: "city" }))?.zoom).toBe(8);
    expect(pointOf(card({ precision: "region" }))?.zoom).toBe(5);
    expect(pointOf(card({ precision: "country" }))).toBeNull();
    expect(pointOf(card({ lat: null, lon: null }))).toBeNull();
    expect(Object.values(PRECISION)).toEqual(["Position exacte", "Placé à la ville", "Placé à la région", "Placé au pays : pas de point"]);
  });
  it("sends the capacity only when one is named as wrong", () => {
    expect(answerBody("ok")).toEqual({ verdict: "ok", capacity_id: null, note: "" });
    expect(answerBody("unsure")).toEqual({ verdict: "unsure", capacity_id: null, note: "" });
    expect(answerBody("error", "site", "fermée")).toEqual({ verdict: "error", capacity_id: null, note: "fermée" });
    expect(answerBody("error", 7)).toEqual({ verdict: "error", capacity_id: 7, note: "" });
  });
  it("counts an answer once it is recorded", () => {
    const screen: Screen = { gone: false, banner: "avant", review: review([card({ review_id: 1 }), card({ review_id: 2 })]) };
    const next = afterAnswer(screen, 1, "error");
    expect(next.banner).toBeNull();
    expect(next.review?.answered).toBe(1);
    expect(next.review?.sites.map((s) => s.verdict)).toEqual(["error", null]);
  });
});

describe("the fixed words", () => {
  it("are those of the decisions", () => {
    expect(WORDS).toEqual({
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
    });
    expect(NOTE_CHARS).toBe(500);
  });
  it("offers the site, then each figure shown, in the words of its line", () => {
    const choices = wrongChoices(card({ capacities: [cap({ id: 4, times_next: 29 }), cap({ id: 5, product: "benzène", value: null })] }));
    expect(choices.map((c) => [c.id, plain(c.text)])).toEqual([
      ["site", "Le site : il n'existe pas, est fermé ou est mal placé"],
      [4, "Méthanol : 100 kt/an, production de 2023"],
    ]);
  });
});

describe("a click on an answer", () => {
  it("is ignored as the second of a double click, or just after the card arrived", () => {
    expect(swallowedClick(2, 5_000)).toBe(true);
    expect(swallowedClick(3, 5_000)).toBe(true);
    expect(swallowedClick(1, 0)).toBe(true);
    expect(swallowedClick(1, 399)).toBe(true);
    expect(swallowedClick(1, 400)).toBe(false);
  });
  it("is taken from the keyboard as before", () => {
    expect(swallowedClick(0, 0)).toBe(false); // a key press gives a click of detail 0
  });
});

describe("answers of the server", () => {
  const screen: Screen = { gone: false, banner: null, review: review([card()]) };
  it("hides the section when the Mac has no map", () => {
    const { screen: next, reread } = afterError({ gone: false, banner: null, review: null }, "read", 404, "Pas de carte sur ce Mac.");
    expect(next.gone).toBe(true);
    expect(reread).toBe(false);
  });
  it("shows nothing before a first reading, except when a map does not answer", () => {
    const before: Screen = { gone: false, banner: null, review: null };
    // The component shows nothing while there is neither a review nor a message.
    for (const status of [404, 429, 500, 0]) {
      const { screen: next } = afterError(before, "read", status, "message");
      expect([next.review, next.banner], `${status}`).toEqual([null, null]);
    }
    expect(afterError(before, "read", 503, "message").screen).toEqual({ ...before, banner: "message" });
  });
  it("after a first reading, hides the section without a map and shows any other failure", () => {
    expect(afterError(screen, "read", 404, "message").screen.gone).toBe(true);
    for (const status of [429, 500, 503, 0]) {
      expect(afterError(screen, "read", status, "message").screen, `${status}`).toEqual({ ...screen, banner: "message" });
    }
  });
  it("reads the review again after an answer already given", () => {
    expect(afterError(screen, "answer", 409, "Déjà répondu.")).toEqual({ screen, reread: true });
  });
  it("keeps the card and shows the message for anything else", () => {
    for (const [call, status] of [["answer", 503], ["answer", 404], ["answer", 422], ["answer", 429], ["answer", 0]] as const) {
      const { screen: next, reread } = afterError(screen, call, status, "message");
      expect(next, `${call} ${status}`).toEqual({ ...screen, banner: "message" });
      expect(reread).toBe(false);
    }
  });
});
