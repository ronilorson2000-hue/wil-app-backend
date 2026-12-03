"""
Connexion par code envoyé par e-mail, pour les comptes créés au paiement par mobile money (SasPay).

Un client qui a payé par mobile money n'a pas de compte Whop : pour retrouver son accès sur un autre appareil (ou après
avoir vidé son navigateur), il saisit son e-mail, reçoit un code à 6 chiffres valable 10 minutes, et le saisit.

Sécurité :
  - le code n'est jamais stocké en clair (empreinte HMAC liée à l'e-mail) ;
  - 5 essais maximum par code, un seul code actif par e-mail, code supprimé après usage ;
  - limites de débit par adresse IP et par e-mail ;
  - la réponse est la même que le compte existe ou non (on ne révèle pas qui a un compte).

Variables d'environnement : RESEND_API_KEY (clé d'envoi Resend) et MAIL_FROM (ex. « Wil App <no-reply@wilapp.tech> »).
Sans elles, la fonction est cachée. Table Supabase : login_codes (voir supabase/schema.sql).
"""

import asyncio
import hashlib
import hmac
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import parse_qs, quote

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import paywall, ratelimit, saspay
from app.db import get_supabase

router = APIRouter()

CODE_TTL_MINUTES = 10
MAX_ATTEMPTS = 5
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,24}$")

_T = {
    "fr": dict(title="Se connecter avec mon e-mail", sub="Entre l'e-mail utilisé pour ton paiement par mobile money : nous t'envoyons un code à 6 chiffres.",
               email="Ton e-mail", send="Recevoir le code", code_t="Entre ton code", code_s="Si un compte existe pour {email}, un code à 6 chiffres vient d'être envoyé (valable 10 minutes). Pense à regarder tes courriers indésirables.",
               code="Code à 6 chiffres", verify="Valider", bad="Code incorrect ou expiré.", resend="Recevoir un nouveau code", back="Retour",
               na="La connexion par e-mail n'est pas disponible pour le moment.", bad_email="Adresse e-mail invalide.",
               subject="Ton code Wil App : {code}", body="Ton code de connexion Wil App est {code}. Il est valable 10 minutes. Si tu n'as rien demandé, ignore ce message."),
    "en": dict(title="Sign in with my e-mail", sub="Enter the e-mail you used for your mobile money payment: we'll send you a 6-digit code.",
               email="Your e-mail", send="Get the code", code_t="Enter your code", code_s="If an account exists for {email}, a 6-digit code has just been sent (valid for 10 minutes). Check your spam folder too.",
               code="6-digit code", verify="Confirm", bad="Wrong or expired code.", resend="Get a new code", back="Back",
               na="E-mail sign-in is not available right now.", bad_email="Invalid e-mail address.",
               subject="Your Wil App code: {code}", body="Your Wil App sign-in code is {code}. It is valid for 10 minutes. If you did not ask for it, ignore this message."),
    "de": dict(title="Mit meiner E-Mail anmelden", sub="Gib die E-Mail ein, die du für die Mobile-Money-Zahlung verwendet hast: Wir senden dir einen 6-stelligen Code.",
               email="Deine E-Mail", send="Code erhalten", code_t="Gib deinen Code ein", code_s="Falls ein Konto für {email} existiert, wurde soeben ein 6-stelliger Code gesendet (10 Minuten gültig). Schau auch im Spam-Ordner nach.",
               code="6-stelliger Code", verify="Bestätigen", bad="Falscher oder abgelaufener Code.", resend="Neuen Code erhalten", back="Zurück",
               na="Die Anmeldung per E-Mail ist derzeit nicht verfügbar.", bad_email="Ungültige E-Mail-Adresse.",
               subject="Dein Wil-App-Code: {code}", body="Dein Wil-App-Anmeldecode lautet {code}. Er ist 10 Minuten gültig. Falls du ihn nicht angefordert hast, ignoriere diese Nachricht."),
    "es": dict(title="Iniciar sesión con mi correo", sub="Introduce el correo que usaste para tu pago con mobile money: te enviaremos un código de 6 dígitos.",
               email="Tu correo", send="Recibir el código", code_t="Introduce tu código", code_s="Si existe una cuenta para {email}, se acaba de enviar un código de 6 dígitos (válido 10 minutos). Revisa también el spam.",
               code="Código de 6 dígitos", verify="Confirmar", bad="Código incorrecto o caducado.", resend="Recibir un nuevo código", back="Volver",
               na="El inicio de sesión por correo no está disponible por ahora.", bad_email="Correo no válido.",
               subject="Tu código de Wil App: {code}", body="Tu código de acceso a Wil App es {code}. Es válido 10 minutos. Si no lo pediste, ignora este mensaje."),
    "pt": dict(title="Entrar com o meu e-mail", sub="Indique o e-mail usado no pagamento por mobile money: enviamos-lhe um código de 6 dígitos.",
               email="O seu e-mail", send="Receber o código", code_t="Introduza o seu código", code_s="Se existir uma conta para {email}, foi enviado agora um código de 6 dígitos (válido 10 minutos). Veja também o spam.",
               code="Código de 6 dígitos", verify="Confirmar", bad="Código incorreto ou expirado.", resend="Receber um novo código", back="Voltar",
               na="O início de sessão por e-mail não está disponível de momento.", bad_email="E-mail inválido.",
               subject="O seu código Wil App: {code}", body="O seu código de acesso à Wil App é {code}. É válido 10 minutos. Se não o pediu, ignore esta mensagem."),
    "it": dict(title="Accedi con la mia e-mail", sub="Inserisci l'e-mail usata per il pagamento con mobile money: ti invieremo un codice di 6 cifre.",
               email="La tua e-mail", send="Ricevi il codice", code_t="Inserisci il tuo codice", code_s="Se esiste un account per {email}, è stato appena inviato un codice di 6 cifre (valido 10 minuti). Controlla anche lo spam.",
               code="Codice di 6 cifre", verify="Conferma", bad="Codice errato o scaduto.", resend="Ricevi un nuovo codice", back="Indietro",
               na="L'accesso via e-mail non è disponibile al momento.", bad_email="E-mail non valida.",
               subject="Il tuo codice Wil App: {code}", body="Il tuo codice di accesso a Wil App è {code}. È valido 10 minuti. Se non l'hai richiesto, ignora questo messaggio."),
}


def enabled() -> bool:
    return bool(os.getenv("RESEND_API_KEY", "").strip() and os.getenv("MAIL_FROM", "").strip() and saspay.enabled())


def _hash(email: str, code: str) -> str:
    return hmac.new(paywall._secret(), f"login:{email}:{code}".encode(), hashlib.sha256).hexdigest()


async def _send_mail(to: str, subject: str, text: str) -> bool:
    html = ('<div style="font-family:system-ui,sans-serif;font-size:16px;color:#0F172A">'
            f'<p>{escape(text)}</p></div>')
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            response = await client.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {os.getenv('RESEND_API_KEY', '').strip()}"},
                json={"from": os.getenv("MAIL_FROM", "").strip(), "to": [to], "subject": subject, "text": text, "html": html},
            )
        if response.status_code not in (200, 201, 202):
            print(f"[login_code] envoi refusé {response.status_code}: {response.text[:200]}")
            return False
        return True
    except Exception as exc:
        print(f"[login_code] envoi impossible : {str(exc)[:160]}")
        return False


def _store_code(email: str, code: str) -> None:
    sb = get_supabase()
    expires = (datetime.now(timezone.utc) + timedelta(minutes=CODE_TTL_MINUTES)).isoformat()
    sb.table("login_codes").upsert({"email": email, "code_hash": _hash(email, code), "expires_at": expires, "attempts": 0}).execute()


def _check_code(email: str, code: str) -> bool:
    """Vrai si le code est le bon (et le supprime). Compte chaque essai ; au-delà de 5, le code est détruit."""
    sb = get_supabase()
    res = sb.table("login_codes").select("code_hash,expires_at,attempts").eq("email", email).limit(1).execute()
    if not res.data:
        return False
    row = res.data[0]
    expires = datetime.fromisoformat(str(row["expires_at"]).replace("Z", "+00:00"))
    attempts = int(row.get("attempts") or 0)
    if expires < datetime.now(timezone.utc) or attempts >= MAX_ATTEMPTS:
        sb.table("login_codes").delete().eq("email", email).execute()
        return False
    if hmac.compare_digest(str(row["code_hash"]), _hash(email, code)):
        sb.table("login_codes").delete().eq("email", email).execute()
        return True
    sb.table("login_codes").update({"attempts": attempts + 1}).eq("email", email).execute()
    return False


def _account_exists(email: str) -> bool:
    sb = get_supabase()
    res = sb.table("mobile_access").select("uid").eq("uid", saspay.uid_for(email)).limit(1).execute()
    return bool(res.data)


def _form(request: Request, kind: str, to: str, email: str = "", error: str = "") -> HTMLResponse:
    lang = saspay._lang(request)
    s = _T.get(lang, _T["fr"])
    err = f'<p class="err">{escape(error)}</p>' if error else ""
    back = f'<p><a href="{escape(to)}">{escape(s["back"])}</a></p>'
    if kind == "email":
        body = (f'<h1>{escape(s["title"])}</h1><p>{escape(s["sub"])}</p>{err}'
                f'<form method="post" action="/login/code"><input type="hidden" name="to" value="{escape(to)}">'
                f'<label for="e">{escape(s["email"])}</label><input id="e" type="email" name="email" required maxlength="254" autocomplete="email" value="{escape(email)}">'
                f'<button class="btn" type="submit">{escape(s["send"])}</button></form>{back}')
    else:
        body = (f'<h1>{escape(s["code_t"])}</h1><p>{escape(s["code_s"].format(email=email))}</p>{err}'
                f'<form method="post" action="/login/code/verify"><input type="hidden" name="to" value="{escape(to)}">'
                f'<input type="hidden" name="email" value="{escape(email)}">'
                f'<label for="c">{escape(s["code"])}</label><input id="c" type="text" name="code" required inputmode="numeric" autocomplete="one-time-code" pattern="[0-9]{{6}}" maxlength="6" style="letter-spacing:6px;font-size:22px;text-align:center">'
                f'<button class="btn" type="submit">{escape(s["verify"])}</button></form>'
                f'<p><a href="/login/code?to={quote(to, safe="")}">{escape(s["resend"])}</a></p>')
    return saspay._page(lang, body)


def _na(request: Request, to: str) -> HTMLResponse:
    lang = saspay._lang(request)
    s = _T.get(lang, _T["fr"])
    return saspay._page(lang, f'<h1>{escape(s["title"])}</h1><p>{escape(s["na"])}</p><p><a href="{escape(to)}">{escape(s["back"])}</a></p>')


def _read_form(body: bytes) -> dict:
    return {k: v[0] for k, v in parse_qs(body.decode("utf-8", "ignore"), keep_blank_values=True).items()}


@router.get("/login/code", response_class=HTMLResponse)
async def login_code_form(request: Request, to: str = "/app"):
    target = paywall.safe_return_path(to)
    return _form(request, "email", target) if enabled() else _na(request, target)


@router.post("/login/code", response_class=HTMLResponse)
async def login_code_send(request: Request):
    form = _read_form(await request.body())
    target = paywall.safe_return_path(form.get("to"))
    if not enabled():
        return _na(request, target)
    email = (form.get("email") or "").strip().lower()
    s = _T.get(saspay._lang(request), _T["fr"])
    if not _EMAIL.match(email):
        return _form(request, "email", target, email, s["bad_email"])
    ratelimit.check(request, "login-code", 10, window=3600)
    ratelimit.check(request, "login-code-email", 4, window=3600, ident=email)
    if await asyncio.to_thread(_account_exists, email):
        code = f"{secrets.randbelow(1_000_000):06d}"
        await asyncio.to_thread(_store_code, email, code)
        await _send_mail(email, s["subject"].format(code=code), s["body"].format(code=code))
    return _form(request, "code", target, email)  # même réponse que le compte existe ou non


@router.post("/login/code/verify", response_class=HTMLResponse)
async def login_code_verify(request: Request):
    form = _read_form(await request.body())
    target = paywall.safe_return_path(form.get("to"))
    if not enabled():
        return _na(request, target)
    email = (form.get("email") or "").strip().lower()
    code = re.sub(r"\D", "", form.get("code") or "")
    s = _T.get(saspay._lang(request), _T["fr"])
    ratelimit.check(request, "login-verify", 30, window=3600)
    if not _EMAIL.match(email) or len(code) != 6 or not await asyncio.to_thread(_check_code, email, code):
        return _form(request, "code", target, email, s["bad"])
    response = RedirectResponse(target, status_code=303)
    paywall._grant_login(response, saspay.uid_for(email), email)
    return response


@router.get("/internal/mail-test", include_in_schema=False)
async def mail_test(key: str = "", to: str = ""):
    """Envoie un e-mail de test (réservé : exige la clé STATS_KEY) pour vérifier Resend sans avoir de compte client."""
    from fastapi import HTTPException
    expected = os.getenv("STATS_KEY", "").strip()
    if not expected or not hmac.compare_digest(expected.encode(), key.encode()):
        raise HTTPException(status_code=404, detail="Introuvable.")
    to = to.strip().lower()
    if not enabled() or not _EMAIL.match(to):
        return {"sent": False, "why": "mail-non-configure-ou-adresse-invalide"}
    ok = await _send_mail(to, "Test Wil App", "Ceci est un e-mail de test de Wil App. Si tu le lis, l'envoi fonctionne.")
    return {"sent": ok}
