# Tests — ShopLog Insight

## Tests automatisés (pytest)

```bash
docker compose --profile test run --rm --build webapp-tests
```

| Fichier | Couvre |
| --- | --- |
| `webapp/tests/test_validation.py` | extension, taille, SHA-256, colonnes CSV, JSON malformé, TXT, RG-03, normalisation |
| `webapp/tests/test_ingestion.py` | cycle de statut, doublons (RG-06), suivi ES (RG-05), délai max, reprise après redémarrage |
| `webapp/tests/test_routes.py` | routes upload / confirm / cancel / status, 404, 413, /health |
| `webapp/tests/test_search.py` | critères (RG-18), Query DSL, tri, pagination, fenêtre 10 000, facettes, stats, export PIT + search_after |
| `webapp/tests/test_api.py` | API v1 (APIFlask) avec ES simulé : spec OpenAPI, validation 422/400, détail 404, historique, pages Recherche / Résultats / Historique, export CSV |

| `webapp/tests/test_kpi.py` | KPI : RG-07/08 (commandes distinctes), RG-09 (remboursements exclus), RG-10 (abandon 30 min, cas limites), RG-12 (N/A), page d'accueil |

| `webapp/tests/test_security_alerts.py` | connexion, bcrypt, redirection sûre, T-08 (403), Basic auth API, rate limit par utilisateur, cache par utilisateur (RG-24), actions sur alertes (RG-17), CRUD + test des règles, WebSocket (refus anonyme, relais `new_alert`) |
| `alert_worker/tests/test_alerting.py` | évaluation des 3 types de règles (ratio, count groupé, moyenne, regex, absence), silencing (RG-13), cooldown (RG-14), snooze (RG-15), escalade (RG-16) avec horloge simulée, simulation 24 h, payloads Slack / Discord / e-mail, 3 tentatives |

Dernière exécution : **138 passed, 1 skipped** (2026-11-30).

## Tests d'acceptation

| Test | Procédure | Attendu | Résultat | Date |
| --- | --- | --- | --- | --- |
| T-01 | Import `data/samples/orders_valid.csv` | 1 000 docs en < 10 s | ✅ 1 000 indexés, 0 rejeté ; 4,7 à 7,7 s (Logstash chaud). ⚠️ 1ᵉʳ import juste après un (re)démarrage de Logstash : ~30 s (préchauffage JVM + relecture des anciens fichiers) | 2026-11-26 |
| T-02 | Import `data/samples/malformed.json` | refus « JSON malformé », 0 doc | ✅ HTTP 400 « JSON malformé — ligne 2, colonne 260 », statut `error`, aucun fichier transmis à Logstash | 2026-11-26 |
| T-03 | Import `data/samples/mixed_95_5.csv` | 95 indexés, 5 rejetés | ✅ 95 dans `logs-ecommerce-*`, 5 dans `logs-errors`, statut `done` en ~6 s | 2026-11-26 |
| T-04 | `GET /api/v1/search?service=payment-service&level=ERROR&start=<now-24h>&end=<now>` | résultats conformes, total exact | ✅ total API = 437 = `_count` direct sur Elasticsearch avec la même requête ; uniquement ERROR / payment-service | 2026-11-26 |
| T-05 | `GET /results/export.csv` avec les mêmes filtres | CSV identique aux résultats | ✅ 437 lignes ; mêmes `_id` et même ordre que l'API paginée (9 pages × 50 ; 1 × 500) | 2026-11-26 |
| T-06 | Import `payments_180_18.json` puis `GET /api/v1/kpi?file_id=<id>` | taux d'échec affiché 10 % | ✅ `payment_error_rate.value` = 10.0 (18 / 180 tentatives) ; conversion et abandon « N/A » (aucune session dans ce fichier, RG-12) | 2026-11-26 |
| T-07 | `docker compose down` puis `docker compose up -d` | index et historique conservés | ✅ avant / après : 12 380 docs ES, 17 imports, 2 recherches, dashboard Kibana présent ; relecture Logstash sans doublon | 2026-11-26 |
| T-08 | Compte `analyste` (rôle user) sur `/admin/rules` | 403 | ✅ 403 ; `admin` → 200 ; également 403 sur les POST toggle / test | 2026-11-30 |
| T-09 | 200 transactions sur 5 min dont 30 % refusées (import) | alerte critical + Slack < 2 min | ✅ alerte « Pic d'erreurs de paiement » (30 %) : Slack **et** Discord (webhook simulé sur le réseau Docker) + événement WebSocket `new_alert` reçu **38,8 s** après la confirmation de l'import | 2026-11-30 |
| T-10 | Dépassement maintenu 20 min | 1 seule alerte, pas de doublon | ✅ test automatisé (horloge simulée, 21 cycles) : 1 alerte, 21 occurrences, 1 notification. En réel : cycle suivant → `occurrences: 2`, toujours 2 appels webhook | 2026-11-30 |

Mesure : délai entre `POST /upload/<id>/confirm` et le statut `done` (script de test HTTP).
Après redémarrage de Logstash, les fichiers déjà importés sont relus sans doublon (`document_id` déterministes) — vérifié : 5 docs dans `logs-errors` avant et après.

Vérification côté Elasticsearch (remplacer `<file_id>`, visible sur la page Fichiers) :

```bash
curl -s "localhost:9200/logs-ecommerce-*/_count?q=file_id:<file_id>"
curl -s "localhost:9200/logs-errors/_count?q=file_id:<file_id>"
```

Durée T-01 : écart entre `processing_started_at` et `done_at` du document Mongo :

```bash
docker compose exec mongodb mongosh shoplog --quiet --eval \
  'db.files.find({original_name:"orders_valid.csv"},{processing_started_at:1,done_at:1}).sort({uploaded_at:-1}).limit(1)'
```

Vérification T-04 (vérité terrain Elasticsearch) :

```bash
curl -s -H 'Content-Type: application/json' localhost:9200/logs-ecommerce-*/_count -d '{"query":{"bool":{"filter":[
  {"term":{"service":"payment-service"}},{"term":{"level":"ERROR"}},
  {"range":{"@timestamp":{"gte":"<start>","lte":"<end>"}}}]}}}'
```

Contrôles complémentaires (sprint 3) : fin < début → HTTP 400 sans requête ES (RG-18) ; `level=LOUD` → 422 ;
la pagination DataTables n'ajoute pas d'entrée d'historique ; « Relancer » redirige vers les mêmes critères.
