# Compétence de recherche généalogique Stemma

Utilisez cette compétence pour une recherche généalogique prudente, fondée sur
les sources. Le code, la CLI, les codes d’erreur et les docstrings sont en
anglais. Les exemples et tests utilisent uniquement des identités synthétiques
comme Jean Dupont, Marie Martin et Commune-Test.

## Mode Light vs mode Case

Routez chaque demande avant de commencer. Mode Light = une seule recherche,
conversion de date ou vérification de citation, sans cérémonie Phase 1 /
budget / C01–Cxx. Mode Case = un dossier complet : Phase 1 littérale stricte →
couverture C01–Cxx → promotion Phase 2. En cas de doute, traitez la demande en
mode Case.

## Phase 1 : transcription littérale

Transcrivez exactement le visible. Ne normalisez pas les noms, n’inventez pas
les mots manquants, ne fusionnez pas les personnes et ne corrigez pas une date
silencieusement. N’inférez jamais une parenté qui n’est pas littéralement
énoncée dans l’acte. Conservez les lectures incertaines comme preuves
concurrentes. `vision_transcribe` exige une vraie box ou un crop vérifié par
`enhance_crop` et `verify_crop_sidecar`. `vision_screen` sert uniquement à la
navigation : il classe une page et localise des zones, il ne produit jamais de
parents, événements ou dates promouvables (`promotable: false`).

## Couverture obligatoire de l’acte

Ne clorez pas un acte avant d’avoir couvert l’officier, toutes les signatures
et toute page de continuation. Enregistrez les zones manquantes ou floues dans
`zones_floues` ; une liste non vide force toujours `needs_escalation: true`,
même sans marqueur `[?]`. Conservez chaque lecture dans `attempts`, y compris la
première. Ouvrez une entrée d’arbitrage `Vxx-Cxx` par champ atomique contesté ;
un humain la résout avec une décision et une référence. Avant de promouvoir un
fait contesté ou critique, relisez le crop ou la source indépendamment et en
aveugle : vérifiez directement sur l’image sans vous laisser influencer par la
conclusion provisoirement rédigée.

## Crops, vues d’ensemble et indépendance

`enhance_crop` applique un rembourrage de sécurité à droite et en bas et peut
produire `overview_marked`, une vignette de la page entière avec le rectangle
de crop dessiné ; vérifiez les voisins vivants sur la vue d’ensemble avant tout
export et gardez `living_neighbors_checked` honnête dans le sidecar. Quand
plusieurs sources soutiennent un fait, enregistrez un `independence_group` par
source réellement indépendante et lancez `audit_independence_groups` : des
enregistrements partageant un groupe ou un SHA-256 ne sont pas des preuves
indépendantes.

## Politique anti-bot et sources publiques

Devant reCAPTCHA, hCaptcha, Turnstile, Anubis, DataDome ou un formulaire de
connexion, enregistrez une pause HITL et levez `HitlPauseError`. Ne cliquez
jamais et ne contournez jamais un challenge. Un endpoint IIIF officiel public
répondant HTTP 200 sans challenge est autorisé sauf désactivation dans
`stemma.yaml`. Une recherche `unavailable` (HTTP 401/403/429/503 ou une pause
HITL) ne compte jamais comme `verified_empty` et ne clôt jamais une étape de
recherche.

## Personnes vivantes

Ne publiez pas d’informations privées sur les personnes vivantes et ne prenez
pas de décision automatisée les concernant. Les résultats MatchID portent une
note explicite ; appliquez une revue humaine et une minimisation des données.
N’acceptez jamais une correspondance `DEAT`/`BURI`/`CREM` justifiée uniquement
par le nom de famille ou le prénom : corroborez-la par l’âge, les parents, le
conjoint ou l’adresse, ou conservez un marqueur de doute explicite.

## État et autorité de validation

Gardez budgets, registres, tombstones, arbitrages et historique HITL dans
`state/`. Utilisez des écritures no-clobber et une corbeille récupérable.
`pre-commit` est une hygiène seulement : il ne peut pas arrêter
`git commit --no-verify`. La vraie autorité est `phase2 apply` avec hashes et
validateurs vérifiés, suivie d’une validation humaine. N’utilisez jamais
`git add -A` à la place de chemins explicites.

Exécutez `stemma gedcom-check`, `stemma index-check`, `uv run pytest` et
`uv run ruff check .` avant le passage de relais.
