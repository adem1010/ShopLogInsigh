# ShopLog Insight

Plateforme d'analyse de logs e-commerce : import de fichiers CSV / JSON / TXT depuis
une interface web, indexation via Logstash dans Elasticsearch, exploration dans Kibana.
MongoDB stocke les métadonnées (imports, historique), Redis le cache et le temps réel.

> Avancement : **Sprints 1 à 5** (socle, rôles, cache, alerting) **+ alertes temps réel du sprint 6** (WebSocket). Voir [PLANNING.md](PLANNING.md).

## Prérequis

| Élément | Minimum |
| --- | --- |
| Docker Engine / Docker Desktop | 24+ avec Compose v2 |
| Mémoire allouée à Docker | **4 Go** (ES 1 Go + Logstash 512 Mo + Kibana ~1 Go + Mongo/Redis/webapp) ; 6 Go conseillés |
| Ports libres | 9200 (ES), 5601 (Kibana), 27017 (Mongo), 6379 (Redis), 8000 (webapp), 8080 (flux temps réel, sprint 6), 9094 (Kafka) |

Vérifier les ports : `ss -ltn | grep -E ':(9200|5601|27017|6379|8000|8080)\b'` (aucune ligne = libres).

**Windows / WSL 2** : activer *Settings → Resources → WSL integration* pour la distribution
dans Docker Desktop, sinon `docker` répond « could not be found in this WSL 2 distro ».
Si la VM WSL a peu de mémoire, l'augmenter dans `%UserProfile%\.wslconfig` (`[wsl2] memory=6GB`).

## Installation et démarrage

```bash
cp .env.example .env          # puis adapter FLASK_SECRET_KEY, etc.
docker compose up -d --build  # premier démarrage : 2 à 4 min (téléchargement des images)
docker compose ps             # tous les services doivent être "healthy"
```

| Service | URL |
| --- | --- |
| Webapp | http://localhost:8000 |
| Santé webapp | http://localhost:8000/health |
| API REST — Swagger UI | http://localhost:8000/api/docs |
| Spécification OpenAPI | http://localhost:8000/api/openapi.json |
| Kibana | http://localhost:5601 |
| Elasticsearch | http://localhost:9200 |
| Dashboard Kibana | http://localhost:5601/app/dashboards#/view/shoplog-dashboard |

Arrêt : `docker compose down` (les volumes `es-data`, `mongo-data`, `redis-data` sont conservés ;
`docker compose down -v` efface tout).

## Comptes de démonstration

Créés au premier démarrage à partir de `.env` (laisser vide pour ne pas les créer) :

| Compte | Mot de passe (`.env`) | Rôle |
| --- | --- | --- |
| `admin` | `DEMO_ADMIN_PASSWORD` (défaut `admin-demo-2026`) | admin : gère les règles d'alerte |
| `analyste` | `DEMO_USER_PASSWORD` (défaut `analyste-demo-2026`) | user : consulte, recherche, acquitte les alertes |

Toutes les pages et l'API exigent une connexion (sauf `/login`, `/health` et la documentation `/api/docs`).
Mots de passe hachés bcrypt (MongoDB `users`), sessions stockées dans Redis (`session:*`).
L'API accepte aussi l'authentification HTTP Basic : `curl -u analyste:analyste-demo-2026 localhost:8000/api/v1/stats`
(bouton **Authorize** dans Swagger).

Protections : 100 requêtes / minute / utilisateur (`RATE_LIMIT_PER_MIN`, réponse 429), cache Redis des
recherches 60 s propre à chaque utilisateur (`SEARCH_CACHE_TTL`).

## Utilisation — import de logs

1. Ouvrir **Import** (http://localhost:8000/upload), glisser-déposer un fichier.
2. Le fichier est contrôlé : extension (CSV/JSON/TXT), taille ≤ `MAX_UPLOAD_MB`, structure
   (colonnes `@timestamp`, `level`, `service` en CSV ; JSON valide). Un fichier non conforme est refusé
   en entier, sans rien indexer.
3. Un aperçu des 10 premières lignes s'affiche avec le nombre de lignes valides / invalides
   et un avertissement si le fichier a déjà été importé (même SHA-256).
4. **Confirmer** : le fichier est normalisé puis déposé dans `data/uploads/<file_id>.csv|json`,
   où Logstash le lit. Les lignes invalides (sans `@timestamp`, `level` ou `service`) partent dans
   l'index `logs-errors`, les autres dans `logs-ecommerce-AAAA.MM.JJ`.
5. Le statut passe à **done** uniquement quand Elasticsearch contient bien toutes les lignes
   (indexées + rejetées), sinon **error** après `INGEST_TIMEOUT_SECONDS`.
6. La page **Fichiers** liste les imports (tri, pagination, filtres statut / date).

Formats acceptés :

* **CSV** : en-tête obligatoire, séparateur `,` ou `;`, colonnes du modèle commun (cf. PLANNING.md).
* **JSON** : tableau d'objets ou un objet par ligne (JSON lines).
* **TXT** : une ligne par log, `<timestamp> <LEVEL> <service> <message>`.

## Utilisation — recherche

* **Recherche** : texte libre **approximatif** (fuzzy : tolère les fautes de frappe, ex. `declnied` → *declined*,
  `out of stok` → *out of stock*) et **par racine** (stemming anglais, analyseur `shoplog_stem` sur
  `message`, `reason`, `status`, `event` : `failing payments` → *payment failed*, *multiple_failed_payments*)
  sur message, service, endpoint, identifiants…, niveaux, services, types de log,
  période relative (15 min → 30 j) ou dates de début / fin en UTC. Une fin antérieure au début est refusée.
  Avec un texte, les résultats sont triés **par pertinence** par défaut (mots exacts, puis même racine,
  puis fautes de frappe) ; le bouton *Date* ou un clic sur une colonne change le tri (API : `sort=_score`).
  Index créés avant cette fonctionnalité : `python scripts/init_es.py --upgrade-existing` (une seule fois).
* **Résultats** : tableau paginé (50 par page) trié côté Elasticsearch, total exact, détail JSON d'un log,
  filtres conservés dans l'URL. **Export CSV** = exactement les filtres et le tri affichés.
* **Historique** : chaque recherche est enregistrée (MongoDB `searches`) et peut être relancée.

## API REST (APIFlask)

Documentation interactive Swagger : http://localhost:8000/api/docs (bouton *Try it out*).

| Route | Rôle |
| --- | --- |
| `GET /api/v1/logs` | logs filtrés : `q`, `level`, `service`, `log_type` (répétables), `start`, `end`, `range`, `sort`, `order`, `page`, `size` |
| `GET /api/v1/search` | idem + enregistrement dans l'historique |
| `GET /api/v1/logs/<id>` | document complet |
| `GET /api/v1/files` | imports (`status`, `page`, `per_page`) |
| `GET /api/v1/stats` | totaux par niveau, service, type ; logs du jour ; imports par statut |

```bash
curl "localhost:8000/api/v1/logs?service=payment-service&level=ERROR&range=24h&size=10"
```

Erreurs : `422` paramètre invalide, `400` critères incohérents (fin < début), `404` log introuvable,
`503` Elasticsearch indisponible.

## Indicateurs (KPI)

Disponibles via l'API `GET /api/v1/kpi` (paramètres `range`, `start`, `end`, `file_id` ; voir Swagger) ;
la page d'accueil affiche le taux de conversion du jour.

| KPI | Calcul |
| --- | --- |
| Taux de conversion | commandes distinctes (`order_id`) au statut `success` / sessions uniques (RG-07, RG-08) |
| Taux d'abandon de panier | sessions avec `add_to_cart` sans `checkout` dans les 30 min / sessions avec `add_to_cart` (RG-10) |
| Taux d'erreur de paiement | `failed` / (`success` + `failed`), remboursements exclus, logs `transaction` uniquement (RG-09, RG-11) |
| Temps moyen des commandes | moyenne de `response_time_ms` sur `/api/orders` |
| Erreurs par service | logs ERROR + CRITICAL par `service` |

Sans dénominateur, le KPI affiche **N/A**, jamais 0 % (RG-12).

## Alertes (module G) et temps réel

Le conteneur `alert-worker` évalue les règles actives toutes les `ALERT_INTERVAL_SECONDS` (60 s).

| Règle par défaut | Condition | Gravité |
| --- | --- | --- |
| Pic d'erreurs de paiement | `failed` > 10 % des tentatives sur 5 min (≥ 5 tentatives) | critical |
| Erreurs serveur | > 50 logs HTTP 5xx sur 5 min | high |
| API lente | moyenne `response_time_ms` de `/api/checkout` > 2 000 ms sur 15 min | medium |
| Silence des commandes | aucun log `transaction` sur 15 min | high |
| Suspicion de fraude | > 5 paiements refusés pour une même `client_ip` sur 15 min | high |
| Produit défectueux | > 20 messages `out of stock\|price mismatch` pour un même produit en 1 h | low |

* **Une seule alerte ouverte par règle** : un nouveau dépassement incrémente son compteur (RG-13).
  Une alerte reste ouverte jusqu'à sa résolution par un utilisateur.
* **Cooldown** de 15 min après résolution (RG-14), **snooze** 30 min / 1 h / 4 h sans notification (RG-15).
* **Escalade** : niveau 2 après 15 min sans acquittement, niveau 3 + gravité relevée après 1 h (RG-16).
* **Notifications** : Slack, Discord (webhooks) et e-mail SMTP (HTML + lien vers la recherche filtrée),
  3 tentatives (1 s, 2 s). Renseigner `SLACK_WEBHOOK_URL`, `DISCORD_WEBHOOK_URL`, `SMTP_*`, `ALERT_EMAIL_TO`
  dans `.env` ; un canal non configuré est ignoré (visible dans le détail de l'alerte).
* **Pages** : *Alertes* (actives, historique, alertes/jour, top 10 des règles, MTTR ; Acquitter / Résoudre /
  Snooze / commentaire — tout utilisateur), *Règles* (admin : création, édition, activation, **Tester** sur
  les dernières 24 h).
* **Temps réel** : chaque nouvelle alerte (ou escalade) est publiée sur Redis `alerts:new` et poussée aux
  navigateurs connectés par WebSocket (Socket.IO) : notification toast, badge dans la barre de navigation et
  le titre de l'onglet, notification du navigateur et son (désactivable) pour *high* / *critical*.
  Indicateur *Temps réel* vert / rouge ; reconnexion automatique toutes les 5 s.

### Démo : importer des données et voir l'alerte

Le générateur fabrique des logs **datés de maintenant** qui dépassent une règle (à importer dans les minutes
qui suivent, car les règles regardent les 5 à 60 dernières minutes) :

```bash
python3 scripts/generate_logs.py --scenario fraud --format json --output data/samples/alert_fraud.json
```

| `--scenario` | Règle déclenchée | Gravité | Délai pour importer |
| --- | --- | --- | --- |
| `payment-spike` | Pic d'erreurs de paiement | critical | ~2 min |
| `server-errors` | Erreurs serveur | high | ~2 min |
| `fraud` | Suspicion de fraude | high | ~12 min |
| `slow-api` | API lente | medium | ~12 min |
| `defective-product` | Produit défectueux | low | ~50 min |

Importer le fichier (page **Import** → Confirmer). Au cycle suivant du worker (≤ 60 s) : la cloche s'agite,
une notification apparaît, et pour *high* / *critical* une notification du navigateur (à autoriser via
le menu utilisateur → *Activer les notifications*) et un son.
Pas de nouvelle notification si la règle a déjà une alerte ouverte (RG-13) ou a été résolue il y a moins
de 15 min (cooldown, RG-14).

## Kibana

Au démarrage, le conteneur `kibana-init` importe `kibana/export.ndjson` : data view `logs-ecommerce-*`
(par défaut), visualisations *Transactions par heure* (courbe), *Erreurs par type* (anneau),
*Top 10 des produits en erreur* (barres) et le dashboard *ShopLog Insight — vue d'ensemble*
(24 h, rafraîchissement 30 s). Il est aussi intégré dans la webapp (menu **Kibana**), avec un second onglet pour le dashboard « ML temps réel (Kafka) » (`/kibana?d=ml`, id `KIBANA_ML_DASHBOARD_ID`).

Import manuel (si besoin) :

```bash
curl -X POST "localhost:5601/api/saved_objects/_import?overwrite=true" -H "kbn-xsrf: true" \
     --form file=@kibana/export.ndjson
```

Interface Kibana : *Stack Management → Saved objects → Import* → `kibana/export.ndjson`.
Les objets sont définis dans `scripts/build_kibana_export.py` ; après modification dans Kibana,
réexporter le dashboard (*Saved objects → Export*, avec les objets liés) vers `kibana/export.ndjson`.

## Données de test

### Générer et importer avec Faker (recommandé)

`scripts/faker.sh` lance le générateur avec Faker dans un conteneur Python (rien à installer ;
Faker est mis en cache dans le volume Docker `shoplog-faker-deps`). Les logs couvrent les 24 dernières heures.

```bash
scripts/faker.sh                         # 1 000 logs variés → data/generated/logs-<date>.csv
scripts/faker.sh --upload                # idem + import dans la webapp et attente de l'indexation
scripts/faker.sh --upload --count 5000 --format json --payment-failure-rate 0.3   # démo d'alerte
scripts/faker.sh --help                  # toutes les options du générateur
```

**Jeu de données riche en anomalies** : `--anomalies N` injecte N incidents à des instants aléatoires
(sans chevauchement, au moins 25 min d'écart) dans le trafic normal, à tour de rôle parmi `payment-spike`,
`server-errors`, `fraud`, `slow-api`, `defective-product` et `outage` (20 min sans trafic, quelques HTTP 503).
La vérité terrain (type, début, fin de chaque incident) est écrite dans `<fichier>.incidents.json`,
utile pour évaluer le modèle ML.

```bash
scripts/faker.sh --upload --count 5000 --anomalies 30 --seed 2026   # 24 h, 30 incidents (5 de chaque type)
```

`--upload` s'authentifie en HTTP Basic avec le compte `analyste` (mot de passe `DEMO_USER_PASSWORD`
du `.env`) ; autre compte : `SHOPLOG_USER=admin SHOPLOG_PASSWORD=... scripts/faker.sh --upload`.

### Générateur seul

```bash
# (re)génère data/samples/ : orders_valid.csv, mixed_95_5.csv, malformed.json, payments_180_18.json
python3 scripts/generate_logs.py --samples data/samples

# fichier personnalisé (totaux reproductibles avec --seed)
python3 scripts/generate_logs.py --count 5000 --format json --payment-failure-rate 0.3 \
    --seed 7 --output data/samples/demo.json
```

Le générateur fonctionne sans dépendance ; si `Faker` est installé il l'utilise pour les valeurs cosmétiques.
Les échantillons sont horodatés sur les 24 h précédant leur génération : les régénérer avant une démo.

## Dépannage

**`POST /upload` renvoie 500 / `/health` indique `upload_dir: down`** : le dossier partagé
`data/uploads` n'est pas monté dans le conteneur. Sous WSL, cela arrive quand Docker Desktop
démarre avant que la distribution ait monté le projet (au boot de Windows). La webapp refuse
désormais de démarrer dans ce cas et Docker la relance ; sinon :

```bash
docker compose up -d --force-recreate webapp logstash
```

## Tests

```bash
docker compose --profile test run --rm --build webapp-tests      # pytest dans un conteneur
```

Tests d'acceptation manuels et résultats : [docs/tests.md](docs/tests.md).

## Arborescence

Voir [docs/architecture.md](docs/architecture.md) pour le schéma des conteneurs et des flux.

```
webapp/          Flask (factory, routes, services, templates) + Dockerfile
logstash/        pipelines csv.conf / json.conf + pipelines.yml
elasticsearch/   index templates (logs-ecommerce-*, logs-errors)
scripts/         generate_logs.py, init_es.py
webapp/app/routes/api.py   API v1 (APIFlask, schémas marshmallow → OpenAPI)
data/uploads/    volume partagé webapp ↔ logstash (ne pas modifier à la main)
data/samples/    fichiers de démonstration
```

## Configuration (`.env`)

Toutes les variables sont listées dans [.env.example](.env.example). Aucune valeur sensible n'est
codée en dur ; `.env` ne doit jamais être versionné.

## Dashboard Power BI

Un dashboard Power BI de 4 pages (Vue d'ensemble, Ventes & paiements, Erreurs & performance,
Clients & fraude) est généré sous forme de projet `.pbip` (fichiers texte, versionnables).

```bash
python3 scripts/export_powerbi.py   # exporte les logs d'Elasticsearch -> data/powerbi/*.csv (sans doublons)
python3 scripts/build_powerbi.py    # (re)génère powerbi/ShopLog.pbip (modèle, mesures DAX, thème, pages)
```

Ouvrir `powerbi/ShopLog.pbip` dans Power BI Desktop (sous Windows :
`\\wsl.localhost\Ubuntu\home\usr10\MINI-PROJET-ELK\powerbi\ShopLog.pbip`), puis **Accueil > Actualiser**.
Après un nouvel import de logs : relancer `export_powerbi.py` puis **Actualiser** dans Power BI.
Le dossier des CSV est le paramètre `DossierDonnees` (Transformer les données > Gérer les paramètres).

Le modèle est un schéma en étoile (constellation) : 7 dimensions (`Dim_Date`, `Dim_Service`, `Dim_Niveau`,
`Dim_TypeLog`, `Dim_Paiement`, `Dim_Pays`, `Dim_Endpoint`), 6 tables de faits (`Fait_Logs`, `Fait_Transactions`,
`Fait_Incidents`, `Fait_Activite`, `Fait_Fraude`, `Fait_Rejets`), 29 mesures DAX et 27 relations. Les deux requêtes
de staging (`Staging_Logs`, `Staging_Rejets`) lisent les CSV une seule fois.

## Détection d'anomalies (machine learning)

Isolation Forest sur des fenêtres de 15 minutes (volume, taux d'échec de paiement, erreurs, temps de réponse,
fraudes, utilisateurs). Nécessite `data/powerbi/logs.csv` (voir ci-dessus).

```bash
docker build -t shoplog-ml ml
docker run --rm -u "$(id -u):$(id -g)" -e MPLCONFIGDIR=/tmp \
  -v "$PWD/data/powerbi:/data:ro" -v "$PWD/ml/output:/out" shoplog-ml
```

Résultats dans `ml/output/` : `anomalies_15min.csv`, `metrics.json`, `anomalies.png`, `model.joblib`.

Fenêtres sans log de performance : le temps de réponse manquant est tiré au hasard (graine fixe) parmi les
valeurs observées. Le remplir avec la médiane créait un pic artificiel (2/3 des fenêtres sur la même valeur)
qui rendait « isolée » toute fenêtre ayant un vrai temps de réponse (faux positif « temps de réponse élevé »).

## Streaming temps réel (Kafka) + ML sur le flux

```
stream-producer ──► Kafka `ecommerce-logs` ──┬──► logstash (kafka-logs.conf) ──► ES logs-ecommerce-*   (Kibana, recherche, alert-worker)
 (trafic simulé,      3 partitions,          │
  incident toutes     clé = service          └──► stream-ml : fenêtres de 15 s ──► Isolation Forest
  les 3 min)                                          │
                                                      ├──► Kafka `ml-scores` ──► logstash (kafka-ml.conf) ──► ES ml-scores-*
                                                      └──► anomalie : Mongo `alerts` + Redis `alerts:new` ──► cloche WebSocket de la webapp
```

| Service | Rôle |
| --- | --- |
| `kafka` | broker Kafka 3.8 en mode KRaft (sans ZooKeeper). Réseau Docker : `kafka:9092`, hôte : `localhost:9094` |
| `kafka-init` | crée les topics `ecommerce-logs` (3 partitions) et `ml-scores` |
| `stream-producer` | `streaming/producer.py` : ~1 évènement/s (Poisson), même schéma que `generate_logs.py` ; toutes les `INCIDENT_EVERY_SECONDS` (180 s), un incident de 20 s, à tour de rôle parmi `INCIDENT_TYPES` (voir ci-dessous) |
| `stream-ml` | `streaming/stream_ml.py` : consommateur Kafka, fenêtres glissantes non chevauchantes (*tumbling*) de 15 s en temps de l'évènement, score Isolation Forest, explication (2 variables les plus déviantes), alerte « Anomalie détectée par le modèle ML (temps réel) » dans `/alerts` |
| `logstash` | 2 pipelines en plus : `kafka-logs` (mêmes contrôles RG-03 que le JSON, id = topic/partition/offset donc rejouer le topic ne crée pas de doublon) et `kafka-ml` |
| `kafka-ui` (optionnel) | `docker compose --profile tools up -d kafka-ui` puis http://localhost:8081 (topics, messages, lag) |

```bash
docker compose up -d                                # toute la stack, streaming compris
docker compose logs -f stream-ml stream-producer   # fenêtres scorées, ANOMALY lors des incidents
```

Une alerte ML est ouverte au plus une fois (comme RG-13) : les fenêtres anormales suivantes incrémentent ses
`occurrences`. Gravité `critical` si score ≥ `ML_CRITICAL_SCORE`, sinon `high`. Une fenêtre sans aucun
évènement (panne) est elle aussi évaluée.

Incidents simulés (`INCIDENT_TYPES=payment,fraud,slow-api,outage`) :

| Type | Simulation |
| --- | --- |
| `payment` | trafic ×10, paiements uniquement, 30 % refusés |
| `fraud` | trafic ×4, détections de fraude + paiements refusés depuis une même IP |
| `slow-api` | trafic ×3, `/api/checkout` répond en 2,5 à 3,6 s |
| `outage` | le trafic tombe à 5 %, les requêtes restantes échouent en HTTP 503 |

**Dashboard Kibana** « ShopLog Insight — ML temps réel (Kafka) » (importé par `kibana-init`, source
`scripts/build_kibana_ml.py`) : score vs seuil, fenêtres anormales (ML) vs fenêtres en alerte (règle 10 %),
trafic, taux d'échec, temps de réponse, et la liste des fenêtres anormales avec leur explication.
Rafraîchissement toutes les 10 s sur les 30 dernières minutes.

### Modèle utilisé sur le flux

Le modèle batch (`model.joblib`) ne se transpose pas au flux : il est appris sur 195 fenêtres d'imports
historiques composés surtout de transactions, dont le mélange de types de logs est très différent du trafic en
direct (décalage de distribution). `streaming/train_stream_model.py` entraîne `ml/output/model_stream.joblib`
sur 3 000 fenêtres du trafic simulé, **avec le même code de calcul des variables que le service en ligne**
(`streaming/features.py`), puis l'évalue sur 1 000 fenêtres normales + 300 fenêtres d'incident des 4 types
(`ml/output/metrics_stream.json`) :

| Méthode | Précision | Rappel | F1 |
| --- | --- | --- | --- |
| Règle « échec > 10 % » | 0,58 | 0,63 | 0,60 |
| Isolation Forest batch (`model.joblib`) | 0,61 | 0,86 | 0,72 |
| **Isolation Forest flux (`model_stream.joblib`)** | **0,96** | **0,98** | **0,97** |

Rappel par type d'incident (le modèle n'a vu que du trafic normal à l'entraînement) :

| Incident | ML flux | Règle 10 % |
| --- | --- | --- |
| paiement | 0,98 | 1,00 |
| fraude | 1,00 | 1,00 |
| API lente | 0,92 | 0,15 |
| panne de trafic | 1,00 | 0,00 |

Faux positifs sur le trafic normal : 1,2 % des fenêtres.

```bash
# ré-entraîner (à refaire si STREAM_RATE ou STREAM_WINDOW_SECONDS change : --rate / --window)
docker compose run --rm --no-deps -v "$PWD/ml/output:/out" stream-ml python train_stream_model.py --out /out
docker compose restart stream-ml
# tests unitaires du streaming (fenêtres, données tardives, séparation normal / incident)
docker compose run --rm --no-deps stream-ml python -m pytest -q -p no:cacheprovider tests
```

Mémoire : Kafka ajoute ~400 Mo (`KAFKA_HEAP_OPTS=-Xms256m -Xmx256m`), les deux services Python ~150 Mo chacun.
