# Home TV

Home TV is a small self-hosted media server for personal libraries. It catalogs
movie, TV, and music folders, streams files with HTTP range support, can start
HLS transcodes with ffmpeg, imports Plex library database entries, manages local
subtitles, supports music playlists with queue/shuffle playback, and supports
direct HTTP(S) imports for media you are allowed to use.

It is intentionally not a torrent or piracy automation tool. Magnet links and
`.torrent` inputs are rejected.

## Local run

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[test]"
cp .env.example .env
make run
```

Open `http://localhost:8099`, register the first account, then scan libraries.

## Docker

```bash
make build
docker run --rm -p 8099:8099 \
  -e HOME_TV_SECRET_KEY=change-me \
  -v "$PWD/data:/data" \
  -v "/path/to/Movies:/data/movies:ro" \
  -v "/path/to/TV:/data/tv:ro" \
  -v "/path/to/Music:/data/music:ro" \
  home-tv:local
```

## Nomad deployment

The repo includes a generic Nomad job template at
`deploy/nomad/home-tv.nomad.hcl.tpl`. It is rendered from environment variables,
so local `.env` files and CI secrets can use the same deployment path.

Render the job locally:

```bash
cp .env.example .env
$EDITOR .env
make render-nomad
```

Deploy it with a local Nomad CLI:

```bash
NOMAD_ADDR=http://127.0.0.1:4646 make deploy-nomad
```

The Nomad client must already define the host volumes named in `.env`:
`home_tv_data`, `movies_library`, `tv_library`, `music_library`,
`torrent_downloads`, `subtitles_library`, and `plex_config`.

## Gitea Actions deployment

`.gitea/workflows/deploy.yml` runs tests, builds a Docker image, renders the
Nomad job, and runs `nomad job run`. The default trigger is a push to `main`,
plus manual `workflow_dispatch`.

The workflow is tuned for the current home runner:

- runner labels: `self-hosted`, `NAS`
- container: `git.home:3001/pchrusciel/deploy-toolkit:latest`
- registry: `192.168.1.119:3001`
- default image: `192.168.1.119:3001/pchrusciel/home-tv`
- default Nomad API from the nested host-network deploy-toolkit container:
  `http://127.0.0.1:4646`

If `REGISTRY_TOKEN` is not set, the workflow keeps the image local on the
runner/Nomad node as `home-tv:<commit-sha>` and deploys with
`HOME_TV_FORCE_PULL=false`. If `REGISTRY_TOKEN` is set, it also pushes
`192.168.1.119:3001/pchrusciel/home-tv:<commit-sha>` and deploys with
`HOME_TV_FORCE_PULL=true`.

For the current NAS, only this Gitea secret is required:

| Secret | Value |
| --- | --- |
| `HOME_TV_SECRET_KEY` | A long random value; copy the current value from `nas-server/.env` if keeping existing sessions. |

These secrets are optional, but enable provider integrations:

| Secret | Value |
| --- | --- |
| `OPENSUBTITLES_API_KEY` | Your OpenSubtitles API key. |
| `OPENSUBTITLES_USERNAME` | Optional but needed for the authenticated OpenSubtitles download flow. |
| `OPENSUBTITLES_PASSWORD` | Optional but needed with `OPENSUBTITLES_USERNAME`. |
| `SUBDL_API_KEY` | Your SubDL API key. |
| `OMDB_API_KEY` | Optional OMDb key for external ratings and metadata enrichment. |
| `NOMAD_TOKEN` | Nomad ACL token, only if ACLs are enabled. |
| `REGISTRY_TOKEN` | Optional Docker registry token/password. Without it, the NAS workflow deploys the locally built image. |

Repository variables are optional because the workflow and render script default
to the deployed NAS values:

| Variable | Default |
| --- | --- |
| `REGISTRY_USERNAME` | `pchrusciel` |
| `IMAGE_NAME` | `pchrusciel/home-tv` |
| `PYTHON_BASE_IMAGE` | `git.home:3001/pchrusciel/deploy-toolkit:latest` in the Gitea workflow; `python:3.12-slim` for generic local Docker builds |
| `HOME_TV_FORCE_PULL` | `false` for local-image deploys; the Gitea workflow sets it to `true` only when it pushes a registry image |
| `NOMAD_ADDR` | `http://127.0.0.1:4646` |
| `HOME_TV_NOMAD_JOB_NAME` | `home-tv` |
| `HOME_TV_NOMAD_DATACENTER` | `home` |
| `HOME_TV_NOMAD_NODE_CLASS_REGEX` | `nas` |
| `HOME_TV_PORT` | `8099` |
| `HOME_TV_OPEN_REGISTRATION` | `true` |
| `HOME_TV_ADMIN_USERS` | empty; optional comma-separated usernames to promote to admin |
| `HOME_TV_PROBE_ON_SCAN` | `false` |
| `HOME_TV_GENERATE_ART` | `true` |
| `HOME_TV_TVMAZE_ENABLED` | `true` |
| `TVMAZE_BASE_URL` | `https://api.tvmaze.com` |
| `HOME_TV_ENABLE_DIRECT_DOWNLOADS` | `true` |
| `HOME_TV_CPU` | `3000` |
| `HOME_TV_MEMORY` | `4096` |
| `HOME_TV_VOLUME_DATA` | `home_tv_data` |
| `HOME_TV_VOLUME_MOVIES` | `movies_library` |
| `HOME_TV_VOLUME_TV` | `tv_library` |
| `HOME_TV_VOLUME_MUSIC` | `music_library` |
| `HOME_TV_VOLUME_DOWNLOADS` | `torrent_downloads` |
| `HOME_TV_VOLUME_SUBTITLES` | `subtitles_library` |
| `HOME_TV_VOLUME_PLEX_CONFIG` | `plex_config` |

## Existing NAS helper

For this workstation, the sibling `nas-server` repo still contains the live
Nomad/Caddy wiring. Runtime secrets and local deployment settings live in:

```bash
/Users/piotrchrusciel/Documents/Work/Programming.nosync/nas-server/.env
```

Build and push the image on the NAS:

```bash
make remote-build
```

Deploy through the sibling repo:

```bash
make deploy
```

Verify health:

```bash
curl -sS http://192.168.1.119:8099/healthz
curl -ksS https://hometv.home/healthz
curl -ksS https://home-tv.home/healthz
```

After deploy or library path changes, run a scan from the UI. Scans catalog new
files, discover sidecar subtitles, import music covers from album folders, and
mark duplicate movie rows so they do not appear as duplicate cards.

## Useful environment

- `HOME_TV_SECRET_KEY`: required in production.
- `HOME_TV_ADMIN_USERS`: optional comma-separated usernames that should be
  promoted to admin on startup/login/registration. The first registered user is
  still admin by default. Admins can scan libraries and use direct imports.
- `HOME_TV_DATA_DIR`: app database, posters, subtitles, and transcode cache.
- `HOME_TV_MOVIES_DIR`, `HOME_TV_TV_DIR`, `HOME_TV_MUSIC_DIR`: library roots.
- `HOME_TV_DOWNLOADS_DIR`: direct import target.
- `HOME_TV_SUBTITLES_DIR`: optional external subtitle store.
- `HOME_TV_PLEX_CONFIG_DIR`: Plex config root for database discovery.
- `HOME_TV_PLEX_DB_PATH`: explicit Plex SQLite database path.
- `OPENSUBTITLES_API_KEY`, `OPENSUBTITLES_USERNAME`, `OPENSUBTITLES_PASSWORD`:
  optional OpenSubtitles credentials. The API key enables provider access;
  username/password are needed for the login token flow used by authenticated
  downloads.
- `SUBDL_API_KEY`: optional SubDL subtitle search/download credential.
- `OMDB_API_KEY`: optional metadata credential. When set, Plex import also asks
  OMDb for IMDb/Rotten Tomatoes/Metacritic-style ratings and stores them on the
  media row. Without it, Home TV displays the critic/audience ratings already
  imported from Plex.
- `HOME_TV_TVMAZE_ENABLED`: optional TV episode metadata toggle. Defaults to
  `true`; scans use TVmaze to replace filename-derived episode labels when a
  show, season, and episode number can be matched.
- `PYTHON_BASE_IMAGE`: optional build-time base image override. Defaults to
  `python:3.12-slim`.
- `HOME_TV_FORCE_PULL`: optional Nomad Docker pull control. Use `true` for
  registry-backed deploys and `false` when deploying an image already present on
  the Nomad client.

Do not commit real keys to this repo. Keep deployment keys in `nas-server/.env`.

The home Gitea workflow defaults `PYTHON_BASE_IMAGE` to the internal
`deploy-toolkit` image so deploys do not depend on Docker Hub DNS. For public or
generic local Docker builds, leave the Dockerfile default (`python:3.12-slim`) or
set `PYTHON_BASE_IMAGE` to your own mirrored Python base.
