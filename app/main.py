"""FastAPI-App: OAuth-Flows, REST-API fuer die UI, Auslieferung der Web-UI."""
import asyncio
import secrets
import urllib.parse
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, BackgroundTasks, HTTPException, Request
from fastapi.responses import RedirectResponse, FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from itsdangerous import BadSignature, URLSafeTimedSerializer

from . import config, db, spotify, youtube, sync, llm

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    db.init()
    yield


app = FastAPI(title="Spotify → YouTube Sync", lifespan=_lifespan)
STATIC = Path(__file__).resolve().parent.parent / "static"

# CSRF-State fuer OAuth: signiert statt im Speicher, damit er einen Server-Neustart
# (z.B. durch --reload waehrend der Anmeldung) uebersteht. Gueltig 15 Minuten.
_signer = URLSafeTimedSerializer(config.SECRET_KEY, salt="oauth-state")
_STATE_MAX_AGE = 15 * 60


def _new_state(service: str) -> str:
    return _signer.dumps({"s": service, "n": secrets.token_urlsafe(8)})


def _state_ok(state: str | None, service: str) -> bool:
    if not state:
        return False
    try:
        data = _signer.loads(state, max_age=_STATE_MAX_AGE)
    except BadSignature:
        return False
    return isinstance(data, dict) and data.get("s") == service


def _back_with_error(msg: str) -> RedirectResponse:
    """Zurueck zur App mit lesbarer Meldung statt rohem JSON."""
    return RedirectResponse("/?" + urllib.parse.urlencode({"error": msg}))


@app.middleware("http")
async def _no_cache_ui(request: Request, call_next):
    # Oberflaeche nie aus dem Browser-Cache laden, sonst mischt sich nach einem
    # Update altes HTML mit neuem CSS (z.B. verschwundene Navigation).
    response = await call_next(request)
    path = request.url.path
    if path in ("/", "/review") or path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.exception_handler(spotify.SpotifyApiError)
async def _spotify_error(_req: Request, exc: spotify.SpotifyApiError):
    # Echte Ursache an die UI weitergeben statt pauschal "nicht verbunden".
    status = exc.status_code if 400 <= exc.status_code < 600 else 502
    return JSONResponse({"detail": str(exc)}, status_code=status)


# ---------------- OAuth ----------------
@app.get("/login/spotify")
def login_spotify():
    if not config.SPOTIFY_CLIENT_ID:
        raise HTTPException(500, "SPOTIFY_CLIENT_ID fehlt in .env")
    return RedirectResponse(spotify.build_auth_url(_new_state("spotify")))


@app.get("/callback/spotify")
async def callback_spotify(code: str | None = None, state: str | None = None, error: str | None = None):
    if error:
        return _back_with_error(f"Spotify-Anmeldung abgebrochen: {error}")
    if not code or not _state_ok(state, "spotify"):
        return _back_with_error(
            "Spotify-Anmeldung ist abgelaufen oder ungueltig. Bitte nochmal auf „Spotify verbinden“ klicken."
        )
    try:
        await spotify.exchange_code(code)
    except Exception as e:  # noqa: BLE001
        return _back_with_error(f"Spotify-Verbindung fehlgeschlagen: {e}")
    return RedirectResponse("/?connected=spotify")


@app.get("/login/youtube")
def login_youtube():
    if not config.GOOGLE_CLIENT_ID:
        raise HTTPException(500, "GOOGLE_CLIENT_ID fehlt in .env")
    return RedirectResponse(youtube.build_auth_url(_new_state("youtube")))


@app.get("/callback/youtube")
async def callback_youtube(code: str | None = None, state: str | None = None, error: str | None = None):
    if error:
        return _back_with_error(f"YouTube-Anmeldung abgebrochen: {error}")
    if not code or not _state_ok(state, "youtube"):
        return _back_with_error(
            "YouTube-Anmeldung ist abgelaufen oder ungueltig. Bitte nochmal auf „YouTube verbinden“ klicken."
        )
    try:
        await youtube.exchange_code(code)
    except Exception as e:  # noqa: BLE001
        return _back_with_error(f"YouTube-Verbindung fehlgeschlagen: {e}")
    return RedirectResponse("/?connected=youtube")


@app.post("/api/disconnect/{service}")
def disconnect(service: str):
    if service not in ("spotify", "youtube"):
        raise HTTPException(404)
    db.disconnect(service)
    return {"ok": True}


# ---------------- API ----------------
@app.get("/api/status")
def status():
    return {
        "spotify": db.is_connected("spotify"),
        "youtube": db.is_connected("youtube"),
        "quota_used_today": db.quota_used_today(),
        "quota_limit": 10000,
    }


@app.get("/api/playlists")
async def playlists():
    if not db.is_connected("spotify"):
        raise HTTPException(401, "Spotify nicht verbunden.")
    items = await spotify.list_playlists()
    # durchnummeriert + alphabetisch (Sortierung in spotify.list_playlists)
    return [{"index": i + 1, **p} for i, p in enumerate(items)]


@app.post("/api/sync")
async def start_sync(req: Request, bg: BackgroundTasks):
    if not (db.is_connected("spotify") and db.is_connected("youtube")):
        raise HTTPException(401, "Beide Dienste muessen verbunden sein.")
    body = await req.json()
    playlists = body.get("playlists") or []
    if not playlists:
        raise HTTPException(400, "Keine Playlist ausgewaehlt.")
    remove_extras = bool(body.get("remove_extras", True))
    min_conf = float(body.get("min_confidence", 0.55))
    use_ai = bool(body.get("use_ai", False)) and llm.model_ready()

    job_id = sync.new_job(playlists)
    bg.add_task(sync.run_sync, job_id, remove_extras, min_conf, use_ai)
    return {"job_id": job_id}


@app.get("/api/ai-status")
def ai_status():
    """Ob die optionale lokale KI-Unterstuetzung genutzt werden kann: Pakete
    installiert (llama-cpp-python) und Modell bereits heruntergeladen."""
    return {"configured": llm.is_configured(), "model_ready": llm.model_ready()}


@app.post("/api/ai-download")
def ai_download(bg: BackgroundTasks):
    """Startet den Modell-Download im Hintergrund (nicht blockierend) - Fortschritt
    laesst sich ueber /api/ai-download-status abfragen (echter Fortschrittsbalken
    in der UI statt nur "laedt...")."""
    if not llm.is_configured():
        raise HTTPException(400, "llama-cpp-python ist nicht installiert - siehe requirements.txt.")
    if llm.model_ready():
        return {"ok": True, "already_ready": True}
    bg.add_task(llm.download_model)
    return {"ok": True, "started": True}


@app.get("/api/ai-download-status")
def ai_download_status():
    return llm.download_status()


@app.post("/api/reset-uncertain")
def reset_uncertain():
    n = db.clear_uncertain()
    return {"ok": True, "cleared": n}


@app.get("/api/review")
async def review():
    """Nicht sicher erkannte Lieder je bereits synchronisierter Playlist.
    Liest aus dem lokalen Snapshot vom letzten Sync (sofort, keine Quota). Nur fuer
    Playlists, die vor Einfuehrung des Snapshots synchronisiert wurden, wird einmalig
    parallel bei Spotify nachgeladen und der Snapshot gespeichert."""
    missing_ids = db.mapped_playlist_ids() - db.snapshot_playlist_ids()
    if missing_ids:
        if not db.is_connected("spotify"):
            raise HTTPException(401, "Spotify nicht verbunden.")
        names = {p["id"]: p["name"] for p in await spotify.list_playlists()}
        sem = asyncio.Semaphore(6)

        async def fill(pid: str) -> None:
            if pid not in names:
                return  # Playlist gibt es bei Spotify nicht mehr
            async with sem:
                tracks = await spotify.get_playlist_tracks(pid)
            db.save_playlist_snapshot(pid, names[pid], tracks)

        await asyncio.gather(*(fill(pid) for pid in missing_ids))
    return db.uncertain_by_playlist()


@app.post("/api/recheck-track")
async def recheck_track(req: Request):
    """Sucht einen einzelnen Song gezielt neu bei YouTube (ignoriert den Cache) -
    fuer die 'Fehlende Lieder'-Seite, z.B. nachdem sich das Matching verbessert hat.
    Kostet YouTube-Quota (eine Suche)."""
    if not (db.is_connected("spotify") and db.is_connected("youtube")):
        raise HTTPException(401, "Beide Dienste muessen verbunden sein.")
    body = await req.json()
    spotify_track_id = body.get("spotify_track_id")
    if not spotify_track_id:
        raise HTTPException(400, "spotify_track_id fehlt.")
    min_conf = float(body.get("min_confidence", 0.55))
    use_ai = bool(body.get("use_ai", False)) and llm.model_ready()
    try:
        result = await sync.recheck_track(spotify_track_id, min_conf, use_ai)
    except youtube.QuotaExceeded as e:
        raise HTTPException(429, str(e))
    except youtube.YouTubeApiError as e:
        raise HTTPException(502, str(e))
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Song konnte nicht neu geprueft werden: {e}")
    return result


@app.post("/api/sync/{job_id}/cancel")
async def cancel_sync(job_id: str, req: Request):
    body = {}
    try:
        body = await req.json()
    except Exception:  # noqa: BLE001
        pass
    playlist_id = body.get("playlist_id")
    if not sync.cancel(job_id, playlist_id):
        raise HTTPException(404, "Job unbekannt.")
    return {"ok": True, "scope": playlist_id or "all"}


@app.get("/api/sync/latest")
def sync_latest():
    """Zuletzt gestarteter Job (oder null) - die UI nimmt ihn nach Neuladen wieder auf."""
    jid = sync.LATEST_JOB_ID
    return {"job_id": jid if jid in sync.JOBS else None}


@app.get("/api/sync/{job_id}")
def sync_status(job_id: str):
    job = sync.JOBS.get(job_id)
    if not job:
        raise HTTPException(404, "Job unbekannt.")
    return JSONResponse(job)


# ---------------- UI ----------------
@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/review")
def review_page():
    return FileResponse(STATIC / "review.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
