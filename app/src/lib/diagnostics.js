/**
 * Діагностика сховища та підписки.
 *
 * Навіщо: якщо Chrome стирає дані сайту, разом із ними зникають PIN-розблокування,
 * сервіс-воркер і push-підписка — і сповіщення мовчки перестають приходити.
 * Цей модуль фіксує такі моменти в таблиці device_events, щоб потім було видно,
 * коли саме це сталося і за яких умов (браузер, режим запуску, чи було сховище
 * постійним).
 *
 * Що пишеться в базу (лише за зміни, не при кожному відкритті):
 *   storage_reset — у localStorage немає мітки «епохи», хоча PIN уже колись
 *                   створювали: сховище стерто або сайт відкрито в іншому браузері
 *   resubscribed  — дозвіл є, а підписки не було: застосунок створив нову
 *   state         — змінився стан (постійне сховище, режим запуску, браузер,
 *                   дозвіл, наявність підписки)
 *   sw_resubscribed / sw_resubscribe_failed — пише sw.js
 *
 * localStorage: mm_epoch — мітка поточної «епохи» сховища, mm_diag — останній
 * надісланий стан. Жодного контенту, лише службові мітки.
 */
import { sb } from './supabase.js'

const EPOCH_KEY = 'mm_epoch'
const SNAP_KEY = 'mm_diag'
const UNLOCK_KEY = 'mm_unlock' // ключ із pin.js: зникає разом зі сховищем

let openRecorded = false

// ── Збір стану ──────────────────────────────────────────────

function safeGet(key) {
  try {
    return localStorage.getItem(key)
  } catch {
    return null
  }
}

function safeSet(key, value) {
  try {
    localStorage.setItem(key, value)
  } catch {
    // приватний режим або сховище недоступне — не критично
  }
}

/** Мітка поточної епохи сховища: { id, startedAt } або null */
export function readEpoch() {
  try {
    const parsed = JSON.parse(safeGet(EPOCH_KEY) || 'null')
    return parsed && parsed.id ? parsed : null
  } catch {
    return null
  }
}

function startEpoch() {
  const id =
    (crypto.randomUUID && crypto.randomUUID()) ||
    `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
  const epoch = { id, startedAt: new Date().toISOString() }
  safeSet(EPOCH_KEY, JSON.stringify(epoch))
  return epoch
}

/** «Chrome 158», «Samsung Internet 27», «Safari 18»… */
export function browserName(ua = navigator.userAgent) {
  const rules = [
    [/SamsungBrowser\/(\d+)/, 'Samsung Internet'],
    [/EdgA?\/(\d+)/, 'Edge'],
    [/OPR\/(\d+)/, 'Opera'],
    [/Firefox\/(\d+)/, 'Firefox'],
    [/FxiOS\/(\d+)/, 'Firefox'],
    [/CriOS\/(\d+)/, 'Chrome (iOS)'],
    [/Chrome\/(\d+)/, 'Chrome'],
    [/Version\/(\d+).*Safari/, 'Safari'],
  ]
  for (const [re, name] of rules) {
    const m = ua.match(re)
    if (m) return `${name} ${m[1]}${/; wv\)/.test(ua) ? ' (WebView)' : ''}`
  }
  return 'невідомий браузер'
}

/** 'standalone' — встановлений застосунок, 'browser' — вкладка браузера */
export function displayMode() {
  for (const mode of ['standalone', 'fullscreen', 'minimal-ui']) {
    if (window.matchMedia?.(`(display-mode: ${mode})`).matches) return mode
  }
  if (window.navigator.standalone === true) return 'standalone'
  return 'browser'
}

async function persistedState() {
  try {
    return navigator.storage?.persisted ? await navigator.storage.persisted() : null
  } catch {
    return null
  }
}

async function hasSubscription() {
  try {
    if (!('serviceWorker' in navigator) || !('PushManager' in window)) return null
    const reg = await navigator.serviceWorker.getRegistration()
    if (!reg) return false
    return Boolean(await reg.pushManager.getSubscription())
  } catch {
    return null
  }
}

/** Повний знімок стану — для екрана «Діагностика» і подій */
export async function collectDiagnostics() {
  let usage = null
  let quota = null
  try {
    const est = await navigator.storage?.estimate?.()
    usage = est?.usage ?? null
    quota = est?.quota ?? null
  } catch {
    // немає API — пропускаємо
  }
  return {
    persisted: await persistedState(),
    displayMode: displayMode(),
    browser: browserName(),
    permission: 'Notification' in window ? Notification.permission : 'unsupported',
    subscribed: await hasSubscription(),
    swControlled: Boolean(navigator.serviceWorker?.controller),
    epoch: readEpoch(),
    usage,
    quota,
  }
}

// ── Журнал подій ────────────────────────────────────────────

/** Записує подію в device_events. Ніколи не кидає помилку. */
export async function logEvent(kind, details = {}) {
  try {
    await sb.from('device_events').insert({
      kind,
      epoch: readEpoch()?.id ?? null,
      details: { ...details, ua: navigator.userAgent.slice(0, 250) },
    })
  } catch {
    // журнал — допоміжний; без нього застосунок працює так само
  }
}

/** Останні події для екрана «Діагностика» */
export async function loadRecentEvents(limit = 6) {
  const { data, error } = await sb
    .from('device_events')
    .select('created_at,kind,details')
    .order('created_at', { ascending: false })
    .limit(limit)
  if (error) throw error
  return data || []
}

function comparable(d) {
  return JSON.stringify({
    persisted: d.persisted,
    displayMode: d.displayMode,
    browser: d.browser,
    permission: d.permission,
    subscribed: d.subscribed,
  })
}

/**
 * Крок 1 при відкритті — ДО ensureSubscription(), щоб зафіксувати стан,
 * у якому застосунок застали (чи жива ще підписка й сервіс-воркер).
 * hasPin — чи існує PIN у базі: без нього це найперший запуск, а не стирання.
 */
export async function recordOpen(hasPin) {
  if (openRecorded) return
  openRecorded = true
  if (readEpoch()) return
  // Мітки епохи немає. Стирання — лише якщо зникло й розблокування PIN
  // (mm_unlock): справжнє очищення сайту прибирає все разом. Якщо mm_unlock
  // на місці, це просто перший запуск версії з діагностикою — не подія.
  const wiped = hasPin && !safeGet(UNLOCK_KEY)
  const before = await collectDiagnostics()
  startEpoch()
  if (wiped) {
    await logEvent('storage_reset', {
      persisted: before.persisted,
      displayMode: before.displayMode,
      browser: before.browser,
      permission: before.permission,
      subscribed: before.subscribed,
      swControlled: before.swControlled,
    })
  }
}

/** Крок 2 — ПІСЛЯ ensureSubscription(): записує стан, якщо він змінився */
export async function recordStateIfChanged() {
  const d = await collectDiagnostics()
  const snap = comparable(d)
  if (snap === safeGet(SNAP_KEY)) return
  safeSet(SNAP_KEY, snap)
  await logEvent('state', JSON.parse(snap))
}
