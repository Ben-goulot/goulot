import { afterEach, describe, expect, it, vi } from "vitest";
import { markSeenThisSession, nextScene, SCENE_SECONDS, SCENES, seenThisSession, shouldOpen } from "./tour";

afterEach(() => vi.unstubAllGlobals());

describe("welcome tour", () => {
  it("opens only when the server allows it and not yet in this tab", () => {
    expect(shouldOpen(true, false)).toBe(true);
    expect(shouldOpen(true, true)).toBe(false);
    expect(shouldOpen(false, false)).toBe(false);
  });

  it("stops on the last scene", () => {
    expect(nextScene(0)).toBe(1);
    expect(nextScene(SCENES.length - 2)).toBe(SCENES.length - 1);
    expect(nextScene(SCENES.length - 1)).toBeNull();
  });

  it("lasts a few seconds, with short captions", () => {
    expect(SCENES.length * SCENE_SECONDS).toBeLessThanOrEqual(40);
    expect(new Set(SCENES.map((s) => s.id)).size).toBe(SCENES.length);
    for (const s of SCENES) expect(s.text.length).toBeLessThan(160);
  });

  it("remembers the tab, and survives a blocked storage", () => {
    const store = new Map<string, string>();
    vi.stubGlobal("window", { sessionStorage: { getItem: (k: string) => store.get(k) ?? null, setItem: (k: string, v: string) => store.set(k, v) } });
    expect(seenThisSession()).toBe(false);
    markSeenThisSession();
    expect(seenThisSession()).toBe(true);
    vi.stubGlobal("window", { sessionStorage: { getItem: () => { throw new Error("blocked"); }, setItem: () => { throw new Error("blocked"); } } });
    expect(seenThisSession()).toBe(false);
    expect(() => markSeenThisSession()).not.toThrow();
  });
});
