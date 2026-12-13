# HLS to MP4 Downloader

Application web complète qui télécharge un flux HLS (`.m3u8`) que vous êtes autorisé à enregistrer, le convertit en MP4 lisible et fournit un lien de téléchargement direct valable **exactement 6 heures**.

- **Backend** : Python 3.12, FastAPI, Uvicorn, FFmpeg/FFprobe.
- **Frontend** : HTML5, CSS3, JavaScript, sans dépendance externe.
- **Stockage** : volume persistant Railway (`/data`) ou stockage objet S3 (Cloudflare R2, Backblaze B2, AWS S3, MinIO).
- **Déploiement** : Dockerfile + `railway.json`, prêt pour un dépôt GitHub connecté à Railway.

---

## 1. Fonctionnalités

- Formulaire **URL M3U8** (obligatoire) et **Referer** (facultatif).
- Progression **réelle** : nombre de segments réellement téléchargés, puis temps de sortie FFmpeg réel.
- États affichés : en attente, analyse du flux, téléchargement, conversion, finalisation, terminé, erreur.
- Taille du fichier, durée, résolution, temps restant avant expiration.
- Bouton **Copier** le lien et bouton **Télécharger le MP4**.
- Interface responsive (mobile, tablette, ordinateur), thème sombre, accessibilité clavier.
- Plusieurs conversions simultanées, file d'attente bornée, limitation par adresse IP.
- Nettoyage automatique : fichier **et** métadonnées supprimés à l'expiration, réponse HTTP **410** ensuite.
- Protection SSRF sur l'URL initiale, **chaque redirection** et **chaque segment**.
- Aucune URL sensible dans les journaux (seul l'hôte est journalisé).
- DRM, SAMPLE-AES et clés propriétaires refusés.

---

## 2. Fonctionnement

1. Validation de l'URL (http/https, identifiants interdits, résolution DNS publique).
2. Téléchargement de la playlist maître ou média.
3. Choix de la meilleure variante sous `MAX_VIDEO_HEIGHT`, en préférant l'audio AAC.
4. Téléchargement des segments vidéo et audio en parallèle (6 par défaut), avec :
   - support MPEG-TS et fMP4 (`EXT-X-MAP`, `EXT-X-BYTERANGE`),
   - déchiffrement **AES-128** standard (IV explicite ou IV = numéro de séquence).
5. Écriture de playlists locales, sans accès réseau pour FFmpeg (`-protocol_whitelist file,crypto,data`).
6. Remux rapide (`-c copy`) si H.264/H.265 + AAC/MP3 ; sinon transcodage H.264/AAC de compatibilité.
7. Vérification du fichier produit avec FFprobe (format MP4, piste vidéo, durée).
8. Écriture dans le stockage, génération du lien aléatoire, expiration à `date de fin + 6 h`.
9. Boucle de nettoyage toutes les 60 secondes.

> FFmpeg ne télécharge jamais rien lui-même : le serveur télécharge et déchiffre tous les segments, ce qui empêche un segment piégé de contourner la protection SSRF.

---

## 3. Structure du projet

```
main.py                 # point d'entrée Uvicorn (app FastAPI)
app/
  config.py             # configuration par variables d'environnement
  errors.py             # erreurs typées + messages utilisateur
  security.py           # validation d'URL, anti-SSRF, client HTTP, rate limit
  hls.py                # analyse des playlists, téléchargement, AES-128
  media.py              # FFmpeg : remux, transcodage, progression, vérification
  storage.py            # stockage local (volume) ou S3, métadonnées
  jobs.py               # file de conversions, progression, expiration, nettoyage
  server.py             # routes API, page HTML, en-têtes de sécurité
templates/index.html    # interface
static/css/style.css    # styles responsives
static/js/app.js        # logique de l'interface (suivi réel)
requirements.txt
Dockerfile
railway.json
.env.example
README.md
```

---

## 4. Démarrage local

Prérequis : Python 3.12+ et FFmpeg 6+ (`ffmpeg` et `ffprobe` dans le `PATH`).

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

export STORAGE_DIR=./data
export FFMPEG_BIN=ffmpeg
export FFPROBE_BIN=ffprobe

uvicorn main:app --host 127.0.0.1 --port 8000
```

Ouvrez <http://127.0.0.1:8000>. Documentation interactive : <http://127.0.0.1:8000/api/docs>.

Avec Docker :

```bash
docker build -t hls-to-mp4 .
docker run --rm -p 8000:8000 -e PORT=8000 -v hls_data:/data hls-to-mp4
```

Test local d'un flux privé (serveur HLS sur `127.0.0.1`) : ajoutez `ALLOW_PRIVATE_NETWORK=true`. **Ne l'activez jamais en production** : cela désactive la protection SSRF.

---

## 5. Variables d'environnement

Toutes les valeurs sont facultatives ; les valeurs par défaut conviennent à Railway.

| Variable | Défaut | Rôle |
|---|---|---|
| `PORT` | `8080` (image) | Port HTTP fourni par Railway. |
| `STORAGE_BACKEND` | `local` | `local` (volume) ou `s3` (stockage objet). |
| `STORAGE_DIR` | `/data/hls` | Dossier du volume en mode local. |
| `S3_BUCKET` | — | Bucket obligatoire en mode `s3`. |
| `S3_ENDPOINT` | — | Ex. R2 : `https://<id>.r2.cloudflarestorage.com`. |
| `S3_REGION` | `auto` | `auto` pour R2, région réelle pour AWS/B2. |
| `S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` | — | Identifiants du stockage objet. |
| `S3_PREFIX` | `hls-to-mp4` | Préfixe des objets. |
| `S3_ADDRESSING_STYLE` | `auto` | `path` pour MinIO ou certains endpoints. |
| `PUBLIC_BASE_URL` | — | URL publique pour les liens (sinon déduite de la requête). |
| `MAX_FILE_MB` | `512` | Taille maximale du MP4 produit. |
| `MAX_SEGMENT_MB` | `64` | Taille maximale d'un segment téléchargé. |
| `MAX_DURATION_SECONDS` | `10800` | Durée maximale du flux (3 h). |
| `MAX_VIDEO_HEIGHT` | `1080` | Variante la plus haute acceptée. |
| `JOB_TIMEOUT_SECONDS` | `1800` | Durée maximale d'une conversion. |
| `SEGMENT_CONCURRENCY` | `6` | Téléchargements parallèles par conversion. |
| `MAX_CONCURRENT_JOBS` | `2` | Conversions réellement simultanées. |
| `MAX_QUEUED_JOBS` | `4` | Conversions en attente avant refus (HTTP 429). |
| `RATE_LIMIT_CONVERSIONS` | `6` | Demandes par IP et par fenêtre. |
| `RATE_LIMIT_WINDOW_SECONDS` | `900` | Fenêtre de limitation. |
| `CLEANUP_INTERVAL_SECONDS` | `60` | Période du nettoyage des fichiers expirés. |
| `ALLOW_PRIVATE_NETWORK` | `false` | **Développement seulement.** Autorise les IP privées. |
| `FFMPEG_BIN` / `FFPROBE_BIN` | `ffmpeg` / `ffprobe` | Chemins des binaires. |
| `CORS_ORIGINS` | — | Origines autorisées, séparées par des virgules (frontend externe). |

---

## 6. Déploiement sur Railway

### 6.1 Depuis GitHub

1. Poussez ce dépôt sur GitHub.
2. Dans Railway : **New Project → Deploy from GitHub repo**, puis sélectionnez le dépôt.
3. Railway lit `railway.json` et construit le `Dockerfile` (FFmpeg inclus). Aucun buildpack n'est nécessaire.
4. **Settings → Networking → Generate Domain** pour obtenir `https://<projet>.up.railway.app`.
5. Vérifiez **Settings → Deploy → Healthcheck Path** : `/api/health`.

### 6.2 Stockage : volume ou objet (obligatoire pour la persistance)

Le disque d'un conteneur Railway est **éphémère** : un redémarrage ou un redéploiement l'efface. Choisissez une des deux options.

**Option A — Volume Railway (recommandée pour démarrer)**

1. Service → **Volumes → Add Volume**, point de montage **`/data`**.
2. L'image utilise déjà `STORAGE_DIR=/data/hls` ; ne changez rien.
3. Les MP4 et leurs métadonnées survivent aux redémarrages : un lien valide reste valide après un redéploiement.

**Option B — Stockage objet S3 compatible (sans volume)**

1. Créez un bucket chez Cloudflare R2 (offre gratuite), Backblaze B2, AWS S3 ou MinIO.
2. Générez une clé d'accès limitée à ce bucket (lecture/écriture/suppression).
3. Ajoutez les variables dans Railway :

```
STORAGE_BACKEND=s3
S3_BUCKET=mon-bucket-hls
S3_ENDPOINT=https://<accountid>.r2.cloudflarestorage.com
S3_REGION=auto
S3_ACCESS_KEY_ID=...
S3_SECRET_ACCESS_KEY=...
S3_PREFIX=hls-to-mp4
```

Aucune règle CORS publique n'est nécessaire : le serveur signe une URL courte et relaie le fichier lui-même.
Le bucket peut recevoir une règle de cycle de vie (expiration automatique des objets après 1 jour) comme filet de sécurité.

### 6.3 Variables utiles en production

- `PUBLIC_BASE_URL=https://<projet>.up.railway.app` : garantit des liens absolus corrects derrière le proxy Railway (sinon l'URL est déduite de la requête).
- `MAX_FILE_MB`, `MAX_CONCURRENT_JOBS`, `JOB_TIMEOUT_SECONDS` : adaptez-les à la mémoire et au CPU du plan Railway.
- Ne définissez **jamais** `ALLOW_PRIVATE_NETWORK=true` sur Railway.

### 6.4 Ressources

FFmpeg est gourmand en CPU. Sur Railway, un conteneur avec **au moins 1 Go de RAM** est recommandé ; le transcodage H.264 d'une longue vidéo peut prendre plusieurs minutes. Le remux (`-c copy`) est quasi instantané.

### 6.5 Après un redémarrage

- Les conversions en cours sont interrompues (fichiers temporaires dans `/tmp`).
- Les fichiers terminés restent téléchargeables jusqu'à leur expiration, car métadonnées et fichiers sont dans le stockage persistant.
- Une nouvelle instance recharge les métadonnées au premier appel ou lors du nettoyage.

---

## 7. API REST

| Méthode | Chemin | Description |
|---|---|---|
| `POST` | `/api/convert` | Lance une conversion. Corps : `{"url": "...", "referer": "..."}`. Réponse `202` avec l'ID. |
| `GET` | `/api/status/{id}` | État, progression, taille, durée, lien, erreur. |
| `GET` | `/api/download/{id}` | Téléchargement direct (`video/mp4`, `attachment`). |
| `GET` | `/download/{id}` | Même lien public (forme du cahier des charges). |
| `GET` | `/api/health` | Santé du service, FFmpeg, stockage, charge. |
| `GET` | `/api/docs` | Documentation OpenAPI interactive. |

Exemple :

```bash
curl -X POST https://mon-projet.up.railway.app/api/convert \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://exemple.com/video/master.m3u8"}'

curl https://mon-projet.up.railway.app/api/status/IDENTIFIANT

curl -OJ https://mon-projet.up.railway.app/download/IDENTIFIANT
```

Réponse de statut (extrait) :

```json
{
  "id": "XnLuqaTrw34aE3J5ogfBznzjM-NYEd61",
  "status": "completed",
  "phase": "Terminé",
  "progress": 100.0,
  "file_size": 66978277,
  "file_size_label": "63.9 Mo",
  "duration": 634.6,
  "duration_label": "10 min 35 s",
  "resolution": "848x480",
  "download_url": "https://mon-projet.up.railway.app/download/XnLuqaTrw34aE3J5ogfBznzjM-NYEd61",
  "expires_at": "2026-12-13T19:29:44Z",
  "expires_in": 21599,
  "error": null
}
```

### Codes d'erreur

| Code | HTTP | Signification |
|---|---|---|
| `invalid_url` | 400 | URL absente, mal formée ou schéma non http(s). |
| `invalid_referer` | 400 | Referer invalide. |
| `blocked_address` | 400 | Adresse privée, locale, réservée ou redirection interdite (SSRF). |
| `source_unavailable` | 502 | Flux inaccessible, vide ou réponse invalide. |
| `referer_rejected` | 403 | Le serveur source renvoie 401/403 (Referer manquant ou refusé). |
| `unsupported_stream` | 422 | Playlist illisible, DRM, chiffrement non pris en charge. |
| `file_too_large` | 413 | Flux ou fichier au-delà de la limite. |
| `duration_too_long` | 413 | Durée supérieure à `MAX_DURATION_SECONDS`. |
| `ffmpeg_error` | 500 | Échec de FFmpeg. |
| `conversion_failed` | 500 | MP4 absent ou illisible après conversion. |
| `timeout` | 504 | `JOB_TIMEOUT_SECONDS` dépassé. |
| `storage_unavailable` | 503 | Volume ou bucket inaccessible. |
| `too_many_jobs` | 429 | File d'attente pleine. |
| `rate_limited` | 429 | Limite par IP atteinte (`Retry-After` fourni). |
| `not_found` | 404 | ID inconnu. |
| `not_ready` | 409 | Fichier pas encore prêt. |
| `link_expired` | 410 | Lien expiré, fichier et métadonnées supprimés. |

---

## 8. Sécurité et conformité

- **Validation stricte** : seuls `http` et `https`, pas d'identifiants dans l'URL, longueur limitée, caractères de contrôle refusés.
- **Anti-SSRF** : résolution DNS de l'URL et de **chaque redirection** ; rejet des adresses privées, loopback, link-local, multicast, réservées, CGNAT et des noms internes (`localhost`, `.local`, `.internal`, métadonnées cloud).
- **Redirections** : maximum 5, revérifiées une par une.
- **FFmpeg isolé** : aucune prise réseau (`-protocol_whitelist file,crypto,data`), uniquement des fichiers locaux déjà validés.
- **Abus** : file d'attente et conversions simultanées bornées, limite par IP, taille de playlist/segment/fichier et durée maximales.
- **Liens** : identifiants aléatoires de 32 caractères (`secrets.token_urlsafe`), validés par expression régulière, expiration contrôlée à chaque téléchargement, HTTP 410 après expiration.
- **Journaux** : aucune URL complète, aucune requête, aucune clé. Seul l'hôte source est journalisé ; les erreurs FFmpeg sont nettoyées des URL.
- **En-têtes** : CSP, `X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy`, `Cache-Control: no-store` sur l'API.
- **DRM** : les playlists contenant Widevine, PlayReady, FairPlay, `skd://` ou `SAMPLE-AES` sont refusées avec un message explicite. Aucun contournement n'est implémenté.
- **Usage** : ne traitez que des flux dont vous détenez les droits ou que le diffuseur autorise.

---

## 9. Tests réalisés

Tests exécutés avec FFmpeg 7+/N-129927 sur Linux, stockage local et stockage S3 compatible (moto).

| Test | Résultat observé |
|---|---|
| Flux HLS de démonstration Mux (MPEG-TS, 634 s) | Remux en 1,9 s, MP4 66,9 Mo, H.264 848×480 + AAC, lien `200 video/mp4` + `attachment`. |
| Flux HLS Apple fMP4 avec **audio séparé** (600 s, `EXT-X-MAP` + byte ranges) | Remux en 1,9 s, MP4 95,1 Mo, H.264 768×432 + AAC issu de la piste audio séparée. |
| Flux HLS local **chiffré AES-128** | Déchiffrement correct, MP4 2,3 Mo / 24 s lisible. |
| Flux local exigeant un Referer | Sans Referer → erreur `referer_rejected` ; avec le bon Referer → conversion réussie. |
| Playlist DRM (`SAMPLE-AES` / `skd://`) | Erreur `unsupported_stream`, aucun téléchargement. |
| URL privée (`127.0.0.1`), link-local (`169.254.169.254`), `localhost`, `ftp://` | `400` / `blocked_address` / `invalid_url`. |
| Expiration forcée d'un fichier | `GET /download/...` → `410 link_expired`, fichier et métadonnées supprimés. |
| Même test avec stockage S3 | Upload, URL signée relue par le serveur, téléchargement OK, suppression des objets à l'expiration. |
| Deux conversions en parallèle | Les deux terminées, deux fichiers distincts téléchargeables. |
| 5 demandes simultanées, 1 emplacement, aucune file | 1 × `202`, 4 × `429 too_many_jobs`. |
| Limite 1 demande par fenêtre | 1 × `202`, 1 × `429 rate_limited` + `Retry-After: 900`. |
| Redémarrage du serveur avec metadata persistée | Ancien lien toujours valide (`200 video/mp4`), lien reconstruit avec l'URL publique courante. |
| Interface navigateur (ordinateur et mobile 390 px) | Conversion complète via le formulaire, progression, taille, durée, copie du lien `200 video/mp4`, aucun message console. |

---

## 10. Limites connues

- **Direct (live)** : la playlist est figée au moment de la demande (fenêtre disponible) ; ce n'est pas un enregistrement continu.
- **DRM** : aucun flux protégé n'est traité.
- **DASH / MP4 direct** : non pris en charge ; l'entrée doit être HLS.
- **Disque éphémère** : sans volume `/data` ni stockage S3, un redémarrage supprime les fichiers.
- **DNS rebinding** : chaque requête est revalidée, mais une résolution DNS changeant entre la validation et la connexion reste un risque résiduel très faible (pas de proxy sortant, pas d'accès aux métadonnées cloud).
- **HLS chiffré** : AES-128 standard uniquement ; SAMPLE-AES et clés propriétaires refusés.

---

## 11. Dépannage

| Symptôme | Cause probable | Solution |
|---|---|---|
| `/api/health` répond `503` | FFmpeg absent ou stockage inaccessible | Vérifiez `FFMPEG_BIN`, le volume `/data`, les variables S3. |
| `storage_unavailable` en local | Volume non monté ou droits insuffisants | Montez un volume sur `/data` (utilisateur `appuser`, uid 10001). |
| `referer_rejected` | Le CDN exige une page d'origine | Renseignez le Referer exact du site. |
| `429 too_many_jobs` | File pleine | Attendez, ou augmentez `MAX_QUEUED_JOBS` / `MAX_CONCURRENT_JOBS`. |
| Conversion très lente | Transcodage H.264 d'une longue vidéo | Le remux est automatique quand les codecs sont compatibles ; sinon réduisez `MAX_VIDEO_HEIGHT`. |
| Redémarrage : conversions perdues | `/tmp` éphémère | Comportement attendu ; les fichiers terminés restent disponibles. |

---

## 12. Usage

Cet outil est destiné à un usage personnel et légal : archivage de contenus libres, cours, vidéos dont vous détenez les droits, ou flux dont le diffuseur autorise l'enregistrement. Le respect des conditions d'utilisation et du droit d'auteur relève de la responsabilité de l'utilisateur.
