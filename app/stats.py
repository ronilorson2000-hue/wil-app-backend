"""
Compteur de visites maison : anonyme, agrégé, sans cookie.

Ce qu'on garde : un total par (jour, page ou événement, pays, provenance). Jamais d'adresse IP, d'identifiant,
de cookie ni d'agent utilisateur : ces totaux ne permettent d'identifier aucun visiteur.
Les robots (moteurs de recherche, surveillance, scripts) sont écartés.

Les compteurs sont cumulés en mémoire puis envoyés à Supabase (table `visit_counts`, fonction `bump_visits`,
voir supabase/schema.sql) toutes les 60 secondes. Si Supabase n'est pas branché ou que la table n'existe pas encore,
le compteur se tait : le site continue de fonctionner normalement.

Page de lecture : /internal/stats?key=... (clé = variable d'environnement STATS_KEY ; sans elle, la page n'existe pas).
"""

import atexit
import re
import threading
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

from app.db import get_supabase

_FLUSH_EVERY_S = 60
_MAX_KEYS = 5000  # garde-fou mémoire : au-delà, on arrête de compter jusqu'au prochain envoi

_lock = threading.Lock()
_buffer: Counter = Counter()
_started = False
_warned = False

_BOT = re.compile(
    r"bot|crawl|spider|slurp|curl|wget|python|httpx|requests|axios|java/|go-http|monitor|uptime|pingdom|"
    r"headless|lighthouse|preview|facebookexternalhit|embedly|scrapy|check|probe|render",
    re.I,
)

# Événements suivis : (méthode, chemin) -> nom. Comptés seulement si la réponse est un succès (code < 400).
_EVENTS = {
    ("GET", "/api/analyze-video"): "analyse_video",
    ("POST", "/api/analyze-video-upload"): "analyse_video",
    ("GET", "/api/analyze-account"): "analyse_compte",
    ("GET", "/api/write-script"): "script_ecrit",
    ("GET", "/api/improve-script"): "script_ameliore",
    ("GET", "/subscribe"): "clic_abonnement",
}

_REFERRERS = (
    ("tiktok.", "tiktok"), ("google.", "google"), ("bing.", "bing"), ("duckduckgo.", "duckduckgo"),
    ("instagram.", "instagram"), ("facebook.", "facebook"), ("fb.com", "facebook"), ("youtube.", "youtube"),
    ("youtu.be", "youtube"), ("t.co", "x"), ("twitter.", "x"), ("x.com", "x"), ("whatsapp.", "whatsapp"),
    ("linkedin.", "linkedin"), ("reddit.", "reddit"), ("telegram.", "telegram"), ("snapchat.", "snapchat"),
)
_OWN_HOSTS = ("wilapp.tech",)
_ID_SEGMENT = re.compile(r"^(?:[0-9a-f]{8}-[0-9a-f-]{27}|[0-9a-f]{16,}|[A-Za-z0-9_-]{22,}|\d{4,})$")


def _normalize_path(path: str) -> str:
    """Chemin sans identifiant (/report/<id> -> /report/*), pour garder un nombre de lignes limité."""
    parts = [("*" if _ID_SEGMENT.match(p) else p) for p in path.split("/")]
    return ("/".join(parts) or "/")[:60]


def _source_of(request) -> str:
    """Provenance du visiteur en un seul mot (tiktok, google, direct…) : jamais l'adresse complète."""
    utm = (parse_qs(request.url.query).get("utm_source") or [""])[0].strip().lower()
    if re.fullmatch(r"[a-z0-9_-]{1,20}", utm):
        return utm
    ref = request.headers.get("referer", "")
    if not ref:
        return "direct"
    host = (urlparse(ref).hostname or "").lower()
    if not host:
        return "direct"
    if host in _OWN_HOSTS or host.endswith(tuple("." + h for h in _OWN_HOSTS)):
        return "interne"
    for needle, name in _REFERRERS:
        if needle in host:
            return name
    return "autre"


def _is_bot(request) -> bool:
    ua = request.headers.get("user-agent", "")
    return not ua or bool(_BOT.search(ua))


def _add(kind: str, name: str, country: str, source: str) -> None:
    global _started
    key = (datetime.now(timezone.utc).date().isoformat(), kind, name, country, source)
    with _lock:
        if len(_buffer) >= _MAX_KEYS and key not in _buffer:
            return
        _buffer[key] += 1
    if not _started:
        _start()


def record_request(request, status_code: int, content_type: str, country: str) -> None:
    """À appeler après chaque réponse : compte les pages vues (HTML, code 200) et les événements suivis."""
    try:
        path = request.url.path
        if path.startswith(("/static/", "/internal/")) or _is_bot(request):
            return
        country = country if re.fullmatch(r"[A-Z]{2}", country or "") else ""
        event = _EVENTS.get((request.method, path))
        if event and status_code < 400:
            _add("event", event, country, _source_of(request))
        elif (
            request.method == "GET" and status_code == 200 and content_type.startswith("text/html")
            and not path.startswith("/api/")
        ):
            _add("page", _normalize_path(path), country, _source_of(request))
    except Exception:
        pass  # le comptage ne doit jamais gêner une vraie page


def record_event(name: str) -> None:
    """Événement venu du serveur lui-même (ex. paiement confirmé par Whop) : pas de pays ni de provenance."""
    try:
        _add("event", name, "", "")
    except Exception:
        pass


def flush() -> None:
    """Envoie les totaux accumulés à Supabase (au pire, on perd une minute de comptage)."""
    global _warned
    with _lock:
        if not _buffer:
            return
        rows = [
            {"day": d, "kind": k, "name": n, "country": c, "source": s, "n": cnt}
            for (d, k, n, c, s), cnt in _buffer.items()
        ]
        _buffer.clear()
    sb = get_supabase()
    if not sb:
        return
    try:
        sb.rpc("bump_visits", {"rows": rows}).execute()
    except Exception as exc:
        if not _warned:
            _warned = True
            print(f"[stats] envoi des visites impossible (table visit_counts créée ?) : {str(exc)[:200]}")


def _loop() -> None:
    while True:
        time.sleep(_FLUSH_EVERY_S)
        try:
            flush()
        except Exception:
            pass


def _start() -> None:
    global _started
    with _lock:
        if _started:
            return
        _started = True
    threading.Thread(target=_loop, name="stats-flush", daemon=True).start()
    atexit.register(flush)


def load(days: int) -> list[dict]:
    """Lignes des `days` derniers jours (pages de 1000 lues jusqu'à épuisement)."""
    flush()
    sb = get_supabase()
    if not sb:
        return []
    since = (date.today() - timedelta(days=max(1, days) - 1)).isoformat()
    rows: list[dict] = []
    start = 0
    while True:
        res = (
            sb.table("visit_counts").select("day,kind,name,country,source,n").gte("day", since)
            .order("day").range(start, start + 999).execute()
        )
        batch = res.data or []
        rows.extend(batch)
        if len(batch) < 1000:
            return rows
        start += 1000


# ----------------------------------------------------------------------------- page de lecture
_EVENT_LABELS = [
    ("analyse_video", "Analyses de vidéo lancées"),
    ("analyse_compte", "Analyses de compte lancées"),
    ("script_ecrit", "Scripts écrits par l'IA"),
    ("script_ameliore", "Scripts améliorés"),
    ("clic_abonnement", "Clics sur « S'abonner »"),
    ("paiement", "Paiements confirmés"),
]


def render_page(rows: list[dict], days: int, key: str) -> str:
    from html import escape

    pages = [r for r in rows if r["kind"] == "page"]
    events = [r for r in rows if r["kind"] == "event"]
    total_pages = sum(r["n"] for r in pages)

    per_day: Counter = Counter()
    per_page: Counter = Counter()
    per_country: Counter = Counter()
    per_source: Counter = Counter()
    for r in pages:
        per_day[r["day"]] += r["n"]
        per_page[r["name"]] += r["n"]
        if r["country"]:
            per_country[r["country"]] += r["n"]
        if r["source"] != "interne":
            per_source[r["source"] or "direct"] += r["n"]
    per_event: Counter = Counter()
    for r in events:
        per_event[r["name"]] += r["n"]

    def table(counter: Counter, limit: int, label: str) -> str:
        top = counter.most_common(limit)
        if not top:
            return '<p class="muted">Pas encore de données.</p>'
        biggest = top[0][1] or 1
        out = [f'<table><tr><th>{escape(label)}</th><th class="num">Visites</th><th></th></tr>']
        for name, n in top:
            width = max(2, round(100 * n / biggest))
            out.append(
                f'<tr><td>{escape(str(name))}</td><td class="num">{n}</td>'
                f'<td class="barcell"><span class="bar" style="width:{width}%"></span></td></tr>'
            )
        out.append("</table>")
        return "".join(out)

    day_counter = Counter({d: per_day.get(d, 0) for d in [
        (date.today() - timedelta(days=i)).isoformat() for i in range(min(days, 30))
    ]})
    day_rows = sorted(day_counter.items(), reverse=True)

    funnel = "".join(
        f'<div class="kpi"><div class="kv">{per_event.get(code, 0)}</div><div class="kl">{escape(label)}</div></div>'
        for code, label in _EVENT_LABELS
    )
    day_html = table(Counter(dict(day_rows)), 30, "Jour")
    ranges = " ".join(
        f'<a class="chip{" on" if d == days else ""}" href="/internal/stats?key={escape(key)}&days={d}">{d} jours</a>'
        for d in (7, 30, 90)
    )
    return f"""<!doctype html><html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>Statistiques</title>
<style>
body{{margin:0;background:#F8FAFC;color:#0F172A;font-family:Inter,system-ui,sans-serif;padding:24px 16px}}
.wrap{{max-width:860px;margin:0 auto}} h1{{font-size:24px;margin:0 0 4px}} h2{{font-size:16px;margin:28px 0 10px}}
.muted{{color:#64748B;font-size:13px}} .chip{{display:inline-block;padding:6px 12px;border-radius:999px;border:1px solid #C4B5FD;color:#4C1D95;text-decoration:none;font-size:13px;font-weight:600;margin-right:6px}}
.chip.on{{background:#2563EB;border-color:#2563EB;color:#fff}}
.kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}}
.kpi{{background:#211932;border:1px solid #3A2F55;border-radius:14px;padding:14px;color:#fff}}
.kv{{font-size:28px;font-weight:800}} .kl{{font-size:12px;color:#B4B4BC;margin-top:2px}}
.card{{background:#fff;border:1px solid #E2E8F0;border-radius:14px;padding:14px 16px}}
table{{width:100%;border-collapse:collapse;font-size:14px}} th{{text-align:left;font-size:12px;color:#64748B;padding:4px 6px}}
td{{padding:6px;border-top:1px solid #F1F5F9}} .num{{text-align:right;width:70px;font-variant-numeric:tabular-nums}}
.barcell{{width:35%}} .bar{{display:block;height:8px;border-radius:6px;background:#2563EB}}
.grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:14px}}
</style></head><body><div class="wrap">
<h1>Statistiques du site</h1>
<p class="muted">Visites comptées de façon anonyme, sans cookie ni adresse IP. Les robots sont écartés. Mise à jour toutes les minutes environ.</p>
<p>{ranges}</p>
<div class="kpis"><div class="kpi"><div class="kv">{total_pages}</div><div class="kl">Pages vues ({days} derniers jours)</div></div>{funnel}</div>
<h2>Par jour (30 derniers jours au plus)</h2><div class="card">{day_html}</div>
<div class="grid">
<div><h2>Pages les plus vues</h2><div class="card">{table(per_page, 15, "Page")}</div></div>
<div><h2>Pays</h2><div class="card">{table(per_country, 15, "Pays")}</div></div>
<div><h2>D'où viennent les visiteurs</h2><div class="card">{table(per_source, 15, "Provenance")}</div></div>
</div></div></body></html>"""
