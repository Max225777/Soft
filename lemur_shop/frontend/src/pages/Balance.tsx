import { useState, useEffect } from 'react'
import { api, type Me } from '../api'
import { getT, type Lang } from '../i18n'
import LegalFooter from '../components/LegalFooter'
import BioPromoButton from '../components/BioPromoButton'

interface Props { me: Me | null; lang: Lang; balanceDiff?: number | null; onRefresh?: () => void }

const PRESETS_RUB = [25, 50, 100, 250, 500, 1000]  // СБП — круглі суми в рублях
const PRESETS_USD = [1, 2, 3, 5, 10]               // крипта — круглі долари (≤ ~1000₽)
const PRESETS_STARS = [25, 50, 100, 250, 500]      // Stars — круглі суми
const STARS_PER_USD = 141

const SLIDE_STYLE = `
  @keyframes expand-down {
    from { opacity: 0; transform: translateY(-12px); }
    to   { opacity: 1; transform: translateY(0); }
  }
  @keyframes topup-pop {
    0%   { opacity: 0; transform: translateX(-50%) translateY(-16px) scale(.92); }
    55%  { transform: translateX(-50%) translateY(4px) scale(1.02); }
    100% { opacity: 1; transform: translateX(-50%) translateY(0) scale(1); }
  }
  @keyframes star-spin {
    0%   { transform: rotate(0deg) scale(1); }
    50%  { transform: rotate(20deg) scale(1.3); }
    100% { transform: rotate(0deg) scale(1); }
  }
  @keyframes balance-plus {
    0%   { opacity: 0; transform: translateY(0); }
    20%  { opacity: 1; }
    80%  { opacity: 1; }
    100% { opacity: 0; transform: translateY(-32px); }
  }
`

function ExpandPanel({ children }: { children: React.ReactNode }) {
  return (
    <>
      <style>{SLIDE_STYLE}</style>
      <div style={{
        animation: 'expand-down .25s cubic-bezier(.32,1,.6,1)',
        borderTop: '1px solid var(--border)',
        padding: '14px 16px 16px',
      }}>
        {children}
      </div>
    </>
  )
}

function GroupHeader({ open, onClick, icon, color, title, sub }: {
  open: boolean; onClick: () => void; icon: string; color: string; title: string; sub: string
}) {
  return (
    <button onClick={onClick} style={{
      width: '100%', display: 'flex', alignItems: 'center', gap: 12, textAlign: 'left', cursor: 'pointer',
      background: open ? `linear-gradient(135deg, ${color}26, ${color}0d)` : 'var(--card)',
      border: `1.5px solid ${open ? color : 'var(--border)'}`, borderRadius: 16,
      padding: '14px 16px', marginBottom: 10, color: 'var(--text)',
    }}>
      <div style={{
        width: 42, height: 42, borderRadius: 12, flexShrink: 0, display: 'flex', alignItems: 'center', justifyContent: 'center',
        background: `${color}22`, border: `1px solid ${color}66`, fontWeight: 900, fontSize: 20, color,
      }}>{icon}</div>
      <div style={{ flex: 1 }}>
        <div style={{ fontWeight: 800, fontSize: 15 }}>{title}</div>
        <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>{sub}</div>
      </div>
      <div style={{ color: 'var(--muted)', fontSize: 20, transition: 'transform .2s', transform: open ? 'rotate(90deg)' : '' }}>›</div>
    </button>
  )
}

export default function Balance({ me, lang, balanceDiff, onRefresh }: Props) {
  const T = getT(lang)
  const [open, setOpen] = useState<'crypto' | 'heleket' | 'platega' | 'cashera' | 'stars' | null>(null)
  const [casheraAmount, setCasheraAmount] = useState(0)   // ₽
  const [customRub, setCustomRub] = useState('')
  const [casheraLoading, setCasheraLoading] = useState(false)
  const [casheraError, setCasheraError] = useState<string | null>(null)
  const [casheraUrl, setCasheraUrl] = useState<string | null>(null)
  const [group, setGroup] = useState<'rub' | 'stars' | null>(null)   // розкриті групи методів
  const [casheraCharge, setCasheraCharge] = useState(0)   // ₽ до сплати (з націнкою) — з відповіді бекенду
  // Обмін ₽ → ⭐ (тільки в один бік)
  const [exAmount, setExAmount] = useState('')
  const [exLoading, setExLoading] = useState(false)
  const [exMsg, setExMsg] = useState<{ ok: boolean; text: string } | null>(null)
  const [rubOverride, setRubOverride] = useState<number | null>(null)
  const [starsOverride, setStarsOverride] = useState<number | null>(null)
  // Свіжий me з сервера — скидаємо локальні значення після обміну
  useEffect(() => { setRubOverride(null); setStarsOverride(null) }, [me?.balance_rub, me?.balance_stars])
  const [promoCode, setPromoCode] = useState('')
  const [promoLoading, setPromoLoading] = useState(false)
  const [promoResult, setPromoResult] = useState<{ ok: boolean; stars?: number; error?: string } | null>(null)
  const [cryptoAmount, setCryptoAmount] = useState(0)
  const [customUsd, setCustomUsd] = useState('')
  const [starsCount, setStarsCount] = useState(0)
  const [customStars, setCustomStars] = useState('')
  const [cryptoLoading, setCryptoLoading] = useState(false)
  const [starsLoading, setStarsLoading] = useState(false)
  const [cryptoError, setCryptoError] = useState<string | null>(null)
  const [heleketAmount, setHeleketAmount] = useState(0)
  const [customUsdH, setCustomUsdH] = useState('')
  const [heleketLoading, setHeleketLoading] = useState(false)
  const [heleketError, setHeleketError] = useState<string | null>(null)
  const [plategaAmount, setPlategaAmount] = useState(0)
  const [customUsdP, setCustomUsdP] = useState('')
  const [plategaLoading, setPlategaLoading] = useState(false)
  const [plategaError, setPlategaError] = useState<string | null>(null)
  const [starsError, setStarsError] = useState<string | null>(null)
  const [topupSuccess, setTopupSuccess] = useState<number | null>(null)

  if (!me) return <div className="page"><p className="muted">{T.loading}</p></div>

  const stars = starsOverride ?? me.balance_stars
  const rrub = me.rate_rub || 0
  const usdRub = (usd: number) => Math.round(usd * rrub).toLocaleString('ru-RU')  // $ → ₽ (для показу)
  // СБП (Cashera): націнка провайдера додається ЗВЕРХУ.
  // rubToStars(X) — скільки ⭐ впаде на баланс за БАЗОВУ суму X₽ (за актуальним курсом, без націнки).
  // chargeRub(X)  — скільки ₽ реально ПЛАТИТЬ користувач: X*(1+націнка%).
  const casheraFeePct = me.cashera_fee_pct ?? 0
  const rubToStars = (rub: number) =>
    (rrub > 0 && rub > 0) ? Math.floor((rub / rrub) / 0.013 + 1e-9) : 0
  const chargeRub = (rub: number) =>
    rub > 0 ? Math.round(rub * (1 + casheraFeePct / 100)) : 0

  // Рублёвий баланс + обмін
  const rubBal = rubOverride ?? (me.balance_rub ?? 0)
  const fmtR = (n: number) => (Math.floor(n * 100) / 100).toLocaleString('ru-RU')
  const exRub = Math.max(0, parseFloat(exAmount) || 0)
  const exStars = rubToStars(exRub)
  const canExchange = !exLoading && exRub > 0 && exRub <= rubBal && exStars > 0
  async function doExchange() {
    if (!canExchange) return
    setExLoading(true); setExMsg(null)
    try {
      const r = await api.exchange(exRub)
      setRubOverride(r.balance_rub); setStarsOverride(r.balance_stars)
      setExAmount('')
      setExMsg({ ok: true, text: (lang === 'en' ? 'Done: ' : 'Готово: ') + `−${fmtR(r.spent_rub)} ₽ → +⭐${r.stars}` })
      onRefresh?.()
    } catch (e: any) {
      const m = e?.message ?? ''
      setExMsg({ ok: false, text:
        m === 'insufficient_balance' ? (lang === 'en' ? 'Not enough rubles' : lang === 'ua' ? 'Недостатньо рублів' : 'Недостаточно рублей')
        : m.includes('rate') ? (lang === 'en' ? 'Rate unavailable, try later' : 'Курс недоступен, попробуйте позже')
        : m === 'amount_too_small' ? (lang === 'en' ? 'Amount too small' : 'Слишком маленькая сумма')
        : (lang === 'en' ? 'Exchange error' : 'Ошибка обмена') })
    } finally { setExLoading(false) }
  }

  const payLabel = lang === 'ru' ? 'Пополнить' : lang === 'ua' ? 'Поповнити' : 'Pay'
  const afterLabel = lang === 'ru' ? 'Баланс зачисляется автоматически' : lang === 'ua' ? 'Баланс зараховується автоматично' : 'Balance credited automatically'

  async function payCrypto(amount: number) {
    if (amount < 0.1) return
    setCryptoLoading(true); setCryptoError(null)
    try {
      const { url } = await api.cryptoCreate(amount)
      if (window.Telegram?.WebApp) window.Telegram.WebApp.openLink(url)
      else window.open(url, '_blank')
    } catch (e: any) { setCryptoError(e.message ?? 'Error') }
    finally { setCryptoLoading(false) }
  }

  async function payHeleket(amount: number) {
    if (amount < 0.1) return
    setHeleketLoading(true); setHeleketError(null)
    try {
      const { url } = await api.heleketCreate(amount)
      if (window.Telegram?.WebApp) window.Telegram.WebApp.openLink(url)
      else window.open(url, '_blank')
    } catch (e: any) { setHeleketError(e.message ?? 'Error') }
    finally { setHeleketLoading(false) }
  }

  async function payStars(count: number) {
    if (count < 1 || starsLoading) return
    setStarsLoading(true); setStarsError(null)
    try {
      const { invoice_url } = await api.starsInvoice(count)
      if (window.Telegram?.WebApp) {
        // openInvoice повертається ОДРАЗУ — НЕ ставити setStarsLoading(false) у finally.
        // Кнопка лишається заблокованою до завершення платежу (paid/cancelled/failed).
        window.Telegram.WebApp.openInvoice(invoice_url, status => {
          setStarsLoading(false)
          if (status === 'paid') {
            setOpen(null)
            setTopupSuccess(count)
            setTimeout(() => setTopupSuccess(null), 4000)
          } else if (status === 'cancelled' || status === 'failed') {
            setStarsError(T.stars_failed)
          }
        })
      } else {
        window.open(invoice_url, '_blank')
        setStarsLoading(false)
      }
    } catch (e: any) {
      setStarsError(e.message ?? 'Error')
      setStarsLoading(false)
    }
  }

  async function redeemPromo() {
    if (!promoCode.trim() || promoLoading) return
    setPromoLoading(true); setPromoResult(null)
    try {
      const res = await api.promoRedeem(promoCode.trim())
      setPromoResult({ ok: true, stars: res.stars })
      setPromoCode('')
    } catch (e: any) {
      const msg = e.message ?? ''
      const errText =
        msg === 'promo_not_found'    ? (lang === 'ru' ? 'Промокод не найден' : lang === 'ua' ? 'Промокод не знайдено' : 'Promo code not found') :
        msg === 'promo_limit_reached' ? (lang === 'ru' ? 'Промокод уже исчерпан' : lang === 'ua' ? 'Промокод вичерпано' : 'Promo code exhausted') :
        msg === 'promo_already_used'  ? (lang === 'ru' ? 'Вы уже использовали этот промокод' : lang === 'ua' ? 'Ви вже використали цей промокод' : 'Already used') :
        (lang === 'ru' ? 'Ошибка активации' : lang === 'ua' ? 'Помилка активації' : 'Activation error')
      setPromoResult({ ok: false, error: errText })
    } finally { setPromoLoading(false) }
  }

  function toggleCrypto() {
    if (open === 'crypto') { setOpen(null); return }
    setCryptoError(null); setCryptoAmount(0); setCustomUsd(''); setOpen('crypto')
  }
  function toggleHeleket() {
    if (open === 'heleket') { setOpen(null); return }
    setHeleketError(null); setHeleketAmount(0); setCustomUsdH(''); setOpen('heleket')
  }
  async function payPlatega(amount: number) {
    if (amount < 0.1) return
    setPlategaLoading(true); setPlategaError(null)
    try {
      const { url } = await api.plategaCreate(amount)
      if (window.Telegram?.WebApp) window.Telegram.WebApp.openLink(url)
      else window.open(url, '_blank')
    } catch (e: any) { setPlategaError(e.message ?? 'Error') }
    finally { setPlategaLoading(false) }
  }
  async function payCashera(amount_rub: number) {
    if (amount_rub < 10 || casheraLoading) return
    setCasheraLoading(true); setCasheraError(null); setCasheraUrl(null)
    try {
      const { url, charge_rub } = await api.casheraCreate(amount_rub)
      // Прямая ссылка-кнопка (referrerPolicy=origin) — рендерим <a>, не openLink,
      // чтобы форма оплаты получила origin в Referer (требование Cashera).
      setCasheraCharge(charge_rub)
      setCasheraUrl(url)
    } catch (e: any) {
      const m = e?.message ?? 'Error'
      setCasheraError(
        m.includes('not configured') ? (lang === 'ru' ? 'СБП временно недоступно' : lang === 'ua' ? 'СБП тимчасово недоступно' : 'SBP temporarily unavailable')
        : m.includes('rate') ? (lang === 'ru' ? 'Курс недоступен, попробуйте позже' : lang === 'ua' ? 'Курс недоступний, спробуйте пізніше' : 'Rate unavailable, try later')
        : (lang === 'ru' ? 'Ошибка создания счёта' : lang === 'ua' ? 'Помилка створення рахунку' : 'Failed to create invoice'))
    } finally { setCasheraLoading(false) }
  }
  function toggleCashera() {
    if (open === 'cashera') { setOpen(null); return }
    setCasheraError(null); setCasheraAmount(0); setCustomRub(''); setCasheraUrl(null); setOpen('cashera')
  }
  function togglePlatega() {
    if (open === 'platega') { setOpen(null); return }
    setPlategaError(null); setPlategaAmount(0); setCustomUsdP(''); setOpen('platega')
  }
  function toggleStars() {
    if (open === 'stars') { setOpen(null); return }
    setStarsError(null); setStarsCount(0); setCustomStars(''); setOpen('stars')
  }

  const inputStyle: React.CSSProperties = {
    width: '100%', background: 'var(--card2)', border: '1px solid var(--border)',
    borderRadius: 12, padding: '11px 14px', color: 'var(--text)',
    fontSize: 15, outline: 'none', boxSizing: 'border-box',
  }

  const presetBtn = (active: boolean): React.CSSProperties => ({
    background: active ? 'rgba(46,124,246,.14)' : 'var(--card2)',
    border: `1px solid ${active ? 'rgba(46,124,246,.45)' : 'var(--border)'}`,
    borderRadius: 12, padding: '11px 4px', cursor: 'pointer',
    fontWeight: 800, fontSize: 15,
    color: active ? '#7DB4FF' : 'var(--text)',
    width: '100%',
  })

  return (
    <div className="page" style={{ paddingTop: 12 }}>
      <style>{SLIDE_STYLE}</style>

      {/* Success toast */}
      {topupSuccess && (
        <div style={{
          position: 'fixed', top: 24, left: '50%', zIndex: 999,
          animation: 'topup-pop .45s cubic-bezier(.32,1,.6,1)',
          background: 'linear-gradient(135deg, #1a180a, #1a1600)',
          border: '2px solid rgba(255,184,48,.6)',
          borderRadius: 18, padding: '14px 22px',
          display: 'flex', alignItems: 'center', gap: 14,
          boxShadow: '0 8px 40px rgba(0,0,0,.7)',
          transform: 'translateX(-50%)',
          pointerEvents: 'none',
        }}>
          <span style={{ fontSize: 32, animation: 'star-spin .6s ease' }}>⭐</span>
          <div>
            <div style={{ fontWeight: 800, fontSize: 16, color: '#FFB830' }}>
              +{topupSuccess} {lang === 'ru' ? 'звёзд зачислено!' : lang === 'ua' ? 'зірок зараховано!' : 'Stars credited!'}
            </div>
            <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>
              {lang === 'ru' ? 'Баланс обновится при следующем открытии' : lang === 'ua' ? 'Баланс оновиться при наступному відкритті' : 'Balance updates on next open'}
            </div>
          </div>
        </div>
      )}

      <h1 style={{ marginBottom: 16 }}>{T.balance}</h1>

      {/* Два баланси: зірки + рублі */}
      <div style={{
        background: 'radial-gradient(130% 100% at 15% 0%, rgba(226,55,68,.16) 0%, transparent 55%), var(--card)',
        border: '1px solid rgba(226,55,68,.3)',
        borderRadius: 20, padding: '18px 16px', marginBottom: 14,
        position: 'relative', overflow: 'hidden',
      }}>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 12 }}>
          <div style={{ fontSize: 11, color: 'var(--muted)', letterSpacing: 1 }}>{T.balance.toUpperCase()}</div>
          <BioPromoButton lang={lang} />
        </div>
        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 10 }}>
          <div style={{ background: 'rgba(0,0,0,.22)', border: '1px solid var(--border)', borderRadius: 14, padding: '12px 12px', position: 'relative' }}>
            <div style={{ fontSize: 12, color: 'var(--muted)' }}>⭐ {lang === 'en' ? 'Stars' : lang === 'ua' ? 'Зірки' : 'Звёзды'}</div>
            <div className="balance-glow" style={{ fontWeight: 800, fontSize: 26, color: 'var(--orange)', marginTop: 4, lineHeight: 1 }}>⭐{stars}</div>
            {balanceDiff ? (
              <span style={{
                position: 'absolute', top: 6, right: 8, color: '#4cff8f', fontWeight: 800, fontSize: 14,
                animation: 'balance-plus 2.5s ease forwards', pointerEvents: 'none',
              }}>+{balanceDiff}⭐</span>
            ) : null}
          </div>
          <div style={{ background: 'rgba(0,0,0,.22)', border: '1px solid var(--border)', borderRadius: 14, padding: '12px 12px' }}>
            <div style={{ fontSize: 12, color: 'var(--muted)' }}>₽ {lang === 'en' ? 'Rubles' : lang === 'ua' ? 'Рублі' : 'Рубли'}</div>
            <div style={{ fontWeight: 800, fontSize: 26, color: '#fff', marginTop: 4, lineHeight: 1 }}>{fmtR(rubBal)} ₽</div>
          </div>
        </div>

        {/* Обмін ₽ → ⭐ */}
        <div style={{ marginTop: 12, background: 'rgba(0,0,0,.18)', border: '1px dashed rgba(255,255,255,.18)', borderRadius: 14, padding: '12px 12px' }}>
          <div style={{ fontWeight: 700, fontSize: 14, marginBottom: 4 }}>
            💱 {lang === 'en' ? 'Exchange ₽ → ⭐' : lang === 'ua' ? 'Обмін ₽ → ⭐' : 'Обмен ₽ → ⭐'}
          </div>
          <div style={{ fontSize: 11.5, color: 'var(--muted)', marginBottom: 8 }}>
            {lang === 'en' ? 'One-way only: stars cannot be exchanged back to rubles.'
              : lang === 'ua' ? 'Тільки в один бік: зірки назад у рублі не обмінюються.'
              : 'Только в одну сторону: звёзды обратно в рубли не обмениваются.'}
          </div>
          <div style={{ display: 'flex', gap: 8 }}>
            <input
              type="number" min="1" inputMode="decimal"
              placeholder={lang === 'en' ? 'Amount ₽' : 'Сумма ₽'}
              value={exAmount}
              onChange={e => { setExAmount(e.target.value); setExMsg(null) }}
              style={{ ...inputStyle, flex: 1, padding: '10px 12px' }}
            />
            <button onClick={() => { setExAmount(String(Math.floor(rubBal))); setExMsg(null) }}
              style={{ ...presetBtn(false), width: 'auto', padding: '0 12px', fontSize: 13 }}>
              {lang === 'en' ? 'All' : 'Все'}
            </button>
          </div>
          {exRub > 0 && rrub > 0 && (
            <div style={{ fontSize: 13, color: '#FF6B6B', fontWeight: 600, margin: '8px 0 0', textAlign: 'center' }}>
              {fmtR(exRub)} ₽ → <b>⭐{exStars}</b>
            </div>
          )}
          {exMsg && <div style={{ fontSize: 13, marginTop: 8, textAlign: 'center', color: exMsg.ok ? '#4ade80' : '#ff6b6b' }}>{exMsg.text}</div>}
          <button className="btn btn-primary" disabled={!canExchange}
            onClick={doExchange}
            style={{ marginTop: 10, background: 'linear-gradient(135deg, #e23744, #b3122a)', opacity: canExchange ? 1 : .5 }}>
            {exLoading ? '⏳...' : (lang === 'en' ? 'Exchange' : lang === 'ua' ? 'Обміняти' : 'Обменять')}
          </button>
        </div>
      </div>

      {/* Section label */}
      <div style={{ fontSize: 11, color: 'var(--muted)', letterSpacing: 1, marginBottom: 8, paddingLeft: 4 }}>
        {lang === 'ru' ? 'СПОСОБЫ ПОПОЛНЕНИЯ' : lang === 'ua' ? 'СПОСОБИ ПОПОВНЕННЯ' : 'TOP UP METHODS'}
      </div>

      {/* ── Пополнение РУБЛЁВОГО баланса (все методы, кроме звёзд) ── */}
      <GroupHeader
        open={group === 'rub'} onClick={() => setGroup(group === 'rub' ? null : 'rub')}
        icon="₽" color="#e23744"
        title={lang === 'en' ? 'Top up ruble balance' : lang === 'ua' ? 'Поповнити рублёвий баланс' : 'Пополнить рублёвый баланс'}
        sub={lang === 'en' ? 'SBP · CryptoBot · Heleket' : 'СБП · CryptoBot · Heleket'}
      />
      {group === 'rub' && (
        <div style={{ animation: 'expand-down .25s cubic-bezier(.32,1,.6,1)', marginBottom: 12 }}>
        {/* СБП (Cashera) card */}
        <div style={{
          background: 'linear-gradient(135deg, rgba(226,55,68,.08), rgba(226,55,68,.03))',
          border: '1px solid rgba(226,55,68,.22)',
          borderRadius: 14, marginBottom: 8, overflow: 'hidden',
        }}>
          <div
            style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '14px 16px', cursor: 'pointer' }}
            onClick={toggleCashera}
          >
            <div style={{
              width: 38, height: 38, borderRadius: 11, flexShrink: 0,
              background: 'rgba(226,55,68,.15)', border: '1px solid rgba(226,55,68,.3)',
              display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 20,
            }}>🏦</div>
            <div style={{ flex: 1 }}>
              <div style={{ fontWeight: 700, fontSize: 15, color: '#FF6B6B' }}>СБП</div>
              <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>
                {lang === 'ru' ? 'Оплата картой РФ · рубли' : lang === 'ua' ? 'Оплата карткою РФ · рублі' : 'SBP · rubles'}
              </div>
            </div>
            <div style={{ color: 'var(--muted)', fontSize: 18, transition: 'transform .2s', transform: open === 'cashera' ? 'rotate(90deg)' : '' }}>›</div>
          </div>

          {open === 'cashera' && (
            <ExpandPanel>
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: 8, marginBottom: 10 }}>
                {PRESETS_RUB.map(p => (
                  <button key={p} onClick={() => { setCasheraAmount(p); setCustomRub(''); setCasheraUrl(null) }}
                    style={presetBtn(casheraAmount === p && !customRub)}>{p} ₽</button>
                ))}
              </div>
              <input
                type="number" min="10" step="10"
                placeholder={lang === 'ua' ? 'Сума від 10 ₽' : lang === 'ru' ? 'Сумма от 10 ₽' : 'Amount from 10 ₽'}
                value={customRub}
                onChange={e => { setCustomRub(e.target.value); setCasheraAmount(parseFloat(e.target.value) || 0); setCasheraUrl(null) }}
                style={{ ...inputStyle, marginBottom: casheraAmount >= 10 ? 6 : 10 }}
              />
              {casheraAmount >= 10 && rrub > 0 && (
                <div style={{ fontSize: 13, color: '#FF6B6B', fontWeight: 600, marginBottom: 10, textAlign: 'center', lineHeight: 1.5 }}>
                  <div>
                    <b>+{casheraAmount} ₽</b> {lang === 'en' ? 'to ruble balance' : lang === 'ua' ? 'на рублёвий баланс' : 'на рублёвый баланс'}
                  </div>
                  {casheraFeePct > 0 && (
                    <div style={{ color: '#fff' }}>
                      {lang === 'en' ? 'to pay' : lang === 'ua' ? 'до сплати' : 'к оплате'}{' '}
                      <b>{chargeRub(casheraAmount)} ₽</b>
                      <span style={{ color: 'var(--muted)', fontWeight: 400 }}>
                        {' '}({lang === 'en' ? 'markup' : lang === 'ua' ? 'націнка' : 'наценка'} {casheraFeePct}%)
                      </span>
                    </div>
                  )}
                </div>
              )}
              {casheraError && <div style={{ marginBottom: 8, fontSize: 13, color: 'var(--red)' }}>{casheraError}</div>}
              {casheraUrl ? (
                <>
                  <a
                    href={casheraUrl}
                    target="_blank"
                    rel="noopener"
                    referrerPolicy="origin"
                    className="btn btn-primary"
                    style={{ display: 'flex', background: 'linear-gradient(135deg, #e23744, #b3122a)', textDecoration: 'none' }}
                  >
                    {lang === 'ru' ? `Оплатить ${casheraCharge} ₽` : lang === 'ua' ? `Сплатити ${casheraCharge} ₽` : `Pay ${casheraCharge} ₽`} →
                  </a>
                  <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 8, textAlign: 'center' }}>{afterLabel}</div>
                </>
              ) : (
                <button className="btn btn-primary" disabled={casheraAmount < 10 || casheraLoading}
                  onClick={() => payCashera(casheraAmount)}
                  style={{ background: 'linear-gradient(135deg, #e23744, #b3122a)' }}>
                  {casheraLoading ? '⏳...' : casheraAmount >= 10
                    ? (lang === 'ru' ? `Оплатить ${chargeRub(casheraAmount)} ₽` : lang === 'ua' ? `Сплатити ${chargeRub(casheraAmount)} ₽` : `Pay ${chargeRub(casheraAmount)} ₽`)
                    : (lang === 'ru' ? 'Выберите сумму' : lang === 'ua' ? 'Оберіть суму' : 'Choose amount')}
                </button>
              )}
            </ExpandPanel>
          )}
        </div>

        {/* Crypto card */}
        <div style={{
          background: 'linear-gradient(135deg, rgba(38,161,123,.08), rgba(38,161,123,.03))',
          border: '1px solid rgba(38,161,123,.22)',
          borderRadius: 14, marginBottom: 8, overflow: 'hidden',
        }}>
          <div
            style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '14px 16px', cursor: 'pointer' }}
            onClick={toggleCrypto}
          >
            <div style={{
              width: 38, height: 38, borderRadius: 11, flexShrink: 0,
              background: 'rgba(38,161,123,.15)', border: '1px solid rgba(38,161,123,.3)',
              display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 20,
            }}>💎</div>
            <div style={{ flex: 1 }}>
              <div style={{ fontWeight: 700, fontSize: 15, color: '#26A17B' }}>CryptoBot USDT</div>
              <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>
                {lang === 'ru' ? 'Криптовалюта' : lang === 'ua' ? 'Криптовалюта' : 'Cryptocurrency'} · @CryptoBot · TON
              </div>
            </div>
            <div style={{ color: 'var(--muted)', fontSize: 18, transition: 'transform .2s', transform: open === 'crypto' ? 'rotate(90deg)' : '' }}>›</div>
          </div>

          {open === 'crypto' && (
            <ExpandPanel>
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: 8, marginBottom: 10 }}>
                {PRESETS_USD.map(p => (
                  <button key={p} onClick={() => { setCryptoAmount(p); setCustomUsd('') }}
                    style={{ ...presetBtn(cryptoAmount === p && !customUsd), lineHeight: 1.3 }}>
                    <div>${p}</div>
                    <div style={{ fontSize: 11, fontWeight: 600, opacity: 0.7 }}>(≈{Math.round(p * rrub)} ₽)</div>
                  </button>
                ))}
              </div>
              <input
                type="number" min="0.1" step="0.1"
                placeholder={lang === 'ua' ? 'Сума від $0.10' : lang === 'ru' ? 'Сумма от $0.10' : 'Amount from $0.10'}
                value={customUsd}
                onChange={e => { setCustomUsd(e.target.value); setCryptoAmount(parseFloat(e.target.value) || 0) }}
                style={{ ...inputStyle, marginBottom: cryptoAmount > 0 ? 6 : 10 }}
              />
              {cryptoAmount > 0 && (
                <div style={{ fontSize: 13, color: '#26A17B', fontWeight: 600, marginBottom: 10, textAlign: 'center' }}>
                  ${cryptoAmount.toFixed(2)} <b>(≈{Math.round(cryptoAmount * rrub)} ₽)</b>
                </div>
              )}
              {cryptoError && <div style={{ marginBottom: 8, fontSize: 13, color: 'var(--red)' }}>{cryptoError}</div>}
              <button className="btn btn-primary" disabled={cryptoAmount < 0.1 || cryptoLoading}
                onClick={() => payCrypto(cryptoAmount)}
                style={{ background: 'linear-gradient(135deg, #26A17B, #1a7a5e)' }}>
                {cryptoLoading ? '⏳...' : cryptoAmount >= 0.1
                  ? `${payLabel} $${cryptoAmount.toFixed(2)} (⭐${Math.round(cryptoAmount / 0.013)})`
                  : payLabel}
              </button>
              <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 8, textAlign: 'center' }}>{afterLabel}</div>
            </ExpandPanel>
          )}
        </div>

        {/* Heleket card */}
        <div style={{
          background: 'linear-gradient(135deg, rgba(99,102,241,.08), rgba(99,102,241,.03))',
          border: '1px solid rgba(99,102,241,.22)',
          borderRadius: 14, marginBottom: 8, overflow: 'hidden',
        }}>
          <div
            style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '14px 16px', cursor: 'pointer' }}
            onClick={toggleHeleket}
          >
            <div style={{
              width: 38, height: 38, borderRadius: 11, flexShrink: 0,
              background: 'rgba(99,102,241,.15)', border: '1px solid rgba(99,102,241,.3)',
              display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 20,
            }}>🪙</div>
            <div style={{ flex: 1 }}>
              <div style={{ fontWeight: 700, fontSize: 15, color: '#818cf8' }}>Heleket</div>
              <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>
                {lang === 'ru' ? 'Криптовалюта' : lang === 'ua' ? 'Криптовалюта' : 'Cryptocurrency'} · USDT · BTC · TON
              </div>
            </div>
            <div style={{ color: 'var(--muted)', fontSize: 18, transition: 'transform .2s', transform: open === 'heleket' ? 'rotate(90deg)' : '' }}>›</div>
          </div>

          {open === 'heleket' && (
            <ExpandPanel>
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: 8, marginBottom: 10 }}>
                {PRESETS_USD.map(p => (
                  <button key={p} onClick={() => { setHeleketAmount(p); setCustomUsdH('') }}
                    style={{ ...presetBtn(heleketAmount === p && !customUsdH), lineHeight: 1.3 }}>
                    <div>${p}</div>
                    <div style={{ fontSize: 11, fontWeight: 600, opacity: 0.7 }}>(≈{Math.round(p * rrub)} ₽)</div>
                  </button>
                ))}
              </div>
              <input
                type="number" min="0.1" step="0.1"
                placeholder={lang === 'ua' ? 'Сума від $0.10' : lang === 'ru' ? 'Сумма от $0.10' : 'Amount from $0.10'}
                value={customUsdH}
                onChange={e => { setCustomUsdH(e.target.value); setHeleketAmount(parseFloat(e.target.value) || 0) }}
                style={{ ...inputStyle, marginBottom: heleketAmount > 0 ? 6 : 10 }}
              />
              {heleketAmount > 0 && (
                <div style={{ fontSize: 13, color: '#818cf8', fontWeight: 600, marginBottom: 10, textAlign: 'center' }}>
                  ${heleketAmount.toFixed(2)} <b>(≈{Math.round(heleketAmount * rrub)} ₽)</b>
                </div>
              )}
              {heleketError && <div style={{ marginBottom: 8, fontSize: 13, color: 'var(--red)' }}>{heleketError}</div>}
              <button className="btn btn-primary" disabled={heleketAmount < 0.1 || heleketLoading}
                onClick={() => payHeleket(heleketAmount)}
                style={{ background: 'linear-gradient(135deg, #6366f1, #4f46e5)' }}>
                {heleketLoading ? '⏳...' : heleketAmount >= 0.1
                  ? `${payLabel} $${heleketAmount.toFixed(2)} (⭐${Math.round(heleketAmount / 0.013)})`
                  : payLabel}
              </button>
              <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 8, textAlign: 'center' }}>{afterLabel}</div>
            </ExpandPanel>
          )}
        </div>

        </div>
      )}

      {/* ── Пополнение ЗВЁЗДНОГО баланса (только Telegram Stars) ── */}
      <GroupHeader
        open={group === 'stars'} onClick={() => setGroup(group === 'stars' ? null : 'stars')}
        icon="⭐" color="#FFB830"
        title={lang === 'en' ? 'Top up stars balance' : lang === 'ua' ? 'Поповнити зірковий баланс' : 'Пополнить звёздный баланс'}
        sub="Telegram Stars"
      />
      {group === 'stars' && (
        <div style={{ animation: 'expand-down .25s cubic-bezier(.32,1,.6,1)', marginBottom: 12 }}>
        {/* Stars card */}
        <div style={{
          background: 'linear-gradient(135deg, rgba(255,184,48,.08), rgba(255,184,48,.03))',
          border: '1px solid rgba(255,184,48,.22)',
          borderRadius: 14, marginBottom: 8, overflow: 'hidden',
        }}>
          <div
            style={{ display: 'flex', alignItems: 'center', gap: 12, padding: '14px 16px', cursor: 'pointer' }}
            onClick={toggleStars}
          >
            <div style={{
              width: 38, height: 38, borderRadius: 11, flexShrink: 0,
              background: 'rgba(255,184,48,.15)', border: '1px solid rgba(255,184,48,.3)',
              display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 20,
            }}>⭐</div>
            <div style={{ flex: 1 }}>
              <div style={{ fontWeight: 700, fontSize: 15, color: '#FFB830' }}>Telegram Stars</div>
              <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 2 }}>
                {lang === 'ru' ? 'Оплата звёздами Telegram' : lang === 'ua' ? 'Оплата зірками Telegram' : 'Pay with Telegram Stars'}
              </div>
            </div>
            <div style={{ color: 'var(--muted)', fontSize: 18, transition: 'transform .2s', transform: open === 'stars' ? 'rotate(90deg)' : '' }}>›</div>
          </div>

          {open === 'stars' && (
            <ExpandPanel>
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(5, 1fr)', gap: 6, marginBottom: 10 }}>
                {PRESETS_STARS.map(s => (
                  <button key={s} onClick={() => { setStarsCount(s); setCustomStars(String(s)) }}
                    style={presetBtn(customStars === String(s))}>
                    ⭐{s}
                  </button>
                ))}
              </div>
              <input
                type="number" min="1" step="1"
                placeholder={lang === 'ru' ? 'Кол-во звёзд (⭐)' : lang === 'ua' ? 'Кількість зірок (⭐)' : 'Stars amount (⭐)'}
                value={customStars}
                onChange={e => {
                  const s = Math.max(0, parseInt(e.target.value) || 0)
                  setCustomStars(e.target.value)
                  setStarsCount(s)
                }}
                style={{ ...inputStyle, marginBottom: 10 }}
              />
              {starsError && <div style={{ marginBottom: 8, fontSize: 13, color: 'var(--red)' }}>{starsError}</div>}
              <button className="btn btn-primary" disabled={starsCount < 1 || starsLoading}
                onClick={() => payStars(starsCount)}
                style={{ background: 'linear-gradient(135deg, #FFB830, #e09000)' }}>
                {starsLoading ? '⏳...' : starsCount >= 1 ? `${payLabel} ⭐${starsCount}` : payLabel}
              </button>
              <div style={{ fontSize: 12, color: 'var(--muted)', marginTop: 8, textAlign: 'center' }}>
                {lang === 'ru' ? 'Оплата через Telegram Stars' : lang === 'ua' ? 'Оплата через Telegram Stars' : 'Pay via Telegram Stars'}
              </div>
            </ExpandPanel>
          )}
        </div>

        </div>
      )}

      {/* Promo code */}
      <div style={{ fontSize: 11, color: 'var(--muted)', letterSpacing: 1, margin: '16px 0 8px', paddingLeft: 4 }}>
        {lang === 'ru' ? 'ПРОМОКОД' : lang === 'ua' ? 'ПРОМОКОД' : 'PROMO CODE'}
      </div>
      <div style={{
        background: 'linear-gradient(135deg, rgba(46,124,246,.07), rgba(46,124,246,.02))',
        border: '1px solid rgba(46,124,246,.22)',
        borderRadius: 14, padding: '14px 16px',
      }}>
        <input
          type="text"
          placeholder={lang === 'ru' ? 'Введите промокод...' : lang === 'ua' ? 'Введіть промокод...' : 'Enter promo code...'}
          value={promoCode}
          onChange={e => { setPromoCode(e.target.value); setPromoResult(null) }}
          onKeyDown={e => e.key === 'Enter' && redeemPromo()}
          style={{
            width: '100%', background: 'var(--card2)', border: '1px solid var(--border)',
            borderRadius: 10, padding: '13px 16px', color: 'var(--text)',
            fontSize: 16, fontWeight: 700, letterSpacing: 2, outline: 'none',
            boxSizing: 'border-box', marginBottom: 10, textAlign: 'center',
          }}
        />
        <button
          className="btn btn-primary"
          style={{ width: '100%', fontSize: 15, padding: '13px' }}
          disabled={!promoCode.trim() || promoLoading}
          onClick={redeemPromo}
        >
          {promoLoading ? '⏳ ...' : (lang === 'ru' ? '🎟 Активировать промокод' : lang === 'ua' ? '🎟 Активувати промокод' : '🎟 Activate promo code')}
        </button>
        {promoResult?.ok && (
          <div style={{ marginTop: 10, padding: '10px 14px', background: 'rgba(76,175,114,.12)', border: '1px solid rgba(76,175,114,.3)', borderRadius: 10, color: '#4CAF72', fontWeight: 700, fontSize: 14 }}>
            ✅ +{promoResult.stars}⭐ {lang === 'ru' ? 'начислено!' : lang === 'ua' ? 'зараховано!' : 'credited!'}
          </div>
        )}
        {promoResult?.error && (
          <div style={{ marginTop: 10, padding: '10px 14px', background: 'rgba(255,59,48,.08)', border: '1px solid rgba(255,59,48,.25)', borderRadius: 10, color: 'var(--red)', fontSize: 13 }}>
            ❌ {promoResult.error}
          </div>
        )}
      </div>

      <LegalFooter />
    </div>
  )
}
