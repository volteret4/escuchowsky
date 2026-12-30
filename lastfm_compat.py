#!/usr/bin/env python3
"""
lastfm_compat: sustituto de la API 2.0 de Last.fm (solo lectura, JSON) que tira
de MusicBrainz, ListenBrainz, Cover Art Archive y Wikidata/Wikipedia.

Responde con la misma forma de JSON que ws.audioscrobbler.com/2.0/, para que los
repos que hacen `requests.get(URL, params={"method": ..., "format": "json"})`
solo tengan que cambiar la URL.

Uso:
    # como proxy HTTP (lo normal)
    python3 lastfm_compat.py serve [--host 0.0.0.0] [--port 8770]
    # y en los repos: LASTFM_API_URL=http://pepecono:8770/2.0/

    # desde Python, sin servidor
    from lastfm_compat import call
    call({"method": "artist.getinfo", "artist": "Radiohead"})

    # prueba rápida en terminal
    python3 lastfm_compat.py call method=album.getinfo artist=Radiohead "album=OK Computer"

Modo (variable LASTFM_COMPAT_MODE):
    fallback (por defecto)  Pregunta a Last.fm; si falla (red, 5xx, clave inválida,
                            servicio caído...), responde con el sustituto.
    compat                  Solo el sustituto (Last.fm no se toca).
    lastfm                  Solo Last.fm (proxy transparente).

Otras variables:
    LASTFM_COMPAT_CACHE     Ruta de la caché sqlite (~/.cache/lastfm_compat/cache.sqlite)
    LASTFM_COMPAT_URLS      lastfm (por defecto) | musicbrainz: qué URLs devolver en "url"
    LASTFM_COMPAT_LANG      Idioma por defecto de las biografías (en)
    LASTFM_COMPAT_LB_USERS  Mapa usuario_lastfm=usuario_listenbrainz,... (por defecto, el mismo nombre)
    LISTENBRAINZ_TOKEN      Opcional; algunos endpoints de LB lo agradecen
    LASTFM_COMPAT_UA        User-Agent para MusicBrainz

Solo usa la biblioteca estándar.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
MB_WS = os.environ.get("MB_BASE_URL", "http://127.0.0.1:8800/ws/2")  # mb_proxy (~/gits/pollo/mb_proxy)

LASTFM_REAL = "https://ws.audioscrobbler.com/2.0/"
MB = MB_WS
MB_LOCAL = MB_WS.rsplit("/ws/2", 1)[0] + "/local"  # índice nombre -> MBID de mb_proxy
ESPERA_MB = float(os.environ.get("LASTFM_COMPAT_ESPERA_MB", "6"))  # s por consulta a MB si hay datos propios
LB = "https://api.listenbrainz.org/1"
LB_LABS = "https://labs.api.listenbrainz.org"
CAA = "https://coverartarchive.org"
LB_SIMILAR_ALGO = ("session_based_days_7500_session_300_contribution_5_"
                   "threshold_10_limit_100_filter_True_skip_30")

UA = os.environ.get("LASTFM_COMPAT_UA",
                    "lastfm-compat/0.1 ( uso personal )")
MODE = os.environ.get("LASTFM_COMPAT_MODE", "fallback").lower()
URL_STYLE = os.environ.get("LASTFM_COMPAT_URLS", "lastfm").lower()
DEFAULT_LANG = os.environ.get("LASTFM_COMPAT_LANG", "en")
LB_TOKEN = os.environ.get("LISTENBRAINZ_TOKEN", "")
CACHE_PATH = os.environ.get(
    "LASTFM_COMPAT_CACHE",
    os.path.join(os.environ.get("XDG_CACHE_HOME", os.path.expanduser("~/.cache")),
                 "lastfm_compat", "cache.sqlite"))

DAY = 86400
# TTL de la caché HTTP según el host/servicio
TTL = {
    "musicbrainz": 30 * DAY,
    "coverart": 30 * DAY,
    "wiki": 30 * DAY,
    "lb_popularity": 7 * DAY,
    "lb_similar": 30 * DAY,
    "lb_user": 3600,
    "lb_listens": 120,
    "lastfm": 0,
}
TTL_NOT_FOUND = 7 * DAY

# Errores de Last.fm que justifican usar el sustituto en modo fallback.
# 6 (no encontrado) no está: si Last.fm dice que no existe, se respeta.
LASTFM_ERRORES_CAIDA = {2, 3, 8, 9, 10, 11, 16, 26, 29, 33}  # 33: «Pro Required», desde dic 2026

SIZES = ["small", "medium", "large", "extralarge", "mega"]


class NotFound(Exception):
    pass


class LfmError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# --------------------------------------------------------------------------- #
# Caché y HTTP
# --------------------------------------------------------------------------- #

class Cache:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS http (k TEXT PRIMARY KEY, "
                        "t REAL, status INTEGER, body TEXT)")
        self.db.commit()

    def get(self, key: str, ttl: float):
        if ttl <= 0:
            return None
        with self.lock:
            row = self.db.execute("SELECT t, status, body FROM http WHERE k=?",
                                  (key,)).fetchone()
        if not row:
            return None
        t, status, body = row
        limite = TTL_NOT_FOUND if status == 404 else ttl
        if time.time() - t > limite:
            return None
        return status, body

    def put(self, key: str, status: int, body: str):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO http VALUES (?,?,?,?)",
                            (key, time.time(), status, body))
            self.db.commit()


_cache: Cache | None = None
_mb_lock = threading.Lock()
_mb_last = [0.0]


def cache() -> Cache:
    global _cache
    if _cache is None:
        _cache = Cache(CACHE_PATH)
    return _cache


_prisa = threading.local()


def http(url: str, params: dict | None = None, *, kind: str, post: dict | None = None,
         timeout: float = 20, retries: int = 4):
    """GET/POST con caché. Devuelve el JSON decodificado o lanza NotFound."""
    if params:
        url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    data = json.dumps(post).encode() if post is not None else None
    key = hashlib.sha1((url + "|" + (data.decode() if data else "")).encode()).hexdigest()
    hit = cache().get(key, TTL.get(kind, DAY))
    if hit:
        status, body = hit
        if status == 404:
            raise NotFound(url)
        return json.loads(body) if body.strip() else {}

    headers = {"User-Agent": UA, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if LB_TOKEN and "listenbrainz" in url:
        headers["Authorization"] = f"Token {LB_TOKEN}"

    if kind == "musicbrainz":
        timeout = max(timeout, 600)  # mb_proxy: puede esperar turno en la cola
        retries = max(retries, 3)  # el proxy ya reintenta los 503 de MB con backoff
        if getattr(_prisa, "s", None):   # hay datos propios de respaldo: no se espera a MB más que esto
            timeout, retries = _prisa.s, 1
    espera = 1.0
    for intento in range(retries):
        if kind == "musicbrainz":
            with _mb_lock:  # 1 petición/s a MusicBrainz, global al proceso
                delta = time.time() - _mb_last[0]
                if delta < 1.05:
                    time.sleep(1.05 - delta)
                _mb_last[0] = time.time()
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read().decode("utf-8", "replace")
            cache().put(key, 200, body)
            return json.loads(body) if body.strip() else {}
        except urllib.error.HTTPError as e:
            if e.code in (404, 400) and kind != "lastfm":
                cache().put(key, 404, "")
                raise NotFound(url)
            if e.code in (429, 500, 502, 503, 504) and intento < retries - 1:
                time.sleep(espera)
                espera = min(espera * 2, 16)
                continue
            if kind == "lastfm":
                # Last.fm devuelve JSON de error con códigos 4xx
                try:
                    return json.loads(e.read().decode("utf-8", "replace"))
                except Exception:
                    raise
            raise
        except (urllib.error.URLError, TimeoutError):
            if intento < retries - 1:
                time.sleep(espera)
                espera *= 2
                continue
            raise
    raise RuntimeError("inalcanzable")


# --------------------------------------------------------------------------- #
# Utilidades
# --------------------------------------------------------------------------- #

def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    s = s.lower().replace("&", " and ")
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    s = re.sub(r"\b(the|a|an)\b", " ", s)
    return re.sub(r"[^a-z0-9]+", "", s)


def parecido(a: str, b: str) -> float:
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return 1.0 if (a or "").strip().lower() == (b or "").strip().lower() else 0.0
    if na == nb:
        return 1.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


def q(s: str) -> str:
    """Frase entrecomillada para la sintaxis Lucene de MusicBrainz."""
    return '"' + (s or "").replace("\\", "\\\\").replace('"', '\\"') + '"'


def lfm_quote(s: str) -> str:
    return urllib.parse.quote_plus(s or "", safe="")


def url_artist(name: str, mbid: str = "") -> str:
    if URL_STYLE == "musicbrainz" and mbid:
        return f"https://musicbrainz.org/artist/{mbid}"
    return f"https://www.last.fm/music/{lfm_quote(name)}"


def url_album(artist: str, album: str, rg: str = "") -> str:
    if URL_STYLE == "musicbrainz" and rg:
        return f"https://musicbrainz.org/release-group/{rg}"
    return f"https://www.last.fm/music/{lfm_quote(artist)}/{lfm_quote(album)}"


def url_track(artist: str, track: str, rec: str = "") -> str:
    if URL_STYLE == "musicbrainz" and rec:
        return f"https://musicbrainz.org/recording/{rec}"
    return f"https://www.last.fm/music/{lfm_quote(artist)}/_/{lfm_quote(track)}"


def url_tag(tag: str) -> str:
    return f"https://www.last.fm/tag/{lfm_quote(tag)}"


def url_user(user: str) -> str:
    return f"https://www.last.fm/user/{lfm_quote(user)}"


def images(urls: dict | None = None) -> list:
    """Lista de imágenes al estilo Last.fm. urls: {size: url}."""
    urls = urls or {}
    return [{"#text": urls.get(s, ""), "size": s} for s in SIZES]


def lb_user(user: str) -> str:
    mapa = os.environ.get("LASTFM_COMPAT_LB_USERS", "")
    for par in mapa.split(","):
        if "=" in par:
            a, b = par.split("=", 1)
            if a.strip().lower() == (user or "").lower():
                return b.strip()
    return user


def credit_name(credits: list | None) -> str:
    return "".join((c.get("name") or c.get("artist", {}).get("name", "")) + c.get("joinphrase", "")
                   for c in credits or [])


def credit_mbid(credits: list | None) -> str:
    return ((credits or [{}])[0].get("artist") or {}).get("id", "")


def tags_mb(entity: dict) -> list[tuple[str, int]]:
    """Géneros y etiquetas de MB, ordenados por votos, sin duplicados."""
    vistos, out = set(), []
    for t in sorted((entity.get("genres") or []) + (entity.get("tags") or []),
                    key=lambda t: -int(t.get("count") or 0)):
        name = (t.get("name") or "").strip()
        if name and name.lower() not in vistos and int(t.get("count") or 0) > 0:
            vistos.add(name.lower())
            out.append((name, int(t.get("count") or 0)))
    return out


def tags_lfm(tags: list[tuple[str, int]], with_count: bool = False, limit: int = 0) -> list:
    if limit:
        tags = tags[:limit]
    maximo = max([c for _, c in tags] or [1])
    out = []
    for name, c in tags:
        d = {"name": name, "url": url_tag(name)}
        if with_count:
            d["count"] = max(1, round(100 * c / maximo))  # Last.fm normaliza a 0-100
        out.append(d)
    return out


def nombre(pedido: str, canonico: str, autocorrect) -> str:
    """Como Last.fm: nombre canónico si autocorrect o si solo cambian mayúsculas/signos."""
    if not pedido or flag(autocorrect) or norm(pedido) == norm(canonico):
        return canonico
    return pedido


def flag(v) -> bool:
    return str(v or "").strip().lower() in ("1", "true", "yes")


# --------------------------------------------------------------------------- #
# Resolución de entidades en MusicBrainz
# --------------------------------------------------------------------------- #

def mb_local(entity: str, name: str, artist: str = "") -> str:
    """MBID desde el índice local de mb_proxy (BD de los proyectos), sin gastar
    llamadas a MusicBrainz. "" si no está, es ambiguo o el proxy no tiene /local."""
    if not name or (entity != "artist" and not artist):
        return ""
    params = {"name": name, "local_only": "1"}
    if artist:
        params["artist"] = artist
    url = f"{MB_LOCAL}/{entity}?{urllib.parse.urlencode(params)}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}),
                                    timeout=10) as r:
            d = json.load(r)
    except Exception:
        return ""
    return "" if d.get("ambiguous") else (d.get("mbid") or "")


def propio(que: str, **args) -> dict:
    """Lo que saben las bases propias (mb_proxy, /local/...); {} si no está. No sale a Internet."""
    try:
        with urllib.request.urlopen(urllib.request.Request(
                f"{MB_LOCAL}/{que}?{urllib.parse.urlencode(args)}", headers={"User-Agent": UA}), timeout=5) as r:
            return json.load(r)
    except Exception:
        return {}


def con_respaldo(consulta, respaldo: dict | None):
    """consulta() a MusicBrainz; si falla o tarda más de ESPERA_MB s, respaldo (si lo hay). La petición
    sigue en la cola de mb_proxy y queda en su caché para la próxima vez."""
    if not respaldo:
        return consulta()
    _prisa.s = ESPERA_MB
    try:
        return consulta()
    except Exception:
        return respaldo
    finally:
        _prisa.s = None


def _etiquetas(nombres: list) -> list[dict]:
    nombres = [n.strip() for x in nombres for n in str(x).split(",") if n.strip()]
    return [{"name": n.lower(), "count": len(nombres) - i} for i, n in enumerate(nombres)]


def mb_artist(name: str = "", mbid: str = "") -> dict:
    d = propio("artista", artist=name) if name else {}
    e = d.get("enlaces") or {}
    respaldo = None
    if d.get("mbid") and not d.get("ambiguo") and (not mbid or mbid == d["mbid"]):
        respaldo = {"id": d["mbid"], "name": name, "tags": _etiquetas(e.get("etiquetas") or []), "_enlaces": e}
    return con_respaldo(lambda: _mb_artist(name, mbid), respaldo)


def _mb_artist(name: str = "", mbid: str = "") -> dict:
    """Artista de MB (lookup completo con tags, géneros y url-rels)."""
    mbid = mbid or mb_local("artist", name)
    if not mbid:
        res = http(f"{MB}/artist/", {"query": f"artist:{q(name)}", "fmt": "json", "limit": 10},
                   kind="musicbrainz")
        mejor, puntos = None, 0.0
        for a in res.get("artists", []):
            candidatos = [a.get("name", ""), a.get("sort-name", "")] + \
                         [x.get("name", "") for x in a.get("aliases", []) or []]
            sim = max(parecido(name, c) for c in candidatos)
            p = sim * 100 + int(a.get("score", 0)) / 10
            if sim >= 0.85 and p > puntos:
                mejor, puntos = a, p
        if not mejor:
            raise NotFound(name)
        mbid = mejor["id"]
    return http(f"{MB}/artist/{mbid}", {"inc": "tags+genres+url-rels+aliases", "fmt": "json"},
                kind="musicbrainz")


def mb_release_group(artist: str = "", album: str = "", mbid: str = "") -> tuple[dict, dict]:
    d = propio("disco", artist=artist, title=album) if artist and album else {}
    respaldo = None
    if d.get("release_group") and not d.get("ambiguo") and \
            (not mbid or mbid in d["release_groups"] or mbid in d["releases"]):
        am = propio("artista", artist=artist)
        cred = [{"name": d["artist"], "artist": {"id": am.get("mbid") or "", "name": d["artist"]}}]
        respaldo = ({"id": d["release_group"], "title": d["title"], "first-release-date": d.get("fecha") or "",
                     "artist-credit": cred, "tags": _etiquetas(d.get("generos") or []), "_enlaces": d.get("enlaces") or {}},
                    {"id": next(iter(d["releases"]), ""), "artist-credit": cred,
                     "media": [{"tracks": [{"title": t} for t in d.get("temas") or []]}]})
    return con_respaldo(lambda: _mb_release_group(artist, album, mbid), respaldo)


def _mb_release_group(artist: str = "", album: str = "", mbid: str = "") -> tuple[dict, dict]:
    """Devuelve (release_group, release) de MB. mbid puede ser de release o release-group."""
    rg = rel = None
    if not mbid and (mbid := mb_local("release-group", album, artist)):
        rg = http(f"{MB}/release-group/{mbid}",
                  {"inc": "tags+genres+url-rels+artist-credits+releases", "fmt": "json"},
                  kind="musicbrainz")
    elif mbid:
        try:
            rel = http(f"{MB}/release/{mbid}",
                       {"inc": "recordings+artist-credits+release-groups+labels", "fmt": "json"},
                       kind="musicbrainz")
            rg_id = rel["release-group"]["id"]
        except NotFound:
            rg_id = mbid
        rg = http(f"{MB}/release-group/{rg_id}",
                  {"inc": "tags+genres+url-rels+artist-credits+releases", "fmt": "json"},
                  kind="musicbrainz")
    else:
        res = http(f"{MB}/release-group/",
                   {"query": f"releasegroup:{q(album)} AND artist:{q(artist)}",
                    "fmt": "json", "limit": 15}, kind="musicbrainz")
        mejor, puntos = None, -1.0
        for c in res.get("release-groups", []):
            sa = parecido(album, c.get("title", ""))
            sr = max(parecido(artist, credit_name(c.get("artist-credit"))),
                     max([parecido(artist, x.get("name", "")) for x in c.get("artist-credit", [])] or [0]))
            if sa < 0.8 or sr < 0.8:
                continue
            p = sa * 100 + sr * 50 + int(c.get("score", 0)) / 10
            if c.get("primary-type") == "Album":
                p += 10
            if not c.get("secondary-types"):
                p += 5
            if p > puntos:
                mejor, puntos = c, p
        if not mejor:
            raise NotFound(f"{artist} - {album}")
        rg = http(f"{MB}/release-group/{mejor['id']}",
                  {"inc": "tags+genres+url-rels+artist-credits+releases", "fmt": "json"},
                  kind="musicbrainz")
    if rel is None:
        releases = rg.get("releases") or []
        # oficial y más antigua primero
        releases.sort(key=lambda r: (r.get("status") != "Official", r.get("date") or "9999"))
        if releases:
            rel = http(f"{MB}/release/{releases[0]['id']}",
                       {"inc": "recordings+artist-credits+labels", "fmt": "json"},
                       kind="musicbrainz")
    return rg, rel or {}


def mb_recording(artist: str = "", track: str = "", mbid: str = "") -> dict:
    mbid = mbid or mb_local("recording", track, artist)
    if mbid:
        return http(f"{MB}/recording/{mbid}",
                    {"inc": "artist-credits+releases+release-groups+tags+genres", "fmt": "json"},
                    kind="musicbrainz")
    res = http(f"{MB}/recording/",
               {"query": f"recording:{q(track)} AND artist:{q(artist)}", "fmt": "json", "limit": 25},
               kind="musicbrainz")
    candidatos = []
    for c in res.get("recordings", []):
        st = parecido(track, c.get("title", ""))
        sa = parecido(artist, credit_name(c.get("artist-credit")))
        if st < 0.8 or sa < 0.8:
            continue
        p = st * 100 + sa * 50 + int(c.get("score", 0)) / 10
        rels = c.get("releases") or []
        if any(r.get("status") == "Official" and
               (r.get("release-group") or {}).get("primary-type") == "Album" and
               not (r.get("release-group") or {}).get("secondary-types") for r in rels):
            p += 20
        p += min(len(rels), 10)  # grabaciones más difundidas
        candidatos.append((p, c))
    if not candidatos:
        raise NotFound(f"{artist} - {track}")
    # Entre los buenos candidatos, la grabación más escuchada en ListenBrainz
    # (una misma canción tiene muchas grabaciones: directos, remasters...).
    maximo = max(p for p, _ in candidatos)
    buenos = [c for p, c in candidatos if p >= maximo - 40]
    pop = lb_popularity("recording", [c["id"] for c in buenos])
    return max(buenos, key=lambda c: (pop.get(c["id"], (0, 0))[1],
                                      next(p for p, x in candidatos if x is c)))


def portada_propia(artist: str, title: str) -> dict:
    """Portada que ya tengan las bases propias (las de coverartarchive no: caa_images da todos los tamaños)."""
    e = propio("disco", artist=artist, title=title).get("enlaces") or {}
    url = next((u for u in e.get("portada") or [] if "archive.org" not in u), "")
    return {s: url for s in SIZES} if url else {}


def caa_images(rg_id: str = "", release_id: str = "") -> dict:
    for tipo, i in (("release-group", rg_id), ("release", release_id)):
        if not i:
            continue
        try:
            d = http(f"{CAA}/{tipo}/{i}", kind="coverart")
        except NotFound:
            continue
        except Exception:
            continue
        imgs = d.get("images") or []
        front = next((x for x in imgs if x.get("front")), imgs[0] if imgs else None)
        if front:
            th = front.get("thumbnails") or {}
            t250 = th.get("250") or th.get("small") or front.get("image", "")
            t500 = th.get("500") or th.get("large") or t250
            t1200 = th.get("1200") or front.get("image", "") or t500
            return {"small": t250, "medium": t250, "large": t500,
                    "extralarge": t500, "mega": t1200}
    return {}


def lb_popularity(kind: str, mbids: list[str]) -> dict[str, tuple[int, int]]:
    """{mbid: (listeners, playcount)} desde ListenBrainz."""
    mbids = [m for m in mbids if m]
    if not mbids:
        return {}
    campo = {"artist": "artist_mbids", "release-group": "release_group_mbids",
             "recording": "recording_mbids", "release": "release_mbids"}[kind]
    clave = campo[:-1]
    try:
        res = http(f"{LB}/popularity/{kind}", post={campo: mbids}, kind="lb_popularity")
    except Exception:
        return {}
    out = {}
    for r in res or []:
        out[r.get(clave)] = (int(r.get("total_user_count") or 0),
                             int(r.get("total_listen_count") or 0))
    return out


def wiki_from_rels(entity: dict, lang: str) -> dict:
    """{'summary', 'content', 'url', 'image'} a partir de las url-rels de MB."""
    propios = entity.get("_enlaces") or {}
    if propios:   # ficha de las bases propias (MusicBrainz no ha contestado)
        out = {}
        if propios.get("foto"):
            out["image"] = {s: propios["foto"][0] for s in SIZES}
        if propios.get("bio"):
            texto = re.sub(r"\s*<a [^>]*>.*?</a>.*$|\s*User-contributed text is available.*$", "", propios["bio"][0], flags=re.S).strip()
            out.update({"summary": texto.split("\n")[0].strip(), "content": texto,
                        "url": next(iter(propios.get("wikipedia") or propios.get("lastfm") or []), "")})
        return out
    wikidata = next((r["url"]["resource"] for r in entity.get("relations") or []
                     if r.get("type") == "wikidata" and r.get("url")), "")
    out = {}
    if not wikidata:
        return out
    qid = wikidata.rstrip("/").rsplit("/", 1)[-1]
    try:
        ent = http(f"https://www.wikidata.org/wiki/Special:EntityData/{qid}.json",
                   kind="wiki")["entities"]
        ent = next(iter(ent.values()))
    except Exception:
        return out
    p18 = ((ent.get("claims") or {}).get("P18") or [{}])[0]
    fichero = ((p18.get("mainsnak") or {}).get("datavalue") or {}).get("value")
    if fichero:
        base = "https://commons.wikimedia.org/wiki/Special:FilePath/" + urllib.parse.quote(fichero)
        out["image"] = {"small": base + "?width=64", "medium": base + "?width=174",
                        "large": base + "?width=300", "extralarge": base + "?width=500",
                        "mega": base + "?width=1000"}
    sitelinks = ent.get("sitelinks") or {}
    for lg in dict.fromkeys([lang, DEFAULT_LANG, "en"]):
        sl = sitelinks.get(f"{lg}wiki")
        if not sl:
            continue
        titulo = sl["title"]
        try:
            res = http(f"https://{lg}.wikipedia.org/w/api.php",
                       {"action": "query", "prop": "extracts", "explaintext": 1, "exintro": 1,
                        "redirects": 1, "format": "json", "titles": titulo}, kind="wiki")
            page = next(iter(res["query"]["pages"].values()))
            content = (page.get("extract") or "").strip()
        except Exception:
            continue
        if not content:
            continue
        url = sl.get("url") or f"https://{lg}.wikipedia.org/wiki/{urllib.parse.quote(titulo)}"
        summary = content.split("\n")[0].strip()
        out.update({"summary": summary, "content": content, "url": url})
        break
    return out


LB_SIMILAR_REC_ALGO = "session_based_days_9000_session_300_contribution_5_threshold_15_limit_50_skip_30"


def m_track_getsimilar(p: dict) -> dict:
    """Canciones que se escuchan junto a esta, según ListenBrainz."""
    artist, track = p.get("artist", ""), p.get("track", "")
    mbid = p.get("mbid") or mb_local("recording", track, artist) or mb_recording(artist, track)["id"]
    res = http(f"{LB_LABS}/similar-recordings/json",
               {"recording_mbids": mbid, "algorithm": LB_SIMILAR_REC_ALGO}, kind="lb_similar")
    res = [r for r in res if isinstance(r, dict) and r.get("recording_mbid") and r["recording_mbid"] != mbid]
    maximo = max([int(r.get("score") or 0) for r in res] or [1]) or 1
    pista = [{"name": r.get("recording_name", ""), "mbid": r["recording_mbid"],
              "match": round(int(r.get("score") or 0) / maximo, 6),
              "url": url_track(r.get("artist_credit_name", ""), r.get("recording_name", ""), r["recording_mbid"]),
              "artist": {"name": r.get("artist_credit_name", ""),
                         "mbid": next(iter(r.get("artist_credit_mbids") or []), ""),
                         "url": url_artist(r.get("artist_credit_name", ""))},
              "image": images()} for r in res[:_int(p.get("limit"), 100)]]
    return {"similartracks": {"track": pista, "@attr": {"artist": artist}}}


def bio_lfm(w: dict, url: str) -> dict:
    if not w.get("content"):
        return {"links": {"link": {"#text": "", "rel": "original", "href": url}},
                "published": "", "summary": "", "content": ""}
    enlace = f' <a href="{w["url"]}">Read more on Wikipedia</a>'
    return {"links": {"link": {"#text": "", "rel": "original", "href": w["url"]}},
            "published": "", "summary": w["summary"] + enlace,
            "content": w["content"] + enlace}


def lb_similar(artist_mbid: str, limit: int) -> list[dict]:
    try:
        res = http(f"{LB_LABS}/similar-artists/json",
                   {"artist_mbids": artist_mbid, "algorithm": LB_SIMILAR_ALGO}, kind="lb_similar")
    except Exception:
        return []
    if isinstance(res, dict):  # formatos antiguos del endpoint
        res = next((x.get("data") for x in res.get("payload", []) if isinstance(x, dict)), []) or []
    res = [r for r in res if r.get("artist_mbid") and r.get("artist_mbid") != artist_mbid]
    maximo = max([int(r.get("score") or 0) for r in res] or [1]) or 1
    return [{"name": r.get("name", ""), "mbid": r["artist_mbid"],
             "match": f"{int(r.get('score') or 0) / maximo:.6f}",
             "url": url_artist(r.get("name", ""), r["artist_mbid"]),
             "image": images(), "streamable": "0"} for r in res[:limit]]


# --------------------------------------------------------------------------- #
# Métodos de la API
# --------------------------------------------------------------------------- #

def _int(v, defecto: int) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return defecto


def m_artist_getinfo(p: dict) -> dict:
    a = mb_artist(p.get("artist", ""), p.get("mbid", ""))
    name = nombre(p.get("artist", ""), a["name"], p.get("autocorrect"))
    lang = p.get("lang") or DEFAULT_LANG
    w = wiki_from_rels(a, lang)
    pop = lb_popularity("artist", [a["id"]]).get(a["id"], (0, 0))
    url = url_artist(name, a["id"])
    return {"artist": {
        "name": name, "mbid": a["id"], "url": url,
        "image": images(w.get("image")), "streamable": "0", "ontour": "0",
        "stats": {"listeners": str(pop[0]), "playcount": str(pop[1])},
        "similar": {"artist": [{k: s[k] for k in ("name", "url", "image")}
                               for s in lb_similar(a["id"], 5)]},
        "tags": {"tag": tags_lfm(tags_mb(a), limit=5)},
        "bio": bio_lfm(w, url),
    }}


def m_artist_gettoptags(p: dict) -> dict:
    a = mb_artist(p.get("artist", ""), p.get("mbid", ""))
    name = nombre(p.get("artist", ""), a["name"], p.get("autocorrect"))
    return {"toptags": {"tag": tags_lfm(tags_mb(a), with_count=True),
                        "@attr": {"artist": name}}}


def m_artist_getsimilar(p: dict) -> dict:
    a = mb_artist(p.get("artist", ""), p.get("mbid", ""))
    name = nombre(p.get("artist", ""), a["name"], p.get("autocorrect"))
    return {"similarartists": {"artist": lb_similar(a["id"], _int(p.get("limit"), 100)),
                               "@attr": {"artist": name}}}


def _tops_deezer(artist: str, limit: int) -> list[dict]:
    """[{name, listeners}] de Deezer (sin clave): ListenBrainz exige token para las más oídas de un artista."""
    res = http("https://api.deezer.com/search/artist", {"q": artist, "limit": 5}, kind="lb_popularity").get("data") or []
    a = next((x for x in res if norm(x.get("name", "")) == norm(artist)), None)
    if not a:
        return []
    top = http(f"https://api.deezer.com/artist/{a['id']}/top", {"limit": limit}, kind="lb_popularity").get("data") or []
    return [{"name": t.get("title_short") or t.get("title", ""), "listeners": t.get("rank") or 0} for t in top]


def m_artist_gettoptracks(p: dict) -> dict:
    artist, limit = p.get("artist", ""), min(_int(p.get("limit"), 50), 100)
    if _int(p.get("page"), 1) > 1:
        tops = []
    else:
        tops = []
        if LB_TOKEN:
            try:
                res = http(f"{LB}/popularity/top-recordings-for-artist/{mb_artist(artist)['id']}", kind="lb_popularity")
                tops = [{"name": t.get("recording_name", ""), "mbid": t.get("recording_mbid") or "",
                         "listeners": t.get("total_user_count") or 0, "playcount": t.get("total_listen_count") or 0}
                        for t in res or []][:limit]
            except Exception:
                tops = []
        tops = tops or _tops_deezer(artist, limit)
    pistas = [{"name": t["name"], "playcount": str(t.get("playcount", t["listeners"])), "listeners": str(t["listeners"]),
               "mbid": t.get("mbid", ""), "url": url_track(artist, t["name"], t.get("mbid", "")), "streamable": "0",
               "artist": {"name": artist, "mbid": "", "url": url_artist(artist)}, "image": images(),
               "@attr": {"rank": str(i)}} for i, t in enumerate(tops, 1)]
    return {"toptracks": {"track": pistas, "@attr": {"artist": artist, "page": "1", "perPage": str(limit),
                                                     "totalPages": "1", "total": str(len(pistas))}}}


def m_artist_search(p: dict) -> dict:
    limit, page = _int(p.get("limit"), 30), _int(p.get("page"), 1)
    res = http(f"{MB}/artist/", {"query": f"artist:{q(p.get('artist', ''))}", "fmt": "json",
                                 "limit": limit, "offset": (page - 1) * limit}, kind="musicbrainz")
    arts = res.get("artists", [])
    pop = lb_popularity("artist", [a["id"] for a in arts])
    return {"results": {
        "opensearch:Query": {"#text": "", "role": "request", "searchTerms": p.get("artist", ""),
                             "startPage": str(page)},
        "opensearch:totalResults": str(res.get("count", len(arts))),
        "opensearch:startIndex": str((page - 1) * limit),
        "opensearch:itemsPerPage": str(limit),
        "artistmatches": {"artist": [{
            "name": a["name"], "listeners": str(pop.get(a["id"], (0, 0))[0]), "mbid": a["id"],
            "url": url_artist(a["name"], a["id"]), "streamable": "0", "image": images()}
            for a in arts]},
        "@attr": {"for": p.get("artist", "")}}}


def _tracks(rel: dict, artist: str, artist_mbid: str) -> list:
    out, n = [], 0
    for medium in rel.get("media") or []:
        for t in medium.get("tracks") or []:
            n += 1
            rec = t.get("recording") or {}
            an = credit_name(t.get("artist-credit") or rec.get("artist-credit")) or artist
            am = credit_mbid(t.get("artist-credit") or rec.get("artist-credit")) or artist_mbid
            ms = t.get("length") or rec.get("length") or 0
            out.append({"name": t.get("title") or rec.get("title", ""),
                        "url": url_track(an, t.get("title", ""), rec.get("id", "")),
                        "duration": int(ms) // 1000 if ms else None,
                        "@attr": {"rank": n}, "streamable": {"fulltrack": "0", "#text": "0"},
                        "artist": {"name": an, "mbid": am, "url": url_artist(an, am)}})
    return out


def m_album_getinfo(p: dict) -> dict:
    rg, rel = mb_release_group(p.get("artist", ""), p.get("album", ""), p.get("mbid", ""))
    ac = rg.get("artist-credit") or rel.get("artist-credit")
    artist = nombre(p.get("artist", ""), credit_name(ac), p.get("autocorrect"))
    title = nombre(p.get("album", ""), rg.get("title", ""), p.get("autocorrect"))
    am = credit_mbid(ac)
    lang = p.get("lang") or DEFAULT_LANG
    pop = lb_popularity("release-group", [rg["id"]]).get(rg["id"], (0, 0))
    w = wiki_from_rels(rg, lang)
    url = url_album(artist, title, rg["id"])
    album = {
        "name": title, "artist": artist, "mbid": rel.get("id", ""), "url": url,
        "image": images(portada_propia(artist, title) or caa_images(rg["id"], rel.get("id", ""))),
        "listeners": str(pop[0]), "playcount": str(pop[1]),
        "tags": {"tag": tags_lfm(tags_mb(rg), limit=5)},
        "tracks": {"track": _tracks(rel, artist, am)},
        # extras que Last.fm no da pero vienen bien
        "releasegroup_mbid": rg["id"], "artist_mbid": am,
        "releasedate": rg.get("first-release-date", ""),
    }
    if w.get("content"):
        b = bio_lfm(w, url)
        album["wiki"] = {"published": "", "summary": b["summary"], "content": b["content"]}
    return {"album": album}


def m_album_gettoptags(p: dict) -> dict:
    rg, _ = mb_release_group(p.get("artist", ""), p.get("album", ""), p.get("mbid", ""))
    return {"toptags": {"tag": tags_lfm(tags_mb(rg), with_count=True),
                        "@attr": {"artist": p.get("artist") or credit_name(rg.get("artist-credit")),
                                  "album": p.get("album") or rg.get("title", "")}}}


def lb_top_recording(artist: str, track: str) -> dict | None:
    """Grabación más escuchada del artista con ese título, según ListenBrainz."""
    try:
        a = mb_artist(artist)
        tops = http(f"{LB}/popularity/top-recordings-for-artist/{a['id']}", kind="lb_popularity")
    except Exception:
        return None
    buenos = [t for t in tops or [] if parecido(track, t.get("recording_name", "")) >= 0.9]
    if not buenos:
        return None
    # primero los títulos idénticos (normalizados), luego los más escuchados
    return max(buenos, key=lambda t: (norm(t.get("recording_name", "")) == norm(track),
                                      int(t.get("total_listen_count") or 0)))


def _track_desde_lb(p: dict, t: dict) -> dict:
    artist = nombre(p.get("artist", ""), t.get("artist_name", ""), p.get("autocorrect"))
    title = nombre(p.get("track", ""), t.get("recording_name", ""), p.get("autocorrect"))
    am = (t.get("artist_mbids") or [""])[0]
    tags = sorted(((x["tag"], int(x.get("count") or 0)) for x in t.get("tags") or []),
                  key=lambda x: -x[1])
    track = {
        "name": title, "mbid": t.get("recording_mbid", ""),
        "url": url_track(artist, title, t.get("recording_mbid", "")),
        "duration": str(t.get("length") or 0),
        "streamable": {"#text": "0", "fulltrack": "0"},
        "listeners": str(t.get("total_user_count") or 0),
        "playcount": str(t.get("total_listen_count") or 0),
        "artist": {"name": artist, "mbid": am, "url": url_artist(artist, am)},
        "toptags": {"tag": tags_lfm(tags, limit=5)},
    }
    if t.get("release_name"):
        track["album"] = {"artist": artist, "title": t["release_name"],
                          "mbid": t.get("release_mbid", ""),
                          "url": url_album(artist, t["release_name"]),
                          "image": images(_caa_lb(t))}
    return track


def m_track_getinfo(p: dict) -> dict:
    if not p.get("mbid") and p.get("artist") and p.get("track"):
        t = lb_top_recording(p["artist"], p["track"])
        if t:
            return {"track": _track_desde_lb(p, t)}
    r = mb_recording(p.get("artist", ""), p.get("track", ""), p.get("mbid", ""))
    artist = nombre(p.get("artist", ""), credit_name(r.get("artist-credit")), p.get("autocorrect"))
    title = nombre(p.get("track", ""), r.get("title", ""), p.get("autocorrect"))
    am = credit_mbid(r.get("artist-credit"))
    pop = lb_popularity("recording", [r["id"]]).get(r["id"], (0, 0))
    tags = tags_mb(r)
    track = {
        "name": title, "mbid": r["id"], "url": url_track(artist, title, r["id"]),
        "duration": str(r.get("length") or 0),
        "streamable": {"#text": "0", "fulltrack": "0"},
        "listeners": str(pop[0]), "playcount": str(pop[1]),
        "artist": {"name": artist, "mbid": am, "url": url_artist(artist, am)},
        "toptags": {"tag": tags_lfm(tags, limit=5)},
    }
    rels = r.get("releases") or []
    rels.sort(key=lambda x: (x.get("status") != "Official",
                             (x.get("release-group") or {}).get("primary-type") != "Album",
                             bool((x.get("release-group") or {}).get("secondary-types")),
                             x.get("date") or "9999"))
    if rels:
        rel = rels[0]
        rg = rel.get("release-group") or {}
        pos = None
        for medium in rel.get("media") or []:
            for t in medium.get("track") or medium.get("tracks") or []:
                pos = t.get("number") or t.get("position")
        album_artist = credit_name(rel.get("artist-credit")) or artist
        track["album"] = {"artist": album_artist, "title": rel.get("title", ""),
                          "mbid": rel.get("id", ""),
                          "url": url_album(album_artist, rel.get("title", ""), rg.get("id", "")),
                          "image": images(caa_images(rg.get("id", ""), rel.get("id", "")))}
        if pos:
            track["album"]["@attr"] = {"position": str(pos)}
    return {"track": track}


def m_track_gettoptags(p: dict) -> dict:
    if not p.get("mbid") and p.get("artist") and p.get("track"):
        t = lb_top_recording(p["artist"], p["track"])
        if t and t.get("tags"):
            tags = sorted(((x["tag"], int(x.get("count") or 0)) for x in t["tags"]),
                          key=lambda x: -x[1])
            return {"toptags": {"tag": tags_lfm(tags, with_count=True),
                                "@attr": {"artist": p["artist"], "track": p["track"]}}}
    r = mb_recording(p.get("artist", ""), p.get("track", ""), p.get("mbid", ""))
    if not p.get("mbid") and not (r.get("tags") or r.get("genres")):
        r = mb_recording(mbid=r["id"])
    return {"toptags": {"tag": tags_lfm(tags_mb(r), with_count=True),
                        "@attr": {"artist": p.get("artist", ""), "track": p.get("track", "")}}}


# --- usuarios (ListenBrainz) ------------------------------------------------ #

PERIODOS = {"overall": "all_time", "7day": "week", "1month": "month", "3month": "quarter",
            "6month": "half_yearly", "12month": "year"}


def _lb_stats(user: str, que: str, p: dict) -> tuple[list, int, int, int]:
    limit, page = _int(p.get("limit"), 50), _int(p.get("page"), 1)
    rango = PERIODOS.get(p.get("period", "overall"), "all_time")
    try:
        res = http(f"{LB}/stats/user/{urllib.parse.quote(lb_user(user))}/{que}",
                   {"range": rango, "count": limit, "offset": (page - 1) * limit}, kind="lb_user")
    except NotFound:
        raise LfmError(6, "User not found")
    pl = (res or {}).get("payload") or {}  # 204 sin estadísticas → {}
    total = int(pl.get(f"total_{que[:-1].replace('-', '_')}_count") or 0)
    return pl.get(que.replace("-", "_")) or [], limit, page, total


def _attr(user, page, limit, total):
    return {"user": user, "page": str(page), "perPage": str(limit),
            "totalPages": str(max(1, -(-total // limit))), "total": str(total)}


def m_user_gettopartists(p: dict) -> dict:
    user = p.get("user", "")
    items, limit, page, total = _lb_stats(user, "artists", p)
    arts = [{"name": a.get("artist_name", ""), "playcount": str(a.get("listen_count", 0)),
             "mbid": a.get("artist_mbid") or "",
             "url": url_artist(a.get("artist_name", ""), a.get("artist_mbid") or ""),
             "streamable": "0", "image": images(),
             "@attr": {"rank": str((page - 1) * limit + i + 1)}} for i, a in enumerate(items)]
    return {"topartists": {"artist": arts, "@attr": _attr(user, page, limit, total)}}


def _caa_lb(item: dict) -> dict:
    rel, cid = item.get("caa_release_mbid"), item.get("caa_id")
    if not (rel and cid):
        return {}
    b = f"{CAA}/release/{rel}/{cid}"
    return {"small": b + "-250.jpg", "medium": b + "-250.jpg", "large": b + "-500.jpg",
            "extralarge": b + "-500.jpg", "mega": b + "-1200.jpg"}


def m_user_gettopalbums(p: dict) -> dict:
    user = p.get("user", "")
    items, limit, page, total = _lb_stats(user, "release-groups", p)
    albs = []
    for i, a in enumerate(items):
        an = a.get("artist_name", "")
        am = (a.get("artist_mbids") or [""])[0]
        name = a.get("release_group_name", "")
        albs.append({"name": name, "playcount": str(a.get("listen_count", 0)),
                     "mbid": a.get("release_group_mbid") or "",
                     "url": url_album(an, name, a.get("release_group_mbid") or ""),
                     "artist": {"name": an, "mbid": am, "url": url_artist(an, am)},
                     "image": images(_caa_lb(a)),
                     "@attr": {"rank": str((page - 1) * limit + i + 1)}})
    return {"topalbums": {"album": albs, "@attr": _attr(user, page, limit, total)}}


def m_user_gettoptracks(p: dict) -> dict:
    user = p.get("user", "")
    items, limit, page, total = _lb_stats(user, "recordings", p)
    trs = []
    for i, t in enumerate(items):
        an = t.get("artist_name", "")
        am = (t.get("artist_mbids") or [""])[0]
        name = t.get("track_name", "")
        trs.append({"name": name, "playcount": str(t.get("listen_count", 0)),
                    "mbid": t.get("recording_mbid") or "", "duration": "0",
                    "url": url_track(an, name, t.get("recording_mbid") or ""),
                    "artist": {"name": an, "mbid": am, "url": url_artist(an, am)},
                    "image": images(_caa_lb(t)), "streamable": {"fulltrack": "0", "#text": "0"},
                    "@attr": {"rank": str((page - 1) * limit + i + 1)}})
    return {"toptracks": {"track": trs, "@attr": _attr(user, page, limit, total)}}


def m_user_getinfo(p: dict) -> dict:
    user = p.get("user", "")
    lbu = urllib.parse.quote(lb_user(user))
    try:
        n = http(f"{LB}/user/{lbu}/listen-count", kind="lb_user")["payload"]["count"]
    except NotFound:
        raise LfmError(6, "User not found")
    def total(que):
        try:
            return (http(f"{LB}/stats/user/{lbu}/{que}", {"range": "all_time", "count": 1},
                         kind="lb_user") or {}).get("payload", {}).get(
                f"total_{que[:-1].replace('-', '_')}_count", 0)
        except Exception:
            return 0
    return {"user": {
        "name": user, "realname": "", "url": url_user(user), "country": "", "age": "0",
        "gender": "n", "subscriber": "0", "playcount": str(n),
        "artist_count": str(total("artists")), "album_count": str(total("release-groups")),
        "track_count": str(total("recordings")), "playlists": "0", "bootstrap": "0",
        "image": images(), "registered": {"unixtime": "0", "#text": 0}, "type": "user"}}


def m_user_getfriends(p: dict) -> dict:
    """Amigos: en ListenBrainz no hay amistad mutua; se devuelve a quién sigue el usuario."""
    user = p.get("user", "")
    limit, page = _int(p.get("limit"), 50), _int(p.get("page"), 1)
    try:
        res = http(f"{LB}/user/{urllib.parse.quote(lb_user(user))}/following", kind="lb_user")
    except NotFound:
        raise LfmError(6, "User not found")
    todos = res.get("following") or []
    us = [{"name": u, "realname": "", "url": url_user(u), "image": images(), "country": "",
           "playcount": "0", "subscriber": "0", "type": "user", "registered": {"unixtime": "0"}}
          for u in todos[(page - 1) * limit:page * limit]]
    return {"friends": {"user": us, "@attr": _attr(user, page, limit, len(todos))}}


def m_user_getlovedtracks(p: dict) -> dict:
    user = p.get("user", "")
    limit, page = _int(p.get("limit"), 50), _int(p.get("page"), 1)
    try:
        res = http(f"{LB}/feedback/user/{urllib.parse.quote(lb_user(user))}/get-feedback",
                   {"score": 1, "count": limit, "offset": (page - 1) * limit, "metadata": "true"},
                   kind="lb_user")
    except NotFound:
        raise LfmError(6, "User not found")
    trs = []
    for f in res.get("feedback") or []:
        md = f.get("track_metadata") or {}
        mm = md.get("mbid_mapping") or {}
        an, name = md.get("artist_name", ""), md.get("track_name", "")
        am = (mm.get("artist_mbids") or [""])[0]
        ts = int(f.get("created") or 0)
        trs.append({"name": name, "mbid": f.get("recording_mbid") or "",
                    "url": url_track(an, name, f.get("recording_mbid") or ""),
                    "date": {"uts": str(ts),
                             "#text": time.strftime("%d %b %Y, %H:%M", time.gmtime(ts))},
                    "artist": {"name": an, "mbid": am, "url": url_artist(an, am)},
                    "album": {"title": md.get("release_name") or ""},   # Last.fm no lo da; ahorra un track.getInfo por canción
                    "image": images(_caa_lb(mm)),
                    "streamable": {"fulltrack": "0", "#text": "0"}})
    total = int(res.get("total_count") or len(trs))
    return {"lovedtracks": {"track": trs, "@attr": _attr(user, page, limit, total)}}


# Escuchas de ListenBrainz paginadas como user.getrecenttracks. LB pagina por marcas de
# tiempo (max_ts), Last.fm por número de página: con from= se trae todo el rango una vez
# (1000 por petición) y se guarda 10 min; sin from=, se recuerda dónde empieza cada página
# para que recorrer las páginas en orden cueste una petición por página.
_listens_rango: dict = {}
_listens_cursor: dict = {}
_listens_lock = threading.Lock()


def _lb_listens(user: str, count: int, max_ts: int = 0, min_ts: int = 0) -> list:
    prm = {"count": min(count, 1000)}
    if max_ts:
        prm["max_ts"] = max_ts
    if min_ts:
        prm["min_ts"] = min_ts
    try:
        res = http(f"{LB}/user/{urllib.parse.quote(user)}/listens", prm, kind="lb_listens")
    except NotFound:
        raise LfmError(6, "User not found")
    return ((res or {}).get("payload") or {}).get("listens") or []


def _listens_en_rango(user: str, desde: int, hasta: int) -> list:
    clave = (user, desde, hasta)
    with _listens_lock:
        hit = _listens_rango.get(clave)
        if hit and time.time() - hit[0] < 600:
            return hit[1]
    todas, tope = [], hasta + 1 if hasta else 0
    while True:
        lote = _lb_listens(user, 1000, max_ts=tope, min_ts=desde - 1 if desde else 0)
        lote = [x for x in lote if (not desde or x["listened_at"] >= desde)]
        todas.extend(lote)
        if len(lote) < 1000:
            break
        tope = lote[-1]["listened_at"]  # LB: max_ts excluye esa marca
    with _listens_lock:
        _listens_rango[clave] = (time.time(), todas)
        if len(_listens_rango) > 20:
            _listens_rango.pop(next(iter(_listens_rango)))
    return todas


def _track_reciente(x: dict, extended: bool) -> dict:
    md = x.get("track_metadata") or {}
    mm = md.get("mbid_mapping") or {}
    ai = md.get("additional_info") or {}
    an, name, alb = md.get("artist_name", ""), md.get("track_name", ""), md.get("release_name") or ""
    am = (mm.get("artist_mbids") or ai.get("artist_mbids") or [""])[0]
    rec = mm.get("recording_mbid") or ai.get("recording_mbid") or ""
    ts = int(x.get("listened_at") or 0)
    artist = ({"name": an, "mbid": am, "url": url_artist(an, am), "image": images()}
              if extended else {"mbid": am, "#text": an})
    t = {"artist": artist, "streamable": "0", "image": images(_caa_lb(mm)), "mbid": rec,
         "album": {"mbid": mm.get("release_mbid") or ai.get("release_mbid") or "", "#text": alb},
         "name": name, "url": url_track(an, name, rec),
         "date": {"uts": str(ts), "#text": time.strftime("%d %b %Y, %H:%M", time.gmtime(ts))}}
    if extended:
        t["loved"] = "0"
    return t


def m_user_getrecenttracks(p: dict) -> dict:
    user = p.get("user", "")
    lbu = lb_user(user)
    limit = max(1, min(_int(p.get("limit"), 50), 1000))
    page = max(1, _int(p.get("page"), 1))
    desde, hasta = _int(p.get("from"), 0), _int(p.get("to"), 0)
    extended = flag(p.get("extended"))
    if desde:
        todas = _listens_en_rango(lbu, desde, hasta)
        total = len(todas)
        items = todas[(page - 1) * limit: page * limit]
    else:
        total = 0  # con to= y sin from= no se sabe sin recorrerlo todo: se estima
        if not hasta:
            try:
                total = int(http(f"{LB}/user/{urllib.parse.quote(lbu)}/listen-count",
                                 kind="lb_listens")["payload"]["count"])
            except NotFound:
                raise LfmError(6, "User not found")
        # dónde empieza la página: la más cercana ya conocida y, desde ahí, avanzar
        tope, pag = (hasta + 1 if hasta else 0), 1
        with _listens_lock:
            for (u, h, lim, pg), ts in _listens_cursor.items():
                if (u, h, lim) == (lbu, hasta, limit) and pag < pg <= page:
                    tope, pag = ts, pg
        items = []
        while True:
            items = _lb_listens(lbu, limit, max_ts=tope)
            if pag == page or len(items) < limit:
                break
            tope, pag = items[-1]["listened_at"], pag + 1
            with _listens_lock:
                _listens_cursor[(lbu, hasta, limit, pag)] = tope
                if len(_listens_cursor) > 5000:
                    _listens_cursor.pop(next(iter(_listens_cursor)))
        if pag != page:
            items = []
        if not total:
            total = (page - 1) * limit + len(items) + (limit if len(items) == limit else 0)
    trs = [_track_reciente(x, extended) for x in items]
    attr = _attr(user, page, limit, total)
    return {"recenttracks": {"track": trs, "@attr": attr}}


def m_chart_gettopartists(p: dict) -> dict:
    limit, page = _int(p.get("limit"), 50), _int(p.get("page"), 1)
    res = http(f"{LB}/stats/sitewide/artists",
               {"range": "week", "count": limit, "offset": (page - 1) * limit}, kind="lb_user")
    items = ((res or {}).get("payload") or {}).get("artists") or []
    arts = [{"name": a.get("artist_name", ""), "playcount": str(a.get("listen_count", 0)),
             "listeners": "0", "mbid": a.get("artist_mbid") or "",
             "url": url_artist(a.get("artist_name", ""), a.get("artist_mbid") or ""),
             "streamable": "0", "image": images()} for a in items]
    return {"artists": {"artist": arts, "@attr": {"page": str(page), "perPage": str(limit),
                                                  "totalPages": "1", "total": str(len(arts))}}}


METHODS = {
    "artist.getinfo": m_artist_getinfo,
    "artist.gettoptags": m_artist_gettoptags,
    "artist.getsimilar": m_artist_getsimilar,
    "artist.search": m_artist_search,
    "artist.gettoptracks": m_artist_gettoptracks,
    "album.getinfo": m_album_getinfo,
    "album.gettoptags": m_album_gettoptags,
    "track.getinfo": m_track_getinfo,
    "track.gettoptags": m_track_gettoptags,
    "track.getsimilar": m_track_getsimilar,
    "user.getinfo": m_user_getinfo,
    "user.gettopartists": m_user_gettopartists,
    "user.gettopalbums": m_user_gettopalbums,
    "user.gettoptracks": m_user_gettoptracks,
    "user.getlovedtracks": m_user_getlovedtracks,
    "user.getfriends": m_user_getfriends,
    "user.getrecenttracks": m_user_getrecenttracks,
    "chart.gettopartists": m_chart_gettopartists,
}

NOT_FOUND_MSG = {"artist": "The artist you supplied could not be found",
                 "album": "Album not found", "track": "Track not found",
                 "user": "User not found"}


def compat(params: dict) -> dict:
    """Respuesta del sustituto (sin tocar Last.fm)."""
    p = {k: (v[0] if isinstance(v, list) else v) for k, v in params.items()}
    method = (p.get("method") or "").lower()
    fn = METHODS.get(method)
    if not fn:
        return {"error": 3, "message": f"Invalid Method - lastfm_compat no implementa {method!r}",
                "links": []}
    try:
        return fn(p)
    except NotFound:
        return {"error": 6, "message": NOT_FOUND_MSG.get(method.split(".")[0], "Not found"),
                "links": []}
    except LfmError as e:
        return {"error": e.code, "message": e.message, "links": []}
    except Exception as e:  # red, MB caído...
        return {"error": 16, "message": f"lastfm_compat: {type(e).__name__}: {e}", "links": []}


def lastfm(params: dict) -> dict | None:
    """Pregunta a Last.fm de verdad. None si la API parece caída."""
    p = dict(params)
    if "api_sig" not in p:  # añadir parámetros invalidaría la firma
        p["format"] = "json"
    try:
        d = http(LASTFM_REAL, p, kind="lastfm", retries=2, timeout=10)
    except Exception:
        return None
    if isinstance(d, dict) and d.get("error") in LASTFM_ERRORES_CAIDA:
        return None
    return d


def call(params: dict, mode: str | None = None) -> dict:
    """Punto de entrada: params como los de la API de Last.fm."""
    mode = (mode or MODE).lower()
    if mode == "lastfm":
        return lastfm(params) or {"error": 11, "message": "Last.fm no responde", "links": []}
    if mode == "fallback" and params.get("api_key"):
        d = lastfm(params)
        if d is not None:
            return d
    return compat(params)


# --------------------------------------------------------------------------- #
# Salida XML (para clientes como pylast, que no piden format=json)
# --------------------------------------------------------------------------- #

def _xml_el(tag: str, v) -> list:
    from xml.sax.saxutils import escape, quoteattr
    if isinstance(v, list):
        return [x for item in v for x in _xml_el(tag, item)]
    if isinstance(v, dict):
        attrs = dict(v.get("@attr") or {})
        if "#text" in v:  # {"#text": url, "size": "small"} -> <image size="small">url</image>
            attrs.update({k: x for k, x in v.items()
                          if k not in ("#text", "@attr") and not isinstance(x, (dict, list))})
        a = "".join(f" {k}={quoteattr(str(x))}" for k, x in attrs.items())
        hijos = []
        for k, x in v.items():
            if k in ("@attr", "#text") or ("#text" in v and k in attrs):
                continue
            hijos += _xml_el(k, x)
        texto = escape(str(v.get("#text", "")))
        return [f"<{tag}{a}>{texto}{''.join(hijos)}</{tag}>"]
    return [f"<{tag}>{escape('' if v is None else str(v))}</{tag}>"]


def to_xml(d: dict) -> str:
    from xml.sax.saxutils import escape
    if "error" in d:
        return ('<?xml version="1.0" encoding="UTF-8"?>\n<lfm status="failed">'
                f'<error code="{d["error"]}">{escape(d.get("message", ""))}</error></lfm>')
    cuerpo = "".join(x for k, v in d.items() for x in _xml_el(k, v))
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<lfm status="ok">{cuerpo}</lfm>'


# --------------------------------------------------------------------------- #
# Servidor HTTP
# --------------------------------------------------------------------------- #

class Handler(BaseHTTPRequestHandler):
    server_version = "lastfm_compat/0.1"

    def _responder(self, params: dict):
        params = {k: v[0] if isinstance(v, list) else v for k, v in params.items()}
        if not params.get("method"):
            self._json(200, {"ok": True, "mode": MODE, "methods": sorted(METHODS)})
            return
        d = call(params)
        codigo = 200
        if isinstance(d, dict) and "error" in d:
            codigo = {6: 404, 3: 400, 10: 403, 16: 503, 11: 503}.get(d["error"], 400)
            # Last.fm devuelve 200 en "no encontrado" para algunos métodos; los
            # clientes miran 'error' en el JSON, así que mantenemos 200 en ese caso.
            if d["error"] == 6:
                codigo = 200
        cb = params.get("callback")
        if (params.get("format") or "xml").lower() != "json":
            self._raw(codigo, to_xml(d).encode(), "text/xml; charset=utf-8")
        elif cb and re.fullmatch(r"[A-Za-z_$][\w$.]*", cb):
            self._raw(codigo, f"{cb}({json.dumps(d)})".encode(), "application/javascript")
        else:
            self._json(codigo, d)

    def _json(self, code: int, d):
        self._raw(code, json.dumps(d, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def _raw(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        self._responder(urllib.parse.parse_qs(u.query))

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode() if n else ""
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        params.update(urllib.parse.parse_qs(body))
        self._responder(params)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.log_date_time_string(), fmt % args))


def serve(host: str, port: int):
    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"lastfm_compat en http://{host}:{port}/2.0/ (modo {MODE})", file=sys.stderr)
    srv.serve_forever()


def main(argv: list[str]):
    import argparse
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--host", default=os.environ.get("LASTFM_COMPAT_HOST", "0.0.0.0"))
    s.add_argument("--port", type=int, default=int(os.environ.get("LASTFM_COMPAT_PORT", "8770")))
    c = sub.add_parser("call")
    c.add_argument("--mode", default=None)
    c.add_argument("params", nargs="+", help="clave=valor")
    a = ap.parse_args(argv)
    if a.cmd == "serve":
        serve(a.host, a.port)
    else:
        params = dict(x.split("=", 1) for x in a.params)
        print(json.dumps(call(params, a.mode), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main(sys.argv[1:])
