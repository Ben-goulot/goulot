import { useCallback, useEffect, useState } from "react";
import { api, ApiError } from "../api";
import { clip, safeHref } from "../chain/types";
import { Pv } from "./privacy";

// Legal notices of the French suppliers of Ma chaîne (docs/SPEC.md, section 11). Everything shown here comes from
// /api/private/, vault open: the explanations name the user's suppliers. Texts written by the code on the Mac; the
// court's own wording (nature, detail) is public text from the Bulletin officiel, shown as text, never as markup.

type Section = { title: string; text: string };
type Deadline = { what: string; date: string; days_left: number };
export type LegalNotice = {
  id: string;
  site_id: string;
  site: string;
  certainty: "certain" | "probable" | "possible";
  how: string;
  kind: string;
  kind_label: string;
  headline: string;
  published: string;
  judgment_date: string | null;
  name: string;
  siren: string;
  city: string;
  tribunal: string;
  nature: string;
  detail: string;
  url: string;
  sections: Section[];
  actions: string[];
  deadlines: Deadline[];
  verdict_note: string;
  counts: boolean;
  history: { id: string; date: string; label: string; nature: string; url: string }[];
  disclaimer: string;
};
type Reach = { sites: number; with_siren: number; others: number; days_read: number; first_day: string | null; last_day: string | null };
type Overview = { notices: LegalNotice[]; reach: Reach };

const SERIOUS = new Set(["liquidation", "plan_failed", "closed", "receivership", "sale"]);
const frDate = (iso: string) => new Date(`${iso}T12:00:00`).toLocaleDateString("fr-FR", { day: "numeric", month: "long", year: "numeric" });

function reachText(r: Reach): string {
  if (r.sites === 0) return "Aucun site français dans Ma chaîne : le Bulletin officiel ne couvre que les entreprises françaises.";
  const bulletin = r.days_read > 0 && r.first_day ? `bulletin lu depuis le ${frDate(r.first_day)}` : "bulletin pas encore lu";
  const siren = r.with_siren === r.sites ? "tous avec leur numéro SIREN" : `${r.with_siren} avec leur numéro SIREN : ajoute-le aux autres pour une reconnaissance certaine`;
  return `${r.sites} site${r.sites > 1 ? "s" : ""} français suivi${r.sites > 1 ? "s" : ""} (${siren}) ; ${bulletin}.`;
}

/** One notice, explained: what happened, what it means, what it changes for the user, what they can do and by when. */
function NoticeCard(props: { n: LegalNotice; busy: boolean; onDecide: (n: LegalNotice, decision: "mine" | "not_mine") => void }) {
  const n = props.n;
  const [open, setOpen] = useState(n.certainty !== "possible");
  const href = safeHref(n.url);
  return (
    <div className={`card legal ${SERIOUS.has(n.kind) ? "serious" : ""}`}>
      <div className="row spread">
        <p>
          <strong>
            <Pv>{clip(n.headline, 160)}</Pv>
          </strong>
          <br />
          <span className="muted small">
            <Pv>
              Ton site « {clip(n.site, 80)} » · {n.how} · jugement du {frDate(n.judgment_date ?? n.published)}
            </Pv>
          </span>
        </p>
        <button className="tab" onClick={() => setOpen(!open)} aria-expanded={open}>
          {open ? "Replier" : "Lire l'explication"}
        </button>
      </div>
      {open && (
        <>
          {n.sections.map((s) => (
            <div key={s.title}>
              <p className="eyebrow">{s.title}</p>
              <p>
                <Pv>{clip(s.text, 1200)}</Pv>
              </p>
            </div>
          ))}
          {n.actions.length > 0 && (
            <>
              <p className="eyebrow">Ce que tu peux faire</p>
              <ol>
                {n.actions.map((a) => (
                  <li key={a}>
                    <Pv>{clip(a, 500)}</Pv>
                  </li>
                ))}
              </ol>
            </>
          )}
          {n.deadlines.length > 0 && (
            <ul className="plain">
              {n.deadlines.map((d) => (
                <li key={d.what} className={d.days_left < 0 ? "muted" : d.days_left <= 21 ? "warn" : undefined}>
                  {d.days_left < 0 ? "Délai passé" : `Encore ${d.days_left} jour${d.days_left > 1 ? "s" : ""}`} · {frDate(d.date)} · {clip(d.what, 200)}
                </li>
              ))}
            </ul>
          )}
          <p className={n.counts ? undefined : "muted"}>
            <Pv>{clip(n.verdict_note, 400)}</Pv>
          </p>
          {n.certainty !== "certain" && (
            <div className="row">
              <button disabled={props.busy || !n.siren} title={n.siren ? undefined : "Cette annonce ne donne pas de numéro SIREN."} onClick={() => props.onDecide(n, "mine")}>
                C'est mon fournisseur
              </button>
              <button disabled={props.busy} onClick={() => props.onDecide(n, "not_mine")}>
                Ce n'est pas lui
              </button>
            </div>
          )}
          <details>
            <summary className="muted small">Texte de l'annonce</summary>
            <p className="small">
              {clip(n.nature, 300)}
              {n.detail ? ` — ${clip(n.detail, 600)}` : ""}
            </p>
            <p className="muted small">
              {clip(n.tribunal, 120)} · paru le {frDate(n.published)}
              {n.siren ? ` · SIREN ${n.siren}` : ""}{" "}
              {href && (
                <a href={href} target="_blank" rel="noopener noreferrer" className="source">
                  Voir l'annonce au BODACC
                </a>
              )}
            </p>
            {n.history.length > 0 && (
              <ul className="plain small">
                {n.history.map((h) => (
                  <li key={h.id} className="muted">
                    {frDate(h.date)} · {h.label} · {clip(h.nature, 160)}
                  </li>
                ))}
              </ul>
            )}
          </details>
          <p className="muted small">{n.disclaimer}</p>
        </>
      )}
    </div>
  );
}

export function LegalNotices(props: { materialId: string; onChanged: () => void }) {
  const base = `/api/private/materials/${props.materialId}/legal`;
  const [data, setData] = useState<Overview | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setData(await api.get<Overview>(base));
    } catch (e) {
      setMessage(e instanceof ApiError ? e.message : "Annonces légales indisponibles.");
    }
  }, [base]);
  useEffect(() => {
    void load();
  }, [load]);

  const decide = async (n: LegalNotice, decision: "mine" | "not_mine") => {
    setBusy(true);
    try {
      await api.post(`${base}/${encodeURIComponent(n.id)}`, { site_id: n.site_id, decision });
      setMessage(decision === "mine" ? "Numéro SIREN ajouté à ton site : l'annonce compte désormais dans ton verdict." : "Annonce écartée pour ce site.");
      await load();
      props.onChanged();
    } catch (e) {
      setMessage(e instanceof ApiError ? e.message : "Erreur.");
    } finally {
      setBusy(false);
    }
  };

  if (!data) return message ? <p className="muted">{message}</p> : null;
  return (
    <div className="card">
      <p className="eyebrow">Annonces légales de tes fournisseurs</p>
      <p className="muted small">{reachText(data.reach)}</p>
      {message && <p className="muted">{message}</p>}
      {data.notices.length === 0 ? (
        <p className="muted">Aucune procédure collective publiée depuis un an pour tes fournisseurs français.</p>
      ) : (
        data.notices.map((n) => <NoticeCard key={`${n.site_id}-${n.id}`} n={n} busy={busy} onDecide={decide} />)
      )}
    </div>
  );
}
