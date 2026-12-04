from __future__ import annotations

import time
from decimal import Decimal

import httpx

_cache: dict[str, tuple[float, float]] = {}
_TTL = 600  # 10 хвилин
_FALLBACK = {"UAH": 41.5, "RUB": 91.0}


async def _fetch_uah() -> float:
    """Monobank API — оновлюється кожні ~5 хвилин."""
    async with httpx.AsyncClient(timeout=5) as client:
        r = await client.get("https://api.monobank.ua/bank/currency")
        pairs = r.json()
    # currencyCodeA=840 (USD), currencyCodeB=980 (UAH)
    for pair in pairs:
        if pair.get("currencyCodeA") == 840 and pair.get("currencyCodeB") == 980:
            return float(pair["rateSell"])  # курс продажу долара
    raise ValueError("USD/UAH pair not found")


async def _fetch_rub() -> float:
    """ЦБ РФ JSON — офіційний курс, оновлюється щодня."""
    async with httpx.AsyncClient(timeout=5) as client:
        r = await client.get("https://www.cbr-xml-daily.ru/daily_json.js")
        data = r.json()
    return float(data["Valute"]["USD"]["Value"])


_FETCHERS = {"UAH": _fetch_uah, "RUB": _fetch_rub}


# Останній УСПІШНО отриманий курс (реальний, не захардкоджений фолбек).
_last_good: dict[str, tuple[float, float]] = {}   # code -> (rate, fetched_at)
_FAIL_TTL = 60          # після збою пробуємо знову через хвилину, а не через 10
_STALE_MAX = 2 * 86400  # реальний курс не старший 2 діб ще придатний для грошей


async def _refresh(code: str) -> None:
    cached = _cache.get(code)
    if cached and time.time() < cached[1]:
        return
    try:
        rate = float(await _FETCHERS[code]())
        if rate <= 0:
            raise ValueError("bad rate")
        _last_good[code] = (rate, time.time())
        _cache[code] = (rate, time.time() + _TTL)
    except Exception:
        lg = _last_good.get(code)
        # збій: тримаємо останній реальний курс, інакше — фолбек ТІЛЬКИ для показу
        _cache[code] = ((lg[0] if lg else _FALLBACK.get(code, 1.0)), time.time() + _FAIL_TTL)


async def get_rate(currency: str) -> float:
    """Курс для ПОКАЗУ (ніколи не падає: при збої — останній реальний або фолбек)."""
    code = currency.upper()
    await _refresh(code)
    return _cache[code][0]


async def get_rate_live(currency: str) -> float | None:
    """Курс для ГРОШОВИХ операцій: лише реальний курс з джерела (ЦБ РФ),
    не старший 2 діб. Якщо реального курсу немає — None (операцію відхиляємо)."""
    code = currency.upper()
    await _refresh(code)
    lg = _last_good.get(code)
    if lg and time.time() - lg[1] <= _STALE_MAX:
        return lg[0]
    return None


CURRENCY_META = {"ua": ("UAH", "₴"), "ru": ("RUB", "₽")}


async def format_balance(usd: Decimal, lang: str) -> str:
    code, symbol = CURRENCY_META.get(lang, ("USD", "$"))
    rate = await get_rate(code)
    local = float(usd) * rate
    return f"<b>${float(usd):.2f}</b>  (~{local:.0f} {symbol})"
