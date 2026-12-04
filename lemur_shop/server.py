from __future__ import annotations

import asyncio
import base64
import hashlib
from datetime import datetime, timezone, timedelta
import hmac
import httpx
import json
import logging
import os
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl, unquote

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import LabeledPrice, Update
from fastapi import Depends, FastAPI, HTTPException, Header, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from lemur_shop.api.lolz import LolzApiError
from lemur_shop.config import settings
from lemur_shop.db.init import create_tables
from lemur_shop.db.models import BioPromo, CasheraPayment, FortuneSpin, FortunePool, NftRental, NftUsername, Order, PartnerEarning, PartnerLink, PartnerPayout, PromoCode, PromoActivation, ReferralPayout, TopUp, User
from lemur_shop.db.session import AsyncSessionLocal
from decimal import Decimal

from lemur_shop.services.lolz_shop import (
    CATEGORIES, DISABLED_CATEGORIES, auto_buy_category,
    effective_category, sell_price_stars, category_defaults, effective_bounds,
    check_stock, save_category_override, load_overrides, get_overrides,
    is_category_disabled, set_category_enabled,
)
from lemur_shop.utils.currency import get_rate, get_rate_live

log = logging.getLogger(__name__)
STATIC_DIR = os.path.join(os.path.dirname(__file__), "static")

from zoneinfo import ZoneInfo
KYIV_TZ = ZoneInfo("Europe/Kyiv")


def today_start_utc() -> datetime:
    """Початок поточної доби за київським часом (UA/RU), як naive UTC datetime — для порівняння з created_at у БД."""
    start_kyiv = datetime.now(KYIV_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    return start_kyiv.astimezone(timezone.utc).replace(tzinfo=None)


def kyiv_date_bounds_utc(d) -> tuple[datetime, datetime]:
    """[start, end) для календарної дати d за київським часом, як naive UTC datetime."""
    from datetime import datetime as _dt, timedelta as _td
    start_kyiv = _dt(d.year, d.month, d.day, tzinfo=KYIV_TZ)
    start_utc = start_kyiv.astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = (start_kyiv + _td(days=1)).astimezone(timezone.utc).replace(tzinfo=None)
    return start_utc, end_utc



# ─── Rate limiter (проста in-memory sliding-window, захист від DDoS/абузу API) ──
import time as _time
from collections import deque as _deque, defaultdict as _defaultdict


class _RateLimiter:
    def __init__(self) -> None:
        self._hits: dict[str, _deque] = _defaultdict(_deque)

    def allow(self, key: str, limit: int, window: float) -> bool:
        now = _time.monotonic()
        dq = self._hits[key]
        while dq and dq[0] <= now - window:
            dq.popleft()
        if len(dq) >= limit:
            return False
        dq.append(now)
        # Періодичне прибирання, щоб словник не ріс безмежно
        if len(self._hits) > 5000:
            for k in [k for k, v in self._hits.items() if not v]:
                self._hits.pop(k, None)
        return True


_rl = _RateLimiter()


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "?"


_API_DOCS_HTML = """<!doctype html>
<html lang="ru"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Lemur Shop — API для партнёров</title>
<style>
:root{--bg:#0a0a0f;--card:#14141c;--card2:#1c1c26;--bd:rgba(255,255,255,.09);--tx:#eef;--mut:#8a8fa3;--acc:#2e7cf6;--acc2:#2aabee;--ok:#33d07a;--warn:#f5b50a;--err:#e05656;--gold:#ffd166}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--tx);font:15px/1.6 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;padding:24px 16px 80px}
.wrap{max-width:820px;margin:0 auto}
h1{font-size:26px;font-weight:800;margin-bottom:4px}
h2{font-size:19px;font-weight:800;margin:32px 0 10px;padding-top:14px;border-top:1px solid var(--bd)}
h3{font-size:15px;font-weight:700;margin:18px 0 8px}
p{color:var(--tx);margin-bottom:10px}.mut{color:var(--mut)}
code{background:var(--card2);border:1px solid var(--bd);border-radius:6px;padding:2px 7px;font-family:'SF Mono',Consolas,monospace;font-size:13px;color:var(--gold)}
pre{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:14px 16px;overflow-x:auto;margin:10px 0}
pre code{background:none;border:none;padding:0;color:#cfe3ff;font-size:13px;line-height:1.55;white-space:pre}
.ep{display:flex;align-items:center;gap:10px;background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:11px 14px;margin:12px 0 6px}
.m{font-weight:800;font-size:12px;padding:3px 9px;border-radius:7px;flex-shrink:0}
.get{background:rgba(51,208,122,.15);color:var(--ok);border:1px solid rgba(51,208,122,.3)}
.post{background:rgba(46,124,246,.15);color:#7db4ff;border:1px solid rgba(46,124,246,.3)}
.path{font-family:'SF Mono',Consolas,monospace;font-size:14px;color:var(--tx)}
table{width:100%;border-collapse:collapse;margin:10px 0;font-size:14px}
th,td{text-align:left;padding:9px 12px;border-bottom:1px solid var(--bd)}
th{color:var(--mut);font-weight:700;font-size:12px;letter-spacing:.5px;text-transform:uppercase}
td code{font-size:12px}
.note{background:rgba(245,181,10,.08);border:1px solid rgba(245,181,10,.28);border-radius:12px;padding:12px 16px;margin:14px 0;color:#ffe0a0}
.ok-note{background:rgba(46,124,246,.08);border:1px solid rgba(46,124,246,.28);border-radius:12px;padding:12px 16px;margin:14px 0;color:#bcd7ff}
.badge{display:inline-block;background:var(--card2);border:1px solid var(--bd);border-radius:20px;padding:3px 11px;font-size:12px;color:var(--mut);margin-right:6px}
a{color:var(--acc2)}
</style></head><body><div class="wrap">

<h1>🦎 Lemur Shop — API для партнёров</h1>
<p class="mut">Программная покупка Telegram-аккаунтов. Базовый URL: <code>{{BASE}}/api/v1</code></p>

<div class="note">🔑 <b>Как получить ключ:</b> откройте бота → раздел <b>«Партнёрка»</b> → блок <b>«API для разработчиков»</b> → «Сгенерировать ключ». Ключ доступен только партнёрам.</div>

<h2>Авторизация</h2>
<p>Передавайте ключ в заголовке каждого запроса — любым из двух способов:</p>
<pre><code>Authorization: Bearer lemur_xxxxxxxxxxxxxxxxxxxx
# или
X-API-Key: lemur_xxxxxxxxxxxxxxxxxxxx</code></pre>
<div class="ok-note">ℹ️ Покупки через API списывают звёзды с вашего баланса.</div>

<h2>Лимиты (защита от DDoS)</h2>
<table><tr><th>Область</th><th>Лимит</th></tr>
<tr><td>Все запросы по ключу</td><td>90 / мин</td></tr>
<tr><td>Покупка аккаунта</td><td>15 / мин</td></tr>
<tr><td>Получение кода</td><td>40 / мин</td></tr>
<tr><td>По IP-адресу</td><td>150 / мин</td></tr></table>
<p class="mut">При превышении — ответ <code>429</code> с <code>{"detail":"rate_limited"}</code>.</p>

<h2>Эндпоинты</h2>

<div class="ep"><span class="m get">GET</span><span class="path">/api/v1/categories</span></div>
<p>Список доступных стран и цен (в звёздах).</p>
<pre><code>curl -H "X-API-Key: $KEY" {{BASE}}/api/v1/categories</code></pre>

<div class="ep"><span class="m get">GET</span><span class="path">/api/v1/balance</span></div>
<p>Текущий баланс.</p>
<pre><code>{ "balance_stars": 1500, "balance_usd": 19.5 }</code></pre>

<div class="ep"><span class="m post">POST</span><span class="path">/api/v1/accounts/buy</span></div>
<p>Купить аккаунт выбранной категории. Возвращает <code>item_id</code> и номер — по <code>item_id</code> потом запрашивается код.</p>
<pre><code>curl -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \\
  -d '{"category":"us"}' {{BASE}}/api/v1/accounts/buy

# ответ:
{
  "ok": true,
  "order_id": 1234,
  "item_id": 987654,
  "phone": "+19412345678",
  "category": "us",
  "price_stars": 25,
  "balance_stars": 1475
}</code></pre>

<div class="ep"><span class="m post">POST</span><span class="path">/api/v1/accounts/code</span></div>
<p>Получить код входа для купленного аккаунта. Работает только если <code>item_id</code> принадлежит вашей покупке.</p>
<pre><code>curl -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \\
  -d '{"item_id":987654}' {{BASE}}/api/v1/accounts/code

# ответ:
{ "ok": true, "item_id": 987654, "code": "12345" }</code></pre>
<div class="note">⚠️ Если код не выдаётся (аккаунт «разлогинен» на стороне поставщика) — вернётся <code>409 session_invalid</code>. Повторите запрос позже или обратитесь в поддержку.</div>

<div class="ep"><span class="m get">GET</span><span class="path">/api/v1/orders</span></div>
<p>Последние 50 покупок, сделанных через API.</p>

<h2>Коды ошибок</h2>
<table><tr><th>HTTP</th><th>detail</th><th>Значение</th></tr>
<tr><td>401</td><td><code>missing_api_key</code></td><td>Не передан ключ</td></tr>
<tr><td>401</td><td><code>invalid_api_key</code></td><td>Ключ неверный</td></tr>
<tr><td>403</td><td><code>not_a_partner</code></td><td>Аккаунт не партнёр</td></tr>
<tr><td>402</td><td><code>insufficient_balance</code></td><td>Не хватает звёзд на балансе</td></tr>
<tr><td>400</td><td><code>unknown_category</code></td><td>Нет такой категории</td></tr>
<tr><td>502</td><td><code>no_accounts</code></td><td>Нет аккаунтов в наличии</td></tr>
<tr><td>502</td><td><code>service_unavailable</code></td><td>Поставщик временно недоступен</td></tr>
<tr><td>502</td><td><code>timeout</code></td><td>Таймаут поставщика</td></tr>
<tr><td>502</td><td><code>buy_failed</code></td><td>Покупка не удалась</td></tr>
<tr><td>404</td><td><code>account_not_found</code></td><td>item_id не принадлежит вам</td></tr>
<tr><td>409</td><td><code>session_invalid</code></td><td>Код недоступен / сессия аккаунта недействительна</td></tr>
<tr><td>429</td><td><code>rate_limited</code></td><td>Превышен лимит запросов</td></tr></table>

<p class="mut" style="margin-top:30px">Поддержка: напишите менеджеру в боте. Все суммы — в Telegram Stars (⭐).</p>
</div></body></html>"""


# ─── Юридичні документи + сторінка «Информация» (для банку) ────────────────────

_LEGAL_CSS = """
:root{--bg:#0b0b10;--card:#14141c;--bd:rgba(255,255,255,.09);--tx:#eef;--mut:#9aa0b3;--acc:#2aabee}
*{box-sizing:border-box;margin:0;padding:0}
body{background:var(--bg);color:var(--tx);font:15px/1.7 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;padding:22px 16px 60px}
.wrap{max-width:760px;margin:0 auto}
h1{font-size:23px;font-weight:800;margin:6px 0 4px}
h2{font-size:16px;font-weight:700;margin:24px 0 8px;color:#dfe4ff}
p,li{color:#d3d7e3;font-size:14.5px;margin-bottom:8px}
ul{margin:0 0 8px 20px}
.upd{color:var(--mut);font-size:13px;margin-bottom:10px}
.lead{color:var(--mut);font-size:14px;margin:10px 0 6px}
a{color:var(--acc);text-decoration:none}
.back{display:inline-block;color:var(--mut);font-size:13px;margin-bottom:14px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:14px;padding:14px 16px;margin:10px 0}
.row{display:flex;align-items:center;gap:12px;padding:13px 15px;background:var(--card);border:1px solid var(--bd);border-radius:14px;margin-bottom:10px;text-decoration:none;color:var(--tx)}
.row b{font-size:14.5px}.row .s{color:var(--mut);font-size:12.5px}
.ic{width:38px;height:38px;border-radius:11px;display:flex;align-items:center;justify-content:center;font-size:19px;flex-shrink:0;background:rgba(42,171,238,.14);border:1px solid rgba(42,171,238,.3)}
.chev{margin-left:auto;color:var(--mut)}
"""


def _legal_wrap(title: str, body: str) -> str:
    return (
        "<!doctype html><html lang=\"ru\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{title} — Lemur Shop</title><style>{_LEGAL_CSS}</style></head><body><div class=\"wrap\">"
        "<a class=\"back\" href=\"/info\">← Информация</a>"
        f"<h1>{title}</h1>{body}</div></body></html>"
    )


def _service_ident(base_url: str) -> str:
    """Конкретна ідентифікація Сервісу для юр.документів (вимога Platega):
    назва + бот + сайт."""
    bot = _BOT_USERNAME or "LEMUR_SHOP_BOT"
    site = (settings.WEBAPP_URL.rstrip("/") if settings.WEBAPP_URL else (base_url or "").rstrip("/"))
    site_part = f' и доступного по адресу <a href="{site}">{site}</a>' if site else ""
    return (
        f'«Лемур Шоп» (Lemur Shop), функционирующего в виде Telegram-бота '
        f'<a href="https://t.me/{bot}">@{bot}</a> и встроенного в него веб-приложения (Mini App){site_part}'
    )


_PRIVACY_BODY = """
<p class="upd">Последнее обновление: ноябрь 2026 г.</p>
<p class="lead">Политика конфиденциальности регулирует сбор, использование и защиту информации пользователей сервиса. Собираются идентификаторы аккаунта, техническая информация и история взаимодействий. Данные используются для обеспечения работы сервиса, связи с пользователем и анализа. Передача информации третьим лицам возможна только в законодательно установленных случаях или с согласия пользователя. Хранение данных осуществляется в течение необходимого срока, их защита — в разумных пределах. Пользователь самостоятельно несёт ответственность за риски, связанные с передачей данных. Администрация вправе вносить изменения в Политику без уведомления — согласие считается принятым при дальнейшем использовании сервиса.</p>

<h2>1. Общие положения</h2>
<p>1.1. Настоящая Политика конфиденциальности (далее — «Политика») регулирует порядок обработки и защиты информации, которую Пользователь передаёт при использовании сервиса {{SERVICE}} (далее — «Сервис»).</p>
<p>1.2. Используя Сервис, Пользователь подтверждает своё согласие с условиями Политики. Если Пользователь не согласен с условиями — он обязан прекратить использование Сервиса.</p>

<h2>2. Сбор информации</h2>
<p>2.1. Сервис может собирать следующие типы данных:</p>
<ul><li>идентификаторы аккаунта (логин, ID, никнейм и т.п.);</li>
<li>техническую информацию (IP-адрес, данные о браузере, устройстве и операционной системе);</li>
<li>историю взаимодействий с Сервисом.</li></ul>
<p>2.2. Сервис не требует от Пользователя предоставления паспортных данных, документов, фотографий или другой личной информации, кроме минимально необходимой для работы.</p>

<h2>3. Использование информации</h2>
<p>3.1. Сервис может использовать полученную информацию исключительно для:</p>
<ul><li>обеспечения работы функционала;</li>
<li>связи с Пользователем (в том числе для уведомлений и поддержки);</li>
<li>анализа и улучшения работы Сервиса.</li></ul>

<h2>4. Передача информации третьим лицам</h2>
<p>4.1. Администрация не передаёт полученные данные третьим лицам, за исключением случаев:</p>
<ul><li>если это требуется по закону;</li>
<li>если это необходимо для исполнения обязательств перед Пользователем (например, при работе с платёжными системами);</li>
<li>если Пользователь сам дал на это согласие.</li></ul>

<h2>5. Хранение и защита данных</h2>
<p>5.1. Данные хранятся в течение срока, необходимого для достижения целей обработки.</p>
<p>5.2. Администрация принимает разумные меры для защиты данных, но не гарантирует абсолютную безопасность информации при передаче через интернет.</p>

<h2>6. Отказ от ответственности</h2>
<p>6.1. Пользователь понимает и соглашается, что передача информации через интернет всегда сопряжена с рисками.</p>
<p>6.2. Администрация не несёт ответственности за утрату, кражу или раскрытие данных, если это произошло по вине третьих лиц или самого Пользователя.</p>

<h2>7. Изменения в Политике</h2>
<p>7.1. Администрация вправе изменять условия Политики без предварительного уведомления.</p>
<p>7.2. Продолжение использования Сервиса после внесения изменений означает согласие Пользователя с новой редакцией Политики.</p>
"""

_TERMS_BODY = """
<p class="upd">Последнее обновление: июнь 2026 г.</p>

<h2>1. Общие положения</h2>
<p>1.1. Настоящее Пользовательское соглашение (далее — «Соглашение») регулирует порядок использования онлайн-сервиса {{SERVICE}} (далее — «Сервис»), предоставляемого Администрацией.</p>
<p>1.2. Используя Сервис, включая запуск бота, регистрацию, оплату услуг или получение доступа к материалам, Пользователь подтверждает, что полностью ознакомился с условиями настоящего Соглашения и принимает их в полном объёме.</p>
<p>1.3. В случае несогласия с условиями Соглашения Пользователь обязан прекратить использование Сервиса.</p>

<h2>2. Характер услуг и цифровых товаров</h2>
<p>2.1. Сервис предоставляет цифровые товары и услуги нематериального характера, включая, но не ограничиваясь: информационные материалы, обучающие программы, консультации, цифровые продукты и сервисные услуги.</p>
<p>2.2. Материалы, предоставляемые через Сервис, могут включать:</p>
<ul><li>информацию из открытых источников;</li>
<li>авторские материалы Администрации и/или третьих лиц;</li>
<li>аналитические обзоры, подборки, рекомендации, структурированные данные.</li></ul>
<p>2.3. Пользователь осознаёт и соглашается, что ценность цифровых товаров и услуг Сервиса заключается в систематизации, анализе, форме подачи, сопровождении, поддержке и обновлениях, а не в эксклюзивности отдельных фрагментов информации.</p>
<p>2.4. Сервис не заявляет и не гарантирует уникальность, исключительность или недоступность отдельных элементов материалов вне Сервиса.</p>

<h2>3. Отказ от гарантий и ответственности</h2>
<p>3.1. Сервис предоставляется на условиях «AS IS» («как есть»).</p>
<p>3.2. Администрация не гарантирует:</p>
<ul><li>соответствие Сервиса ожиданиям Пользователя;</li>
<li>достижение каких-либо финансовых, коммерческих, профессиональных или иных результатов;</li>
<li>бесперебойную и безошибочную работу Сервиса.</li></ul>
<p>3.3. Администрация не несёт ответственности за:</p>
<ul><li>любые прямые или косвенные убытки, включая упущенную выгоду;</li>
<li>последствия применения Пользователем полученных материалов;</li>
<li>действия или бездействие третьих лиц;</li>
<li>временные технические сбои и ограничения доступа.</li></ul>
<p>3.4. Все решения о применении материалов, рекомендаций и услуг принимаются Пользователем самостоятельно и на его риск.</p>

<h2>4. Законность использования</h2>
<p>4.1. Сервис не предназначен для поощрения, организации или содействия противоправной деятельности.</p>
<p>4.2. Пользователь обязуется использовать Сервис исключительно в рамках применимого законодательства и правил третьих сторон.</p>
<p>4.3. Ответственность за законность использования материалов и услуг Сервиса полностью возлагается на Пользователя.</p>

<h2>5. Интеллектуальная собственность</h2>
<p>5.1. Все материалы, размещённые в Сервисе, охраняются законодательством об интеллектуальной собственности.</p>
<p>5.2. Пользователю запрещается копировать, распространять, перепродавать, передавать третьим лицам или иным образом использовать материалы Сервиса без разрешения правообладателя.</p>
<p>5.3. Нарушение прав интеллектуальной собственности может повлечь ограничение доступа к Сервису без компенсации.</p>

<h2>6. Ограничение доступа</h2>
<p>6.1. Администрация вправе приостановить или ограничить доступ Пользователя к Сервису в случае:</p>
<ul><li>нарушения условий настоящего Соглашения;</li>
<li>выявления злоупотреблений;</li>
<li>требований законодательства или платёжных провайдеров.</li></ul>
<p>6.2. Ограничение доступа не освобождает Пользователя от обязательств, возникших ранее.</p>
<p>6.3. Администрация оставляет за собой право отказывать в обслуживании Пользователям, чьи действия могут создавать повышенные риски для Сервиса, платёжных провайдеров или третьих лиц.</p>

<h2>7. Платежи и возвраты</h2>
<p>7.1. Оплата услуг и цифровых товаров производится на условиях, указанных в Сервисе до момента оплаты.</p>
<p>7.2. В связи с нематериальным характером цифровых товаров и услуг, возврат денежных средств после предоставления доступа не осуществляется, за исключением случаев, указанных ниже.</p>
<p>7.3. Возврат средств возможен только если:</p>
<ul><li>услуга не была оказана по технической вине Сервиса;</li>
<li>доступ к цифровому товару фактически не был предоставлен.</li></ul>
<p>7.4. Для рассмотрения вопроса о возврате Пользователь обязан обратиться в службу поддержки в течение 24 часов с момента оплаты.</p>
<p>7.5. Решение о возврате принимается Администрацией индивидуально.</p>
<p>7.6. Пользователь подтверждает, что обязуется не инициировать возврат платежа (chargeback) через платёжные системы без предварительного обращения в службу поддержки Сервиса.</p>

<h2>8. Конфиденциальность</h2>
<p>8.1. Администрация может собирать минимально необходимые технические данные для обеспечения работы Сервиса.</p>
<p>8.2. Администрация принимает разумные меры для защиты данных, однако не гарантирует абсолютную безопасность передаваемой информации.</p>

<h2>9. Изменение условий</h2>
<p>9.1. Администрация вправе вносить изменения в настоящее Соглашение.</p>
<p>9.2. Актуальная версия Соглашения публикуется в Сервисе.</p>
<p>9.3. Продолжение использования Сервиса означает согласие Пользователя с обновлёнными условиями.</p>

<h2>10. Контактная информация</h2>
<p>10.1. По всем вопросам Пользователь может обратиться в службу поддержки: {{SUPPORT}}. Поддержка также доступна по команде /info в боте.</p>

<p style="margin-top:16px">Используя Сервис (в том числе запуская бота и/или вводя команду /start), Пользователь подтверждает, что ознакомлен с настоящим Соглашением и принимает его условия в полном объёме.</p>
"""


def _support_html() -> str:
    u = settings.SUPPORT_USERNAME.lstrip("@")
    parts = [f'<a href="https://t.me/{u}">@{u}</a>']
    if settings.SUPPORT_EMAIL:
        parts.append(f'<a href="mailto:{settings.SUPPORT_EMAIL}">{settings.SUPPORT_EMAIL}</a>')
    return " · ".join(parts)


_bot: Bot | None = None
_dp: Dispatcher | None = None
_polling_task: asyncio.Task | None = None
_BOT_USERNAME: str = "LEMUR_SHOP_BOT"
_keepalive_task: asyncio.Task | None = None
_bio_promo_task: asyncio.Task | None = None
_bio_promo_midnight_task: asyncio.Task | None = None

# Ручна перевірка промо (/promocheck): один прохід за раз + можливість зупинити
_promo_recheck_running: bool = False
_promo_recheck_cancel: bool = False


import re as _re

def _normalize(text: str) -> str:
    """Strip all non-alphanumeric chars and lowercase — for fuzzy channel name matching."""
    return _re.sub(r"[^a-z0-9а-яёіїєґ]", "", text.lower())


async def _run_bio_promo_migration() -> None:
    """Add reward_tier + name-promo columns if they don't exist (idempotent)."""
    from sqlalchemy import text as _text
    async with AsyncSessionLocal() as s:
        try:
            for sql in (
                "ALTER TABLE bio_promos ADD COLUMN IF NOT EXISTS reward_tier INTEGER NOT NULL DEFAULT 1",
                "ALTER TABLE bio_promos ADD COLUMN IF NOT EXISTS name_active BOOLEAN NOT NULL DEFAULT FALSE",
                "ALTER TABLE bio_promos ADD COLUMN IF NOT EXISTS name_last_check_at TIMESTAMP",
                "ALTER TABLE bio_promos ADD COLUMN IF NOT EXISTS name_last_rewarded_at TIMESTAMP",
                "ALTER TABLE bio_promos ADD COLUMN IF NOT EXISTS name_total_rewarded INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS ref_qualified BOOLEAN NOT NULL DEFAULT FALSE",
            ):
                await s.execute(_text(sql))
            await s.commit()
        except Exception as e:
            log.warning("bio_promo migration: %s", e)


async def _check_bio_tier(user_id: int) -> tuple[bool, int]:
    """Check bio and return (found: bool, tier: int).

    Tier 2 (2 stars/day) — bio contains the full promo phrase keyword + channel name.
    Tier 1 (1 star/day)  — bio contains only the channel name.
    Tier 0               — not found.

    Retries up to 3 times with 2 s delay to bypass Bot API response cache.
    """
    if not _bot:
        return False, 0
    needle      = _normalize(settings.CHANNEL_USERNAME.lstrip("@"))   # "lemurshop"
    phrase_kws  = [_normalize(kw) for kw in settings.BIO_PROMO_PHRASE_KEYWORDS]  # ["накрутка","cheap"]
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            if attempt:
                await asyncio.sleep(2)
            chat = await _bot.get_chat(user_id)
            bio        = chat.bio or ""
            first_name = chat.first_name or ""
            last_name  = getattr(chat, "last_name", None) or ""
            combined_norm = _normalize(f"{bio} {first_name} {last_name}")
            found     = needle in combined_norm
            has_phrase = any(kw in combined_norm for kw in phrase_kws)
            tier      = 2 if (found and has_phrase) else (1 if found else 0)
            log.info(
                "bio_check attempt=%d user=%s needle=%r phrase_kws=%r norm=%r → found=%s tier=%d",
                attempt + 1, user_id, needle, phrase_kws, combined_norm, found, tier,
            )
            if found:
                return True, tier
        except Exception as e:
            last_err = e
            log.warning("bio check attempt=%d failed for %s: %s", attempt + 1, user_id, e)
    if last_err:
        log.warning("bio check exhausted retries for %s: %s", user_id, last_err)
    return False, 0


# Backward-compat alias used by hourly checker and check endpoint
async def _check_bio_has_promo(user_id: int) -> bool:
    found, _ = await _check_bio_tier(user_id)
    return found


async def _check_name(user_id: int) -> bool:
    """True, якщо ПРІЗВИЩЕ користувача = рівно @LEMUR_SHOP (і нічого крім)."""
    if not _bot:
        return False
    needle = _normalize(settings.CHANNEL_USERNAME.lstrip("@"))   # "lemurshop"
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            if attempt:
                await asyncio.sleep(2)
            chat = await _bot.get_chat(user_id)
            last_name = getattr(chat, "last_name", None) or ""
            norm = _normalize(last_name)
            ok = norm == needle
            log.info("name_check attempt=%d user=%s last_name=%r norm=%r → %s",
                     attempt + 1, user_id, last_name, norm, ok)
            if ok:
                return True
        except Exception as e:
            last_err = e
            log.warning("name check attempt=%d failed for %s: %s", attempt + 1, user_id, e)
    if last_err:
        log.warning("name check exhausted retries for %s: %s", user_id, last_err)
    return False


def _hours_until_midnight() -> int:
    from datetime import timedelta
    now = datetime.utcnow()
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(0, round((tomorrow - now).total_seconds() / 3600))


async def _bio_promo_hourly_checker() -> None:
    """Every hour: update is_active + reward_tier for all participants. No rewards here."""
    from datetime import timedelta
    await asyncio.sleep(120)
    while True:
        try:
            now = datetime.utcnow()
            cutoff = now - timedelta(hours=1)
            async with AsyncSessionLocal() as s:
                promos = (await s.execute(
                    select(BioPromo).where(
                        (BioPromo.last_check_at == None) | (BioPromo.last_check_at < cutoff)
                    )
                )).scalars().all()
            log.info("bio_promo hourly check: %d participants", len(promos))
            for promo in promos:
                # Один get_chat на юзера (без 2с-ретраїв), щоб не спамити Telegram.
                try:
                    has_bio, tier, has_name = await _fetch_profile_flags(promo.user_id)
                except Exception as e:
                    # Помилка Telegram (напр. ліміт) — НЕ знімаємо промо, просто
                    # пропускаємо до наступної години (інакше хибно деактивуємо).
                    log.warning("bio_promo hourly skip user=%s (telegram): %s", promo.user_id, e)
                    await asyncio.sleep(0.5)
                    continue
                try:
                    async with AsyncSessionLocal() as s:
                        p = await s.get(BioPromo, promo.user_id)
                        if p:
                            p.is_active = has_bio
                            p.reward_tier = tier if tier >= 2 else (2 if has_bio else p.reward_tier)
                            p.name_active = has_name
                            p.last_check_at = now
                            p.name_last_check_at = now
                            await s.commit()
                except Exception as e:
                    log.warning("bio_promo hourly db error user=%s: %s", promo.user_id, e)
                await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("bio_promo_hourly_checker error: %s", e)
        await asyncio.sleep(3600)


async def _fetch_profile_flags(user_id: int) -> tuple[bool, int, bool]:
    """Одноразовий (без ретраїв) витяг прапорців промо — для масової перевірки.
    Один get_chat на юзера замість шести. Повертає (has_bio, tier, has_name)."""
    if not _bot:
        return False, 0, False
    chat = await _bot.get_chat(user_id)
    bio   = chat.bio or ""
    first = chat.first_name or ""
    last  = getattr(chat, "last_name", None) or ""
    needle = _normalize(settings.CHANNEL_USERNAME.lstrip("@"))
    phrase_kws = [_normalize(kw) for kw in settings.BIO_PROMO_PHRASE_KEYWORDS]
    combined = _normalize(f"{bio} {first} {last}")
    found = needle in combined
    has_phrase = any(kw in combined for kw in phrase_kws)
    tier = 2 if (found and has_phrase) else (1 if found else 0)
    has_name = _normalize(last) == needle
    return found, tier, has_name


async def run_promo_recheck() -> dict:
    """Ручна перевірка ВСІХ учасників промо (біо + прізвище) прямо зараз.
    Оновлює is_active / name_active і рахує зміни відносно попереднього стану,
    щоб адмін побачив, скільки додалось і скільки відвалилось. Нагород НЕ видає.
    Перериваємо, якщо виставлено _promo_recheck_cancel."""
    global _promo_recheck_cancel
    now = datetime.utcnow()
    async with AsyncSessionLocal() as s:
        promos = (await s.execute(select(BioPromo))).scalars().all()

    total = len(promos)
    checked = 0
    bio_activated = bio_deactivated = 0
    name_activated = name_deactivated = 0
    bio_active_now = name_active_now = 0
    bio_paid_now = name_paid_now = 0   # активні ТА відкриті покупками (реально платимо)
    errors = 0
    cancelled = False

    for promo in promos:
        if _promo_recheck_cancel:
            cancelled = True
            break
        try:
            has_bio, tier, has_name = await _fetch_profile_flags(promo.user_id)
            async with AsyncSessionLocal() as s:
                p = await s.get(BioPromo, promo.user_id)
                if not p:
                    continue
                purchases = await _tg_purchase_count(promo.user_id, s)
                was_bio = bool(p.is_active)
                was_name = bool(p.name_active)
                if has_bio and not was_bio:
                    bio_activated += 1
                elif was_bio and not has_bio:
                    bio_deactivated += 1
                if has_name and not was_name:
                    name_activated += 1
                elif was_name and not has_name:
                    name_deactivated += 1
                p.is_active = has_bio
                p.reward_tier = tier if tier >= 2 else (2 if has_bio else p.reward_tier)
                p.name_active = has_name
                p.last_check_at = now
                p.name_last_check_at = now
                if has_bio:
                    bio_active_now += 1
                    if purchases >= PROMO_BIO_MIN_PURCHASES:
                        bio_paid_now += 1
                if has_name:
                    name_active_now += 1
                    if purchases >= PROMO_NAME_MIN_PURCHASES:
                        name_paid_now += 1
                await s.commit()
            checked += 1
        except Exception as e:
            errors += 1
            log.warning("promo recheck error user=%s: %s", promo.user_id, e)
        await asyncio.sleep(0.2)

    daily_stars = bio_paid_now + name_paid_now
    daily_rub = await _stars_to_rub(daily_stars)
    log.info("promo recheck done: total=%d checked=%d cancelled=%s bio +%d/-%d (now %d, paid %d), name +%d/-%d (now %d, paid %d), daily=%d⭐",
             total, checked, cancelled, bio_activated, bio_deactivated, bio_active_now, bio_paid_now,
             name_activated, name_deactivated, name_active_now, name_paid_now, daily_stars)
    return {
        "total": total, "checked": checked, "cancelled": cancelled,
        "bio_activated": bio_activated, "bio_deactivated": bio_deactivated,
        "bio_active_now": bio_active_now, "bio_paid_now": bio_paid_now,
        "name_activated": name_activated, "name_deactivated": name_deactivated,
        "name_active_now": name_active_now, "name_paid_now": name_paid_now,
        "daily_stars": daily_stars, "daily_rub": daily_rub,
        "errors": errors,
    }


def _promo_report_text(r: dict) -> str:
    head = "📊 <b>Проверка промо завершена</b>" if not r.get("cancelled") else "🛑 <b>Проверка промо остановлена</b>"
    txt = (
        f"{head}\n\n"
        f"👥 Проверено: <b>{r.get('checked', 0)}</b> из {r.get('total', 0)}\n\n"
        f"📝 <b>Био (фраза в описании)</b> — от {PROMO_BIO_MIN_PURCHASES} покупок:\n"
        f"   ✅ стало активно: +{r['bio_activated']}\n"
        f"   ❌ отвалилось: −{r['bio_deactivated']}\n"
        f"   🟢 активно: <b>{r['bio_active_now']}</b>, из них с правом выплаты: <b>{r.get('bio_paid_now', 0)}</b>\n\n"
        f"🏷 <b>Фамилия (@LEMUR_SHOP)</b> — от {PROMO_NAME_MIN_PURCHASES} покупки:\n"
        f"   ✅ стало активно: +{r['name_activated']}\n"
        f"   ❌ отвалилось: −{r['name_deactivated']}\n"
        f"   🟢 активно: <b>{r['name_active_now']}</b>, из них с правом выплаты: <b>{r.get('name_paid_now', 0)}</b>\n\n"
        f"💸 <b>К выплате в день: {r.get('daily_stars', 0)}⭐</b> (~{r.get('daily_rub', 0)}₽)\n"
        f"ℹ️ «С правом выплаты» = выполнено условие по покупкам TG-аккаунтов."
    )
    if r.get("errors"):
        txt += f"\n\n⚠️ Не удалось проверить: {r['errors']}"
    return txt


async def start_promo_recheck(bot, chat_id: int) -> bool:
    """Запускає перевірку промо у фоні й шле звіт у chat_id після завершення.
    Повертає False, якщо перевірка вже йде (щоб не плодити дублі)."""
    global _promo_recheck_running, _promo_recheck_cancel
    if _promo_recheck_running:
        return False
    _promo_recheck_running = True
    _promo_recheck_cancel = False

    async def _worker():
        global _promo_recheck_running
        try:
            r = await run_promo_recheck()
            try:
                await bot.send_message(chat_id, _promo_report_text(r), parse_mode="HTML")
            except Exception:
                pass
        except Exception as e:
            log.warning("start_promo_recheck worker error: %s", e)
            try:
                await bot.send_message(chat_id, f"❌ Ошибка проверки промо: <code>{str(e)[:300]}</code>", parse_mode="HTML")
            except Exception:
                pass
        finally:
            _promo_recheck_running = False

    asyncio.create_task(_worker())
    return True


def stop_promo_recheck() -> bool:
    """Просить фонову перевірку зупинитися. False, якщо нічого не виконується."""
    global _promo_recheck_cancel
    if not _promo_recheck_running:
        return False
    _promo_recheck_cancel = True
    return True


# Гейтинг промо за кількістю куплених TG-акаунтів
PROMO_NAME_MIN_PURCHASES = 1   # @LEMUR_SHOP у прізвищі — від 1 купленого акаунта
PROMO_BIO_MIN_PURCHASES  = 3   # фраза в описі — від 3 куплених акаунтів
_PROMO_LAST_REWARD_KEY = "bio_promo_last_reward_date"


async def _tg_purchase_count(user_id: int, s=None) -> int:
    """Скільки TG-акаунтів користувач реально купив (delivered, категорії акаунтів)."""
    _acc_cats = list(CATEGORIES.keys())
    async def _run(sess):
        return await sess.scalar(
            select(func.count()).select_from(Order).where(
                Order.user_id == user_id, Order.status == "delivered",
                Order.category.in_(_acc_cats),
            )
        ) or 0
    if s is not None:
        return await _run(s)
    async with AsyncSessionLocal() as sess:
        return await _run(sess)


async def _stars_to_rub(stars: int) -> int:
    """Приблизний еквівалент у рублях для звіту."""
    try:
        rate = float(await get_rate("RUB"))
    except Exception:
        rate = 0.0
    return int(round(stars * settings.STAR_DISPLAY_USD * rate))


async def _promo_reward_done_date() -> str | None:
    """Дата останньої щоденної промо-виплати з БД (переживає рестарти Render)."""
    from lemur_shop.db.models import AppSetting
    async with AsyncSessionLocal() as s:
        row = await s.get(AppSetting, _PROMO_LAST_REWARD_KEY)
        return row.value if row else None


async def _set_promo_reward_done_date(value: str) -> None:
    from lemur_shop.db.models import AppSetting
    async with AsyncSessionLocal() as s:
        async with s.begin():
            row = await s.get(AppSetting, _PROMO_LAST_REWARD_KEY)
            if row:
                row.value = value
            else:
                s.add(AppSetting(key=_PROMO_LAST_REWARD_KEY, value=value))


async def _bio_promo_midnight_rewarder() -> None:
    """Раз на календарну добу (UTC) нараховує ⭐ активним учасникам промо.
    Дата останнього запуску зберігається в БД — тому РЕСТАРТ Render НЕ призводить
    до повторної виплати чи повторного звіту адміну того ж дня.
    """
    from datetime import date as _date
    _last_run_date: _date | None = None
    await asyncio.sleep(90)  # wait for DB / bot to be ready
    while True:
        try:
            now = datetime.utcnow()
            today = now.date()
            today_iso = today.isoformat()

            if today != _last_run_date:
                # Чи вже виплачували сьогодні (по БД) — щоб рестарт не дублював звіт
                done = await _promo_reward_done_date()
                if done == today_iso:
                    _last_run_date = today
                    await asyncio.sleep(60)
                    continue

                today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
                _acc_cats = list(CATEGORIES.keys())

                async with AsyncSessionLocal() as s:
                    promos = (await s.execute(
                        select(BioPromo).where((BioPromo.is_active == True) | (BioPromo.name_active == True))
                    )).scalars().all()

                log.info("bio_promo daily reward: %d active participants (date=%s)", len(promos), today)

                _DAILY_REWARD_MSG = {
                    "ru": "⭐ <b>+{stars}⭐!</b>\n\nЕжедневная награда за промо в профиле.",
                    "ua": "⭐ <b>+{stars}⭐!</b>\n\nДобова нагорода за промо в профілі.",
                    "en": "⭐ <b>+{stars}⭐!</b>\n\nDaily reward for the promo in your profile.",
                }

                rewarded_users = 0
                bio_rewarded   = 0
                name_rewarded  = 0
                total_given    = 0

                for promo in promos:
                    user_lang = "ru"
                    given = 0
                    gave_bio = False
                    gave_name = False
                    try:
                        async with AsyncSessionLocal() as s:
                            async with s.begin():
                                p = (await s.execute(
                                    select(BioPromo).where(BioPromo.user_id == promo.user_id).with_for_update()
                                )).scalar_one_or_none()
                                if not p:
                                    continue
                                user = await s.get(User, p.user_id)
                                if not user or user.is_banned:
                                    continue
                                purchases = await _tg_purchase_count(p.user_id, s)
                                # Фраза в описі — 1⭐/день, лише від 3 куплених акаунтів
                                if (p.is_active and purchases >= PROMO_BIO_MIN_PURCHASES
                                        and not (p.last_rewarded_at and p.last_rewarded_at >= today_start)):
                                    user.balance_stars += 1
                                    user.balance_usd += Decimal(str(settings.STAR_DISPLAY_USD))
                                    p.last_rewarded_at = now
                                    p.total_rewarded += 1
                                    given += 1
                                    gave_bio = True
                                # @LEMUR_SHOP у прізвищі — 1⭐/день, лише від 1 купленого акаунта
                                if (p.name_active and purchases >= PROMO_NAME_MIN_PURCHASES
                                        and not (p.name_last_rewarded_at and p.name_last_rewarded_at >= today_start)):
                                    user.balance_stars += 1
                                    user.balance_usd += Decimal(str(settings.STAR_DISPLAY_USD))
                                    p.name_last_rewarded_at = now
                                    p.name_total_rewarded += 1
                                    given += 1
                                    gave_name = True
                                user_lang = user.lang or "ru"
                        if given > 0:
                            rewarded_users += 1
                            total_given += given
                            if gave_bio:
                                bio_rewarded += 1
                            if gave_name:
                                name_rewarded += 1
                        if _bot and given > 0:
                            txt = _DAILY_REWARD_MSG.get(user_lang, _DAILY_REWARD_MSG["ua"]).format(stars=given)
                            try:
                                await _bot.send_message(promo.user_id, txt, parse_mode="HTML")
                            except Exception:
                                pass
                    except Exception as e:
                        log.warning("bio_promo daily reward error user=%s: %s", promo.user_id, e)
                    await asyncio.sleep(0.3)

                # Фіксуємо дату ПЕРЕД звітом — щоб навіть при збої звіту не повторити виплату
                await _set_promo_reward_done_date(today_iso)

                if _bot and settings.ADMIN_IDS:
                    channel = settings.CHANNEL_USERNAME.lstrip("@")
                    rub = await _stars_to_rub(total_given)
                    report = (
                        f"📊 <b>Ежедневная промо-выплата</b>\n\n"
                        f"👥 Пользователей начислено: <b>{rewarded_users}</b>\n"
                        f"📝 За фразу в био: <b>{bio_rewarded}</b> (×1⭐)\n"
                        f"🏷 За @{channel} в фамилии: <b>{name_rewarded}</b> (×1⭐)\n"
                        f"⭐ Всего начислено: <b>{total_given}⭐</b> (~{rub}₽)\n"
                        f"📅 {today_iso}"
                    )
                    for admin_id in settings.ADMIN_IDS:
                        try:
                            await _bot.send_message(admin_id, report, parse_mode="HTML")
                        except Exception:
                            pass

                _last_run_date = today
                log.info("bio_promo daily reward done for %s: users=%d bio=%d name=%d total=%d⭐",
                         today_iso, rewarded_users, bio_rewarded, name_rewarded, total_given)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("bio_promo_midnight_rewarder error: %s", e)
        await asyncio.sleep(60)  # poll every minute


async def _keepalive(url: str) -> None:
    """Пінгує власний /health кожні 5 хв, перший пінг через 60с після старту."""
    async with httpx.AsyncClient(timeout=10) as client:
        await asyncio.sleep(60)
        while True:
            try:
                await client.get(url)
                log.info("keepalive ping ok")
            except Exception as e:
                log.warning("keepalive ping failed: %s", e)
            await asyncio.sleep(300)

@asynccontextmanager
async def lifespan(app: FastAPI):
    global _bot, _dp, _polling_task, _BOT_USERNAME

    if not settings.BOT_TOKEN:
        log.error("BOT_TOKEN не задано")
        yield
        return

    log.info("Підключення до БД...")
    await create_tables()
    log.info("БД готова")
    async def _rub_migrate_bg():
        # Курс може бути тимчасово недоступний — пробуємо кілька разів у ЦЬОМУ ж запуску.
        for _ in range(20):
            try:
                if await _rub_rate_or_none():
                    await migrate_rub_balances_to_stars_once()
                    return
            except Exception as e:
                log.warning("RUB→⭐ migration error: %s", e)
            await asyncio.sleep(30)
    asyncio.create_task(_rub_migrate_bg())

    _bot = Bot(token=settings.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    _dp = Dispatcher(storage=MemoryStorage())
    try:
        bot_info = await _bot.get_me()
        _BOT_USERNAME = bot_info.username
    except Exception:
        pass

    from lemur_shop.handlers import admin, profile, shop, start
    _dp.include_router(start.router)
    _dp.include_router(shop.router)
    _dp.include_router(profile.router)
    _dp.include_router(admin.router)
    from lemur_shop.handlers import payments as _pay_handlers
    _dp.include_router(_pay_handlers.router)
    from lemur_shop.handlers import topup as _topup_handlers
    _dp.include_router(_topup_handlers.router)

    from aiogram.types import BotCommand, BotCommandScopeAllPrivateChats, BotCommandScopeChat

    _public_commands = [
        BotCommand(command="start", description="🦎 Открыть магазин"),
        BotCommand(command="info", description="ℹ️ Информация, документы, поддержка"),
    ]
    _admin_commands = _public_commands + [
        BotCommand(command="balance",  description="💰 Баланс користувача"),
        BotCommand(command="topup",    description="➕ Поповнити баланс"),
        BotCommand(command="deduct",   description="➖ Списати зірки"),
        BotCommand(command="ban",      description="🚫 Заблокувати"),
        BotCommand(command="unban",    description="✅ Розблокувати"),
        BotCommand(command="stats",    description="📊 Статистика"),
        BotCommand(command="promocheck", description="🔄 Перевірити промо (біо+нік)"),
        BotCommand(command="refaudit",   description="🔎 Аудит рефералів"),
        BotCommand(command="myid",     description="🪪 Мій ID"),
    ]

    try:
        await _bot.set_my_commands(_public_commands, scope=BotCommandScopeAllPrivateChats())
        for admin_id in settings.ADMIN_IDS:
            try:
                await _bot.set_my_commands(_admin_commands, scope=BotCommandScopeChat(chat_id=admin_id))
            except Exception as e:
                log.warning("set_my_commands for admin %s failed: %s", admin_id, e)
    except Exception as e:
        log.warning("set_my_commands failed: %s", e)

    webapp_url = settings.WEBAPP_URL.rstrip("/") if settings.WEBAPP_URL else ""
    use_webhook = False

    if webapp_url.startswith("https://"):
        try:
            allowed = _dp.resolve_used_update_types()
            await _bot.set_webhook(
                webapp_url + "/webhook",
                drop_pending_updates=True,
                allowed_updates=allowed,
            )
            use_webhook = True
            log.info("Webhook: %s/webhook (updates: %s)", webapp_url, allowed)
        except Exception as e:
            log.warning("Webhook не вдалось (%s) — polling", e)
            await _bot.delete_webhook()

    if not use_webhook:
        await _bot.delete_webhook(drop_pending_updates=False)
        _polling_task = asyncio.create_task(
            _dp.start_polling(_bot, allowed_updates=_dp.resolve_used_update_types())
        )

    if webapp_url.startswith("https://"):
        _keepalive_task = asyncio.create_task(_keepalive(webapp_url + "/health"))

    await _run_bio_promo_migration()
    try:
        await load_overrides()
    except Exception as e:
        log.warning("load_overrides at startup failed: %s", e)
    try:
        await _revert_partner_referral_payouts()
    except Exception as e:
        log.warning("partner ref-payout revert failed: %s", e)
    try:
        await _backfill_referral_payouts()
    except Exception as e:
        log.warning("referral backfill failed: %s", e)
    _bio_promo_task = asyncio.create_task(_bio_promo_hourly_checker())
    _bio_promo_midnight_task = asyncio.create_task(_bio_promo_midnight_rewarder())
    asyncio.create_task(_backfill_referral_qualification())

    log.info("🦎 Лемур бот запущено (%s)", "webhook" if use_webhook else "polling")
    yield

    if _keepalive_task:
        _keepalive_task.cancel()
        try:
            await _keepalive_task
        except asyncio.CancelledError:
            pass
    if _bio_promo_task:
        _bio_promo_task.cancel()
        try:
            await _bio_promo_task
        except asyncio.CancelledError:
            pass
    if _bio_promo_midnight_task:
        _bio_promo_midnight_task.cancel()
        try:
            await _bio_promo_midnight_task
        except asyncio.CancelledError:
            pass
    if _polling_task:
        _polling_task.cancel()
        try:
            await _polling_task
        except asyncio.CancelledError:
            pass
    await _bot.session.close()


app = FastAPI(title="Lemur Shop", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _asset_cache_headers(request: Request, call_next):
    """Хешовані ассети (/assets/index-XXXX.js) незмінні — кешуємо надовго,
    щоб не перекачувати бандл при кожному відкритті (важливо для слабкого
    з'єднання). index.html лишається no-cache (див. spa_fallback)."""
    response = await call_next(request)
    if request.url.path.startswith("/assets/"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return response


# ─── Static files ─────────────────────────────────────────────────────────────

if os.path.exists(os.path.join(STATIC_DIR, "assets")):
    app.mount("/assets", StaticFiles(directory=os.path.join(STATIC_DIR, "assets")), name="assets")


# ─── Telegram initData auth ───────────────────────────────────────────────────

def _validate_init_data(init_data: str) -> dict:
    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    hash_val = pairs.pop("hash", "")
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret = hmac.new(b"WebAppData", settings.BOT_TOKEN.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, hash_val):
        raise HTTPException(status_code=401, detail="Invalid initData")
    return json.loads(unquote(pairs.get("user", "{}")))


async def get_current_user(x_init_data: str = Header(...)) -> User:
    tg_user = _validate_init_data(x_init_data)
    tg_id = int(tg_user["id"])
    async with AsyncSessionLocal() as s:
        user = await s.get(User, tg_id)
        if not user:
            raise HTTPException(status_code=404, detail="User not found. Start bot first.")
        if user.is_banned:
            raise HTTPException(status_code=403, detail="banned")
        # expunge щоб атрибути залишились доступні після закриття сесії
        s.expunge(user)
    return user


def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.id not in settings.ADMIN_IDS:
        raise HTTPException(status_code=403, detail="Forbidden")
    return user


# ─── Webhook ──────────────────────────────────────────────────────────────────

@app.post("/webhook")
async def telegram_webhook(request: Request):
    if _dp is None or _bot is None:
        return Response(status_code=503)
    data = await request.json()
    update = Update.model_validate(data, context={"bot": _bot})
    await _dp.feed_update(_bot, update)
    return Response()


# ─── Health ───────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {"ok": True}


# ─── Schemas ──────────────────────────────────────────────────────────────────

class BuyRequest(BaseModel):
    category: str
    pay_with: str = "stars"   # 'stars' | 'rub' — з якого балансу списувати

class SetLangRequest(BaseModel):
    lang: str



# ─── API Routes ───────────────────────────────────────────────────────────────


@app.get("/api/me")
async def api_me(user: User = Depends(get_current_user)):
    uah = await get_rate("UAH")
    rub = await get_rate("RUB")
    async with AsyncSessionLocal() as s:
        orders_count = await s.scalar(select(func.count()).where(Order.user_id == user.id))
    lang = user.lang
    stars = user.balance_stars
    usd_display = round(stars * settings.STAR_DISPLAY_USD, 2)
    rub_bal = float(user.balance_rub or 0)          # реальний рублёвий баланс
    return {
        "id":            user.id,
        "name":          user.full_name or user.username or str(user.id),
        "username":      user.username,
        "lang":          lang,
        "balance_stars": stars,
        "balance_usd":   usd_display,
        "balance_uah":   round(usd_display * uah, 0),
        # balance_rub — ОКРЕМИЙ рублёвий баланс (не перерахунок зірок!).
        "balance_rub":   round(rub_bal, 2),
        # Ціна в рублях за 1⭐ (для показу «⭐ (₽)» на клієнті поруч із зірками).
        "rub_per_star":  round(settings.STAR_DISPLAY_USD * float(rub), 4) if rub else 0,
        "rate_uah":      uah,
        "rate_rub":      rub,
        "orders_count":  orders_count,
        "is_admin":      user.id in settings.ADMIN_IDS,
        "is_partner":    bool(user.is_partner),
        "preview_mode":  settings.PREVIEW_MODE,
        "bot_username":  _BOT_USERNAME or "",
        "cashera_fee_pct": settings.CASHERA_FEE_PCT,
    }


@app.post("/api/set-lang")
async def api_set_lang(body: SetLangRequest, user: User = Depends(get_current_user)):
    if body.lang not in ("ua", "ru", "en"):
        raise HTTPException(status_code=400, detail="Invalid lang")
    async with AsyncSessionLocal() as s:
        async with s.begin():
            u = await s.get(User, user.id)
            if u:
                u.lang = body.lang
    return {"ok": True}


class ExchangeRequest(BaseModel):
    amount_rub: float


@app.post("/api/exchange")
async def api_exchange(body: ExchangeRequest, user: User = Depends(get_current_user)):
    """Обмін РУБЛЬОВОГО балансу на ЗІРКИ (тільки в один бік: ₽→⭐, назад не можна).
    amount_rub — скільки ₽ списати; нараховуємо еквівалент у ⭐ за актуальним курсом."""
    amount_rub = Decimal(str(round(body.amount_rub, 2)))
    if amount_rub <= 0:
        raise HTTPException(status_code=400, detail="Invalid amount")
    rub_rate = await get_rate_live("RUB")
    if not rub_rate or float(rub_rate) <= 0:
        raise HTTPException(status_code=503, detail="rate_unavailable")
    # округлення ВНИЗ — обмін не може дати «зайву» зірку
    stars = int((float(amount_rub) / float(rub_rate)) / settings.STAR_DISPLAY_USD + 1e-9)
    if stars <= 0:
        raise HTTPException(status_code=400, detail="amount_too_small")
    usd = Decimal(str(round(float(amount_rub) / float(rub_rate), 4)))
    async with AsyncSessionLocal() as s:
        async with s.begin():
            u = await s.get(User, user.id, with_for_update=True)
            if (u.balance_rub or Decimal("0")) < amount_rub:
                raise HTTPException(status_code=402, detail="insufficient_balance")
            u.balance_rub = (u.balance_rub or Decimal("0")) - amount_rub
            u.balance_stars = u.balance_stars + stars
            u.balance_usd = u.balance_usd + usd
            new_rub = u.balance_rub
            new_stars = u.balance_stars
    log.info("EXCHANGE: user=%s ₽%g→⭐%s rub_bal=%g stars_bal=%s",
             user.id, float(amount_rub), stars, float(new_rub), new_stars)
    return {"ok": True, "spent_rub": float(amount_rub), "stars": stars,
            "balance_rub": round(float(new_rub), 2), "balance_stars": new_stars}



@app.get("/api/categories")
async def api_categories(user: User = Depends(get_current_user)):
    return [
        {
            "category":       cat,
            "flag":           info["flag"],
            "title":          info["title"],
            "title_ru":       info.get("title_ru", info["title"]),
            "title_ua":       info.get("title_ua", info["title"]),
            "phone_prefix":   info.get("phone_prefix", ""),
            "price_usd":      info["price_usd"],
            "price_stars":    sell_price_stars(cat),
            "discount_stars": info.get("discount_stars"),
        }
        for cat, info in CATEGORIES.items()
        if not is_category_disabled(cat)
    ]


@app.post("/api/buy")
async def api_buy(body: BuyRequest, user: User = Depends(get_current_user)):
    cat_info = CATEGORIES.get(body.category)
    if not cat_info or is_category_disabled(body.category):
        raise HTTPException(status_code=400, detail="Unknown category")

    # Ціна продажу у ⭐ (з урахуванням оверайда адміна / знижки)
    shop_price_stars = sell_price_stars(body.category)
    # price_usd завжди = реальна зірочна оплата, а не прайсова ціна
    shop_price_usd = Decimal(str(round(shop_price_stars * settings.STAR_DISPLAY_USD, 4)))

    # Оплата: зірки (за замовчуванням) або рублёвий баланс (за актуальним курсом).
    pay_with = (body.pay_with or "stars").lower()
    price_rub = Decimal("0")
    if pay_with == "rub":
        rub_rate = await get_rate_live("RUB")
        if not rub_rate or float(rub_rate) <= 0:
            raise HTTPException(status_code=503, detail="rate_unavailable")
        price_rub = Decimal(max(1, round(shop_price_stars * settings.STAR_DISPLAY_USD * float(rub_rate))))
        if (user.balance_rub or Decimal("0")) < price_rub:
            raise HTTPException(status_code=402, detail="insufficient_balance")
    else:
        if user.balance_stars < shop_price_stars:
            raise HTTPException(status_code=402, detail="insufficient_balance")

    # Захист від подвійного натискання: блокуємо повторне замовлення тієї ж категорії протягом 30 сек
    async with AsyncSessionLocal() as s:
        recent = await s.scalar(
            select(Order.id).where(
                Order.user_id == user.id,
                Order.category == body.category,
                Order.created_at >= datetime.utcnow() - timedelta(seconds=30),
            ).limit(1)
        )
    if recent:
        raise HTTPException(status_code=429, detail="duplicate_order")

    try:
        phone, lolz_item_id, lolz_price = await auto_buy_category(body.category)
    except (LolzApiError, ValueError, httpx.TimeoutException) as e:
        err = str(e).lower()
        if "no accounts available" in err or "no purchasable" in err:
            detail = "no_accounts"
        elif "margin too low" in err:
            detail = "service_unavailable"
        elif any(k in err for k in ("timeout", "timed out", "connection")):
            detail = "timeout"
        else:
            detail = "buy_failed"
        log.warning("auto_buy_category failed for %s: %s (%s)", body.category, type(e).__name__, e)
        if _bot and settings.ADMIN_IDS:
            cat_label = body.category.upper()
            err_txt = (
                f"⚠️ <b>Помилка покупки акаунту!</b>\n\n"
                f"👤 Покупець: <code>{user.id}</code>"
                + (f" (@{user.username})" if user.username else "") + "\n"
                f"🌍 Категорія: <b>{cat_label}</b>\n"
                f"❌ Помилка: <code>{str(e)[:600]}</code>"
            )
            for admin_id in settings.ADMIN_IDS:
                try:
                    await _bot.send_message(admin_id, err_txt, parse_mode="HTML")
                except Exception:
                    pass
        raise HTTPException(status_code=502, detail=detail)

    lolz_cost = Decimal(str(round(lolz_price, 2)))

    async with AsyncSessionLocal() as s:
        async with s.begin():
            u = await s.get(User, user.id, with_for_update=True)
            if pay_with == "rub":
                if (u.balance_rub or Decimal("0")) < price_rub:
                    raise HTTPException(status_code=402, detail="insufficient_balance")
                bal_before = f"₽{float(u.balance_rub or 0):g}"
                u.balance_rub = (u.balance_rub or Decimal("0")) - price_rub
                bal_after = f"₽{float(u.balance_rub):g}"
            else:
                if u.balance_stars < shop_price_stars:
                    raise HTTPException(status_code=402, detail="insufficient_balance")
                bal_before = f"⭐{u.balance_stars}"
                u.balance_stars = u.balance_stars - shop_price_stars
                u.balance_usd   = max(Decimal(0), u.balance_usd - shop_price_usd)
                bal_after = f"⭐{u.balance_stars}"
            order = Order(
                user_id=user.id,
                product_id=0,
                lolz_item_id=lolz_item_id,
                price_usd=shop_price_usd,
                cost_usd=lolz_cost,
                category=body.category,
                status="delivered",
                delivered_data=phone,
                resend_count=0,
            )
            s.add(order)
            await s.flush()
            order_id = order.id
            created_at = order.created_at
            log.info("BUY: user=%s category=%s item=#%s price=⭐%s pay=%s balance %s→%s",
                     user.id, body.category, lolz_item_id, shop_price_stars, pay_with, bal_before, bal_after)

    # Партнёр (пріоритет) або звичайний 25⭐ реф-бонус
    partner_cut, ref_bonus_stars = await credit_partner_or_referral(user, order_id, shop_price_usd, lolz_cost, body.category)
    ref_bonus_usd = Decimal(str(round(ref_bonus_stars * settings.STAR_DISPLAY_USD, 4)))

    # Нотифікація адміну (об'єднана: покупка + реф/партнёр + чистий прибуток)
    if _bot and settings.ADMIN_IDS:
        from lemur_shop.services.lolz_shop import CATEGORIES as _CATS
        cat_info = _CATS.get(body.category, {})
        profit = shop_price_usd - lolz_cost
        net_after = profit - partner_cut - ref_bonus_usd
        uname = f"@{user.username}" if user.username else f"ID:{user.id}"
        flag = cat_info.get("flag", "")
        title = cat_info.get("title", body.category.upper())
        stars_usd_val = shop_price_stars * settings.STAR_DISPLAY_USD
        deduction_line = ""
        if partner_cut > 0:
            # хто пригласив + скільки днів таймера лишилось у реферала
            async with AsyncSessionLocal() as _s:
                _ref = await _s.get(User, user.referred_by_id)
            p_name = (f"@{_ref.username}" if _ref and _ref.username else f"ID:{user.referred_by_id}")
            days_left = _partner_days_left(user.created_at)
            deduction_line += (
                f"🤝 <b>Партнёрская система</b>\n"
                f"   Пригласил: {p_name}\n"
                f"   Партнёру ({int(PARTNER_PCT*100)}%): <b>-${float(partner_cut):.2f}</b>\n"
                f"   ⏳ Таймер реферала: осталось {days_left} дн.\n"
            )
        if ref_bonus_stars > 0:
            deduction_line += (
                f"🎁 <b>Реферальная система</b>\n"
                f"   Реф-бонус: <b>-⭐{ref_bonus_stars}</b> (-${float(ref_bonus_usd):.2f})\n"
            )
        if deduction_line:
            deduction_line += f"💰 Чистий (після виплат): <b>${float(net_after):.2f}</b>\n"
        pay_line = (f"💫 Ціна: <b>⭐{shop_price_stars}</b> (~${stars_usd_val:.2f})\n"
                    if pay_with != "rub" else
                    f"💫 Ціна: <b>{float(price_rub):g} ₽</b> (⭐{shop_price_stars}, оплата з рублёвого балансу)\n")
        txt = (
            f"🛒 <b>Нова покупка!</b>\n\n"
            f"👤 {uname} (<code>{user.id}</code>)\n"
            f"📦 {flag} {title}\n"
            f"{pay_line}"
            f"💸 Витрати: ${float(lolz_cost):.2f}\n"
            f"💰 Прибуток: <b>${float(profit):.2f}</b>\n"
            f"{deduction_line}\n"
            f"📱 Номер: <code>{phone}</code>\n"
            f"🆔 ID: <code>{lolz_item_id}</code>"
        )
        for admin_id in settings.ADMIN_IDS:
            try:
                await _bot.send_message(admin_id, txt, parse_mode="HTML")
            except Exception as e:
                log.warning("Admin notify failed for %s: %s", admin_id, e)

    # Повідомлення покупцю в чат: вітання + номер + час + інструкція + як отримати код
    if _bot:
        try:
            from datetime import timezone as _tz
            _dt = (created_at or datetime.utcnow())
            try:
                from zoneinfo import ZoneInfo as _ZI
                buy_time = _dt.replace(tzinfo=_tz.utc).astimezone(_ZI("Europe/Kyiv")).strftime("%d.%m.%Y %H:%M")
            except Exception:
                buy_time = _dt.strftime("%d.%m.%Y %H:%M")
            buyer_txt = (
                "<b>Спасибо за покупку!</b>\n\n"
                "Ваш аккаунт успешно оформлен в Lemur Shop.\n\n"
                f"Номер аккаунта: <code>{phone}</code>\n"
                f"Время покупки: {buy_time} (Киев)\n\n"
                "<b>Обязательно прочитайте инструкцию</b> перед входом — как закрепить "
                "аккаунт за собой и что категорически нельзя делать:\n"
                "https://t.me/LEMUR_SHOP/162\n\n"
                "<b>Как получить код входа:</b>\n"
                "1. Откройте бота\n"
                "2. Вкладка «Профиль» → «Мои аккаунты»\n"
                "3. Раскройте нужный аккаунт (стрелочка)\n"
                "4. Там будет номер и кнопка «Получить код»\n\n"
                "Приятного пользования."
            )
            await _bot.send_message(user.id, buyer_txt, parse_mode="HTML")
        except Exception as e:
            log.warning("Buyer notify failed for %s: %s", user.id, e)

    # Публічний пост у канал-вітрину (соц-докз). Без прибутку/витрат — лише
    # хто, що і за скільки. Номер замаскований до перших 3 цифр.
    if _bot and settings.SELL_CHANNEL_USERNAME:
        try:
            from lemur_shop.services.lolz_shop import CATEGORIES as _CATS
            _info = _CATS.get(body.category, {})
            _flag = _info.get("flag", "📱")
            _title = _info.get("title_ru") or _info.get("title") or (body.category or "").upper()
            _buyer = f"@{user.username}" if user.username else (user.full_name or "Покупатель")
            sell_txt = (
                f"🛒 <b>Новая покупка!</b>\n\n"
                f"👤 {_buyer}\n"
                f"{_flag} <b>{_title}</b>\n"
                f"📱 <code>{_mask_phone(phone)}</code>\n"
                f"💫 Сумма: <b>⭐{shop_price_stars}</b>\n\n"
                f"@{_BOT_USERNAME}"
            )
            await _bot.send_message(settings.SELL_CHANNEL_USERNAME, sell_txt, parse_mode="HTML")
        except Exception as e:
            log.warning("Sell-channel post failed: %s", e)

    return {"order_id": order_id, "phone": phone, "created_at": created_at.isoformat()}


# ─── Fragment: продаж Telegram Stars / Premium ──────────────────────────────────

STARS_PACKAGES = [50, 100, 500, 1000, 2500]
PREMIUM_MONTHS = [3, 6, 12]


@app.get("/api/fragment/prices")
async def api_fragment_prices(user: User = Depends(get_current_user)):
    from lemur_shop.services import fragment_pricing as fp
    rate = await get_rate("RUB")
    stars = [fp.quote_stars(q, rate_rub=rate) for q in STARS_PACKAGES]
    premium = [fp.quote_premium(m, rate_rub=rate) for m in PREMIUM_MONTHS]
    return {
        "rate_rub": rate,
        "star_cost_usd": settings.FRAGMENT_STAR_COST_USD,
        "stars_margin_pct": settings.FRAGMENT_STARS_MARGIN_PCT,
        "stars_fee_usd": settings.FRAGMENT_STARS_FEE_USD,
        "star_display_usd": settings.STAR_DISPLAY_USD,
        "stars_packages": stars,
        "premium_options": premium,
        "stars_min": 50, "stars_max": 10_000_000,
    }


class FragmentBuyRequest(BaseModel):
    kind: str            # 'stars' | 'premium'
    username: str
    quantity: int = 0    # для stars
    months: int = 0      # для premium


@app.post("/api/fragment/buy")
async def api_fragment_buy(body: FragmentBuyRequest, user: User = Depends(get_current_user)):
    from lemur_shop.services import fragment_pricing as fp
    from lemur_shop.services.fragment_buy import buy_stars, buy_premium

    uname = (body.username or "").strip().lstrip("@")
    if not uname or len(uname) < 3:
        raise HTTPException(status_code=400, detail="bad_username")

    # 1) Рахуємо ціну продажу + собівартість
    if body.kind == "stars":
        qty = int(body.quantity)
        if qty < 50 or qty > 10_000_000:
            raise HTTPException(status_code=400, detail="bad_quantity")
        q = fp.quote_stars(qty)
        label = f"⭐{qty}"
    elif body.kind == "premium":
        months = int(body.months)
        if months not in PREMIUM_MONTHS:
            raise HTTPException(status_code=400, detail="bad_months")
        q = fp.quote_premium(months)
        label = f"Premium {months}м"
    else:
        raise HTTPException(status_code=400, detail="bad_kind")

    price_stars = fp.usd_to_shop_stars(q["sell_usd"])
    price_usd = Decimal(str(round(price_stars * settings.STAR_DISPLAY_USD, 4)))
    cost_usd = Decimal(str(q["cost_usd"]))

    if user.balance_stars < price_stars:
        raise HTTPException(status_code=402, detail="insufficient_balance")

    # 2) Списуємо баланс і створюємо замовлення 'pending' (одна транзакція)
    async with AsyncSessionLocal() as s:
        async with s.begin():
            u = await s.get(User, user.id, with_for_update=True)
            if u.balance_stars < price_stars:
                raise HTTPException(status_code=402, detail="insufficient_balance")
            u.balance_stars -= price_stars
            u.balance_usd = max(Decimal(0), u.balance_usd - price_usd)
            order = Order(
                user_id=user.id, product_id=0,
                price_usd=price_usd, cost_usd=cost_usd,
                category=f"fragment_{body.kind}",
                status="pending",
                smm_quantity=int(body.quantity) if body.kind == "stars" else int(body.months),
                delivered_data=f"@{uname}",
            )
            s.add(order)
        await s.refresh(order)
    order_id = order.id

    # 3) Виконуємо через Fragment + гаманець бота
    try:
        if body.kind == "stars":
            res = await buy_stars(uname, int(body.quantity), confirm=True)
        else:
            res = await buy_premium(uname, int(body.months), confirm=True)
        ok = res.ok
        detail = res.detail
    except Exception as e:
        log.exception("fragment buy failed order=%s", order_id)
        ok, detail, res = False, str(e), None

    # 4) Успіх → delivered; помилка → рефанд + failed
    if ok:
        async with AsyncSessionLocal() as s:
            async with s.begin():
                o = await s.get(Order, order_id, with_for_update=True)
                o.status = "delivered"
        if _bot and settings.ADMIN_IDS:
            uref = f"@{user.username}" if user.username else f"ID:{user.id}"
            dry = " · DRY-RUN" if getattr(res, "dry_run", False) else ""
            txt = (
                f"🎁 <b>Fragment: {label} → @{uname}</b>{dry}\n\n"
                f"👤 Покупець: {uref} (<code>{user.id}</code>)\n"
                f"💵 Ціна: <b>⭐{price_stars}</b> (${q['sell_usd']:.2f})\n"
                f"📦 Собівартість: ${q['cost_usd']:.2f} · 📈 Прибуток: <b>${q['profit_usd']:.2f}</b>\n"
                f"🧾 Замовлення #{order_id}"
            )
            for admin_id in settings.ADMIN_IDS:
                try:
                    await _bot.send_message(admin_id, txt, parse_mode="HTML")
                except Exception:
                    pass
        return {"ok": True, "order_id": order_id, "label": label,
                "recipient": uname, "price_stars": price_stars,
                "dry_run": getattr(res, "dry_run", False), "detail": detail}

    # рефанд
    async with AsyncSessionLocal() as s:
        async with s.begin():
            u = await s.get(User, user.id, with_for_update=True)
            u.balance_stars += price_stars
            u.balance_usd = u.balance_usd + price_usd
            o = await s.get(Order, order_id, with_for_update=True)
            o.status = "failed"
    log.warning("fragment buy refunded order=%s user=%s: %s", order_id, user.id, detail)
    raise HTTPException(status_code=502, detail="fragment_failed")


@app.get("/api/admin/fragment/cookies")
async def api_admin_fragment_cookies_get(admin: User = Depends(require_admin)):
    from lemur_shop.services.lemurpanel import cookie_status
    return await cookie_status()


class FragmentCookiesBody(BaseModel):
    cookies: str


@app.post("/api/admin/fragment/cookies")
async def api_admin_fragment_cookies_set(body: FragmentCookiesBody, admin: User = Depends(require_admin)):
    from lemur_shop.services.lemurpanel import save_fragment_cookies, cookie_status, CookieError
    try:
        cookies = await save_fragment_cookies(body.cookies)
    except CookieError as e:
        raise HTTPException(status_code=400, detail=str(e))
    st = await cookie_status()
    return {"ok": True, "count": len(cookies), **st}


@app.delete("/api/admin/fragment/cookies")
async def api_admin_fragment_cookies_clear(admin: User = Depends(require_admin)):
    from lemur_shop.services.lemurpanel import clear_fragment_cookies, cookie_status
    await clear_fragment_cookies()
    return {"ok": True, **(await cookie_status())}


# ═══════════════════════════════════════════════════════════════════════════════
#  АДМІН: керування закупкою акаунтів (pmin/pmax/ціна продажу) + перевірка стоку
# ═══════════════════════════════════════════════════════════════════════════════
class CategorySetBody(BaseModel):
    category: str
    pmin: float | None = None
    pmax: float | None = None
    price_stars: int | None = None


class CategoryCheckBody(BaseModel):
    category: str
    pmin: float | None = None
    pmax: float | None = None


@app.get("/api/admin/categories")
async def api_admin_categories(admin: User = Depends(require_admin)):
    ov = get_overrides()
    out = []
    for code, info in CATEGORIES.items():
        o = ov.get(code) or {}
        out.append({
            "category":   code,
            "flag":       info["flag"],
            "title_ru":   info.get("title_ru", info["title"]),
            "country":    info["country"],
            "macro":      bool(info.get("macro")),
            "disabled":   is_category_disabled(code),
            "cost_usd":   info.get("price_usd"),
            "default":    category_defaults(code),
            "effective":  {**effective_bounds(code), "price_stars": sell_price_stars(code)},
            "override":   {"pmin": o.get("pmin"), "pmax": o.get("pmax"), "price_stars": o.get("price_stars")},
        })
    return out


@app.post("/api/admin/categories/set")
async def api_admin_categories_set(body: CategorySetBody, admin: User = Depends(require_admin)):
    if body.category not in CATEGORIES:
        raise HTTPException(status_code=400, detail="unknown_category")
    # Санітизація діапазонів
    pmin = body.pmin
    pmax = body.pmax
    if pmin is not None and pmin < 0:
        raise HTTPException(status_code=400, detail="pmin must be >= 0")
    if pmax is not None and pmax <= 0:
        raise HTTPException(status_code=400, detail="pmax must be > 0")
    if pmin is not None and pmax is not None and pmin >= pmax:
        raise HTTPException(status_code=400, detail="pmin must be < pmax")
    if body.price_stars is not None and body.price_stars < 1:
        raise HTTPException(status_code=400, detail="price_stars must be >= 1")
    try:
        saved = await save_category_override(body.category, pmin=pmin, pmax=pmax, price_stars=body.price_stars)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {
        "ok": True,
        "override": saved,
        "effective": {**effective_bounds(body.category), "price_stars": sell_price_stars(body.category)},
    }


@app.post("/api/admin/categories/check")
async def api_admin_categories_check(body: CategoryCheckBody, admin: User = Depends(require_admin)):
    info = CATEGORIES.get(body.category)
    if not info:
        raise HTTPException(status_code=400, detail="unknown_category")
    d = category_defaults(body.category)
    pmax = body.pmax if body.pmax is not None else d["pmax"]
    pmin = body.pmin if body.pmin is not None else None
    try:
        res = await check_stock(info["country"], float(pmax or 2.5), pmin)
    except (LolzApiError, httpx.TimeoutException) as e:
        raise HTTPException(status_code=502, detail=str(e)[:300])
    return {"ok": True, "country": info["country"], "pmin": pmin, "pmax": pmax, **res}


class CategoryToggleBody(BaseModel):
    category: str
    enabled: bool


@app.post("/api/admin/categories/toggle")
async def api_admin_categories_toggle(body: CategoryToggleBody, admin: User = Depends(require_admin)):
    """Вмикає/вимикає категорію з продажу (показ у магазині + можливість купити)."""
    if body.category not in CATEGORIES:
        raise HTTPException(status_code=400, detail="unknown_category")
    try:
        enabled = await set_category_enabled(body.category, body.enabled)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "category": body.category, "disabled": not enabled}


# ═══════════════════════════════════════════════════════════════════════════════
#  ПАРТНЁРСЬКИЙ API  (програмні покупки TG-акаунтів за API-ключем)
#  – автентифікація за ключем (Authorization: Bearer <key> або X-API-Key)
#  – rate-limiting per-key і per-IP (захист від DDoS/абузу)
#  – НЕ нараховує партнёрські комісії й реферальні бонуси
#  – кожна покупка позначається via_api=True для окремої адмін-статистики
# ═══════════════════════════════════════════════════════════════════════════════

def _gen_api_key() -> str:
    import secrets
    return "lemur_" + secrets.token_hex(20)   # 6 + 40 = 46 символів (влазить у VARCHAR(48))


async def get_api_partner(request: Request,
                          authorization: str | None = Header(None),
                          x_api_key: str | None = Header(None)) -> User:
    """Автентифікація партнёра за API-ключем + базовий захист від DDoS."""
    ip = _client_ip(request)
    # Глобальний throttle по IP — навіть до перевірки ключа (проти брутфорсу/флуду)
    if not _rl.allow(f"api_ip:{ip}", 150, 60):
        raise HTTPException(status_code=429, detail="rate_limited")

    key = x_api_key
    if not key and authorization and authorization.lower().startswith("bearer "):
        key = authorization[7:].strip()
    if not key:
        raise HTTPException(status_code=401, detail="missing_api_key")

    async with AsyncSessionLocal() as s:
        partner = (await s.execute(select(User).where(User.api_key == key))).scalar_one_or_none()
        if partner:
            s.expunge(partner)
    if not partner:
        # штраф за неправильний ключ — жорсткіший ліміт на IP
        _rl.allow(f"api_bad:{ip}", 20, 60)
        raise HTTPException(status_code=401, detail="invalid_api_key")
    if partner.is_banned:
        raise HTTPException(status_code=403, detail="banned")
    if not partner.is_partner:
        raise HTTPException(status_code=403, detail="not_a_partner")
    # Загальний ліміт по ключу
    if not _rl.allow(f"api_key:{key}", 90, 60):
        raise HTTPException(status_code=429, detail="rate_limited")
    return partner


class ApiBuyRequest(BaseModel):
    category: str


@app.get("/api/v1/categories")
async def api_v1_categories(partner: User = Depends(get_api_partner)):
    return [
        {
            "category":     cat,
            "flag":         info["flag"],
            "title":        info.get("title_ru", info["title"]),
            "phone_prefix": info.get("phone_prefix", ""),
            "price_stars":  sell_price_stars(cat),
        }
        for cat, info in CATEGORIES.items()
        if not is_category_disabled(cat)
    ]


@app.get("/api/v1/balance")
async def api_v1_balance(partner: User = Depends(get_api_partner)):
    return {
        "balance_stars": partner.balance_stars,
        "balance_usd":   round(partner.balance_stars * settings.STAR_DISPLAY_USD, 2),
    }


@app.post("/api/v1/accounts/buy")
async def api_v1_buy(body: ApiBuyRequest, request: Request, partner: User = Depends(get_api_partner)):
    # Окремий, жорсткіший ліміт саме на покупки
    if not _rl.allow(f"api_buy:{partner.api_key}", 15, 60):
        raise HTTPException(status_code=429, detail="rate_limited")

    cat_info = CATEGORIES.get(body.category)
    if not cat_info or is_category_disabled(body.category):
        raise HTTPException(status_code=400, detail="unknown_category")

    price_stars = sell_price_stars(body.category)
    price_usd = Decimal(str(round(price_stars * settings.STAR_DISPLAY_USD, 4)))

    if partner.balance_stars < price_stars:
        raise HTTPException(status_code=402, detail="insufficient_balance")

    try:
        phone, lolz_item_id, lolz_price = await auto_buy_category(body.category)
    except (LolzApiError, ValueError, httpx.TimeoutException) as e:
        err = str(e).lower()
        if "no accounts available" in err or "no purchasable" in err:
            detail = "no_accounts"
        elif "margin too low" in err:
            detail = "service_unavailable"
        elif any(k in err for k in ("timeout", "timed out", "connection")):
            detail = "timeout"
        else:
            detail = "buy_failed"
        log.warning("API buy failed partner=%s cat=%s: %s (%s)", partner.id, body.category, type(e).__name__, e)
        raise HTTPException(status_code=502, detail=detail)

    lolz_cost = Decimal(str(round(lolz_price, 2)))
    async with AsyncSessionLocal() as s:
        async with s.begin():
            u = await s.get(User, partner.id, with_for_update=True)
            if u.balance_stars < price_stars:
                raise HTTPException(status_code=402, detail="insufficient_balance")
            bal_before = u.balance_stars
            u.balance_stars -= price_stars
            u.balance_usd = max(Decimal(0), u.balance_usd - price_usd)
            order = Order(
                user_id=partner.id, product_id=0, lolz_item_id=lolz_item_id,
                price_usd=price_usd, cost_usd=lolz_cost, category=body.category,
                status="delivered", delivered_data=phone, resend_count=0, via_api=True,
            )
            s.add(order)
            await s.flush()
            order_id = order.id
    log.info("API BUY: partner=%s cat=%s item=#%s stars=-%d balance %s→%s",
             partner.id, body.category, lolz_item_id, price_stars, bal_before, u.balance_stars)

    # НЕ нараховуємо партнёрку/рефералку для API-покупок (за вимогою)
    return {
        "ok": True,
        "order_id": order_id,
        "item_id": lolz_item_id,
        "phone": phone,
        "category": body.category,
        "price_stars": price_stars,
        "balance_stars": u.balance_stars,
    }


class ApiCodeRequest(BaseModel):
    item_id: int


@app.post("/api/v1/accounts/code")
async def api_v1_code(body: ApiCodeRequest, partner: User = Depends(get_api_partner)):
    if not _rl.allow(f"api_code:{partner.api_key}", 40, 60):
        raise HTTPException(status_code=429, detail="rate_limited")
    # Код видаємо лише якщо цей акаунт (item_id) належить замовленню партнёра
    async with AsyncSessionLocal() as s:
        order = (await s.execute(
            select(Order).where(Order.lolz_item_id == body.item_id, Order.user_id == partner.id)
            .order_by(Order.created_at.desc())
        )).scalars().first()
    if not order:
        raise HTTPException(status_code=404, detail="account_not_found")

    from lemur_shop.api.lolz import lolz as lolz_client
    try:
        code = await lolz_client.get_telegram_code(body.item_id)
    except (LolzApiError, httpx.TimeoutException) as e:
        err = str(e).lower()
        if any(k in err for k in ("timeout", "timed out", "connection")):
            raise HTTPException(status_code=502, detail="timeout")
        # lolz віддав помилку по акаунту — вважаємо сесію недійсною
        raise HTTPException(status_code=409, detail="session_invalid")
    if not code:
        # Код не видається — сесія акаунта недійсна / вхід недоступний
        raise HTTPException(status_code=409, detail="session_invalid")
    return {"ok": True, "item_id": body.item_id, "code": code}


@app.get("/api/v1/orders")
async def api_v1_orders(partner: User = Depends(get_api_partner)):
    async with AsyncSessionLocal() as s:
        rows = (await s.execute(
            select(Order).where(Order.user_id == partner.id, Order.via_api == True)
            .order_by(Order.created_at.desc()).limit(50)
        )).scalars().all()
    return [
        {
            "order_id":    o.id,
            "item_id":     o.lolz_item_id,
            "category":    o.category,
            "phone":       o.delivered_data,
            "price_stars": round(float(o.price_usd or 0) / settings.STAR_DISPLAY_USD),
            "created_at":  o.created_at.isoformat(),
        }
        for o in rows
    ]


# ─── Керування ключем із міні-аппа (Telegram-автентифікація) ───────────────────

@app.get("/api/partner/api-key")
async def api_partner_get_key(user: User = Depends(get_current_user)):
    if not (user.is_partner or user.id in settings.ADMIN_IDS):
        raise HTTPException(status_code=403, detail="not_a_partner")
    return {"api_key": user.api_key}


@app.post("/api/partner/api-key/regenerate")
async def api_partner_regen_key(user: User = Depends(get_current_user)):
    if not (user.is_partner or user.id in settings.ADMIN_IDS):
        raise HTTPException(status_code=403, detail="not_a_partner")
    new_key = _gen_api_key()
    async with AsyncSessionLocal() as s:
        async with s.begin():
            u = await s.get(User, user.id, with_for_update=True)
            u.api_key = new_key
    return {"api_key": new_key}


# ─── Окрема адмін-статистика по API-покупках ───────────────────────────────────

@app.get("/api/admin/api-stats")
async def api_admin_api_stats(admin: User = Depends(require_admin)):
    star = settings.STAR_DISPLAY_USD
    today0 = today_start_utc()
    async with AsyncSessionLocal() as s:
        total_cnt = await s.scalar(select(func.count()).where(Order.via_api == True)) or 0
        total_rev = await s.scalar(select(func.coalesce(func.sum(Order.price_usd), 0)).where(Order.via_api == True)) or 0
        total_cost = await s.scalar(select(func.coalesce(func.sum(Order.cost_usd), 0)).where(Order.via_api == True)) or 0
        today_cnt = await s.scalar(select(func.count()).where(Order.via_api == True, Order.created_at >= today0)) or 0
        today_rev = await s.scalar(select(func.coalesce(func.sum(Order.price_usd), 0)).where(Order.via_api == True, Order.created_at >= today0)) or 0
        partners_cnt = await s.scalar(select(func.count()).where(User.api_key.isnot(None))) or 0
        # ТОП партнёрів за API-покупками
        top_rows = (await s.execute(
            select(User.id, User.username, User.full_name,
                   func.count(Order.id).label("cnt"),
                   func.coalesce(func.sum(Order.price_usd), 0).label("rev"))
            .join(Order, Order.user_id == User.id)
            .where(Order.via_api == True)
            .group_by(User.id, User.username, User.full_name)
            .order_by(func.count(Order.id).desc())
            .limit(10)
        )).all()
    total_rev_f = float(total_rev)
    total_cost_f = float(total_cost)
    return {
        "total_orders":   int(total_cnt),
        "total_revenue_stars": round(total_rev_f / star),
        "total_revenue_usd":   round(total_rev_f, 2),
        "total_cost_usd":      round(total_cost_f, 2),
        "total_profit_usd":    round(total_rev_f - total_cost_f, 2),
        "today_orders":   int(today_cnt),
        "today_revenue_stars": round(float(today_rev) / star),
        "api_keys_issued": int(partners_cnt),
        "top_partners": [
            {
                "user_id": r.id,
                "name": r.username or r.full_name or f"ID {r.id}",
                "orders": int(r.cnt),
                "revenue_stars": round(float(r.rev) / star),
            }
            for r in top_rows
        ],
    }


# ─── Публічна документація партнёрського API (RU) ──────────────────────────────

@app.get("/api-docs", response_class=HTMLResponse)
async def api_docs_page(request: Request):
    base = str(request.base_url).rstrip("/")
    return HTMLResponse(_API_DOCS_HTML.replace("{{BASE}}", base))


@app.get("/privacy", response_class=HTMLResponse)
@app.get("/privacy.html", response_class=HTMLResponse)
async def privacy_page(request: Request):
    body = _PRIVACY_BODY.replace("{{SERVICE}}", _service_ident(str(request.base_url)))
    return HTMLResponse(_legal_wrap("Политика конфиденциальности", body))


@app.get("/terms", response_class=HTMLResponse)
@app.get("/offer.html", response_class=HTMLResponse)
async def terms_page(request: Request):
    body = (_TERMS_BODY
            .replace("{{SERVICE}}", _service_ident(str(request.base_url)))
            .replace("{{SUPPORT}}", _support_html()))
    return HTMLResponse(_legal_wrap("Пользовательское соглашение", body))


@app.get("/info", response_class=HTMLResponse)
async def info_page():
    rev = settings.REVIEWS_CHANNEL_USERNAME.lstrip("@")
    ch = settings.CHANNEL_USERNAME.lstrip("@")
    sup = settings.SUPPORT_USERNAME.lstrip("@")
    email_row = ""
    if settings.SUPPORT_EMAIL:
        email_row = (
            f'<a class="row" href="mailto:{settings.SUPPORT_EMAIL}">'
            f'<span class="ic">✉️</span><span><b>E-mail поддержки</b><br><span class="s">{settings.SUPPORT_EMAIL}</span></span>'
            f'<span class="chev">›</span></a>'
        )
    body = f"""
<p class="lead">Официальная информация о сервисе, документы и контакты поддержки.</p>

<h2>Документы</h2>
<a class="row" href="/terms"><span class="ic">📄</span><span><b>Пользовательское соглашение</b><br><span class="s">условия использования, оплата и возвраты</span></span><span class="chev">›</span></a>
<a class="row" href="/privacy"><span class="ic">🔒</span><span><b>Политика конфиденциальности</b><br><span class="s">как мы обрабатываем данные</span></span><span class="chev">›</span></a>

<h2>Поддержка</h2>
<a class="row" href="https://t.me/{sup}"><span class="ic">💬</span><span><b>Служба поддержки</b><br><span class="s">@{sup} · личный менеджер (не группа)</span></span><span class="chev">›</span></a>
{email_row}

<h2>Отзывы и соцсети</h2>
<a class="row" href="https://t.me/{rev}"><span class="ic">⭐</span><span><b>Отзывы покупателей</b><br><span class="s">@{rev} · реальные отзывы клиентов</span></span><span class="chev">›</span></a>
<a class="row" href="https://t.me/{ch}"><span class="ic">📣</span><span><b>Наш канал</b><br><span class="s">@{ch} · новости и акции</span></span><span class="chev">›</span></a>

<p class="s" style="margin-top:20px;color:var(--mut)">Продавец предоставляет цифровые товары и услуги. Все суммы указаны в Telegram Stars (⭐).</p>
"""
    return HTMLResponse(_legal_wrap("Информация", body))


@app.post("/api/get-code/{order_id}")
async def api_get_code(order_id: int, user: User = Depends(get_current_user)):
    from lemur_shop.api.lolz import lolz as lolz_client
    async with AsyncSessionLocal() as s:
        order = await s.get(Order, order_id)
    if not order or order.user_id != user.id:
        raise HTTPException(status_code=404, detail="Order not found")
    if not order.lolz_item_id:
        raise HTTPException(status_code=400, detail="No lolz item linked to this order")
    try:
        code = await lolz_client.get_telegram_code(order.lolz_item_id)
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))
    if not code:
        raise HTTPException(status_code=502, detail="Empty code returned")
    return {"code": code}


# Тільки реальні платні поповнення зараховують реферала (не адмінські видачі/бонуси)
PAID_TOPUP_METHODS = ("stars", "cryptobot", "heleket", "sbp")


# ─── Рублёвий баланс: усі поповнення, КРІМ Telegram Stars, ідуть у ₽ ─────────────
async def _rub_rate_or_none() -> float | None:
    try:
        return await get_rate_live("RUB")
    except Exception:
        return None


def _bal_str(user) -> str:
    return f"⭐{user.balance_stars} · {float(user.balance_rub or 0):g} ₽"


def _credit_topup(user, amount_usd: Decimal, rub_rate: float | None) -> tuple[str, int]:
    """Зараховує поповнення ($) на РУБЛЬОВИЙ баланс за актуальним курсом.
    Якщо курсу немає — фолбек на зірки, щоб не загубити гроші.
    Повертає (текст «+N ₽» / «⭐+N», зарахованих зірок)."""
    if rub_rate:
        rub = Decimal(str(round(float(amount_usd) * rub_rate, 2)))
        user.balance_rub = (user.balance_rub or Decimal("0")) + rub
        return f"{float(rub):g} ₽", 0
    stars = round(float(amount_usd) / settings.STAR_DISPLAY_USD)
    user.balance_usd = user.balance_usd + amount_usd
    user.balance_stars = user.balance_stars + stars
    return f"⭐{stars}", stars


async def migrate_rub_balances_to_stars_once() -> None:
    """Одноразово: усі наявні рублёві залишки → у зірки (за курсом), ₽-баланс = 0."""
    from lemur_shop.db.models import AppSetting
    key = "rub_to_stars_migrated_v1"
    async with AsyncSessionLocal() as s:
        if await s.get(AppSetting, key):
            return
    rate = await _rub_rate_or_none()
    if not rate:
        log.warning("RUB→⭐ migration skipped: rate unavailable (retry next start)")
        return
    n = 0
    async with AsyncSessionLocal() as s:
        async with s.begin():
            if await s.get(AppSetting, key, with_for_update=True):
                return
            users = (await s.execute(
                select(User).where(User.balance_rub > 0).with_for_update()
            )).scalars().all()
            for u in users:
                usd = float(u.balance_rub) / rate
                stars = int(round(usd / settings.STAR_DISPLAY_USD))
                u.balance_stars = u.balance_stars + stars
                u.balance_usd = u.balance_usd + Decimal(str(round(usd, 2)))
                log.info("RUB→⭐ migrate: user=%s %s₽ → ⭐%s", u.id, u.balance_rub, stars)
                u.balance_rub = Decimal("0")
                n += 1
            s.add(AppSetting(key=key, value=f"done users={n} rate={rate}"))
    log.info("RUB→⭐ migration done: %s users", n)

_SUBSCRIBED_STATUSES = ("creator", "administrator", "member", "restricted")


async def _is_subscribed(user_id: int) -> bool:
    """М'яка перевірка для UI-гейту (check-sub): якщо бот не може перевірити —
    пропускаємо (True), щоб не блокувати магазин через збій API."""
    if not _bot or not settings.CHANNEL_USERNAME:
        return True
    try:
        member = await _bot.get_chat_member(chat_id=settings.CHANNEL_USERNAME, user_id=user_id)
        return str(getattr(member, "status", "")).lower().split(".")[-1] in _SUBSCRIBED_STATUSES
    except Exception as e:
        log.warning("sub check (soft) error user=%s: %s — lenient True", user_id, e)
        return True


async def _sub_status(user_id: int) -> bool | None:
    """Трьохстанна перевірка підписки: True — підтверджено член, False —
    підтверджено НЕ член (left/kicked), None — не вдалося перевірити (помилка)."""
    if not _bot or not settings.CHANNEL_USERNAME:
        return None
    try:
        member = await _bot.get_chat_member(chat_id=settings.CHANNEL_USERNAME, user_id=user_id)
        st = str(getattr(member, "status", "")).lower().split(".")[-1]
        return st in _SUBSCRIBED_STATUSES
    except Exception as e:
        log.warning("sub status error user=%s: %s", user_id, e)
        return None


async def _is_subscribed_strict(user_id: int) -> bool:
    """ЖОРСТКА перевірка для зарахування реферала: True лише коли Telegram
    ПІДТВЕРДИВ членство. Помилка / left / kicked → False (захист конкурсу)."""
    return (await _sub_status(user_id)) is True


async def qualify_referral_if_eligible(user_id: int) -> bool:
    """Позначає реферала як «зарахованого» для таблиці лідерів, якщо він:
    (1) прийшов по реф-лінці, (2) підписаний на канал, (3) поповнив баланс
    хоч на 1⭐ будь-яким способом. Викликати після поповнення / перевірки
    підписки. Ідемпотентно. На виплати 25⭐ за покупку НЕ впливає."""
    try:
        async with AsyncSessionLocal() as s:
            u = await s.get(User, user_id)
            if not u or not u.referred_by_id or u.ref_qualified:
                return False
            has_topup = await s.scalar(
                select(func.count()).select_from(TopUp).where(
                    TopUp.user_id == user_id, TopUp.amount_stars >= 1,
                    TopUp.method.in_(PAID_TOPUP_METHODS),
                )
            ) or 0
        if not has_topup:
            return False
        if not await _is_subscribed_strict(user_id):
            return False
        async with AsyncSessionLocal() as s:
            async with s.begin():
                u = await s.get(User, user_id, with_for_update=True)
                if not u or not u.referred_by_id or u.ref_qualified:
                    return False
                u.ref_qualified = True
                referrer_id = u.referred_by_id
        log.info("referral QUALIFIED: user=%s referrer=%s", user_id, referrer_id)
        return True
    except Exception as e:
        log.warning("qualify_referral_if_eligible error user=%s: %s", user_id, e)
        return False


async def _backfill_referral_qualification() -> None:
    """Одноразово (у фоні на старті): зараховуємо вже наявних рефералів, які
    мають поповнення + підписку, щоб таблиця лідерів одразу була коректною."""
    await asyncio.sleep(150)
    try:
        async with AsyncSessionLocal() as s:
            rows = await s.execute(
                select(User.id).where(
                    User.referred_by_id.isnot(None),
                    User.ref_qualified == False,
                    select(TopUp.id).where(
                        TopUp.user_id == User.id, TopUp.amount_stars >= 1,
                        TopUp.method.in_(PAID_TOPUP_METHODS),
                    ).exists(),
                )
            )
            candidates = [r[0] for r in rows]
        log.info("referral qualification backfill: %d candidates", len(candidates))
        done = 0
        for uid in candidates:
            try:
                if await qualify_referral_if_eligible(uid):
                    done += 1
            except Exception as e:
                log.warning("ref qualification backfill error user=%s: %s", uid, e)
            await asyncio.sleep(0.3)
        log.info("referral qualification backfill done: %d newly qualified", done)
    except Exception as e:
        log.warning("referral qualification backfill failed: %s", e)


_ref_audit_running: bool = False


async def reaudit_referrals() -> dict:
    """Повний перерахунок ref_qualified по ВСІХ рефералах — чистить таблицю
    лідерів від накрутки. Зараховано лише: реальне платне поповнення (≥1⭐) +
    ПІДТВЕРДЖЕНА підписка на канал. Хто не відповідає — знімається з заліку.
    При помилці перевірки підписки стан не чіпаємо (щоб не зняти через збій)."""
    now = datetime.utcnow()
    async with AsyncSessionLocal() as s:
        rows = await s.execute(select(User.id, User.ref_qualified).where(User.referred_by_id.isnot(None)))
        refs = [(r[0], bool(r[1])) for r in rows]
    total = len(refs)
    added = removed = kept = skipped = 0
    for uid, was_q in refs:
        try:
            async with AsyncSessionLocal() as s:
                paid = await s.scalar(
                    select(func.count()).select_from(TopUp).where(
                        TopUp.user_id == uid, TopUp.amount_stars >= 1,
                        TopUp.method.in_(PAID_TOPUP_METHODS),
                    )
                ) or 0
            if not paid:
                target = False                      # немає платного поповнення → точно ні
            else:
                st = await _sub_status(uid)
                if st is None:
                    skipped += 1                     # не змогли перевірити підписку — не чіпаємо
                    await asyncio.sleep(0.2)
                    continue
                target = bool(st)                    # є поповнення + підтверджена підписка
            if target != was_q:
                async with AsyncSessionLocal() as s:
                    async with s.begin():
                        u = await s.get(User, uid, with_for_update=True)
                        if u:
                            u.ref_qualified = target
                if target:
                    added += 1
                else:
                    removed += 1
            else:
                kept += 1
        except Exception as e:
            skipped += 1
            log.warning("reaudit_referrals error user=%s: %s", uid, e)
        await asyncio.sleep(0.2)
    log.info("reaudit_referrals: total=%d added=%d removed=%d kept=%d skipped=%d",
             total, added, removed, kept, skipped)
    return {"total": total, "added": added, "removed": removed, "kept": kept, "skipped": skipped}


async def start_referral_reaudit(bot, chat_id: int) -> bool:
    """Запускає перерахунок рефералів у фоні, шле звіт у chat_id. False — вже йде."""
    global _ref_audit_running
    if _ref_audit_running:
        return False
    _ref_audit_running = True

    async def _worker():
        global _ref_audit_running
        try:
            r = await reaudit_referrals()
            txt = (
                f"🔎 <b>Аудит рефералов завершён</b>\n\n"
                f"👥 Проверено рефералов: <b>{r['total']}</b>\n"
                f"✅ Добавлено в зачёт: +{r['added']}\n"
                f"🗑 Снято накрутки: −{r['removed']}\n"
                f"➖ Без изменений: {r['kept']}\n"
            )
            if r.get("skipped"):
                txt += f"⚠️ Пропущено (не удалось проверить подписку): {r['skipped']}\n"
            txt += "\nТеперь в таблице лидеров только: подписка на канал + реальное пополнение ≥1⭐."
            try:
                await bot.send_message(chat_id, txt, parse_mode="HTML")
            except Exception:
                pass
        except Exception as e:
            log.warning("start_referral_reaudit worker error: %s", e)
            try:
                await bot.send_message(chat_id, f"❌ Ошибка аудита: <code>{str(e)[:300]}</code>", parse_mode="HTML")
            except Exception:
                pass
        finally:
            _ref_audit_running = False

    asyncio.create_task(_worker())
    return True


@app.get("/api/check-sub")
async def api_check_sub(user: User = Depends(get_current_user)):
    subscribed = await _is_subscribed(user.id)
    log.info("check-sub user=%s → %s", user.id, subscribed)
    # Якщо підписався — спробувати зарахувати як реферала (міг уже поповнити)
    if subscribed:
        try:
            await qualify_referral_if_eligible(user.id)
        except Exception:
            pass
    return {"subscribed": subscribed}


@app.get("/api/orders")
async def api_orders(user: User = Depends(get_current_user)):
    async with AsyncSessionLocal() as s:
        result = await s.execute(
            select(Order).where(Order.user_id == user.id)
            .order_by(Order.created_at.desc()).limit(20)
        )
        orders = result.scalars().all()
    return [
        {"id": o.id, "price_usd": float(o.price_usd), "status": o.status,
         "category": o.category, "smm_quantity": o.smm_quantity,
         "created_at": o.created_at.isoformat(), "delivered_data": o.delivered_data}
        for o in orders
    ]


def _mask_phone(raw: str | None) -> str:
    """Залишає видимими перші 3 цифри номера, решту ховає під зірочками.
    '+959123456789' → '+959*********'. Плюс/код країни зберігаємо."""
    if not raw:
        return "***"
    plus = raw.strip().startswith("+")
    digits = "".join(ch for ch in raw if ch.isdigit())
    if not digits:
        return "***"
    head = digits[:3]
    stars = "*" * max(3, len(digits) - 3)
    return ("+" if plus else "") + head + stars


@app.get("/api/leaderboard")
async def api_leaderboard(user: User = Depends(get_current_user), period: str = "all"):
    async with AsyncSessionLocal() as s:
        q = (
            select(
                User.id,
                User.full_name,
                User.username,
                func.count(Order.id).label("orders_count"),
                func.sum(Order.price_usd).label("total_usd"),
            )
            .join(Order, Order.user_id == User.id)
            .where(Order.status == "delivered")
        )
        if period == "today":
            q = q.where(Order.created_at >= today_start_utc())
        rows = await s.execute(
            q.group_by(User.id, User.full_name, User.username)
            .order_by(func.sum(Order.price_usd).desc())
            .limit(20)
        )
        leaders = rows.all()
    result = []
    for i, row in enumerate(leaders):
        name = row.full_name or row.username or f"User {row.id}"
        result.append({
            "rank": i + 1,
            "name": name,
            "username": row.username,
            "orders_count": row.orders_count,
            "total_stars": round(float(row.total_usd or 0) / 0.013),
            "is_me": row.id == user.id,
        })
    return result


@app.get("/api/leaderboard/referrals")
async def api_leaderboard_referrals(user: User = Depends(get_current_user), period: str = "all"):
    async with AsyncSessionLocal() as s:
        # кількість запрошених по referrer_id
        # Рахуємо лише ЗАРАХОВАНИХ рефералів (перейшов+підписався+поповнив)
        invited_q = select(User.referred_by_id, func.count(User.id).label("invited_count")).where(
            User.referred_by_id.isnot(None), User.ref_qualified == True
        )
        earned_q = select(ReferralPayout.referrer_id, func.sum(ReferralPayout.amount_stars).label("earned_stars"))
        if period == "today":
            today_start = today_start_utc()
            invited_q = invited_q.where(User.created_at >= today_start)
            earned_q = earned_q.where(ReferralPayout.created_at >= today_start)
        invited_sub = invited_q.group_by(User.referred_by_id).subquery()
        earned_sub = earned_q.group_by(ReferralPayout.referrer_id).subquery()
        rows = await s.execute(
            select(
                User.id, User.full_name, User.username,
                func.coalesce(invited_sub.c.invited_count, 0).label("invited_count"),
                func.coalesce(earned_sub.c.earned_stars, 0).label("earned_stars"),
            )
            .join(invited_sub, invited_sub.c.referred_by_id == User.id)
            .outerjoin(earned_sub, earned_sub.c.referrer_id == User.id)
            .order_by(func.coalesce(invited_sub.c.invited_count, 0).desc())
            .limit(20)
        )
        leaders = rows.all()
    result = []
    for i, row in enumerate(leaders):
        result.append({
            "rank": i + 1,
            "name": row.full_name or row.username or f"User {row.id}",
            "username": row.username,
            "invited_count": int(row.invited_count or 0),
            "earned_stars": int(row.earned_stars or 0),
            "is_me": row.id == user.id,
        })
    return result


class PromoRedeemRequest(BaseModel):
    code: str

@app.post("/api/promo/redeem")
async def api_promo_redeem(body: PromoRedeemRequest, user: User = Depends(get_current_user)):
    code_str = body.code.strip()
    async with AsyncSessionLocal() as s:
        async with s.begin():
            promo = await s.scalar(
                select(PromoCode).where(func.lower(PromoCode.code) == func.lower(code_str)).with_for_update()
            )
            if not promo or not promo.is_active:
                raise HTTPException(404, "promo_not_found")
            if promo.activations >= promo.max_activations:
                raise HTTPException(409, "promo_limit_reached")
            exists = await s.scalar(
                select(PromoActivation.id).where(
                    PromoActivation.code_id == promo.id,
                    PromoActivation.user_id == user.id,
                )
            )
            if exists:
                raise HTTPException(409, "promo_already_used")
            promo.activations += 1
            u = await s.get(User, user.id, with_for_update=True)
            u.balance_stars += promo.reward_stars
            s.add(PromoActivation(code_id=promo.id, user_id=user.id))
    return {"ok": True, "stars": promo.reward_stars}


class PromoCreateRequest(BaseModel):
    code: str
    reward_stars: int
    max_activations: int = 1

@app.post("/api/admin/promo/create")
async def api_admin_promo_create(body: PromoCreateRequest, admin: User = Depends(require_admin)):
    code_str = body.code.strip()
    async with AsyncSessionLocal() as s:
        async with s.begin():
            existing = await s.scalar(
                select(PromoCode).where(func.lower(PromoCode.code) == func.lower(code_str))
            )
            if existing:
                raise HTTPException(409, "code_exists")
            promo = PromoCode(
                code=code_str,
                reward_stars=body.reward_stars,
                max_activations=body.max_activations,
                created_by=admin.id,
            )
            s.add(promo)
    return {"ok": True}

@app.get("/api/admin/promo/list")
async def api_admin_promo_list(admin: User = Depends(require_admin)):
    async with AsyncSessionLocal() as s:
        rows = await s.execute(select(PromoCode).order_by(PromoCode.created_at.desc()).limit(50))
        promos = rows.scalars().all()
    return [
        {
            "id": p.id, "code": p.code, "reward_stars": p.reward_stars,
            "max_activations": p.max_activations, "activations": p.activations,
            "is_active": p.is_active, "created_at": p.created_at.isoformat(),
        }
        for p in promos
    ]

@app.get("/api/admin/promo/{promo_id}/activations")
async def api_admin_promo_activations(promo_id: int, admin: User = Depends(require_admin)):
    async with AsyncSessionLocal() as s:
        rows = (await s.execute(
            select(PromoActivation, User.full_name, User.username)
            .join(User, User.id == PromoActivation.user_id)
            .where(PromoActivation.code_id == promo_id)
            .order_by(PromoActivation.activated_at.desc())
        )).all()
    return [
        {
            "user_id":      act.user_id,
            "name":         full_name or str(act.user_id),
            "username":     username,
            "activated_at": act.activated_at.isoformat(),
        }
        for act, full_name, username in rows
    ]


@app.post("/api/admin/promo/{promo_id}/toggle")
async def api_admin_promo_toggle(promo_id: int, admin: User = Depends(require_admin)):
    async with AsyncSessionLocal() as s:
        async with s.begin():
            promo = await s.get(PromoCode, promo_id)
            if not promo:
                raise HTTPException(404, "not_found")
            promo.is_active = not promo.is_active
    return {"ok": True, "is_active": promo.is_active}


REFERRAL_BONUS_STARS = 25  # зірок за кожну покупку рефералу

# Партнёрська програма: таймер на реферала + % з ЧИСТОГО прибутку (ціна − собівартість)
# усіх його покупок TG-акаунтів у межах вікна.
PARTNER_WINDOW_DAYS = 30   # скільки днів після приєднання реферал «годує» партнёра
PARTNER_PCT = 0.40         # 40% чистого прибутку з кожної покупки TG-акка у вікні


def _partner_days_left(referred_created_at) -> int:
    """Скільки днів таймера лишилось у реферала (0 = вікно закрите)."""
    if not referred_created_at:
        return 0
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    elapsed = (now - referred_created_at).days
    return max(0, PARTNER_WINDOW_DAYS - elapsed)


async def credit_partner_or_referral(
    user: User, order_id: int, price_usd, cost_usd, category_label: str
) -> tuple[Decimal, int]:
    """Повертає (партнёрська_комісія_usd, реф_бонус_зірок).

    Якщо реферер — партнёр і таймер реферала ще активний: нараховуємо
    PARTNER_PCT (40%) чистого прибутку з кожної покупки TG-акка → (commission, 0).
    Партнёр з простроченим таймером → (0, 0). Звичайний реферер → (0, 25).
    Викликається лише з покупки TG-акаунтів (накрутка партнёрку не годує)."""
    if not user.referred_by_id:
        return Decimal("0"), 0
    async with AsyncSessionLocal() as s:
        referrer = await s.get(User, user.referred_by_id)
    is_partner = bool(referrer and referrer.is_partner and not referrer.is_banned)
    if not is_partner:
        ref_stars = await credit_referral_bonus(user, order_id, category_label)
        return Decimal("0"), ref_stars

    # Таймер реферала (від дати приєднання). Прострочено — партнёру нічого.
    if _partner_days_left(user.created_at) <= 0:
        return Decimal("0"), 0

    net = Decimal(str(price_usd)) - Decimal(str(cost_usd))
    if net < 0:
        net = Decimal("0")
    commission = Decimal("0")
    try:
        async with AsyncSessionLocal() as s:
            async with s.begin():
                if await s.scalar(select(func.count()).where(PartnerEarning.order_id == order_id)):
                    return Decimal("0"), 0
                commission = (net * Decimal(str(PARTNER_PCT))).quantize(Decimal("0.0001"))
                partner = await s.get(User, user.referred_by_id, with_for_update=True)
                partner.partner_balance_usd = (partner.partner_balance_usd or Decimal("0")) + commission
                s.add(PartnerEarning(
                    partner_id=partner.id, link_id=user.partner_link_id,
                    referred_id=user.id, order_id=order_id,
                    amount_usd=commission, net_usd=net, is_first=False,
                ))
                log.info("PARTNER EARN: partner=%s referred=%s order=%s +$%s",
                         partner.id, user.id, order_id, commission)
    except IntegrityError:
        return Decimal("0"), 0

    if _bot and commission > 0:
        try:
            days = _partner_days_left(user.created_at)
            await _bot.send_message(
                user.referred_by_id,
                f"🤝 <b>Партнёрская комиссия!</b>\n\n"
                f"💰 +${float(commission):.2f} на партнёрский баланс\n"
                f"🛍 Покупка вашего реферала\n"
                f"⏳ Таймер реферала: осталось {days} дн.",
                parse_mode="HTML",
            )
        except Exception:
            pass
    return commission, 0


async def credit_referral_bonus(user: User, order_id: int, category_label: str) -> int:
    """Реферальна виплата — 25⭐ рефереру за ПЕРШУ покупку рефералу (одноразово).
    Повертає кількість нарахованих зірок (0, якщо не платили). Сповіщення адміну
    НЕ надсилає — його формує викликач (об'єднане повідомлення з покупкою)."""
    if not user.referred_by_id:
        return 0
    paid_stars = 0
    try:
        async with AsyncSessionLocal() as s:
            async with s.begin():
                # Вже платили за цього реферала? (будь-який попередній ордер)
                already_paid = await s.scalar(
                    select(func.count()).where(ReferralPayout.referred_id == user.id)
                )
                if already_paid:
                    return 0
                referrer = await s.get(User, user.referred_by_id, with_for_update=True)
                # Партнёр ніколи не отримує реферальний бонус 25⭐ — його покупці
                # годують партнёрську комісію (PartnerEarning), а не referral_payouts.
                # Без цієї перевірки стартовий backfill дораховував партнёрам бонуси
                # за кожного їхнього покупця при кожному рестарті сервера.
                if not referrer or referrer.is_banned or referrer.is_partner:
                    return 0
                bonus_stars = REFERRAL_BONUS_STARS
                bonus_usd   = Decimal(str(round(bonus_stars * settings.STAR_DISPLAY_USD, 4)))
                referrer.balance_stars += bonus_stars
                referrer.balance_usd   += bonus_usd
                s.add(ReferralPayout(
                    referrer_id=referrer.id,
                    referred_id=user.id,
                    order_id=order_id,
                    bonus_usd=bonus_usd,
                    amount_stars=bonus_stars,
                ))
                log.info("REF PAYOUT: referrer=%s referred=%s order=%s +⭐%s",
                         referrer.id, user.id, order_id, bonus_stars)
                paid_stars = bonus_stars
                if _bot:
                    try:
                        ref_lang = referrer.lang or "ru"
                        ref_msgs = {
                            "ru": f"🛍 <b>Ваш реферал сделал покупку!</b>\n\n⭐ <b>+{bonus_stars} звёзд</b> зачислено на ваш баланс.",
                            "ua": f"🛍 <b>Ваш реферал зробив покупку!</b>\n\n⭐ <b>+{bonus_stars} зірок</b> зараховано на ваш баланс.",
                            "en": f"🛍 <b>Your referral made a purchase!</b>\n\n⭐ <b>+{bonus_stars} stars</b> added to your balance.",
                        }
                        await _bot.send_message(
                            referrer.id,
                            ref_msgs.get(ref_lang, ref_msgs["ru"]),
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass
    except IntegrityError:
        pass  # race: два ордери одночасно — другий програє
    except Exception as e:
        log.warning("REF PAYOUT error order=%s: %s", order_id, e)
        if _bot and settings.ADMIN_IDS:
            for admin_id in settings.ADMIN_IDS:
                try:
                    await _bot.send_message(
                        admin_id,
                        f"⚠️ <b>Реферальна виплата НЕ пройшла!</b>\n\n"
                        f"👤 Реферал: <code>{user.id}</code>\n"
                        f"📦 Замовлення: <code>{order_id}</code>\n"
                        f"❌ Помилка: <code>{str(e)[:600]}</code>",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
    return paid_stars


async def _revert_partner_referral_payouts() -> None:
    """Одноразовий відкат: до фікса стартовий backfill помилково нараховував
    партнёрам реферальні бонуси 25⭐ за кожного їхнього покупця. Тут знаходимо
    всі referral_payouts, де реферер — партнёр, знімаємо ці зірки з балансу і
    видаляємо записи. Ідемпотентно: після першого запуску рядків не лишається,
    нові не з'являються (credit_referral_bonus виключає партнёрів)."""
    reverted: list[tuple[int, int]] = []
    async with AsyncSessionLocal() as s:
        async with s.begin():
            rows = (await s.execute(
                select(ReferralPayout)
                .join(User, User.id == ReferralPayout.referrer_id)
                .where(User.is_partner.is_(True))
            )).scalars().all()
            if not rows:
                return
            by_referrer: dict[int, list[ReferralPayout]] = {}
            for rp in rows:
                by_referrer.setdefault(rp.referrer_id, []).append(rp)
            for referrer_id, payouts in by_referrer.items():
                partner = await s.get(User, referrer_id, with_for_update=True)
                if not partner:
                    continue
                stars = sum(p.amount_stars or 0 for p in payouts)
                usd = sum((p.bonus_usd for p in payouts), Decimal("0"))
                partner.balance_stars = max(0, (partner.balance_stars or 0) - stars)
                partner.balance_usd = max(Decimal("0"), (partner.balance_usd or Decimal("0")) - usd)
                for p in payouts:
                    await s.delete(p)
                reverted.append((referrer_id, stars))
                log.info("PARTNER REF-PAYOUT REVERT: partner=%s -⭐%s (%s payouts)",
                         referrer_id, stars, len(payouts))
    if _bot and settings.ADMIN_IDS and reverted:
        text = "🧹 <b>Откат ошибочных реф-бонусов партнёрам</b>\n\n" + "\n".join(
            f"👤 Партнёр <code>{pid}</code>: <b>-⭐{stars}</b>" for pid, stars in reverted
        ) + "\n\nЭти бонусы были начислены по ошибке при рестартах сервера. Больше не повторится."
        for admin_id in settings.ADMIN_IDS:
            try:
                await _bot.send_message(admin_id, text, parse_mode="HTML")
            except Exception:
                pass


async def _backfill_referral_payouts() -> None:
    """Ідемпотентний добір: рахує бонус рефереру за вже доставлені покупки
    TG-акаунтів, якщо з якоїсь причини (збій під час самої покупки) виплата
    тоді не пройшла. Запускається при кожному старті сервера, нічого не
    зробить для тих, хто вже отримав бонус (перевірка всередині credit_referral_bonus)."""
    async with AsyncSessionLocal() as s:
        rows = (await s.execute(
            select(Order.id, Order.category, Order.created_at, User)
            .join(User, User.id == Order.user_id)
            .where(
                Order.status == "delivered",
                Order.category.in_(list(CATEGORIES.keys())),
                User.referred_by_id.isnot(None),
            )
            .order_by(Order.created_at.asc())
        )).all()
        s.expunge_all()

    first_order: dict[int, tuple[int, str]] = {}
    buyer_objs: dict[int, User] = {}
    for order_id, category, _created_at, buyer in rows:
        if buyer.id not in first_order:
            first_order[buyer.id] = (order_id, category)
            buyer_objs[buyer.id] = buyer

    for buyer_id, (order_id, category) in first_order.items():
        await credit_referral_bonus(buyer_objs[buyer_id], order_id, category)


@app.get("/api/referral")
async def api_referral(user: User = Depends(get_current_user)):
    async with AsyncSessionLocal() as s:
        # загальна статистика
        ref_count = await s.scalar(
            select(func.count()).where(User.referred_by_id == user.id)
        ) or 0
        # Скільки з них ЗАРАХОВАНО (підписка + поповнення) — рахуються в таблиці лідерів
        qualified_count = await s.scalar(
            select(func.count()).where(User.referred_by_id == user.id, User.ref_qualified == True)
        ) or 0
        # «Покупець» = купив TG-АКАУНТ (за накрутку реф-бонусу немає, тож і не рахуємо)
        _acc_cats = list(CATEGORIES.keys())
        buyers_count = await s.scalar(
            select(func.count(func.distinct(Order.user_id)))
            .join(User, User.id == Order.user_id)
            .where(User.referred_by_id == user.id, Order.status == "delivered",
                   Order.category.in_(_acc_cats))
        ) or 0
        earned_stars = await s.scalar(
            select(func.coalesce(func.sum(ReferralPayout.amount_stars), 0))
            .where(ReferralPayout.referrer_id == user.id)
        ) or 0

        # список рефералів з позначкою is_buyer
        refs_result = await s.execute(
            select(User).where(User.referred_by_id == user.id)
            .order_by(User.created_at.desc()).limit(100)
        )
        refs = refs_result.scalars().all()

        # id тих, хто купив хоч раз
        buyer_ids: set[int] = set()
        if refs:
            rows = await s.execute(
                select(func.distinct(Order.user_id))
                .where(Order.user_id.in_([r.id for r in refs]), Order.status == "delivered",
                       Order.category.in_(_acc_cats))
            )
            buyer_ids = {row[0] for row in rows}

        referrals_list = [
            {
                "name":      r.full_name or r.username or str(r.id),
                "username":  r.username,
                "is_buyer":  r.id in buyer_ids,
                "qualified": bool(r.ref_qualified),
            }
            for r in refs
        ]

    return {
        "referral_code":   user.referral_code,
        "ref_count":       ref_count,
        "qualified_count": int(qualified_count),
        "buyers_count":    buyers_count,
        "earned_stars":    int(earned_stars),
        "referrals":       referrals_list,
    }


# ─── Партнёрська програма ───────────────────────────────────────────────────────

PARTNER_MIN_WITHDRAW_USD = 1.0


async def _make_partner_code(s) -> str:
    for _ in range(15):
        code = _uuid.uuid4().hex[:8].upper()
        u = await s.scalar(select(func.count()).where(User.referral_code == code))
        l = await s.scalar(select(func.count()).where(PartnerLink.code == code))
        if not u and not l:
            return code
    raise HTTPException(500, "code gen failed")


@app.get("/api/partner")
async def api_partner(user: User = Depends(get_current_user)):
    if not user.is_partner:
        raise HTTPException(403, "not_partner")
    bot_un = _BOT_USERNAME or "bot"
    async with AsyncSessionLocal() as s:
        links = (await s.execute(
            select(PartnerLink).where(PartnerLink.partner_id == user.id).order_by(PartnerLink.created_at.asc())
        )).scalars().all()

        # статистика по кожній лінці
        link_rows = []
        for lk in links:
            invited = await s.scalar(select(func.count()).where(User.partner_link_id == lk.id)) or 0
            earned = await s.scalar(
                select(func.coalesce(func.sum(PartnerEarning.amount_usd), 0)).where(PartnerEarning.link_id == lk.id)
            ) or 0
            link_rows.append({
                "id": lk.id, "title": lk.title, "code": lk.code,
                "url": f"https://t.me/{bot_un}?start={lk.code}",
                "invited": int(invited), "earned_usd": round(float(earned), 2),
            })

        total_invited = await s.scalar(select(func.count()).where(User.referred_by_id == user.id)) or 0
        total_earned = await s.scalar(
            select(func.coalesce(func.sum(PartnerEarning.amount_usd), 0)).where(PartnerEarning.partner_id == user.id)
        ) or 0
        pending = (await s.execute(
            select(PartnerPayout).where(PartnerPayout.partner_id == user.id, PartnerPayout.status == "requested")
        )).scalars().first()

        recent = (await s.execute(
            select(PartnerEarning.amount_usd, PartnerEarning.created_at)
            .where(PartnerEarning.partner_id == user.id)
            .order_by(PartnerEarning.created_at.desc()).limit(20)
        )).all()

        # Список рефералів з заробітком і залишком таймера
        ref_users = (await s.execute(
            select(User.id, User.username, User.full_name, User.created_at)
            .where(User.referred_by_id == user.id)
        )).all()
        earned_by_ref: dict[int, float] = {}
        if ref_users:
            for rid, amt in (await s.execute(
                select(PartnerEarning.referred_id, func.sum(PartnerEarning.amount_usd))
                .where(PartnerEarning.partner_id == user.id)
                .group_by(PartnerEarning.referred_id)
            )).all():
                earned_by_ref[rid] = float(amt or 0)
        referrals = []
        for rid, uname, fname, created in ref_users:
            days_left = _partner_days_left(created)
            referrals.append({
                "name": (f"@{uname}" if uname else (fname or str(rid))),
                "earned_usd": round(earned_by_ref.get(rid, 0.0), 2),
                "days_left": days_left,
                "active": days_left > 0,
            })

    return {
        "is_partner": True,
        "balance_usd": round(float(user.partner_balance_usd or 0), 2),
        "paid_usd": round(float(user.partner_paid_usd or 0), 2),
        "total_earned_usd": round(float(total_earned), 2),
        "total_invited": int(total_invited),
        "min_withdraw_usd": PARTNER_MIN_WITHDRAW_USD,
        "pct": int(PARTNER_PCT * 100),
        "window_days": PARTNER_WINDOW_DAYS,
        "has_pending_payout": pending is not None,
        "links": link_rows,
        "referrals": referrals,
        "recent": [
            {"amount_usd": round(float(a), 2), "created_at": c.isoformat() if c else None}
            for a, c in recent
        ],
    }


class PartnerLinkCreate(BaseModel):
    title: str = ""


@app.post("/api/partner/link/create")
async def api_partner_link_create(body: PartnerLinkCreate, user: User = Depends(get_current_user)):
    if not user.is_partner:
        raise HTTPException(403, "not_partner")
    title = (body.title or "").strip()[:64]
    async with AsyncSessionLocal() as s:
        async with s.begin():
            cnt = await s.scalar(select(func.count()).where(PartnerLink.partner_id == user.id)) or 0
            if cnt >= 20:
                raise HTTPException(400, "too_many_links")
            code = await _make_partner_code(s)
            link = PartnerLink(partner_id=user.id, code=code, title=title or f"Ссылка {cnt + 1}")
            s.add(link)
            await s.flush()
            lid = link.id
    bot_un = _BOT_USERNAME or "bot"
    return {"ok": True, "id": lid, "code": code, "url": f"https://t.me/{bot_un}?start={code}"}


@app.post("/api/partner/withdraw")
async def api_partner_withdraw(user: User = Depends(get_current_user)):
    if not user.is_partner:
        raise HTTPException(403, "not_partner")
    async with AsyncSessionLocal() as s:
        async with s.begin():
            u = await s.get(User, user.id, with_for_update=True)
            bal = u.partner_balance_usd or Decimal("0")
            if float(bal) < PARTNER_MIN_WITHDRAW_USD:
                raise HTTPException(400, "below_min")
            pending = await s.scalar(select(func.count()).where(
                PartnerPayout.partner_id == user.id, PartnerPayout.status == "requested"))
            if pending:
                raise HTTPException(409, "already_requested")
            s.add(PartnerPayout(partner_id=user.id, amount_usd=bal, status="requested"))
            u.partner_balance_usd = Decimal("0")
    if _bot and settings.ADMIN_IDS:
        uname = f"@{user.username}" if user.username else f"ID:{user.id}"
        for aid in settings.ADMIN_IDS:
            try:
                await _bot.send_message(
                    aid,
                    f"💸 <b>Заявка на вывод (партнёрка)</b>\n\n"
                    f"👤 {uname} (<code>{user.id}</code>)\n"
                    f"💰 Сумма: <b>${float(bal):.2f}</b>\n\n"
                    f"Отметь выплату в админ-панели (вкладка «Партнёры»).",
                    parse_mode="HTML",
                )
            except Exception:
                pass
    return {"ok": True, "amount_usd": round(float(bal), 2)}


@app.get("/api/admin/partners")
async def api_admin_partners(admin: User = Depends(require_admin)):
    async with AsyncSessionLocal() as s:
        partners = (await s.execute(
            select(User).where(User.is_partner == True).order_by(User.partner_balance_usd.desc())
        )).scalars().all()
        rows = []
        for p in partners:
            invited = await s.scalar(select(func.count()).where(User.referred_by_id == p.id)) or 0
            earned = await s.scalar(
                select(func.coalesce(func.sum(PartnerEarning.amount_usd), 0)).where(PartnerEarning.partner_id == p.id)
            ) or 0
            pending = await s.scalar(select(func.count()).where(
                PartnerPayout.partner_id == p.id, PartnerPayout.status == "requested")) or 0
            rows.append({
                "id": p.id, "name": p.full_name or p.username or str(p.id), "username": p.username,
                "balance_usd": round(float(p.partner_balance_usd or 0), 2),
                "paid_usd": round(float(p.partner_paid_usd or 0), 2),
                "earned_usd": round(float(earned), 2),
                "invited": int(invited), "has_pending": bool(pending),
            })
        payouts = (await s.execute(
            select(PartnerPayout, User)
            .join(User, User.id == PartnerPayout.partner_id)
            .where(PartnerPayout.status == "requested")
            .order_by(PartnerPayout.created_at.asc())
        )).all()
        payout_rows = [{
            "id": po.id, "partner_id": po.partner_id,
            "name": u.full_name or u.username or str(u.id), "username": u.username,
            "amount_usd": round(float(po.amount_usd), 2),
            "created_at": po.created_at.isoformat() if po.created_at else None,
        } for po, u in payouts]
    # Лідерборд: сортуємо партнёрів за загальним заробітком
    rows.sort(key=lambda r: r["earned_usd"], reverse=True)
    return {"partners": rows, "payouts": payout_rows}


class AdminPartnerStatus(BaseModel):
    user_id: int
    is_partner: bool


@app.post("/api/admin/partner/status")
async def api_admin_partner_status(body: AdminPartnerStatus, admin: User = Depends(require_admin)):
    async with AsyncSessionLocal() as s:
        async with s.begin():
            u = await s.get(User, body.user_id, with_for_update=True)
            if not u:
                raise HTTPException(404, "user_not_found")
            u.is_partner = bool(body.is_partner)
    return {"ok": True, "user_id": body.user_id, "is_partner": bool(body.is_partner)}


class AdminPartnerAdjust(BaseModel):
    user_id: int
    amount_usd: float  # може бути від'ємним


@app.post("/api/admin/partner/adjust")
async def api_admin_partner_adjust(body: AdminPartnerAdjust, admin: User = Depends(require_admin)):
    async with AsyncSessionLocal() as s:
        async with s.begin():
            u = await s.get(User, body.user_id, with_for_update=True)
            if not u:
                raise HTTPException(404, "user_not_found")
            new_bal = (u.partner_balance_usd or Decimal("0")) + Decimal(str(round(body.amount_usd, 4)))
            if new_bal < 0:
                new_bal = Decimal("0")
            u.partner_balance_usd = new_bal
    return {"ok": True, "balance_usd": round(float(new_bal), 2)}


@app.post("/api/admin/partner/payout/{payout_id}/paid")
async def api_admin_partner_payout_paid(payout_id: int, admin: User = Depends(require_admin)):
    async with AsyncSessionLocal() as s:
        async with s.begin():
            po = await s.get(PartnerPayout, payout_id, with_for_update=True)
            if not po or po.status != "requested":
                raise HTTPException(404, "payout_not_found")
            po.status = "paid"
            po.processed_at = datetime.now(timezone.utc).replace(tzinfo=None)
            u = await s.get(User, po.partner_id, with_for_update=True)
            if u:
                u.partner_paid_usd = (u.partner_paid_usd or Decimal("0")) + po.amount_usd
            partner_id, amount = po.partner_id, po.amount_usd
    if _bot:
        try:
            await _bot.send_message(
                partner_id,
                f"✅ <b>Вывод выполнен!</b>\n\n💰 ${float(amount):.2f} отправлено.",
                parse_mode="HTML",
            )
        except Exception:
            pass
    return {"ok": True}


@app.post("/api/admin/partner/payout/{payout_id}/reject")
async def api_admin_partner_payout_reject(payout_id: int, admin: User = Depends(require_admin)):
    async with AsyncSessionLocal() as s:
        async with s.begin():
            po = await s.get(PartnerPayout, payout_id, with_for_update=True)
            if not po or po.status != "requested":
                raise HTTPException(404, "payout_not_found")
            po.status = "rejected"
            po.processed_at = datetime.now(timezone.utc).replace(tzinfo=None)
            u = await s.get(User, po.partner_id, with_for_update=True)
            if u:  # повертаємо суму на баланс
                u.partner_balance_usd = (u.partner_balance_usd or Decimal("0")) + po.amount_usd
    return {"ok": True}


# ─── CryptoBot ────────────────────────────────────────────────────────────────

CRYPTOBOT_API = "https://pay.crypt.bot/api"


async def _cryptobot(method: str, **params) -> dict:
    headers = {"Crypto-Pay-API-Token": settings.CRYPTOBOT_TOKEN}
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(f"{CRYPTOBOT_API}/{method}", json=params, headers=headers)
    data = r.json()
    if not data.get("ok"):
        raise HTTPException(status_code=502, detail=data.get("error", {}).get("name", "CryptoBot error"))
    return data["result"]


class CryptoCreateRequest(BaseModel):
    amount_usd: float


@app.post("/api/crypto/create")
async def api_crypto_create(body: CryptoCreateRequest, user: User = Depends(get_current_user)):
    if not settings.CRYPTOBOT_TOKEN:
        raise HTTPException(status_code=503, detail="CryptoBot not configured")
    amount = round(body.amount_usd, 2)
    if amount < 0.1 or amount > 1000:
        raise HTTPException(status_code=400, detail="Invalid amount")

    result = await _cryptobot(
        "createInvoice",
        asset="USDT",
        amount=str(amount),
        payload=f"cryptotopup:{user.id}:{amount}",
        description=f"Поповнення балансу Lemur Shop ${amount:.2f}",
        allow_comments=False,
        allow_anonymous=True,
        expires_in=3600,
    )
    return {"url": result["bot_invoice_url"], "invoice_id": result["invoice_id"]}


@app.post("/api/crypto/notify")
async def crypto_notify(request: Request):
    body = await request.body()
    signature = request.headers.get("crypto-pay-api-signature", "")
    secret = hashlib.sha256(settings.CRYPTOBOT_TOKEN.encode()).digest()
    expected = hmac.new(secret, body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        log.warning("CryptoBot bad signature")
        return Response(status_code=400)

    data = await request.json()
    if data.get("update_type") != "invoice_paid":
        return Response(content="ok")

    invoice = data.get("payload", {})
    raw_payload = invoice.get("payload", "")
    status = invoice.get("status", "")
    crypto_invoice_id = str(invoice.get("invoice_id", ""))

    if status != "paid" or not raw_payload.startswith("cryptotopup:"):
        return Response(content="ok")

    try:
        _, user_id_str, amount_str = raw_payload.split(":")
        user_id = int(user_id_str)
        amount_usd = Decimal(amount_str)
    except Exception as e:
        log.error("CryptoBot bad payload %r: %s", raw_payload, e)
        return Response(content="ok")

    # Idempotency: перевірка + запис в ОДНІЙ транзакції.
    # UNIQUE constraint на charge_id гарантує exactly-once через IntegrityError.
    stars_credited = 0
    rub_rate = await _rub_rate_or_none()
    bal_before = 0
    try:
        async with AsyncSessionLocal() as s:
            async with s.begin():
                user = await s.get(User, user_id, with_for_update=True)
                if not user:
                    log.error("CryptoBot payment for unknown user=%s", user_id)
                    return Response(content="ok")
                bal_before = _bal_str(user)
                added_s, stars_credited = _credit_topup(user, amount_usd, rub_rate)
                s.add(TopUp(
                    user_id=user_id, amount_usd=amount_usd,
                    amount_stars=stars_credited, admin_id=-1,
                    method="cryptobot",
                    charge_id=f"crypto:{crypto_invoice_id}",
                ))
                log.info("CryptoBot paid: invoice=%s user=%s amount=%s stars=%s balance %s→%s",
                         crypto_invoice_id, user_id, amount_usd, stars_credited, bal_before, _bal_str(user))
    except IntegrityError:
        log.warning("CryptoBot DUPLICATE invoice_id=%s user=%s — skip", crypto_invoice_id, user_id)
        return Response(content="ok")

    if _bot:
        if settings.ADMIN_IDS:
            uname = f"@{user.username}" if user.username else f"ID:{user_id}"
            txt = (
                f"💎 <b>Поповнення через CryptoBot!</b>\n\n"
                f"👤 {uname} (<code>{user_id}</code>)\n"
                f"💰 Зараховано: <b>${float(amount_usd):.2f} USDT → {added_s}</b>\n"
                f"💫 Баланс: <b>{_bal_str(user)}</b>"
            )
            for admin_id in settings.ADMIN_IDS:
                try:
                    await _bot.send_message(admin_id, txt, parse_mode="HTML")
                except Exception:
                    pass
        try:
            await _bot.send_message(
                user_id,
                f"✅ Баланс поповнено!\n\n"
                f"💰 +${float(amount_usd):.2f} USDT → +{added_s}\n"
                f"💫 Новий баланс: <b>{_bal_str(user)}</b>",
                parse_mode="HTML"
            )
        except Exception:
            pass

    await qualify_referral_if_eligible(user_id)
    return Response(content="ok")


# ─── Heleket (crypto, ex-Cryptomus) ─────────────────────────────────────────────

HELEKET_API = "https://api.heleket.com/v1"


def _heleket_sign(body_str: str) -> str:
    """md5( base64(json_body) + API_KEY ) — підпис як у Cryptomus/Heleket."""
    raw = base64.b64encode(body_str.encode()).decode() + settings.HELEKET_API_KEY
    return hashlib.md5(raw.encode()).hexdigest()


async def _heleket(method: str, payload: dict) -> dict:
    body_str = json.dumps(payload, separators=(",", ":"))
    headers = {
        "merchant": settings.HELEKET_MERCHANT_ID,
        "sign": _heleket_sign(body_str),
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=20) as c:
        r = await c.post(f"{HELEKET_API}/{method}", content=body_str, headers=headers)
    data = r.json()
    if data.get("state") != 0:
        log.warning("Heleket API error: %s", data)
        raise HTTPException(status_code=502, detail="Heleket error")
    return data["result"]


class HeleketCreateRequest(BaseModel):
    amount_usd: float


@app.post("/api/heleket/create")
async def api_heleket_create(body: HeleketCreateRequest, user: User = Depends(get_current_user)):
    if not settings.HELEKET_MERCHANT_ID or not settings.HELEKET_API_KEY:
        raise HTTPException(status_code=503, detail="Heleket not configured")
    amount = round(body.amount_usd, 2)
    if amount < 0.1 or amount > 1000:
        raise HTTPException(status_code=400, detail="Invalid amount")

    # order_id несе user_id + суму (в центах) + нонс; парситься у вебхуку
    order_id = f"topup_{user.id}_{int(round(amount * 100))}_{_uuid.uuid4().hex[:10]}"
    callback = f"{settings.WEBAPP_URL.rstrip('/')}/api/heleket/notify"
    result = await _heleket("payment", {
        "amount": f"{amount:.2f}",
        "currency": "USD",
        "order_id": order_id,
        "url_callback": callback,
        "lifetime": 3600,
    })
    return {"url": result["url"], "uuid": result.get("uuid", "")}


@app.post("/api/heleket/notify")
async def heleket_notify(request: Request):
    raw = await request.body()
    try:
        data = json.loads(raw)
    except Exception:
        return Response(status_code=400)

    recv_sign = data.get("sign", "")
    check = {k: v for k, v in data.items() if k != "sign"}
    body_str = json.dumps(check, separators=(",", ":")).replace("/", "\\/")
    expected = _heleket_sign(body_str)
    if not hmac.compare_digest(expected, recv_sign):
        log.warning("Heleket bad signature")
        return Response(status_code=400)

    status = data.get("status", "")
    if status not in ("paid", "paid_over"):
        return Response(content="ok")

    order_id = str(data.get("order_id", ""))
    htk_uuid = str(data.get("uuid", ""))
    try:
        _, user_id_str, cents_str, _nonce = order_id.split("_", 3)
        user_id = int(user_id_str)
        amount_usd = Decimal(cents_str) / Decimal(100)
    except Exception as e:
        log.error("Heleket bad order_id %r: %s", order_id, e)
        return Response(content="ok")

    stars_credited = 0
    rub_rate = await _rub_rate_or_none()
    try:
        async with AsyncSessionLocal() as s:
            async with s.begin():
                user = await s.get(User, user_id, with_for_update=True)
                if not user:
                    log.error("Heleket payment for unknown user=%s", user_id)
                    return Response(content="ok")
                bal_before = _bal_str(user)
                added_s, stars_credited = _credit_topup(user, amount_usd, rub_rate)
                s.add(TopUp(
                    user_id=user_id, amount_usd=amount_usd,
                    amount_stars=stars_credited, admin_id=-1,
                    method="heleket",
                    charge_id=f"heleket:{htk_uuid}",
                ))
                log.info("Heleket paid: uuid=%s user=%s amount=%s stars=%s balance %s→%s",
                         htk_uuid, user_id, amount_usd, stars_credited, bal_before, _bal_str(user))
    except IntegrityError:
        log.warning("Heleket DUPLICATE uuid=%s user=%s — skip", htk_uuid, user_id)
        return Response(content="ok")

    if _bot:
        if settings.ADMIN_IDS:
            uname = f"@{user.username}" if user.username else f"ID:{user_id}"
            txt = (
                f"💎 <b>Поповнення через Heleket!</b>\n\n"
                f"👤 {uname} (<code>{user_id}</code>)\n"
                f"💰 Зараховано: <b>${float(amount_usd):.2f} → {added_s}</b>\n"
                f"💫 Баланс: <b>{_bal_str(user)}</b>"
            )
            for admin_id in settings.ADMIN_IDS:
                try:
                    await _bot.send_message(admin_id, txt, parse_mode="HTML")
                except Exception:
                    pass
        try:
            await _bot.send_message(
                user_id,
                f"✅ Баланс поповнено!\n\n"
                f"💰 +${float(amount_usd):.2f} → +{added_s}\n"
                f"💫 Новий баланс: <b>{_bal_str(user)}</b>",
                parse_mode="HTML"
            )
        except Exception:
            pass

    await qualify_referral_if_eligible(user_id)
    return Response(content="ok")


# ─── Platega (СБП / карти) ──────────────────────────────────────────────────────
# Docs: https://docs.platega.io (закриті від автодоступу — реалізовано за відомим
# API Platega). Комісію 14% Platega додає до платежу на боці платника, тож ми
# створюємо платіж на потрібну суму й зараховуємо її ж.
PLATEGA_API = "https://app.platega.io"


def _platega_headers() -> dict:
    return {
        "X-MerchantId": settings.PLATEGA_MERCHANT_ID,
        "X-Secret": settings.PLATEGA_SECRET,
        "Content-Type": "application/json",
    }


class PlategaCreateRequest(BaseModel):
    amount_usd: float


@app.post("/api/platega/create")
async def api_platega_create(body: PlategaCreateRequest, user: User = Depends(get_current_user)):
    if not settings.PLATEGA_MERCHANT_ID or not settings.PLATEGA_SECRET:
        raise HTTPException(status_code=503, detail="Platega not configured")
    amount_usd = round(body.amount_usd, 2)
    if amount_usd < 0.1 or amount_usd > 1000:
        raise HTTPException(status_code=400, detail="Invalid amount")

    rub_rate = await get_rate_live("RUB")
    if not rub_rate:
        raise HTTPException(status_code=503, detail="rate_unavailable")
    amount_rub = int(round(amount_usd * float(rub_rate)))
    if amount_rub < 1:
        raise HTTPException(status_code=400, detail="Invalid amount")

    tx_id = str(_uuid.uuid4())
    # user_id + сума(в центах USD) + нонс — щоб знати кому й скільки зарахувати
    payload = f"topup_{user.id}_{int(round(amount_usd * 100))}_{_uuid.uuid4().hex[:8]}"
    ret = (settings.WEBAPP_URL.rstrip("/") if settings.WEBAPP_URL else "https://t.me")
    req_body = {
        "paymentMethod": settings.PLATEGA_SBP_METHOD,
        "id": tx_id,
        "paymentDetails": {"amount": amount_rub, "currency": "RUB"},
        "description": f"Пополнение баланса Lemur Shop (${amount_usd:.2f})",
        "return": ret,
        "failedUrl": ret,
        "payload": payload,
    }
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.post(f"{PLATEGA_API}/transaction/process", json=req_body, headers=_platega_headers())
        data = r.json()
    except Exception as e:
        log.warning("Platega create failed: %s", e)
        raise HTTPException(status_code=502, detail="Platega error")
    url = data.get("redirect") or data.get("url") or data.get("paymentUrl")
    if not url:
        log.warning("Platega create — no redirect url: %s", data)
        raise HTTPException(status_code=502, detail="Platega error")
    return {"url": url, "id": data.get("id", tx_id), "amount_rub": amount_rub}


PLATEGA_PAID_STATES = ("CONFIRMED", "SUCCESS", "PAID", "COMPLETED", "APPROVED", "DONE")


async def _platega_query(tx_id: str) -> dict | None:
    """Авторитетний запит статусу транзакції в Platega нашими ж кредами.
    Повертає dict відповіді або None, якщо запит не вдався."""
    if not tx_id:
        return None
    for path in (f"{PLATEGA_API}/transaction/{tx_id}", f"{PLATEGA_API}/transaction/status/{tx_id}"):
        try:
            async with httpx.AsyncClient(timeout=15) as c:
                rr = await c.get(path, headers=_platega_headers())
            if rr.status_code == 200:
                return rr.json()
        except Exception:
            continue
    return None


async def _platega_credit(tx_id: str, payload: str) -> tuple[bool, str]:
    """Ідемпотентне зарахування поповнення Platega за payload. Повертає (ok, msg)."""
    try:
        _, user_id_str, cents_str, _nonce = payload.split("_", 3)
        user_id = int(user_id_str)
        amount_usd = Decimal(cents_str) / Decimal(100)
    except Exception as e:
        log.error("Platega bad payload %r: %s", payload, e)
        return False, f"bad payload: {payload!r}"

    stars_credited = 0
    rub_rate = await _rub_rate_or_none()
    user = None
    try:
        async with AsyncSessionLocal() as s:
            async with s.begin():
                user = await s.get(User, user_id, with_for_update=True)
                if not user:
                    log.error("Platega payment for unknown user=%s", user_id)
                    return False, f"user {user_id} not found"
                bal_before = _bal_str(user)
                added_s, stars_credited = _credit_topup(user, amount_usd, rub_rate)
                s.add(TopUp(
                    user_id=user_id, amount_usd=amount_usd,
                    amount_stars=stars_credited, admin_id=-1,
                    method="sbp",
                    charge_id=f"platega:{tx_id}",
                ))
                log.info("Platega paid: tx=%s user=%s amount=%s stars=%s balance %s→%s",
                         tx_id, user_id, amount_usd, stars_credited, bal_before, _bal_str(user))
    except IntegrityError:
        log.warning("Platega DUPLICATE tx=%s user=%s — skip", tx_id, user_id)
        return False, f"already credited (duplicate) tx={tx_id}"

    if _bot:
        if settings.ADMIN_IDS:
            uname = f"@{user.username}" if user.username else f"ID:{user_id}"
            txt = (
                f"🏦 <b>Поповнення через СБП (Platega)!</b>\n\n"
                f"👤 {uname} (<code>{user_id}</code>)\n"
                f"💰 Зараховано: <b>${float(amount_usd):.2f} → {added_s}</b>\n"
                f"💫 Баланс: <b>{_bal_str(user)}</b>"
            )
            for admin_id in settings.ADMIN_IDS:
                try:
                    await _bot.send_message(admin_id, txt, parse_mode="HTML")
                except Exception:
                    pass
        try:
            await _bot.send_message(
                user_id,
                f"✅ Баланс поповнено!\n\n"
                f"💰 +${float(amount_usd):.2f} → +{added_s}\n"
                f"💫 Новий баланс: <b>{_bal_str(user)}</b>",
                parse_mode="HTML",
            )
        except Exception:
            pass
    await qualify_referral_if_eligible(user_id)
    return True, f"credited {added_s} to user {user_id}"


@app.post("/api/platega/notify")
async def platega_notify(request: Request):
    try:
        data = await request.json()
    except Exception:
        data = {}

    tx_id = str(data.get("id") or data.get("transactionId") or data.get("transaction_id") or "")
    status = str(data.get("status") or data.get("state") or "").upper()
    payload = str(data.get("payload") or "")

    headers_ok = (request.headers.get("X-MerchantId") == settings.PLATEGA_MERCHANT_ID
                  and request.headers.get("X-Secret") == settings.PLATEGA_SECRET)

    # Авторитетна перевірка: перезапитуємо транзакцію в Platega нашими кредами.
    # Це і є справжня автентифікація — навіть якщо заголовки вебхука не збіглися
    # (Platega могла не надіслати X-Secret), ми довіряємо власному запиту.
    q = await _platega_query(tx_id)
    if q is not None:
        st2 = str(q.get("status") or q.get("state") or "").upper()
        if st2:
            status = st2
        if not payload:
            payload = str(q.get("payload") or "")

    # Приймаємо, якщо: (а) підтвердив наш перезапит, або (б) збіглися заголовки.
    if q is None and not headers_ok:
        log.warning("Platega webhook: cannot verify tx=%s (re-query failed, headers mismatch)", tx_id)
        return Response(status_code=403)

    if status not in PLATEGA_PAID_STATES:
        log.info("Platega webhook tx=%s status=%s — not paid, skip", tx_id, status)
        return Response(content="ok")

    ok, msg = await _platega_credit(tx_id, payload)
    log.info("Platega notify tx=%s → %s (%s)", tx_id, ok, msg)
    return Response(content="ok")


# ─── Cashera (СБП) ──────────────────────────────────────────────────────────────
# Інтеграція server-to-server, JSON. Суми — ЦІЛІ в мінорних одиницях (RUB*100).
# Ключі лише в ENV: X-Api-Key (pk_...) для запитів, X-Secret (sk_...) для перевірки
# автентичності вебхуків. Зарахування — ідемпотентне (TopUp.charge_id + прапорець).
CASHERA_PAID = "paid"


def _cashera_headers() -> dict:
    return {
        "X-Api-Key": settings.CASHERA_API_KEY,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


class CasheraCreateRequest(BaseModel):
    amount_rub: float


@app.post("/api/cashera/create")
async def api_cashera_create(body: CasheraCreateRequest, user: User = Depends(get_current_user)):
    if not settings.CASHERA_API_KEY:
        raise HTTPException(status_code=503, detail="Cashera not configured")
    # amount_rub = БАЗОВА сума, яку юзер хоче бачити на балансі (в ₽).
    # Націнка провайдера додається ЗВЕРХУ: до оплати charge_rub = base*(1+fee%).
    # На баланс зараховуємо еквівалент БАЗОВОЇ суми (в $ за актуальним курсом).
    base_rub = round(body.amount_rub, 2)
    if base_rub < 10 or base_rub > 100000:
        raise HTTPException(status_code=400, detail="Invalid amount")

    rub_rate = await get_rate_live("RUB")
    if not rub_rate or float(rub_rate) <= 0:
        raise HTTPException(status_code=503, detail="rate_unavailable")
    fee_pct = max(0.0, float(settings.CASHERA_FEE_PCT))
    charge_rub = round(base_rub * (1 + fee_pct / 100.0), 2)   # ПЛАТИТЬ (з націнкою)
    amount_minor = int(round(charge_rub * 100))               # Cashera спише саме це
    amount_usd = round(base_rub / float(rub_rate), 4)         # ЗАРАХУВАТИ базу (без націнки)
    if amount_usd <= 0:
        raise HTTPException(status_code=400, detail="Invalid amount")

    base = settings.WEBAPP_URL.rstrip("/") if settings.WEBAPP_URL else ""
    if not base.startswith("https://"):
        raise HTTPException(status_code=503, detail="Public HTTPS host required")
    bot_link = f"https://t.me/{_BOT_USERNAME}" if _BOT_USERNAME else "https://t.me"

    # external_id кодує кому й скільки зараховувати (у центах USD) + нонс
    external_id = f"topup_{user.id}_{int(round(amount_usd * 100))}_{_uuid.uuid4().hex[:8]}"
    req_body = {
        "amount": amount_minor,
        "currency": "RUB",
        "payment_method": settings.CASHERA_SBP_METHOD,
        "external_id": external_id,
        "description": f"Пополнение баланса Lemur Shop (${amount_usd:.2f})"[:255],
        "callback_url": base + "/webhooks/cashera",
        "success_url": bot_link,
        "fail_url": bot_link,
    }

    data: dict | None = None
    last_err = ""
    # Повтор того ж external_id безпечний (Cashera ідемпотентна): ретраїмо мережу/5xx/429
    for attempt in range(4):
        try:
            async with httpx.AsyncClient(timeout=25) as c:
                r = await c.post(f"{settings.CASHERA_API_BASE}/integration/transactions",
                                 json=req_body, headers=_cashera_headers())
            if r.status_code in (200, 201):
                data = r.json()
                break
            if r.status_code in (401, 403, 422):
                log.warning("Cashera create %s external_id=%s: %s", r.status_code, external_id, r.text[:300])
                raise HTTPException(status_code=502, detail="cashera_error")
            if r.status_code == 429 or r.status_code >= 500:
                last_err = f"http {r.status_code}"
                await asyncio.sleep(2 ** attempt)
                continue
            last_err = f"http {r.status_code}: {r.text[:200]}"
            break
        except HTTPException:
            raise
        except Exception as e:
            last_err = str(e)
            await asyncio.sleep(2 ** attempt)
            continue

    if not data:
        log.warning("Cashera create failed external_id=%s: %s", external_id, last_err)
        raise HTTPException(status_code=502, detail="cashera_error")

    tx_uuid = str(data.get("uuid") or "")
    payment_url = data.get("payment_url") or ""
    status = str(data.get("status") or "pending")
    if not payment_url:
        log.warning("Cashera create — no payment_url external_id=%s: %s", external_id, str(data)[:300])
        raise HTTPException(status_code=502, detail="cashera_error")

    async with AsyncSessionLocal() as s:
        async with s.begin():
            row = await s.get(CasheraPayment, external_id)
            if row:
                row.uuid = tx_uuid or row.uuid
                row.status = status
            else:
                s.add(CasheraPayment(
                    external_id=external_id, uuid=(tx_uuid or None), user_id=user.id,
                    amount_minor=amount_minor, currency="RUB",
                    amount_usd=Decimal(str(amount_usd)),
                    credit_rub=Decimal(str(base_rub)),   # ₽ на баланс (без націнки)
                    status=status,
                ))
    log.info("Cashera create: user=%s ext=%s uuid=%s amount=%s(minor) status=%s",
             user.id, external_id, tx_uuid, amount_minor, status)
    # payment_url використовуємо ЦІЛКОМ (домен може бути payform.cloud / індивідуальний)
    return {"url": payment_url, "uuid": tx_uuid, "external_id": external_id,
            "amount_rub": base_rub, "charge_rub": charge_rub, "fee_pct": fee_pct}


async def _cashera_query(ident: str, by_external: bool = False) -> dict | None:
    """Авторитетний запит статусу транзакції в Cashera (резерв, якщо вебхук не дійшов)."""
    if not ident or not settings.CASHERA_API_KEY:
        return None
    path = (f"/integration/transactions/by-external-id/{ident}" if by_external
            else f"/integration/transactions/{ident}")
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.get(f"{settings.CASHERA_API_BASE}{path}", headers=_cashera_headers())
        if r.status_code == 200:
            return r.json()
        log.warning("Cashera query %s %s: %s", path, r.status_code, r.text[:200])
    except Exception as e:
        log.warning("Cashera query error %s: %s", path, e)
    return None


async def _cashera_credit(external_id: str, tx_uuid: str) -> tuple[bool, str]:
    """Ідемпотентне зарахування СБП-поповнення за записом CasheraPayment.
    СБП поповнює РУБЛЬОВИЙ баланс (base без націнки провайдера).
    Захист від подвійного: прапорець row.credited (під FOR UPDATE) + unique charge_id."""
    uid = None
    credit_rub = Decimal("0")
    new_rub = Decimal("0")
    uname = None
    credited_now = False
    try:
        async with AsyncSessionLocal() as s:
            async with s.begin():
                row = await s.get(CasheraPayment, external_id, with_for_update=True)
                if not row:
                    return False, "attempt not found"
                uid = row.user_id
                if row.credited:
                    return True, "already credited"
                user = await s.get(User, row.user_id, with_for_update=True)
                if not user:
                    return False, f"user {row.user_id} not found"
                credit_rub = Decimal(str(row.credit_rub or 0))
                if credit_rub <= 0:
                    # Фолбек для старих записів без credit_rub: відновлюємо базу
                    # з суми з націнкою (amount_minor) за поточним %.
                    fee = Decimal(str(max(0.0, float(settings.CASHERA_FEE_PCT))))
                    credit_rub = (Decimal(row.amount_minor) / Decimal(100)
                                  / (Decimal(1) + fee / Decimal(100))).quantize(Decimal("0.01"))
                amount_usd = Decimal(str(row.amount_usd))
                user.balance_rub = (user.balance_rub or Decimal("0")) + credit_rub
                s.add(TopUp(
                    user_id=row.user_id, amount_usd=amount_usd, amount_stars=0,
                    admin_id=-1, method="sbp", charge_id=f"cashera:{tx_uuid or external_id}",
                ))
                row.credited = True
                row.status = "paid"
                row.paid_at = datetime.utcnow()
                new_rub = user.balance_rub
                uname = user.username
                credited_now = True
    except IntegrityError:
        log.warning("Cashera DUPLICATE charge ext=%s uuid=%s — skip", external_id, tx_uuid)
        return True, "duplicate charge_id"

    rub_s = "%g" % float(credit_rub)
    newrub_s = "%g" % float(new_rub)
    if credited_now and _bot:
        try:
            await _bot.send_message(
                uid,
                f"✅ Баланс пополнен через СБП!\n\n"
                f"₽ +{rub_s}\n"
                f"💰 Новый рублёвый баланс: <b>{newrub_s} ₽</b>",
                parse_mode="HTML",
            )
        except Exception:
            pass
        if settings.ADMIN_IDS:
            who = f"@{uname}" if uname else f"ID:{uid}"
            txt = (
                f"🏦 <b>Пополнение через СБП (Cashera)!</b>\n\n"
                f"👤 {who} (<code>{uid}</code>)\n"
                f"₽ Зачислено: <b>+{rub_s}</b>\n"
                f"💰 Рублёвый баланс: <b>{newrub_s} ₽</b>"
            )
            for admin_id in settings.ADMIN_IDS:
                try:
                    await _bot.send_message(admin_id, txt, parse_mode="HTML")
                except Exception:
                    pass
    return True, f"credited ₽{rub_s} to user {uid}"


@app.post("/webhooks/cashera")
@app.post("/api/cashera/notify")   # сумісність зі старим шляхом колбека
async def cashera_webhook(request: Request):
    # 1) Автентифікація в ПОСТІЙНОМУ ЧАСІ (X-Secret НЕ логуємо)
    key = request.headers.get("X-Api-Key", "")
    secret = request.headers.get("X-Secret", "")
    ok_key = bool(settings.CASHERA_API_KEY) and hmac.compare_digest(key, settings.CASHERA_API_KEY)
    ok_secret = bool(settings.CASHERA_API_SECRET) and hmac.compare_digest(secret, settings.CASHERA_API_SECRET)
    if not (ok_key and ok_secret):
        log.warning("Cashera webhook: auth mismatch (key_ok=%s secret_ok=%s)", ok_key, ok_secret)
        return Response(status_code=401)

    try:
        data = await request.json()
    except Exception:
        return Response(status_code=400)

    tx = data.get("transaction") or {}
    tx_uuid = str(tx.get("uuid") or "")
    external_id = str(tx.get("external_id") or "")
    status = str(tx.get("status") or "").lower()
    amount = tx.get("amount")
    currency = str(tx.get("currency") or "")
    log.info("Cashera webhook: event=%s uuid=%s ext=%s status=%s amount=%s %s",
             data.get("event"), tx_uuid, external_id, status, amount, currency)

    if not external_id:
        return Response(content="ok")

    # 2) Звірка з збереженою спробою (сума/валюта/uuid)
    try:
        async with AsyncSessionLocal() as s:
            row = await s.get(CasheraPayment, external_id)
    except Exception as e:
        log.warning("Cashera webhook lookup error ext=%s: %s", external_id, e)
        return Response(status_code=500)   # транзієнтний збій → нехай повторять

    if not row:
        log.warning("Cashera webhook: unknown external_id=%s", external_id)
        return Response(content="ok")
    if amount is not None:
        try:
            if int(amount) != int(row.amount_minor):
                log.warning("Cashera webhook amount mismatch ext=%s got=%s exp=%s", external_id, amount, row.amount_minor)
                return Response(content="ok")
        except (TypeError, ValueError):
            return Response(content="ok")
    if currency and currency.upper() != (row.currency or "RUB").upper():
        log.warning("Cashera webhook currency mismatch ext=%s got=%s", external_id, currency)
        return Response(content="ok")
    if row.uuid and tx_uuid and row.uuid != tx_uuid:
        log.warning("Cashera webhook uuid mismatch ext=%s", external_id)
        return Response(content="ok")

    # 3) Оплачено лише при status == 'paid' (ідемпотентно за row.credited)
    if status == CASHERA_PAID:
        ok, msg = await _cashera_credit(external_id, tx_uuid)
        log.info("Cashera credit ext=%s → %s (%s)", external_id, ok, msg)
        if not ok:
            return Response(status_code=500)   # не вдалося зберегти → повтор доставки
        return Response(content="ok")

    # Інші статуси (pending/canceled/failed/expired/refunded/chargeback): фіксуємо,
    # але НЕ чіпаємо вже зараховане й не рвемо зв'язок — можливий пізніший paid.
    try:
        async with AsyncSessionLocal() as s:
            async with s.begin():
                row = await s.get(CasheraPayment, external_id, with_for_update=True)
                if row and not row.credited:
                    row.status = status or row.status
                    if tx_uuid and not row.uuid:
                        row.uuid = tx_uuid
    except Exception as e:
        log.warning("Cashera webhook status update error ext=%s: %s", external_id, e)
        return Response(status_code=500)
    return Response(content="ok")


# ─── Telegram Stars ───────────────────────────────────────────────────────────

# user_id → (created_at_ts, invoice_url, stars)
# Prevents duplicate invoices when user reloads page before paying
_pending_star_invoices: dict[int, tuple[float, str, int]] = {}
_INVOICE_TTL = 600  # seconds — invoice is valid 10 min, matches Telegram default


@app.get("/api/stars/rate")
async def api_stars_rate():
    return {"stars_per_usd": settings.STARS_PER_USD}


class StarsInvoiceRequest(BaseModel):
    stars: int

class StarsBuyRequest(BaseModel):
    stars: int
    amount_usd: float


@app.post("/api/stars/invoice")
async def api_stars_invoice(body: StarsInvoiceRequest, user: User = Depends(get_current_user)):
    if _bot is None:
        raise HTTPException(status_code=503, detail="Bot not ready")
    stars = body.stars
    if stars < 1 or stars > 100000:
        raise HTTPException(status_code=400, detail="Invalid amount")

    import time as _time
    now = _time.monotonic()
    cached = _pending_star_invoices.get(user.id)
    if cached:
        ts, url, cached_stars = cached
        if cached_stars == stars and now - ts < _INVOICE_TTL:
            log.info("Stars invoice CACHED: user=%s stars=%s url=%s", user.id, stars, url)
            amount_usd = round(stars / settings.STARS_PER_USD, 4)
            return {"invoice_url": url, "stars": stars, "amount_usd": amount_usd}

    amount_usd = round(stars / settings.STARS_PER_USD, 4)
    link = await _bot.create_invoice_link(
        title="Поповнення балансу Лемур",
        description=f"Поповнення на ⭐{stars}",
        payload=f"stars_topup:{user.id}:{amount_usd}",
        currency="XTR",
        prices=[LabeledPrice(label="Telegram Stars", amount=stars)],
    )
    _pending_star_invoices[user.id] = (now, link, stars)
    log.info("Stars invoice CREATED: user=%s stars=%s", user.id, stars)
    return {"invoice_url": link, "stars": stars, "amount_usd": amount_usd}


@app.post("/api/stars/buy")
async def api_stars_buy(body: StarsBuyRequest, user: User = Depends(get_current_user)):
    if body.stars < 1:
        raise HTTPException(status_code=400, detail="Invalid amount")
    price_stars = round(body.amount_usd / settings.STAR_DISPLAY_USD)
    async with AsyncSessionLocal() as s:
        async with s.begin():
            u = await s.get(User, user.id, with_for_update=True)
            if not u or u.balance_stars < price_stars:
                raise HTTPException(status_code=400, detail="Insufficient balance")
            u.balance_stars = u.balance_stars - price_stars
            u.balance_usd   = max(Decimal(0), u.balance_usd - Decimal(str(round(price_stars * settings.STAR_DISPLAY_USD, 4))))

    if _bot and settings.ADMIN_IDS:
        uname = f"@{user.username}" if user.username else f"ID:{user.id}"
        txt = (
            f"⭐ <b>Замовлення Stars!</b>\n\n"
            f"👤 {uname} (<code>{user.id}</code>)\n"
            f"⭐ Зірок до відправки: <b>{body.stars}</b>\n"
            f"💫 Списано з балансу: <b>⭐{price_stars}</b>\n\n"
            f"<i>Відправте зірки через Fragment або бот</i>"
        )
        for admin_id in settings.ADMIN_IDS:
            try:
                await _bot.send_message(admin_id, txt, parse_mode="HTML")
            except Exception:
                pass
    try:
        if _bot:
            await _bot.send_message(
                user.id,
                f"⭐ Замовлення на <b>{body.stars} Stars</b> прийнято!\n"
                f"💫 Списано з балансу: <b>⭐{price_stars}</b>\n\n"
                f"Зірки будуть відправлені протягом 10 хвилин.",
                parse_mode="HTML"
            )
    except Exception:
        pass
    return {"ok": True}


# ─── Admin API ────────────────────────────────────────────────────────────────

@app.get("/api/admin/check-bio")
async def api_admin_check_bio(user_id: int, admin: User = Depends(require_admin)):
    """Debug: show raw getChat response + normalized match result."""
    if not _bot:
        raise HTTPException(503, "Bot not ready")
    try:
        chat = await _bot.get_chat(user_id)
        raw = chat.model_dump() if hasattr(chat, "model_dump") else vars(chat)
        raw_name = settings.CHANNEL_USERNAME.lstrip("@")
        needle   = _normalize(raw_name)
        bio        = chat.bio or ""
        first_name = chat.first_name or ""
        last_name  = getattr(chat, "last_name", None) or ""
        combined_raw  = f"{bio} {first_name} {last_name}"
        combined_norm = _normalize(combined_raw)
        return {
            "user_id":      user_id,
            "bio":          bio,
            "first_name":   first_name,
            "last_name":    last_name or None,
            "username":     getattr(chat, "username", None),
            "needle":       needle,
            "combined_raw": combined_raw.strip(),
            "combined_norm":combined_norm,
            "found":        needle in combined_norm,
            "raw_fields":   {k: str(v) for k, v in raw.items() if v is not None},
        }
    except Exception as e:
        return {"error": str(e), "type": type(e).__name__}


@app.get("/api/admin/smm-services-raw")
async def api_admin_smm_services_raw(admin: User = Depends(require_admin)):
    """Повертає всі smmway сервіси де є слово 'реакц' або 'reaction' в назві/категорії."""
    import httpx as _httpx
    from lemur_shop.services.smm import SMM_API_URL
    r = await _httpx.AsyncClient(timeout=30).get(
        SMM_API_URL,
        params={"key": settings.SMMWAY_API_KEY, "action": "services"},
    )
    all_services = r.json()
    if not isinstance(all_services, list):
        return {"error": str(all_services)}
    keywords = ("реакц", "reaction", "react")
    filtered = [
        {
            "id": s.get("service"),
            "name": s.get("name", ""),
            "type": s.get("type", ""),
            "category": s.get("category", ""),
            "min": s.get("min"),
            "max": s.get("max"),
            "rate": s.get("rate"),
        }
        for s in all_services
        if any(k in s.get("name", "").lower() or k in str(s.get("category", "")).lower() for k in keywords)
    ]
    return filtered

@app.get("/api/admin/stats")
async def api_admin_stats(
    admin: User = Depends(require_admin),
    date_from: str | None = None,
    date_to: str | None = None,
):
    from datetime import date, datetime as dt
    from sqlalchemy import distinct

    # Parse date range
    try:
        df = dt.strptime(date_from, "%Y-%m-%d").date() if date_from else None
        dt2 = dt.strptime(date_to, "%Y-%m-%d").date() if date_to else None
    except ValueError:
        df = dt2 = None

    # Межі діапазону за київською добою (а не UTC)
    range_start = kyiv_date_bounds_utc(df)[0] if df else None
    range_end   = kyiv_date_bounds_utc(dt2)[1] if dt2 else None

    def order_date_filter(col):
        filters = [Order.status == "delivered"]
        if range_start:
            filters.append(col >= range_start)
        if range_end:
            filters.append(col < range_end)
        return filters

    async with AsyncSessionLocal() as s:
        total_users        = await s.scalar(select(func.count(User.id))) or 0
        total_stars_balance = await s.scalar(select(func.sum(User.balance_stars))) or 0
        users_with_balance = await s.scalar(select(func.count(User.id)).where(User.balance_stars > 0)) or 0

        # Orders in selected range
        ord_filters = order_date_filter(Order.created_at)
        total_orders  = await s.scalar(select(func.count(Order.id)).where(*ord_filters)) or 0
        total_rev_usd = await s.scalar(select(func.sum(Order.price_usd)).where(*ord_filters)) or 0
        total_cost_usd = await s.scalar(select(func.sum(Order.cost_usd)).where(*ord_filters)) or 0
        unique_buyers = await s.scalar(select(func.count(distinct(Order.user_id))).where(*ord_filters)) or 0

        # Topups in selected range
        top_filters = []
        if range_start:
            top_filters.append(TopUp.created_at >= range_start)
        if range_end:
            top_filters.append(TopUp.created_at < range_end)
        total_topups = await s.scalar(select(func.sum(TopUp.amount_usd)).where(*top_filters)) or 0

        # Bio promo stats
        bio_promo_total  = await s.scalar(select(func.count(BioPromo.user_id))) or 0
        bio_promo_active = await s.scalar(select(func.count(BioPromo.user_id)).where(BioPromo.is_active == True)) or 0
        bio_promo_stars  = await s.scalar(select(func.sum(BioPromo.total_rewarded))) or 0
        bio_promo_tier2  = await s.scalar(select(func.count(BioPromo.user_id)).where(BioPromo.is_active == True, BioPromo.reward_tier == 2)) or 0

        # Today stats (always) — доба за київським часом
        today_start = today_start_utc()
        new_users_today = await s.scalar(select(func.count(User.id)).where(User.created_at >= today_start)) or 0
        orders_today    = await s.scalar(select(func.count(Order.id)).where(Order.status == "delivered", Order.created_at >= today_start)) or 0
        revenue_today   = await s.scalar(select(func.sum(Order.price_usd)).where(Order.status == "delivered", Order.created_at >= today_start)) or 0
        cost_today      = await s.scalar(select(func.sum(Order.cost_usd)).where(Order.status == "delivered", Order.created_at >= today_start)) or 0
        topups_today    = await s.scalar(select(func.sum(TopUp.amount_usd)).where(TopUp.created_at >= today_start)) or 0

        # Прибуток (виручка − собівартість) за вікна: 24 год / 7 дн / 30 дн / весь час
        from datetime import timedelta as _td_p
        _now = datetime.utcnow()
        async def _profit_since(since):
            filt = [Order.status == "delivered"]
            if since is not None:
                filt.append(Order.created_at >= since)
            rev = await s.scalar(select(func.sum(Order.price_usd)).where(*filt)) or 0
            cost = await s.scalar(select(func.sum(Order.cost_usd)).where(*filt)) or 0
            return round(float(rev) - float(cost), 2)
        profit_24h = await _profit_since(_now - _td_p(hours=24))
        profit_7d  = await _profit_since(_now - _td_p(days=7))
        profit_30d = await _profit_since(_now - _td_p(days=30))
        profit_all = await _profit_since(None)

        # Партнёрські комісії (зменшують чистий прибуток)
        pe_filters = []
        if range_start:
            pe_filters.append(PartnerEarning.created_at >= range_start)
        if range_end:
            pe_filters.append(PartnerEarning.created_at < range_end)
        partner_cost_range = await s.scalar(select(func.coalesce(func.sum(PartnerEarning.amount_usd), 0)).where(*pe_filters)) or 0
        partner_cost_today = await s.scalar(select(func.coalesce(func.sum(PartnerEarning.amount_usd), 0)).where(PartnerEarning.created_at >= today_start)) or 0

        # Реферальні виплати (25⭐ бонуси) також зменшують чистий прибуток
        rp_filters = []
        if range_start:
            rp_filters.append(ReferralPayout.created_at >= range_start)
        if range_end:
            rp_filters.append(ReferralPayout.created_at < range_end)
        ref_cost_range = await s.scalar(select(func.coalesce(func.sum(ReferralPayout.bonus_usd), 0)).where(*rp_filters)) or 0
        ref_cost_today = await s.scalar(select(func.coalesce(func.sum(ReferralPayout.bonus_usd), 0)).where(ReferralPayout.created_at >= today_start)) or 0

        cat_rows = (await s.execute(
            select(
                Order.category,
                func.count(Order.id),
                func.sum(Order.price_usd),
                func.sum(Order.cost_usd),
                func.sum(Order.smm_quantity),
            )
            .where(*ord_filters)
            .group_by(Order.category)
            .order_by(func.count(Order.id).desc())
        )).all()

    ACCOUNT_CATS = {"us", "ua", "kz", "de", "mm", "co"}

    def _row(r) -> dict:
        rev  = float(r[2] or 0)
        cost = float(r[3] or 0)
        cat  = r[0] or "?"
        return {
            "category":    cat,
            "group":       "account" if cat in ACCOUNT_CATS else "smm",
            "count":       r[1],
            "smm_quantity": int(r[4] or 0),
            "revenue_usd": rev,
            "cost_usd":    cost,
            "profit_usd":  round(rev - cost, 2),
        }

    categories = [_row(r) for r in cat_rows]

    def _sum(rows, key): return round(sum(r[key] for r in rows), 2)

    acct_rows = [c for c in categories if c["group"] == "account"]
    smm_rows  = [c for c in categories if c["group"] == "smm"]

    conversion_pct = round(unique_buyers / total_users * 100, 1) if total_users else 0.0
    avg_order_usd  = float(total_rev_usd) / total_orders if total_orders else 0.0
    total_profit   = float(total_rev_usd) - float(total_cost_usd) - float(partner_cost_range) - float(ref_cost_range)
    profit_today   = float(revenue_today) - float(cost_today) - float(partner_cost_today) - float(ref_cost_today)

    return {
        "total_users":         total_users,
        "unique_buyers":       unique_buyers,
        "users_with_balance":  users_with_balance,
        "conversion_pct":      conversion_pct,
        "total_orders":        total_orders,
        "avg_order_usd":       round(avg_order_usd, 2),
        "total_revenue_usd":   float(total_rev_usd),
        "total_cost_usd":      float(total_cost_usd),
        "partner_cost_usd":    round(float(partner_cost_range), 2),
        "referral_cost_usd":   round(float(ref_cost_range), 2),
        "total_profit_usd":    round(total_profit, 2),
        "profit_24h_usd":      profit_24h,
        "profit_7d_usd":       profit_7d,
        "profit_30d_usd":      profit_30d,
        "profit_all_usd":      profit_all,
        "total_topups_usd":    float(total_topups),
        "total_stars_balance": total_stars_balance,
        "new_users_today":     new_users_today,
        "orders_today":        orders_today,
        "revenue_today":       float(revenue_today),
        "cost_today":          float(cost_today),
        "profit_today":        round(profit_today, 2),
        "topups_today":        float(topups_today),
        "bio_promo_total":     bio_promo_total,
        "bio_promo_active":    bio_promo_active,
        "bio_promo_tier2":     int(bio_promo_tier2),
        "bio_promo_stars":     int(bio_promo_stars),
        "categories":          categories,
        "accounts": {
            "count":        sum(c["count"] for c in acct_rows),
            "smm_quantity": 0,
            "revenue_usd":  _sum(acct_rows, "revenue_usd"),
            "cost_usd":     _sum(acct_rows, "cost_usd"),
            "profit_usd":   _sum(acct_rows, "profit_usd"),
            "rows":         acct_rows,
        },
        "smm": {
            "count":        sum(c["count"] for c in smm_rows),
            "smm_quantity": sum(c["smm_quantity"] for c in smm_rows),
            "revenue_usd":  _sum(smm_rows, "revenue_usd"),
            "cost_usd":     _sum(smm_rows, "cost_usd"),
            "profit_usd":   _sum(smm_rows, "profit_usd"),
            "rows":         smm_rows,
        },
    }


@app.get("/api/admin/recent-purchases")
async def api_admin_recent_purchases(admin: User = Depends(require_admin), limit: int = 25):
    """Останні покупки TG-акаунтів з чистим прибутком (після собівартості та
    реф/партнёрських виплат по кожному замовленню)."""
    limit = max(1, min(limit, 100))
    acc_cats = list(CATEGORIES.keys())
    async with AsyncSessionLocal() as s:
        rows = (await s.execute(
            select(Order.id, Order.user_id, Order.category, Order.price_usd, Order.cost_usd,
                   Order.created_at, User.username, User.full_name)
            .join(User, User.id == Order.user_id)
            .where(Order.status == "delivered", Order.category.in_(acc_cats))
            .order_by(Order.created_at.desc()).limit(limit)
        )).all()
        oids = [r.id for r in rows]
        ref_map: dict[int, float] = {}
        part_map: dict[int, float] = {}
        if oids:
            for oid, amt in (await s.execute(
                select(ReferralPayout.order_id, ReferralPayout.bonus_usd).where(ReferralPayout.order_id.in_(oids))
            )).all():
                ref_map[oid] = float(amt or 0)
            for oid, amt in (await s.execute(
                select(PartnerEarning.order_id, PartnerEarning.amount_usd).where(PartnerEarning.order_id.in_(oids))
            )).all():
                part_map[oid] = float(amt or 0)
    from lemur_shop.services.lolz_shop import CATEGORIES as _CATS
    out = []
    for r in rows:
        price = float(r.price_usd or 0)
        cost = float(r.cost_usd or 0)
        ref = ref_map.get(r.id, 0.0)
        part = part_map.get(r.id, 0.0)
        cat_info = _CATS.get(r.category, {})
        out.append({
            "id": r.id,
            "user": ("@" + r.username) if r.username else (r.full_name or str(r.user_id)),
            "category": r.category,
            "flag": cat_info.get("flag", ""),
            "price_usd": round(price, 2),
            "cost_usd": round(cost, 2),
            "ref_usd": round(ref, 2),
            "partner_usd": round(part, 2),
            "net_usd": round(price - cost - ref - part, 2),
            "created_at": r.created_at.isoformat() if r.created_at else None,
        })
    return out


@app.get("/api/admin/earnings-chart")
async def api_admin_earnings_chart(
    admin: User = Depends(require_admin),
    date_from: str | None = None,
    date_to: str | None = None,
):
    """Графік заробітку по днях (за київською добою): поповнення по методах
    (зірки/крипта/вручну адміном) + прибуток з продажів за той самий день.
    Метод 'admin' часто означає роздачі/оплату за рекламу, а не реальний
    дохід — фронтенд дозволяє вимикати його з підсумкової суми."""
    from datetime import date as _date, datetime as dt, timedelta as _td

    try:
        df = dt.strptime(date_from, "%Y-%m-%d").date() if date_from else None
        dt2 = dt.strptime(date_to, "%Y-%m-%d").date() if date_to else None
    except ValueError:
        df = dt2 = None

    if not df and not dt2:
        dt2 = datetime.now(KYIV_TZ).date()
        df = dt2 - _td(days=29)
    elif df and not dt2:
        dt2 = df
    elif dt2 and not df:
        df = dt2

    if df > dt2:
        df, dt2 = dt2, df
    # Захист від занадто широкого діапазону
    if (dt2 - df).days > 365:
        df = dt2 - _td(days=365)

    range_start = kyiv_date_bounds_utc(df)[0]
    range_end   = kyiv_date_bounds_utc(dt2)[1]

    days: list[_date] = []
    d = df
    while d <= dt2:
        days.append(d)
        d += _td(days=1)

    def _day_of(ts: datetime) -> _date:
        return ts.replace(tzinfo=timezone.utc).astimezone(KYIV_TZ).date()

    async with AsyncSessionLocal() as s:
        topup_rows = (await s.execute(
            select(TopUp.created_at, TopUp.method, TopUp.amount_usd, TopUp.amount_stars)
            .where(TopUp.created_at >= range_start, TopUp.created_at < range_end)
        )).all()
        order_rows = (await s.execute(
            select(Order.created_at, Order.price_usd, Order.cost_usd)
            .where(Order.status == "delivered", Order.created_at >= range_start, Order.created_at < range_end)
        )).all()

    # Ключі методів поповнення (окремо CryptoBot, Heleket, СБП).
    METHOD_KEYS = ("stars", "cryptobot", "heleket", "sbp", "admin")
    # Старий метод "crypto" (до розділення) відносимо до CryptoBot.
    METHOD_MAP = {
        "stars": "stars", "cryptobot": "cryptobot", "crypto": "cryptobot",
        "heleket": "heleket", "sbp": "sbp", "platega": "sbp", "admin": "admin",
    }

    def _new_bucket() -> dict:
        b = {"revenue_usd": 0.0, "cost_usd": 0.0}
        for k in METHOD_KEYS:
            b[f"{k}_usd"] = 0.0
            b[f"{k}_count"] = 0
        return b

    buckets: dict[_date, dict] = {d: _new_bucket() for d in days}
    for created_at, method, amount_usd, _amount_stars in topup_rows:
        b = buckets.get(_day_of(created_at))
        if b is None:
            continue
        key = METHOD_MAP.get(method or "", "admin")
        b[f"{key}_usd"] += float(amount_usd or 0)
        b[f"{key}_count"] += 1
    for created_at, price_usd, cost_usd in order_rows:
        b = buckets.get(_day_of(created_at))
        if b is None:
            continue
        b["revenue_usd"] += float(price_usd or 0)
        b["cost_usd"] += float(cost_usd or 0)

    rows = []
    for d in days:
        b = buckets[d]
        total_usd = sum(b[f"{k}_usd"] for k in METHOD_KEYS)
        row = {
            "date":        d.isoformat(),
            "total_usd":   round(total_usd, 2),
            "revenue_usd": round(b["revenue_usd"], 2),
            "cost_usd":    round(b["cost_usd"], 2),
            "profit_usd":  round(b["revenue_usd"] - b["cost_usd"], 2),
        }
        for k in METHOD_KEYS:
            row[f"{k}_usd"] = round(b[f"{k}_usd"], 2)
            row[f"{k}_count"] = b[f"{k}_count"]
        rows.append(row)

    return {
        "date_from": df.isoformat(),
        "date_to":   dt2.isoformat(),
        "days":      rows,
    }


@app.get("/api/admin/users")
async def api_admin_users(
    page: int = 1, limit: int = 20, search: str = "",
    admin: User = Depends(require_admin),
):
    from math import ceil
    from sqlalchemy import or_, cast, String as SAString
    async with AsyncSessionLocal() as s:
        q = select(User).order_by(User.created_at.desc())
        if search:
            q = q.where(
                or_(
                    User.username.ilike(f"%{search}%"),
                    User.full_name.ilike(f"%{search}%"),
                    cast(User.id, SAString) == search,
                )
            )
        total = await s.scalar(select(func.count()).select_from(q.subquery())) or 0
        users = (await s.execute(q.offset((page - 1) * limit).limit(limit))).scalars().all()

        result = []
        for u in users:
            order_count = await s.scalar(select(func.count(Order.id)).where(Order.user_id == u.id)) or 0
            topup_sum   = await s.scalar(select(func.sum(TopUp.amount_usd)).where(TopUp.user_id == u.id)) or 0
            result.append({
                "id":           u.id,
                "name":         u.full_name,
                "username":     u.username,
                "balance_stars": u.balance_stars,
                "orders_count": order_count,
                "topups_usd":   float(topup_sum),
                "is_admin":     u.id in settings.ADMIN_IDS,
                "is_banned":    u.is_banned,
                "created_at":   u.created_at.isoformat(),
            })

    return {"total": total, "page": page, "pages": ceil(total / limit) if total else 1, "users": result}


@app.get("/api/admin/user/{uid}")
async def api_admin_user_detail(uid: int, admin: User = Depends(require_admin)):
    async with AsyncSessionLocal() as s:
        u = await s.get(User, uid)
        if not u:
            raise HTTPException(404, "User not found")
        orders = (await s.execute(
            select(Order).where(Order.user_id == uid).order_by(Order.created_at.desc())
        )).scalars().all()
        topups = (await s.execute(
            select(TopUp).where(TopUp.user_id == uid).order_by(TopUp.created_at.desc())
        )).scalars().all()

    return {
        "id":           u.id,
        "name":         u.full_name,
        "username":     u.username,
        "balance_stars": u.balance_stars,
        "balance_usd":  float(u.balance_usd),
        "is_banned":    u.is_banned,
        "created_at":   u.created_at.isoformat(),
        "referred_by_id": u.referred_by_id,
        "orders": [
            {
                "id":           o.id,
                "category":     o.category,
                "price_usd":    float(o.price_usd),
                "status":       o.status,
                "delivered_data": o.delivered_data,
                "created_at":   o.created_at.isoformat(),
            }
            for o in orders
        ],
        "topups": [
            {
                "id":         t.id,
                "amount_usd": float(t.amount_usd),
                "created_at": t.created_at.isoformat(),
            }
            for t in topups
        ],
    }


@app.get("/api/admin/orders")
async def api_admin_orders(page: int = 1, limit: int = 30, admin: User = Depends(require_admin)):
    from math import ceil
    async with AsyncSessionLocal() as s:
        total  = await s.scalar(select(func.count(Order.id))) or 0
        orders = (await s.execute(
            select(Order).order_by(Order.created_at.desc())
            .offset((page - 1) * limit).limit(limit)
        )).scalars().all()

        result = []
        for o in orders:
            u = await s.get(User, o.user_id)
            result.append({
                "id":        o.id,
                "user_id":   o.user_id,
                "username":  u.username if u else None,
                "user_name": u.full_name if u else "?",
                "category":  o.category,
                "price_usd": float(o.price_usd),
                "status":    o.status,
                "created_at": o.created_at.isoformat(),
            })

    return {"total": total, "page": page, "pages": ceil(total / limit) if total else 1, "orders": result}


@app.get("/api/admin/topups")
async def api_admin_topups(page: int = 1, limit: int = 30, admin: User = Depends(require_admin)):
    from math import ceil

    # ── основний список ──────────────────────────────────────────────────────
    async with AsyncSessionLocal() as s:
        total  = await s.scalar(select(func.count(TopUp.id))) or 0
        topups = (await s.execute(
            select(TopUp).order_by(TopUp.created_at.desc())
            .offset((page - 1) * limit).limit(limit)
        )).scalars().all()

        result = []
        for t in topups:
            u = await s.get(User, t.user_id)
            result.append({
                "id":           t.id,
                "user_id":      t.user_id,
                "username":     u.username if u else None,
                "user_name":    u.full_name if u else "?",
                "amount_usd":   float(t.amount_usd),
                "amount_stars": t.amount_stars if t.amount_stars else round(float(t.amount_usd) / settings.STAR_DISPLAY_USD),
                "method":       t.method or "admin",
                "charge_id":    t.charge_id,
                "admin_id":     t.admin_id,
                "created_at":   t.created_at.isoformat(),
            })

    # ── статистика (окрема сесія, щоб помилка не ламала список) ─────────────
    method_stats: dict = {}
    total_stars = 0
    total_usd   = 0.0
    promo_stats: dict = {"count": 0, "stars": 0}
    try:
        async with AsyncSessionLocal() as s:
            method_rows = (await s.execute(
                select(
                    TopUp.method,
                    func.count(TopUp.id).label('cnt'),
                    func.coalesce(func.sum(TopUp.amount_stars), 0).label('stars'),
                    func.coalesce(func.sum(TopUp.amount_usd), 0).label('usd'),
                ).group_by(TopUp.method)
            )).all()
            # Старі записи "crypto"/"platega" зводимо до нових ключів.
            _METHOD_ALIAS = {"crypto": "cryptobot", "platega": "sbp"}
            for r in method_rows:
                key = _METHOD_ALIAS.get(r.method or "", r.method or "admin")
                existing = method_stats.get(key, {"count": 0, "stars": 0, "usd": 0.0})
                method_stats[key] = {
                    "count": existing["count"] + int(r.cnt),
                    "stars": existing["stars"] + int(r.stars or 0),
                    "usd":   existing["usd"]   + float(r.usd or 0),
                }
            total_stars = sum(v["stars"] for v in method_stats.values())
            total_usd   = sum(v["usd"]   for v in method_stats.values())

            promo_row = (await s.execute(
                select(
                    func.count(PromoActivation.id).label('cnt'),
                    func.coalesce(func.sum(PromoCode.reward_stars), 0).label('stars'),
                ).select_from(PromoActivation)
                .join(PromoCode, PromoCode.id == PromoActivation.code_id)
            )).one()
            promo_stats = {
                "count": int(promo_row.cnt or 0),
                "stars": int(promo_row.stars or 0),
            }
    except Exception as e:
        import traceback
        log.warning("topup stats query failed: %s\n%s", e, traceback.format_exc())

    return {
        "total": total, "page": page, "pages": ceil(total / limit) if total else 1,
        "topups": result,
        "stats": {
            "by_method":   method_stats,
            "total_stars": total_stars,
            "total_usd":   round(total_usd, 2),
            "promo":       promo_stats,
        },
    }


# ─── Broadcast ────────────────────────────────────────────────────────────────

_broadcast_status: dict = {"running": False, "sent": 0, "failed": 0, "total": 0, "text": ""}


async def _run_broadcast(text: str, parse_mode: str) -> None:
    global _broadcast_status
    async with AsyncSessionLocal() as s:
        user_ids = (await s.execute(
            select(User.id).where(User.is_banned == False)
        )).scalars().all()

    _broadcast_status.update(running=True, sent=0, failed=0, total=len(user_ids), text=text)

    for uid in user_ids:
        if not _bot:
            break
        try:
            await _bot.send_message(uid, text, parse_mode=parse_mode)
            _broadcast_status["sent"] += 1
        except Exception:
            _broadcast_status["failed"] += 1
        await asyncio.sleep(0.05)  # 20 msg/s

    _broadcast_status["running"] = False


class BroadcastRequest(BaseModel):
    text: str
    parse_mode: str = "HTML"


@app.post("/api/admin/broadcast")
async def api_admin_broadcast(
    body: BroadcastRequest,
    admin: User = Depends(require_admin),
):
    if _broadcast_status["running"]:
        raise HTTPException(409, "Розсилка вже виконується")
    if not body.text.strip():
        raise HTTPException(400, "Порожній текст")
    if not _bot:
        raise HTTPException(503, "Бот не запущено")

    asyncio.create_task(_run_broadcast(body.text, body.parse_mode))
    return {"ok": True, "total": 0}


@app.get("/api/admin/broadcast/status")
async def api_admin_broadcast_status(admin: User = Depends(require_admin)):
    return _broadcast_status


@app.get("/api/admin/referrals")
async def api_admin_referrals(admin: User = Depends(require_admin), period: str = "all"):
    from datetime import timedelta as _td
    async with AsyncSessionLocal() as s:
        today_start = today_start_utc()
        yesterday_start = today_start - _td(days=1)

        # Межі обраного періоду для фільтра по даті приєднання реферала
        if period == "today":
            win = [User.created_at >= today_start]
        elif period == "yesterday":
            win = [User.created_at >= yesterday_start, User.created_at < today_start]
        else:  # all
            win = []

        base = [User.referred_by_id.isnot(None)]
        # Приглашено (всі, хто перейшов) і зараховано (підписка+поповнення) за період
        period_invited = await s.scalar(
            select(func.count()).where(*base, *win)
        ) or 0
        period_qualified = await s.scalar(
            select(func.count()).where(*base, User.ref_qualified == True, *win)
        ) or 0

        # Статистика виплат реферальних нагород
        payouts_total_count = await s.scalar(select(func.count(ReferralPayout.id))) or 0
        payouts_total_stars = await s.scalar(
            select(func.coalesce(func.sum(ReferralPayout.amount_stars), 0))
        ) or 0
        payouts_today_count = await s.scalar(
            select(func.count(ReferralPayout.id)).where(ReferralPayout.created_at >= today_start)
        ) or 0
        payouts_today_stars = await s.scalar(
            select(func.coalesce(func.sum(ReferralPayout.amount_stars), 0))
            .where(ReferralPayout.created_at >= today_start)
        ) or 0

        # Топ реферерів (таблиця лідерів): лише ЗАРАХОВАНІ реферали, за обраний
        # період (today = реферали, що приєднались сьогодні). Це метрика конкурсу.
        top_q = (
            select(
                User.referred_by_id,
                func.count(User.id).label("invited"),
            )
            .where(User.referred_by_id.isnot(None), User.ref_qualified == True, *win)
            .group_by(User.referred_by_id).order_by(func.count(User.id).desc()).limit(50)
        )
        rows = await s.execute(top_q)
        referrer_rows = rows.all()

        _summary = {
            "period": period if period in ("today", "yesterday", "all") else "all",
            "period_invited": period_invited,
            "period_qualified": period_qualified,
            "payouts": {
                "total_count": payouts_total_count, "total_stars": int(payouts_total_stars),
                "today_count": payouts_today_count, "today_stars": int(payouts_today_stars),
            },
        }

        if not referrer_rows:
            return {**_summary, "referrers": []}

        referrer_ids = [r.referred_by_id for r in referrer_rows]

        # Дані рефереров
        referrers_data = (await s.execute(
            select(User.id, User.full_name, User.username).where(User.id.in_(referrer_ids))
        )).all()
        referrer_map = {r.id: r for r in referrers_data}

        # Зароблені зірки кожним
        earned_rows = (await s.execute(
            select(ReferralPayout.referrer_id, func.sum(ReferralPayout.amount_stars).label("stars"))
            .where(ReferralPayout.referrer_id.in_(referrer_ids))
            .group_by(ReferralPayout.referrer_id)
        )).all()
        earned_map = {r.referrer_id: int(r.stars) for r in earned_rows}

        # Кількість покупців серед запрошених кожного
        buyers_rows = (await s.execute(
            select(User.referred_by_id, func.count(func.distinct(Order.user_id)).label("buyers"))
            .join(Order, Order.user_id == User.id)
            .where(User.referred_by_id.in_(referrer_ids), Order.status == "delivered")
            .group_by(User.referred_by_id)
        )).all()
        buyers_map = {r.referred_by_id: r.buyers for r in buyers_rows}

        result = []
        for row in referrer_rows:
            rid = row.referred_by_id
            ref = referrer_map.get(rid)
            result.append({
                "id":       rid,
                "name":     (ref.full_name or ref.username or str(rid)) if ref else str(rid),
                "username": ref.username if ref else None,
                "invited":  row.invited,
                "buyers":   buyers_map.get(rid, 0),
                "earned_stars": earned_map.get(rid, 0),
            })

    return {**_summary, "referrers": result}


@app.post("/api/admin/referrals/reaudit")
async def api_admin_referrals_reaudit(admin: User = Depends(require_admin)):
    """Перерахунок зарахованих рефералів з панелі. Знімає накрутку: лишаються
    тільки ті, хто підписаний на канал + реально поповнив ≥1⭐ (не промо/бонуси)."""
    global _ref_audit_running
    if _ref_audit_running:
        raise HTTPException(status_code=409, detail="already_running")
    _ref_audit_running = True
    try:
        res = await reaudit_referrals()
    finally:
        _ref_audit_running = False
    return {"ok": True, **res}


@app.get("/api/admin/referrals/{referrer_id}/invited")
async def api_admin_referral_invited(referrer_id: int, admin: User = Depends(require_admin)):
    async with AsyncSessionLocal() as s:
        rows = (await s.execute(
            select(User.id, User.full_name, User.username, User.created_at)
            .where(User.referred_by_id == referrer_id)
            .order_by(User.created_at.desc())
        )).all()
        if not rows:
            return []

        invited_ids = [r.id for r in rows]
        buyer_rows = (await s.execute(
            select(Order.user_id).distinct()
            .where(Order.user_id.in_(invited_ids), Order.status == "delivered",
                   Order.category.in_(list(CATEGORIES.keys())))
        )).all()
        buyer_ids = {r.user_id for r in buyer_rows}

    return [
        {
            "id": r.id,
            "name": r.full_name or r.username or str(r.id),
            "username": r.username,
            "joined_at": r.created_at.isoformat(),
            "is_buyer": r.id in buyer_ids,
        }
        for r in rows
    ]


@app.get("/api/admin/bio-promo")
async def api_admin_bio_promo_list(
    page: int = 1, limit: int = 30,
    admin: User = Depends(require_admin),
):
    from math import ceil
    offset = (page - 1) * limit
    async with AsyncSessionLocal() as s:
        total = await s.scalar(select(func.count(BioPromo.user_id))) or 0
        rows = (await s.execute(
            select(BioPromo, User.full_name, User.username)
            .join(User, User.id == BioPromo.user_id)
            .order_by(BioPromo.joined_at.desc())
            .offset(offset).limit(limit)
        )).all()
    items = []
    for promo, full_name, username in rows:
        items.append({
            "user_id":         promo.user_id,
            "name":            full_name or str(promo.user_id),
            "username":        username,
            "is_active":       promo.is_active,
            "reward_tier":     promo.reward_tier,
            "total_rewarded":  promo.total_rewarded,
            "joined_at":       promo.joined_at.isoformat() if promo.joined_at else None,
            "last_check_at":   promo.last_check_at.isoformat() if promo.last_check_at else None,
            "last_rewarded_at":promo.last_rewarded_at.isoformat() if promo.last_rewarded_at else None,
            "name_active":     promo.name_active,
            "name_total_rewarded": promo.name_total_rewarded,
        })
    return {"items": items, "total": total, "page": page, "pages": max(1, ceil(total / limit))}


class BioPromoSetBody(BaseModel):
    query: str        # user_id або @username
    tier: int         # 0 = вимкнути, 1 = +1⭐, 2 = +2⭐


@app.post("/api/admin/bio-promo/set")
async def api_admin_bio_promo_set(body: BioPromoSetBody, admin: User = Depends(require_admin)):
    q = (body.query or "").strip().lstrip("@")
    tier = int(body.tier)
    if tier not in (0, 1, 2):
        raise HTTPException(400, "bad_tier")
    if not q:
        raise HTTPException(400, "empty_query")
    async with AsyncSessionLocal() as s:
        async with s.begin():
            if q.isdigit():
                user = await s.get(User, int(q))
            else:
                user = (await s.execute(select(User).where(User.username == q).limit(1))).scalar_one_or_none()
            if not user:
                raise HTTPException(404, "user_not_found")
            promo = await s.get(BioPromo, user.id)
            if not promo:
                promo = BioPromo(user_id=user.id, is_active=tier > 0, reward_tier=max(1, tier))
                s.add(promo)
            promo.is_active = tier > 0
            if tier > 0:
                promo.reward_tier = tier
            uname = user.username
            uid = user.id
    return {"ok": True, "user_id": uid, "username": uname, "is_active": tier > 0, "reward_tier": tier if tier > 0 else 0}


@app.post("/api/admin/reset-stats")
async def api_admin_reset_stats(admin: User = Depends(require_admin)):
    from sqlalchemy import delete
    async with AsyncSessionLocal() as s:
        async with s.begin():
            await s.execute(delete(TopUp))
            await s.execute(delete(Order))
            await s.execute(
                    __import__('sqlalchemy').text(
                        "UPDATE users SET balance_stars = 0, balance_usd = 0"
                    )
                )
    return {"ok": True}


import uuid as _uuid
import random as _random

_game_sessions: dict[str, dict] = {}

class GameStartRequest(BaseModel):
    bet: int = 10  # Stars to stake

class GameFinishRequest(BaseModel):
    token: str
    score: int

# Multiplier tiers: (min_score, multiplier_x10) — x10 to avoid floats
GAME_TIERS = [(2000, 50), (1000, 30), (500, 20), (200, 15)]  # descending

# ---------------------------------------------------------------------------
# House edge: ~75 % RTP (25 % margin).
# At game start the server secretly draws a max achievable score for this
# session.  The client plays a real game but effective_score = min(client, cap).
# Distribution:
#   65 % → cap 0–150   (below all tiers  → guaranteed loss)
#   17.5 % → cap 200–480  (1.5 × tier)
#   8.75 % → cap 500–950  (2 ×  tier)
#   5.25 % → cap 1000–1900 (3 ×  tier)
#   3.5  % → cap 2000–4500 (5 ×  tier)
# Expected payout = 0.175×1.5 + 0.0875×2 + 0.0525×3 + 0.035×5 ≈ 0.75
# ---------------------------------------------------------------------------
def _house_cap() -> int:
    r = _random.random()
    if r < 0.65:
        return _random.randint(0, 150)
    r -= 0.65
    if r < 0.175:
        return _random.randint(200, 480)
    r -= 0.175
    if r < 0.0875:
        return _random.randint(500, 950)
    r -= 0.0875
    if r < 0.0525:
        return _random.randint(1000, 1900)
    return _random.randint(2000, 4500)

@app.get("/api/game/status")
async def api_game_status(user: User = Depends(get_current_user)):
    from datetime import date as _date
    from lemur_shop.db.models import GamePlay
    async with AsyncSessionLocal() as s:
        free_today = await s.scalar(
            select(func.count(GamePlay.id))
            .where(GamePlay.user_id == user.id)
            .where(GamePlay.is_free == True)
            .where(func.date(GamePlay.created_at) == _date.today())
        ) or 0
    return {
        "can_play_free": free_today == 0,
        "min_bet": 10,
        "balance_stars": user.balance_stars,
    }

@app.post("/api/game/start")
async def api_game_start(body: GameStartRequest, user: User = Depends(get_current_user)):
    from datetime import date as _date
    from lemur_shop.db.models import GamePlay
    bet = max(10, min(body.bet, user.balance_stars))

    async with AsyncSessionLocal() as s:
        free_today = await s.scalar(
            select(func.count(GamePlay.id))
            .where(GamePlay.user_id == user.id)
            .where(GamePlay.is_free == True)
            .where(func.date(GamePlay.created_at) == _date.today())
        ) or 0

    is_free = free_today == 0
    # Always deduct bet upfront; free play uses 10 Stars as stake
    actual_bet = 10 if is_free else bet
    async with AsyncSessionLocal() as s:
        async with s.begin():
            u = await s.get(User, user.id)
            if not u or u.balance_stars < actual_bet:
                raise HTTPException(402, "insufficient_balance")
            u.balance_stars -= actual_bet

    token = str(_uuid.uuid4())
    _game_sessions[token] = {
        "user_id": user.id,
        "is_free": is_free,
        "bet": actual_bet,
        "created_at": datetime.now(timezone.utc),
        "cap": _house_cap(),  # server-predetermined max effective score
    }
    return {"token": token, "is_free": is_free, "bet": actual_bet}

@app.post("/api/game/finish")
async def api_game_finish(body: GameFinishRequest, user: User = Depends(get_current_user)):
    from lemur_shop.db.models import GamePlay
    session = _game_sessions.pop(body.token, None)
    if not session or session["user_id"] != user.id:
        raise HTTPException(400, "Invalid session")
    elapsed = (datetime.now(timezone.utc) - session["created_at"]).total_seconds()
    if elapsed > 600:
        raise HTTPException(400, "Session expired")

    # Cap client score: anti-cheat (5000 hard limit) + house edge cap
    raw_score = max(0, min(int(body.score), 5000))
    score = min(raw_score, session["cap"])  # house determines max outcome
    bet = session["bet"]

    # Determine multiplier (x10 internally)
    mult_x10 = 0
    for min_score, m in GAME_TIERS:
        if score >= min_score:
            mult_x10 = m
            break

    stars_won = round(bet * mult_x10 / 10) if mult_x10 else 0
    net = stars_won - bet  # can be negative (lost bet) or positive

    async with AsyncSessionLocal() as s:
        async with s.begin():
            u = await s.get(User, user.id)
            u.balance_stars = u.balance_stars + stars_won
            new_balance = u.balance_stars
            s.add(GamePlay(
                user_id=user.id,
                score=score,
                stars_earned=stars_won,
                is_free=session["is_free"],
            ))

    return {
        "score": score,
        "bet": bet,
        "multiplier": mult_x10 / 10,
        "stars_won": stars_won,
        "net": net,
        "new_balance": new_balance,
    }


# ---------------------------------------------------------------------------
# Wheel of Fortune — real multiplayer lobby
#
# Players choose stake (10/25/50/100) + room size (2/5/10).
# Everyone pays same stake. Winner takes 75 % of pool; house keeps 25 %.
# Rooms auto-fill with bots after ROOM_TIMEOUT seconds.
# ---------------------------------------------------------------------------

from sqlalchemy import text as _text
from lemur_shop.db.models import WheelRoom, WheelParticipant

WHEEL_CUT    = 0.25          # house keeps 25 %
ROOM_TIMEOUT = 90            # seconds before bots fill remaining slots
VALID_STAKES = {10, 25, 50, 100}
VALID_SIZES  = {2, 5, 10}
_WLOCK       = asyncio.Lock()

_BOT_NAMES = [
    'Олексій','Марія','Дмитро','Катя','Іван','Аня','Микола','Настя',
    'Вова','Юля','Сашко','Оля','Петро','Таня','Сергій','Ліза',
    'Артем','Віка','Богдан','Соня','Андрій','Даша','Павло','Ірина',
]
_BOT_FLAGS = ['🇺🇦','🇺🇦','🇺🇦','🇷🇺','🇵🇱','🇩🇪','🇧🇾','🇰🇿']


async def _spin_room(room_id: int) -> None:
    """Select winner, credit payout, mark room done. Must be called under _WLOCK."""
    async with AsyncSessionLocal() as s:
        async with s.begin():
            room = await s.get(WheelRoom, room_id)
            if not room or room.status != 'waiting':
                return
            parts = (await s.execute(
                select(WheelParticipant).where(WheelParticipant.room_id == room_id)
            )).scalars().all()
            if not parts:
                room.status = 'done'
                return
            winner = _random.choice(parts)
            payout = round(room.stake * room.max_players * (1 - WHEEL_CUT))
            room.status         = 'done'
            room.winner_user_id = winner.user_id
            room.winner_name    = winner.name
            room.payout         = payout
            if winner.user_id:
                u = await s.get(User, winner.user_id)
                if u:
                    u.balance_stars += payout


async def _wheel_bot_filler() -> None:
    """Background task: fill stale rooms with bots every 15 s."""
    while True:
        await asyncio.sleep(15)
        try:
            cutoff = datetime.now(timezone.utc).replace(tzinfo=None)
            from datetime import timedelta
            cutoff -= timedelta(seconds=ROOM_TIMEOUT)
            async with AsyncSessionLocal() as s:
                stale = (await s.execute(
                    select(WheelRoom)
                    .where(WheelRoom.status == 'waiting')
                    .where(WheelRoom.created_at < cutoff)
                )).scalars().all()
                stale_ids = [r.id for r in stale]

            for rid in stale_ids:
                async with _WLOCK:
                    async with AsyncSessionLocal() as s:
                        room = await s.get(WheelRoom, rid)
                        if not room or room.status != 'waiting':
                            continue
                        count = (await s.scalar(
                            select(func.count(WheelParticipant.id))
                            .where(WheelParticipant.room_id == rid)
                        )) or 0
                        needed = room.max_players - count
                        if needed > 0:
                            async with s.begin():
                                for _ in range(needed):
                                    flag = _random.choice(_BOT_FLAGS)
                                    name = f"{flag} {_random.choice(_BOT_NAMES)}"
                                    s.add(WheelParticipant(
                                        room_id=rid, user_id=None,
                                        name=name, is_bot=True,
                                    ))
                    await _spin_room(rid)
        except Exception as e:
            log.warning("wheel bot filler: %s", e)


class WheelJoinRequest(BaseModel):
    stake: int
    max_players: int


def _room_view(room: WheelRoom, parts: list, my_user_id: int) -> dict:
    return {
        "id":          room.id,
        "stake":       room.stake,
        "max_players": room.max_players,
        "status":      room.status,
        "participants": [
            {"name": p.name, "is_you": p.user_id == my_user_id, "is_bot": p.is_bot}
            for p in parts
        ],
        "winner_name":  room.winner_name,
        "winner_is_you": room.winner_user_id == my_user_id if room.winner_user_id else False,
        "payout":      room.payout,
    }


@app.get("/api/wheel/lobby")
async def api_wheel_lobby(user: User = Depends(get_current_user)):
    """Return waiting count per (stake, max_players) combination."""
    async with AsyncSessionLocal() as s:
        rows = (await s.execute(
            select(
                WheelRoom.stake,
                WheelRoom.max_players,
                func.count(WheelParticipant.id).label("cnt"),
            )
            .outerjoin(WheelParticipant, WheelParticipant.room_id == WheelRoom.id)
            .where(WheelRoom.status == 'waiting')
            .group_by(WheelRoom.id, WheelRoom.stake, WheelRoom.max_players)
            .order_by(WheelRoom.stake, WheelRoom.max_players)
        )).all()

    # Best open room per (stake, size)
    best: dict[tuple, dict] = {}
    for stake, max_p, cnt in rows:
        key = (stake, max_p)
        if key not in best or cnt > best[key]["waiting"]:
            best[key] = {"waiting": int(cnt)}
    return [
        {"stake": k[0], "max_players": k[1], "waiting": v["waiting"]}
        for k, v in best.items()
    ]


@app.post("/api/wheel/join")
async def api_wheel_join(body: WheelJoinRequest, user: User = Depends(get_current_user)):
    if body.stake not in VALID_STAKES:
        raise HTTPException(400, "invalid_stake")
    if body.max_players not in VALID_SIZES:
        raise HTTPException(400, "invalid_size")

    async with _WLOCK:
        # Check user not already in an active room
        async with AsyncSessionLocal() as s:
            existing = await s.scalar(
                select(WheelParticipant.room_id)
                .join(WheelRoom, WheelRoom.id == WheelParticipant.room_id)
                .where(WheelParticipant.user_id == user.id)
                .where(WheelRoom.status == 'waiting')
            )
        if existing:
            raise HTTPException(409, "already_in_room")

        # Deduct stake
        async with AsyncSessionLocal() as s:
            async with s.begin():
                u = await s.get(User, user.id)
                if not u or u.balance_stars < body.stake:
                    raise HTTPException(402, "insufficient_balance")
                u.balance_stars -= body.stake
                display_name = (u.username and f"@{u.username}") or u.full_name or "Гравець"

        # Find open room or create one
        async with AsyncSessionLocal() as s:
            room_row = await s.scalar(
                select(WheelRoom)
                .where(WheelRoom.status == 'waiting')
                .where(WheelRoom.stake == body.stake)
                .where(WheelRoom.max_players == body.max_players)
                .order_by(WheelRoom.created_at)
            )
            if room_row:
                room_id = room_row.id
            else:
                async with s.begin():
                    new_room = WheelRoom(stake=body.stake, max_players=body.max_players)
                    s.add(new_room)
                    await s.flush()
                    room_id = new_room.id

        # Add participant
        async with AsyncSessionLocal() as s:
            async with s.begin():
                s.add(WheelParticipant(
                    room_id=room_id, user_id=user.id,
                    name=display_name, is_bot=False,
                ))

        # Check if room is now full
        async with AsyncSessionLocal() as s:
            count = (await s.scalar(
                select(func.count(WheelParticipant.id))
                .where(WheelParticipant.room_id == room_id)
            )) or 0

        if count >= body.max_players:
            await _spin_room(room_id)

    return {"room_id": room_id}


@app.get("/api/wheel/room/{room_id}")
async def api_wheel_room(room_id: int, user: User = Depends(get_current_user)):
    async with AsyncSessionLocal() as s:
        room = await s.get(WheelRoom, room_id)
        if not room:
            raise HTTPException(404, "room_not_found")
        parts = (await s.execute(
            select(WheelParticipant)
            .where(WheelParticipant.room_id == room_id)
            .order_by(WheelParticipant.joined_at)
        )).scalars().all()
    new_balance = user.balance_stars
    return {**_room_view(room, parts, user.id), "new_balance": new_balance}



@app.get("/api/bio-promo/status")
async def bio_promo_status(user: User = Depends(get_current_user)):
    async with AsyncSessionLocal() as s:
        promo = await s.get(BioPromo, user.id)
        purchases = await _tg_purchase_count(user.id, s)
    gate = {
        "purchases": purchases,
        "name_eligible": purchases >= PROMO_NAME_MIN_PURCHASES, "name_needed": PROMO_NAME_MIN_PURCHASES,
        "bio_eligible":  purchases >= PROMO_BIO_MIN_PURCHASES,  "bio_needed":  PROMO_BIO_MIN_PURCHASES,
    }
    if not promo:
        return {"joined": False, "is_active": False, "reward_tier": 0, "total_rewarded": 0,
                "hours_until_next": None, "name_active": False, "name_total_rewarded": 0,
                "name_hours_until_next": None, **gate}
    return {
        "joined": True,
        "is_active": promo.is_active,
        "reward_tier": promo.reward_tier,
        "total_rewarded": promo.total_rewarded,
        "last_rewarded_at": promo.last_rewarded_at.isoformat() if promo.last_rewarded_at else None,
        "hours_until_next": _hours_until_midnight() if promo.is_active else None,
        "name_active": promo.name_active,
        "name_total_rewarded": promo.name_total_rewarded,
        "name_hours_until_next": _hours_until_midnight() if promo.name_active else None,
        **gate,
    }


class BioPromoCheckBody(BaseModel):
    kind: str = "bio"   # 'bio' | 'name'


@app.post("/api/bio-promo/check")
async def bio_promo_check(body: BioPromoCheckBody | None = None, user: User = Depends(get_current_user)):
    """User-triggered check. kind='bio' — фраза в описі; kind='name' — @LEMUR_SHOP у прізвищі (+2⭐)."""
    from sqlalchemy import select as _sel
    now = datetime.utcnow()
    kind = (body.kind if body else "bio") or "bio"

    purchases = await _tg_purchase_count(user.id)

    if kind == "name":
        eligible = purchases >= PROMO_NAME_MIN_PURCHASES
        has_name = await _check_name(user.id)
        rewarded = False
        async with AsyncSessionLocal() as s:
            async with s.begin():
                promo = (await s.execute(
                    _sel(BioPromo).where(BioPromo.user_id == user.id).with_for_update()
                )).scalar_one_or_none()
                if not promo:
                    promo = BioPromo(user_id=user.id)
                    s.add(promo)
                promo.name_active = has_name
                promo.name_last_check_at = now
                # Нараховуємо лише якщо відкрито покупками + є @LEMUR_SHOP + вікно 24г
                can_reward = eligible and has_name and (
                    promo.name_last_rewarded_at is None
                    or (now - promo.name_last_rewarded_at).total_seconds() >= 86400
                )
                if can_reward:
                    u = await s.get(User, user.id, with_for_update=True)
                    if u and not u.is_banned:
                        u.balance_stars += 1
                        u.balance_usd += Decimal(str(settings.STAR_DISPLAY_USD))
                        promo.name_last_rewarded_at = now
                        promo.name_total_rewarded += 1
                        rewarded = True
        return {
            "joined": True, "kind": "name",
            "is_active": has_name,
            "eligible": eligible, "purchases": purchases, "needed": PROMO_NAME_MIN_PURCHASES,
            "rewarded": rewarded,
            "stars_rewarded": 1 if rewarded else 0,
            "total_rewarded": promo.name_total_rewarded,
            "hours_until_next": _hours_until_midnight() if (has_name and eligible) else None,
        }

    # kind == "bio"
    eligible = purchases >= PROMO_BIO_MIN_PURCHASES
    has_bio, tier = await _check_bio_tier(user.id)  # outside transaction
    rewarded = False
    async with AsyncSessionLocal() as s:
        async with s.begin():
            promo = (await s.execute(
                _sel(BioPromo).where(BioPromo.user_id == user.id).with_for_update()
            )).scalar_one_or_none()
            if not promo:
                promo = BioPromo(user_id=user.id)
                s.add(promo)

            promo.is_active = has_bio
            promo.reward_tier = tier
            promo.last_check_at = now

            can_reward = eligible and has_bio and (
                promo.last_rewarded_at is None
                or (now - promo.last_rewarded_at).total_seconds() >= 86400
            )
            if can_reward:
                u = await s.get(User, user.id, with_for_update=True)
                if u and not u.is_banned:
                    u.balance_stars += 1
                    u.balance_usd += Decimal(str(settings.STAR_DISPLAY_USD))
                    promo.last_rewarded_at = now
                    promo.total_rewarded += 1
                    rewarded = True

    return {
        "joined": True, "kind": "bio",
        "is_active": has_bio,
        "reward_tier": tier,
        "eligible": eligible, "purchases": purchases, "needed": PROMO_BIO_MIN_PURCHASES,
        "rewarded": rewarded,
        "stars_rewarded": 1 if rewarded else 0,
        "total_rewarded": promo.total_rewarded,
        "hours_until_next": _hours_until_midnight() if (has_bio and eligible) else None,
    }


@app.get("/api/smm/services")
async def api_smm_services(user: User = Depends(get_current_user)):
    from lemur_shop.services.smm import SMM_SERVICES
    return [{"key": k, **v} for k, v in SMM_SERVICES.items()]


class SmmOrderRequest(BaseModel):
    service_key: str
    link: str
    quantity: int


BLOCKED_SMM_CHANNELS = {"lemur_shop", "LEMUR_SHOP"}


def _smm_link_bad(link: str, require_post: bool) -> str | None:
    """Серверна перевірка посилання: відкритий канал з @юзернеймом.
    require_post=True (перегляди/реакції) → потрібне посилання на ПОСТ (…/<число>).
    Приватні (t.me/c/…) та інвайти (t.me/+…, /joinchat/…) — заборонені.
    Повертає код помилки або None."""
    s = (link or "").strip()
    m = _re.match(r'^(?:https?://)?(?:t\.me|telegram\.me)/(.+)$', s, _re.I)
    if not m:
        return "invalid_link"
    path = _re.sub(r'[?#].*$', '', m.group(1)).rstrip('/')
    parts = path.split('/')
    first = (parts[0] or '').lower()
    if first == 'c' or first.startswith('+') or first == 'joinchat':
        return "private_channel"
    if not _re.match(r'^[A-Za-z][A-Za-z0-9_]{3,}$', parts[0] or ''):
        return "invalid_link"
    if require_post and (len(parts) < 2 or not parts[1].isdigit()):
        return "need_post_link"
    return None


@app.post("/api/smm/order")
async def api_smm_order(body: SmmOrderRequest, user: User = Depends(get_current_user)):
    from lemur_shop.services.smm import SMM_SERVICES, SmmApiError, place_order, normalize_tg_link
    svc = SMM_SERVICES.get(body.service_key)
    if not svc:
        raise HTTPException(400, "Unknown service")
    if body.quantity < svc["min"] or body.quantity > svc["max"]:
        raise HTTPException(400, f"Quantity must be {svc['min']}–{svc['max']}")

    # Блокуємо накрутку на власний канал магазину
    # Посилання може бути t.me/LEMUR_SHOP або t.me/LEMUR_SHOP/123 (пост)
    link_lower = body.link.lower()
    if any(c.lower() in link_lower for c in BLOCKED_SMM_CHANNELS):
        raise HTTPException(400, "blocked_channel")

    # Перевірка типу посилання: перегляди/реакції → пост; підписники → канал.
    _require_post = body.service_key == "tg_views" or body.service_key.startswith("tg_react")
    _bad = _smm_link_bad(body.link, _require_post)
    if _bad:
        raise HTTPException(400, _bad)

    price_stars = max(1, round(body.quantity / 100 * svc["price_per_100_stars"]))
    # Швидка попередня перевірка (до зовнішнього API-виклику)
    if user.balance_stars < price_stars:
        raise HTTPException(402, "insufficient_balance")

    try:
        order_id = await place_order(svc["service_id"], body.link, body.quantity, svc.get("api_type", "link"))
    except SmmApiError as e:
        log.error("smmway error for user=%s service=%s link=%r qty=%d: %s",
                  user.id, body.service_key, body.link, body.quantity, e)
        raise HTTPException(502, str(e))

    from lemur_shop.services.smm import smm_cost_usd
    price_usd_val = Decimal(str(round(price_stars * settings.STAR_DISPLAY_USD, 4)))
    cost_usd_val  = Decimal(str(smm_cost_usd(body.service_key, body.quantity)))
    async with AsyncSessionLocal() as s:
        async with s.begin():
            u = await s.get(User, user.id, with_for_update=True)
            # Повторна перевірка всередині транзакції (захист від race condition)
            if u.balance_stars < price_stars:
                raise HTTPException(402, "insufficient_balance")
            bal_before = u.balance_stars
            u.balance_stars = u.balance_stars - price_stars
            u.balance_usd   = max(Decimal(0), u.balance_usd - price_usd_val)
            smm_order_rec = Order(
                user_id=user.id,
                product_id=0,
                price_usd=price_usd_val,
                cost_usd=cost_usd_val,
                category=body.service_key,
                status="delivered",
                delivered_data=str(order_id),
                smm_quantity=body.quantity,
            )
            s.add(smm_order_rec)

    log.info("SMM order #%s: user=%s service=%s qty=%d stars=-%d balance %s→%s",
             order_id, user.id, body.service_key, body.quantity, price_stars, bal_before, u.balance_stars)

    # ── Admin notification ──────────────────────────────────────────────────
    if _bot and settings.ADMIN_IDS:
        uname = f"@{user.username}" if user.username else f"ID:{user.id}"
        svc_flag = svc.get("flag", "🔥")
        svc_name = svc.get("title", body.service_key)
        stars_usd = price_stars * 0.013
        txt = (
            f"📊 <b>SMM замовлення!</b>\n\n"
            f"👤 {uname} (<code>{user.id}</code>)\n"
            f"{svc_flag} {svc_name}\n"
            f"🔢 Кількість: <b>{body.quantity}</b>\n"
            f"🔗 Посилання: <code>{body.link}</code>\n"
            f"💫 Списано: <b>⭐{price_stars}</b> (~${stars_usd:.2f})\n"
            f"🆔 smmway order: <code>{order_id}</code>"
        )
        for admin_id in settings.ADMIN_IDS:
            try:
                await _bot.send_message(admin_id, txt, parse_mode="HTML")
            except Exception:
                pass

    # ── Публічний пост у канал-вітрину (без посилання на канал клієнта) ──────
    if _bot and settings.SELL_CHANNEL_USERNAME:
        try:
            _buyer = f"@{user.username}" if user.username else (user.full_name or "Покупатель")
            _svc_flag = svc.get("flag", "🚀")
            _svc_name = svc.get("title", body.service_key)
            sell_txt = (
                f"🚀 <b>Новая накрутка!</b>\n\n"
                f"👤 {_buyer}\n"
                f"{_svc_flag} <b>{_svc_name}</b>\n"
                f"🔢 Количество: <b>{body.quantity}</b>\n"
                f"💫 Сумма: <b>⭐{price_stars}</b>\n\n"
                f"@{_BOT_USERNAME}"
            )
            await _bot.send_message(settings.SELL_CHANNEL_USERNAME, sell_txt, parse_mode="HTML")
        except Exception as e:
            log.warning("Sell-channel SMM post failed: %s", e)

    # ── User notification ───────────────────────────────────────────────────
    if _bot:
        lang = getattr(user, "lang", "ru")
        svc_flag = svc.get("flag", "🔥")
        if lang == "ua":
            user_txt = (
                f"{svc_flag} <b>Замовлення прийнято!</b>\n\n"
                f"🔢 Кількість: <b>{body.quantity}</b>\n"
                f"💫 Списано: <b>⭐{price_stars}</b>\n"
                f"🆔 Замовлення: <code>#{order_id}</code>\n\n"
                f"⏳ Виконання розпочнеться найближчим часом."
            )
        elif lang == "en":
            user_txt = (
                f"{svc_flag} <b>Order accepted!</b>\n\n"
                f"🔢 Quantity: <b>{body.quantity}</b>\n"
                f"💫 Charged: <b>⭐{price_stars}</b>\n"
                f"🆔 Order: <code>#{order_id}</code>\n\n"
                f"⏳ Fulfillment will start shortly."
            )
        else:
            user_txt = (
                f"{svc_flag} <b>Заказ принят!</b>\n\n"
                f"🔢 Количество: <b>{body.quantity}</b>\n"
                f"💫 Списано: <b>⭐{price_stars}</b>\n"
                f"🆔 Заказ: <code>#{order_id}</code>\n\n"
                f"⏳ Выполнение начнётся в ближайшее время."
            )
        try:
            await _bot.send_message(user.id, user_txt, parse_mode="HTML")
        except Exception:
            pass

    return {"order_id": order_id, "stars_spent": price_stars}


@app.get("/api/smm/status/{order_id}")
async def api_smm_status(order_id: int, user: User = Depends(get_current_user)):
    from lemur_shop.services.smm import get_order_status, SmmApiError
    try:
        return await get_order_status(order_id)
    except SmmApiError as e:
        raise HTTPException(502, str(e))


# ─── NFT Username Rentals ────────────────────────────────────────────────────

@app.get("/api/nft/list")
async def api_nft_list(search: str = "", user: User = Depends(get_current_user)):
    now = datetime.utcnow()
    async with AsyncSessionLocal() as s:
        q = select(NftUsername).where(NftUsername.is_available == True)
        if search.strip():
            term = f"%{search.strip()}%"
            from sqlalchemy import or_
            q = q.where(or_(NftUsername.username.ilike(term), NftUsername.description.ilike(term)))
        rows = (await s.execute(q.order_by(NftUsername.id.asc()))).scalars().all()

        result = []
        for nft in rows:
            rental = (await s.execute(
                select(NftRental)
                .where(NftRental.nft_id == nft.id, NftRental.status == "active", NftRental.expires_at > now)
                .limit(1)
            )).scalar_one_or_none()
            result.append({
                "id": nft.id,
                "username": nft.username,
                "description": nft.description,
                "price_stars": nft.price_stars,
                "duration_days": nft.duration_days,
                "is_available": nft.is_available,
                "currently_rented": rental is not None,
                "expires_at": rental.expires_at.isoformat() if rental else None,
            })
    return result


class NftBuyRequest(BaseModel):
    nft_id: int


@app.post("/api/nft/buy")
async def api_nft_buy(body: NftBuyRequest, user: User = Depends(get_current_user)):
    now = datetime.utcnow()
    async with AsyncSessionLocal() as s:
        async with s.begin():
            nft = await s.get(NftUsername, body.nft_id, with_for_update=True)
            if not nft or not nft.is_available:
                raise HTTPException(404, "nft_not_found")

            # Check if currently rented
            rental_check = (await s.execute(
                select(NftRental)
                .where(NftRental.nft_id == nft.id, NftRental.status == "active", NftRental.expires_at > now)
                .limit(1)
            )).scalar_one_or_none()
            if rental_check:
                raise HTTPException(409, "currently_rented")

            # Check balance
            u = await s.get(User, user.id, with_for_update=True)
            if u.balance_stars < nft.price_stars:
                raise HTTPException(400, "insufficient_balance")

            u.balance_stars -= nft.price_stars
            price_usd = Decimal(str(round(nft.price_stars * settings.STAR_DISPLAY_USD, 6)))

            order = Order(
                user_id=u.id,
                product_id=0,
                price_usd=price_usd,
                cost_usd=Decimal("0"),
                category="nft_rental",
                status="delivered",
                delivered_data=f"@{nft.username}",
                smm_quantity=0,
            )
            s.add(order)
            await s.flush()

            expires_at = now + timedelta(days=nft.duration_days)
            rental = NftRental(
                nft_id=nft.id,
                user_id=u.id,
                order_id=order.id,
                started_at=now,
                expires_at=expires_at,
                status="active",
            )
            s.add(rental)
            order_id = order.id

    # Notify admin
    if _bot and settings.ADMIN_IDS:
        uname = f"@{user.username}" if user.username else f"ID:{user.id}"
        txt = (
            f"🔤 <b>NFT Username оренда!</b>\n\n"
            f"👤 {uname} (<code>{user.id}</code>)\n"
            f"📛 Юзернейм: <b>@{nft.username}</b>\n"
            f"⏳ Тривалість: <b>{nft.duration_days} днів</b>\n"
            f"📅 Закінчується: <b>{expires_at.strftime('%d.%m.%Y')}</b>\n"
            f"💫 Оплачено: <b>⭐{nft.price_stars}</b>\n"
            f"🆔 Замовлення: <code>#{order_id}</code>"
        )
        for admin_id in settings.ADMIN_IDS:
            try:
                await _bot.send_message(admin_id, txt, parse_mode="HTML")
            except Exception as e:
                log.warning("Admin NFT notify failed for %s: %s", admin_id, e)

    return {"order_id": order_id, "stars_spent": nft.price_stars, "expires_at": expires_at.isoformat()}


# ── Admin NFT endpoints ──────────────────────────────────────────────────────

@app.get("/api/admin/nft/list")
async def api_admin_nft_list(admin: User = Depends(require_admin)):
    now = datetime.utcnow()
    async with AsyncSessionLocal() as s:
        rows = (await s.execute(select(NftUsername).order_by(NftUsername.id.asc()))).scalars().all()
        result = []
        for nft in rows:
            rental = (await s.execute(
                select(NftRental)
                .where(NftRental.nft_id == nft.id, NftRental.status == "active", NftRental.expires_at > now)
                .limit(1)
            )).scalar_one_or_none()
            result.append({
                "id": nft.id,
                "username": nft.username,
                "description": nft.description,
                "price_stars": nft.price_stars,
                "duration_days": nft.duration_days,
                "is_available": nft.is_available,
                "currently_rented": rental is not None,
                "expires_at": rental.expires_at.isoformat() if rental else None,
                "added_by": nft.added_by,
                "created_at": nft.created_at.isoformat(),
            })
    return result


class NftAddRequest(BaseModel):
    username: str
    description: str = ""
    price_stars: int
    duration_days: int = 30


@app.post("/api/admin/nft/add")
async def api_admin_nft_add(body: NftAddRequest, admin: User = Depends(require_admin)):
    uname = body.username.lstrip("@").strip()
    if not uname:
        raise HTTPException(400, "invalid_username")
    async with AsyncSessionLocal() as s:
        async with s.begin():
            nft = NftUsername(
                username=uname,
                description=body.description.strip() or None,
                price_stars=body.price_stars,
                duration_days=body.duration_days,
                is_available=True,
                added_by=admin.id,
            )
            s.add(nft)
            await s.flush()
            nft_id = nft.id
    return {"ok": True, "id": nft_id}


class NftEditRequest(BaseModel):
    username: str | None = None
    description: str | None = None
    price_stars: int | None = None
    duration_days: int | None = None
    is_available: bool | None = None


@app.post("/api/admin/nft/{nft_id}/edit")
async def api_admin_nft_edit(nft_id: int, body: NftEditRequest, admin: User = Depends(require_admin)):
    async with AsyncSessionLocal() as s:
        async with s.begin():
            nft = await s.get(NftUsername, nft_id)
            if not nft:
                raise HTTPException(404, "not_found")
            if body.username is not None:
                nft.username = body.username.lstrip("@").strip()
            if body.description is not None:
                nft.description = body.description.strip() or None
            if body.price_stars is not None:
                nft.price_stars = body.price_stars
            if body.duration_days is not None:
                nft.duration_days = body.duration_days
            if body.is_available is not None:
                nft.is_available = body.is_available
    return {"ok": True}


@app.delete("/api/admin/nft/{nft_id}")
async def api_admin_nft_delete(nft_id: int, admin: User = Depends(require_admin)):
    now = datetime.utcnow()
    async with AsyncSessionLocal() as s:
        async with s.begin():
            nft = await s.get(NftUsername, nft_id)
            if not nft:
                raise HTTPException(404, "not_found")
            active = (await s.execute(
                select(NftRental)
                .where(NftRental.nft_id == nft_id, NftRental.status == "active", NftRental.expires_at > now)
                .limit(1)
            )).scalar_one_or_none()
            if active:
                raise HTTPException(409, "has_active_rental")
            await s.delete(nft)
    return {"ok": True}


@app.get("/api/admin/nft/rentals")
async def api_admin_nft_rentals(admin: User = Depends(require_admin)):
    now = datetime.utcnow()
    async with AsyncSessionLocal() as s:
        rows = (await s.execute(
            select(NftRental, NftUsername.username, User.full_name, User.username)
            .join(NftUsername, NftUsername.id == NftRental.nft_id)
            .join(User, User.id == NftRental.user_id)
            .order_by(NftRental.created_at.desc())
            .limit(50)
        )).all()
    result = []
    for rental, nft_uname, user_name, user_uname in rows:
        days_left = int((rental.expires_at - now).total_seconds() // 86400)
        result.append({
            "id": rental.id,
            "nft_id": rental.nft_id,
            "username": nft_uname,
            "user_id": rental.user_id,
            "user_name": user_name or str(rental.user_id),
            "user_username": user_uname,
            "started_at": rental.started_at.isoformat(),
            "expires_at": rental.expires_at.isoformat(),
            "status": rental.status,
            "days_left": days_left,
        })
    return result


# ─── Fortune Wheel (Pool-based) ────────────────────────────────────────────────

FORTUNE_SPIN_COST     = 100   # зірок за прокрут
FORTUNE_ADMIN_CUT_PCT = 0.20  # 20% від маржі прибутку → адміну, 80% → пул

# threshold = скільки зірок потрібно В ПУЛ щоб акк міг випасти
# = max(0, shop_stars - FORTUNE_SPIN_COST)
# MM/US/CO завжди виграють (прибуткові), DE/UA/KZ потребують пул
FORTUNE_CATS = [
    {"cat": "mm", "label": "🇲🇲 Myanmar",   "emoji": "🎁", "color": "#22c55e", "threshold": 0,   "shop_stars": 50,  "weight": 25, "seg": 0},
    {"cat": "us", "label": "🇺🇸 USA",        "emoji": "🎁", "color": "#3b82f6", "threshold": 0,   "shop_stars": 50,  "weight": 25, "seg": 1},
    {"cat": "co", "label": "🇨🇴 Colombia",   "emoji": "💫", "color": "#8b5cf6", "threshold": 0,   "shop_stars": 60,  "weight": 20, "seg": 2},
    {"cat": "de", "label": "🇩🇪 Germany",    "emoji": "💎", "color": "#f59e0b", "threshold": 50,  "shop_stars": 150, "weight": 15, "seg": 3},
    {"cat": "ua", "label": "🇺🇦 Ukraine",    "emoji": "🏆", "color": "#ef4444", "threshold": 150, "shop_stars": 250, "weight": 10, "seg": 4},
    {"cat": "kz", "label": "🇰🇿 Kazakhstan", "emoji": "🔥", "color": "#ec4899", "threshold": 150, "shop_stars": 250, "weight": 5,  "seg": 5},
]
_FORTUNE_FALLBACK = FORTUNE_CATS[0]  # мінімальний приз (MM) якщо пулу не вистачає
_FORTUNE_WEIGHTS = [c["weight"] for c in FORTUNE_CATS]


@app.get("/api/fortune/prizes")
async def api_fortune_prizes(user: User = Depends(get_current_user)):
    async with AsyncSessionLocal() as s:
        pool = await s.get(FortunePool, 1)
        pool_balance = pool.balance_stars if pool else 0
    return {
        "cats": [
            {
                "seg": c["seg"], "cat": c["cat"],
                "label": c["label"], "emoji": c["emoji"],
                "color": c["color"], "threshold": c["threshold"],
            }
            for c in FORTUNE_CATS
        ],
        "pool_balance": pool_balance,
        "spin_cost": FORTUNE_SPIN_COST,
    }


@app.get("/api/fortune/pool")
async def api_fortune_pool(user: User = Depends(get_current_user)):
    async with AsyncSessionLocal() as s:
        pool = await s.get(FortunePool, 1)
        if not pool:
            return {"balance_stars": 0, "total_spins": 0, "total_admin_profit_stars": 0,
                    "total_prizes_count": 0, "total_prizes_stars": 0}
        return {
            "balance_stars": pool.balance_stars,
            "total_spins": pool.total_spins,
            "total_admin_profit_stars": pool.total_admin_profit_stars,
            "total_prizes_count": pool.total_prizes_count,
            "total_prizes_stars": pool.total_prizes_stars,
        }


@app.get("/api/fortune/recent")
async def api_fortune_recent(user: User = Depends(get_current_user)):
    async with AsyncSessionLocal() as s:
        rows = (await s.execute(
            select(FortuneSpin.prize_label, FortuneSpin.created_at, User.full_name, User.username)
            .join(User, User.id == FortuneSpin.user_id)
            .where(FortuneSpin.prize_type == "account", FortuneSpin.claim_type.in_(["account", "stars"]))
            .order_by(FortuneSpin.created_at.desc())
            .limit(20)
        )).all()
    result = []
    for label, created_at, name, uname in rows:
        display = f"@{uname}" if uname else (name or "Гравець")[:12]
        result.append({
            "user_display": display,
            "prize_label": label,
            "created_at": created_at.isoformat() if created_at else None,
        })
    return result


@app.post("/api/fortune/spin")
async def api_fortune_spin(user: User = Depends(get_current_user)):
    import random as _rnd
    pool_balance_after = 0
    spin_id: int | None = None
    new_balance = 0
    admin_profit_this_spin = 0
    pick: dict | None = None

    async with AsyncSessionLocal() as s:
        async with s.begin():
            u = await s.get(User, user.id, with_for_update=True)
            if u.balance_stars < FORTUNE_SPIN_COST:
                raise HTTPException(402, "insufficient_balance")

            pool = await s.get(FortunePool, 1, with_for_update=True)
            if not pool:
                pool = FortunePool(id=1, balance_stars=0, total_spins=0,
                                   total_admin_profit_stars=0, total_prizes_count=0, total_prizes_stars=0)
                s.add(pool)
                await s.flush()

            u.balance_stars -= FORTUNE_SPIN_COST
            u.balance_usd = max(Decimal(0), u.balance_usd - Decimal(str(round(FORTUNE_SPIN_COST * settings.STAR_DISPLAY_USD, 4))))
            pool.total_spins += 1

            # Рулетка тільки з тих категорій, для яких пул достатній
            eligible = [c for c in FORTUNE_CATS if pool.balance_stars >= c["threshold"]]
            pick = _rnd.choices(eligible, weights=[c["weight"] for c in eligible], k=1)[0]

            shop_stars = pick["shop_stars"]
            margin = FORTUNE_SPIN_COST - shop_stars

            if margin > 0:
                admin_profit_this_spin = int(margin * FORTUNE_ADMIN_CUT_PCT)
                pool.balance_stars += margin - admin_profit_this_spin
                pool.total_admin_profit_stars += admin_profit_this_spin
            else:
                pool.balance_stars += margin  # дорогий акк — пул покриває різницю

            pool.total_prizes_count += 1
            pool.total_prizes_stars += shop_stars

            spin = FortuneSpin(
                user_id=user.id,
                prize_type="account",
                prize_stars=None,
                prize_category=pick["cat"],
                prize_stars_equiv=shop_stars,
                prize_label=pick["label"],
                prize_segment=pick["seg"],
                claim_type="pending",
            )
            s.add(spin)
            await s.flush()
            spin_id = spin.id
            pool_balance_after = pool.balance_stars
            new_balance = u.balance_stars

    stars_option = int(pick["shop_stars"] * 0.90)
    log.info("FORTUNE: user=%s spin=%s cat=%s pool=%s admin=%s",
             user.id, spin_id, pick["cat"], pool_balance_after, admin_profit_this_spin)

    # Сповіщення адміну
    if _bot and settings.ADMIN_IDS:
        uname_s = f"@{user.username}" if user.username else f"ID:{user.id}"
        notify_txt = (
            f"🎲 <b>Кейс — виграш (очікує вибір)</b>\n\n"
            f"👤 {uname_s} (<code>{user.id}</code>)\n"
            f"🏆 Приз: <b>{pick['label']}</b>\n"
            f"💰 Адм. прибуток: +⭐{admin_profit_this_spin}\n"
            f"🏦 Пул: ⭐{pool_balance_after}"
        )
        for aid in settings.ADMIN_IDS:
            try:
                await _bot.send_message(aid, notify_txt, parse_mode="HTML")
            except Exception:
                pass

    return {
        "spin_id":        spin_id,
        "won":            True,
        "prize_cat":      pick["cat"],
        "prize_seg":      pick["seg"],
        "prize_label":    pick["label"],
        "prize_emoji":    pick["emoji"],
        "prize_color":    pick["color"],
        "phone":          None,
        "order_id":       None,
        "pool_balance":   pool_balance_after,
        "pool_threshold": pick["threshold"],
        "was_downgraded": False,
        "rolled_label":   None,
        "new_balance":    new_balance,
        "stars_option":   stars_option,
    }


class FortuneClaim(BaseModel):
    spin_id: int
    choice: str  # "account" | "stars"


@app.post("/api/fortune/claim")
async def api_fortune_claim(body: FortuneClaim, user: User = Depends(get_current_user)):
    phone: str | None = None
    order_id: int | None = None
    stars_awarded: int | None = None

    async with AsyncSessionLocal() as s:
        async with s.begin():
            sp = await s.get(FortuneSpin, body.spin_id, with_for_update=True)
            if not sp or sp.user_id != user.id:
                raise HTTPException(404, "spin_not_found")
            if sp.claim_type != "pending":
                raise HTTPException(409, "already_claimed")
            if not sp.prize_category or not sp.prize_stars_equiv:
                raise HTTPException(400, "no_prize")

            if body.choice == "stars":
                _fc = next((c for c in FORTUNE_CATS if c["cat"] == sp.prize_category), None)
                _shop_stars = _fc["shop_stars"] if _fc else sp.prize_stars_equiv
                stars_awarded = int(_shop_stars * 0.90)
                u = await s.get(User, user.id, with_for_update=True)
                u.balance_stars += stars_awarded
                sp.claim_type = "stars"
                sp.prize_stars = stars_awarded

    if body.choice == "account":
        try:
            from lemur_shop.services.lolz_shop import auto_buy_category as _abc
            # Дохід з видачі акаунта = ціна акаунта в шопі + частка адміна з маржі прокрута.
            # (решта маржі — 80% — лишається в пулі й тут не рахується)
            _shop_stars = sp.prize_stars_equiv
            _margin = FORTUNE_SPIN_COST - _shop_stars
            _admin_cut = int(_margin * FORTUNE_ADMIN_CUT_PCT) if _margin > 0 else 0
            price_usd = Decimal(str(round((_shop_stars + _admin_cut) * settings.STAR_DISPLAY_USD, 4)))
            phone_val, lolz_item_id, lolz_price = await _abc(sp.prize_category)
            lolz_cost = Decimal(str(round(lolz_price, 6)))
            async with AsyncSessionLocal() as s:
                async with s.begin():
                    order = Order(
                        user_id=user.id, product_id=0,
                        lolz_item_id=lolz_item_id,
                        price_usd=price_usd, cost_usd=lolz_cost,
                        category=sp.prize_category, status="delivered",
                        delivered_data=phone_val, resend_count=0,
                    )
                    s.add(order)
                    await s.flush()
                    order_id = order.id
                    sp2 = await s.get(FortuneSpin, body.spin_id, with_for_update=True)
                    if sp2:
                        sp2.claim_type = "account"
                        sp2.order_id = order_id
            phone = phone_val
        except Exception as e:
            log.warning("FORTUNE claim account failed (%s), reverting", e)
            async with AsyncSessionLocal() as s:
                async with s.begin():
                    pool_r = await s.get(FortunePool, 1, with_for_update=True)
                    if pool_r:
                        pool_r.balance_stars += sp.prize_stars_equiv
                        pool_r.total_prizes_count = max(0, pool_r.total_prizes_count - 1)
                        pool_r.total_prizes_stars = max(0, pool_r.total_prizes_stars - sp.prize_stars_equiv)
                    sp3 = await s.get(FortuneSpin, body.spin_id, with_for_update=True)
                    if sp3:
                        sp3.prize_type = "none"
                        sp3.prize_category = None
                        sp3.claim_type = "none"
            if _bot and settings.ADMIN_IDS:
                uname_s = f"@{user.username}" if user.username else f"ID:{user.id}"
                for aid in settings.ADMIN_IDS:
                    try:
                        await _bot.send_message(
                            aid,
                            f"⚠️ <b>FORTUNE: помилка покупки!</b>\n👤 {uname_s}\n🎁 {sp.prize_label}\n❌ {e}",
                            parse_mode="HTML",
                        )
                    except Exception:
                        pass
            raise HTTPException(500, "purchase_failed")

    # Сповіщення адміну про вибір
    if _bot and settings.ADMIN_IDS:
        uname_s = f"@{user.username}" if user.username else f"ID:{user.id}"
        if body.choice == "account":
            n = (f"✅ <b>Фортуна — видано акаунт</b>\n👤 {uname_s}\n"
                 f"🏆 {sp.prize_label}\n📱 <code>{phone}</code>\n🆔 #{order_id}")
        else:
            n = (f"⭐ <b>Фортуна — вибрано зірки</b>\n👤 {uname_s}\n"
                 f"🏆 {sp.prize_label} → ⭐{stars_awarded}")
        for aid in settings.ADMIN_IDS:
            try:
                await _bot.send_message(aid, n, parse_mode="HTML")
            except Exception:
                pass

    # Гравцю в ЛС нічого не надсилаємо — результат показується у міні-аппі

    return {
        "ok":           True,
        "choice":       body.choice,
        "phone":        phone,
        "order_id":     order_id,
        "stars_awarded": stars_awarded,
    }


@app.get("/api/admin/fortune")
async def api_admin_fortune(user: User = Depends(get_current_user)):
    if user.id not in settings.ADMIN_IDS:
        raise HTTPException(403)
    async with AsyncSessionLocal() as s:
        pool = await s.get(FortunePool, 1)
        if not pool:
            return {"balance_stars": 0, "total_spins": 0, "total_admin_profit_stars": 0,
                    "total_prizes_count": 0, "total_prizes_stars": 0,
                    "acc_claims": 0, "acc_cost_usd": 0.0, "acc_value_stars": 0, "stars_claims": 0}

        # Дохід з ТГ-акаунтів, виданих через кейс (claim = account)
        acc_count, acc_cost, acc_value = (await s.execute(
            select(
                func.count(FortuneSpin.id),
                func.coalesce(func.sum(Order.cost_usd), 0),
                func.coalesce(func.sum(FortuneSpin.prize_stars_equiv), 0),
            )
            .join(Order, Order.id == FortuneSpin.order_id)
            .where(FortuneSpin.claim_type == "account")
        )).one()
        stars_claims = (await s.execute(
            select(func.count(FortuneSpin.id)).where(FortuneSpin.claim_type == "stars")
        )).scalar() or 0

        return {
            "balance_stars": pool.balance_stars,
            "total_spins": pool.total_spins,
            "total_admin_profit_stars": pool.total_admin_profit_stars,
            "total_prizes_count": pool.total_prizes_count,
            "total_prizes_stars": pool.total_prizes_stars,
            "acc_claims": int(acc_count or 0),
            "acc_cost_usd": float(acc_cost or 0),
            "acc_value_stars": int(acc_value or 0),
            "stars_claims": int(stars_claims),
        }


@app.get("/{path:path}")
async def spa_fallback(path: str):
    static_file = os.path.join(STATIC_DIR, path)
    if os.path.isfile(static_file):
        return FileResponse(static_file)
    index = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index):
        return FileResponse(index, headers={"Cache-Control": "no-cache, no-store, must-revalidate"})
    return JSONResponse({"ok": True})
