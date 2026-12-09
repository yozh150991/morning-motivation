import { useCallback, useEffect, useState } from 'react'
import { collectDiagnostics, loadRecentEvents, recordStateIfChanged } from '../lib/diagnostics.js'

const TZ = 'Europe/Warsaw'

const MODE_LABEL = {
  standalone: 'Встановлений застосунок',
  fullscreen: 'Встановлений застосунок',
  'minimal-ui': 'Встановлений застосунок',
  browser: 'Вкладка браузера',
}

const PERMISSION_LABEL = {
  granted: 'Дозволено',
  denied: 'Заблоковано',
  default: 'Ще не питали',
  unsupported: 'Не підтримується',
}

const EVENT_LABEL = {
  storage_reset: 'Сховище стерто — PIN запитано знову',
  resubscribed: 'Підписки не було — створено нову',
  resubscribe_failed: 'Не вдалося відновити підписку',
  sw_resubscribed: 'Браузер замінив підписку — оновлено',
  sw_resubscribe_failed: 'Браузер замінив підписку — оновити не вдалося',
  state: 'Змінився стан',
}

function fmtDateTime(iso) {
  return new Date(iso).toLocaleString('uk-UA', {
    timeZone: TZ,
    day: 'numeric',
    month: 'short',
    hour: '2-digit',
    minute: '2-digit',
  })
}

function fmtMB(bytes) {
  return `${(bytes / 1024 / 1024).toFixed(bytes < 10 * 1024 * 1024 ? 1 : 0)} МБ`
}

function yesNo(value, yes, no) {
  if (value === null || value === undefined) return 'Невідомо'
  return value ? yes : no
}

/** Короткий опис подробиць події: що саме було в момент запису */
function describe(e) {
  const d = e.details || {}
  const parts = []
  if (d.browser) parts.push(d.browser)
  if (d.displayMode) parts.push(MODE_LABEL[d.displayMode] || d.displayMode)
  if (d.persisted === true) parts.push('сховище постійне')
  if (d.persisted === false) parts.push('сховище не постійне')
  if (e.kind === 'storage_reset' && d.subscribed === true) parts.push('підписка ще жила')
  if (e.kind === 'state' && d.subscribed === false) parts.push('підписки немає')
  if (d.permission && d.permission !== 'granted') {
    parts.push(`сповіщення: ${PERMISSION_LABEL[d.permission] || d.permission}`)
  }
  if (d.error) parts.push(d.error)
  return parts.join(' · ')
}

export default function Diagnostics({ showToast }) {
  const [diag, setDiag] = useState(null)
  const [events, setEvents] = useState(null)
  const [eventsError, setEventsError] = useState(null)

  const refresh = useCallback(async () => {
    setDiag(await collectDiagnostics())
    try {
      setEvents(await loadRecentEvents())
      setEventsError(null)
    } catch (e) {
      setEventsError(e.message || String(e))
    }
  }, [])

  useEffect(() => {
    refresh()
  }, [refresh])

  async function askPersist() {
    try {
      const granted = await navigator.storage.persist()
      showToast(
        granted
          ? 'Сховище тепер постійне'
          : 'Браузер відмовив. Встанови застосунок на головний екран і дозволь сповіщення.'
      )
      await recordStateIfChanged()
      await refresh()
    } catch (e) {
      showToast(`Помилка: ${e.message || e}`)
    }
  }

  if (!diag) {
    return (
      <section className="card">
        <h2>Діагностика</h2>
        <p className="muted">…</p>
      </section>
    )
  }

  const installed = diag.displayMode !== 'browser'
  const rows = [
    {
      label: 'Сховище',
      value: yesNo(diag.persisted, 'Постійне', 'Браузер може стерти'),
      warn: diag.persisted === false,
    },
    { label: 'Запуск', value: MODE_LABEL[diag.displayMode], warn: !installed },
    { label: 'Браузер', value: diag.browser },
    {
      label: 'Сповіщення',
      value: PERMISSION_LABEL[diag.permission] || diag.permission,
      warn: diag.permission !== 'granted',
    },
    {
      label: 'Підписка',
      value: yesNo(diag.subscribed, 'Є', 'Немає'),
      warn: diag.subscribed === false,
    },
    {
      label: 'Дані живуть з',
      value: diag.epoch ? fmtDateTime(diag.epoch.startedAt) : 'Невідомо',
    },
  ]
  if (diag.usage !== null && diag.quota) {
    rows.push({ label: 'Зайнято', value: `${fmtMB(diag.usage)} з ${fmtMB(diag.quota)}` })
  }

  return (
    <section className="card">
      <h2>Діагностика</h2>
      <dl className="kv">
        {rows.map((r) => (
          <div key={r.label} className="kv-row">
            <dt>{r.label}</dt>
            <dd className={r.warn ? 'kv-warn' : undefined}>{r.value}</dd>
          </div>
        ))}
      </dl>

      {diag.persisted === false && (
        <>
          <p className="muted small-note">
            Без постійного сховища Chrome може стерти дані сайту — тоді зникає підписка і
            застосунок знову просить PIN.
          </p>
          <div className="row diag-actions">
            <button className="btn small" onClick={askPersist}>
              Попросити постійне сховище
            </button>
          </div>
        </>
      )}
      {!installed && (
        <p className="muted small-note">
          Застосунок відкрито у вкладці. Надійніше працює встановлений з головного екрана.
        </p>
      )}

      <h3 className="diag-subtitle">Останні події</h3>
      {eventsError && <p className="muted small-note">Журнал недоступний: {eventsError}</p>}
      {events && events.length === 0 && <p className="muted small-note">Подій ще немає.</p>}
      {events && events.length > 0 && (
        <ul className="diag-events">
          {events.map((e, i) => (
            <li key={`${e.created_at}-${i}`}>
              <span className="diag-when">{fmtDateTime(e.created_at)}</span>
              <span className={e.kind === 'storage_reset' ? 'kv-warn' : undefined}>
                {EVENT_LABEL[e.kind] || e.kind}
              </span>
              {describe(e) && <span className="diag-detail">{describe(e)}</span>}
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}
