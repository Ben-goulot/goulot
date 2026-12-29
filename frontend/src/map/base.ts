// What every MapLibre map of the screens starts from. The worker is served by Goulot itself (worker-src 'self'); tiles
// and style come from OpenFreeMap, the only external host of the CSP (img-src, connect-src).

import * as maplibregl from "maplibre-gl";
import "maplibre-gl/dist/maplibre-gl.css";
import workerUrl from "maplibre-gl/dist/maplibre-gl-worker.mjs?url";

maplibregl.setWorkerUrl(workerUrl);
export const TILE_STYLE = "https://tiles.openfreemap.org/styles/positron";
