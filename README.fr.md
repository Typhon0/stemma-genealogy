# Stemma

Stemma est un framework Python open source sous licence MIT pour la recherche
généalogique rigoureuse. La version 0.2 est une tranche verticale : validation
GEDCOM et index de sources, état humain durable, crops vérifiés, appels vision
limités, connecteurs prudents, claims à sources événementielles, gardes
personnes vivantes et export GEDCOM redacté. Les exemples sont synthétiques ;
les arbres privés, empreintes privées et chemins locaux privés n’ont pas leur
place ici.

## Installation

Python 3.11 ou supérieur est requis.

```bash
uv sync --all-extras
uv run pytest
uv run ruff check .
uv run stemma --help
```

Le paquet de base ne dépend que de `pyyaml`. Les extras `mcp` et `vision`
installent respectivement FastMCP/conversion de dates et traitement d’images.

## Initialiser un dépôt

```bash
stemma init /tmp/stemma-demo
cd /tmp/stemma-demo
stemma gedcom-check
stemma index-check
```

Le modèle est copié depuis `stemma/_template` dans la wheel ou depuis le
répertoire `template/` du checkout éditable. Les fixtures utilisent uniquement
Jean Dupont, Marie Martin et Commune-Test.

## Sécurité et autorité humaine

- Les contrôles GEDCOM signalent les lignes malformées, pointeurs cassés,
  liens familiaux non réciproques et imbrications invalides.
- `sources/INDEX.yaml` est vérifié en lecture seule, sans réparation aveugle.
- Les téléchargements utilisent validation MIME/magic bytes, écriture
  no-clobber, fichiers `.part` et sidecars `.error.json`.
- Le budget vision reste dans `state/`, jamais dans `staging/`. Les rejets de
  préflight ne consomment rien et aucun remboursement automatique n’a lieu.
- `vision_transcribe` exige une box strictement plus petite ou un sidecar de
  crop vérifié. Chaque lecture est conservée dans `attempts`.
- Un challenge portail crée une pause HITL et lève `HitlPauseError` : aucun
  contournement automatique. Les endpoints IIIF publics officiels répondant
  HTTP 200 sans challenge restent autorisés sauf désactivation dans
  `stemma.yaml`.
- Les résultats MatchID contiennent un avertissement explicite sur les
  personnes vivantes.
- `gedcom-redact` produit un export GEDCOM redacté (personnes vivantes
  masquées) avec auto-audit homonymes sûr ; `living scan` et `audit-staged`
  bloquent toute fuite de noms de personnes vivantes.
- `registry.require_positive_control: true` (modèle) exige un
  `positive_control` vérifiable pour toute affirmation `verified_empty` ;
  `connectors.policy_overrides: {}` permet de surcharger la politique
  d’hôtes curatée.
- Le bureau humain (`stemma desk` + `state/desk.db`, SQLite WAL) confie
  recherches, courriers, décisions et arbitrations de mots (`word_crop`) à
  un humain : liens honnêtes, contrôle positif exigé pour un `not-found`,
  verdicts annulables et texte externe signalé sans jamais être bloqué.
  Les verdicts restent réservés à l’humain et ne sont jamais exposés en
  outils MCP.
- **Interface web du Desk (Lot 2).** `stemma desk open` démarre un serveur
  HTTP/SSE limité à `127.0.0.1` avec une SPA en modules ES natifs (zéro build,
  zéro script inline, fr/en, clair/sombre). Des tickets à usage unique sont
  échangés contre des cookies de session signés HMAC ; le CLI pilote le
  serveur via des endpoints `/internal/*` protégés par jeton. `stemma desk
  demo` lance une démo synthétique isolée ; `stemma desk stop` arrête
  proprement ; `stemma desk watch` diffuse les changements en lignes JSON.
- **Studio de paléographie & réponses hors ligne (Lot 3).** Les cartes
d'arbitrage chargent à la demande `canvas.js` (pan/zoom/inclinaison, contraste/
luminosité/négatif, mode lecture aveugle, surbrillance de la
boîte englobante, sauts entre entrées sœurs) et `stemma desk export --out
feuille.html` produit une feuille de réponses hors ligne autonome (data URI
limitées aux crops, CSP épinglée par hash SHA-256, avertissements personnes
vivantes masqués) ; `stemma desk import reponses.json` réapplique les réponses
de façon idempotente via les mêmes validations que l'API live (schéma v3 de
`desk.db`, table `imported_keys`).
- **Améliorations Human Review (v2).** Les entrées d'arbitrage portent jusqu'à
  12 `examples` de graphie (événements append-only `example_added`, via
  `stemma arbitration add-example` ou `desk_enqueue(examples=...)`) ; le studio
  ajoute une planche d'épingles globale synchronisée serveur (12 épingles PNG
  max, 512 Kio chacune, partagée entre appareils), des contrôles de précision
  (zoom sur le mot, masquer/afficher le cadre, réinitialiser la vue), des
  lectures concurrentes cliquables, une galerie d'exemples toujours visible
  (même en mode aveugle) et des demandes « plus d'exemples à l'agent »
  (`arb_followups`, acquittées via `desk_update(action="ack_followup")`)
  badgées « En attente de l'agent » sur la carte de file ; le champ `Référence *`
  est pré-rempli automatiquement depuis la source de la carte (ARK, `field` ou
  `iiif_service_url`) tout en restant obligatoire et modifiable.

La phase 1 est une transcription littérale. Avant de clore un acte, couvrez
l’officier, les signatures et la continuation. Les lectures concurrentes sont
arbitrées par un humain avec une référence.

`pre-commit` est seulement une hygiène : il ne peut pas arrêter
`git commit --no-verify`. La vraie autorité est `phase2 apply` vérifié suivi
d’une validation humaine. L’application hors dry-run exige `STEMMA_PHASE=2` et
retourne des chemins explicites pour `git add --`, jamais `git add -A`.

## MCP

```bash
stemma-mcp
# ou
stemma mcp
```

Le serveur stdio expose 21 outils compacts et paginés. Les sélecteurs
privilégiés de moteur, crop, budget, phase et effort ne sont pas des paramètres
d’outils. Sans l’extra, le message est `Install stemma[mcp]`.

Parmi eux : `claims_record` (preuves de claims — `create`/`add_source`/
`add_review`, jamais `set_status`), `phase2_plan` (plan compact sans chemins
hôte) et `phase2_apply` (désactivé par défaut ; opt-in `phase2.allow_mcp_apply:
true`). Un `phase2 apply --no-dry-run` hors phase 2 demande une confirmation
interactive sur TTY ; après une écriture GEDCOM commitée, le registre des
personnes vivantes est rafraîchi automatiquement (les entrées manuelles sont
préservées). `stemma desk service install` installe un service systemd
`--user` (arrêt lock-free par SIGTERM, sans `ExecStop`).

Voir `skills/stemma-genealogie/SKILL.fr.md` pour le workflow de recherche.
