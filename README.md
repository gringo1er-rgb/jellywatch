<p align="center">
  <img src="app/static/icon.svg" alt="JellyWatch Logo" width="104" />
</p>

<h1 align="center">JellyWatch</h1>

<p align="center">
  <strong>Serveur léger Docker de supervision administrateur, d'audit de connexions et de géolocalisation MaxMind pour Jellyfin</strong><br/>
  Qui regarde quoi en temps réel · Historique 24/7 SQLite · Carte OpenStreetMap · Messagerie client · Détection d'usurpation de compte
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Docker-GHCR%20amd64%20%7C%20arm64-2496ED?style=flat-square&logo=docker&logoColor=white" alt="Docker GHCR" />
  <img src="https://img.shields.io/badge/Python-3.12%20%C2%B7%20FastAPI-009688?style=flat-square&logo=fastapi&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/GeoIP-MaxMind%20GeoLite2-00E5FF?style=flat-square" alt="MaxMind GeoLite2" />
  <img src="https://img.shields.io/badge/Jellyfin-Admin%20Only-8B5CF6?style=flat-square&logo=jellyfin&logoColor=white" alt="Jellyfin Admin" />
</p>

<p align="center">
  <img src="docs/banner.png" alt="JellyWatch — Aperçu simulé Desktop et Mobile" width="100%" />
</p>

---

## Fonctionnalités

- **Accès strictement réservé aux administrateurs Jellyfin** : connexion directe avec vos identifiants Jellyfin (`POST /Users/AuthenticateByName`). Tout compte ne disposant pas de `Policy.IsAdministrator == true` est refusé. Session Web par cookie signé `HttpOnly`.
- **Supervision en temps réel (`En direct`)** :
  - Qui regarde quoi (film, série `SxxExx`, barre de progression, Direct Play / Transcodage, appareil & client).
  - Case à cocher **Afficher inactifs** pour masquer les clients connectés qui ne lisent rien (synchronisée entre la liste et la carte).
  - Géolocalisation locale **MaxMind GeoLite2** (`GeoLite2-City.mmdb` + `GeoLite2-ASN.mmdb` : ville, région, pays, opérateur/FAI) affichée sur une **carte interactive OpenStreetMap** (mode sombre ou clair, avec proxy de tuiles mis en cache localement, placée en priorité sous les 4 indicateurs sur mobile).
- **Envoyer un message directement à l'écran du client** :
  - Notification popup sur la TV, le navigateur ou l'application mobile de l'utilisateur qui regarde (`POST /Sessions/{id}/Message`), avec titre, texte et durée d'affichage.
  - Contrôle immédiat de la lecture (**Pause**, **Reprendre**, **Stopper**) et bouton **Déconnecter** sur chaque session active (coupe la lecture et révoque le jeton d'accès de l'appareil sur Jellyfin via `DELETE /Devices?id=...`).
- **Historique persistant 24/7 (SQLite)** :
  - Un collecteur en arrière-plan archive toutes les sessions de lecture (média, durée, IP, géolocalisation, FAI) et synchronise le journal d'activité Jellyfin (connexions réussies et **échecs d'authentification**), filtrables par utilisateur, IP, ville ou titre.
- **Détection automatique d'usurpation de compte** :
  - **Lectures simultanées distantes** (> 80 km ou 2 pays différents sur un même compte) → alerte critique.
  - **Nouveau pays inhabituel** pour un utilisateur → alerte.
  - **IP du reverse proxy exposée** → alerte immédiate pour corriger `KnownProxies` / `X-Forwarded-For`.
- **Gestion du Reverse Proxy** :
  - Lecture et mise à jour directe des `KnownProxies` de Jellyfin depuis l'onglet **Réglages & Proxy**.
- **Interface responsive installable (PWA)** : accessible depuis ordinateur, tablette ou smartphone.

---

## Installation rapide (Docker)

### Option 1 : Image officielle GitHub Container Registry — GHCR (recommandé)

L'image multi-architecture (`linux/amd64`, `linux/arm64`) est publiée automatiquement sur `ghcr.io/gringo1er-rgb/jellywatch:latest` et compatible avec les mises à jour automatiques (Dockhand, Portainer, Watchtower, `docker compose pull`).

```yaml
services:
  jellywatch:
    image: ghcr.io/gringo1er-rgb/jellywatch:latest
    container_name: jellywatch
    restart: unless-stopped
    ports:
      - "8686:8686"
    environment:
      - JELLYFIN_URL=http://jellyfin:8096
      - JELLYWATCH_POLL_SECONDS=5
      - JELLYWATCH_DATA_DIR=/data
      - TZ=Europe/Paris
    volumes:
      - ./data:/data
    networks:
      - jellyfin_default

networks:
  jellyfin_default:
    external: true
```

```bash
docker compose pull
docker compose up -d
```

### Option 2 : Build local depuis les sources

```bash
git clone https://github.com/gringo1er-rgb/jellywatch.git
cd jellywatch
docker build -t ghcr.io/gringo1er-rgb/jellywatch:latest .
docker compose up -d
```

Ouvrez ensuite **`http://<ip-serveur>:8686`** et connectez-vous avec votre compte **administrateur Jellyfin**.

---

## Configuration MaxMind GeoLite2

Dans l'onglet **Réglages & Proxy** :
1. **Téléchargement automatique** : renseignez votre **Account ID** et votre **License Key** MaxMind (compte gratuit sur [maxmind.com](https://www.maxmind.com/en/geolite2/signup)) puis cliquez sur **Télécharger GeoLite2-City & ASN**.
2. **Ou import manuel** : importez `GeoLite2-City.mmdb` et `GeoLite2-ASN.mmdb` directement depuis le navigateur (ou placez-les dans `./data/geoip/`).

---

## Importer l'historique existant depuis Jellyfin

Un utilitaire en lecture seule (`app.import_jellyfin`) permet d'importer rétroactivement l'historique depuis `jellyfin.db` (`ActivityLogs`) et le plugin *Playback Reporting* (`playback_reporting.db`), avec corrélation des IP de session et enrichissement MaxMind :

```bash
docker run --rm \
  -v /home/containers/jellyfin/data/data:/jfdata:ro \
  -v /home/containers/jellywatch/data:/data \
  ghcr.io/gringo1er-rgb/jellywatch:latest \
  python -m app.import_jellyfin --jellyfin-data /jfdata
```

---

## Développement & Tests

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Lancer les tests unitaires
python -m pytest -q

# Lancer le serveur en mode développement
JELLYWATCH_DATA_DIR=./data JELLYFIN_URL=http://192.168.1.220:8097 uvicorn app.main:app --reload --port 8686
```

---

## Licence

MIT
