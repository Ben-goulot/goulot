import { useEffect, useState } from "react";
import { api, ApiError } from "../api";
import { ago, stateText, weekText, type WatchHealth as Health } from "./health";

// Settings panel « Santé de la veille »: whether the watch is verified, the passes of the last 7 days, and each
// source by family with its state. Read-only, public data.
export function WatchHealth() {
  const [health, setHealth] = useState<Health | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  useEffect(() => {
    void (async () => {
      try {
        setHealth(await api.get<Health>("/api/watch/health"));
      } catch (e) {
        setMessage(e instanceof ApiError ? e.message : "Erreur.");
      }
    })();
  }, []);

  const now = new Date();
  return (
    <section className="panel">
      <h2>Santé de la veille</h2>
      {message && <p className="banner">{message}</p>}
      {health && (
        <>
          <p>
            {health.verified && health.last_ok_cycle
              ? `Veille vérifiée : dernier passage réussi ${ago(health.last_ok_cycle, now)}.`
              : "Veille non vérifiée : aucun passage réussi depuis plus de 12 heures."}
          </p>
          <p className="muted">{weekText(health.week)}</p>
          {health.families.length === 0 && <p>Aucune source n'a encore tourné.</p>}
          {health.families.map((f) => (
            <div key={f.family}>
              <h3>{f.label}</h3>
              <ul className="plain">
                {f.sources.map((s) => (
                  <li key={s.id}>
                    <strong>{s.name}</strong> : {stateText(s, now)}
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </>
      )}
    </section>
  );
}
