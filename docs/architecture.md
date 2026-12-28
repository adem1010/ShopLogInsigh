# Architecture — ShopLog Insight

## Conteneurs (réseau bridge `shoplog-net`)

```
                        navigateur
             ┌────────────────┴─────────────────┐
             │ :8000                            │ :5601
      ┌──────▼──────┐                    ┌──────▼──────┐
      │   webapp    │                    │   kibana    │
      │ Flask +     │                    └──────┬──────┘
      │ Gunicorn/   │                           │
      │ eventlet    │──── count / search ───┐   │
      └─┬───┬────┬──┘                       │   │
        │   │    │ write                ┌───▼───▼──────┐
        │   │    └──► ./data/uploads ──►│ logstash     │──bulk──►┌───────────────┐
        │   │         (volume partagé)  │ csv / json   │         │ elasticsearch │
        │   │                           └──────────────┘         │  :9200        │
        │   │                                                    │ logs-ecommerce-*
        │   └── files, searches, users, alerts ──► ┌──────────┐  │ logs-errors   │
        │                                          │ mongodb  │  └───────────────┘
        └── cache, sessions, rate limit, pub/sub ─►│ redis    │
                                                   └──────────┘
   (sprint 5) alert-worker : lit ES, écrit Mongo `alerts`, publie Redis `alerts:new`
   (sprint 6) logstash stream.conf : input http :8080 + redis `ecommerce:events`
   (streaming) stream-producer → Kafka `ecommerce-logs` → logstash kafka-logs.conf → ES ;
               stream-ml (Isolation Forest, fenêtres 15 s) → Kafka `ml-scores` → ES `ml-scores-*`
               + Mongo `alerts` / Redis `alerts:new` (voir README « Streaming temps réel »)
```

| Conteneur | Image | Rôle | Volume |
| --- | --- | --- | --- |
| elasticsearch | elasticsearch:8.15 | stockage + recherche | `es-data` |
| logstash | logstash:8.15 | parsing, enrichissement (date, types, geoip), routage | `./data/uploads` (ro) |
| kibana | kibana:8.15 | visualisations, dashboard | — |
| mongodb | mongo:7 | métadonnées (`files`, `searches`, `users`, `alert_rules`, `alerts`) | `mongo-data` |
| redis | redis:7 | cache, sessions, rate limit, pub/sub temps réel | `redis-data` |
| webapp | build `webapp/Dockerfile` | interface + API | `./data/uploads` |
| kafka | apache/kafka:3.8 (KRaft) | bus d'évènements temps réel | `kafka-data` |
| stream-producer / stream-ml | build `streaming/Dockerfile` | trafic simulé / ML temps réel sur le flux | `./ml/output` (ro) |

Démarrage ordonné par `depends_on: condition: service_healthy` ; chaque service a un health check.

## Flux d'import (US-01/02/03, RG-01 à RG-06)

```
POST /upload ──► .staging/<id>.raw ──► contrôles (extension, taille, structure, SHA-256)
                    │                        │ KO → Mongo files.status = error (rien n'est indexé)
                    ▼ OK
           Mongo files.status = validated  + aperçu 10 lignes + détection doublon
                    │
POST /upload/<id>/confirm  (force=true si doublon, RG-06)
                    │
           normalisation  ──► data/uploads/<id>.csv | <id>.json   (écriture atomique : .part + rename)
                    │                         │
           status = processing                ▼
                    │                 Logstash (file input, 1 s)
                    │                   ├─ file_id ← nom du fichier
                    │                   ├─ document_id = SHA-256(file_id, n° ligne, ligne brute) → idempotent
                    │                   ├─ RG-03 KO → index logs-errors
                    │                   └─ OK → date, types, geoip → logs-ecommerce-AAAA.MM.JJ
                    ▼
     tâche de suivi (1 s) : count(file_id) dans les deux index
       indexés + rejetés = total et stable ─► done   (RG-05)
       délai dépassé                        ─► error
```

Choix notables :

* **Normalisation côté webapp** : le CSV est réécrit dans un ordre de colonnes canonique
  (`CANONICAL_FIELDS`, identique à `csv.conf`), le JSON/TXT en JSON lines, `@timestamp` renommé
  `timestamp` (le champ `@timestamp` est réservé dans Logstash) et un numéro de ligne `row` est ajouté.
  Logstash n'a donc qu'un format par pipeline.
* **ECS désactivé** dans Logstash pour que le champ métier `event` (user_activity) ne heurte pas
  l'objet ECS `event.*`.
* **`sincedb_path => /dev/null`** (dev) : au redémarrage de Logstash tous les fichiers sont relus,
  sans doublon grâce aux `document_id` déterministes.
* **`index.mapping.ignore_malformed`** : une valeur numérique invalide n'entraîne pas la perte du document.
