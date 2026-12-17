"""Sync-Orchestrierung pro Playlist + In-Memory-Job-Tracking + Abbrechen."""
import re
import uuid

from . import config, db, spotify, youtube, matching, llm

# In-Memory-Jobs (Single-User-Betrieb)
JOBS: dict[str, dict] = {}
# Zuletzt gestarteter Job - damit die UI nach einem Neuladen der Seite weiter anzeigen kann
LATEST_JOB_ID: str | None = None
# Abbruch-Flags getrennt halten (Set ist nicht JSON-serialisierbar)
CANCEL: dict[str, dict] = {}

# Wie viele der heuristisch besten Kandidaten der KI vorgelegt werden (siehe
# _search_and_save) - begrenzt die Promptgroesse, damit sie zuverlaessig zu
# einer Antwort kommt, statt bei vielen Kandidaten mitten in der Bewertung das
# Denk-Budget zu verbrauchen.
AI_CANDIDATE_LIMIT = 5


def new_job(playlists: list[dict]) -> str:
    """playlists: Liste von {'id':..., 'name':...} in gewuenschter Reihenfolge."""
    jid = uuid.uuid4().hex[:12]
    JOBS[jid] = {
        "id": jid,
        "state": "running",
        "log": [],
        "needs_review": [],
        "quota_used_today": db.quota_used_today(),
        "quota_limit": 10000,
        "error": None,
        "queue": [
            {"spotify_id": p["id"], "name": p.get("name") or p["id"],
             "status": "queued", "added": 0, "removed": 0,
             "cached": 0, "searched": 0, "review": 0, "skipped": 0,
             "total": 0, "processed": 0, "phase": "", "error": None}
            for p in playlists
        ],
    }
    CANCEL[jid] = {"all": False, "ids": set()}
    global LATEST_JOB_ID
    LATEST_JOB_ID = jid
    return jid


def cancel(job_id: str, playlist_id: str | None = None) -> bool:
    c = CANCEL.get(job_id)
    if c is None:
        return False
    if playlist_id:
        c["ids"].add(playlist_id)
    else:
        c["all"] = True
    return True


def _cancelled(job_id: str, playlist_id: str) -> bool:
    c = CANCEL.get(job_id, {})
    return c.get("all") or playlist_id in c.get("ids", set())


def _log(job: dict, msg: str) -> None:
    job["log"].append(msg)


def _is_auth_error(e: Exception) -> bool:
    """Anmeldung bei YouTube oder Spotify fehlt/ist ungueltig - betrifft den ganzen Job."""
    if isinstance(e, youtube.AuthError):
        return True
    return isinstance(e, spotify.SpotifyApiError) and e.status_code == 401


def _friendly_message(e: Exception) -> str:
    if isinstance(e, youtube.YouTubeApiError):
        return str(e)
    return f"Unerwarteter Fehler ({type(e).__name__}): {e}"


async def run_sync(job_id: str, remove_extras: bool, min_confidence: float,
                   use_ai: bool = False) -> None:
    job = JOBS[job_id]
    try:
        for item in job["queue"]:
            if CANCEL.get(job_id, {}).get("all"):
                if item["status"] == "queued":
                    item["status"] = "cancelled"
                continue
            if _cancelled(job_id, item["spotify_id"]):
                item["status"] = "cancelled"
                _log(job, f"⏹ „{item['name']}“ übersprungen (abgebrochen).")
                continue
            try:
                await _sync_one(job, job_id, item, remove_extras, min_confidence, use_ai)
            except youtube.QuotaExceeded:
                # Tageskontingent betrifft den ganzen Job, nicht nur diese Playlist -> abbrechen.
                raise
            except Exception as e:  # noqa: BLE001
                if _is_auth_error(e):
                    # Anmeldung ungueltig -> alle weiteren Listen wuerden genauso scheitern.
                    item["status"] = "error"
                    item["error"] = str(e)
                    raise
                # Fehler bei genau dieser Playlist isolieren, Rest der Warteschlange läuft weiter.
                message = _friendly_message(e)
                item["status"] = "error"
                item["error"] = message
                job["failed_any"] = True
                _log(job, f"  ✗ „{item['name']}“ fehlgeschlagen: {message}")

        if CANCEL.get(job_id, {}).get("all"):
            job["state"] = "cancelled"
            _log(job, "⏹ Gesamter Sync abgebrochen.")
        elif job.get("failed_any"):
            failed_names = [it["name"] for it in job["queue"] if it["status"] == "error"]
            job["state"] = "error"
            job["error"] = ("Fehlgeschlagen: " + ", ".join(failed_names) +
                            ". Alle anderen ausgewählten Listen wurden verarbeitet. "
                            "Mit „Fehlgeschlagene erneut versuchen“ nur diese wiederholen.")
            _log(job, f"✗ {len(failed_names)} von {len(job['queue'])} Playlisten fehlgeschlagen, "
                      f"Rest wurde erfolgreich verarbeitet.")
        else:
            job["state"] = "done"
            _log(job, "✓ Alle ausgewählten Listen verarbeitet.")
    except Exception as e:  # noqa: BLE001
        whole_job = isinstance(e, youtube.QuotaExceeded) or _is_auth_error(e)
        for it in job["queue"]:
            if it["status"] == "running":
                it["status"] = "stopped" if whole_job else "error"
            elif whole_job and it["status"] == "queued":
                # Restliche Listen wuerden genauso scheitern -> gar nicht erst starten.
                it["status"] = "stopped"
        if isinstance(e, youtube.QuotaExceeded):
            job["state"] = "quota"
            job["error"] = str(e)
            _log(job, f"⚠ {e} Cache bleibt erhalten – morgen erneut „Synchronisieren“ drücken, "
                      f"erledigte Lieder werden übersprungen.")
        elif whole_job:
            job["state"] = "error"
            job["error"] = f"Sync abgebrochen: {e}"
            _log(job, f"✗ {job['error']}")
        else:
            job["state"] = "error"
            job["error"] = _friendly_message(e)
            _log(job, f"✗ Fehler: {job['error']}")
    finally:
        job["quota_used_today"] = db.quota_used_today()


async def _sync_one(job, job_id, item, remove_extras, min_confidence, use_ai=False) -> None:
    spid = item["spotify_id"]
    item["status"] = "running"
    name = await spotify.get_playlist_name(spid)
    item["name"] = name
    _log(job, f"▶ Playlist „{name}“ …")

    tracks = await spotify.get_playlist_tracks(spid)
    db.save_playlist_snapshot(spid, name, tracks)
    item["total"] = len(tracks)
    item["phase"] = "matching"
    _log(job, f"  {len(tracks)} Tracks aus Spotify geladen.")

    marker = config.SYNC_MARKER.format(spotify_id=spid)
    yt_pl = db.get_mapped_playlist(spid) or await youtube.find_playlist_by_marker(marker)
    if not yt_pl:
        desc = f"Automatisch synchronisiert aus Spotify. {marker}"
        yt_pl = await youtube.create_playlist(name, desc)
        _log(job, f"  YouTube-Playlist neu angelegt: {yt_pl}")
    else:
        _log(job, f"  Vorhandene YouTube-Playlist gefunden: {yt_pl}")
    db.save_playlist_map(spid, yt_pl)

    desired_video_ids: list[str] = []
    track_for_vid: dict[str, dict] = {}
    for tr in tracks:
        if _cancelled(job_id, spid):
            item["status"] = "cancelled"
            _log(job, f"  ⏹ „{name}“ während des Matchings abgebrochen.")
            job["quota_used_today"] = db.quota_used_today()
            return
        vid, conf, source, certain = await _resolve_video(tr, min_confidence, use_ai)
        if source == "cache":
            item["cached"] += 1
        elif source == "search":
            item["searched"] += 1
        item["processed"] += 1
        if certain and vid:
            desired_video_ids.append(vid)
            track_for_vid.setdefault(vid, tr)
        else:
            item["review"] += 1
            job["needs_review"].append({
                "playlist": name, "track": f'{tr["artist"]} – {tr["name"]}',
                "spotify_track_id": tr["id"], "confidence": conf,
            })

    item["phase"] = "writing"
    current = await youtube.playlist_items(yt_pl)
    current_vids = {c["video_id"] for c in current}
    desired_set = set(desired_video_ids)

    for vid in desired_video_ids:
        if _cancelled(job_id, spid):
            item["status"] = "cancelled"
            _log(job, f"  ⏹ „{name}“ beim Hinzufügen abgebrochen (Teilstand bleibt).")
            job["quota_used_today"] = db.quota_used_today()
            return
        if vid not in current_vids:
            try:
                await youtube.add_to_playlist(yt_pl, vid)
            except youtube.VideoUnavailable:
                # Video gibt es nicht mehr -> Cache verwerfen (naechster Sync sucht neu),
                # Lied ueberspringen und als "zu pruefen" markieren.
                tr = track_for_vid.get(vid)
                desired_set.discard(vid)
                item["skipped"] += 1
                if tr:
                    db.forget_match(tr["id"])
                    _log(job, f"  ⚠ Video für „{tr['artist']} – {tr['name']}“ nicht mehr verfügbar, "
                              f"übersprungen (wird beim nächsten Sync neu gesucht).")
                continue
            current_vids.add(vid)
            item["added"] += 1
            job["quota_used_today"] = db.quota_used_today()

    if remove_extras:
        for it in current:
            if _cancelled(job_id, spid):
                break
            if it["video_id"] not in desired_set:
                await youtube.remove_item(it["item_id"])
                item["removed"] += 1
                job["quota_used_today"] = db.quota_used_today()

    item["phase"] = ""
    if item["status"] != "cancelled":
        item["status"] = "done"
    _log(job, f"  ✓ „{name}“: +{item['added']} / -{item['removed']}, "
              f"{item['cached']} Cache, {item['searched']} gesucht, "
              f"{item['review']} zur Prüfung.")
    job["quota_used_today"] = db.quota_used_today()


async def _search_with_fallback(track: dict) -> list[dict]:
    """Sucht bei YouTube; liefert die Grundsuche 0 Treffer (z.B. weil Spotifys
    eigene Metadaten einen Tippfehler enthalten oder ein zweisprachiger, durch
    ":"/"|" getrennter Titel die Suche zu spezifisch macht), wird zusaetzlich
    mit jedem einzelnen Titel-Segment erneut gesucht, bevor aufgegeben wird.
    Kostet zusaetzliche Quota, aber nur in diesem seltenen Fall."""
    query = matching.build_query(track["name"], track["artist"])
    candidates = await youtube.search_videos(query)
    if candidates:
        return candidates
    for part in re.split(r"[:|]", track["name"]):
        part = part.strip()
        if part and part != track["name"]:
            fallback_query = matching.build_query(part, track["artist"])
            candidates = await youtube.search_videos(fallback_query)
            if candidates:
                return candidates
    return []


async def _search_and_save(track: dict, min_confidence: float, use_ai: bool = False):
    """Sucht IMMER frisch bei YouTube (ignoriert Cache), bewertet die Kandidaten
    und speichert das Ergebnis samt aktueller Matching-Algorithmus-Version.
    Liefert (video_id|None, confidence, certain).

    Ist die Heuristik unsicher UND use_ai aktiv, wird zusaetzlich ein lokales KI-
    Modell (siehe llm.py) mit genau denselben, bereits abgerufenen Kandidaten als
    Tie-Breaker gefragt - keine zusaetzliche YouTube-Anfrage/Quota noetig. Die KI
    ist rein additiv: liefert sie kein Ergebnis (nicht installiert, Modell fehlt,
    unsicher), bleibt es beim heuristischen 'uncertain' wie ohne KI."""
    title = f'{track["artist"]} – {track["name"]}'
    candidates = await _search_with_fallback(track)
    if not candidates:
        db.save_match(track["id"], "", title, 0.0, status="uncertain", algo_version=matching.ALGO_VERSION)
        return None, 0.0, False

    durations = await youtube.videos_details([c["video_id"] for c in candidates])
    ranked = matching.rank_candidates(track, candidates, durations)
    best = ranked[0] if ranked else None
    if best and best["confidence"] >= min_confidence:
        db.save_match(track["id"], best["video_id"], title, best["confidence"],
                      status="ok", algo_version=matching.ALGO_VERSION)
        return best["video_id"], best["confidence"], True

    ai_checked = False
    if use_ai:
        # Nur die heuristisch besten Kandidaten vorlegen (nicht alle bis zu 12) -
        # sonst reicht das Denk-Budget der KI nicht, um ueberhaupt zu einer
        # Antwort zu kommen (bei vollen 12 Kandidaten bricht sie oft mitten in
        # der Bewertung ab, ohne je eine Schlusszeile zu schreiben). Der richtige
        # Kandidat liegt so gut wie immer unter den obersten Treffern.
        shortlist = ranked[:AI_CANDIDATE_LIMIT]
        idx = await llm.rerank(track, shortlist, durations)
        ai_checked = True  # KI hatte fuer DIESE Kandidatenliste ihre Chance, egal ob Treffer oder nicht
        if idx is not None:
            chosen = shortlist[idx]
            conf = max(best["confidence"] if best else 0.0, llm.LLM_CONFIRMED_CONFIDENCE)
            db.save_match(track["id"], chosen["video_id"], title, conf,
                          status="ok", algo_version=matching.ALGO_VERSION, ai_checked=True)
            return chosen["video_id"], conf, True

    # bester Kandidat zu unsicher (auch nach KI-Pruefung, falls aktiv) -> als
    # 'uncertain' merken (mit bestem heuristischen Kandidaten zur Info). ai_checked
    # nur dann True, wenn die KI diese Kandidaten tatsaechlich gesehen hat - sonst
    # bekommt sie beim naechsten Mal (falls dann aktiviert) noch eine echte Chance.
    db.save_match(track["id"], best["video_id"] if best else "", title,
                  best["confidence"] if best else 0.0, status="uncertain",
                  algo_version=matching.ALGO_VERSION, ai_checked=ai_checked)
    return None, (best["confidence"] if best else 0.0), False


async def _resolve_video(track: dict, min_confidence: float, use_ai: bool = False):
    """Liefert (video_id|None, confidence, source, certain).
    source: 'cache'|'search'  certain: True wenn sicherer Treffer.

    Ein zwischengespeicherter Treffer (egal ob zuletzt 'ok' oder 'uncertain')
    wird bei JEDEM Lauf ohne neue YouTube-Suche gegen die aktuell eingestellte
    Mindest-Trefferqualitaet neu bewertet - kostenlos, da die Trefferqualitaet
    schon bekannt ist:
     - Regler hochgezogen -> vormals akzeptierte Treffer koennen rueckwirkend
       als unsicher gelten und werden (bei aktivem "Extra-Videos entfernen")
       aus der YouTube-Playlist entfernt.
     - Regler runtergezogen -> vormals als unsicher zurueckgestellte Treffer
       koennen die neue, niedrigere Schwelle jetzt erfuellen und werden ohne
       neue Suche sofort akzeptiert.
    Weicht die neu bewertete Einstufung vom gespeicherten Status ab, wird das
    in der DB nachgezogen (u.a. damit die "Fehlende Lieder"-Seite konsistent
    bleibt und nicht laenger einen Song zeigt, der gerade doch akzeptiert wurde).

    Nur wenn auch nach dieser Neubewertung kein Kandidat die Schwelle erreicht,
    wird tatsaechlich neu bei YouTube gesucht - und zwar automatisch, sobald
    sich die Matching-Logik seitdem geaendert hat (algo_version veraltet) ODER
    die KI aktiv ist, diesen Treffer aber noch nie gesehen hat (z.B. weil man
    gerade erst den Regler hochgezogen hat und der Song dadurch neu unsicher
    wurde) - ohne dass man manuell "Unsichere neu suchen lassen" klicken muss.
    Die kostenlose Neubewertung oben kann der KI keine Kandidatenliste liefern
    (die wird nicht dauerhaft gespeichert), deshalb braucht sie dafuer eine
    echte neue Suche."""
    cached = db.get_cached_match(track["id"])
    if cached:
        stored_conf = cached["confidence"] or 0.0
        certain = bool(cached["youtube_video_id"]) and stored_conf >= min_confidence
        new_status = "ok" if certain else "uncertain"
        if new_status != cached["status"]:
            db.save_match(track["id"], cached["youtube_video_id"] or "", cached["title"] or "",
                          stored_conf, status=new_status, algo_version=cached["algo_version"] or 0,
                          ai_checked=bool(cached["ai_checked"]))
        if certain:
            return cached["youtube_video_id"], stored_conf, "cache", True
        algo_current = (cached["algo_version"] or 0) >= matching.ALGO_VERSION
        ai_satisfied = (not use_ai) or bool(cached["ai_checked"])
        if algo_current and ai_satisfied:
            # weiterhin unsicher, Logik aktuell, KI hat diese Kandidaten schon gesehen
            # (oder ist aus) -> keine neue Suche, keine Quota
            return None, stored_conf, "cache", False

    vid, conf, certain = await _search_and_save(track, min_confidence, use_ai)
    return vid, conf, "search", certain


async def recheck_track(spotify_track_id: str, min_confidence: float, use_ai: bool = False) -> dict:
    """Sucht einen einzelnen Track gezielt neu (z.B. von der 'Fehlende Lieder'-Seite
    ausgeloest, nachdem sich die Matching-Logik verbessert hat) - ignoriert den
    Cache bewusst, damit sich Algorithmus-Verbesserungen sofort auswirken."""
    track = await spotify.get_track(spotify_track_id)
    vid, conf, certain = await _search_and_save(track, min_confidence, use_ai)
    return {
        "track": track["name"], "artist": track["artist"],
        "confidence": round(conf, 3), "video_id": vid, "certain": certain,
    }
