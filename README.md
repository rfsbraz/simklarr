Trakt support has been removed. I don't agree with the direction Trakt has taken, so this project only syncs Plex with Simkl. If you need Trakt, the last upstream release (v0.5.7) still has it.

# Simklarr

Simklarr, forked from jorgepb96/plexytrack by Drakonis96.

<p align="center">
  <img src="static/logo2.png" alt="Simklarr Logo" width="200" />
</p>

> **Maintained fork.** This is the maintained fork of [jorgepb96/plexytrack](https://github.com/jorgepb96/plexytrack), created by [Drakonis96](https://github.com/Drakonis96). The original project is archived and the original MIT licence and copyright are kept. Please open issues and pull requests at [rfsbraz/simklarr](https://github.com/rfsbraz/simklarr/issues).

This project synchronizes your Plex library with Simkl. Besides watched history it can optionally sync library membership, ratings, watchlists, playback progress ("continue watching") and discovery collections. A small Flask web interface lets you choose which features to enable and configure the sync interval. Items that are manually marked as watched in Plex are detected as well.
The recommended sync interval is **at least 60 minutes**. Shorter intervals generally do not provide any benefit, and you can even synchronize once every 24 hours to reduce the load on your server and the API.

> **First login:** Simklarr ships with a default account **`admin` / `admin`**. On your first sign-in you are **forced to change the password** before you can use the app. Do this before exposing Simklarr to the internet — see [Exposing Simklarr to the internet](#exposing-simklarr-to-the-internet).

## Features

- **Bidirectional watched-history sync** between Plex and Simkl (incremental, delta-aware).
- **Collection sync**: add missing Plex library titles to Simkl Plan to Watch without changing existing Simkl statuses. Simkl Custom Lists are not yet exposed by its public API.
- **Ratings and watchlists** sync with configurable directions.
- **Plex Discover watchlist as a hub**: kept in sync with the Simkl plan-to-watch list.
- **Playback progress ("continue watching")** mirrored between Plex and Simkl.
- **Discovery collections**: Simkl trending, materialized as a dynamic Plex collection.
- **Cross-service anime matching** via Simkl's MAL/AniDB id graph.
- **Live Sync** mode to trigger updates immediately from Plex webhooks.
- **Live sync status and logs**: the Sync page shows the scheduled interval, next run and the start/finish/outcome of each run, and a dedicated **Logs** page streams the application log in real time.
- **Hardened for public exposure** behind a reverse proxy (own login, CSRF, rate limiting, security headers, production WSGI server).
- Intuitive UI for configuration and user selection.

## CONTENTS

- [Disclaimer](#disclaimer)
- [Requirements](#requirements)
- [Environment variable reference](#environment-variable-reference)
- [Quick Start](#quick-start)
- [Collections and watchlists](#collections-and-watchlists)
- [Live sync](#live-sync)
- [Exposing Simklarr to the internet](#exposing-simklarr-to-the-internet)
- [Getting a Plex token](#getting-a-plex-token)
- [Getting Simkl API credentials](#getting-simkl-api-credentials)
- [Running on Unraid](#running-on-unraid)
- [Running with Docker Compose](#running-with-docker-compose)
- [Local development](#local-development)
- [Screenshots](#screenshots)


## Disclaimer

This application is currently in testing and is provided **as is**. I take no responsibility for any data loss that may occur when using it.

## Requirements

The application expects the following API credentials:

### Plex Authentication

- `PLEX_BASEURL` – URL of your Plex server, e.g. `http://localhost:32400`. If no scheme is provided, `http://` is assumed.
- `PLEX_TOKEN` – your Plex authentication token.

When syncing, the application reuses the token generated from the web login of the selected user. The server connection always uses the IP provided in `PLEX_BASEURL`. The legacy `PLEX_TOKEN`/`PLEX_BASEURL` method is only attempted if no session token is available.

### Optional environment variables
These are only needed for the initial web authentication; the sync itself uses the generated token and does not store these credentials.

- `PLEX_EMAIL` – your Plex account email address.
- `PLEX_PASSWORD` – your Plex account password.
- `PLEX_2FA_CODE` – optional 2FA code (required if 2FA is enabled on your Plex account).
- `PLEX_SERVER_NAME` – optional specific server name (if you have multiple servers).

### Sync Services

- `SIMKL_CLIENT_ID` – client ID for your Simkl AUTH V1 application. Kept so existing V1 connections keep working.
- `SIMKL_CLIENT_SECRET` – client secret for your Simkl AUTH V1 application.
- `SIMKL_V2_CLIENT_ID` – client ID of a Simkl AUTH V2 app. When set, new Simkl connections use AUTH V2. See [Getting Simkl API credentials](#getting-simkl-api-credentials).
- `SIMKL_V2_CLIENT_SECRET` – client secret of that V2 app (a Server app). Required together with `SIMKL_V2_CLIENT_ID`.
- `SIMKL_REDIRECT_URI` – optional custom OAuth redirect URI for Simkl. When
  unset, the address of the current UI is used automatically.
- `TZ` – timezone for log timestamps, defaults to `Europe/Madrid`.

You must set the Plex base URL, plex token (as fallback) and the Simkl credentials.

You do **not** need to provide a Simkl access token. The web
interface will guide you through authorizing the app and will store the tokens
for you.

Authorization codes will appear in the **OAuth** tab and can then be entered from the **Config.** tab, which shows whether each service is already configured.
If you want to remove saved tokens, the Config page also provides a **Clear Config** button for Simkl.

All sync options and the chosen Plex user are saved to `settings.json` and
`selected_user.json` so your configuration persists across restarts.
When running Simklarr in Docker, mount host directories for `/config` and
`/state` so tokens, settings, and sync state survive container re-creation.


When specifying a custom redirect URI, ensure the same value is configured in
your Simkl application and passed via the `SIMKL_REDIRECT_URI` environment
variable.
Simklarr now honours the `X-Forwarded-Proto` and `X-Forwarded-Host` headers,
so when running behind a reverse proxy the correct redirect URI is detected
automatically. Set a redirect URI explicitly only when you need to override the
auto-detected value.

The old `PLEXYTRACK_*` names (for example `PLEXYTRACK_CONFIG_DIR`) still work.
When both are set, the `SIMKLARR_*` value wins. The container paths `/config`
and `/state` are unchanged, so existing installs keep their data.

Python dependencies are pinned in `pyproject.toml` and locked in `uv.lock`, so every build uses the same versions.

The application uses `plexapi` version 4.15 or newer (but below 5).

If you don't already have the Simkl credentials, please see the next sections on how to obtain them.

## Environment variable reference

Every variable is optional unless marked required. The credentials above (Plex, Trakt, Simkl) are listed in [Requirements](#requirements).

| Variable | Default | Purpose |
|---|---|---|
| `SIMKLARR_CONFIG_DIR` | `/config` | Where tokens, `settings.json` and credentials are stored. Must be a mounted volume. |
| `SIMKLARR_STATE_DIR` | `/state` | Where sync state is stored. Must be a mounted volume. |
| `PUID` | `1000` | User ID the app runs as. Ownership of `/config` and `/state` is set to it on start. |
| `PGID` | `1000` | Group ID the app runs as. |
| `TZ` | `Europe/Madrid` in the compose file | Timezone for log timestamps. |
| `PLEX_VERIFY_SSL` | `false` | Set to `true` to verify the Plex server certificate. |
| `FLASK_SECRET_KEY` | random on each start | Session signing key. Set it to keep sessions across restarts. |
| `SIMKLARR_TRUSTED_PROXY_COUNT` | `0` | Number of reverse proxies in front of the app. |
| `SIMKLARR_SECURE_COOKIES` | `false` | Mark session and CSRF cookies `Secure` (use with HTTPS). |
| `SIMKLARR_ALLOWED_HOSTS` | unset | Comma-separated Host allowlist. |
| `SIMKLARR_WEBHOOK_TOKEN` | unset | Shared secret required on `/webhook?token=...`. |
| `SIMKLARR_MIN_PASSWORD_LENGTH` | `8` | Minimum length for new passwords. |
| `SIMKLARR_MAX_UPLOAD_MB` | `32` | Maximum request body size, which limits backup restores. |
| `SIMKLARR_HSTS` | `true` | Send HSTS on HTTPS responses. |
| `SIMKLARR_HSTS_MAX_AGE` | `31536000` | HSTS max-age in seconds. |
| `SIMKLARR_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. |
| `SIMKLARR_LOG_BUFFER` | `2000` | Recent log lines kept in memory for the Logs page. |
| `SIMKLARR_RATINGS_CONFLICT_WINNER` | `simkl` | Which side wins when a title has a different Plex and Simkl rating in Bidirectional ratings mode: `simkl` or `plex`. Also settable as `ratings_conflict_winner` in `settings.json`. The env var wins. |

### Schemas and sample settings

Simklarr is configured in the web UI, with environment variables, and with `settings.json` in the config folder. Two JSON Schemas describe the last two, for editors, scripts and AI agents:

- [`schema/env.schema.json`](schema/env.schema.json) lists every environment variable with its type, default and allowed values.
- [`schema/settings.schema.json`](schema/settings.schema.json) lists every key of `settings.json`. [`settings.example.json`](settings.example.json) is a sample you can copy.

Every key is optional. A value of the wrong type is not rejected by the app: an unparsable `settings.json` is logged and ignored, and a bad number or log level falls back to its default. Check the file against the schema before you rely on it. Tests keep the schemas in step with the code.

### Checking a setup

`python -m simklarr --validate` checks `settings.json` and the environment variables against the schemas, the Plex and Simkl credentials, the Simkl token state, and that Plex, plex.tv and Simkl answer. It never syncs, writes a file or refreshes a token. Each problem is reported with a field path such as `settings.minutes` or `env.SIMKLARR_HSTS_MAX_AGE`, and the exit code is 1 when anything is wrong.

```
docker exec simklarr python -m simklarr --validate
docker exec simklarr python -m simklarr --validate --json
```

Add `--offline` to skip the Plex and Simkl connection checks. A token that is due for a refresh is reported as a warning, because the refresh happens during the next sync.

### Previewing a sync

`python -m simklarr --dry-run` reads Plex and Simkl and shows what one sync would add on each side for history, ratings and the watchlist, with a reason for each item. It uses your saved settings and the selected Plex user. It sends nothing, saves nothing and does not refresh a token.

```
docker exec simklarr python -m simklarr --dry-run
docker exec simklarr python -m simklarr --dry-run --report-json -
docker exec simklarr python -m simklarr --dry-run --report-json /config/preview.json
```

`--report-json -` prints the report as JSON on stdout (logs go to stderr). Give a path to write it to a file instead. The folder must exist, and this report is the only file the command writes. A trimmed example:

```json
{
  "dry_run": true,
  "blocked": null,
  "summary": {"history": {"plex_to_simkl": 1, "simkl_to_plex": 0}},
  "history": {
    "direction": "both",
    "plex_to_simkl": {
      "movies": [{"title": "Example Film", "year": 2001, "reason": "watched on Plex, not in Simkl history"}],
      "episodes": [],
      "skipped": null
    }
  }
}
```

The exit code is 1 when the preview is blocked (no provider, no Plex user, missing credentials, Plex unreachable) or a section failed to read. Collection, playback and recommendations are not previewed, and the report lists them when they are on. Removal sync is not part of the preview yet.

What the preview does not reproduce exactly:

- Simkl history only counts for Plex when the title is in your Plex library and not already watched. The counts of skipped titles are in the report. Episode watched state is not checked.
- Ratings from Simkl are always listed, but a real sync skips them when Simkl reports no change since the last run.
- Each service is read once. A real sync runs history first, which can change what the watchlist step sees.
- If Plex, plex.tv or Simkl cannot be read, the section is listed under "errors" in the report and the exit code is 1. Plex history reads that fail inside the app are logged, not raised, so they can look empty.

### Setting it up with an AI agent

- [`llms.txt`](llms.txt) points an agent at the right files.
- [`docs/recipes.md`](docs/recipes.md) pairs plain-English setups with the settings or env vars that produce them.
- [`skills/simklarr/SKILL.md`](skills/simklarr/SKILL.md) is an installable agent skill. It shows you the config changes and writes them once you agree, runs `--validate` and `--dry-run`, and asks you again before the first real sync. Install it with the skills CLI (`npx skills add rfsbraz/simklarr --skill simklarr`) or copy the `skills/simklarr` folder into your agent's skills folder.

## Quick Start

Simklarr is published as a multi-arch image (amd64 and arm64) at `ghcr.io/rfsbraz/simklarr`.

> **Note:** the image is published with each release, and the first release has not been made yet. Until it is, `ghcr.io/rfsbraz/simklarr:latest` does not exist. To run Simklarr now, build it yourself with `docker compose -f docker-compose-local.yml up --build`.

1. Install Docker (Docker Desktop on Windows and macOS, Docker Engine on Linux).
2. Create a folder with two subfolders, `config` and `state`, and a `.env` file next to them with your Plex and Simkl details:

   ```
   # Example .env
   PLEX_BASEURL=http://your-plex-ip:32400
   PLEX_TOKEN=your_plex_token

   SIMKL_CLIENT_ID=YOUR_SIMKL_CLIENT_ID
   SIMKL_CLIENT_SECRET=YOUR_SIMKL_CLIENT_SECRET

   # ...other variables...
   TZ=Europe/Madrid
   ```

3. Start the container with `docker run`:

   ```
   docker run -d --name simklarr --restart unless-stopped \
     -p 5030:5030 --env-file .env \
     -v "$(pwd)/config:/config" -v "$(pwd)/state:/state" \
     ghcr.io/rfsbraz/simklarr:latest
   ```

   Or with Docker Compose, using a `docker-compose.yml` in the same folder:

   ```yaml
   services:
     simklarr:
       image: ghcr.io/rfsbraz/simklarr:latest
       restart: unless-stopped
       ports:
         - "5030:5030"
       env_file: .env
       volumes:
         - ./config:/config
         - ./state:/state
   ```

   ```
   docker compose up -d
   ```

4. Open `http://localhost:5030` in your browser and follow the on-screen steps to authorize Simkl and select the Plex user you want to sync.

Once configured, Simklarr will keep your libraries in sync on the schedule you choose.

### Container notes

- The app does not run as root. On start the container gives `PUID:PGID` (default `1000:1000`) ownership of `/config` and `/state` when they do not already have it, then drops to that user. Existing folders owned by root keep working. Set `PUID` and `PGID` to match the owner of your folders if you want them to stay that way. If you start the container with `--user`, it runs as that user and changes nothing.
- The container has a health check that requests `/health` on port 5030 every 30 seconds. `/health` returns 200 while the scheduler is running, idle, or retrying a startup Plex connection, and 503 when sync is expected to run but the scheduler is stopped. If you set `SIMKLARR_ALLOWED_HOSTS`, the check sends the first listed host so it is not rejected. `docker ps` shows the result.

### Collections and watchlists

**Collection** is a one-way Plex → Simkl library import. Movies and shows that are missing from Simkl are added to **Plan to Watch**; titles already present as watching, completed, on hold, dropped, or already planned are left unchanged. Simkl's public API does not currently allow apps to create or edit named [Custom Lists](https://api.simkl.org/guides/custom-lists), so Plex collection names cannot be recreated on Simkl and **Liked Lists** remains unavailable for this provider.

**Watchlists** sync the Plex watchlist with Simkl Plan to Watch. Titles are added to the side that is missing them. Simkl titles can only go on the Plex watchlist when they are in your Plex library.

Removals are off by default. Set `SIMKLARR_WATCHLIST_REMOVAL_SYNC=true` (or `"watchlist_removal_sync": true` in `settings.json`) to pass them on. If both are set, the environment variable wins. While the variable is set (and not empty), saving settings in the UI leaves the key out of `settings.json`, so a value you wrote there by hand is dropped. Without the variable, a UI save writes the current value. After each run Simklarr saves the titles that are on both lists. On a later run, a saved title that is gone from one list is removed from the other. The first run after you turn it on only adds, and so does the first run after you switch to another Plex or Simkl account, because the saved titles belong to one pair of accounts. A title that left because you watched it is never removed, and it is left out of the saved titles: Plex drops watched titles from its watchlist, and Simkl moves them to Watching or Completed. A Plan to Watch title is also kept if it has a rating or any watched episode. If a later run adds a watched title back to one list, it goes into the saved titles again, and it can then be removed if it leaves a list and nothing shows it as watched.

Simkl has no documented call that removes a title from Plan to Watch. Simklarr uses `/sync/history/remove` with ids only, which Simkl documents only as a way to undo watched marks. It is only sent for titles that are still in Plan to Watch with no watch activity or rating. Check it on your own account first: remove one title from Plex, run a sync, and look at Simkl. If either list comes back empty, Simklarr treats it as a failed read and removes nothing. If one run would remove more than 10 titles, or more than 25% of the saved titles (checked from three removals), it removes nothing and logs a warning. The Watchlists direction setting still applies, so removals only go in the direction you picked.

### Live sync

When **Live Sync** is enabled on the main page, Simklarr will start a
webhook endpoint at `/webhook`. Configure a Plex Webhook to call this URL and
the application will trigger an immediate sync whenever an event is received.
The received payload is also forwarded to
Simkl's own `sync/plex/webhook` endpoint for instant updates.

## Exposing Simklarr to the internet

Simklarr has its own login and is hardened for exposure behind a reverse
proxy (Nginx/Traefik/Caddy). The app emits security headers (CSP,
`X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy`,
`Permissions-Policy`, and HSTS on HTTPS), rate-limits logins (5 attempts / 5
min per IP), protects state-changing requests with CSRF tokens, hashes
passwords with PBKDF2, forces a password change away from the default
`admin/admin`, and caps request bodies to guard against oversized uploads.

Before you expose it publicly, do the following:

1. **Change the default password.** On first login the app forces this; do not
   skip it.
2. **Serve over HTTPS at the proxy** and set `SIMKLARR_SECURE_COOKIES=true` so
   session/CSRF cookies get the `Secure` flag.
3. **Set `FLASK_SECRET_KEY`** to a long random string (e.g.
   `python -c "import secrets; print(secrets.token_hex(32))"`). Without it a new
   key is generated on every restart, logging everyone out.
4. **Set `SIMKLARR_TRUSTED_PROXY_COUNT`** to the number of proxies in front of
   the app (usually `1`) so login rate limiting sees the real client IP.
5. **Set `SIMKLARR_ALLOWED_HOSTS`** to your domain(s) to reject Host-header
   spoofing, e.g. `SIMKLARR_ALLOWED_HOSTS=simklarr.example.com`.
6. **Only let the proxy reach the container.** Don't publish port 5030 directly
   to the internet — bind it to the proxy's internal network so the app is never
   reachable except through the proxy.
7. **Set `SIMKLARR_WEBHOOK_TOKEN`** if you use Live Sync, so only your Plex
   server can trigger syncs (`/webhook?token=YOUR_SECRET`).

On startup the app logs a **security self-check** that flags any of the above
that still needs attention.

## Getting a Plex token

1. Open the Plex Web application and sign in.
2. Pick any movie or show and click the three dots in the lower right corner to
   open **Get Info**.
3. In the information panel choose **View XML**. A new tab will display the XML
   data for that item.
4. Copy the value of `X-Plex-Token` from the URL bar – that's your token.
5. If you need more details, Plex offers instructions at <https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/>.

## Getting Simkl API credentials

Simkl is retiring AUTH V1, expected around April 2027 (the exact date is not fixed yet). Simklarr uses AUTH V2 for every new Simkl connection as soon as a V2 app is configured.

1. Sign in to your Simkl account and open <https://simkl.com/settings/developer/>.
2. Create a new app and choose the type **Server apps & services**. Set the redirect URI to `http://localhost:5030/oauth/simkl` or your `SIMKL_REDIRECT_URI`. The path must stay `/oauth/simkl` and the value must match exactly.
3. Copy the **Client ID** and the **Client Secret**. Simkl shows the secret once. Never commit it.
4. Set `SIMKL_V2_CLIENT_ID` and `SIMKL_V2_CLIENT_SECRET` and restart Simklarr.
5. Open Simklarr, go to the **Config.** tab and choose **Configure** under Simkl. Approve the app on Simkl and you are sent back to Simklarr.

Simklarr asks for the `media:read media:write` scopes and signs in with PKCE (S256) and a `state` check. Access tokens last 7 days and Simklarr refreshes them when less than a day is left. The refresh token lasts 180 days and renews on every use. If the secret is missing, the Config page and the log say so and name `SIMKL_V2_CLIENT_SECRET`.

A Simkl authorization supports one live access token. Do not point two Simklarr instances at the same Simkl connection. Connect each instance on its own.

### Moving from AUTH V1 to V2

Nothing breaks if you do nothing. A saved V1 token and `SIMKL_CLIENT_ID` / `SIMKL_CLIENT_SECRET` keep working until Simkl switches V1 off.

A V1 app cannot be upgraded and V1 tokens cannot be exchanged for V2 tokens, so the move needs a new app and one reconnect:

1. Create the V2 app as described above and set `SIMKL_V2_CLIENT_ID` and `SIMKL_V2_CLIENT_SECRET`. Keep the V1 variables for now. The saved V1 token keeps syncing.
2. When you are ready, click **Clear Config** under Simkl on the **Config.** tab, then **Configure** and approve the app.
3. You can then remove `SIMKL_CLIENT_ID` and `SIMKL_CLIENT_SECRET`.

Docker Compose only passes the variables listed in the compose file, so use the updated file or add the two V2 variables to its `environment` section.


## Running on Unraid

Simklarr is available as a Community Applications template for Unraid.

### Installing from Community Applications

1. Open the **Apps** tab in Unraid and search for **Simklarr**.
2. Click **Install** to open the template configuration screen.

### Template fields

The template exposes the following fields. Fill them in directly from the Unraid UI:

| Field | Container Variable | Where to get it | Required |
|---|---|---|---|
| **Web UI Port** | `5030` (TCP) | Default is `5030`. Change only if the port conflicts with another container. | Yes |
| **Config Directory** | `/config` → `/mnt/user/appdata/plexytrack/config` | Stores OAuth tokens and `settings.json`. Keep the default path or choose your own appdata location. The default folder is still named `plexytrack` so existing installs carry over. | Yes |
| **State Directory** | `/state` → `/mnt/user/appdata/plexytrack/state` | Stores sync state files. Keep the default path or choose your own appdata location. | Yes |
| **Plex Server URL** | `PLEX_BASEURL` | The URL of your Plex server, e.g. `http://192.168.1.100:32400`. Use your server's LAN IP. | Yes |
| **Plex Token** | `PLEX_TOKEN` | Your Plex authentication token. See [Getting a Plex token](#getting-a-plex-token). | Yes |
| **Simkl Client ID** | `SIMKL_CLIENT_ID` | AUTH V1 only, for existing connections. From your Simkl application at <https://simkl.com/apps>. See [Getting Simkl API credentials](#getting-simkl-api-credentials). | Only for existing V1 connections |
| **Simkl Client Secret** | `SIMKL_CLIENT_SECRET` | Same Simkl application page. | Only for existing V1 connections |
| **Simkl V2 Client ID** | `SIMKL_V2_CLIENT_ID` | From a Simkl AUTH V2 app (type Server apps & services). See [Getting Simkl API credentials](#getting-simkl-api-credentials). | Yes |
| **Simkl V2 Client Secret** | `SIMKL_V2_CLIENT_SECRET` | Same V2 app. Simkl shows it once. | Yes |
| **Timezone** | `TZ` | Your timezone, e.g. `America/New_York` or `Europe/London`. Defaults to `Europe/Madrid`. | No |

> **Tip:** The **Simkl Redirect URI** field is hidden under **Advanced View** in the template. Leave them empty unless you need to override the auto-detected value (for example when accessing Simklarr through a reverse proxy).

> **Permissions:** the template has two advanced variables, **PUID** and **PGID**, both `1000` by default. The container gives that user ownership of the config and state folders on start. Set them to `99` and `100` to keep the folders owned by Unraid's `nobody:users`.

### After installing

1. Click **Apply** to create and start the container.
2. Open the Web UI at `http://<your-unraid-ip>:5030`.
3. Go to the **Config.** tab and click **Configure** under Simkl to authorize Simklarr. Follow the on-screen OAuth flow — no access tokens need to be pasted manually.
4. Select the Plex user you want to sync from the **Users** tab.
5. Back on the main page, set your desired sync interval and click **Schedule Sync**.

All OAuth tokens and settings are persisted in the **Config Directory** (`/mnt/user/appdata/plexytrack/config`) and sync state in the **State Directory** (`/mnt/user/appdata/plexytrack/state`), so your configuration survives container updates and restarts.

## Running with Docker Compose

1. Clone this repository, or copy `docker-compose.yml` into an empty folder.
2. Create a `.env` file next to it and define the variables listed above. Example:

```
PLEX_BASEURL=http://your-plex-ip:32400
PLEX_TOKEN=your_plex_token

#PLEX_EMAIL=your_plex_email@example.com #Better to provide it through the webUI
#PLEX_PASSWORD=your_plex_password #Better to provide it through the webUI
#PLEX_2FA_CODE=123456  # Only if 2FA is enabled and better to provide it through the webUI
#PLEX_SERVER_NAME=MyServer  # Only if you have multiple servers, but still, better to provide it through the webUI


# Simkl AUTH V2 app (used for new connections)
SIMKL_V2_CLIENT_ID=YOUR_SIMKL_V2_CLIENT_ID
SIMKL_V2_CLIENT_SECRET=YOUR_SIMKL_V2_CLIENT_SECRET

# Simkl AUTH V1 app (only for connections that already use it)
#SIMKL_CLIENT_ID=YOUR_SIMKL_CLIENT_ID
#SIMKL_CLIENT_SECRET=YOUR_SIMKL_CLIENT_SECRET

# Optional custom redirect URI
# SIMKL_REDIRECT_URI=http://localhost:5030/oauth/simkl

TZ=Europe/Madrid
# Directories to store tokens, settings, and sync state
SIMKLARR_CONFIG_DIR=/config
SIMKLARR_STATE_DIR=/state
```

Make sure `config/` and `state/` folders exist next to the compose file (see [Container notes](#container-notes) for `PUID` and `PGID`), so the
container can persist its configuration and sync state.

3. Start the application using Docker Compose. The default `docker-compose.yml`
   pulls the image from the GitHub Container Registry (`ghcr.io/rfsbraz/simklarr`):

```
docker compose up -d
```

If you prefer to build the image locally use the `docker-compose-local.yml`
file:

```
docker compose -f docker-compose-local.yml up --build
```

4. Visit `http://localhost:5030` in your browser. You can adjust the sync interval on the page. Use **Sync Once** to run an immediate one-time sync—ideal for the initial sync of large libraries. Use **Schedule Sync** to set up a recurring job, and **Stop Sync** to immediately cancel any running or scheduled syncs.

   A sync interval of **at least 60 minutes is recommended**. Shorter intervals are generally unnecessary, and you can even schedule the job every 24 hours to reduce the load on your server and the Simkl API.

That's it! The container will continue to sync your Plex account with Simkl according to the interval you set.

## Local development

Simklarr needs Python 3.12 or newer and [uv](https://docs.astral.sh/uv/).

```
uv sync                    # create .venv from uv.lock, including pytest
uv run python -m pytest    # run the test suite
```

Dependencies are declared in `pyproject.toml` and locked in `uv.lock`. After changing either, run `uv lock` and then regenerate `requirements.txt`, which is kept for pip users and CI:

```
uv export --frozen --no-dev --no-hashes --no-emit-project --no-annotate -o requirements.txt
```

The app refuses to start unless `/config` and `/state` are mounted volumes, so run it in a container rather than with `python app.py`. To build and run your working tree, use `docker compose -f docker-compose-local.yml up --build`.

## Upgrade guide

Upgrading from earlier versions requires no manual steps. On startup the
application automatically migrates any legacy state and continues syncing
without a full rescan.

**Docker Compose users:** the compose service is now named `simklarr` (it was `app`). After pulling the new compose file, run `docker compose up -d --remove-orphans`. Without `--remove-orphans` the old `app` container keeps running and holds port 5030, so the new one cannot start.

## User Selection

When using Simklarr with multiple Plex users (owner and managed users), you can choose which user's viewing history to synchronize.

After selecting a user, you'll see a confirmation message indicating that the user was selected successfully. Each user's history is synchronized independently and always with a **full sync** to ensure complete data integrity across Plex and Simkl.

## Personalized Sync Direction

Owner users can choose how each supported sync type flows between Plex and the selected provider. For Watched History, Watchlists and Ratings you may select:

- **Bidirectional** – changes are mirrored both ways.
- **Plex → Simkl** – only send data from Plex to Simkl.
- **Simkl → Plex** – only import data from Simkl into Plex.

**Ratings conflicts.** In Bidirectional ratings mode, a title can have a different rating on each side. `SIMKLARR_RATINGS_CONFLICT_WINNER` (or `"ratings_conflict_winner": "plex"` in `settings.json`, with the env var winning) decides which side wins. A title rated on only one side is copied to the other side under either value, and the one-way modes ignore the setting.

- `simkl` (default): Simkl ratings are read first. A Plex rating is not pushed for a title that Simkl rates differently, and the Simkl rating is written to Plex. A rating you change in Plex for a title Simkl rates differently is reverted to the Simkl value on the next run. If Simkl cannot be read, ratings are skipped for that run.
- `plex`: Plex ratings are pushed to Simkl. A Simkl rating edit never reaches Plex for a title Plex already rates. Titles rated only on Simkl still reach Plex.

This changes Bidirectional behaviour for existing setups. Before, Plex ratings were always pushed first, so Plex effectively won. Set `SIMKLARR_RATINGS_CONFLICT_WINNER=plex` to keep that. With `simkl`, Simklarr reads your Simkl ratings on every run, not only when they changed.

Managed users always use the Plex → service direction.

Simkl Collection is always one-way: **Plex → Simkl Plan to Watch**. Simkl Custom Lists cannot be synchronized until Simkl exposes them through its public API.

## Screenshots

Below are a few images of the Simklarr web interface: Sync, Plex login, Settings (Security tab) and Tracker login.

<p align="center">
  <img src="screenshots/sync.png" alt="Sync page" width="400" />
  <img src="screenshots/plex-login.png" alt="Plex login page" width="400" />
  <br />
  <img src="screenshots/settings-security.png" alt="Settings page, Security tab" width="400" />
  <img src="screenshots/tracker-login.png" alt="Tracker login page" width="400" />
</p>
