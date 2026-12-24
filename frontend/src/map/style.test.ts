import { afterEach, describe, expect, it, vi } from "vitest";
import { GLYPH } from "./icons";
import { counts, countryOpacity, EVENT_LOOK, eventSpot, KIND, kindLabel, kindOf, kindsShown, LEGEND, LEVEL, loadHidden, ROLE_KIND, saveHidden, siteLevel, VERMILION } from "./style";

/** WCAG contrast ratio of two #RRGGBB colors. */
function contrast(a: string, b: string): number {
  const [x, y] = [a, b].map((hex) => {
    const [r, g, bl] = [1, 3, 5].map((i) => {
      const c = parseInt(hex.slice(i, i + 2), 16) / 255;
      return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * bl;
  });
  return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05);
}

describe("map conventions", () => {
  it("gives every kind of site its own icon, so color is never the only code", () => {
    const icons = Object.values(KIND).map((k) => k.icon);
    expect(new Set(icons).size).toBe(icons.length);
    expect(new Set(icons.map((i) => JSON.stringify(GLYPH[i]))).size).toBe(icons.length);
    expect(Object.values(KIND).every((k) => k.color !== VERMILION)).toBe(true); // vermilion is for alerts
  });
  it("keeps every icon readable on its disc", () => {
    for (const [kind, look] of Object.entries(KIND)) expect(contrast(look.color, look.ink), kind).toBeGreaterThanOrEqual(3);
  });
  it("knows an airport, a refinery, a well and a depot by their name", () => {
    expect(kindOf({ node_type: "port", name: "Aéroport de Francfort" })).toBe("airport");
    expect(kindOf({ node_type: "other", name: "Incheon International Airport" })).toBe("airport");
    expect(kindOf({ node_type: "plant", name: "Raffinerie de Port Arthur" })).toBe("refinery");
    expect(kindOf({ node_type: "mine", name: "South Pars", product: "Gaz naturel" })).toBe("well");
    expect(kindOf({ node_type: "mine", name: "Champ pétrolier de Ghawar" })).toBe("well");
    expect(kindOf({ node_type: "distributor", name: "Stockage souterrain de Mont Belvieu" })).toBe("storage");
  });
  it("takes no site for another kind", () => {
    expect(kindOf({ node_type: "port", name: "Port d'Anvers", product: "Gaz naturel" })).toBe("port");
    expect(kindOf({ node_type: "mine", name: "Greenbushes", product: "Spodumène" })).toBe("mine");
    expect(kindOf({ node_type: "mine", name: "Mine d'argile de Toilsworth", product: "Bauxite" })).toBe("mine"); // « oil » inside a word
    expect(kindOf({ node_type: "plant", name: "Usine proche de l'aéroport" })).toBe("plant");
    expect(kindOf({ node_type: "chokepoint", name: "Détroit d'Ormuz" })).toBe("passage");
    expect(kindOf({ node_type: "waterway", name: "Rhin" })).toBe("passage");
    expect(kindOf({ node_type: "something new", name: "?" })).toBe("other");
  });
  it("names the kind in the preview, and keeps the chain's own word otherwise", () => {
    expect(kindLabel({ node_type: "other", name: "Aéroport de Liège" })).toBe("Aéroport");
    expect(kindLabel({ node_type: "company", name: "Exemple SA" })).toBe("Producteur");
  });
  it("shows in the legend the icons of the map, or the usual one when there is none", () => {
    const nodes = [{ node_type: "port", name: "Port d'Anvers" }, { node_type: "other", name: "Aéroport de Liège" }];
    expect(kindsShown("port", nodes)).toEqual(["port", "airport"]);
    expect(kindsShown("mine", nodes)).toEqual(["mine"]);
    expect(kindsShown("flow", nodes)).toEqual([]);
  });
  it("gives every role of Ma chaîne an icon", () => {
    expect(Object.values(ROLE_KIND).every((k) => k in KIND)).toBe(true);
    expect(ROLE_KIND.warehouse).toBe("warehouse");
  });
  it("tells event states apart without color", () => {
    expect(EVENT_LOOK.ongoing.filled).toBe(true);
    expect(EVENT_LOOK.preparing.filled || !EVENT_LOOK.preparing.dashed).toBe(false);
    expect(EVENT_LOOK.ended.dashed).toBe(false);
  });
  it("rings a site with the worst event that touches it: linked to it, or by its alert zone", () => {
    const events = [
      { id: "E1", node_keys: ["plant_a", "plant_b"], level: "worrying" as const },
      { id: "E2", node_keys: ["plant_b"], level: "serious" as const },
      { id: "E3", node_keys: ["plant_c"], level: "" as const },
    ];
    const zones = [{ id: "event:E2:own", event_id: "E2" }, { id: "strait:x", event_id: null }];
    const level = (node_key: string, exposed_by: string[] = []) => siteLevel({ node_key, exposed_by }, events, zones);
    expect(level("plant_a")).toBe("worrying");
    expect(level("plant_b")).toBe("serious");
    expect(level("plant_c")).toBe("");
    expect(level("plant_d", ["event:E2:own"])).toBe("serious"); // inside the zone, not named by the event
    expect(level("plant_a", ["event:E2:own"])).toBe("serious");
    expect(level("plant_d", ["strait:x"])).toBe(""); // a world hot spot has no severity: its dashed outline stays
    expect(level("plant_d", ["event:unknown:own"])).toBe("");
  });
  it("draws no event where the ring of its site already tells it", () => {
    const sites = [{ node_key: "plant_a", lat: 47.2, lon: 1.2 }, { node_key: "port_b", lat: 52.4, lon: 4.1 }];
    const spot = (lat: number, lon: number, node_keys: string[], level: "serious" | "worrying" | "") => eventSpot({ lat, lon, node_keys, level }, sites);
    expect(spot(47.2, 1.2, ["plant_a"], "serious")).toBe("ring");
    expect(spot(47.2, 1.2, ["plant_a"], "")).toBe("corner"); // a minor event has no ring: a dot at the corner of the icon
    expect(spot(52.4, 4.1, ["plant_a"], "serious")).toBe("corner"); // on a site it does not touch: that ring would not tell it
    expect(spot(41.2, 14.2, ["plant_a"], "serious")).toBe("alone"); // it has its own position
    expect(eventSpot({ lat: 47.2, lon: 1.2, node_keys: ["plant_a"], level: "serious" }, [])).toBe("alone"); // its site is hidden
  });
  it("says the level in words, since red and orange look alike to some", () => {
    expect(LEVEL.serious).toBe("grave");
    expect(LEVEL.worrying).toBe("préoccupant");
  });
  it("counts each legend entry", () => {
    const c = counts([{ node_type: "plant" }, { node_type: "chokepoint" }, { node_type: "waterway" }, { node_type: "other", name: "Aéroport de Liège" }, { node_type: "material" }], { flow: 3 });
    expect(c.plant).toBe(1);
    expect(c.port).toBe(1); // airports follow the same box as ports
    expect(c.passage).toBe(2);
    expect(c.flow).toBe(3);
    expect(Object.keys(c)).toHaveLength(LEGEND.length);
  });
  it("shades countries by world share", () => {
    expect(countryOpacity(40, 40)).toBe(0.55);
    expect(countryOpacity(0, 40)).toBe(0.12);
    expect(countryOpacity(5, 0)).toBe(0.12);
  });
  afterEach(() => vi.unstubAllGlobals());
  it("keeps legend choices when storage works, and survives when it does not", () => {
    const store = new Map<string, string>();
    vi.stubGlobal("window", { localStorage: { getItem: (k: string) => store.get(k) ?? null, setItem: (k: string, v: string) => store.set(k, v) } });
    saveHidden(new Set(["flow", "zone"]));
    expect([...loadHidden()].sort()).toEqual(["flow", "zone"]);
    store.set("goulot.map.hidden", "{broken");
    expect(loadHidden().size).toBe(0);
    vi.stubGlobal("window", { localStorage: { getItem: () => { throw new Error("blocked"); }, setItem: () => { throw new Error("blocked"); } } });
    expect(() => saveHidden(new Set(["flow"]))).not.toThrow();
    expect(loadHidden().size).toBe(0);
  });
});
