"""
Second moyen de paiement : mobile money via SasPay (Afrique de l'Ouest et du Centre, zones franc CFA).

Fonctionnement (en bref) :
  1. Le visiteur choisit « Payer par mobile money », saisit son e-mail et son nom : son compte Wil App est créé à ce
     moment-là (identifiant dérivé de l'e-mail), comme Whop le fait à son paiement.
  2. Le serveur crée une session de paiement SasPay au prix du pays (en euros, converti en FCFA au taux fixe
     1 € = 655,957 FCFA) et envoie le client sur la page de paiement SasPay.
  3. De retour, le serveur interroge SasPay avec sa clé secrète (jamais de confiance dans l'adresse de retour) ; si c'est
     payé, l'accès est ouvert pour 30 jours ou 1 an (pas de prélèvement automatique : le client repaie quand il veut)
     et le client est connecté. Le webhook SasPay sert de filet : il relit les paiements en attente.

Variables d'environnement :
  SASPAY_API_KEY          clé secrète (sk_test_… = bac à sable, sk_live_… = réel). Vide = fonction cachée.
  SASPAY_WEBHOOK_SECRET   secret de signature du webhook (facultatif mais recommandé)
  SASPAY_API_BASE         adresse de l'API (par défaut : déduite de la clé)
Tables Supabase : mobile_access, mobile_payments (voir supabase/schema.sql).
"""

import asyncio
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import parse_qs, quote

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app import credits, email_check, geo_pricing, paywall, plans, ratelimit
from app.db import get_supabase
from app.translations import DEFAULT_LANG, SUPPORTED_LANGS, t

router = APIRouter()

UID_PREFIX = "sp_"
FCFA_PER_EUR = 655.957  # taux fixe officiel (le franc CFA est lié à l'euro)
_XOF = {"BJ", "BF", "CI", "GW", "ML", "NE", "SN", "TG"}   # Afrique de l'Ouest
_XAF = {"CM", "CF", "TD", "CG", "GQ", "GA"}               # Afrique centrale
_PLAN_DAYS = {"monthly": 30, "yearly": 365}
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,24}$")
_PAID = {"SUCCESS", "SUCCEEDED", "PAID", "COMPLETED", "CONFIRMED"}
_FAILED = {"FAILED", "CANCELLED", "CANCELED", "EXPIRED", "REJECTED", "DECLINED"}
_access_cache: dict[str, tuple[float, bool]] = {}
_unknown_logged: set[str] = set()


# ----------------------------------------------------------------- réglages
def _key() -> str:
    return os.getenv("SASPAY_API_KEY", "").strip()


def _api_base() -> str:
    custom = os.getenv("SASPAY_API_BASE", "").strip().rstrip("/")
    if custom:
        return custom
    return "https://sandbox-api.saspay.me/api/v1" if _key().startswith("sk_test_") else "https://api.saspay.me/api/v1"


def enabled() -> bool:
    return bool(_key()) and get_supabase() is not None


def currency_for(country: str) -> str | None:
    country = (country or "").upper()
    return "XOF" if country in _XOF else "XAF" if country in _XAF else None


def available_for(country: str) -> bool:
    """Le choix « mobile money » n'est proposé qu'aux visiteurs des pays en franc CFA, et seulement si SasPay est branché."""
    return enabled() and currency_for(country) is not None


def uid_for(email: str) -> str:
    return UID_PREFIX + hashlib.sha256(email.strip().lower().encode()).hexdigest()[:24]


def price_fcfa(level: str, tier: int, plan: str) -> int:
    """Prix du forfait dans le pays en FCFA : euros × taux fixe, arrondi au multiple de 5 supérieur."""
    eur = plans.amount(level, tier, plan)
    return int(math.ceil(eur * FCFA_PER_EUR / 5.0) * 5)


def _fmt(n: int) -> str:
    return f"{n:,}".replace(",", " ")


# ----------------------------------------------------------------- accès (lu par paywall.membership_status)
async def status(uid: str) -> tuple[bool, str | None]:
    cached = _access_cache.get(uid)
    if cached and time.time() - cached[0] < 30:
        return cached[1], None
    active = False
    sb = get_supabase()
    if sb:
        try:
            res = await asyncio.to_thread(lambda: sb.table("mobile_access").select("paid_until").eq("uid", uid).limit(1).execute())
            if res.data:
                until = datetime.fromisoformat(str(res.data[0]["paid_until"]).replace("Z", "+00:00"))
                active = until > datetime.now(timezone.utc)
        except Exception as exc:
            print(f"[saspay] lecture de l'accès impossible : {str(exc)[:160]}")
    _access_cache[uid] = (time.time(), active)
    return active, None


def split_plan(value: str) -> tuple[str, str]:
    """« pro:yearly » -> ("pro", "yearly") ; un ancien enregistrement « yearly » donne le forfait Pro par défaut."""
    level, _, period = str(value or "").partition(":")
    if not period:
        level, period = "pro", level
    return plans.clean_level(level), "yearly" if period == "yearly" else "monthly"


def _extend_access(sb, uid: str, email: str, plan: str) -> None:
    now = datetime.now(timezone.utc)
    start = now
    res = sb.table("mobile_access").select("paid_until").eq("uid", uid).limit(1).execute()
    if res.data:
        current = datetime.fromisoformat(str(res.data[0]["paid_until"]).replace("Z", "+00:00"))
        start = max(now, current)
    until = start + timedelta(days=_PLAN_DAYS.get(plan, 30))
    sb.table("mobile_access").upsert({"uid": uid, "email": email, "paid_until": until.isoformat()}).execute()
    _access_cache.pop(uid, None)


def _apply_payment(session_id: str) -> bool:
    """Marque le paiement comme réglé et ouvre l'accès, UNE seule fois (la mise à jour ne réussit que sur « pending »)."""
    sb = get_supabase()
    if not sb:
        return False
    claimed = (
        sb.table("mobile_payments")
        .update({"status": "paid", "applied_at": datetime.now(timezone.utc).isoformat()})
        .eq("session_id", session_id).eq("status", "pending").execute()
    )
    if not claimed.data:
        return False
    row = claimed.data[0]
    level, period = split_plan(row["plan"])
    _extend_access(sb, row["uid"], row["email"], period)
    credits.record_level_sync(row["uid"], level, period)
    print(f"[saspay] paiement confirmé ({row['plan']}) pour {row['uid']}")
    return True


# ----------------------------------------------------------------- appels SasPay
def _headers() -> dict:
    return {"Authorization": f"Bearer {_key()}", "Content-Type": "application/json"}


def _read_status(payload: dict) -> str:
    """'paid' | 'failed' | 'pending' d'après la réponse de /checkout-sessions/{id}/status/ (lecture tolérante)."""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    tx = data.get("transaction") if isinstance(data.get("transaction"), dict) else {}
    candidates = [tx.get("status"), data.get("transaction_status"), data.get("payment_status"), data.get("status")]
    for value in candidates:
        label = str(value or "").upper()
        if label in _PAID:
            return "paid"
        if label in _FAILED:
            return "failed"
    seen = ",".join(str(v) for v in candidates if v)
    if seen and seen not in _unknown_logged and len(_unknown_logged) < 20:
        _unknown_logged.add(seen)
        print(f"[saspay] statut en attente/inconnu : {seen[:80]}")
    return "pending"


async def _fetch_status(session_id: str) -> str:
    try:
        async with httpx.AsyncClient(timeout=12) as client:
            response = await client.get(f"{_api_base()}/checkout-sessions/{quote(session_id, safe='')}/status/", headers=_headers())
        if response.status_code != 200:
            print(f"[saspay] statut HTTP {response.status_code}")
            return "pending"
        return _read_status(response.json())
    except Exception as exc:
        print(f"[saspay] statut illisible : {str(exc)[:120]}")
        return "pending"


async def _create_session(amount: int, currency: str, email: str, name: str, phone: str, country: str,
                          return_url: str, metadata: dict) -> tuple[str, str, str]:
    """(identifiant de session, adresse de paiement, motif d'échec)."""
    body = {
        "amount": f"{amount}.00", "currency": currency, "description": "Wil App",
        "customer_email": email, "customer_name": name, "return_url": return_url, "metadata": metadata,
        "fee_charge_mode": "ADD_ON",  # les frais du réseau sont payés par le client, en plus du prix
    }
    if phone:
        body["customer_phone"] = phone
    if country:
        body["country"] = country
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(f"{_api_base()}/checkout-sessions/", headers=_headers(), json=body)
        payload = response.json() if response.content else {}
    except Exception as exc:
        return "", "", f"réseau : {str(exc)[:80]}"
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    session_id = str(data.get("id") or data.get("session_id") or "")
    url = str(data.get("checkout_url") or data.get("url") or "")
    if response.status_code not in (200, 201) or not session_id or not url.startswith("https://"):
        return "", "", f"HTTP {response.status_code} {str(payload)[:120]}"
    return session_id, url, ""


# ----------------------------------------------------------------- textes de la page (6 langues)
_T = {
    "fr": dict(title="Payer par mobile money", sub="Orange Money, MTN et autres : ton compte Wil App est créé avec ton e-mail, puis tu paies sur la page sécurisée de notre partenaire.",
               email="Ton e-mail", name="Ton nom", phone="Téléphone (facultatif)", monthly="1 mois d'accès", yearly="1 an d'accès",
               fees="Les frais du réseau de paiement (variables selon le pays et le moyen choisi) s'ajoutent au montant sur la page suivante.",
               note="Paiement unique, sans renouvellement automatique : tu repayes quand tu veux prolonger.", go="Continuer vers le paiement",
               na="Le paiement par mobile money n'est pas disponible dans ton pays pour le moment.", back="Retour",
               bad_email="Adresse e-mail invalide.", bad_name="Merci d'indiquer ton nom.", fail="Le paiement n'a pas pu démarrer. Réessaie dans quelques minutes.",
               wait_t="Vérification de ton paiement…", wait_s="Confirme le paiement sur ton téléphone si on te le demande. Cette page se met à jour toute seule.",
               failed_t="Paiement non abouti", failed_s="Le paiement a été refusé ou annulé. Tu n'as pas été débité.", retry="Réessayer",
               late_t="Paiement pas encore confirmé", late_s="Si tu as bien payé, ton accès s'ouvrira dans quelques minutes : rouvre cette page.", reopen="Rouvrir cette page",
               missing="Paiement introuvable."),
    "en": dict(title="Pay with mobile money", sub="Orange Money, MTN and more: your Wil App account is created with your e-mail, then you pay on our partner's secure page.",
               email="Your e-mail", name="Your name", phone="Phone (optional)", monthly="1 month of access", yearly="1 year of access",
               fees="Payment network fees (they vary by country and payment method) are added to the amount on the next page.",
               note="One-time payment, no automatic renewal: pay again whenever you want to extend.", go="Continue to payment",
               na="Mobile money payment is not available in your country yet.", back="Back",
               bad_email="Invalid e-mail address.", bad_name="Please enter your name.", fail="The payment could not start. Try again in a few minutes.",
               wait_t="Checking your payment…", wait_s="Confirm the payment on your phone if asked. This page updates by itself.",
               failed_t="Payment not completed", failed_s="The payment was declined or cancelled. You have not been charged.", retry="Try again",
               late_t="Payment not confirmed yet", late_s="If you did pay, your access will open within minutes: reopen this page.", reopen="Reopen this page",
               missing="Payment not found."),
    "de": dict(title="Mit Mobile Money bezahlen", sub="Orange Money, MTN und mehr: Dein Wil-App-Konto wird mit deiner E-Mail erstellt, dann zahlst du auf der sicheren Seite unseres Partners.",
               email="Deine E-Mail", name="Dein Name", phone="Telefon (optional)", monthly="1 Monat Zugang", yearly="1 Jahr Zugang",
               fees="Die Gebühren des Zahlungsnetzwerks (je nach Land und Zahlungsmittel unterschiedlich) werden auf der nächsten Seite zum Betrag addiert.",
               note="Einmalige Zahlung, keine automatische Verlängerung: Du zahlst erneut, wann du verlängern möchtest.", go="Weiter zur Zahlung",
               na="Mobile-Money-Zahlung ist in deinem Land derzeit nicht verfügbar.", back="Zurück",
               bad_email="Ungültige E-Mail-Adresse.", bad_name="Bitte gib deinen Namen an.", fail="Die Zahlung konnte nicht gestartet werden. Versuche es in ein paar Minuten erneut.",
               wait_t="Zahlung wird geprüft …", wait_s="Bestätige die Zahlung auf deinem Telefon, falls verlangt. Diese Seite aktualisiert sich selbst.",
               failed_t="Zahlung nicht abgeschlossen", failed_s="Die Zahlung wurde abgelehnt oder abgebrochen. Es wurde nichts abgebucht.", retry="Erneut versuchen",
               late_t="Zahlung noch nicht bestätigt", late_s="Falls du bezahlt hast, wird dein Zugang in einigen Minuten freigeschaltet: Öffne diese Seite erneut.", reopen="Seite erneut öffnen",
               missing="Zahlung nicht gefunden."),
    "es": dict(title="Pagar con mobile money", sub="Orange Money, MTN y más: tu cuenta de Wil App se crea con tu correo y luego pagas en la página segura de nuestro socio.",
               email="Tu correo", name="Tu nombre", phone="Teléfono (opcional)", monthly="1 mes de acceso", yearly="1 año de acceso",
               fees="Las comisiones de la red de pago (varían según el país y el medio elegido) se suman al importe en la página siguiente.",
               note="Pago único, sin renovación automática: vuelves a pagar cuando quieras prolongar.", go="Continuar al pago",
               na="El pago con mobile money aún no está disponible en tu país.", back="Volver",
               bad_email="Correo no válido.", bad_name="Indica tu nombre.", fail="No se pudo iniciar el pago. Inténtalo de nuevo en unos minutos.",
               wait_t="Comprobando tu pago…", wait_s="Confirma el pago en tu teléfono si te lo piden. Esta página se actualiza sola.",
               failed_t="Pago no completado", failed_s="El pago fue rechazado o cancelado. No se te ha cobrado.", retry="Reintentar",
               late_t="Pago aún no confirmado", late_s="Si has pagado, tu acceso se abrirá en unos minutos: vuelve a abrir esta página.", reopen="Volver a abrir esta página",
               missing="Pago no encontrado."),
    "pt": dict(title="Pagar com mobile money", sub="Orange Money, MTN e outros: a sua conta Wil App é criada com o seu e-mail e depois paga na página segura do nosso parceiro.",
               email="O seu e-mail", name="O seu nome", phone="Telefone (opcional)", monthly="1 mês de acesso", yearly="1 ano de acesso",
               fees="As taxas da rede de pagamento (variam conforme o país e o meio escolhido) são acrescentadas ao valor na página seguinte.",
               note="Pagamento único, sem renovação automática: paga novamente quando quiser prolongar.", go="Continuar para o pagamento",
               na="O pagamento por mobile money ainda não está disponível no seu país.", back="Voltar",
               bad_email="E-mail inválido.", bad_name="Indique o seu nome.", fail="Não foi possível iniciar o pagamento. Tente novamente dentro de alguns minutos.",
               wait_t="A verificar o seu pagamento…", wait_s="Confirme o pagamento no seu telefone, se for pedido. Esta página atualiza-se sozinha.",
               failed_t="Pagamento não concluído", failed_s="O pagamento foi recusado ou cancelado. Não foi cobrado.", retry="Tentar novamente",
               late_t="Pagamento ainda não confirmado", late_s="Se pagou, o seu acesso abrirá dentro de alguns minutos: reabra esta página.", reopen="Reabrir esta página",
               missing="Pagamento não encontrado."),
    "it": dict(title="Paga con mobile money", sub="Orange Money, MTN e altri: il tuo account Wil App viene creato con la tua e-mail, poi paghi sulla pagina sicura del nostro partner.",
               email="La tua e-mail", name="Il tuo nome", phone="Telefono (facoltativo)", monthly="1 mese di accesso", yearly="1 anno di accesso",
               fees="Le commissioni della rete di pagamento (variano in base al paese e al metodo scelto) vengono aggiunte all'importo nella pagina successiva.",
               note="Pagamento unico, senza rinnovo automatico: paghi di nuovo quando vuoi prolungare.", go="Continua al pagamento",
               na="Il pagamento con mobile money non è ancora disponibile nel tuo paese.", back="Indietro",
               bad_email="E-mail non valida.", bad_name="Inserisci il tuo nome.", fail="Impossibile avviare il pagamento. Riprova tra qualche minuto.",
               wait_t="Verifica del pagamento…", wait_s="Conferma il pagamento sul telefono se richiesto. Questa pagina si aggiorna da sola.",
               failed_t="Pagamento non completato", failed_s="Il pagamento è stato rifiutato o annullato. Non ti è stato addebitato nulla.", retry="Riprova",
               late_t="Pagamento non ancora confermato", late_s="Se hai pagato, l'accesso si aprirà entro pochi minuti: riapri questa pagina.", reopen="Riapri questa pagina",
               missing="Pagamento non trovato."),
}

# Message affiché quand l'adresse e-mail est jetable (une seule définition pour les 6 langues)
_TEMP_EMAIL = {
    "fr": "Les adresses e-mail temporaires ne sont pas acceptées. Utilise ton adresse habituelle.",
    "en": "Temporary e-mail addresses are not accepted. Please use your regular address.",
    "de": "Temporäre E-Mail-Adressen werden nicht akzeptiert. Bitte verwende deine normale Adresse.",
    "es": "No se aceptan correos temporales. Usa tu dirección habitual.",
    "pt": "Não são aceites e-mails temporários. Use o seu endereço habitual.",
    "it": "Gli indirizzi e-mail temporanei non sono accettati. Usa il tuo indirizzo abituale.",
}
for _l, _m in _TEMP_EMAIL.items():
    _T[_l]["temp_email"] = _m
_STYLE = (
    "<style>body{font-family:system-ui,sans-serif;max-width:460px;margin:48px auto;padding:0 20px;color:#0F172A}"
    "h1{font-size:22px;margin:0 0 8px}p{line-height:1.5;color:#475569}label{display:block;font-weight:600;font-size:14px;margin:14px 0 4px}"
    "input[type=email],input[type=text],input[type=tel]{width:100%;box-sizing:border-box;padding:12px;border:1.5px solid #CBD5E1;border-radius:10px;font-size:16px}"
    ".opt{display:block;border:1.5px solid #C4B5FD;border-radius:12px;padding:12px 14px;margin:8px 0;cursor:pointer;font-weight:600}"
    ".opt small{display:block;font-weight:500;color:#64748B}.opt input{margin-right:8px}"
    ".btn{display:block;width:100%;text-align:center;margin-top:18px;padding:15px;border-radius:12px;background:#2563EB;color:#fff;border:0;"
    "font-weight:700;font-size:17px;text-decoration:none;cursor:pointer;box-sizing:border-box}.btn:hover{background:#7C3AED}"
    ".err{color:#DC2626;font-weight:600;font-size:14px}.note{font-size:13px}a{color:#2563EB}"
    ".spin{width:44px;height:44px;margin:0 auto 18px;border:5px solid #DBEAFE;border-top-color:#2563EB;border-radius:50%;animation:s .9s linear infinite}"
    "@keyframes s{to{transform:rotate(360deg)}}.c{text-align:center}</style>"
)


def _lang(request: Request) -> str:
    lang = request.cookies.get("wil_lang", "")
    return lang if lang in SUPPORTED_LANGS else DEFAULT_LANG


def _page(lang: str, body: str, extra_head: str = "") -> HTMLResponse:
    html = (f'<!DOCTYPE html><html lang="{lang}"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<meta name="robots" content="noindex"><title>Wil App</title>{_STYLE}{extra_head}</head><body>{body}</body></html>')
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


def _form_page(request: Request, to: str, plan: str, error: str = "", email: str = "", name: str = "", phone: str = "", why: str = "",
               level: str = "pro") -> HTMLResponse:
    lang = _lang(request)
    s = _T.get(lang, _T["fr"])
    country = geo_pricing.country_of(request.headers)
    if not available_for(country):
        return _page(lang, f'<h1>{escape(s["title"])}</h1><p>{escape(s["na"])}</p><p><a href="{escape(to)}">{escape(s["back"])}</a></p>')
    tier = geo_pricing.tier_for(country)
    auth = paywall.read_auth(request)
    email = email or (auth.get("email") if auth and str(auth.get("uid", "")).startswith(UID_PREFIX) else "") or ""
    cur_label = "FCFA"

    level = plans.clean_level(level)
    level_name = t(lang, {"discovery": "plan_disc_name", "pro": "plan_pro_name", "elite": "plan_elite_name"}[level])

    def option(value: str, label: str) -> str:
        eur = plans.amount(level, tier, value)
        checked = " checked" if plan == value else ""
        return (f'<label class="opt"><input type="radio" name="plan" value="{value}"{checked}>{escape(label)} — {_fmt(price_fcfa(level, tier, value))} {cur_label}'
                f'<small>≈ {plans.fmt_eur(eur)}</small></label>')

    err = f'<p class="err">{escape(error)}</p>' if error else ""
    body = (
        f'<h1>{escape(s["title"])}</h1><p><strong>{escape(level_name)}</strong> · {escape(t(lang, "plan_credits").format(n=plans.credits_for(level)))}</p><p>{escape(s["sub"])}</p>{err}'
        f'<form method="post" action="/subscribe/mobile"><input type="hidden" name="to" value="{escape(to)}"><input type="hidden" name="level" value="{level}">'
        f'{option("monthly", s["monthly"])}{option("yearly", s["yearly"])}'
        f'<label for="e">{escape(s["email"])}</label><input id="e" type="email" name="email" required maxlength="254" autocomplete="email" value="{escape(email)}">'
        f'<label for="n">{escape(s["name"])}</label><input id="n" type="text" name="name" required maxlength="80" autocomplete="name" value="{escape(name)}">'
        f'<label for="p">{escape(s["phone"])}</label><input id="p" type="tel" name="phone" maxlength="20" autocomplete="tel" value="{escape(phone)}">'
        f'<p class="note">{escape(s["note"])}</p><p class="note">{escape(s["fees"])}</p><button class="btn" type="submit">{escape(s["go"])}</button></form>'
        f'<p><a href="{escape(to)}">{escape(s["back"])}</a></p>'
    )
    from app import login_code
    if login_code.enabled():
        body += f'<p><a href="/login/code?to={quote(to, safe="")}">✉️ {escape(login_code._T.get(lang, login_code._T["fr"])["title"])}</a></p>'
    page = _page(lang, body)
    if why:  # motif court (aucun secret) pour le diagnostic
        page.headers["X-Wil-Mobile"] = re.sub(r"[^A-Za-z0-9 ._:,-]", "-", why)[:160]
    return page


# ----------------------------------------------------------------- routes
@router.get("/subscribe/mobile", response_class=HTMLResponse)
async def mobile_form(request: Request, to: str = "/app", plan: str = "monthly", level: str = "pro"):
    target = paywall.safe_return_path(to)
    return _form_page(request, target, "yearly" if plan == "yearly" else "monthly", level=level)


@router.post("/subscribe/mobile")
async def mobile_start(request: Request):
    form = {k: v[0] for k, v in parse_qs((await request.body()).decode("utf-8", "ignore"), keep_blank_values=True).items()}
    target = paywall.safe_return_path(form.get("to"))
    plan = "yearly" if form.get("plan") == "yearly" else "monthly"
    level = plans.clean_level(form.get("level"))
    email = (form.get("email") or "").strip().lower()
    name = re.sub(r"\s+", " ", (form.get("name") or "")).strip()[:80]
    phone = re.sub(r"[^0-9+]", "", form.get("phone") or "")[:20]
    lang = _lang(request)
    s = _T.get(lang, _T["fr"])
    country = geo_pricing.country_of(request.headers)
    if not available_for(country):
        return _form_page(request, target, plan, level=level)
    ratelimit.check(request, "mobile-pay", 12, window=3600)
    if not _EMAIL.match(email):
        return _form_page(request, target, plan, s["bad_email"], email, name, phone, level=level)
    if email_check.is_disposable(email):
        return _form_page(request, target, plan, s["temp_email"], email, name, phone, level=level)
    if len(name) < 2:
        return _form_page(request, target, plan, s["bad_name"], email, name, phone, level=level)
    tier = geo_pricing.tier_for(country)
    amount = price_fcfa(level, tier, plan)
    ref = secrets.token_urlsafe(16)
    uid = uid_for(email)
    return_url = f"{paywall._site_url()}/subscribe/mobile/done?r={ref}&to={quote(target, safe='')}"
    session_id, url, why = await _create_session(
        amount, currency_for(country) or "XOF", email, name, phone, country, return_url,
        {"wil_uid": uid, "wil_plan": plan, "wil_level": level, "wil_ref": ref, "wil_tier": str(tier)},
    )
    if not session_id:
        print(f"[saspay] session impossible : {why}")
        return _form_page(request, target, plan, s["fail"], email, name, phone, "session:" + why, level=level)
    sb = get_supabase()
    try:
        await asyncio.to_thread(lambda: sb.table("mobile_payments").insert({
            "session_id": session_id, "ref": ref, "uid": uid, "email": email, "plan": f"{level}:{plan}",
            "amount": amount, "currency": currency_for(country) or "XOF", "status": "pending",
        }).execute())
    except Exception as exc:
        print(f"[saspay] enregistrement du paiement impossible : {str(exc)[:160]}")
        return _form_page(request, target, plan, s["fail"], email, name, phone, "db:" + str(exc)[:120], level=level)
    return RedirectResponse(url, status_code=303)


def _payment_by_ref(ref: str) -> dict | None:
    sb = get_supabase()
    if not sb or not re.fullmatch(r"[A-Za-z0-9_-]{10,40}", ref or ""):
        return None
    res = sb.table("mobile_payments").select("*").eq("ref", ref).limit(1).execute()
    return res.data[0] if res.data else None


@router.get("/subscribe/mobile/done", response_class=HTMLResponse)
async def mobile_done(request: Request, r: str = "", to: str = "/app", poll: str = ""):
    """Retour de SasPay : vérifie le paiement auprès de SasPay (clé secrète), ouvre l'accès, connecte le client."""
    target = paywall.safe_return_path(to)
    lang = _lang(request)
    s = _T.get(lang, _T["fr"])
    no_store = {"Cache-Control": "no-store"}
    payment = await asyncio.to_thread(_payment_by_ref, r) if enabled() else None
    if not payment:
        if poll:
            return JSONResponse({"status": "missing"}, headers=no_store)
        return _page(lang, f'<h1>{escape(s["missing"])}</h1><p><a href="{escape(target)}">{escape(s["back"])}</a></p>')

    if poll:
        state = "paid" if payment["status"] == "paid" else await _fetch_status(payment["session_id"])
        if state == "paid" and payment["status"] != "paid":
            await asyncio.to_thread(_apply_payment, payment["session_id"])
        if state == "paid":
            response = JSONResponse({"status": "ok", "to": target}, headers=no_store)
            paywall._grant_login(response, payment["uid"], payment["email"])
            return response
        if state == "failed":
            sb = get_supabase()
            await asyncio.to_thread(lambda: sb.table("mobile_payments").update({"status": "failed"}).eq("session_id", payment["session_id"]).eq("status", "pending").execute())
        return JSONResponse({"status": "failed" if state == "failed" else "waiting"}, headers=no_store)

    here = f"/subscribe/mobile/done?r={quote(r, safe='')}&to={quote(target, safe='')}"
    retry = f"/subscribe/mobile?to={quote(target, safe='')}&level={split_plan(payment['plan'])[0]}&plan={split_plan(payment['plan'])[1]}"
    texts = {k: s[k] for k in ("failed_t", "failed_s", "retry", "late_t", "late_s", "reopen")}
    body = (
        f'<div class="c"><div class="spin" id="sp"></div><h1 id="t">{escape(s["wait_t"])}</h1><p id="s">{escape(s["wait_s"])}</p>'
        f'<a class="btn" id="a" href="#" style="display:none"></a></div>'
        f'<script>(function(){{var T={json.dumps(texts, ensure_ascii=False)};var tries=0;'
        f'function show(t,s,label,href){{document.getElementById("sp").style.display="none";document.getElementById("t").textContent=t;'
        f'document.getElementById("s").textContent=s;var a=document.getElementById("a");a.textContent=label;a.href=href;a.style.display="block";}}'
        f'function next(){{tries+=1;if(tries>=100){{show(T.late_t,T.late_s,T.reopen,{json.dumps(here)});}}else{{setTimeout(tick,3000);}}}}'
        f'function tick(){{fetch({json.dumps(here + "&poll=1")},{{cache:"no-store",credentials:"same-origin"}}).then(function(x){{return x.json();}})'
        f'.then(function(d){{if(d.status==="ok"){{location.replace(d.to);}}else if(d.status==="failed"||d.status==="missing"){{show(T.failed_t,T.failed_s,T.retry,{json.dumps(retry)});}}else{{next();}}}}).catch(next);}}'
        f'tick();}})();</script>'
    )
    return _page(lang, body)


def _signature_ok(headers, body: bytes) -> bool:
    secret = os.getenv("SASPAY_WEBHOOK_SECRET", "").strip()
    given = (headers.get("x-webhook-signature") or "").strip().lower()
    stamp = (headers.get("x-webhook-timestamp") or "").strip()
    if not secret or not given or not stamp.isdigit() or abs(time.time() - int(stamp)) > 300:
        return False
    expected = hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(given, expected)


@router.post("/webhooks/saspay")
async def saspay_webhook(request: Request):
    """
    SasPay prévient d'un paiement réussi. Le message ne contient pas notre référence : on s'en sert donc seulement comme
    déclencheur et on relit auprès de SasPay (clé secrète) les paiements en attente des dernières 24 h.
    """
    body = await request.body()
    # Toujours répondre 200 (SasPay envoie un message d'essai à la création du webhook et refuse une adresse qui répond
    # une erreur) ; mais rien n'est fait sans signature valide, et même alors le message ne sert que de déclencheur.
    if not _signature_ok(request.headers, body):
        return JSONResponse({"ok": True, "ignored": True})
    sb = get_supabase()
    if enabled() and sb and request.headers.get("x-webhook-event", "").startswith("transaction."):
        since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        pending = await asyncio.to_thread(
            lambda: sb.table("mobile_payments").select("session_id").eq("status", "pending").gte("created_at", since).limit(10).execute()
        )
        for row in pending.data or []:
            if await _fetch_status(row["session_id"]) == "paid":
                await asyncio.to_thread(_apply_payment, row["session_id"])
    return JSONResponse({"ok": True})
