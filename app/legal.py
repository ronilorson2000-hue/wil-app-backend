"""
Pages juridiques (Conditions d'utilisation et Politique de confidentialité) dans les 6 langues de l'application.

Les textes vivent dans app/legal_texts/<langue>.py (fr = version de référence qui fait foi). Une langue sans texte
retombe sur l'anglais. Le rendu est ici : un seul gabarit pour toutes les langues.
"""
import html as _html
from importlib import import_module

from app.translations import SUPPORTED_LANGS

EMAIL = "contact.wilapp@proton.me"
WHATSAPP_URL = "https://wa.me/447446953451"
WHATSAPP_LABEL = "WhatsApp"
FALLBACK_LANG = "en"

LEGAL_STYLE = """
  @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');
  html { background: #07060F; }
  body { font-family: 'Inter', system-ui, sans-serif; -webkit-font-smoothing: antialiased; margin: 0; padding: 0 20px 40px; line-height: 1.7; color: #CBD5E1;
         background: radial-gradient(ellipse 80% 40% at 50% 0%, rgba(37,99,235,.28) 0%, rgba(76,29,149,.18) 45%, #07060F 80%) no-repeat, #07060F; min-height: 100vh; }
  .wrap { max-width: 760px; margin: 0 auto; padding-top: 28px; }
  .top { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 8px 8px 8px 16px; border-radius: 999px;
         background: rgba(255,255,255,.06); border: 1px solid rgba(255,255,255,.12); backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px); margin-bottom: 36px; font-size: 14px; }
  .top .brand { display: flex; align-items: center; gap: 8px; color: #fff; font-weight: 700; font-size: 17px; text-decoration: none; }
  .top .brand img { width: 30px; height: 30px; border-radius: 50%; }
  .top .back { color: #E2E8F0; font-weight: 500; text-decoration: none; padding: 8px 14px; }
  .top .back:hover { color: #fff; }
  h1 { font-size: 30px; font-weight: 800; color: #fff; line-height: 1.2; margin: 0 0 8px; }
  h2 { font-size: 20px; font-weight: 700; color: #fff; margin-top: 34px; }
  p, li { font-size: 15px; }
  em { color: #94A3B8; }
  strong { color: #fff; }
  ul { padding-left: 22px; }
  footer { margin-top: 60px; padding-top: 20px; border-top: 1px solid rgba(255,255,255,.1); color: #64748B; font-size: 13px; text-align: center; }
  a { color: #7DD3FC; }
  a:hover { color: #fff; }
"""

_cache: dict[tuple[str, str], dict] = {}


def _load(lang: str, kind: str) -> dict:
    """Texte `kind` ("TERMS" ou "PRIVACY") dans `lang`, avec repli sur l'anglais si la langue n'a pas de texte."""
    key = (lang, kind)
    if key not in _cache:
        try:
            mod = import_module(f"app.legal_texts.{lang}")
            doc = getattr(mod, kind)
        except (ImportError, AttributeError):
            mod = import_module(f"app.legal_texts.{FALLBACK_LANG}")
            doc = getattr(mod, kind)
        _cache[key] = doc
    return _cache[key]


def _fill(html: str) -> str:
    """Remplace les repères de contact par de vrais liens."""
    return (
        html.replace("{EMAIL}", f'<a href="mailto:{EMAIL}">{EMAIL}</a>')
        .replace("{WHATSAPP}", f'<a href="{WHATSAPP_URL}" target="_blank" rel="noopener">{WHATSAPP_LABEL}</a>')
    )


def render_legal(kind: str, lang: str, from_app: bool = False) -> str:
    """Page HTML complète. `kind` : "terms" ou "privacy"."""
    if lang not in SUPPORTED_LANGS:
        lang = FALLBACK_LANG
    doc = _load(lang, "TERMS" if kind == "terms" else "PRIVACY")
    other_path = "/privacy" if kind == "terms" else "/terms"
    suffix = "?from=app" if from_app else ""
    back = (f'<a class="back" href="/app#profile">{doc["back_settings"]}</a>' if from_app
            else f'<a class="back" href="/">{doc["back_home"]}</a>')

    parts = [
        "<!doctype html>",
        f'<html lang="{lang}">',
        "<head>",
        '  <meta charset="utf-8">',
        f'  <title>{_html.escape(doc["title"])} — Wil App</title>',
        '  <link rel="icon" type="image/x-icon" href="/favicon.ico">',
        '  <meta name="viewport" content="width=device-width, initial-scale=1">',
        f"  <style>{LEGAL_STYLE}</style>",
        "</head>",
        "<body>",
        '<div class="wrap">',
        f'<div class="top"><a class="brand" href="/"><img src="/static/logo-mark.png" alt="" width="30" height="30">Wil App</a>{back}</div>',
        f'<h1>{_html.escape(doc["title"])}</h1>',
        f'<p><em>{_html.escape(doc["updated"])}</em></p>',
    ]
    if doc.get("prevails"):
        parts.append(f'<p><em>{doc["prevails"]}</em></p>')
    parts.append(f'<p>{_fill(doc["intro"])}</p>')
    for heading, blocks in doc["sections"]:
        parts.append(f"<h2>{heading}</h2>")
        for block_kind, content in blocks:
            if block_kind == "ul":
                parts.append("<ul>" + "".join(f"<li>{_fill(item)}</li>" for item in content) + "</ul>")
            else:
                parts.append(f"<p>{_fill(content)}</p>")
    parts.append(f'<p><a href="{other_path}{suffix}">{doc["see_also"]}</a></p>')
    parts.append(f'<footer>{_html.escape(doc["footer"])}</footer>')
    parts.append("</div>")
    parts.append("</body>")
    parts.append("</html>")
    return "\n".join(parts)
