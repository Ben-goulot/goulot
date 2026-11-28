// The film's scenes: small drawings of the real screens, animated in CSS (welcome.css), with fictitious data.
// Decorative only (aria-hidden on the stage): the caption under the stage carries the meaning.
import { Icon } from "../ui/Icon";
import type { SceneId } from "./tour";

export function SceneView(props: { id: SceneId }) {
  switch (props.id) {
    case "add":
      return <AddScene />;
    case "chain":
      return <ChainScene />;
    case "watch":
      return <WatchScene />;
    case "verdict":
      return <VerdictScene />;
    case "vault":
      return <VaultScene />;
    case "trust":
      return <TrustScene />;
  }
}

function AddScene() {
  return (
    <div className="sc sc-add">
      <div className="mock-label">Ajouter une matière</div>
      <div className="mock-input">
        <span className="typed mono">107-13-1</span>
        <span className="caret" />
      </div>
      <div className="mock-card pop d2">
        <div className="mock-row">
          <strong>Acrylonitrile</strong>
          <span className="mono muted">CAS 107-13-1</span>
        </div>
        <div className="mock-row muted small">Identifiée par PubChem et Wikidata</div>
      </div>
      <div className="mock-quote pop d3">
        <span>Devis de la reconstruction</span>
        <strong className="mono">≈ 1,40 $</strong>
        <span className="mock-btn">Confirmer</span>
      </div>
    </div>
  );
}

const CHAIN_COLUMNS = [
  { head: "Matière première", nodes: ["Propylène", "Ammoniac"] },
  { head: "Production", nodes: ["Usine · Chine", "Usine · Texas"] },
  { head: "Transport", nodes: ["Port de Ningbo", "Détroit de Malacca"] },
  { head: "Livraison", nodes: ["Rotterdam"] },
];

function ChainScene() {
  return (
    <div className="sc sc-chain">
      {CHAIN_COLUMNS.map((col, c) => (
        <div key={col.head} className="chain-col">
          <div className={`chain-head pop d${c}`}>{col.head}</div>
          {col.nodes.map((n, i) => (
            <div key={n} className={`chain-node pop d${c + i + 1}`}>
              <span>{n}</span>
              <span className="conf">{c === 2 && i === 1 ? "confiance moyenne" : "sourcé"}</span>
            </div>
          ))}
          {c < CHAIN_COLUMNS.length - 1 && <span className={`chain-link grow d${c + 1}`} />}
        </div>
      ))}
    </div>
  );
}

function WatchScene() {
  return (
    <div className="sc sc-watch">
      <div className="radar">
        <span className="sweep" />
        <span className="site s1" />
        <span className="site s2" />
        <span className="site s3 hit">!</span>
        <span className="site s4" />
        <span className="ring" />
      </div>
      <ul className="feed">
        <li className="slide d1">
          <span className="tag">Météo</span> Typhon à 300 km de Ningbo
        </li>
        <li className="slide d2">
          <span className="tag">Usine</span> Arrêt technique annoncé, 2 semaines
        </li>
        <li className="slide d3">
          <span className="tag">Port</span> Attente des navires en hausse
        </li>
        <li className="slide d4 muted">
          <span className="tag dim">Ignoré</span> Article sans lien avec ta chaîne
        </li>
      </ul>
    </div>
  );
}

function VerdictScene() {
  return (
    <div className="sc sc-verdict">
      <div className="verdict-stack">
        <div className="vcard v-ras">
          <span className="vdot" />
          Rien à signaler
        </div>
        <div className="vcard v-pot">
          <span className="vdot" />
          Problème potentiel à 6 semaines
        </div>
        <div className="vcard v-ant">
          <span className="vdot" />
          Anticiper stock
        </div>
      </div>
      <div className="verdict-meta pop d3">
        <span className="pressure-up">↑ Pression de prix : hausse</span>
        <span className="muted small">3 cas comparables · fourchette affichée</span>
      </div>
    </div>
  );
}

function VaultScene() {
  return (
    <div className="sc sc-vault">
      <div className="mac-zone">
        <span className="zone-label">Ce Mac</span>
        <div className="vault-box">
          <Icon name="lock" size={34} />
          <span>Ma chaîne</span>
          <span className="mono small muted">AES-256 · chiffrée</span>
        </div>
        <div className="touch pop d2">
          <Icon name="fingerprint" size={30} />
          <span className="small">Touch ID</span>
        </div>
      </div>
      <div className="ai-zone pop d3">
        <span className="blocked-arrow">✕</span>
        <div className="ai-cloud">IA</div>
        <span className="small muted">ne reçoit jamais tes fournisseurs</span>
      </div>
    </div>
  );
}

function TrustScene() {
  return (
    <div className="sc sc-trust">
      <div className="notif drop">
        <Icon name="bell" size={18} />
        <div>
          <strong>Goulot · Acrylonitrile</strong>
          <div className="small">Problème potentiel à 6 semaines</div>
        </div>
      </div>
      <svg className="trust-chart" viewBox="0 0 320 120" aria-hidden="true">
        <path className="fan d2" d="M110 70 L210 40 L210 92 Z" />
        <polyline className="price" points="10,88 40,84 70,86 100,74 130,70 160,58 190,50 220,46 250,52 280,44 310,40" />
        <rect className="diamond d2" x="104" y="64" width="12" height="12" transform="rotate(45 110 70)" />
        <circle className="hit d3" cx="210" cy="46" r="8" />
        <text className="hit-label d3" x="222" y="30">juste</text>
      </svg>
    </div>
  );
}
