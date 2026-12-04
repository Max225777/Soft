from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    full_name: Mapped[str] = mapped_column(String(128), default="")
    lang: Mapped[str] = mapped_column(String(4), default="ru")
    balance_usd: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0"))
    balance_stars: Mapped[int] = mapped_column(Integer, default=0)
    # Окремий РУБЛЬОВИЙ баланс (поповнюється через СБП). Можна витрачати на
    # купівлю акаунтів або обміняти на зірки (в один бік: ₽→⭐, назад не можна).
    balance_rub: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0"))
    referral_code: Mapped[str] = mapped_column(String(16), unique=True, nullable=False)
    referred_by_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    is_banned: Mapped[bool] = mapped_column(Boolean, default=False)
    # Реферал «зарахований» для таблиці лідерів: перейшов по лінці + підписаний
    # на канал + поповнив баланс хоча б на 1⭐ (будь-яким способом). Виплати 25⭐
    # за покупку акаунта це НЕ стосується — вони працюють як і раніше.
    ref_qualified: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    # Партнёрський API-ключ (для програмних покупок TG-акаунтів)
    api_key: Mapped[str | None] = mapped_column(String(48), nullable=True, unique=True)

    # Партнёрська програма (видається вручну адміном)
    is_partner: Mapped[bool] = mapped_column(Boolean, default=False)
    partner_balance_usd: Mapped[Decimal] = mapped_column(Numeric(12, 4), default=Decimal("0"))
    partner_paid_usd: Mapped[Decimal] = mapped_column(Numeric(12, 4), default=Decimal("0"))
    # через яку партнёрську лінку зайшов цей юзер (для статистики по лінках)
    partner_link_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    orders: Mapped[list["Order"]] = relationship(back_populates="user")
    referrals: Mapped[list["User"]] = relationship(foreign_keys=[referred_by_id])


class Product(Base):
    __tablename__ = "products"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(256), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    price_usd: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("0"))
    lolz_item_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)



class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False)
    product_id: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lolz_item_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    price_usd: Mapped[Decimal] = mapped_column(Numeric(10, 6), nullable=False)
    cost_usd: Mapped[Decimal | None] = mapped_column(Numeric(10, 6), nullable=True)
    category: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    delivered_data: Mapped[str | None] = mapped_column(Text, nullable=True)
    resend_count: Mapped[int] = mapped_column(Integer, default=0)
    smm_quantity: Mapped[int] = mapped_column(Integer, default=0)
    via_api: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)

    user: Mapped["User"] = relationship(back_populates="orders")


class TopUp(Base):
    __tablename__ = "topups"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False)
    amount_usd: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    amount_stars: Mapped[int] = mapped_column(Integer, default=0)
    admin_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # метод: 'stars' | 'crypto' | 'admin'
    method: Mapped[str] = mapped_column(String(16), default="admin")
    # унікальний charge_id від Telegram (тільки для method='stars')
    charge_id: Mapped[str | None] = mapped_column(String(512), nullable=True, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class FKOrder(Base):
    __tablename__ = "fk_orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False)
    amount_usd: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(8), default="USD")
    status: Mapped[str] = mapped_column(String(16), default="pending")
    fk_payment_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class ReferralPayout(Base):
    __tablename__ = "referral_payouts"
    __table_args__ = (UniqueConstraint("order_id", name="uq_ref_order"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    referrer_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    referred_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    order_id: Mapped[int] = mapped_column(Integer, ForeignKey("orders.id"), nullable=False)
    bonus_usd: Mapped[Decimal] = mapped_column(Numeric(10, 4), nullable=False)
    amount_stars: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PartnerLink(Base):
    __tablename__ = "partner_links"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    partner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String(16), unique=True, nullable=False)
    title: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PartnerEarning(Base):
    __tablename__ = "partner_earnings"
    __table_args__ = (UniqueConstraint("order_id", name="uq_partner_order"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    partner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    link_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    referred_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    order_id: Mapped[int] = mapped_column(Integer, ForeignKey("orders.id"), nullable=False)
    amount_usd: Mapped[Decimal] = mapped_column(Numeric(12, 4), default=Decimal("0"))
    net_usd: Mapped[Decimal] = mapped_column(Numeric(12, 4), default=Decimal("0"))
    is_first: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class PartnerPayout(Base):
    __tablename__ = "partner_payouts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    partner_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    amount_usd: Mapped[Decimal] = mapped_column(Numeric(12, 4), default=Decimal("0"))
    status: Mapped[str] = mapped_column(String(16), default="requested")  # requested|paid|rejected
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class GamePlay(Base):
    __tablename__ = "game_plays"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False)
    score: Mapped[int] = mapped_column(Integer, default=0)
    stars_earned: Mapped[int] = mapped_column(Integer, default=0)
    is_free: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class BioPromo(Base):
    __tablename__ = "bio_promos"

    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), primary_key=True)
    joined_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_check_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_rewarded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False)
    total_rewarded: Mapped[int] = mapped_column(Integer, default=0)
    reward_tier: Mapped[int] = mapped_column(Integer, default=1)  # 1 = @username only, 2 = full phrase
    # Промо «@LEMUR_SHOP у прізвищі» (окрема механіка, +2⭐/день)
    name_active: Mapped[bool] = mapped_column(Boolean, default=False)
    name_last_check_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    name_last_rewarded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    name_total_rewarded: Mapped[int] = mapped_column(Integer, default=0)


class PromoCode(Base):
    __tablename__ = "promo_codes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    reward_stars: Mapped[int] = mapped_column(Integer, default=0)
    max_activations: Mapped[int] = mapped_column(Integer, default=1)
    activations: Mapped[int] = mapped_column(Integer, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_by: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PromoActivation(Base):
    __tablename__ = "promo_activations"
    __table_args__ = (UniqueConstraint("code_id", "user_id", name="uq_promo_user"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    code_id: Mapped[int] = mapped_column(Integer, ForeignKey("promo_codes.id"), nullable=False)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False)
    activated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class WheelRoom(Base):
    __tablename__ = "wheel_rooms"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    stake: Mapped[int] = mapped_column(Integer, nullable=False)
    max_players: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default='waiting')  # waiting | done
    winner_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    winner_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payout: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class WheelParticipant(Base):
    __tablename__ = "wheel_participants"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    room_id: Mapped[int] = mapped_column(Integer, ForeignKey("wheel_rooms.id"), nullable=False, index=True)
    user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    is_bot: Mapped[bool] = mapped_column(Boolean, default=False)
    joined_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class NftUsername(Base):
    __tablename__ = "nft_usernames"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False)  # without @, e.g. "coolname"
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)  # short description
    price_stars: Mapped[int] = mapped_column(Integer, nullable=False)
    duration_days: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    is_available: Mapped[bool] = mapped_column(Boolean, default=True)  # can be bought right now
    added_by: Mapped[int] = mapped_column(BigInteger, nullable=False)  # admin user_id
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class NftRental(Base):
    __tablename__ = "nft_rentals"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    nft_id: Mapped[int] = mapped_column(Integer, ForeignKey("nft_usernames.id"), nullable=False)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False)
    order_id: Mapped[int] = mapped_column(Integer, ForeignKey("orders.id"), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="active")  # active / expired / cancelled
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class FortuneSpin(Base):
    """Колесо фортуни — кожен прокрут і його приз."""
    __tablename__ = "fortune_spins"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False, index=True)
    prize_type: Mapped[str] = mapped_column(String(16), nullable=False)      # 'account' | 'none'
    prize_stars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    prize_category: Mapped[str | None] = mapped_column(String(16), nullable=True)
    prize_stars_equiv: Mapped[int | None] = mapped_column(Integer, nullable=True)
    prize_label: Mapped[str] = mapped_column(String(64), nullable=False)
    prize_segment: Mapped[int] = mapped_column(Integer, nullable=False)
    claim_type: Mapped[str | None] = mapped_column(String(16), nullable=True)  # 'account' | 'stars' | 'none' | 'pending'
    order_id: Mapped[int | None] = mapped_column(Integer, ForeignKey("orders.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)


class FortunePool(Base):
    """Singleton (id=1) — стан пулу призів колеса фортуни."""
    __tablename__ = "fortune_pool"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    balance_stars: Mapped[int] = mapped_column(Integer, default=0)
    total_spins: Mapped[int] = mapped_column(Integer, default=0)
    total_admin_profit_stars: Mapped[int] = mapped_column(Integer, default=0)
    total_prizes_count: Mapped[int] = mapped_column(Integer, default=0)
    total_prizes_stars: Mapped[int] = mapped_column(Integer, default=0)


class AppSetting(Base):
    """Проста key-value таблиця для рантайм-налаштувань (напр. куки Fragment)."""
    __tablename__ = "app_settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class CasheraPayment(Base):
    """Спроба оплати через Cashera (СБП). Зберігаємо для звірки суми/валюти у
    вебхуку та для ідемпотентного зарахування. amount_minor — у мінорних одиницях
    (RUB*100). amount_usd — скільки зарахувати на баланс (у $)."""
    __tablename__ = "cashera_payments"
    external_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    uuid: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    amount_minor: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), default="RUB")
    amount_usd: Mapped[Decimal] = mapped_column(Numeric(12, 4), nullable=False)
    # Скільки ₽ зарахувати на рублёвий баланс (БАЗА без націнки провайдера).
    credit_rub: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0"))
    status: Mapped[str] = mapped_column(String(24), default="pending")
    credited: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
