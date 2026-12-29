import { useCallback, useEffect, useMemo, useState } from "react";
import { api, ApiError } from "../api";
import { clip } from "../chain/types";
import { PersonalCard } from "../private/PersonalCard";
import { Analyst } from "./Analyst";
import { Comparables } from "./Comparables";
import { DeleteMaterial, setWatched } from "./Lifecycle";
import { ChainMap, type MapData } from "../map/ChainMap";
import { Pressure } from "./Markets";
import { changePct, defaultRange, RANGES, slicePoints, usableRanges, weeksRange, type EventMark, type RangeKey } from "./chartView";
import { PriceChart } from "./PriceChart";
import { Situation } from "./Situation";
import { RANK_LABEL, signed, unitLabel, type Sheet as SheetData, type SheetEvent } from "./types";

const SOURCES = [
  ["fred", "FRED"],
  ["bls_ppi", "BLS (indice)"],
  ["eurostat", "Eurostat (indice)"],
  ["yahoo_chart", "Yahoo (dépannage)"],
  ["stooq", "Stooq (dépannage)"],
];
const ROLES = [
  ["direct", "cotation de la matière"],
  ["official", "prix officiel"],
  ["index", "indice de famille"],
  ["input", "série d'un intrant"],
];

export function Sheet(props: {
  materialId: string;
  onChain: () => void;
  onReliability: () => void;
  onCases: () => void;
  onBack: () => void;
}) {
  const [data, setData] = useState<SheetData | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [form, setForm] = useState({ source: "fred", code: "", role: "direct", name: "" });
  const [map, setMap] = useState<MapData | null>(null);
  const [rangeKey, setRangeKey] = useState<RangeKey | null>(null);

  const load = useCallback(async () => {
    try {
      setData(await api.get<SheetData>(`/api/materials/${props.materialId}/sheet`));
      setMap(await api.get<MapData>(`/api/materials/${props.materialId}/map`));
    } catch (e) {
      setMessage(e instanceof ApiError ? e.message : "Erreur.");
    }
  }, [props.materialId]);

  useEffect(() => {
    void load();
  }, [load]);

  const marks = useMemo<EventMark[]>(() => {
    const retained = new Set(data?.verdict?.event_ids ?? []);
    return (data?.events ?? []).map((e) => ({ day: e.first_seen.slice(0, 10), letter: e.letter, title: e.title, retained: retained.has(e.id) }));
  }, [data]);
  const allPoints = data?.series?.points;
  const ranges = useMemo(() => usableRanges(allPoints ?? []), [allPoints]);
  const range = RANGES.find((r) => r.key === rangeKey && ranges.includes(r)) ?? defaultRange(allPoints ?? []);
  const points = useMemo(() => (allPoints && range ? slicePoints(allPoints, range.days) : allPoints ?? []), [allPoints, range]);
  const change = changePct(points);

  if (!data) return <section className="panel">{message ?? "Chargement…"}</section>;
  const v = data.verdict;

  const addLink = async () => {
    try {
      await api.post(`/api/materials/${props.materialId}/links`, form);
      setForm({ ...form, code: "", name: "" });
      setMessage("Série ajoutée : elle sera téléchargée au prochain cycle de veille.");
      await load();
    } catch (e) {
      setMessage(e instanceof ApiError ? e.message : "Erreur.");
    }
  };

  const validate = async (instrument: string) => {
    await api.post(`/api/materials/${props.materialId}/links/${encodeURIComponent(instrument)}/validate`);
    await load();
  };

  // What weighs first (behind the verdict, confirmed, serious or analysed), the weak signals folded.
  const retainedIds = new Set(v?.event_ids ?? []);
  const isKey = (e: SheetEvent) =>
    retainedIds.has(e.id) || e.confirmation === "confirmed" || (e.severity_hint ?? 0) >= 2 || e.impact !== null;
  const keyEvents = data.events.filter(isKey);
  const weakEvents = data.events.filter((e) => !isKey(e));
  const eventItem = (e: SheetEvent) => (
    <li key={e.id}>
      <button className={selected === e.id ? "event selected" : "event"} onClick={() => setSelected(e.id)}>
        <span className={`letter ${e.status}`}>{e.letter}</span>
        <span className="event-body">
          <strong>{clip(e.title, 140)}</strong>
          {e.why && <span className="event-why">Lien avec la matière : {clip(e.why, 160)}</span>}
          <span className="muted">
            {e.place ? `${clip(e.place, 60)} · ` : ""}
            {e.status_label} · {e.lineages} source{e.lineages > 1 ? "s" : ""} indépendante{e.lineages > 1 ? "s" : ""}
            {retainedIds.has(e.id) ? " · retenu pour le verdict" : ""}
          </span>
          {e.impact && (
            <span className="mono">
              {signed(e.impact.p10)} à {signed(e.impact.p90)} {e.impact.unit === "percent" ? "%" : "unités"} sous 20 séances · probabilité{" "}
              {(e.impact.probability * 100).toFixed(0)} %
            </span>
          )}
          {e.publishers.length > 0 && <span className="muted small">{e.publishers.join(", ")}</span>}
        </span>
      </button>
    </li>
  );

  return (
    <div className="sheet">
      <header className="sheet-head">
        <button className="tab" onClick={props.onBack}>
          ← Marchés
        </button>
        <h2>{clip(data.material.name, 80)}</h2>
        <span className="mono muted">CAS {data.material.cas}</span>
        <button className="tab" onClick={props.onChain}>
          Voir la chaîne
        </button>
        <span className={data.freshness.verified ? "muted" : "warn"}>
          {data.freshness.last_ok_cycle ? `Vérifié le ${new Date(data.freshness.last_ok_cycle).toLocaleString("fr-FR")}` : "Jamais vérifié"}
        </span>
        {v?.break_in ? <span className="badge neutral">rodage</span> : null}
      </header>
      {message && <p className="banner">{message}</p>}

      <div className="sheet-grid">
        <section className="panel">
          <div className="row spread">
            <h3 className="title">{data.series ? `${clip(data.series.name, 60)} · ${RANK_LABEL[data.series.rank]}` : "Aucune série de prix"}</h3>
            {data.series && range && <span className={`mono ${(change ?? 0) >= 0 ? "up" : "down"}`}>{signed(change)} % {range.phrase}</span>}
          </div>
          {data.series ? (
            <>
              {ranges.length > 1 && (
                <div className="range-buttons" role="group" aria-label="Période du graphique">
                  {ranges.map((r) => (
                    <button key={r.key} className={r.key === range?.key ? "tab active" : "tab"} aria-pressed={r.key === range?.key} onClick={() => setRangeKey(r.key)}>
                      {r.label}
                    </button>
                  ))}
                </div>
              )}
              <PriceChart points={points} source={data.series.source} unit={data.series.unit} events={marks} />
            </>
          ) : (
            <p className="muted">Ajoute ou valide une série ci-dessous ; sans série, la pression de prix reste affichée, sans pourcentage.</p>
          )}
          {data.margin && (
            <p className="muted">
              Marge sur les intrants (indice) :{" "}
              <span className={data.margin.trend === "up" ? "up" : data.margin.trend === "down" ? "down" : ""}>
                {data.margin.trend === "up" ? "s'élargit" : data.margin.trend === "down" ? "se resserre" : "stable"} ({signed(data.margin.change_pct_20)} % sur
                20 séances)
              </span>
              {data.margin.trend === "up" ? " : tension propre à la matière." : data.margin.trend === "flat" ? " : une hausse serait une poussée des coûts." : "."}
            </p>
          )}
        </section>

        <section className="panel verdict-panel">
          <p className="eyebrow">Verdict</p>
          {v ? (
            <>
              <div className={`verdict-card ${v.verdict}`}>
                <p className="verdict-title">{v.label}</p>
                {v.x_low !== null && v.x_high !== null && v.verdict !== "ras" && v.verdict !== "unverified" && (
                  <p className="verdict-when">Impact attendu {weeksRange(v.x_low, v.x_high)}</p>
                )}
              </div>
              <p>
                Pression de prix : <Pressure value={v.pressure} label={v.pressure_label} />
              </p>
              <p>{clip(v.explanation)}</p>
              {v.rules_only ? <p className="warn">Estimation sans IA (plafond de veille atteint).</p> : null}
            </>
          ) : (
            <p className="muted">Pas encore de verdict : il apparaît après le premier cycle de veille.</p>
          )}
          {v && (v.verdict === "ant" || v.verdict === "pot") && data.situation.length === 0 && (
            <p className="warn">L'événement à l'origine de ce verdict n'est plus retenu. Le verdict sera recalculé au prochain cycle de veille : ne t'y fie pas d'ici là.</p>
          )}
          <button className="tab" onClick={props.onReliability}>
            Fiabilité de cette matière
          </button>
        </section>
      </div>

      <Analyst reading={data.analyst} events={data.events} onSelect={setSelected} />

      {data.situation.length > 0 && (
        <section className="panel">
          <Situation events={data.situation} onSelect={setSelected} />
        </section>
      )}

      <PersonalCard materialId={props.materialId} locked={data.personal} onChain={props.onChain} />

      {data.upcoming.length > 0 && (
        <section className="panel band">
          <p className="eyebrow">Goulots en préparation</p>
          <ul className="plain inline">
            {data.upcoming.map((u, i) => (
              <li key={i}>
                <span className="mono">{u.date}</span> {clip(u.what, 120)} <span className="muted">({u.source})</span>
              </li>
            ))}
          </ul>
        </section>
      )}

      <div className="sheet-grid">
        <section className="panel">
          <p className="eyebrow">Événements</p>
          {data.events.length === 0 ? (
            <p className="muted">Aucun événement sur la chaîne ces 60 derniers jours.</p>
          ) : (
            <>
              {keyEvents.length === 0 ? (
                <p className="muted">Aucun événement confirmé ni retenu pour le verdict : seulement des signaux faibles.</p>
              ) : (
                <ul className="plain events">{keyEvents.map(eventItem)}</ul>
              )}
              {weakEvents.length > 0 && (
                <details className="fold">
                  <summary>
                    Signaux faibles ({weakEvents.length}) : une seule source, non confirmés
                  </summary>
                  <ul className="plain events">{weakEvents.map(eventItem)}</ul>
                </details>
              )}
            </>
          )}
        </section>
        <section className="panel">
          {map ? <ChainMap data={map} selectedEvent={selected} onEvent={setSelected} onShowInGraph={() => props.onChain()} /> : <p className="muted">Carte en cours de chargement…</p>}
        </section>
      </div>

      <Comparables eventId={selected ?? data.events.find((e) => e.status === "ongoing")?.id ?? data.events[0]?.id ?? null} onLibrary={props.onCases} />

      <section className="panel">
        <p className="eyebrow">Séries de prix liées</p>
        <ul className="plain">
          {data.links.map((l) => (
            <li key={`${l.instrument_id}-${l.role}`} className="row">
              <span>
                {clip(l.name, 80)}
                {l.computed_on.length > 0 && <span className="muted small"> · calculé sur {clip(l.computed_on.join(" ; "), 160)}</span>}
              </span>
              <span className="muted">
                {l.role === "factor" ? "facteur de marché" : RANK_LABEL[l.rank]} · {l.validated ? "validée" : "proposée, à valider"} ·{" "}
                {l.points > 0 && l.first_point ? (
                  `${l.points} points depuis le ${l.first_point.slice(0, 10)}${l.unit ? `, en ${unitLabel(l)}` : ""}`
                ) : (
                  <span className="warn">vide : {l.status || "pas encore demandée"}</span>
                )}
              </span>
              {!l.validated && <button onClick={() => validate(l.instrument_id)}>Valider</button>}
            </li>
          ))}
        </ul>
        <div className="form inline-form">
          <select value={form.source} onChange={(e) => setForm({ ...form, source: e.target.value })} aria-label="Source">
            {SOURCES.map(([k, label]) => (
              <option key={k} value={k}>
                {label}
              </option>
            ))}
          </select>
          <input value={form.code} maxLength={80} placeholder="Code de la série" aria-label="Code de la série" onChange={(e) => setForm({ ...form, code: e.target.value })} />
          <input value={form.name} maxLength={120} placeholder="Nom affiché" aria-label="Nom affiché" onChange={(e) => setForm({ ...form, name: e.target.value })} />
          <select value={form.role} onChange={(e) => setForm({ ...form, role: e.target.value })} aria-label="Rôle">
            {ROLES.map(([k, label]) => (
              <option key={k} value={k}>
                {label}
              </option>
            ))}
          </select>
          <button className="primary" disabled={!form.code.trim() || !form.name.trim()} onClick={addLink}>
            Ajouter
          </button>
        </div>
      </section>
      <section className="panel">
        <h3>Arrêter ou supprimer</h3>
        <p className="muted">
          Arrêter le suivi : plus de requête ni d'appel IA pour cette matière ; elle passe dans « Archivées » sur Marchés, d'où tu peux la
          reprendre. Supprimer efface sa chaîne, ses règles et ses liens de prix ; les conseils passés restent au registre.
        </p>
        <div className="row">
          {data.material.status === "validated" && (
            <button
              onClick={async () => {
                setMessage(await setWatched(props.materialId, false));
                await load();
              }}
            >
              Arrêter le suivi
            </button>
          )}
          <DeleteMaterial materialId={props.materialId} name={data.material.name} onDone={props.onBack} />
        </div>
      </section>
    </div>
  );
}
