// Small line icons, inline SVG with attributes only (CSP style-src 'self': no style attribute). Decorative: the
// button or text next to each icon carries the meaning, so every icon is aria-hidden.

export type IconName =
  | "lock"
  | "unlock"
  | "eye-off"
  | "help"
  | "plus"
  | "play"
  | "pause"
  | "prev"
  | "next"
  | "close"
  | "fingerprint"
  | "bell"
  | "spark";

const PATHS: Record<IconName, string[]> = {
  lock: ["M7 11V8a5 5 0 0 1 10 0v3", "M5 11h14v10H5z"],
  unlock: ["M7 11V8a5 5 0 0 1 9.6-2", "M5 11h14v10H5z"],
  "eye-off": ["M3 3l18 18", "M10.6 6.2A9.8 9.8 0 0 1 12 6c5 0 9 6 9 6a17 17 0 0 1-2.6 3.2", "M6.6 7.6C4.4 9.2 3 12 3 12s4 6 9 6a8.6 8.6 0 0 0 4-1", "M9.9 9.9a3 3 0 0 0 4.2 4.2"],
  help: ["M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18z", "M9.5 9a2.5 2.5 0 1 1 3.5 2.3c-.7.3-1 .9-1 1.7", "M12 17h.01"],
  plus: ["M12 5v14", "M5 12h14"],
  play: ["M8 5v14l11-7z"],
  pause: ["M8 5v14", "M16 5v14"],
  prev: ["M15 18l-6-6 6-6"],
  next: ["M9 18l6-6-6-6"],
  close: ["M6 6l12 12", "M18 6L6 18"],
  fingerprint: ["M12 11v3a8 8 0 0 1-1.5 4.7", "M8.5 7.6A5 5 0 0 1 17 11v2", "M7 11a5 5 0 0 1 .3-1.7", "M15 14.5a12 12 0 0 1-1.3 5", "M9 14a10 10 0 0 1-1.6 3.6", "M5.2 7A8 8 0 0 1 19.6 9", "M20 13v-1.5"],
  bell: ["M6 8a6 6 0 0 1 12 0c0 7 3 8 3 8H3s3-1 3-8", "M10.3 20a1.9 1.9 0 0 0 3.4 0"],
  spark: ["M12 3v4", "M12 17v4", "M3 12h4", "M17 12h4", "M5.6 5.6l2.8 2.8", "M15.6 15.6l2.8 2.8", "M5.6 18.4l2.8-2.8", "M15.6 8.4l2.8-2.8"],
};

export function Icon(props: { name: IconName; size?: number; className?: string }) {
  const size = props.size ?? 18;
  const filled = props.name === "play";
  return (
    <svg
      className={props.className ? `icon ${props.className}` : "icon"}
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill={filled ? "currentColor" : "none"}
      stroke="currentColor"
      strokeWidth="1.8"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
    >
      {PATHS[props.name].map((d) => (
        <path key={d} d={d} />
      ))}
    </svg>
  );
}

/** Goulot's mark: a bottleneck, two flows narrowing through a neck. */
export function Logo(props: { size?: number }) {
  const size = props.size ?? 26;
  return (
    <svg className="logo" width={size} height={size} viewBox="0 0 32 32" aria-hidden="true" focusable="false">
      <rect x="1" y="1" width="30" height="30" rx="8" className="logo-bg" />
      <path d="M6 8.5C12 8.5 12 13 16 13S20 8.5 26 8.5" className="logo-line" />
      <path d="M6 23.5C12 23.5 12 19 16 19S20 23.5 26 23.5" className="logo-line" />
      <circle cx="16" cy="16" r="1.9" className="logo-dot" />
    </svg>
  );
}
