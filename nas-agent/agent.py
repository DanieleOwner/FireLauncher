#!/usr/bin/env python3
"""
FireLauncher - servizio trailer per Synology (Python 3.8, solo libreria standard).

Cosa fa:
  * ogni notte chiede a TMDB i film piu' popolari usciti negli ultimi N mesi
    (divisi in finestre di 3 mesi, cosi' anche i film meno recenti sono coperti);
  * per ognuno scarica con yt-dlp il trailer (video 1080p H.264 e audio separati,
    senza ffmpeg: li unisce la Fire Stick in riproduzione), la locandina orizzontale
    e una miniatura;
  * cancella i trailer che non servono piu';
  * serve tutto in rete locale su http://<nas>:8787 (con supporto Range, per la cache del player).

Struttura della cartella (BASE = cartella che contiene agent/):
  agent/agent.py      questo file
  config/tmdb.key     chiave TMDB (v3 o token v4), solo la chiave
  config/agent.json   impostazioni opzionali (vedi DEFAULTS)
  tools/yt-dlp        eseguibile yt-dlp per aarch64
  www/manifest.json   elenco letto dal launcher
  www/media/<id>/     video.mp4, audio.m4a, backdrop.jpg, thumb.jpg
  logs/agent.log

Uso:
  python3 agent.py run       server + aggiornamento automatico ogni notte
  python3 agent.py refresh   solo un aggiornamento, poi esce
"""

import datetime as dt
import http.server
import json
import logging
import logging.handlers
import os
import re
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_DIR = os.path.join(BASE, "config")
WWW = os.path.join(BASE, "www")
MEDIA = os.path.join(WWW, "media")
TOOLS = os.path.join(BASE, "tools")
LOGS = os.path.join(BASE, "logs")
YTDLP = os.path.join(TOOLS, "yt-dlp")

DEFAULTS = {
    "port": 8787,
    "months_back": 24,          # quanto indietro guardare (il launcher filtra poi il suo intervallo)
    "bucket_months": 3,         # ampiezza di ogni finestra
    "per_bucket": 125,          # film per finestra: 8 finestre x 125 = 1000 trailer in rotazione
    "download_pause_s": 4,      # pausa tra un download e l'altro
    "language": "it-IT",
    "region": "IT",
    "release_types": "2|3",     # TMDB: 2 = cinema (limitato), 3 = cinema; aggiungi |4 per le uscite digitali
    "max_height": 1080,
    "refresh_hour": 4,          # ora dell'aggiornamento notturno
    "ytdlp_update_days": 3,     # ogni quanti giorni aggiornare yt-dlp
    "italian_recheck_days": 7,  # ogni quanti giorni cercare il trailer italiano per chi ha quello inglese
    "block_after": 3,           # rifiuti anti-bot di YouTube di fila dopo i quali smetto di scaricare per quel giro
    "max_new_per_night": 60,    # tetto ai download di un giro: troppi insieme fanno scattare il blocco di YouTube
}

TMDB = "https://api.themoviedb.org/3"
IMG = "https://image.tmdb.org/t/p"

log = logging.getLogger("agent")
refresh_lock = threading.Lock()


# --------------------------------------------------------------------------- config

def load_config():
    cfg = dict(DEFAULTS)
    path = os.path.join(CONFIG_DIR, "agent.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            cfg.update(json.load(f))
    return cfg


def load_key():
    with open(os.path.join(CONFIG_DIR, "tmdb.key"), encoding="utf-8") as f:
        return f.read().strip()


def setup_logging():
    os.makedirs(LOGS, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        os.path.join(LOGS, "agent.log"), maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    handler.setFormatter(fmt)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    log.addHandler(handler)
    log.addHandler(console)
    log.setLevel(logging.INFO)


# --------------------------------------------------------------------------- TMDB

class Tmdb:
    def __init__(self, key, cfg):
        self.key = key
        self.cfg = cfg
        # Le chiavi v3 sono 32 caratteri esadecimali; i token v4 sono JWT lunghi.
        self.bearer = len(key) > 40

    def get(self, path, **params):
        if not self.bearer:
            params["api_key"] = self.key
        url = TMDB + path + "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        if self.bearer:
            req.add_header("Authorization", "Bearer " + self.key)
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=20) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    time.sleep(2 + attempt * 3)
                    continue
                # Non loggo l'URL: conterrebbe la chiave.
                raise RuntimeError("TMDB %s su %s" % (e.code, path)) from None
            except urllib.error.URLError:
                time.sleep(2 + attempt * 3)
        raise RuntimeError("TMDB non raggiungibile (%s)" % path)

    def candidates(self):
        """
        Film usciti nel mondo nel periodo (data della prima uscita), finestra per finestra,
        ordinati per popolarita'. La precedenza ai trailer in italiano la decide _refresh().
        """
        today = dt.date.today()
        months_back = self.cfg["months_back"]
        step = self.cfg["bucket_months"]
        seen, out = set(), []
        for start in range(0, months_back, step):
            hi = add_months(today, -start)
            lo = add_months(today, -(start + step)) + dt.timedelta(days=1)
            got = 0
            # Un 30% di riserva: non tutti i film hanno un trailer.
            want = int(self.cfg["per_bucket"] * 1.3) + 4
            for page in range(1, want // 20 + 2):
                data = self.get(
                    "/discover/movie",
                    language=self.cfg["language"],
                    region=self.cfg["region"],
                    sort_by="popularity.desc",
                    include_adult="false",
                    include_video="false",
                    **{"primary_release_date.gte": lo.isoformat(),
                       "primary_release_date.lte": hi.isoformat(),
                       "with_release_type": self.cfg["release_types"],
                       "page": page},
                )
                for m in data.get("results", []):
                    if m["id"] in seen or not m.get("backdrop_path"):
                        continue
                    seen.add(m["id"])
                    m["_bucket"] = start // step
                    out.append(m)
                    got += 1
                    if got >= want:
                        break
                if got >= want or page >= data.get("total_pages", 0):
                    break
        return out

    def details(self, movie_id):
        return self.get(
            "/movie/%d" % movie_id,
            language=self.cfg["language"],
            append_to_response="videos,translations",
            include_video_language="it,en,null",
        )

    def genre_names(self, language):
        data = self.get("/genre/movie/list", language=language)
        return {g["id"]: g["name"] for g in data.get("genres", [])}


def texts(d, genres_en):
    """
    Titolo, trama e generi in italiano e in inglese. Le traduzioni su TMDB le scrivono gli utenti:
    se manca quella italiana, TMDB darebbe il titolo originale (anche in arabo o coreano) e una trama
    vuota, quindi ripiego sull'inglese.
    """
    def pick(lang, country):
        found = {}
        for t in d.get("translations", {}).get("translations", []):
            if t.get("iso_639_1") == lang:
                data = t.get("data") or {}
                if t.get("iso_3166_1") == country or not found:
                    found = data
        return found

    it_t, en_t = pick("it", "IT"), pick("en", "US")
    orig = (d.get("original_title") or "").strip()
    orig_lang = d.get("original_language")
    it_title = (it_t.get("title") or "").strip()
    en_title = (en_t.get("title") or "").strip()
    it_over = (it_t.get("overview") or d.get("overview") or "").strip()
    en_over = (en_t.get("overview") or "").strip()
    readable_orig = orig if orig_lang in ("it", "en") else ""
    return {
        "title": it_title or readable_orig or en_title or orig,
        "title_en": en_title or (orig if orig_lang == "en" else "") or it_title or orig,
        "overview": it_over or en_over,
        "overview_en": en_over or it_over,
        "genres": [g["name"] for g in d.get("genres", [])],
        "genres_en": [genres_en.get(g["id"], g["name"]) for g in d.get("genres", [])],
    }


def add_months(d, months):
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    last = [31, 29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28,
            31, 30, 31, 30, 31, 31, 30, 31, 30, 31][month - 1]
    return dt.date(year, month, min(d.day, last))


def pick_trailer(videos):
    ranked = rank_trailers(videos)
    return ranked[0] if ranked else None


def rank_trailers(videos):
    """Trailer ufficiale in italiano, poi in inglese, poi qualsiasi trailer YouTube: dal migliore al peggiore."""
    vids = [v for v in videos if v.get("site") == "YouTube" and v.get("type") in ("Trailer", "Teaser")]

    def score(v):
        lang = v.get("iso_639_1")
        return (
            0 if lang == "it" else 1 if lang == "en" else 2,
            0 if v.get("type") == "Trailer" else 1,
            0 if v.get("official") else 1,
            -(v.get("size") or 0),
        )
    vids.sort(key=score)
    return vids


# --------------------------------------------------------------------------- download

def run(cmd, timeout):
    # yt-dlp e' un eseguibile PyInstaller: si scompatta in TMPDIR, e su Synology /tmp e' noexec.
    tmp = os.path.join(TOOLS, "tmp")
    os.makedirs(tmp, exist_ok=True)
    env = dict(os.environ, TMPDIR=tmp)
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          timeout=timeout, universal_newlines=True, env=env)


def ytdlp_update(cfg):
    stamp = os.path.join(TOOLS, ".last-update")
    days = cfg["ytdlp_update_days"]
    if os.path.exists(stamp) and time.time() - os.path.getmtime(stamp) < days * 86400:
        return
    r = run([YTDLP, "-U"], 300)
    log.info("yt-dlp -U: %s", r.stdout.strip().splitlines()[-1:] if r.stdout else "")
    with open(stamp, "w") as f:
        f.write(str(time.time()))


def ytdlp_auth():
    """
    Cookie di un account YouTube, se ci sono: config/youtube-cookies.txt (formato Netscape).
    Servono quando YouTube respinge l'indirizzo di casa con "Sign in to confirm you're not a bot".
    Meglio un account creato apposta: uno usato per scaricare in automatico puo' essere limitato.
    yt-dlp riscrive il file per tenerlo aggiornato, quindi deve restare scrivibile.
    """
    cookies = os.path.join(CONFIG_DIR, "youtube-cookies.txt")
    args = ["--cookies", cookies] if os.path.exists(cookies) else []
    # Con un account collegato YouTube chiede di risolvere una prova in JavaScript: a yt-dlp serve
    # un interprete. tools/qjs e' QuickJS-NG (github.com/quickjs-ng/quickjs, qjs-linux-<cpu>):
    # piccolo e leggero, adatto a un NAS con poca memoria. Ogni prova richiede circa un minuto.
    qjs = os.path.join(TOOLS, "qjs")
    if os.path.exists(qjs):
        args += ["--js-runtimes", "quickjs:" + qjs]
    return args


def download_trailer(youtube_key, folder, cfg):
    url = "https://www.youtube.com/watch?v=" + youtube_key
    h = cfg["max_height"]
    jobs = [
        ("video.mp4", "bv*[vcodec^=avc1][height<=%d][ext=mp4]/bv*[height<=%d][ext=mp4]" % (h, h)),
        ("audio.m4a", "ba[ext=m4a]/ba"),
    ]
    for name, fmt in jobs:
        target = os.path.join(folder, name)
        if os.path.exists(target):
            continue
        tmp = target + ".part-dl"
        if os.path.exists(tmp):
            os.remove(tmp)  # resto di un download interrotto: yt-dlp lo prenderebbe per completo
        r = run([YTDLP, "-q", "--no-warnings", "--no-playlist", "--no-part"] + ytdlp_auth() +
                ["-f", fmt, "-o", tmp, url], 900)
        if r.returncode != 0 or not os.path.exists(tmp):
            for leftover in (tmp,):
                if os.path.exists(leftover):
                    os.remove(leftover)
            raise RuntimeError("yt-dlp: " + (r.stdout or "").strip()[-300:])
        os.replace(tmp, target)


KEEP = ".keep"  # suffisso del trailer messo da parte mentre provo a sostituirlo


def set_aside(folder):
    """Sposta video e audio attuali su <nome>.keep e restituisce i percorsi originali."""
    kept = []
    for name in ("video.mp4", "audio.m4a"):
        p = os.path.join(folder, name)
        if os.path.exists(p):
            os.replace(p, p + KEEP)
            kept.append(p)
    return kept


def left_aside(folder):
    """File messi da parte e mai ripristinati (il servizio si e' fermato durante una sostituzione)."""
    return [os.path.join(folder, n) for n in ("video.mp4", "audio.m4a")
            if os.path.exists(os.path.join(folder, n + KEEP))]


def put_back(kept):
    """Rimette al loro posto i file messi da parte, sopra eventuali download a meta'."""
    for p in kept:
        if os.path.exists(p + KEEP):
            os.replace(p + KEEP, p)


def is_bot_block(error):
    """True se yt-dlp e' stato respinto dal controllo anti-bot di YouTube ("Sign in to confirm you're not a bot")."""
    text = str(error)
    return "not a bot" in text or "cookies for the authentication" in text or "--cookies" in text


def fetch_file(url, target):
    if os.path.exists(target):
        return
    tmp = target + ".tmp"
    with urllib.request.urlopen(url, timeout=30) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f)
    os.replace(tmp, target)


# --------------------------------------------------------------------------- refresh

def refresh():
    if not refresh_lock.acquire(blocking=False):
        log.info("Aggiornamento gia' in corso")
        return
    try:
        _refresh()
    except Exception:
        log.exception("Aggiornamento fallito")
    finally:
        refresh_lock.release()


def _refresh():
    cfg = load_config()
    tmdb = Tmdb(load_key(), cfg)
    os.makedirs(MEDIA, exist_ok=True)
    try:
        ytdlp_update(cfg)
    except Exception as e:
        log.warning("Aggiornamento yt-dlp non riuscito: %s", e)

    started = time.time()
    try:
        genres_en = tmdb.genre_names("en-US")
    except Exception as e:
        log.warning("Generi in inglese non disponibili: %s", e)
        genres_en = {}
    candidates = tmdb.candidates()
    log.info("Candidati da TMDB: %d", len(candidates))

    # Alterno le finestre di date (una per ognuna, a giro): cosi' ogni periodo si riempie subito
    # invece di aspettare che finiscano i film piu' recenti.
    by_bucket = {}
    for m in candidates:
        by_bucket.setdefault(m["_bucket"], []).append(m)
    queues = [by_bucket[b] for b in sorted(by_bucket)]
    candidates = []
    while any(queues):
        for q in queues:
            if q:
                candidates.append(q.pop(0))

    write_manifest()  # subito, con quello che c'e' gia' su disco
    prefs = load_prefs()
    nope = set(prefs["nope"])
    keep, done, failed, added = set(), set(), 0, 0
    blocked, postponed = 0, 0   # rifiuti anti-bot di fila; download rimandati al prossimo giro
    per_bucket_count = {}
    details_cache = {}

    def details(mid):
        if mid not in details_cache:
            details_cache[mid] = tmdb.details(mid)
        return details_cache[mid]

    def accept(mid, bucket):
        done.add(mid)
        keep.add(str(mid))
        per_bucket_count[bucket] = per_bucket_count.get(bucket, 0) + 1

    # Due giri: prima i film che hanno un trailer in italiano, poi, se in una finestra
    # resta posto, quelli che ce l'hanno solo in altre lingue.
    for italian_pass in (True, False):
        for m in candidates:
            mid, bucket = m["id"], m["_bucket"]
            if mid in done or mid in nope or per_bucket_count.get(bucket, 0) >= cfg["per_bucket"]:
                continue
            folder = os.path.join(MEDIA, str(mid))
            put_back(left_aside(folder))  # resti di una sostituzione interrotta a meta'
            meta = read_meta(folder) if is_complete(folder) else None
            if meta is not None and italian_pass:
                update_stats(folder, meta, m)
            try:
                if meta is not None and not meta_outdated(folder) and not italian_upgrade_due(folder, cfg):
                    # Gia' scaricato e niente da ricontrollare.
                    if italian_pass and meta.get("lang") != "it":
                        continue  # lo conto al secondo giro
                    accept(mid, bucket)
                    continue
                d = details(mid)
                if 0 < (d.get("runtime") or 0) < 60:
                    done.add(mid)
                    continue  # corti, special TV e simili
                options = rank_trailers(d.get("videos", {}).get("results", []))[:3]
                if not options:
                    done.add(mid)
                    continue
                has_italian = options[0].get("iso_639_1") == "it"
                if italian_pass and not has_italian:
                    continue
                if meta is not None:
                    fix_release_date(folder, d)
                    update_texts(folder, d, genres_en)
                    touch(os.path.join(folder, "checked.txt"))
                    current = open(os.path.join(folder, "source.txt")).read().strip()
                    if not has_italian or options[0]["key"] == current or meta.get("lang") == "it":
                        accept(mid, bucket)
                        continue
                    if blocked >= cfg["block_after"] or added >= cfg["max_new_per_night"]:
                        accept(mid, bucket)  # tengo il trailer che ho: quello italiano al prossimo giro
                        postponed += 1
                        continue
                    log.info("Trailer italiano disponibile per %s: lo scarico", d.get("title"))
                elif blocked >= cfg["block_after"] or added >= cfg["max_new_per_night"]:
                    # YouTube sta rifiutando, o per stanotte ho gia' scaricato abbastanza: insistere
                    # allunga solo il blocco. Riprovo al prossimo giro.
                    done.add(mid)
                    postponed += 1
                    continue
                os.makedirs(folder, exist_ok=True)
                marker = os.path.join(folder, "source.txt")
                # Se sto sostituendo un trailer che funziona (inglese -> italiano), lo metto da parte:
                # se il download nuovo fallisce lo rimetto al suo posto invece di perdere il film.
                kept = set_aside(folder) if meta is not None else []
                trailer, last_error = None, None
                # Alcuni video non sono disponibili (bloccati, privati): provo il prossimo trailer in classifica.
                for opt in options:
                    if os.path.exists(marker) and open(marker).read().strip() != opt["key"]:
                        for f in ("video.mp4", "audio.m4a"):
                            p = os.path.join(folder, f)
                            if os.path.exists(p):
                                os.remove(p)
                    try:
                        download_trailer(opt["key"], folder, cfg)
                        trailer = opt
                        break
                    except Exception as e:
                        last_error = e
                        with open(marker, "w") as f:
                            f.write(opt["key"])
                if trailer is None:
                    if kept:
                        put_back(kept)
                        with open(marker, "w") as f:
                            f.write(current)
                        accept(mid, bucket)  # resta in elenco con il trailer di prima
                    else:
                        shutil.rmtree(folder, ignore_errors=True)
                    raise last_error or RuntimeError("nessun trailer scaricabile")
                for p in kept:
                    if os.path.exists(p + KEEP):
                        os.remove(p + KEEP)
                with open(marker, "w") as f:
                    f.write(trailer["key"])
                fetch_file(IMG + "/w1280" + d["backdrop_path"], os.path.join(folder, "backdrop.jpg"))
                fetch_file(IMG + "/w300" + d["backdrop_path"], os.path.join(folder, "thumb.jpg"))
            except Exception as e:
                done.add(mid)
                failed += 1
                log.warning("Film %s (%s) saltato: %s", mid, m.get("title"), e)
                if is_bot_block(e):
                    blocked += 1
                    if blocked == cfg["block_after"]:
                        log.warning("YouTube chiede l'accesso (blocco anti-bot): per questo giro non scarico altro")
                else:
                    blocked = 0
                continue

            blocked = 0
            base = "media/%d/" % mid
            accept(mid, bucket)
            write_json(os.path.join(folder, "meta.json"), {
                "id": mid,
                **texts(d, genres_en),
                "original_title": d.get("original_title"),
                "release_date": d.get("release_date") or m.get("release_date"),
                "rating": round(d.get("vote_average") or 0, 1),
                "votes": d.get("vote_count") or 0,
                "runtime": d.get("runtime") or 0,
                "popularity": d.get("popularity") or m.get("popularity") or 0,
                "lang": trailer.get("iso_639_1") or "",
                "video": base + "video.mp4",
                "audio": base + "audio.m4a",
                "thumb": base + "thumb.jpg",
                "backdrop": base + "backdrop.jpg",
            })
            added += 1
            # Ricostruisco il manifest ogni 5 trailer: il launcher li vede appena pronti.
            if added % 5 == 1:
                write_manifest()
            time.sleep(cfg["download_pause_s"])  # con calma, per non farsi limitare da YouTube

    removed = cleanup(keep)
    write_manifest()
    log.info("Fatto in %ds: %d trailer (%d nuovi), %d saltati, %d rimandati, %d cartelle rimosse",
             time.time() - started, len(keep), added, failed, postponed, removed)


def bucket_of(release_date, cfg):
    try:
        d = dt.date.fromisoformat(release_date)
    except ValueError:
        return -1
    today = dt.date.today()
    months = (today.year - d.year) * 12 + today.month - d.month
    return months // cfg["bucket_months"]


REQUIRED = ("video.mp4", "audio.m4a", "backdrop.jpg", "thumb.jpg", "meta.json")
manifest_lock = threading.Lock()


def is_complete(folder):
    return all(os.path.exists(os.path.join(folder, f)) for f in REQUIRED)


def touch(path):
    with open(path, "w") as f:
        f.write(str(int(time.time())))


def read_meta(folder):
    try:
        with open(os.path.join(folder, "meta.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def meta_outdated(folder):
    """
    meta.json da aggiornare: senza i testi in inglese (versioni precedenti) oppure con la data
    di uscita italiana messa per errore al posto di quella mondiale.
    """
    meta = read_meta(folder)
    return meta is not None and ("release_region" in meta or "title_en" not in meta)


def update_texts(folder, details, genres_en):
    meta = read_meta(folder)
    if meta is None:
        return
    meta.update(texts(details, genres_en))
    write_json(os.path.join(folder, "meta.json"), meta)


def update_stats(folder, meta, movie):
    """
    Popolarita', voto e numero di voti di TMDB cambiano ogni giorno: li riallineo a quelli appena
    letti, cosi' il manifest segue i film del momento e non il giorno in cui ho scaricato il trailer.
    Il numero di voti serve al launcher per non mettere in cima un 9 dato da quattro persone.
    """
    fresh = {}
    if movie.get("popularity"):
        fresh["popularity"] = movie["popularity"]
    if movie.get("vote_count"):
        fresh["votes"] = movie["vote_count"]
        fresh["rating"] = round(movie.get("vote_average") or 0, 1)
    if all(meta.get(k) == v for k, v in fresh.items()):
        return
    meta.update(fresh)
    write_json(os.path.join(folder, "meta.json"), meta)


def fix_release_date(folder, details):
    meta = read_meta(folder)
    if meta is None or "release_region" not in meta:
        return
    meta.pop("release_region", None)
    meta["release_date"] = details.get("release_date") or meta.get("release_date")
    write_json(os.path.join(folder, "meta.json"), meta)


def italian_upgrade_due(folder, cfg):
    """True se il trailer scaricato non e' in italiano e non lo ricontrollo da qualche giorno."""
    try:
        with open(os.path.join(folder, "meta.json"), encoding="utf-8") as f:
            if json.load(f).get("lang") == "it":
                return False
    except (OSError, ValueError):
        return False
    stamp = os.path.join(folder, "checked.txt")
    days = cfg["italian_recheck_days"]
    return not os.path.exists(stamp) or time.time() - os.path.getmtime(stamp) > days * 86400


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def write_manifest():
    """Il manifest e' costruito dai meta.json su disco: preferiti inclusi, scartati esclusi."""
    with manifest_lock:
        prefs = load_prefs()
        liked, nope = set(prefs["like"]), set(prefs["nope"])
        items = []
        for name in os.listdir(MEDIA):
            folder = os.path.join(MEDIA, name)
            if not name.isdigit() or int(name) in nope or not is_complete(folder):
                continue
            try:
                with open(os.path.join(folder, "meta.json"), encoding="utf-8") as f:
                    meta = json.load(f)
            except (OSError, ValueError):
                continue
            meta["liked"] = meta["id"] in liked
            items.append(meta)
        items.sort(key=lambda i: -(i.get("popularity") or 0))
        write_json(os.path.join(WWW, "manifest.json"), {
            "generated": dt.datetime.now().replace(microsecond=0).isoformat(),
            "count": len(items),
            "items": items,
        })


def cleanup(keep):
    """Cancella i trailer non piu' in elenco. I preferiti non si toccano mai."""
    liked = {str(i) for i in load_prefs()["like"]}
    removed = 0
    for name in os.listdir(MEDIA):
        if name not in keep and name not in liked:
            shutil.rmtree(os.path.join(MEDIA, name), ignore_errors=True)
            removed += 1
    return removed


# --------------------------------------------------------------------------- preferiti

PREFS = os.path.join(CONFIG_DIR, "prefs.json")
prefs_lock = threading.Lock()


def load_prefs():
    try:
        with open(PREFS, encoding="utf-8") as f:
            p = json.load(f)
    except (OSError, ValueError):
        p = {}
    return {"like": list(p.get("like", [])), "nope": list(p.get("nope", []))}


def set_pref(movie_id, state):
    """state: like (cuore), nope (X) oppure none (annulla)."""
    with prefs_lock:
        p = load_prefs()
        like = [i for i in p["like"] if i != movie_id]
        nope = [i for i in p["nope"] if i != movie_id]
        if state == "like":
            like.append(movie_id)
        elif state == "nope":
            nope.append(movie_id)
        write_json(PREFS, {"like": like, "nope": nope})
    if state == "nope":
        # Lo scartato sparisce subito anche dal disco.
        liked_now = movie_id in like
        if not liked_now:
            shutil.rmtree(os.path.join(MEDIA, str(movie_id)), ignore_errors=True)
    write_manifest()
    return {"like": like, "nope": nope}


# --------------------------------------------------------------------------- HTTP

class Handler(http.server.SimpleHTTPRequestHandler):
    """File statici da www/ con supporto alle richieste Range (necessarie al player)."""

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=WWW, **kw)

    def log_message(self, fmt, *args):
        pass

    def end_headers(self):
        self.send_header("Accept-Ranges", "bytes")
        if self.path.endswith("manifest.json"):
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def send_json(self, code, data):
        body = json.dumps(data).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path.rstrip("/") == "/api/prefs":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(length).decode("utf-8"))
                state = req.get("state")
                if state not in ("like", "nope", "none"):
                    raise ValueError("state")
                return self.send_json(200, set_pref(int(req["id"]), state))
            except (ValueError, KeyError, TypeError):
                return self.send_json(400, {"error": "richiesta non valida"})
        if self.path.rstrip("/") == "/api/refresh":
            threading.Thread(target=refresh, daemon=True).start()
            return self.send_json(202, {"ok": True})
        self.send_json(404, {"error": "non trovato"})

    def do_GET(self):
        if self.path.rstrip("/") == "/api/prefs":
            return self.send_json(200, load_prefs())
        if self.path.rstrip("/") == "/api/status":
            return self.send_json(200, {"refreshing": refresh_lock.locked()})
        rng = self.headers.get("Range")
        path = self.translate_path(self.path)
        if not rng or not os.path.isfile(path):
            return super().do_GET()
        m = re.match(r"bytes=(\d*)-(\d*)$", rng.strip())
        size = os.path.getsize(path)
        if not m or (m.group(1) == "" and m.group(2) == ""):
            return super().do_GET()
        if m.group(1) == "":
            start, end = max(0, size - int(m.group(2))), size - 1
        else:
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else size - 1
        end = min(end, size - 1)
        if start >= size or start > end:
            self.send_response(416)
            self.send_header("Content-Range", "bytes */%d" % size)
            self.end_headers()
            return
        length = end - start + 1
        self.send_response(206)
        self.send_header("Content-Type", self.guess_type(path))
        self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.send_header("Content-Length", str(length))
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            remaining = length
            try:
                while remaining > 0:
                    chunk = f.read(min(256 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass


Handler.extensions_map.update({".mp4": "video/mp4", ".m4a": "audio/mp4", ".json": "application/json"})


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# --------------------------------------------------------------------------- main

def scheduler(cfg):
    manifest = os.path.join(WWW, "manifest.json")
    if not os.path.exists(manifest) or time.time() - os.path.getmtime(manifest) > 86400:
        refresh()
    while True:
        now = dt.datetime.now()
        nxt = now.replace(hour=cfg["refresh_hour"], minute=0, second=0, microsecond=0)
        if nxt <= now:
            nxt += dt.timedelta(days=1)
        time.sleep((nxt - now).total_seconds())
        refresh()


def main():
    setup_logging()
    os.makedirs(MEDIA, exist_ok=True)
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "refresh":
        refresh()
        return
    cfg = load_config()
    threading.Thread(target=scheduler, args=(cfg,), daemon=True).start()
    log.info("In ascolto su :%d, cartella %s", cfg["port"], WWW)
    Server(("0.0.0.0", cfg["port"]), Handler).serve_forever()


if __name__ == "__main__":
    main()
