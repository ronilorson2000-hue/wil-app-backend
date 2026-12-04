"""
Crédits mensuels et niveau de forfait des abonnés.

- member_plans(uid, level, period) : forfait acheté en dernier par chaque abonné (Whop ou mobile money).
- credit_usage(uid, period, used)  : crédits dépensés pendant le mois « AAAA-MM » (UTC) ; le compteur repart de zéro le 1er.
Les crédits sont débités APRÈS le succès d'un service (jamais pour une analyse qui a échoué). Si la base est injoignable,
on retombe sur un compteur en mémoire (par instance) plutôt que de bloquer ou d'offrir des crédits illimités.
"""

import asyncio
import time
from datetime import datetime, timezone

from app import plans
from app.db import get_supabase

_mem_usage: dict[tuple[str, str], int] = {}
_mem_levels: dict[str, str] = {}
_level_cache: dict[str, tuple[float, str]] = {}
LEVEL_CACHE_SECONDS = 120
DEFAULT_LEVEL = "pro"  # abonné dont le forfait est inconnu (ancien abonné, base indisponible)


def period_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


# ----------------------------------------------------------------- niveau de forfait
def _read_level(uid: str) -> str | None:
    sb = get_supabase()
    if sb:
        try:
            res = sb.table("member_plans").select("level").eq("uid", uid).limit(1).execute()
            if res.data:
                return plans.clean_level(res.data[0].get("level"), "")
        except Exception as exc:
            print(f"[credits] lecture du forfait impossible : {str(exc)[:120]}")
    return _mem_levels.get(uid)


async def level_for(uid: str) -> str:
    cached = _level_cache.get(uid)
    if cached and time.time() - cached[0] < LEVEL_CACHE_SECONDS:
        return cached[1]
    level = await asyncio.to_thread(_read_level, uid) or DEFAULT_LEVEL
    _level_cache[uid] = (time.time(), level)
    return level


def _write_level(uid: str, level: str, period: str) -> None:
    _mem_levels[uid] = level
    sb = get_supabase()
    if sb:
        try:
            sb.table("member_plans").upsert(
                {"uid": uid, "level": level, "period": period, "updated_at": datetime.now(timezone.utc).isoformat()}
            ).execute()
        except Exception as exc:
            print(f"[credits] enregistrement du forfait impossible : {str(exc)[:120]}")


def record_level_sync(uid: str, level: str, period: str = "monthly") -> None:
    """Retient le forfait que ce compte vient de payer (version pour du code synchrone)."""
    if not uid or not plans.is_level(level):
        return
    _level_cache.pop(uid, None)
    _write_level(uid, level, "yearly" if period == "yearly" else "monthly")


async def record_level(uid: str, level: str, period: str = "monthly") -> None:
    await asyncio.to_thread(record_level_sync, uid, level, period)


# ----------------------------------------------------------------- crédits
def _read_used(uid: str, period: str) -> int:
    sb = get_supabase()
    if sb:
        try:
            res = sb.table("credit_usage").select("used").eq("uid", uid).eq("period", period).limit(1).execute()
            return int(res.data[0]["used"]) if res.data else _mem_usage.get((uid, period), 0)
        except Exception as exc:
            print(f"[credits] lecture des crédits impossible : {str(exc)[:120]}")
    return _mem_usage.get((uid, period), 0)


async def snapshot(uid: str, level: str) -> dict:
    """Crédits du mois : {total, used, left}."""
    total = plans.credits_for(level)
    used = await asyncio.to_thread(_read_used, uid, period_key())
    return {"total": total, "used": used, "left": max(0, total - used)}


def _add_used(uid: str, period: str, cost: int) -> None:
    sb = get_supabase()
    if sb:
        try:
            sb.rpc("add_credit_usage", {"p_uid": uid, "p_period": period, "p_cost": cost}).execute()
            return
        except Exception as exc:
            print(f"[credits] débit impossible (compteur en mémoire utilisé) : {str(exc)[:120]}")
    _mem_usage[(uid, period)] = _mem_usage.get((uid, period), 0) + cost


async def spend(uid: str, service: str) -> None:
    cost = plans.cost_of(service)
    if cost > 0:
        await asyncio.to_thread(_add_used, uid, period_key(), cost)
