# VPN switcher

[![CI](https://github.com/sssstavrossss/vpn-switcher/actions/workflows/ci.yml/badge.svg)](https://github.com/sssstavrossss/vpn-switcher/actions/workflows/ci.yml)

A small self-hosted web page for changing the exit location of a [Gluetun](https://github.com/qdm12/gluetun) container (AirVPN, WireGuard) from a phone or a computer. It runs in its own container, on a private network such as Tailscale, behind a single password.

Picking a city writes that country and city into the VPN stack's `.env` file and recreates the VPN container, plus any container that shares its network (`network_mode: service:<vpn>`). Gluetun's kill switch keeps traffic from leaking while the tunnel comes back.

![The page on a computer: the current city, auto-fix, a map of Europe, the history, and the list of cities](docs/page.png)

<img src="docs/phone.png" alt="The same page on a phone" width="300">

The pictures show example data.

## The page

The map and the list show the same three numbers for each city:

- **How busy:** the average load of the city's servers.
- **Free speed:** the bandwidth that is left on each server, on average.
- **With room:** how many of the servers are under 80% load.

The numbers come from AirVPN's status list and count only the servers this Gluetun can connect to. The page reads them when it loads. They can be up to 5 minutes old (`LOCATION_CACHE_SECONDS`), or older while AirVPN does not answer.

On the map:

- Each circle is a city, cut into three slices. Clockwise from the top they are how busy, free speed, and with room. A longer slice is better.
- The shade of a country is one of those numbers, for all of its cities together. The buttons above the map choose which one, and sort the list by it.
- The ring that pulses is the city you are in.

Pick a city on the map or in the list to compare it with the current one before you switch. A country picks its best city. The **Switch** buttons in the list, which a computer shows, switch right away.

A city in a place the map does not know has no circle, but it is still in the list. The map covers Europe. With other regions in `LOCATION_REGIONS`, the page shows the list, and the map only if some of the cities are on it.

The **History** card covers the last 90 days, with one bar per day and a list of what happened:

- every switch from the page, and what auto-fix tried and whether it helped,
- downloads that were stuck for 5 minutes or more and recovered by themselves,
- the VPN being down for 5 minutes or more,
- the VPN container starting again without a switch, for example after the computer restarts.

The app looks at the VPN container once a minute for this, also when auto-fix is off. It can only notice stuck downloads while auto-fix is on. Days before it started keeping track are marked "Not recorded".

The button at the top right opens the settings: six backgrounds, six accent colours, and signing out. The colours are saved in the browser, so each device keeps its own.

Without JavaScript the page has no map and no colour settings. Switching and auto-fix still work, and reload the page.

## How a switch works

1. The browser sends the country and city, with a CSRF token.
2. The app checks the signed session cookie, the token, and that no other switch is already running.
3. It checks the city is in the current AirVPN list (the browser is not trusted to send an arbitrary string).
4. It rewrites two keys in the stack's `.env`, leaving every other line, comment, and the file mode alone. The write is a temp file in the same directory, then an atomic rename.
5. It runs `docker compose up -d --force-recreate <vpn service> <dependents>` in the stack directory, through the Docker socket.
6. It waits until Gluetun reports healthy.
7. It asks a public IP service through Gluetun's HTTP proxy and shows the result. Such services limit how often one address may ask, and a VPN address is shared with other people. So it asks AirVPN first, and ipinfo.io if AirVPN does not answer. If both fail, the switch still stands; the page says that nothing answered, and the reason is in the container's log.

The page leaves out cities where this Gluetun has no server that still exists. Its list ships with its image, and AirVPN opens cities and replaces servers after that. Picking such a city would leave the VPN down. A newer image can bring them back.

Only one switch runs at a time. Compose, the health wait, and the IP lookup each have a timeout, and the page shows which one ran out.

## Auto-fix

A tunnel can be up and still carry no torrent traffic. Gluetun does not notice, because its healthcheck only tries a few large sites. Auto-fix asks qBittorrent instead. It is off until someone turns it on from the page.

Once a minute it checks for a clog. All three of these have to be true:

- at least one download wants data (queued and stopped ones don't count),
- no torrent has a connected peer,
- no tracker answers. A dead torrent has no peers either, but its trackers still reply.

When that lasts 10 minutes:

1. It restarts qBittorrent. The tunnel stays up. It does this at most once an hour.
2. Five minutes later it looks again. If any DHT node or tracker has answered since the restart, the tunnel works and nobody is sharing those downloads. It then leaves the VPN alone and ignores those downloads until they find a peer, or for 6 hours.
3. If nothing has answered, it switches to the least busy city on the shortlist, leaving out the current city and any it used or left in the last 6 hours. A city that does not connect is undone, and the VPN goes back to the one before it. If that fails too, it retries every 5 minutes until the VPN is back.
4. After 3 switches in one clog it stops, and starts again when torrents recover, someone picks a city, or someone turns it off and on. Left alone, it never makes more than 3 switches in 6 hours.

A clog can take longer than 10 minutes to show. A tracker keeps its last status until the next announce, and each tracker sets how soon that may be. Auto-fix asks for a new one every 10 minutes while downloads have no peers.

After the computer wakes up, or qBittorrent comes back, it watches afresh before it does anything. Auto-fix also does nothing while AirVPN's website is unreachable, because then the home connection is the likely problem. A city switch also interrupts everything else that uses the tunnel, such as a Tailscale exit node.

To set it up, use qBittorrent 5.2 or newer:

1. In qBittorrent, open Options, WebUI, and create an API key.
2. Set `QBITTORRENT_URL` (for example `http://gluetun:8080`, since qBittorrent uses Gluetun's network) and `QBITTORRENT_API_KEY` on this container.
3. On the page, tick the cities it may use, and turn it on. A tick is saved right away.

The on/off state, shortlist, ignored downloads, and what auto-fix tried are kept in `.vpn-switcher.json` in the stack directory. The rest of the history is next to it, in `.vpn-switcher-history.json`. The API key is not written to either.

## Change this in the VPN stack

Gluetun reads `SERVER_COUNTRIES` and `SERVER_CITIES`. This app does not edit the compose file. It edits the stack's `.env`, so the compose file has to pass those values through:

```yaml
services:
  gluetun:
    environment:
      - SERVER_COUNTRIES=${VPN_SERVER_COUNTRIES:-}
      - SERVER_CITIES=${VPN_SERVER_CITIES:-}
      # Leave SERVER_REGIONS unset, or set a region that contains every
      # city you might pick. Gluetun ANDs every filter you set, so a fixed
      # region rejects cities outside it.
```

`VPN_SERVER_COUNTRIES` and `VPN_SERVER_CITIES` are the names this app writes. Both names are configurable (`COUNTRY_ENV`, `CITY_ENV`). The `:-` empty default lets the stack start before a city has been chosen.

Put the two keys in the stack's `.env` as well (any starting value is fine). Containers that use `network_mode: service:<your vpn service>` must be listed in `DEPENDENT_SERVICES`, because they lose their network when the VPN container is recreated and have to be recreated with it.

For the exit-IP line, turn on Gluetun's HTTP proxy and publish it:

```yaml
services:
  gluetun:
    environment:
      - HTTPPROXY=on
    ports:
      - "8888:8888/tcp"
```

Then set `GLUETUN_PROXY_URL` to an address this app's container can reach (see the example compose file). If the proxy is unset, switches still work and the page says the IP check was skipped.

AirVPN city names that contain a comma ("Phoenix, Arizona") are written the way Gluetun stores them ("Phoenix Arizona"). Gluetun removes commas because `SERVER_CITIES` is itself a comma-separated list.

## The mount path has to match

Compose resolves a relative bind mount (for example `./gluetun:/gluetun`) against the project directory **on the host**, the machine where the Docker daemon runs. This app runs `docker compose` from inside its own container, so the stack folder must be mounted into that container at the **same absolute path** it has on the host:

```yaml
volumes:
  - /path/to/vpn-stack:/path/to/vpn-stack
environment:
  STACK_DIR: /path/to/vpn-stack
```

`STACK_DIR` is that path. It is also where the `.env` file lives (`ENV_FILE`, default `.env` inside `STACK_DIR`).

## Setup

1. Install Docker on the server. This app's image includes the Docker **client** and the Compose plugin; it uses the host's daemon.

2. Generate a password hash and a session secret on any machine with Python:

   ```bash
   python -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   python -m app.hash_password
   python -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

   The hash command reads the password from the terminal, not from the arguments, so it does not land in shell history. Paste the `PASSWORD_HASH=` line it prints. That line already doubles every `$`.

   Compose treats `$name` in an env file as interpolation. A bcrypt hash is full of dollar signs (`$2b$12$...`). Unescaped, Compose deletes pieces of the hash and login never works. `$$` is how you write a literal `$`.

3. Copy `.env.example` to `.env` next to the switcher's compose file (this is the switcher's config, not the VPN stack's `.env`) and fill in `PASSWORD_HASH`, `SESSION_SECRET`, and `STACK_DIR`.

4. Make the edits in [the VPN stack](#change-this-in-the-vpn-stack) above.

5. Build and start, from this repo:

   ```bash
   export DOCKER_GID="$(stat -c '%g' /var/run/docker.sock)"
   export APP_UID="$(id -u)"
   export APP_GID="$(id -g)"
   docker compose -f docker-compose.example.yml up -d --build
   ```

   Edit the example first: replace `/path/to/vpn-stack`, set `LISTEN_ADDRESS` to a private address, and set `DEPENDENT_SERVICES` to the services that share the VPN network. `APP_UID` must be able to write the stack's `.env`. `DOCKER_GID` is the socket's group, which is a different number on every machine; `group_add` grants it at runtime so the image does not have to be rebuilt per host.

6. Open `http://<private-address>:8080` from a device on that network and sign in.

Run a single process. The command in the image does. A second worker would not share the in-memory switch lock or the login limiter.

## Configuration

| Variable | Default | What it does |
| --- | --- | --- |
| `PASSWORD_HASH` | required | bcrypt hash of the single password. Only the hash is stored. |
| `SESSION_SECRET` | required | Signs the session cookie. At least 16 characters. |
| `STACK_DIR` | required | Absolute path of the VPN compose project. Same path on the host and in this container. |
| `ENV_FILE` | `.env` | Env file to edit, relative to `STACK_DIR` unless absolute. |
| `COMPOSE_FILE` | compose's own default | Optional `-f` file, relative to `STACK_DIR` unless absolute. |
| `VPN_SERVICE` | `gluetun` | Compose service to recreate. |
| `VPN_CONTAINER` | empty | Container name to inspect. Empty asks `docker compose ps` for the service's container. |
| `DEPENDENT_SERVICES` | empty | Comma-separated services recreated with the VPN (the ones that use its network). |
| `COUNTRY_ENV` | `VPN_SERVER_COUNTRIES` | Key written in the stack `.env` for the country. |
| `CITY_ENV` | `VPN_SERVER_CITIES` | Key written in the stack `.env` for the city. |
| `CONTAINER_COUNTRY_ENV` | `SERVER_COUNTRIES` | Key read from the running container. |
| `CONTAINER_CITY_ENV` | `SERVER_CITIES` | Key read from the running container. |
| `LOCATION_REGIONS` | `Europe` | Comma-separated continent names as AirVPN reports them (`Europe`, `America`, `Asia`, …). Empty means every region. |
| `AIRVPN_STATUS_URL` | `https://airvpn.org/api/status/` | Server list. Cached in memory. |
| `LOCATION_CACHE_SECONDS` | `300` | How long a successful list is reused. |
| `LOCATION_FETCH_TIMEOUT` | `15` | Seconds for one status request. |
| `GLUETUN_PROXY_URL` | empty | HTTP proxy on Gluetun, for example `http://host.docker.internal:8888`. The exit-IP check is skipped when this is empty. Also the fallback for the auto-picked city when the control server is not set. |
| `GLUETUN_CONTROL_URL` | empty | Base URL of Gluetun's control server, for example `http://host.docker.internal:8000`. When no country or city is set, the page reads the connected city from `GET /v1/publicip/ip`. |
| `GLUETUN_CONTROL_API_KEY` | empty | Sent as `X-API-Key` when the control server requires auth. Leave empty only if that server allows unauthenticated reads on your private network. |
| `IP_INFO_URL` | `https://airvpn.org/api/whatismyip/,https://ipinfo.io/json` | Address lookup services, comma-separated. The next one is asked when one refuses or does not answer. `http://ip-api.com/json` works too. |
| `COMPOSE_TIMEOUT_SECONDS` | `180` | Ceiling for `docker compose up`. |
| `HEALTH_TIMEOUT_SECONDS` | `120` | How long to wait for Gluetun to become healthy. |
| `HEALTH_POLL_SECONDS` | `2` | Pause between health checks. |
| `IP_CHECK_TIMEOUT_SECONDS` | `20` | Ceiling for the exit-IP lookup, including retries. |
| `QBITTORRENT_URL` | empty | qBittorrent's WebUI address, for [auto-fix](#auto-fix). |
| `QBITTORRENT_API_KEY` | empty | qBittorrent WebUI API key. Auto-fix is unavailable without it. |
| `QBITTORRENT_SERVICE` | `qbittorrent` | Compose service that auto-fix restarts. |
| `STATE_FILE` | `.vpn-switcher.json` | Auto-fix's saved state, relative to `STACK_DIR`. The history file gets the same name with `-history` added. |
| `AUTOFIX_CHECK_SECONDS` | `60` | Pause between checks. |
| `AUTOFIX_STUCK_SECONDS` | `600` | How long a clog has to last before the first fix. |
| `AUTOFIX_RECHECK_SECONDS` | `300` | How long each fix gets to work before the next one. |
| `TZ` | `UTC` | Time zone for the times and days in the history. |
| `SECURE_COOKIE` | `false` | Set `true` when the app is served over HTTPS. |
| `SESSION_MAX_AGE_SECONDS` | `604800` | Session cookie lifetime (7 days). |
| `LOGIN_MAX_ATTEMPTS` | `5` | Failed logins allowed per client address. |
| `LOGIN_WINDOW_SECONDS` | `600` | Window for that limit. |
| `HOST` / `PORT` | `0.0.0.0` / `8080` | Where the process listens inside the container. |

`COMPOSE_PROJECT_NAME` and other `COMPOSE_*` variables are passed through to the compose command if you set them on this container. The rest of this process's environment is not: Compose would otherwise let those variables override the stack's `.env`, including the location just written, and the password hash would be visible to the child process.

The heading is the location saved in the stack `.env`, read from the running container (`CONTAINER_COUNTRY_ENV` / `CONTAINER_CITY_ENV`, falling back to the `.env` key names). If the container cannot be read, the page shows the `.env` values and says so. If the container and the file disagree, the container wins and the page says the file is different.

When both the country and the city are empty, Gluetun has picked a server itself. The heading then shows where the tunnel actually is, with the note "Auto-picked", and that city is marked "You're here" if the name matches the list. The preferred source is Gluetun's control server (`GLUETUN_CONTROL_URL`): it already knows the city and uses a full country name. If that URL is unset, or the control server has no city, the page uses the same exit lookup as the line under the heading (`GLUETUN_PROXY_URL` and `IP_INFO_URL`), and prefers an answer that names a city. AirVPN's names only the country. A 2-letter country code from that lookup (ipinfo.io sends "NL") is matched to AirVPN's country code. If the city cannot be read, the heading says the location is unknown.

## Security

- **The Docker socket is full control of the host's containers.** Anyone who can act as this app can start, stop, and replace them. Keep the app on a private network. Publish its port on a tailnet address or on `127.0.0.1`, not on a public interface.
- One shared password. The plain password is never stored. Login is checked against the bcrypt hash, and failed attempts are rate-limited in memory (per process, reset on restart).
- The session cookie is signed, `HttpOnly`, and `SameSite=Lax`. Set `SECURE_COOKIE=true` behind HTTPS so the browser only sends it on HTTPS.
- Login, logout, switching, and every auto-fix change require a CSRF token from the session.
- The page loads nothing from other sites. The font, map, flags, and icons are served by the app.
- The generated API docs (`/docs`, `/redoc`, `/openapi.json`) are turned off. Someone who is not logged in only receives the login page and its static files.
- Docker errors are shown in the page. Lines that look like a private key, password, or token are removed first, because Compose sometimes echoes a service's environment when a command fails.
- Do not commit `.env`. It is gitignored. `.env.example` has placeholders only.

## Where the code lives

The layout is the whole design. There is no framework beyond FastAPI, and no database.

| File | Role |
| --- | --- |
| `app/main.py` | Routes and HTML. The controller. |
| `app/config.py` | `Settings` loaded from environment variables. |
| `app/auth.py` | bcrypt check, CSRF comparison, login rate limit. No HTTP types, so the CLI and the tests call it directly. |
| `app/hash_password.py` | `python -m app.hash_password`. |
| `app/envfile.py` | Read and atomically update the stack `.env`. |
| `app/locations.py` | Fetch AirVPN's status list, keep the cities Gluetun can connect to, and cache it. |
| `app/dockerctl.py` | The `docker compose` command, health wait, and container env. |
| `app/ipcheck.py` | Exit IP lookup, and the connected city from Gluetun's control server when no city is saved. |
| `app/switcher.py` | One switch, start to finish, and the one-at-a-time lock. |
| `app/qbittorrent.py` | Asks qBittorrent about peers and trackers, and decides if that is a clog. |
| `app/autofix.py` | The auto-fix rules, the loop that applies them, and its saved state. |
| `app/history.py` | Remembers everything else that happened to the VPN, and saves it. |
| `app/timeline.py` | Puts both together for the History card. |
| `app/statefile.py` | Saves state as JSON, without leaving half a file after a crash. |
| `app/templates/` | Jinja HTML: the login page, the main page, and the settings page. |
| `app/static/app.js` | The list, comparing, switching, and auto-fix without a reload. The forms work without it. |
| `app/static/map.js` | Draws the map and its circles. |
| `app/static/metrics.js` | The three numbers, and what counts as good for each. |
| `app/static/look.js` | Saves and applies the colours picked in the settings. |
| `app/static/style.css` | Colours and layout, phone first. |
| `app/static/europe.json`, `flags.svg` | Country outlines, city positions, and flags. Written by `tools/build_assets.py`. |
| `tools/build_assets.py` | Rebuilds those two files. Run it after adding a city or a country in it. |
| `tests/` | pytest. Docker, AirVPN, and qBittorrent are faked. |
| `.github/workflows/ci.yml` | pytest and a Docker image build on pull requests and on pushes to `main`. |

A few Python shapes that map to C#:

- A `dataclass` with `frozen=True` is a record: fields are set once, then not assigned.
- `Path` is the path type. `os.replace` is an atomic rename, the same idea as replacing a file by renaming a finished temp file over it.
- `list[str] | None` is a nullable type. No `null` keyword; the value is `None`.
- The web server is async. `asyncio.to_thread(...)` runs the blocking Docker wait on a worker thread so other requests (the login page, a status check) can still be answered. Like `Task.Run`, with the lock still owned by the request.
- Dependencies are imported, not injected through a container. Tests replace a function with `monkeypatch`.

## Develop

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
pytest
docker build -t vpn-switcher .
```

`pytest` does not need Docker or a network. The image build does need network access, to download the Docker CLI and Compose plugin.

The same two commands run in GitHub Actions on every pull request to `main` and on every push to `main`. The image is built there and not pushed.

## Credits

- Country outlines: [world-atlas](https://github.com/topojson/world-atlas), from [Natural Earth](https://www.naturalearthdata.com/) data
- Flags: [circle-flags](https://github.com/HatScripts/circle-flags)
- Font: [Inter](https://rsms.me/inter/)

Their licences are in [`app/static/third-party.txt`](app/static/third-party.txt).
