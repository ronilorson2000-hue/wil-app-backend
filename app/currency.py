"""
Devises locales des pays où le paiement par mobile money (SasPay) est disponible.

Dans ces pays, les prix sont AFFICHÉS et FACTURÉS dans la monnaie du pays (franc CFA, naira, cedi, shilling...), calculés à
partir du prix en euros du palier du pays. Ailleurs, le prix reste en euros (paiement par carte via Whop).

  - Le franc CFA (XOF/XAF) est lié à l'euro : taux fixe officiel, jamais de variation.
  - Les autres devises suivent le taux du jour (source gratuite, mise à jour toutes les 6 heures en arrière-plan). Si la
    source ne répond pas, le dernier taux connu est gardé, et à défaut les taux de secours ci-dessous.
  - Le serveur recalcule le montant au moment du paiement avec la même fonction : le navigateur n'envoie jamais de prix.

Réglages facultatifs (variables d'environnement) :
  WIL_RATE_<DEVISE>=1500     force le taux (unités locales pour 1 €), ex. WIL_RATE_NGN=1500 ; remplace le taux du jour
  WIL_LIVE_RATES=off         n'utilise jamais le taux du jour (taux de secours ou WIL_RATE_*)
"""

import math
import os
import threading
import time

import httpx

# Pays où SasPay propose un réseau mobile money actif (catalogue officiel SasPay) -> devise du pays.
COUNTRY_CURRENCY: dict[str, str] = {
    "BF": "XOF", "BJ": "XOF", "CI": "XOF", "ML": "XOF", "NE": "XOF", "SN": "XOF", "TG": "XOF",  # Afrique de l'Ouest (franc CFA)
    "CM": "XAF",                                                                                  # Afrique centrale (franc CFA)
    "CD": "CDF", "GH": "GHS", "GN": "GNF", "KE": "KES", "MW": "MWK", "NG": "NGN",
    "RW": "RWF", "TZ": "TZS", "UG": "UGX", "ZM": "ZMW",
}

_FIXED = {"XOF": 655.957, "XAF": 655.957}  # parité fixe avec l'euro
# Taux de secours (unités locales pour 1 €), relevés le 2026-12-04 : utilisés seulement si le taux du jour est inaccessible.
_FALLBACK = {
    "NGN": 1470.0, "GHS": 12.8, "KES": 141.0, "UGX": 4650.0, "TZS": 2900.0,
    "RWF": 1600.0, "ZMW": 23.0, "MWK": 1880.0, "GNF": 9600.0, "CDF": 2500.0,
}

# Écriture du prix : {n} = montant avec séparateur de milliers.
_FORMAT = {
    "XOF": "{n} FCFA", "XAF": "{n} FCFA", "NGN": "₦{n}", "GHS": "GH₵{n}", "KES": "KSh {n}", "UGX": "USh {n}",
    "TZS": "TSh {n}", "RWF": "{n} RWF", "ZMW": "ZMW {n}", "MWK": "MK {n}", "GNF": "{n} GNF", "CDF": "{n} FC",
}

_RATE_URLS = (
    "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/eur.min.json",
    "https://latest.currency-api.pages.dev/v1/currencies/eur.min.json",
)
_TTL = 6 * 3600       # le taux du jour est relu toutes les 6 heures
_RETRY = 15 * 60      # après un échec, nouvel essai dans 15 minutes
_live: dict[str, float] = {}
_next_refresh = 0.0
_refreshing = False
_lock = threading.Lock()


def for_country(country: str) -> str | None:
    """Devise locale du pays (code ISO à 2 lettres) si SasPay y est disponible, sinon None (prix en euros)."""
    return COUNTRY_CURRENCY.get((country or "").upper())


def _refresh() -> None:
    global _next_refresh, _refreshing
    got: dict[str, float] = {}
    for url in _RATE_URLS:
        try:
            data = httpx.get(url, timeout=5).json().get("eur", {})
            for cur in _FALLBACK:
                value = float(data.get(cur.lower(), 0))
                if value > 0:
                    got[cur] = value
            if got:
                break
        except Exception:
            continue
    with _lock:
        if got:
            _live.update(got)
        _next_refresh = time.time() + (_TTL if got else _RETRY)
        _refreshing = False


def rate(cur: str) -> float:
    """Unités de `cur` pour 1 € (réglage > parité fixe > taux du jour > taux de secours)."""
    global _refreshing
    try:
        forced = float(os.getenv(f"WIL_RATE_{cur}", "").strip() or 0)
    except ValueError:
        forced = 0.0
    if forced > 0:
        return forced
    if cur in _FIXED:
        return _FIXED[cur]
    if os.getenv("WIL_LIVE_RATES", "").strip().lower() not in ("0", "off", "false", "no"):
        with _lock:
            start = not _refreshing and time.time() >= _next_refresh
            if start:
                _refreshing = True
        if start:
            threading.Thread(target=_refresh, daemon=True).start()
    return _live.get(cur) or _FALLBACK.get(cur, 1.0)


def local_amount(eur: float, cur: str) -> int:
    """Montant en devise locale, arrondi à la hausse à un chiffre « propre » (jamais de centimes)."""
    value = eur * rate(cur)
    if cur in _FIXED:
        return int(math.ceil(value / 5.0) * 5)  # franc CFA : multiple de 5
    whole = int(math.ceil(value))
    if whole < 1000:
        return whole
    step = 10 ** (len(str(whole)) - 3)  # 3 chiffres significatifs, ex. 21 013 -> 21 100
    return int(math.ceil(whole / step) * step)


def fmt(amount: int, cur: str) -> str:
    n = f"{int(amount):,}".replace(",", " ")
    return _FORMAT.get(cur, "{n} " + cur).replace("{n}", n)


def price_label(eur: float, cur: str) -> str:
    return fmt(local_amount(eur, cur), cur)
