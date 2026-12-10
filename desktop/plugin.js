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
    const [loadErr, setLoadErr] = useState('')
    const [loading, setLoading] = useState(true)
    const [busy, setBusy] = useState(false)
    const [tab, setTab] = useState('inbox')
    const [filter, setFilter] = useState('open')
    const [cals, setCals] = useState(null)
    const [warmup, setWarmup] = useState(null)

    const notify = useCallback((message, kind = 'info') => {
      try {
        host.notify({ kind, message: String(message || '') })
      } catch {}
    }, [])

    const refresh = useCallback(() => {
      setLoading(true)
      setLoadErr('')
      return ctx
        .rest('/overview')
        .then((res) => {
          setData(res)
        })
        .catch((err) => {
          const msg = `Failed to load Lookout: ${err?.message || err}`
          setLoadErr(msg)
          notify(msg, 'error')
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

    if (!data) {
      return jsxs('div', {
        className: 'flex flex-col items-start gap-3 p-6 text-sm',
        children: [
          jsx('div', { className: 'text-red-400', children: loadErr || 'Could not load Hermes Lookout overview.' }),
          jsx('button', {
            type: 'button',
            className: 'rounded-md border border-(--ui-border) px-2.5 py-1 text-xs font-medium',
            onClick: refresh,
            children: 'Retry',
          }),
        ],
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
                jsx('span', {
                  className:
                    'rounded-md border border-(--ui-border) px-2.5 py-1 text-xs font-semibold uppercase text-(--ui-text-secondary)',
                  children: `Mode: ${lo.mode || 'shadow'}`,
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
            ['controls', 'Settings (Read-Only)'],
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
                                it.state !== 'open' &&
                                  jsx('span', { className: 'rounded bg-(--ui-bg-hover) px-1.5 py-0.5 text-[10px] uppercase', children: it.state }),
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

        // SETTINGS TAB (read-only view; edits go via Settings -> Plugins or /lookout)
        tab === 'controls' &&
          jsxs('div', {
            className: 'grid gap-4 sm:grid-cols-2',
            children: [
              jsxs('div', {
                className: 'flex flex-col gap-2.5 rounded-lg border border-(--ui-border) p-4 text-xs',
                children: [
                  jsx('div', { className: 'font-semibold text-sm', children: 'Active Modules & Delivery' }),
                  [
                    ['Operating Mode', String(lo.mode || 'shadow').toUpperCase()],
                    ['Background Radar', lo.radar_enabled ? 'ON' : 'OFF'],
                    ['Gateway Pushes', lo.notify_via_gateway ? 'ON' : 'OFF'],
                    ['Notify Channel', lo.notify_channel || 'auto'],
                    ['Telegram Inline Buttons', lo.telegram_inline_buttons ? 'ON' : 'OFF'],
                    ['Adaptive Silence', lo.adaptive_silence ? 'ON' : 'OFF'],
                    ['Desktop Chat Nudge', lo.desktop_nudge_on_chat ? 'ON' : 'OFF'],
                    ['Overnight Catch-up', lo.overnight_catchup !== false ? 'ON' : 'OFF'],
                  ].map(([label, val]) =>
                    jsxs(
                      'div',
                      {
                        key: label,
                        className: 'flex items-center justify-between',
                        children: [
                          jsx('span', { className: 'text-(--ui-text-secondary)', children: label }),
                          jsx('span', { className: 'rounded border border-(--ui-border) px-2 py-0.5 font-medium', children: val }),
                        ],
                      },
                      label,
                    ),
                  ),
                ],
              }),
              jsxs('div', {
                className: 'flex flex-col gap-2.5 rounded-lg border border-(--ui-border) p-4 text-xs',
                children: [
                  jsx('div', { className: 'font-semibold text-sm', children: 'Quiet Hours, Limits & How to Edit' }),
                  [
                    ['Quiet Hours', lo.quiet_hours || 'off'],
                    ['Inbox Auto-TTL', lo.proposal_expire_days ? `${lo.proposal_expire_days} days` : 'off'],
                    ['Daily Push Cap', lo.max_pushes_per_day === 0 ? 'unlimited' : `${lo.max_pushes_per_day ?? 5} / day`],
                    ['Saved Interruptions (7d)', String((lo.delivery_stats_7d && lo.delivery_stats_7d.saved_interruptions) || 0)],
                    ['Radar Sources', (lo.sources || []).join(', ') || 'none'],
                  ].map(([label, val]) =>
                    jsxs(
                      'div',
                      {
                        key: label,
                        className: 'flex items-center justify-between gap-2',
                        children: [
                          jsx('span', { className: 'text-(--ui-text-secondary)', children: label }),
                          jsx('span', { className: 'font-medium', children: val }),
                        ],
                      },
                      label,
                    ),
                  ),
                  jsx('div', {
                    className: 'mt-2 rounded-md border border-dashed border-(--ui-border) p-2.5 text-[11px] text-(--ui-text-tertiary)',
                    children:
                      'This panel never rewrites config.yaml. Change settings via Settings -> Plugins -> Hermes Lookout, or in chat via /lookout mode, /lookout quiet, /lookout radar, /lookout notify, or natural language.',
                  }),
                ],
              }),
            ],
          }),

        // COMMS TAB (read-only rules snapshot + read-only discovery/warmup helpers)
        tab === 'comms' &&
          jsxs('div', {
            className: 'grid gap-4 sm:grid-cols-2',
            children: [
              jsxs('div', {
                className: 'flex flex-col gap-2.5 rounded-lg border border-(--ui-border) p-4 text-xs',
                children: [
                  jsx('div', { className: 'font-semibold text-sm', children: 'VIP & Ignore Senders (Read-Only)' }),
                  jsx('div', { className: 'text-[11px] uppercase text-(--ui-text-tertiary)', children: 'VIP Senders' }),
                  jsx('div', {
                    className: 'flex flex-wrap gap-1.5',
                    children:
                      (comms.vip_senders || []).length === 0
                        ? jsx('span', { className: 'text-(--ui-text-tertiary)', children: 'No VIP senders configured.' })
                        : (comms.vip_senders || []).map((s) =>
                            jsx(
                              'span',
                              {
                                key: s,
                                className: 'inline-flex items-center rounded-full border border-(--ui-border) px-2 py-0.5',
                                children: s,
                              },
                              s,
                            ),
                          ),
                  }),
                  jsx('div', { className: 'mt-1 text-[11px] uppercase text-(--ui-text-tertiary)', children: 'Ignored Senders' }),
                  jsx('div', {
                    className: 'flex flex-wrap gap-1.5',
                    children:
                      (comms.ignore_senders || []).length === 0
                        ? jsx('span', { className: 'text-(--ui-text-tertiary)', children: 'No ignored senders configured.' })
                        : (comms.ignore_senders || []).map((s) =>
                            jsx(
                              'span',
                              {
                                key: s,
                                className: 'inline-flex items-center rounded-full border border-(--ui-border) px-2 py-0.5',
                                children: s,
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
                            className: 'flex flex-wrap items-center justify-between gap-2',
                            children: [
                              jsx('span', { children: `${c.email} (${c.count})` }),
                              jsx('code', {
                                className: 'rounded bg-(--ui-bg-hover) px-1.5 py-0.5 text-[10px]',
                                children: `/comms vip add ${c.email}`,
                              }),
                            ],
                          },
                          c.email,
                        ),
                      ),
                    }),
                  jsx('div', {
                    className: 'mt-1 rounded-md border border-dashed border-(--ui-border) p-2.5 text-[11px] text-(--ui-text-tertiary)',
                    children:
                      'Edit Mail & Calendar rules in hermes-lookout-comms via /comms vip, /comms ignore, /comms triage, /comms calendar, or natural language (comms_rules).',
                  }),
                ],
              }),
              jsxs('div', {
                className: 'flex flex-col gap-2.5 rounded-lg border border-(--ui-border) p-4 text-xs',
                children: [
                  jsx('div', { className: 'font-semibold text-sm', children: 'Stage 2 AI Header Triage, Health & Calendars' }),
                  jsxs('div', {
                    className: 'flex items-center justify-between gap-2',
                    children: [
                      jsx('span', { className: 'text-(--ui-text-secondary)', children: 'Stage 2 AI Header Triage' }),
                      jsx('span', {
                        className: 'rounded border border-(--ui-border) px-2 py-0.5 font-medium',
                        children: comms.llm_triage
                          ? `ON (max ${comms.max_llm_triage_per_scan ?? 5}/scan · cached ${comms.triage_cache_count || 0})`
                          : 'OFF (0 tokens)',
                      }),
                    ],
                  }),
                  jsxs('div', {
                    className: 'flex items-center justify-between gap-2',
                    children: [
                      jsx('span', { className: 'text-(--ui-text-secondary)', children: 'Mail Accounts / IMAP IDLE' }),
                      jsx('span', {
                        className: 'font-medium',
                        children: `${(comms.mail_accounts || ['default']).join(', ')} · IDLE ${comms.realtime_idle ? 'ON' : 'OFF'}`,
                      }),
                    ],
                  }),
                  (comms.source_health || []).length > 0 &&
                    jsxs('div', {
                      className: 'flex flex-col gap-1',
                      children: [
                        jsx('div', { className: 'text-[11px] uppercase text-(--ui-text-tertiary)', children: 'Source Health' }),
                        ...(comms.source_health || []).map((h) =>
                          jsxs(
                            'div',
                            {
                              key: h.source,
                              className: 'flex items-center justify-between gap-2',
                              children: [
                                jsx('span', { children: h.source }),
                                jsx('span', {
                                  className: h.degraded ? 'font-medium text-amber-400' : 'text-(--ui-text-tertiary)',
                                  children: h.degraded
                                    ? `degraded (${h.consecutive_failures}×)`
                                    : `ok${h.last_ok_at ? ` · ${h.last_ok_at}` : ''}`,
                                }),
                              ],
                            },
                            h.source,
                          ),
                        ),
                      ],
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
                            className: 'flex flex-wrap items-center justify-between gap-2',
                            children: [
                              jsx('span', { children: `${c.summary}${c.active ? ' (active)' : ''}` }),
                              !c.active &&
                                jsx('code', {
                                  className: 'rounded bg-(--ui-bg-hover) px-1.5 py-0.5 text-[10px]',
                                  children: `/comms calendar add ${c.id}`,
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
