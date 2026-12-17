"""Spotify-Client: OAuth (Authorization Code) + Lesen von Playlists/Tracks."""
import base64
import time
import urllib.parse

import httpx

from . import config, db

AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
API = "https://api.spotify.com/v1"


class SpotifyApiError(RuntimeError):
    """Fehler der Spotify-API mit verstaendlicher Meldung fuer die UI."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code


def _error_text(r: httpx.Response) -> str:
    try:
        err = r.json().get("error")
    except Exception:  # noqa: BLE001
        return r.text[:300]
    if isinstance(err, dict):
        return err.get("message") or str(err)
    if isinstance(err, str):
        return err
    return r.text[:300]


def _raise_for(r: httpx.Response) -> None:
    if r.status_code < 400:
        return
    detail = _error_text(r)
    if r.status_code == 403:
        raise SpotifyApiError(
            403,
            "Spotify verweigert den Zugriff (403). Seit Februar 2026 brauchen Apps im "
            "Personal-/Development-Modus einen Spotify-Premium-Account beim App-Besitzer, "
            "und dein Spotify-Konto muss im Developer Dashboard unter 'User Management' "
            f"eingetragen sein. Spotify meldet: {detail}",
        )
    if r.status_code == 429:
        raise SpotifyApiError(429, "Spotify-Rate-Limit erreicht, bitte kurz warten und erneut versuchen.")
    raise SpotifyApiError(r.status_code, f"Spotify-API-Fehler ({r.status_code}): {detail}")


def build_auth_url(state: str) -> str:
    params = {
        "client_id": config.SPOTIFY_CLIENT_ID,
        "response_type": "code",
        "redirect_uri": config.SPOTIFY_REDIRECT_URI,
        "scope": config.SPOTIFY_SCOPES,
        "state": state,
    }
    return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"


def _basic_auth() -> str:
    raw = f"{config.SPOTIFY_CLIENT_ID}:{config.SPOTIFY_CLIENT_SECRET}".encode()
    return base64.b64encode(raw).decode()


async def exchange_code(code: str) -> None:
    if not config.SPOTIFY_CLIENT_ID or not config.SPOTIFY_CLIENT_SECRET:
        raise RuntimeError("SPOTIFY_CLIENT_ID oder SPOTIFY_CLIENT_SECRET fehlt in .env")
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(
            TOKEN_URL,
            headers={"Authorization": f"Basic {_basic_auth()}"},
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": config.SPOTIFY_REDIRECT_URI,
            },
        )
        if r.status_code != 200:
            raise RuntimeError(f"Spotify Token-Tausch fehlgeschlagen ({r.status_code}): {r.text}")
        t = r.json()
        db.save_token("spotify", t["access_token"], t.get("refresh_token"), t["expires_in"])


async def _refresh() -> None:
    tok = db.get_token("spotify")
    if not tok or not tok["refresh_token"]:
        raise SpotifyApiError(401, "Spotify nicht verbunden.")
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(
            TOKEN_URL,
            headers={"Authorization": f"Basic {_basic_auth()}"},
            data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]},
        )
        if r.status_code != 200:
            detail = _error_text(r)
            if r.status_code in (400, 401):
                # Refresh-Token abgelehnt (abgelaufen/widerrufen, oder Client-ID/Secret
                # passt nicht mehr) -> gespeicherte Verbindung ist nutzlos. Token loeschen,
                # damit die UI wieder "nicht verbunden" anzeigt und neu angemeldet werden kann.
                db.disconnect("spotify")
                raise SpotifyApiError(
                    401,
                    "Spotify-Anmeldung ist abgelaufen oder ungueltig. Bitte Spotify neu verbinden. "
                    f"(Spotify meldet: {detail})",
                )
            raise SpotifyApiError(r.status_code, f"Spotify-Token-Erneuerung fehlgeschlagen ({r.status_code}): {detail}")
        t = r.json()
        db.save_token("spotify", t["access_token"], t.get("refresh_token"), t["expires_in"])


async def _token() -> str:
    tok = db.get_token("spotify")
    if not tok:
        raise SpotifyApiError(401, "Spotify nicht verbunden.")
    if tok["expires_at"] <= int(time.time()):
        await _refresh()
        tok = db.get_token("spotify")
    return tok["access_token"]


async def _get(path: str, params: dict | None = None) -> dict:
    token = await _token()
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.get(f"{API}{path}", headers={"Authorization": f"Bearer {token}"}, params=params)
        if r.status_code == 401:
            await _refresh()
            token = (await _token())
            r = await c.get(f"{API}{path}", headers={"Authorization": f"Bearer {token}"}, params=params)
        _raise_for(r)
        return r.json()


async def list_playlists() -> list[dict]:
    """Alle Playlists des Nutzers, alphabetisch sortiert (case-insensitive)."""
    out: list[dict] = []
    offset = 0
    while True:
        data = await _get("/me/playlists", {"limit": 50, "offset": offset})
        for p in data.get("items", []):
            if not p:
                continue
            out.append({
                "id": p["id"],
                "name": p["name"],
                # Seit Februar 2026 heisst das Feld "items" (frueher "tracks").
                "tracks_total": (p.get("items") or p.get("tracks") or {}).get("total", 0),
                "owner": p.get("owner", {}).get("display_name"),
            })
        if data.get("next"):
            offset += 50
        else:
            break
    out.sort(key=lambda x: (x["name"] or "").casefold())
    return out


async def get_playlist_name(spotify_playlist_id: str) -> str:
    data = await _get(f"/playlists/{spotify_playlist_id}", {"fields": "name"})
    return data.get("name", "Playlist")


async def get_track(spotify_track_id: str) -> dict:
    """Einzelner Track (fuer gezieltes Neu-Pruefen einzelner Songs)."""
    data = await _get(f"/tracks/{spotify_track_id}")
    artists = [a["name"] for a in data.get("artists", []) if a.get("name")]
    return {
        "id": data["id"],
        "name": data.get("name", ""),
        "artists": artists,
        "artist": artists[0] if artists else "",
        "duration_ms": data.get("duration_ms", 0),
        "explicit": bool(data.get("explicit", False)),
    }


async def get_playlist_tracks(spotify_playlist_id: str) -> list[dict]:
    """Tracks einer Playlist. Liefert Name, Hauptkuenstler, alle Kuenstler, Dauer.

    Nutzt GET /playlists/{id}/items - der alte Endpunkt /tracks wurde von Spotify im
    Februar 2026 entfernt; dabei wurde das Feld "track" je Eintrag zu "item"."""
    out: list[dict] = []
    offset = 0
    while True:
        data = await _get(
            f"/playlists/{spotify_playlist_id}/items",
            {"limit": 100, "offset": offset, "additional_types": "track"},
        )
        for entry in data.get("items", []):
            if not entry:
                continue
            tr = entry.get("item") or entry.get("track")
            if tr and tr.get("type", "track") != "track":
                continue  # Podcast-Episoden u.ae. ueberspringen
            if not tr or tr.get("is_local") or not tr.get("id"):
                continue
            artists = [a["name"] for a in tr.get("artists", []) if a.get("name")]
            out.append({
                "id": tr["id"],
                "name": tr["name"],
                "artists": artists,
                "artist": artists[0] if artists else "",
                "duration_ms": tr.get("duration_ms", 0),
                "explicit": bool(tr.get("explicit", False)),
            })
        if data.get("next"):
            offset += 100
        else:
            break
    return out
