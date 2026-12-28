# PLANNING.md — ShopLog Insight

> Planning d'implémentation à destination de Claude Code.
> Source : cahier des charges ShopLog Insight (Scénario A — E-commerce, modules avancés G + H).
> 7 sprints d'une semaine. Cocher chaque tâche (`[x]`) une fois terminée et testée.

---

## 0. Consignes pour Claude Code

- **Ordre de priorité :** P0 (socle, 15/20) → P1 (rôles, cache) → P2 (modules G et H, 20/20). Ne jamais commencer une tâche P2 tant qu'une tâche P0 du sprint courant est ouverte.
- **Un sprint à la fois.** Terminer le sprint (critères de fin validés) avant de passer au suivant.
- **Definition of Done** pour chaque tâche :
  1. Fonctionne dans Docker (`docker compose up`), pas seulement en local.
  2. Cas nominal + erreurs principales testés (pytest, ou test manuel noté dans `docs/tests.md`).
  3. README mis à jour si la tâche change l'installation ou l'usage.
- **Git en dernier :** ne pas initialiser de dépôt ni faire de commit avant la toute fin du Sprint 7 (section « Git — dernière étape »).
- **Aucun secret en dur :** tout passe par `.env` ; `.env.example` contient les variables sans valeurs sensibles.
- **Logs applicatifs en JSON** (`timestamp`, `level`, `logger`, `message`, `context`, `trace_id`).
- En cas de doute sur une règle métier, se référer à la section « Règles métier » en bas de ce fichier.

---

## 1. Stack et conventions

| Élément | Choix |
| --- | --- |
| Langage | Python 3.11 |
| Web | Flask 3.x + APIFlask (OpenAPI / Swagger), Flask-Login, Flask-SocketIO, Jinja2 |
| Serveur | Gunicorn + Eventlet (1 worker, requis pour WebSocket) |
| Frontend | Bootstrap 5, Chart.js, DataTables.js, Socket.IO client |
| Recherche | Elasticsearch 8.x (`elasticsearch-py`), 1 nœud, sécurité désactivée en dev |
| Ingestion | Logstash 8.x |
| Visualisation | Kibana 8.x |
| NoSQL | MongoDB 7.x (`pymongo`), Redis 7.x (`redis-py`) |
| Alerting | Conteneur `alert-worker` (APScheduler) |
| Tests | pytest, pytest-cov |
| Données | Faker |

### Arborescence cible

```
shoplog-insight/
├── docker-compose.yml
├── .env.example
├── README.md
├── PLANNING.md
├── webapp/
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── app/
│   │   ├── __init__.py          # factory create_app()
│   │   ├── config.py
│   │   ├── extensions.py        # es, mongo, redis, socketio, login_manager
│   │   ├── routes/              # main, upload, search, api, auth, alerts, live
│   │   ├── services/            # validation, ingestion, search, kpi, cache
│   │   ├── templates/
│   │   └── static/
│   └── tests/
├── alert_worker/
│   ├── Dockerfile
│   ├── worker.py
│   ├── rules.py                 # évaluation des règles
│   ├── notifiers.py             # Slack, Discord, SMTP
│   └── tests/
├── logstash/
│   ├── pipeline/
│   │   ├── csv.conf
│   │   ├── json.conf
│   │   └── stream.conf          # module H (http + redis)
│   └── config/pipelines.yml
├── elasticsearch/
│   └── logs-ecommerce-template.json
├── kibana/
│   └── export.ndjson
├── scripts/
│   ├── generate_logs.py         # Faker → CSV / JSON
│   ├── traffic_simulator.py     # module H
│   └── init_es.py               # pose l'index template
├── data/
│   ├── uploads/                 # volume partagé webapp ↔ logstash
│   └── samples/                 # fichiers valides / invalides de démo
└── docs/
    └── tests.md
```

### Modèle de log commun (Elasticsearch, index `logs-ecommerce-*`)

Champs communs : `@timestamp` (date), `level` (keyword : DEBUG/INFO/WARNING/ERROR/CRITICAL), `service` (keyword), `log_type` (keyword), `message` (text), `trace_id` (keyword).

| `log_type` | Services | Champs spécifiques |
| --- | --- | --- |
| `transaction` | payment-service, order-service | `order_id`, `user_id`, `amount` (float, €), `payment_method`, `status` (success/failed/refunded) |
| `error` | api-gateway, catalog-service | `http_status` (integer), `endpoint`, `product_id`, `error_code` |
| `user_activity` | frontend | `session_id`, `user_id`, `event` (view/add_to_cart/checkout/abandon), `product_id`, `client_ip` (ip) |
| `performance` | api-gateway, database | `endpoint`, `response_time_ms` (float), `db_latency_ms` (float) |
| `fraud` | fraud-detector | `client_ip`, `user_id`, `reason`, `risk_score` (0–100) |

Enrichissement Logstash : `geoip` sur `client_ip` → `geo.location` (geo_point).

---

## Sprint 1 — Cadrer et concevoir

**Objectif :** dépôt initialisé, conception validée, backlog prêt.

- [x] Créer l'arborescence ci-dessus (dossiers vides avec `.gitkeep`) et un README de base
- [x] `.env.example` avec toutes les variables (voir liste en annexe)
- [x] Vérifier ports libres (9200, 5601, 27017, 6379, 8000, 8080) et mémoire disponible ; documenter dans le README
- [x] Rédiger `docs/architecture.md` (schéma des conteneurs + flux) — à partir du cahier des charges
- [ ] Hors code (manuel) : maquettes Figma des 5 pages, diagramme de cas d'utilisation, backlog Jira US-01 à US-14 — *en cours : import Jira du planning prêt (`docs/jira/shoplog-jira.csv`) ; reste maquettes, cas d'utilisation, stories US-01 à US-14*

**Fin de sprint :** arborescence en place, backlog validé.

---

## Sprint 2 — Importer et indexer (P0)

**Objectif :** un fichier importé depuis l'interface est visible dans Kibana.
Stories : US-01, US-02, US-03, US-08.

### Infrastructure
- [x] `docker-compose.yml` : `elasticsearch`, `logstash`, `kibana`, `mongodb`, `redis`, `webapp` sur un réseau bridge `shoplog-net`
- [x] Volumes persistants : `es-data`, `mongo-data`, `redis-data` ; volume partagé `./data/uploads` monté dans `webapp` et `logstash`
- [x] Heap Elasticsearch limité (`ES_JAVA_OPTS=-Xms1g -Xmx1g`), Logstash `-Xms512m -Xmx512m`
- [x] Health checks : ES (`_cluster/health`), Kibana (`/api/status`), Mongo (`ping`), Redis (`PING`), webapp (`/health`)
- [x] `depends_on` avec `condition: service_healthy`
- [x] `webapp/Dockerfile` multi-stage sur `python:3.11-slim`, port 8000, Gunicorn + Eventlet

### Données de test
- [x] `scripts/generate_logs.py` : génère CSV et JSON pour les 5 `log_type`, paramètres `--count`, `--format`, `--start`, `--payment-failure-rate`, `--seed` (totaux reproductibles)
- [x] Fichiers dans `data/samples/` : `orders_valid.csv` (1 000 lignes), `mixed_95_5.csv` (95 valides / 5 invalides), `malformed.json`, `payments_180_18.json` (180 paiements dont 18 refusés)

### Elasticsearch + Logstash
- [x] `elasticsearch/logs-ecommerce-template.json` (mapping ci-dessus) + `scripts/init_es.py` exécuté au démarrage de la webapp
- [x] `logstash/pipeline/csv.conf` : `file` input sur `/uploads/*.csv`, `csv`, `date`, `mutate` (types), `geoip`, tag `_parsefailure` → index `logs-errors`
- [x] `logstash/pipeline/json.conf` : idem pour `*.json` (codec `json_lines` ou `json`)
- [x] Ajouter le champ `file_id` (extrait du nom de fichier) à chaque document pour relier logs ↔ import
- [x] `sincedb_path => "/dev/null"` en dev

### Webapp — upload
- [x] Factory Flask, connexions ES / Mongo / Redis avec test au démarrage et erreurs claires
- [x] `POST /upload` : contrôle extension (csv/json/txt), taille ≤ `MAX_UPLOAD_MB`, structure (colonnes CSV requises, JSON valide)
- [x] Prévisualisation des 10 premières lignes avant confirmation
- [x] Empreinte SHA-256 → détection des doublons (RG-06)
- [x] Enregistrement dans Mongo `files` (`status`: received → validated → processing → done / error)
- [x] Copie dans `data/uploads/<file_id>.<ext>` après validation
- [x] Tâche de suivi : compte les docs ES par `file_id`, passe à `done` seulement quand le compte est stable (RG-05), `error` après délai max
- [x] Page Upload : drag & drop, barre de progression, messages succès/erreur, liste des imports récents
- [x] Page Fichiers : nom, date, taille, statut, nb indexés, nb rejetés ; tri, pagination, filtres statut/date

### Tests
- [x] pytest : validation (extension, taille, colonnes, JSON malformé), calcul SHA-256
- [x] T-01 : `orders_valid.csv` → 1 000 docs en < 10 s
- [x] T-02 : `malformed.json` → refus, 0 doc
- [x] T-03 : `mixed_95_5.csv` → 95 indexés, 5 rejetés

**Fin de sprint :** `docker compose up` sur machine propre → upload → logs visibles dans Kibana.

---

## Sprint 3 — Rechercher et explorer (P0)

**Objectif :** parcours d'investigation complet.
Stories : US-04, US-05, US-07.

- [x] `services/search.py` : construction Query DSL (texte libre `multi_match`, filtres `level`, `service`, `log_type`, plage `@timestamp`), tri, pagination (`from`/`size`, 50 par page)
- [x] Validation des dates : fin < début → erreur sans requête ES (RG-18)
- [x] Page Recherche : barre texte, filtres, date picker, boutons Rechercher / Réinitialiser, spinner
- [x] Page Résultats : DataTables (Date, Niveau, Service, Message, Actions), tri, total, modal de détail (document JSON complet), filtres conservés entre pages (RG-19)
- [x] Export CSV qui respecte exactement les filtres actifs (RG-20)
- [x] Historique : chaque recherche enregistrée dans Mongo `searches` ; page Historique avec relance d'une recherche
- [x] API REST : `GET /api/v1/logs`, `GET /api/v1/logs/<id>`, `GET /api/v1/files`, `GET /api/v1/stats`, `GET /api/v1/search`
- [x] Documentation Swagger (APIFlask : `/api/docs`, `/api/openapi.json`)
- [x] Tests : T-04 (filtre payment-service + ERROR sur 24 h), T-05 (export = résultats affichés), tests API avec ES mocké

**Fin de sprint :** recherche → détail → export CSV → retrouvée dans l'historique.

---

## Sprint 4 — Analyser et visualiser (P0)

**Objectif :** socle 15/20 démontrable.
Story : US-06.

- [x] `services/kpi.py` (agrégations ES), en respectant les règles métier :
  - [x] Taux de conversion = commandes `success` / sessions uniques (RG-07, RG-08)
  - [x] Taux d'abandon de panier = sessions avec `add_to_cart` sans `checkout` sous 30 min / sessions avec `add_to_cart` (RG-10)
  - [x] Taux d'erreur de paiement = `failed` / tentatives (remboursements exclus, RG-09)
  - [x] Temps moyen de traitement des commandes (`response_time_ms` sur `/api/orders`)
  - [x] Erreurs par service
  - [x] Pas de dénominateur → `N/A`, jamais 0 % (RG-12)
- [x] Page d'accueil : cartes (total logs, logs du jour, ERROR/CRITICAL, fichiers, taux de conversion du jour), courbe Chart.js des logs/heure, tableau des derniers logs, liens rapides
- [ ] Kibana : index pattern `logs-ecommerce-*` ; 3 visualisations (transactions/heure en ligne, erreurs par type en camembert, top 10 produits en erreur en barres) ; 1 dashboard avec filtre temporel et refresh auto — *importés et valides via l'API ; rendu à vérifier visuellement*
- [x] Export du dashboard → `kibana/export.ndjson` + script ou procédure d'import dans le README
- [x] Page Kibana dans la webapp (iframe) + lien dans la navbar
- [ ] Layout : navbar, footer, breadcrumb, messages flash, page 404, responsive (desktop, tablette, mobile) — *en place ; rendu à vérifier dans un navigateur*
- [x] Test T-06 : `payments_180_18.json` → taux d'échec 10 % (`GET /api/v1/kpi` ; page web KPI retirée à la demande)
- [x] Test T-07 : `docker compose down` puis `up` → index et historique conservés

### Ajouts hors plan initial — Power BI
- [x] Export des logs (`scripts/export_powerbi.py`) et projet Power BI en étoile (`scripts/build_powerbi.py`, `powerbi/`), captures dans `docs/captures/`

**Fin de sprint (jalon) :** toutes les exigences obligatoires démontrables.

---

## Sprint 5 — Sécuriser et alerter (P1 + module G)

**Objectif :** une alerte est déclenchée par un pic d'erreurs de paiement.
Stories : US-09, US-10, US-11, US-12.

### P1 — rôles et cache (à faire en premier)
- [x] Flask-Login, collection `users` (mot de passe haché bcrypt), rôles `user` / `admin`, sessions dans Redis
- [x] Décorateur `@admin_required` ; T-08 : un `user` sur la gestion des règles → 403
- [x] Cache Redis des recherches : clé `cache:search:<hash des critères + user>`, TTL 60 s (RG-24 : jamais partagé entre utilisateurs)
- [x] Rate limiting : 100 requêtes/min/utilisateur (`ratelimit:<user>:<minute>`)

### Module G — alerting
- [x] Collection `alert_rules` : nom, description, type (`threshold`, `regex`, `absence`), requête ES, fenêtre (5m/15m/1h/24h), seuil, gravité (low/medium/high/critical), cooldown (défaut 15 min), canaux, actif
- [x] Règles par défaut (seed) :
  - [x] Pic d'erreurs de paiement : taux `failed` > 10 % sur 5 min → critical
  - [x] Erreurs serveur : > 50 logs `http_status` 5xx sur 5 min → high
  - [x] API lente : moyenne `response_time_ms` sur `/api/checkout` > 2 000 ms sur 15 min → medium
  - [x] Silence des commandes : 0 log `transaction` sur 15 min → high
  - [x] Suspicion de fraude : > 5 paiements refusés pour une même `client_ip` sur 15 min → high
  - [x] Produit défectueux : regex `out of stock|price mismatch` sur un même `product_id` > 20 fois en 1 h → low
- [x] Pages admin : liste, création, édition, activation ; bouton « Tester » (exécution sur les dernières 24 h, nombre de déclenchements simulés)
- [x] Conteneur `alert_worker` (APScheduler, toutes les 60 s) ajouté au `docker-compose.yml`
- [x] Silencing : une seule alerte ouverte par règle ; un nouveau dépassement incrémente son compteur (RG-13)
- [x] Cooldown après résolution (RG-14), snooze 30 min / 1 h / 4 h (RG-15)
- [x] Collection `alerts` : règle, gravité, statut (open/acknowledged/resolved), niveau d'escalade, dates, commentaires
- [x] Notifications : webhook Slack et Discord (payload JSON), e-mail SMTP (template HTML + lien vers la recherche filtrée) ; 3 tentatives avec délai croissant
- [x] Escalade : niveau 2 si non acquittée après 15 min, niveau 3 après 1 h + gravité relevée (RG-16)
- [x] Publication de chaque nouvelle alerte sur le canal Redis `alerts:new` (utilisé au sprint 6)
- [x] Dashboard des alertes : actives, historique, alertes/jour, top 10 règles, MTTR ; actions Acknowledge / Resolve / Snooze / commentaire
- [x] Option `--payment-failure-rate 0.3` dans le générateur pour la démo
- [x] Tests pytest : évaluation de chaque type de règle, silencing, cooldown, escalade (horloge mockée)
- [x] T-09 : 30 % de paiements refusés sur 5 min → alerte critical + Slack en < 2 min
- [x] T-10 : dépassement maintenu 20 min → une seule alerte, pas de notification en double (test à horloge simulée + vérification live sur 2 cycles)

**Fin de sprint :** démo du pic de paiements → alerte → Slack → acquittement → résolution.

---

## Sprint 6 — Passer au temps réel (module H)

**Objectif :** flux live et alertes affichées sans rechargement.
Stories : US-13, US-14.

- [x] Ingestion temps réel par Kafka : `logstash/pipeline/kafka-logs.conf`, mêmes contrôles que le JSON, déclaré dans `pipelines.yml` (remplace `stream.conf` HTTP + Redis prévu au départ)
- [x] Simulateur de trafic `streaming/producer.py` vers Kafka : `--rate`, `--failure-rate`, incidents `payment` / `fraud` / `slow-api` / `outage` (remplace `scripts/traffic_simulator.py`)
- [ ] Relais temps réel : la webapp s'abonne à `ecommerce:events` et `alerts:new` (thread de fond) et émet via Socket.IO (`new_log`, `new_alert`, `metrics`) — *fait pour `alerts:new` → `new_alert` ; reste les logs du flux Kafka (`new_log`, `metrics`)*
- [x] Indicateur connecté / déconnecté ; reconnexion automatique toutes les 5 s (RG-21)
- [ ] Métriques live (calcul côté serveur, émission chaque seconde) : logs/s, erreurs/min, commandes/min, CA de l'heure (€), sessions actives
- [ ] Courbe Chart.js glissante sur 5 min, mise à jour par push (pas de polling)
- [ ] Détection de pic : requêtes/min > 2 × moyenne de l'heure précédente → bandeau sur la page (RG-20)
- [ ] Page Live Logs : flux style `tail -f`, scroll auto, filtres live (niveau, service, `log_type`), Pause / Reprendre (compteurs continuent, RG-19), tampon de 500 lignes (RG-18), couleur par niveau
- [x] Alertes visuelles : Notification API HTML5, badge dans le titre de l'onglet, son désactivable, sur `new_alert` critical/high
- [ ] T-11 : simulateur à 50 év./s → affichage < 1 s, tampon limité à 500 lignes
- [ ] T-12 : redémarrage du conteneur webapp → indicateur rouge puis reconnexion

### Ajouts hors plan initial — streaming et ML
- [x] Kafka (mode KRaft), `kafka-init` (topics `ecommerce-logs` et `ml-scores`) et `kafka-ui` optionnel dans `docker-compose.yml`
- [x] Détection d'anomalies par lots : `ml/detect_anomalies.py` (Isolation Forest, fenêtres de 15 min)
- [x] Détection d'anomalies sur le flux : `streaming/stream_ml.py` (fenêtres de 15 s), modèle dédié, alertes dans `/alerts`, tests dans `streaming/tests/`
- [x] Dashboard Kibana « ML temps réel (Kafka) » : `kibana/ml-stream.ndjson`, `logstash/pipeline/kafka-ml.conf`

**Fin de sprint (jalon) :** modules G et H démontrables ensemble.
**Plan B si retard :** réduire le module H à Live Logs + indicateur de connexion.

---

## Sprint 7 — Tester et livrer

**Objectif :** version finale et dossier de soutenance.

- [ ] Rejouer T-01 à T-12 et consigner les résultats dans `docs/tests.md` — *en cours : T-01 à T-10 validés (26 et 30/11/2026) ; reste T-11, T-12 et la relecture finale*
- [ ] Couverture pytest ≥ 60 % sur `services/` et `alert_worker/` ; rapport HTML `htmlcov/`
- [ ] Mesures : temps de recherche sur 1 M de logs (cible < 2 s), avec et sans cache
- [ ] Tests navigateurs (Chrome, Firefox, Safari) et responsive
- [ ] Nettoyage : code mort, prints de debug, TODO
- [x] README final : prérequis, installation, `.env`, démarrage/arrêt, import Kibana, lancement du simulateur, comptes de démo, temps de démarrage estimé
- [ ] Hors code (manuel) : documentation PDF (15–25 pages), slides (15–20), vidéo de démo, bilan Jira — *en cours : PDF et rapport Word présents dans `docs/` ; reste slides, vidéo, bilan Jira*

### Git — dernière étape (à faire uniquement quand tout le reste est terminé)
- [x] `git init` à la racine du projet
- [x] `.gitignore` : `__pycache__/`, `*.pyc`, `.venv/`, `.env`, `data/uploads/*` (garder `.gitkeep`), `htmlcov/`, `.pytest_cache/`, `.coverage`
- [x] Vérifier qu'aucun secret n'est suivi : `git status` ne doit pas lister `.env`
- [x] Premier commit : `git add . && git commit -m "ShopLog Insight — version finale"`
- [ ] Créer le dépôt GitHub, ajouter le remote, `git push -u origin main`
- [ ] Tag `v3.0-final` et `git push --tags`
- [ ] Partager le dépôt avec l'enseignant
- [ ] Test complet sur une machine vierge : `git clone` → copier `.env.example` en `.env` → `docker compose up`

---

## Annexe A — Variables d'environnement (`.env.example`)

```
# Elasticsearch / Kibana
ES_HOST=http://elasticsearch:9200
ES_INDEX_PREFIX=logs-ecommerce
ES_JAVA_OPTS=-Xms1g -Xmx1g

# MongoDB
MONGO_URI=mongodb://mongodb:27017
MONGO_DB=shoplog

# Redis
REDIS_URL=redis://redis:6379/0

# Webapp
FLASK_SECRET_KEY=change-me
MAX_UPLOAD_MB=100
UPLOAD_DIR=/data/uploads
RATE_LIMIT_PER_MIN=100
SEARCH_CACHE_TTL=60

# Alerting (module G)
ALERT_INTERVAL_SECONDS=60
ALERT_DEFAULT_COOLDOWN_MIN=15
SLACK_WEBHOOK_URL=
DISCORD_WEBHOOK_URL=
SMTP_HOST=
SMTP_PORT=587
SMTP_USER=
SMTP_PASSWORD=
ALERT_EMAIL_TO=

# Temps réel (module H)
STREAM_HTTP_PORT=8080
STREAM_REDIS_CHANNEL=ecommerce:events
ALERTS_REDIS_CHANNEL=alerts:new
```

## Annexe B — Règles métier (référence rapide)

| Règle | Résumé |
| --- | --- |
| RG-01 | Seuls CSV, JSON, TXT ; contenu conforme à l'extension |
| RG-02 | Taille max 100 Mo (configurable), refus avant traitement |
| RG-03 | Ligne sans `@timestamp`, `level` ou `service` → rejetée |
| RG-04 | Rejets partiels : lignes valides indexées, invalides comptées |
| RG-05 | Statut « done » seulement après vérification dans ES |
| RG-06 | Doublon (même SHA-256) signalé, réimport sur confirmation |
| RG-07 | Vente = `transaction` au statut `success` uniquement |
| RG-08 | Plusieurs tentatives refusées = 1 commande, N tentatives |
| RG-09 | Remboursement ≠ erreur de paiement |
| RG-10 | Panier abandonné : `add_to_cart` sans `checkout` sous 30 min |
| RG-11 | 404 de navigation ≠ erreur de paiement |
| RG-12 | KPI sans dénominateur → `N/A` |
| RG-13 | Une seule alerte ouverte par règle |
| RG-14 | Cooldown après résolution (15 min par défaut) |
| RG-15 | Snooze : aucune notification pendant la pause |
| RG-16 | Escalade : niveau 2 à 15 min, niveau 3 à 1 h |
| RG-17 | Seul un admin gère les règles ; tout utilisateur peut acquitter |
| RG-18 | Live Logs : 500 lignes max, les plus anciennes retirées |
| RG-19 | Pause : affichage figé, compteurs actifs |
| RG-20 | Pic de trafic : req/min > 2 × moyenne de l'heure précédente |
| RG-21 | WebSocket perdu : indicateur rouge, reconnexion toutes les 5 s |
| RG-24 | Cache de recherche jamais partagé entre utilisateurs |

## Annexe C — Tests d'acceptation

| Test | Scénario | Attendu |
| --- | --- | --- |
| T-01 | Upload CSV 1 000 commandes valides | 1 000 docs en < 10 s |
| T-02 | Upload JSON malformé | Refus expliqué, 0 doc |
| T-03 | 95 lignes valides + 5 invalides | 95 indexées, 5 rejetées |
| T-04 | Filtre payment-service + ERROR sur 24 h | Résultats conformes, total exact |
| T-05 | Export de T-04 | CSV identique aux résultats |
| T-06 | 180 paiements dont 18 refusés | Taux d'échec 10 % |
| T-07 | `down` puis `up` | Données conservées |
| T-08 | Compte `user` sur gestion des règles | 403 |
| T-09 | 30 % de paiements refusés sur 5 min | Alerte critical + Slack < 2 min |
| T-10 | Dépassement maintenu 20 min | 1 seule alerte, pas de doublon |
| T-11 | Simulateur 50 év./s | Affichage < 1 s, 500 lignes max |
| T-12 | Redémarrage webapp | Reconnexion automatique |
