from __future__ import annotations

import asyncio
import logging
from decimal import Decimal

from aiogram import Router
from aiogram.filters import BaseFilter, Command
from aiogram.types import Message
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from lemur_shop.config import settings
from lemur_shop.db.models import Order, TopUp, User
from lemur_shop.db.session import AsyncSessionLocal

log = logging.getLogger(__name__)

router = Router()


class IsAdmin(BaseFilter):
    async def __call__(self, message: Message) -> bool:
        return message.from_user is not None and message.from_user.id in settings.ADMIN_IDS


def _is_admin(user_id: int) -> bool:
    return user_id in settings.ADMIN_IDS


async def _find_user(session, query: str) -> User | None:
    q = query.lstrip("@")
    if q.isdigit():
        return await session.get(User, int(q))
    result = await session.execute(select(User).where(User.username == q).limit(1))
    return result.scalar_one_or_none()


@router.message(Command("topup"), IsAdmin())
async def cmd_topup(message: Message) -> None:
    if not _is_admin(message.from_user.id):
        return

    parts = (message.text or "").split()
    if len(parts) != 3:
        await message.answer("Використання: /topup «user_id» «зірки»\nПриклад: /topup 123456789 100", parse_mode=None)
        return

    try:
        stars = int(parts[2])
        if stars <= 0:
            raise ValueError
    except (ValueError, Exception):
        await message.answer("❌ Невірний формат. Приклад: /topup 123456789 100", parse_mode=None)
        return

    # charge_id на основі message_id — гарантує exactly-once навіть якщо команда відправлена двічі
    charge_id = f"admin:{message.chat.id}:{message.message_id}"

    try:
        async with AsyncSessionLocal() as s:
            async with s.begin():
                user = await _find_user(s, parts[1])
                if not user:
                    await message.answer(f"❌ Користувача «{parts[1]}» не знайдено.")
                    return
                amount_usd = Decimal(str(round(stars * settings.STAR_DISPLAY_USD, 4)))
                bal_before = user.balance_stars
                user.balance_stars = user.balance_stars + stars
                user.balance_usd   = user.balance_usd + amount_usd
                s.add(TopUp(
                    user_id=user.id,
                    amount_usd=amount_usd,
                    amount_stars=stars,
                    admin_id=message.from_user.id,
                    method="admin",
                    charge_id=charge_id,
                ))
    except IntegrityError:
        log.warning("ADMIN TOPUP DUPLICATE: charge_id=%s — skipped", charge_id)
        await message.answer(
            f"⚠️ Це поповнення вже було зараховано (дублікат).\n"
            f"<code>{charge_id}</code>",
            parse_mode="HTML"
        )
        return

    log.info("ADMIN TOPUP: admin=%s user=%s stars=+%s balance %s→%s charge=%s",
             message.from_user.id, user.id, stars, bal_before, user.balance_stars, charge_id)

    name = user.username or str(user.id)
    await message.answer(
        f"✅ Баланс поповнено\n\n"
        f"👤 @{name} (ID: <code>{user.id}</code>)\n"
        f"➕ +⭐{stars} (~${float(amount_usd):.2f})\n"
        f"💰 Новий баланс: ⭐{user.balance_stars}\n"
        f"🆔 <code>{charge_id}</code>",
        parse_mode="HTML"
    )


@router.message(Command("deduct"), IsAdmin())
async def cmd_deduct(message: Message) -> None:
    if not _is_admin(message.from_user.id):
        return

    parts = (message.text or "").split()
    if len(parts) != 3:
        await message.answer("Використання: /deduct «user_id» «зірки»\nПриклад: /deduct 123456789 100", parse_mode=None)
        return

    try:
        stars = int(parts[2])
        if stars <= 0:
            raise ValueError
    except (ValueError, Exception):
        await message.answer("❌ Невірний формат. Приклад: /deduct 123456789 100", parse_mode=None)
        return

    async with AsyncSessionLocal() as s:
        async with s.begin():
            user = await _find_user(s, parts[1])
            if not user:
                await message.answer(f"❌ Користувача «{parts[1]}» не знайдено.")
                return
            if user.balance_stars < stars:
                await message.answer(
                    f"❌ Недостатньо зірок. Баланс: ⭐{user.balance_stars}, списати: ⭐{stars}"
                )
                return
            amount_usd = Decimal(str(round(stars * settings.STAR_DISPLAY_USD, 4)))
            user.balance_stars = user.balance_stars - stars
            user.balance_usd   = max(Decimal(0), user.balance_usd - amount_usd)

    name = user.username or str(user.id)
    await message.answer(
        f"✅ Баланс списано\n\n"
        f"👤 @{name} (ID: <code>{user.id}</code>)\n"
        f"➖ -⭐{stars} (~${float(amount_usd):.2f})\n"
        f"💰 Новий баланс: ⭐{user.balance_stars}",
        parse_mode="HTML"
    )


@router.message(Command("balance"), IsAdmin())
async def cmd_balance(message: Message) -> None:
    if not _is_admin(message.from_user.id):
        return

    parts = (message.text or "").split()
    if len(parts) != 2:
        await message.answer("Використання: /balance «user_id»", parse_mode=None)
        return

    async with AsyncSessionLocal() as s:
        user = await _find_user(s, parts[1])
        if not user:
            await message.answer(f"❌ Користувача «{parts[1]}» не знайдено.")
            return
        orders_count = await s.scalar(select(func.count(Order.id)).where(Order.user_id == user.id))
        total_spent = await s.scalar(
            select(func.sum(Order.price_usd)).where(Order.user_id == user.id, Order.status == "delivered")
        ) or Decimal(0)

    name = user.username or str(user.id)
    await message.answer(
        f"👤 @{name} (ID: <code>{user.id}</code>)\n"
        f"💰 Баланс: <b>${float(user.balance_usd):.2f}</b>\n"
        f"📦 Замовлень: {orders_count}\n"
        f"💳 Витрачено всього: ${float(total_spent):.2f}",
        parse_mode="HTML"
    )


@router.message(Command("stats"), IsAdmin())
async def cmd_stats(message: Message) -> None:
    if not _is_admin(message.from_user.id):
        return

    async with AsyncSessionLocal() as s:
        total_users = await s.scalar(select(func.count(User.id))) or 0

        total_revenue = await s.scalar(
            select(func.sum(Order.price_usd)).where(Order.status == "delivered")
        ) or Decimal(0)

        total_cost = await s.scalar(
            select(func.sum(Order.cost_usd)).where(Order.status == "delivered")
        ) or Decimal(0)

        total_orders = await s.scalar(
            select(func.count(Order.id)).where(Order.status == "delivered")
        ) or 0

        total_topups_amount = await s.scalar(select(func.sum(TopUp.amount_usd))) or Decimal(0)
        total_topups_count = await s.scalar(select(func.count(TopUp.id))) or 0

        # По категоріях
        from sqlalchemy import text
        cats_result = await s.execute(
            select(Order.category, func.count(Order.id), func.sum(Order.price_usd))
            .where(Order.status == "delivered")
            .group_by(Order.category)
        )
        cats = cats_result.all()

    profit = total_revenue - total_cost

    lines = [
        "📊 <b>Статистика магазину</b>\n",
        f"👥 Користувачів: <b>{total_users}</b>",
        f"📦 Замовлень: <b>{total_orders}</b>",
        "",
        f"💳 Поповнень: {total_topups_count} шт → <b>${float(total_topups_amount):.2f}</b>",
        f"💰 Дохід (продажі): <b>${float(total_revenue):.2f}</b>",
        f"💸 Витрати (Lolz): ${float(total_cost):.2f}",
        f"📈 Прибуток: <b>${float(profit):.2f}</b>",
    ]

    if cats:
        from lemur_shop.services.lolz_shop import CATEGORIES as _CATS
        lines.append("\n🗂 <b>По категоріях:</b>")
        for cat_key, cnt, rev in cats:
            info = _CATS.get(cat_key or "", {})
            flag = info.get("flag", "")
            title = info.get("title", (cat_key or "?").upper())
            lines.append(f"  {flag} {title}: {cnt} шт — ${float(rev or 0):.2f}")

    await message.answer("\n".join(lines), parse_mode="HTML")


@router.message(Command("ban"), IsAdmin())
async def cmd_ban(message: Message) -> None:
    if not _is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 2:
        await message.answer("Використання: /ban «user_id або @username»", parse_mode=None)
        return
    async with AsyncSessionLocal() as s:
        async with s.begin():
            user = await _find_user(s, parts[1])
            if not user:
                await message.answer(f"❌ Користувача «{parts[1]}» не знайдено.")
                return
            user.is_banned = True
    name = user.username or str(user.id)
    await message.answer(f"🚫 @{name} (<code>{user.id}</code>) заблоковано.", parse_mode="HTML")


@router.message(Command("unban"), IsAdmin())
async def cmd_unban(message: Message) -> None:
    if not _is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) != 2:
        await message.answer("Використання: /unban «user_id або @username»", parse_mode=None)
        return
    async with AsyncSessionLocal() as s:
        async with s.begin():
            user = await _find_user(s, parts[1])
            if not user:
                await message.answer(f"❌ Користувача «{parts[1]}» не знайдено.")
                return
            user.is_banned = False
    name = user.username or str(user.id)
    await message.answer(f"✅ @{name} (<code>{user.id}</code>) розблоковано.", parse_mode="HTML")


@router.message(Command("topups"), IsAdmin())
async def cmd_topups(message: Message) -> None:
    if not _is_admin(message.from_user.id):
        return

    parts = (message.text or "").split()
    if len(parts) != 2:
        await message.answer("Використання: /topups «user_id або @username»", parse_mode=None)
        return

    async with AsyncSessionLocal() as s:
        user = await _find_user(s, parts[1])
        if not user:
            await message.answer(f"❌ Користувача «{parts[1]}» не знайдено.")
            return

        rows = (await s.execute(
            select(TopUp)
            .where(TopUp.user_id == user.id)
            .order_by(TopUp.created_at.desc())
            .limit(15)
        )).scalars().all()

    name = user.username or str(user.id)
    if not rows:
        await message.answer(f"@{name}: поповнень немає.")
        return

    METHOD_LABELS = {"stars": "⭐ Stars", "crypto": "💎 Crypto", "admin": "👤 Адмін"}

    lines = [f"📋 Поповнення @{name} (ID: <code>{user.id}</code>) — останні {len(rows)}:\n"]
    for t in rows:
        method_label = METHOD_LABELS.get(t.method or "admin", t.method or "?")
        charge = f"\n   charge: <code>{t.charge_id}</code>" if t.charge_id else ""
        admin_note = f" | admin={t.admin_id}" if t.admin_id and t.admin_id > 0 else ""
        lines.append(
            f"• {t.created_at.strftime('%d.%m %H:%M')} — {method_label}"
            f" | <b>+⭐{t.amount_stars}</b>{admin_note}{charge}"
        )

    lines.append(f"\n💰 Поточний баланс: <b>⭐{user.balance_stars}</b>")
    await message.answer("\n".join(lines), parse_mode="HTML")


@router.message(Command("myid"), IsAdmin())
async def cmd_myid(message: Message) -> None:
    await message.answer(f"Ваш ID: <code>{message.from_user.id}</code>", parse_mode="HTML")


@router.message(Command("platega_check"), IsAdmin())
async def cmd_platega_check(message: Message) -> None:
    """Ручна звірка застряглого СБП-платежу: /platega_check «tx_id».
    Перезапитує статус у Platega й, якщо оплачено, зараховує (ідемпотентно)."""
    parts = (message.text or "").split()
    if len(parts) != 2:
        await message.answer(
            "Використання: /platega_check «tx_id»\n"
            "tx_id — ID транзакції з дешборду Platega.", parse_mode=None)
        return
    tx_id = parts[1].strip()
    # Ліниво, щоб уникнути циклічного імпорту з server.
    from lemur_shop.server import _platega_query, _platega_credit, PLATEGA_PAID_STATES

    q = await _platega_query(tx_id)
    if q is None:
        await message.answer(
            f"❌ Не вдалося отримати статус транзакції <code>{tx_id}</code> у Platega.\n"
            f"Перевір tx_id або зарахуй вручну: /topup «user_id» «зірки»",
            parse_mode="HTML")
        return
    status = str(q.get("status") or q.get("state") or "").upper()
    payload = str(q.get("payload") or "")
    if status not in PLATEGA_PAID_STATES:
        await message.answer(
            f"ℹ️ Транзакція <code>{tx_id}</code> має статус <b>{status or '—'}</b> — не оплачено.",
            parse_mode="HTML")
        return
    ok, msg = await _platega_credit(tx_id, payload)
    if ok:
        await message.answer(f"✅ {msg}\n<code>{tx_id}</code>", parse_mode="HTML")
    else:
        await message.answer(f"⚠️ {msg}", parse_mode="HTML")


@router.message(Command("cashera_check"), IsAdmin())
async def cmd_cashera_check(message: Message) -> None:
    """Ручна звірка СБП-платежу Cashera: /cashera_check «external_id|uuid».
    Запитує статус у Cashera й, якщо paid, зараховує (ідемпотентно)."""
    parts = (message.text or "").split()
    if len(parts) != 2:
        await message.answer(
            "Використання: /cashera_check «external_id або uuid»", parse_mode=None)
        return
    ident = parts[1].strip()
    from lemur_shop.server import _cashera_query, _cashera_credit, CASHERA_PAID

    by_ext = ident.startswith("topup_")
    q = await _cashera_query(ident, by_external=by_ext)
    tx = (q or {}).get("transaction") or q or {}
    if not q:
        await message.answer(
            f"❌ Не вдалося отримати статус <code>{ident}</code> у Cashera.\n"
            f"Або зарахуй вручну: /topup «user_id» «зірки»", parse_mode="HTML")
        return
    status = str(tx.get("status") or "").lower()
    external_id = str(tx.get("external_id") or (ident if by_ext else ""))
    tx_uuid = str(tx.get("uuid") or (ident if not by_ext else ""))
    if status != CASHERA_PAID:
        await message.answer(
            f"ℹ️ Транзакція <code>{ident}</code> має статус <b>{status or '—'}</b> — не оплачено.",
            parse_mode="HTML")
        return
    if not external_id:
        await message.answer("⚠️ У відповіді немає external_id — зарахуй вручну /topup.", parse_mode="HTML")
        return
    ok, msg = await _cashera_credit(external_id, tx_uuid)
    await message.answer(("✅ " if ok else "⚠️ ") + msg, parse_mode="HTML")


@router.message(Command("promocheck", "promo_check", "checkpromo"), IsAdmin())
async def cmd_promo_check(message: Message) -> None:
    """Ручна перевірка всіх учасників промо (біо + прізвище) У ФОНІ + звіт у чат.
    Не блокує бота; повторний запуск ігнорується, поки триває поточний."""
    from lemur_shop.server import start_promo_recheck
    started = await start_promo_recheck(message.bot, message.chat.id)
    if started:
        await message.answer("🔄 Запустил проверку промо в фоне. Пришлю отчёт, когда закончу.\nОстановить: /promostop")
    else:
        await message.answer("⏳ Проверка уже идёт. Дождись отчёта или останови: /promostop")


@router.message(Command("promostop", "promo_stop", "stoppromo"), IsAdmin())
async def cmd_promo_stop(message: Message) -> None:
    """Зупиняє фонову перевірку промо."""
    from lemur_shop.server import stop_promo_recheck
    if stop_promo_recheck():
        await message.answer("🛑 Останавливаю проверку… пришлю частичный отчёт.")
    else:
        await message.answer("ℹ️ Сейчас никакая проверка не выполняется.")


@router.message(Command("refaudit", "ref_audit", "auditref"), IsAdmin())
async def cmd_ref_audit(message: Message) -> None:
    """Перераховує зараховані реферали (чистить накрутку в таблиці лідерів):
    зараховано лише підписка на канал + реальне поповнення ≥1⭐."""
    from lemur_shop.server import start_referral_reaudit
    started = await start_referral_reaudit(message.bot, message.chat.id)
    if started:
        await message.answer("🔎 Запустил аудит рефералов в фоне (проверяю подписку + пополнение у каждого). Пришлю отчёт.")
    else:
        await message.answer("⏳ Аудит уже идёт, дождись отчёта.")


# ─── Партнёрська програма ───────────────────────────────────────────────────────

@router.message(Command("partner_add"), IsAdmin())
async def cmd_partner_add(message: Message) -> None:
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer("Використання: /partner_add «user_id або @username»", parse_mode=None)
        return
    async with AsyncSessionLocal() as s:
        async with s.begin():
            user = await _find_user(s, parts[1])
            if not user:
                await message.answer(f"❌ Користувача «{parts[1]}» не знайдено.")
                return
            user.is_partner = True
            name = user.username or user.full_name or str(user.id)
            uid = user.id
    await message.answer(f"🤝 @{name} (<code>{uid}</code>) тепер ПАРТНЁР.\nУ нього замість «Реферали» з'явиться «Партнёрка».", parse_mode="HTML")
    try:
        await message.bot.send_message(uid, "🤝 <b>Вам выдан статус партнёра!</b>\n\nОткройте вкладку «Партнёрка» в приложении — создавайте ссылки и зарабатывайте с покупок ваших рефералов.", parse_mode="HTML")
    except Exception:
        pass


@router.message(Command("partner_remove"), IsAdmin())
async def cmd_partner_remove(message: Message) -> None:
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer("Використання: /partner_remove «user_id або @username»", parse_mode=None)
        return
    async with AsyncSessionLocal() as s:
        async with s.begin():
            user = await _find_user(s, parts[1])
            if not user:
                await message.answer(f"❌ Користувача «{parts[1]}» не знайдено.")
                return
            user.is_partner = False
            name = user.username or user.full_name or str(user.id)
            uid = user.id
    await message.answer(f"➖ @{name} (<code>{uid}</code>) більше не партнёр.", parse_mode="HTML")


@router.message(Command("partner"), IsAdmin())
async def cmd_partner_info(message: Message) -> None:
    from lemur_shop.db.models import PartnerEarning
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer("Використання: /partner «user_id або @username»", parse_mode=None)
        return
    async with AsyncSessionLocal() as s:
        user = await _find_user(s, parts[1])
        if not user:
            await message.answer(f"❌ Користувача «{parts[1]}» не знайдено.")
            return
        invited = await s.scalar(select(func.count()).where(User.referred_by_id == user.id)) or 0
        earned = await s.scalar(select(func.coalesce(func.sum(PartnerEarning.amount_usd), 0)).where(PartnerEarning.partner_id == user.id)) or 0
        name = user.username or user.full_name or str(user.id)
    status = "✅ партнёр" if user.is_partner else "— не партнёр"
    await message.answer(
        f"🤝 <b>Партнёр @{name}</b> (<code>{user.id}</code>)\n\n"
        f"Статус: {status}\n"
        f"Запрошено: <b>{invited}</b>\n"
        f"Зароблено всього: <b>${float(earned):.2f}</b>\n"
        f"Баланс: <b>${float(user.partner_balance_usd or 0):.2f}</b>\n"
        f"Виплачено: <b>${float(user.partner_paid_usd or 0):.2f}</b>",
        parse_mode="HTML",
    )


# ─── Fragment (прямий продаж Stars / Premium) ────────────────────────────────────

@router.message(Command("fragsetcookies"), IsAdmin())
async def cmd_fragsetcookies(message: Message) -> None:
    """Вставити куки Fragment: /fragsetcookies stel_ssid=...; stel_token=...; ..."""
    from lemur_shop.services.lemurpanel import save_fragment_cookies, CookieError
    raw = (message.text or "").split(maxsplit=1)
    if len(raw) < 2:
        await message.answer(
            "Використання: /fragsetcookies «рядок кук»\n"
            "Приклад: /fragsetcookies stel_ssid=...; stel_token=...; stel_dt=...; stel_ton_token=...\n\n"
            "Куки бери з браузера: fragment.com → F12 → Application → Cookies.",
            parse_mode=None)
        return
    try:
        cookies = await save_fragment_cookies(raw[1])
        await message.answer(f"✅ Збережено {len(cookies)} кук: {', '.join(cookies)}", parse_mode=None)
    except CookieError as e:
        await message.answer(f"❌ {e}", parse_mode=None)
    except Exception as e:
        await message.answer(f"❌ {type(e).__name__}: {e}", parse_mode=None)


@router.message(Command("fragcookies"), IsAdmin())
async def cmd_fragcookies(message: Message) -> None:
    """Показує статус кук Fragment (ключі, не значення)."""
    from lemur_shop.services.lemurpanel import cookie_status
    try:
        st = await cookie_status()
        if not st["has"]:
            await message.answer("⚠️ Куки Fragment не задані. Встав через адмін-панель або /fragsetcookies", parse_mode=None)
            return
        mark = "✅ валідні" if st["valid"] else "❌ невалідні"
        await message.answer(
            f"{mark} · {len(st['keys'])} кук: {', '.join(st['keys'])}\n"
            f"Джерело: {st['source']} · Оновлено: {st['updated_at'] or '—'}",
            parse_mode=None)
    except Exception as e:
        await message.answer(f"❌ {type(e).__name__}: {e}", parse_mode=None)


@router.message(Command("fragstars"), IsAdmin())
async def cmd_fragstars(message: Message) -> None:
    """/fragstars @username «кількість» [calc]
    calc — лише розрахунок ціни в TON без оплати."""
    from lemur_shop.services.fragment_buy import buy_stars
    parts = (message.text or "").split()
    if len(parts) < 3:
        await message.answer("Використання: /fragstars @username «кількість» [calc]\n"
                             "Приклад (тест): /fragstars @durov 50 calc", parse_mode=None)
        return
    username = parts[1]
    try:
        qty = int(parts[2])
    except ValueError:
        await message.answer("❌ Кількість має бути числом.")
        return
    calc_only = len(parts) > 3 and parts[3].lower() in ("calc", "розрахунок", "price")

    # Ціноутворення для покупця (маржа ≥20%)
    from lemur_shop.services.fragment_pricing import quote_stars
    from lemur_shop.utils.currency import get_rate
    rate = await get_rate("RUB")
    q = quote_stars(qty, rate_rub=rate)
    price_txt = (
        f"\n\n💵 <b>Ціна для покупця:</b> ${q['sell_usd']:.2f} ≈ {q['sell_rub']}₽ (⭐{q['sell_shop_stars']} балансу)\n"
        f"📦 Собівартість: ${q['cost_usd']:.2f} · 📈 Прибуток: <b>${q['profit_usd']:.2f} ({q['margin_pct']:.0f}%)</b>"
    )

    await message.answer(f"⏳ Fragment: ⭐{qty} для {username}{' (розрахунок)' if calc_only else ''}…", parse_mode=None)
    try:
        res = await buy_stars(username, qty, confirm=not calc_only)
    except Exception as e:
        log.exception("fragstars failed")
        await message.answer(f"❌ Помилка Fragment: {e}{price_txt}", parse_mode="HTML")
        return
    icon = "✅" if res.ok else "❌"
    dry = " · DRY-RUN (реально не оплачено)" if res.dry_run else ""
    await message.answer(f"{icon} {res.detail}\n⛽ газ ~{res.total_ton:.4f} TON (оплата в USDT){dry}{price_txt}", parse_mode="HTML")


@router.message(Command("fragpremium"), IsAdmin())
async def cmd_fragpremium(message: Message) -> None:
    """/fragpremium @username «місяців(3/6/12)» [calc]"""
    from lemur_shop.services.fragment_buy import buy_premium
    parts = (message.text or "").split()
    if len(parts) < 3:
        await message.answer("Використання: /fragpremium @username «3|6|12» [calc]", parse_mode=None)
        return
    username = parts[1]
    try:
        months = int(parts[2])
    except ValueError:
        await message.answer("❌ Місяці мають бути числом (3, 6 або 12).")
        return
    calc_only = len(parts) > 3 and parts[3].lower() in ("calc", "розрахунок", "price")

    from lemur_shop.services.fragment_pricing import quote_premium
    from lemur_shop.utils.currency import get_rate
    try:
        rate = await get_rate("RUB")
        q = quote_premium(months, rate_rub=rate)
        price_txt = (
            f"\n\n💵 <b>Ціна для покупця:</b> ${q['sell_usd']:.2f} ≈ {q['sell_rub']}₽ (⭐{q['sell_shop_stars']} балансу)\n"
            f"📦 Собівартість: ${q['cost_usd']:.2f} · 📈 Прибуток: <b>${q['profit_usd']:.2f}</b>"
        )
    except ValueError as e:
        await message.answer(f"❌ {e}", parse_mode=None)
        return

    await message.answer(f"⏳ Fragment: Premium {months}м для {username}{' (розрахунок)' if calc_only else ''}…", parse_mode=None)
    try:
        res = await buy_premium(username, months, confirm=not calc_only)
    except Exception as e:
        log.exception("fragpremium failed")
        await message.answer(f"❌ Помилка Fragment: {e}{price_txt}", parse_mode="HTML")
        return
    icon = "✅" if res.ok else "❌"
    dry = " · DRY-RUN (реально не оплачено)" if res.dry_run else ""
    await message.answer(f"{icon} {res.detail}\n⛽ газ ~{res.total_ton:.4f} TON (оплата в USDT){dry}{price_txt}", parse_mode="HTML")


# ─── Рассылка через чат: перешли/напиши → превью → подтверждение +/− ─────────────
# Хранилище состояния по каждому админу: {"stage": ..., "chat_id":.., "message_id":..}
_bcast_flow: dict[int, dict] = {}


async def _run_copy_broadcast(bot, from_chat_id: int, message_id: int, admin_id: int) -> None:
    """Копирует исходное сообщение (медиа/текст/форматирование точь-в-точь) всем
    незаблокированным пользователям через copy_message."""
    async with AsyncSessionLocal() as s:
        uids = (await s.execute(select(User.id).where(User.is_banned == False))).scalars().all()
    sent = failed = 0
    for uid in uids:
        try:
            await bot.copy_message(chat_id=uid, from_chat_id=from_chat_id, message_id=message_id)
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.05)  # ~20 msg/s
    log.info("CHAT BROADCAST done: sent=%s failed=%s total=%s", sent, failed, len(uids))
    try:
        await bot.send_message(
            admin_id,
            f"✅ <b>Рассылка завершена</b>\n\n"
            f"📨 Отправлено: <b>{sent}</b>\n"
            f"❌ Ошибки (заблокировали бота): {failed}\n"
            f"👥 Всего в базе: {len(uids)}",
            parse_mode="HTML",
        )
    except Exception:
        pass


@router.message(Command("post", "рассылка", "розсилка", "broadcast"), IsAdmin())
async def cmd_post(message: Message) -> None:
    _bcast_flow[message.from_user.id] = {"stage": "await_content"}
    await message.answer(
        "📢 <b>Рассылка</b>\n\n"
        "Перешлите или напишите сюда сообщение для рассылки. Оно уйдёт всем "
        "пользователям <b>точь-в-точь</b> — с медиа, ссылками и форматированием.\n\n"
        "Отмена: /cancel",
        parse_mode="HTML",
    )


@router.message(Command("cancel"), IsAdmin())
async def cmd_cancel_bcast(message: Message) -> None:
    if _bcast_flow.pop(message.from_user.id, None):
        await message.answer("❌ Рассылка отменена.")


class InBroadcastFlow(BaseFilter):
    """Матчит только сообщения админа, который в процессе рассылки (и не команду)."""
    async def __call__(self, message: Message) -> bool:
        if not message.from_user or message.from_user.id not in _bcast_flow:
            return False
        if (message.text or "").startswith("/"):
            return False  # команды (/cancel и т.п.) обрабатываются отдельно
        return True


@router.message(InBroadcastFlow())
async def bcast_flow_handler(message: Message) -> None:
    uid = message.from_user.id
    st = _bcast_flow.get(uid)
    if not st:
        return

    if st["stage"] == "await_content":
        _bcast_flow[uid] = {"stage": "await_confirm", "chat_id": message.chat.id, "message_id": message.message_id}
        # Превью — копия сообщения именно так, как его увидят пользователи
        try:
            await message.bot.copy_message(chat_id=message.chat.id, from_chat_id=message.chat.id, message_id=message.message_id)
        except Exception as e:
            _bcast_flow.pop(uid, None)
            await message.answer(f"❌ Не удалось подготовить превью: {e}\nПопробуйте ещё раз: /post", parse_mode=None)
            return
        await message.answer(
            "☝️ <b>Так будет выглядеть рассылка.</b>\n\n"
            "Разослать всем пользователям?\n"
            "Напишите <b>+</b> — отправить · <b>−</b> — отмена",
            parse_mode="HTML",
        )
        return

    if st["stage"] == "await_confirm":
        txt = (message.text or "").strip().lower()
        if txt in ("+", "➕", "да", "yes", "y"):
            src = _bcast_flow.pop(uid)
            await message.answer("🚀 Начинаю рассылку… пришлю отчёт по завершении.")
            asyncio.create_task(_run_copy_broadcast(message.bot, src["chat_id"], src["message_id"], uid))
        elif txt in ("-", "−", "–", "нет", "no", "n"):
            _bcast_flow.pop(uid, None)
            await message.answer("❌ Рассылка отменена.")
        else:
            await message.answer("Напишите <b>+</b> чтобы разослать всем, или <b>−</b> чтобы отменить.", parse_mode="HTML")
