/**
 * idle-compact desktop half: status-bar chip + toast panel.
 *
 * Plain ESM for the runtime pipeline (`~/.hermes/plugins/idle-compact/desktop/plugin.js`).
 * SDK surface only: statusBar chip, gateway events, in-app toast.
 *
 * Data arrives by PUSH: the Python half broadcasts `plugin.idle-compact.status`
 * after every turn. Push reaches every window, including Desktop-over-SSH
 * (`serve`), where direct RPC (`host.request`) answers -32601. RPC stays only
 * as a one-shot fallback for the click before the first event.
 * No transcript rows: the chip is always visible, the full panel shows on click
 * and dismisses by itself.
 */

import { atom, host, Tip, useValue } from '@hermes/plugin-sdk'
import { jsx } from 'react/jsx-runtime'

const RPC_METHOD = 'plugin.idle-compact.status'
const EVENT_TYPE = 'plugin.idle-compact.status'
const TOAST_MS = 12000
const TOAST_ID = 'idle-compact-status'

// Toggle state: the SDK has no dismiss verb, so hiding is done by
// re-notifying the same id with a 1ms lifetime (replaces + instantly expires).
let toastShown = false
let toastAt = 0
let rpcUnsupported = false
let lastPushTs = 0

function currentSessionId() {
  try {
    const a = host.state && host.state.activeSessionId
    return (a && typeof a.get === 'function' ? a.get() : null) || null
  } catch (e) {
    return null
  }
}

function isUnknownMethod(e) {
  if (!e) {
    return false
  }
  if (e.code === -32601 || e.data === -32601) {
    return true
  }
  const text = String((e && e.message) || e)
  return text.indexOf('unknown method') >= 0 || text.indexOf('-32601') >= 0
}

async function fetchStatus() {
  const params = {}
  // RPC-путь (_resident_desktop) ищет по агентскому ключу, а не по runtime id.
  const sid = storedSessionId() || focusedSessionId() || currentSessionId()
  if (sid) {
    params.session_id = sid
  }
  const res = await host.request(RPC_METHOD, params, 15000)
  if (!res || typeof res !== 'object') {
    throw new Error('bad status payload')
  }
  return {
    chip: typeof res.chip === 'string' ? res.chip : 'idle-compact',
    panel: typeof res.panel === 'string' ? res.panel : '',
    bar: res.bar && typeof res.bar === 'object' ? res.bar : null
  }
}

function focusedSessionId() {
  try {
    const f = host.state && host.state.focusedSessionId
    return (f && typeof f.get === 'function' ? f.get() : null) || null
  } catch (e) {
    return null
  }
}

function storedSessionId() {
  try {
    const s = host.state && host.state.focusedStoredSessionId
    return (s && typeof s.get === 'function' ? s.get() : null) || null
  } catch (e) {
    return null
  }
}

function matchSession(p) {
  if (!p || (!p.session_id && !p.session_key && !p.agent_session_id)) {
    return true
  }
  try {
    const ids = []
    const a = host.state && host.state.activeSessionId
    if (a && typeof a.get === 'function' && a.get()) {
      ids.push(a.get())
    }
    const f = host.state && host.state.focusedSessionId
    if (f && typeof f.get === 'function' && f.get()) {
      ids.push(f.get())
    }
    const s = host.state && host.state.focusedStoredSessionId
    if (s && typeof s.get === 'function' && s.get()) {
      ids.push(s.get())
    }
    if (ids.length === 0) {
      // Окно без активной сессии: чужой пуш не принимаем, иначе цифры
      // другой сессии выдадут себя за текущие.
      return false
    }
    return [p.session_id, p.session_key, p.agent_session_id].some(
      (v) => typeof v === 'string' && v && ids.indexOf(v) >= 0
    )
  } catch (e) {
    return true
  }
}

function Bar({ bar }) {
  // Шкала 0 → порог ядра: сплошное до текущего, слабая зона до гейта
  // простоя, прозрачное до конца. Цвета — от текущей темы.
  const used = Number(bar.used) || 0
  const gate = Number(bar.idle_gate) || 0
  const max = Number(bar.threshold) || 0
  if (!(max > 0) || used < 0) {
    return null
  }
  const u = Math.min(1, used / max)
  const g = Math.min(1, gate / max)
  const mix = (pct) => `color-mix(in srgb, currentColor ${pct}%, transparent)`
  return jsx('span', {
    style: {
      position: 'relative', display: 'inline-block', width: 64, height: 10,
      borderRadius: 2, outline: `1px solid ${mix(35)}`, background: mix(8),
      overflow: 'hidden', verticalAlign: 'middle', flex: 'none'
    },
    children: [
      u > 0 ? jsx('span', {
        key: 'f',
        style: { position: 'absolute', left: 0, top: 0, bottom: 0, width: `${u * 100}%`, background: mix(80) }
      }) : null,
      g > u ? jsx('span', {
        key: 'z',
        style: { position: 'absolute', left: `${u * 100}%`, top: 0, bottom: 0, width: `${(g - u) * 100}%`, background: mix(30) }
      }) : null,
      (g > 0 && g < 1) ? jsx('span', {
        key: 't',
        style: { position: 'absolute', left: `calc(${g * 100}% - 1px)`, top: 0, bottom: 0, width: 1, background: 'currentColor' }
      }) : null
    ]
  })
}

function fmtT(n) {
  // Коротко, как Python _fmt_k: 42245 → «~42K», 850 → «~850».
  const v = Number(n)
  if (!Number.isFinite(v) || v < 0) {
    return '?'
  }
  if (v < 1000) {
    return `~${Math.round(v)}`
  }
  return `~${Math.round(v / 1000)}K`
}

function stateWord(b) {
  // Одно слово вместо простыни причин: техника живёт в панели по клику.
  if (b.state === 'core-owns') return 'core owns'
  if (b.state === 'no-agent') return 'no agent'
  if (b.state === 'cold-cache') return 'cache cold'
  if (b.state === 'locked') return 'locked'
  if (b.state === 'cooldown') return 'cooldown'
  if (b.state === 'below-floor') return 'below gate'
  if (b.state === 'go') {
    return b.idle_gate && b.used < b.idle_gate ? 'below gate' : 'Ready'
  }
  return ''
}

function money(v) {
  const n = Number(v)
  if (!Number.isFinite(n)) return '?'
  return `${n >= 0 ? '+' : '−'}$${Math.abs(n).toFixed(2)}`
}

function buildTip(b) {
  const parts = []
  if (Number(b.n_total) > 0) {
    const mine = Number(b.n_session) > 0 ? money(b.saved_session) : '—'
    parts.push(`saved: this chat ${mine} · all chats ${money(b.saved_total)}`)
  }
  parts.push(`${fmtT(b.used)} of ${fmtT(b.threshold)} in use`)
  const word = stateWord(b)
  if (word) parts.push(word)
  return `${parts.join(' · ')} — click for details`
}

function Chip({ data }) {
  const snap = useValue(data)

  const onClick = async () => {
    if (toastShown && Date.now() - toastAt < TOAST_MS) {
      toastShown = false
      try {
        host.notify({ durationMs: 1, id: TOAST_ID, kind: 'info', message: '', title: 'idle-compact' })
      } catch (e) {
        // Fallback: let it expire on its own.
      }
      return
    }
    const showPanel = (text) => {
      toastShown = true
      toastAt = Date.now()
      host.notify({
        durationMs: TOAST_MS,
        id: TOAST_ID,
        kind: 'info',
        message: text,
        onDismiss: () => { toastShown = false },
        title: 'idle-compact'
      })
    }
    // Клик всегда тянет свежее через RPC (там точное число ядра);
    // пуш — запасной путь для serve, где RPC отвечает -32601.
    if (!rpcUnsupported) {
      try {
        const fresh = await fetchStatus()
        data.set(fresh)
        showPanel(fresh.panel)
        return
      } catch (e) {
        if (!isUnknownMethod(e)) {
          const detail = (e && (e.message || e.data || e.code)) || e
          host.notify({ durationMs: TOAST_MS, kind: 'error', message: `idle-compact: ${String(detail)}`, title: 'idle-compact' })
          return
        }
        rpcUnsupported = true
      }
    }
    if (snap.panel) {
      showPanel(snap.panel)
      return
    }
    showPanel('idle-compact status lives in chat — run /idle-compact')
  }

  const tip = snap.bar
    ? buildTip(snap.bar)
    : 'idle-compact status — click for details'
  return jsx(Tip, {
    label: tip,
    children: jsx('button', {
      onClick,
      className: 'inline-flex h-full cursor-pointer items-center gap-1 bg-transparent px-1.5 text-[0.6875rem] text-(--ui-text-tertiary)',
      children: [
        jsx('span', { key: 't', children: snap.chip }),
        snap.bar ? jsx(Bar, { key: 'b', bar: snap.bar }) : null,
        snap.bar ? jsx('span', { key: 'm', children: fmtT(snap.bar.threshold) }) : null
      ]
    })
  })
}

export default {
  id: 'idle-compact',
  name: 'idle-compact',
  register(ctx) {
    const data = atom({ chip: 'idle-compact', panel: '', bar: null })

    ctx.register({
      area: 'statusBar.right',
      id: 'chip',
      order: 120,
      render: () => jsx(Chip, { data })
    })

    ctx.onEvent(EVENT_TYPE, (event) => {
      try {
        const p = (event && event.payload) || {}
        if (typeof p.chip !== 'string') {
          return
        }
        if (!matchSession(p)) {
          return
        }
        // Старый пуш поверх свежего не кладем (переупорядочивание событий).
        const ts = Number(p.ts) || 0
        if (ts < lastPushTs) {
          return
        }
        lastPushTs = ts
        data.set({
          chip: p.chip,
          panel: typeof p.panel === 'string' ? p.panel : '',
          bar: p.bar && typeof p.bar === 'object' ? p.bar : null
        })
      } catch (e) {
        // A bad frame must never break the chip.
      }
    })

    // One best-effort pull for the gateway route; the push covers the rest.
    // A slow or failing backend must never block chip registration.
    const currentSid = () => storedSessionId() || focusedSessionId() || currentSessionId()
    const pullOnce = () => {
      try {
        // Ответ, прилетевший после нового переключения, выбрасываем.
        const want = currentSid()
        const out = fetchStatus()
        if (out && typeof out.then === 'function') {
          out.then(
            (fresh) => { if (currentSid() === want) { data.set(fresh) } },
            (e) => { if (isUnknownMethod(e)) { rpcUnsupported = true } }
          )
        }
      } catch (e) {
        // No RPC here — the push will fill the chip on the next turn.
      }
    }
    pullOnce()
    // Switching chats resets the chip: stale numbers of another session
    // must not pose as current. A single pull tries the gateway route at
    // once; the push fills it on the next turn. Переключение чата меняет
    // focused-атомы, а не activeSessionId — слушаем все три.
    const onSessionChange = () => {
      rpcUnsupported = false
      lastPushTs = 0
      data.set({ chip: 'idle-compact', panel: '', bar: null })
      pullOnce()
    }
    try {
      const st = host.state || {}
      const atoms = [st.activeSessionId, st.focusedSessionId, st.focusedStoredSessionId]
      let wired = 0
      for (const a of atoms) {
        if (a && typeof a.listen === 'function') {
          ctx.onDispose(a.listen(onSessionChange))
          wired++
        }
      }
      if (wired === 0) {
        throw new Error('no session atoms')
      }
    } catch (e) {
      // No session tracking — the push still fills the chip.
    }
  }
}
