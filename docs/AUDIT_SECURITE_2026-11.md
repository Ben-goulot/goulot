# Audit de sécurité de Goulot — novembre 2026

Audit indépendant, mené pour l'utilisateur de Goulot et non pour l'équipe qui a écrit le code. Je n'ai fait confiance ni aux commentaires du code, ni à `docs/SECURITY.md`, ni aux tests existants : chaque affirmation ci-dessous vient du code lui-même, d'un essai, ou est marquée « plausible ».

- **Version auditée :** branche `main`, commit `b2eaef3` (17 novembre 2026), dont les ajouts récents jamais audités : registres officiels (Texas, police et pompiers allemands, bourse coréenne), identité des usines par l'EPA, alertes météo américaines.
- **Rien n'a été corrigé pendant l'audit.** Corrections faites ensuite, à ta demande : S-01, S-05 et S-07 le 20 novembre 2026 ; S-02 (option a), S-03 (avec ton accord), S-04, S-06 et S-08 le 28 novembre 2026. Voir chaque constat. Aucune donnée réelle n'a été utilisée : ni ton trousseau, ni ta base, ni l'app installée. Les exemples sont fictifs.

## En bref

Aucun constat critique ni élevé : personne sur Internet ou sur ton Wi-Fi ne peut lire Ma chaîne ni installer une fausse mise à jour. Les fondations (chiffrement, Touch ID, réseau, mises à jour signées) sont sérieuses et bien faites.

Quatre constats moyens méritent une correction :

1. **Le port IPv6 de Goulot est libre** (S-01). Un autre programme du Mac peut s'y installer et se faire passer pour Goulot, Touch ID compris.
2. **Des articles trouvés grâce à Ma chaîne partent vers l'IA** (S-02). Anthropic peut en déduire tes fournisseurs principaux. Le choix vient en partie de la spécification : c'est à toi de trancher.
3. **Changer de clé de secours ne change pas la clé maîtresse** (S-03). L'ancienne clé, avec une ancienne sauvegarde, ouvre encore les données d'aujourd'hui.
4. **La publication d'une version fait tourner du code tiers avec le droit de certifier l'archive** (S-04). Une bibliothèque piégée pourrait glisser du code dans une version que tu approuverais sans le voir.

S'y ajoutent quatre constats faibles et quelques remarques.

## Comment lire ce rapport

| Sévérité | Sens |
| --- | --- |
| Critique | exploitable à distance, sans rien demander à personne, pour lire Ma chaîne ou prendre la main sur le Mac |
| Élevée | fuite ou contournement sérieux, mais qui demande une condition particulière |
| Moyenne | affaiblit une promesse de sécurité de Goulot ; exploitable dans un scénario réaliste mais limité |
| Faible | gêne, fuite mineure, ou attaque qui suppose déjà beaucoup |
| Information | bon à savoir, rien d'urgent |

- **Prouvé** : j'ai écrit un essai qui montre le problème. Il passait le 17 novembre, et échoue une fois le problème corrigé (c'est le cas pour les six preuves depuis le 28 novembre).
- **Plausible** : déduit du code, sans démonstration complète, faute de pouvoir tester sans toucher à l'installation réelle.

Les preuves sont dans `docs/audit_2026-11/`, à lancer depuis la copie de travail :

```bash
PYTHONPATH=. uv run pytest docs/audit_2026-11/test_poc_audit.py -q -p no:cacheprovider --rootdir .
```

```bash
PYTHONPATH=. uv run python docs/audit_2026-11/poc_ipv6_squat.py
```

Les deux utilisent un trousseau factice, une base temporaire et aucun réseau. Le second ouvre deux ports sur un numéro libre, jamais 8742.

## Tableau récapitulatif

| N° | Sévérité | Constat | Statut |
| --- | --- | --- | --- |
| S-01 | Moyenne | Port IPv6 `[::1]:8742` libre : un autre programme peut se faire passer pour Goulot | prouvé, **corrigé** |
| S-02 | Moyenne | Articles et événements trouvés seulement grâce à Ma chaîne envoyés à l'IA | prouvé, **corrigé** |
| S-03 | Moyenne | Nouvelle clé de secours sans nouvelle clé maîtresse | prouvé, **corrigé** |
| S-04 | Moyenne | Publication : du code tiers tourne avec le droit de certifier l'archive | plausible, **corrigé** |
| S-05 | Faible | N'importe quel site web peut épuiser les limites de débit de Goulot | prouvé, **corrigé** |
| S-06 | Faible | Fenêtre d'action personnelle en clair dans la base, visible coffre fermé | prouvé, **corrigé** |
| S-07 | Faible | Un flux de presse emprunte la fiabilité du site vers lequel il pointe | prouvé, **corrigé** |
| S-08 | Faible | Erreurs journalisées avec leur message complet | plausible, **corrigé** |
| S-09 | Information | Cookie de session envoyé à tous les serveurs de `localhost` | prouvé par lecture |
| S-10 | Information | Accès au trousseau accordé à un interpréteur Python partagé | plausible |
| R-1 à R-5 | Information | Remarques mineures | lecture du code |

---

## S-01 · Moyenne · Le port IPv6 de Goulot est libre (prouvé)

**En clair.** Ton navigateur cherche d'abord Goulot à l'adresse IPv6 `[::1]:8742`, puis à `127.0.0.1:8742`. Goulot n'écoute que la seconde. N'importe quel autre programme du Mac peut donc prendre la première, sans droits particuliers. Ton navigateur ira chez lui, en croyant parler à Goulot.

**Où.**
- `goulot/settings.py:56` : écoute par défaut sur `127.0.0.1` seul.
- `goulot/settings.py:105` : variable `GOULOT_BIND`.
- `docs/DECISIONS.md:135` : décision du 16 octobre 2026, qui constate que `localhost` se résout d'abord en `::1` mais ne l'écoute pas.

**Scénario.**
- **Qui :** un programme qui tourne sur le même Mac. Par exemple sous un autre compte macOS (un compte invité, un proche), ou une application installée qui n'a pas accès à tes fichiers.
- **Comment :**
  1. Le programme écoute `[::1]:8742`.
  2. Quand tu ouvres `http://localhost:8742`, ton navigateur lui envoie ton cookie de session.
  3. Il te sert une page à l'adresse exacte `http://localhost:8742` et relaie tout vers le vrai Goulot.
  4. Quand tu ouvres le coffre, ton Touch ID est signé pour cette adresse exacte : le vrai serveur l'accepte.
- **Ce qu'il obtient :** ton jeton de coffre, donc Ma chaîne, tes devis, tes achats et ta couverture.

La protection décrite dans `docs/SECURITY.md` (« la vérification de l'origine exacte rejette ces signatures ») ne joue pas ici, car l'origine est la bonne. Un logiciel malveillant qui tourne sous *ton* compte est hors du modèle de menaces, puisqu'il peut déjà lire le trousseau. D'où la sévérité moyenne, et non élevée.

**Preuve.** `poc_ipv6_squat.py` lance l'écoute de Goulot, puis ouvre un second programme sur `[::1]` au même port : macOS l'accepte. Une connexion à `localhost` arrive chez ce second programme :

```
Goulot sur 127.0.0.1:49617 ; autre programme sur [::1]:49617 : accepté
Ordre de résolution de localhost : ['::1', '127.0.0.1']
Une connexion à localhost arrive chez : le squatteur [::1]
```

**Correction proposée.**
- Écouter par défaut sur `127.0.0.1` **et** `::1`, ce que la règle 1 de `CLAUDE.md` autorise déjà « si un navigateur l'exige ».
- Refuser de démarrer si l'un des deux ports est déjà pris.
- Faire vérifier par `goulot doctor` que les deux adresses sont tenues par Goulot.

Test à ajouter : un second socket sur `[::1]:port` doit échouer pendant que Goulot tourne.

**Corrigé le 20 novembre 2026.**
- Goulot écoute désormais sur `127.0.0.1` et `::1`, et refuse de démarrer si l'une des deux est prise.
- Une page demandée sur `[::1]` est renvoyée vers `localhost`.
- `goulot doctor` signale une adresse non tenue (attention) ou deux programmes sur le port (échec).
- Essais : `test_both_loopbacks_held_no_squatting` (un second programme ne peut prendre aucune des deux adresses ; les deux mènent à Goulot) et `test_doctor_listening_check`.
- `poc_ipv6_squat.py` montre toujours le problème, car il force exprès l'ancienne écoute sur `127.0.0.1` seul.

---

## S-02 · Moyenne · Ce que Ma chaîne fait trouver part vers l'IA (prouvé)

**En clair.** Ma chaîne elle-même (noms, parts, stocks) ne part jamais vers l'IA : ce point est tenu. En revanche, les articles et événements que la veille trouve **uniquement grâce à Ma chaîne** sont envoyés à Claude.
- Les articles trouvés par les recherches tirées de tes sites passent au tri.
- Les événements qui touchent un de tes sites importants partent en analyse, même quand ils ne concernent aucun maillon de la chaîne type.

Anthropic reçoit ainsi un article sur une petite entreprise ou une petite ville, rangé sous ta matière. Il peut en déduire que c'est un fournisseur important pour toi.

**Où.**
- `goulot/pipeline/assess.py:77` : le choix des événements à analyser lit la table `events` entière, et non la vue `public_events` qui exclut ce qui vient de Ma chaîne.
- `goulot/pipeline/assess.py:87-89` : un événement de la liste `weighs` est analysé même hors de la chaîne type, avec un seuil abaissé.
- `goulot/private/matching.py:65` et `:86-89` : la liste `weighs` contient aussi les événements privés.
- `goulot/pipeline/triage.py:138` : le tri envoie tous les nouveaux articles, quelle que soit la règle qui les a trouvés.

**Scénario.**
- **Qui :** personne n'attaque. C'est le fonctionnement normal, à chaque cycle.
- **Quand :** dès que tu as un site qui pèse (au moins 10 % de ton volume, ou fournisseur unique).
- **Ce qui part :** le titre, le résumé et les extraits d'articles de l'événement, avec la chaîne type de la matière. Si tu as autorisé la surveillance par nom d'entreprise pour ce site, le nom du fournisseur apparaît dans les articles.

Les analyses ne vont pas à l'« analyste de la matière » : lui ne lit bien que `public_events`.

**Preuve.** L'essai `test_poc_private_only_event_reaches_the_ai` crée un événement fictif « Incendie chez Fournisseur Fictif SARL » qui ne figure pas dans `public_events`. Marqué comme touchant un site qui pèse, il est retenu pour l'analyse, et son titre se retrouve dans le texte envoyé au modèle.

**Nuance importante.** Le comportement découle en partie de la spécification :
- `docs/SPEC.md`, section 11 : « un site qui pèse pour lui déclenche l'analyse » ;
- le rapprochement avec Ma chaîne se sert des entités extraites au tri.

Mais la même spécification promet que l'IA « ne juge que le marché ». Il y a une contradiction : **c'est à toi de choisir.**

**Corrections possibles, au choix.**
- **(a) La plus protectrice.** Un événement absent de `public_events` n'est jamais envoyé à l'IA : il est jugé par les règles seules, sur le Mac. Les articles trouvés uniquement par Ma chaîne sont rapprochés localement, par les noms et villes que le Mac connaît déjà, sans tri par l'IA.
- **(b) Intermédiaire.** Garder le tri, qui ne voit qu'un article parmi d'autres, mais ne jamais lancer d'analyse pour un événement privé.
- **(c) Garder le comportement actuel**, en l'écrivant clairement dans `docs/SECURITY.md` et sur l'écran Ma chaîne, à côté du niveau « entreprise ».

Test à ajouter : un événement hors de `public_events` n'est jamais dans `due_events` ; une valeur canari d'article privé n'apparaît dans aucune requête IA.

**Corrigé le 28 novembre 2026, option (a), ton choix.**
- Un article trouvé seulement par une règle de Ma chaîne ne part plus au tri : le Mac en fait un événement privé, dont le type (incendie, grève, inondation…) vient des mots de l'article (`goulot/private/local_events.py`).
- Seuls les événements publics peuvent être analysés. Un événement public qui touche un de tes gros fournisseurs garde son seuil abaissé : il est sur la chaîne type de toute façon.
- Un article public ne rejoint jamais un événement privé : sinon le texte privé entrerait dans le dossier d'analyse.
- Le rapprochement avec tes sites se fait sur le texte même de l'article.
- Contrepartie : sans l'IA, la durée d'un événement privé est inconnue. Pour ne pas conclure trop vite à « Rien à signaler », le Mac ne suppose plus que les stocks du chemin l'absorbent.
- Essais : `tests/security/test_private_articles_stay_local.py`, et l'essai canari de Ma chaîne, qui exige désormais que l'événement privé n'apparaisse dans aucun prompt.

---

## S-03 · Moyenne · Une nouvelle clé de secours ne change pas la clé maîtresse (prouvé)

**En clair.** `goulot vault new-recovery-key` affiche « l'ancienne ne fonctionne plus ». Ce n'est vrai que pour la base actuelle. La clé maîtresse et les clés de données restent les mêmes.

Quelqu'un qui a ton ancienne clé de secours (papier perdu ou volé, gestionnaire de mots de passe compromis) **et** une sauvegarde antérieure (disque Time Machine, copie du dossier `backups`) récupère la clé maîtresse. Avec elle, il lit aussi tout ce que tu as saisi **après** le changement de clé, dès qu'il obtient une copie récente de la base.

**Où.**
- `goulot/vault/keys.py:199-211` : `new_recovery_key` ré-enveloppe la même clé maîtresse et efface l'ancienne enveloppe de la base actuelle seulement.
- `goulot/vault/keys.py:123-156` : aucune fonction ne remplace la clé maîtresse ou la clé de données.

**Scénario.**
- **Qui :** quelqu'un qui a eu accès à ta clé de secours imprimée, puis à un disque de sauvegarde.
- **Le piège :** tu changes de clé justement parce que tu crains une fuite, et tu te crois protégé.
- **Ce qu'il obtient :** Ma chaîne, tes devis, tes achats et ta couverture, y compris les plus récents.

**Preuve.** L'essai `test_poc_old_recovery_key_with_old_backup_decrypts_current_data` :
1. crée le coffre ;
2. fait une sauvegarde ;
3. change de clé de secours ;
4. enregistre ensuite une couverture fictive de 7 semaines de stock ;
5. avec un trousseau vide, l'ancienne clé et l'ancienne sauvegarde, relit cette couverture.

**Correction proposée.** Elle touche à la hiérarchie des clés : ton accord est requis (règle de `CLAUDE.md`). Au renouvellement :
- nouvelle clé maîtresse ;
- nouvelle version de clé de données et de clé HMAC du registre ;
- re-chiffrement de toutes les tables privées, sauf le registre, qui reste en ajout seul.

Le registre ne peut pas être re-chiffré : ses entrées privées anciennes resteraient lisibles avec l'ancienne clé. Une ancienne sauvegarde, elle, révèlera toujours les données de sa date : c'est inévitable. Le message affiché doit le dire honnêtement.

Test à ajouter : après renouvellement, l'ancienne clé appliquée à une ancienne sauvegarde ne déchiffre aucune donnée écrite après.

**Corrigé le 28 novembre 2026, avec ton accord.**
- `vault new-recovery-key` tire une nouvelle clé maîtresse, une nouvelle clé de données et une nouvelle clé HMAC du registre, puis rechiffre toutes les tables privées (`goulot/vault/rotation.py`).
- Le registre garde ses chiffrés ; ses anciennes clés restent enveloppées par la nouvelle clé maîtresse, et une empreinte de verdict se vérifie avec la clé de son jour.
- La nouvelle clé maîtresse attend dans un second élément du trousseau jusqu'à l'enregistrement de la base : une coupure de courant à n'importe quel moment laisse un coffre qui s'ouvre.
- La commande dit honnêtement la limite qui reste : une ancienne sauvegarde reste lisible avec l'ancienne clé, pour les données de sa date.
- Essais : `tests/security/test_key_rotation.py`, dont un essai qui oblige à ajouter toute future table chiffrée à la rotation.

---

## S-04 · Moyenne · La publication fait tourner du code tiers avec le droit de certifier l'archive (plausible)

**En clair.** Sur GitHub, l'étape `build` fabrique l'archive de la version et la certifie (« attestation de provenance »). Dans cette même étape tournent les tests et la construction de l'interface, donc du code de bibliothèques tierces (pytest, vitest, vite et leurs dépendances). Cette étape a le droit d'obtenir un jeton de certification (`id-token: write`, `attestations: write`).

Une bibliothèque piégée pourrait :
- glisser du code dans l'interface construite ;
- ou certifier une archive modifiée.

L'étape `sign` vérifie seulement que l'archive a bien été certifiée par ce workflow, pour ce commit : elle serait satisfaite. Toi, tu approuves en lisant les notes de version, c'est-à-dire les messages de commit, sans voir le contenu de l'archive. La version serait signée puis installée sur ton Mac.

**Où.**
- `.github/workflows/release.yml:27-30` : permissions de l'étape `build`.
- `.github/workflows/release.yml:48-77` : `uv sync`, `pytest`, `npm ci`, `npm test`, `npm run build` dans la même étape.
- `.github/workflows/release.yml:128-130` : la vérification, qui ne peut pas détecter ce cas.

**Scénario.**
- **Qui :** l'auteur ou le pirate d'une dépendance de développement, non vue pendant les 7 jours de recul de Dependabot.
- **Ce qu'il obtient :** du code exécuté sur ton Mac, avec l'accès au trousseau (`goulot-vault`), donc tout.
- **Ce qui le freine déjà :** versions figées avec empreintes, `npm ci --ignore-scripts`, 7 jours de recul, approbation manuelle. D'où « plausible » et « moyenne ».

**Correction proposée.**
1. Sortir `pytest`, `npm test` et `check_schemas` dans une étape **sans** `id-token` ni `attestations`.
2. Construire l'archive deux fois, dans deux étapes indépendantes, et exiger des empreintes identiques avant de la certifier. Une construction déterministe existe déjà (`packaging.py`).
3. Ajouter au résumé d'approbation la liste des fichiers changés depuis la version précédente, interface comprise.

**Corrigé le 28 novembre 2026 (points 1 et 3).**
- Les tests et la compilation de l'interface tournent dans des étapes sans aucun jeton.
- L'étape qui certifie l'archive n'installe que les bibliothèques d'exécution, celles que ton Mac installe aussi.
- La page d'approbation liste les fichiers changés depuis la dernière version.
- Point 2 remis à plus tard : je n'ai pas pu vérifier, hors de GitHub, que l'interface se compile deux fois à l'identique. Une compilation de l'interface piégée reste possible, freinée par les versions figées et les 7 jours de recul.
- Essai : `test_workflow_permissions_least_privilege` (`tests/security/test_release_chain.py`). Le nouveau workflow ne sera vu en vrai qu'à la prochaine publication.

---

## S-05 · Faible · N'importe quel site web peut épuiser les limites de débit de Goulot (prouvé)

**En clair.** Goulot limite le nombre de requêtes : 10 par minute pour la connexion, 300 par minute pour l'API. Ces compteurs sont communs à tout le monde, et ils comptent **avant** de vérifier d'où vient la requête.

Une page web quelconque, ouverte dans un onglet, peut envoyer en boucle des requêtes vers `http://localhost:8742`. Elles sont toutes refusées, mais elles remplissent les compteurs. Pendant ce temps :
- tes liens `goulot open` échouent (« Trop de requêtes ») ;
- le tableau de bord et l'ouverture du coffre aussi.

**Où.**
- `goulot/api/middleware.py:74-76` : le compteur, placé avant les contrôles d'origine des lignes 85 à 91.
- `goulot/security/ratelimit.py` : compteurs globaux.

**Scénario.**
- **Qui :** un site malveillant ou une publicité piégée.
- **Ce qu'il obtient :** une panne, tant que l'onglet reste ouvert ; aucune donnée. La veille de fond et les alertes continuent.
- **Navigateurs :** Chrome récent demande peut-être l'autorisation d'accéder au réseau local ; Safari, à ma connaissance, non. Non testé dans un vrai navigateur.

**Preuve.** Deux essais.
- `test_poc_cross_site_page_exhausts_api_rate_limit` : après 300 requêtes « d'un autre site », toutes refusées, ta propre requête reçoit 429.
- `test_poc_cross_site_page_blocks_goulot_open` : après 10 requêtes refusées, un lien de connexion valide reçoit 429.

**Correction proposée.**
- Contrôler Host, Origin et `Sec-Fetch-Site` **avant** de compter.
- Ne jamais compter une requête refusée pour son origine.
- Tenir un compteur à part pour les requêtes qui portent une session valide.

**Corrigé le 20 novembre 2026.**
- Les contrôles d'origine passent avant les compteurs : une requête refusée n'est plus comptée.
- Les requêtes avec ou sans session ont chacune leur compteur.
- La page `/auth` n'est plus comptée ; seul l'échange du lien l'est.
- Essai : `test_refused_requests_never_use_up_the_owners_allowance`. Les deux preuves de l'audit échouent désormais, comme attendu.

---

## S-06 · Faible · La fenêtre d'action personnelle est écrite en clair (prouvé)

**En clair.** `docs/SECURITY.md` promet que la fenêtre d'action des verdicts personnels est chiffrée. Pourtant le texte de l'alerte personnelle, par exemple « … : Problème potentiel (pour ton approvisionnement). Fenêtre d'action : 3 semaines », est enregistré en clair dans la table `alerts`. La route `/api/alerts` le renvoie coffre fermé.

Avec le délai X du verdict marché, qui est public, cette fenêtre laisse estimer ta couverture.

**Où.**
- `goulot/alerts/service.py:94-99` et `:194-195` : texte de l'alerte et écriture dans la base.
- `goulot/api/watch_routes.py:371-375` : la route `/api/alerts`.

**Scénario.**
- **Qui :** quelqu'un qui obtient une copie de la base ou d'une sauvegarde (disque volé sans FileVault, Time Machine non chiffré), ou qui utilise ton tableau de bord coffre fermé.
- **Ce qu'il obtient :** pour chaque matière, ta fenêtre d'action personnelle et ses dates.

L'affichage de la fenêtre coffre fermé est prévu par la spécification (vue coffre fermé). Son stockage en clair, non.

**Preuve.** L'essai `test_poc_personal_window_in_clear` retrouve la phrase dans les octets de la base, et dans la réponse de `/api/alerts` sans jeton de coffre.

**Correction proposée.**
- Enregistrer dans `alerts` une version sans fenêtre, ou un texte chiffré.
- Ne montrer le texte complet des alertes personnelles que coffre ouvert.
- Sinon, aligner `docs/SECURITY.md` sur ce qui est réellement fait.

**Corrigé le 28 novembre 2026.** Le message Telegram ou e-mail garde la fenêtre ; la table `alerts` garde « Fenêtre d'action dans le coffre ». Essai : `test_personal_window_is_sent_but_never_kept_in_clear`.

---

## S-07 · Faible · Un flux de presse emprunte la fiabilité du site vers lequel il pointe (prouvé)

**En clair.** Pour les flux de presse (une vingtaine de journaux) et les flux de registres, la fiabilité d'un article dépend du site vers lequel pointe son lien, et non du flux qui l'a livré.

Une entrée du flux d'un journal moyen (0,5) qui pointe vers une adresse en `.gov` est comptée « officielle » (0,9). Une seule source de ce niveau suffit à « confirmer » un événement, et seul un événement confirmé peut mener à « Anticiper stock ».

**Où.**
- `goulot/collect/sources.py:512-517` : `domain = domain_of(link)`.
- `goulot/pipeline/corroborate.py:62-69` : calcul de la fiabilité.

**Scénario.**
- **Qui :** le pirate de l'un de ces flux, ou un contenu sponsorisé glissé dedans.
- **Ce qu'il obtient :** une fausse nouvelle « confirmée ». L'analyse de l'IA doit encore lui donner de l'importance, mais elle voit elle aussi « éditeur : x.gov ».

**Preuve.** L'essai `test_poc_media_feed_entry_borrows_official_reliability` sert un flux fictif dont l'entrée pointe vers `fictitious-agency.gov` : l'article reçoit 0,9.

**Correction proposée.** Pour un flux, retenir la plus faible des deux fiabilités : celle du flux et celle du lien. Ou exiger que le lien reste sur le domaine du flux, ou sur ceux qu'il déclare ; sinon, compter « inconnu » (0,3).

**Corrigé le 20 novembre 2026.**
- Une entrée de flux de presse ne vaut pas plus que le média qui la publie : un lien vers un site plus fiable est crédité au média, et l'IA voit le nom du média.
- Le flux de Focus Taiwan, hébergé par FeedBurner, déclare son média (`publisher` dans `config/sources.yaml`).
- Une entrée d'un flux de registre qui pointe hors du site du flux est écartée.
- Vérifié sur les vrais flux gardés dans `.samples/` : aucun autre article réel ne perd de fiabilité.
- Essais : `test_feed_entry_never_borrows_the_reliability_of_its_link`, `test_registry_feed_keeps_only_its_own_pages` et `test_every_media_feed_is_credited_to_a_known_medium`. La preuve de l'audit échoue désormais.

---

## S-08 · Faible · Les erreurs sont journalisées avec leur message complet (plausible)

**En clair.** Quand une erreur imprévue survient, le serveur écrit la trace complète dans `goulot.log`, message compris. L'expurgation ne retire que les secrets (clés, jetons), pas les données privées.

Or les identifiants de sites de Ma chaîne sont fabriqués à partir des noms des fournisseurs : « Fournisseur Fictif » donne `fournisseur-fictif`. Une erreur du type « clé introuvable » sur une route privée écrirait ce nom en clair dans le journal.

**Où.**
- `goulot/api/app.py:86-89` : journalisation de l'erreur.
- `goulot/private/mychain.py:465-471` : fabrication des identifiants de sites.

**Statut.** Plausible : je n'ai pas trouvé d'erreur concrète qui le déclenche aujourd'hui.

**Correction proposée.** Pour les routes `/api/private/` et les modules `private/`, `vault/` et `compliance/`, ne journaliser que le type d'erreur et l'emplacement (fichier et ligne), sans message. Test : une erreur provoquée avec une valeur canari ne la laisse pas dans le journal.

**Corrigé le 28 novembre 2026, plus largement que proposé.** Partout, et pas seulement sur les routes privées, une erreur imprévue n'est journalisée que par son type et ses emplacements (fichier, ligne, fonction), jamais par son message. Essai : `test_an_error_message_never_reaches_the_log`.

---

## S-09 · Information · Le cookie de session est envoyé à tous les serveurs de `localhost` (prouvé par lecture)

Les navigateurs n'isolent pas les cookies par port. Ton cookie `goulot_session`, valable 30 jours, est donc envoyé à tout autre serveur que tu ouvres sur `localhost`, par exemple un outil de développement.

Un tel serveur, s'il le garde (journal, extension piégée), peut appeler toute l'API hors coffre depuis un programme : voir et modifier les chaînes types, les réglages, lancer des dépenses IA dans les plafonds. Il ne peut pas ouvrir le coffre.

Le problème est connu de `docs/SECURITY.md`, qui en tire seulement l'absence de cookie CSRF.

**Piste.** Exiger en plus du cookie un en-tête que le navigateur n'envoie pas tout seul, gardé en mémoire par la page, et raccourcir la durée absolue de la session.

## S-10 · Information · L'accès au trousseau est accordé à un interpréteur Python partagé (plausible, non testé)

macOS autorise l'accès à un élément du trousseau au **programme** qui l'a créé. Pour Goulot, ce programme est l'interpréteur Python installé par `uv`, que partagent tous tes projets Python utilisant la même version. Tout script lancé avec cet interpréteur pourrait donc lire `goulot-vault` et les clés d'API sans demande, y compris une dépendance d'un autre projet.

`docs/SECURITY.md` accepte déjà que « quelqu'un qui tape du code dans la session » lise la clé. Ce point élargit la limite à « n'importe quel programme Python ». Je ne l'ai pas vérifié, car il était interdit de toucher au vrai trousseau.

**Comment le vérifier toi-même.** Ouvre l'application Trousseaux d'accès, cherche `goulot-vault`, onglet « Contrôle d'accès » : regarde quel programme y figure.

**Piste.** Un interpréteur propre à Goulot, copié dans son dossier et non partagé.

## Remarques mineures (information)

- **R-1.** `goulot setup` émet une nouvelle clé de secours sans aucune preuve si l'ancienne n'a jamais été confirmée (`goulot/cli/main.py:240-243`). Sans conséquence aujourd'hui, puisque la session ouverte lit de toute façon le trousseau. À garder en tête pour le mode renforcé.
- **R-2.** Le registre garde en clair la date et le type des entrées personnelles. Par exemple : « un signal fournisseur a été saisi pour la matière M le jour J ». Le contenu est chiffré ; la date et le type, non.
- **R-3.** L'empreinte publiée dans la synthèse hebdomadaire est la seule ancre du registre. Si aucun canal d'alerte n'est configuré, rien n'empêche de réécrire tout le registre d'un coup : sa chaîne d'empreintes ne demande aucune clé.
- **R-4.** `goulot/collect/tceq.py:54-55` : l'expression qui découpe les résultats du régulateur texan peut devenir très lente sur une page de 3 Mo piégée. Seul le site du régulateur, en HTTPS, peut la servir.
- **R-5.** Une clé de secours mal tapée affiche le caractère fautif dans le Terminal (`goulot/vault/recovery.py:45`). Sans danger, mais inutile.

---

## Ce qui est solide

Vérifié dans le code, et souvent par essai.

### Serveur local
- Écoute limitée au bouclage, refus de démarrer ailleurs.
- En-tête Host sur liste blanche (réponse 421 sinon) : la reliaison DNS (*DNS rebinding*) est bloquée.
- Aucun en-tête CORS ; Origin et `Sec-Fetch-Site` contrôlés sur toute écriture.
- Jeton CSRF lié à la session (HMAC).
- Cookie `HttpOnly`, `SameSite=Strict`.
- Liens de connexion de 256 bits, à usage unique, valables 60 s, stockés sous forme d'empreinte.
- Refus par défaut : toute nouvelle route `/api/` exige une session, toute route `/api/private/` un jeton de coffre.
- CSP stricte et en-têtes de sécurité sur toutes les réponses, erreurs comprises ; pas de documentation automatique de l'API exposée.

### Coffre
- AES-256-GCM de `cryptography`, nonce aléatoire de 96 bits.
- Données associées liées au champ, à l'UUID et à la version de clé.
- Clés enveloppées avec une étiquette ; dérivation HKDF pour la clé de secours, tirée par `secrets` (128 bits, caractère de contrôle).
- Clé maîtresse jamais dans la base ni dans les sauvegardes.
- `secure_delete` actif ; aucune écriture en clair de Ma chaîne, des devis, des achats, des signaux ou de la couverture (hors S-06).

### Touch ID (WebAuthn)
- Origine exacte et `rpId` `localhost` ; vérification de l'utilisateur exigée ; sans attestation.
- Défi de 32 octets, lié à la session et à l'usage, consommé dès la première tentative, valable 2 minutes.
- Compteur de signatures contrôlé ; 5 échecs bloquent 15 minutes.
- Première clé d'accès seulement avec la clé de secours tapée dans le Terminal ; les suivantes avec un Touch ID de moins de 2 minutes ; alerte à chaque enregistrement.

### Jeton de coffre
- 256 bits, stocké sous forme d'empreinte, lié à la session.
- Fermeture après 15 minutes sans action ; l'interrogation périodique ne prolonge rien ; limite absolue de 8 heures ; fermeture à la mise en veille.
- Gardé en mémoire seulement par la page.
- Les routes publiques ne déchiffrent rien, sauf le résumé prévu de la vue coffre fermé.

### Sorties réseau
- Un seul transport pour toutes les sources et pour le SDK d'Anthropic.
- Liste blanche exacte ; HTTPS et port 443 seulement ; adresses IP littérales refusées.
- Résolution DNS contrôlée puis connexion à l'adresse vérifiée.
- Toutes les plages spéciales refusées. Essayé : NAT64, 6to4, Teredo, IPv4 encapsulé, 100.64/10, 198.18/15.
- Redirections revérifiées ; tailles limitées avant et après décompression ; aucun proxy hérité.
- E-mail : TLS vérifié contre le nom du serveur, adresse épinglée.

### Nouveaux collecteurs
`tceq.py`, `identity.py`, `weather.py`, `records.py`, `sitematch.py` et `cli/check_sources.py` :
- tout passe par le client maison ;
- seules des données publiques de la chaîne type sortent : un mot du nom du producteur vers l'EPA, le code d'un État vers la météo américaine, rien de Ma chaîne ;
- XML lu par `defusedxml`, HTML réduit au texte par `nh3`.

### IA
- Contenu externe balisé, avec `<`, `>` et `&` échappés.
- Prompts construits sur des champs en liste blanche.
- Sorties validées par schéma, puis par le code.
- `injection_suspected` met en quarantaine, y compris quand l'analyse est découpée en plusieurs appels.
- Le verdict est calculé par le code.

### Interface
- Aucun `dangerouslySetInnerHTML`.
- Liens seulement en `https`, avec `noopener noreferrer`.
- React 19, qui bloque de lui-même les liens `javascript:`.

### Mises à jour
- Signature Ed25519 vérifiée avec les seules clés inscrites dans le code ; manifeste lu strictement ; empreinte et taille de l'archive contrôlées.
- Version strictement supérieure ; versions rejetées jamais réinstallées.
- Approbation du propriétaire vérifiée chez GitHub.
- Extraction sûre : ni lien, ni `..`, ni écrasement ; nombre de fichiers et taille limités.
- `uv.lock` limité à PyPI, avec empreintes, sans compilation.
- Workflows : droits nuls par défaut, actions épinglées par empreinte, clé de signature seulement dans l'étape soumise à approbation, effacée après usage.

### Registre
- Mise à jour et suppression refusées par la base elle-même (déclencheurs).
- Chaîne d'empreintes couvrant aussi les champs privés chiffrés.
- Empreinte des entrées d'un verdict avec clé (HMAC).

### Secrets
- Trousseau uniquement ; expurgation des journaux.
- `gitleaks` : aucune fuite sur les 74 commits de l'historique ni dans la copie de travail.
- `bandit` : aucun constat.
- `tests/security` : 79 tests au vert.

### Dépendances
Vérifiées le 18 novembre 2026 par l'utilisateur sur son Mac, car le réseau était refusé à cette session :
- `pip-audit` : aucune faille connue dans les 91 bibliothèques Python figées par `uv.lock` ;
- `npm audit` : aucune faille connue dans les bibliothèques de l'interface.

## Ce que je n'ai pas pu vérifier, et pourquoi

- **Vrais navigateurs.**
  - Touch ID dans Safari et Chrome ;
  - le choix de `::1` en premier par ces navigateurs (S-01) ;
  - la demande d'accès au réseau local de Chrome (S-05).

  Tout a été simulé, jamais exercé dans un vrai navigateur.
- **Vrai trousseau** (S-10), **app installée**, **LaunchAgents installés** : interdits par la mission. Seuls les modèles de `ops/launchd/` ont été lus. Ils lancent bien la version active, avec `-P` et un `PATH` minimal.
- **Réglages GitHub** (protection de `main`, relecteur obligatoire de l'environnement `release`, secrets) : invisibles depuis le code.
- **Intérieur de la bibliothèque `webauthn`** de Duo : considérée comme fiable. J'ai vérifié comment Goulot l'appelle, pas son code.
- **`semgrep`** : absent du Mac, non installé.
- **Profondeur.** Le code compte environ 24 600 lignes Python. Vérifiés ligne à ligne :
  - le coffre et le serveur ;
  - les sorties réseau et les nouveaux collecteurs ;
  - les prompts ;
  - l'updater et le registre.

  Les calculs de prix, d'historique, de reconstruction de chaîne et de conformité ont été lus plus rapidement, sous l'angle des fuites et des appels réseau seulement.
