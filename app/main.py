from contextlib import asynccontextmanager

from urllib.parse import urlencode

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlmodel import Session
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware

from . import auth, config, sync
from .admin import router as admin_router
from .admin import templates as admin_templates
from .steamguess import router as steamguess_router
from .steamguess import templates as steamguess_templates
from .config import BASE_DIR, IS_CONFIGURED
from .db import get_session, init_db
from .models import Game
from .queries import (
    PLAY_STATUSES,
    get_filtered_games,
    get_games_hltb_unavailable,
    get_games_missing_hltb,
    get_games_missing_steamspy,
    get_library_stats,
    get_release_years,
    get_tag_counts,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


class LoginRequiredMiddleware(BaseHTTPMiddleware):
    """Gates every route behind a login cookie when STEAMHTB_LOGIN is set.

    No-op (every request passes straight through) when login is disabled —
    e.g. a Tailscale-only deployment, where Tailscale itself is already the
    access control and this would just be redundant friction.
    """

    async def dispatch(self, request: Request, call_next):
        if not config.LOGIN_ENABLED:
            return await call_next(request)
        path = request.url.path
        if path == "/login" or path.startswith("/static"):
            return await call_next(request)
        if auth.verify_session_cookie(request.cookies.get(auth.COOKIE_NAME)):
            return await call_next(request)
        return RedirectResponse(url=f"{config.ROOT_PATH}/login?next={path}", status_code=302)


class StripRootPathMiddleware:
    """Drops the STEAMHTB_ROOT_PATH prefix from incoming paths, so the app works whether or not the reverse proxy
    already stripped it. No-op when the prefix is empty. Pure ASGI: it must run before routing and the login gate."""

    def __init__(self, app, root_path: str):
        self.app = app
        self.root_path = root_path

    async def __call__(self, scope, receive, send):
        if self.root_path and scope["type"] in ("http", "websocket"):
            path = scope["path"]
            if path == self.root_path or path.startswith(self.root_path + "/"):
                scope = dict(scope)
                scope["path"] = path[len(self.root_path):] or "/"
                raw = scope.get("raw_path")
                if raw:
                    scope["raw_path"] = raw[len(self.root_path.encode()):] or b"/"
        await self.app(scope, receive, send)


app = FastAPI(title="Steam x HowLongToBeat Library", lifespan=lifespan)
app.add_middleware(LoginRequiredMiddleware)
# Outermost: the grid is ~3 MB of repetitive HTML, which compresses ~15x.
app.add_middleware(GZipMiddleware, minimum_size=1024)
# Added last, so it runs first: the prefix is gone before the login gate and the router see the path.
app.add_middleware(StripRootPathMiddleware, root_path=config.ROOT_PATH)
app.mount("/static", StaticFiles(directory=BASE_DIR / "app" / "static"), name="static")
app.include_router(admin_router)
app.include_router(steamguess_router)
templates = Jinja2Templates(directory=BASE_DIR / "app" / "templates")

for _templates in (templates, admin_templates, steamguess_templates):
    _templates.env.globals["login_enabled"] = config.LOGIN_ENABLED
    _templates.env.globals["base_path"] = config.ROOT_PATH


def format_count(n: int | None) -> str:
    if n is None:
        return ""
    n = int(n)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}".rstrip("0").rstrip(".") + "M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}".rstrip("0").rstrip(".") + "K"
    return str(n)


templates.env.filters["format_count"] = format_count


# Filter defaults. Anything equal to its default is left out of the URL so
# shared/bookmarked links stay short.
FILTER_DEFAULTS = {
    "q": "",
    "tag_names": [],
    "bucket": "any",
    "age": "any",
    "beaten": "any",
    "sort": "name_asc",
    "protondb": "any",
    "year": "any",
    "reviews": "any",
    "status": "any",
}
# Query-string name for each filter (only the tag list differs).
_QS_NAME = {"tag_names": "tags"}


def filter_params(
    q: str = "",
    tags: list[str] = Query(default=[]),
    bucket: str = "any",
    age: str = "any",
    beaten: str = "any",
    sort: str = "name_asc",
    protondb: str = "any",
    year: str = "any",
    reviews: str = "any",
    status: str = "any",
) -> dict:
    return {
        "q": q,
        "tag_names": tags,
        "bucket": bucket,
        "age": age,
        "beaten": beaten,
        "sort": sort,
        "protondb": protondb,
        "year": year,
        "reviews": reviews,
        "status": status,
    }


def filters_url(filters: dict) -> str:
    """Canonical page URL for a filter set (what the browser shows/bookmarks)."""
    pairs = []
    for key, default in FILTER_DEFAULTS.items():
        value = filters[key]
        if value == default:
            continue
        name = _QS_NAME.get(key, key)
        if isinstance(value, list):
            pairs.extend((name, v) for v in value)
        else:
            pairs.append((name, value))
    return "/?" + urlencode(pairs) if pairs else "/"


@app.get("/", response_class=HTMLResponse)
async def index(
    request: Request,
    filters: dict = Depends(filter_params),
    session: Session = Depends(get_session),
):
    games = get_filtered_games(session, **filters)
    tags = get_tag_counts(session)
    stats = get_library_stats(session)
    admin_pending = (
        len(get_games_missing_hltb(session))
        + len(get_games_hltb_unavailable(session))
        + len(get_games_missing_steamspy(session))
    )
    years = get_release_years(session)
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "games": games,
            "tags": tags,
            "f": filters,
            "year_options": [("any", "Cualquiera")]
            + [(str(y), str(y)) for y in years]
            + [("unknown", "Sin fecha")],
            "stats": stats,
            "status": sync.status,
            "configured": IS_CONFIGURED,
            "admin_pending": admin_pending,
        },
    )


@app.get("/games", response_class=HTMLResponse)
async def games_partial(
    request: Request,
    filters: dict = Depends(filter_params),
    session: Session = Depends(get_session),
):
    games = get_filtered_games(session, **filters)
    return templates.TemplateResponse(
        request,
        "partials/game_grid.html",
        {"games": games},
        # The browser's address bar should show the full page with these
        # filters (/?bucket=...), not this partial endpoint.
        headers={"HX-Push-Url": filters_url(filters)},
    )


@app.post("/games/{appid}/status/{value}", response_class=HTMLResponse)
async def set_play_status(
    request: Request,
    appid: int,
    value: str,
    session: Session = Depends(get_session),
):
    """Mark a game finished/abandoned (any other value clears it). Returns the
    re-rendered card so htmx can swap it in place."""
    game = session.get(Game, appid)
    if game is None:
        raise HTTPException(status_code=404)
    game.play_status = value if value in PLAY_STATUSES else None
    session.add(game)
    session.commit()
    session.refresh(game)
    return templates.TemplateResponse(request, "partials/game_card.html", {"game": game})


@app.post("/sync", response_class=HTMLResponse)
async def start_sync(request: Request, force: bool = False):
    sync.start(force=force)
    return templates.TemplateResponse(
        request,
        "partials/sync_status.html",
        {"status": sync.status},
    )


@app.get("/sync/status", response_class=HTMLResponse)
async def sync_status(request: Request):
    response = templates.TemplateResponse(
        request,
        "partials/sync_status.html",
        {"status": sync.status},
    )
    if sync.should_notify_grid():
        response.headers["HX-Trigger"] = "gamesUpdated"
    return response


@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, next: str = "/"):
    return templates.TemplateResponse(request, "login.html", {"next": next, "error": None})


@app.post("/login", response_class=HTMLResponse)
async def login_submit(request: Request):
    form = await request.form()
    password = str(form.get("password", ""))
    next_url = str(form.get("next") or "/")
    if not auth.verify_password(password):
        return templates.TemplateResponse(
            request,
            "login.html",
            {"next": next_url, "error": "Contraseña incorrecta"},
            status_code=401,
        )
    # next_url is a path as the app sees it (prefix already stripped by the proxy): put the prefix back
    response = RedirectResponse(url=f"{config.ROOT_PATH}{next_url}", status_code=302)
    response.set_cookie(
        auth.COOKIE_NAME,
        auth.create_session_cookie(),
        max_age=auth.SESSION_DAYS * 86400,
        httponly=True,
        samesite="lax",
        secure=config.COOKIE_SECURE,
        path=config.ROOT_PATH or "/",
    )
    return response


@app.post("/logout")
async def logout():
    response = RedirectResponse(url=f"{config.ROOT_PATH}/login", status_code=302)
    response.delete_cookie(auth.COOKIE_NAME, path=config.ROOT_PATH or "/")
    return response
