import { useEffect, useRef, useState } from "react";
import { api } from "../api";
import { Icon, Logo } from "../ui/Icon";
import { SceneView } from "./Scenes";
import { markSeenThisSession, nextScene, prefersReducedMotion, SCENES } from "./tour";
import "./welcome.css";

/**
 * The welcome film in a modal dialog (native <dialog>: focus kept inside, Esc closes, page behind inert).
 * Each scene's progress bar is a CSS animation; its end moves to the next scene, so pausing the animation
 * pauses the film with no timer to keep in step. With reduced motion, nothing moves and nothing advances alone.
 */
export function Welcome(props: { dismissed: boolean; onClose: (dismissed: boolean) => void }) {
  const ref = useRef<HTMLDialogElement>(null);
  const [index, setIndex] = useState(0);
  const [playing, setPlaying] = useState(() => !prefersReducedMotion());
  const [dontShow, setDontShow] = useState(props.dismissed);
  const [ended, setEnded] = useState(false);
  const scene = SCENES[index];
  const last = index === SCENES.length - 1;

  useEffect(() => {
    const dialog = ref.current;
    if (dialog && !dialog.open) dialog.showModal();
    markSeenThisSession();
  }, []);

  const close = async () => {
    if (dontShow !== props.dismissed) {
      try {
        await api.put("/api/settings/welcome", { dismissed: dontShow });
      } catch {
        // the choice is lost, the tour shows at the next opening: harmless
      }
    }
    ref.current?.close();
    props.onClose(dontShow);
  };

  const go = (i: number) => {
    setIndex(i);
    setEnded(false);
    if (!prefersReducedMotion()) setPlaying(true);
  };

  const onFilled = () => {
    const n = nextScene(index);
    if (n === null) {
      setPlaying(false);
      setEnded(true);
    } else setIndex(n);
  };
  const togglePlay = () => {
    if (ended) {
      setEnded(false);
      setIndex(0); // « Lire » at the end of the film starts it again
      setPlaying(true);
    } else setPlaying((p) => !p);
  };

  return (
    <dialog
      ref={ref}
      className={playing ? "welcome" : "welcome paused"}
      aria-labelledby="welcome-title"
      aria-describedby="welcome-text"
      onCancel={(e) => {
        e.preventDefault();
        void close();
      }}
    >
      <header className="welcome-head">
        <span className="welcome-brand">
          <Logo size={22} /> Bienvenue dans Goulot
        </span>
        <span className="welcome-count mono">
          {index + 1} / {SCENES.length}
        </span>
        <button className="icon-button" onClick={() => void close()} aria-label="Fermer la visite">
          <Icon name="close" />
        </button>
      </header>

      <div className="welcome-stage" aria-hidden="true">
        <SceneView key={`${scene.id}-${index}`} id={scene.id} />
      </div>

      <div className="welcome-progress" role="group" aria-label="Étapes de la visite">
        {SCENES.map((s, i) => (
          <button
            key={s.id}
            className={i < index ? "seg done" : i === index ? "seg current" : "seg"}
            aria-label={`Étape ${i + 1} : ${s.title}`}
            aria-current={i === index ? "step" : undefined}
            onClick={() => go(i)}
          >
            <span className="seg-track">
              {i === index && <span key={`fill-${index}`} className="seg-fill" onAnimationEnd={onFilled} />}
            </span>
          </button>
        ))}
      </div>

      <div className="welcome-caption" aria-live="polite">
        <h2 id="welcome-title">{scene.title}</h2>
        <p id="welcome-text">{scene.text}</p>
      </div>

      <div className="welcome-controls">
        <button className="icon-button" onClick={() => go(Math.max(0, index - 1))} disabled={index === 0} aria-label="Scène précédente">
          <Icon name="prev" />
        </button>
        <button
          className="icon-button"
          onClick={togglePlay}
          aria-label={playing ? "Mettre en pause" : ended ? "Revoir depuis le début" : "Lire"}
          aria-pressed={!playing}
        >
          <Icon name={playing ? "pause" : "play"} />
        </button>
        <button className="icon-button" onClick={() => go(index + 1)} disabled={last} aria-label="Scène suivante">
          <Icon name="next" />
        </button>
        <span className="welcome-tip muted small">
          Astuce : touche <kbd>P</kbd> pour flouter tes chiffres avant de partager ton écran.
        </span>
      </div>

      <footer className="welcome-foot">
        <label className="choice">
          <input type="checkbox" checked={dontShow} onChange={(e) => setDontShow(e.target.checked)} />
          <span>Ne plus afficher à l'ouverture</span>
        </label>
        <button className="primary" onClick={() => (last ? void close() : go(index + 1))} autoFocus>
          {last ? "C'est parti" : "Suivant"}
        </button>
      </footer>
    </dialog>
  );
}
