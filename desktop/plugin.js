/**
 * Hermes Lookout — Native Desktop App UI surface (zero-build ESM).
 *
 * Strictly stays inside @hermes/plugin-sdk + react + react/jsx-runtime:
 * - Sidebar nav row (/lookout)
 * - Full workspace triage & control page talking via ctx.rest() to /api/plugins/hermes-lookout/
 * - Compact status-bar chip showing live open inbox count
 * - Command Palette shortcut (⌘K -> Open Hermes Lookout)
 */

import {
  PALETTE_AREA,
  ROUTES_AREA,
  SIDEBAR_NAV_AREA,
  STATUSBAR_AREAS,
  haptic,
  host,
} from '@hermes/plugin-sdk'
import { useCallback, useEffect, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

function createLookoutComponents(ctx) {
  function StatusChip() {
    const [openCount, setOpenCount] = useState(null)

    const poll = useCallback(() => {
      ctx
        .rest('/overview')
        .then((res) => {
          if (res && res.counts) setOpenCount(res.counts.open ?? 0)
        })
        .catch(() => {})
    }, [])

    useEffect(() => {
      poll()
      return ctx.setInterval(poll, 60000)
    }, [poll])

    const label = openCount === null ? 'Lookout' : `Lookout · ${openCount}`
    return jsx('button', {
      type: 'button',
      className:
        'px-1.5 text-[0.6875rem] text-(--ui-text-secondary) hover:text-(--ui-text-primary)',
      onClick: () => {
        haptic('tap')
        host.navigate('/lookout')
      },
      children: label,
    })
  }

  function LookoutDesktopPage() {
    const [data, setData] = useState(null)
    const [loading, setLoading] = useState(true)
    const [busy, setBusy] = useState(false)
    const [tab, setTab] = useState('inbox')
    const [filter, setFilter] = useState('open')
    const [quietInput, setQuietInput] = useState('22:00-07:30')
    const [ttlInput, setTtlInput] = useState('7')
    const [limitInput, setLimitInput] = useState('5')
    const [vipInput, setVipInput] = useState('')
    const [ignoreInput, setIgnoreInput] = useState('')
    const [triageCapInput, setTriageCapInput] = useState('5')
    const [cals, setCals] = useState(null)
    const [warmup, setWarmup] = useState(null)

    const notify = useCallback((message, kind = 'info') => {
      try {
        host.notify({ kind, message: String(message || '') })
      } catch {}
    }, [])

    const refresh = useCallback(() => {
      setLoading(true)
      return ctx
        .rest('/overview')
        .then((res) => {
          setData(res)
          if (res && res.lookout) {
            setQuietInput(res.lookout.quiet_hours || 'off')
            setTtlInput(String(res.lookout.proposal_expire_days ?? 7))
            setLimitInput(String(res.lookout.max_pushes_per_day ?? 5))
          }
          if (res && res.comms) {
            setTriageCapInput(String(res.comms.max_llm_triage_per_scan ?? 5))
          }
        })
        .catch((err) => {
          notify(`Failed to load Lookout: ${err?.message || err}`, 'error')
        })
        .finally(() => setLoading(false))
    }, [notify])

    useEffect(() => {
      refresh()
    }, [refresh])

    const mutate = useCallback(
      (promiseFactory) => {
        setBusy(true)
        haptic('tap')
        return promiseFactory()
          .then((res) => {
            if (res && res.message) notify(res.message, 'info')
            return refresh()
          })
          .catch((err) => {
            notify(err?.message || String(err), 'error')
          })
          .finally(() => setBusy(false))
      },
      [notify, refresh],
    )

    const proposalAction = (id, action, duration = '') =>
      mutate(() =>
        ctx.rest(`/proposals/${id}/action`, {
          method: 'POST',
          body: { action, duration },
        }),
      )

    const saveSettings = (patch) =>
      mutate(() => ctx.rest('/settings', { method: 'POST', body: patch }))

    const commsRule = (kind, op, value) => {
      const clean = String(value || '').trim()
      if (!clean) return
      return mutate(() =>
        ctx.rest('/comms/rules', {
          method: 'POST',
          body: { kind, op, value: clean },
        }),
      )
    }

    const commsTriage = (patch) =>
      mutate(() => ctx.rest('/comms/triage', { method: 'POST', body: patch }))

    const forgetDecline = (id) =>
      mutate(() => ctx.rest(`/declines/${id}`, { method: 'DELETE' }))

    const discoverCalendars = () => {
      setBusy(true)
      ctx
        .rest('/comms/calendars/discover', { method: 'POST', body: {} })
        .then((res) => {
          if (!res || !res.ok) notify(res?.error || 'Calendar discovery failed', 'error')
          else {
            setCals(res.calendars || [])
            notify(`Found ${(res.calendars || []).length} readable Google Calendar(s).`, 'info')
          }
        })
        .catch((err) => notify(err?.message || String(err), 'error'))
        .finally(() => setBusy(false))
    }

    const runWarmup = () => {
      setBusy(true)
      ctx
        .rest('/comms/warmup', { method: 'POST', body: {} })
        .then((res) => {
          if (!res || !res.ok) notify(res?.error || 'Warmup failed', 'error')
          else {
            setWarmup(res)
            notify(
              `Scanned ${res.scanned || 0} headers (read-only, 0 tokens): ${(res.candidates || []).length} VIP suggestion(s).`,
              'info',
            )
          }
        })
        .catch((err) => notify(err?.message || String(err), 'error'))
        .finally(() => setBusy(false))
    }

    if (loading && !data) {
      return jsx('div', {
        className: 'p-6 text-sm text-(--ui-text-tertiary)',
        children: 'Loading Hermes Lookout…',
      })
    }

    const lo = data?.lookout || {}
    const counts = data?.counts || {}
    const inbox = data?.inbox || { open: [], snoozed: [], history: [] }
    const declines = data?.declines || []
    const comms = data?.comms || {}
    const items = inbox[filter] || []

    const btnBase =
      'rounded-md border border-(--ui-border) px-2.5 py-1 text-xs font-medium text-(--ui-text-primary) hover:bg-(--ui-bg-hover) disabled:opacity-50'
    const btnPrimary =
      'rounded-md bg-(--ui-accent) px-2.5 py-1 text-xs font-medium text-white disabled:opacity-50'

    return jsxs('div', {
      className: 'mx-auto flex h-full max-w-5xl flex-col gap-4 overflow-y-auto p-6 text-sm',
      children: [
        // Header
        jsxs('div', {
          className: 'flex flex-wrap items-center justify-between gap-3',
          children: [
            jsxs('div', {
              children: [
                jsx('h1', { className: 'text-lg font-semibold', children: 'Hermes Lookout' }),
                jsx('div', {
                  className: 'text-xs text-(--ui-text-tertiary)',
                  children: 'Zero-token proactive inbox triage, adaptive silence & read-only Mail/Calendar rules',
                }),
              ],
            }),
            jsxs('div', {
              className: 'flex flex-wrap items-center gap-2',
              children: [
                jsx('div', {
                  className: 'inline-flex overflow-hidden rounded-md border border-(--ui-border)',
                  children: ['off', 'shadow', 'suggest', 'full'].map((m) =>
                    jsx(
                      'button',
                      {
                        key: m,
                        type: 'button',
                        disabled: busy,
                        className:
                          lo.mode === m
                            ? 'bg-(--ui-accent) px-2.5 py-1 text-xs font-semibold uppercase text-white'
                            : 'px-2.5 py-1 text-xs font-medium uppercase text-(--ui-text-secondary) hover:bg-(--ui-bg-hover)',
                        onClick: () => saveSettings({ mode: m }),
                        children: m,
                      },
                      m,
                    ),
                  ),
                }),
                jsx('button', {
                  type: 'button',
                  className: btnBase,
                  disabled: busy || loading,
                  onClick: refresh,
                  children: loading ? 'Refreshing…' : 'Refresh',
                }),
              ],
            }),
          ],
        }),

        // Metric strip
        jsxs('div', {
          className: 'grid grid-cols-2 gap-3 sm:grid-cols-4',
          children: [
            jsxs('div', {
              className: 'rounded-lg border border-(--ui-border) p-3',
              children: [
                jsx('div', { className: 'text-[11px] uppercase text-(--ui-text-tertiary)', children: 'Open Inbox' }),
                jsx('div', { className: 'text-base font-semibold', children: String(counts.open || 0) }),
                jsx('div', {
                  className: 'text-[11px] text-(--ui-text-tertiary)',
                  children: `${counts.snoozed || 0} snoozed · ${counts.declines || 0} declines`,
                }),
              ],
            }),
            jsxs('div', {
              className: 'rounded-lg border border-(--ui-border) p-3',
              children: [
                jsx('div', { className: 'text-[11px] uppercase text-(--ui-text-tertiary)', children: 'Pushes Today' }),
                jsx('div', {
                  className: 'text-base font-semibold',
                  children: `${lo.pushes_today || 0} / ${lo.max_pushes_per_day === 0 ? '∞' : lo.max_pushes_per_day || 5}`,
                }),
                jsx('div', {
                  className: 'text-[11px] text-(--ui-text-tertiary)',
                  children: `${lo.notify_channel || 'auto'} · buttons ${lo.telegram_inline_buttons ? 'on' : 'off'}`,
                }),
              ],
            }),
            jsxs('div', {
              className: 'rounded-lg border border-(--ui-border) p-3',
              children: [
                jsx('div', { className: 'text-[11px] uppercase text-(--ui-text-tertiary)', children: 'Quiet & Silence' }),
                jsx('div', { className: 'text-base font-semibold', children: lo.quiet_hours || 'off' }),
                jsx('div', {
                  className: 'text-[11px] text-(--ui-text-tertiary)',
                  children: `Adaptive ${lo.adaptive_silence ? 'on' : 'off'} (${lo.unanswered_pushes || 0}) · Saved 7d: ${(lo.delivery_stats_7d && lo.delivery_stats_7d.saved_interruptions) || 0}`,
                }),
              ],
            }),
            jsxs('div', {
              className: 'rounded-lg border border-(--ui-border) p-3',
              children: [
                jsx('div', { className: 'text-[11px] uppercase text-(--ui-text-tertiary)', children: 'Mail & Calendar' }),
                jsx('div', {
                  className: 'text-base font-semibold',
                  children: comms.installed
                    ? (() => {
                        const deg = (comms.source_health || []).filter((h) => h.degraded)
                        return deg.length > 0 ? `${comms.mode || 'shadow'} · ${deg.length} degraded` : comms.mode || 'shadow'
                      })()
                    : 'not installed',
                }),
                jsx('div', {
                  className: 'text-[11px] text-(--ui-text-tertiary)',
                  children: comms.installed
                    ? `IDLE ${comms.realtime_idle ? 'on' : 'off'} · AI ${comms.llm_triage ? 'on' : 'off'} · VIP ${(comms.vip_senders || []).length}`
                    : 'Optional companion',
                }),
              ],
            }),
          ],
        }),

        // Main tabs
        jsx('div', {
          className: 'flex flex-wrap gap-2 border-b border-(--ui-border) pb-2',
          children: [
            ['inbox', `Inbox (${counts.total_open || 0})`],
            ['declines', `Declines (${counts.declines || 0})`],
            ['controls', 'Controls'],
            ['comms', 'Mail & Calendar'],
          ].map(([id, label]) =>
            jsx(
              'button',
              {
                key: id,
                type: 'button',
                className: tab === id ? btnPrimary : btnBase,
                onClick: () => setTab(id),
                children: label,
              },
              id,
            ),
          ),
        }),

        // INBOX TAB
        tab === 'inbox' &&
          jsxs('div', {
            className: 'flex flex-col gap-3',
            children: [
              jsx('div', {
                className: 'flex gap-2',
                children: [
                  ['open', `Open (${(inbox.open || []).length})`],
                  ['snoozed', `Snoozed (${(inbox.snoozed || []).length})`],
                  ['history', `History (${(inbox.history || []).length})`],
                ].map(([k, lbl]) =>
                  jsx(
                    'button',
                    {
                      key: k,
                      type: 'button',
                      className: filter === k ? btnPrimary : btnBase,
                      onClick: () => setFilter(k),
                      children: lbl,
                    },
                    k,
                  ),
                ),
              }),
              items.length === 0
                ? jsx('div', {
                    className: 'rounded-lg border border-dashed border-(--ui-border) p-6 text-center text-xs text-(--ui-text-tertiary)',
                    children: 'No items in this view.',
                  })
                : jsx('div', {
                    className: 'flex flex-col gap-2.5',
                    children: items.map((it) =>
                      jsxs(
                        'div',
                        {
                          key: it.id,
                          className: 'rounded-lg border border-(--ui-border) p-3.5',
                          children: [
                            jsxs('div', {
                              className: 'mb-1 flex flex-wrap items-center gap-2 text-xs text-(--ui-text-tertiary)',
                              children: [
                                jsx('span', { className: 'font-semibold text-(--ui-text-primary)', children: `#${it.id}` }),
                                it.priority === 'high' &&
                                  jsx('span', { className: 'rounded bg-red-500/20 px-1.5 py-0.5 text-[10px] font-bold text-red-400', children: 'HIGH' }),
                                jsx('span', { className: 'rounded bg-(--ui-bg-hover) px-1.5 py-0.5 text-[10px]', children: it.source }),
                                it.is_snoozed &&
                                  jsx('span', { className: 'text-amber-400', children: `Snoozed until ${it.snooze_until}` }),
                                jsx('span', { children: it.created_at }),
                              ],
                            }),
                            jsx('div', { className: 'font-medium', children: it.title }),
                            it.reason &&
                              jsx('div', { className: 'mt-1 text-xs text-(--ui-text-secondary)', children: `Why: ${it.reason}` }),
                            it.suggested_action &&
                              jsx('div', { className: 'mt-0.5 text-xs text-(--ui-text-tertiary)', children: `Suggested: ${it.suggested_action}` }),
                            it.state === 'open' &&
                              jsxs('div', {
                                className: 'mt-2.5 flex flex-wrap gap-1.5',
                                children: [
                                  jsx('button', { type: 'button', className: btnPrimary, disabled: busy, onClick: () => proposalAction(it.id, 'accept'), children: 'Accept' }),
                                  jsx('button', { type: 'button', className: btnBase, disabled: busy, onClick: () => proposalAction(it.id, 'snooze', '2h'), children: '2h' }),
                                  jsx('button', { type: 'button', className: btnBase, disabled: busy, onClick: () => proposalAction(it.id, 'snooze', 'tomorrow'), children: 'Tomorrow' }),
                                  jsx('button', { type: 'button', className: btnBase, disabled: busy, onClick: () => proposalAction(it.id, 'dismiss'), children: 'Done' }),
                                  jsx('button', { type: 'button', className: btnBase, disabled: busy, onClick: () => proposalAction(it.id, 'decline'), children: 'Decline' }),
                                ],
                              }),
                          ],
                        },
                        it.id,
                      ),
                    ),
                  }),
            ],
          }),

        // DECLINES TAB
        tab === 'declines' &&
          (declines.length === 0
            ? jsx('div', { className: 'p-4 text-xs text-(--ui-text-tertiary)', children: 'No remembered declines.' })
            : jsx('div', {
                className: 'flex flex-col gap-2',
                children: declines.map((d) =>
                  jsxs(
                    'div',
                    {
                      key: d.id,
                      className: 'flex items-center justify-between rounded-lg border border-(--ui-border) p-3',
                      children: [
                        jsxs('div', {
                          children: [
                            jsx('div', { className: 'font-medium', children: `#${d.id} · ${d.summary}` }),
                            jsx('div', { className: 'text-xs text-(--ui-text-tertiary)', children: `Expires ${d.expires_at}` }),
                          ],
                        }),
                        jsx('button', { type: 'button', className: btnBase, disabled: busy, onClick: () => forgetDecline(d.id), children: 'Forget' }),
                      ],
                    },
                    d.id,
                  ),
                ),
              })),

        // CONTROLS TAB
        tab === 'controls' &&
          jsxs('div', {
            className: 'grid gap-4 sm:grid-cols-2',
            children: [
              jsxs('div', {
                className: 'flex flex-col gap-2.5 rounded-lg border border-(--ui-border) p-4',
                children: [
                  jsx('div', { className: 'font-semibold', children: 'Toggles' }),
                  [
                    ['Background Radar', 'radar_enabled', lo.radar_enabled],
                    ['Gateway Pushes', 'notify_via_gateway', lo.notify_via_gateway],
                    ['Telegram Inline Buttons', 'telegram_inline_buttons', lo.telegram_inline_buttons],
                    ['Adaptive Silence', 'adaptive_silence', lo.adaptive_silence],
                    ['Desktop Chat Nudge', 'desktop_nudge_on_chat', lo.desktop_nudge_on_chat],
                    ['Overnight Catch-up', 'overnight_catchup', lo.overnight_catchup !== false],
                  ].map(([label, key, val]) =>
                    jsxs(
                      'div',
                      {
                        key,
                        className: 'flex items-center justify-between text-xs',
                        children: [
                          jsx('span', { children: label }),
                          jsx('button', {
                            type: 'button',
                            className: val ? btnPrimary : btnBase,
                            disabled: busy,
                            onClick: () => saveSettings({ [key]: !val }),
                            children: val ? 'ON' : 'OFF',
                          }),
                        ],
                      },
                      key,
                    ),
                  ),
                ],
              }),
              jsxs('div', {
                className: 'flex flex-col gap-3 rounded-lg border border-(--ui-border) p-4 text-xs',
                children: [
                  jsx('div', { className: 'font-semibold text-sm', children: 'Quiet Hours & Limits' }),
                  jsxs('div', {
                    className: 'flex items-center justify-between gap-2',
                    children: [
                      jsx('span', { children: 'Quiet Hours' }),
                      jsxs('div', {
                        className: 'flex gap-1.5',
                        children: [
                          jsx('input', {
                            className: 'w-28 rounded border border-(--ui-border) bg-transparent px-2 py-1 text-xs',
                            value: quietInput,
                            onChange: (e) => setQuietInput(e.target.value),
                          }),
                          jsx('button', { type: 'button', className: btnPrimary, disabled: busy, onClick: () => saveSettings({ quiet_hours: quietInput }), children: 'Save' }),
                        ],
                      }),
                    ],
                  }),
                  jsxs('div', {
                    className: 'flex items-center justify-between gap-2',
                    children: [
                      jsx('span', { children: 'Auto-TTL (days)' }),
                      jsxs('div', {
                        className: 'flex gap-1.5',
                        children: [
                          jsx('input', {
                            type: 'number',
                            className: 'w-20 rounded border border-(--ui-border) bg-transparent px-2 py-1 text-xs',
                            value: ttlInput,
                            onChange: (e) => setTtlInput(e.target.value),
                          }),
                          jsx('button', {
                            type: 'button',
                            className: btnPrimary,
                            disabled: busy,
                            onClick: () => saveSettings({ proposal_expire_days: parseInt(ttlInput, 10) || 0 }),
                            children: 'Save',
                          }),
                        ],
                      }),
                    ],
                  }),
                  jsxs('div', {
                    className: 'flex items-center justify-between gap-2',
                    children: [
                      jsx('span', { children: 'Daily Push Cap' }),
                      jsxs('div', {
                        className: 'flex gap-1.5',
                        children: [
                          jsx('input', {
                            type: 'number',
                            className: 'w-20 rounded border border-(--ui-border) bg-transparent px-2 py-1 text-xs',
                            value: limitInput,
                            onChange: (e) => setLimitInput(e.target.value),
                          }),
                          jsx('button', {
                            type: 'button',
                            className: btnPrimary,
                            disabled: busy,
                            onClick: () => saveSettings({ max_pushes_per_day: parseInt(limitInput, 10) || 0 }),
                            children: 'Save',
                          }),
                        ],
                      }),
                    ],
                  }),
                ],
              }),
            ],
          }),

        // COMMS TAB
        tab === 'comms' &&
          jsxs('div', {
            className: 'grid gap-4 sm:grid-cols-2',
            children: [
              jsxs('div', {
                className: 'flex flex-col gap-2.5 rounded-lg border border-(--ui-border) p-4 text-xs',
                children: [
                  jsx('div', { className: 'font-semibold text-sm', children: 'VIP & Ignore Senders' }),
                  jsxs('div', {
                    className: 'flex gap-1.5',
                    children: [
                      jsx('input', {
                        className: 'flex-1 rounded border border-(--ui-border) bg-transparent px-2 py-1',
                        placeholder: 'Add VIP (email or @domain)',
                        value: vipInput,
                        onChange: (e) => setVipInput(e.target.value),
                      }),
                      jsx('button', {
                        type: 'button',
                        className: btnPrimary,
                        disabled: busy || !vipInput.trim(),
                        onClick: () => {
                          commsRule('vip', 'add', vipInput)
                          setVipInput('')
                        },
                        children: '+ VIP',
                      }),
                    ],
                  }),
                  jsx('div', {
                    className: 'flex flex-wrap gap-1.5',
                    children: (comms.vip_senders || []).map((s) =>
                      jsxs(
                        'span',
                        {
                          key: s,
                          className: 'inline-flex items-center gap-1 rounded-full border border-(--ui-border) px-2 py-0.5',
                          children: [
                            s,
                            jsx('button', { type: 'button', onClick: () => commsRule('vip', 'remove', s), children: '×' }),
                          ],
                        },
                        s,
                      ),
                    ),
                  }),
                  jsxs('div', {
                    className: 'mt-1 flex gap-1.5',
                    children: [
                      jsx('input', {
                        className: 'flex-1 rounded border border-(--ui-border) bg-transparent px-2 py-1',
                        placeholder: 'Add Ignore (email or @domain)',
                        value: ignoreInput,
                        onChange: (e) => setIgnoreInput(e.target.value),
                      }),
                      jsx('button', {
                        type: 'button',
                        className: btnBase,
                        disabled: busy || !ignoreInput.trim(),
                        onClick: () => {
                          commsRule('ignore', 'add', ignoreInput)
                          setIgnoreInput('')
                        },
                        children: '+ Ignore',
                      }),
                    ],
                  }),
                  jsx('div', {
                    className: 'flex flex-wrap gap-1.5',
                    children: (comms.ignore_senders || []).map((s) =>
                      jsxs(
                        'span',
                        {
                          key: s,
                          className: 'inline-flex items-center gap-1 rounded-full border border-(--ui-border) px-2 py-0.5',
                          children: [
                            s,
                            jsx('button', { type: 'button', onClick: () => commsRule('ignore', 'remove', s), children: '×' }),
                          ],
                        },
                        s,
                      ),
                    ),
                  }),
                  jsx('button', {
                    type: 'button',
                    className: `${btnBase} mt-2 self-start`,
                    disabled: busy,
                    onClick: runWarmup,
                    children: 'Suggest VIPs (Read-Only Warmup)',
                  }),
                  warmup &&
                    (warmup.candidates || []).length > 0 &&
                    jsx('div', {
                      className: 'flex flex-col gap-1 pt-1',
                      children: warmup.candidates.map((c) =>
                        jsxs(
                          'div',
                          {
                            key: c.email,
                            className: 'flex items-center justify-between gap-2',
                            children: [
                              jsx('span', { children: `${c.email} (${c.count})` }),
                              jsx('button', {
                                type: 'button',
                                className: btnPrimary,
                                disabled: busy,
                                onClick: () => commsRule('vip', 'add', c.email),
                                children: '+ VIP',
                              }),
                            ],
                          },
                          c.email,
                        ),
                      ),
                    }),
                ],
              }),
              jsxs('div', {
                className: 'flex flex-col gap-2.5 rounded-lg border border-(--ui-border) p-4 text-xs',
                children: [
                  jsx('div', { className: 'font-semibold text-sm', children: 'Stage 2 AI Header Triage & Calendars' }),
                  jsxs('div', {
                    className: 'flex items-center justify-between gap-2',
                    children: [
                      jsx('span', { children: 'Opt-in AI Header Triage (From + Subject)' }),
                      jsx('button', {
                        type: 'button',
                        className: comms.llm_triage ? btnPrimary : btnBase,
                        disabled: busy,
                        onClick: () => commsTriage({ enabled: !comms.llm_triage }),
                        children: comms.llm_triage ? 'ON (cached)' : 'OFF (0 tokens)',
                      }),
                    ],
                  }),
                  jsxs('div', {
                    className: 'flex items-center justify-between gap-2',
                    children: [
                      jsx('span', {
                        className: 'text-(--ui-text-tertiary)',
                        children: `Max uncached/scan (cached: ${comms.triage_cache_count || 0})`,
                      }),
                      jsxs('div', {
                        className: 'flex gap-1.5',
                        children: [
                          jsx('input', {
                            type: 'number',
                            min: 1,
                            max: 20,
                            className: 'w-16 rounded border border-(--ui-border) bg-transparent px-2 py-1 text-xs',
                            value: triageCapInput,
                            onChange: (e) => setTriageCapInput(e.target.value),
                          }),
                          jsx('button', {
                            type: 'button',
                            className: btnBase,
                            disabled: busy,
                            onClick: () => commsTriage({ max_per_scan: parseInt(triageCapInput, 10) || 5 }),
                            children: 'Save',
                          }),
                        ],
                      }),
                    ],
                  }),
                  jsx('div', {
                    className: 'text-[11px] text-(--ui-text-tertiary)',
                    children: 'Headers-only (never bodies, never bulk/promo). Pin a dedicated model under auxiliary.lookout_mail_triage.',
                  }),
                  jsx('div', { className: 'mt-1 font-semibold text-sm', children: 'Google Calendars (Read-Only)' }),
                  jsx('div', {
                    className: 'text-(--ui-text-tertiary)',
                    children: `Active: ${(comms.calendar_ids || ['primary']).join(', ')}`,
                  }),
                  jsx('button', {
                    type: 'button',
                    className: `${btnBase} self-start`,
                    disabled: busy,
                    onClick: discoverCalendars,
                    children: 'Discover Google Calendars',
                  }),
                  cals &&
                    cals.length > 0 &&
                    jsx('div', {
                      className: 'flex flex-col gap-1.5 pt-1',
                      children: cals.map((c) =>
                        jsxs(
                          'div',
                          {
                            key: c.id,
                            className: 'flex items-center justify-between gap-2',
                            children: [
                              jsx('span', { children: `${c.summary}${c.active ? ' (active)' : ''}` }),
                              !c.active &&
                                jsx('button', {
                                  type: 'button',
                                  className: btnPrimary,
                                  disabled: busy,
                                  onClick: () => commsRule('calendar', 'add', c.id),
                                  children: '+ Add',
                                }),
                            ],
                          },
                          c.id,
                        ),
                      ),
                    }),
                ],
              }),
            ],
          }),
      ],
    })
  }

  return { StatusChip, LookoutDesktopPage }
}

export default {
  id: 'hermes-lookout',
  name: 'Hermes Lookout',
  register(ctx) {
    const { StatusChip, LookoutDesktopPage } = createLookoutComponents(ctx)
    ctx.registerMany([
      {
        id: 'page',
        area: ROUTES_AREA,
        data: { path: '/lookout' },
        render: () => jsx(LookoutDesktopPage, {}),
      },
      {
        id: 'nav',
        area: SIDEBAR_NAV_AREA,
        order: 65,
        data: { path: '/lookout', label: 'Lookout', codicon: 'eye' },
      },
      {
        id: 'status-chip',
        area: STATUSBAR_AREAS.right,
        order: 125,
        render: () => jsx(StatusChip, {}),
      },
      {
        id: 'open',
        area: PALETTE_AREA,
        data: {
          id: 'hermes-lookout.open',
          label: 'Open Hermes Lookout',
          keywords: ['lookout', 'inbox', 'proactive', 'quiet', 'vip'],
          run: () => host.navigate('/lookout'),
        },
      },
    ])
  },
}
