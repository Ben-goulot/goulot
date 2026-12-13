// « Santé de la veille » (design of 13 December 2026, step 0): the state of each source, in French words.
// The data comes from GET /api/watch/health; a source is shown under its readable name, never its id.

export type SourceState = "ok" | "retrying" | "silent" | "missing_key";
export type SourceHealth = { id: string; name: string; state: SourceState; since: string | null; last_ok: string | null };
export type FamilyHealth = { family: string; label: string; sources: SourceHealth[] };
export type WatchHealth = {
  verified: boolean;
  last_ok_cycle: string | null;
  week: { ok: number; total: number };
  families: FamilyHealth[];
};

const HOUR = 3_600_000;
const hoursSince = (iso: string, now: Date) => Math.floor((now.getTime() - new Date(iso).getTime()) / HOUR);

export function ago(iso: string, now: Date): string {
  const hours = hoursSince(iso, now);
  if (hours < 1) return "il y a moins d'une heure";
  if (hours < 48) return `il y a ${hours} h`;
  return `il y a ${Math.floor(hours / 24)} jours`;
}

export function stateText(s: SourceHealth, now: Date): string {
  switch (s.state) {
    case "ok":
      return s.last_ok ? `répond (dernier succès ${ago(s.last_ok, now)})` : "répond";
    case "retrying": {
      const base = "dernier essai raté, nouvel essai au prochain passage";
      return s.last_ok ? `${base} (dernier succès ${ago(s.last_ok, now)})` : base;
    }
    case "silent": {
      if (!s.since) return "ne répond plus";
      const days = Math.max(1, Math.floor(hoursSince(s.since, now) / 24));
      return `ne répond plus depuis ${days} jour${days > 1 ? "s" : ""}`;
    }
    case "missing_key":
      return "clé à enregistrer : lance « ./bin/goulot setup » dans le Terminal";
  }
}

export function weekText(w: { ok: number; total: number }): string {
  if (w.total === 0) return "Aucun passage de veille ces 7 derniers jours : le Mac était éteint ou endormi.";
  return `Veille réussie à ${Math.floor((100 * w.ok) / w.total)} % des passages de ces 7 derniers jours (${w.ok} sur ${w.total}).`;
}
