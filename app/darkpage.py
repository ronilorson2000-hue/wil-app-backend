"""
Coque HTML sombre partagée par les petites pages « autonomes » (connexion par code,
paiement mobile money, attente d'abonnement, page d'erreur) : même style que la page
d'accueil (fond #07060F, carte en verre, texte blanc, boutons bleus -> violets).
"""

CSS = (
    "<style>@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap');"
    "html{background:#07060F;color-scheme:dark}"
    "body{margin:0;min-height:100vh;box-sizing:border-box;padding:28px 18px 40px;font-family:Inter,system-ui,sans-serif;-webkit-font-smoothing:antialiased;color:#fff;"
    "background:radial-gradient(ellipse 90% 45% at 50% 0%,rgba(37,99,235,.30) 0%,rgba(76,29,149,.18) 45%,#07060F 85%) no-repeat,#07060F}"
    ".wrap{max-width:460px;margin:0 auto}"
    ".brand{display:flex;align-items:center;justify-content:center;gap:8px;color:#fff;font-weight:800;font-size:19px;text-decoration:none;margin:6px 0 22px}"
    ".brand img{width:34px;height:34px;border-radius:50%}"
    ".card{background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.12);border-radius:24px;padding:26px 22px;backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px)}"
    "h1{font-size:23px;font-weight:800;margin:0 0 8px;color:#fff;line-height:1.25}"
    "p{line-height:1.55;color:#CBD5E1;font-size:15px}"
    "label{display:block;font-weight:600;font-size:14px;margin:14px 0 6px;color:#E2E8F0}"
    "input[type=email],input[type=text],input[type=tel]{width:100%;box-sizing:border-box;padding:13px 14px;border:1.5px solid rgba(255,255,255,.18);border-radius:12px;"
    "font-size:16px;background:rgba(255,255,255,.06);color:#fff;font-family:inherit}"
    "input::placeholder{color:#64748B}input:focus{outline:none;border-color:#7DD3FC}"
    ".opt{display:block;border:1.5px solid rgba(196,181,253,.35);border-radius:14px;padding:13px 15px;margin:9px 0;cursor:pointer;font-weight:600;color:#fff;background:rgba(255,255,255,.04)}"
    ".opt:hover{border-color:#8B5CF6}.opt small{display:block;font-weight:500;color:#94A3B8;margin-top:2px}.opt input{margin-right:8px;accent-color:#7C3AED}"
    ".btn{display:block;width:100%;text-align:center;margin-top:20px;padding:15px;border-radius:999px;background:#2563EB;color:#fff;border:0;"
    "font-weight:700;font-size:17px;text-decoration:none;cursor:pointer;box-sizing:border-box;font-family:inherit;box-shadow:0 8px 22px rgba(37,99,235,.3);transition:background .2s}"
    ".btn:hover{background:#7C3AED}"
    ".err{color:#F87171;font-weight:600;font-size:14px}.note{font-size:13px;color:#94A3B8}a{color:#7DD3FC}a:hover{color:#fff}"
    ".spin{width:44px;height:44px;margin:0 auto 18px;border:5px solid rgba(255,255,255,.15);border-top-color:#38BDF8;border-radius:50%;animation:s .9s linear infinite}"
    "@keyframes s{to{transform:rotate(360deg)}}.c{text-align:center}</style>"
)


def shell(lang: str, body: str, extra_head: str = "", title: str = "Wil App") -> str:
    """Page complète : logo, puis le contenu dans une carte en verre."""
    return (
        f'<!DOCTYPE html><html lang="{lang}"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="robots" content="noindex">'
        '<link rel="icon" type="image/x-icon" href="/favicon.ico?v=2">'
        f"<title>{title}</title>{CSS}{extra_head}</head><body>"
        '<div class="wrap"><a class="brand" href="/"><img src="/static/logo-mark.png" alt="" width="34" height="34">Wil App</a>'
        f'<div class="card">{body}</div></div></body></html>'
    )
