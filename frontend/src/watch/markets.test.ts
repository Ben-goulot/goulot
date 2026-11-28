import { describe, expect, it } from "vitest";
import { greeting, headline, summarize } from "./Markets";

describe("home summary", () => {
  const row = (status: string, verdict?: "ras" | "pot" | "ant" | "unverified") =>
    ({ status, verdict: verdict ? ({ verdict } as never) : null }) as never;

  it("counts verdicts, chains to validate as pending", () => {
    const c = summarize([row("validated", "ant"), row("validated", "ras"), row("draft"), row("validated"), row("validated", "unverified")]);
    expect(c).toEqual({ ant: 1, pot: 0, ras: 1, unverified: 1, pending: 2 });
  });

  it("says the most urgent first, with French plurals", () => {
    expect(headline(0, summarize([]))).toMatch(/ajouter une matière/);
    expect(headline(3, summarize([row("validated", "ant"), row("validated", "ant"), row("validated", "pot")]))).toBe(
      "3 matières suivies · 2 demandent d'anticiper du stock.",
    );
    expect(headline(1, summarize([row("validated", "pot")]))).toBe("1 matière suivie · 1 à surveiller, tu as le temps de te couvrir.");
    expect(headline(1, summarize([row("validated", "ras")]))).toBe("1 matière suivie · rien à signaler pour l'instant.");
    expect(headline(1, summarize([row("draft")]))).toMatch(/premiers verdicts/);
  });

  it("greets by the hour", () => {
    expect(greeting(new Date(2026, 10, 28, 9))).toBe("Bonjour");
    expect(greeting(new Date(2026, 10, 28, 20))).toBe("Bonsoir");
  });
});
