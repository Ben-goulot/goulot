import * as maplibregl from "maplibre-gl";
import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiError } from "../api";
import { TILE_STYLE } from "../map/base";
import { siteDisc } from "../map/marker";
import { ATLAS_KIND } from "../map/style";
import {
  afterAnswer,
  afterError,
  answerBody,
  capacityLines,
  copyLine,
  currentCard,
  endWords,
  mapLabel,
  operatorLine,
  placeLine,
  pointOf,
  precisionWords,
  progressWords,
  question,
  sourceLines,
  unknownVolumes,
  type Card,
  type Review,
  type Screen,
} from "./review";

// Settings section « Carte mondiale »: the sites drawn for the week, one card at a time, each judged « Juste »,
// « Erreur » or « Je ne sais pas ». The words are in review.ts. A Mac without a map shows nothing at all.

const failure = (e: unknown) => (e instanceof ApiError ? ([e.status, e.message] as const) : ([0, "Erreur."] as const));

export function AtlasReview() {
  const [screen, setScreen] = useState<Screen>({ gone: false, review: null, banner: null });
  const [sending, setSending] = useState(false);
  const busy = useRef(false); // a double click sends one answer
  const moved = useRef(false); // the focus follows the cards, but opening the screen does not take it

  const read = useCallback(async () => {
    try {
      const review = await api.get<Review>("/api/atlas/review");
      setScreen({ gone: false, review, banner: null });
    } catch (e) {
      const [status, message] = failure(e);
      setScreen((s) => afterError(s, "read", status, message).screen);
    }
  }, []);

  useEffect(() => {
    void read();
  }, [read]);

  const send = async (card: Card, body: ReturnType<typeof answerBody>) => {
    if (busy.current) return;
    busy.current = true;
    setSending(true);
    try {
      await api.post(`/api/atlas/review/${card.review_id}`, body);
      moved.current = true;
      setScreen((s) => afterAnswer(s, card.review_id, body.verdict));
    } catch (e) {
      const [status, message] = failure(e);
      setScreen((s) => afterError(s, "answer", status, message).screen);
      if (afterError(screen, "answer", status, message).reread) {
        moved.current = true;
        await read();
      }
    } finally {
      busy.current = false;
      setSending(false);
    }
  };

  const { review, banner } = screen;
  if (screen.gone || (!review && !banner)) return null;
  const card = review && currentCard(review);
  return (
    <section className="panel">
      <h2>Carte mondiale</h2>
      {banner && (
        <p className="banner" role="alert">
          {banner}
        </p>
      )}
      {review &&
        (review.sites.length === 0 ? (
          <p>Rien à relire cette semaine.</p>
        ) : (
          <>
            <p className="muted">{progressWords(review)}</p>
            {card ? (
              <div className="atlas-card">
                <CardText key={card.review_id} card={card} focus={moved.current} sending={sending} onAnswer={(body) => void send(card, body)} />
                <PointMap card={card} />
              </div>
            ) : (
              <Done text={endWords(review)} focus={moved.current} />
            )}
          </>
        ))}
      {review && review.notices.length > 0 && (
        <ul className="plain muted atlas-notices">
          {review.notices.map((notice) => (
            <li key={notice}>{notice}</li>
          ))}
        </ul>
      )}
    </section>
  );
}

function Done(props: { text: string; focus: boolean }) {
  const ref = useRef<HTMLHeadingElement | null>(null);
  useEffect(() => {
    if (props.focus) ref.current?.focus();
  }, [props.focus]);
  return (
    <h3 ref={ref} tabIndex={-1}>
      {props.text}
    </h3>
  );
}

function CardText(props: { card: Card; focus: boolean; sending: boolean; onAnswer: (body: ReturnType<typeof answerBody>) => void }) {
  const { card, sending, onAnswer } = props;
  const title = useRef<HTMLHeadingElement | null>(null);
  const [asking, setAsking] = useState(false); // « Erreur » is never one click
  const [cancelled, setCancelled] = useState(false);
  const [wrong, setWrong] = useState<"site" | number | null>(null);
  const [note, setNote] = useState("");

  useEffect(() => {
    if (props.focus) title.current?.focus();
    // Once per card: the component is keyed by it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const operator = operatorLine(card);
  const lines = capacityLines(card.capacities);
  const unknown = unknownVolumes(card.capacities);
  const sources = sourceLines(card.sources);
  const choices: { id: "site" | number; text: string }[] = [{ id: "site", text: "Le site : il n'existe pas, est fermé ou est mal placé" }, ...lines];

  return (
    <div className="atlas-text">
      <h3 ref={title} tabIndex={-1}>
        {card.name}
      </h3>
      {operator && <p>{operator}</p>}
      <p className="muted">{placeLine(card)}</p>
      <ul className="plain">
        {lines.map((line) => (
          <li key={line.id}>
            {line.text}
            {line.warning && <div className="warn">{line.warning}</div>}
          </li>
        ))}
        {unknown && <li>{unknown}</li>}
      </ul>
      <ul className="plain muted small">
        {sources.map((s) => (
          <li key={s.publisher}>{s.text}</li>
        ))}
      </ul>
      {sources.length > 0 && (
        <details className="fold">
          <summary>Voir les adresses</summary>
          <ul className="plain small">
            {sources.flatMap((s) => s.urls).map((url) => (
              <li key={url} className="row">
                <span className="atlas-url">{url}</span>
                <Copy text={url} label="Copier l'adresse" />
              </li>
            ))}
          </ul>
        </details>
      )}
      <p>
        <Copy text={copyLine(card)} label="Copier le nom et la ville" />
      </p>
      <p>
        <strong>{question(card.kind)}</strong>
      </p>
      {asking ? (
        <form
          className="atlas-wrong"
          onSubmit={(e) => {
            e.preventDefault();
            if (wrong !== null) onAnswer(answerBody("error", wrong, note));
          }}
        >
          <fieldset className="measures">
            <legend>Qu'est-ce qui est faux ?</legend>
            {choices.map((choice, i) => (
              <label key={choice.id} className="choice">
                <input type="radio" name={`wrong-${card.review_id}`} autoFocus={i === 0} checked={wrong === choice.id} onChange={() => setWrong(choice.id)} />
                {choice.text}
              </label>
            ))}
          </fieldset>
          <label className="field">
            Ce que tu as trouvé (facultatif)
            <textarea value={note} maxLength={500} onChange={(e) => setNote(e.target.value)} />
          </label>
          <div className="row">
            <button type="submit" className="primary" disabled={wrong === null || sending}>
              Confirmer
            </button>
            <button
              type="button"
              disabled={sending}
              onClick={() => {
                setAsking(false);
                setCancelled(true);
                setWrong(null);
                setNote("");
              }}
            >
              Annuler
            </button>
          </div>
        </form>
      ) : (
        <div className="row">
          <button type="button" disabled={sending} onClick={() => onAnswer(answerBody("ok"))}>
            Juste
          </button>
          <button type="button" disabled={sending} autoFocus={cancelled} onClick={() => setAsking(true)}>
            Erreur
          </button>
          <button type="button" disabled={sending} onClick={() => onAnswer(answerBody("unsure"))}>
            Je ne sais pas
          </button>
        </div>
      )}
    </div>
  );
}

/** Says « Copié » for two seconds. Only the clipboard is written: nothing is opened or called. */
function Copy(props: { text: string; label: string }) {
  const [copied, setCopied] = useState(false);
  useEffect(() => {
    if (!copied) return;
    const id = window.setTimeout(() => setCopied(false), 2_000);
    return () => window.clearTimeout(id);
  }, [copied]);
  const copy = () => void navigator.clipboard.writeText(props.text).then(() => setCopied(true), () => undefined);
  return (
    <button type="button" onClick={copy}>
      {copied ? "Copié" : props.label}
    </button>
  );
}

/** One MapLibre map for the whole section, moved from card to card; hidden for a card without a point. */
function PointMap(props: { card: Card }) {
  const { card } = props;
  const box = useRef<HTMLDivElement | null>(null);
  const map = useRef<maplibregl.Map | null>(null);
  const marker = useRef<maplibregl.Marker | null>(null);
  const point = pointOf(card);

  useEffect(
    () => () => {
      map.current?.remove();
      map.current = null;
      marker.current = null;
    },
    [],
  );

  useEffect(() => {
    if (!box.current || !point) return;
    const center: [number, number] = [point.lon, point.lat];
    try {
      if (!map.current) {
        // The wheel keeps scrolling the settings screen.
        map.current = new maplibregl.Map({ container: box.current, style: TILE_STYLE, center, zoom: point.zoom, scrollZoom: false, attributionControl: { compact: true } });
      } else {
        map.current.resize(); // it may just have come out of hiding
        map.current.jumpTo({ center, zoom: point.zoom });
      }
      const image = document.createElement("div");
      image.className = "atlas-marker";
      image.appendChild(siteDisc(ATLAS_KIND[card.kind] ?? "other", card.precision !== "exact", false));
      marker.current?.remove();
      marker.current = new maplibregl.Marker({ element: image }).setLngLat(center).addTo(map.current);
    } catch {
      // no WebGL: the card is read without its map
    }
    // The point changes with the card only.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [card.review_id]);

  return (
    <div>
      <div className="atlas-map" ref={box} hidden={!point} role="img" aria-label={mapLabel(card)} />
      <p className="muted">{precisionWords(card)}</p>
    </div>
  );
}
