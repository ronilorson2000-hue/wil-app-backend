"""
Abonnement web via Whop : identité (« Se connecter avec Whop », OAuth 2.1 + PKCE),
vérification de l'abonnement (API memberships de Whop), rapports verrouillés
côté serveur et quotas d'essai gratuits.

Principes :
- Rien n'est verrouillé tant que PAYWALL_ENABLED n'est pas activé (variable d'env),
  pour ne jamais enfermer les utilisateurs avant que Whop soit configuré.
- Le contenu verrouillé n'est JAMAIS envoyé au navigateur : un rapport d'analyse est
  conservé côté serveur ; un non-abonné ne reçoit que les titres des sections
  (« teaser »). Griser le texte côté page ne suffirait pas, le JSON serait lisible.
- L'identité vit dans un cookie signé HttpOnly (id Whop + e-mail) ; l'état d'abonnement
  est relu auprès de Whop (cache mémoire de 2 minutes), jamais fait confiance au client.

Variables d'environnement (voir aussi supabase/schema.sql pour analysis_results) :
  PAYWALL_ENABLED, SESSION_SECRET, SITE_URL,
  WHOP_CLIENT_ID (app_...), WHOP_CLIENT_SECRET (optionnel), WHOP_API_KEY,
  WHOP_COMPANY_ID (biz_...), WHOP_PRODUCT_ID (optionnel), WHOP_CHECKOUT_URL,
  WHOP_PLAN_IDS (plan_... payants, séparés par des virgules : exclut les accès gratuits).
"""

import asyncio
import base64
import re
import hashlib
import hmac
import json
import os
import secrets
import time
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app import credits, currency, darkpage, errors, geo_pricing, plans, ratelimit, stats
from app.db import get_supabase
from app.translations import DEFAULT_LANG, SUPPORTED_LANGS, t

router = APIRouter()

AUTH_COOKIE = "wil_auth"
OAUTH_COOKIE = "wil_oauth"
FREE_COOKIE = "wil_free"
RETURN_COOKIE = "wil_return"
BUYER_COOKIE = "wil_buyer"
AUTH_TTL_SECONDS = 30 * 24 * 3600
OAUTH_TTL_SECONDS = 10 * 60
FREE_TTL_SECONDS = 365 * 24 * 3600
ENTITLEMENT_CACHE_SECONDS = 120
ACTIVE_STATUSES = ("active", "trialing", "canceling")
FREE_LIMITS = {"video": 1, "account": 1}  # types d'analyse suivis dans le cookie d'essai (le plafond est FREE_TOTAL ci-dessous)
FREE_TOTAL = plans.FREE_MONTHLY_DEFAULT  # analyses gratuites PAR MOIS, vidéo OU compte TikTok (réglable : FREE_ANALYSES_TOTAL)


APP_TOKEN_HEADER = "x-wil-app-token"
APP_TOKEN_TTL_SECONDS = 365 * 24 * 3600


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def _free_per_day() -> int:
    try:
        return max(1, int(os.getenv("FREE_ANALYSES_PER_DAY", "5")))
    except ValueError:
        return 5

WHOP_AUTHORIZE_URL = "https://api.whop.com/oauth/authorize"
WHOP_TOKEN_URL = "https://api.whop.com/oauth/token"
WHOP_USERINFO_URL = "https://api.whop.com/oauth/userinfo"
WHOP_MEMBERSHIPS_URL = "https://api.whop.com/api/v1/memberships"
WHOP_CHECKOUT_CONFIG_URL = "https://api.whop.com/api/v1/checkout_configurations"
WHOP_PAYMENTS_URL = "https://api.whop.com/api/v1/payments"

# Paiements confirmés PAR WHOP (webhook signé), instantanément : l'API de liste de Whop peut mettre plusieurs
# minutes à refléter un paiement, le webhook, lui, arrive en quelques secondes.
WEBHOOK_TOLERANCE_SECONDS = 300
BRIDGE_SECONDS = 24 * 3600  # un paiement confirmé par webhook compte comme abonnement le temps que l'API le reflète
_known_configs: dict[str, str] = {}      # id du lien de paiement créé par NOS soins -> notre référence
_grants_by_ref: dict[str, dict] = {}
_grants_by_config: dict[str, dict] = {}
_grants_by_user: dict[str, float] = {}   # id Whop -> instant de la confirmation
_last_webhook: dict = {}                  # dernier message reçu (type et NOMS des champs seulement, jamais de données personnelles)

_fallback_secret = secrets.token_urlsafe(32)
_secret_warned = False
_entitlement_cache: dict[str, tuple[float, bool, str | None]] = {}
_analysis_memory: dict[str, dict] = {}


def _env(name: str) -> str:
    """Variable d'environnement sans espaces ni retours à la ligne autour (fréquents quand on colle une clé)."""
    return os.getenv(name, "").strip()


def geo_checkout_ready() -> bool:
    """
    Paiement au prix du pays : le serveur crée lui-même le plan Whop au bon montant (plan « en ligne » du lien de
    paiement). Il faut pour cela la clé d'API, l'entreprise ET le produit Whop ; sinon on reste sur les liens fixes
    (WHOP_CHECKOUT_URL...), dont le prix est celui du plan créé à la main dans Whop.
    """
    return bool(_env("WHOP_API_KEY") and _env("WHOP_COMPANY_ID") and _env("WHOP_PRODUCT_ID"))


def _mobile_login_offered() -> bool:
    from app import login_code
    return login_code.enabled()


def _mobile_money_offered() -> bool:
    from app import saspay
    return saspay.available_for(geo_pricing.current_country())


def plan_prices() -> dict:
    """
    Forfaits et prix affichés (réglables sans toucher au code : voir app/plans.py), au palier du pays du visiteur.
    La facturation se fait toujours en euros.
    """
    geo = geo_checkout_ready()
    tier = geo_pricing.tier_for(geo_pricing.current_country())
    mobile = _mobile_money_offered()
    local = currency.for_country(geo_pricing.current_country()) if mobile else None  # monnaie du pays (sinon euros)
    return {
        "levels": plans.catalog(tier, local),
        "currency": local or "EUR",
        "savePct": plans.yearly_discount_pct(),
        "tier": tier,  # 1 = tarif plein ; 2 à 4 = prix adapté au pays (un message l'indique au visiteur)
        "sellable": geo or mobile,
        "mobile": mobile,  # pays couverts par SasPay (franc CFA, Nigeria, Ghana, Kenya...) : « mobile money » d'abord, carte en dessous
        "mobileLogin": mobile and _mobile_login_offered(),  # connexion par code reçu par e-mail
    }


def paywall_enabled() -> bool:
    return os.getenv("PAYWALL_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")


def _site_url() -> str:
    return os.getenv("SITE_URL", "https://wilapp.tech").rstrip("/")


def _secret() -> bytes:
    global _secret_warned
    value = os.getenv("SESSION_SECRET", "")
    if value:
        return value.encode()
    if not _secret_warned:
        print("[paywall] SESSION_SECRET manquant : secret éphémère (les connexions sautent à chaque redémarrage)")
        _secret_warned = True
    return _fallback_secret.encode()


def _is_https() -> bool:
    return _site_url().startswith("https://")


# ----------------------------------------------------------------- cookies signés
def _sign(payload: dict) -> str:
    raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
    sig = hmac.new(_secret(), raw.encode(), hashlib.sha256).hexdigest()
    return f"{raw}.{sig}"


def _unsign(token: str | None) -> dict | None:
    if not token or "." not in token:
        return None
    raw, sig = token.rsplit(".", 1)
    expected = hmac.new(_secret(), raw.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or payload.get("exp", 0) < time.time():
        return None
    return payload


def _set_cookie(response, name: str, payload: dict, ttl: int) -> None:
    payload = {**payload, "exp": int(time.time()) + ttl}
    response.set_cookie(name, _sign(payload), max_age=ttl, httponly=True, samesite="lax", secure=_is_https())


def read_auth(request: Request) -> dict | None:
    auth = _unsign(request.cookies.get(AUTH_COOKIE))
    return auth if auth and auth.get("uid") else None


def safe_return_path(path: str | None, default: str = "/app") -> str:
    """Chemin interne uniquement (jamais une URL externe)."""
    if path and path.startswith("/") and not path.startswith("//") and "\\" not in path and "\n" not in path:
        return path
    return default


# ----------------------------------------------------------------- abonnement (Whop)
def _diag_slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:80]


WHOP_PLANS_URL = "https://api.whop.com/api/v1/plans"
_plan_paid_cache: dict[str, bool] = {}


def _any_price_positive(plan: dict) -> bool | None:
    """Vrai/faux si le plan indique ses prix (un plan gratuit n'en a pas), None si l'information manque."""
    known = [plan[f] for f in ("initial_price", "renewal_price") if isinstance(plan.get(f), (int, float))]
    return any(price > 0 for price in known) if known else None


async def _plan_counts_as_paid(plan: dict, allowed: set[str]) -> bool:
    """
    Un abonnement compte-t-il comme payant ? Sans liste de plans (WHOP_PLAN_IDS) : oui. Avec liste : seulement
    les plans listés, SAUF avec le paiement au prix du pays, où chaque palier est un plan créé par le serveur
    (identifiant inconnu d'avance) : on le reconnaît alors à son prix (> 0), pour qu'un accès gratuit ne compte pas.
    """
    if not allowed:
        return True
    plan_id = plan.get("id")
    if plan_id in allowed:
        return True
    if not geo_checkout_ready():
        return False
    if not plan_id:
        # Whop n'indique pas toujours le plan dans la liste des abonnements (plan « en ligne » créé par ce serveur) : le produit
        # (le nôtre) et l'état « actif » sont déjà vérifiés ; sans prix à contrôler, on ne bloque pas un client qui a payé.
        paid = _any_price_positive(plan)
        return True if paid is None else paid
    paid = _any_price_positive(plan)
    if paid is None:
        paid = _plan_paid_cache.get(plan_id)
    if paid is None:
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get(f"{WHOP_PLANS_URL}/{plan_id}", headers=_whop_headers())
            if response.status_code == 200:
                paid = _any_price_positive(response.json())
        except Exception as exc:
            print(f"[paywall] lecture du plan impossible : {exc!r}")
        if paid is None:
            # Impossible de savoir : on ne bloque pas un client qui a peut-être payé (le produit est déjà filtré).
            return True
        _plan_paid_cache[plan_id] = paid
    return paid


async def _whop_membership_call(user_id: str) -> tuple[bool, str | None, dict]:
    """
    Interroge Whop : ce compte a-t-il un abonnement valide ?
    Renvoie (actif, lien de gestion, diagnostic). Le diagnostic ({"http", "error"}) sert à /api/me?check=1.
    """
    api_key = _env("WHOP_API_KEY")
    if not api_key:
        print("[paywall] WHOP_API_KEY manquant : personne n'est considéré comme abonné")
        return False, None, {"http": None, "error": "api-key-missing"}
    params: dict = {"user_ids": [user_id], "statuses": list(ACTIVE_STATUSES), "first": 100}
    if _env("WHOP_COMPANY_ID"):
        params["account_id"] = _env("WHOP_COMPANY_ID")
    if _env("WHOP_PRODUCT_ID"):
        params["product_ids"] = [_env("WHOP_PRODUCT_ID")]
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(WHOP_MEMBERSHIPS_URL, params=params, headers={"Authorization": f"Bearer {api_key}"})
    except httpx.HTTPError as exc:
        print(f"[paywall] Whop injoignable : {exc!r}")
        return False, None, {"http": None, "error": "network"}
    if response.status_code != 200:
        print(f"[paywall] Whop memberships {response.status_code}: {response.text[:300]}")
        try:
            payload = response.json()
            detail = payload.get("error") or payload.get("message") or ""
            if isinstance(detail, dict):
                detail = detail.get("message") or detail.get("code") or ""
        except Exception:
            detail = ""
        return False, None, {"http": response.status_code, "error": _diag_slug(str(detail)) or "error"}
    product_id = _env("WHOP_PRODUCT_ID")
    # Plans payants autorisés (WHOP_PLAN_IDS="plan_a,plan_b") : un accès GRATUIT (ex. « App Access ») ne doit
    # jamais compter comme un abonnement. Sans cette variable, seuls le statut et le produit sont vérifiés.
    allowed_plans = {x.strip() for x in _env("WHOP_PLAN_IDS").split(",") if x.strip()}
    seen: list[dict] = []  # diagnostic : pourquoi chaque abonnement trouvé est accepté ou refusé (identifiants de NOS plans, aucun secret)
    for membership in response.json().get("data", []):
        # Whop renvoie l'identifiant du propriétaire / du plan soit à plat (user_id, plan_id), soit en objet (user, plan).
        plan_obj = membership.get("plan") or membership.get("variant") or {}
        plan_id = plan_obj.get("id") or membership.get("plan_id") or membership.get("variant_id")
        owner = (membership.get("user") or {}).get("id") or membership.get("user_id")
        product = (membership.get("product") or {}).get("id") or membership.get("product_id")
        row = {"status": membership.get("status"), "plan": plan_id, "product": product, "owner": owner}
        seen.append(row)
        # Filtrage local en plus des paramètres de la requête : on ne se fie jamais à un filtre ignoré.
        if owner != user_id:
            row["why"] = "other-user"
            continue
        if membership.get("status") not in ACTIVE_STATUSES:
            row["why"] = "status-not-active"
            continue
        if product_id and row["product"] != product_id:
            row["why"] = "product-mismatch"
            continue
        plan = {"id": plan_id, **{f: plan_obj.get(f, membership.get(f)) for f in ("initial_price", "renewal_price")}}
        if not await _plan_counts_as_paid(plan, allowed_plans):
            row["why"] = "plan-not-in-WHOP_PLAN_IDS"
            continue
        return True, membership.get("manage_url"), {"http": 200, "error": None}
    return False, None, {
        "http": 200, "error": None, "memberships_found": len(seen), "seen": seen[:10], "login_uid": user_id,
        "filters": {"product_id": product_id or None, "plan_ids": sorted(allowed_plans) or None},
    }


async def _whop_membership(user_id: str) -> tuple[bool, str | None]:
    active, manage_url, _diag = await _whop_membership_call(user_id)
    return active, manage_url


def _prune_grants() -> None:
    cutoff = time.time() - BRIDGE_SECONDS
    for table in (_grants_by_ref, _grants_by_config):
        for key in [k for k, v in table.items() if v["ts"] < cutoff]:
            table.pop(key, None)
    for key in [k for k, v in _grants_by_user.items() if v < cutoff]:
        _grants_by_user.pop(key, None)


def webhook_grant_for(buyer: dict) -> tuple[str, str] | None:
    """(id Whop, e-mail) si Whop a déjà confirmé le paiement fait via le lien de paiement de ce navigateur."""
    grant = _grants_by_ref.get(buyer.get("ref") or "") or _grants_by_config.get(buyer.get("ch") or "")
    return (grant["uid"], grant["email"]) if grant else None


async def membership_status(user_id: str, force: bool = False) -> tuple[bool, str | None]:
    if user_id.startswith("sp_"):  # compte créé au paiement par mobile money (SasPay) : accès lu dans notre base
        from app import saspay
        return await saspay.status(user_id)
    confirmed = _grants_by_user.get(user_id)
    if confirmed and time.time() - confirmed < BRIDGE_SECONDS:
        # Paiement confirmé par Whop (webhook) : actif tout de suite, sans attendre l'API de liste. On demande quand
        # même à l'API (au plus toutes les 60 s) pour récupérer le lien « Gérer mon abonnement » dès qu'elle le montre.
        cached = _entitlement_cache.get(user_id)
        if cached and cached[1] and (cached[2] or time.time() - cached[0] < 60):
            return True, cached[2]
        active, manage_url = await _whop_membership(user_id)
        _entitlement_cache[user_id] = (time.time(), True, manage_url if active else None)
        return True, manage_url if active else None
    cached = _entitlement_cache.get(user_id)
    if cached and not force and time.time() - cached[0] < ENTITLEMENT_CACHE_SECONDS:
        return cached[1], cached[2]
    active, manage_url = await _whop_membership(user_id)
    _entitlement_cache[user_id] = (time.time(), active, manage_url)
    return active, manage_url


# ----------------------------------------------------------------- application mobile (gratuite, sans achat)
def app_device(request: Request) -> str | None:
    """
    Identifiant de l'appareil si la requête vient de l'application mobile (jeton signé délivré par /api/app/register).
    L'application mobile est gratuite : elle ne vend ni ne montre aucun abonnement (règles Apple / Google), donc ses
    rapports ne sont pas verrouillés. En contrepartie, chaque appareil a un plafond d'analyses par jour (coût d'IA).
    """
    if os.getenv("APP_ACCESS_ENABLED", "1").strip().lower() in ("0", "false", "no", "off"):
        return None
    data = _unsign(request.headers.get(APP_TOKEN_HEADER))
    return data.get("dev") if data and data.get("app") and data.get("dev") else None


@router.post("/api/app/register", response_class=JSONResponse)
async def register_app_device(request: Request):
    """Délivre à l'application mobile son jeton d'appareil (à conserver dans le stockage chiffré du téléphone)."""
    ratelimit.check(request, "app-register", _int_env("APP_REGISTER_PER_DAY", 10), window=86400)
    token = _sign({"app": 1, "dev": uuid.uuid4().hex, "exp": int(time.time()) + APP_TOKEN_TTL_SECONDS})
    return JSONResponse(content={"token": token}, headers={"Cache-Control": "no-store"})


async def get_entitlement(request: Request, force: bool = False) -> dict:
    """
    État du visiteur : abonné ou non, forfait (`level`), et `unlimited` quand aucun crédit n'est décompté
    (application mobile gratuite, ou paywall pas encore activé).
    """
    auth = read_auth(request)
    if paywall_enabled() and app_device(request):
        return {"paywall": False, "subscribed": True, "logged_in": False, "email": None, "manage_url": None, "app": True,
                "level": "elite", "unlimited": True}
    if not paywall_enabled():
        # Tout est ouvert, mais on indique quand même si le visiteur est connecté via Whop (utile pour tester la connexion).
        return {"paywall": False, "subscribed": True, "logged_in": bool(auth), "email": auth.get("email") if auth else None,
                "manage_url": None, "level": "elite", "unlimited": True}
    if not auth:
        return {"paywall": True, "subscribed": False, "logged_in": False, "email": None, "manage_url": None, "level": None, "unlimited": False}
    active, manage_url = await membership_status(auth["uid"], force)
    level = await credits.level_for(auth["uid"]) if active else None
    return {"paywall": True, "subscribed": active, "logged_in": True, "email": auth.get("email"), "manage_url": manage_url,
            "level": level, "unlimited": False}


async def require_credits(request: Request, service: str, ent: dict | None = None) -> dict:
    """
    Service qui coûte des crédits (ex. écrire un script) : réservé aux abonnés qui en ont assez ce mois-ci.
    Renvoie l'état du visiteur ; le débit se fait APRÈS le succès, avec charge_credits().
    """
    ent = ent or await get_entitlement(request)
    if ent.get("unlimited"):
        return ent
    if not ent["subscribed"]:
        raise HTTPException(status_code=402, detail="Abonnement requis pour cette fonctionnalité.")
    auth = read_auth(request)
    snap = await credits.snapshot(auth["uid"], ent["level"])
    if snap["left"] < plans.cost_of(service):
        raise HTTPException(status_code=402, detail="Crédits insuffisants pour ce service.")
    return ent


async def charge_credits(request: Request, ent: dict, service: str) -> None:
    """Débite le service réussi (sans effet pour les non-abonnés et les accès illimités)."""
    if ent.get("unlimited") or not ent.get("subscribed"):
        return
    auth = read_auth(request)
    if auth:
        await credits.spend(auth["uid"], service)


async def gate_analysis(request: Request, kind: str, ent: dict) -> None:
    """Début d'une analyse (vidéo ou compte) : un abonné doit avoir assez de crédits, les autres utilisent leur quota gratuit."""
    if ent["subscribed"]:
        await require_credits(request, kind, ent)
    else:
        check_free_analysis(request, kind, False)


async def require_feature(request: Request, feature: str) -> dict:
    """
    Fonctionnalité réservée à un forfait (ex. scripts, Bibliothèque : Pro et Élite) : abonnement actif ET forfait suffisant.
    Les accès illimités (application mobile gratuite, paywall pas encore activé) passent toujours.
    """
    ent = await get_entitlement(request)
    if ent.get("unlimited"):
        return ent
    if not ent["subscribed"] or not plans.allows(ent.get("level"), feature):
        raise HTTPException(status_code=402, detail="Abonnement requis pour cette fonctionnalité.")
    return ent


async def require_subscription(request: Request) -> dict:
    ent = await get_entitlement(request)
    if not ent["subscribed"]:
        raise HTTPException(status_code=402, detail="Abonnement requis pour cette fonctionnalité.")
    return ent


# ----------------------------------------------------------------- essais gratuits
def _free_counts(request: Request) -> dict:
    """Analyses gratuites déjà utilisées CE MOIS-CI (le compteur repart de zéro chaque mois)."""
    data = _unsign(request.cookies.get(FREE_COOKIE)) or {}
    if data.get("m") != credits.period_key():
        return {k: 0 for k in FREE_LIMITS}
    return {k: int(data.get(k, 0)) for k in FREE_LIMITS}


def check_free_analysis(request: Request, kind: str, subscribed: bool) -> None:
    """
    Chaque visiteur a droit à FREE_ANALYSES_TOTAL analyses gratuites PAR MOIS (2 par défaut, vidéo OU compte), rapports
    complets. Les suivantes se font, mais leur rapport reste verrouillé (voir build_teaser). Plafond de coût : FREE_ANALYSES_PER_DAY (5 par défaut)
    analyses non abonnées par jour et par adresse IP, au-delà : abonnement requis avant tout envoi.
    """
    device = app_device(request)
    if device:
        # Application mobile : jamais de paywall, mais un plafond par appareil ET par adresse IP et par jour.
        detail = "Limite d'analyses atteinte pour aujourd'hui. Réessaie demain."
        try:
            ratelimit.check(request, f"app-{kind}", _int_env("APP_ANALYSES_PER_DAY", 10), window=86400, ident=device)
            ratelimit.check(request, f"app-ip-{kind}", _int_env("APP_ANALYSES_PER_IP_PER_DAY", 40), window=86400)
        except HTTPException as exc:
            raise HTTPException(status_code=429, detail=detail, headers=exc.headers)
        return
    if subscribed:
        return
    # Analyse gratuite déjà utilisée : on lance QUAND MÊME l'analyse, le visiteur découvre à la fin que le rapport est
    # verrouillé (cadenas) et qu'il faut payer. Le plafond par adresse IP ci-dessous limite le coût d'IA de ces essais.
    try:
        ratelimit.check(request, f"free-{kind}", _free_per_day(), window=86400)
    except HTTPException:
        raise HTTPException(status_code=402, detail="Votre analyse gratuite est utilisée. Abonnez-vous pour continuer.")


def _free_total() -> int:
    return plans.free_monthly()


def free_quota_left(request: Request, kind: str) -> int:
    """Analyses gratuites restantes : un seul essai PARTAGÉ entre l'analyse de vidéo et celle du compte TikTok."""
    if kind not in FREE_LIMITS:
        return 0
    return max(0, _free_total() - sum(_free_counts(request).values()))


def _free_report_ids(request: Request) -> list[str]:
    data = _unsign(request.cookies.get(FREE_COOKIE)) or {}
    ids = data.get("ids")
    return [str(x) for x in ids if isinstance(x, str)][-6:] if isinstance(ids, list) else []


def free_report_granted(request: Request, kind: str, report_id: str | None) -> bool:
    """
    Vrai si CE visiteur (non abonné) a droit au rapport COMPLET : c'est son analyse gratuite, soit pas encore consommée,
    soit déjà livrée (le rapport reste lisible en rechargeant la page tant que le cookie d'essai est là).
    """
    if report_id and report_id in _free_report_ids(request):
        return True
    return free_quota_left(request, kind) > 0


def mark_free_used(response, request: Request, kind: str, report_id: str | None = None) -> None:
    counts: dict = _free_counts(request)
    ids = _free_report_ids(request)
    if report_id and report_id in ids:
        return  # déjà comptée (nouvelle lecture du même rapport)
    counts[kind] = counts.get(kind, 0) + 1
    if report_id:
        ids.append(report_id)
    _set_cookie(response, FREE_COOKIE, {**counts, "m": credits.period_key(), "ids": ids[-6:]}, FREE_TTL_SECONDS)


# ----------------------------------------------------------------- rapports verrouillés
REPORT_RETENTION_DAYS = 180  # annoncé dans la politique de confidentialité
_PURGE_EVERY_SECONDS = 24 * 3600
_last_purge = 0.0


def purge_old_analyses(supabase) -> None:
    """Supprime les rapports plus vieux que REPORT_RETENTION_DAYS (au plus une fois par jour et par instance)."""
    global _last_purge
    now = time.time()
    if now - _last_purge < _PURGE_EVERY_SECONDS:
        return
    _last_purge = now
    cutoff = datetime.now(timezone.utc) - timedelta(days=REPORT_RETENTION_DAYS)
    try:
        supabase.table("analysis_results").delete().lt("created_at", cutoff.isoformat()).execute()
    except Exception as exc:
        print(f"[paywall] purge des anciens rapports impossible: {exc!r}")


def store_analysis(kind: str, payload: dict) -> str:
    """Conserve le rapport complet côté serveur et renvoie son identifiant (clé de déverrouillage)."""
    analysis_id = str(uuid.uuid4())
    supabase = get_supabase()
    if supabase:
        try:
            supabase.table("analysis_results").insert({"id": analysis_id, "kind": kind, "payload": payload}).execute()
            purge_old_analyses(supabase)
            return analysis_id
        except Exception as exc:
            print(f"[paywall] enregistrement du rapport impossible, repli mémoire: {exc!r}")
    _analysis_memory[analysis_id] = {"kind": kind, "payload": payload}
    return analysis_id


def load_analysis(analysis_id: str) -> dict | None:
    try:
        uuid.UUID(analysis_id)
    except ValueError:
        return None
    supabase = get_supabase()
    if supabase:
        try:
            res = supabase.table("analysis_results").select("kind,payload").eq("id", analysis_id).limit(1).execute()
            if res.data:
                return res.data[0]
        except Exception as exc:
            print(f"[paywall] lecture du rapport impossible: {exc!r}")
    return _analysis_memory.get(analysis_id)


# Ordre d'affichage des titres : points forts / points faibles d'abord.
_TEASER_SECTIONS = {
    "video": ["strengths", "weaknesses", "action_plan", "category_scores", "timeline", "hook_rewrites", "shooting_plan"],
    "account": ["strengths", "improvements", "category_scores", "action_plan", "content_ideas", "bio_rewrites", "stats", "suggested_hashtags"],
}


def build_teaser(kind: str, payload: dict, analysis_id: str) -> dict:
    """
    Ce que voit un non-abonné : uniquement les TITRES des sections (jamais leur contenu), tout est verrouillé.
    (L'analyse gratuite du visiteur, elle, est envoyée en entier : voir free_report_granted.)
    """
    source = payload.get("ai_report", {}) if kind == "account" else payload
    sections = []
    free: dict = {}
    for key in _TEASER_SECTIONS[kind]:
        if key == "stats":
            present = bool(payload.get("stats"))
        else:
            present = bool(source.get(key))
        if present:
            sections.append(key)
    return {"locked": True, "kind": kind, "unlock_id": analysis_id, "sections": sections, "free": free}


@router.get("/api/analysis/{analysis_id}", response_class=JSONResponse)
async def get_analysis(analysis_id: str, request: Request):
    """
    Rapport d'une analyse déjà faite (rechargement de la page, retour après abonnement).
    Abonné : rapport complet. Non-abonné : seulement les titres des sections (teaser).
    """
    stored = await asyncio.to_thread(load_analysis, analysis_id)
    if not stored:
        raise HTTPException(status_code=404, detail="Rapport introuvable ou expiré.")
    headers = {"Cache-Control": "no-store"}
    if (await get_entitlement(request))["subscribed"] or analysis_id in _free_report_ids(request):
        # Abonné, ou rapport de l'analyse gratuite de ce visiteur : rapport complet.
        return JSONResponse(content={"kind": stored["kind"], "report": {**stored["payload"], "report_id": analysis_id}}, headers=headers)
    teaser = build_teaser(stored["kind"], stored["payload"], analysis_id)
    return JSONResponse(content={"kind": stored["kind"], "locked": True, "teaser": teaser}, headers=headers)


@router.get("/api/me", response_class=JSONResponse)
async def me(request: Request):
    ent = await get_entitlement(request)
    auth = read_auth(request)
    ent["free"] = {kind: free_quota_left(request, kind) for kind in FREE_LIMITS}
    if ent["subscribed"] and not ent.get("unlimited") and auth:
        ent["credits"] = await credits.snapshot(auth["uid"], ent["level"])
    # /api/me?check=1 (connecté uniquement) : teste en direct l'appel à Whop qui vérifie l'abonnement,
    # pour repérer une clé API sans les bonnes permissions AVANT d'activer le paywall.
    auth = read_auth(request)
    if request.query_params.get("check") and auth:
        active, _manage, diag = await _whop_membership_call(auth["uid"])
        ent = {**ent, "membership_check": {**diag, "active_membership": active}}
        # Parcours de paiement sans clic : la clé API doit pouvoir CRÉER un lien de paiement et LIRE les paiements.
        link, _cfg, why = await create_checkout_link(_plan_id_from_link(_env("WHOP_CHECKOUT_URL")), f"{_site_url()}/subscribe/done", "diagnostic")
        ent["checkout_create_ok"] = bool(link)
        ent["checkout_create_reason"] = why
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                probe = await client.get(WHOP_PAYMENTS_URL, params={"first": 1, "account_id": _env("WHOP_COMPANY_ID")}, headers=_whop_headers())
            ent["payments_read"] = {"http": probe.status_code}
        except Exception:
            ent["payments_read"] = {"http": None}
    return JSONResponse(content=ent, headers={"Cache-Control": "no-store"})


# ----------------------------------------------------------------- connexion Whop (OAuth 2.1 + PKCE)
def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


@router.get("/auth/whop/login")
async def whop_login(request: Request, to: str = "/app"):
    client_id = _env("WHOP_CLIENT_ID")
    if not client_id:
        raise HTTPException(status_code=503, detail="Connexion Whop non configurée.")
    state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    verifier, challenge = _pkce_pair()
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": f"{_site_url()}/auth/whop/callback",
        "scope": "openid profile email",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    response = RedirectResponse(f"{WHOP_AUTHORIZE_URL}?{urlencode(params)}")
    _set_cookie(response, OAUTH_COOKIE, {"state": state, "verifier": verifier, "to": safe_return_path(to)}, OAUTH_TTL_SECONDS)
    return response


def _token_failure_reason(response) -> str:
    """Traduit la réponse d'erreur de Whop en une raison courte (jamais de secret dans l'adresse)."""
    try:
        description = str(response.json().get("error_description", "")).lower()
    except Exception:
        description = ""
    if "client_secret is required" in description:
        return "secret_missing"
    if "client_secret is invalid" in description:
        return "secret_invalid"
    if "redirect" in description:
        return "redirect"
    if "code" in description or "grant" in description:
        return "code"
    # Raison inconnue : on donne le statut HTTP et le code d'erreur de Whop (ex. token_400_invalid_request),
    # des mots courts sans aucun secret, pour pouvoir diagnostiquer sans lire les journaux du serveur.
    try:
        payload = response.json()
        error_code = re.sub(r"[^a-z0-9_]", "", str(payload.get("error", "")).lower())[:30]
        detail = re.sub(r"[^a-z0-9]+", "-", description).strip("-")[:60]
    except Exception:
        error_code, detail = "", ""
    return f"token_{response.status_code}" + (f"_{error_code}" if error_code else "") + (f"~{detail}" if detail else "")


async def _exchange_code(code: str, verifier: str) -> tuple[dict | None, str]:
    """Échange le code contre un jeton. Renvoie (jeton, raison) ; la raison n'est utile qu'en cas d'échec."""
    body = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": f"{_site_url()}/auth/whop/callback",
        "client_id": _env("WHOP_CLIENT_ID"),
        "code_verifier": verifier,
    }
    if _env("WHOP_CLIENT_SECRET"):
        body["client_secret"] = _env("WHOP_CLIENT_SECRET")
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(WHOP_TOKEN_URL, json=body)
            if response.status_code == 415:  # format JSON refusé : on tente le format formulaire
                response = await client.post(WHOP_TOKEN_URL, data=body)
    except httpx.HTTPError as exc:
        print(f"[paywall] échange du code impossible: {exc!r}")
        return None, "network"
    if response.status_code != 200:
        print(f"[paywall] token Whop {response.status_code}: {response.text[:300]}")
        return None, _token_failure_reason(response)
    return response.json(), ""


def _login_failed(reason: str) -> RedirectResponse:
    return RedirectResponse(f"/app?login=failed&reason={reason}")


@router.get("/auth/whop/callback")
async def whop_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    if error:  # l'utilisateur a refusé l'autorisation (ou Whop a signalé une erreur)
        return _login_failed("denied")
    saved = _unsign(request.cookies.get(OAUTH_COOKIE))
    if not code or not saved or not hmac.compare_digest(str(saved.get("state", "")), state):
        # Cookie de connexion absent ou expiré (10 min), ou état différent : recommencer depuis le début.
        return _login_failed("state")
    token, reason = await _exchange_code(code, saved["verifier"])
    if not token or not token.get("access_token"):
        return _login_failed(reason or "token")
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            info = await client.get(WHOP_USERINFO_URL, headers={"Authorization": f"Bearer {token['access_token']}"})
    except httpx.HTTPError:
        return _login_failed("network")
    if info.status_code != 200 or not info.json().get("sub"):
        print(f"[paywall] userinfo Whop {info.status_code}: {info.text[:300]}")
        return _login_failed("userinfo")
    profile = info.json()
    response = RedirectResponse(safe_return_path(saved.get("to")))
    _set_cookie(response, AUTH_COOKIE, {"uid": profile["sub"], "email": profile.get("email", "")}, AUTH_TTL_SECONDS)
    response.delete_cookie(OAUTH_COOKIE)
    return response


@router.get("/auth/logout")
async def logout():
    response = RedirectResponse("/app")
    response.delete_cookie(AUTH_COOKIE)
    return response


@router.get("/api/pricing")
def pricing_info(request: Request):
    """Prix proposés à CE visiteur (selon son pays) : sert à l'affichage et au diagnostic. Aucune donnée personnelle."""
    country = geo_pricing.country_of(request.headers)
    prices = plan_prices()
    return JSONResponse(
        content={"country": country or None, "tier": prices["tier"], "plans": prices["levels"], "geo_checkout": geo_checkout_ready()},
        headers={"Cache-Control": "no-store", "Vary": "CF-IPCountry"},
    )


# ----------------------------------------------------------------- parcours d'abonnement
def _plan_id_from_link(url: str) -> str:
    """Identifiant du plan (plan_...) extrait du lien de paiement configuré : pas de variable de plus à gérer."""
    match = re.search(r"plan_[A-Za-z0-9]+", url or "")
    return match.group(0) if match else ""


def _whop_headers() -> dict:
    return {"Authorization": f"Bearer {_env('WHOP_API_KEY')}"}


_LEVEL_TITLES = {"discovery": "Découverte", "pro": "Pro", "elite": "Élite"}


def inline_plan_body(level: str, plan: str, tier: int) -> dict:
    """Plan Whop « en ligne » au prix du forfait et du palier : mensuel (30 jours) ou annuel (365 jours), en euros, caché de la boutique."""
    price = plans.amount(level, tier, plan)
    label = "annuel" if plan == "yearly" else "mensuel"
    # Format actuel de l'API Whop : « variant » en ligne (anciennement « plan »). Whop réutilise la variante existante
    # de même prix au lieu d'en créer une nouvelle à chaque visiteur.
    return {
        "product_id": _env("WHOP_PRODUCT_ID"),
        "currency": geo_pricing.CURRENCY_CODE,
        "billing_type": "renewal",
        # Dans le format actuel de Whop, « initial_price » est un frais de départ AJOUTÉ au premier prélèvement
        # (6 + 6 = 12 € affichés au client) : on le met à 0, le client ne paie que le prix de l'abonnement.
        "initial_price": 0,
        "renewal_price": price,
        "billing_period": 365 if plan == "yearly" else 30,
        "title": f"Wil App {_LEVEL_TITLES.get(level, level)} {label} (palier {tier})",
        "visibility": "hidden",
    }


def _same_price(a, b) -> bool:
    try:
        return abs(float(a) - float(b)) < 0.005
    except (TypeError, ValueError):
        return False


async def create_checkout_link(
    plan_id: str, redirect_url: str, ref: str, inline_plan: dict | None = None, extra_metadata: dict | None = None
) -> tuple[str, str, str]:
    """
    Crée, côté Whop, un lien de paiement PROPRE à ce visiteur : il porte notre identifiant (metadata) et ramène
    automatiquement le client sur notre site après le paiement. Renvoie (adresse de paiement, id du lien),
    ou ("", "") si Whop refuse (permissions de la clé, réseau...) : l'appelant se replie alors sur le lien fixe.
    Le 3e élément est la raison (mots courts, sans secret) : « ok » ou par ex. « 403-missing-permission... ».

    Avec `inline_plan` (prix du pays), le plan est créé à la volée au bon montant au lieu de réutiliser `plan_id` ;
    le prix que Whop confirme doit être celui demandé, sinon on ne renvoie AUCUN lien (« price-mismatch ») : le
    client ne doit jamais payer autre chose que ce qui lui a été affiché.
    """
    if not _env("WHOP_API_KEY"):
        return "", "", "no-api-key"
    if not plan_id and not inline_plan:
        return "", "", "no-plan-id"
    body: dict = {
        "account_id": _env("WHOP_COMPANY_ID"), "redirect_url": redirect_url,
        "metadata": {"wil_ref": ref, **(extra_metadata or {})},
    }
    if inline_plan:
        body["variant"] = inline_plan
    else:
        body["variant_id"] = plan_id
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(WHOP_CHECKOUT_CONFIG_URL, headers=_whop_headers(), json=body)
    except Exception as exc:
        print(f"[paywall] création du lien de paiement impossible : {exc!r}")
        return "", "", "network"
    if response.status_code not in (200, 201):
        print(f"[paywall] checkout_configurations {response.status_code}: {response.text[:300]}")
        try:
            payload = response.json()
            detail = payload.get("error") or payload.get("message") or ""
            if isinstance(detail, dict):
                detail = detail.get("message") or detail.get("code") or ""
        except Exception:
            detail = ""
        return "", "", f"{response.status_code}-{_diag_slug(str(detail))}".rstrip("-")
    try:
        data = response.json()
        url = str(data["purchase_url"])
        config_id = str(data["id"])
    except Exception:
        return "", "", "bad-response"
    if inline_plan:
        confirmed = data.get("variant") if isinstance(data.get("variant"), dict) else (data.get("plan") if isinstance(data.get("plan"), dict) else {})
        for field in ("initial_price", "renewal_price"):
            if field in confirmed and not _same_price(confirmed[field], inline_plan[field]):
                print(f"[paywall] prix confirmé par Whop ({field}={confirmed[field]}) différent du prix demandé ({inline_plan[field]})")
                return "", "", "price-mismatch"
    if url.startswith("/"):
        url = "https://whop.com" + url
    return (url, config_id, "ok") if url.startswith("https://") else ("", "", "bad-url")


async def _payments_call(params: dict) -> tuple[int | None, list, str]:
    """Un appel à la liste des paiements. Renvoie (statut HTTP, paiements, raison courte en cas d'échec)."""
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(WHOP_PAYMENTS_URL, params=params, headers=_whop_headers())
    except Exception as exc:
        print(f"[paywall] recherche du paiement impossible : {exc!r}")
        return None, [], "network"
    if response.status_code != 200:
        print(f"[paywall] payments {response.status_code}: {response.text[:300]}")
        try:
            payload = response.json()
            detail = payload.get("error") or payload.get("message") or ""
            if isinstance(detail, dict):
                detail = detail.get("message") or detail.get("code") or ""
        except Exception:
            detail = ""
        return response.status_code, [], _diag_slug(str(detail)) or "error"
    return 200, response.json().get("data", []), ""


async def _recent_memberships(base: dict) -> tuple[int | None, list, str]:
    """Abonnements récents de l'entreprise ; chacun porte checkout_configuration_id (le lien de paiement utilisé)."""
    params = {**base, "order": "created_at", "direction": "desc", "first": 50}
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.get(WHOP_MEMBERSHIPS_URL, params=params, headers=_whop_headers())
    except Exception as exc:
        print(f"[paywall] liste des abonnements impossible : {exc!r}")
        return None, [], "network"
    if response.status_code != 200:
        print(f"[paywall] memberships {response.status_code}: {response.text[:300]}")
        return response.status_code, [], "error"
    return 200, response.json().get("data", []), ""


async def lookup_buyer(config_id: str) -> dict:
    """
    Cherche chez Whop le paiement fait via CE lien de paiement. Plusieurs formes de requête sont essayées tour à
    tour (Whop est strict sur la façon d'écrire les filtres) ; un paiement n'est accepté que s'il appartient bien
    à ce lien, on ne se fie jamais à un filtre ignoré. Renvoie un dictionnaire détaillé (sert au diagnostic).
    """
    info: dict = {"http": None, "count": 0, "matched": False, "uid": "", "email": "", "payment_status": None,
                  "variant": None, "errors": []}
    base: dict = {}
    if _env("WHOP_COMPANY_ID"):
        base["account_id"] = _env("WHOP_COMPANY_ID")
    variants = [
        ("filter", {**base, "checkout_configuration_ids": [config_id], "include_free": "true", "first": 10}),
        ("filter-brackets", {**base, "checkout_configuration_ids[]": config_id, "include_free": "true", "first": 10}),
        ("filter-no-free", {**base, "checkout_configuration_ids": [config_id], "first": 10}),
        ("recent", {**base, "include_free": "true", "order": "created_at", "direction": "desc", "first": 50}),
        ("recent-no-free", {**base, "order": "created_at", "direction": "desc", "first": 50}),
        # Un achat à 0 $ (code promo 100 %) peut ne laisser AUCUN paiement : l'abonnement, lui, porte l'id du lien.
        ("memberships", {}),
    ]
    async def run(name: str, params: dict):
        if name == "memberships":
            return await _recent_memberships(base)
        return await _payments_call(params)

    # Tous les appels partent en même temps : on gagne plusieurs secondes sur chaque vérification.
    results = await asyncio.gather(*(run(name, params) for name, params in variants))
    for (name, _params), (status, payments, reason) in zip(variants, results):
        if info["http"] is None or status == 200:
            info["http"] = status
        if status != 200:
            info["errors"].append(f"{name}:{status}-{reason}")
            continue
        info["count"] = max(info["count"], len(payments))
        for payment in payments:
            user = payment.get("user") or {}
            linked = payment.get("checkout_configuration_id")
            # Si Whop ne renvoie pas l'identifiant du lien, on n'accepte que la réponse d'un filtre qui n'a rendu qu'un paiement.
            if user.get("id") and (linked == config_id or (linked is None and name.startswith("filter") and len(payments) == 1)):
                info.update(matched=True, uid=str(user["id"]), email=str(user.get("email") or ""),
                            payment_status=payment.get("status"), variant=name)
                return info
    return info
    return info


async def find_buyer(config_id: str) -> tuple[str, str]:
    """Qui a payé via ce lien de paiement ? Renvoie (id Whop, e-mail) ou ("", "") si aucun paiement n'est encore visible."""
    info = await lookup_buyer(config_id)
    return (info["uid"], info["email"]) if info["matched"] else ("", "")


@router.get("/subscribe")
async def subscribe(request: Request, to: str = "/app", plan: str = "monthly", level: str = "pro", diag: str = ""):
    """
    Envoie DIRECTEMENT vers la page de paiement Whop du plan choisi (e-mail + carte sur un seul écran), sans
    connexion avant. Le lien de paiement est créé pour CE visiteur : après le paiement, Whop le ramène tout seul
    sur /subscribe/done, qui retrouve qui a payé et débloque tout, sans aucun clic de sa part.
    """
    target = safe_return_path(to)
    plan = "yearly" if plan == "yearly" else "monthly"
    level = plans.clean_level(level)
    ent = await get_entitlement(request, force=True)
    # Un abonné peut passer à un forfait SUPÉRIEUR (l'ancien abonnement se résilie depuis « Gérer mon abonnement »).
    upgrade = bool(ent["subscribed"] and ent.get("level") in plans.LEVELS and plans.LEVELS.index(level) > plans.LEVELS.index(ent["level"]))
    if not ent["paywall"] or (ent["subscribed"] and not upgrade):
        return RedirectResponse(target)
    ratelimit.check(request, "subscribe", 20)
    redirect_url = f"{_site_url()}/subscribe/done?to={quote(target, safe='')}"
    ref = secrets.token_urlsafe(12)
    if geo_checkout_ready():
        # Prix du pays : recalculé ici d'après le pays détecté (jamais d'après le navigateur), puis plan créé à ce montant.
        country = geo_pricing.country_of(request.headers)
        tier = geo_pricing.tier_for(country)
        link, config_id, reason = await create_checkout_link(
            "", redirect_url, ref, inline_plan=inline_plan_body(level, plan, tier),
            extra_metadata={"wil_tier": str(tier), "wil_country": country or "?", "wil_plan": plan, "wil_level": level},
        )
        if not link:
            # Pas de repli sur un lien fixe : son prix pourrait différer de celui affiché.
            print(f"[paywall] paiement au prix du pays impossible ({reason})")
            raise HTTPException(status_code=503, detail="Le paiement n'est pas disponible pour le moment. Réessaie dans quelques minutes.",
                                headers={"X-Wil-Checkout": f"geo-fail-{reason}"[:120]})
        response = RedirectResponse(link)
        response.headers["X-Wil-Checkout"] = f"geo-tier{tier}"
    else:
        static_link = _env("WHOP_CHECKOUT_URL_YEARLY") if plan == "yearly" else ""
        static_link = static_link or _env("WHOP_CHECKOUT_URL")
        if not static_link:
            raise HTTPException(status_code=503, detail="Les abonnements ne sont pas encore disponibles.")
        link, config_id, reason = await create_checkout_link(_plan_id_from_link(static_link), redirect_url, ref)
        response = RedirectResponse(link or static_link)
        # Indicateur de diagnostic (aucun secret) : montre si le lien personnalisé a pu être créé, et sinon pourquoi.
        response.headers["X-Wil-Checkout"] = "personalized" if link else f"fallback-{reason}"
    if diag:  # ?diag=1 : teste aussi la permission de LIRE les paiements (sans aucun secret ni donnée de client)
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                probe = await client.get(
                    WHOP_PAYMENTS_URL, params={"first": 1, "account_id": _env("WHOP_COMPANY_ID")}, headers=_whop_headers()
                )
            body = ""
            if probe.status_code != 200:
                try:
                    payload = probe.json()
                    detail = payload.get("error") or payload.get("message") or ""
                    body = _diag_slug(str(detail.get("message") if isinstance(detail, dict) else detail))
                except Exception:
                    body = ""
            response.headers["X-Wil-Payments"] = f"{probe.status_code}" + (f"-{body}" if body else "")
        except Exception:
            response.headers["X-Wil-Payments"] = "network"
    _set_cookie(response, RETURN_COOKIE, {"to": target}, 3600)
    if config_id:  # retient QUEL lien de paiement ce navigateur a ouvert, pour retrouver l'acheteur ensuite
        _known_configs[config_id] = ref
        _set_cookie(response, BUYER_COOKIE, {"ch": config_id, "ref": ref, "lv": level, "pd": plan}, 24 * 3600)
    return response


def _page_lang(request: Request) -> str:
    lang = request.cookies.get("wil_lang", "")
    return lang if lang in SUPPORTED_LANGS else DEFAULT_LANG


async def _recognize_buyer(buyer: dict) -> tuple[str, str] | None:
    """Retrouve l'acheteur du lien de paiement de ce navigateur ET vérifie que son abonnement est actif."""
    if not buyer.get("ch"):
        return None
    confirmed = webhook_grant_for(buyer)  # Whop nous a déjà prévenus : aucun appel à l'API, réponse immédiate
    if confirmed:
        return confirmed
    uid, email = await find_buyer(buyer["ch"])
    if not uid:
        return None
    active, _manage = await membership_status(uid, force=True)
    return (uid, email) if active else None


def _grant_login(response, uid: str, email: str) -> None:
    _set_cookie(response, AUTH_COOKIE, {"uid": uid, "email": email}, AUTH_TTL_SECONDS)
    response.delete_cookie(RETURN_COOKIE)
    response.delete_cookie(BUYER_COOKIE)


@router.get("/subscribe/done", response_class=HTMLResponse)
async def subscribe_done(request: Request, to: str = "", n: int = 0, poll: str = ""):
    """
    Retour du paiement Whop : on retrouve qui a payé grâce au lien de paiement de ce navigateur, on vérifie son
    abonnement, on le connecte et on le renvoie sur son rapport, déverrouillé. Sans lien de paiement mémorisé
    (autre appareil, « J'ai déjà un abonnement »), on passe par la connexion Whop.
    La page d'attente interroge cette même adresse avec ?poll=1 (réponse JSON) toutes les 1,5 s : elle débloque
    l'utilisateur dès que l'abonnement est visible, sans recharger la page.
    """
    back = safe_return_path(to or (_unsign(request.cookies.get(RETURN_COOKIE)) or {}).get("to"))
    n = max(0, min(n, 50))
    ent = await get_entitlement(request, force=True)
    buyer = _unsign(request.cookies.get(BUYER_COOKIE)) or {}
    no_store = {"Cache-Control": "no-store"}

    if poll:
        if not ent["paywall"] or ent["subscribed"]:
            return JSONResponse(content={"status": "ok", "to": back}, headers=no_store)
        found = await _recognize_buyer(buyer)
        if found:
            await credits.record_level(found[0], buyer.get("lv"), buyer.get("pd") or "monthly")
            response = JSONResponse(content={"status": "ok", "to": back}, headers=no_store)
            _grant_login(response, *found)
            return response
        return JSONResponse(content={"status": "waiting"}, headers=no_store)

    if not ent["paywall"] or ent["subscribed"]:
        response = RedirectResponse(back)
        response.delete_cookie(RETURN_COOKIE)
        return response
    if request.query_params.get("diag"):
        # Diagnostic (aucun secret) : montre à quelle étape la reconnaissance de l'acheteur s'arrête.
        report: dict = {"subscribed": ent["subscribed"], "logged_in": ent["logged_in"], "buyer_cookie": bool(buyer.get("ch")),
                        "checkout_config": buyer.get("ch"), "webhook_confirmed": bool(webhook_grant_for(buyer)),
                        "webhook_configured": bool(_env("WHOP_WEBHOOK_SECRET")), "last_webhook": dict(_last_webhook) or None}
        if buyer.get("ch"):
            started = time.time()
            found_info = await lookup_buyer(buyer["ch"])
            report["payments"] = {k: found_info[k] for k in ("http", "count", "matched", "payment_status", "variant", "errors")}
            report["lookup_ms"] = int((time.time() - started) * 1000)
            if found_info["matched"]:
                active, _manage, diag = await _whop_membership_call(found_info["uid"])
                report["membership"] = {**diag, "active": active}
        return JSONResponse(content=report, headers=no_store)
    if buyer.get("ch"):
        found = await _recognize_buyer(buyer)
        if found:
            await credits.record_level(found[0], buyer.get("lv"), buyer.get("pd") or "monthly")
            response = RedirectResponse(back)
            _grant_login(response, *found)
            return response
    elif not ent["logged_in"]:
        here = f"/subscribe/done?to={quote(back, safe='')}&n={n}"
        return RedirectResponse(f"/auth/whop/login?to={quote(here, safe='')}")

    lang = _page_lang(request)
    here = f"/subscribe/done?to={quote(back, safe='')}&n={n}"
    style = darkpage.CSS
    head = f'<!DOCTYPE html><html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>Wil App</title>{style}'
    if n >= 15:  # ~1 minute sans abonnement trouvé : on arrête d'attendre et on explique
        retry = f"/subscribe/done?to={quote(back, safe='')}&n=0"
        signin = f"/auth/whop/login?to={quote(retry, safe='')}"
        # Payé par mobile money (SasPay) ? Ce compte n'existe pas chez Whop : on se connecte avec un code reçu par e-mail.
        email_login = (f'<p><a href="/login/code?to={quote(back, safe="")}">✉️ {t(lang, "pw_login_email")}</a></p>'
                       if _mobile_login_offered() else "")
        return HTMLResponse(
            f"""{head}</head><body><div class="wrap"><a class="brand" href="/"><img src="/static/logo-mark.png" alt="" width="34" height="34">Wil App</a><div class="card c"><h1>{t(lang, "pw_not_found_title")}</h1>
<p>{t(lang, "pw_not_found_sub")}</p><a class="btn" href="{retry}">{t(lang, "pw_retry")}</a>
<p><a href="{signin}">{t(lang, "pw_signin_whop")}</a></p>{email_login}<p><a href="{back}">{t(lang, "pw_back_app")}</a></p></div></div></body></html>"""
        )
    poll_url = f"/subscribe/done?poll=1&to={quote(back, safe='')}"
    fallback = f"/subscribe/done?to={quote(back, safe='')}&n=15"
    next_page = here.replace(f"&n={n}", f"&n={n + 1}")
    return HTMLResponse(
        f"""{head}<noscript><meta http-equiv="refresh" content="4;url={next_page}"></noscript></head><body>
<div class="wrap"><a class="brand" href="/"><img src="/static/logo-mark.png" alt="" width="34" height="34">Wil App</a><div class="card c"><div class="spin"></div><h1>{t(lang, "pw_checking_title")}</h1><p>{t(lang, "pw_checking_sub")}</p></div></div>
<script>
(function () {{
  var tries = 0;
  function tick() {{
    fetch({json.dumps(poll_url)}, {{cache: 'no-store', credentials: 'same-origin'}})
      .then(function (r) {{ return r.json(); }})
      .then(function (d) {{ if (d && d.status === 'ok') {{ location.replace(d.to); }} else {{ next(); }} }})
      .catch(next);
  }}
  function next() {{ tries += 1; if (tries >= 40) {{ location.replace({json.dumps(fallback)}); }} else {{ setTimeout(tick, 1500); }} }}
  tick();
}})();
</script></body></html>"""
    )


def _webhook_signature_ok(headers, body: bytes) -> bool:
    """
    Vérifie la signature Whop (Standard Webhooks) : HMAC-SHA256 de « {webhook-id}.{webhook-timestamp}.{corps} »
    avec le secret `ws_...` utilisé tel quel, comparé en temps constant ; un message trop ancien est refusé.
    """
    secret = _env("WHOP_WEBHOOK_SECRET")
    msg_id, timestamp, signature = headers.get("webhook-id", ""), headers.get("webhook-timestamp", ""), headers.get("webhook-signature", "")
    if not (secret and msg_id and timestamp and signature):
        return False
    try:
        if abs(time.time() - int(timestamp)) > WEBHOOK_TOLERANCE_SECONDS:
            return False
    except ValueError:
        return False
    expected = base64.b64encode(
        hmac.new(secret.encode(), f"{msg_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()
    ).decode()
    for candidate in signature.split():
        version, _, value = candidate.partition(",")
        if version == "v1" and hmac.compare_digest(value, expected):
            return True
    return False


def _read_paid_event(payload: dict) -> dict | None:
    """Extrait (utilisateur, lien de paiement, référence) d'un paiement réussi / abonnement activé, sinon None."""
    if payload.get("type") not in ("payment.succeeded", "membership.activated"):
        return None
    data = payload.get("data") or {}
    user = data.get("user") or (data.get("membership") or {}).get("user") or {}
    uid = user.get("id") or data.get("user_id")
    if not uid:
        return None
    config = data.get("checkout_configuration_id") or (data.get("checkout_configuration") or {}).get("id") or ""
    ref = (data.get("metadata") or {}).get("wil_ref") or ""
    # Sécurité : seuls comptent les paiements faits via un lien de paiement créé par NOS soins (notre marqueur
    # `wil_ref`, ou un lien que ce serveur connaît). Le paiement d'un autre produit ne débloque jamais rien.
    if not (ref or config in _known_configs):
        return None
    allowed = {x.strip() for x in _env("WHOP_PLAN_IDS").split(",") if x.strip()}
    plan_id = (data.get("plan") or {}).get("id")
    # Avec le prix du pays, les plans sont créés à la volée (identifiant inconnu d'avance) : le marqueur `wil_ref`
    # de NOTRE lien de paiement suffit alors à prouver que le paiement est le nôtre.
    if allowed and plan_id and plan_id not in allowed and not (ref and geo_checkout_ready()):
        return None
    meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    return {"uid": str(uid), "email": str(user.get("email") or ""), "config": str(config), "ref": str(ref or _known_configs.get(config, "")),
            "level": str(meta.get("wil_level") or ""), "period": str(meta.get("wil_plan") or "monthly")}


@router.post("/webhooks/whop")
async def whop_webhook(request: Request):
    """Whop nous prévient dès qu'un paiement réussit : l'abonné est débloqué en quelques secondes."""
    body = await request.body()
    if not _env("WHOP_WEBHOOK_SECRET"):
        raise HTTPException(status_code=503, detail="Webhook non configuré.")
    if not _webhook_signature_ok(request.headers, body):
        raise HTTPException(status_code=401, detail="Signature invalide.")
    try:
        payload = json.loads(body)
        event = _read_paid_event(payload)
    except (ValueError, AttributeError):
        raise HTTPException(status_code=400, detail="Message illisible.")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    _last_webhook.clear()
    _last_webhook.update(type=str(payload.get("type", ""))[:40], matched=bool(event), at=int(time.time()),
                         data_keys=sorted(str(k) for k in data)[:30],
                         has_metadata_ref=bool((data.get("metadata") or {}).get("wil_ref")) if isinstance(data.get("metadata"), dict) else False,
                         has_checkout_config=bool(data.get("checkout_configuration_id") or data.get("checkout_configuration")))
    if event:
        _prune_grants()
        grant = {"uid": event["uid"], "email": event["email"], "ts": time.time()}
        if event["ref"]:
            _grants_by_ref[event["ref"]] = grant
        if event["config"]:
            _grants_by_config[event["config"]] = grant
        _grants_by_user[event["uid"]] = grant["ts"]
        _entitlement_cache.pop(event["uid"], None)
        await credits.record_level(event["uid"], event["level"], event["period"])
        print(f"[paywall] webhook : paiement confirmé pour {event['uid']}")
        stats.record_event("paiement")
    return JSONResponse(content={"ok": True})


# ----------------------------------------------------------------- composants d'interface partagés
_UI_JS = r"""
const WIL_PW = __L__;
(function () {
  if (document.getElementById('wil-pw-style')) return;
  const st = document.createElement('style');
  st.id = 'wil-pw-style';
  st.textContent =
    '.wilpw{max-width:520px;margin:0 auto 16px;text-align:left}' +
    '.wilpw-head{text-align:center;margin:8px 0 20px}' +
    '.wilpw-ic{width:56px;height:56px;border-radius:50%;background:#EFF6FF;display:flex;align-items:center;justify-content:center;font-size:26px;margin:0 auto 12px}' +
    '.wilpw-head h2{font-size:20px;font-weight:800;margin:0 0 6px;color:#0F172A}' +
    '.wilpw-head p{font-size:14px;color:#64748B;margin:0;line-height:1.5}' +
    '.wilpw-card{background:#211932;border:1px solid #3A2F55;border-radius:16px;padding:16px 18px;margin-bottom:10px}' +
    '.wilpw-row{display:flex;justify-content:space-between;align-items:center;font-weight:700;font-size:14px;color:#FFFFFF}' +
    '.wilpw-free{background:#211932;border:1px solid #3A2F55;border-radius:16px;padding:16px 18px;margin:0 0 18px;color:#fff}' +
    '.wilpw-free-top{display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:10px}' +
    '.wilpw-free-title{display:inline-block;background:#2563EB;color:#fff;font-size:12px;font-weight:600;line-height:1.25;padding:3px 10px;border-radius:8px}' +
    '.wilpw-free-tag{font-size:11px;font-weight:700;color:#4ADE80}' +
    '.wilpw-free ul{margin:0;padding-left:18px;font-size:14px;line-height:1.5;color:#fff}' +
    '.wilpw-free li{margin-bottom:6px}' +
    '.wilpw-skel{margin-top:12px;filter:blur(3px);opacity:.7}' +
    '.wilpw-skel i{display:block;height:9px;border-radius:6px;background:rgba(255,255,255,0.28);margin-bottom:8px}' +
    '.wilpw-btn{display:block;text-align:center;margin-top:18px;padding:16px;border-radius:12px;background:#2563EB;color:#fff!important;font-weight:700;font-size:18px;text-decoration:none;box-shadow:0 6px 16px rgba(37,99,235,.25);transition:background .2s}' +
    '.wilpw-btn:hover{background:#7C3AED}' +
    '.wilpw-link{display:block;text-align:center;margin-top:12px;font-size:14px;font-weight:600;color:#2563EB;text-decoration:none}' +
    '.wilpw-btn + .wilpw-btn{margin-top:10px}' +
    '.wilpw-sub{display:block;font-size:12px;font-weight:600;opacity:.92;margin-top:2px}' +
    '.wilpw-note{text-align:center;font-size:12px;color:#64748B;margin:12px 0 0}' +
    '.wilpw-plans{display:grid;grid-template-columns:minmax(0,1fr);gap:16px;margin-top:14px}' +
    '.wilpw-tog{display:flex;gap:6px;justify-content:center;margin-top:22px}' +
    '.wilpw-tog button{border:1.5px solid #C4B5FD;background:#fff;color:#475569;font-weight:700;font-size:13px;padding:8px 16px;border-radius:999px;cursor:pointer}' +
    '.wilpw-tog button.on{background:#7C3AED;border-color:#7C3AED;color:#fff}' +
    '.wilpw-plan-credits{text-align:center;font-weight:800;font-size:14px;color:#7C3AED;margin:0 0 8px}' +
    '.wilpw-det{margin:0 0 12px;font-size:12.5px;color:#334155}' +
    '.wilpw-det summary{cursor:pointer;font-weight:700;color:#2563EB;text-align:center;list-style:none;margin-bottom:8px}' +
    '.wilpw-det summary::-webkit-details-marker{display:none}' +
    '.wilpw-plan{position:relative;display:flex;flex-direction:column;background:#fff;border:1.5px solid #C4B5FD;border-radius:16px;padding:18px 12px 12px}' +
    '.wilpw-plan-best{border:2px solid #7C3AED;box-shadow:0 6px 18px rgba(124,58,237,.2)}' +
    '.wilpw-badge{position:absolute;top:-11px;left:50%;transform:translateX(-50%);background:#7C3AED;color:#fff;font-size:10.5px;font-weight:700;padding:3px 9px;border-radius:999px;white-space:nowrap}' +
    '.wilpw-plan-name{font-size:14px;font-weight:800;margin:2px 0;text-align:center;color:#0F172A}' +
    '.wilpw-plan-price{font-size:30px;font-weight:800;text-align:center;margin:0 0 2px;color:#2563EB}' +
    '.wilpw-plan-price b{font-weight:800}' +
    '.wilpw-plan-price span{font-size:12px;font-weight:600;color:#64748B;margin-left:3px}' +
    '.wilpw-plan-save{text-align:center;font-size:11.5px;font-weight:700;color:#16A34A;margin:0 0 10px;min-height:16px}' +
    '.wilpw-feats{list-style:none;padding:0;margin:0 0 12px;font-size:12px;line-height:1.4;color:#334155;flex:1}' +
    '.wilpw-feats li{position:relative;padding-left:16px;margin-bottom:7px}' +
    '.wilpw-feats li:before{content:"✓";position:absolute;left:0;color:#16A34A;font-weight:800}' +
    '.wilpw-plan .wilpw-btn{margin-top:auto;padding:11px 8px;font-size:14px}';
  document.head.appendChild(st);
})();
function wilPwEsc(text) {
  return String(text == null ? '' : text).replace(/[&<>"']/g, function (c) {
    return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
  });
}
function wilSubscribeHref(returnPath, plan, level) {
  return '/subscribe?to=' + encodeURIComponent(returnPath) + '&plan=' + (plan || 'monthly') + '&level=' + (level || 'pro');
}
function wilPwHref(returnPath, mobile, plan, level) {
  return (mobile ? '/subscribe/mobile' : '/subscribe') + '?to=' + encodeURIComponent(returnPath) + '&plan=' + plan + '&level=' + level;
}
// Bascule mensuel / annuel : change les prix affichés et les adresses des boutons de tous les forfaits.
// « Pro · 42 crédits restants ce mois-ci » (abonné) ou « 1 analyse gratuite restante ce mois-ci » (visiteur).
function wilPlanLine(me) {
  if (!me || !me.paywall) return '';
  if (me.subscribed) {
    const name = (WIL_PW.lv.levels[me.level] || {}).name || '';
    const left = me.credits ? WIL_PW.lv.creditsLeft.replace('{left}', me.credits.left) : '';
    return [name, left].filter(Boolean).join(' · ');
  }
  return WIL_PW.lv.freeLeft.replace('{left}', me.free ? me.free.video : 0);
}
function wilPwSet(el, period) {
  const root = el.closest('.wilpw-wrap');
  if (!root) return;
  const yearly = period === 'yearly';
  root.querySelectorAll('.wilpw-tog button').forEach(function (b) { b.classList.toggle('on', b.getAttribute('data-p') === period); });
  root.querySelectorAll('.wilpw-plan').forEach(function (card) {
    card.querySelector('.wilpw-plan-price b').textContent = card.getAttribute(yearly ? 'data-y' : 'data-m');
    card.querySelector('.wilpw-plan-price span').textContent = yearly ? WIL_PW.lv.perYear : WIL_PW.lv.perMonth;
    card.querySelector('.wilpw-plan-save').innerHTML = yearly ? wilPwEsc(WIL_PW.lv.equiv.replace('{price}', card.getAttribute('data-ym'))) : '&nbsp;';
    card.querySelectorAll('a[data-hm]').forEach(function (a) { a.setAttribute('href', a.getAttribute(yearly ? 'data-hy' : 'data-hm')); });
  });
}
// Forfaits payants (Découverte, Pro, Élite), mensuel ou annuel. SasPay (mobile money) est le moyen de paiement par défaut
// dans les pays où il est disponible ; la carte (Whop) reste proposée en dessous.
function wilPwActions(returnPath) {
  const P = WIL_PW.plans, T = WIL_PW.lv, esc = wilPwEsc;
  const have = '<a class="wilpw-link" href="' + esc('/subscribe/done?to=' + encodeURIComponent(returnPath)) + '">' + esc(WIL_PW.have) + '</a>';
  if (!P.sellable) return have;
  const cards = P.levels.map(function (lv) {
    const info = T.levels[lv.key];
    const best = lv.key === 'pro';
    const feats = '<ul class="wilpw-feats">' + (info.head ? '<li style="font-weight:800;padding-left:0">' + esc(info.head) + '</li>' : '') +
      info.feats.map(function (f) { return '<li>' + esc(f) + '</li>'; }).join('') + '</ul>';
    const hm = esc(wilPwHref(returnPath, P.mobile, 'monthly', lv.key)), hy = esc(wilPwHref(returnPath, P.mobile, 'yearly', lv.key));
    const cm = esc(wilSubscribeHref(returnPath, 'monthly', lv.key)), cy = esc(wilSubscribeHref(returnPath, 'yearly', lv.key));
    return '<div class="wilpw-plan' + (best ? ' wilpw-plan-best' : '') + '" data-m="' + esc(lv.monthly) + '" data-y="' + esc(lv.yearly) + '" data-ym="' + esc(lv.yearlyPerMonth) + '">' +
      (best ? '<span class="wilpw-badge">' + esc(T.popular) + '</span>' : '') +
      '<p class="wilpw-plan-name">' + esc(info.name) + '</p>' +
      '<p class="wilpw-plan-price"><b>' + esc(lv.monthly) + '</b><span>' + esc(T.perMonth) + '</span></p>' +
      '<p class="wilpw-plan-save">&nbsp;</p>' +
      '<p class="wilpw-plan-credits">' + esc(T.credits.replace('{n}', lv.credits)) + '</p>' +
      '<details class="wilpw-det"><summary>' + esc(T.seeIncluded) + '</summary>' + feats + '</details>' +
      '<a class="wilpw-btn" data-hm="' + hm + '" data-hy="' + hy + '" href="' + hm + '">' + esc(T.cta.replace('{name}', info.name)) + '</a>' +
      (P.mobile ? '<a class="wilpw-link" style="font-size:12px" data-hm="' + cm + '" data-hy="' + cy + '" href="' + cm + '">💳 ' + esc(WIL_PW.cardLabel) + '</a>' : '') + '</div>';
  }).join('');
  const toggle = '<div class="wilpw-tog"><button type="button" class="on" data-p="monthly" onclick="wilPwSet(this,\'monthly\')">' + esc(T.toggleMonthly) + '</button>' +
    '<button type="button" data-p="yearly" onclick="wilPwSet(this,\'yearly\')">' + esc(T.toggleYearly) + ' ' + esc(T.yearlyBadge) + '</button></div>';
  return '<div class="wilpw-wrap">' + toggle + '<div class="wilpw-plans">' + cards + '</div></div>' +
    '<p class="wilpw-note">' + esc(WIL_PW.payMethods) + '</p>' +
    '<p class="wilpw-note">' + esc(WIL_PW.cancel) + '</p>' +
    (P.mobileLogin ? '<a class="wilpw-link" href="' + esc('/login/code?to=' + encodeURIComponent(returnPath)) + '">✉️ ' + esc(WIL_PW.mobileLoginLabel) + '</a>' : '') + have;
}
// Carte gratuite (points forts) : lisible par tous, au-dessus des sections verrouillées.
function wilFreeCardHtml(title, items) {
  if (!items || !items.length) return '';
  return '<div class="wilpw-free"><div class="wilpw-free-top"><span class="wilpw-free-title">' + wilPwEsc(title) + '</span>' +
    '<span class="wilpw-free-tag">' + wilPwEsc(WIL_PW.free) + '</span></div><ul>' +
    items.map(function (i) { return '<li>' + wilPwEsc(i) + '</li>'; }).join('') + '</ul></div>';
}
function wilLockedReportHtml(titles, returnPath, freeHtml) {
  const cards = titles.map(function (title) {
    return '<div class="wilpw-card"><div class="wilpw-row"><span>' + wilPwEsc(title) + '</span><span>🔒</span></div>' +
      '<div class="wilpw-skel"><i style="width:94%"></i><i style="width:78%"></i><i style="width:62%"></i></div></div>';
  }).join('');
  return '<div class="wilpw">' + (freeHtml || '') + '<div class="wilpw-head"><div class="wilpw-ic">🔒</div><h2>' + wilPwEsc(WIL_PW.title) + '</h2><p>' +
    wilPwEsc(WIL_PW.sub) + '</p></div>' + cards + wilPwActions(returnPath) + '</div>';
}
// Fonctionnalité réservée aux abonnés (ou essai gratuit déjà utilisé).
function wilNoticeHtml(title, text, returnPath) {
  return '<div class="wilpw"><div class="wilpw-head"><div class="wilpw-ic">🔒</div><h2>' + wilPwEsc(title) + '</h2><p>' +
    wilPwEsc(text) + '</p></div>' + wilPwActions(returnPath) + '</div>';
}
// Rapports gardés dans le navigateur : une actualisation de la page réaffiche le rapport sans relancer l'analyse.
const WIL_REPORTS_KEY = 'wilReports';
function wilReportsRead() {
  try { return JSON.parse(localStorage.getItem(WIL_REPORTS_KEY) || '{}') || {}; } catch (e) { return {}; }
}
function wilGetCachedReport(id) { return wilReportsRead()[id] || null; }
function wilCacheReport(id, entry) {
  try {
    const all = wilReportsRead();
    all[id] = Object.assign({ts: Date.now()}, entry);
    const kept = {};
    Object.keys(all).sort(function (a, b) { return all[b].ts - all[a].ts; }).slice(0, 8).forEach(function (k) { kept[k] = all[k]; });
    localStorage.setItem(WIL_REPORTS_KEY, JSON.stringify(kept));
  } catch (e) {}
}
function wilUnlockId() {
  try {
    const id = new URLSearchParams(location.search).get('unlock');
    return id && /^[0-9a-fA-F-]{36}$/.test(id) ? id : null;
  } catch (e) { return null; }
}
function wilLoadUnlocked(id) {
  return fetch('/api/analysis/' + encodeURIComponent(id)).then(function (r) {
    return r.json().then(function (data) {
      if (!r.ok) { const err = new Error('http ' + r.status); err.status = r.status; throw err; }
      return data;
    });
  });
}

"""


def plan_ui_labels(tt) -> dict:
    """Textes des forfaits pour le sélecteur (noms, avantages, bascule mensuel / annuel)."""
    disc = [tt(f"plan_disc_f{i}") for i in range(1, 4)]
    pro = [tt(f"plan_pro_f{i}") for i in range(1, 7)]
    elite = [tt(f"plan_elite_f{i}") for i in range(1, 5)]
    pct = plans.yearly_discount_pct()
    return {
        "levels": {
            "discovery": {"name": tt("plan_disc_name"), "head": "", "feats": disc},
            "pro": {"name": tt("plan_pro_name"), "head": tt("plan_includes_disc"), "feats": pro},
            "elite": {"name": tt("plan_elite_name"), "head": tt("plan_includes_pro"), "feats": elite},
        },
        "popular": tt("plan_popular"), "credits": tt("plan_credits"), "cta": tt("plan_cta"), "seeIncluded": tt("plan_plus_inclus"),
        "perMonth": tt("plan_per_month"), "perYear": tt("plan_per_year"), "equiv": tt("plan_equiv"),
        "toggleMonthly": tt("plan_toggle_monthly"), "toggleYearly": tt("plan_toggle_yearly"),
        "yearlyBadge": tt("plan_yearly_badge").replace("{pct}", str(pct)),
        "creditsLeft": tt("plan_credits_left"), "freeLeft": tt("plan_free_left"), "change": tt("plan_change"),
    }


def ui_js(tt) -> str:
    """JS partagé (panneau « verrouillé », bouton d'abonnement) avec les textes dans la langue de la page."""
    labels = {
        "title": tt("pw_locked_title"),
        "sub": tt("pw_locked_sub"),
        "btn": tt("pw_subscribe_btn"),
        "have": tt("pw_have_sub"),
        "unlocking": tt("pw_unlocking"),
        "error": tt("pw_unlock_error"),
        "trial": tt("pw_trial_used"),
        "featTitle": tt("pw_feature_title"),
        "featSub": tt("pw_feature_sub"),
        "active": tt("pw_active"),
        "free": tt("pw_free_plan"),
        "manage": tt("pw_manage"),
        "logout": tt("pw_logout"),
        "planMonthly": tt("pw_plan_monthly"),
        "planYearly": tt("pw_plan_yearly"),
        "perMonth": tt("pw_per_month"),
        "perYear": tt("pw_per_year"),
        "save": tt("pw_save"),
        "best": tt("pw_best_value"),
        "cancel": tt("pw_cancel_anytime"),
        "payMethods": tt("plan_pay_methods"),
        "plans": plan_prices(),
        "lv": plan_ui_labels(tt),
        "choose": tt("pw_choose"),
        "mobileLabel": tt("pw_pay_mobile"),
        "mobileLoginLabel": tt("pw_login_email"),
        "cardLabel": tt("pw_pay_card"),
    }
    return _UI_JS.replace("__L__", json.dumps(labels, ensure_ascii=False).replace("</", "<\\/")) + errors.error_js(tt)
