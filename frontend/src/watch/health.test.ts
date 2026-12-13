import { expect, it } from "vitest";
import { ago, stateText, weekText, type SourceHealth } from "./health";

const now = new Date("2026-12-21T10:00:00Z");
const src = (state: SourceHealth["state"], since: string | null, last_ok = since): SourceHealth =>
  ({ id: "x", name: "X", state, since, last_ok });

it("words each state in French", () => {
  expect(stateText(src("ok", "2026-12-21T08:00:00Z"), now)).toBe("répond (dernier succès il y a 2 h)");
  expect(stateText(src("retrying", null), now)).toBe("dernier essai raté, nouvel essai au prochain passage");
  expect(stateText(src("retrying", "2026-12-18T10:00:00Z"), now))
    .toBe("dernier essai raté, nouvel essai au prochain passage (dernier succès il y a 3 jours)");
  expect(stateText(src("silent", "2026-12-12T10:00:00Z"), now)).toBe("ne répond plus depuis 9 jours");
  expect(stateText(src("silent", "2026-12-20T09:00:00Z"), now)).toBe("ne répond plus depuis 1 jour");
  expect(stateText(src("missing_key", null), now))
    .toBe("clé à enregistrer : lance « ./bin/goulot setup » dans le Terminal");
});

it("says how long ago", () => {
  expect(ago("2026-12-21T09:30:00Z", now)).toBe("il y a moins d'une heure");
  expect(ago("2026-12-20T09:00:00Z", now)).toBe("il y a 25 h");
  expect(ago("2026-12-19T09:00:00Z", now)).toBe("il y a 2 jours");
});

it("words the week", () => {
  expect(weekText({ ok: 56, total: 58 })).toBe("Veille réussie à 96 % des passages de ces 7 derniers jours (56 sur 58).");
  expect(weekText({ ok: 0, total: 0 })).toBe("Aucun passage de veille ces 7 derniers jours : le Mac était éteint ou endormi.");
});
