// Welcome tour shown at the first visit (docs/SPEC.md, section 8, « Visite guidée »): a short animated film of the
// main features, drawn in CSS from fictitious data, with « Ne plus afficher à l'ouverture » stored by the server.

export type SceneId = "add" | "chain" | "watch" | "verdict" | "vault" | "trust";

export type Scene = { id: SceneId; title: string; text: string };

/** Seconds per scene: about 30 s for the whole film. */
export const SCENE_SECONDS = 5;

export const SCENES: Scene[] = [
  {
    id: "add",
    title: "Ajoute une matière",
    text: "Un nom ou un numéro CAS suffit. Goulot affiche le coût avant de lancer quoi que ce soit.",
  },
  {
    id: "chain",
    title: "Goulot reconstruit sa chaîne",
    text: "Matières premières, usines, ports et routes, chaque maillon avec ses sources. Tu relis, tu corriges, tu valides.",
  },
  {
    id: "watch",
    title: "Il surveille chaque maillon",
    text: "Toutes les 3 heures, il lit des sources publiques (météo, ports, usines, prix) et repère ce qui touche ta chaîne.",
  },
  {
    id: "verdict",
    title: "Un verdict clair, par matière",
    text: "Rien à signaler, Problème potentiel à X semaines, ou Anticiper stock. Le verdict est calculé par des règles fixes : l'IA ne le décide pas.",
  },
  {
    id: "vault",
    title: "Ta chaîne réelle reste chez toi",
    text: "Tes vrais fournisseurs affinent les verdicts. Ils restent chiffrés sur ce Mac, s'ouvrent avec Touch ID et ne partent jamais vers l'IA.",
  },
  {
    id: "trust",
    title: "Alertes, et des comptes à rendre",
    text: "Une alerte Telegram ou e-mail quand un verdict change. L'écran Fiabilité montre ce que valaient ses conseils passés, réussites et ratés compris.",
  },
];

const SESSION_KEY = "goulot.welcome.seen";

/** True once the tour has opened in this browser tab: a reload does not show it again. A plain flag, no data. */
export function seenThisSession(): boolean {
  try {
    return window.sessionStorage.getItem(SESSION_KEY) === "1";
  } catch {
    return false;
  }
}

export function markSeenThisSession(): void {
  try {
    window.sessionStorage.setItem(SESSION_KEY, "1");
  } catch {
    // storage blocked: the tour may show again after a reload, nothing worse
  }
}

/** The tour opens by itself when the server says so (« Ne plus afficher » not ticked) and not yet in this tab. */
export function shouldOpen(serverShow: boolean, seen: boolean): boolean {
  return serverShow && !seen;
}

/** Next scene index, or null at the end of the film (it stops on the last scene). */
export function nextScene(index: number, count: number = SCENES.length): number | null {
  return index + 1 < count ? index + 1 : null;
}

export function prefersReducedMotion(): boolean {
  try {
    return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  } catch {
    return false;
  }
}
