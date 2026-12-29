// The drawing of a site: its icon on a disc, shared by the map of a chain and the review of the world map. SVG nodes
// set attribute by attribute (CSP: no inline style, no HTML built from data).

import { GLYPH } from "./icons";
import { KIND, OUTLINE, type SiteKind } from "./style";

const SVG = "http://www.w3.org/2000/svg";

export function svgNode(tag: string, attributes: Record<string, string>): SVGElement {
  const el = document.createElementNS(SVG, tag);
  for (const [name, value] of Object.entries(attributes)) el.setAttribute(name, value);
  return el;
}

/** The disc under a site's icon. */
function disc(fill: string, stroke: string, width: number, dashed: boolean): SVGElement {
  const svg = svgNode("svg", { viewBox: "-2 -2 28 28", width: "28", height: "28", "aria-hidden": "true" });
  const circle = svgNode("circle", { cx: "12", cy: "12", r: String(13.9 - width / 2), fill, stroke, "stroke-width": String(width) });
  if (dashed) circle.setAttribute("stroke-dasharray", "3.4 2.2");
  svg.appendChild(circle);
  return svg;
}

/** The icon of a kind of site: on a white, dashed disc when the place is approximate, thick black outline for Ma chaîne. */
export function siteDisc(kind: SiteKind, approximate: boolean, mine: boolean): SVGElement {
  const look = KIND[kind];
  const ink = approximate ? OUTLINE : look.ink;
  const svg = approximate ? disc("#FFFFFF", look.color, 2.2, true) : disc(look.color, mine ? "#000000" : OUTLINE, mine ? 3 : 1.5, false);
  for (const d of GLYPH[look.icon].fill) svg.appendChild(svgNode("path", { d, fill: ink, "fill-rule": "evenodd" }));
  for (const d of GLYPH[look.icon].line) {
    svg.appendChild(svgNode("path", { d, fill: "none", stroke: ink, "stroke-width": "1.9", "stroke-linecap": "round", "stroke-linejoin": "round" }));
  }
  return svg;
}
