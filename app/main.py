"""
Point d'entrée de l'API backend.

Comment lancer ce serveur (depuis le dossier blowup-backend) :
    uvicorn app.main:app --reload

Puis ouvre dans ton navigateur : http://127.0.0.1:8000/docs
Tu verras une interface interactive générée automatiquement par FastAPI
qui liste toutes les routes disponibles. C'est très pratique pour tester
sans avoir besoin de l'app mobile.

Pour tester le flow TikTok complet (obligatoire car TikTok exige une vraie
URL publique), il faut que ton tunnel Cloudflare tourne en parallèle et que
la variable TIKTOK_REDIRECT_URI dans .env pointe vers cette URL publique.
"""

import asyncio
import base64
import hashlib
import hmac
import html as _html
import json
import math
import os
import re
import secrets
import tempfile
import threading
import time
import uuid
from collections import Counter
from html import escape as _esc_html
from datetime import datetime, timezone
from urllib.parse import quote
from pathlib import Path

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from langdetect import LangDetectException, detect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from pydantic import BaseModel

from app import errors, geo_pricing, login_code, monitoring, paywall, plans, ratelimit, saspay, stats, token_box
from app.db import get_supabase
from app.library_starter import get_starter_library
from app.style_guide import get_style_guide
from app.legal import render_legal
from app.translations import DEFAULT_LANG, LANG_FLAGS, LANG_NAMES, SUPPORTED_LANGS, niche_label, t

# Charge les variables du fichier .env (clés TikTok, redirect URI, etc.)
load_dotenv()

# Suivi des erreurs : actif seulement si SENTRY_DSN est défini (voir app/monitoring.py).
monitoring.init_monitoring()

TIKTOK_CLIENT_KEY = os.getenv("TIKTOK_CLIENT_KEY")
TIKTOK_CLIENT_SECRET = os.getenv("TIKTOK_CLIENT_SECRET")
TIKTOK_REDIRECT_URI = os.getenv("TIKTOK_REDIRECT_URI")
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

# Liens de l'écran Paramètres (onglet Profil). Liens des stores laissés vides
# tant que l'app n'est pas publiée : "Partager l'application" retombe alors sur
# l'adresse du site (voir CFG dans la page /app).
SITE_URL = os.getenv("SITE_URL", "https://wilapp.tech").rstrip("/")
APP_STORE_URL = os.getenv("APP_STORE_URL", "").strip()
PLAY_STORE_URL = os.getenv("PLAY_STORE_URL", "").strip()
WHATSAPP_URL = "https://wa.me/447446953451"  # même numéro que le pied de page de la landing
APP_VERSION = "1.0.0"
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite")
# Modèles de secours si le principal est saturé (503/429), séparés par des virgules ; vide = aucun secours.
GEMINI_FALLBACK_MODELS = [m.strip() for m in os.getenv("GEMINI_FALLBACK_MODELS", "gemini-3.5-flash-lite,gemini-3.5-flash").split(",") if m.strip()]

# Les "state" générés servent à vérifier que la réponse de TikTok
# correspond bien à une demande qu'on a nous-même initiée (protection
# anti-CSRF). Repli en mémoire tant que Supabase n'est pas configuré —
# voir _store_pending_state/_consume_pending_state. IMPORTANT : un state
# en mémoire seule ne survit pas à un redémarrage du serveur (redéploiement
# Render, veille du plan gratuit...), ce qui casse la connexion de tout
# utilisateur pile au milieu du flow OAuth à ce moment-là — d'où le passage
# par Supabase, comme pour _sessions.
_pending_states: set[str] = set()
PENDING_STATE_TTL_SECONDS = 10 * 60  # 10 minutes, largement suffisant pour un flow OAuth


def _store_pending_state(state: str) -> None:
    supabase = get_supabase()
    if supabase:
        try:
            supabase.table("pending_states").insert({"state": state}).execute()
            return
        except Exception as exc:  # base indisponible : la connexion TikTok ne doit pas tomber avec elle
            print(f"[auth] enregistrement du state impossible, repli mémoire : {exc!r}")
    _pending_states.add(state)


def _consume_pending_state(state: str) -> bool:
    """Vérifie qu'un state est valide (existant et pas trop vieux) ET le retire, en un seul geste."""
    if state in _pending_states:  # state gardé en mémoire (base indisponible au moment de la connexion)
        _pending_states.discard(state)
        return True
    supabase = get_supabase()
    if supabase:
        try:
            res = supabase.table("pending_states").select("*").eq("state", state).limit(1).execute()
            if not res.data:
                return False
            supabase.table("pending_states").delete().eq("state", state).execute()
            created_at = datetime.fromisoformat(res.data[0]["created_at"]).timestamp()
            return (time.time() - created_at) < PENDING_STATE_TTL_SECONDS
        except Exception as exc:
            print(f"[auth] lecture du state impossible : {exc!r}")
    return False

# Stocke temporairement les access_token après connexion, associés à un
# identifiant de session aléatoire. On ne transmet jamais l'access_token
# brut à l'app/au navigateur : seulement cet identifiant, plus sûr.
# Repli en mémoire (perdu si le serveur redémarre) tant que Supabase n'est
# pas configuré (SUPABASE_URL/SUPABASE_KEY absents) — voir _store_session
# et _get_session, qui basculent automatiquement sur Supabase quand c'est
# disponible.
_sessions: dict[str, dict] = {}
SESSION_MAX_AGE_SECONDS = 30 * 24 * 3600

# Connexion de l'app mobile : le lien de retour wilapp://callback ne transporte plus la session
# (une autre application installée pourrait déclarer le même schéma et l'intercepter), mais un
# CODE à usage unique valable 2 minutes. Il ne s'échange contre la session qu'avec le "verifier"
# secret que SEULE l'app d'origine connaît (son hash, le "challenge", est lié à la connexion),
# comme PKCE. Un code intercepté est donc inutilisable.
_APP_CHALLENGE_RE = re.compile(r"[A-Za-z0-9_-]{43}")
APP_CODE_TTL_SECONDS = 120
_app_codes: dict[str, dict] = {}


def _issue_app_code(session_id: str, challenge: str, profile: dict) -> str:
    now = time.time()
    for key in [k for k, v in _app_codes.items() if v["expires"] < now]:
        _app_codes.pop(key, None)
    code = secrets.token_urlsafe(24)
    _app_codes[code] = {
        "session_id": session_id, "challenge": challenge, "profile": profile,
        "expires": now + APP_CODE_TTL_SECONDS, "attempts": 0,
    }
    return code


def _store_session(session_id: str, access_token: str, open_id: str) -> None:
    supabase = get_supabase()
    if supabase:
        try:
            supabase.table("sessions").insert({
                "session_id": session_id,
                "access_token": token_box.encrypt_token(access_token),  # chiffré au repos (voir token_box.py)
                "open_id": open_id,
            }).execute()
            return
        except Exception as exc:  # base indisponible : la session reste en mémoire (perdue si le serveur redémarre)
            print(f"[auth] enregistrement de la session impossible, repli mémoire : {exc!r}")
    _sessions[session_id] = {"access_token": access_token, "open_id": open_id}


def _get_session(session_id: str) -> dict | None:
    if session_id in _sessions:  # session gardée en mémoire (base indisponible au moment de la connexion)
        return _sessions[session_id]
    supabase = get_supabase()
    if supabase:
        try:
            res = supabase.table("sessions").select("*").eq("session_id", session_id).limit(1).execute()
        except Exception as exc:
            print(f"[auth] lecture de la session impossible : {exc!r}")
            return None
        if not res.data:
            return None
        try:  # une session n'est pas éternelle (les jetons TikTok expirent de toute façon en 24 h)
            created = datetime.fromisoformat(res.data[0]["created_at"]).timestamp()
            if time.time() - created > SESSION_MAX_AGE_SECONDS:
                return None
        except (KeyError, ValueError, TypeError):
            pass
        row = dict(res.data[0])
        token = token_box.decrypt_token(row["access_token"])
        if token is None:  # jeton illisible (clé changée) : la session est à refaire
            return None
        row["access_token"] = token
        return row
    return None


def _save_account_snapshot(
    open_id: str,
    username: str,
    niche_category: str | None,
    lang: str,
    stats: dict,
) -> None:
    """
    Enregistre un snapshot des stats du compte à l'instant de cette
    analyse (une ligne par analyse), pour construire un historique dans le
    temps — nécessaire pour le futur diagnostic de plateau et le rapport
    de progression mensuel. Sans effet si Supabase n'est pas configuré
    (pas de repli en mémoire : un historique volatile n'a aucune valeur).
    Échec silencieux : ne doit jamais faire échouer l'analyse elle-même.
    """
    supabase = get_supabase()
    if not supabase:
        return
    try:
        supabase.table("account_snapshots").insert({
            "open_id": open_id,
            "username": username,
            "niche_category": niche_category,
            "lang": lang,
            "total_videos_analyzed": stats.get("total_videos_analyzed"),
            "average_engagement_rate": stats.get("average_engagement_rate"),
            "viral_percentage": stats.get("viral_percentage"),
            "viral_count": stats.get("viral_count"),
            "non_viral_count": stats.get("non_viral_count"),
        }).execute()
    except Exception:
        pass

# Liste de scopes supplémentaires à demander, en plus des scopes de base
# déjà approuvés en Production. Configurable via variable d'environnement
# pour ne JAMAIS casser la Production tant que TikTok n'a pas approuvé ces
# scopes : on l'active uniquement temporairement en Sandbox pour tester.
# Exemple de valeur : "video.list,user.info.stats"
EXTRA_SCOPES = os.getenv("TIKTOK_EXTRA_SCOPES", "").strip()

# Cache des hashtags/idées tendance par catégorie de niche + langue
# (recherche web coûteuse, donc on ne la relance qu'une fois par
# catégorie+langue par jour, pas à chaque analyse de compte).
# Clé = "{niche_category}:{lang}", valeur = {"hashtags": [...], "cached_at": timestamp}.
# On catégorise sur NICHE_CATEGORIES (liste fermée) plutôt que sur le texte
# libre "niche" généré par Claude, qui varie légèrement à chaque appel et
# cassait le cache (deux analyses du même compte donnaient rarement
# exactement la même phrase, donc quasiment jamais de cache hit).
_trending_hashtags_cache: dict[str, dict] = {}
TRENDING_CACHE_TTL_SECONDS = 24 * 60 * 60  # 24h

# Liste fermée de catégories de niche. Claude doit choisir EXACTEMENT une
# valeur de cette liste (en plus du champ "niche" en texte libre, gardé
# pour l'affichage), pour que la clé de cache des tendances soit stable
# d'une analyse à l'autre.
NICHE_CATEGORIES = [
    "Beauté & Skincare",
    "Mode & Style",
    "Fitness & Sport",
    "Cuisine & Nutrition",
    "Voyage",
    "Humour & Divertissement",
    "Musique & Danse",
    "Gaming & Tech",
    "Business & Finance",
    "Développement personnel",
    "Éducation & Culture générale",
    "Lifestyle & Vlog quotidien",
    "Parentalité & Famille",
    "Art & Créativité",
    "Animaux",
    "Santé & Bien-être",
    "Autre",
]

# Un emoji par catégorie, purement décoratif (choix visuel des boutons du
# mini-questionnaire sur /tools/analyze-video) — n'affecte jamais le
# contenu envoyé à l'IA, seulement l'affichage du bouton.
NICHE_EMOJIS = {
    "Beauté & Skincare": "💄",
    "Mode & Style": "👗",
    "Fitness & Sport": "🏋️",
    "Cuisine & Nutrition": "🍳",
    "Voyage": "✈️",
    "Humour & Divertissement": "😂",
    "Musique & Danse": "🎵",
    "Gaming & Tech": "🎮",
    "Business & Finance": "💼",
    "Développement personnel": "🌱",
    "Éducation & Culture générale": "📚",
    "Lifestyle & Vlog quotidien": "📱",
    "Parentalité & Famille": "👨‍👩‍👧",
    "Art & Créativité": "🎨",
    "Animaux": "🐾",
    "Santé & Bien-être": "🧘",
    "Autre": "✨",
}


def _detect_language(bio: str, titles: list[str]) -> str:
    """
    Détecte la langue probable du compte à partir de la bio et des titres
    de vidéos récentes, pour adapter la langue des hashtags/idées tendance
    ET pour affiner la clé de cache (une même catégorie de niche a des
    tendances différentes en français et en anglais, par exemple).
    Retombe sur "fr" (langue par défaut de l'app) si le texte est trop
    court pour une détection fiable, ou si langdetect échoue.
    """
    text = " ".join([bio] + list(titles)).strip()
    if len(text) < 10:
        return "fr"
    try:
        return detect(text)
    except LangDetectException:
        return "fr"


async def _guard_ai(request: Request, bucket: str = "ai") -> None:
    """Limite par IP (plus stricte pour un non-abonné) + plafond global journalier, avant tout appel d'IA payant."""
    entitlement = await paywall.get_entitlement(request)
    ratelimit.check(request, bucket, ratelimit.ai_limit(entitlement["subscribed"]))
    ratelimit.charge_daily()


# Documentation interactive (/docs, /redoc, /openapi.json) fermée en production : inutile de
# donner à un attaquant la carte de toutes nos routes. ENABLE_DOCS=1 pour la rouvrir en local.
_DOCS_ON = os.getenv("ENABLE_DOCS", "").strip().lower() in ("1", "true", "yes", "on")
app = FastAPI(
    title="Wil App Backend",
    version="0.1.0",
    docs_url="/docs" if _DOCS_ON else None,
    redoc_url="/redoc" if _DOCS_ON else None,
    openapi_url="/openapi.json" if _DOCS_ON else None,
)
app.include_router(paywall.router)
app.include_router(saspay.router)
app.include_router(login_code.router)

# CORS = permet à l'app Flutter (qui tournera sur une autre adresse)
# de communiquer avec ce backend sans être bloquée par le navigateur/OS.
# En développement on autorise tout ("*"), on restreindra plus tard.
# Origines autorisées : notre propre site (+ localhost pour le développement). L'app mobile native
# n'est pas concernée par CORS. CORS_ORIGINS="a,b" pour en ajouter (ex. une version web de l'app).
_CORS_ORIGINS = [SITE_URL, "https://wilapp.tech", "https://www.wilapp.tech", "http://localhost:8000", "http://127.0.0.1:8000"]
_CORS_ORIGINS += [o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=sorted(set(_CORS_ORIGINS)),
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-Session-Id"],
)


def _error_response(request: Request, status: int, detail, headers=None):
    """
    Réponse d'erreur propre : JSON {detail, error_code} pour les appels des pages, vraie page HTML (traduite)
    pour une navigation dans le navigateur (retour TikTok, etc.). Le détail technique va dans les journaux.
    """
    payload = errors.public_payload(status, detail)
    if status >= 500 or payload["error_code"] in ("service_unavailable", "busy", "ai_invalid"):
        print(f"[erreur {status}] {request.method} {request.url.path} : {str(detail)[:300]}")
    wants_page = "text/html" in request.headers.get("accept", "") and not request.url.path.startswith("/api/")
    if wants_page:
        lang = _detect_ui_lang(request)
        message = t(lang, "err_" + payload["error_code"]) if payload["error_code"] not in ("quota_used", "subscription_required") else t(lang, "pw_feature_sub")
        message = message.replace("{max}", str(payload.get("max", "")))
        page = f"""<!DOCTYPE html><html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Wil App</title><style>@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap'); body{{font-family:Inter,system-ui,sans-serif;max-width:440px;margin:90px auto;padding:0 20px;text-align:center;color:#0F172A}}
p{{line-height:1.5;color:#475569}}.btn{{display:inline-block;margin-top:14px;padding:14px 22px;border-radius:12px;background:#2563EB;color:#fff;font-weight:700;text-decoration:none}}
.btn:hover{{background:#7C3AED}}</style></head><body><div style="font-size:44px">😕</div><h1 style="font-size:22px">Wil App</h1>
<p>{_esc_html(message)}</p><a class="btn" href="/app">{_esc_html(t(lang, "back_home"))}</a></body></html>"""
        return HTMLResponse(page, status_code=status, headers=headers)
    return JSONResponse(payload, status_code=status, headers=headers)


@app.exception_handler(StarletteHTTPException)
async def _http_exception_handler(request: Request, exc: StarletteHTTPException):
    if exc.status_code >= 500:  # erreur 5xx renvoyée volontairement (IA indisponible, etc.) : à signaler aussi
        monitoring.capture_message(f"HTTP {exc.status_code}: {str(exc.detail)[:200]}", path=request.url.path, status=exc.status_code)
    return _error_response(request, exc.status_code, exc.detail, getattr(exc, "headers", None))


@app.exception_handler(RequestValidationError)
async def _validation_exception_handler(request: Request, exc: RequestValidationError):
    return _error_response(request, 422, "requête invalide")


@app.exception_handler(Exception)
async def _unexpected_exception_handler(request: Request, exc: Exception):
    monitoring.capture_exception(exc, path=request.url.path)
    return _error_response(request, 500, f"{type(exc).__name__}: {exc}")


@app.get("/internal/monitoring-test", include_in_schema=False)
async def monitoring_test(request: Request):
    """
    Provoque volontairement une erreur pour vérifier que l'alerte arrive bien. Désactivé (404) tant que la variable
    MONITORING_TEST_TOKEN n'est pas définie ; sinon il faut envoyer ce secret dans l'en-tête X-Monitoring-Token.
    """
    expected = os.getenv("MONITORING_TEST_TOKEN", "").strip()
    given = request.headers.get("x-monitoring-token", "")
    if not expected or not hmac.compare_digest(expected.encode(), given.encode()):
        raise HTTPException(status_code=404, detail="Introuvable.")
    raise RuntimeError("Test volontaire du suivi des erreurs (ignorer)")


@app.get("/internal/stats", response_class=HTMLResponse, include_in_schema=False)
def stats_page(key: str = "", days: int = 30):
    """Statistiques de visites (anonymes, sans cookie). Réservé : exige la clé STATS_KEY, sinon la page n'existe pas."""
    expected = os.getenv("STATS_KEY", "").strip()
    if not expected or not hmac.compare_digest(expected.encode(), key.encode()):
        raise HTTPException(status_code=404, detail="Introuvable.")
    days = min(max(days, 1), 180)
    return HTMLResponse(
        content=stats.render_page(stats.load(days), days, key),
        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow"},
    )


@app.middleware("http")
async def security_headers(request: Request, call_next):
    """En-têtes de sécurité sur toutes les réponses (anti-clickjacking, anti-sniffing, HTTPS forcé)."""
    geo_pricing.set_country(geo_pricing.country_of(request.headers))  # prix du pays : lu par plan_prices()
    response = await call_next(request)
    stats.record_request(
        request, response.status_code, response.headers.get("content-type", ""), geo_pricing.country_of(request.headers)
    )
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
    if request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    return response

# Sert les fichiers statiques (captures d'écran de témoignages, etc.)
# depuis app/static/ — ex. app/static/testimonials/1.png devient
# accessible sur /static/testimonials/1.png.
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")


_SITEMAP_PATHS = ["/", "/pricing", "/services", "/about", "/contact", "/terms", "/privacy"]


@app.get("/robots.txt", include_in_schema=False)
def robots_txt():
    """Consignes aux moteurs de recherche : pages publiques indexables, espace connecté et API exclus."""
    body = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/\n"
        "Disallow: /app\n"
        "Disallow: /auth/\n"
        "Disallow: /subscribe\n"
        "Disallow: /report/\n"
        "Disallow: /tools/\n"
        "Disallow: /onboarding\n"
        "Disallow: /internal/\n"
        f"\nSitemap: {SITE_URL}/sitemap.xml\n"
    )
    return PlainTextResponse(body)


@app.get("/sitemap.xml", include_in_schema=False)
def sitemap_xml():
    """Plan du site : les pages publiques, pour que Google les découvre."""
    urls = "".join(f"<url><loc>{SITE_URL}{path}</loc></url>" for path in _SITEMAP_PATHS)
    xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>'
    return Response(content=xml, media_type="application/xml")


@app.get("/favicon.ico")
def favicon():
    """
    Sert le favicon (icône affichée dans l'onglet du navigateur).
    Le fichier favicon.ico doit se trouver dans le dossier app/,
    au même niveau que ce fichier main.py.
    """
    favicon_path = Path(__file__).parent / "favicon.ico"
    return FileResponse(favicon_path)


UI_LANG_COOKIE = "wil_lang"


def _detect_ui_lang(request: Request) -> str:
    """
    Détermine la langue d'interface à utiliser : priorité au choix
    explicite de l'utilisateur (cookie posé par /set-language), sinon
    déduite de l'en-tête Accept-Language envoyé par le navigateur/
    téléphone du visiteur, sinon repli sur le français.
    """
    cookie_lang = request.cookies.get(UI_LANG_COOKIE)
    if cookie_lang in SUPPORTED_LANGS:
        return cookie_lang

    accept_language = request.headers.get("accept-language", "")
    for part in accept_language.split(","):
        code = part.split(";")[0].strip().lower()[:2]
        if code in SUPPORTED_LANGS:
            return code

    return DEFAULT_LANG


def _language_menu_html(current_lang: str, current_path: str) -> str:
    """
    Génère le menu déroulant "Langue" (accordéon natif <details>, sans
    JS) réutilisé sur toutes les pages publiques.
    """
    from urllib.parse import quote

    next_enc = quote(current_path, safe="")
    options = "".join(
        f'<a href="/set-language?lang={code}&to={next_enc}" '
        f'class="block px-4 py-2 text-sm hover:bg-slate-50 whitespace-nowrap '
        f'{"font-semibold text-blue-600" if code == current_lang else "text-slate-600"}">'
        f"{LANG_FLAGS[code]} {LANG_NAMES[code]}</a>"
        for code in SUPPORTED_LANGS
    )
    return f"""
          <details class="relative">
            <summary class="list-none cursor-pointer flex items-center gap-1 hover:text-slate-900">
              {LANG_FLAGS[current_lang]} {t(current_lang, "nav_language")}
            </summary>
            <div class="absolute right-0 mt-2 min-w-[9rem] bg-white border border-slate-200 rounded-xl shadow-lg py-2 z-20">
              {options}
            </div>
          </details>
    """


@app.get("/set-language")
def set_language(lang: str, to: str = "/"):
    """
    Enregistre le choix explicite de langue de l'utilisateur dans un
    cookie longue durée (1 an), puis le redirige vers la page d'où il
    vient. Cette langue devient ensuite la langue de l'interface ET
    celle utilisée par l'IA pour rédiger les rapports d'analyse.
    """
    if lang not in SUPPORTED_LANGS:
        lang = DEFAULT_LANG
    to = paywall.safe_return_path(to, "/")  # jamais une URL externe (//evil.com refusé)
    response = RedirectResponse(to)
    response.set_cookie(UI_LANG_COOKIE, lang, max_age=60 * 60 * 24 * 365, samesite="lax")
    return response


@app.head("/")
def home_head():
    """
    Réponse explicite aux requêtes HEAD sur la page d'accueil (utilisées
    par les outils de monitoring comme UptimeRobot pour vérifier que le
    site répond, sans télécharger tout le contenu). FastAPI gère déjà ça
    automatiquement pour les routes GET en théorie — cette route explicite
    est une sécurité supplémentaire au cas où un problème surviendrait
    entre notre code et l'infrastructure d'hébergement.
    """
    return


def _pricing_cards_html(tt, return_to: str = "/app") -> str:
    """
    Grille des tarifs (Gratuit + Découverte + Pro + Élite) avec bascule mensuel / annuel, aux prix du pays du visiteur.
    Partagée par la section « Tarifs » de la page d'accueil et par la page /pricing.
    """
    prices = paywall.plan_prices()
    pct = prices["savePct"]
    names = {"discovery": tt("plan_disc_name"), "pro": tt("plan_pro_name"), "elite": tt("plan_elite_name")}
    feats = {
        "discovery": [tt(f"plan_disc_f{i}") for i in range(1, 9)],
        "pro": [tt("plan_includes_disc")] + [tt(f"plan_pro_f{i}") for i in range(1, 5)],
        "elite": [tt("plan_includes_pro")] + [tt(f"plan_elite_f{i}") for i in range(1, 4)],
    }

    def href(level: str, period: str) -> str:
        base = "/subscribe/mobile" if prices["mobile"] else "/subscribe"
        return _esc_html(f"{base}?to={quote(return_to, safe='')}&plan={period}&level={level}")

    def li(text: str, head: bool = False) -> str:
        if head:
            return f'<li class="font-bold text-slate-900 mb-2">{_esc_html(text)}</li>'
        return f'<li class="relative pl-5 mb-2"><span class="absolute left-0 text-green-600 font-bold">✓</span>{_esc_html(text)}</li>'

    free_card = f"""
      <div class="relative flex flex-col bg-white border border-violet-300 rounded-2xl p-5 pt-6">
        <h3 class="font-bold text-lg text-center">{_esc_html(tt("plan_free_name"))}</h3>
        <div class="text-3xl font-bold text-center text-blue-600 mt-2">{_esc_html(tt("plan_free_price"))}</div>
        <p class="text-center text-xs font-bold text-slate-400 mt-1 mb-4">&nbsp;</p>
        <ul class="text-[13px] leading-snug text-slate-700 mb-5 flex-1">{li(tt("plan_free_f1"))}{li(tt("plan_free_f2"))}</ul>
        <a href="{_esc_html(return_to)}" class="block text-center px-3 py-3 rounded-xl bg-slate-100 text-slate-800 font-bold text-sm hover:bg-slate-200 transition">{_esc_html(tt("plan_free_cta"))}</a>
      </div>"""
    cards = free_card
    for lv in prices["levels"]:
        key = lv["key"]
        best = key == "pro"
        border = "border-2 border-violet-600 shadow-lg shadow-violet-200" if best else "border border-violet-300"
        badge = (f'<span class="absolute -top-3 left-1/2 -translate-x-1/2 bg-violet-600 text-white text-[11px] font-bold px-3 py-1 rounded-full whitespace-nowrap">'
                 f'{_esc_html(tt("plan_popular"))}</span>') if best else ""
        items = "".join(li(f, head=(i == 0 and key != "discovery")) for i, f in enumerate(feats[key]))
        credits_line = tt("plan_credits").replace("{n}", str(lv["credits"]))
        cta = tt("plan_cta").replace("{name}", names[key])
        cards += f"""
      <div class="wil-plan relative flex flex-col bg-white {border} rounded-2xl p-5 pt-6" data-m="{_esc_html(lv['monthly'])}" data-y="{_esc_html(lv['yearly'])}" data-ym="{_esc_html(lv['yearlyPerMonth'])}">
        {badge}
        <h3 class="font-bold text-lg text-center">{_esc_html(names[key])}</h3>
        <div class="text-3xl font-bold text-center text-blue-600 mt-2"><span class="wil-price">{_esc_html(lv['monthly'])}</span><span class="wil-per text-sm font-semibold text-slate-400"> {_esc_html(tt("plan_per_month"))}</span></div>
        <p class="wil-equiv text-center text-xs font-bold text-green-600 min-h-[1rem] mt-1 mb-1">&nbsp;</p>
        <p class="text-center text-sm font-extrabold text-violet-700 mb-4">{_esc_html(credits_line)}</p>
        <ul class="text-[13px] leading-snug text-slate-700 mb-5 flex-1">{items}</ul>
        <a class="wil-cta block text-center px-3 py-3 rounded-xl bg-blue-600 text-white font-bold text-sm hover:bg-blue-700 transition" data-hm="{href(key, 'monthly')}" data-hy="{href(key, 'yearly')}" href="{href(key, 'monthly')}">{_esc_html(cta)}</a>
      </div>"""
    cost_note = tt("plan_credit_note").format(**plans.cost_note_values())
    geo_note = f'<p class="text-center text-xs text-slate-500 mt-4">{_esc_html(tt("pw_geo_note"))}</p>' if prices["tier"] > 1 else ""
    labels = json.dumps({"month": tt("plan_per_month"), "year": tt("plan_per_year"), "equiv": tt("plan_equiv")}, ensure_ascii=False).replace("</", "<\\/")
    return f"""
      <div id="wil-pricing" class="max-w-6xl mx-auto">
        <div class="flex justify-center gap-2 mb-8">
          <button type="button" data-p="monthly" class="wil-tog px-5 py-2 rounded-full text-sm font-bold border-2 border-violet-600 bg-violet-600 text-white">{_esc_html(tt("plan_toggle_monthly"))}</button>
          <button type="button" data-p="yearly" class="wil-tog px-5 py-2 rounded-full text-sm font-bold border-2 border-violet-300 bg-white text-slate-600">{_esc_html(tt("plan_toggle_yearly"))} <span class="wil-badge text-green-600">{_esc_html(tt("plan_yearly_badge").replace("{pct}", str(pct)))}</span></button>
        </div>
        <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4 sm:gap-5 items-stretch">{cards}
        </div>
        <p class="text-center text-xs text-slate-500 mt-6">{_esc_html(cost_note)}</p>
        {geo_note}
        <p class="text-center text-xs text-slate-400 mt-2">{_esc_html(tt("pw_cancel_anytime"))}</p>
      </div>
      <script>
      (function () {{
        var L = {labels};
        var root = document.getElementById('wil-pricing');
        if (!root) return;
        function setPeriod(p) {{
          var yearly = p === 'yearly';
          root.querySelectorAll('.wil-tog').forEach(function (b) {{
            var on = b.getAttribute('data-p') === p;
            b.className = 'wil-tog px-5 py-2 rounded-full text-sm font-bold border-2 ' + (on ? 'border-violet-600 bg-violet-600 text-white' : 'border-violet-300 bg-white text-slate-600');
            var badge = b.querySelector('.wil-badge');
            if (badge) {{ badge.className = 'wil-badge ' + (on ? 'text-green-200' : 'text-green-600'); }}
          }});
          root.querySelectorAll('.wil-plan').forEach(function (c) {{
            c.querySelector('.wil-price').textContent = c.getAttribute(yearly ? 'data-y' : 'data-m');
            c.querySelector('.wil-per').textContent = ' ' + (yearly ? L.year : L.month);
            c.querySelector('.wil-equiv').textContent = yearly ? L.equiv.replace('{{price}}', c.getAttribute('data-ym')) : '\u00a0';
            var a = c.querySelector('.wil-cta');
            a.setAttribute('href', a.getAttribute(yearly ? 'data-hy' : 'data-hm'));
          }});
        }}
        root.querySelectorAll('.wil-tog').forEach(function (b) {{ b.addEventListener('click', function () {{ setPeriod(b.getAttribute('data-p')); }}); }});
      }})();
      </script>"""


@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    """
    Page d'accueil présentant le service en détail : fonctionnalités,
    tarifs, fonctionnement, et liens légaux visibles directement, sans
    menu ni connexion requise (exigence explicite de TikTok).

    Traduite en 6 langues (fr/en/de/es/pt/it) — voir app/translations.py.
    La langue est déterminée par _detect_ui_lang (cookie explicite, sinon
    Accept-Language du navigateur/téléphone, sinon français par défaut).
    """
    lang = _detect_ui_lang(request)
    tt = lambda key: t(lang, key)  # noqa: E731
    lang_menu = _language_menu_html(lang, "/")

    # Témoignages : faux avis pour le lancement (aucun vrai utilisateur
    # cité), à remplacer par de vrais témoignages dès qu'ils existent —
    # inspirés dans leur présentation (défilement horizontal en continu)
    # d'une page d'accueil concurrente vue par l'utilisateur, mais avec
    # un contenu qui reflète les vraies fonctionnalités de Wil App.
    #
    # Les témoignages 1 à 7 sont accompagnés d'une capture d'écran TikTok
    # Studio (vues, engagement, récompenses de créateurs) choisie par
    # l'utilisateur comme "preuve de résultat" — décision explicite de sa
    # part après qu'on l'ait prévenu que ces captures ne montrent pas
    # Wil App et ne prouvent pas de lien de cause à effet réel avec
    # l'app. Les témoignages suivants (8+) restent uniquement textuels.
    TESTIMONIAL_PROOF_IMAGE_COUNT = 7
    TESTIMONIAL_TOTAL_COUNT = 13
    _TESTIMONIAL_GRADIENTS = [
        "from-blue-600 to-sky-400",
        "from-purple-500 to-pink-400",
        "from-emerald-500 to-teal-400",
        "from-orange-500 to-amber-400",
        "from-rose-500 to-red-400",
        "from-indigo-500 to-blue-400",
    ]

    def testimonial_card(i: int) -> str:
        gradient = _TESTIMONIAL_GRADIENTS[(i - 1) % len(_TESTIMONIAL_GRADIENTS)]
        name = tt(f"testimonial_{i}_name")
        image_html = (
            f'<img src="/static/testimonials/{i}.png" alt="" class="w-full h-28 sm:h-40 object-cover object-top" loading="lazy" />'
            if i <= TESTIMONIAL_PROOF_IMAGE_COUNT
            else ""
        )
        return f'''<div class="testimonial-card bg-violet-300 border border-violet-400 rounded-2xl overflow-hidden">
              {image_html}
              <div class="p-4 sm:p-6">
                <p class="text-xs sm:text-sm text-slate-800 leading-relaxed mb-3 sm:mb-4">"{tt(f"testimonial_{i}_quote")}"</p>
                <div class="flex items-center gap-2 sm:gap-3">
                  <div class="w-8 h-8 sm:w-10 sm:h-10 rounded-full bg-gradient-to-br {gradient} flex items-center justify-center text-white font-bold text-xs sm:text-sm flex-shrink-0">{name[0]}</div>
                  <div>
                    <p class="font-semibold text-xs sm:text-sm text-slate-900">{name}</p>
                    <p class="text-[11px] sm:text-xs text-slate-700">{tt(f"testimonial_{i}_role")}</p>
                  </div>
                </div>
              </div>
            </div>'''

    testimonial_cards_html = "".join(testimonial_card(i) for i in list(range(1, TESTIMONIAL_TOTAL_COUNT + 1)) * 2)

    return f"""
    <html lang="{lang}">
      <head>
        <meta charset="utf-8">
        <title>{_html.escape(tt("seo_title"))}</title>
        <meta name="description" content="{_html.escape(tt("seo_desc"), quote=True)}">
        <link rel="canonical" href="{SITE_URL}/">
        <meta property="og:type" content="website">
        <meta property="og:site_name" content="Wil App">
        <meta property="og:title" content="{_html.escape(tt("seo_title"), quote=True)}">
        <meta property="og:description" content="{_html.escape(tt("seo_desc"), quote=True)}">
        <meta property="og:url" content="{SITE_URL}/">
        <meta property="og:image" content="{SITE_URL}/static/logo-mark.png">
        <link rel="icon" type="image/x-icon" href="/favicon.ico?v=2">
        <link rel="icon" type="image/png" sizes="192x192" href="/static/favicon-192.png?v=2">
        <link rel="apple-touch-icon" href="/static/favicon-192.png?v=2">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <link rel="preconnect" href="https://fonts.googleapis.com">
        <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
        <script src="https://cdn.tailwindcss.com"></script>
        <script>
          tailwind.config = {{ theme: {{ extend: {{ fontFamily: {{ sans: ['Inter', 'system-ui', 'sans-serif'] }} }} }} }};
        </script>
        <script src="https://cdnjs.cloudflare.com/ajax/libs/three.js/r128/three.min.js" defer></script>
        <script src="/static/hero3d.js" defer></script>
        <style>
          html {{ overflow-x: hidden; }}
          body {{ font-family: 'Inter', system-ui, sans-serif; -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale; }}
          {_VIOLET_BUTTONS_CSS}
          #hero-3d {{ opacity: 0; transition: opacity 1.2s ease; }}
          #hero-3d.ready {{ opacity: 1; }}
          .reveal {{ opacity: 0; transform: translateY(28px); transition: opacity 0.7s ease, transform 0.7s ease; }}
          .reveal.is-visible {{ opacity: 1; transform: translateY(0); }}
          @media (prefers-reduced-motion: reduce) {{
            .reveal {{ opacity: 1; transform: none; transition: none; }}
          }}
          .testimonial-track {{ display: flex; gap: 1rem; overflow-x: auto; scroll-behavior: smooth; -webkit-overflow-scrolling: touch; scrollbar-width: none; padding: 0 0.25rem; }}
          .testimonial-track::-webkit-scrollbar {{ display: none; }}
          .testimonial-card {{ flex-shrink: 0; width: 200px; }}
          @media (min-width: 640px) {{
            .testimonial-card {{ width: 260px; }}
          }}
        </style>
      </head>
      <body class="bg-white text-slate-900 antialiased overflow-x-hidden">

        <div class="relative overflow-hidden" style="background: radial-gradient(ellipse at 50% 0%, #4C1D95 0%, #0D0A18 62%);">
          <canvas id="hero-3d" class="absolute inset-0 w-full h-full" aria-hidden="true"></canvas>
          <div class="pointer-events-none absolute inset-0" style="background: radial-gradient(ellipse at center, rgba(13,10,24,0.66) 0%, rgba(13,10,24,0.28) 55%, rgba(13,10,24,0.5) 100%);"></div>

          <nav class="flex items-center justify-between max-w-6xl mx-auto px-6 py-5 relative z-10">
            <div class="flex items-center gap-2">
              <img src="/static/logo-mark.png" alt="" width="36" height="36" class="w-9 h-9 rounded-full">
              <span class="font-bold text-lg text-white">Wil App</span>
            </div>
            <div class="hidden md:flex items-center gap-8 text-sm font-medium text-slate-200">
              <a href="/services" class="hover:text-white">{tt("nav_services")}</a>
              <a href="#how-it-works" class="hover:text-white">{tt("nav_how_it_works")}</a>
              <a href="#pricing" class="hover:text-white">{tt("nav_pricing")}</a>
              {lang_menu}
            </div>
            <div class="flex items-center gap-2">
              <details class="md:hidden relative">
                <summary class="list-none cursor-pointer p-2 -mr-1 text-white">
                  <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" class="w-6 h-6">
                    <path stroke-linecap="round" stroke-linejoin="round" d="M3.75 6.75h16.5M3.75 12h16.5M3.75 17.25h16.5" />
                  </svg>
                </summary>
                <div class="fixed right-4 top-20 w-56 bg-white border border-slate-200 rounded-xl shadow-lg py-2 z-30 text-sm font-medium text-slate-600">
                  <a href="/services" class="block px-4 py-2 hover:bg-slate-50 hover:text-slate-900">{tt("nav_services")}</a>
                  <a href="#how-it-works" class="block px-4 py-2 hover:bg-slate-50 hover:text-slate-900">{tt("nav_how_it_works")}</a>
                  <a href="#pricing" class="block px-4 py-2 hover:bg-slate-50 hover:text-slate-900">{tt("nav_pricing")}</a>
                  <div class="border-t border-slate-100 mt-2 pt-2">
                    {lang_menu}
                  </div>
                </div>
              </details>
              <a href="/app" class="px-4 py-2 rounded-lg bg-blue-600 text-white text-sm font-semibold hover:bg-blue-700 transition">{tt("nav_login")}</a>
            </div>
          </nav>

          <header class="relative z-10 max-w-3xl mx-auto text-center px-6 pt-16 pb-16 sm:pt-24 sm:pb-24">
            <div class="inline-block px-4 py-1.5 rounded-full bg-white/10 border border-white/20 text-sky-200 text-xs font-semibold mb-6">
              {tt("hero_badge")}
            </div>
            <h1 class="text-3xl sm:text-5xl font-bold tracking-tight leading-tight mb-5 text-white">
              {tt("hero_title_1")}<span class="italic bg-gradient-to-r from-sky-300 to-blue-400 bg-clip-text text-transparent" style="padding-right:.15em;-webkit-box-decoration-break:clone;box-decoration-break:clone">{tt("hero_title_2")}</span>
            </h1>
            <p class="text-sm sm:text-lg text-slate-300 mb-10 leading-relaxed">
              {tt("hero_subtitle")}
            </p>
            <div class="flex flex-col items-center gap-3">
              <a href="/app"
                 class="inline-flex w-full max-w-xs sm:w-auto sm:max-w-none whitespace-nowrap items-center justify-center px-8 py-3 sm:px-20 sm:py-5 rounded-xl bg-blue-600 text-white text-base sm:text-2xl font-bold shadow-lg shadow-blue-600/30 hover:bg-violet-600 hover:-translate-y-0.5 hover:shadow-violet-500/50 transition-all duration-200">
                {tt("hero_cta_start")}
              </a>
              <p class="text-xs text-slate-400">{tt("trust_line")}</p>
            </div>
          </header>
        </div>

        <div class="max-w-5xl mx-auto px-6">

          <section id="how-it-works" class="pt-12 pb-10 sm:pt-16 sm:pb-20">
            <h2 class="text-2xl sm:text-3xl font-bold text-center mb-14">{tt("hiw_title")}</h2>
            <div class="grid sm:grid-cols-3 gap-3 sm:gap-6">
              <div class="reveal bg-violet-300 border border-violet-400 rounded-2xl p-4 sm:p-7" style="transition-delay:0s">
                <div class="w-11 h-11 sm:w-16 sm:h-16 rounded-full bg-blue-700 text-white flex items-center justify-center mb-3 sm:mb-4">
                  <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" class="w-5 h-5 sm:w-8 sm:h-8">
                    <path stroke-linecap="round" stroke-linejoin="round" d="M15.75 9V5.25A2.25 2.25 0 0013.5 3h-6a2.25 2.25 0 00-2.25 2.25v13.5A2.25 2.25 0 007.5 21h6a2.25 2.25 0 002.25-2.25V15M12 9l3 3m0 0l-3 3m3-3H3" />
                  </svg>
                </div>
                <h3 class="font-bold text-base mb-2">{tt("hiw_1_title")}</h3>
                <p class="text-slate-800 text-sm leading-relaxed">{tt("hiw_1_desc")}</p>
              </div>
              <div class="reveal bg-violet-300 border border-violet-400 rounded-2xl p-4 sm:p-7" style="transition-delay:0.12s">
                <div class="w-11 h-11 sm:w-16 sm:h-16 rounded-full bg-blue-700 text-white flex items-center justify-center mb-3 sm:mb-4">
                  <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" class="w-5 h-5 sm:w-8 sm:h-8">
                    <path stroke-linecap="round" stroke-linejoin="round" d="M15.75 10.5l4.72-4.72a.75.75 0 011.28.53v11.38a.75.75 0 01-1.28.53l-4.72-4.72M4.5 18.75h9a2.25 2.25 0 002.25-2.25v-9a2.25 2.25 0 00-2.25-2.25h-9A2.25 2.25 0 002.25 7.5v9a2.25 2.25 0 002.25 2.25z" />
                  </svg>
                </div>
                <h3 class="font-bold text-base mb-2">{tt("hiw_2_title")}</h3>
                <p class="text-slate-800 text-sm leading-relaxed">{tt("hiw_2_desc")}</p>
              </div>
              <div class="reveal bg-violet-300 border border-violet-400 rounded-2xl p-4 sm:p-7" style="transition-delay:0.24s">
                <div class="w-11 h-11 sm:w-16 sm:h-16 rounded-full bg-blue-700 text-white flex items-center justify-center mb-3 sm:mb-4">
                  <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" class="w-5 h-5 sm:w-8 sm:h-8">
                    <path stroke-linecap="round" stroke-linejoin="round" d="M19.5 14.25v-2.625a3.375 3.375 0 00-3.375-3.375h-1.5A1.125 1.125 0 0113.5 7.125v-1.5a3.375 3.375 0 00-3.375-3.375H8.25m0 12.75h7.5m-7.5 3H12M10.5 2.25H5.625c-.621 0-1.125.504-1.125 1.125v17.25c0 .621.504 1.125 1.125 1.125h12.75c.621 0 1.125-.504 1.125-1.125V11.25a9 9 0 00-9-9z" />
                  </svg>
                </div>
                <h3 class="font-bold text-base mb-2">{tt("hiw_3_title")}</h3>
                <p class="text-slate-800 text-sm leading-relaxed">{tt("hiw_3_desc")}</p>
              </div>
            </div>
          </section>

          <section id="results" class="py-10 sm:py-20 border-t border-slate-100">
            <h2 class="text-2xl sm:text-3xl font-bold text-center mb-2">{tt("results_title")}</h2>
            <p class="text-sm sm:text-base text-slate-500 text-center mb-10 sm:mb-14">{tt("results_subtitle")}</p>
          </section>
          <div class="relative w-screen left-1/2 -translate-x-1/2 py-2 -mt-10 sm:-mt-14 mb-10 sm:mb-20">
            <button onclick="scrollTestimonials(-1)" aria-label="{tt("results_prev")}" type="button"
                    class="absolute left-2 sm:left-6 top-1/2 -translate-y-1/2 z-10 w-8 h-8 sm:w-9 sm:h-9 rounded-full bg-white shadow-md border border-slate-200 flex items-center justify-center text-slate-600 hover:text-blue-600 active:scale-90 transition">‹</button>
            <div id="testimonial-track" class="testimonial-track">
              {testimonial_cards_html}
            </div>
            <button onclick="scrollTestimonials(1)" aria-label="{tt("results_next")}" type="button"
                    class="absolute right-2 sm:right-6 top-1/2 -translate-y-1/2 z-10 w-8 h-8 sm:w-9 sm:h-9 rounded-full bg-white shadow-md border border-slate-200 flex items-center justify-center text-slate-600 hover:text-blue-600 active:scale-90 transition">›</button>
          </div>

          <section id="pricing" class="py-12 sm:py-20 border-t border-slate-100">
            <h2 class="text-2xl sm:text-3xl font-bold text-center mb-2">{tt("plan_section_title")}</h2>
            <p class="text-sm sm:text-base text-slate-500 text-center mb-10 sm:mb-12">{tt("plan_section_sub")}</p>
            {_pricing_cards_html(tt)}
          </section>

          <section id="faq" class="py-20 border-t border-slate-100">
            <h2 class="text-2xl sm:text-3xl font-bold text-center mb-14">{tt("faq_title")}</h2>
            <div class="max-w-2xl mx-auto space-y-3">
              <details class="reveal group bg-violet-300 border border-violet-400 rounded-2xl p-6" style="transition-delay:0s">
                <summary class="font-semibold cursor-pointer list-none flex items-center justify-between gap-4">
                  {tt("faq_q1")}
                  <span class="flex-shrink-0 text-violet-900 text-xl leading-none group-open:rotate-45 transition-transform">+</span>
                </summary>
                <p class="text-slate-800 text-sm leading-relaxed mt-3">{tt("faq_a1")}</p>
              </details>
              <details class="reveal group bg-violet-300 border border-violet-400 rounded-2xl p-6" style="transition-delay:0.08s">
                <summary class="font-semibold cursor-pointer list-none flex items-center justify-between gap-4">
                  {tt("faq_q2")}
                  <span class="flex-shrink-0 text-violet-900 text-xl leading-none group-open:rotate-45 transition-transform">+</span>
                </summary>
                <p class="text-slate-800 text-sm leading-relaxed mt-3">{tt("faq_a2")}</p>
              </details>
              <details class="reveal group bg-violet-300 border border-violet-400 rounded-2xl p-6" style="transition-delay:0.16s">
                <summary class="font-semibold cursor-pointer list-none flex items-center justify-between gap-4">
                  {tt("faq_q3")}
                  <span class="flex-shrink-0 text-violet-900 text-xl leading-none group-open:rotate-45 transition-transform">+</span>
                </summary>
                <p class="text-slate-800 text-sm leading-relaxed mt-3">{tt("faq_a3")}</p>
              </details>
              <details class="reveal group bg-violet-300 border border-violet-400 rounded-2xl p-6" style="transition-delay:0.24s">
                <summary class="font-semibold cursor-pointer list-none flex items-center justify-between gap-4">
                  {tt("faq_q4")}
                  <span class="flex-shrink-0 text-violet-900 text-xl leading-none group-open:rotate-45 transition-transform">+</span>
                </summary>
                <p class="text-slate-800 text-sm leading-relaxed mt-3">{tt("faq_a4")}</p>
              </details>
              <details class="reveal group bg-violet-300 border border-violet-400 rounded-2xl p-6" style="transition-delay:0s">
                <summary class="font-semibold cursor-pointer list-none flex items-center justify-between gap-4">
                  {tt("faq_q6")}
                  <span class="flex-shrink-0 text-violet-900 text-xl leading-none group-open:rotate-45 transition-transform">+</span>
                </summary>
                <p class="text-slate-800 text-sm leading-relaxed mt-3">{tt("faq_a6")}</p>
              </details>
              <details class="reveal group bg-violet-300 border border-violet-400 rounded-2xl p-6" style="transition-delay:0s">
                <summary class="font-semibold cursor-pointer list-none flex items-center justify-between gap-4">
                  {tt("faq_q7")}
                  <span class="flex-shrink-0 text-violet-900 text-xl leading-none group-open:rotate-45 transition-transform">+</span>
                </summary>
                <p class="text-slate-800 text-sm leading-relaxed mt-3">{tt("faq_a7")}</p>
              </details>
              <details class="reveal group bg-violet-300 border border-violet-400 rounded-2xl p-6" style="transition-delay:0.32s">
                <summary class="font-semibold cursor-pointer list-none flex items-center justify-between gap-4">
                  {tt("faq_q5")}
                  <span class="flex-shrink-0 text-violet-900 text-xl leading-none group-open:rotate-45 transition-transform">+</span>
                </summary>
                <p class="text-slate-800 text-sm leading-relaxed mt-3">{tt("faq_a5")} <a href="mailto:contact.wilapp@proton.me" class="text-blue-600 font-medium hover:text-blue-700">contact.wilapp@proton.me</a>.</p>
              </details>
            </div>
          </section>
        </div>

        <footer class="bg-violet-300 text-violet-950 mt-10">
          <div class="max-w-6xl mx-auto px-6 py-8 sm:py-14 grid grid-cols-2 sm:grid-cols-3 gap-6 sm:gap-10">
            <div class="col-span-2 sm:col-span-1">
              <div class="flex items-center gap-2 mb-3">
                <img src="/static/logo-mark.png" alt="" width="36" height="36" class="w-9 h-9 rounded-full">
                <span class="font-bold text-lg text-violet-950">Wil App</span>
              </div>
              <p class="text-sm text-violet-900 leading-relaxed mb-4">{tt("hero_subtitle")}</p>
              <a href="https://wa.me/447446953451" target="_blank" rel="noopener"
                 class="inline-flex items-center gap-2 px-4 py-2 rounded-lg bg-violet-900 hover:bg-violet-800 transition text-sm font-medium text-white">
                <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="currentColor" class="w-4 h-4">
                  <path d="M12.04 2c-5.52 0-10 4.48-10 10 0 1.77.46 3.44 1.26 4.89L2 22l5.25-1.28A9.96 9.96 0 0012.04 22c5.52 0 10-4.48 10-10s-4.48-10-10-10zm0 18.2c-1.6 0-3.14-.43-4.47-1.24l-.32-.19-3.12.76.79-3.04-.2-.31A8.18 8.18 0 013.84 12c0-4.53 3.68-8.2 8.2-8.2s8.2 3.68 8.2 8.2-3.67 8.2-8.2 8.2zm4.5-6.13c-.25-.12-1.45-.72-1.68-.8-.23-.08-.39-.12-.56.12-.16.25-.64.8-.78.96-.14.16-.29.18-.53.06-.25-.12-1.05-.39-1.99-1.23-.74-.66-1.23-1.47-1.38-1.72-.14-.25-.02-.38.11-.51.11-.11.25-.29.37-.43.12-.14.16-.25.25-.41.08-.16.04-.31-.02-.43-.06-.12-.56-1.35-.77-1.85-.2-.48-.41-.42-.56-.43h-.48c-.16 0-.43.06-.65.31-.23.25-.86.84-.86 2.05s.88 2.38 1 2.55c.12.16 1.73 2.64 4.19 3.7.59.25 1.05.4 1.41.52.59.19 1.13.16 1.55.1.47-.07 1.45-.59 1.66-1.16.2-.57.2-1.06.14-1.16-.06-.1-.22-.16-.47-.28z"/>
                </svg>
                {tt("footer_whatsapp")}
              </a>
            </div>
            <div>
              <h4 class="font-semibold text-violet-950 mb-3 text-sm">{tt("footer_col_product")}</h4>
              <ul class="space-y-2 text-sm text-violet-900">
                <li><a href="/services" class="hover:text-black transition">{tt("nav_services")}</a></li>
                <li><a href="/pricing" class="hover:text-black transition">{tt("nav_pricing")}</a></li>
                <li><a href="#faq" class="hover:text-black transition">{tt("nav_faq")}</a></li>
              </ul>
            </div>
            <div>
              <h4 class="font-semibold text-violet-950 mb-3 text-sm">{tt("footer_col_info")}</h4>
              <ul class="space-y-2 text-sm text-violet-900">
                <li><a href="/about" class="hover:text-black transition">{tt("nav_about")}</a></li>
                <li><a href="/contact" class="hover:text-black transition">{tt("nav_contact")}</a></li>
                <li><a href="/terms" class="hover:text-black transition">{tt("footer_terms")}</a></li>
                <li><a href="/privacy" class="hover:text-black transition">{tt("footer_privacy")}</a></li>
              </ul>
            </div>
          </div>
          <div class="border-t border-violet-400 text-center py-4 sm:py-6 px-6 text-xs text-violet-900">
            © 2026 Wil App. {tt("footer_rights")}
          </div>
        </footer>

        <script>
          // Anime les cartes (How it works, Pricing, FAQ) en fondu + léger
          // déplacement vers le haut au moment où elles entrent dans l'écran
          // en scrollant, plutôt que de tout afficher d'un coup au chargement.
          (function () {{
            var revealEls = document.querySelectorAll('.reveal');
            if (!('IntersectionObserver' in window) || revealEls.length === 0) {{
              revealEls.forEach(function (el) {{ el.classList.add('is-visible'); }});
              return;
            }}
            var observer = new IntersectionObserver(function (entries) {{
              entries.forEach(function (entry) {{
                if (entry.isIntersecting) {{
                  entry.target.classList.add('is-visible');
                  observer.unobserve(entry.target);
                }}
              }});
            }}, {{ threshold: 0.15, rootMargin: '0px 0px -40px 0px' }});
            revealEls.forEach(function (el) {{ observer.observe(el); }});
          }})();

          // Témoignages : défilement horizontal automatique et continu
          // (repositionnement invisible à mi-parcours, la liste étant
          // dupliquée une fois côté serveur), avec deux boutons pour
          // avancer/reculer manuellement sans attendre — le défilement
          // auto reprend après une pause si l'utilisateur n'interagit
          // plus.
          (function () {{
            var track = document.getElementById('testimonial-track');
            if (!track) return;
            var reduceMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
            var autoScrollTimer = null;
            var resumeTimer = null;

            function tick() {{
              track.scrollLeft += 1;
              var half = track.scrollWidth / 2;
              if (track.scrollLeft >= half) {{
                track.scrollLeft -= half;
              }}
            }}

            function startAuto() {{
              if (reduceMotion || autoScrollTimer) return;
              autoScrollTimer = setInterval(tick, 30);
            }}

            function stopAuto() {{
              clearInterval(autoScrollTimer);
              autoScrollTimer = null;
            }}

            function pauseThenResume() {{
              stopAuto();
              clearTimeout(resumeTimer);
              resumeTimer = setTimeout(startAuto, 4000);
            }}

            window.scrollTestimonials = function (direction) {{
              pauseThenResume();
              var firstCard = track.querySelector('.testimonial-card');
              var cardWidth = firstCard ? firstCard.offsetWidth + 16 : 260;
              track.scrollBy({{ left: direction * cardWidth * 2, behavior: 'smooth' }});
            }};

            track.addEventListener('pointerdown', pauseThenResume);
            track.addEventListener('touchstart', pauseThenResume, {{ passive: true }});
            track.addEventListener('mouseenter', stopAuto);
            track.addEventListener('mouseleave', startAuto);

            startAuto();
          }})();
        </script>
      </body>
    </html>
    """


# Tous les boutons bleus de l'application (web + onboarding) passent au violet quand on
# pointe dessus ou qu'on clique. Règle unique et partagée par toutes les pages, avec
# !important pour l'emporter sur les classes Tailwind (hover:bg-blue-700, etc.).
_VIOLET_BUTTONS_CSS = """
  button.bg-blue-600:hover, a.bg-blue-600:hover, button.bg-blue-600:active, a.bg-blue-600:active,
  a.bg-blue-800:hover, a.bg-blue-800:active,
  button.primary:hover, button.primary:active,
  .btn-pill:hover, .btn-pill:active { background: #7C3AED !important; border-color: #7C3AED !important; }
"""

# En-tête partagé par les pages secondaires (Services/About/Contact) : accessibles
# uniquement via un clic depuis le menu de la page d'accueil, plus dans le flux de
# scroll de la landing page elle-même (contenu identique à l'ancien affichage inline).
_SECONDARY_PAGE_HEAD = """
  <link rel="icon" type="image/x-icon" href="/favicon.ico?v=2">
        <link rel="icon" type="image/png" sizes="192x192" href="/static/favicon-192.png?v=2">
        <link rel="apple-touch-icon" href="/static/favicon-192.png?v=2">
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
  <script src="https://cdn.tailwindcss.com"></script>
  <script>
    tailwind.config = { theme: { extend: { fontFamily: { sans: ['Inter', 'system-ui', 'sans-serif'] } } } };
  </script>
  <style>body { font-family: 'Inter', system-ui, sans-serif; -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale; }</style>
  <style>""" + _VIOLET_BUTTONS_CSS + """</style>
"""

def _secondary_page_nav_html(lang: str, current_path: str) -> str:
    """Nav partagée par Services/About/Contact : logo, retour, langue."""
    return f"""
  <nav class="flex items-center justify-between max-w-6xl mx-auto px-4 sm:px-6 py-5">
    <a href="/" class="flex items-center gap-2 shrink-0">
      <img src="/static/logo-mark.png" alt="" width="36" height="36" class="w-9 h-9 rounded-full">
      <span class="font-bold text-lg text-slate-900 whitespace-nowrap">Wil App</span>
    </a>
    <div class="flex items-center gap-3 sm:gap-6 text-xs sm:text-sm font-medium text-slate-600">
      <a href="/" class="hover:text-slate-900">{t(lang, "back_home")}</a>
      {_language_menu_html(lang, current_path)}
    </div>
  </nav>
"""


@app.get("/services", response_class=HTMLResponse)
def services_page(request: Request):
    """
    Page "Our Services" — accessible uniquement via le lien du menu de la
    page d'accueil (plus affichée en ligne dans le scroll de la landing
    page elle-même, à la demande explicite de l'utilisateur).
    """
    lang = _detect_ui_lang(request)
    tt = lambda key: t(lang, key)  # noqa: E731
    return f"""
    <html lang="{lang}">
      <head><title>{tt("services_title")} — Wil App</title>{_SECONDARY_PAGE_HEAD}</head>
      <body class="bg-white text-slate-900 antialiased">
        {_secondary_page_nav_html(lang, "/services")}
        <div class="max-w-5xl mx-auto px-6 py-16">
          <h1 class="text-3xl font-bold text-center mb-14">{tt("services_title")}</h1>
          <div class="grid sm:grid-cols-3 gap-6">
            <div class="bg-slate-50 border border-slate-100 rounded-2xl p-7">
              <div class="text-2xl mb-3">📊</div>
              <h3 class="font-bold text-base mb-2">{tt("services_1_title")}</h3>
              <p class="text-slate-500 text-sm leading-relaxed">{tt("services_1_desc")}</p>
            </div>
            <div class="bg-slate-50 border border-slate-100 rounded-2xl p-7">
              <div class="text-2xl mb-3">🎬</div>
              <h3 class="font-bold text-base mb-2">{tt("services_2_title")}</h3>
              <p class="text-slate-500 text-sm leading-relaxed">{tt("services_2_desc")}</p>
            </div>
            <div class="bg-slate-50 border border-slate-100 rounded-2xl p-7">
              <div class="text-2xl mb-3">📝</div>
              <h3 class="font-bold text-base mb-2">{tt("services_3_title")}</h3>
              <p class="text-slate-500 text-sm leading-relaxed">{tt("services_3_desc")}</p>
            </div>
          </div>
        </div>
      </body>
    </html>
    """


@app.get("/pricing", response_class=HTMLResponse)
def pricing_page(request: Request):
    """Page « Tarifs » (lien du menu) : mêmes forfaits que la section Tarifs de la page d'accueil."""
    lang = _detect_ui_lang(request)
    tt = lambda key: t(lang, key)  # noqa: E731
    return f"""
    <html lang="{lang}">
      <head><title>{tt("plan_section_title")} — Wil App</title>{_SECONDARY_PAGE_HEAD}</head>
      <body class="bg-white text-slate-900 antialiased">
        {_secondary_page_nav_html(lang, "/pricing")}
        <div class="max-w-6xl mx-auto px-4 sm:px-6 py-12 sm:py-16">
          <h1 class="text-3xl font-bold text-center mb-2">{tt("plan_section_title")}</h1>
          <p class="text-sm text-slate-500 text-center mb-10">{tt("plan_section_sub")}</p>
          {_pricing_cards_html(tt)}
        </div>
      </body>
    </html>
    """


@app.get("/about", response_class=HTMLResponse)
def about_page(request: Request):
    """
    Page "About Wil App" — accessible uniquement via le lien du menu de
    la page d'accueil (plus affichée en ligne dans le scroll de la
    landing page elle-même, à la demande explicite de l'utilisateur).
    """
    lang = _detect_ui_lang(request)
    tt = lambda key: t(lang, key)  # noqa: E731
    return f"""
    <html lang="{lang}">
      <head><title>{tt("about_title")} — Wil App</title>{_SECONDARY_PAGE_HEAD}</head>
      <body class="bg-white text-slate-900 antialiased">
        {_secondary_page_nav_html(lang, "/about")}
        <div class="max-w-2xl mx-auto px-6 py-16 text-center">
          <h1 class="text-3xl font-bold mb-6">{tt("about_title")}</h1>
          <p class="text-slate-500 leading-relaxed">{tt("about_body")}</p>
        </div>
      </body>
    </html>
    """


@app.get("/contact", response_class=HTMLResponse)
def contact_page(request: Request):
    """
    Page "Contact" — accessible uniquement via le lien du menu de la
    page d'accueil (plus affichée en ligne dans le scroll de la landing
    page elle-même, à la demande explicite de l'utilisateur).
    """
    lang = _detect_ui_lang(request)
    tt = lambda key: t(lang, key)  # noqa: E731
    return f"""
    <html lang="{lang}">
      <head><title>{tt("contact_title")} — Wil App</title>{_SECONDARY_PAGE_HEAD}</head>
      <body class="bg-white text-slate-900 antialiased">
        {_secondary_page_nav_html(lang, "/contact")}
        <div class="max-w-2xl mx-auto px-6 py-16 text-center">
          <h1 class="text-3xl font-bold mb-6">{tt("contact_title")}</h1>
          <p class="text-slate-500">{tt("contact_body")}
             <a href="mailto:contact.wilapp@proton.me" class="text-blue-600 font-medium hover:text-blue-700">contact.wilapp@proton.me</a></p>
        </div>
      </body>
    </html>
    """


@app.get("/tiktokduU5VyZDYUA3xEXGVEkwALeLjZu2rBIn.txt", response_class=PlainTextResponse)
def tiktok_site_verification():
    """
    Route qui sert le fichier de vérification de propriété demandé par
    TikTok pour l'ancien domaine Render. Conservée pour compatibilité.
    """
    return "tiktok-developers-site-verification=duU5VyZDYUA3xEXGVEkwALeLjZu2rBIn"


@app.get("/tiktokyTrx2kzthutNNU4nYzj6QLfKq33zYvJe.txt", response_class=PlainTextResponse)
def tiktok_site_verification_wilapp_tech():
    """
    Route qui sert le fichier de vérification de propriété demandé par
    TikTok pour le nouveau domaine wilapp.tech.
    """
    return "tiktok-developers-site-verification=yTrx2kzthutNNU4nYzj6QLfKq33zYvJe"


CHALLENGE_STATE_CODES = {"followers": "fo", "engagement": "en", "reach": "re"}
CHALLENGE_STATE_CODES_REVERSE = {v: k for k, v in CHALLENGE_STATE_CODES.items()}


@app.get("/auth/tiktok/login")
def tiktok_login(source: str = "web", main_challenge: str = "", challenge: str = ""):
    """
    Étape 1 du flow OAuth : on redirige l'utilisateur vers la page
    d'autorisation de TikTok.

    Le paramètre "source" indique d'où vient la demande :
    - "web"  (par défaut) : affichera la page HTML classique à la fin
    - "app"  : redirigera vers l'app mobile (wilapp://callback) à la fin
    L'app Flutter appelle cette route avec ?source=app.

    `main_challenge` vient du mini-questionnaire d'onboarding de
    /tools/analyze-account (même structure que vidéo/script) : encodé
    dans le "state" lui-même (2 caractères fixes juste après le préfixe
    source) plutôt que stocké à part, pour ne pas avoir à faire évoluer
    le schéma pending_states — récupéré tel quel par tiktok_callback et
    transmis à /api/analyze-account pour orienter l'angle des conseils.
    """
    if not TIKTOK_CLIENT_KEY or not TIKTOK_REDIRECT_URI:
        raise HTTPException(
            status_code=500,
            detail="TIKTOK_CLIENT_KEY ou TIKTOK_REDIRECT_URI manquant dans .env",
        )

    # Le "state" sert à la fois de protection anti-CSRF ET à retenir la
    # source de la demande (web ou app) ainsi que le défi choisi, en
    # préfixant la valeur aléatoire. Code à largeur fixe (2 caractères)
    # pour pouvoir le relire sans ambiguïté même si le token aléatoire
    # lui-même contient un "_" (alphabet de token_urlsafe).
    prefix = "app_" if source == "app" else "web_"
    challenge_code = CHALLENGE_STATE_CODES.get(main_challenge, "no")
    state = prefix + challenge_code + secrets.token_urlsafe(24)
    if source == "app":
        # Connexion mobile : le "challenge" (hash SHA-256 du secret de l'app, 43 caractères) est lié
        # à cette connexion via le state ; on n'en garde que 22 caractères (132 bits), largement suffisant.
        if not _APP_CHALLENGE_RE.fullmatch(challenge):
            raise HTTPException(status_code=400, detail="Paramètre 'challenge' manquant ou invalide.")
        state += "~" + challenge[:22]
    _store_pending_state(state)

    base_scope = "user.info.basic,user.info.profile"
    scope = f"{base_scope},{EXTRA_SCOPES}" if EXTRA_SCOPES else base_scope

    params = {
        "client_key": TIKTOK_CLIENT_KEY,
        "scope": scope,
        "response_type": "code",
        "redirect_uri": TIKTOK_REDIRECT_URI,
        "state": state,
    }
    query_string = "&".join(f"{key}={value}" for key, value in params.items())
    authorize_url = f"https://www.tiktok.com/v2/auth/authorize/?{query_string}"

    # En-têtes anti-cache explicites : chaque appel génère un state unique
    # à usage unique. Sans ça, Cloudflare (le site passe par leur CDN, cf.
    # les en-têtes Cf-Ray observés en prod) ou le navigateur pourrait
    # mettre cette redirection en cache et resservir un ancien state déjà
    # consommé/expiré lors d'une connexion ultérieure, provoquant le "State
    # introuvable" alors même que le mécanisme Supabase fonctionne
    # correctement (vérifié séparément).
    return RedirectResponse(authorize_url, headers={
        "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
        "Pragma": "no-cache",
    })


class AppAuthExchange(BaseModel):
    code: str
    verifier: str


@app.post("/api/app-auth/exchange", response_class=JSONResponse)
async def app_auth_exchange(body: AppAuthExchange, request: Request):
    """
    L'app mobile échange le code reçu par le lien de retour contre sa session, en prouvant qu'elle
    est bien celle qui a lancé la connexion (verifier dont le hash a été donné au départ).
    Un code ne s'échange qu'une fois ; 5 mauvaises preuves l'annulent.
    """
    ratelimit.check(request, "exchange", 30)
    entry = _app_codes.get(body.code)
    if not entry or entry["expires"] < time.time() or not (43 <= len(body.verifier) <= 128):
        raise HTTPException(status_code=400, detail="Code invalide ou expiré.")
    proof = base64.urlsafe_b64encode(hashlib.sha256(body.verifier.encode()).digest()).decode().rstrip("=")[:22]
    if not hmac.compare_digest(proof, entry["challenge"]):
        entry["attempts"] += 1
        if entry["attempts"] >= 5:
            _app_codes.pop(body.code, None)
        raise HTTPException(status_code=400, detail="Code invalide ou expiré.")
    _app_codes.pop(body.code, None)
    return JSONResponse(content={"session": entry["session_id"], **entry["profile"]}, headers={"Cache-Control": "no-store"})


@app.get("/auth/tiktok/callback", response_class=HTMLResponse)
async def tiktok_callback(request: Request):
    """
    Étape 2 du flow OAuth : TikTok redirige l'utilisateur ici après
    qu'il a autorisé (ou refusé) la connexion. On récupère le "code"
    fourni par TikTok, puis on l'échange contre un vrai access_token,
    et enfin on récupère les infos de profil de l'utilisateur.
    """
    error = request.query_params.get("error")
    if error:
        return f"<h1>Connexion refusée ou erreur</h1><p>{_esc_html(error)}</p>"

    code = request.query_params.get("code")
    state = request.query_params.get("state")

    # Détail explicite du cas d'échec (plutôt qu'un message générique) pour
    # pouvoir diagnostiquer depuis la réponse HTTP sans avoir besoin des
    # logs serveur — cf. le bug du 23/09/2026 où le message générique ne
    # permettait pas de savoir si le vrai problème avait changé ou non.
    if not code:
        raise HTTPException(status_code=400, detail="Paramètre 'code' manquant dans le retour TikTok.")
    if not state:
        raise HTTPException(status_code=400, detail="Paramètre 'state' manquant dans le retour TikTok.")
    if not await asyncio.to_thread(_consume_pending_state, state):
        raise HTTPException(
            status_code=400,
            detail=f"State '{state[:12]}...' introuvable, déjà utilisé, ou expiré (>10 min) — reconnecte-toi depuis le début.",
        )

    # Défi choisi dans l'onboarding de /tools/analyze-account, relu
    # depuis le "state" (voir tiktok_login) — chaîne vide si non fourni
    # (connexion directe sans passer par l'onboarding, ex. lien existant).
    main_challenge = CHALLENGE_STATE_CODES_REVERSE.get(state[4:6], "")

    # Échange du code contre un access_token (appel serveur-à-serveur,
    # jamais fait depuis le navigateur pour ne pas exposer le client_secret).
    # Timeout explicite + try/except : un timeout réseau (httpx.HTTPError,
    # pas une HTTPException) vers TikTok plantait sinon toute la route en
    # 500 au lieu d'un message d'erreur lisible — même bug déjà corrigé
    # pour les appels TikTok/Anthropic dans analyze_account.
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            token_response = await client.post(
                "https://open.tiktokapis.com/v2/oauth/token/",
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                data={
                    "client_key": TIKTOK_CLIENT_KEY,
                    "client_secret": TIKTOK_CLIENT_SECRET,
                    "code": code,
                    "grant_type": "authorization_code",
                    "redirect_uri": TIKTOK_REDIRECT_URI,
                },
            )
    except httpx.HTTPError:
        return "<h1>Erreur réseau vers TikTok</h1><p>Réessaie dans un instant.</p>"
    token_data = token_response.json()

    if "access_token" not in token_data:
        # On n'affiche jamais la réponse brute (elle pourrait contenir des données sensibles) : seulement le motif.
        reason = _esc_html(str(token_data.get("error_description") or token_data.get("error") or "réponse inattendue")[:200])
        return f"<h1>Erreur lors de l'échange du token</h1><p>{reason}</p>"

    access_token = token_data["access_token"]

    # Avec l'access_token en main, on peut maintenant appeler l'API
    # TikTok pour récupérer les infos de profil de l'utilisateur (dont
    # open_id, nécessaire pour identifier ce compte de façon stable dans
    # le temps — utilisé notamment par account_snapshots).
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            user_response = await client.get(
                "https://open.tiktokapis.com/v2/user/info/",
                params={
                    "fields": "open_id,display_name,avatar_url,username,"
                              "bio_description,profile_web_link,is_verified"
                },
                headers={"Authorization": f"Bearer {access_token}"},
            )
    except httpx.HTTPError:
        return "<h1>Erreur réseau vers TikTok</h1><p>Réessaie dans un instant.</p>"
    user_data = user_response.json()

    user_info = user_data.get("data", {}).get("user", {})
    open_id = user_info.get("open_id", "")
    display_name = user_info.get("display_name", "TikTok User")
    avatar_url = user_info.get("avatar_url", "")
    username = user_info.get("username", "")
    bio = user_info.get("bio_description", "")
    profile_link = user_info.get("profile_web_link", "")
    is_verified = user_info.get("is_verified", False)

    # On génère un identifiant de session aléatoire, associé à
    # l'access_token côté serveur. On ne transmettra JAMAIS l'access_token
    # brut à l'app ou au navigateur : seulement cet identifiant, qui sert
    # ensuite de "clé" pour les appels comme /api/analyze-account.
    session_id = secrets.token_urlsafe(24)
    await asyncio.to_thread(_store_session, session_id, access_token, open_id)

    # Si la connexion a été initiée depuis l'app mobile (state préfixé par
    # "app_"), on redirige vers le deep link "wilapp://callback" avec les
    # infos du profil en paramètres, pour que Flutter reprenne la main.
    # Android/iOS interceptent cette adresse et rouvrent Wil App directement.
    if state.startswith("app_"):
        app_challenge = state.partition("~")[2]
        if not app_challenge:
            raise HTTPException(status_code=400, detail="Connexion mobile sans preuve : relance la connexion depuis l'app.")
        app_code = _issue_app_code(session_id, app_challenge, {
            "display_name": display_name,
            "avatar_url": avatar_url,
            "username": username,
            "bio": bio,
            "profile_link": profile_link,
            "is_verified": bool(is_verified),
            "main_challenge": main_challenge,
        })
        # Ni session ni profil dans le lien : seulement le code à usage unique.
        return RedirectResponse(f"wilapp://callback?code={app_code}")

    # Langue d'interface ET langue de rédaction des rapports IA (voir
    # analyze_account/analyze_video/analyze_video_upload/analyze_transcript
    # : chacune reçoit ce même code de langue en paramètre `ui_lang`).
    lang = _detect_ui_lang(request)
    tt = lambda key: t(lang, key)  # noqa: E731

    verified_badge = (
        f'<span style="color:#0EA5E9; font-weight:bold;">✔ {tt("dash_verified")}</span>'
        if is_verified else ""
    )
    bio_html = f'<p style="color:#E5E7EB; max-width:400px; margin:12px auto; font-size:14px;">{_esc_html(bio)}</p>' if bio else ""
    link_html = (
        f'<p><a href="{_esc_html(profile_link)}" target="_blank" rel="noopener noreferrer">{tt("dash_view_profile")}</a></p>'
        if profile_link.startswith("https://") else ""
    )

    # Tableau de bord affiché après connexion : montre les vraies données
    # récupérées via l'API, ET lance automatiquement l'analyse complète du
    # compte (engagement, viralité, rapport IA) via JavaScript, pour que
    # la version web offre la même expérience que l'app mobile.
    from urllib.parse import quote

    display_name_enc = quote(display_name)
    username_enc = quote(username)
    bio_enc = quote(bio)
    main_challenge_enc = quote(main_challenge)
    tiktok_profile_js = _js_json(
        {
            "display_name": display_name,
            "username": username,
            "avatar_url": avatar_url,
            "is_verified": bool(is_verified),
        }
    )
    # Pas de sélecteur de langue interactif ici : cette page n'est
    # accessible que via le retour OAuth de TikTok (code/state à usage
    # unique) — un rechargement casserait la page ("state déjà utilisé").
    # La langue est déjà correcte via le cookie posé sur une autre page
    # (accueil, Services/About/Contact) ou l'Accept-Language du visiteur.

    return f"""
    <html>
      <head>
        <meta charset="utf-8">
        <title>Wil App — Dashboard</title>
        <link rel="icon" type="image/x-icon" href="/favicon.ico?v=2">
        <link rel="icon" type="image/png" sizes="192x192" href="/static/favicon-192.png?v=2">
        <link rel="apple-touch-icon" href="/static/favicon-192.png?v=2">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <link rel="preconnect" href="https://fonts.googleapis.com">
        <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
        <script src="https://cdn.tailwindcss.com"></script>
        <script>
          tailwind.config = {{ theme: {{ extend: {{ fontFamily: {{ sans: ['Inter', 'system-ui', 'sans-serif'] }} }} }} }};
        </script>
        <style>
          body {{ font-family: 'Inter', system-ui, sans-serif; -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale; text-align: center;
                  margin: 0; padding: 56px 20px; color: #0F172A; background: #EFF6FF; }}
          {_ACCOUNT_REPORT_CSS}{_VIOLET_BUTTONS_CSS}
          .card.profile {{ text-align: center; }}
          img.avatar {{ width: 96px; height: 96px; border-radius: 9999px; object-fit: cover; }}
          h2 {{ margin: 16px 0 4px; font-size: 20px; font-weight: 700; }}
          .card h2 {{ color: #FFFFFF; }}
          .username {{ color: #B4B4BC; margin: 0 0 8px; font-size: 14px; }}
          .stats {{ display: flex; justify-content: center; gap: 24px; margin-top: 20px;
                    padding-top: 20px; border-top: 1px solid #3A2F55; font-size: 13px; color: #B4B4BC; }}
          a.home {{ display: block; margin-top: 24px; color: #2563EB; text-decoration: none;
                    font-size: 14px; font-weight: 500; }}
          a.home:hover {{ color: #1D4ED8; }}
          .btn-pill {{ padding: 7px 9px; border-radius: 999px; border: 1px solid #2563EB;
                       background: #2563EB; color: #FFFFFF; font-weight: 600; font-size: 11px;
                       cursor: pointer; transition: background 0.15s ease; white-space: nowrap;
                       flex-shrink: 0; }}
          .btn-pill:hover {{ background: #1D4ED8; }}
        </style>
      </head>
      <body>
        <div style="max-width:480px; margin:0 auto 20px; display:flex; gap:5px; justify-content:center; flex-wrap:nowrap; overflow-x:auto;">
          <button onclick="location.href='/tools/analyze-video?niche_category='+encodeURIComponent(window.__wilNicheCategory||'')+'&account_avg_views='+encodeURIComponent(window.__wilAvgViews||'')"
                  class="btn-pill">
            🎬 {tt("dash_btn_analyze_video")}
          </button>
          <button onclick="location.href='/tools/write-script'"
                  class="btn-pill">
            📝 {tt("dash_btn_analyze_script")}
          </button>
        </div>

        <p style="color:#16A34A; font-weight:600; font-size:14px;">✅ {tt("dash_connected")}</p>
        <div class="card profile">
          <img class="avatar" src="{_esc_html(avatar_url)}" alt="Profile picture" />
          <h2>{_esc_html(display_name)} {verified_badge}</h2>
          <p class="username">@{_esc_html(username)}</p>
          {bio_html}
          {link_html}
          <div class="stats">
            <div>🔗 {tt("dash_account_linked")}</div>
            <div>🔒 {tt("dash_data_secured")}</div>
          </div>
        </div>

        <div id="analysis-loading" class="card">
          <p class="loading">⏳ {tt("dash_analyzing")}</p>
        </div>
        <div id="analysis-result"></div>

        <div id="next-step" style="display:none; max-width:480px; margin:8px auto 0;">
          <button type="button"
                  onclick="location.href='/tools/analyze-video?niche_category='+encodeURIComponent(window.__wilNicheCategory||'')+'&account_avg_views='+encodeURIComponent(window.__wilAvgViews||'')"
                  class="w-full py-4 rounded-xl bg-blue-600 text-white font-bold text-lg shadow-md hover:bg-violet-600 transition">
            🎬 {tt("hero_cta_video")}
          </button>
        </div>

        <a href="/app" class="home">{tt("dash_back")}</a>

        <script>
          // Mémorise le profil (jamais le session_id) pour l'onglet Profil de /app.
          try {{
            localStorage.setItem('wilTikTok', JSON.stringify({tiktok_profile_js}));
          }} catch (e) {{}}
          const sessionId = "{session_id}";
          // Sert uniquement à "Paramètres > Fermer le compte" (suppression côté serveur).
          try {{ localStorage.setItem('wilSession', sessionId); }} catch (e) {{}}
          const uiLang = "{lang}";
          window.__wilUiLang = uiLang;
{paywall.ui_js(tt)}
{_account_report_js(tt)}
          const ACCOUNT_LOCK_TITLES = {{
            strengths: "{tt('dash_strengths')}",
            improvements: "{tt('dash_improvements')}",
            stats: "{tt('pw_section_stats')}",
            category_scores: "{tt('dash_category_title')}",
            action_plan: "{tt('dash_action_plan')}",
            content_ideas: "{tt('dash_content_ideas')}",
            bio_rewrites: "{tt('dash_bio_rewrites')}",
            suggested_hashtags: "{tt('dash_suggested_hashtags')}"
          }};
          // Petit helper i18n : remplace {{cle}} par sa valeur dans un
          // gabarit traduit côté serveur (ex: "{{count}} vidéos...").
          function fmt(template, vars) {{
            return template.replace(/\\{{(\\w+)\\}}/g, (_, k) => (k in vars) ? vars[k] : `{{${{k}}}}`);
          }}
          fetch(`/api/analyze-account?display_name={display_name_enc}&username={username_enc}&bio={bio_enc}&main_challenge={main_challenge_enc}&ui_lang=${{uiLang}}`, {{ headers: {{ 'X-Session-Id': sessionId }} }})
            .then(r => r.json().then(data => ({{ok: r.ok, status: r.status, data}})))
            .then(({{ok, status, data}}) => {{
              document.getElementById('analysis-loading').style.display = 'none';
              document.getElementById('next-step').style.display = 'block';
              // Si le serveur a répondu avec une erreur (401 session expirée,
              // 502 API TikTok/Anthropic indisponible...), on affiche la
              // VRAIE raison (data.detail, fournie par FastAPI) au lieu d'un
              // message générique qui masque le problème.
              if (!ok) {{
                if (status === 402 && !(data && data.error_code === 'no_credits')) {{
                  // Essai gratuit déjà utilisé : abonnement requis avant de relancer une analyse.
                  document.getElementById('next-step').style.display = 'none';
                  document.getElementById('analysis-result').innerHTML = wilNoticeHtml(WIL_PW.featTitle, WIL_PW.trial, '/app');
                  return;
                }}
                const reason = wilPwEsc(wilErrText(data, status));
                document.getElementById('analysis-result').innerHTML =
                  `<div class="card"><p class="loading" style="color:#F87171;">${{reason}}</p></div>`;
                return;
              }}
              // Rapport gardé + adresse stable : une actualisation de la page le réaffiche (le retour TikTok, lui, ne sert qu'une fois).
              const reportId = data.locked ? data.unlock_id : data.report_id;
              if (reportId) {{
                wilCacheReport(reportId, {{kind: 'account', locked: !!data.locked, payload: data}});
                try {{ history.replaceState(null, '', '/report/' + reportId); }} catch (e) {{}}
              }}
              if (data.locked) {{
                // Non-abonné : seuls les titres du rapport sont affichés, le reste est grisé.
                document.getElementById('next-step').style.display = 'none';
                const titles = (data.sections || []).map(k => ACCOUNT_LOCK_TITLES[k]).filter(Boolean);
                const free = (data.free && data.free.strengths) ? wilFreeCardHtml(ACCOUNT_LOCK_TITLES.strengths, data.free.strengths) : '';
                document.getElementById('analysis-result').innerHTML = wilLockedReportHtml(titles, '/report/' + data.unlock_id, free);
                return;
              }}
              document.getElementById('analysis-result').innerHTML = wilAccountReportHtml(data);
            }})
            .catch((e) => {{
              document.getElementById('analysis-loading').innerHTML =
                `<p class="loading" style="color:#DC2626;">{tt('dash_network_error')} ${{e && e.message ? e.message : e}}</p>`;
            }});

        </script>
      </body>
    </html>
    """



@app.get("/report/{analysis_id}", response_class=HTMLResponse)
def report_page(request: Request, analysis_id: str):
    """
    Rapport d'une analyse déjà faite, déverrouillé après l'abonnement (retour
    de /subscribe). Le contenu vient de /api/analysis/<id>, réservé aux
    abonnés : sans abonnement actif la page redemande de s'abonner.
    """
    lang = _detect_ui_lang(request)
    tt = lambda key: t(lang, key)  # noqa: E731
    return_path = f"/report/{analysis_id}"
    return f"""
    <html lang="{lang}">
      <head>
        <title>Wil App</title>
        <link rel="icon" type="image/x-icon" href="/favicon.ico?v=2">
        <link rel="icon" type="image/png" sizes="192x192" href="/static/favicon-192.png?v=2">
        <link rel="apple-touch-icon" href="/static/favicon-192.png?v=2">
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">{_ONBOARDING_HEAD_ASSETS}
        <style>
          body {{ font-family: 'Inter', system-ui, sans-serif; -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale; text-align: center; margin: 0; padding: 40px 20px; color: #0F172A; background: #EFF6FF; }}
          a.home {{ display: block; margin-top: 24px; color: #2563EB; text-decoration: none; font-size: 14px; font-weight: 500; }}
          {_ACCOUNT_REPORT_CSS}{_VIOLET_BUTTONS_CSS}
        </style>
      </head>
      <body>
        <div id="profile-card" style="display:none; max-width:480px; margin:0 auto 16px;"></div>
        <div id="report-loading" class="card"><p class="loading">⏳ {tt("pw_unlocking")}</p></div>
        <div id="analysis-result"></div>
        <div id="next-step" style="display:none; max-width:480px; margin:8px auto 0;">
          <button type="button"
                  onclick="location.href='/tools/analyze-video?niche_category='+encodeURIComponent(window.__wilNicheCategory||'')+'&account_avg_views='+encodeURIComponent(window.__wilAvgViews||'')"
                  class="w-full py-4 rounded-xl bg-blue-600 text-white font-bold text-lg shadow-md hover:bg-violet-600 transition">
            🎬 {tt("hero_cta_video")}
          </button>
        </div>
        <a href="/app" class="home">{tt("dash_back")}</a>
        <script>
{paywall.ui_js(tt)}
{_account_report_js(tt)}
          const reportPath = {_js_json(return_path)};
          const reportId = {_js_json(analysis_id)};
          const ACCOUNT_LOCK_TITLES = {{
            strengths: "{tt('dash_strengths')}",
            improvements: "{tt('dash_improvements')}",
            stats: "{tt('pw_section_stats')}",
            category_scores: "{tt('dash_category_title')}",
            action_plan: "{tt('dash_action_plan')}",
            content_ideas: "{tt('dash_content_ideas')}",
            bio_rewrites: "{tt('dash_bio_rewrites')}",
            suggested_hashtags: "{tt('dash_suggested_hashtags')}"
          }};
          // Profil TikTok mémorisé sur l'appareil (jamais le jeton) : même en-tête qu'après la connexion.
          try {{
            const tiktok = JSON.parse(localStorage.getItem('wilTikTok') || 'null');
            if (tiktok && tiktok.display_name) {{
              const box = document.getElementById('profile-card');
              box.style.display = 'block';
              box.innerHTML = '<div class="card" style="text-align:center;">' +
                (tiktok.avatar_url ? '<img src="' + wilPwEsc(tiktok.avatar_url) + '" alt="" style="width:72px;height:72px;border-radius:9999px;object-fit:cover;" onerror="this.style.display=&quot;none&quot;">' : '') +
                '<p style="font-weight:700;font-size:18px;margin:10px 0 2px;">' + wilPwEsc(tiktok.display_name) + '</p>' +
                '<p style="color:#B4B4BC;font-size:14px;margin:0;">@' + wilPwEsc(tiktok.username || '') + '</p></div>';
            }}
          }} catch (e) {{}}
          const show = function (entry) {{
            if (entry.kind === 'video') {{ location.replace('/tools/analyze-video?unlock=' + encodeURIComponent(reportId)); return; }}
            document.getElementById('report-loading').style.display = 'none';
            if (entry.locked) {{
              const titles = (entry.payload.sections || []).map(function (k) {{ return ACCOUNT_LOCK_TITLES[k]; }}).filter(Boolean);
              const free = (entry.payload.free && entry.payload.free.strengths) ? wilFreeCardHtml(ACCOUNT_LOCK_TITLES.strengths, entry.payload.free.strengths) : '';
              document.getElementById('analysis-result').innerHTML = wilLockedReportHtml(titles, reportPath, free);
              document.getElementById('next-step').style.display = 'none';
            }} else {{
              document.getElementById('analysis-result').innerHTML = wilAccountReportHtml(entry.payload);
              document.getElementById('next-step').style.display = 'block';
            }}
          }};
          const cached = wilGetCachedReport(reportId);
          if (cached && cached.locked) {{
            show(cached);
          }} else if (cached) {{
            // Rapport complet gardé sur cet appareil : affiché seulement si l'abonnement est toujours actif.
            fetch('/api/me').then(function (r) {{ return r.json(); }}).then(function (me) {{
              if (me && (me.subscribed || !me.paywall)) show(cached);
            }}).catch(function () {{}});
          }}
          wilLoadUnlocked(reportId)
            .then(function (d) {{
              const entry = d.locked
                ? {{kind: d.kind, locked: true, payload: {{locked: true, kind: d.kind, unlock_id: reportId, sections: d.teaser.sections, free: d.teaser.free}}}}
                : {{kind: d.kind, locked: false, payload: d.report}};
              wilCacheReport(reportId, entry);
              if (cached && !cached.locked && !entry.locked) return;  // déjà affiché
              show(entry);
            }})
            .catch(function () {{
              if (cached) return;
              document.getElementById('report-loading').style.display = 'none';
              document.getElementById('analysis-result').innerHTML = '<div class="card"><p class="loading" style="color:#F87171;">' + wilPwEsc(WIL_PW.error) + '</p></div>';
            }});
        </script>
      </body>
    </html>
    """


# Style partagé par les pages outils (chacune a désormais sa propre URL,
# séparée du tableau de bord — voir /tools/analyze-video, /tools/analyze-script,
# /tools/trending-ideas).
_TOOL_PAGE_STYLE = """
  @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap'); 
  * { box-sizing: border-box; }
  body { font-family: 'Inter', system-ui, sans-serif; -webkit-font-smoothing: antialiased; margin: 0; padding: 40px 20px; color: #1a1a1a; }
  .wrap { max-width: 460px; margin: 0 auto; }
  h1 { font-size: 22px; margin: 0 0 6px; }
  .subtitle { color: #666; font-size: 13px; margin: 0 0 24px; line-height: 1.5; }
  .card { border: 1px solid #eee; border-radius: 14px; padding: 24px; box-shadow: 0 4px 16px rgba(0,0,0,0.06); }
  input, textarea { width: 100%; padding: 10px; border-radius: 8px; border: 1px solid #ddd; margin-bottom: 10px; font-family: inherit; }
  button.primary { width: 100%; padding: 12px; border-radius: 10px; border: none; background: #2563EB; color: white; cursor: pointer; font-weight: 600; font-size: 15px; }
  a.back { display: inline-block; margin-bottom: 20px; color: #1d4ed8; text-decoration: none; font-size: 14px; }
  .bullets { padding-left: 18px; }
  .loading { color: #777; font-size: 14px; }
""" + _VIOLET_BUTTONS_CSS


# Barre des 4 onglets (Accueil, Bibliothèque, Découvrir, Profil) : EN HAUT sur
# le web (choix validé après comparaison haut/bas) ; l'app mobile Flutter aura
# la sienne en bas. Fixée en haut ; body.nav-visible réserve sa hauteur.
_NAV_POSITION_CSS = """
  #app-topbar { position: fixed; top: 0; left: 0; right: 0; z-index: 40; background: #fff; padding-top: env(safe-area-inset-top); box-shadow: 0 2px 12px rgba(15, 23, 42, 0.06); }
  body.nav-visible { padding-top: 76px; }
"""

# Thème sombre (Paramètres > Apparence) : inversion des couleurs de la page,
# avec les images/vidéos remises à l'endroit. Choix v1 : un seul jeu de CSS pour
# toutes les pages d'outils ; les emojis colorés sont inversés eux aussi.
_THEME_CSS = """
  html.wil-dark { filter: invert(1) hue-rotate(180deg); background: #fff; }
  html.wil-dark img, html.wil-dark video, html.wil-dark canvas { filter: invert(1) hue-rotate(180deg); }
"""

# Onboarding partagé entre "Analyser la vidéo" et "Analyser le script" :
# même structure en 9 écrans (objectif -> défi -> niche -> audience ->
# provenance -> vues moyennes -> expérience -> configuration ->
# complétion) avant que chaque outil ne prenne le relais avec son propre
# contenu (upload de fichier vidéo vs. zone de texte). Extrait ici pour
# éviter de dupliquer ~400 lignes identiques entre les deux pages.
_ONBOARDING_STYLE = """
  body { font-family: 'Inter', system-ui, sans-serif; -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale; background: #F8FAFC; }
  .step { display: none; }
  .step.active { display: block; }
  .step.active.dir-forward { animation: slideInRight 0.35s ease; }
  .step.active.dir-back { animation: slideInLeft 0.35s ease; }
  @keyframes slideInRight { from { transform: translateX(24px); opacity: 0; } to { transform: translateX(0); opacity: 1; } }
  @keyframes slideInLeft { from { transform: translateX(-24px); opacity: 0; } to { transform: translateX(0); opacity: 1; } }
  .progress-track { background: #E2E8F0; border-radius: 999px; height: 6px; overflow: hidden; }
  .progress-fill { background: linear-gradient(90deg, #2563EB, #38BDF8); height: 100%; border-radius: 999px; transition: width 0.35s ease; }
  .score-track { background: #E2E8F0; border-radius: 999px; height: 8px; overflow: hidden; }
  .score-fill { height: 100%; border-radius: 999px; transition: width 0.9s cubic-bezier(0.22, 1, 0.36, 1); }
  .niche-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 12px; }
  .niche-btn { position: relative; display: flex; align-items: center; gap: 10px; padding: 16px 14px; border-radius: 14px; background: #2563EB; border: 2px solid #2563EB; font-size: 15px; line-height: 1.3; font-weight: 600; color: #fff; text-align: left; cursor: pointer; transition: all 0.15s ease; }
  .niche-btn.selected, .challenge-btn.selected, .simple-btn.selected { background: #7C3AED; color: #fff; border-color: #5B21B6; }
  /* Boutons de réponse : bleus, violets dès qu'on pointe dessus (ou qu'on appuie), bleu nuit une fois choisis. */
  .niche-btn:not(.selected):hover, .niche-btn:not(.selected):active,
  .challenge-btn:not(.selected):hover, .challenge-btn:not(.selected):active,
  .simple-btn:not(.selected):hover, .simple-btn:not(.selected):active { background: #7C3AED; border-color: #7C3AED; }
  .challenge-btn:not(.selected):hover .challenge-desc, .challenge-btn:not(.selected):active .challenge-desc { color: #EDE9FE; }
  /* Coche sur le choix validé (les trois types de boutons) */
  .challenge-btn.selected::after, .simple-btn.selected::after { content: '✓'; position: absolute; top: 50%; right: 16px; margin-top: -12px; width: 24px; height: 24px; border-radius: 50%; background: #fff; color: #7C3AED; font-size: 14px; font-weight:700; line-height: 24px; text-align: center; animation: popIn 0.25s cubic-bezier(0.34, 1.56, 0.64, 1); }
  .niche-btn.selected::after { content: '✓'; position: absolute; top: -9px; right: -7px; width: 22px; height: 22px; border-radius: 50%; background: #fff; border: 2px solid #5B21B6; color: #7C3AED; font-size: 12px; font-weight:700; line-height: 18px; text-align: center; animation: popIn 0.25s cubic-bezier(0.34, 1.56, 0.64, 1); }
  .challenge-btn, .simple-btn, .niche-btn { transition: all 0.15s ease, transform 0.1s ease; }
  .challenge-btn:active, .simple-btn:active, .niche-btn:active { transform: scale(0.97); }
  .challenge-btn { display: block; position: relative; width: 100%; padding: 18px 54px 18px 20px; border-radius: 16px; background: #2563EB; border: 2px solid #2563EB; text-align: left; cursor: pointer; margin-bottom: 14px; }
  .challenge-btn.selected .challenge-title { color: #fff; }
  .challenge-btn.selected .challenge-desc { color: #EDE9FE; }
  .challenge-title { font-weight: 700; font-size: 17px; line-height: 1.3; color: #fff; }
  .challenge-desc { font-size: 15px; line-height: 1.4; color: #DBEAFE; margin-top: 4px; }
  .simple-btn { display: block; position: relative; width: 100%; padding: 18px 54px 18px 20px; border-radius: 16px; background: #2563EB; border: 2px solid #2563EB; text-align: left; cursor: pointer; margin-bottom: 12px; font-weight: 600; font-size: 17px; line-height: 1.3; color: #fff; }
  .glow-thumb { position: relative; width: 160px; margin: 0 auto; }
  .glow-thumb::before { content: ''; position: absolute; inset: -20px; background: radial-gradient(circle, rgba(37,99,235,0.25), transparent 70%); border-radius: 24px; z-index: 0; }
  .glow-thumb img { position: relative; z-index: 1; width: 100%; border-radius: 16px; box-shadow: 0 8px 24px rgba(15,23,42,0.15); object-fit: cover; aspect-ratio: 9/16; background: #E2E8F0; }
  #step-loading .glow-thumb::before { animation: glowPulse 1.8s ease-in-out infinite; }
  @keyframes glowPulse { 0%, 100% { opacity: 0.6; transform: scale(1); } 50% { opacity: 1; transform: scale(1.06); } }
  #loading-status-text { transition: opacity 0.25s ease; }
  .tab-btn { flex: 1; text-align: center; padding: 10px; border-radius: 999px; font-size: 13px; font-weight: 600; background: #2563EB; color: #fff; cursor: pointer; transition: all 0.15s ease; }
  .tab-btn.active { background: #0F172A; color: #fff; }
  .tab-btn:not(.active):hover, .tab-btn:not(.active):active { background: #7C3AED; }
  /* Cadres du rapport : fond sombre (comme les cartes de tarifs de référence), textes blancs. */
  .insight-card { background: #211932; border: 1px solid #3A2F55; border-radius: 16px; padding: 18px; margin-bottom: 12px; animation: cardIn 0.4s ease both; color: #FFFFFF; }
  .insight-card .text-slate-400, .insight-card .text-slate-500 { color: #B4B4BC; }
  .insight-card .text-slate-600, .insight-card .text-slate-700, .insight-card .text-slate-800, .insight-card .text-slate-900 { color: #FFFFFF; }
  .insight-card .text-blue-600, .insight-card .text-blue-700 { color: #C4B5FD; }
  .insight-card .score-track { background: rgba(255,255,255,0.14); }
  .insight-card .improve-icon { background: rgba(255,255,255,0.1); }
  .insight-card .copy-btn { color: #C4B5FD; }
  .insight-card .copy-btn:hover { color: #FFFFFF; }
  /* Titres de section : petits cadres bleus ajustés au texte. */
  .sec-title { display: inline-block; background: #2563EB; color: #FFFFFF !important; font-size: 12px; font-weight: 600; line-height: 1.2; padding: 3px 10px; border-radius: 8px; margin-bottom: 10px; letter-spacing: 0.01em; }
  /* Encadrés internes (ex. accroches réécrites) : bleus, textes blancs. */
  .insight-card .bg-slate-50, .insight-card .bg-slate-100 { background: #2563EB; }
  .insight-card .bg-slate-50 p, .insight-card .bg-slate-100 p, .insight-card .bg-slate-50 span:not(.copy-btn), .insight-card .bg-slate-100 span:not(.copy-btn) { color: #FFFFFF; }
  .insight-card .bg-slate-50 .copy-btn, .insight-card .bg-slate-100 .copy-btn { color: #FFFFFF; }
  @keyframes cardIn { from { transform: translateY(8px); opacity: 0; } to { transform: translateY(0); opacity: 1; } }
  .copy-btn { cursor: pointer; color: #94A3B8; transition: color 0.15s ease, transform 0.1s ease; }
  .copy-btn:hover { color: #2563EB; }
  .copy-btn:active { transform: scale(0.85); }
  .improve-icon { width: 40px; height: 40px; border-radius: 10px; background: #EFF6FF; display: flex; align-items: center; justify-content: center; flex-shrink: 0; }
  .dot-bounce { display: flex; gap: 8px; justify-content: center; margin-top: 28px; }
  .dot-bounce span { width: 12px; height: 12px; border-radius: 50%; background: #2563EB; display: inline-block; animation: dotBounce 1.4s infinite ease-in-out both; }
  .dot-bounce span:nth-child(1) { animation-delay: -0.32s; }
  .dot-bounce span:nth-child(2) { animation-delay: -0.16s; }
  @keyframes dotBounce { 0%, 80%, 100% { transform: scale(0); } 40% { transform: scale(1); } }
  @keyframes popIn { 0% { transform: scale(0.6); opacity: 0; } 100% { transform: scale(1); opacity: 1; } }
  .complete-emoji-wrap { position: relative; display: inline-block; }
  .complete-emoji { font-size: 56px; animation: popIn 0.5s cubic-bezier(0.34, 1.56, 0.64, 1); display: inline-block; }
  .sparkle { position: absolute; font-size: 18px; opacity: 0; animation: popIn 0.4s cubic-bezier(0.34, 1.56, 0.64, 1) both; }
  .sparkle-1 { top: -6px; left: -18px; animation-delay: 0.25s; }
  .sparkle-2 { top: -10px; right: -14px; animation-delay: 0.4s; }
  .sparkle-3 { bottom: 2px; right: -22px; animation-delay: 0.55s; }
  #mute-toggle-btn { transition: transform 0.15s ease, top 0.2s ease; }
  #mute-toggle-btn:active { transform: scale(0.9); }
  .nav-item { color: #6B7280; font-size: 11.5px; font-weight: 500; text-decoration: none; border-radius: 14px; margin: 8px 3px; transition: background 0.15s ease, color 0.15s ease; }
  .nav-item:hover { background: #F8FAFC; }
  .nav-item.active { color: #2563EB; font-weight: 700; background: #EFF6FF; }
  .nav-item svg { width: 24px; height: 24px; }
  .nav-item span { white-space: nowrap; }
  @media (max-width: 400px) { .nav-item { font-size: 10.5px; margin: 8px 2px; } }
""" + _NAV_POSITION_CSS + _THEME_CSS + _VIOLET_BUTTONS_CSS

_ONBOARDING_HEAD_ASSETS = """
    <script>
      (function () {
        try {
          var mode = localStorage.getItem('wilTheme') || 'light';
          var dark = mode === 'dark' || (mode === 'system' && window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches);
          document.documentElement.classList.toggle('wil-dark', dark);
        } catch (e) {}
      })();
    </script>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
    <script src="https://cdn.tailwindcss.com"></script>
    <script>
      tailwind.config = { theme: { extend: { fontFamily: { sans: ['Inter', 'system-ui', 'sans-serif'] } } } };
    </script>"""

_ONBOARDING_MUTE_BUTTON_HTML = """
        <button id="mute-toggle-btn" onclick="toggleMute()" type="button" title="Son"
                class="fixed top-4 right-4 z-50 w-9 h-9 rounded-full bg-white shadow-md flex items-center justify-center text-base">
          <span id="mute-toggle-icon">🔊</span>
        </button>"""


_TOPBAR_ICONS = {
    "home": '<path d="M3 11.5L12 4l9 7.5"/><path d="M5.5 10v10h13V10"/><path d="M10 20v-5h4v5"/>',
    "library": '<rect x="3.5" y="3.5" width="7" height="7" rx="1.8"/><rect x="13.5" y="3.5" width="7" height="7" rx="1.8"/><rect x="3.5" y="13.5" width="7" height="7" rx="1.8"/><rect x="13.5" y="13.5" width="7" height="7" rx="1.8"/>',
    "script": '<path d="M7 3h7l5 5v13H7z"/><path d="M14 3v5h5M10 13h6M10 17h4"/>',
    "profile": '<circle cx="12" cy="8" r="4"/><path d="M4.5 20.5c0-4 3.4-6 7.5-6s7.5 2 7.5 6"/>',
}


def _app_topbar_html(tt, active: str = "home") -> str:
    """
    Barre des 4 onglets (Accueil, Bibliothèque, Script, Profil) pour les
    pages d'outils : même rendu que sur /app, mais en liens vers
    /app#<onglet> (« Script » ouvre directement l'outil d'analyse de script). Masquée tant que l'onboarding est en cours (le JS du
    coeur d'onboarding la montre dès qu'on atteint le contenu de l'outil).
    """
    labels = {
        "home": tt("app_tab_home"),
        "library": tt("app_tab_library"),
        "script": tt("app_tab_script"),
        "profile": tt("app_tab_profile"),
    }
    lock_attr = " data-lock=" + chr(34) + "1" + chr(34)
    items = "".join(
        f'''<a href="{"/tools/write-script" if key == "script" else f"/app#{key}"}"{lock_attr if key in ("library", "script") else ""} class="nav-item{" active" if key == active else ""} flex-1 flex flex-col items-center justify-center gap-0.5 py-2">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">{_TOPBAR_ICONS[key]}</svg>
          <span>{labels[key]}</span></a>'''
        for key in ("home", "library", "script", "profile")
    )
    lock_script = (
        "<script>fetch('/api/me').then(function (r) { return r.json(); }).then(function (me) {"
        "if (me.paywall && !me.subscribed) { document.querySelectorAll('#app-topbar [data-lock] span').forEach(function (el) { el.textContent += ' 🔒'; }); }"
        "}).catch(function () {});</script>"
    )
    return (
        '<nav id="app-topbar" class="hidden">'
        f'<div class="max-w-md mx-auto flex px-2">{items}</div></nav>' + lock_script
    )



# Rapport d'analyse de compte : même rendu sur le tableau de bord (juste après
# l'analyse) et sur /report/<id> (retour après abonnement), d'où ce bloc partagé.
_ACCOUNT_REPORT_CSS = """
  .card { max-width: 480px; margin: 0 auto 16px; background: #211932; border: 1px solid #3A2F55; color: #FFFFFF;
          border-radius: 16px; padding: 28px; box-shadow: 0 1px 3px rgba(15,23,42,0.05);
          text-align: left; }
  .card a { color: #C4B5FD; }
  .loading { color: #B4B4BC; font-size: 14px; }
  .bar-bg { background: rgba(255,255,255,0.14); border-radius: 999px; height: 10px; overflow: hidden; }
  .bar-fill { background: #A78BFA; height: 100%; border-radius: 999px; }
  .chip { display: inline-block; background: #2563EB; color: white; padding: 6px 14px;
          border-radius: 999px; font-size: 13px; font-weight: 600; }
  .tag { display: inline-block; background: #EFF6FF; color: #1D4ED8; padding: 4px 12px;
         border-radius: 999px; font-size: 12px; margin: 3px; font-weight: 500; }
  ul.bullets { padding-left: 20px; margin: 8px 0; }
  ul.bullets li { margin-bottom: 6px; line-height: 1.5; font-size: 14px; }
"""

_ACCOUNT_REPORT_JS = r"""
const WIL_ACC = __L__;
function wilFmt(template, vars) {
  return template.replace(/\{(\w+)\}/g, function (_, k) { return (k in vars) ? vars[k] : '{' + k + '}'; });
}
function wilAccountReportHtml(data) {
  const stats = data.stats;
  const report = data.ai_report;
  const esc = wilPwEsc;
  let html = '';
  if (stats && stats.total_videos_analyzed > 0) {
    const scoreIcon = function (s) { return s <= 40 ? '🔴' : '🔵'; };
    const ratioLine = (stats.likes_followers_ratio !== null && stats.likes_followers_ratio !== undefined)
      ? '<p style="font-size:12px;color:#B4B4BC;margin:2px 0 0;">' + wilFmt(WIL_ACC.likesRatio, {ratio: stats.likes_followers_ratio}) + '</p>'
      : '';
    html += '<div class="card">' +
      '<p style="font-size:30px;font-weight:700;margin:0;">' + scoreIcon(stats.account_virality_score) + ' ' + stats.account_virality_score + '/100</p>' +
      '<p style="font-size:12px;color:#B4B4BC;margin:2px 0 14px;">' + WIL_ACC.viralityLabel + '</p>' +
      '<p style="font-size:13px;color:#E5E7EB;">' + wilFmt(WIL_ACC.videosAnalyzed, {count: stats.total_videos_analyzed, threshold: stats.viral_threshold_views / 1000}) + '</p>' +
      '<div class="bar-bg" style="margin-top:8px;"><div class="bar-fill" style="width:' + stats.viral_percentage + '%"></div></div>' +
      '<p style="margin-top:14px;font-size:14px;"><strong>🚀 ' + wilFmt(WIL_ACC.viralPct, {pct: stats.viral_percentage}) + '</strong> &nbsp;|&nbsp; <strong>' + wilFmt(WIL_ACC.nonViralPct, {pct: stats.non_viral_percentage}) + '</strong></p>' +
      '<p style="font-size:14px;">' + wilFmt(WIL_ACC.avgEngagement, {pct: stats.average_engagement_rate}) + '</p>' +
      ratioLine + (report && report.score_basis ? '<p style="font-size:12.5px;color:#B4B4BC;margin:8px 0 0;">' + esc(report.score_basis) + '</p>' : '') + '</div>';
    window.__wilAvgViews = stats.average_view_count || '';
  }
  if (report) {
    const strengths = (report.strengths || []).map(function (s) { return '<li>' + esc(s) + '</li>'; }).join('');
    const improvements = (report.improvements || []).map(function (s) { return '<li>' + esc(s) + '</li>'; }).join('');
    const hashtags = (report.suggested_hashtags || []).map(function (h) { return '<span class="tag">#' + esc(h) + '</span>'; }).join('');
    const hashtagDiag = report.hashtag_diagnosis
      ? '<p style="margin-top:16px;"><strong>🏷 ' + WIL_ACC.hashtagDiagnosis + '</strong></p><p style="font-size:14px;">' + esc(report.hashtag_diagnosis) + '</p>'
      : '';
    const nicheFocus = report.niche_focus_advice
      ? '<div style="background:#2563EB;border:1px solid #2563EB;color:#FFFFFF;border-radius:12px;padding:16px;margin:16px 0;">' +
        '<p style="font-weight:700;margin:0 0 8px;">🧭 ' + WIL_ACC.multiNiche + '</p>' +
        '<div>' + (report.niches_detected || []).map(function (n) { return '<span class="tag">' + esc(n) + '</span>'; }).join('') + '</div>' +
        '<p style="font-size:14px;margin:10px 0 0;">' + esc(report.niche_focus_advice) + '</p></div>'
      : '';
    html += '<div class="card">' +
      '<span class="chip">' + esc(report.niche || '') + '</span>' +
      '<p style="margin-top:14px;font-size:15px;line-height:1.5;">' + esc(report.summary || '') + '</p>' +
      nicheFocus +
      '<p style="margin-top:16px;"><strong>✅ ' + WIL_ACC.strengths + '</strong></p><ul class="bullets">' + strengths + '</ul>' +
      '<p><strong>📈 ' + WIL_ACC.improvements + '</strong></p><ul class="bullets">' + improvements + '</ul></div>';

    // Détail du profil : une barre bleue par catégorie, avec le conseil et l'exemple (comme dans le rapport vidéo).
    const cats = report.category_scores || {};
    const catKeys = ['profile', 'content', 'hooks', 'consistency', 'hashtags'].filter(function (k) { return cats[k]; });
    if (catKeys.length) {
      // Fond violet sombre et textes blancs, comme le rapport d'analyse d'une vidéo.
      html += '<div class="card" style="background:#211932;border-color:#3A2F55;color:#FFFFFF;"><p style="font-weight:700;margin:0 0 14px;color:#FFFFFF;">' + esc(WIL_ACC.catTitle) + '</p>' + catKeys.map(function (k) {
        const c = cats[k];
        const sc = Math.max(0, Math.min(100, Number(c.score) || 0));
        const color = sc <= 40 ? '#F87171' : '#A78BFA';
        return '<div style="margin-bottom:16px;"><div style="display:flex;justify-content:space-between;margin-bottom:4px;">' +
          '<span style="font-size:14px;font-weight:600;color:#FFFFFF;">' + esc(WIL_ACC.cat[k]) + '</span>' +
          '<span style="font-size:14px;font-weight:700;color:' + color + ';">' + sc + '</span></div>' +
          '<div class="bar-bg" style="background:rgba(255,255,255,0.14);"><div class="bar-fill" style="width:' + sc + '%;background:' + color + ';"></div></div>' +
          (c.comment ? '<p style="font-size:12.5px;color:#B4B4BC;margin:6px 0 0;">' + esc(c.comment) + '</p>' : '') +
          (c.tip ? '<p style="font-size:12.5px;color:#FFFFFF;margin:4px 0 0;"><b>' + esc(WIL_ACC.tip) + ' :</b> ' + esc(c.tip) + '</p>' : '') +
          (c.example ? '<p style="font-size:12.5px;color:#B4B4BC;font-style:italic;margin:2px 0 0;">' + esc(WIL_ACC.example) + ' : ' + esc(c.example) + '</p>' : '') + '</div>';
      }).join('') + '</div>';
    }

    // Plan d'action de la semaine
    if ((report.action_plan || []).length) {
      html += '<div class="card"><p style="font-weight:700;margin:0 0 6px;">🎯 ' + esc(WIL_ACC.planTitle) + '</p><ol style="padding-left:20px;margin:8px 0 0;">' +
        report.action_plan.map(function (a) { return '<li style="margin-bottom:8px;line-height:1.5;font-size:14px;">' + esc(a) + '</li>'; }).join('') + '</ol></div>';
    }

    // Idées de vidéos à tourner
    if ((report.content_ideas || []).length) {
      html += '<div class="card"><p style="font-weight:700;margin:0 0 6px;">🎬 ' + esc(WIL_ACC.ideasTitle) + '</p>' +
        report.content_ideas.map(function (idea) {
          return '<div style="background:#2563EB;border:1px solid #2563EB;color:#FFFFFF;border-radius:12px;padding:12px 14px;margin-top:10px;">' +
            '<p style="font-weight:700;font-size:14px;margin:0 0 4px;">' + esc(idea.title) + '</p>' +
            (idea.hook ? '<p style="font-size:13px;color:#FFFFFF;margin:0 0 4px;font-weight:600;">' + esc(WIL_ACC.ideaHook) + ' : « ' + esc(idea.hook) + ' »</p>' : '') +
            (idea.why ? '<p style="font-size:12.5px;color:rgba(255,255,255,0.85);margin:0;">' + esc(idea.why) + '</p>' : '') + '</div>';
        }).join('') + '</div>';
    }

    // Bio : 2 versions plus efficaces, copiables
    if ((report.bio_rewrites || []).length) {
      html += '<div class="card"><p style="font-weight:700;margin:0 0 6px;">✍️ ' + esc(WIL_ACC.bioTitle) + '</p>' +
        report.bio_rewrites.map(function (b) {
          return '<div style="display:flex;align-items:center;justify-content:space-between;gap:10px;background:#2563EB;border:1px solid #2563EB;color:#FFFFFF;border-radius:12px;padding:10px 14px;margin-top:10px;">' +
            '<span style="font-size:14px;line-height:1.4;">' + esc(b) + '</span>' +
            '<button type="button" data-t="' + esc(b) + '" onclick="try{navigator.clipboard.writeText(this.dataset.t);this.textContent=\'✓\';}catch(e){}" ' +
            'style="flex-shrink:0;border:0;background:rgba(255,255,255,0.22);color:#fff;border-radius:8px;padding:6px 10px;font-size:12px;font-weight:700;cursor:pointer;" title="' + esc(WIL_ACC.copy) + '">📋</button></div>';
        }).join('') + '</div>';
    }

    html += '<div class="card">' + hashtagDiag.replace('margin-top:16px;', 'margin-top:0;') +
      '<p style="margin-top:' + (hashtagDiag ? '16px' : '0') + ';"><strong>' + WIL_ACC.suggestedHashtags + '</strong></p>' +
      '<div style="margin-top:6px;">' + hashtags + '</div></div>';
    window.__wilNicheCategory = report.niche_category || '';
  }
  if (!html) {
    html = '<div class="card"><p class="loading">' + WIL_ACC.unavailable + '</p></div>';
  }
  return html;
}
"""


def _account_report_js(tt) -> str:
    labels = {
        "likesRatio": tt("dash_likes_ratio"),
        "viralityLabel": tt("dash_virality_score_label"),
        "videosAnalyzed": tt("dash_videos_analyzed"),
        "viralPct": tt("dash_viral_pct"),
        "nonViralPct": tt("dash_non_viral_pct"),
        "avgEngagement": tt("dash_avg_engagement"),
        "hashtagDiagnosis": tt("dash_hashtag_diagnosis"),
        "multiNiche": tt("dash_multi_niche_title"),
        "strengths": tt("dash_strengths"),
        "improvements": tt("dash_improvements"),
        "suggestedHashtags": tt("dash_suggested_hashtags"),
        "unavailable": tt("dash_analysis_unavailable"),
        "catTitle": tt("dash_category_title"),
        "cat": {
            "profile": tt("dash_cat_profile"),
            "content": tt("dash_cat_content"),
            "hooks": tt("dash_cat_hooks"),
            "consistency": tt("dash_cat_consistency"),
            "hashtags": tt("dash_cat_hashtags"),
        },
        "tip": tt("res_tip_label"),
        "example": tt("res_example_label"),
        "planTitle": tt("dash_action_plan"),
        "ideasTitle": tt("dash_content_ideas"),
        "ideaHook": tt("dash_idea_hook"),
        "bioTitle": tt("dash_bio_rewrites"),
        "copy": tt("dash_copy"),
    }
    return _ACCOUNT_REPORT_JS.replace("__L__", _js_json(labels))


def _locked_feature_page(tt, lang: str, active: str, return_path: str) -> str:
    """Page affichée à la place d'un outil réservé aux abonnés (menu gardé, barre d'onglets visible)."""
    return f"""
    <html lang="{lang}">
      <head>
        <title>Wil App</title>
        <link rel="icon" type="image/x-icon" href="/favicon.ico?v=2">
        <link rel="icon" type="image/png" sizes="192x192" href="/static/favicon-192.png?v=2">
        <link rel="apple-touch-icon" href="/static/favicon-192.png?v=2">
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">{_ONBOARDING_HEAD_ASSETS}
        <style>{_ONBOARDING_STYLE}</style>
      </head>
      <body class="text-slate-900 nav-visible">{_app_topbar_html(tt, active)}
        <div class="max-w-md mx-auto px-5 py-10"><div id="locked"></div></div>
        <script>
{paywall.ui_js(tt)}
          document.getElementById('app-topbar').classList.remove('hidden');
          document.getElementById('locked').innerHTML = wilNoticeHtml(WIL_PW.featTitle, WIL_PW.featSub, {_js_json(return_path)});
        </script>
      </body>
    </html>
    """


def _onboarding_steps_html(
    tt, niche_buttons: str, content_step_id: str, complete_onclick: str | None = None
) -> str:
    """
    Étapes 1 à 9 de l'onboarding, identiques entre les outils. Seul
    `content_step_id` change : c'est l'étape suivante propre à chaque
    outil (upload vidéo ou zone de script) que le bouton "Commencer" de
    l'écran de complétion doit viser. `complete_onclick` remplace cette
    navigation par une action JS (page /onboarding autonome : mémoriser
    les réponses puis ouvrir /app).
    """
    complete_action = complete_onclick or f"goToStep('{content_step_id}', 100, true)"
    age_consent_html = tt("onboarding_age_consent").format(
        terms=f'<a href="/terms" target="_blank" rel="noopener" class="text-blue-600 underline">{tt("set_terms")}</a>',
        privacy=f'<a href="/privacy" target="_blank" rel="noopener" class="text-blue-600 underline">{tt("set_privacy")}</a>',
    )
    return f"""
          <div id="onboarding-header" class="flex items-center gap-3 mb-6">
            <a href="#" onclick="goBackStep(); return false;" class="text-slate-400 hover:text-slate-700">←</a>
            <div class="progress-track flex-1"><div id="progress-fill" class="progress-fill" style="width:11%"></div></div>
          </div>

          <!-- ÉTAPE 1 : objectif principal -->
          <div id="step-goal" class="step active">
            <h1 class="text-xl font-bold mb-1">{tt("onboarding_goal_title")}</h1>
            <p class="text-sm text-slate-500 mb-6">{tt("onboarding_goal_subtitle")}</p>
            <button type="button" class="simple-btn goal-btn" onclick="selectGoal('views', this)">{tt("onboarding_goal_views")}</button>
            <button type="button" class="simple-btn goal-btn" onclick="selectGoal('engagement', this)">{tt("onboarding_goal_engagement")}</button>
            <button type="button" class="simple-btn goal-btn" onclick="selectGoal('fanbase', this)">{tt("onboarding_goal_fanbase")}</button>
            <button type="button" class="simple-btn goal-btn" onclick="selectGoal('collabs', this)">{tt("onboarding_goal_collabs")}</button>
            <button type="button" class="simple-btn goal-btn" onclick="selectGoal('other', this)">{tt("onboarding_goal_other")}</button>
            <label class="flex items-start gap-3 mt-4 mb-4 text-sm text-slate-600 leading-snug cursor-pointer">
              <input id="age-check" type="checkbox" class="mt-0.5 w-5 h-5 shrink-0 accent-blue-600" onchange="updateGoalNext()">
              <span>{age_consent_html}</span>
            </label>
            <button id="goal-next-btn" disabled onclick="goToStep('step-challenge', 22, true)"
                    class="w-full mt-2 py-3.5 rounded-xl bg-slate-200 text-slate-400 font-bold text-sm transition">
              {tt("onboarding_next")}
            </button>
          </div>

          <!-- ÉTAPE 2 : plus gros défi -->
          <div id="step-challenge" class="step">
            <h1 class="text-xl font-bold mb-6">{tt("onboarding_challenge_title")}</h1>
            <button type="button" class="challenge-btn" onclick="selectChallenge('followers', this)">
              <div class="challenge-title">👤 {tt("onboarding_challenge_followers_title")}</div>
              <div class="challenge-desc">{tt("onboarding_challenge_followers_desc")}</div>
            </button>
            <button type="button" class="challenge-btn" onclick="selectChallenge('engagement', this)">
              <div class="challenge-title">💬 {tt("onboarding_challenge_engagement_title")}</div>
              <div class="challenge-desc">{tt("onboarding_challenge_engagement_desc")}</div>
            </button>
            <button type="button" class="challenge-btn" onclick="selectChallenge('reach', this)">
              <div class="challenge-title">▶️ {tt("onboarding_challenge_reach_title")}</div>
              <div class="challenge-desc">{tt("onboarding_challenge_reach_desc")}</div>
            </button>
            <button id="challenge-next-btn" disabled onclick="goToStep('step-niche', 33, true)"
                    class="w-full mt-2 py-3.5 rounded-xl bg-slate-200 text-slate-400 font-bold text-sm transition">
              {tt("onboarding_next")}
            </button>
          </div>

          <!-- ÉTAPE 3 : niche (sélection multiple) -->
          <div id="step-niche" class="step">
            <h1 class="text-xl font-bold mb-1">{tt("onboarding_niche_title")}</h1>
            <p class="text-sm text-slate-500 mb-1">{tt("onboarding_niche_subtitle")}</p>
            <p class="text-xs text-slate-400 mb-4">{tt("onboarding_niche_multi_hint")}</p>
            <div class="niche-grid">{niche_buttons}</div>
            <button id="niche-next-btn" disabled onclick="goToStep('step-audience', 44, true)"
                    class="w-full mt-6 py-3.5 rounded-xl bg-slate-200 text-slate-400 font-bold text-sm transition">
              {tt("onboarding_next")}
            </button>
          </div>

          <!-- ÉTAPE 4 : âge de l'audience -->
          <div id="step-audience" class="step">
            <h1 class="text-xl font-bold mb-1">{tt("onboarding_audience_title")}</h1>
            <p class="text-sm text-slate-500 mb-6">{tt("onboarding_audience_subtitle")}</p>
            <button type="button" class="challenge-btn audience-opt" onclick="selectAudience('teens', this)">
              <div class="challenge-title">{tt("onboarding_audience_teens")}</div>
              <div class="challenge-desc">{tt("onboarding_audience_teens_desc")}</div>
            </button>
            <button type="button" class="challenge-btn audience-opt" onclick="selectAudience('young_adults', this)">
              <div class="challenge-title">{tt("onboarding_audience_young_adults")}</div>
              <div class="challenge-desc">{tt("onboarding_audience_young_adults_desc")}</div>
            </button>
            <button type="button" class="challenge-btn audience-opt" onclick="selectAudience('adults', this)">
              <div class="challenge-title">{tt("onboarding_audience_adults")}</div>
              <div class="challenge-desc">{tt("onboarding_audience_adults_desc")}</div>
            </button>
            <button type="button" class="challenge-btn audience-opt" onclick="selectAudience('general', this)">
              <div class="challenge-title">{tt("onboarding_audience_general")}</div>
              <div class="challenge-desc">{tt("onboarding_audience_general_desc")}</div>
            </button>
            <button id="audience-next-btn" disabled onclick="goToStep('step-source', 55, true)"
                    class="w-full mt-2 py-3.5 rounded-xl bg-slate-200 text-slate-400 font-bold text-sm transition">
              {tt("onboarding_next")}
            </button>
          </div>

          <!-- ÉTAPE 5 : provenance -->
          <div id="step-source" class="step">
            <h1 class="text-xl font-bold mb-6">{tt("onboarding_source_title")}</h1>
            <button type="button" class="simple-btn source-btn" onclick="selectSource('tiktok', this)">🎵 {tt("onboarding_source_tiktok")}</button>
            <button type="button" class="simple-btn source-btn" onclick="selectSource('instagram', this)">📸 {tt("onboarding_source_instagram")}</button>
            <button type="button" class="simple-btn source-btn" onclick="selectSource('reddit', this)">👽 {tt("onboarding_source_reddit")}</button>
            <button type="button" class="simple-btn source-btn" onclick="selectSource('google', this)">🔎 {tt("onboarding_source_google")}</button>
            <button type="button" class="simple-btn source-btn" onclick="selectSource('friend', this)">👥 {tt("onboarding_source_friend")}</button>
            <button type="button" class="simple-btn source-btn" onclick="selectSource('other', this)">✨ {tt("onboarding_source_other")}</button>
            <button id="source-next-btn" disabled onclick="advanceFromSource()"
                    class="w-full mt-2 py-3.5 rounded-xl bg-slate-200 text-slate-400 font-bold text-sm transition">
              {tt("onboarding_next")}
            </button>
          </div>

          <!-- ÉTAPE 6 : vues moyennes (sautée si déjà connue via le tableau de bord) -->
          <div id="step-views" class="step">
            <h1 class="text-xl font-bold mb-1">{tt("onboarding_views_title")}</h1>
            <p class="text-sm text-slate-500 mb-6">{tt("onboarding_views_subtitle")}</p>
            <button type="button" class="simple-btn views-btn" onclick="selectViews(500, this)">{tt("onboarding_views_lt1000")}</button>
            <button type="button" class="simple-btn views-btn" onclick="selectViews(3000, this)">{tt("onboarding_views_1k_5k")}</button>
            <button type="button" class="simple-btn views-btn" onclick="selectViews(12000, this)">{tt("onboarding_views_5k_20k")}</button>
            <button type="button" class="simple-btn views-btn" onclick="selectViews(35000, this)">{tt("onboarding_views_20k_50k")}</button>
            <button type="button" class="simple-btn views-btn" onclick="selectViews(75000, this)">{tt("onboarding_views_gt50k")}</button>
            <button id="views-next-btn" disabled onclick="goToStep('step-experience', 77, true)"
                    class="w-full mt-2 py-3.5 rounded-xl bg-slate-200 text-slate-400 font-bold text-sm transition">
              {tt("onboarding_next")}
            </button>
          </div>

          <!-- ÉTAPE 7 : niveau d'expérience -->
          <div id="step-experience" class="step">
            <h1 class="text-xl font-bold mb-6">{tt("onboarding_experience_title")}</h1>
            <button type="button" class="challenge-btn experience-opt" onclick="selectExperience('beginner', this)">
              <div class="challenge-title">{tt("onboarding_experience_beginner")}</div>
              <div class="challenge-desc">{tt("onboarding_experience_beginner_desc")}</div>
            </button>
            <button type="button" class="challenge-btn experience-opt" onclick="selectExperience('starting', this)">
              <div class="challenge-title">{tt("onboarding_experience_starting")}</div>
              <div class="challenge-desc">{tt("onboarding_experience_starting_desc")}</div>
            </button>
            <button type="button" class="challenge-btn experience-opt" onclick="selectExperience('advanced', this)">
              <div class="challenge-title">{tt("onboarding_experience_advanced")}</div>
              <div class="challenge-desc">{tt("onboarding_experience_advanced_desc")}</div>
            </button>
            <button type="button" class="challenge-btn experience-opt" onclick="selectExperience('pro', this)">
              <div class="challenge-title">{tt("onboarding_experience_pro")}</div>
              <div class="challenge-desc">{tt("onboarding_experience_pro_desc")}</div>
            </button>
            <button id="experience-next-btn" disabled onclick="enterSetupStep()"
                    class="w-full mt-2 py-3.5 rounded-xl bg-slate-200 text-slate-400 font-bold text-sm transition">
              {tt("onboarding_next")}
            </button>
          </div>

          <!-- ÉTAPE 8 : configuration (transition automatique) -->
          <div id="step-setup" class="step text-center">
            <div class="dot-bounce mt-24"><span></span><span></span><span></span></div>
            <p class="mt-8 font-semibold text-slate-700">{tt("onboarding_setup_text")}</p>
          </div>

          <!-- ÉTAPE 9 : complétion de l'onboarding -->
          <div id="step-complete" class="step text-center">
            <div class="mt-16 mb-4">
              <div class="complete-emoji-wrap">
                <span class="complete-emoji">📣</span>
                <span class="sparkle sparkle-1">✨</span>
                <span class="sparkle sparkle-2">⭐</span>
                <span class="sparkle sparkle-3">✨</span>
              </div>
            </div>
            <p class="inline-block bg-green-50 text-green-700 text-xs font-bold px-3 py-1 rounded-full mb-4">✅ {tt("onboarding_complete_badge")}</p>
            <h1 class="text-2xl font-bold mb-3">{tt("onboarding_complete_title")}</h1>
            <p class="text-sm text-slate-500 mb-8">{tt("onboarding_complete_subtitle")}</p>
            <button onclick="{complete_action}"
                    class="w-full py-3.5 rounded-xl bg-blue-600 text-white font-bold text-sm transition hover:bg-blue-700">
              {tt("onboarding_complete_start_btn")}
            </button>
          </div>"""


def _onboarding_js_core(
    niche_category: str,
    account_avg_views: str,
    lang: str,
    content_step_id: str,
    allow_skip: bool = True,
) -> str:
    """
    État, audio synthétisé (jamais de fichier audio copié — voir le
    commentaire dans la doc de la route ci-dessous), navigation avant/
    arrière et fonctions de sélection de l'onboarding, identiques entre
    les deux outils. `content_step_id` est l'étape propre à chaque outil
    qui suit l'écran de complétion (seule variation).

    Mémoire : les réponses sont sauvegardées dans localStorage
    ("wilOnboarding") dès la fin de l'onboarding. Si elles existent déjà
    (`allow_skip`), la page saute directement à `content_step_id` :
    l'utilisateur ne refait jamais l'onboarding à chaque visite. La page
    /onboarding elle-même passe allow_skip=False.
    """
    apply_stored_js = (
        f"""
          (function applyStoredOnboarding() {{
            const stored = loadOnboarding();
            if (!stored || !stored.niches || stored.niches.length === 0 || !stored.ageConfirmed) return;
            selectedGoal = stored.goal || '';
            selectedChallenge = stored.challenge || '';
            selectedAudience = stored.audience || '';
            selectedSource = stored.source || '';
            selectedExperience = stored.experience || '';
            if (selectedNiches.length === 0) {{ selectedNiches = stored.niches.slice(); }}
            if (!accountAvgViewsFromUrl && stored.avgViews) {{ accountAvgViewsFinal = String(stored.avgViews); }}
            onboardingSkipped = true;
            goToStep('{content_step_id}', 100, true);
          }})();"""
        if allow_skip
        else ""
    )
    return f"""
          const nicheCategoryFromUrl = "{niche_category}";
          const accountAvgViewsFromUrl = "{account_avg_views}";
          const uiLang = "{lang}";
          const MAX_NICHES = 3;
          let selectedNiches = [];
          let selectedGoal = '';
          let selectedChallenge = '';
          let selectedAudience = '';
          let selectedSource = '';
          let selectedExperience = '';
          let accountAvgViewsFinal = accountAvgViewsFromUrl;
          let currentStepId = 'step-goal';
          let onboardingSkipped = false;

          const WIL_ONBOARDING_KEY = 'wilOnboarding';
          const WIL_HISTORY_KEY = 'wilHistory';

          function saveOnboarding() {{
            try {{
              localStorage.setItem(WIL_ONBOARDING_KEY, JSON.stringify({{
                goal: selectedGoal, challenge: selectedChallenge, niches: selectedNiches,
                audience: selectedAudience, source: selectedSource, avgViews: accountAvgViewsFinal,
                experience: selectedExperience, ageConfirmed: true, savedAt: Date.now()
              }}));
            }} catch (e) {{}}
          }}

          function loadOnboarding() {{
            try {{ return JSON.parse(localStorage.getItem(WIL_ONBOARDING_KEY) || 'null'); }} catch (e) {{ return null; }}
          }}

          function saveHistoryEntry(entry) {{
            try {{
              const list = JSON.parse(localStorage.getItem(WIL_HISTORY_KEY) || '[]');
              // Un rapport déjà dans l'historique n'y est pas ajouté une 2e fois (ex. rapport rouvert depuis l'historique).
              if (entry.rid && list.some(function (e) {{ return e.rid === entry.rid; }})) return;
              list.unshift(entry);
              localStorage.setItem(WIL_HISTORY_KEY, JSON.stringify(list.slice(0, 50)));
            }} catch (e) {{}}
          }}

          let audioCtx = null;
          let masterGain = null;
          let ambientStarted = false;
          let audioMuted = false;

          function ensureAudioContext() {{
            if (!audioCtx) {{
              const Ctx = window.AudioContext || window.webkitAudioContext;
              if (!Ctx) return;
              audioCtx = new Ctx();
              masterGain = audioCtx.createGain();
              masterGain.gain.value = audioMuted ? 0 : 0.15;
              masterGain.connect(audioCtx.destination);
            }}
            if (audioCtx.state === 'suspended') {{ audioCtx.resume(); }}
          }}

          function startAmbient() {{
            ensureAudioContext();
            if (!audioCtx || ambientStarted) return;
            ambientStarted = true;

            const filter = audioCtx.createBiquadFilter();
            filter.type = 'lowpass';
            filter.frequency.value = 900;
            filter.connect(masterGain);
            filter.frequency.linearRampToValueAtTime(1400, audioCtx.currentTime + 12);

            const freqs = [130.81, 164.81, 196.00];
            freqs.forEach(function (f, i) {{
              const osc = audioCtx.createOscillator();
              osc.type = 'sine';
              osc.frequency.value = f;
              const oscGain = audioCtx.createGain();
              oscGain.gain.value = 0;
              osc.connect(oscGain);
              oscGain.connect(filter);
              osc.start();
              oscGain.gain.linearRampToValueAtTime(0.32 / freqs.length, audioCtx.currentTime + 2 + i * 0.3);

              const lfo = audioCtx.createOscillator();
              lfo.frequency.value = 0.08 + i * 0.02;
              const lfoGain = audioCtx.createGain();
              lfoGain.gain.value = 3;
              lfo.connect(lfoGain);
              lfoGain.connect(osc.frequency);
              lfo.start();
            }});
          }}

          function playTapSound() {{
            if (audioMuted || !audioCtx) return;
            const osc = audioCtx.createOscillator();
            osc.type = 'sine';
            osc.frequency.value = 880;
            const g = audioCtx.createGain();
            g.gain.value = 0.3;
            osc.connect(g);
            // Branché directement (pas via masterGain, réglé bas pour l'ambiance) : le son
            // de sélection reste bien audible sans rendre l'ambiance plus forte.
            g.connect(audioCtx.destination);
            osc.start();
            g.gain.exponentialRampToValueAtTime(0.001, audioCtx.currentTime + 0.2);
            osc.stop(audioCtx.currentTime + 0.21);
          }}

          function toggleMute() {{
            audioMuted = !audioMuted;
            ensureAudioContext();
            startAmbient();
            if (masterGain) {{ masterGain.gain.linearRampToValueAtTime(audioMuted ? 0 : 0.15, audioCtx.currentTime + 0.2); }}
            document.getElementById('mute-toggle-icon').textContent = audioMuted ? '🔇' : '🔊';
          }}

          document.addEventListener('click', function initAudioOnce() {{
            startAmbient();
            document.removeEventListener('click', initAudioOnce);
          }}, {{ once: true }});

          function animateNumber(el, to, duration) {{
            const startTime = performance.now();
            function step(ts) {{
              const progress = Math.min((ts - startTime) / duration, 1);
              el.textContent = Math.round(progress * to) + '/100';
              if (progress < 1) {{ requestAnimationFrame(step); }}
            }}
            requestAnimationFrame(step);
          }}

          function setLoadingText(text) {{
            const el = document.getElementById('loading-status-text');
            el.style.opacity = 0;
            setTimeout(function () {{ el.textContent = text; el.style.opacity = 1; }}, 250);
          }}

          const BACK_TARGETS = {{
            'step-challenge': ['step-goal', 11],
            'step-niche': ['step-challenge', 22],
            'step-audience': ['step-niche', 33],
            'step-source': ['step-audience', 44],
            'step-views': ['step-source', 55],
            '{content_step_id}': ['step-experience', 77]
          }};

          if (nicheCategoryFromUrl) {{
            try {{
              const preBtn = document.querySelector('.niche-btn[data-niche="' + CSS.escape(nicheCategoryFromUrl) + '"]');
              if (preBtn) {{ toggleNiche(nicheCategoryFromUrl, preBtn); }}
            }} catch (e) {{}}
          }}

          const ONBOARDING_STEP_IDS = ['step-goal', 'step-challenge', 'step-niche', 'step-audience', 'step-source', 'step-views', 'step-experience', 'step-setup', 'step-complete'];
          function isOnboardingStep(stepId) {{ return ONBOARDING_STEP_IDS.indexOf(stepId) !== -1; }}

          function goToStep(stepId, progressPct, showHeader, direction) {{
            document.querySelectorAll('.step').forEach(function (s) {{ s.classList.remove('active', 'dir-forward', 'dir-back'); }});
            const el = document.getElementById(stepId);
            el.classList.add('active');
            el.classList.add(direction === 'back' ? 'dir-back' : 'dir-forward');
            currentStepId = stepId;
            // Hors onboarding (contenu de l'outil, chargement, résultats) : la barre des
            // 4 onglets reste en haut et la flèche de retour ramène à l'accueil.
            const inTool = !isOnboardingStep(stepId);
            const header = document.getElementById('onboarding-header');
            header.style.display = (showHeader || (inTool && stepId !== 'step-loading')) ? 'flex' : 'none';
            const track = header.querySelector('.progress-track');
            if (track) {{ track.style.display = inTool ? 'none' : ''; }}
            document.getElementById('progress-fill').style.width = progressPct + '%';
            const topbar = document.getElementById('app-topbar');
            if (topbar) {{ topbar.classList.toggle('hidden', !inTool); }}
            document.body.classList.toggle('nav-visible', inTool && !!topbar);
            const muteBtn = document.getElementById('mute-toggle-btn');
            if (muteBtn) {{ muteBtn.style.top = (inTool && topbar) ? '84px' : '16px'; }}
            window.scrollTo(0, 0);
          }}

          function goBackStep() {{
            if (!isOnboardingStep(currentStepId)) {{ window.location.href = '/app'; return; }}
            if (currentStepId === 'step-goal') {{ window.location.href = '/'; return; }}
            if (currentStepId === 'step-experience') {{
              if (accountAvgViewsFromUrl) {{ goToStep('step-source', 55, true, 'back'); }} else {{ goToStep('step-views', 66, true, 'back'); }}
              return;
            }}
            const target = BACK_TARGETS[currentStepId];
            if (target) {{ goToStep(target[0], target[1], true, 'back'); }}
          }}

          function advanceFromSource() {{
            if (accountAvgViewsFromUrl) {{ goToStep('step-experience', 77, true); }} else {{ goToStep('step-views', 66, true); }}
          }}

          function enterSetupStep() {{
            saveOnboarding();
            goToStep('step-setup', 88, false);
            setTimeout(function () {{ goToStep('step-complete', 100, false); }}, 2200);
          }}

          function toggleNiche(niche, btnEl) {{
            playTapSound();
            const idx = selectedNiches.indexOf(niche);
            if (idx !== -1) {{
              selectedNiches.splice(idx, 1);
              btnEl.classList.remove('selected');
            }} else {{
              if (selectedNiches.length >= MAX_NICHES) return;
              selectedNiches.push(niche);
              btnEl.classList.add('selected');
            }}
            var btn = document.getElementById('niche-next-btn');
            if (selectedNiches.length > 0) {{
              btn.disabled = false;
              btn.className = 'w-full mt-6 py-3.5 rounded-xl bg-blue-600 text-white font-bold text-sm transition hover:bg-blue-700';
            }} else {{
              btn.disabled = true;
              btn.className = 'w-full mt-6 py-3.5 rounded-xl bg-slate-200 text-slate-400 font-bold text-sm transition';
            }}
          }}

          function updateGoalNext() {{
            var ageOk = !!(document.getElementById('age-check') && document.getElementById('age-check').checked);
            var ready = !!selectedGoal && ageOk;
            var btn = document.getElementById('goal-next-btn');
            btn.disabled = !ready;
            btn.className = ready
              ? 'w-full mt-2 py-3.5 rounded-xl bg-blue-600 text-white font-bold text-sm transition hover:bg-blue-700'
              : 'w-full mt-2 py-3.5 rounded-xl bg-slate-200 text-slate-400 font-bold text-sm transition';
          }}

          function selectGoal(value, btnEl) {{
            playTapSound();
            selectedGoal = value;
            document.querySelectorAll('.goal-btn').forEach(function (b) {{ b.classList.remove('selected'); }});
            btnEl.classList.add('selected');
            updateGoalNext();
          }}

          function selectChallenge(challenge, btnEl) {{
            playTapSound();
            selectedChallenge = challenge;
            document.querySelectorAll('#step-challenge .challenge-btn').forEach(function (b) {{ b.classList.remove('selected'); }});
            btnEl.classList.add('selected');
            var btn = document.getElementById('challenge-next-btn');
            btn.disabled = false;
            btn.className = 'w-full mt-2 py-3.5 rounded-xl bg-blue-600 text-white font-bold text-sm transition hover:bg-blue-700';
          }}

          function selectAudience(value, btnEl) {{
            playTapSound();
            selectedAudience = value;
            document.querySelectorAll('.audience-opt').forEach(function (b) {{ b.classList.remove('selected'); }});
            btnEl.classList.add('selected');
            var btn = document.getElementById('audience-next-btn');
            btn.disabled = false;
            btn.className = 'w-full mt-2 py-3.5 rounded-xl bg-blue-600 text-white font-bold text-sm transition hover:bg-blue-700';
          }}

          function selectSource(value, btnEl) {{
            playTapSound();
            selectedSource = value;
            document.querySelectorAll('.source-btn').forEach(function (b) {{ b.classList.remove('selected'); }});
            btnEl.classList.add('selected');
            var btn = document.getElementById('source-next-btn');
            btn.disabled = false;
            btn.className = 'w-full mt-2 py-3.5 rounded-xl bg-blue-600 text-white font-bold text-sm transition hover:bg-blue-700';
          }}

          function selectViews(value, btnEl) {{
            playTapSound();
            accountAvgViewsFinal = String(value);
            document.querySelectorAll('.views-btn').forEach(function (b) {{ b.classList.remove('selected'); }});
            btnEl.classList.add('selected');
            var btn = document.getElementById('views-next-btn');
            btn.disabled = false;
            btn.className = 'w-full mt-2 py-3.5 rounded-xl bg-blue-600 text-white font-bold text-sm transition hover:bg-blue-700';
          }}

          function selectExperience(value, btnEl) {{
            playTapSound();
            selectedExperience = value;
            document.querySelectorAll('.experience-opt').forEach(function (b) {{ b.classList.remove('selected'); }});
            btnEl.classList.add('selected');
            var btn = document.getElementById('experience-next-btn');
            btn.disabled = false;
            btn.className = 'w-full mt-2 py-3.5 rounded-xl bg-blue-600 text-white font-bold text-sm transition hover:bg-blue-700';
          }}

          function copyText(text) {{
            if (navigator.clipboard) {{ navigator.clipboard.writeText(text).catch(function () {{}}); }}
          }}

          function switchTab(tab) {{
            document.getElementById('tab-stats').classList.toggle('hidden', tab !== 'stats');
            document.getElementById('tab-improvements').classList.toggle('hidden', tab !== 'improvements');
            document.getElementById('tabbtn-stats').classList.toggle('active', tab === 'stats');
            document.getElementById('tabbtn-improvements').classList.toggle('active', tab === 'improvements');
          }}

          // Barres et notes du rapport : bleues (rouge seulement pour une note très faible, jamais d'orange).
          function scoreColor(score) {{
            return score <= 40 ? '#DC2626' : '#2563EB';
          }}
{apply_stored_js}"""


@app.get("/tools/analyze-account", response_class=HTMLResponse)
def tool_analyze_account_page(request: Request):
    """
    Page d'onboarding avant la connexion TikTok — même structure que
    "Analyser la vidéo"/"Analyser le script" (objectif -> défi -> niche
    -> audience -> provenance -> vues moyennes -> expérience ->
    configuration -> complétion), suivie d'un écran "Connecte ton compte
    TikTok" au lieu d'un upload/d'une zone de texte : il n'y a rien
    d'autre à fournir ici, la vraie analyse se fait automatiquement sur
    le tableau de bord une fois connecté (voir tiktok_callback).

    Contrairement à la vidéo/au script, la niche n'est jamais envoyée
    au backend depuis cette page : /api/analyze-account la détecte déjà
    depuis les vraies vidéos du compte, la redemander à l'utilisateur
    serait à la fois redondant et trompeur. Seul `main_challenge` est
    transmis, encodé dans le "state" OAuth (voir tiktok_login), pour
    orienter l'angle des conseils sans jamais inventer de statistique.
    """
    lang = _detect_ui_lang(request)
    tt = lambda key: t(lang, key)  # noqa: E731

    niche_buttons = "".join(
        f'''<button type="button" class="niche-btn" data-niche="{n}" onclick="toggleNiche('{n}', this)">
              <span class="text-lg">{NICHE_EMOJIS.get(n, "✨")}</span>
              <span>{niche_label(lang, n)}</span>
            </button>'''
        for n in NICHE_CATEGORIES
    )

    return f"""
    <html lang="{lang}">
      <head>
        <title>{tt("tool_account_title")} — Wil App</title>
        <link rel="icon" type="image/x-icon" href="/favicon.ico?v=2">
        <link rel="icon" type="image/png" sizes="192x192" href="/static/favicon-192.png?v=2">
        <link rel="apple-touch-icon" href="/static/favicon-192.png?v=2">
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">{_ONBOARDING_HEAD_ASSETS}
        <style>{_ONBOARDING_STYLE}</style>
      </head>
      <body class="text-slate-900">{_ONBOARDING_MUTE_BUTTON_HTML}{_app_topbar_html(tt)}
        <div class="max-w-md mx-auto px-5 py-6">
{_onboarding_steps_html(tt, niche_buttons, "step-account")}

          <!-- ÉTAPE 10 : connexion TikTok -->
          <div id="step-account" class="step text-center">
            <div class="text-6xl mt-10 mb-6">🔗</div>
            <h1 class="text-xl font-bold mb-1">{tt("tool_account_title")}</h1>
            <p class="text-sm text-slate-500 mb-8">{tt("tool_account_subtitle")}</p>
            <button onclick="connectTikTok()"
                    class="w-full py-3.5 rounded-xl bg-blue-600 text-white font-bold text-sm transition hover:bg-blue-700">
              {tt("tool_account_connect_btn")}
            </button>
            <p class="text-xs text-slate-400 mt-3">{tt("trust_line")}</p>
          </div>

        </div>

        <script>
{_onboarding_js_core("", "", lang, "step-account")}

          function connectTikTok() {{
            window.location.href = '/auth/tiktok/login?main_challenge=' + encodeURIComponent(selectedChallenge);
          }}
        </script>
      </body>
    </html>
    """


@app.get("/tools/analyze-video", response_class=HTMLResponse)
def tool_analyze_video_page(request: Request, niche_category: str = "", account_avg_views: str = ""):
    """
    Page dédiée pour l'analyse approfondie d'une vidéo importée (upload +
    analyse de la vidéo brute par Gemini, images et son). Reçoit le contexte du compte (niche, moyenne de
    vues) en paramètres d'URL, transmis par le tableau de bord au clic sur
    le bouton "Analyser la vidéo" — cette page n'a plus besoin de session.

    Parcours en onboarding complet à plusieurs écrans (objectif, défi,
    niche, audience, provenance, vues moyennes, expérience, écran de
    configuration, écran de complétion) -> upload -> chargement par
    étapes -> résultat en onglets, inspiré de la structure d'une app
    concurrente ("Go Viral"). Les écrans purement déclaratifs (choix de
    l'utilisateur sur lui-même) sont repris fidèlement. En revanche, ses
    statistiques de vues/likes prédites, son graphique de simulation et
    ses témoignages sont fabriqués (vérifié en comparant plusieurs vidéos
    dans leur app : même animation générique à chaque fois, aucun vrai
    calcul derrière, avis clients inventés) — Wil App ne les reprend pas.
    À la place : un vrai score de viralité basé sur l'analyse réelle du
    hook/rythme (RÈGLE D'OR N°1 : jamais inventé).
    """
    lang = _detect_ui_lang(request)
    tt = lambda key: t(lang, key)  # noqa: E731

    niche_buttons = "".join(
        f'''<button type="button" class="niche-btn" data-niche="{n}" onclick="toggleNiche('{n}', this)">
              <span class="text-lg">{NICHE_EMOJIS.get(n, "✨")}</span>
              <span>{niche_label(lang, n)}</span>
            </button>'''
        for n in NICHE_CATEGORIES
    )

    return f"""
    <html lang="{lang}">
      <head>
        <title>{tt("tool_video_title")} — Wil App</title>
        <link rel="icon" type="image/x-icon" href="/favicon.ico?v=2">
        <link rel="icon" type="image/png" sizes="192x192" href="/static/favicon-192.png?v=2">
        <link rel="apple-touch-icon" href="/static/favicon-192.png?v=2">
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">{_ONBOARDING_HEAD_ASSETS}
        <style>{_ONBOARDING_STYLE}</style>
      </head>
      <body class="text-slate-900">{_ONBOARDING_MUTE_BUTTON_HTML}{_app_topbar_html(tt)}
        <div class="max-w-md mx-auto px-5 py-6">
{_onboarding_steps_html(tt, niche_buttons, "step-upload")}

          <!-- ÉTAPE 10 : upload -->
          <div id="step-upload" class="step">
            <h1 class="text-xl font-bold mb-1">{tt("tool_video_title")}</h1>
            <p class="text-sm text-slate-500 mb-6">{tt("tool_video_subtitle")}</p>
            <label for="upload-video-input" id="upload-dropzone" class="block cursor-pointer text-center"
                   style="border:3px dashed #8B5CF6;border-radius:28px;background:#C4B5FD;padding:36px 20px;">
              <div id="upload-dropzone-empty">
                <svg class="mx-auto" width="56" height="56" viewBox="0 0 48 48" fill="none" stroke="#5B21B6" stroke-width="5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M24 31V9"/><path d="M13 20L24 9l11 11"/><path d="M6 30v7a3 3 0 0 0 3 3h30a3 3 0 0 0 3-3v-7"/>
                </svg>
                <p class="font-semibold text-xl text-slate-900 mt-5 leading-snug">{tt("upload_dropzone_title")}</p>
                <p class="text-sm text-slate-700 mt-3">{tt("upload_dropzone_formats")}</p>
              </div>
              <img id="upload-thumb-preview" alt="" class="hidden mx-auto rounded-2xl" style="max-height:260px;object-fit:cover;" />
            </label>
            <input id="upload-video-input" type="file" accept="video/*" class="hidden" onchange="onVideoSelected(event)" />
            <p id="upload-file-hint" class="text-center text-xs text-slate-400 mt-3 break-all"></p>
            <p class="font-semibold text-sm text-center mt-6 mb-3">{tt("tool_video_published_q")}</p>
            <div class="flex gap-3">
              <button type="button" id="published-yes-btn" onclick="setPublished(true)"
                      class="flex-1 py-3 rounded-xl border-2 border-slate-200 text-slate-600 font-semibold text-sm transition">{tt("tool_video_published_yes")}</button>
              <button type="button" id="published-no-btn" onclick="setPublished(false)"
                      class="flex-1 py-3 rounded-xl border-2 border-slate-200 text-slate-600 font-semibold text-sm transition">{tt("tool_video_published_no")}</button>
            </div>
            <button id="upload-launch-btn" disabled onclick="launchAnalysis()"
                    class="w-full mt-4 py-3.5 rounded-xl bg-slate-200 text-slate-400 font-bold text-sm transition">
              {tt("tool_video_analyze_btn")}
            </button>
            <div id="upload-error" class="text-center text-sm text-red-600 mt-3"></div>
          </div>

          <!-- ÉTAPE 11 : chargement -->
          <div id="step-loading" class="step text-center">
            <div class="glow-thumb mt-10">
              <img id="loading-thumb-preview" alt="" />
            </div>
            <p id="loading-status-text" class="mt-8 font-semibold text-slate-700">{tt("loading_upload")}</p>
          </div>

          <!-- ÉTAPE 12 : résultat -->
          <div id="step-results" class="step">
            <div class="flex items-center justify-between mb-4">
              <span class="font-bold text-lg">Wil App</span>
              <button onclick="resetFlow()" class="text-xs font-semibold text-blue-600 hover:text-blue-700">{tt("tool_video_analyze_btn")}</button>
            </div>

            <div class="glow-thumb mb-5" style="width:110px;">
              <img id="result-thumb-preview" alt="" />
            </div>

            <div id="locked-report" class="hidden"></div>
            <div id="full-report">
            <h2 class="text-lg font-bold mb-4">{tt("results_smart_insights")}</h2>

            <div class="insight-card">
              <div class="flex items-center justify-between mb-2">
                <span class="sec-title" style="margin-bottom:0">{tt("results_viral_potential")}</span>
                <span id="viral-score-value" class="font-bold text-blue-600">—/100</span>
              </div>
              <div class="score-track"><div id="viral-score-bar" class="score-fill" style="width:0%"></div></div>
              <p id="score-basis-text" class="text-sm text-slate-400 mt-2"></p>
            </div>

            <div class="grid grid-cols-2 gap-3">
              <div class="insight-card">
                <p class="sec-title">{tt("results_niche_label")}</p>
                <p id="result-niche-value" class="text-sm text-slate-600"></p>
              </div>
              <div class="insight-card">
                <div class="flex items-center justify-between mb-1">
                  <p class="sec-title" style="margin-bottom:0">Hashtags</p>
                  <span class="copy-btn text-xs" onclick="copyText(document.getElementById('result-hashtags-value').textContent)">📋</span>
                </div>
                <p id="result-hashtags-value" class="text-sm text-blue-600"></p>
              </div>
            </div>

            <div class="insight-card">
              <div class="flex items-center justify-between mb-1">
                <p class="sec-title">{tt("results_caption_label")}</p>
                <span class="copy-btn text-xs" onclick="copyText(document.getElementById('result-caption-value').textContent)">📋</span>
              </div>
              <p id="result-caption-value" class="text-sm text-slate-600"></p>
            </div>

            <div class="flex gap-2 bg-slate-100 rounded-full p-1 my-5">
              <div id="tabbtn-stats" class="tab-btn active" onclick="switchTab('stats')">{tt("results_tab_stats")}</div>
              <div id="tabbtn-improvements" class="tab-btn" onclick="switchTab('improvements')">{tt("results_tab_improvements")}</div>
            </div>

            <div id="tab-improvements" class="hidden">
              <div class="insight-card">
                <div class="flex items-start gap-3">
                  <div class="improve-icon">🎬</div>
                  <div class="flex-1">
                    <p class="sec-title">{tt("tool_video_hook_real")}</p>
                    <p id="result-hook-value" class="text-sm text-slate-600 italic"></p>
                  </div>
                </div>
              </div>
              <div class="insight-card">
                <div class="flex items-start gap-3">
                  <div class="improve-icon">✅</div>
                  <div class="flex-1">
                    <p class="sec-title">{tt("dash_strengths")}</p>
                    <ul id="result-strengths-value" class="text-sm text-slate-600 list-disc pl-4 space-y-1"></ul>
                  </div>
                </div>
              </div>
              <div class="insight-card">
                <div class="flex items-start gap-3">
                  <div class="improve-icon">⚠️</div>
                  <div class="flex-1">
                    <p class="sec-title">{tt("tool_video_weaknesses")}</p>
                    <ul id="result-weaknesses-value" class="text-sm text-slate-600 list-disc pl-4 space-y-1"></ul>
                  </div>
                </div>
              </div>
              <div class="insight-card">
                <div class="flex items-start gap-3">
                  <div class="improve-icon">🎯</div>
                  <div class="flex-1">
                    <p class="sec-title">{tt("tool_video_to_break_through")}</p>
                    <ul id="result-actions-value" class="text-sm text-slate-600 list-disc pl-4 space-y-1"></ul>
                  </div>
                </div>
              </div>
              <div id="rewrites-card" class="insight-card hidden">
                <div class="flex items-start gap-3">
                  <div class="improve-icon">✍️</div>
                  <div class="flex-1">
                    <p class="sec-title">{tt("res_rewrites_title")}</p>
                    <div id="result-rewrites-value" class="space-y-2"></div>
                  </div>
                </div>
              </div>
              <div id="plan-card" class="insight-card hidden">
                <div class="flex items-start gap-3">
                  <div class="improve-icon">🎬</div>
                  <div class="flex-1">
                    <p class="sec-title">{tt("res_plan_title")}</p>
                    <ol id="result-plan-value" class="text-sm text-slate-600 list-decimal pl-4 space-y-1"></ol>
                  </div>
                </div>
              </div>
            </div>

            <div id="tab-stats">
              <div class="insight-card">
                <p class="sec-title">{tt("results_viral_potential")}</p>
                <p id="stats-score-value" class="text-3xl font-bold text-blue-600 mb-1">—/100</p>
                <p id="stats-score-basis" class="text-xs text-slate-400"></p>
              </div>
              <div class="insight-card">
                <p class="sec-title">{tt("results_categories_title")}</p>
                <div id="stats-categories" class="space-y-4"></div>
              </div>
              <div id="timeline-card" class="insight-card hidden">
                <p class="sec-title">{tt("res_timeline_title")}</p>
                <div id="stats-timeline" class="space-y-4"></div>
              </div>
              <div id="policy-card" class="insight-card hidden">
                <p class="sec-title">⚠️ {tt("results_policy_title")}</p>
                <ul id="policy-issues" class="text-sm text-slate-600 list-disc pl-4 space-y-1"></ul>
              </div>
              <div id="estimate-card" class="insight-card hidden">
                <p class="sec-title">{tt("est_title")}</p>
                <p id="estimate-band" class="text-sm font-bold text-blue-600 mb-2"></p>
                <div id="estimate-numbers" class="grid grid-cols-3 gap-2 text-center mb-2"></div>
                <p id="estimate-basis" class="text-sm text-slate-600 mb-1"></p>
                <p id="estimate-disclaimer" class="text-xs text-slate-400"></p>
                <div id="feedback-block" class="mt-4 pt-4 border-t border-slate-100">
                  <p class="font-semibold text-sm mb-3">{tt("est_feedback_q")}</p>
                  <div id="feedback-buttons" class="flex gap-2">
                    <button type="button" onclick="sendFeedback('yes')" class="flex-1 py-2.5 rounded-xl border-2 border-slate-200 text-sm font-semibold text-slate-700 hover:border-blue-600 transition">{tt("est_feedback_yes")}</button>
                    <button type="button" onclick="sendFeedback('roughly')" class="flex-1 py-2.5 rounded-xl border-2 border-slate-200 text-sm font-semibold text-slate-700 hover:border-blue-600 transition">{tt("est_feedback_roughly")}</button>
                    <button type="button" onclick="sendFeedback('no')" class="flex-1 py-2.5 rounded-xl border-2 border-slate-200 text-sm font-semibold text-slate-700 hover:border-blue-600 transition">{tt("est_feedback_no")}</button>
                  </div>
                  <p id="feedback-message" class="text-sm mt-2"></p>
                </div>
              </div>
              <div class="insight-card">
                <p class="sec-title">{tt("results_niche_label")}</p>
                <p id="stats-niche-value" class="text-sm text-slate-600"></p>
                <p id="niche-mismatch-note" class="hidden text-xs text-blue-600 mt-1">{tt("niche_detected_note")}</p>
              </div>
            </div>

            <div id="improve-block" class="mt-6 hidden">
              <div id="improve-cta">
                <p class="text-sm text-slate-500 text-center mb-2">{tt("improve_hint")}</p>
                <button id="improve-btn" type="button" onclick="improveScript()"
                        class="block w-full py-4 rounded-xl bg-blue-600 text-white text-center font-bold text-lg shadow-md hover:bg-violet-600 transition disabled:opacity-60">
                  {tt("improve_btn")}
                </button>
                <p id="improve-error" class="text-center text-sm text-red-600 mt-2"></p>
              </div>
              <div id="improved-card" class="insight-card hidden">
                <div class="flex items-center justify-between mb-2">
                  <p class="sec-title" style="margin-bottom:0">{tt("improve_result_title")}</p>
                  <span class="copy-btn text-xs" onclick="copyText(document.getElementById('improved-text').textContent)">📋</span>
                </div>
                <p id="improved-text" class="text-sm leading-relaxed" style="white-space:pre-wrap;"></p>
              </div>
            </div>

            <a href="/tools/analyze-account"
               class="block w-full mt-6 py-4 rounded-xl bg-blue-600 text-white text-center font-bold text-lg shadow-md hover:bg-violet-600 transition">
              🔗 {tt("hero_cta")}
            </a>
            <div style="position:sticky;bottom:16px;text-align:right;height:0;overflow:visible;pointer-events:none;">
              <button id="copy-report-btn" type="button" onclick="copyReport()" title="{tt("copy_report")}" aria-label="{tt("copy_report")}"
                      style="pointer-events:auto;position:relative;top:-44px;width:44px;height:44px;border-radius:9999px;border:0;background:#2563EB;color:#fff;font-size:20px;line-height:1;cursor:pointer;box-shadow:0 4px 14px rgba(37,99,235,0.35);transition:background 0.15s ease;"
                      onmouseover="this.style.background='#7C3AED'" onmouseout="this.style.background='#2563EB'">📋</button>
            </div>
            </div>
          </div>

        </div>

        <script>
{_onboarding_js_core(niche_category, account_avg_views, lang, "step-upload")}
{paywall.ui_js(tt)}

          const LOADING_STAGES = ["{tt("loading_upload")}", "{tt("loading_watching")}", "{tt("loading_analyzing")}", "{tt("loading_insights")}"];
          const OPTIMIZING = "{tt("loading_optimizing")}";
          const CAT_LABELS = {{
            hook: "{tt("cat_hook")}",
            visual_engagement: "{tt("cat_visual")}",
            storytelling: "{tt("cat_story")}",
            call_to_action: "{tt("cat_cta")}"
          }};
          const BAND_LABELS = {{
            well_below: "{tt("est_band_well_below")}",
            below: "{tt("est_band_below")}",
            around: "{tt("est_band_around")}",
            above: "{tt("est_band_above")}",
            well_above: "{tt("est_band_well_above")}"
          }};
          const PHASE_LABELS = {{ opening: "{tt("res_phase_opening")}", middle: "{tt("res_phase_middle")}", ending: "{tt("res_phase_ending")}" }};
          const VERDICT_LABELS = {{ strong: "{tt("res_verdict_strong")}", ok: "{tt("res_verdict_ok")}", weak: "{tt("res_verdict_weak")}" }};
          const VERDICT_COLORS = {{ strong: "#4ADE80", ok: "#A78BFA", weak: "#F87171" }};
          const TIP_LABEL = "{tt("res_tip_label")}";
          const EXAMPLE_LABEL = "{tt("res_example_label")}";
          const EST_LABELS = {{ views: "{tt("est_views")}", likes: "{tt("est_likes")}", comments: "{tt("est_comments")}" }};
          let selectedFile = null;
          let thumbDataUrl = '';
          let alreadyPublished = null;
          let currentAnalysisId = null;
          let currentReportId = '';
          let currentReport = null;
          const NL = String.fromCharCode(10);
          const RT = {{
            title: "{tt("results_smart_insights")}", score: "{tt("results_viral_potential")}", niche: "{tt("results_niche_label")}",
            caption: "{tt("results_caption_label")}", hook: "{tt("tool_video_hook_real")}", strengths: "{tt("dash_strengths")}",
            weaknesses: "{tt("tool_video_weaknesses")}", actions: "{tt("tool_video_to_break_through")}",
            rewrites: "{tt("res_rewrites_title")}", plan: "{tt("res_plan_title")}", cats: "{tt("results_categories_title")}",
            timeline: "{tt("res_timeline_title")}", policy: "{tt("results_policy_title")}", est: "{tt("est_title")}"
          }};

          // Le rapport affiché, en texte brut (à coller dans une note, un message, un document…).
          function reportToText(d) {{
            const out = [];
            const section = function (title, lines) {{
              const rows = (lines || []).filter(Boolean);
              if (rows.length) {{ out.push('', title.toUpperCase(), rows.join(NL)); }}
            }};
            const bullets = function (list) {{ return (list || []).map(function (x) {{ return '• ' + x; }}); }};
            out.push('WIL APP — ' + RT.title);
            out.push(RT.score + ' : ' + (d.virality_score != null ? d.virality_score : 0) + '/100');
            if (d.score_basis) out.push(d.score_basis);
            section(RT.niche, [d.niche]);
            section('Hashtags', [(d.suggested_hashtags || []).map(function (h) {{ return '#' + h; }}).join(' ')]);
            section(RT.caption, [d.suggested_caption]);
            section(RT.hook, [(d.hook_excerpt ? '« ' + d.hook_excerpt + ' »' : '') + (d.hook_type ? ' — ' + d.hook_type : '')]);
            section(RT.strengths, bullets(d.strengths));
            section(RT.weaknesses, bullets(d.weaknesses));
            section(RT.actions, bullets(d.action_plan));
            section(RT.rewrites, (d.hook_rewrites || []).map(function (r) {{ return '• « ' + r + ' »'; }}));
            section(RT.plan, (d.shooting_plan || []).map(function (x, i) {{ return (i + 1) + '. ' + x; }}));
            const cats = d.category_scores || {{}};
            section(RT.cats, Object.keys(CAT_LABELS).filter(function (k) {{ return cats[k]; }}).map(function (k) {{
              const c = cats[k];
              return (CAT_LABELS[k] || k) + ' : ' + c.score + '/100' + (c.comment ? NL + '  ' + c.comment : '') +
                (c.tip ? NL + '  ' + TIP_LABEL + ' : ' + c.tip : '') + (c.example ? NL + '  ' + EXAMPLE_LABEL + ' : ' + c.example : '');
            }}));
            section(RT.timeline, (d.timeline || []).map(function (t) {{
              return (PHASE_LABELS[t.phase] || t.phase) + (t.moment ? ' (' + t.moment + ')' : '') + ' [' + (VERDICT_LABELS[t.verdict] || '') + '] : ' +
                t.what_happens + (t.advice ? NL + '  → ' + t.advice : '');
            }}));
            if (d.policy_check && d.policy_check.status === 'risk') section(RT.policy, bullets(d.policy_check.issues));
            if (d.estimate && d.estimate.basis) section(RT.est, [d.estimate.basis]);
            return out.join(NL);
          }}

          function copyReport() {{
            if (!currentReport) return;
            const btn = document.getElementById('copy-report-btn');
            const done = function () {{
              btn.textContent = '✓';
              setTimeout(function () {{ btn.textContent = '📋'; }}, 1600);
            }};
            const text = reportToText(currentReport);
            if (navigator.clipboard && navigator.clipboard.writeText) {{
              navigator.clipboard.writeText(text).then(done).catch(function () {{}});
            }}
          }}
          const IMPROVE_LABELS = {{ btn: "{tt("improve_btn")}", loading: "{tt("improve_loading")}" }};
          const IMPROVED_KEY = 'wilImproved';

          // Script corrigé gardé sur l'appareil, par rapport : on le réaffiche sans refaire appel à l'IA.
          function improvedRead() {{
            try {{ return JSON.parse(localStorage.getItem(IMPROVED_KEY) || '{{}}') || {{}}; }} catch (e) {{ return {{}}; }}
          }}
          function improvedSave(id, text) {{
            try {{
              const all = improvedRead();
              all[id] = {{ts: Date.now(), text: text}};
              const kept = {{}};
              Object.keys(all).sort(function (a, b) {{ return all[b].ts - all[a].ts; }}).slice(0, 20).forEach(function (k) {{ kept[k] = all[k]; }});
              localStorage.setItem(IMPROVED_KEY, JSON.stringify(kept));
            }} catch (e) {{}}
          }}
          function showImproved(text) {{
            document.getElementById('improved-text').textContent = text;
            document.getElementById('improved-card').classList.remove('hidden');
            document.getElementById('improve-cta').classList.add('hidden');
          }}

          // « Améliorer mon script » : le serveur corrige le script de la vidéo avec les défauts du rapport (même longueur).
          function improveScript() {{
            if (!currentReportId) return;
            const btn = document.getElementById('improve-btn');
            const err = document.getElementById('improve-error');
            const restore = function () {{ btn.disabled = false; btn.textContent = IMPROVE_LABELS.btn; }};
            const reportId = currentReportId;
            err.textContent = '';
            btn.disabled = true;
            btn.textContent = IMPROVE_LABELS.loading;
            fetch('/api/improve-script?' + new URLSearchParams({{report_id: reportId, ui_lang: uiLang}}).toString())
              .then(function (r) {{ return r.json().then(function (data) {{ return {{ok: r.ok, status: r.status, data: data}}; }}); }})
              .then(function (res) {{
                if (!res.ok) {{ err.textContent = wilErrText(res.data, res.status); restore(); return; }}
                improvedSave(reportId, res.data.improved_script);
                showImproved(res.data.improved_script);
              }})
              .catch(function (e) {{
                err.textContent = "{tt("common_network_error")}" + ' ' + (e && e.message ? e.message : e);
                restore();
              }});
          }}

          function escapeHtml(text) {{
            return String(text == null ? '' : text).replace(/[&<>"']/g, function (c) {{
              return {{'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}}[c];
            }});
          }}

          function updateLaunchBtn() {{
            const btn = document.getElementById('upload-launch-btn');
            const ready = selectedFile && alreadyPublished !== null;
            btn.disabled = !ready;
            btn.className = ready
              ? 'w-full mt-4 py-3.5 rounded-xl bg-blue-600 text-white font-bold text-sm transition hover:bg-blue-700'
              : 'w-full mt-4 py-3.5 rounded-xl bg-slate-200 text-slate-400 font-bold text-sm transition';
          }}

          function setPublished(value) {{
            alreadyPublished = value;
            const on = 'flex-1 py-3 rounded-xl border-2 border-blue-600 bg-blue-50 text-blue-700 font-semibold text-sm transition';
            const off = 'flex-1 py-3 rounded-xl border-2 border-slate-200 text-slate-600 font-semibold text-sm transition';
            document.getElementById('published-yes-btn').className = value ? on : off;
            document.getElementById('published-no-btn').className = value ? off : on;
            updateLaunchBtn();
          }}

          function onVideoSelected(event) {{
            const file = event.target.files && event.target.files[0];
            if (!file) return;
            selectedFile = file;
            document.getElementById('upload-file-hint').textContent = file.name;
            const videoEl = document.createElement('video');
            videoEl.src = URL.createObjectURL(file);
            videoEl.muted = true;
            videoEl.addEventListener('loadeddata', function () {{
              videoEl.currentTime = Math.min(0.5, (videoEl.duration || 1) / 2);
            }});
            videoEl.addEventListener('seeked', function () {{
              const canvas = document.createElement('canvas');
              canvas.width = videoEl.videoWidth || 360;
              canvas.height = videoEl.videoHeight || 640;
              const ctx = canvas.getContext('2d');
              ctx.drawImage(videoEl, 0, 0, canvas.width, canvas.height);
              thumbDataUrl = canvas.toDataURL('image/jpeg', 0.85);
              document.getElementById('upload-thumb-preview').src = thumbDataUrl;
              document.getElementById('upload-thumb-preview').classList.remove('hidden');
              document.getElementById('upload-dropzone-empty').classList.add('hidden');
            }});

            updateLaunchBtn();
          }}

          function resetFlow() {{
            try {{ history.replaceState(null, '', location.pathname); }} catch (e) {{}}
            document.getElementById('upload-video-input').value = '';
            selectedFile = null;
            alreadyPublished = null;
            currentAnalysisId = null;
            document.getElementById('published-yes-btn').className = 'flex-1 py-3 rounded-xl border-2 border-slate-200 text-slate-600 font-semibold text-sm transition';
            document.getElementById('published-no-btn').className = 'flex-1 py-3 rounded-xl border-2 border-slate-200 text-slate-600 font-semibold text-sm transition';
            document.getElementById('upload-thumb-preview').removeAttribute('src');
            document.getElementById('upload-thumb-preview').classList.add('hidden');
            document.getElementById('upload-dropzone-empty').classList.remove('hidden');
            document.getElementById('upload-file-hint').textContent = '';
            updateLaunchBtn();
            document.getElementById('upload-error').textContent = '';
            goToStep('step-upload', 100, true);
          }}

          const INTERRUPTED = "{tt("upload_interrupted")}";
          function sleep(ms) {{ return new Promise(function (resolve) {{ setTimeout(resolve, ms); }}); }}
          function safeJson(r) {{ return r.json().catch(function () {{ return {{}}; }}); }}
          function waitOnline() {{
            if (navigator.onLine !== false) return Promise.resolve();
            return new Promise(function (resolve) {{
              const done = function () {{ window.removeEventListener('online', done); resolve(); }};
              window.addEventListener('online', done);
              setTimeout(done, 20000);
            }});
          }}
          // Réessaie après une coupure réseau ou une erreur de passerelle (502/503/504), jamais sur une erreur 4xx :
          // une coupure passagère sur mobile ne doit pas faire échouer toute l'analyse.
          async function fetchRetry(url, options, tries) {{
            let lastError = null;
            for (let attempt = 0; attempt < tries; attempt++) {{
              if (attempt > 0) await sleep(Math.min(1000 * Math.pow(2, attempt - 1), 8000));
              await waitOnline();
              try {{
                const r = await fetch(url, options);
                if ([502, 503, 504].indexOf(r.status) === -1) return r;
                lastError = new Error('http ' + r.status);
              }} catch (e) {{ lastError = e; }}
            }}
            throw lastError;
          }}

          // ---- Optimisation avant envoi : le temps d'envoi dépend surtout de la ligne montante du téléphone, donc on envoie
          // moins d'octets. Une vidéo de téléphone (10 à 20 Mb/s) est recodée en 720p / ~1,6 Mb/s (accélération matérielle,
          // plusieurs fois plus vite que la durée de la vidéo) : 5 à 10 fois plus légère, largement suffisante pour l'IA.
          // Le son est conservé tel quel. Au moindre souci (navigateur trop ancien, codec non géré, son perdu, trop long,
          // gain faible), on envoie le fichier d'origine : jamais pire qu'avant.
          const OPTIMIZE_MIN_BYTES = 20 * 1024 * 1024;
          const OPTIMIZE_MIN_BITRATE = 3000000;
          const OPTIMIZE_SHORT_SIDE = 720;
          const OPTIMIZE_VIDEO_BITRATE = 1600000;
          const MEDIABUNNY_URL = '/static/vendor/mediabunny-1.61.1.min.mjs';  // hébergé chez nous (empreinte vérifiée), licence MPL-2.0 : mediabunny-LICENSE.txt
          async function prepareUploadBlob(file, onOptimize, force) {{
            if (!force && file.size < OPTIMIZE_MIN_BYTES) return file;
            if (!(window.VideoEncoder && window.VideoDecoder)) return file;
            let conversion = null;
            let timer = null;
            try {{
              const M = await import(MEDIABUNNY_URL);
              const input = new M.Input({{source: new M.BlobSource(file), formats: M.ALL_FORMATS}});
              const track = await input.getPrimaryVideoTrack();
              if (!track) return file;
              const duration = await input.computeDuration();
              if (!force && file.size * 8 / Math.max(duration, 1) < OPTIMIZE_MIN_BITRATE) return file;  // déjà léger
              const hadAudio = !!(await input.getPrimaryAudioTrack());
              const video = {{codec: 'avc', bitrate: OPTIMIZE_VIDEO_BITRATE, frameRate: 30}};
              const short = Math.min(track.displayWidth, track.displayHeight);
              if (short > OPTIMIZE_SHORT_SIDE) {{
                const k = OPTIMIZE_SHORT_SIDE / short;
                video.width = Math.round(track.displayWidth * k / 2) * 2;
                video.height = Math.round(track.displayHeight * k / 2) * 2;
                video.fit = 'fill';
              }}
              const output = new M.Output({{format: new M.Mp4OutputFormat(), target: new M.BufferTarget()}});
              conversion = await M.Conversion.init({{input: input, output: output, video: video}});
              if (!conversion.isValid) return file;
              if (hadAudio && (conversion.discardedTracks || []).some(function (d) {{ return d.track && d.track.type === 'audio'; }})) return file;
              conversion.onProgress = function (p) {{ onOptimize(p); }};
              let timedOut = false;
              timer = setTimeout(function () {{ timedOut = true; try {{ conversion.cancel(); }} catch (e) {{}} }}, Math.max(45000, duration * 1500 + 30000));
              await conversion.execute();
              clearTimeout(timer);
              if (timedOut) return file;
              const blob = new Blob([output.target.buffer], {{type: 'video/mp4'}});
              return blob.size > 0 && blob.size < file.size * 0.75 ? blob : file;
            }} catch (e) {{
              try {{ if (conversion) conversion.cancel(); }} catch (e2) {{}}
              return file;
            }} finally {{
              if (timer) clearTimeout(timer);
            }}
          }}

          // 1) envoi de la vidéo par morceaux de 4 Mo (chacun réessayé), 2) analyse lancée en arrière-plan sur le serveur,
          // 3) petites requêtes toutes les 3 s jusqu'au résultat : plus aucune requête longue qui reste muette pendant des minutes.
          const UPLOAD_PARALLEL = 3;
          async function runVideoAnalysis(onProgress, onUploaded, onOptimize) {{
            const file = await prepareUploadBlob(selectedFile, onOptimize || function () {{}});
            const startRes = await fetchRetry('/api/video-upload/start', {{
              method: 'POST', headers: {{'Content-Type': 'application/json'}},
              body: JSON.stringify({{size: file.size, mime: file.type || selectedFile.type || 'video/mp4'}})
            }}, 4);
            const start = await safeJson(startRes);
            if (!startRes.ok) return {{ok: false, status: startRes.status, data: start}};
            const total = Math.max(1, Math.ceil(file.size / start.chunk_size));
            // Plusieurs morceaux en même temps : la ligne reste toujours remplie (plus d'attente entre deux morceaux).
            let nextChunk = 0;
            let sent = 0;
            let failure = null;
            const worker = async function () {{
              while (!failure) {{
                const i = nextChunk++;
                if (i >= total) return;
                const blob = file.slice(i * start.chunk_size, Math.min(file.size, (i + 1) * start.chunk_size));
                const r = await fetchRetry('/api/video-upload/' + start.upload_id + '/' + i, {{
                  method: 'PUT', headers: {{'Content-Type': 'application/octet-stream'}}, body: blob
                }}, 8);
                if (r.status === 404) {{ failure = {{ok: false, status: 404, data: {{detail: INTERRUPTED}}}}; return; }}
                if (!r.ok) {{ failure = {{ok: false, status: r.status, data: await safeJson(r)}}; return; }}
                sent++;
                onProgress(sent / total);
              }}
            }};
            await Promise.all(Array.from({{length: Math.min(UPLOAD_PARALLEL, total)}}, worker));
            if (failure) return failure;
            const form = new FormData();
            form.append('account_avg_views', accountAvgViewsFinal);
            form.append('niche_category', selectedNiches[0] || '');
            form.append('main_challenge', selectedChallenge);
            form.append('ui_lang', uiLang);
            form.append('already_published', alreadyPublished ? 'true' : 'false');
            const fin = await fetchRetry('/api/video-upload/' + start.upload_id + '/finish', {{method: 'POST', body: form}}, 5);
            const finData = await safeJson(fin);
            if (!fin.ok) return {{ok: false, status: fin.status, data: finData}};
            onUploaded();
            let misses = 0;
            for (;;) {{
              await sleep(3000);
              let r = null;
              let data = null;
              try {{
                r = await fetch('/api/video-job/' + finData.job_id);
                data = await safeJson(r);
              }} catch (e) {{
                if (++misses > 40) throw e;
                continue;
              }}
              if (r.status === 404) return {{ok: false, status: 404, data: {{detail: INTERRUPTED}}}};
              if (!data || !data.status) {{
                if (++misses > 40) throw new Error('http ' + r.status);
                continue;
              }}
              misses = 0;
              if (data.status === 'done') return {{ok: true, status: 200, data: data.result}};
              if (data.status === 'error') return {{ok: false, status: data.code || 500, data: {{detail: data.detail, error_code: data.error_code, max: data.max}}}};
            }}
          }}

          function launchAnalysis() {{
            if (!selectedFile) return;
            document.getElementById('loading-thumb-preview').src = thumbDataUrl;
            document.getElementById('result-thumb-preview').src = thumbDataUrl;
            let stageIdx = 0;
            let uploading = true;
            const loadingEl = document.getElementById('loading-status-text');
            loadingEl.textContent = LOADING_STAGES[0] + ' 0%';
            goToStep('step-loading', 100, false);
            const stageInterval = setInterval(function () {{
              if (uploading) return;
              stageIdx = Math.min(stageIdx + 1, LOADING_STAGES.length - 1);
              setLoadingText(LOADING_STAGES[stageIdx]);
            }}, 4000);
            // Garde l'écran allumé pendant l'envoi (un téléphone qui se verrouille suspend la page et coupe le réseau).
            let wakeLock = null;
            try {{
              if (navigator.wakeLock) navigator.wakeLock.request('screen').then(function (l) {{ wakeLock = l; }}).catch(function () {{}});
            }} catch (e) {{}}
            const releaseWake = function () {{ try {{ if (wakeLock) wakeLock.release(); }} catch (e) {{}} }};

            runVideoAnalysis(function (fraction) {{
              loadingEl.textContent = LOADING_STAGES[0] + ' ' + Math.round(fraction * 100) + '%';
            }}, function () {{
              uploading = false;
              stageIdx = 1;
              setLoadingText(LOADING_STAGES[1]);
            }}, function (fraction) {{
              loadingEl.textContent = OPTIMIZING + ' ' + Math.round(fraction * 100) + '%';
            }})
              .then(function (res) {{
                clearInterval(stageInterval);
                releaseWake();
                if (!res.ok) {{
                  if (res.status === 402 && !(res.data && res.data.error_code === 'no_credits')) {{
                    // Analyse gratuite déjà utilisée : abonnement requis (aucun jeton dépensé).
                    document.getElementById('upload-error').innerHTML = wilNoticeHtml(WIL_PW.featTitle, WIL_PW.trial, '/tools/analyze-video');
                  }} else {{
                    document.getElementById('upload-error').textContent = wilErrText(res.data, res.status);
                  }}
                  goToStep('step-upload', 100, true);
                  return;
                }}
                if (res.data && res.data.locked) {{
                  rememberReport(res.data);
                  renderLockedReport(res.data);
                  setLoadingText('{tt("loading_done")}');
                  setTimeout(function () {{ goToStep('step-results', 100, false); }}, 500);
                  return;
                }}
                setLoadingText('{tt("loading_done")}');
                rememberReport(res.data);
                renderResults(res.data);
                setTimeout(function () {{ goToStep('step-results', 100, false); }}, 500);
              }})
              .catch(function (e) {{
                clearInterval(stageInterval);
                releaseWake();
                document.getElementById('upload-error').textContent = INTERRUPTED;
                goToStep('step-upload', 100, true);
              }});
          }}

          const LOCK_TITLES = {{
            strengths: "{tt("dash_strengths")}",
            weaknesses: "{tt("tool_video_weaknesses")}",
            action_plan: "{tt("tool_video_to_break_through")}",
            category_scores: "{tt("results_categories_title")}",
            timeline: "{tt("res_timeline_title")}",
            hook_rewrites: "{tt("res_rewrites_title")}",
            shooting_plan: "{tt("res_plan_title")}"
          }};

          // Non-abonné : le serveur n'envoie que les titres des sections ; tout le contenu reste grisé.
          function renderLockedReport(data) {{
            document.querySelector('#step-results .glow-thumb').style.display = thumbDataUrl ? '' : 'none';
            document.getElementById('full-report').classList.add('hidden');
            const box = document.getElementById('locked-report');
            box.classList.remove('hidden');
            const titles = (data.sections || []).map(function (k) {{ return LOCK_TITLES[k]; }}).filter(Boolean);
            const free = (data.free && data.free.strengths) ? wilFreeCardHtml(LOCK_TITLES.strengths, data.free.strengths) : '';
            box.innerHTML = wilLockedReportHtml(titles, '/tools/analyze-video?unlock=' + data.unlock_id, free);
          }}

          // Miniature réduite : gardée avec le rapport pour que la page se réaffiche à l'identique après une actualisation.
          function shrinkThumb(dataUrl, done) {{
            if (!dataUrl) {{ done(''); return; }}
            const img = new Image();
            img.onload = function () {{
              const c = document.createElement('canvas');
              c.width = 160;
              c.height = Math.round(img.height * 160 / img.width);
              c.getContext('2d').drawImage(img, 0, 0, c.width, c.height);
              done(c.toDataURL('image/jpeg', 0.7));
            }};
            img.onerror = function () {{ done(''); }};
            img.src = dataUrl;
          }}

          // Garde le rapport (navigateur) et met son identifiant dans l'adresse : une actualisation le réaffiche sans relancer l'analyse.
          function rememberReport(data) {{
            const id = data.locked ? data.unlock_id : data.report_id;
            if (!id) return;
            shrinkThumb(thumbDataUrl, function (thumb) {{
              wilCacheReport(id, {{kind: 'video', locked: !!data.locked, payload: data, thumb: thumb}});
            }});
            try {{ history.replaceState(null, '', location.pathname + '?unlock=' + id); }} catch (e) {{}}
          }}

          // « Détail du score » : une barre par catégorie (même rendu dans le rapport complet et dans l'aperçu gratuit).
          // Couleurs du rapport (cadres sombres) : teintes claires, lisibles sur fond noir.
          function reportColor(score) {{
            return score <= 40 ? '#F87171' : '#A78BFA';
          }}

          function categoriesHtml(cats) {{
            return Object.keys(CAT_LABELS).map(function (key) {{
              const c = cats[key] || {{score: 0, comment: ''}};
              return '<div><div class="flex items-center justify-between mb-1"><span class="text-sm font-medium">' + CAT_LABELS[key] +
                '</span><span class="text-sm font-bold" style="color:' + reportColor(c.score) + '">' + c.score + '</span></div>' +
                '<div class="score-track"><div class="score-fill" style="width:' + c.score + '%;background:' + reportColor(c.score) + '"></div></div>' +
                '<p class="text-sm text-slate-500 mt-1">' + escapeHtml(c.comment) + '</p>' +
                (c.tip ? '<p class="text-sm text-slate-700 mt-1"><b>' + TIP_LABEL + ' :</b> ' + escapeHtml(c.tip) + '</p>' : '') +
                (c.example ? '<p class="text-sm text-slate-500 italic mt-0.5">' + EXAMPLE_LABEL + ' : ' + escapeHtml(c.example) + '</p>' : '') + '</div>';
            }}).join('');
          }}

          // « Déroulé de la vidéo » : début, milieu, fin avec le verdict de chaque moment.
          function timelineHtml(timeline) {{
            return timeline.map(function (t) {{
              const color = VERDICT_COLORS[t.verdict] || '#64748B';
              return '<div><div class="flex items-center justify-between mb-1"><span class="text-sm font-bold">' + escapeHtml(PHASE_LABELS[t.phase] || t.phase) +
                (t.moment ? ' <span class="text-xs font-normal text-slate-400">· ' + escapeHtml(t.moment) + '</span>' : '') + '</span>' +
                '<span class="text-xs font-bold px-2 py-0.5 rounded-full" style="color:' + color + ';background:' + color + '1A">' + escapeHtml(VERDICT_LABELS[t.verdict] || '') + '</span></div>' +
                '<p class="text-sm text-slate-600">' + escapeHtml(t.what_happens) + '</p>' +
                (t.advice ? '<p class="text-sm text-slate-800 mt-1">→ ' + escapeHtml(t.advice) + '</p>' : '') + '</div>';
            }}).join('');
          }}

          function renderResults(data, silent) {{
            switchTab('stats');  // le rapport s'ouvre directement sur les statistiques
            currentReportId = data.report_id || wilUnlockId() || '';
            currentReport = data;
            // Le bouton n'a de sens que s'il y a un script à corriger (vidéo avec paroles, analyse récente).
            document.getElementById('improve-block').classList.toggle('hidden', !(currentReportId && data.spoken_script));
            const savedImproved = improvedRead()[currentReportId];
            if (savedImproved && savedImproved.text) {{
              showImproved(savedImproved.text);
            }} else {{
              document.getElementById('improved-card').classList.add('hidden');
              document.getElementById('improve-cta').classList.remove('hidden');
              document.getElementById('improve-btn').disabled = false;
              document.getElementById('improve-btn').textContent = IMPROVE_LABELS.btn;
            }}
            document.getElementById('locked-report').classList.add('hidden');
            document.getElementById('full-report').classList.remove('hidden');
            document.querySelector('#step-results .glow-thumb').style.display = thumbDataUrl ? '' : 'none';
            const score = data.virality_score != null ? data.virality_score : 0;
            const color = reportColor(score);
            animateNumber(document.getElementById('viral-score-value'), score, 900);
            document.getElementById('viral-score-value').style.color = color;
            document.getElementById('viral-score-bar').style.width = score + '%';
            document.getElementById('viral-score-bar').style.background = color;
            document.getElementById('score-basis-text').textContent = data.score_basis || '';
            animateNumber(document.getElementById('stats-score-value'), score, 900);
            document.getElementById('stats-score-value').style.color = color;
            document.getElementById('stats-score-basis').textContent = data.score_basis || '';

            document.getElementById('result-niche-value').textContent = data.niche || selectedNiches[0] || '—';
            document.getElementById('stats-niche-value').textContent = data.niche || selectedNiches[0] || '—';
            document.getElementById('niche-mismatch-note').classList.toggle('hidden', !data.niche_mismatch);
            document.getElementById('result-hashtags-value').textContent = (data.suggested_hashtags || []).map(function (h) {{ return '#' + h; }}).join(' ');
            document.getElementById('result-caption-value').textContent = data.suggested_caption || '';

            document.getElementById('result-hook-value').textContent = (data.hook_excerpt ? ('"' + data.hook_excerpt + '" — ') : '') + (data.hook_type || '');
            document.getElementById('result-strengths-value').innerHTML = (data.strengths || []).map(function (s) {{ return '<li>' + escapeHtml(s) + '</li>'; }}).join('');
            document.getElementById('result-weaknesses-value').innerHTML = (data.weaknesses || []).map(function (s) {{ return '<li>' + escapeHtml(s) + '</li>'; }}).join('');
            document.getElementById('result-actions-value').innerHTML = (data.action_plan || []).map(function (s) {{ return '<li>' + escapeHtml(s) + '</li>'; }}).join('');

            if (!silent) {{
              saveHistoryEntry({{
                type: 'video', score: score, niche: data.niche || selectedNiches[0] || '',
                title: data.hook_excerpt || data.niche || selectedNiches[0] || '', ts: Date.now(),
                rid: data.report_id || wilUnlockId() || ''
              }});
            }}

            document.getElementById('stats-categories').innerHTML = categoriesHtml(data.category_scores || {{}});

            const timeline = data.timeline || [];
            document.getElementById('timeline-card').classList.toggle('hidden', timeline.length === 0);
            document.getElementById('stats-timeline').innerHTML = timelineHtml(timeline);

            const rewrites = data.hook_rewrites || [];
            document.getElementById('rewrites-card').classList.toggle('hidden', rewrites.length === 0);
            document.getElementById('result-rewrites-value').innerHTML = rewrites.map(function (r, i) {{
              return '<div class="flex items-start justify-between gap-3 rounded-xl bg-slate-50 px-3 py-2"><p class="text-sm text-slate-700" data-rewrite="' + i + '">« ' + escapeHtml(r) + ' »</p>' +
                '<span class="copy-btn text-xs" data-copy="' + i + '">📋</span></div>';
            }}).join('');
            document.querySelectorAll('#result-rewrites-value [data-copy]').forEach(function (el) {{
              el.addEventListener('click', function () {{ copyText(rewrites[Number(el.dataset.copy)]); }});
            }});

            const plan = data.shooting_plan || [];
            document.getElementById('plan-card').classList.toggle('hidden', plan.length === 0);
            document.getElementById('result-plan-value').innerHTML = plan.map(function (step) {{ return '<li>' + escapeHtml(step) + '</li>'; }}).join('');

            const issues = (data.policy_check && data.policy_check.status === 'risk') ? (data.policy_check.issues || []) : [];
            document.getElementById('policy-card').classList.toggle('hidden', issues.length === 0);
            document.getElementById('policy-issues').innerHTML = issues.map(function (s) {{ return '<li>' + escapeHtml(s) + '</li>'; }}).join('');

            const est = data.estimate;
            currentAnalysisId = data.analysis_id || null;
            document.getElementById('estimate-card').classList.toggle('hidden', !est);
            if (est) {{
              const fmt = new Intl.NumberFormat(uiLang, {{notation: 'compact', maximumFractionDigits: 1}});
              document.getElementById('estimate-band').textContent = BAND_LABELS[est.band] || '';
              document.getElementById('estimate-numbers').innerHTML = est.views
                ? ['views', 'likes', 'comments'].map(function (k) {{
                    return '<div class="rounded-xl bg-slate-50 py-2"><p class="text-xs text-slate-500">' + EST_LABELS[k] + '</p>' +
                      '<p class="text-sm font-bold">' + fmt.format(est[k][0]) + ' – ' + fmt.format(est[k][1]) + '</p></div>';
                  }}).join('')
                : '<p class="col-span-3 text-xs text-slate-500">' + escapeHtml("{tt("est_no_avg")}") + '</p>';
              document.getElementById('estimate-basis').textContent = est.basis || '';
              document.getElementById('estimate-disclaimer').textContent = "{tt("est_disclaimer")}";
              document.getElementById('feedback-buttons').classList.remove('hidden');
              document.getElementById('feedback-message').textContent = '';
              document.getElementById('feedback-block').classList.toggle('hidden', !currentAnalysisId);
            }}
          }}

          function sendFeedback(verdict) {{
            if (!currentAnalysisId) return;
            const msg = document.getElementById('feedback-message');
            fetch('/api/video-estimate-feedback', {{
              method: 'POST',
              headers: {{'Content-Type': 'application/json'}},
              body: JSON.stringify({{analysis_id: currentAnalysisId, verdict: verdict}})
            }})
              .then(function (r) {{
                if (!r.ok) throw new Error('http ' + r.status);
                document.getElementById('feedback-buttons').classList.add('hidden');
                msg.className = 'text-sm mt-2 text-green-600';
                msg.textContent = "{tt("est_feedback_thanks")}";
              }})
              .catch(function () {{
                msg.className = 'text-sm mt-2 text-red-600';
                msg.textContent = "{tt("est_feedback_error")}";
              }});
          }}

          // Page rouverte avec ?unlock=<id> (actualisation, ou retour après abonnement) : on réaffiche le rapport,
          // d'abord depuis le navigateur (instantané), puis on le rafraîchit auprès du serveur si besoin.
          (function () {{
            const reportId = wilUnlockId();
            if (!reportId) return;
            const cached = wilGetCachedReport(reportId);
            const show = function (entry, silent) {{
              thumbDataUrl = entry.thumb || '';
              const thumbEl = document.getElementById('result-thumb-preview');
              if (thumbDataUrl) {{ thumbEl.src = thumbDataUrl; }} else {{ thumbEl.removeAttribute('src'); }}
              if (entry.locked) {{ renderLockedReport(entry.payload); }} else {{ renderResults(entry.payload, silent); }}
              goToStep('step-results', 100, false);
            }};
            if (cached && cached.kind === 'video' && cached.locked) {{
              show(cached, true);
            }} else {{
              document.getElementById('loading-status-text').textContent = WIL_PW.unlocking;
              goToStep('step-loading', 100, false);
              if (cached && cached.kind === 'video') {{
                // Rapport complet gardé sur cet appareil : affiché seulement si l'abonnement est toujours actif.
                fetch('/api/me').then(function (r) {{ return r.json(); }}).then(function (me) {{
                  if (me && (me.subscribed || !me.paywall)) show(cached, true);
                }}).catch(function () {{}});
              }}
            }}
            wilLoadUnlocked(reportId)
              .then(function (d) {{
                if (d.kind !== 'video') throw new Error('kind');
                const thumb = cached ? cached.thumb : '';
                const entry = d.locked
                  ? {{kind: 'video', locked: true, payload: {{locked: true, kind: 'video', unlock_id: reportId, sections: d.teaser.sections, free: d.teaser.free}}, thumb: thumb}}
                  : {{kind: 'video', locked: false, payload: d.report, thumb: thumb}};
                wilCacheReport(reportId, entry);
                if (cached && !cached.locked && !entry.locked) return;  // déjà affiché
                show(entry, !!(cached && !cached.locked));
              }})
              .catch(function () {{
                if (cached) return;
                document.getElementById('upload-error').textContent = WIL_PW.error;
                goToStep('step-upload', 100, true);
              }});
          }})();
        </script>
      </body>
    </html>
    """


_WRITE_SCRIPT_KEYS = (
    "ws_title", "ws_subtitle", "ws_topic_label", "ws_topic_placeholder", "ws_duration_label", "ws_tone_label",
    "ws_tone_direct", "ws_tone_funny", "ws_tone_educational", "ws_tone_emotional", "ws_tone_storytelling",
    "ws_write_btn", "ws_loading_1", "ws_loading_2", "ws_loading_3", "ws_result_title", "ws_hook", "ws_scenes",
    "ws_say", "ws_show", "ws_on_screen", "ws_full", "ws_tips", "ws_copy_all", "ws_again", "ws_new", "ws_seconds",
    "ws_custom", "ws_custom_label", "ws_custom_max",
    "results_caption_label", "m_hashtags", "loading_done", "common_network_error",
)

_WRITE_SCRIPT_BODY = r"""
        <div class="max-w-md mx-auto px-5 py-6">
__STEPS__

          <!-- ÉTAPE 10 : idée de la vidéo -->
          <div id="step-script" class="step">
            <h1 class="text-xl font-bold mb-1">__T_ws_title__</h1>
            <p class="text-sm text-slate-500 mb-6">__T_ws_subtitle__</p>

            <label for="script-topic" class="sec-title" style="background:#2563EB;color:#fff;">__T_ws_topic_label__</label>
            <textarea id="script-topic" rows="4" maxlength="400" placeholder="__T_ws_topic_placeholder__"
                      class="w-full rounded-xl border-2 border-slate-200 p-3 text-sm focus:outline-none focus:border-blue-500"
                      oninput="updateWriteBtn()"></textarea>

            <p class="sec-title mt-4">__T_ws_duration_label__</p>
            <div id="duration-row" class="flex gap-2 mb-1">
              <div class="tab-btn" data-duration="15" onclick="pickDuration(15)">15 __T_ws_seconds__</div>
              <div class="tab-btn active" data-duration="30" onclick="pickDuration(30)">30 __T_ws_seconds__</div>
              <div class="tab-btn" data-duration="60" onclick="pickDuration(60)">60 __T_ws_seconds__</div>
              <div class="tab-btn" data-duration="custom" onclick="pickDuration('custom')">__T_ws_custom__</div>
            </div>
            <div id="custom-duration" class="hidden mt-2">
              <label for="custom-seconds" class="text-xs text-slate-500">__T_ws_custom_label__</label>
              <input id="custom-seconds" type="number" inputmode="numeric" min="5" max="120" step="1" placeholder="45"
                     class="w-full mt-1 rounded-xl border-2 border-slate-200 p-3 text-sm focus:outline-none focus:border-blue-500"
                     oninput="updateWriteBtn()">
              <p id="custom-max-note" class="text-xs text-red-600 mt-1 hidden">__T_ws_custom_max__</p>
            </div>

            <p class="sec-title mt-4">__T_ws_tone_label__</p>
            <div id="tone-row" class="flex flex-wrap gap-2">
              <div class="tab-btn active" style="flex:0 0 auto;padding:10px 16px;" data-tone="direct" onclick="pickTone('direct')">__T_ws_tone_direct__</div>
              <div class="tab-btn" style="flex:0 0 auto;padding:10px 16px;" data-tone="funny" onclick="pickTone('funny')">__T_ws_tone_funny__</div>
              <div class="tab-btn" style="flex:0 0 auto;padding:10px 16px;" data-tone="educational" onclick="pickTone('educational')">__T_ws_tone_educational__</div>
              <div class="tab-btn" style="flex:0 0 auto;padding:10px 16px;" data-tone="emotional" onclick="pickTone('emotional')">__T_ws_tone_emotional__</div>
              <div class="tab-btn" style="flex:0 0 auto;padding:10px 16px;" data-tone="storytelling" onclick="pickTone('storytelling')">__T_ws_tone_storytelling__</div>
            </div>

            <button id="script-write-btn" disabled onclick="writeScript()"
                    class="w-full mt-6 py-3.5 rounded-xl bg-slate-200 text-slate-400 font-bold text-sm transition">
              __T_ws_write_btn__
            </button>
            <div id="script-error" class="text-center text-sm text-red-600 mt-3"></div>
          </div>

          <!-- ÉTAPE 11 : chargement -->
          <div id="step-loading" class="step text-center">
            <div class="dot-bounce mt-24"><span></span><span></span><span></span></div>
            <p id="loading-status-text" class="mt-8 font-semibold text-slate-700">__T_ws_loading_1__</p>
          </div>

          <!-- ÉTAPE 12 : script écrit -->
          <div id="step-results" class="step">
            <div class="flex items-center justify-between mb-4">
              <span class="font-bold text-lg">Wil App</span>
              <button onclick="newScript()" class="text-xs font-semibold text-blue-600 hover:text-blue-700">__T_ws_new__</button>
            </div>

            <h2 id="script-title" class="text-lg font-bold mb-4"></h2>

            <div class="insight-card">
              <div class="flex items-center justify-between mb-2">
                <p class="sec-title" style="margin-bottom:0">__T_ws_hook__</p>
                <span class="copy-btn text-xs" onclick="copyText(document.getElementById('script-hook').textContent)">📋</span>
              </div>
              <p id="script-hook" class="text-base font-semibold"></p>
            </div>

            <div class="insight-card">
              <p class="sec-title">__T_ws_scenes__</p>
              <div id="script-scenes" class="space-y-4"></div>
            </div>

            <div class="insight-card">
              <div class="flex items-center justify-between mb-2">
                <p class="sec-title" style="margin-bottom:0">__T_ws_full__</p>
                <span class="copy-btn text-xs" onclick="copyText(document.getElementById('script-full').textContent)">📋</span>
              </div>
              <p id="script-full" class="text-sm leading-relaxed" style="white-space:pre-wrap;"></p>
            </div>

            <div id="script-caption-card" class="insight-card">
              <div class="flex items-center justify-between mb-2">
                <p class="sec-title" style="margin-bottom:0">__T_results_caption_label__</p>
                <span class="copy-btn text-xs" onclick="copyText(document.getElementById('script-caption').textContent + ' ' + document.getElementById('script-hashtags').textContent)">📋</span>
              </div>
              <p id="script-caption" class="text-sm"></p>
              <p id="script-hashtags" class="text-sm mt-2" style="color:#C4B5FD;"></p>
            </div>

            <div id="script-tips-card" class="insight-card">
              <p class="sec-title">__T_ws_tips__</p>
              <ul id="script-tips" class="text-sm list-disc pl-4 space-y-1"></ul>
            </div>

            <div class="flex gap-2 mt-2">
              <button id="script-again-btn" onclick="writeScript()" class="flex-1 py-3.5 rounded-xl bg-blue-600 text-white font-bold text-sm hover:bg-violet-600 transition">__T_ws_again__</button>
              <button onclick="copyText(document.getElementById('script-full').textContent)" class="flex-1 py-3.5 rounded-xl bg-blue-600 text-white font-bold text-sm hover:bg-violet-600 transition">__T_ws_copy_all__</button>
            </div>
          </div>

        </div>

        <script>
__JSCORE__
__ERRJS__

          const WS = __WS_JSON__;
          const LOADING_STAGES = [WS.ws_loading_1, WS.ws_loading_2, WS.ws_loading_3];
          let writeDuration = 30;
          let writeTone = 'direct';
          let lastScript = null;

          function escapeHtml(text) {
            return String(text == null ? '' : text).replace(/[&<>"']/g, function (c) {
              return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
            });
          }

          // Durée libre : de 5 à 120 secondes (2 minutes maximum, aussi imposé par le serveur).
          function customSeconds() {
            const n = parseInt(document.getElementById('custom-seconds').value, 10);
            return isNaN(n) ? 0 : n;
          }

          function currentDuration() {
            return writeDuration === 'custom' ? customSeconds() : writeDuration;
          }

          function pickDuration(d) {
            writeDuration = d;
            document.querySelectorAll('#duration-row .tab-btn').forEach(function (el) {
              el.classList.toggle('active', el.dataset.duration === String(d));
            });
            document.getElementById('custom-duration').classList.toggle('hidden', d !== 'custom');
            updateWriteBtn();
          }

          function pickTone(t) {
            writeTone = t;
            document.querySelectorAll('#tone-row .tab-btn').forEach(function (el) {
              el.classList.toggle('active', el.dataset.tone === t);
            });
          }

          function updateWriteBtn() {
            const seconds = currentDuration();
            const tooLong = writeDuration === 'custom' && seconds > 120;
            document.getElementById('custom-max-note').classList.toggle('hidden', !tooLong);
            const durationOk = writeDuration !== 'custom' || (seconds >= 5 && seconds <= 120);
            const valid = document.getElementById('script-topic').value.trim().length > 0 && durationOk;
            const btn = document.getElementById('script-write-btn');
            btn.disabled = !valid;
            btn.className = valid
              ? 'w-full mt-6 py-3.5 rounded-xl bg-blue-600 text-white font-bold text-sm transition hover:bg-violet-600'
              : 'w-full mt-6 py-3.5 rounded-xl bg-slate-200 text-slate-400 font-bold text-sm transition';
          }

          function newScript() {
            document.getElementById('script-topic').value = '';
            updateWriteBtn();
            document.getElementById('script-error').textContent = '';
            try { history.replaceState(null, '', location.pathname); } catch (e) {}
            goToStep('step-script', 100, true);
          }

          function writeScript() {
            const topic = document.getElementById('script-topic').value.trim();
            if (!topic) return;
            let stageIdx = 0;
            document.getElementById('loading-status-text').textContent = LOADING_STAGES[0];
            goToStep('step-loading', 100, false);
            const stageInterval = setInterval(function () {
              stageIdx = Math.min(stageIdx + 1, LOADING_STAGES.length - 1);
              setLoadingText(LOADING_STAGES[stageIdx]);
            }, 3500);

            const params = new URLSearchParams({
              topic: topic,
              duration: String(currentDuration()),
              tone: writeTone,
              niche_category: selectedNiches[0] || '',
              ui_lang: uiLang
            });

            fetch('/api/write-script?' + params.toString())
              .then(function (r) { return r.json().then(function (data) { return {ok: r.ok, status: r.status, data: data}; }); })
              .then(function (res) {
                clearInterval(stageInterval);
                if (!res.ok) {
                  document.getElementById('script-error').textContent = wilErrText(res.data, res.status);
                  goToStep('step-script', 100, true);
                  return;
                }
                setLoadingText(WS.loading_done);
                renderScript(res.data);
                saveHistoryEntry({
                  type: 'script', niche: selectedNiches[0] || '', title: res.data.title || topic.slice(0, 70),
                  ts: Date.now(), topic: topic, script: res.data
                });
                setTimeout(function () { goToStep('step-results', 100, false); }, 400);
              })
              .catch(function (e) {
                clearInterval(stageInterval);
                document.getElementById('script-error').textContent = WS.common_network_error + ' ' + (e && e.message ? e.message : e);
                goToStep('step-script', 100, true);
              });
          }

          function sceneHtml(sc) {
            const head = [sc.label, sc.time].filter(Boolean).map(escapeHtml).join(' · ');
            return '<div>' +
              (head ? '<p class="text-xs font-semibold mb-1" style="color:#C4B5FD;">' + head + '</p>' : '') +
              '<p class="text-sm"><b>' + escapeHtml(WS.ws_say) + ' :</b> ' + escapeHtml(sc.say) + '</p>' +
              (sc.show ? '<p class="text-sm text-slate-500 mt-1"><b>' + escapeHtml(WS.ws_show) + ' :</b> ' + escapeHtml(sc.show) + '</p>' : '') +
              (sc.on_screen ? '<p class="text-sm text-slate-500 mt-1"><b>' + escapeHtml(WS.ws_on_screen) + ' :</b> ' + escapeHtml(sc.on_screen) + '</p>' : '') +
              '</div>';
          }

          function renderScript(data) {
            lastScript = data;
            document.getElementById('script-title').textContent = data.title || WS.ws_result_title;
            document.getElementById('script-hook').textContent = data.hook || '';
            document.getElementById('script-scenes').innerHTML = (data.scenes || []).map(sceneHtml).join('');
            document.getElementById('script-full').textContent = data.full_script || '';
            const tags = (data.hashtags || []).map(function (h) { return '#' + h; }).join(' ');
            document.getElementById('script-caption').textContent = data.caption || '';
            document.getElementById('script-hashtags').textContent = tags;
            document.getElementById('script-caption-card').classList.toggle('hidden', !(data.caption || tags));
            document.getElementById('script-tips').innerHTML = (data.tips || []).map(function (t) { return '<li>' + escapeHtml(t) + '</li>'; }).join('');
            document.getElementById('script-tips-card').classList.toggle('hidden', !(data.tips || []).length);
          }

          // Script rouvert depuis l'historique (?history=<date>) : affiché tel qu'il avait été écrit, sans nouvel appel à l'IA.
          (function () {
            let ts = null;
            try { ts = new URLSearchParams(location.search).get('history'); } catch (e) {}
            if (!ts) return;
            let list = [];
            try { list = JSON.parse(localStorage.getItem('wilHistory') || '[]'); } catch (e) {}
            const entry = list.filter(function (e) { return String(e.ts) === ts && e.script; })[0];
            if (!entry) return;
            document.getElementById('script-topic').value = entry.topic || '';
            updateWriteBtn();
            renderScript(entry.script);
            goToStep('step-results', 100, false);
          })();
        </script>
"""


@app.get("/tools/write-script", response_class=HTMLResponse)
async def tool_write_script_page(request: Request):
    """
    Onglet « Script » : l'utilisateur décrit l'idée de sa vidéo, l'IA écrit le script (accroche, scènes, texte à dire,
    description, hashtags, conseils). Même questionnaire de départ que les autres outils (niche, objectif), puis une
    page simple : idée, durée, ton. L'analyse d'une vidéo existe déjà à part (/tools/analyze-video).
    """
    lang = _detect_ui_lang(request)
    tt = lambda key: t(lang, key)  # noqa: E731
    if not (await paywall.get_entitlement(request))["subscribed"]:
        return HTMLResponse(_locked_feature_page(tt, lang, "script", "/tools/write-script"))

    niche_buttons = "".join(
        f"""<button type="button" class="niche-btn" data-niche="{n}" onclick="toggleNiche('{n}', this)">
              <span class="text-lg">{NICHE_EMOJIS.get(n, "✨")}</span>
              <span>{niche_label(lang, n)}</span>
            </button>"""
        for n in NICHE_CATEGORIES
    )
    body = _WRITE_SCRIPT_BODY
    for key in _WRITE_SCRIPT_KEYS:
        body = body.replace(f"__T_{key}__", _esc_html(tt(key)))
    body = body.replace("__STEPS__", _onboarding_steps_html(tt, niche_buttons, "step-script"))
    body = body.replace("__JSCORE__", _onboarding_js_core("", "", lang, "step-script"))
    body = body.replace("__ERRJS__", errors.error_js(tt))
    body = body.replace("__WS_JSON__", _js_json({key: tt(key) for key in _WRITE_SCRIPT_KEYS}))

    return f"""
    <html lang="{lang}">
      <head>
        <title>{_esc_html(tt("ws_title"))} — Wil App</title>
        <link rel="icon" type="image/x-icon" href="/favicon.ico?v=2">
        <link rel="icon" type="image/png" sizes="192x192" href="/static/favicon-192.png?v=2">
        <link rel="apple-touch-icon" href="/static/favicon-192.png?v=2">
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">{_ONBOARDING_HEAD_ASSETS}
        <style>{_ONBOARDING_STYLE}</style>
      </head>
      <body class="text-slate-900">{_ONBOARDING_MUTE_BUTTON_HTML}{_app_topbar_html(tt, "script")}
{body}
      </body>
    </html>
    """


@app.get("/tools/analyze-script")
async def tool_analyze_script_redirect():
    """Ancienne adresse (analyse de script) : l'onglet sert maintenant à écrire un script."""
    return RedirectResponse("/tools/write-script", status_code=301)


@app.get("/tools/trending-ideas", response_class=HTMLResponse)
async def tool_trending_ideas_page(request: Request, niche_category: str = "", lang: str = "fr"):
    """
    Page dédiée aux idées de vidéos et accroches tendance pour la niche du
    compte. Lance la recherche automatiquement au chargement (le contexte
    niche_category/lang arrive déjà dans l'URL, pas besoin d'un clic de plus).
    """
    ui_lang = _detect_ui_lang(request)
    tt = lambda key: t(ui_lang, key)  # noqa: E731
    if not (await paywall.get_entitlement(request))["subscribed"]:
        return HTMLResponse(_locked_feature_page(tt, ui_lang, "home", "/tools/trending-ideas"))
    return f"""
    <html lang="{ui_lang}">
      <head>
        <title>{tt("tool_trending_title")} — Wil App</title>
        <link rel="icon" type="image/x-icon" href="/favicon.ico?v=2">
        <link rel="icon" type="image/png" sizes="192x192" href="/static/favicon-192.png?v=2">
        <link rel="apple-touch-icon" href="/static/favicon-192.png?v=2">
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <style>{_TOOL_PAGE_STYLE}</style>
      </head>
      <body>
        <div class="wrap">
          <a href="/" class="back">{tt("back_home")}</a>
          <h1>{tt("tool_trending_title")}</h1>
          <p class="subtitle">{tt("tool_trending_subtitle")}</p>
          <div class="card" id="trending-result">
            <p class="loading">⏳ {tt("tool_trending_searching")}</p>
          </div>
        </div>
        <script>
{errors.error_js(tt)}
          const nicheCategory = "{niche_category}";
          const lang = "{lang}";
          const result = document.getElementById('trending-result');

          if (!nicheCategory) {{
            result.innerHTML = '<p class="loading">{tt("tool_trending_no_niche")}</p>';
          }} else {{
            fetch(`/api/trending-ideas?niche_category=${{encodeURIComponent(nicheCategory)}}&lang=${{encodeURIComponent(lang)}}`)
              .then(r => r.json().then(data => ({{ok: r.ok, status: r.status, data}})))
              .then(({{ok, status, data}}) => {{
                if (!ok) {{
                  result.innerHTML = `<p style="color:#c0392b;">${{wilErrText(data, status)}}</p>`;
                  return;
                }}
                const ideas = (data.video_ideas || []).map(i => `<li>${{i}}</li>`).join('');
                const hooks = (data.trending_hooks || []).map(h => `<li>${{h}}</li>`).join('');
                result.innerHTML = `
                  <p><strong>💡 {tt("tool_trending_ideas_label")}</strong></p>
                  <ul class="bullets">${{ideas}}</ul>
                  <p><strong>🎬 {tt("tool_trending_hooks_label")}</strong></p>
                  <ul class="bullets">${{hooks}}</ul>`;
              }})
              .catch((e) => {{
                result.innerHTML = `<p style="color:#c0392b;">{tt("common_network_error")} ${{e && e.message ? e.message : e}}</p>`;
              }});
          }}
        </script>
      </body>
    </html>
    """


def _js_json(value) -> str:
    """
    Sérialise une valeur Python en littéral JSON sûr à insérer dans un bloc
    <script> : échappe <, > et & pour qu'aucune donnée (nom TikTok, texte
    traduit...) ne puisse refermer la balise ou injecter du HTML.
    """
    return json.dumps(value).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


_ONBOARDING_NEXT_RE = re.compile(r"/app(\?open=(video|script|account))?")


@app.get("/onboarding", response_class=HTMLResponse)
def onboarding_page(request: Request, next: str = ""):
    """
    Onboarding autonome, juste après la landing page : mêmes 7 questions
    que celles des outils, mais réponses mémorisées (localStorage) puis
    redirection vers /app. L'utilisateur ne le refait plus ensuite :
    /app et les pages d'outils sautent directement au contenu quand les
    réponses existent. `next` n'accepte que /app ou /app?open=<outil>
    (jamais une URL externe).
    """
    lang = _detect_ui_lang(request)
    tt = lambda key: t(lang, key)  # noqa: E731
    next_url = next if _ONBOARDING_NEXT_RE.fullmatch(next) else "/app"

    niche_buttons = "".join(
        f'''<button type="button" class="niche-btn" data-niche="{n}" onclick="toggleNiche('{n}', this)">
              <span class="text-lg">{NICHE_EMOJIS.get(n, "✨")}</span>
              <span>{niche_label(lang, n)}</span>
            </button>'''
        for n in NICHE_CATEGORIES
    )

    return f"""
    <html lang="{lang}">
      <head>
        <title>Wil App</title>
        <link rel="icon" type="image/x-icon" href="/favicon.ico?v=2">
        <link rel="icon" type="image/png" sizes="192x192" href="/static/favicon-192.png?v=2">
        <link rel="apple-touch-icon" href="/static/favicon-192.png?v=2">
        <meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">{_ONBOARDING_HEAD_ASSETS}
        <style>{_ONBOARDING_STYLE}</style>
      </head>
      <body class="text-slate-900">{_ONBOARDING_MUTE_BUTTON_HTML}
        <div class="max-w-md mx-auto px-5 py-6">
{_onboarding_steps_html(tt, niche_buttons, "step-none", complete_onclick="finishOnboarding()")}
        </div>

        <script>
{_onboarding_js_core("", "", lang, "step-none", allow_skip=False)}

          function finishOnboarding() {{
            saveOnboarding();
            window.location.href = {_js_json(next_url)};
          }}
        </script>
      </body>
    </html>
    """


_APP_SHELL_HTML = """<!DOCTYPE html>
<html lang="__LANG__">
<head>
  <meta charset="utf-8">
  <title>Wil App</title>
  <link rel="icon" type="image/x-icon" href="/favicon.ico?v=2">
        <link rel="icon" type="image/png" sizes="192x192" href="/static/favicon-192.png?v=2">
        <link rel="apple-touch-icon" href="/static/favicon-192.png?v=2">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <script>
    // Pas d'onboarding mémorisé -> on y va d'abord (puis retour ici).
    (function () {
      try {
        var stored = JSON.parse(localStorage.getItem('wilOnboarding') || 'null');
        var done = stored && stored.niches && stored.niches.length > 0 && stored.ageConfirmed;
        var open = new URLSearchParams(location.search).get('open');
        var tools = { video: '/tools/analyze-video', script: '/tools/write-script', account: '/tools/analyze-account' };
        if (!done) {
          location.replace('/onboarding' + (tools[open] ? '?next=' + encodeURIComponent('/app?open=' + open) : ''));
        } else if (tools[open]) {
          location.replace(tools[open]);
        }
      } catch (e) {}
    })();
  </script>
  __HEAD_ASSETS__
  <style>
    body { font-family: 'Inter', system-ui, sans-serif; -webkit-font-smoothing: antialiased; -moz-osx-font-smoothing: grayscale; background: #F8FAFC; -webkit-tap-highlight-color: transparent; }
    .tool-card { display: flex; align-items: center; gap: 14px; padding: 16px; background: #2563EB; border: 1.5px solid transparent; border-radius: 20px; margin-bottom: 12px; text-decoration: none; color: #fff; box-shadow: 0 6px 16px rgba(37, 99, 235, 0.25); transition: transform 0.15s ease, background-color 0.2s ease, box-shadow 0.2s ease; }
    .tool-card:hover { background: #7C3AED; box-shadow: 0 8px 20px rgba(124, 58, 237, 0.35); transform: translateY(-2px); }
    .tool-card:active { transform: scale(0.98); }
    .tool-card { padding: 20px 18px; gap: 16px; }
    .tool-card .font-bold { font-size: 21px; line-height: 1.25; }
    .tool-card .text-slate-400 { font-size: 28px; line-height: 1; }
    @media (min-width: 640px) { .tool-card .font-bold { font-size: 23px; } }
    .tool-card .text-slate-500 { color: rgba(255, 255, 255, 0.88); }
    .tool-card .text-slate-400 { color: rgba(255, 255, 255, 0.85); }
    .tool-icon { width: 56px; height: 56px; border-radius: 16px; background: rgba(255, 255, 255, 0.2); display: flex; align-items: center; justify-content: center; font-size: 26px; flex-shrink: 0; }
    .history-item { background: #fff; border: 1.5px solid #E2E8F0; border-radius: 20px; padding: 16px 18px; margin-bottom: 10px; }
    .idea-card { background: #fff; border: 1.5px solid #E2E8F0; border-radius: 20px; padding: 18px; margin-bottom: 12px; }
    .badge { display: inline-flex; align-items: center; gap: 6px; padding: 5px 12px; border-radius: 999px; font-size: 12px; font-weight: 700; }
    .badge-trend { background: #E0F2FE; color: #0369A1; }
    .badge-niche { background: #F1F5F9; color: #64748B; }
    .badge-starter { background: #FEF3C7; color: #92400E; }
    .set-row { display: flex; align-items: center; gap: 16px; width: 100%; padding: 18px 20px; background: #fff; border: 1.5px solid #E2E8F0; border-radius: 28px; margin-bottom: 12px; text-align: left; text-decoration: none; color: inherit; transition: transform 0.1s ease, border-color 0.15s ease; }
    .set-row:active { transform: scale(0.98); }
    .set-row:hover { border-color: #93C5FD; }
    .set-row svg { width: 26px; height: 26px; flex-shrink: 0; color: #64748B; }
    .set-row .set-title { font-size: 17px; font-weight: 600; }
    .set-row .set-sub { font-size: 14px; color: #64748B; margin-top: 2px; }
    .set-sep { height: 1px; background: #E2E8F0; margin: 18px 12px 22px; }
    .sheet-option { display: flex; align-items: center; justify-content: space-between; width: 100%; padding: 16px 4px; font-size: 16px; font-weight: 600; border-bottom: 1px solid #F1F5F9; text-align: left; text-decoration: none; color: inherit; }
    .sheet-option:last-child { border-bottom: none; }
    .disc-card { position: absolute; left: 0; right: 0; top: 0; background: #fff; border: 1.5px solid #E2E8F0; border-radius: 28px; padding: 22px; box-shadow: 0 8px 28px rgba(15, 23, 42, 0.08); transition: transform 0.3s ease, opacity 0.3s ease; touch-action: pan-y; user-select: none; }
    .disc-card[data-depth="0"] { cursor: grab; }
    .disc-btn { width: 68px; height: 68px; border-radius: 9999px; display: flex; align-items: center; justify-content: center; font-size: 26px; transition: transform 0.1s ease; }
    .disc-btn:active { transform: scale(0.92); }
    .chip { display: inline-block; padding: 6px 12px; border-radius: 999px; background: #EFF6FF; color: #1D4ED8; font-size: 12px; font-weight: 600; margin: 0 6px 6px 0; }
    .niche-pill { padding: 8px 14px; border-radius: 999px; border: 2px solid #2563EB; background: #2563EB; font-size: 13px; font-weight: 600; color: #fff; white-space: nowrap; cursor: pointer; transition: background 0.15s ease, border-color 0.15s ease; }
    .niche-pill:not(.active):hover, .niche-pill:not(.active):active { background: #7C3AED; border-color: #7C3AED; }
    .niche-pill.active { background: #0F172A; border-color: #0F172A; color: #fff; }
    .hscroll { scrollbar-width: none; -ms-overflow-style: none; }
    .hscroll::-webkit-scrollbar { display: none; }
    .lib-cat { padding: 10px 0 12px; font-size: 16px; font-weight: 700; color: #94A3B8; white-space: nowrap; border-bottom: 3px solid transparent; margin-bottom: -1px; }
    .lib-cat.active { color: #0F172A; border-bottom-color: #2563EB; }
    .lib-action { display: inline-flex; align-items: center; gap: 6px; font-size: 14px; font-weight: 600; color: #64748B; }
    .lib-action.on { color: #2563EB; }
    .nav-item { color: #6B7280; font-size: 11.5px; font-weight: 500; border-radius: 14px; margin: 8px 3px; transition: background 0.15s ease, color 0.15s ease; }
    .nav-item:hover { background: #F8FAFC; }
    .nav-item.active { color: #2563EB; font-weight: 700; background: #EFF6FF; }
    .nav-item svg { width: 24px; height: 24px; }
    .nav-item span { white-space: nowrap; }
    @media (max-width: 400px) { .nav-item { font-size: 10.5px; margin: 8px 2px; } }
    __NAV_CSS__
    .app-tab { animation: tabIn 0.25s ease; }
    @keyframes tabIn { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: translateY(0); } }
    .row { display: flex; justify-content: space-between; gap: 12px; padding: 12px 0; border-bottom: 1px solid #F1F5F9; font-size: 14px; }
    .row:last-child { border-bottom: none; }
  </style>
</head>
<body class="text-slate-900 nav-visible">
  <div class="max-w-md mx-auto px-5 pt-6 pb-10">

    <!-- ACCUEIL -->
    <section id="tab-home" class="app-tab">
      <div class="flex items-center gap-2 mb-6">
        <img src="/static/logo-mark.png" alt="" width="36" height="36" class="w-9 h-9 rounded-full">
        <span class="font-bold text-lg">Wil App</span>
      </div>
      <h1 class="text-2xl font-bold">__T_app_welcome__</h1>
      <p class="text-sm text-slate-500 mt-1 mb-5">__T_app_home_subtitle__</p>

      <a class="tool-card" href="/tools/analyze-video">
        <div class="tool-icon">🎬</div>
        <div class="flex-1"><p class="font-bold">__T_app_tool_video_title__</p></div>
        <span class="text-slate-400">›</span>
      </a>
      <a class="tool-card" href="/tools/analyze-account">
        <div class="tool-icon">🔗</div>
        <div class="flex-1"><p class="font-bold">__T_app_tool_account_title__</p></div>
        <span class="text-slate-400">›</span>
      </a>

      <div class="flex items-center justify-between mt-8 mb-3">
        <h2 class="text-xl font-bold">__T_app_history_title__</h2>
        <button type="button" onclick="openHistory()" class="text-sm font-semibold text-blue-600">__T_app_see_all__ ›</button>
      </div>
      <div id="home-history"></div>
    </section>

    <!-- BIBLIOTHÈQUE -->
    <section id="tab-library" class="app-tab hidden">
      <h1 class="text-2xl font-bold text-center mb-5">__T_app_tab_library__</h1>
      <div id="lib-cats" class="hscroll flex gap-6 overflow-x-auto border-b border-slate-200 mb-4"></div>
      <div id="lib-niches" class="hscroll flex gap-2 overflow-x-auto pb-3"></div>
      <div id="lib-banner" class="flex items-start gap-3 rounded-2xl bg-sky-50 text-sky-800 text-sm font-medium leading-snug p-4 my-3">
        <span id="lib-banner-icon">🔥</span><span id="lib-banner-text">__T_lib_banner__</span>
      </div>
      <div id="lib-content"></div>
    </section>

    <!-- DÉCOUVRIR -->
    <section id="tab-discover" class="app-tab hidden">
      <div class="flex items-center justify-between mb-4">
        <h1 class="text-2xl font-bold">__T_app_tab_discover__</h1>
        <span class="badge" style="background:#DBEAFE;color:#1D4ED8;padding:8px 16px;font-size:13px;">__T_disc_new_today__</span>
      </div>
      <div class="flex items-start gap-3 rounded-2xl bg-sky-50 text-sky-800 text-sm font-medium leading-snug p-4 mb-5">
        <span id="disc-banner-icon">⚡</span><span id="disc-banner-text">__T_disc_banner__</span>
      </div>
      <div id="disc-stage"></div>
    </section>

    <!-- PROFIL -->
    <section id="tab-profile" class="app-tab hidden">
      <h1 class="text-2xl font-bold mb-5">__T_set_title__</h1>
      <div id="profile-content"></div>
    </section>

  </div>

  <div id="sheet" class="hidden fixed inset-0 z-50">
    <div id="sheet-backdrop" class="absolute inset-0" style="background: rgba(15, 23, 42, 0.45);"></div>
    <div class="absolute inset-x-0 bottom-0">
      <div id="sheet-panel" class="max-w-md mx-auto bg-white rounded-t-3xl px-6 pt-6" style="padding-bottom: calc(24px + env(safe-area-inset-bottom));"></div>
    </div>
  </div>
  <div id="toast" class="hidden fixed left-1/2 z-50 bg-slate-900 text-white text-sm font-semibold px-4 py-2 rounded-full" style="bottom: 32px; transform: translateX(-50%);"></div>

  <nav id="app-topbar">
    <div class="max-w-md mx-auto flex px-2">
      <button type="button" data-tab="home" onclick="showTab('home')" class="nav-item flex-1 flex flex-col items-center justify-center gap-0.5 py-2">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 11.5L12 4l9 7.5"/><path d="M5.5 10v10h13V10"/><path d="M10 20v-5h4v5"/></svg>
        <span>__T_app_tab_home__</span>
      </button>
      <button type="button" data-tab="library" data-lock="1" onclick="showTab('library')" class="nav-item flex-1 flex flex-col items-center justify-center gap-0.5 py-2">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3.5" y="3.5" width="7" height="7" rx="1.8"/><rect x="13.5" y="3.5" width="7" height="7" rx="1.8"/><rect x="3.5" y="13.5" width="7" height="7" rx="1.8"/><rect x="13.5" y="13.5" width="7" height="7" rx="1.8"/></svg>
        <span>__T_app_tab_library__</span>
      </button>
      <a href="/tools/write-script" data-lock="1" class="nav-item flex-1 flex flex-col items-center justify-center gap-0.5 py-2">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M7 3h7l5 5v13H7z"/><path d="M14 3v5h5M10 13h6M10 17h4"/></svg>
        <span>__T_app_tab_script__</span>
      </a>
      <button type="button" data-tab="profile" onclick="showTab('profile')" class="nav-item flex-1 flex flex-col items-center justify-center gap-0.5 py-2">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="8" r="4"/><path d="M4.5 20.5c0-4 3.4-6 7.5-6s7.5 2 7.5 6"/></svg>
        <span>__T_app_tab_profile__</span>
      </button>
    </div>
  </nav>

  <script>
__PW_JS__
    const I18N = __I18N__;
    // Abonnement (Whop) : { paywall, subscribed, logged_in, email, manage_url } ; sans paywall actif, tout est ouvert.
    let ME = {paywall: false, subscribed: true};
    const LANG = __LANG_JS__;
    const TABS = ['home', 'library', 'profile'];

    function esc(text) {
      return String(text == null ? '' : text).replace(/[&<>"']/g, function (c) {
        return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
      });
    }
    // Nom d'une niche dans la langue de l'interface (l'identifiant enregistré reste le nom français).
    function nicheLabel(n) { return (I18N.nicheLabels && I18N.nicheLabels[n]) || n; }
    function readJson(key, fallback) {
      try { return JSON.parse(localStorage.getItem(key) || 'null') || fallback; } catch (e) { return fallback; }
    }
    // Notes de l'historique : bleues (rouge seulement pour une note très faible, jamais d'orange).
    function scoreColor(score) {
      return score <= 40 ? '#DC2626' : '#2563EB';
    }

    const onboarding = readJson('wilOnboarding', {});
    const niches = onboarding.niches || [];

    function historyItemHtml(entry) {
      const typeLabel = entry.type === 'script' ? I18N.script : I18N.video;
      const date = entry.ts ? new Date(entry.ts).toLocaleDateString(LANG) : '';
      const hasScore = entry.score != null;
      const body = '<p class="font-bold text-base truncate">' + esc(entry.title || nicheLabel(entry.niche) || typeLabel) + '</p>' +
        '<p class="text-sm mt-1">' + (hasScore ? '<span style="color:' + scoreColor(entry.score) + ';font-weight:700;">' + esc(entry.score) + I18N.scoreSuffix + '</span>' : '') +
        '<span class="text-slate-400">' + (hasScore ? ' · ' : '') + esc(typeLabel) + (date ? ' · ' + esc(date) : '') + '</span></p>';
      // Script écrit : un clic le rouvre tel quel (aucun nouvel appel à l'IA).
      if (entry.type === 'script' && entry.script && entry.ts) {
        return '<a class="history-item block" style="text-decoration:none;color:inherit;" href="/tools/write-script?history=' + esc(entry.ts) + '">' + body + '</a>';
      }
      // Rapport enregistré : un clic le rouvre tel quel (rien n'est réanalysé, aucun jeton dépensé).
      if (entry.rid && /^[0-9a-fA-F-]{36}$/.test(entry.rid) && entry.type !== 'script') {
        return '<a class="history-item block" style="text-decoration:none;color:inherit;" href="/tools/analyze-video?unlock=' + esc(entry.rid) + '">' + body + '</a>';
      }
      return '<div class="history-item">' + body + '</div>';
    }

    function renderHistory() {
      const history = readJson('wilHistory', []);
      const home = document.getElementById('home-history');
      home.innerHTML = history.length
        ? history.slice(0, 3).map(historyItemHtml).join('')
        : '<p class="text-sm text-slate-500">' + esc(I18N.historyEmpty) + '</p>';

    }

    // ---------- DÉCOUVRIR : idées du jour à balayer ----------
    const DISCOVER_KEY = 'wilDiscover';
    let discoverQueue = [];
    let discoverDate = '';

    function discoverState() {
      const st = readJson(DISCOVER_KEY, {});
      return st.date === discoverDate ? st : {date: discoverDate, done: []};
    }
    function discoverMarkDone(id) {
      const st = discoverState();
      if (st.done.indexOf(id) === -1) st.done.push(id);
      try { localStorage.setItem(DISCOVER_KEY, JSON.stringify(st)); } catch (e) {}
    }
    function levelFor(score) {
      if (score >= 75) return {label: I18N.discLevelHigh, color: '#16A34A'};
      if (score >= 60) return {label: I18N.discLevelGood, color: '#2563EB'};
      return {label: I18N.discLevelMedium, color: '#F59E0B'};
    }
    function ringSvg(score, color) {
      const c = 263.9;
      return '<svg viewBox="0 0 100 100" width="92" height="92" style="flex-shrink:0">' +
        '<circle cx="50" cy="50" r="42" fill="none" stroke="#E2E8F0" stroke-width="9"/>' +
        '<circle cx="50" cy="50" r="42" fill="none" stroke="' + color + '" stroke-width="9" stroke-linecap="round" stroke-dasharray="' + c + '" stroke-dashoffset="' + (c * (1 - score / 100)).toFixed(1) + '" transform="rotate(-90 50 50)"/>' +
        '<text x="50" y="59" text-anchor="middle" font-size="30" font-weight="800" fill="#0F172A">' + score + '</text></svg>';
    }

    function discoverCardHtml(idea, depth) {
      const badge = idea.starter
        ? '<span class="badge badge-starter">💡 ' + esc(I18N.libBadgeStarter) + '</span>'
        : '<span class="badge badge-trend">🔥 ' + esc(I18N.libBadge) + '</span>';
      const hook = idea.hook
        ? '<p class="text-sm text-slate-500 mb-4 leading-snug"><span class="font-bold text-slate-700">' + esc(I18N.discHook) + ' :</span> « ' + esc(idea.hook) + ' »</p>'
        : '';
      let gauge = '';
      if (idea.score != null) {
        const lvl = levelFor(idea.score);
        gauge = '<div class="rounded-2xl bg-slate-50 p-4 flex items-center gap-4">' + ringSvg(idea.score, lvl.color) +
          '<div><p class="text-xs text-slate-400">' + esc(I18N.discPotential) + '</p>' +
          '<p class="font-bold text-lg" style="color:' + lvl.color + '">' + esc(lvl.label) + '</p>' +
          (idea.reason ? '<p class="text-sm text-slate-500 leading-snug">' + esc(idea.reason) + '</p>' : '') + '</div></div>' +
          '<p class="text-[11px] text-slate-400 mt-3">' + esc(I18N.discEstimate) + '</p>';
      }
      const transform = depth ? 'transform:translateY(' + (depth * 14) + 'px) scale(' + (1 - depth * 0.05) + ');' : '';
      return '<div class="disc-card" data-depth="' + depth + '" style="z-index:' + (10 - depth) + ';' + transform + '">' +
        '<div class="flex gap-2 mb-4">' + badge + '<span class="badge badge-niche">' + esc(nicheLabel(idea.niche)) + '</span></div>' +
        '<p class="font-bold text-xl leading-snug mb-3">' + esc(idea.idea) + '</p>' + hook + gauge + '</div>';
    }

    function openSaved() { libCat = 'saved'; libNiche = 'all'; showTab('library'); }

    function renderDiscoverStack() {
      const stage = document.getElementById('disc-stage');
      if (!discoverQueue.length) {
        stage.innerHTML = emptyState('✅', I18N.discDoneTitle, I18N.discDoneDesc) +
          '<div class="text-center"><button type="button" onclick="openSaved()" class="px-5 py-3 rounded-xl bg-slate-900 text-white text-sm font-bold">' + esc(I18N.discGoSaved) + '</button></div>';
        return;
      }
      const visible = discoverQueue.slice(0, 3);
      stage.innerHTML = '<div id="disc-stack" class="relative" style="height:420px;">' +
        visible.map(function (idea, i) { return discoverCardHtml(idea, i); }).reverse().join('') + '</div>' +
        '<div class="flex justify-center gap-8 mt-6">' +
        '<button type="button" class="disc-btn bg-white border border-slate-200 text-slate-500" aria-label="' + esc(I18N.discSkip) + '" onclick="discoverDecide(\\'skip\\')">✕</button>' +
        '<button type="button" class="disc-btn bg-blue-600 text-white shadow-lg" aria-label="' + esc(I18N.libSave) + '" onclick="discoverDecide(\\'save\\')">♥</button></div>' +
        '<p class="text-center text-sm text-slate-400 mt-4">' + esc(I18N.discLeft.replace('{n}', discoverQueue.length)) + '</p>';
      attachDiscoverDrag(stage.querySelector('.disc-card[data-depth="0"]'));
    }

    let discoverBusy = false;
    function discoverDecide(action) {
      if (discoverBusy || !discoverQueue.length) return;
      discoverBusy = true;
      const idea = discoverQueue[0];
      const card = document.querySelector('#disc-stack .disc-card[data-depth="0"]');
      const dir = action === 'save' ? 1 : -1;
      if (card) {
        card.style.transition = 'transform 0.3s ease, opacity 0.3s ease';
        card.style.transform = 'translateX(' + (dir * 130) + '%) rotate(' + (dir * 18) + 'deg)';
        card.style.opacity = '0';
      }
      setTimeout(function () {
        const id = itemId('ideas', idea.niche, idea.idea);
        if (action === 'save') {
          const saved = readSaved();
          if (!saved.some(function (x) { return x.id === id; })) {
            saved.unshift({id: id, category: 'ideas', niche: idea.niche, text: idea.idea});
            writeSaved(saved);
          }
        }
        discoverMarkDone(id);
        discoverQueue.shift();
        discoverBusy = false;
        renderDiscoverStack();
      }, 280);
    }

    function attachDiscoverDrag(card) {
      if (!card) return;
      let startX = null, dx = 0;
      card.addEventListener('pointerdown', function (e) {
        startX = e.clientX; dx = 0;
        try { card.setPointerCapture(e.pointerId); } catch (err) {}
        card.style.transition = 'none';
      });
      card.addEventListener('pointermove', function (e) {
        if (startX === null) return;
        dx = e.clientX - startX;
        card.style.transform = 'translateX(' + dx + 'px) rotate(' + (dx / 18) + 'deg)';
      });
      function end() {
        if (startX === null) return;
        const moved = dx;
        startX = null; dx = 0;
        card.style.transition = 'transform 0.3s ease, opacity 0.3s ease';
        if (Math.abs(moved) > 90) { discoverDecide(moved > 0 ? 'save' : 'skip'); } else { card.style.transform = ''; }
      }
      card.addEventListener('pointerup', end);
      card.addEventListener('pointercancel', end);
    }

    function loadDiscover() {
      const stage = document.getElementById('disc-stage');
      if (niches.length === 0) { stage.innerHTML = '<p class="text-sm text-slate-500">' + esc(I18N.discoverNoNiche) + '</p>'; return; }
      stage.innerHTML = '<p class="text-sm text-slate-500 py-4">⏳ ' + esc(I18N.searching) + '</p>';
      Promise.all(niches.map(function (n) {
        return fetch('/api/discover?niche_category=' + encodeURIComponent(n) + '&lang=' + encodeURIComponent(LANG))
          .then(function (r) { return r.json().then(function (data) { return {ok: r.ok, status: r.status, data: data}; }); })
          .then(function (res) {
            if (!res.ok) {
              const err = new Error(wilErrText(res.data, res.status));
              err.locked = res.status === 402;
              throw err;
            }
            return res.data;
          });
      })).then(function (results) {
        discoverDate = results.map(function (d) { return d.date; }).sort().pop() || '';
        const done = discoverState().done;
        let all = [];
        results.forEach(function (d) {
          d.ideas.forEach(function (i) {
            all.push({niche: d.niche_category, idea: i.idea, hook: i.hook, score: i.score, reason: i.reason, starter: d.source === 'starter'});
          });
        });
        // Meilleur potentiel d'abord ; les idées de départ (sans score) viennent après.
        all.sort(function (a, b) { return (b.score == null ? -1 : b.score) - (a.score == null ? -1 : a.score); });
        discoverQueue = all.filter(function (i) { return done.indexOf(itemId('ideas', i.niche, i.idea)) === -1; });
        const allStarter = results.every(function (d) { return d.source === 'starter'; });
        document.getElementById('disc-banner-icon').textContent = allStarter ? '💡' : '⚡';
        document.getElementById('disc-banner-text').textContent = allStarter ? I18N.discBannerStarter : I18N.discBanner;
        renderDiscoverStack();
      }).catch(function (e) {
        if (e && e.locked) { stage.innerHTML = wilNoticeHtml(WIL_PW.featTitle, WIL_PW.featSub, '/app#discover'); return; }
        stage.innerHTML = '<p class="text-sm text-red-600 mb-3">' + esc(e && e.message ? e.message : e) + '</p>' +
          '<button type="button" onclick="loadDiscover()" class="px-4 py-2 rounded-xl bg-slate-900 text-white text-sm font-bold">' + esc(I18N.libRetry) + '</button>';
      });
    }

    // ---------- PROFIL / PARAMÈTRES ----------
    const CFG = __CFG__;
    const SET_ICONS = {
      appearance: '<circle cx="12" cy="12" r="9"/><path d="M12 3v18a9 9 0 0 0 0-18z" fill="currentColor"/>',
      language: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18"/>',
      share: '<circle cx="18" cy="5" r="2.5"/><circle cx="6" cy="12" r="2.5"/><circle cx="18" cy="19" r="2.5"/><path d="M8.2 10.8l7.6-4.4M8.2 13.2l7.6 4.4"/>',
      subscription: '<rect x="4" y="5" width="16" height="12" rx="2"/><path d="M8 3h8M6 20h12M10 9l5 3-5 3z"/>',
      close: '<path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13M10 11v6M14 11v6"/>',
      contact: '<circle cx="12" cy="12" r="9"/><path d="M9.5 9.5a2.5 2.5 0 1 1 3.5 2.3c-.7.4-1 1-1 1.7M12 17h.01"/>',
      terms: '<path d="M7 3h7l5 5v13H7z"/><path d="M14 3v5h5M10 13h6M10 17h6"/>',
      privacy: '<path d="M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z"/><path d="M12 11v5M12 8h.01"/>',
      redo: '<path d="M4 12a8 8 0 1 1 3 6.2M4 19v-5h5"/>',
      restore: '<path d="M3 12a9 9 0 1 0 3-6.7M3 4v5h5M12 7v5l3 2"/>',
      unlink: '<path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1M4 4l16 16"/>'
    };

    function currentTheme() { try { return localStorage.getItem('wilTheme') || 'light'; } catch (e) { return 'light'; } }
    function themeLabel(mode) { return mode === 'dark' ? I18N.setAppearanceDark : (mode === 'system' ? I18N.setAppearanceSystem : I18N.setAppearanceLight); }
    function applyTheme(mode) {
      try { localStorage.setItem('wilTheme', mode); } catch (e) {}
      const dark = mode === 'dark' || (mode === 'system' && window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches);
      document.documentElement.classList.toggle('wil-dark', dark);
    }

    function openSheet(html) {
      document.getElementById('sheet-panel').innerHTML = html;
      document.getElementById('sheet').classList.remove('hidden');
    }
    function closeSheet() { document.getElementById('sheet').classList.add('hidden'); }
    document.getElementById('sheet-backdrop').addEventListener('click', closeSheet);

    function showToast(text) {
      const el = document.getElementById('toast');
      el.textContent = text;
      el.classList.remove('hidden');
      setTimeout(function () { el.classList.add('hidden'); }, 1800);
    }

    function setRowHtml(icon, title, sub, attrs, tag) {
      const open = tag === 'a' ? '<a ' + attrs : '<button type="button" ' + attrs;
      const close = tag === 'a' ? '</a>' : '</button>';
      return open + ' class="set-row"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">' + SET_ICONS[icon] + '</svg>' +
        '<span class="flex-1"><span class="block set-title">' + esc(title) + '</span>' + (sub ? '<span class="block set-sub">' + esc(sub) + '</span>' : '') + '</span>' +
        '<span class="text-slate-400 text-xl">›</span>' + close;
    }

    function shareUrl() {
      const ua = navigator.userAgent || '';
      const isIos = /iPhone|iPad|iPod/i.test(ua) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
      if (isIos && CFG.appStore) return CFG.appStore;
      if (/Android/i.test(ua) && CFG.playStore) return CFG.playStore;
      return CFG.site;
    }
    function shareApp() {
      const url = shareUrl();
      if (navigator.share) {
        navigator.share({title: 'Wil App', text: I18N.setShareText, url: url}).catch(function () {});
        return;
      }
      if (navigator.clipboard) { navigator.clipboard.writeText(url).then(function () { showToast(I18N.setLinkCopied); }).catch(function () {}); }
    }

    function openAppearanceSheet() {
      const modes = ['system', 'light', 'dark'];
      openSheet('<p class="font-bold text-lg mb-2">' + esc(I18N.setAppearance) + '</p>' + modes.map(function (m) {
        return '<button type="button" class="sheet-option" data-theme="' + m + '"><span>' + esc(themeLabel(m)) + '</span><span class="text-blue-600">' + (m === currentTheme() ? '✓' : '') + '</span></button>';
      }).join(''));
      document.querySelectorAll('#sheet-panel [data-theme]').forEach(function (b) {
        b.addEventListener('click', function () { applyTheme(b.dataset.theme); closeSheet(); renderProfile(); });
      });
    }
    function openLanguageSheet() {
      openSheet('<p class="font-bold text-lg mb-2">' + esc(I18N.setLanguage) + '</p>' + I18N.languages.map(function (l) {
        return '<a class="sheet-option" href="/set-language?lang=' + l.code + '&to=' + encodeURIComponent('/app#profile') + '"><span>' + l.flag + ' ' + esc(l.name) + '</span><span class="text-blue-600">' + (l.code === LANG ? '✓' : '') + '</span></a>';
      }).join(''));
    }
    function openSubscriptionSheet() {
      if (ME.paywall && ME.subscribed) {
        const manage = (ME.manage_url && ME.manage_url.indexOf('https://') === 0)
          ? '<a href="' + esc(ME.manage_url) + '" target="_blank" rel="noopener" class="block w-full py-3.5 rounded-xl bg-blue-600 text-white font-bold text-sm text-center mb-3">' + esc(WIL_PW.manage) + '</a>' : '';
        openSheet('<p class="font-bold text-lg mb-1">' + esc(I18N.setManageSub) + '</p>' +
          '<p class="font-semibold text-green-600 mb-1">✅ ' + esc(WIL_PW.active) + '</p>' +
          '<p class="text-sm font-bold text-violet-700 mb-1">' + esc(wilPlanLine(ME)) + '</p>' +
          (ME.email ? '<p class="text-sm text-slate-500 mb-5">' + esc(ME.email) + '</p>' : '<div class="mb-5"></div>') + manage +
          '<a href="/auth/logout" class="block w-full py-3.5 rounded-xl bg-slate-100 text-slate-700 font-bold text-sm text-center mb-5">' + esc(WIL_PW.logout) + '</a>' +
          '<p class="font-bold text-sm text-slate-700 mb-1">' + esc(WIL_PW.lv.change) + '</p>' +
          '<div class="wilpw" style="margin-bottom:0;">' + wilPwActions('/app#profile') + '</div>');
        return;
      }
      if (ME.paywall) {
        openSheet('<p class="font-bold text-lg mb-1">' + esc(I18N.setManageSub) + '</p>' +
          '<p class="font-semibold text-blue-600 mb-1">' + esc(I18N.setSubPlan) + '</p>' +
          '<p class="text-sm font-bold text-violet-700 mb-2">' + esc(wilPlanLine(ME)) + '</p>' +
          '<p class="text-sm text-slate-500 leading-relaxed mb-2">' + esc(WIL_PW.sub) + '</p>' +
          '<div class="wilpw" style="margin-bottom:0;">' + wilPwActions('/app#profile') + '</div>');
        return;
      }
      openSheet('<p class="font-bold text-lg mb-1">' + esc(I18N.setManageSub) + '</p>' +
        '<p class="font-semibold text-blue-600 mb-2">' + esc(I18N.setSubPlan) + '</p>' +
        '<p class="text-sm text-slate-500 leading-relaxed mb-5">' + esc(I18N.setSubDesc) + '</p>' +
        '<button type="button" disabled class="block w-full py-3.5 rounded-xl bg-blue-200 text-white font-bold text-sm text-center mb-3 cursor-not-allowed">' + esc(I18N.setSubActivate) + ' · ' + esc(I18N.setSoon) + '</button>' +
        '<a href="/pricing" class="block w-full py-3.5 rounded-xl bg-slate-100 text-slate-700 font-bold text-sm text-center">' + esc(I18N.setSubOffers) + '</a>');
    }
    function openRestoreSheet() {
      // La restauration passe par l'App Store / Google Play : disponible dans l'application mobile.
      const store = shareUrl();
      const hasStore = store !== CFG.site;
      openSheet('<p class="font-bold text-lg mb-2">' + esc(I18N.setRestore) + '</p>' +
        '<p class="text-sm text-slate-500 leading-relaxed mb-5">' + esc(I18N.setRestoreDesc) + '</p>' +
        (hasStore ? '<a href="' + esc(store) + '" target="_blank" rel="noopener" class="block w-full py-3.5 rounded-xl bg-blue-600 text-white font-bold text-sm text-center mb-3">' + esc(I18N.setGetApp) + '</a>' : '') +
        '<button type="button" id="restore-close" class="block w-full py-3.5 rounded-xl bg-slate-100 text-slate-700 font-bold text-sm">' + esc(I18N.setDismiss) + '</button>');
      document.getElementById('restore-close').addEventListener('click', closeSheet);
    }
    function openDisconnectSheet() {
      openSheet('<p class="font-bold text-lg mb-2">' + esc(I18N.setDisconnect) + '</p>' +
        '<p class="text-sm text-slate-500 leading-relaxed mb-4">' + esc(I18N.setDisconnectDesc) + '</p>' +
        '<p id="disconnect-error" class="text-sm text-red-600 mb-3 hidden">' + esc(I18N.setActionError) + '</p>' +
        '<button type="button" id="disconnect-confirm" class="block w-full py-3.5 rounded-xl bg-slate-900 text-white font-bold text-sm mb-3">' + esc(I18N.setDisconnectConfirm) + '</button>' +
        '<button type="button" id="disconnect-cancel" class="block w-full py-3.5 rounded-xl bg-slate-100 text-slate-700 font-bold text-sm">' + esc(I18N.setCancel) + '</button>');
      document.getElementById('disconnect-cancel').addEventListener('click', closeSheet);
      document.getElementById('disconnect-confirm').addEventListener('click', disconnectTikTok);
    }
    function disconnectTikTok() {
      const sid = (function () { try { return localStorage.getItem('wilSession'); } catch (e) { return null; } })();
      const done = function () {
        ['wilTikTok', 'wilSession'].forEach(function (k) { try { localStorage.removeItem(k); } catch (e) {} });
        closeSheet();
        renderProfile();
      };
      if (!sid) { done(); return; }
      fetch('/api/disconnect-tiktok', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({session_id: sid})})
        .then(function (r) { if (!r.ok) throw new Error('http ' + r.status); done(); })
        .catch(function () { document.getElementById('disconnect-error').classList.remove('hidden'); });
    }
    function openCloseAccountSheet() {
      openSheet('<p class="font-bold text-lg mb-2">' + esc(I18N.setCloseTitle) + '</p>' +
        '<p class="text-sm text-slate-500 leading-relaxed mb-4">' + esc(I18N.setCloseDesc) + '</p>' +
        '<p id="close-error" class="text-sm text-red-600 mb-3 hidden">' + esc(I18N.setCloseError) + '</p>' +
        '<button type="button" id="close-confirm" class="block w-full py-3.5 rounded-xl bg-red-600 text-white font-bold text-sm mb-3">' + esc(I18N.setCloseConfirm) + '</button>' +
        '<button type="button" id="close-cancel" class="block w-full py-3.5 rounded-xl bg-slate-100 text-slate-700 font-bold text-sm">' + esc(I18N.setCancel) + '</button>');
      document.getElementById('close-cancel').addEventListener('click', closeSheet);
      document.getElementById('close-confirm').addEventListener('click', closeAccount);
    }
    function closeAccount() {
      const sid = (function () { try { return localStorage.getItem('wilSession'); } catch (e) { return null; } })();
      const wipe = function () {
        ['wilOnboarding', 'wilHistory', 'wilSaved', 'wilTikTok', 'wilSession', 'wilDiscover', 'wilTheme', 'wilReports'].forEach(function (k) { try { localStorage.removeItem(k); } catch (e) {} });
        location.href = '/';
      };
      if (!sid) { wipe(); return; }
      // Compte TikTok connecté : on supprime d'abord côté serveur, et on ne vide l'appareil qu'en cas de succès.
      fetch('/api/close-account', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({session_id: sid})})
        .then(function (r) { if (!r.ok) throw new Error('http ' + r.status); wipe(); })
        .catch(function () { document.getElementById('close-error').classList.remove('hidden'); });
    }

    function renderProfile() {
      const tiktok = readJson('wilTikTok', null);
      const account = tiktok
        ? '<div class="history-item text-center"><img src="' + esc(tiktok.avatar_url) + '" alt="" class="w-20 h-20 rounded-full object-cover mx-auto mb-3" onerror="this.style.display=&quot;none&quot;">' +
          '<p class="font-bold text-lg">' + esc(tiktok.display_name) + (tiktok.is_verified ? ' <span style="color:#0EA5E9">✔</span>' : '') + '</p>' +
          '<p class="text-sm text-slate-500">@' + esc(tiktok.username) + '</p>' +
          '<p class="text-xs font-semibold text-green-600 mt-2">✅ ' + esc(I18N.profileConnected) + '</p></div>'
        : '<div class="history-item text-center"><div class="w-16 h-16 mx-auto rounded-full bg-blue-50 flex items-center justify-center text-2xl mb-3">👤</div>' +
          '<p class="font-bold text-lg">' + esc(I18N.profileNotConnected) + '</p>' +
          '<p class="text-sm text-slate-500 mt-1 mb-4">' + esc(I18N.profileNotConnectedDesc) + '</p>' +
          '<a href="/tools/analyze-account" class="block w-full py-3.5 rounded-xl bg-slate-900 text-white font-bold text-sm">' + esc(I18N.profileConnectBtn) + '</a></div>';

      const lang = I18N.languages.filter(function (l) { return l.code === LANG; })[0];
      const rows =
        setRowHtml('appearance', I18N.setAppearance, themeLabel(currentTheme()), 'data-set="appearance"', 'button') +
        setRowHtml('language', I18N.setLanguage, lang ? lang.name : '', 'data-set="language"', 'button') +
        '<div class="set-sep"></div>' +
        setRowHtml('share', I18N.setShare, '', 'data-set="share"', 'button') +
        setRowHtml('restore', I18N.setRestore, '', 'data-set="restore"', 'button') +
        setRowHtml('subscription', I18N.setManageSub, ME.paywall ? (ME.subscribed ? wilPlanLine(ME) : WIL_PW.free) : '', 'data-set="subscription"', 'button') +
        (tiktok ? setRowHtml('unlink', I18N.setDisconnect, '', 'data-set="disconnect"', 'button') : '') +
        setRowHtml('close', I18N.setCloseAccount, '', 'data-set="close"', 'button') +
        setRowHtml('contact', I18N.setContact, '', 'href="' + esc(CFG.whatsapp) + '" target="_blank" rel="noopener"', 'a') +
        setRowHtml('terms', I18N.setTerms, '', 'href="/terms?from=app"', 'a') +
        setRowHtml('privacy', I18N.setPrivacy, '', 'href="/privacy?from=app"', 'a') +
        setRowHtml('redo', I18N.profileRedo, '', 'href="/onboarding"', 'a');

      document.getElementById('profile-content').innerHTML = account + '<div class="mt-5">' + rows + '</div>' +
        '<p class="text-center text-sm text-slate-400 mt-6">' + esc(I18N.setVersion) + ' : ' + esc(CFG.version) + '</p>';
    }

    document.getElementById('profile-content').addEventListener('click', function (event) {
      const btn = event.target.closest('button[data-set]');
      if (!btn) return;
      const action = btn.dataset.set;
      if (action === 'appearance') openAppearanceSheet();
      else if (action === 'language') openLanguageSheet();
      else if (action === 'share') shareApp();
      else if (action === 'restore') openRestoreSheet();
      else if (action === 'subscription') openSubscriptionSheet();
      else if (action === 'disconnect') openDisconnectSheet();
      else if (action === 'close') openCloseAccountSheet();
    });

    // ---------- BIBLIOTHÈQUE ----------
    const LIB_CATS = [
      {id: 'hooks', label: I18N.libCatHooks, key: 'hooks'},
      {id: 'ideas', label: I18N.libCatIdeas, key: 'video_ideas'},
      {id: 'hashtags', label: I18N.libCatHashtags, key: 'hashtags'},
      {id: 'saved', label: I18N.libCatSaved},
      {id: 'history', label: I18N.libCatHistory}
    ];
    let libCat = 'hooks';
    let libNiche = 'mine';
    let libItems = [];
    const libData = {};

    function readSaved() { return readJson('wilSaved', []); }
    function writeSaved(list) { try { localStorage.setItem('wilSaved', JSON.stringify(list)); } catch (e) {} }
    function itemId(cat, niche, text) { return cat + '|' + niche + '|' + text; }
    function itemDisplay(item) { return item.category === 'hashtags' ? '#' + item.text : item.text; }

    function setLibCat(id) {
      libCat = id;
      // 'mine' n'a de sens que pour les rubriques web ; Enregistrés/Historique utilisent 'all'.
      if (id === 'saved' || id === 'history') { if (libNiche === 'mine') libNiche = 'all'; }
      else if (libNiche === 'all') { libNiche = 'mine'; }
      renderLibrary();
    }
    function openHistory() { libCat = 'history'; showTab('library'); }

    function renderLibCats() {
      document.getElementById('lib-cats').innerHTML = LIB_CATS.map(function (c) {
        return '<button type="button" class="lib-cat' + (c.id === libCat ? ' active' : '') + '" data-cat="' + c.id + '">' + esc(c.label) + '</button>';
      }).join('');
      document.querySelectorAll('#lib-cats .lib-cat').forEach(function (b) {
        b.addEventListener('click', function () { setLibCat(b.dataset.cat); });
      });
    }

    function renderLibNiches() {
      const wrap = document.getElementById('lib-niches');
      if (libCat === 'history') { wrap.innerHTML = ''; return; }
      const first = (libCat === 'saved') ? {id: 'all', label: I18N.libPillAll} : {id: 'mine', label: I18N.libPillMine};
      const pills = [first].concat(I18N.niches.map(function (n) { return {id: n, label: nicheLabel(n)}; }));
      wrap.innerHTML = pills.map(function (p, i) {
        return '<button type="button" class="niche-pill' + (p.id === libNiche ? ' active' : '') + '" data-i="' + i + '">' + esc(p.label) + '</button>';
      }).join('');
      wrap.querySelectorAll('.niche-pill').forEach(function (b) {
        b.addEventListener('click', function () { libNiche = pills[Number(b.dataset.i)].id; renderLibrary(); });
      });
      const active = wrap.querySelector('.niche-pill.active');
      if (active) { wrap.scrollLeft = Math.max(0, active.offsetLeft - 20); }
    }

    function fetchLibrary(niche) {
      if (libData[niche]) return Promise.resolve(libData[niche]);
      return fetch('/api/library?niche_category=' + encodeURIComponent(niche) + '&lang=' + encodeURIComponent(LANG))
        .then(function (r) { return r.json().then(function (data) { return {ok: r.ok, status: r.status, data: data}; }); })
        .then(function (res) {
          if (!res.ok) {
            const err = new Error(wilErrText(res.data, res.status));
            err.locked = res.status === 402;
            throw err;
          }
          libData[niche] = res.data;
          return res.data;
        });
    }

    function libCardHtml(item, index) {
      const saved = readSaved().some(function (s) { return s.id === item.id; });
      const badge = item.starter
        ? '<span class="badge badge-starter">💡 ' + esc(I18N.libBadgeStarter) + '</span>'
        : '<span class="badge badge-trend">🔥 ' + esc(I18N.libBadge) + '</span>';
      return '<div class="idea-card" data-card="' + index + '"><div class="flex items-center justify-between mb-3">' + badge +
        '<span class="badge badge-niche">' + esc(nicheLabel(item.niche)) + '</span></div>' +
        '<p class="font-bold text-lg leading-snug">' + esc(itemDisplay(item)) + '</p>' +
        '<div class="flex justify-end gap-5 mt-4">' +
        '<button type="button" class="lib-action" data-act="copy" data-i="' + index + '">⧉ <span>' + esc(I18N.libCopy) + '</span></button>' +
        '<button type="button" class="lib-action' + (saved ? ' on' : '') + '" data-act="save" data-i="' + index + '">🔖 <span>' + esc(saved ? I18N.libSaved : I18N.libSave) + '</span></button>' +
        '</div></div>';
    }

    function showLibItems(items, emptyHtml) {
      libItems = items;
      document.getElementById('lib-content').innerHTML = items.length ? items.map(libCardHtml).join('') : emptyHtml;
    }

    function emptyState(icon, title, desc) {
      return '<div class="text-center py-14"><div class="w-20 h-20 mx-auto rounded-full bg-blue-50 flex items-center justify-center text-3xl mb-5">' + icon + '</div>' +
        '<p class="font-bold text-lg mb-2">' + esc(title) + '</p>' +
        (desc ? '<p class="text-sm text-slate-500 leading-relaxed px-6">' + esc(desc) + '</p>' : '') + '</div>';
    }

    let libRenderToken = 0;
    function renderLibrary() {
      renderLibCats();
      renderLibNiches();
      const content = document.getElementById('lib-content');
      document.getElementById('lib-banner').classList.toggle('hidden', libCat === 'saved' || libCat === 'history');

      if (libCat === 'history') {
        const history = readJson('wilHistory', []);
        libItems = [];
        content.innerHTML = history.length
          ? history.map(historyItemHtml).join('')
          : emptyState('🗂️', I18N.libraryEmptyTitle, I18N.libraryEmptyDesc);
        return;
      }

      if (libCat === 'saved') {
        const saved = readSaved().filter(function (s) { return libNiche === 'all' || s.niche === libNiche; });
        showLibItems(saved, emptyState('🔖', I18N.libSavedEmptyTitle, I18N.libSavedEmptyDesc));
        return;
      }

      const cat = LIB_CATS.filter(function (c) { return c.id === libCat; })[0];
      const targets = libNiche === 'mine' ? niches : [libNiche];
      if (targets.length === 0) { content.innerHTML = '<p class="text-sm text-slate-500">' + esc(I18N.discoverNoNiche) + '</p>'; return; }

      const token = ++libRenderToken;
      content.innerHTML = '<p class="text-sm text-slate-500 py-4">⏳ ' + esc(I18N.searching) + '</p>';
      Promise.all(targets.map(function (n) {
        return fetchLibrary(n).then(function (data) { return {niche: n, data: data}; });
      })).then(function (results) {
        if (token !== libRenderToken) return;
        const items = [];
        results.forEach(function (r) {
          (r.data[cat.key] || []).forEach(function (text) {
            items.push({id: itemId(cat.id, r.niche, text), category: cat.id, niche: r.niche, text: text, starter: r.data.source === 'starter'});
          });
        });
        const anyStarter = results.some(function (r) { return r.data.source === 'starter'; });
        document.getElementById('lib-banner-icon').textContent = anyStarter ? '💡' : '🔥';
        document.getElementById('lib-banner-text').textContent = anyStarter ? I18N.libBannerStarter : I18N.libBanner;
        showLibItems(items, emptyState('🗂️', I18N.libEmptyCategory, ''));
      }).catch(function (e) {
        if (token !== libRenderToken) return;
        if (e && e.locked) { content.innerHTML = wilNoticeHtml(WIL_PW.featTitle, WIL_PW.featSub, '/app#library'); return; }
        content.innerHTML = '<p class="text-sm text-red-600 mb-3">' + esc(e && e.message ? e.message : e) + '</p>' +
          '<button type="button" id="lib-retry" class="px-4 py-2 rounded-xl bg-slate-900 text-white text-sm font-bold">' + esc(I18N.libRetry) + '</button>';
        document.getElementById('lib-retry').addEventListener('click', renderLibrary);
      });
    }

    document.getElementById('lib-content').addEventListener('click', function (event) {
      const btn = event.target.closest('button[data-act]');
      if (!btn) return;
      const item = libItems[Number(btn.dataset.i)];
      if (!item) return;
      if (btn.dataset.act === 'copy') {
        if (navigator.clipboard) { navigator.clipboard.writeText(itemDisplay(item)).catch(function () {}); }
        const label = btn.querySelector('span');
        label.textContent = I18N.libCopied;
        setTimeout(function () { label.textContent = I18N.libCopy; }, 1500);
        return;
      }
      let saved = readSaved();
      if (saved.some(function (s) { return s.id === item.id; })) {
        saved = saved.filter(function (s) { return s.id !== item.id; });
      } else {
        saved.unshift({id: item.id, category: item.category, niche: item.niche, text: item.text});
      }
      writeSaved(saved);
      // Retirer une carte depuis Enregistrés la fait disparaître ; ailleurs on met à jour son bouton.
      if (libCat === 'saved') { renderLibrary(); return; }
      const isSaved = saved.some(function (s) { return s.id === item.id; });
      btn.classList.toggle('on', isSaved);
      btn.querySelector('span').textContent = isSaved ? I18N.libSaved : I18N.libSave;
    });

    let discoverLoaded = false;
    function showTab(name) {
      if (TABS.indexOf(name) === -1) name = 'home';
      TABS.forEach(function (t) {
        document.getElementById('tab-' + t).classList.toggle('hidden', t !== name);
      });
      document.querySelectorAll('.nav-item').forEach(function (b) { b.classList.toggle('active', b.dataset.tab === name); });
      if (name === 'discover' && !discoverLoaded) { discoverLoaded = true; loadDiscover(); }
      if (name === 'library') { renderLibrary(); }
      try { history.replaceState(null, '', '#' + name); } catch (e) {}
      window.scrollTo(0, 0);
    }

    function applyMe(me) {
      ME = me;
      if (me.paywall && !me.subscribed) {
        document.querySelectorAll('.nav-item[data-lock] span').forEach(function (el) {
          if (el.textContent.indexOf('🔒') === -1) el.textContent += ' 🔒';
        });
      }
      renderProfile();
    }
    fetch('/api/me').then(function (r) { return r.json(); }).then(applyMe).catch(function () {});

    renderHistory();
    renderProfile();
    showTab(location.hash.replace('#', '') || 'home');
  </script>
</body>
</html>
"""


@app.get("/app", response_class=HTMLResponse)
def app_shell_page(request: Request):
    """
    Application web après l'onboarding : 4 onglets (Accueil, Bibliothèque,
    Découvrir, Profil) avec une barre de navigation en bas. Tout l'état
    vient de localStorage : réponses de l'onboarding ("wilOnboarding"),
    historique des analyses ("wilHistory", alimenté par les pages
    d'analyse vidéo/script) et profil TikTok ("wilTikTok", écrit au
    retour de connexion). Sans onboarding mémorisé, la page redirige vers
    /onboarding avant même de s'afficher.
    """
    lang = _detect_ui_lang(request)
    tt = lambda key: t(lang, key)  # noqa: E731

    i18n = {
        "video": tt("app_tool_video_title"),
        "script": tt("app_tool_script_title"),
        "scoreSuffix": tt("app_score_suffix"),
        "historyEmpty": tt("app_history_empty"),
        "libraryEmptyTitle": tt("app_library_empty_title"),
        "libraryEmptyDesc": tt("app_library_empty_desc"),
        "discoverNoNiche": tt("app_discover_no_niche"),
        "ideasLabel": tt("tool_trending_ideas_label"),
        "hooksLabel": tt("tool_trending_hooks_label"),
        "searching": tt("tool_trending_searching"),
        "errorPrefix": tt("common_error_prefix"),
        "networkError": tt("common_network_error"),
        "profileConnected": tt("app_profile_connected"),
        "profileNotConnected": tt("app_profile_not_connected"),
        "profileNotConnectedDesc": tt("app_profile_not_connected_desc"),
        "profileConnectBtn": tt("app_profile_connect_btn"),
        "profileThemes": tt("app_profile_themes"),
        "profileGoal": tt("app_profile_goal"),
        "profileChallenge": tt("app_profile_challenge"),
        "profileRedo": tt("app_profile_redo"),
        "niches": NICHE_CATEGORIES,
        "nicheLabels": {n: niche_label(lang, n) for n in NICHE_CATEGORIES},
        "libCatHooks": tt("lib_cat_hooks"),
        "libCatIdeas": tt("lib_cat_ideas"),
        "libCatHashtags": tt("lib_cat_hashtags"),
        "libCatSaved": tt("lib_cat_saved"),
        "libCatHistory": tt("lib_cat_history"),
        "libPillMine": tt("lib_pill_mine"),
        "libPillAll": tt("lib_pill_all"),
        "discBanner": tt("disc_banner"),
        "discBannerStarter": tt("disc_banner_starter"),
        "discPotential": tt("disc_potential"),
        "discLevelHigh": tt("disc_level_high"),
        "discLevelGood": tt("disc_level_good"),
        "discLevelMedium": tt("disc_level_medium"),
        "discHook": tt("disc_hook"),
        "discLeft": tt("disc_left"),
        "discDoneTitle": tt("disc_done_title"),
        "discDoneDesc": tt("disc_done_desc"),
        "discGoSaved": tt("disc_go_saved"),
        "discEstimate": tt("disc_estimate"),
        "discSkip": tt("disc_skip"),
        "setAppearance": tt("set_appearance"),
        "setAppearanceSystem": tt("set_appearance_system"),
        "setAppearanceLight": tt("set_appearance_light"),
        "setAppearanceDark": tt("set_appearance_dark"),
        "setLanguage": tt("set_language"),
        "setShare": tt("set_share"),
        "setShareText": tt("set_share_text"),
        "setLinkCopied": tt("set_link_copied"),
        "setManageSub": tt("set_manage_sub"),
        "setSubPlan": tt("set_sub_plan"),
        "setSubDesc": tt("set_sub_desc"),
        "setSubOffers": tt("set_sub_offers"),
        "setSubActivate": tt("set_sub_activate"),
        "setSoon": tt("set_soon"),
        "setRestore": tt("set_restore"),
        "setRestoreDesc": tt("set_restore_desc"),
        "setGetApp": tt("set_get_app"),
        "setCloseAccount": tt("set_close_account"),
        "setCloseTitle": tt("set_close_title"),
        "setCloseDesc": tt("set_close_desc"),
        "setCloseConfirm": tt("set_close_confirm"),
        "setCloseError": tt("set_close_error"),
        "setCancel": tt("set_cancel"),
        "setDisconnect": tt("set_disconnect"),
        "setDisconnectDesc": tt("set_disconnect_desc"),
        "setDisconnectConfirm": tt("set_disconnect_confirm"),
        "setActionError": tt("set_action_error"),
        "setDismiss": tt("set_dismiss"),
        "setContact": tt("set_contact"),
        "setTerms": tt("set_terms"),
        "setPrivacy": tt("set_privacy"),
        "setVersion": tt("set_version"),
        "languages": [{"code": c, "name": LANG_NAMES[c], "flag": LANG_FLAGS[c]} for c in SUPPORTED_LANGS],
        "libBadge": tt("lib_badge"),
        "libBadgeStarter": tt("lib_badge_starter"),
        "libBanner": tt("lib_banner"),
        "libBannerStarter": tt("lib_banner_starter"),
        "libCopy": tt("lib_copy"),
        "libCopied": tt("lib_copied"),
        "libSave": tt("lib_save"),
        "libSaved": tt("lib_saved"),
        "libSavedEmptyTitle": tt("lib_saved_empty_title"),
        "libSavedEmptyDesc": tt("lib_saved_empty_desc"),
        "libRetry": tt("lib_retry"),
        "libEmptyCategory": tt("lib_empty_category"),
        "goals": {
            "views": tt("onboarding_goal_views"),
            "engagement": tt("onboarding_goal_engagement"),
            "fanbase": tt("onboarding_goal_fanbase"),
            "collabs": tt("onboarding_goal_collabs"),
            "other": tt("onboarding_goal_other"),
        },
        "challenges": {
            "followers": tt("onboarding_challenge_followers_title"),
            "engagement": tt("onboarding_challenge_engagement_title"),
            "reach": tt("onboarding_challenge_reach_title"),
        },
    }

    html = (
        _APP_SHELL_HTML.replace("__HEAD_ASSETS__", _ONBOARDING_HEAD_ASSETS)
        .replace("__NAV_CSS__", _NAV_POSITION_CSS + _THEME_CSS + _VIOLET_BUTTONS_CSS)
        .replace("__CFG__", _js_json({
            "site": SITE_URL,
            "appStore": APP_STORE_URL,
            "playStore": PLAY_STORE_URL,
            "whatsapp": WHATSAPP_URL,
            "version": APP_VERSION,
        }))
        .replace("__PW_JS__", paywall.ui_js(tt))
        .replace("__I18N__", _js_json(i18n))
        .replace("__LANG_JS__", _js_json(lang))
        .replace("__LANG__", lang)
    )
    for key in (
        "app_welcome", "app_home_subtitle", "app_tool_video_title", "app_tool_video_desc",
        "app_tool_script_title", "app_tool_script_desc", "app_tool_account_title",
        "app_tool_account_desc", "app_history_title", "app_see_all", "app_tab_home",
        "app_tab_library", "app_tab_discover", "app_tab_script", "app_tab_profile", "app_discover_subtitle",
        "lib_banner", "disc_new_today", "disc_banner", "set_title",
    ):
        html = html.replace(f"__T_{key}__", tt(key))
    return html


@app.get("/terms", response_class=HTMLResponse)
def terms_of_service(request: Request, from_app: str = Query("", alias="from")):
    """
    Conditions d'utilisation (tout regroupé dans un seul document : règles d'usage, abonnement, annulation,
    remboursement). Texte dans la langue de l'utilisateur (voir app/legal.py) ; le français fait foi.
    """
    return render_legal("terms", _detect_ui_lang(request), from_app == "app")


@app.get("/privacy", response_class=HTMLResponse)
def privacy_policy(request: Request, from_app: str = Query("", alias="from")):
    """Politique de confidentialité, dans la langue de l'utilisateur (voir app/legal.py)."""
    return render_legal("privacy", _detect_ui_lang(request), from_app == "app")


VIRAL_VIEW_THRESHOLD = 10_000

# En dessous de ce seuil, si peu de vues signifie presque toujours que
# TikTok a arrêté de pousser la vidéo dès les toutes premières secondes
# — le signe classique d'un hook qui ne retient pas l'attention. Sert de
# seuil de sévérité supplémentaire dans /api/analyze-video (voir
# analyze_video), en plus de VIRAL_VIEW_THRESHOLD.
VERY_LOW_VIEW_THRESHOLD = 1_000


def _virality_score(views: int) -> int:
    """
    Score de viralité 0-100 pour UNE vidéo, basé sur son nombre de vues,
    ancré sur VIRAL_VIEW_THRESHOLD plutôt que sur le taux d'engagement
    (qui se dilue avec la portée, voir _analyze_content_patterns) et
    plutôt que sur un classement relatif aux autres vidéos du compte (ce
    qui donnerait un score qui varie selon quelles vidéos sont dans le
    lot analysé, et resterait incalculable pour une vidéo isolée).

    Échelle logarithmique pour que la progression reste lisible sur toute
    la plage de vues possibles (de 0 à plusieurs millions) : franchir le
    seuil "viral" (10k vues) donne un score autour de 67/100, 100k vues
    ~83/100, 1M+ vues plafonne à 100/100.
    """
    if views <= 0:
        return 0
    score = 100 * math.log10(views + 1) / math.log10(VIRAL_VIEW_THRESHOLD * 100 + 1)
    return max(0, min(100, round(score)))


def _extract_text_block(response_json: dict) -> str:
    """
    Extrait le texte d'une réponse Claude en cherchant le premier bloc de
    type "text" dans response["content"], au lieu de supposer que
    content[0] est ce bloc. Claude Sonnet 5 a le raisonnement étendu actif
    par défaut : content[0] peut être un bloc "thinking" avant le texte,
    ce qui faisait planter le code avec un KeyError('text') sur
    content[0]["text"] (bug identifié le 23/09/2026 juste après la
    bascule vers Sonnet 5). Renvoie le DERNIER bloc texte trouvé (le plus
    susceptible d'être la réponse finale plutôt qu'un raisonnement
    intermédiaire), vide si aucun.
    """
    content_blocks = response_json.get("content", [])
    text_blocks = [b["text"] for b in content_blocks if b.get("type") == "text"]
    return text_blocks[-1] if text_blocks else ""


# Intro partagée par TOUTES les routes IA, une version par langue
# d'interface (voir app/translations.py SUPPORTED_LANGS). Chaque bloc est
# identique mot pour mot à chaque appel DANS LA MÊME LANGUE, donc marqué
# "cache_control" pour le prompt caching Anthropic — un cache distinct
# par langue. Le premier appel dans une langue paye 1,25x le prix normal
# sur ce bloc (écriture du cache), tous les appels suivants dans les 5
# minutes (n'importe quelle route, même langue) ne payent que 0,10x —
# 90% moins cher. Ne JAMAIS rendre ce bloc dynamique (chiffres, nom du
# compte...) : la moindre différence d'un seul caractère invalide le
# cache pour cet appel.
_AI_INTRO_BY_LANG = {
    "fr": "Tu es un expert TikTok senior — coach de croissance, scénariste et monteur — connu pour des analyses extrêmement concrètes et jamais génériques. Rédige ta réponse entièrement en français.",
    "en": "You are a senior TikTok expert — growth coach, scriptwriter and editor — known for extremely concrete analyses that are never generic. Write your entire response in English.",
    "de": "Sie sind ein erfahrener TikTok-Experte — Wachstumscoach, Drehbuchautor und Cutter — bekannt für äußerst konkrete, nie generische Analysen. Verfassen Sie Ihre gesamte Antwort auf Deutsch.",
    "es": "Eres un experto senior de TikTok — coach de crecimiento, guionista y editor — conocido por análisis extremadamente concretos y nunca genéricos. Redacta tu respuesta completa en español.",
    "pt": "Você é um especialista sénior em TikTok — coach de crescimento, argumentista e editor — conhecido por análises extremamente concretas e nunca genéricas. Escreva a sua resposta inteiramente em português.",
    "it": "Sei un esperto senior di TikTok — coach di crescita, sceneggiatore e montatore — noto per analisi estremamente concrete e mai generiche. Scrivi la tua risposta interamente in italiano.",
}

_CACHED_SYSTEM_BLOCKS = {
    lang: f"{_AI_INTRO_BY_LANG[lang]}\n\n{get_style_guide(lang)}"
    for lang in SUPPORTED_LANGS
}


def _cached_messages(dynamic_prompt: str, ui_lang: str = DEFAULT_LANG) -> list[dict]:
    """
    Construit le tableau "messages" pour l'API Anthropic en séparant le
    bloc commun mis en cache (_CACHED_SYSTEM_BLOCKS[ui_lang]) du reste du
    prompt, propre à chaque appel (données du compte/vidéo, instructions
    spécifiques, schéma JSON attendu) et donc jamais mis en cache.
    """
    lang = ui_lang if ui_lang in _CACHED_SYSTEM_BLOCKS else DEFAULT_LANG
    return [{
        "role": "user",
        "content": [
            {
                "type": "text",
                "text": _CACHED_SYSTEM_BLOCKS[lang],
                "cache_control": {"type": "ephemeral"},
            },
            {
                "type": "text",
                "text": dynamic_prompt,
            },
        ],
    }]


# 3 pages = 60 vidéos max. Réduit depuis 10 (200 vidéos) : chaque page est
# un appel séquentiel à l'API TikTok (le curseur de pagination dépend de
# la réponse précédente, impossible à paralléliser), donc c'était la
# principale cause de lenteur de l'analyse. 60 vidéos récentes restent
# largement suffisantes pour des corrélations fiables.
MAX_PAGES = 3


async def _fetch_all_videos(client: httpx.AsyncClient, access_token: str) -> list[dict]:
    """
    Récupère TOUTES les vidéos du compte connecté, en gérant la pagination
    (TikTok ne renvoie que 20 vidéos par appel). Renvoie la liste complète
    de vidéos avec leurs stats (vues, likes, commentaires, partages).
    """
    all_videos: list[dict] = []
    cursor = 0
    has_more = True
    pages_fetched = 0

    while has_more and pages_fetched < MAX_PAGES:
        body = {"max_count": 20}
        if cursor:
            body["cursor"] = cursor

        response = await client.post(
            "https://open.tiktokapis.com/v2/video/list/",
            params={
                "fields": "id,title,cover_image_url,create_time,duration,"
                          "like_count,comment_count,share_count,view_count"
            },
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
            },
            json=body,
        )

        if response.status_code != 200:
            raise HTTPException(
                status_code=502,
                detail=f"Erreur API TikTok (video.list): {response.status_code} {response.text}",
            )

        page_data = response.json().get("data", {})
        all_videos.extend(page_data.get("videos", []))

        has_more = page_data.get("has_more", False)
        cursor = page_data.get("cursor", 0)
        pages_fetched += 1

    return all_videos


async def _fetch_account_stats(client: httpx.AsyncClient, access_token: str) -> dict | None:
    """
    Récupère les stats agrégées du compte (abonnés, likes totaux
    cumulés depuis toujours, nombre de vidéos) via l'API TikTok — champs
    disponibles sous le scope "user.info.stats" (déjà approuvé en
    Production, voir TIKTOK_EXTRA_SCOPES). Renvoie None en cas d'échec
    plutôt que de faire échouer toute l'analyse : ces stats sont un
    complément, pas une donnée bloquante.
    """
    try:
        response = await client.get(
            "https://open.tiktokapis.com/v2/user/info/",
            params={"fields": "follower_count,following_count,likes_count,video_count"},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if response.status_code != 200:
            return None
        user_info = response.json().get("data", {}).get("user", {})
        return {
            "follower_count": user_info.get("follower_count", 0),
            "following_count": user_info.get("following_count", 0),
            "likes_count": user_info.get("likes_count", 0),
            "video_count": user_info.get("video_count", 0),
        }
    except Exception:
        return None


def _compute_engagement(video: dict) -> dict:
    """Calcule le taux d'engagement et le score de viralité d'une vidéo, et renvoie un dict enrichi."""
    views = video.get("view_count", 0)
    likes = video.get("like_count", 0)
    comments = video.get("comment_count", 0)
    shares = video.get("share_count", 0)
    engagement_rate = round((likes + comments + shares) / views * 100, 2) if views > 0 else 0
    hashtags = re.findall(r"#(\w+)", video.get("title", ""))
    return {
        "id": video.get("id"),
        "title": video.get("title", ""),
        "cover_image_url": video.get("cover_image_url", ""),
        "create_time": video.get("create_time"),
        "duration": video.get("duration"),
        "virality_score": _virality_score(views),
        "view_count": views,
        "like_count": likes,
        "comment_count": comments,
        "share_count": shares,
        "engagement_rate": engagement_rate,
        "hashtags": hashtags,
    }


def _analyze_hashtags(videos: list[dict]) -> dict:
    """
    Analyse l'usage des hashtags sur l'ensemble des vidéos :
    - fréquence de chaque hashtag
    - répétition excessive (même set de hashtags copié-collé partout)
    - hashtags associés à des vidéos à faible PORTÉE (vues), pas à un
      taux d'engagement faible — le taux d'engagement se dilue avec la
      portée (voir _analyze_content_patterns), donc comparer dessus ferait
      ressortir à tort les hashtags des vidéos à petite audience comme
      "sous-performants" alors qu'ils ont juste touché moins de monde.
    - vidéos sans aucun hashtag
    """
    all_tags: list[str] = []
    videos_without_tags = 0
    tag_to_views: dict[str, list[int]] = {}

    for video in videos:
        tags = video.get("hashtags", [])
        if not tags:
            videos_without_tags += 1
        for tag in tags:
            tag_lower = tag.lower()
            all_tags.append(tag_lower)
            tag_to_views.setdefault(tag_lower, []).append(video["view_count"])

    tag_counts = Counter(all_tags)
    total_videos = len(videos)
    most_common = tag_counts.most_common(10)

    # Un hashtag est "sur-répété" s'il apparaît sur plus de 70% des vidéos
    # ET qu'il n'y a que très peu de hashtags différents utilisés au total
    # (signe d'un même bloc de hashtags copié-collé sans réflexion).
    overused = [
        tag for tag, count in most_common
        if total_videos > 0 and count / total_videos >= 0.7
    ]

    # Hashtags dont le nombre de vues moyen associé est nettement inférieur
    # à la moyenne générale du compte (piste : ce hashtag n'aide pas la
    # portée, voire dessert les vidéos qui l'utilisent).
    overall_avg = (
        sum(v["view_count"] for v in videos) / len(videos) if videos else 0
    )
    underperforming_tags = [
        tag for tag, views in tag_to_views.items()
        if len(views) >= 2 and (sum(views) / len(views)) < overall_avg * 0.5
    ]

    return {
        "unique_hashtags_count": len(tag_counts),
        "most_used_hashtags": [{"tag": t, "count": c} for t, c in most_common],
        "overused_hashtags": overused,
        "underperforming_hashtags": underperforming_tags[:5],
        "videos_without_hashtags": videos_without_tags,
        "videos_without_hashtags_pct": (
            round(videos_without_tags / total_videos * 100, 1) if total_videos else 0
        ),
    }


def _avg_views(videos: list[dict]) -> float | None:
    return round(sum(v["view_count"] for v in videos) / len(videos), 0) if videos else None


def _posting_time_bucket(create_time: int | None) -> str | None:
    """
    Classe un horodatage Unix dans un créneau de 6h (heure UTC — pas
    forcément l'heure locale du créateur). Factorisé pour être réutilisé
    à la fois sur l'ensemble des vidéos d'un compte (_analyze_content_patterns)
    et sur UNE vidéo précise (analyze_video, pour comparer son créneau à
    celui qui marche le mieux sur ce compte).
    """
    if not create_time:
        return None
    hour = time.gmtime(create_time).tm_hour
    if hour < 6:
        return "nuit (0h-6h UTC)"
    if hour < 12:
        return "matin (6h-12h UTC)"
    if hour < 18:
        return "après-midi (12h-18h UTC)"
    return "soir (18h-24h UTC)"


def _best_posting_bucket(content_patterns: dict) -> str | None:
    """
    Renvoie le label du créneau de publication avec le plus de vues en
    moyenne sur ce compte (voir signals["posting_time"] dans
    _analyze_content_patterns), ou None si le signal n'a pas pu être
    calculé (pas assez de vidéos réparties sur au moins 2 créneaux).
    """
    posting_time = content_patterns.get("posting_time")
    if not posting_time:
        return None
    return max(posting_time.items(), key=lambda item: item[1]["avg_views"])[0]


def _posting_time_alignment(content_patterns: dict) -> dict | None:
    """
    Mesure si le compte publie DÉJÀ majoritairement dans son créneau le
    plus performant (`best_posting_bucket`, celui avec le plus de vues
    en moyenne), ou s'il disperse ses publications ailleurs. C'est le
    vrai critère pour recommander de poster de préférence au moment où
    les abonnés sont le plus connectés — peu importe si le compte est
    par ailleurs "régulier" à un mauvais horaire, ce qui compte c'est
    l'alignement avec le créneau qui marche le mieux. Renvoie None si
    aucun créneau ne se détache clairement (pas assez de données).
    """
    posting_time = content_patterns.get("posting_time")
    if not posting_time:
        return None
    best_label, best_data = max(posting_time.items(), key=lambda item: item[1]["avg_views"])
    total_with_bucket = sum(b["count"] for b in posting_time.values())
    if total_with_bucket == 0:
        return None
    aligned_ratio = round(best_data["count"] / total_with_bucket, 2)
    return {
        "best_bucket": best_label,
        "best_bucket_count": best_data["count"],
        "total_with_bucket": total_with_bucket,
        "aligned_ratio": aligned_ratio,
        # En dessous de 50%, la majorité des vidéos sortent EN DEHORS du
        # créneau le plus performant : il y a une vraie marge de progrès
        # à recommander de poster plus souvent au bon moment.
        "is_misaligned": aligned_ratio < 0.5,
    }


def _analyze_content_patterns(videos: list[dict]) -> dict:
    """
    Calcule des corrélations précises entre des caractéristiques du titre/
    format des vidéos et leur PORTÉE (nombre de vues), pour donner à l'IA
    de vrais signaux chiffrés plutôt que de la laisser "deviner" un pattern
    en lisant une liste de titres. Chaque signal n'est renvoyé que s'il y a
    au moins 2 vidéos de chaque côté de la comparaison (sinon trop peu de
    données pour être fiable, et on préfère ne rien affirmer).

    On compare sur les VUES, pas le taux d'engagement : le taux
    d'engagement se dilue mécaniquement quand la portée augmente (une
    vidéo à faible audience touche surtout des fans fidèles, ratio gonflé),
    donc comparer dessus ferait ressortir des formats à faible portée comme
    "meilleurs" — l'inverse de ce qu'on veut pour identifier ce qui aide
    vraiment un compte à percer.
    """
    signals = {}

    with_question = [v for v in videos if "?" in (v.get("title") or "")]
    without_question = [v for v in videos if "?" not in (v.get("title") or "")]
    if len(with_question) >= 2 and len(without_question) >= 2:
        signals["question_in_title"] = {
            "avg_views_with": _avg_views(with_question),
            "avg_views_without": _avg_views(without_question),
            "count_with": len(with_question),
            "count_without": len(without_question),
        }

    with_digit = [v for v in videos if any(c.isdigit() for c in (v.get("title") or ""))]
    without_digit = [v for v in videos if not any(c.isdigit() for c in (v.get("title") or ""))]
    if len(with_digit) >= 2 and len(without_digit) >= 2:
        signals["digit_in_title"] = {
            "avg_views_with": _avg_views(with_digit),
            "avg_views_without": _avg_views(without_digit),
            "count_with": len(with_digit),
            "count_without": len(without_digit),
        }

    durations = [v["duration"] for v in videos if v.get("duration")]
    if len(durations) >= 4:
        median_duration = sorted(durations)[len(durations) // 2]
        short_videos = [v for v in videos if v.get("duration") and v["duration"] <= median_duration]
        long_videos = [v for v in videos if v.get("duration") and v["duration"] > median_duration]
        if len(short_videos) >= 2 and len(long_videos) >= 2:
            signals["video_duration"] = {
                "median_duration_seconds": median_duration,
                "avg_views_short": _avg_views(short_videos),
                "avg_views_long": _avg_views(long_videos),
                "count_short": len(short_videos),
                "count_long": len(long_videos),
            }

    # Créneau de publication (heure UTC — pas forcément l'heure locale du
    # créateur, à préciser si on affiche ce signal : c'est une tendance,
    # pas un horaire exact à respecter).
    buckets = {"nuit (0h-6h UTC)": [], "matin (6h-12h UTC)": [], "après-midi (12h-18h UTC)": [], "soir (18h-24h UTC)": []}
    for v in videos:
        label = _posting_time_bucket(v.get("create_time"))
        if label:
            buckets[label].append(v)
    populated_buckets = {k: v for k, v in buckets.items() if len(v) >= 2}
    if len(populated_buckets) >= 2:
        signals["posting_time"] = {
            label: {"avg_views": _avg_views(vids), "count": len(vids)}
            for label, vids in populated_buckets.items()
        }

    return signals


def _analyze_recency(videos: list[dict]) -> dict | None:
    """
    Compare la performance des vidéos les plus récentes à la meilleure
    vidéo du compte et à la moyenne générale, pour détecter un signal de
    plateau directement dans UNE analyse — sans attendre plusieurs
    semaines d'historique account_snapshots. `videos` doit déjà être
    trié par date décroissante (le plus récent en premier, cf. le tri
    dans analyze_account).

    Sert à produire le type d'observation "tes vidéos récentes plafonnent
    à X vues alors que ta meilleure a fait Y" — un signal réel sur CE
    compte, pas une comparaison inventée à d'autres comptes.
    """
    if len(videos) < 5:
        return None
    recent = videos[:5]
    recent_avg_views = round(sum(v["view_count"] for v in recent) / len(recent))
    overall_avg_views = round(sum(v["view_count"] for v in videos) / len(videos))
    best_views = max(v["view_count"] for v in videos)
    if overall_avg_views == 0 or best_views == 0:
        return None
    return {
        "recent_avg_views": recent_avg_views,
        "recent_count": len(recent),
        "overall_avg_views": overall_avg_views,
        "best_views": best_views,
        # Signal de plateau seulement si les vidéos récentes sont
        # nettement en dessous de la moyenne générale (pas juste du bruit
        # statistique normal) — évite de crier au plateau sur une simple
        # fluctuation.
        "is_plateau": recent_avg_views < overall_avg_views * 0.6,
    }


def _niche_cache_key(niche_category: str, lang: str) -> str:
    return f"{niche_category.strip().lower()}:{lang}"


def _cache_get(cache_type: str, cache_key: str) -> dict | list | None:
    """
    Lit le cache tendances (hashtags ou idées) depuis Supabase si
    configuré, sinon depuis les dicts en mémoire (repli local). Renvoie
    None si absent ou expiré (TTL 24h, TRENDING_CACHE_TTL_SECONDS).
    """
    supabase = get_supabase()
    if supabase:
        res = (
            supabase.table("trending_cache")
            .select("data,cached_at")
            .eq("cache_key", cache_key)
            .eq("cache_type", cache_type)
            .limit(1)
            .execute()
        )
        if not res.data:
            return None
        row = res.data[0]
        cached_at = datetime.fromisoformat(row["cached_at"]).timestamp()
        if (time.time() - cached_at) < TRENDING_CACHE_TTL_SECONDS:
            return row["data"]
        return None

    store = _trending_hashtags_cache if cache_type == "hashtags" else _trending_ideas_cache
    cached = store.get(cache_key)
    if cached and (time.time() - cached["cached_at"]) < TRENDING_CACHE_TTL_SECONDS:
        return cached["hashtags"] if cache_type == "hashtags" else cached["data"]
    return None


def _cache_set(cache_type: str, cache_key: str, data: dict | list) -> None:
    """Écrit dans le cache tendances (Supabase si configuré, sinon en mémoire)."""
    supabase = get_supabase()
    if supabase:
        supabase.table("trending_cache").upsert({
            "cache_key": cache_key,
            "cache_type": cache_type,
            "data": data,
            "cached_at": datetime.now(timezone.utc).isoformat(),
        }).execute()
    elif cache_type == "hashtags":
        _trending_hashtags_cache[cache_key] = {"hashtags": data, "cached_at": time.time()}
    else:
        _trending_ideas_cache[cache_key] = {"data": data, "cached_at": time.time()}


async def _get_trending_hashtags(niche_category: str, lang: str) -> list[str] | None:
    """
    Récupère les hashtags réellement tendance pour une catégorie de niche
    et une langue données, via l'outil de recherche web de Claude.
    Résultat mis en cache 24h par (catégorie, langue) pour limiter le coût
    et la latence — une recherche par catégorie+langue par jour maximum,
    pas une par utilisateur/analyse.
    """
    if not niche_category or not ANTHROPIC_API_KEY:
        return None

    cache_key = _niche_cache_key(niche_category, lang)
    cached = await asyncio.to_thread(_cache_get, "hashtags", cache_key)
    if cached:
        return cached

    prompt = f"""Cherche sur le web les hashtags TikTok réellement tendance
en ce moment pour la catégorie de niche suivante : "{niche_category}",
pour un public dont la langue a le code ISO 639-1 "{lang}".

Réponds UNIQUEMENT avec un objet JSON (pas de markdown, pas de balises de
code), avec exactement ce champ :
{{"hashtags": ["5 hashtags tendance actuels, sans le symbole #"]}}"""

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": ANTHROPIC_API_KEY,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": "claude-sonnet-5",
                    "max_tokens": 800,
                    "output_config": {"effort": "low"},
                    "tools": [
                        {"type": "web_search_20250305", "name": "web_search", "max_uses": 2}
                    ],
                    "messages": [{"role": "user", "content": prompt}],
                },
            )

        if response.status_code != 200:
            return None

        content_blocks = response.json().get("content", [])
        text_blocks = [b["text"] for b in content_blocks if b.get("type") == "text"]
        raw_text = text_blocks[-1] if text_blocks else ""

        cleaned = raw_text.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`")
            if cleaned.startswith("json"):
                cleaned = cleaned[4:]
            cleaned = cleaned.strip()

        parsed = json.loads(cleaned)
        hashtags = parsed.get("hashtags")
        if not hashtags:
            return None

        await asyncio.to_thread(_cache_set, "hashtags", cache_key, hashtags)
        return hashtags
    except Exception:
        # En cas d'échec (timeout, réponse invalide...), on ne casse pas
        # toute l'analyse — on retombe simplement sur les suggestions
        # génériques déjà présentes dans le rapport IA.
        return None


_trending_ideas_cache: dict[str, dict] = {}


async def _get_trending_content_ideas(niche_category: str, lang: str) -> dict | None:
    """
    Récupère, via recherche web, des idées de vidéos et des types de
    hooks (accroches) actuellement tendance pour une catégorie de niche et
    une langue données. Résultat mis en cache 24h par (catégorie, langue)
    (même logique que les hashtags tendance), pour limiter le coût des
    recherches web.
    """
    if not niche_category or not ANTHROPIC_API_KEY:
        return None

    cache_key = _niche_cache_key(niche_category, lang)
    cached = await asyncio.to_thread(_cache_get, "ideas", cache_key)
    if cached:
        return cached

    lang_instruction = (
        "RÉDIGÉ EN FRANÇAIS" if lang == "fr"
        else f'rédigé dans la langue de code ISO 639-1 "{lang}"'
    )
    prompt = f"""Cherche sur le web les tendances actuelles sur TikTok pour
la catégorie de niche suivante : "{niche_category}" (public dont la langue
a le code ISO 639-1 "{lang}") — à la fois en termes de formats/idées de
vidéos qui marchent bien en ce moment, et de types d'accroches (hooks)
efficaces actuellement.

Réponds UNIQUEMENT avec un objet JSON (pas de markdown, pas de balises de
code), {lang_instruction}, avec exactement ces champs :
{{
  "video_ideas": ["4-5 idées de vidéos concrètes et actuelles pour cette niche"],
  "trending_hooks": ["3-4 types d'accroches (hooks) qui fonctionnent bien en ce moment, avec un exemple concret de phrase pour chacune"]
}}"""

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": ANTHROPIC_API_KEY,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": "claude-sonnet-5",
                    "max_tokens": 1400,
                    "output_config": {"effort": "low"},
                    "tools": [
                        {"type": "web_search_20250305", "name": "web_search", "max_uses": 2}
                    ],
                    "messages": [{"role": "user", "content": prompt}],
                },
            )

        if response.status_code != 200:
            return None

        content_blocks = response.json().get("content", [])
        text_blocks = [b["text"] for b in content_blocks if b.get("type") == "text"]
        raw_text = text_blocks[-1] if text_blocks else ""

        cleaned = raw_text.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`")
            if cleaned.startswith("json"):
                cleaned = cleaned[4:]
            cleaned = cleaned.strip()

        parsed = json.loads(cleaned)
        if not parsed.get("video_ideas") and not parsed.get("trending_hooks"):
            return None

        await asyncio.to_thread(_cache_set, "ideas", cache_key, parsed)
        return parsed
    except Exception:
        return None


@app.get("/api/trending-ideas", response_class=JSONResponse)
async def trending_ideas(request: Request, niche_category: str, lang: str = "fr"):
    """
    Route dédiée : renvoie des idées de vidéos et des hooks tendance pour
    une catégorie de niche et une langue données. Peut être appelée
    séparément de l'analyse complète du compte (ex: bouton "Idées
    tendance" dans l'app), avec le même système de cache 24h par
    catégorie+langue pour limiter le coût.
    """
    await paywall.require_subscription(request)
    ratelimit.check(request, "content", 120)
    if niche_category not in NICHE_CATEGORIES:
        niche_category = "Autre"
    result = await _get_trending_content_ideas(niche_category, lang)
    if not result:
        raise HTTPException(
            status_code=502,
            detail="Impossible de récupérer les tendances pour le moment. Réessaie plus tard.",
        )
    return JSONResponse(content=result)


_library_memory_cache: dict[str, dict] = {}
_library_locks: dict[str, asyncio.Lock] = {}
LIBRARY_MAX_ITEMS = 12


def _current_week_key() -> str:
    iso = datetime.now(timezone.utc).isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _library_cache_get(cache_key: str) -> dict | None:
    supabase = get_supabase()
    if supabase:
        res = (
            supabase.table("trending_cache")
            .select("data")
            .eq("cache_key", cache_key)
            .eq("cache_type", "ideas")
            .limit(1)
            .execute()
        )
        return res.data[0]["data"] if res.data else None
    return _library_memory_cache.get(cache_key)


def _library_cache_set(cache_key: str, data: dict) -> None:
    supabase = get_supabase()
    if supabase:
        # Même table que les autres caches de tendances (cache_type "ideas") ; la
        # clé contient la semaine ISO, donc le contenu est renouvelé chaque semaine.
        supabase.table("trending_cache").upsert({
            "cache_key": cache_key,
            "cache_type": "ideas",
            "data": data,
            "cached_at": datetime.now(timezone.utc).isoformat(),
        }).execute()
    else:
        _library_memory_cache[cache_key] = data


def _clean_library_list(values, *, strip_hash: bool = False) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for value in values or []:
        if not isinstance(value, str):
            continue
        text = value.strip()
        if strip_hash:
            text = text.lstrip("#").strip()
        key = text.lower()
        if text and key not in seen:
            seen.add(key)
            cleaned.append(text[:300])
    return cleaned[:LIBRARY_MAX_ITEMS]


async def _fetch_library_from_web(niche_category: str, lang: str, week: str) -> dict | None:
    """
    Une recherche web Claude par (niche, langue, semaine) qui alimente les 3
    rubriques de la Bibliothèque (hooks, idées de vidéos, hashtags). Seules
    des tendances trouvées sur le web sont renvoyées, jamais de statistique.
    """
    if not ANTHROPIC_API_KEY:
        print("[library] ANTHROPIC_API_KEY manquant : contenu de départ affiché à la place")
        return None

    lang_instruction = (
        "RÉDIGÉ EN FRANÇAIS" if lang == "fr"
        else f'rédigé dans la langue de code ISO 639-1 "{lang}"'
    )
    prompt = f"""Cherche sur le web les tendances TikTok actuelles pour la catégorie
de niche suivante : "{niche_category}" (public dont la langue a le code ISO
639-1 "{lang}"). Tu alimentes une bibliothèque mise à jour chaque semaine.

Réponds UNIQUEMENT avec un objet JSON (pas de markdown, pas de balises de
code), {lang_instruction}, avec exactement ces champs :
{{
  "hooks": ["8 phrases d'ouverture (hooks) concrètes, prêtes à adapter, d'UNE phrase chacune, qui fonctionnent bien en ce moment dans cette niche"],
  "video_ideas": ["8 idées de vidéos concrètes et actuelles pour cette niche, d'une phrase chacune"],
  "hashtags": ["10 hashtags réellement tendance pour cette niche, sans le symbole #"]
}}

RÈGLES : appuie-toi sur ce que tes recherches montrent vraiment ; si tu
manques de sources fiables, donne MOINS d'éléments plutôt que d'en
inventer. Ne donne aucune statistique chiffrée."""

    try:
        async with httpx.AsyncClient(timeout=90) as client:
            response = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": ANTHROPIC_API_KEY,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": "claude-sonnet-5",
                    "max_tokens": 2500,
                    "output_config": {"effort": "low"},
                    "tools": [
                        {"type": "web_search_20250305", "name": "web_search", "max_uses": 3}
                    ],
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
        if response.status_code != 200:
            print(f"[library] Anthropic {response.status_code} pour {niche_category}/{lang}: {response.text[:300]}")
            return None

        raw_text = _extract_text_block(response.json())
        cleaned = raw_text.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`")
            if cleaned.startswith("json"):
                cleaned = cleaned[4:]
            cleaned = cleaned.strip()
        parsed = json.loads(cleaned)

        hooks = _clean_library_list(parsed.get("hooks"))
        ideas = _clean_library_list(parsed.get("video_ideas"))
        hashtags = _clean_library_list(parsed.get("hashtags"), strip_hash=True)
        if not (hooks or ideas or hashtags):
            return None
        return {
            "week": week,
            "niche_category": niche_category,
            "lang": lang,
            "source": "web",
            "hooks": hooks,
            "video_ideas": ideas,
            "hashtags": hashtags,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as exc:
        print(f"[library] échec de la recherche web pour {niche_category}/{lang}: {exc!r}")
        return None


# Après un échec de la recherche web, on ne la relance pas pendant 10 minutes
# pour la même niche/langue (évite de marteler l'API si elle est en panne).
_library_retry_after: dict[str, float] = {}
LIBRARY_RETRY_DELAY_SECONDS = 10 * 60


async def _get_library(niche_category: str, lang: str) -> dict | None:
    """
    Contenu de la Bibliothèque pour une niche : lu depuis le cache de la
    semaine en cours, sinon généré UNE fois (recherche web) puis partagé par
    tous les utilisateurs jusqu'à la semaine suivante. Un verrou par clé évite
    de lancer plusieurs recherches identiques en parallèle.
    """
    week = _current_week_key()
    cache_key = f"library:{week}:{_niche_cache_key(niche_category, lang)}"

    async def read_cache() -> dict | None:
        try:
            return await asyncio.to_thread(_library_cache_get, cache_key)
        except Exception as exc:  # base de données indisponible : on continue sans le cache
            print(f"[library] lecture du cache impossible : {exc!r}")
            return None

    cached = await read_cache()
    if cached:
        return cached

    lock = _library_locks.setdefault(cache_key, asyncio.Lock())
    async with lock:
        cached = await read_cache()
        if cached:
            return cached
        if _library_retry_after.get(cache_key, 0) > time.time():
            return None
        data = await _fetch_library_from_web(niche_category, lang, week)
        if data:
            try:
                await asyncio.to_thread(_library_cache_set, cache_key, data)
            except Exception as exc:  # le contenu est servi même s'il n'a pas pu être mis en cache
                print(f"[library] écriture du cache impossible : {exc!r}")
        else:
            _library_retry_after[cache_key] = time.time() + LIBRARY_RETRY_DELAY_SECONDS
        return data


@app.get("/api/library", response_class=JSONResponse)
async def library(request: Request, niche_category: str, lang: str = DEFAULT_LANG):
    """
    Bibliothèque (onglet "Bibliothèque" de /app) : hooks, idées de vidéos et
    hashtags tendance d'une niche, renouvelés chaque semaine à partir de
    recherches web de Claude ("source": "web"). Si la recherche échoue, un
    contenu de départ écrit à la main est renvoyé ("source": "starter") pour
    qu'aucune rubrique ne soit vide. Première version : uniquement le web ; les
    vidéos des utilisateurs ne servent PAS à l'alimenter (pas de
    consentement recueilli pour le moment).
    """
    await paywall.require_subscription(request)
    ratelimit.check(request, "content", 120)
    if niche_category not in NICHE_CATEGORIES:
        raise HTTPException(status_code=422, detail="Niche inconnue.")
    if lang not in SUPPORTED_LANGS:
        lang = DEFAULT_LANG
    try:
        result = await _get_library(niche_category, lang)
    except Exception as exc:
        print(f"[library] erreur inattendue pour {niche_category}/{lang} : {exc!r}")
        result = None
    if not result:
        # Recherche web indisponible : contenu de départ (étiqueté « Exemple »
        # côté interface), jamais présenté comme une tendance.
        result = get_starter_library(niche_category, lang)
    return JSONResponse(content=result)


def _discover_clean(raw_ideas) -> list[dict]:
    """
    Nettoie les idées renvoyées par Claude : texte obligatoire, score borné à
    0-100, tri par score décroissant. On garde en priorité celles à bon
    potentiel (>= 60) ; s'il y en a moins de 3, on complète avec les
    meilleures restantes pour que la pile ne soit pas vide.
    """
    ideas: list[dict] = []
    seen: set[str] = set()
    for item in raw_ideas or []:
        if not isinstance(item, dict):
            continue
        idea = str(item.get("idea") or "").strip()
        if not idea or idea.lower() in seen:
            continue
        seen.add(idea.lower())
        ideas.append({
            "idea": idea[:300],
            "hook": str(item.get("hook") or "").strip()[:300] or None,
            "score": _clamp_score(item.get("score")),
            "reason": str(item.get("reason") or "").strip()[:200] or None,
        })
    ideas.sort(key=lambda i: i["score"], reverse=True)
    good = [i for i in ideas if i["score"] >= 60]
    return (good if len(good) >= 3 else ideas[:3])[:6]


async def _fetch_discover_from_web(niche_category: str, lang: str, date: str) -> dict | None:
    """
    Idées de vidéos du JOUR pour une niche, avec une estimation du potentiel
    de viralité de chacune, à partir d'une recherche web de Claude. Le score
    est une estimation de l'IA (force de l'accroche + tendance observée),
    jamais une prédiction de vues : l'interface le présente comme tel.
    """
    if not ANTHROPIC_API_KEY:
        print("[discover] ANTHROPIC_API_KEY manquant : idées de départ affichées à la place")
        return None

    lang_instruction = (
        "RÉDIGÉ EN FRANÇAIS" if lang == "fr"
        else f'rédigé dans la langue de code ISO 639-1 "{lang}"'
    )
    prompt = f"""Cherche sur le web ce qui fonctionne sur TikTok en ce moment pour la
catégorie de niche suivante : "{niche_category}" (public dont la langue a le
code ISO 639-1 "{lang}"). Date du jour : {date}.

Propose 6 idées de vidéos concrètes inspirées de ces tendances. Réponds
UNIQUEMENT avec un objet JSON (pas de markdown, pas de balises de code),
{lang_instruction}, de cette forme, classé du meilleur au moins bon score :
{{
  "ideas": [
    {{
      "idea": "idée de vidéo concrète en une phrase",
      "hook": "phrase d'ouverture concrète (une phrase) pour cette vidéo",
      "score": un entier de 0 à 100 : potentiel de viralité ESTIMÉ,
      "reason": "une courte phrase : ce qui justifie ce score (tendance observée + force de l'accroche)"
    }}
  ]
}}

RÈGLES : le score est une estimation honnête fondée sur ce que tes recherches
montrent (sujet ou format en hausse, force de l'accroche), PAS une prédiction de
vues ; varie les scores et ne dépasse pas 85 sans source claire. Si tu manques
de sources fiables, donne MOINS d'idées plutôt que d'en inventer. Aucune
statistique chiffrée dans "reason"."""

    try:
        async with httpx.AsyncClient(timeout=90) as client:
            response = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": ANTHROPIC_API_KEY,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": "claude-sonnet-5",
                    "max_tokens": 2500,
                    "output_config": {"effort": "low"},
                    "tools": [
                        {"type": "web_search_20250305", "name": "web_search", "max_uses": 3}
                    ],
                    "messages": [{"role": "user", "content": prompt}],
                },
            )
        if response.status_code != 200:
            print(f"[discover] Anthropic {response.status_code} pour {niche_category}/{lang}: {response.text[:300]}")
            return None

        cleaned = _extract_text_block(response.json()).strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.strip("`")
            if cleaned.startswith("json"):
                cleaned = cleaned[4:]
            cleaned = cleaned.strip()
        ideas = _discover_clean(json.loads(cleaned).get("ideas"))
        if not ideas:
            return None
        return {
            "date": date,
            "niche_category": niche_category,
            "lang": lang,
            "source": "web",
            "ideas": ideas,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as exc:
        print(f"[discover] échec de la recherche web pour {niche_category}/{lang}: {exc!r}")
        return None


async def _get_discover(niche_category: str, lang: str, date: str) -> dict | None:
    """Idées du jour d'une niche : cache du jour, sinon une recherche web partagée par tous."""
    cache_key = f"discover:{date}:{_niche_cache_key(niche_category, lang)}"
    cached = await asyncio.to_thread(_library_cache_get, cache_key)
    if cached:
        return cached

    lock = _library_locks.setdefault(cache_key, asyncio.Lock())
    async with lock:
        cached = await asyncio.to_thread(_library_cache_get, cache_key)
        if cached:
            return cached
        if _library_retry_after.get(cache_key, 0) > time.time():
            return None
        data = await _fetch_discover_from_web(niche_category, lang, date)
        if data:
            await asyncio.to_thread(_library_cache_set, cache_key, data)
        else:
            _library_retry_after[cache_key] = time.time() + LIBRARY_RETRY_DELAY_SECONDS
        return data


@app.get("/api/discover", response_class=JSONResponse)
async def discover(request: Request, niche_category: str, lang: str = DEFAULT_LANG):
    """
    Onglet "Découvrir" : idées de vidéos du jour pour une niche, chacune avec
    une estimation du potentiel de viralité ("source": "web"). Si la recherche
    web échoue, des idées de départ SANS score sont renvoyées ("source":
    "starter") : on n'invente jamais un score.
    """
    await paywall.require_subscription(request)
    ratelimit.check(request, "content", 120)
    if niche_category not in NICHE_CATEGORIES:
        raise HTTPException(status_code=422, detail="Niche inconnue.")
    if lang not in SUPPORTED_LANGS:
        lang = DEFAULT_LANG
    date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    result = await _get_discover(niche_category, lang, date)
    if not result:
        starter = get_starter_library(niche_category, lang)
        result = {
            "date": date,
            "niche_category": niche_category,
            "lang": lang,
            "source": "starter",
            "ideas": [
                {"idea": idea, "hook": None, "score": None, "reason": None}
                for idea in starter["video_ideas"]
            ],
        }
    return JSONResponse(content=result)


class CloseAccountRequest(BaseModel):
    session_id: str


def _delete_user_data(open_id: str) -> None:
    """Supprime côté serveur tout ce qui est rattaché à ce compte TikTok."""
    supabase = get_supabase()
    if supabase:
        supabase.table("account_snapshots").delete().eq("open_id", open_id).execute()
        supabase.table("sessions").delete().eq("open_id", open_id).execute()
    for sid in [k for k, v in _sessions.items() if v.get("open_id") == open_id]:
        _sessions.pop(sid, None)


async def _revoke_tiktok_token(access_token: str) -> None:
    """Révoque le jeton TikTok (au mieux : un échec n'empêche jamais la suite)."""
    if not (TIKTOK_CLIENT_KEY and TIKTOK_CLIENT_SECRET):
        return
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            await client.post(
                "https://open.tiktokapis.com/v2/oauth/revoke/",
                data={
                    "client_key": TIKTOK_CLIENT_KEY,
                    "client_secret": TIKTOK_CLIENT_SECRET,
                    "token": access_token,
                },
            )
    except httpx.HTTPError as exc:
        print(f"[tiktok-revoke] révocation impossible : {exc!r}")


def _delete_sessions(open_id: str) -> None:
    supabase = get_supabase()
    if supabase:
        supabase.table("sessions").delete().eq("open_id", open_id).execute()
    for sid in [k for k, v in _sessions.items() if v.get("open_id") == open_id]:
        _sessions.pop(sid, None)


@app.post("/api/disconnect-tiktok", response_class=JSONResponse)
async def disconnect_tiktok(body: CloseAccountRequest):
    """
    Paramètres > Déconnecter TikTok : révoque le jeton et supprime les
    sessions du compte, mais CONSERVE l'historique d'analyse (contrairement à
    /api/close-account). Session inconnue = déjà déconnecté = succès.
    """
    session = await asyncio.to_thread(_get_session, body.session_id)
    if not session:
        return JSONResponse(content={"ok": True, "disconnected": False})
    await _revoke_tiktok_token(session["access_token"])
    try:
        await asyncio.to_thread(_delete_sessions, session["open_id"])
    except Exception as exc:
        print(f"[disconnect-tiktok] suppression impossible : {exc!r}")
        raise HTTPException(status_code=503, detail="Déconnexion impossible pour le moment.")
    return JSONResponse(content={"ok": True, "disconnected": True})


@app.post("/api/close-account", response_class=JSONResponse)
async def close_account(body: CloseAccountRequest):
    """
    Paramètres > Fermer le compte, pour un utilisateur connecté à TikTok :
    révoque le jeton TikTok (au mieux : un échec n'empêche pas la suppression)
    puis supprime ses sessions et ses historiques d'analyse. Une session
    inconnue ou déjà supprimée est traitée comme un succès (rien à supprimer).
    Le session_id sert ici de preuve d'identité, comme pour /api/analyze-account.
    """
    session = await asyncio.to_thread(_get_session, body.session_id)
    if not session:
        return JSONResponse(content={"ok": True, "deleted": False})

    await _revoke_tiktok_token(session["access_token"])

    try:
        await asyncio.to_thread(_delete_user_data, session["open_id"])
    except Exception as exc:
        print(f"[close-account] suppression impossible : {exc!r}")
        raise HTTPException(status_code=503, detail="Suppression impossible pour le moment.")
    return JSONResponse(content={"ok": True, "deleted": True})


# --------------------------------------------------------------------------
# Rapport de COMPTE (Claude) : même richesse que le rapport vidéo (notes par catégorie avec conseil et exemple,
# plan d'action, idées de vidéos, bio). Les anciens champs (summary, strengths, improvements...) sont conservés.
ACCOUNT_CATEGORY_KEYS = ("profile", "content", "hooks", "consistency", "hashtags")


def _parse_ai_json(raw_text: str) -> dict | None:
    """JSON de la réponse de l'IA, même entouré de ```json ou de texte parasite. None si illisible."""
    cleaned = (raw_text or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()
    for candidate in (cleaned, cleaned[cleaned.find("{"):cleaned.rfind("}") + 1] if "{" in cleaned else ""):
        if not candidate:
            continue
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _text_field(value, limit: int) -> str:
    return str(value).strip()[:limit] if isinstance(value, (str, int, float)) and str(value).strip() else ""


def _string_list(value, maximum: int, limit: int = 300) -> list[str]:
    if not isinstance(value, list):
        return []
    return [t for t in (_text_field(item, limit) for item in value) if t][:maximum]


def _clean_account_report(report) -> dict | None:
    """Garde uniquement des champs bien formés (jamais de plantage de l'affichage sur une réponse imparfaite de l'IA)."""
    if not isinstance(report, dict):
        return None
    out = dict(report)
    out["strengths"] = _string_list(report.get("strengths"), 3)
    out["improvements"] = _string_list(report.get("improvements"), 3)
    out["action_plan"] = _string_list(report.get("action_plan"), 3)
    out["bio_rewrites"] = _string_list(report.get("bio_rewrites"), 2, 150)
    out["score_basis"] = _text_field(report.get("score_basis"), 300)

    categories = {}
    raw_categories = report.get("category_scores")
    if isinstance(raw_categories, dict):
        for key in ACCOUNT_CATEGORY_KEYS:
            item = raw_categories.get(key)
            if not isinstance(item, dict):
                continue
            try:
                score = max(0, min(100, int(round(float(item.get("score"))))))
            except (TypeError, ValueError):
                continue
            categories[key] = {
                "score": score,
                "comment": _text_field(item.get("comment"), 240),
                "tip": _text_field(item.get("tip"), 160),
                "example": _text_field(item.get("example"), 200),
            }
    out["category_scores"] = categories

    ideas = []
    if isinstance(report.get("content_ideas"), list):
        for item in report["content_ideas"]:
            if not isinstance(item, dict):
                continue
            title = _text_field(item.get("title"), 140)
            if not title:
                continue
            ideas.append({"title": title, "hook": _text_field(item.get("hook"), 140), "why": _text_field(item.get("why"), 220)})
    out["content_ideas"] = ideas[:3]
    return out



def _account_report_schema() -> dict:
    """
    Structure imposée à Gemini (responseSchema, comme pour l'analyse d'une vidéo) : le JSON a toujours les mêmes champs,
    les mêmes catégories de notes et une niche prise dans la liste fermée. Mêmes champs que ce que demande la consigne
    donnée à Claude (voir analyze_account).
    """
    str_list = {"type": "array", "items": {"type": "string"}}
    category = {
        "type": "object",
        "properties": {
            "score": {"type": "integer", "description": "0 à 100, honnête, appuyé sur un vrai signal de CE compte"},
            "comment": {"type": "string", "description": "UNE phrase courte qui justifie la note"},
            "tip": {"type": "string", "description": "UNE instruction à l'impératif, 10 mots maximum"},
            "example": {"type": "string", "description": "un exemple concret adapté à CE compte, 14 mots maximum"},
        },
        "required": ["score", "comment", "tip", "example"],
    }
    idea = {
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "sujet de la vidéo, 9 mots maximum"},
            "hook": {"type": "string", "description": "première phrase à dire : 4 à 9 mots, un détail PRÉCIS"},
            "why": {"type": "string", "description": "pourquoi cette idée colle à CE compte, 14 mots maximum, sans chiffre"},
        },
        "required": ["title", "hook", "why"],
    }
    properties = {
        "niche": {"type": "string", "description": "courte phrase décrivant la niche de contenu probable"},
        "niche_category": {"type": "string", "enum": list(NICHE_CATEGORIES)},
        "niches_detected": str_list,
        "niche_focus_advice": {"type": "string", "description": "1 phrase maximum, zéro chiffre, ou chaîne vide"},
        "summary": {"type": "string", "description": "1-2 phrases courtes, un seul chiffre marquant autorisé pour la preuve de réussite"},
        "strengths": str_list,
        "improvements": str_list,
        "hashtag_diagnosis": {"type": "string", "description": "1 phrase maximum, zéro chiffre"},
        "suggested_hashtags": str_list,
        "score_basis": {"type": "string", "description": "UNE phrase courte, zéro chiffre"},
        "category_scores": {
            "type": "object",
            "properties": {key: category for key in ACCOUNT_CATEGORY_KEYS},
            "required": list(ACCOUNT_CATEGORY_KEYS),
        },
        "action_plan": str_list,
        "content_ideas": {"type": "array", "items": idea},
        "bio_rewrites": str_list,
    }
    return {"type": "object", "properties": properties, "required": list(properties), "propertyOrdering": list(properties)}


# Rappels donnés à Gemini en plus de la consigne de compte : les mêmes exigences que celles de l'analyse d'une vidéo
# (honnêteté des notes, cohérence, brièveté, aucune invention), pour des rapports de compte et de vidéo de même niveau.
_GEMINI_ACCOUNT_REMINDERS = """

RAPPELS (les mêmes exigences que pour l'analyse d'une vidéo) :
- Base-toi UNIQUEMENT sur les données fournies ci-dessus, jamais sur une supposition : si un signal manque, ne l'invente pas (RÈGLE D'OR N°1 du guide de style). Aucune statistique inventée, aucun chiffre qui ne figure pas dans les données.
- Les notes de "category_scores" sont honnêtes, cohérentes entre elles et avec le score de viralité du compte : une note élevée doit s'appuyer sur un vrai point fort, une note basse sur un vrai problème visible dans les données.
- Brièveté : phrases COURTES (12 mots maximum), une idée par phrase, UNE seule phrase par élément de liste. Respecte les longueurs maximales et les nombres EXACTS demandés (3 actions, 3 idées de vidéos, 2 versions de bio).
- "improvements", "hashtag_diagnosis" et "niche_focus_advice" : AUCUN chiffre. Vouvoiement dans tous les champs ("vous", "votre", "vos"), sauf dans la bio qui ne vouvoie pas.
- Réponds dans la langue précisée au début de tes instructions, avec des mots très simples (niveau CM2)."""


async def _account_report_via_gemini(prompt: str, ui_lang: str) -> dict | None:
    """
    Rapport de compte écrit par Gemini, en SECOURS quand Claude est indisponible (crédit épuisé, panne…).
    Mêmes ingrédients que l'analyse de vidéo : le guide de style en instruction système (le même que Claude),
    température basse, JSON garanti par responseSchema. Renvoie None si la clé manque ou si l'appel échoue.
    """
    if not GEMINI_API_KEY:
        return None
    lang = ui_lang if ui_lang in _CACHED_SYSTEM_BLOCKS else DEFAULT_LANG
    body = {
        "systemInstruction": {"parts": [{"text": _CACHED_SYSTEM_BLOCKS[lang]}]},
        "contents": [{"role": "user", "parts": [{"text": prompt + _GEMINI_ACCOUNT_REMINDERS}]}],
        "generationConfig": {
            "temperature": 0.4,
            "maxOutputTokens": 8000,
            "responseMimeType": "application/json",
            "responseSchema": _account_report_schema(),
        },
    }
    try:
        async with httpx.AsyncClient(timeout=90) as client:
            for attempt in range(3):
                response = await client.post(
                    f"{GEMINI_API_BASE}/v1beta/models/{GEMINI_MODEL}:generateContent", headers=_gemini_headers(), json=body)
                if response.status_code not in (429, 500, 503, 504) or attempt == 2:
                    break
                await asyncio.sleep(3 * (attempt + 1))
        if response.status_code != 200:
            print(f"[account] Gemini {response.status_code}: {response.text[:200]}")
            return None
        data = response.json()
        if data.get("promptFeedback", {}).get("blockReason"):
            print("[account] Gemini a refusé la demande")
            return None
        candidates = data.get("candidates") or []
        parts = (candidates[0].get("content", {}).get("parts") if candidates else None) or []
        raw = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        return _clean_account_report(_parse_ai_json(raw))
    except (httpx.HTTPError, ValueError, KeyError, IndexError) as exc:
        print(f"[account] Gemini a échoué : {exc!r}")
        return None


@app.get("/api/analyze-account", response_class=JSONResponse)
async def analyze_account(
    request: Request,
    session: str = "",
    display_name: str = "",
    username: str = "",
    bio: str = "",
    main_challenge: str = "",
    ui_lang: str = DEFAULT_LANG,
):
    """
    Route UNIQUE et complète d'analyse de compte. Combine :
    1. Les stats de toutes les vidéos du compte (engagement, viralité)
    2. Une analyse IA (Claude) du profil ET de la performance globale

    Nécessite le scope "video.list" (voir TIKTOK_EXTRA_SCOPES) en plus des
    scopes de base déjà approuvés. Le paramètre "session" est l'identifiant
    reçu par l'app après la connexion (le vrai access_token reste côté
    serveur, jamais transmis au client). `main_challenge` vient du
    mini-questionnaire d'onboarding de /tools/analyze-account (même
    structure que vidéo/script) : oriente l'angle de "improvements",
    sans jamais inventer de statistique. La niche, elle, reste toujours
    détectée depuis les vraies données du compte (jamais demandée).
    """
    # La session voyage dans l'en-tête X-Session-Id (une adresse finit dans les journaux, pas un en-tête).
    # Le paramètre d'adresse ?session= reste accepté pour les anciennes versions de l'app.
    session = request.headers.get("x-session-id") or session
    session_data = (await asyncio.to_thread(_get_session, session)) if session else None
    if not session_data:
        raise HTTPException(
            status_code=401,
            detail="Session invalide ou expirée. Reconnecte-toi avec TikTok.",
        )
    entitlement = await paywall.get_entitlement(request)
    await paywall.gate_analysis(request, "account", entitlement)
    await _guard_ai(request)
    access_token = session_data["access_token"]
    open_id = session_data["open_id"]

    # 1. Récupération de toutes les vidéos + calcul des statistiques.
    # Si le scope "video.list" n'est pas encore approuvé côté TikTok
    # (review en attente), cet appel échoue — dans ce cas, on continue
    # quand même avec une analyse basée uniquement sur le profil, plutôt
    # que de faire échouer toute la route.
    stats = None
    account_stats = None
    try:
        # Timeout explicite et généreux : le défaut d'httpx (5s) est trop
        # court pour une pagination de plusieurs pages vers l'API TikTok
        # depuis Render, et un dépassement levait une httpx.ReadTimeout
        # brute non rattrapée par le except HTTPException ci-dessous,
        # provoquant un 500 au lieu du repli "analyse sans stats vidéo"
        # pourtant prévu (bug identifié le 23/09/2026 via reproduction
        # locale avec une vraie session).
        async with httpx.AsyncClient(timeout=30) as client:
            # Vidéos et stats de compte (abonnés/likes totaux) récupérées
            # en parallèle plutôt qu'en séquence, pour ne pas ajouter de
            # latence — cf. le travail de vitesse fait précédemment.
            raw_videos, account_stats = await asyncio.gather(
                _fetch_all_videos(client, access_token),
                _fetch_account_stats(client, access_token),
            )

        enriched_videos = [_compute_engagement(v) for v in raw_videos]

        # "Meilleure"/"pire" vidéo restent sélectionnées par nombre de vues
        # (portée réelle), PAS par taux d'engagement : le taux d'engagement
        # se dilue mécaniquement quand la portée augmente (une vidéo à 800
        # vues vue presque uniquement par des fans fidèles aura un ratio
        # bien plus élevé qu'une vidéo à 1M de vues touchant une audience
        # froide qui ne connaît pas le compte). Calculé indépendamment de
        # l'ordre d'affichage de la liste (voir plus bas).
        best_video = max(enriched_videos, key=lambda v: v["view_count"]) if enriched_videos else None
        worst_video = min(enriched_videos, key=lambda v: v["view_count"]) if len(enriched_videos) > 1 else None

        # La liste affichée, elle, est triée par date (plus récente
        # d'abord) — comme le grid natif de TikTok — pas par performance :
        # l'utilisateur doit reconnaître ses vidéos dans l'ordre où il les
        # a postées, pas dans un ordre qui bouge à chaque analyse.
        enriched_videos.sort(key=lambda v: v["create_time"] or 0, reverse=True)

        total = len(enriched_videos)
        viral_count = sum(1 for v in enriched_videos if v["view_count"] >= VIRAL_VIEW_THRESHOLD)
        non_viral_count = total - viral_count
        viral_percentage = round(viral_count / total * 100, 2) if total > 0 else 0
        non_viral_percentage = round(non_viral_count / total * 100, 2) if total > 0 else 0
        average_engagement_rate = (
            round(sum(v["engagement_rate"] for v in enriched_videos) / total, 2) if total > 0 else 0
        )
        average_view_count = (
            round(sum(v["view_count"] for v in enriched_videos) / total) if total > 0 else 0
        )

        # Score de viralité DU COMPTE (0-100), pas juste par vidéo : mélange
        # à parts égales la performance récente (5 dernières vidéos) et la
        # performance globale, via le même _virality_score que les vidéos
        # individuelles. Évite qu'un unique gros succès ancien masque un
        # plateau actuel (ou l'inverse, qu'un plateau récent efface un vrai
        # historique de compétence) — reflète la STRUCTURE DU RÉSUMÉ du
        # prompt (preuve de compétence + écart actuel), pas juste une moyenne
        # brute qui gommerait ce contraste.
        recency_for_score = _analyze_recency(enriched_videos)
        if recency_for_score:
            blended_views = round(
                0.5 * recency_for_score["recent_avg_views"] + 0.5 * recency_for_score["overall_avg_views"]
            )
        else:
            blended_views = average_view_count
        account_virality_score = _virality_score(blended_views)

        # Ratio likes/abonnés (likes totaux cumulés du compte / nombre
        # d'abonnés) : signal de fidélité de l'audience existante,
        # complémentaire aux vues (qui mesurent la portée, pas la loyauté).
        # None si les stats de compte n'ont pas pu être récupérées.
        follower_count = account_stats.get("follower_count") if account_stats else None
        account_likes_count = account_stats.get("likes_count") if account_stats else None
        likes_followers_ratio = (
            round(account_likes_count / follower_count, 2)
            if follower_count else None
        )

        stats = {
            "total_videos_analyzed": total,
            "average_engagement_rate": average_engagement_rate,
            "average_view_count": average_view_count,
            "account_virality_score": account_virality_score,
            "follower_count": follower_count,
            "account_likes_count": account_likes_count,
            "likes_followers_ratio": likes_followers_ratio,
            "viral_threshold_views": VIRAL_VIEW_THRESHOLD,
            "viral_count": viral_count,
            "non_viral_count": non_viral_count,
            "viral_percentage": viral_percentage,
            "non_viral_percentage": non_viral_percentage,
            "best_video": best_video,
            "worst_video": worst_video,
            "videos": enriched_videos,
        }
    except (HTTPException, httpx.HTTPError):
        # video.list indisponible (scope pas encore approuvé, compte sans
        # vidéo, OU erreur réseau/timeout vers l'API TikTok) : on continue
        # sans les stats vidéo, pas bloquant. httpx.HTTPError est la
        # classe de base de TOUTES les erreurs de transport httpx (timeout,
        # connexion refusée...) — sans ça, ces erreurs réseau remontaient
        # non gérées et faisaient planter toute la route en 500 au lieu du
        # repli "analyse sans stats vidéo" pourtant prévu.
        stats = None

    # 2. Analyse IA (profil + performance si disponible), si Anthropic
    # est configuré. Fonctionne même sans les stats vidéo (stats=None).
    ai_report = None
    if ANTHROPIC_API_KEY or GEMINI_API_KEY:
        if stats and stats["videos"]:
            videos = stats["videos"]

            # Calcul de la fréquence de publication à partir des horodatages
            # (create_time est en secondes Unix, fourni par TikTok).
            timestamps = sorted(
                [v["create_time"] for v in videos if v.get("create_time")], reverse=True
            )
            if len(timestamps) >= 2:
                span_days = (timestamps[0] - timestamps[-1]) / 86400
                freq_text = (
                    f"{len(timestamps)} vidéos sur {span_days:.0f} jours "
                    f"(environ {len(timestamps) / span_days * 7:.1f} vidéos/semaine)"
                    if span_days > 0 else "toutes publiées le même jour"
                )
            else:
                freq_text = "pas assez de données pour calculer une fréquence"

            # Titres des vidéos les plus récentes (donne le vrai style/sujets)
            recent_titles = "\n".join(
                f'  - "{v["title"] or "(sans titre)"}" — {v["view_count"]} vues, {v["engagement_rate"]}% engagement'
                for v in videos[:8]
            )

            best = stats["best_video"]
            worst = stats["worst_video"]
            best_worst_text = ""
            if best:
                best_worst_text += (
                    f'\nVidéo la plus vue (portée) : "{best["title"] or "(sans titre)"}" '
                    f'— {best["view_count"]} vues, {best["like_count"]} likes, '
                    f'{best["engagement_rate"]}% engagement'
                )
            if worst:
                best_worst_text += (
                    f'\nVidéo la moins vue (portée) : "{worst["title"] or "(sans titre)"}" '
                    f'— {worst["view_count"]} vues, {worst["like_count"]} likes, '
                    f'{worst["engagement_rate"]}% engagement'
                )
            best_worst_text += (
                "\nATTENTION : le taux d'engagement (%) baisse mécaniquement "
                "quand la portée augmente (une vidéo à faible audience "
                "touche surtout des fans fidèles, ratio gonflé ; une vidéo "
                "qui perce touche une audience froide qui interagit moins). "
                "Ne jamais présenter une vidéo à faible nombre de vues comme "
                "'meilleure' juste parce que son % d'engagement est plus "
                "élevé — la vraie réussite ici, c'est le nombre de vues."
            )

            # Signal de plateau récent : compare les vidéos les plus
            # récentes à la meilleure vidéo et à la moyenne du compte —
            # permet de détecter et nommer un plateau dès cette analyse,
            # sans attendre l'historique long terme.
            recency = _analyze_recency(videos)
            if recency:
                best_worst_text += (
                    f"\n\nSignal de récence : les {recency['recent_count']} vidéos "
                    f"les plus récentes font {recency['recent_avg_views']} vues en "
                    f"moyenne, contre {recency['overall_avg_views']} sur l'ensemble "
                    f"du compte et {recency['best_views']} pour la meilleure vidéo "
                    f"jamais postée."
                    + (
                        " C'est un vrai plateau (nettement en dessous de la "
                        "moyenne du compte) — nomme-le explicitement si tu "
                        "l'utilises dans le résumé ou les améliorations."
                        if recency["is_plateau"] else
                        " Pas d'écart flagrant, ne pas parler de 'plateau' ici."
                    )
                )

            # Analyse des hashtags : répétition, sur-utilisation, hashtags
            # qui sous-performent par rapport à la moyenne du compte.
            hashtag_stats = _analyze_hashtags(videos)
            top_tags_text = ", ".join(
                f"#{t['tag']} ({t['count']} vidéos)" for t in hashtag_stats["most_used_hashtags"]
            ) or "aucun hashtag détecté sur ces vidéos"
            overused_text = (
                ", ".join(f"#{t}" for t in hashtag_stats["overused_hashtags"])
                or "aucun"
            )
            underperforming_text = (
                ", ".join(f"#{t}" for t in hashtag_stats["underperforming_hashtags"])
                or "aucun détecté"
            )

            hashtag_block = f"""
Analyse des hashtags utilisés :
- Vidéos sans aucun hashtag : {hashtag_stats['videos_without_hashtags']}/{len(videos)} ({hashtag_stats['videos_without_hashtags_pct']}%)
- Nombre de hashtags différents utilisés au total : {hashtag_stats['unique_hashtags_count']}
- Hashtags les plus utilisés : {top_tags_text}
- Hashtags SUR-UTILISÉS (présents sur ≥70% des vidéos, signe de copié-collé sans réflexion) : {overused_text}
- Hashtags SOUS-PERFORMANTS (vues moyennes ≤50% de la moyenne du compte quand ils sont utilisés) : {underperforming_text}"""

            # Corrélations précises titre/format/horaire ↔ PORTÉE (vues),
            # calculées en Python (pas laissées à l'appréciation du modèle)
            # pour forcer des affirmations vérifiables plutôt que du ressenti.
            # Comparaison sur les vues, pas le taux d'engagement : voir la
            # note dans _analyze_content_patterns pour la raison (le %
            # d'engagement se dilue mécaniquement avec la portée).
            content_patterns = _analyze_content_patterns(videos)

            # Exposés dans `stats` (pas juste utilisés pour le prompt) pour
            # que le client puisse les repasser à /api/analyze-video lors
            # d'un diagnostic approfondi d'UNE vidéo précise (comparer ses
            # hashtags/son créneau à ce qui marche le mieux sur CE compte).
            stats["overused_hashtags"] = hashtag_stats["overused_hashtags"]
            stats["underperforming_hashtags"] = hashtag_stats["underperforming_hashtags"]
            stats["best_posting_bucket"] = _best_posting_bucket(content_patterns)

            pattern_lines = []
            if "question_in_title" in content_patterns:
                p = content_patterns["question_in_title"]
                pattern_lines.append(
                    f"- Titres avec un '?' : {p['avg_views_with']:.0f} vues en moyenne "
                    f"({p['count_with']} vidéos) vs {p['avg_views_without']:.0f} vues sans '?' "
                    f"({p['count_without']} vidéos)"
                )
            if "digit_in_title" in content_patterns:
                p = content_patterns["digit_in_title"]
                pattern_lines.append(
                    f"- Titres avec un chiffre : {p['avg_views_with']:.0f} vues en moyenne "
                    f"({p['count_with']} vidéos) vs {p['avg_views_without']:.0f} vues sans chiffre "
                    f"({p['count_without']} vidéos)"
                )
            if "video_duration" in content_patterns:
                p = content_patterns["video_duration"]
                pattern_lines.append(
                    f"- Vidéos courtes (≤{p['median_duration_seconds']}s) : {p['avg_views_short']:.0f} "
                    f"vues en moyenne ({p['count_short']} vidéos) vs vidéos longues : "
                    f"{p['avg_views_long']:.0f} vues ({p['count_long']} vidéos)"
                )
            if "posting_time" in content_patterns:
                for label, p in content_patterns["posting_time"].items():
                    pattern_lines.append(
                        f"- Publié le {label} : {p['avg_views']:.0f} vues en moyenne ({p['count']} vidéos)"
                    )
            content_pattern_block = (
                "\nCorrélations calculées entre format/titre/horaire et PORTÉE "
                "(nombre de vues, chiffres réels, pas une estimation) — "
                "volontairement PAS le taux d'engagement, qui se dilue "
                "mécaniquement avec la portée et donnerait un signal trompeur :\n"
                + "\n".join(pattern_lines)
                if pattern_lines else
                "\nPas assez de vidéos pour calculer des corrélations fiables "
                "titre/format/horaire ↔ vues — ne pas en inventer."
            )

            # Alignement avec le créneau le plus performant (distinct du
            # détail par créneau donné dans "Corrélations calculées..."
            # ci-dessous) — sert à savoir si le compte poste déjà de
            # préférence au moment où ses vidéos marchent le mieux, ou
            # s'il disperse ses publications ailleurs.
            posting_alignment = _posting_time_alignment(content_patterns)
            if posting_alignment:
                consistency_block = (
                    f"\nAlignement avec le meilleur créneau : sur "
                    f"{posting_alignment['total_with_bucket']} vidéos réparties par "
                    f"créneau, {posting_alignment['best_bucket_count']} sont publiées "
                    f"{posting_alignment['best_bucket']} (le créneau le plus "
                    f"performant), soit {round(posting_alignment['aligned_ratio'] * 100)}% "
                    f"du total."
                    + (
                        " C'est en dessous de 50% : la majorité des vidéos sortent "
                        "EN DEHORS de ce créneau — vraie marge de progrès à "
                        "recommander de poster de préférence à ce moment-là."
                        if posting_alignment["is_misaligned"] else
                        " C'est au-dessus de 50% : le compte poste déjà "
                        "majoritairement au bon moment, ne pas en faire un point "
                        "d'amélioration."
                    )
                )
            else:
                consistency_block = (
                    "\nAlignement avec le meilleur créneau : pas assez de données "
                    "pour juger — ne pas en inventer."
                )

            ratio_line = (
                f"\n- Ratio likes/abonnés (likes TOTAUX du compte / abonnés) : "
                f"{stats['likes_followers_ratio']} — signal de fidélité de "
                f"l'audience existante, distinct des vues (qui mesurent la "
                f"portée, pas la loyauté). Citable comme point fort UNIQUEMENT "
                f"s'il est notablement élevé (>1) ou comme point faible s'il "
                f"est très bas (<0.2) ; sinon ne pas le mentionner pour rien."
                if stats.get("likes_followers_ratio") is not None else ""
            )

            performance_block = f"""
Données de performance (chiffres réels de son compte) :
- Nombre total de vidéos analysées : {stats['total_videos_analyzed']}
- Fréquence de publication : {freq_text}
- Taux d'engagement moyen : {stats['average_engagement_rate']}%
- Vidéos ayant dépassé 10 000 vues ("virales") : {stats['viral_count']} ({stats['viral_percentage']}%)
- Vidéos en dessous de 10 000 vues : {stats['non_viral_count']} ({stats['non_viral_percentage']}%)
- Score de viralité du compte (0-100, mélange récent/global) : {stats['account_virality_score']}/100{ratio_line}
{best_worst_text}
{hashtag_block}
{content_pattern_block}
{consistency_block}

Titres des vidéos récentes, avec leurs stats individuelles (utilise-les
pour repérer de VRAIS patterns concrets — sujets récurrents, mots dans
les titres qui reviennent sur les vidéos qui marchent bien, etc.) :
{recent_titles}"""
        else:
            performance_block = """
Données de performance : non disponibles pour cette analyse (base-toi
uniquement sur le profil ci-dessus, ne mentionne pas l'absence de ces
données comme un problème)."""

        challenge_text = {
            "followers": "L'utilisateur dit que son plus gros défi est de gagner des ABONNÉS : oriente \"improvements\" vers ce qui donne envie de suivre le compte (personnalité, régularité, promesse de contenu à venir).",
            "engagement": "L'utilisateur dit que son plus gros défi est l'ENGAGEMENT (likes/commentaires) : oriente \"improvements\" vers ce qui pousse à réagir ou commenter (question ouverte, avis tranché, appel à réagir).",
            "reach": "L'utilisateur dit que son plus gros défi est la PORTÉE/les VUES : oriente \"improvements\" vers ce qui retient dès la première seconde et jusqu'au bout (accroche, rythme).",
        }.get(main_challenge, "Défi principal non précisé — reste équilibré entre accroche, rétention et appel à l'action.")

        has_performance_data = bool(stats and stats.get("videos"))
        categories_rule = (
            'note les 5 catégories "profile", "content", "hooks", "consistency" et "hashtags".'
            if has_performance_data
            else 'aucune donnée de performance n\'est disponible : ne note QUE "profile" (laisse les 4 autres catégories de côté).'
        )

        prompt = f"""Profil :
- Nom affiché : {display_name}
- Nom d'utilisateur : @{username}
- Bio : "{bio or 'Aucune bio renseignée'}"
{challenge_text}
{performance_block}

MÉTHODE DE TRAVAIL (fais ça avant de répondre, mentalement) :
1. PRIORITÉ ABSOLUE : utilise les corrélations déjà calculées ci-dessus
   (section "Corrélations calculées...") — ce sont de vrais signaux, pas
   une estimation. Si un signal montre un écart net (ex: beaucoup plus de
   vues avec un point d'interrogation dans le titre), utilise-le pour
   choisir quoi dire. Pour "summary"/"strengths" : tu PEUX citer le
   chiffre le plus marquant tel quel (ex: "955K vues, 52K likes") s'il
   prouve une vraie réussite — règle d'or n°2 (hybride) du guide de
   style. Pour "improvements"/"hashtag_diagnosis" : traduis TOUJOURS en
   mot simple de comparaison ("beaucoup plus", "très peu"), JAMAIS de
   chiffre exact. N'ignore jamais un signal disponible pour dire quelque
   chose de plus vague à la place. Ne parle JAMAIS du taux d'engagement
   (%) comme mesure de succès d'une vidéo — les vues sont la vraie
   mesure (voir la note dans le bloc de corrélations).
2. Si un "Signal de récence" est marqué comme un vrai plateau, dis-le
   simplement (ex: "vos dernières vidéos ont beaucoup moins de succès que
   votre meilleure vidéo") — c'est souvent LE constat le plus utile pour un
   créateur, ne le noie pas dans le reste. Aucun chiffre.
3. Complète avec au moins 1 pattern supplémentaire trouvé toi-même en
   comparant les titres/stats des vidéos entre elles (pas des généralités
   sur TikTok en général) — toujours traduit en mots simples.
4. NOMME UNE TECHNIQUE PRÉCISE, pas juste un défaut, ET formule-la comme
   une INSTRUCTION à l'impératif (RÈGLE D'OR N°3 du guide de style) : soit
   ce qu'il FAUT faire ("Commencez par..."), soit ce qu'il NE FAUT PAS
   faire ("Arrêtez de..."). Utilise le vocabulaire du guide de style
   (accroche, angle, déclencheur, comment la vidéo est construite, donner
   envie de rester) pour dire CE QUI manque concrètement — "Arrêtez
   d'annoncer juste le sujet dans votre accroche, commencez plutôt par une
   question" plutôt que "soyez plus créatif" ou "votre accroche pourrait
   être améliorée".
5. INTERDIT : ne JAMAIS comparer ce compte à "d'autres comptes qui
   percent" ou "les pros" sans donnée réelle pour l'étayer — on n'a pas
   de base de comparaison entre comptes aujourd'hui. Reste sur les
   propres résultats de CE compte (sa meilleure vidéo vs ses vidéos
   récentes, avec/sans tel pattern, etc.). Nommer une technique manquante
   (règle 4) ne veut pas dire inventer une comparaison à des tiers.
6. Chaque point fort et chaque amélioration doit s'appuyer sur un élément
   réel de CE compte (un titre, un vrai signal) — jamais un conseil qui
   pourrait s'appliquer à n'importe quel compte. Un point fort peut citer
   UN chiffre marquant (règle d'or n°2) ; une amélioration n'en cite
   JAMAIS.
7. Pour le diagnostic hashtags : utilise en priorité les hashtags
   SUR-UTILISÉS et SOUS-PERFORMANTS déjà identifiés ci-dessus plutôt que de
   re-analyser toi-même — base-toi UNIQUEMENT sur les signaux fournis, ne
   suppose rien d'autre, et traduis en mots simples sans chiffre. Si des
   hashtags SUR-UTILISÉS sont listés (présents sur la plupart des
   vidéos), c'est TOUJOURS un problème à nommer clairement dans
   "hashtag_diagnosis" : dis explicitement qu'il met (presque) toujours
   les mêmes hashtags et qu'il doit les varier d'une vidéo à l'autre —
   ne laisse jamais ce signal de côté s'il est présent.
8. Si aucun signal ni pattern clair n'est disponible par manque de données,
   dis-le honnêtement plutôt que d'inventer un conseil générique.
9. DIVERSITÉ DE NICHE : regarde les titres des vidéos récentes listés
   ci-dessus — est-ce que TOUTES parlent globalement du même sujet, ou
   est-ce que le compte mélange plusieurs sujets clairement différents
   (ex : parfois cuisine, parfois sport, parfois mode) ? Si tu détectes
   AU MOINS 2 sujets vraiment différents (pas juste des variations d'un
   même thème) :
   - liste-les dans "niches_detected" (2-3 maximum, noms courts)
   - repère lequel de ces sujets revient sur les vidéos qui ont le plus
     de vues parmi les titres fournis
   - dans "niche_focus_advice", explique EN MOTS SIMPLES pourquoi
     changer de sujet à chaque vidéo freine la viralité (TikTok a du mal
     à recommander un compte à une audience stable s'il ne sait jamais
     de quoi parlera la prochaine vidéo), et donne une instruction claire
     à l'impératif pour se concentrer sur le sujet qui marche le mieux
     (nomme-le), en mentionnant que l'autre sujet est celui à mettre de
     côté ou à retravailler.
   Si le compte parle déjà d'un seul sujet cohérent, mets une seule
   entrée dans "niches_detected" et laisse "niche_focus_advice" vide
   ("").
10. QUAND PUBLIER : regarde le signal "Alignement avec le meilleur
    créneau" ci-dessus. S'il dit que la majorité des vidéos sortent EN
    DEHORS du créneau le plus performant : AJOUTE TOUJOURS une
    instruction dans "improvements" qui dit clairement de publier de
    préférence le matin, l'après-midi ou le soir (utilise le mot du
    créneau gagnant donné dans le signal, jamais une heure UTC exacte).
    C'est une recommandation à donner CHAQUE FOIS que ce déséquilibre
    est présent, pas seulement si les horaires semblent par ailleurs
    "désordonnés" — même un compte qui poste toujours au même mauvais
    moment doit être corrigé. La RAISON à donner doit être que c'est
    probablement le moment où ses abonnés sont le plus connectés — c'est
    CETTE explication qu'il faut écrire, pas "c'est le moment où vos
    vidéos ont fait le plus de vues" (trop technique) ; le nombre de vues
    plus élevé sur ce créneau est la preuve interne qui te permet de le
    dire, mais ne l'écris pas dans le texte final (règle d'or n°2).
    Mentionne aussi de garder ce même moment de la journée à chaque
    publication plutôt que de changer à chaque fois. Si le signal dit au
    contraire que le compte poste déjà majoritairement au bon moment, ne
    mentionne rien là-dessus (pas la peine de pointer un non-problème).
    Si aucun créneau ne se détache clairement, ne l'invente pas (règle
    d'or n°1).

RAPPEL LE PLUS IMPORTANT (règle hybride, RÈGLE D'OR N°2) : "summary" et
"strengths" PEUVENT citer LE chiffre le plus marquant s'il prouve une
vraie réussite (ex: "955K vues, 52K likes") — jamais une liste de
chiffres, un seul, le plus parlant. "improvements", "hashtag_diagnosis"
et "niche_focus_advice" restent SANS AUCUN CHIFFRE : uniquement des mots
de comparaison simples. VOUVOIEMENT OBLIGATOIRE dans tous les champs
(voir TON À ADOPTER du guide de style) : "vous", "votre", "vos" —
jamais "tu", "ton", "tes". Et écris avec des mots simples, niveau CM2 :
phrases courtes, une idée par phrase.

STRUCTURE DU RÉSUMÉ (important) : en 1-2 phrases courtes, suis cet arc —
(a) une preuve que ce créateur sait déjà créer du bon contenu (une vidéo
qui a bien marché — cite le chiffre le plus marquant s'il y en a un,
sinon décris-la en mots simples), (b) l'écart avec sa situation
actuelle, expliqué avec une technique nommée (règle 4) et SANS chiffre
— pas juste "il vous manque de la régularité". Termine sur un ton qui
donne envie d'agir, pas alarmiste.

NOTES PAR CATÉGORIE ("category_scores") : {categories_rule}
Pour chaque catégorie : "score" (0 à 100, honnête, appuyé sur un vrai signal de CE compte),
"comment" (UNE phrase courte qui justifie la note), "tip" (UNE instruction à
l'impératif, 10 mots maximum) et "example" (un exemple concret adapté à CE compte,
14 mots maximum : un titre de vidéo, une phrase à dire, un sujet à filmer).
- "profile" : nom, bio et promesse du compte — comprend-on en 3 secondes de quoi parle le compte et pourquoi le suivre ?
- "content" : cohérence de la niche et des sujets, et sujets qui marchent le mieux sur CE compte.
- "hooks" : la façon dont les titres et accroches des vidéos donnent envie de regarder (compare les vidéos qui marchent à celles qui marchent moins).
- "consistency" : régularité de publication, moment de la journée, plateau récent.
- "hashtags" : pertinence et variété des hashtags.
Les notes doivent être COHÉRENTES entre elles et avec le « Score de viralité du compte »
donné plus haut (jamais une note qui le contredit nettement). N'invente aucune note pour
une catégorie sans donnée réelle.

"score_basis" : UNE phrase courte, ZÉRO chiffre, qui explique ce qui tire le score de
viralité du compte vers le haut ou vers le bas (le plus parlant, pas une liste).

PLAN D'ACTION ("action_plan") : EXACTEMENT 3 instructions pour les 7 prochains jours,
dans l'ordre d'importance, chacune à l'impératif, 14 mots maximum, concrète et propre à
CE compte (jamais un conseil valable pour tous). Ne recopie pas "improvements" : le plan
dit QUOI FAIRE CETTE SEMAINE. Aucune statistique du compte ; une quantité d'actions est
permise, écrite en toutes lettres (« trois vidéos »).

IDÉES DE VIDÉOS ("content_ideas") : EXACTEMENT 3 idées de vidéos à tourner, inspirées
des sujets et formats qui marchent le mieux sur CE compte (titres les plus vus ci-dessus ;
sans titres, base-toi sur la bio et la niche). Pour chacune : "title" (le sujet de la
vidéo, 9 mots maximum), "hook" (la première phrase à dire : 4 à 9 mots, elle nomme un
détail PRÉCIS), "why" (pourquoi cette idée colle à CE compte, 14 mots maximum, sans
chiffre). Aucune idée générique.

BIO ("bio_rewrites") : EXACTEMENT 2 versions de la bio, 80 caractères maximum chacune :
une promesse claire (qui est le créateur + ce qu'on gagne à le suivre), écrite à la
première personne ou sans pronom (une bio ne vouvoie pas). N'invente aucun fait ni chiffre
sur le créateur.

BRIÈVETÉ (important) : chaque élément doit se lire en quelques secondes — phrases
COURTES (12 mots maximum), une idée par phrase, pas d'intro ni de conclusion inutile,
pas de reformulation. Précis > exhaustif.

Réponds avec un objet JSON (pas de markdown, pas de balises de code, juste
du JSON brut) contenant exactement ces champs, avec un texte très simple
(niveau CM2), dans la langue précisée au tout début de tes instructions :
{{
  "niche": "une courte phrase décrivant la niche de contenu probable",
  "niche_category": "choisis EXACTEMENT une valeur parmi cette liste fermée, recopiée telle quelle (aucune autre valeur autorisée) : {json.dumps(NICHE_CATEGORIES, ensure_ascii=False)}",
  "niches_detected": ["1 à 3 sujets courts trouvés sur ce compte (règle 9) — une seule entrée si le compte est déjà cohérent sur un seul sujet"],
  "niche_focus_advice": "1 phrase MAXIMUM, CM2, ZÉRO chiffre, instruction à l'impératif pour se concentrer sur le sujet qui marche le mieux (règle 9) — chaîne vide si 'niches_detected' n'a qu'une seule entrée",
  "summary": "1-2 phrases MAXIMUM, niveau CM2, suivant la STRUCTURE DU RÉSUMÉ ci-dessus — UN chiffre marquant autorisé pour la preuve de réussite, ZÉRO chiffre pour l'écart/reproche",
  "strengths": ["2-3 points forts MAXIMUM, chacun en 1 phrase simple, appuyé sur un vrai signal de ce compte — ce que le créateur fait déjà bien et doit continuer ; UN chiffre marquant autorisé s'il prouve la réussite (règle d'or n°2)"],
  "improvements": ["2-3 instructions MAXIMUM à l'impératif (RÈGLE D'OR N°3), chacune en 1 phrase simple, ZÉRO chiffre : soit ce qu'il FAUT faire ('Commencez à...'), soit ce qu'il NE FAUT PAS faire ('Arrêtez de...') — jamais une simple observation"],
  "hashtag_diagnosis": "1 phrase MAXIMUM, ZÉRO chiffre, expliquant si les hashtags actuels aident ou nuisent — nomme explicitement le problème de répétition si des hashtags sur-utilisés sont listés ci-dessus (règle 7)",
  "suggested_hashtags": ["5 hashtags pertinents pour la niche à privilégier (celle nommée dans niche_focus_advice si plusieurs niches détectées, sinon la niche unique du compte), sans le symbole #"],
  "score_basis": "UNE phrase courte, ZÉRO chiffre : ce qui tire le score de viralité du compte vers le haut ou vers le bas",
  "category_scores": {{
    "profile": {{"score": 0, "comment": "...", "tip": "...", "example": "..."}},
    "content": {{"score": 0, "comment": "...", "tip": "...", "example": "..."}},
    "hooks": {{"score": 0, "comment": "...", "tip": "...", "example": "..."}},
    "consistency": {{"score": 0, "comment": "...", "tip": "...", "example": "..."}},
    "hashtags": {{"score": 0, "comment": "...", "tip": "...", "example": "..."}}
  }},
  "action_plan": ["EXACTEMENT 3 instructions pour les 7 prochains jours (voir PLAN D'ACTION)"],
  "content_ideas": [{{"title": "...", "hook": "...", "why": "..."}}, {{"title": "...", "hook": "...", "why": "..."}}, {{"title": "...", "hook": "...", "why": "..."}}],
  "bio_rewrites": ["version 1 de la bio (80 caractères max)", "version 2 de la bio (80 caractères max)"]
}}

Le contenu de chaque champ est rédigé dans la langue précisée au tout début de tes
instructions, avec des mots très simples. Aucune statistique chiffrée du compte dans
les conseils (sauf l'unique chiffre marquant autorisé dans "summary"/"strengths")."""

        # Note : la recherche web en direct (pour des hashtags vraiment
        # "tendance maintenant") a été désactivée pour l'instant, car plus
        # coûteuse et plus lente. Les hashtags suggérés se basent donc sur
        # les connaissances générales de Claude, pas sur une recherche en
        # temps réel. À réactiver plus tard si besoin (voir version
        # précédente avec le paramètre "tools": [{"type": "web_search_..."}]).
        # Appel enveloppé dans un try/except : sans ça, une erreur réseau/
        # timeout vers l'API Anthropic (httpx.HTTPError, PAS une
        # HTTPException) remonte non gérée et fait planter toute la route
        # en 500 — même bug que celui déjà corrigé pour l'appel TikTok.
        # response reste None si l'appel échoue, et le bloc suivant
        # retombe alors proprement sur ai_report=None au lieu de planter.
        response = None
        if ANTHROPIC_API_KEY:
            try:
                async with httpx.AsyncClient(timeout=90) as client:
                    response = await client.post(
                        "https://api.anthropic.com/v1/messages",
                        headers={
                            "x-api-key": ANTHROPIC_API_KEY,
                            "anthropic-version": "2023-06-01",
                            "content-type": "application/json",
                        },
                        json={
                            "model": "claude-sonnet-5",
                            # Rapport plus riche (notes, plan, idées, bio) : plus de place pour répondre.
                            "max_tokens": 6000,
                            "output_config": {"effort": os.getenv("ACCOUNT_AI_EFFORT", "medium")},
                            "messages": _cached_messages(prompt, ui_lang),
                        },
                    )
            except httpx.HTTPError:
                response = None

        if response and response.status_code == 200:
            ai_report = _clean_account_report(_parse_ai_json(_extract_text_block(response.json())))
        elif response is not None:
            print(f"[account] Anthropic {response.status_code} : {response.text[:200]}")

        # Secours : Claude indisponible (crédit épuisé, panne, réponse illisible) -> Gemini, avec la même consigne.
        if ai_report is None:
            ai_report = await _account_report_via_gemini(prompt, ui_lang)

        # L'IA doit choisir dans la liste fermée NICHE_CATEGORIES, mais on ne lui fait pas confiance aveuglément
        # (variation de formulation, accents, etc.) : toute valeur hors liste retombe sur "Autre" pour que la clé de
        # cache des tendances reste stable.
        if ai_report and ai_report.get("niche_category") not in NICHE_CATEGORIES:
            ai_report["niche_category"] = "Autre"

    # Langue du compte, détectée depuis la bio + les titres de vidéos
    # récentes (fallback "fr" si texte trop court). Sert à affiner la clé
    # de cache des tendances (une même catégorie de niche a des tendances
    # différentes selon la langue) et à répondre dans la bonne langue.
    video_titles = [v["title"] for v in stats["videos"]] if stats and stats.get("videos") else []
    lang = _detect_language(bio, video_titles)

    # 3. Remplace les hashtags génériques par de vrais hashtags tendance,
    # UNIQUEMENT si déjà en cache (lecture instantanée, catégorie de niche
    # + langue, cf. _get_trending_hashtags). Si le cache est froid, on ne
    # bloque JAMAIS la réponse sur une recherche web en direct (c'était la
    # plus grosse source de lenteur de l'analyse) : on garde les
    # suggestions déjà produites par l'étape précédente, et on lance le
    # remplissage du cache en tâche de fond pour que la PROCHAINE analyse
    # sur cette catégorie+langue soit rapide.
    if ai_report and ai_report.get("niche_category"):
        cache_key = _niche_cache_key(ai_report["niche_category"], lang)
        trending = await asyncio.to_thread(_cache_get, "hashtags", cache_key)
        if trending:
            ai_report["suggested_hashtags"] = trending
        else:
            asyncio.create_task(_get_trending_hashtags(ai_report["niche_category"], lang))

    # 4. Snapshot pour l'historique (diagnostic de plateau, rapport mensuel).
    # Uniquement si on a de vraies stats vidéo — un snapshot sans métriques
    # n'a pas de valeur pour un suivi dans le temps.
    if stats:
        niche_category = ai_report.get("niche_category") if ai_report else None
        await asyncio.to_thread(_save_account_snapshot, open_id, username, niche_category, lang, stats)

    result = {"stats": stats, "ai_report": ai_report, "lang": lang}
    unlock_id = await asyncio.to_thread(paywall.store_analysis, "account", result)
    if entitlement["subscribed"]:
        await paywall.charge_credits(request, entitlement, "account")
        return JSONResponse(content={**result, "report_id": unlock_id})
    if paywall.free_report_granted(request, "account", unlock_id):
        # L'analyse gratuite du visiteur : rapport COMPLET (tout le reste, ensuite, est payant).
        response = JSONResponse(content={**result, "report_id": unlock_id})
        paywall.mark_free_used(response, request, "account", unlock_id)
        return response
    return JSONResponse(content=paywall.build_teaser("account", result, unlock_id))


def _build_underperformance_diagnosis(
    title: str,
    create_time: int,
    best_posting_bucket: str,
    overused_hashtags: str,
    underperforming_hashtags: str,
) -> str:
    """
    Construit le bloc "4 CAUSES POSSIBLES" pour une vidéo sous le seuil de
    viralité : accroche, reste du texte, hashtags, heure de publication.
    Chaque ligne s'appuie sur une vraie preuve disponible plutôt que de
    présumer que l'accroche est LE problème par défaut — répond
    directement à "comment savoir que le hook n'est pas le problème".
    Les paramètres best_posting_bucket/overused_hashtags/
    underperforming_hashtags sont ceux renvoyés dans `stats` par
    /api/analyze-account ; vides si non fournis par le client.
    """
    video_hashtags = re.findall(r"#(\w+)", title)
    text_without_hashtags = re.sub(r"#\w+", "", title).strip() or "(aucun texte, que des hashtags ou rien)"
    hook_excerpt = title[:60] + ("..." if len(title) > 60 else "") if title else "(pas de titre du tout)"

    overused_set = {t.strip().lower() for t in overused_hashtags.split(",") if t.strip()}
    underperf_set = {t.strip().lower() for t in underperforming_hashtags.split(",") if t.strip()}
    flagged_overused = [h for h in video_hashtags if h.lower() in overused_set]
    flagged_underperforming = [h for h in video_hashtags if h.lower() in underperf_set and h.lower() not in overused_set]

    if flagged_overused:
        hashtag_line = (
            f"3. HASHTAGS (suspect — répétition) : cette vidéo utilise "
            f"{', '.join('#' + h for h in flagged_overused)}, que ce compte met sur "
            f"presque toutes ses vidéos. Toujours les mêmes hashtags = TikTok a du mal "
            f"à savoir à qui montrer les vidéos, il faut les varier d'une vidéo à l'autre."
        )
    elif flagged_underperforming:
        hashtag_line = (
            f"3. HASHTAGS (suspect — portée) : cette vidéo utilise "
            f"{', '.join('#' + h for h in flagged_underperforming)}, associé(s) sur ce "
            f"compte à une portée plus faible que les autres hashtags utilisés."
        )
    elif video_hashtags:
        hashtag_line = (
            "3. HASHTAGS (probablement pas la cause) : aucun des hashtags de "
            "cette vidéo ne fait partie des hashtags à problème connus sur ce compte."
        )
    else:
        hashtag_line = "3. HASHTAGS : cette vidéo n'a aucun hashtag — à mentionner si pertinent, sans en faire une cause certaine."

    video_bucket = _posting_time_bucket(create_time)
    if video_bucket and best_posting_bucket:
        if video_bucket == best_posting_bucket:
            posting_line = (
                f"4. HEURE DE PUBLICATION (probablement pas la cause) : publiée "
                f"en {video_bucket}, qui est justement le créneau le plus fort de ce compte."
            )
        else:
            posting_line = (
                f"4. HEURE DE PUBLICATION (suspect) : publiée en {video_bucket}, "
                f"alors que {best_posting_bucket} obtient plus de vues en moyenne sur ce compte."
            )
    else:
        posting_line = "4. HEURE DE PUBLICATION : pas assez de données pour comparer cette vidéo au reste du compte."

    return f"""
4 CAUSES POSSIBLES À VÉRIFIER (cette vidéo est sous le seuil de viralité
— ne présume PAS que c'est forcément l'accroche, vérifie les 4) :
1. ACCROCHE (les tout premiers mots) : "{hook_excerpt}" — pose-t-elle une
   question, une tension, un truc surprenant dans les premiers mots ? Ou
   part-elle directement dans le sujet sans rien pour donner envie de rester ?
2. RESTE DU TEXTE (hors hashtags) : "{text_without_hashtags}" — est-ce une
   vraie phrase qui donne une raison de regarder, ou vide/générique ?
{hashtag_line}
{posting_line}"""


@app.get("/api/analyze-video", response_class=JSONResponse)
async def analyze_video(
    request: Request,
    title: str = "",
    view_count: int = 0,
    like_count: int = 0,
    comment_count: int = 0,
    share_count: int = 0,
    duration: int = 0,
    virality_score: int = 0,
    account_avg_views: int = 0,
    niche_category: str = "",
    create_time: int = 0,
    best_posting_bucket: str = "",
    overused_hashtags: str = "",
    underperforming_hashtags: str = "",
    ui_lang: str = DEFAULT_LANG,
):
    """
    Analyse IA d'UNE vidéo précise : pourquoi elle a (ou n'a pas) percé,
    ses points forts, ses points faibles, et des actions concrètes pour
    la suite. Appelée depuis le bouton "Analyser la vidéo" sous chaque
    vignette du dashboard.

    Pour une vidéo SOUS le seuil de viralité (VIRAL_VIEW_THRESHOLD), on
    ne présume PAS que l'accroche est systématiquement en cause : on
    rassemble les preuves disponibles sur 4 causes possibles (accroche,
    reste du texte, hashtags, heure de publication) pour que l'IA désigne
    la plus probable — voir `_build_underperformance_diagnosis`.
    `create_time`, `best_posting_bucket`, `overused_hashtags` et
    `underperforming_hashtags` sont optionnels : ce sont les mêmes
    valeurs que celles renvoyées dans `stats` par /api/analyze-account
    (best_posting_bucket, overused_hashtags, underperforming_hashtags),
    à repasser telles quelles par le client pour ce diagnostic étendu.

    Ne nécessite PAS de session TikTok : les stats de la vidéo sont déjà
    connues côté client (renvoyées par /api/analyze-account), donc pas
    besoin de rappeler l'API TikTok ni de revalider une session — juste
    un appel Claude sur des chiffres déjà en main, rapide et simple.
    """
    entitlement = await paywall.require_credits(request, "videostats")
    await _guard_ai(request)
    if not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=500, detail="ANTHROPIC_API_KEY manquant dans .env")

    comparison_text = (
        f"Pour comparaison, la moyenne du compte est de {account_avg_views} vues par vidéo."
        if account_avg_views > 0
        else "Pas de moyenne de compte disponible pour comparaison — ne pas en inventer une."
    )

    is_underperforming = 0 < view_count < VIRAL_VIEW_THRESHOLD
    is_very_low_performing = 0 < view_count < VERY_LOW_VIEW_THRESHOLD
    diagnosis_block = (
        _build_underperformance_diagnosis(
            title=title,
            create_time=create_time,
            best_posting_bucket=best_posting_bucket,
            overused_hashtags=overused_hashtags,
            underperforming_hashtags=underperforming_hashtags,
        )
        if is_underperforming
        else ""
    )
    very_low_block = (
        f"""
ALERTE : cette vidéo a fait moins de {VERY_LOW_VIEW_THRESHOLD} vues. À ce
niveau, c'est presque toujours le signe que TikTok a arrêté de la
montrer dès les toutes premières secondes — le signe classique d'une
accroche qui ne retient pas l'attention. PARS de cette hypothèse forte
pour l'accroche, PUIS vérifie quand même les 3 autres causes du bloc
ci-dessus (texte, hashtags, heure) pour voir si elles aggravent le
problème — mais l'accroche doit être mentionnée comme un problème dans
"main_diagnosis" et/ou "weaknesses", sauf preuve vraiment évidente que
ce n'est pas le cas (ex: accroche déjà excellente ET une autre cause
beaucoup plus flagrante)."""
        if is_very_low_performing
        else ""
    )

    if is_very_low_performing:
        main_diagnosis_desc = (
            "1 phrase MAXIMUM, sans chiffre, désignant EN CLAIR laquelle (ou "
            "lesquelles) parmi accroche / reste du texte / hashtags / heure de "
            "publication est la cause la plus probable pour CETTE vidéo, basée "
            "sur le bloc 4 CAUSES POSSIBLES ci-dessus — DOIT mentionner un "
            "problème d'accroche (voir ALERTE ci-dessus), sauf preuve vraiment "
            "évidente du contraire"
        )
        strengths_desc = (
            "1 SEUL point positif MAXIMUM (pas 2), en phrase simple — cette "
            "vidéo a fait très peu de vues, ne cherche pas à en trouver "
            "plusieurs à tout prix ; laisse la liste VIDE si tu n'en trouves "
            "vraiment aucun de sincère"
        )
        weaknesses_count = "2-3"
    elif is_underperforming:
        main_diagnosis_desc = (
            "1 phrase MAXIMUM, sans chiffre, désignant EN CLAIR laquelle (ou "
            "lesquelles) parmi accroche / reste du texte / hashtags / heure de "
            "publication est la cause la plus probable pour CETTE vidéo, basée "
            "sur le bloc 4 CAUSES POSSIBLES ci-dessus — jamais accroche par "
            "défaut si les preuves pointent ailleurs"
        )
        strengths_desc = (
            "1-2 raisons concrètes MAXIMUM, en phrases simples, expliquant ce "
            "qui a bien fonctionné sur cette vidéo — UN chiffre marquant "
            "autorisé s'il prouve la réussite (règle d'or n°2)"
        )
        weaknesses_count = "1-2"
    else:
        main_diagnosis_desc = "chaîne vide, cette vidéo est déjà virale"
        strengths_desc = (
            "1-2 raisons concrètes MAXIMUM, en phrases simples, expliquant ce "
            "qui a bien fonctionné sur cette vidéo — UN chiffre marquant "
            "autorisé s'il prouve la réussite (règle d'or n°2)"
        )
        weaknesses_count = "1-2"

    prompt = f"""Analyse CETTE vidéo précise, avec ses vraies données (pas le compte en
général) :
- Titre : "{title or '(sans titre)'}"
- Vues : {view_count}
- Likes : {like_count}, Commentaires : {comment_count}, Partages : {share_count}
- Durée : {duration if duration else 'inconnue'} secondes
- Score de viralité calculé (0-100, basé sur les vues) : {virality_score}/100
- Niche du compte : {niche_category or 'non précisée'}
{comparison_text}
{diagnosis_block}
{very_low_block}

Explique pourquoi cette vidéo a (ou n'a pas) percé, en te basant sur les
chiffres ci-dessus. Pas de conseil qui pourrait s'appliquer à n'importe
quelle vidéo.
{
    "NE PRÉSUME PAS que l'accroche est systématiquement en cause : "
    "utilise le bloc \"4 CAUSES POSSIBLES\" ci-dessus pour désigner EN "
    "PRIORITÉ celle qui a le plus de preuves à charge (accroche, reste "
    "du texte, hashtags, ou heure de publication) — pas une intuition "
    "générique. Si 2 causes ont des preuves, tu peux nommer les deux "
    "dans \"main_diagnosis\", mais reste précis."
    if is_underperforming else
    "NOMME UNE TECHNIQUE PRÉCISE (voir VOCABULAIRE À UTILISER dans le "
    "guide de style ci-dessus) plutôt qu'un jugement vague : le titre "
    "est ta seule fenêtre sur le hook/l'angle de cette vidéo — "
    "analyse-le concrètement (pose-t-il une question ? annonce-t-il "
    "juste le sujet ? crée-t-il une tension ?) au lieu de dire "
    "\"le contenu est bon/mauvais\"."
}
INTERDIT de comparer à "d'autres vidéos qui percent" sans donnée réelle
— compare uniquement aux chiffres fournis ici (vues, moyenne du compte).

RAPPEL LE PLUS IMPORTANT (règle hybride, RÈGLE D'OR N°2 du guide de
style) : "strengths" PEUT citer LE chiffre le plus marquant s'il prouve
une vraie réussite de cette vidéo (ex: "cette vidéo a fait 955K vues") —
un seul, le plus parlant. "main_diagnosis", "weaknesses" et
"action_plan" restent SANS AUCUN CHIFFRE : traduis toujours en mots
simples ("beaucoup moins vue que d'habitude"). VOUVOIEMENT OBLIGATOIRE
("vous", "votre", "vos" — jamais "tu"/"ton"/"tes") et mots simples,
niveau CM2 : phrases courtes, une idée par phrase.
"weaknesses" et "action_plan" doivent être des INSTRUCTIONS à
l'impératif (RÈGLE D'OR N°3 du guide de style), pas des observations :
"weaknesses" = ce qu'il NE FAUT PAS faire ("Arrêtez de..."),
"action_plan" = ce qu'il FAUT faire à la place ("Faites...", "Commencez
par...").

BRIÈVETÉ (important) : réponse courte et directe, lisible en 15 secondes.

Réponds avec un objet JSON (pas de markdown, pas de balises de code,
juste du JSON brut) contenant exactement ces champs, avec un texte très
simple (niveau CM2), dans la langue précisée au tout début de tes
instructions :
{{
  "main_diagnosis": "{main_diagnosis_desc}",
  "strengths": ["{strengths_desc}"],
  "weaknesses": ["{weaknesses_count} instructions MAXIMUM à l'impératif commençant par 'Arrêtez de...' ou 'Évitez de...', en phrases simples et SANS chiffre, cohérentes avec main_diagnosis"],
  "action_plan": ["1-2 instructions MAXIMUM à l'impératif commençant par 'Faites...' ou 'Commencez par...', en phrases simples et SANS chiffre, pour qu'une prochaine vidéo similaire ait plus de chances de devenir virale"]
}}"""

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": ANTHROPIC_API_KEY,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": "claude-sonnet-5",
                    "max_tokens": 1000,
                    "output_config": {"effort": "low"},
                    "messages": _cached_messages(prompt, ui_lang),
                },
            )
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail="Erreur réseau vers l'API Anthropic.")

    if response.status_code != 200:
        raise HTTPException(
            status_code=502,
            detail=f"Erreur API Anthropic: {response.status_code} {response.text}",
        )

    raw_text = _extract_text_block(response.json())
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()

    try:
        result = json.loads(cleaned)
    except json.JSONDecodeError:
        raise HTTPException(status_code=502, detail="Réponse IA invalide.")

    await paywall.charge_credits(request, entitlement, "videostats")
    return JSONResponse(content=result)


GEMINI_API_BASE = "https://generativelanguage.googleapis.com"
# Une vidéo envoyée « en un bloc » est copiée plusieurs fois en mémoire (lecture, base64, JSON) : ~4 fois sa taille,
# gardée pendant TOUTE l'attente de Google. Mesuré : 10 analyses de 12 Mo = 544 Mo (Render en offre 512). Au-delà de
# 4 Mo on envoie donc la vidéo par FLUX (API Files de Google), qui n'occupe presque aucune mémoire.
GEMINI_INLINE_MAX_BYTES = 4 * 1024 * 1024
# Plafonds de simultanéité (réglables) : les analyses en trop attendent leur tour au lieu de saturer le serveur.
_INLINE_SLOTS = asyncio.Semaphore(int(os.getenv("MAX_INLINE_ANALYSES", "6")))
_RUNNING_SLOTS = asyncio.Semaphore(int(os.getenv("MAX_RUNNING_ANALYSES", "40")))
MAX_VIDEO_BYTES = 200 * 1024 * 1024

# Palier de performance choisi par Gemini -> fourchette de vues, en multiple
# de la moyenne de vues RÉELLE du compte. Gemini ne produit jamais de chiffre
# (RÈGLE D'OR N°1) : seul le palier, justifié par des éléments concrets de
# la vidéo, vient de lui. Les multiplicateurs ci-dessous sont des constantes
# à recalibrer avec les retours oui/non/à peu près (table video_estimate_feedback).
PERFORMANCE_BAND_MULTIPLIERS = {
    "well_below": (0.2, 0.5),
    "below": (0.5, 0.9),
    "around": (0.8, 1.2),
    "above": (1.2, 2.5),
    "well_above": (2.5, 6.0),
}
# Ratios génériques likes/vues et commentaires/vues : on n'a que la moyenne de
# vues du compte, pas ses vrais ratios, donc ce sont des estimations larges.
ESTIMATED_LIKE_RATE = (0.03, 0.08)
ESTIMATED_COMMENT_RATE = (0.001, 0.004)

VIDEO_FEEDBACK_VERDICTS = {"yes", "no", "roughly"}
VIDEO_CATEGORY_KEYS = ("hook", "visual_engagement", "storytelling", "call_to_action")
VIDEO_TIMELINE_PHASES = ("opening", "middle", "ending")
VIDEO_TIMELINE_VERDICTS = ("strong", "ok", "weak")


def _gemini_headers() -> dict:
    # Clé dans un en-tête (pas dans l'URL) pour ne jamais la laisser dans des logs d'accès.
    return {"x-goog-api-key": GEMINI_API_KEY}


async def _iter_file(path: Path, chunk_size: int = 1024 * 1024):
    """Lit un fichier par blocs de 1 Mo : une grosse vidéo n'est jamais chargée entière en mémoire."""
    with open(path, "rb") as handle:
        while True:
            block = await asyncio.to_thread(handle.read, chunk_size)
            if not block:
                return
            yield block


async def _gemini_upload_video(client: httpx.AsyncClient, video_source: "bytes | Path", mime_type: str) -> dict:
    """
    Envoie la vidéo à la Files API de Gemini (upload "resumable" en 2 temps)
    puis attend que le fichier soit traité (état ACTIVE). Renvoie les infos
    du fichier ({"name", "uri", "mimeType", ...}). `video_source` : octets ou
    chemin d'un fichier (alors envoyé en flux, sans le charger en mémoire).
    """
    size = video_source.stat().st_size if isinstance(video_source, Path) else len(video_source)
    start = await client.post(
        f"{GEMINI_API_BASE}/upload/v1beta/files",
        headers={
            **_gemini_headers(),
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(size),
            "X-Goog-Upload-Header-Content-Type": mime_type,
            "Content-Type": "application/json",
        },
        json={"file": {"display_name": "wil-video"}},
    )
    upload_url = start.headers.get("x-goog-upload-url")
    if start.status_code != 200 or not upload_url:
        raise HTTPException(status_code=502, detail="Échec de l'envoi de la vidéo au service d'analyse.")

    finish = await client.post(
        upload_url,
        headers={
            "X-Goog-Upload-Offset": "0",
            "X-Goog-Upload-Command": "upload, finalize",
            "Content-Length": str(size),
        },
        content=_iter_file(video_source) if isinstance(video_source, Path) else video_source,
    )
    if finish.status_code != 200:
        raise HTTPException(status_code=502, detail="Échec de l'envoi de la vidéo au service d'analyse.")
    file_info = finish.json().get("file", {})

    for _ in range(60):
        state = file_info.get("state")
        if state == "ACTIVE":
            return file_info
        if state == "FAILED":
            raise HTTPException(status_code=502, detail="Le service d'analyse n'a pas pu lire cette vidéo.")
        await asyncio.sleep(2)
        poll = await client.get(
            f"{GEMINI_API_BASE}/v1beta/{file_info['name']}", headers=_gemini_headers()
        )
        if poll.status_code != 200:
            raise HTTPException(status_code=502, detail="Échec du suivi du traitement de la vidéo.")
        file_info = poll.json()

    raise HTTPException(status_code=504, detail="Le traitement de la vidéo prend trop de temps, réessayez.")


def _video_analysis_schema(already_published: bool) -> dict:
    str_list = {"type": "array", "items": {"type": "string"}}
    category = {
        "type": "object",
        "properties": {
            "score": {"type": "integer", "description": "0 à 100"},
            "comment": {"type": "string", "description": "UNE phrase courte qui justifie ce score"},
            "tip": {"type": "string", "description": "UNE instruction à l'impératif, 10 mots maximum"},
            "example": {"type": "string", "description": "un exemple concret adapté à cette vidéo, 14 mots maximum"},
        },
        "required": ["score", "comment", "tip", "example"],
    }
    timeline_item = {
        "type": "object",
        "properties": {
            "phase": {"type": "string", "enum": list(VIDEO_TIMELINE_PHASES)},
            "moment": {"type": "string", "description": "où cela se situe, de façon approximative"},
            "what_happens": {"type": "string", "description": "ce qui est vu et entendu à ce moment, UNE phrase de 12 mots maximum"},
            "verdict": {"type": "string", "enum": list(VIDEO_TIMELINE_VERDICTS)},
            "advice": {"type": "string", "description": "UNE instruction à l'impératif, 10 mots maximum"},
        },
        "required": ["phase", "moment", "what_happens", "verdict", "advice"],
    }
    properties = {
        "virality_score": {"type": "integer", "description": "0 à 100, cohérent avec category_scores"},
        "score_basis": {"type": "string"},
        "category_scores": {
            "type": "object",
            "properties": {key: category for key in VIDEO_CATEGORY_KEYS},
            "required": list(VIDEO_CATEGORY_KEYS),
        },
        "timeline": {"type": "array", "items": timeline_item},
        # Les hashtags viennent AVANT la niche : c'est à partir d'eux que la niche réelle est déduite.
        "suggested_hashtags": str_list,
        "niche": {"type": "string", "description": "courte phrase : la niche RÉELLE de la vidéo, déduite des hashtags"},
        "niche_category": {"type": "string", "enum": list(NICHE_CATEGORIES), "description": "catégorie RÉELLE de la vidéo, déduite des hashtags"},
        "hook_excerpt": {"type": "string"},
        "hook_type": {"type": "string"},
        "hook_rewrites": {"type": "array", "items": {"type": "string", "description": "accroche de 4 à 9 mots, propre à cette vidéo"}},
        "strengths": str_list,
        "weaknesses": str_list,
        "action_plan": str_list,
        "shooting_plan": str_list,
        "suggested_caption": {"type": "string"},
        "policy_check": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["ok", "risk"]},
                "issues": str_list,
            },
            "required": ["status", "issues"],
        },
        # Sert au bouton « Améliorer mon Script » : le script réellement dit dans la vidéo, et sa durée approximative.
        "spoken_script": {"type": "string", "description": "transcription fidèle et COMPLÈTE de ce qui est dit, 320 mots maximum, chaîne vide s'il n'y a aucune parole"},
        "video_seconds": {"type": "integer", "description": "durée approximative de la vidéo en secondes, 0 si inconnue"},
    }
    required = [
        "virality_score", "score_basis", "category_scores", "timeline", "suggested_hashtags", "niche",
        "niche_category", "hook_excerpt", "hook_type", "hook_rewrites", "strengths", "weaknesses", "action_plan",
        "shooting_plan", "suggested_caption", "policy_check", "spoken_script", "video_seconds",
    ]
    if already_published:
        properties["performance_band"] = {"type": "string", "enum": list(PERFORMANCE_BAND_MULTIPLIERS)}
        properties["estimation_basis"] = {"type": "string"}
        required += ["performance_band", "estimation_basis"]
    return {"type": "object", "properties": properties, "required": required, "propertyOrdering": list(properties)}


def _build_video_prompt(
    niche_category: str, account_avg_views: int, main_challenge: str, already_published: bool
) -> str:
    comparison_text = (
        f"Pour comparaison, la moyenne du compte est de {account_avg_views} vues par vidéo."
        if account_avg_views > 0
        else "Pas de moyenne de compte disponible pour comparaison — ne pas en inventer une."
    )
    challenge_text = {
        "followers": "L'utilisateur dit que son plus gros défi est de gagner des ABONNÉS : privilégie dans \"action_plan\" ce qui donne envie de suivre le compte (personnalité, régularité, promesse de contenu à venir).",
        "engagement": "L'utilisateur dit que son plus gros défi est l'ENGAGEMENT (likes/commentaires) : privilégie dans \"action_plan\" ce qui pousse à réagir ou commenter (question ouverte, avis tranché, appel à réagir).",
        "reach": "L'utilisateur dit que son plus gros défi est la PORTÉE/les VUES : privilégie dans \"action_plan\" ce qui retient dès la première seconde et jusqu'au bout (accroche, rythme).",
    }.get(main_challenge, "Défi principal non précisé — reste équilibré entre accroche, rétention et appel à l'action.")

    if already_published:
        publication_text = """Cette vidéo a DÉJÀ été publiée ailleurs. En plus du reste, compare son potentiel à la moyenne habituelle du compte :
- "performance_band" : "well_below", "below", "around", "above" ou "well_above" (très en dessous / en dessous / proche / au-dessus / très au-dessus de la moyenne de vues habituelle du compte), choisi à partir des éléments réellement observés dans la vidéo.
- "estimation_basis" : 1 à 2 phrases COURTES, en mots simples, qui nomment les éléments CONCRETS déjà cités dans "strengths" et "weaknesses" qui tirent le résultat vers le haut ou vers le bas (exemple de forme : "Votre accroche retient l'attention tout de suite et la fin donne envie de réagir, ce qui pousse au-dessus de votre moyenne. Mais le milieu perd le fil, ce qui limite le résultat."). N'écris JAMAIS de chiffre de vues, de likes ou de commentaires, ni dans ce champ ni ailleurs : les chiffres sont calculés séparément."""
    else:
        publication_text = """Cette vidéo n'est PAS encore publiée : aucune vue, aucun like, aucun commentaire n'existe. N'invente aucun chiffre de ce genre nulle part dans ta réponse."""

    return f"""Tu reçois la VIDÉO elle-même (images ET son). Regarde-la et écoute-la en entier avant de répondre. Base-toi uniquement sur ce que tu vois et entends réellement, jamais sur une supposition (RÈGLE D'OR N°1 du guide de style). La vidéo peut ne contenir aucune voix : analyse alors le visuel, le texte à l'écran et la musique.

NICHE : à l'inscription, l'utilisateur a indiqué la niche « {niche_category or "non précisée"} ». Cette indication est SOUVENT FAUSSE pour cette vidéo : beaucoup de gens importent une vidéo d'un tout autre sujet. NE TE FIE PAS à elle. Détermine toi-même la niche RÉELLE de CETTE vidéo à partir de ce que tu vois et entends (sujet, objets, décor, paroles, texte à l'écran, légende ou hashtags visibles). Procède dans cet ordre : (1) choisis d'abord les hashtags qui décrivent le vrai sujet de cette vidéo ("suggested_hashtags") ; (2) déduis de ces hashtags la niche réelle : "niche" (une courte phrase) et "niche_category" (UNE valeur EXACTE de la liste fournie). Tout le rapport (conseils, légende, accroches, plan de tournage) doit ensuite coller à cette niche RÉELLE, jamais à celle indiquée à l'inscription si elle est différente.
{comparison_text}
{challenge_text}

NOTE PAR CATÉGORIE ("category_scores", chaque score de 0 à 100 avec une phrase simple qui le justifie) :
- "hook" : les 3 premières secondes — est-ce que ça arrête le scroll ?
- "visual_engagement" : composition, qualité de l'image, esthétique, texte à l'écran, montage.
- "storytelling" : structure, clarté du propos, rythme, arc émotionnel jusqu'à la fin.
- "call_to_action" : y a-t-il un appel à l'action, est-il efficace, pousse-t-il à interagir ?

NOTE GLOBALE : "virality_score" (0-100) résume ces 4 catégories. Elle doit être COHÉRENTE avec elles et avec "strengths"/"weaknesses" : jamais au-dessus de la meilleure catégorie ni au-dessous de la pire, et une note élevée exige de vrais points forts cités. Ne la calcule pas à part. "score_basis" : UNE phrase courte rappelant que c'est une estimation basée sur la vidéo, PAS une prédiction de vues garantie.

{publication_text}

DÉROULÉ ("timeline") : EXACTEMENT 3 éléments, dans l'ordre : "opening" (les premières secondes), "middle" (le milieu), "ending" (la fin). Pour chacun : "moment" = où cela se situe, de façon APPROXIMATIVE ("tout au début", "vers le milieu", "dans les dernières secondes") ; "what_happens" = ce qui se passe réellement à ce moment (ce qui est vu ET entendu), en UNE phrase de 12 mots maximum ; "verdict" = "strong", "ok" ou "weak" ; "advice" = UNE instruction à l'impératif de 10 mots maximum.

CONSEILS PAR CATÉGORIE : pour chaque catégorie de "category_scores", en plus de "score" et "comment", donne "comment" (UNE phrase courte), "tip" (UNE instruction à l'impératif de 10 mots maximum) et "example" (un exemple concret adapté à CETTE vidéo, 14 mots maximum : une phrase à dire, un plan à filmer ou un texte à afficher).

RÉÉCRITURES DE L'ACCROCHE ("hook_rewrites") : EXACTEMENT 3 accroches COURTES : de 4 à 9 mots chacune, une seule phrase qu'on dit en 2 ou 3 secondes. Chaque accroche doit nommer un détail PRÉCIS de CETTE vidéo (son sujet exact, un objet, un lieu, un résultat qu'on voit ou entend). Une accroche qui pourrait servir pour une autre vidéo est INTERDITE (exemple d'accroche vide à éviter : « Vous ne devinerez jamais la suite »). Varie l'angle : danger à éviter, curiosité, défi. Exemple de FORME pour un autre sujet : « Ce réglage double votre précision. »

PLAN DE TOURNAGE ET DE MONTAGE ("shooting_plan") : 3 étapes MAXIMUM, dans l'ordre, pour refaire ou remonter CETTE vidéo. Chaque étape : 10 mots maximum, commence par un verbe à l'impératif ("Tournez...", "Coupez...", "Ajoutez..."). Ne répète PAS ce qui est déjà dans "action_plan".

Analyse le HOOK réel (les toutes premières secondes : ce qui est dit, écrit à l'écran ou montré) en t'appuyant EN INTERNE sur les "TYPES D'ACCROCHES RÉELLES" du guide de style pour comprendre ce qui se joue — mais dans ta réponse, décris ce que fait ce hook en mots simples (ex : "le spectateur se reconnaît tout de suite dans ce que vous dites"), JAMAIS avec un nom technique de catégorie. Si aucun type ne correspond clairement, dis simplement qu'il n'y a pas vraiment d'accroche identifiable. "hook_excerpt" : ce qui est réellement dit ou écrit dans ces premières secondes, cité tel quel (chaîne vide s'il n'y a ni parole ni texte).

CONFORMITÉ ("policy_check") : vérifie aussi que la vidéo respecte les règles de modération de TikTok, Instagram, YouTube et Facebook (violence, nudité, discours haineux, propos trompeurs, contenu manifestement protégé, produits réglementés...). "status" = "ok" si rien de problématique n'est VISIBLE ou AUDIBLE ; "risk" seulement si tu vois ou entends un vrai problème, décrit en 1-3 phrases simples dans "issues" (sinon liste vide). Jamais un risque supposé.

TRANSCRIPTION ("spoken_script") : recopie FIDÈLEMENT et EN ENTIER ce qui est DIT dans la vidéo, mot pour mot, dans l'ordre et dans la langue parlée (320 mots maximum). Ajoute entre crochets les textes importants affichés à l'écran. Chaîne vide s'il n'y a aucune parole. N'invente jamais un mot. "video_seconds" : durée APPROXIMATIVE de la vidéo, en secondes (entier ; 0 si tu ne sais pas). Ces deux champs ne sont pas des conseils : les règles de vouvoiement et de brièveté ne s'y appliquent pas.

MOMENTS DANS LA VIDÉO : tu estimes, tu ne mesures pas. Si tu situes un passage, reste approximatif ("vers le début", "autour de la dixième seconde"), jamais une seconde exacte.

RAPPEL LE PLUS IMPORTANT (règle hybride, RÈGLE D'OR N°2 du guide de style) : "strengths" PEUT citer LE chiffre le plus marquant SEULEMENT si une vraie donnée chiffrée est fournie ci-dessus (ex: la moyenne du compte) et qu'elle prouve une réussite — sinon reste en mots simples, n'invente jamais un chiffre. "hook_type", "weaknesses", "action_plan", "shooting_plan", "hook_rewrites" et tous les "tip", "advice" et "example" restent SANS AUCUN CHIFFRE de statistique. VOUVOIEMENT OBLIGATOIRE ("vous", "votre", "vos" — jamais "tu"/"ton"/"tes") et mots simples, niveau CM2 : phrases courtes, une idée par phrase, aucun nom technique de catégorie d'accroche. "weaknesses", "action_plan", "shooting_plan", "tip" et "advice" doivent être des INSTRUCTIONS à l'impératif (RÈGLE D'OR N°3 du guide de style), pas des observations : "weaknesses" = ce qu'il NE FAUT PAS faire ("Arrêtez de..."), "action_plan" = ce qu'il FAUT faire à la place ("Faites...", "Commencez par...").

BRIÈVETÉ (essentiel) : le rapport doit se lire en 30 secondes. Phrases COURTES : 12 mots maximum par phrase, une idée par phrase, UNE seule phrase par élément de liste. 2 à 3 éléments dans "strengths" et "weaknesses", 3 dans "action_plan" (du plus important au moins important). Aucune répétition d'une idée entre les listes. Reste concret et propre à CETTE vidéo : aucun conseil qui irait à n'importe quelle vidéo. 3-5 hashtags sans le # (liés au vrai sujet de CETTE vidéo, pas à la niche indiquée à l'inscription), une légende TikTok courte (une phrase) cohérente avec le vrai contenu."""


async def _analyze_video_with_gemini(
    video_source: "bytes | Path", mime_type: str, prompt: str, ui_lang: str, response_schema: dict, on_stage=None
) -> dict:
    """
    Envoie la vidéo brute (images + son) à Gemini avec le guide de style en
    instruction système, et renvoie l'analyse structurée (JSON garanti par
    responseSchema). Lève une HTTPException explicite à chaque étape qui
    peut échouer.
    """
    lang = ui_lang if ui_lang in _CACHED_SYSTEM_BLOCKS else DEFAULT_LANG
    uploaded_name = None
    _size = video_source.stat().st_size if isinstance(video_source, Path) else len(video_source)
    # Petite vidéo ET une place libre : envoi « en un bloc » (au plus MAX_INLINE_ANALYSES à la fois, pour la mémoire).
    # Plus de place : on n'attend pas, la vidéo part par flux (API Files), qui n'occupe presque aucune mémoire.
    _inline = _size <= GEMINI_INLINE_MAX_BYTES and not _INLINE_SLOTS.locked()
    if _inline:
        await _INLINE_SLOTS.acquire()
    try:
        # Timeouts larges : l'envoi d'une grosse vidéo peut durer plusieurs minutes sur une connexion lente.
        async with httpx.AsyncClient(timeout=httpx.Timeout(connect=30, read=300, write=300, pool=30)) as client:
            size = _size
            if _inline:
                video_bytes = await asyncio.to_thread(video_source.read_bytes) if isinstance(video_source, Path) else video_source
                video_part = {
                    "inline_data": {"mime_type": mime_type, "data": base64.b64encode(video_bytes).decode()}
                }
            else:
                if on_stage:
                    on_stage("uploading")
                file_info = await _gemini_upload_video(client, video_source, mime_type)
                uploaded_name = file_info["name"]
                video_part = {"file_data": {"mime_type": mime_type, "file_uri": file_info["uri"]}}
            if on_stage:
                on_stage("analyzing")

            request_body = {
                "systemInstruction": {"parts": [{"text": _CACHED_SYSTEM_BLOCKS[lang]}]},
                "contents": [{"role": "user", "parts": [video_part, {"text": prompt}]}],
                "generationConfig": {
                    "temperature": 0.4,
                    "maxOutputTokens": 8000,
                    "responseMimeType": "application/json",
                    "responseSchema": response_schema,
                    "mediaResolution": "MEDIA_RESOLUTION_LOW",
                },
            }
            # Le modèle est parfois saturé (503 « high demand », 429, 500) : on réessaie avec une attente
            # croissante au lieu d'échouer tout de suite, la vidéo déjà envoyée est réutilisée.
            # Si le modèle principal reste saturé après ses essais, on tente les modèles de secours (GEMINI_FALLBACK_MODELS) ;
            # un nom de modèle inconnu (404) est simplement sauté. En cas d'échec général, on garde l'erreur du principal.
            models = [GEMINI_MODEL] + [m for m in GEMINI_FALLBACK_MODELS if m != GEMINI_MODEL]
            primary_response = None
            for index, model in enumerate(models):
                tries = 4 if index == 0 else 2
                for attempt in range(tries):
                    response = await client.post(
                        f"{GEMINI_API_BASE}/v1beta/models/{model}:generateContent",
                        headers=_gemini_headers(),
                        json=request_body,
                    )
                    if response.status_code not in (429, 500, 503, 504) or attempt == tries - 1:
                        break
                    await asyncio.sleep(4 * (attempt + 1))
                if index == 0:
                    primary_response = response
                if response.status_code == 200:
                    if index > 0:
                        print(f"[gemini] modèle de secours utilisé : {model}")
                    break
                if index == 0 and response.status_code not in (429, 500, 503, 504):
                    break  # erreur propre à la demande (400, 403…) : un autre modèle ne la réglerait pas
            if response.status_code != 200 and primary_response is not None:
                response = primary_response

            if uploaded_name:
                try:
                    await client.delete(f"{GEMINI_API_BASE}/v1beta/{uploaded_name}", headers=_gemini_headers())
                except httpx.HTTPError:
                    pass  # best effort : Google supprime de toute façon le fichier après 48 h
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail="Erreur réseau vers le service d'analyse vidéo.")
    finally:
        if _inline:
            _INLINE_SLOTS.release()

    if response.status_code != 200:
        try:
            message = response.json().get("error", {}).get("message", "")
        except ValueError:
            message = ""
        raise HTTPException(
            status_code=502,
            detail=f"Erreur du service d'analyse vidéo: {response.status_code} {message[:300]}",
        )

    data = response.json()
    if data.get("promptFeedback", {}).get("blockReason"):
        raise HTTPException(status_code=422, detail="Cette vidéo n'a pas pu être analysée (contenu refusé par le service d'IA).")
    candidates = data.get("candidates") or []
    parts = (candidates[0].get("content", {}).get("parts") if candidates else None) or []
    raw_text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
    if not raw_text:
        raise HTTPException(status_code=502, detail="Réponse IA vide.")
    try:
        return json.loads(raw_text)
    except json.JSONDecodeError:
        raise HTTPException(status_code=502, detail="Réponse IA invalide.")


def _round_sig(value: float, digits: int = 2) -> int:
    if value <= 0:
        return 0
    step = 10 ** max(int(math.floor(math.log10(value))) - (digits - 1), 0)
    return int(round(value / step) * step)


def _build_estimate(band: str, avg_views: int, basis: str) -> dict:
    """
    Convertit le palier choisi par Gemini en fourchettes de vues/likes/
    commentaires, ancrées sur la moyenne RÉELLE du compte. Sans moyenne
    connue, aucun chiffre (RÈGLE D'OR N°1) : seul le palier est renvoyé.
    """
    estimate = {"band": band, "basis": basis, "views": None, "likes": None, "comments": None}
    if avg_views <= 0:
        return estimate
    low_mult, high_mult = PERFORMANCE_BAND_MULTIPLIERS[band]
    views = (_round_sig(avg_views * low_mult), _round_sig(avg_views * high_mult))
    estimate["views"] = list(views)
    estimate["likes"] = [_round_sig(views[0] * ESTIMATED_LIKE_RATE[0]), _round_sig(views[1] * ESTIMATED_LIKE_RATE[1])]
    comments_low = _round_sig(views[0] * ESTIMATED_COMMENT_RATE[0])
    comments_high = max(_round_sig(views[1] * ESTIMATED_COMMENT_RATE[1]), comments_low, 1)
    estimate["comments"] = [comments_low, comments_high]
    return estimate


def _clean_text_list(values, limit: int) -> list[str]:
    cleaned = [str(v).strip() for v in (values or []) if isinstance(v, str) and v.strip()]
    return cleaned[:limit]


MAX_HOOK_WORDS = 12


def _clean_hooks(values) -> list[str]:
    """
    Garde 3 accroches au plus, de préférence courtes (<= MAX_HOOK_WORDS mots) : le
    prompt demande 4 à 9 mots, ce filtre rattrape les écarts du modèle. S'il en
    reste moins de 3, on complète avec les plus courtes des autres.
    """
    hooks = []
    for v in values or []:
        if isinstance(v, str):
            text = v.strip().strip('"«»“” ').strip()
            if text:
                hooks.append(text)
    short = [h for h in hooks if len(h.split()) <= MAX_HOOK_WORDS]
    rest = sorted((h for h in hooks if h not in short), key=lambda h: len(h.split()))
    return (short + rest)[:3]


def _clean_timeline(raw) -> list[dict]:
    """Garde au plus un élément par phase (début, milieu, fin), dans l'ordre, valeurs validées."""
    by_phase: dict[str, dict] = {}
    for item in raw or []:
        if not isinstance(item, dict) or item.get("phase") not in VIDEO_TIMELINE_PHASES:
            continue
        verdict = item.get("verdict") if item.get("verdict") in VIDEO_TIMELINE_VERDICTS else "ok"
        by_phase.setdefault(item["phase"], {
            "phase": item["phase"],
            "moment": str(item.get("moment") or "").strip(),
            "what_happens": str(item.get("what_happens") or "").strip(),
            "verdict": verdict,
            "advice": str(item.get("advice") or "").strip(),
        })
    return [by_phase[ph] for ph in VIDEO_TIMELINE_PHASES if ph in by_phase]


def _clamp_score(value, default: int = 0) -> int:
    try:
        return max(0, min(100, int(round(float(value)))))
    except (TypeError, ValueError):
        return default


def _store_video_estimate(row: dict) -> None:
    supabase = get_supabase()
    if not supabase:
        return
    try:
        supabase.table("video_estimate_feedback").insert(row).execute()
    except Exception as exc:  # ne jamais faire échouer l'analyse pour de la mesure interne
        print(f"[video_estimate_feedback] insertion impossible: {exc}")


async def _run_video_analysis(
    video_source: "bytes | Path",
    mime_type: str,
    niche_category: str,
    avg_views: int,
    main_challenge: str,
    published: bool,
    ui_lang: str,
    on_stage=None,
) -> dict:
    """Analyse complète d'une vidéo : appel Gemini, garde-fous sur les scores, estimation de performance."""
    result = await _analyze_video_with_gemini(
        video_source,
        mime_type,
        _build_video_prompt(niche_category, avg_views, main_challenge, published),
        ui_lang,
        _video_analysis_schema(published),
        on_stage,
    )

    # Garde-fous côté serveur : on ne fait jamais confiance aveuglément au
    # modèle pour la cohérence des scores.
    categories = result.get("category_scores") or {}
    cleaned_categories = {}
    for key in VIDEO_CATEGORY_KEYS:
        entry = categories.get(key) or {}
        cleaned_categories[key] = {
            "score": _clamp_score(entry.get("score")),
            "comment": entry.get("comment") or "",
            "tip": str(entry.get("tip") or "").strip(),
            "example": str(entry.get("example") or "").strip(),
        }
    category_values = [c["score"] for c in cleaned_categories.values()]
    score = _clamp_score(result.get("virality_score"))
    score = max(min(category_values), min(max(category_values), score))
    result["category_scores"] = cleaned_categories
    result["virality_score"] = score
    result["hook_rewrites"] = _clean_hooks(result.get("hook_rewrites"))
    result["shooting_plan"] = _clean_text_list(result.get("shooting_plan"), 3)
    result["strengths"] = _clean_text_list(result.get("strengths"), 3)
    result["weaknesses"] = _clean_text_list(result.get("weaknesses"), 3)
    result["action_plan"] = _clean_text_list(result.get("action_plan"), 3)
    result["timeline"] = _clean_timeline(result.get("timeline"))
    result["spoken_script"] = str(result.get("spoken_script") or "").strip()[:3000]
    try:
        seconds = int(result.get("video_seconds") or 0)
    except (TypeError, ValueError):
        seconds = 0
    result["video_seconds"] = max(0, min(SCRIPT_MAX_SECONDS, seconds))
    detected = result.get("niche_category")
    result["niche_category"] = detected if detected in NICHE_CATEGORIES else "Autre"
    result["niche_mismatch"] = bool(niche_category) and niche_category != result["niche_category"]

    band = result.pop("performance_band", None)
    basis = result.pop("estimation_basis", "")
    if published and band in PERFORMANCE_BAND_MULTIPLIERS:
        estimate = _build_estimate(band, avg_views, basis)
        analysis_id = str(uuid.uuid4())
        result["estimate"] = estimate
        result["analysis_id"] = analysis_id
        await asyncio.to_thread(
            _store_video_estimate,
            {
                "id": analysis_id,
                "lang": ui_lang,
                "niche_category": niche_category or None,
                "virality_score": score,
                "performance_band": band,
                "account_avg_views": avg_views or None,
                "estimated_views_low": (estimate["views"] or [None, None])[0],
                "estimated_views_high": (estimate["views"] or [None, None])[1],
            },
        )

    return result


@app.post("/api/analyze-video-upload", response_class=JSONResponse)
async def analyze_video_upload(
    request: Request,
    file: UploadFile = File(...),
    account_avg_views: str = Form(""),
    niche_category: str = Form(""),
    main_challenge: str = Form(""),
    ui_lang: str = Form(DEFAULT_LANG),
    already_published: str = Form(""),
):
    """
    Analyse approfondie d'UNE vidéo importée directement par l'utilisateur
    (téléphone ou machine — jamais récupérée depuis TikTok, l'API ne
    fournit aucun fichier vidéo). La vidéo brute (images + son) est envoyée
    à Gemini en UN seul appel : il voit et entend la vidéo, note 4
    catégories (accroche, impact visuel, narration, appel à l'action),
    en déduit le score de viralité, repère les points forts/faibles et
    vérifie la conformité aux règles des plateformes.

    `already_published` ("true"/"false", réponse à "avez-vous déjà publié
    cette vidéo ailleurs ?") : si vrai, Gemini choisit en plus un palier de
    performance justifié par des éléments concrets, converti côté serveur
    en fourchettes de vues/likes/commentaires ancrées sur
    `account_avg_views` (jamais de chiffre inventé par l'IA). Un
    `analysis_id` est alors renvoyé pour que l'utilisateur confirme ensuite
    via /api/video-estimate-feedback si l'estimation était proche du réel.
    `niche_category` est la niche choisie pour CETTE vidéo, `main_challenge`
    (abonnés/engagement/vues) oriente l'angle du conseil.
    """
    if not GEMINI_API_KEY:
        raise HTTPException(status_code=500, detail="GEMINI_API_KEY manquant dans .env")

    # Non-abonné : une analyse d'essai (le rapport reste verrouillé) ; ensuite, abonnement requis
    # AVANT de dépenser le moindre jeton.
    entitlement = await paywall.get_entitlement(request)
    await paywall.gate_analysis(request, "video", entitlement)
    await _guard_ai(request)

    published = already_published.strip().lower() == "true"
    try:
        avg_views = max(int(float(account_avg_views)), 0) if account_avg_views.strip() else 0
    except ValueError:
        avg_views = 0

    video_bytes = await file.read()
    # Garde-fou : 200 Mo max, largement suffisant pour une vidéo TikTok
    # (quelques minutes maximum), évite un upload abusif ou accidentel.
    if len(video_bytes) > MAX_VIDEO_BYTES:
        raise HTTPException(status_code=413, detail="Fichier trop volumineux (200 Mo max).")
    if not video_bytes:
        raise HTTPException(status_code=400, detail="Fichier vide.")
    mime_type = file.content_type if (file.content_type or "").startswith("video/") else "video/mp4"

    result = await _run_video_analysis(
        video_bytes, mime_type, niche_category, avg_views, main_challenge, published, ui_lang
    )

    if entitlement["subscribed"]:
        await paywall.charge_credits(request, entitlement, "video")
        return JSONResponse(content=result)
    unlock_id = await asyncio.to_thread(paywall.store_analysis, "video", result)
    if paywall.free_report_granted(request, "video", unlock_id):
        response = JSONResponse(content={**result, "report_id": unlock_id})
        paywall.mark_free_used(response, request, "video", unlock_id)
        return response
    return JSONResponse(content=paywall.build_teaser("video", result, unlock_id))


# --------------------------------------------------------------------------
# Envoi de vidéo robuste (mobile) : au lieu d'UNE requête qui transporte toute la
# vidéo puis attend 1 à 4 minutes sans un octet de réponse (coupée par les réseaux
# mobiles, les proxys ou un changement d'application -> « Failed to fetch »), le
# navigateur envoie la vidéo par morceaux de 4 Mo (chacun réessayé en cas de
# coupure), puis l'analyse tourne en arrière-plan et l'écran l'interroge par
# petites requêtes. La vidéo est écrite sur disque, jamais gardée entière en RAM.
# --------------------------------------------------------------------------
VIDEO_CHUNK_BYTES = 4 * 1024 * 1024
UPLOAD_TTL_SECONDS = 3600
MAX_PENDING_UPLOADS = 40
_video_uploads: dict[str, dict] = {}
_video_jobs: dict[str, dict] = {}
_background_tasks: set = set()


def _upload_dir() -> Path:
    directory = Path(tempfile.gettempdir()) / "wil_uploads"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _purge_stale_uploads() -> None:
    now = time.time()
    for upload_id, upload in list(_video_uploads.items()):
        if now - upload["created"] > UPLOAD_TTL_SECONDS:
            _video_uploads.pop(upload_id, None)
            upload["path"].unlink(missing_ok=True)
    for job_id, job in list(_video_jobs.items()):
        if now - job["created"] > UPLOAD_TTL_SECONDS:
            _video_jobs.pop(job_id, None)
    for leftover in _upload_dir().glob("*.bin"):  # fichiers orphelins (redémarrage du serveur)
        try:
            if now - leftover.stat().st_mtime > UPLOAD_TTL_SECONDS:
                leftover.unlink(missing_ok=True)
        except OSError:
            pass


class VideoUploadStart(BaseModel):
    size: int
    mime: str = "video/mp4"


@app.post("/api/video-upload/start", response_class=JSONResponse)
async def video_upload_start(body: VideoUploadStart, request: Request):
    if not GEMINI_API_KEY:
        raise HTTPException(status_code=500, detail="GEMINI_API_KEY manquant dans .env")
    # Refus immédiat (avant tout envoi de vidéo) si la limite d'analyses gratuites du jour est atteinte.
    entitlement = await paywall.get_entitlement(request)
    await paywall.gate_analysis(request, "video", entitlement)
    if body.size <= 0:
        raise HTTPException(status_code=400, detail="Fichier vide.")
    if body.size > MAX_VIDEO_BYTES:
        raise HTTPException(status_code=413, detail="Fichier trop volumineux (200 Mo max).")
    await _guard_ai(request)
    _purge_stale_uploads()
    # Disque protégé : pas plus de N envois en cours au total, ni de 3 par visiteur (sinon un script remplirait le disque).
    pending = [u for u in _video_uploads.values() if not u["job_id"]]
    if len(pending) >= MAX_PENDING_UPLOADS or sum(1 for u in pending if u["ip"] == ratelimit.client_ip(request)) >= 3:
        raise HTTPException(status_code=429, detail="Trop d'envois en cours. Réessaie dans quelques minutes.")
    upload_id = str(uuid.uuid4())
    _video_uploads[upload_id] = {
        "path": _upload_dir() / f"{upload_id}.bin",
        "size": body.size,
        "mime": body.mime if body.mime.startswith("video/") else "video/mp4",
        "received": set(),
        "created": time.time(),
        "job_id": None,
        "ip": ratelimit.client_ip(request),
        "lock": threading.Lock(),
    }
    return JSONResponse(content={"upload_id": upload_id, "chunk_size": VIDEO_CHUNK_BYTES})


def _write_chunk(path: Path, offset: int, data: bytes, lock: threading.Lock) -> None:
    # Le navigateur envoie plusieurs morceaux EN MÊME TEMPS : sans verrou, deux écritures simultanées pouvaient
    # ouvrir le fichier en « création » (w+b) et effacer les morceaux déjà reçus.
    with lock:
        mode = "r+b" if path.exists() else "w+b"
        with open(path, mode) as handle:
            handle.seek(offset)
            handle.write(data)


@app.put("/api/video-upload/{upload_id}/{index}", response_class=JSONResponse)
async def video_upload_chunk(upload_id: str, index: int, request: Request):
    """Reçoit un morceau (idempotent : renvoyer le même morceau après une coupure est sans danger)."""
    upload = _video_uploads.get(upload_id)
    if not upload:
        raise HTTPException(status_code=404, detail="Envoi introuvable ou expiré.")
    offset = index * VIDEO_CHUNK_BYTES
    if index < 0 or offset >= upload["size"]:
        raise HTTPException(status_code=400, detail="Morceau invalide.")
    if int(request.headers.get("content-length") or 0) > VIDEO_CHUNK_BYTES:
        raise HTTPException(status_code=413, detail="Morceau trop volumineux.")
    expected = min(VIDEO_CHUNK_BYTES, upload["size"] - offset)
    data = await request.body()
    if len(data) != expected:
        raise HTTPException(status_code=400, detail="Morceau incomplet.")
    await asyncio.to_thread(_write_chunk, upload["path"], offset, data, upload["lock"])
    upload["received"].add(index)
    return JSONResponse(content={"received": len(upload["received"])})


async def _run_video_job(job_id: str, upload: dict, params: dict) -> None:
    job = _video_jobs[job_id]

    def on_stage(stage: str) -> None:
        job["stage"] = stage

    try:
        # Analyses simultanées plafonnées : les suivantes attendent leur tour (statut « queued ») au lieu de saturer le serveur.
        async with _RUNNING_SLOTS:
            job["status"] = "running"
            job["stage"] = "analyzing"
            job["result"] = await _run_video_analysis(
                upload["path"], upload["mime"], params["niche_category"], params["avg_views"],
                params["main_challenge"], params["published"], params["ui_lang"], on_stage,
            )
            job["status"] = "done"
    except HTTPException as exc:
        if exc.status_code >= 500:
            monitoring.capture_message(f"HTTP {exc.status_code}: {str(exc.detail)[:200]}", path="video-job", status=exc.status_code)
        job.update(status="error", code=exc.status_code, detail=exc.detail, **{"error_extra": errors.public_payload(exc.status_code, exc.detail)})
    except Exception as exc:  # une analyse qui plante ne doit jamais laisser l'écran en attente indéfinie
        print(f"[video-job] erreur inattendue: {exc!r}")
        monitoring.capture_exception(exc, task="video-job")
        job.update(status="error", code=500, detail="Erreur interne pendant l'analyse. Réessaie.",
                   error_extra=errors.public_payload(500, "erreur interne"))
    finally:
        # Le fichier est supprimé ; l'entrée reste (quelques octets) pour qu'un renvoi de « finish » retrouve le même job.
        upload["path"].unlink(missing_ok=True)


@app.post("/api/video-upload/{upload_id}/finish", response_class=JSONResponse)
async def video_upload_finish(
    upload_id: str,
    account_avg_views: str = Form(""),
    niche_category: str = Form(""),
    main_challenge: str = Form(""),
    ui_lang: str = Form(DEFAULT_LANG),
    already_published: str = Form(""),
):
    upload = _video_uploads.get(upload_id)
    if not upload:
        raise HTTPException(status_code=404, detail="Envoi introuvable ou expiré.")
    if upload["job_id"]:  # nouvelle tentative du navigateur : même analyse, pas de doublon
        return JSONResponse(content={"job_id": upload["job_id"]})
    total_chunks = -(-upload["size"] // VIDEO_CHUNK_BYTES)
    if len(upload["received"]) != total_chunks:
        raise HTTPException(status_code=400, detail="Envoi incomplet.")
    try:
        avg_views = max(int(float(account_avg_views)), 0) if account_avg_views.strip() else 0
    except ValueError:
        avg_views = 0
    job_id = str(uuid.uuid4())
    _video_jobs[job_id] = {"status": "queued", "stage": "queued", "created": time.time(), "unlock_id": None}
    upload["job_id"] = job_id
    params = {
        "niche_category": niche_category,
        "avg_views": avg_views,
        "main_challenge": main_challenge,
        "published": already_published.strip().lower() == "true",
        "ui_lang": ui_lang,
    }
    task = asyncio.create_task(_run_video_job(job_id, upload, params))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return JSONResponse(content={"job_id": job_id})


@app.get("/api/video-job/{job_id}", response_class=JSONResponse)
async def video_job_status(job_id: str, request: Request):
    """État d'une analyse en cours ; à la fin, le rapport (complet pour un abonné, titres seulement sinon)."""
    job = _video_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Analyse introuvable (le serveur a redémarré). Relance l'analyse.")
    headers = {"Cache-Control": "no-store"}
    if job["status"] in ("queued", "running"):
        return JSONResponse(content={"status": job["status"], "stage": job["stage"]}, headers=headers)
    if job["status"] == "error":
        public = job.get("error_extra") or errors.public_payload(job["code"], job["detail"])
        return JSONResponse(content={"status": "error", "code": job["code"], **public}, headers=headers)
    result = job["result"]
    entitlement = await paywall.get_entitlement(request)
    if not job["unlock_id"]:
        job["unlock_id"] = await asyncio.to_thread(paywall.store_analysis, "video", result)
    if entitlement["subscribed"]:
        if not job.get("charged"):
            job["charged"] = True  # débité UNE fois, même si la page interroge plusieurs fois
            await paywall.charge_credits(request, entitlement, "video")
        # report_id : permet de retrouver ce rapport après une actualisation de la page.
        return JSONResponse(content={"status": "done", "result": {**result, "report_id": job["unlock_id"]}}, headers=headers)
    if paywall.free_report_granted(request, "video", job["unlock_id"]):
        # L'analyse gratuite du visiteur : rapport COMPLET (tout le reste, ensuite, est payant).
        response = JSONResponse(content={"status": "done", "result": {**result, "report_id": job["unlock_id"]}}, headers=headers)
        paywall.mark_free_used(response, request, "video", job["unlock_id"])
        return response
    return JSONResponse(
        content={"status": "done", "result": paywall.build_teaser("video", result, job["unlock_id"])}, headers=headers
    )


class VideoEstimateFeedback(BaseModel):
    analysis_id: str
    verdict: str


@app.post("/api/video-estimate-feedback", response_class=JSONResponse)
async def video_estimate_feedback(body: VideoEstimateFeedback):
    """
    Enregistre la réponse de l'utilisateur (yes / no / roughly) à la
    question "ces estimations sont-elles proches des résultats réels ?".
    Mesure interne uniquement : n'altère pas le rapport déjà affiché. Une
    seule réponse par analyse (la première gagne).
    """
    if body.verdict not in VIDEO_FEEDBACK_VERDICTS:
        raise HTTPException(status_code=422, detail="Réponse invalide.")
    try:
        uuid.UUID(body.analysis_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Identifiant d'analyse invalide.")

    supabase = get_supabase()
    if not supabase:
        raise HTTPException(status_code=503, detail="Stockage indisponible.")

    def _save():
        return (
            supabase.table("video_estimate_feedback")
            .update({"verdict": body.verdict})
            .eq("id", body.analysis_id)
            .is_("verdict", "null")
            .execute()
        )

    try:
        res = await asyncio.to_thread(_save)
    except Exception as exc:
        print(f"[video_estimate_feedback] mise à jour impossible: {exc}")
        raise HTTPException(status_code=503, detail="Stockage indisponible.")
    if not res.data:
        raise HTTPException(status_code=404, detail="Analyse inconnue ou déjà évaluée.")
    return JSONResponse(content={"ok": True})


WORDS_PER_SECOND_FR = 2.5  # débit oral moyen en français, approximatif
MAX_TRANSCRIPT_WORDS = 1000  # limite de longueur pour /api/analyze-transcript (GET, taille d'URL)


def _extract_hook_portion(transcript: str, hook_seconds: float = 3.0) -> str:
    """
    Isole la portion du transcript correspondant approximativement aux
    premières `hook_seconds` secondes parlées, en se basant sur un débit
    oral moyen. Approximation volontairement simple (pas de vrais
    timestamps mot-par-mot) mais bien plus précise que de prendre les 3
    premiers mots ou la première phrase au hasard.
    """
    words = transcript.strip().split()
    n_words = max(1, int(hook_seconds * WORDS_PER_SECOND_FR))
    return " ".join(words[:n_words])


@app.get("/api/analyze-transcript", response_class=JSONResponse)
async def analyze_transcript(
    request: Request,
    transcript: str,
    duration_seconds: float = 0,
    claimed_views: int = 0,
    claimed_likes: int = 0,
    claimed_comments: int = 0,
    claimed_shares: int = 0,
    niche_category: str = "",
    main_challenge: str = "",
    ui_lang: str = DEFAULT_LANG,
):
    """
    Analyse un transcript de vidéo TikTok déjà transcrit (audio → texte
    fait en amont, par ex. via /api/analyze-video-upload ou un pipeline
    externe) : hook réellement isolé par débit de parole (pas une simple
    troncature), rythme mesuré, structure découpée en parties citées
    littéralement, points forts/faibles ancrés dans des extraits réels du
    texte — pour une analyse concordante avec le contenu réel de la
    vidéo plutôt qu'un résultat vague et générique.

    Sert aussi bien pour la propre vidéo de l'utilisateur que pour celle
    d'un créateur qui l'inspire, téléchargée légalement par l'utilisateur
    lui-même (jamais par scraping/lien direct — voir la politique du
    projet). Les stats (claimed_*) sont déclarées manuellement par
    l'utilisateur (visibles par lui sur TikTok) : aucune API ne permet de
    les récupérer automatiquement pour une vidéo hors du compte connecté.

    `niche_category`/`main_challenge` viennent du mini-questionnaire
    d'onboarding de la page "Analyser le script" (même structure que
    "Analyser la vidéo") : oriente l'angle des instructions données,
    sans jamais inventer de statistique.
    """
    entitlement = await paywall.require_credits(request, "transcript")
    await _guard_ai(request)
    if not ANTHROPIC_API_KEY:
        raise HTTPException(status_code=500, detail="ANTHROPIC_API_KEY manquant dans .env")
    if not transcript or not transcript.strip():
        raise HTTPException(status_code=422, detail="Le transcript ne peut pas être vide.")

    word_count = len(transcript.split())
    if word_count > MAX_TRANSCRIPT_WORDS:
        raise HTTPException(
            status_code=422,
            detail=f"Le script est trop long ({word_count} mots). Limite actuelle : {MAX_TRANSCRIPT_WORDS} mots.",
        )

    hook_portion = _extract_hook_portion(transcript)
    estimated_duration = duration_seconds or round(word_count / WORDS_PER_SECOND_FR, 1)
    words_per_second_actual = (
        round(word_count / duration_seconds, 2) if duration_seconds > 0 else None
    )

    has_stats = claimed_views > 0
    if has_stats:
        engagement_rate = round(
            (claimed_likes + claimed_comments + claimed_shares) / claimed_views * 100, 2
        )
        is_viral = claimed_views >= VIRAL_VIEW_THRESHOLD
        stats_block = f"""
Statistiques réelles déclarées par l'utilisateur (visibles par lui sur TikTok) :
- Vues : {claimed_views}
- Likes : {claimed_likes}, Commentaires : {claimed_comments}, Partages : {claimed_shares}
- Taux d'engagement calculé : {engagement_rate}%
- Statut viral (seuil {VIRAL_VIEW_THRESHOLD} vues) : {"OUI, cette vidéo EST virale" if is_viral else "NON, cette vidéo n'a PAS dépassé le seuil viral"}

Base ton "score de viralité" et ton diagnostic sur CES VRAIS CHIFFRES,
pas sur une estimation abstraite. Si la vidéo n'est pas virale malgré un
bon transcript apparent, dis-le honnêtement et cherche pourquoi dans le
texte (décalage entre qualité perçue du script et performance réelle)."""
    else:
        stats_block = """
Aucune statistique réelle fournie. Le "score de viralité" que tu donnes
est donc une ESTIMATION basée uniquement sur la structure du transcript
— précise-le explicitement dans le résumé, ne fais pas comme si
c'était un fait vérifié."""

    challenge_text = {
        "followers": "L'utilisateur dit que son plus gros défi est de gagner des ABONNÉS : oriente tes instructions vers ce qui donne envie de suivre le compte (personnalité, régularité, promesse de contenu à venir).",
        "engagement": "L'utilisateur dit que son plus gros défi est l'ENGAGEMENT (likes/commentaires) : oriente tes instructions vers ce qui pousse à réagir ou commenter (question ouverte, avis tranché, appel à réagir).",
        "reach": "L'utilisateur dit que son plus gros défi est la PORTÉE/les VUES : oriente tes instructions vers ce qui retient dès la première seconde et jusqu'au bout (accroche, rythme).",
    }.get(main_challenge, "Défi principal non précisé — reste équilibré entre accroche, rétention et appel à l'action.")

    prompt = f"""DONNÉES DISPONIBLES :
- Transcript complet ({word_count} mots, durée {"réelle" if duration_seconds else "estimée"} ~{estimated_duration}s) :
"{transcript}"

- Portion correspondant approximativement aux 3 premières secondes parlées
  (calculée à partir du débit oral, PAS une simple troncature arbitraire) :
"{hook_portion}"

{f"- Débit réel mesuré : {words_per_second_actual} mots/seconde (moyenne naturelle en français : ~2.5)" if words_per_second_actual else ""}
Niche du script : {niche_category or "non précisée"}
{challenge_text}
{stats_block}

MÉTHODE D'ANALYSE (obligatoire, avant de répondre) :
1. Analyse la portion "hook" isolée ci-dessus EN T'APPUYANT sur les
   "TYPES D'ACCROCHES RÉELLES" du guide de style ci-dessus (distillées
   d'un corpus de 84 scripts de créateurs réels) : identifie EN INTERNE
   laquelle de ces mécaniques s'en rapproche le plus (cadrage négatif,
   miroir, insider, contraste/retournement...), mais décris-la dans ta
   réponse en mots simples, jamais avec un nom technique de catégorie —
   pose-t-elle une question, une promesse, une tension immédiate ? Ou
   démarre-t-elle par une mise en contexte lente (signe fréquent de
   perte d'audience dans les 3 premières secondes) ?
2. Analyse le RYTHME global : le débit mesuré (si disponible) est-il
   rapide (>3 mots/s, signe de dynamisme) ou lent (<2 mots/s, risque de
   décrochage) ? Y a-t-il des variations de rythme dans le texte
   (phrases courtes qui cassent le débit = respiration/emphase probable) ?
3. Découpe la STRUCTURE en 2-4 parties logiques du transcript (ex: hook
   / mise en tension / résolution / appel à l'action) en citant à quel
   endroit du texte chaque partie commence.
4. Chaque point fort/faible doit citer un EXTRAIT LITTÉRAL du transcript
   (entre guillemets), jamais une généralité du type "bon rythme".

RAPPEL IMPORTANT : vouvoiement obligatoire ("vous", "votre", "vos" —
jamais "tu"/"ton"/"tes", voir TON À ADOPTER du guide de style), niveau
CM2 (phrases courtes, mots simples). Un chiffre réel déclaré peut
apparaître (règle d'or n°2, il prouve une vraie réussite ou une vraie
contre-performance) mais reste précis, jamais une liste de statistiques
brutes.

Réponds avec un objet JSON (pas de markdown, pas de balises de code),
dans la langue précisée au tout début de tes instructions, avec
exactement ces champs :
{{
  "virality_score": nombre entre 0 et 100 (basé sur les vraies stats si fournies, sinon estimation clairement signalée dans le résumé),
  "hook_analysis": "2-3 phrases analysant PRÉCISÉMENT la portion hook citée ci-dessus, avec un extrait entre guillemets, décrivant la mécanique en mots simples (jamais le nom technique de la catégorie)",
  "rhythm_analysis": "2-3 phrases sur le rythme/débit, citant le chiffre mots/seconde si disponible",
  "structure_breakdown": ["liste de 2-4 parties identifiées, chacune avec l'extrait qui la démarre entre guillemets"],
  "strengths": ["2-3 points forts, CHACUN avec un extrait littéral entre guillemets"],
  "weaknesses": ["2-3 instructions à l'impératif ('Arrêtez de...', 'Commencez par...'), CHACUNE justifiée par un extrait littéral entre guillemets ou un passage manquant identifié"],
  "why_it_worked_or_not": "3-4 phrases d'explication causale, reliant les stats réelles (si fournies) aux éléments concrets du transcript"
}}"""

    response = None
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": ANTHROPIC_API_KEY,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": "claude-sonnet-5",
                    "max_tokens": 2000,
                    "output_config": {"effort": "low"},
                    "messages": _cached_messages(prompt, ui_lang),
                },
            )
    except httpx.HTTPError:
        raise HTTPException(status_code=502, detail="Erreur réseau vers l'API Anthropic.")

    if response.status_code != 200:
        raise HTTPException(
            status_code=502,
            detail=f"Erreur API Anthropic: {response.status_code} {response.text}",
        )

    raw_text = _extract_text_block(response.json())
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()

    try:
        analysis = json.loads(cleaned)
    except json.JSONDecodeError:
        raise HTTPException(status_code=502, detail="Réponse IA invalide, impossible de l'analyser.")

    await paywall.charge_credits(request, entitlement, "transcript")
    return JSONResponse(content=analysis)


SCRIPT_WORDS_PER_SECOND = 2.5  # débit oral moyen
SCRIPT_MIN_SECONDS = 5
SCRIPT_MAX_SECONDS = 120  # une vidéo écrite ici ne dépasse jamais 2 minutes
SCRIPT_TONES = {
    "direct": "direct et franc : va droit au but, phrases courtes, aucun blabla",
    "funny": "drôle et léger : humour naturel, autodérision, jamais lourd",
    "educational": "pédagogue : explique simplement, étape par étape, avec un exemple concret",
    "emotional": "émotion et authenticité : sincère, personnel, qui touche",
    "storytelling": "storytelling : raconte une courte histoire avec une tension et un dénouement",
}
MAX_SCRIPT_TOPIC_CHARS = 400


def _clean_text(value, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _clean_script(raw) -> dict | None:
    """Garde uniquement les champs attendus (texte borné) : jamais une réponse brute de l'IA envoyée au client."""
    if not isinstance(raw, dict):
        return None
    scenes = []
    for item in (raw.get("scenes") or [])[:8]:
        if not isinstance(item, dict):
            continue
        say = _clean_text(item.get("say"), 600)
        if not say:
            continue
        scenes.append({
            "label": _clean_text(item.get("label"), 60),
            "time": _clean_text(item.get("time"), 20),
            "say": say,
            "show": _clean_text(item.get("show"), 300),
            "on_screen": _clean_text(item.get("on_screen"), 120),
        })
    hook = _clean_text(raw.get("hook"), 300)
    full = str(raw.get("full_script") or "").strip()[:3000] or " ".join(sc["say"] for sc in scenes)
    if not (hook and scenes and full):
        return None
    return {
        "title": _clean_text(raw.get("title"), 120),
        "hook": hook,
        "scenes": scenes,
        "full_script": full,
        "caption": _clean_text(raw.get("caption"), 300),
        "hashtags": [h for h in (_clean_text(x, 40).lstrip("#").replace(" ", "") for x in (raw.get("hashtags") or [])[:10]) if h],
        "tips": [t for t in (_clean_text(x, 250) for x in (raw.get("tips") or [])[:4]) if t],
    }


@app.get("/api/ai-check", response_class=JSONResponse)
async def ai_check(request: Request):
    """
    Diagnostic (abonnés) : un appel minimal à l'IA de texte pour savoir pourquoi « fonctionnalité indisponible » s'affiche
    (clé absente, clé refusée, crédit épuisé, modèle inconnu, service saturé…). Ne renvoie que le code HTTP et le type
    d'erreur : jamais la clé ni le détail brut.
    """
    await paywall.require_subscription(request)
    ratelimit.check(request, "ai-check", 20)
    tiktok = {"client_key": bool(TIKTOK_CLIENT_KEY), "client_secret": bool(TIKTOK_CLIENT_SECRET), "redirect_uri": bool(TIKTOK_REDIRECT_URI)}
    database: dict = {"configured": get_supabase() is not None}
    if database["configured"]:
        try:
            await asyncio.to_thread(lambda: get_supabase().table("pending_states").select("state").limit(1).execute())
            database["ok"] = True
        except Exception as exc:
            database["ok"] = False
            database["error"] = type(exc).__name__
            code = getattr(exc, "code", None)
            if code:
                database["code"] = str(code)[:30]
    gemini: dict = {"key": bool(GEMINI_API_KEY), "model": GEMINI_MODEL}
    if GEMINI_API_KEY:
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                probe = await client.post(
                    f"{GEMINI_API_BASE}/v1beta/models/{GEMINI_MODEL}:generateContent", headers=_gemini_headers(),
                    json={"contents": [{"role": "user", "parts": [{"text": "ok"}]}], "generationConfig": {"maxOutputTokens": 5}})
            gemini["http"] = probe.status_code
            if probe.status_code != 200:
                try:
                    err = (probe.json() or {}).get("error") or {}
                    gemini["status"] = str(err.get("status") or "")[:40]
                except Exception:
                    pass
        except httpx.HTTPError as exc:
            gemini["network"] = type(exc).__name__
    if not ANTHROPIC_API_KEY:
        return JSONResponse(content={"tiktok": tiktok, "database": database, "gemini": gemini, "anthropic": {"key": False}}, headers={"Cache-Control": "no-store"})
    result: dict = {"key": True, "model": "claude-sonnet-5"}
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={"model": "claude-sonnet-5", "max_tokens": 5, "messages": [{"role": "user", "content": "ok"}]},
            )
        result["http"] = response.status_code
        if response.status_code != 200:
            try:
                err = (response.json() or {}).get("error") or {}
                result["type"] = str(err.get("type") or "")[:60]
                message = str(err.get("message") or "").lower()
                # Raisons connues, résumées en un mot (aucun texte brut renvoyé)
                for needle, slug in (("credit balance", "credit-balance-too-low"), ("api key", "api-key-problem"),
                                     ("model", "model-problem"), ("overloaded", "overloaded"), ("rate", "rate-limit")):
                    if needle in message:
                        result["reason"] = slug
                        break
            except Exception:
                pass
    except httpx.HTTPError as exc:
        result["network"] = type(exc).__name__
    return JSONResponse(content={"tiktok": tiktok, "database": database, "gemini": gemini, "anthropic": result}, headers={"Cache-Control": "no-store"})


def _json_from_text(raw: str):
    """Extrait l'objet JSON d'une réponse d'IA (avec ou sans balises de code)."""
    cleaned = (raw or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]
        cleaned = cleaned.strip()
    return json.loads(cleaned)


async def _script_via_gemini(prompt: str, clean=None, temperature: float = 0.8) -> dict | None:
    """Script écrit par Gemini (même clé que l'analyse de vidéo). None si la clé manque ou si l'appel échoue."""
    if not GEMINI_API_KEY:
        return None
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": temperature, "maxOutputTokens": 4000, "responseMimeType": "application/json"},
    }
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            for attempt in range(3):
                response = await client.post(
                    f"{GEMINI_API_BASE}/v1beta/models/{GEMINI_MODEL}:generateContent", headers=_gemini_headers(), json=body)
                if response.status_code not in (429, 500, 503, 504) or attempt == 2:
                    break
                await asyncio.sleep(3 * (attempt + 1))
        if response.status_code != 200:
            print(f"[script] Gemini {response.status_code}: {response.text[:200]}")
            return None
        data = response.json()
        candidates = data.get("candidates") or []
        parts = (candidates[0].get("content", {}).get("parts") if candidates else None) or []
        raw = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        return (clean or _clean_script)(_json_from_text(raw))
    except (httpx.HTTPError, ValueError, KeyError, IndexError) as exc:
        print(f"[script] Gemini a échoué : {exc!r}")
        return None


async def _script_via_anthropic(prompt: str, clean=None, temperature: float = 0.8) -> dict | None:
    if not ANTHROPIC_API_KEY:
        return None
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
                json={"model": "claude-sonnet-5", "max_tokens": 2500, "output_config": {"effort": "low"},
                      "messages": [{"role": "user", "content": prompt}]},
            )
        if response.status_code != 200:
            print(f"[script] Anthropic {response.status_code}: {response.text[:200]}")
            return None
        return (clean or _clean_script)(_json_from_text(_extract_text_block(response.json())))
    except (httpx.HTTPError, ValueError, KeyError, IndexError) as exc:
        print(f"[script] Anthropic a échoué : {exc!r}")
        return None


async def _generate_script_json(prompt: str, clean=None, temperature: float = 0.8) -> dict:
    """
    Écrit le script avec le premier fournisseur d'IA disponible : Gemini d'abord (clé déjà utilisée pour l'analyse de
    vidéo), puis Anthropic en secours. SCRIPT_AI=anthropic inverse l'ordre. Erreur claire si aucun ne répond.
    """
    order = [_script_via_gemini, _script_via_anthropic]
    if os.getenv("SCRIPT_AI", "").strip().lower() == "anthropic":
        order.reverse()
    if not (GEMINI_API_KEY or ANTHROPIC_API_KEY):
        raise HTTPException(status_code=500, detail="GEMINI_API_KEY manquant dans .env")
    for provider in order:
        script = await provider(prompt, clean, temperature)
        if script:
            return script
    raise HTTPException(status_code=502, detail="Erreur API IA: aucun service n'a pu écrire le script.")


@app.get("/api/write-script", response_class=JSONResponse)
async def write_script(
    request: Request,
    topic: str,
    duration: int = 30,
    tone: str = "",
    niche_category: str = "",
    ui_lang: str = DEFAULT_LANG,
):
    """
    Rédige le script d'une vidéo TikTok à partir de l'idée de l'utilisateur : accroche, scènes minutées (ce qu'on dit,
    ce qu'on montre, texte à l'écran), texte complet à lire, description, hashtags et conseils de tournage.
    L'onglet « Script » sert maintenant à écrire (l'analyse d'une vidéo existe déjà à part).
    """
    entitlement = await paywall.require_credits(request, "script")
    await _guard_ai(request)
    topic = _clean_text(topic, MAX_SCRIPT_TOPIC_CHARS)
    if not topic:
        raise HTTPException(status_code=422, detail="Décris l'idée de la vidéo avant d'écrire le script.")
    duration = max(SCRIPT_MIN_SECONDS, min(SCRIPT_MAX_SECONDS, duration))  # durée libre, 2 minutes au maximum
    words = round(duration * SCRIPT_WORDS_PER_SECOND)
    tone_text = SCRIPT_TONES.get(tone, "naturel et simple, comme si tu parlais à un ami")
    lang = ui_lang if ui_lang in SUPPORTED_LANGS else DEFAULT_LANG
    lang_instruction = "EN FRANÇAIS" if lang == "fr" else f'dans la langue de code ISO 639-1 "{lang}"'
    niche = niche_category if niche_category in NICHE_CATEGORIES else ""

    prompt = f"""Tu es un scénariste TikTok senior : tu écris des scripts de vidéos courtes qui retiennent dès la première
seconde et que le créateur peut tourner tout de suite, sans retouche.

IDÉE DE LA VIDÉO : "{topic}"
Niche : {niche or "non précisée"}
Durée visée : {duration} secondes (environ {words} mots à dire en tout, débit oral naturel).
Ton demandé : {tone_text}.

RÈGLES D'ÉCRITURE :
- Accroche (les 3 premières secondes) : une phrase courte qui dit de quoi ça parle ET pourquoi rester (curiosité,
  promesse, tension, contraste). Jamais un simple résumé du sujet ni « Salut tout le monde ».
- Le texte est fait pour être DIT À VOIX HAUTE : phrases courtes, mots simples, rythme vivant, aucun jargon.
- Chaque scène a un rôle clair (accroche, développement, point clé, conclusion avec appel à l'action) et suit le fil
  de l'idée : n'invente aucun chiffre, aucune statistique, aucune citation, aucun fait que tu ne peux pas garantir.
- L'appel à l'action découle du sujet précis (poser une question, inviter à commenter son avis, à enregistrer la vidéo…),
  jamais un « like et abonne-toi » générique.
- Pour chaque scène : ce qu'on DIT, ce qu'on MONTRE (plan, geste, décor, rythme de montage) et, si utile, un TEXTE COURT
  À L'ÉCRAN (5 mots maximum).
- Le total des textes à dire fait environ {words} mots (marge de 20 %).

Réponds avec un objet JSON (pas de markdown, pas de balises de code), RÉDIGÉ {lang_instruction}, avec exactement ces champs :
{{
  "title": "titre court de la vidéo (60 caractères max)",
  "hook": "l'accroche, telle qu'elle sera dite",
  "scenes": [
    {{"label": "rôle de la scène (accroche, développement, conclusion…)", "time": "0-3 s", "say": "ce qui est dit", "show": "ce qu'on voit à l'image", "on_screen": "texte à l'écran ou chaîne vide"}}
  ],
  "full_script": "le texte complet à lire d'une traite (tous les « say » bout à bout, sans indications de scène)",
  "caption": "description TikTok suggérée (1 à 2 phrases)",
  "hashtags": ["5 à 8 hashtags pertinents, sans le symbole #"],
  "tips": ["1 à 3 conseils courts de tournage ou de montage propres à CE script"]
}}"""

    script = await _generate_script_json(prompt)
    await paywall.charge_credits(request, entitlement, "script")
    return JSONResponse(content=script)

def _spoken_words(text: str) -> int:
    """Nombre de mots réellement dits (les textes d'écran entre crochets ne comptent pas)."""
    return len(re.sub(r"\[[^\]]*\]", " ", text or "").split())


def _clean_improved_script(raw) -> dict | None:
    """Ne garde que le texte du script corrigé (paragraphes conservés), jamais une réponse brute de l'IA."""
    if not isinstance(raw, dict):
        return None
    text = str(raw.get("improved_script") or "")
    lines = [" ".join(line.split()) for line in text.splitlines()]
    cleaned = "\n".join(line for line in lines if line)[:3500]
    return {"improved_script": cleaned} if cleaned else None


def _improve_script_prompt(report: dict, lang: str, target_words: int, retry_note: str = "") -> str:
    """
    Consigne de CORRECTION du script d'une vidéo analysée : le texte dit dans la vidéo est repris tel quel, seuls les
    défauts relevés par le rapport (accroche, points faibles, appel à l'action…) sont corrigés, sans changer la longueur.
    """
    def lines(values, limit=6):
        return "\n".join(f"- {_clean_text(v, 300)}" for v in (values or [])[:limit] if _clean_text(v, 300)) or "- (rien)"

    spoken = str(report.get("spoken_script") or "").strip()[:3000]
    low, high = round(target_words * 0.9), round(target_words * 1.1)
    steps = []
    for item in (report.get("timeline") or [])[:3]:
        if isinstance(item, dict) and item.get("verdict") != "strong":
            steps.append(f"- {_clean_text(item.get('phase'), 20)} ({_clean_text(item.get('moment'), 40)}) : "
                         f"{_clean_text(item.get('what_happens'), 200)} → {_clean_text(item.get('advice'), 200)}")
    cats = []
    for key, entry in (report.get("category_scores") or {}).items():
        if isinstance(entry, dict) and isinstance(entry.get("score"), (int, float)) and entry["score"] < 70:
            cats.append(f"- {key} ({entry['score']}/100) : {_clean_text(entry.get('comment'), 250)} Conseil : {_clean_text(entry.get('tip'), 200)}")
    policy = report.get("policy_check") or {}
    policy_text = ""
    if isinstance(policy, dict) and policy.get("status") == "risk":
        policy_text = "\nPROBLÈMES DE CONFORMITÉ À SUPPRIMER DU SCRIPT :\n" + lines(policy.get("issues"), 4)
    hook_excerpt = _clean_text(report.get("hook_excerpt"), 300)
    lang_instruction = "EN FRANÇAIS" if lang == "fr" else f'dans la langue de code ISO 639-1 "{lang}"'

    return f"""Tu es un script doctor TikTok. Tu reçois le SCRIPT d'une vidéo (le texte réellement dit) et le RAPPORT d'analyse
de cette vidéo. Ta mission : rendre le script CORRIGÉ, c'est-à-dire le même script dans lequel tu as réparé les défauts
relevés par le rapport. Ce n'est PAS un nouveau script : c'est le script d'origine, corrigé.

SCRIPT D'ORIGINE ({target_words} mots environ) :
\"\"\"{spoken}\"\"\"

Accroche actuelle (premières secondes) : "{hook_excerpt or "aucune accroche identifiable"}"

DÉFAUTS RELEVÉS PAR LE RAPPORT (à corriger) :
Points faibles :
{lines(report.get("weaknesses"))}
Plan d'action recommandé :
{lines(report.get("action_plan"))}
Passages jugés à améliorer dans le déroulé :
{chr(10).join(steps) or "- (aucun)"}
Catégories à renforcer :
{chr(10).join(cats) or "- (aucune)"}{policy_text}

Accroches proposées par le rapport (inspire-toi-en pour la nouvelle accroche, ou fais mieux) :
{lines(report.get("hook_rewrites"), 3)}

Points forts à NE PAS toucher :
{lines(report.get("strengths"))}

RÈGLES :
- Garde le sujet, les idées, les informations, l'ordre général, la voix et la façon de s'adresser au public (tutoiement ou
  vouvoiement) du script d'origine. Garde MOT POUR MOT tout ce qui est bon.
- Ne change QUE ce que les défauts du rapport demandent : la nouvelle accroche (si elle est faible), les passages faibles, la
  fin / l'appel à l'action (si le rapport le pointe), et toute formulation signalée par le rapport.
- LONGUEUR : le script corrigé fait environ {target_words} mots (entre {low} et {high} mots). Ne le rallonge pas, ne le raccourcis
  pas : chaque ajout est compensé par une coupe.
- Le texte est fait pour être DIT À VOIX HAUTE : phrases courtes, mots simples. Uniquement le texte à dire : pas de titre,
  pas de scènes, pas d'indications de tournage, pas de texte entre crochets, pas de commentaires.
- N'invente aucun chiffre, aucune statistique, aucun fait absent du script d'origine.
{retry_note}
Réponds avec un objet JSON (pas de markdown), RÉDIGÉ {lang_instruction}, avec exactement ce champ :
{{"improved_script": "le script corrigé, à lire d'une traite (sauts de ligne autorisés entre les paragraphes)"}}"""


@app.get("/api/improve-script", response_class=JSONResponse)
async def improve_script(request: Request, report_id: str, ui_lang: str = DEFAULT_LANG):
    """
    « Améliorer mon script » (rapport d'une vidéo) : renvoie le script de la vidéo analysée, CORRIGÉ des défauts relevés
    par le rapport, avec à peu près la même longueur que l'original. Le rapport complet est relu côté serveur (jamais
    envoyé par le navigateur) : abonnés uniquement.
    """
    entitlement = await paywall.require_credits(request, "improve")
    await _guard_ai(request)
    stored = await asyncio.to_thread(paywall.load_analysis, report_id)
    if not stored or stored.get("kind") != "video" or not isinstance(stored.get("payload"), dict):
        raise HTTPException(status_code=404, detail="Rapport introuvable ou expiré.")
    report = stored["payload"]
    target = _spoken_words(report.get("spoken_script"))
    if target < 8:
        raise HTTPException(status_code=422, detail="Ce rapport ne contient pas le script de la vidéo (vidéo sans paroles ou analyse trop ancienne) : relancez l'analyse.")
    lang = ui_lang if ui_lang in SUPPORTED_LANGS else DEFAULT_LANG

    # Deux essais au plus : si la longueur s'écarte de plus de 25 % de l'original, on redemande en le rappelant à l'IA.
    best, best_gap, note = None, None, ""
    for _attempt in range(2):
        result = await _generate_script_json(_improve_script_prompt(report, lang, target, note), _clean_improved_script, 0.5)
        words = _spoken_words(result["improved_script"])
        gap = abs(words - target) / target
        if best is None or gap < best_gap:
            best, best_gap = result, gap
        if gap <= 0.25:
            break
        note = (f"\nATTENTION : ta version précédente faisait {words} mots alors qu'il en faut environ {target}. "
                f"Recommence en visant {target} mots.\n")
    await paywall.charge_credits(request, entitlement, "improve")
    return JSONResponse(content=best, headers={"Cache-Control": "no-store"})

