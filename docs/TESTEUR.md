# Tester Goulot sur votre Mac

Merci d'essayer Goulot. Ce guide vous accompagne de l'installation jusqu'à vos premiers verdicts, sans aide extérieure. Comptez environ **45 minutes** la première fois : 20 minutes pour créer les comptes, 25 minutes pour l'installation.

## Goulot en deux phrases

Vous donnez à Goulot une matière (son nom ou son numéro CAS). Il reconstruit la chaîne d'approvisionnement mondiale de cette matière, la surveille toutes les 3 heures avec des sources publiques, et vous dit pour chacune : « Rien à signaler », « Problème potentiel à X semaines » ou « Anticiper stock ».

Tout reste sur votre Mac. Personne d'autre, ni la personne qui vous a proposé le test, ne voit vos matières, vos fournisseurs ou vos réglages. Vos données d'achat (stock, délais, « Ma chaîne ») sont chiffrées dans un coffre que seul votre Touch ID ouvre, et elles ne sont jamais envoyées à l'IA.

## Ce que ça coûte

Goulot utilise l'IA d'Anthropic (Claude) avec **votre propre compte**. Vous payez directement Anthropic, à l'usage :

- reconstruction d'une matière : moins de 3 $, une seule fois, avec un devis affiché avant chaque lancement ;
- surveillance : 6,50 $ par mois au plus, toutes matières confondues ;
- l'app ne dépasse jamais ses plafonds. Une limite de 15 $ par mois, fixée sur votre compte Anthropic, sert de dernier garde-fou.

Pour un mois de test avec 3 matières, prévoyez **10 à 15 $** de crédit. Les autres sources sont gratuites.

## 1. Avant de commencer : ce qu'il vous faut

**Un Mac récent** (macOS 14 ou plus conseillé), avec Touch ID de préférence : c'est lui qui ouvre le coffre. Sans Touch ID, le navigateur propose en général le mot de passe de votre session à la place ; dites-nous si ça ne marche pas chez vous.

**Un compte Anthropic (obligatoire).**

1. Créez un compte sur [console.anthropic.com](https://console.anthropic.com) et ajoutez 10 à 15 $ de crédit (*Billing*).
2. Créez un espace de travail nommé `goulot` (*Workspaces*), puis fixez sa limite de dépense à **15 $ par mois** (*Limits*).
3. Dans cet espace, créez une clé API (*API keys*). **Ne la copiez nulle part pour l'instant** : vous la collerez à l'étape 3, dans une saisie masquée.

**Des clés gratuites pour les prix et les échanges commerciaux (recommandées).** Chaque clé arrive par e-mail en quelques minutes. Sans elles, Goulot fonctionne quand même, mais avec moins de prix.

| Clé | Où la demander | À quoi elle sert |
| --- | --- | --- |
| EIA | eia.gov/opendata, « Register » | prix de l'énergie |
| Douanes américaines (Census) | api.census.gov/data/key_signup.html | prix à l'import |
| NASA FIRMS | firms.modaps.eosdis.nasa.gov/api, « Map Key » | incendies près des usines |
| UN Comtrade | comtradedeveloper.un.org, abonnement gratuit | échanges entre pays |
| BLS | data.bls.gov/registrationEngine | indices de prix américains |

Les autres clés que l'assistant propose sont facultatives : passez-les avec Entrée.

**Un canal d'alerte (facultatif, à régler plus tard si vous voulez).** Telegram : créez un bot avec @BotFather, qui vous donne un jeton, puis écrivez-lui une fois et notez l'identifiant de votre discussion. E-mail : il vous faut le serveur SMTP, l'identifiant et le mot de passe de votre messagerie.

## 2. Installer les outils

Ouvrez l'app **Terminal** (Applications > Utilitaires). Copiez chaque commande ci-dessous, collez-la, puis appuyez sur Entrée.

1. Outils de développement d'Apple. Si une fenêtre propose de les installer, acceptez, puis attendez la fin :

   ```bash
   xcode-select --install
   ```

   Si le Terminal répond qu'ils sont déjà installés, passez à la suite.

2. `uv`, qui installe et lance Goulot :

   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```

   Fermez ensuite le Terminal, puis rouvrez-le.

3. Le code de Goulot :

   ```bash
   git clone https://github.com/Ben-goulot/goulot.git ~/Goulot-installation
   ```

## 3. Configurer Goulot

```bash
cd ~/Goulot-installation && ./bin/goulot setup
```

L'assistant vous pose quelques questions :

- **Les clés.** Collez chaque clé quand elle est demandée. Rien ne s'affiche pendant la saisie, c'est normal. Chaque clé est rangée dans le trousseau de macOS, et nulle part ailleurs. Appuyez sur Entrée pour passer une clé que vous n'avez pas.
- **La clé de secours du coffre.** Elle ne s'affiche **qu'une seule fois**. Recopiez-la sur papier et rangez-la : c'est elle qui permet de tout récupérer si vous changez de Mac. L'assistant vous demande ensuite de la retaper.
- **Le canal d'alerte.** Telegram, e-mail, ou Entrée pour plus tard.

## 4. Installer l'app

```bash
./bin/goulot dev bootstrap
```

Cette commande télécharge la dernière version publiée de Goulot et vérifie sa signature avant de l'installer. À la question « Installer les deux LaunchAgents ? », répondez **o**. Goulot démarrera alors tout seul à chaque ouverture de session et se mettra à jour chaque nuit.

Si la commande vous invite à ajouter `~/.local/bin` à votre PATH, collez la ligne qu'elle affiche, puis ouvrez un nouvel onglet du Terminal (⌘T).

## 5. Enregistrer Touch ID

```bash
goulot vault add-passkey
```

La commande vous demande votre clé de secours, puis ouvre le navigateur. Posez votre doigt sur Touch ID quand il le demande. Utilisez Safari ou Chrome.

## 6. Ouvrir Goulot

```bash
goulot open
```

Une courte visite guidée s'affiche à la première ouverture. Ensuite :

1. **Ajouter une matière** : tapez un nom ou un numéro CAS. Goulot affiche un devis ; validez-le. La reconstruction prend quelques minutes.
2. **Relisez la chaîne** proposée, corrigez au besoin, puis validez-la : la surveillance commence.
3. **Patientez un cycle** (3 heures au plus) pour un premier verdict. La page Fiabilité se remplit au fil des semaines.

À tout moment, la touche **P** active le mode présentation, qui floute vos fournisseurs et vos chiffres. Activez-le avant toute capture d'écran.

Pour vérifier que tout va bien :

```bash
goulot doctor
```

## En cas de problème

- La page ne s'ouvre pas : `goulot open` crée un nouveau lien d'accès, valable une seule fois.
- `goulot doctor` affiche une ligne rouge : faites une capture **de cette commande seulement** et envoyez-la.
- Une mise à jour pose problème : Goulot revient tout seul à la version précédente. En dernier recours : `goulot update --rollback`.
- N'envoyez jamais vos clés, votre clé de secours ou le contenu de votre coffre à qui que ce soit, même à la personne qui vous a proposé le test.

## Arrêter le test

1. Arrêtez l'app et les mises à jour :

   ```bash
   launchctl bootout gui/$(id -u)/com.goulot.app; launchctl bootout gui/$(id -u)/com.goulot.updater
   ```

2. Supprimez les fichiers `~/Library/LaunchAgents/com.goulot.app.plist` et `com.goulot.updater.plist`, puis les dossiers `~/Library/Application Support/Goulot`, `~/Library/Logs/Goulot` et `~/Goulot-installation`, et enfin le fichier `~/.local/bin/goulot`.
3. Dans l'app Trousseaux d'accès, cherchez « goulot » et supprimez les éléments trouvés.
4. Sur console.anthropic.com, désactivez la clé de l'espace `goulot`.

Supprimer le dossier `Application Support/Goulot` efface vos matières et votre coffre pour de bon.

## Vos retours

Le questionnaire est dans [QUESTIONNAIRE_TESTEUR.md](QUESTIONNAIRE_TESTEUR.md). Goulot n'envoie rien automatiquement : vos retours ne partent que si vous les envoyez vous-même.
