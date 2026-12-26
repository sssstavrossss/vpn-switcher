"""HTTP routes. This is the controller layer.

Pages are server-rendered HTML. The script in the browser draws the map and
calls the same POSTs the forms would send, so the page can show "Switching…"
without a full reload. With JavaScript disabled the forms still work.

Routes:
- GET  /login     sign-in form
- POST /login     check the password, set a signed session cookie
- POST /logout    clear the session
- GET  /          the map and the city list
- GET  /settings  the page's colours, and sign out
- POST /switch    move the VPN
- GET  /status    current exit IP and, when no city is saved, the auto-picked place
- GET  /autofix   what auto-fix is doing now
- POST /autofix   turn auto-fix on or off
- POST /autofix/cities   save the cities it may use
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from app.auth import LoginLimiter, csrf_matches, new_csrf_token, verify_password
from app.autofix import AutoFix, Event, Kind, Outcome
from app.config import Settings
from app.errors import AppError, SwitchBusyError
from app.ipcheck import ExitStatus, fetch_exit_info, resolve_exit
from app.locations import ROOM_BELOW, Location, LocationCache, same_place
from app.switcher import DisplayLocation, SwitchGate, SwitchOutcome, choose_display, perform_switch, read_current

# Long enough for one control-server call or a couple of proxy tries.
# Short enough that a dead proxy does not hold the location list hostage.
# /status keeps trying for the full IP_CHECK_TIMEOUT_SECONDS and then
# corrects the heading.
_PAGE_EXIT_WAIT = 4.0

log = logging.getLogger(__name__)

PACKAGE_DIR = Path(__file__).resolve().parent
STATIC_DIR = PACKAGE_DIR / "static"


def _static_url() -> str:
    """A path that changes with the files, so a new page never gets an old script from the browser's cache."""
    digest = hashlib.sha256()
    for path in sorted(STATIC_DIR.iterdir()):
        digest.update(path.read_bytes())
    return f"/static/{digest.hexdigest()[:10]}"


STATIC_URL = _static_url()


def _speed(gigabits: float) -> str:
    return f"{gigabits:.0f}" if gigabits >= 9.95 else f"{gigabits:.1f}"


templates = Jinja2Templates(directory=PACKAGE_DIR / "templates")
templates.env.globals["static"] = STATIC_URL
templates.env.filters["speed"] = _speed


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the app. uvicorn calls this with no arguments (`--factory`)."""
    settings = settings if settings is not None else Settings.from_env()
    # uvicorn only sets up its own loggers. Without this, the app's info
    # lines (switches, auto-fix steps) never reach `docker logs`.
    logging.basicConfig(format="%(levelname)s:     %(message)s")
    logging.getLogger("app").setLevel(logging.INFO)
    # Swagger, ReDoc, and /openapi.json are off for everyone, including a
    # signed-in browser. They only describe the routes. Without a session
    # the app serves the login page and the files under /static.
    app = FastAPI(
        title="VPN switcher",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=_run_autofix,
    )
    app.state.settings = settings
    app.state.cache = LocationCache(settings)
    app.state.limiter = LoginLimiter(settings.login_max_attempts, settings.login_window_seconds)
    app.state.gate = SwitchGate()
    app.state.autofix = AutoFix(settings, app.state.gate)

    # The session cookie is signed with SESSION_SECRET. The server does not
    # store sessions; it can tell if the cookie was tampered with because
    # the signature would no longer match (same idea as ASP.NET's data
    # protection cookie, in a simpler form).
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret,
        session_cookie="vpn_switcher_session",
        max_age=settings.session_max_age,
        same_site="lax",
        https_only=settings.secure_cookie,
        path="/",
    )
    app.mount(STATIC_URL, StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/login")
    def login_form(request: Request) -> Response:
        if _authenticated(request):
            return _redirect("/")
        return _login_page(request, error=None, status_code=200)

    @app.post("/login")
    def login(request: Request, password: str = Form(""), csrf_token: str = Form("")) -> Response:
        if _authenticated(request):
            return _redirect("/")
        if not csrf_matches(_csrf(request), csrf_token):
            return _login_page(request, error="Reload the page and try again.", status_code=403)

        client = _client_address(request)
        limiter: LoginLimiter = request.app.state.limiter
        if limiter.too_many(client):
            return _login_page(
                request,
                error="Too many attempts. Wait a few minutes and try again.",
                status_code=429,
            )
        if not verify_password(password, settings.password_hash):
            limiter.record_failure(client)
            log.info("Rejected a login from %s", client)
            return _login_page(request, error="Wrong password.", status_code=401)

        limiter.reset(client)
        # Replace the session so a cookie from before login cannot be reused.
        request.session.clear()
        request.session["authenticated"] = True
        request.session["csrf"] = new_csrf_token()
        return _redirect("/")

    @app.post("/logout")
    def logout(request: Request, csrf_token: str = Form("")) -> Response:
        if _authenticated(request) and not csrf_matches(_csrf(request), csrf_token):
            return _redirect("/")
        request.session.clear()
        return _redirect("/login")

    @app.get("/")
    def index(request: Request) -> Response:
        if not _authenticated(request):
            return _redirect("/login")
        return _index_page(request)

    @app.get("/settings")
    def settings_page(request: Request) -> Response:
        if not _authenticated(request):
            return _redirect("/login")
        return _page(request, "settings.html", {})

    @app.get("/status")
    async def status(request: Request) -> JSONResponse:
        if not _authenticated(request):
            return JSONResponse({"ok": False, "detail": "Login required."}, status_code=401)
        snapshot = await asyncio.to_thread(_status_snapshot, request.app)
        snapshot["switching"] = request.app.state.gate.busy
        return JSONResponse(snapshot)

    @app.post("/switch")
    async def switch(
        request: Request,
        csrf_token: str = Form(""),
        country: str = Form(""),
        city: str = Form(""),
    ) -> Response:
        if not _authenticated(request):
            if _wants_json(request):
                return JSONResponse({"ok": False, "detail": "Login required."}, status_code=401)
            return _redirect("/login")
        if not csrf_matches(_csrf(request), csrf_token):
            outcome = SwitchOutcome(
                ok=False,
                detail="The form expired. Reload the page and try again.",
                status_code=403,
            )
            return _switch_response(request, outcome)

        gate: SwitchGate = request.app.state.gate
        try:
            await gate.acquire()
        except SwitchBusyError as exc:
            outcome = SwitchOutcome(ok=False, detail=exc.message, status_code=exc.status_code)
            return _switch_response(request, outcome)
        try:
            try:
                outcome = await asyncio.to_thread(
                    perform_switch,
                    settings,
                    request.app.state.cache,
                    country,
                    city,
                )
            except AppError as exc:
                outcome = SwitchOutcome(ok=False, detail=exc.message, status_code=exc.status_code)
            except Exception:
                log.exception("Unexpected failure during a switch")
                outcome = SwitchOutcome(
                    ok=False,
                    detail="Something went wrong. The server log has the details.",
                    status_code=500,
                )
        finally:
            await gate.release()
        if outcome.env_updated:
            request.app.state.autofix.note_manual_switch(outcome.country, outcome.city, connected=outcome.ok)
        return _switch_response(request, outcome)

    @app.get("/autofix")
    async def autofix_status(request: Request) -> JSONResponse:
        if not _authenticated(request):
            return JSONResponse({"ok": False, "detail": "Login required."}, status_code=401)
        return JSONResponse(_autofix_state(request.app))

    @app.post("/autofix")
    async def autofix_turn(request: Request, csrf_token: str = Form(""), on: bool = Form(False)) -> Response:
        refused = _refuse_autofix_change(request, csrf_token)
        if refused:
            return refused
        request.app.state.autofix.turn(on)
        return _autofix_changed(request)

    @app.post("/autofix/cities")
    async def autofix_cities(
        request: Request,
        csrf_token: str = Form(""),
        city: list[str] = Form([]),
    ) -> Response:
        refused = _refuse_autofix_change(request, csrf_token)
        if refused:
            return refused
        request.app.state.autofix.choose_cities(_ticked(city))
        return _autofix_changed(request)

    @app.post("/autofix/city")
    async def autofix_city(
        request: Request,
        csrf_token: str = Form(""),
        city: str = Form(""),
        allowed: bool = Form(False),
    ) -> Response:
        """One tick. The whole list would undo ticks made on another device."""
        refused = _refuse_autofix_change(request, csrf_token)
        if refused:
            return refused
        for chosen in _ticked([city]):
            request.app.state.autofix.allow_city(chosen, allowed)
        return _autofix_changed(request)

    return app


@asynccontextmanager
async def _run_autofix(app: FastAPI) -> AsyncIterator[None]:
    """Run the auto-fix checks next to the web server, and stop them with it."""
    checks = asyncio.create_task(app.state.autofix.run())
    yield
    checks.cancel()
    with suppress(asyncio.CancelledError):
        await checks


def _ticked(values: list[str]) -> list[tuple[str, str]]:
    """Read "Latvia|Riga" from a checkbox.

    A city that is not in AirVPN's list is never switched to, so an odd
    value here does nothing.
    """
    pairs = [value.partition("|") for value in values]
    return [(country, name) for country, _, name in pairs if country and name]


def _refuse_autofix_change(request: Request, csrf_token: str) -> Response | None:
    if not _authenticated(request):
        if _wants_json(request):
            return JSONResponse({"ok": False, "detail": "Login required."}, status_code=401)
        return _redirect("/login")
    if not csrf_matches(_csrf(request), csrf_token):
        if _wants_json(request):
            detail = "The form expired. Reload the page and try again."
            return JSONResponse({"ok": False, "detail": detail}, status_code=403)
        return _redirect("/")
    return None


def _autofix_changed(request: Request) -> Response:
    return JSONResponse(_autofix_state(request.app)) if _wants_json(request) else _redirect("/")


def _autofix_state(app: FastAPI) -> dict:
    autofix: AutoFix = app.state.autofix
    return {
        "ok": True,
        "on": autofix.enabled,
        "status": autofix.status,
        "mood": autofix.mood,
        "plan": _autofix_plan(app),
        "cities": ["|".join(city) for city in autofix.shortlist],
        "latest": _latest(autofix),
    }


def _autofix_plan(app: FastAPI) -> str:
    minutes = round(app.state.settings.autofix_stuck_seconds / 60)
    first = f"When downloads can't reach anyone for {minutes} minutes, it restarts qBittorrent."
    match len(app.state.autofix.shortlist):
        case 0:
            return f"{first} Tick cities in the list, and it can also switch to one of them."
        case 1:
            return f"{first} If that doesn't help, it switches to the city you ticked."
        case count:
            return f"{first} If that doesn't help, it switches to the least busy of the {count} cities you ticked."


def _switch_response(request: Request, outcome: SwitchOutcome) -> Response:
    if _wants_json(request):
        return JSONResponse(outcome.as_dict(), status_code=outcome.status_code)
    kind = "error" if not outcome.ok else "warn" if outcome.detail and not outcome.unchanged else "ok"
    banner = outcome.detail
    if outcome.ok and outcome.exit_ip:
        place = outcome.exit_label or outcome.label
        extra = f"Exit {outcome.exit_ip}" + (f" · {place}" if place else "")
        banner = f"{banner} {extra}".strip() if banner else extra
        kind = "warn" if outcome.detail else "ok"
    return _index_page(request, banner=banner, banner_kind=kind, status_code=outcome.status_code if not outcome.ok else 200)


def _index_page(
    request: Request,
    banner: str | None = None,
    banner_kind: str = "ok",
    status_code: int = 200,
) -> Response:
    settings: Settings = request.app.state.settings
    try:
        locations = request.app.state.cache.get()
        load_error = None
    except AppError as exc:
        locations = []
        load_error = exc.message

    current = read_current(settings)
    # Saved country/city: the heading is that choice, and the exit line
    # stays "Checking…" until /status (no extra lookup on this request).
    # Nothing saved: ask where the tunnel actually is, so the first paint
    # does not say "no location selected" above a real exit.
    if current.country or current.city:
        observed = None
    else:
        observed = resolve_exit(settings, timeout=_PAGE_EXIT_WAIT)
    display = choose_display(current, observed, locations)

    if banner is None and load_error:
        banner, banner_kind = load_error, "error"
    elif banner is None and current.warning:
        banner, banner_kind = current.warning, "warn"

    autofix: AutoFix = request.app.state.autofix
    cities = [
        {
            "at": location,
            "here": display.matched and same_place(location.country, location.city, display.country, display.city),
            "ticked": (location.country, location.city) in autofix.shortlist,
        }
        for location in sorted(locations, key=_least_busy_first)
    ]
    listed = [(location.country, location.city) for location in locations]
    regions = ", ".join(sorted(name.title() for name in settings.regions))
    return _page(
        request,
        "index.html",
        {
            "display": display,
            "exit_line": _exit_line(observed),
            "banner": banner,
            "banner_kind": banner_kind,
            "heading": f"Cities in {regions}" if regions else "Cities",
            "cities": cities,
            "here": next((city["at"] for city in cities if city["here"]), None),
            "room_below": ROOM_BELOW,
            "fastest": max((location.free or 0 for location in locations), default=0),
            "autofix": autofix,
            "plan": _autofix_plan(request.app),
            # A ticked city whose servers are all down is missing from the
            # list. The form still sends it, or the next save would drop it.
            "ticked_elsewhere": [city for city in autofix.shortlist if city not in listed],
            "latest": _latest(autofix),
            "history": [_history_line(event) for event in reversed(autofix.events[-10:])],
        },
        status_code=status_code,
    )


def _least_busy_first(location: Location) -> tuple[bool, float, str]:
    return location.load is None, location.load or 0, location.label


def _latest(autofix: AutoFix) -> str:
    """Changes when the history does, so the page knows to reload."""
    if not autofix.events:
        return ""
    event = autofix.events[-1]
    return f"{event.at}-{event.outcome}"


_OUTCOME_TEXT = {
    Outcome.PENDING: "Waiting to see if it helped.",
    Outcome.FIXED: "That fixed it.",
    Outcome.NO_HELP: "Didn't help.",
    Outcome.VPN_FINE: "The VPN was fine. Nobody is sharing those downloads.",
}


def _history_line(event: Event) -> dict:
    city = event.city[1] if event.city else ""
    what = {
        Kind.RESTART: "Restarted qBittorrent",
        Kind.SWITCH: f"Switched to {city}",
        Kind.MANUAL: f"You switched to {city}",
    }[event.kind]
    at = datetime.fromtimestamp(event.at)
    return {
        "time": at.strftime("%H:%M"),
        "day": "" if at.date() == datetime.now().date() else at.strftime("%-d %b"),
        "outcome": event.outcome,
        "what": what,
        "result": event.note or _OUTCOME_TEXT.get(event.outcome, "Failed."),
    }


def _status_snapshot(app: FastAPI) -> dict:
    """Location heading plus the exit line. Runs in a worker thread."""
    settings: Settings = app.state.settings
    current = read_current(settings)
    try:
        locations = app.state.cache.get()
    except AppError:
        locations = []
    if current.country or current.city:
        # The heading is the saved choice. The exit lookup is only the
        # address line under it.
        exit_status = fetch_exit_info(settings)
        display = choose_display(current, None, locations)
    else:
        exit_status = resolve_exit(settings)
        display = choose_display(current, exit_status, locations)
    return _status_body(current.warning, display, exit_status)


def _status_body(warning: str | None, display: DisplayLocation, exit_status: ExitStatus) -> dict:
    return {
        "ok": True,
        "country": display.country,
        "city": display.city,
        "label": display.label,
        "place": display.heading,
        "note": display.note,
        "auto_picked": display.auto_picked,
        "matched": display.matched,
        "warning": warning,
        "exit_ip": exit_status.ip,
        "exit_label": exit_status.label,
        "exit_detail": exit_status.error,
    }


def _exit_line(observed: ExitStatus | None) -> str | None:
    """Text for the line under the heading, when we already looked it up."""
    if observed is None:
        return None
    if observed.ip:
        return f"Exit {observed.ip}" + (f" · {observed.label}" if observed.label else "")
    return observed.error


def _login_page(request: Request, *, error: str | None, status_code: int) -> Response:
    return _page(request, "login.html", {"error": error}, status_code=status_code)


def _page(request: Request, name: str, context: dict, *, status_code: int = 200) -> Response:
    context = {"csrf_token": _ensure_csrf(request), **context}
    return _no_store(templates.TemplateResponse(request, name, context, status_code=status_code))


def _ensure_csrf(request: Request) -> str:
    token = request.session.get("csrf")
    if not isinstance(token, str) or not token:
        token = new_csrf_token()
        request.session["csrf"] = token
    return token


def _csrf(request: Request) -> str | None:
    token = request.session.get("csrf")
    return token if isinstance(token, str) else None


def _authenticated(request: Request) -> bool:
    return request.session.get("authenticated") is True


def _wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("accept", "")


def _client_address(request: Request) -> str:
    if request.client is None:
        return "unknown"
    return request.client.host


def _redirect(url: str) -> RedirectResponse:
    return _no_store(RedirectResponse(url, status_code=303))


def _no_store(response: Response) -> Response:
    response.headers["Cache-Control"] = "no-store"
    return response
