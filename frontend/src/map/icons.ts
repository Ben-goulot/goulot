// Drawings of the map icons, on a 24 × 24 square, kept within 7.5 of its centre: they sit on a disc. Attributes only,
// no style (CSP style-src 'self'). « fill » paths are filled (holes: even-odd rule), « line » paths are stroked.

export type IconName =
  | "shovel"
  | "derrick"
  | "factory"
  | "refinery"
  | "recycle"
  | "cargo-ship"
  | "plane"
  | "barge"
  | "truck"
  | "warehouse"
  | "tank"
  | "office"
  | "platform"
  | "tanker"
  | "dot";

export const GLYPH: Record<IconName, { fill: string[]; line: string[] }> = {
  shovel: { fill: ["M9.5 10.7l3.9 3.9-2.2 2.2c-1.4 1.4-3.5 1.9-5.7 1.9 0-2.2.5-4.3 1.9-5.7z"], line: ["M11.6 12.5l5.4-5.4", "M14.9 5l4.1 4.1"] },
  derrick: { fill: ["M10.6 4.6h2.8v2h-2.8z"], line: ["M11.4 6.5L8 18.6", "M12.6 6.5L16 18.6", "M6.6 18.6h10.8", "M10.4 10.4l4.2 3.9", "M13.6 10.4l-4.2 3.9"] },
  factory: {
    fill: ["M5 18.4v-7.1l4-2.6v2.6l4-2.6v2.6h1.5l.5-5.9h2.3l.7 5.9v7.1zM7.2 13.4v2h2v-2zm3.6 0v2h2v-2zm3.6 0v2h2v-2z"],
    line: [],
  },
  refinery: {
    fill: [
      "M6 18.5V9.6a2 2 0 0 1 4 0v8.9z",
      "M11.4 18.5v-6.1a1.8 1.8 0 0 1 3.6 0v6.1z",
      "M16.3 18.5V9.9h1.7v8.6z",
      "M17.1 4.2c1.5 1.5 2 2.4 2 3.3a2 2 0 0 1-4 0c0-.6.3-1 .8-1.4 0 .5.2.8.5.9.2-1 .1-1.9.7-2.8z",
    ],
    line: [],
  },
  recycle: { fill: ["M18.6 5.2v5h-5z", "M5.4 18.8v-5h5z"], line: ["M6 11.2A6.2 6.2 0 0 1 16.4 7.6", "M18 12.8A6.2 6.2 0 0 1 7.6 16.4"] },
  "cargo-ship": {
    fill: ["M4.2 14.2h15.6l-2 4.4H6.6z", "M6.4 10.5h3.1v3H6.4z", "M10.1 10.5h3.1v3h-3.1z", "M10.1 6.8h3.1v3h-3.1z", "M14.7 7.7h2.7v5.8h-2.7z"],
    line: [],
  },
  plane: {
    fill: ["M12 4c.8 0 1.35.9 1.35 2v3.7l6.15 3.7v1.8l-6.15-1.9v3.3l1.9 1.45v1.35L12 18.5l-3.25.9v-1.35l1.9-1.45v-3.3L4.5 15.2v-1.8l6.15-3.7V6c0-1.1.55-2 1.35-2z"],
    line: [],
  },
  barge: {
    fill: ["M4.8 10.9h14.4l-1.9 3.5H6.7z", "M13.3 7.4h3.5v2.8h-3.5z"],
    line: ["M5 17.5c1.17-1 2.33-1 3.5 0s2.33 1 3.5 0 2.33-1 3.5 0 2.33 1 3.5 0"],
  },
  truck: {
    fill: [
      "M4.6 7.6h8.6v7.9h-2.8a2.4 2.4 0 0 0-4.8 0h-1z",
      "M14.1 9.9h2.8l2.5 2.9v2.7h-.7a2.4 2.4 0 0 0-4.6-.7z",
      "M8 14a1.6 1.6 0 1 1 0 3.2A1.6 1.6 0 0 1 8 14z",
      "M16.3 14a1.6 1.6 0 1 1 0 3.2 1.6 1.6 0 0 1 0-3.2z",
    ],
    line: [],
  },
  warehouse: { fill: ["M4.8 9.9L12 5.4l7.2 4.5v8.7h-2.4v-6.9H7.2v6.9H4.8z", "M8.6 13h6.8v2.2H8.6z", "M8.6 16.4h6.8v2.2H8.6z"], line: [] },
  tank: {
    fill: ["M6 8.2c0-1.4 2.7-2.6 6-2.6s6 1.2 6 2.6-2.7 2.6-6 2.6-6-1.2-6-2.6z", "M6 10.4c1.2 1.1 3.5 1.7 6 1.7s4.8-.6 6-1.7v5.4c0 1.4-2.7 2.6-6 2.6s-6-1.2-6-2.6z"],
    line: [],
  },
  office: {
    fill: ["M7 5.2h10v13.4h-3.5v-3h-3v3H7zM9 7.2v1.7h1.8V7.2zm4.2 0v1.7H15V7.2zM9 10.2v1.7h1.8v-1.7zm4.2 0v1.7H15v-1.7zM9 13.1v1.5h1.8v-1.5zm4.2 0v1.5H15v-1.5z"],
    line: [],
  },
  platform: {
    fill: ["M10.8 4.2h2.4v1.7h-2.4z", "M6.4 12.6h11.2v1.9H6.4z"],
    line: [
      "M11.5 5.8L9.1 12.6", "M12.5 5.8L14.9 12.6", "M10.5 8.8l3.3 3.2", "M13.5 8.8l-3.3 3.2", "M8.4 14.6v1.6", "M15.6 14.6v1.6",
      "M5 18.2c1.17-1 2.33-1 3.5 0s2.33 1 3.5 0 2.33-1 3.5 0 2.33 1 3.5 0",
    ],
  },
  tanker: {
    fill: ["M4.2 14.2h15.6l-2 4.4H6.6z", "M8.2 13.4a2.5 2.5 0 0 1 5 0z", "M13.8 13.4a2.5 2.5 0 0 1 5 0z", "M4.9 8h2.5v5.4H4.9z"],
    line: [],
  },
  dot: { fill: ["M12 8.4a3.6 3.6 0 1 1 0 7.2 3.6 3.6 0 0 1 0-7.2z"], line: [] },
};
