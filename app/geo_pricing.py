"""
Prix selon le pays du visiteur (« parité de pouvoir d'achat ») : le même abonnement coûte moins cher là où le
niveau de vie est plus bas. Le pays vient de l'en-tête `CF-IPCountry` posé par Cloudflare (le serveur Render en
est derrière) ; sans cet en-tête, ou pour un pays non listé, le visiteur voit le tarif plein : on ne baisse
jamais un prix « au hasard ».

Le prix n'est jamais lu depuis le navigateur : le serveur le recalcule à chaque demande à partir du pays détecté.

Réglages (variables d'environnement, tous facultatifs) :
  WIL_GEO_PRICING=off            désactive les prix par pays (tout le monde paie le tarif plein)
  WIL_PRICE_MONTHLY / WIL_PRICE_YEARLY            tarif plein (palier 1)
  WIL_PRICE_MONTHLY_T2 / _YEARLY_T2 (… T3, T4)    prix des autres paliers
  WIL_PRICE_CURRENCY             symbole affiché (par défaut « € ») ; la devise facturée reste l'euro
"""

import os
from contextvars import ContextVar

CURRENCY_CODE = "eur"

# Palier -> (prix mensuel, prix annuel) par défaut, en euros. Palier 1 = tarif plein.
DEFAULT_PRICES: dict[int, tuple[float, float]] = {
    1: (20.0, 75.0),
    2: (14.0, 52.0),   # environ -30 %
    3: (10.0, 38.0),   # environ -50 %
    4: (6.0, 22.0),    # environ -70 %
}

# Pays (codes ISO à 2 lettres) par palier. Tout pays absent de ces listes paie le tarif plein (palier 1).
_TIER_COUNTRIES: dict[int, set[str]] = {
    2: set(
        "ES IT PT GR CZ PL SK SI HU HR EE LV LT CY MT KR TW IL SA QA KW BH OM CL UY HK TT BB BS "
        "RE GP MQ GF YT NC PF".split()
    ),
    3: set(
        "BR MX AR TR RO BG RS ZA MY TH CN CO PE EC CR PA DO GT SV HN NI JM KZ RU UA BY GE AM AZ UZ MD AL MK BA "
        "ME XK TN MA JO LB LY IR BW NA GA GQ MU MN KG TJ TM CV SZ LS AO ZW FJ SR GY PY".split()
    ),
    4: set(
        "IN ID PH VN EG NG KE GH PK BD LK NP DZ SN CI CM CD CG MG ML BF NE TG BJ GN TD CF BI RW UG TZ ET ZM MW MZ "
        "MM KH LA BO HT MR KM DJ SD YE AF SY IQ SL LR GM GW SO SS ER TL BT PS".split()
    ),
}
_COUNTRY_TIER = {country: tier for tier, countries in _TIER_COUNTRIES.items() for country in countries}

_country: ContextVar[str] = ContextVar("wil_country", default="")


def enabled() -> bool:
    return os.getenv("WIL_GEO_PRICING", "").strip().lower() not in ("0", "off", "false", "no")


def country_of(headers) -> str:
    """Code pays (2 lettres, majuscules) de l'en-tête Cloudflare, ou "" s'il est absent ou inconnu (XX, T1 = Tor)."""
    code = (headers.get("cf-ipcountry") or "").strip().upper()
    return code if len(code) == 2 and code.isalpha() and code not in ("XX", "T1") else ""


def set_country(code: str) -> None:
    """Retient le pays de la requête en cours (les pages sont construites sans accès à la requête)."""
    _country.set(code)


def current_country() -> str:
    return _country.get()


def tier_for(country: str) -> int:
    return _COUNTRY_TIER.get((country or "").upper(), 1) if enabled() else 1


def _price(tier: int, period: str) -> float:
    """Prix d'un palier ; une variable d'environnement mal remplie retombe sur la valeur par défaut."""
    index = 0 if period == "monthly" else 1
    name = f"WIL_PRICE_{period.upper()}" + ("" if tier == 1 else f"_T{tier}")
    default = DEFAULT_PRICES[tier][index]
    try:
        value = float(os.getenv(name, "").strip() or default)
    except ValueError:
        return default
    return value if value > 0 else default


def prices_for(tier: int) -> tuple[float, float]:
    return _price(tier, "monthly"), _price(tier, "yearly")


def amount(tier: int, period: str) -> float:
    return _price(tier, "yearly" if period == "yearly" else "monthly")
