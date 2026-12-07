/* Hermes Lookout Web Dashboard Tab (zero-build IIFE via window.__HERMES_PLUGIN_SDK__) */
(function () {
  "use strict";

  const SDK = window.__HERMES_PLUGIN_SDK__;
  if (!SDK || !window.__HERMES_PLUGINS__) return;

  const React = SDK.React;
  const h = React.createElement;
  const hooks = SDK.hooks || React;
  const useState = hooks.useState || React.useState;
  const useEffect = hooks.useEffect || React.useEffect;
  const useCallback = hooks.useCallback || React.useCallback;

  const API_BASE = "/api/plugins/hermes-lookout";

  function api(path, options) {
    return SDK.fetchJSON(API_BASE + path, options);
  }

  function postJSON(path, body) {
    return api(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
  }

  function LookoutPage() {
    const [data, setData] = useState(null);
    const [loading, setLoading] = useState(true);
    const [busy, setBusy] = useState(false);
    const [tab, setTab] = useState("inbox");
    const [inboxFilter, setInboxFilter] = useState("open");
    const [notice, setNotice] = useState(null); // { kind: 'ok'|'err', text: string }

    // Inline form states
    const [quietInput, setQuietInput] = useState("");
    const [ttlInput, setTtlInput] = useState("7");
    const [limitInput, setLimitInput] = useState("5");
    const [vipInput, setVipInput] = useState("");
    const [ignoreInput, setIgnoreInput] = useState("");
    const [calInput, setCalInput] = useState("");
    const [triageCapInput, setTriageCapInput] = useState("5");
    const [discoveredCals, setDiscoveredCals] = useState(null);
    const [warmupResult, setWarmupResult] = useState(null);

    const flash = useCallback(function (text, kind) {
      setNotice({ kind: kind || "ok", text: String(text || "") });
    }, []);

    const refresh = useCallback(function () {
      setLoading(true);
      return api("/overview")
        .then(function (res) {
          setData(res);
          if (res && res.lookout) {
            setQuietInput(res.lookout.quiet_hours || "off");
            setTtlInput(String(res.lookout.proposal_expire_days ?? 7));
            setLimitInput(String(res.lookout.max_pushes_per_day ?? 5));
          }
          if (res && res.comms) {
            setTriageCapInput(String(res.comms.max_llm_triage_per_scan ?? 5));
          }
        })
        .catch(function (err) {
          flash("Failed to load Lookout overview: " + (err && err.message ? err.message : String(err)), "err");
        })
        .finally(function () {
          setLoading(false);
        });
    }, [flash]);

    useEffect(function () {
      refresh();
    }, [refresh]);

    function runAction(fn) {
      setBusy(true);
      return fn()
        .then(function (res) {
          if (res && res.message) flash(res.message, "ok");
          return refresh();
        })
        .catch(function (err) {
          flash(err && err.message ? err.message : String(err), "err");
        })
        .finally(function () {
          setBusy(false);
        });
    }

    function handleProposal(id, action, duration) {
      return runAction(function () {
        return postJSON("/proposals/" + id + "/action", { action: action, duration: duration || "" });
      });
    }

    function handleForgetDecline(id) {
      return runAction(function () {
        return api("/declines/" + id, { method: "DELETE" });
      });
    }

    function handleSaveSettings(patch) {
      return runAction(function () {
        return postJSON("/settings", patch);
      });
    }

    function handleCommsRule(kind, op, value) {
      const clean = String(value || "").trim();
      if (!clean) return;
      return runAction(function () {
        return postJSON("/comms/rules", { kind: kind, op: op, value: clean });
      });
    }

    function handleCommsTriage(patch) {
      return runAction(function () {
        return postJSON("/comms/triage", patch);
      });
    }

    function handleDiscoverCalendars() {
      setBusy(true);
      postJSON("/comms/calendars/discover", {})
        .then(function (res) {
          if (!res || !res.ok) {
            flash((res && res.error) || "Calendar discovery failed.", "err");
          } else {
            setDiscoveredCals(res.calendars || []);
            flash("Found " + (res.calendars || []).length + " readable Google Calendar(s).", "ok");
          }
        })
        .catch(function (err) {
          flash(err && err.message ? err.message : String(err), "err");
        })
        .finally(function () {
          setBusy(false);
        });
    }

    function handleWarmup() {
      setBusy(true);
      postJSON("/comms/warmup", {})
        .then(function (res) {
          if (!res || !res.ok) {
            flash((res && res.error) || "Contact warmup failed.", "err");
          } else {
            setWarmupResult(res);
            flash(
              "Scanned " + (res.scanned || 0) + " headers (" + (res.backend || "mail") + ", read-only, 0 tokens): " +
              (res.candidates || []).length + " VIP suggestion(s).",
              "ok"
            );
          }
        })
        .catch(function (err) {
          flash(err && err.message ? err.message : String(err), "err");
        })
        .finally(function () {
          setBusy(false);
        });
    }

    if (loading && !data) {
      return h("div", { className: "hl-page" }, h("div", { className: "hl-empty" }, "Loading Hermes Lookout…"));
    }

    const lo = (data && data.lookout) || {};
    const counts = (data && data.counts) || {};
    const inbox = (data && data.inbox) || { open: [], snoozed: [], history: [] };
    const declines = (data && data.declines) || [];
    const comms = (data && data.comms) || {};
    const visibleItems = inbox[inboxFilter] || [];

    return h(
      "div",
      { className: "hl-page" },
      // Header
      h(
        "div",
        { className: "hl-header" },
        h(
          "div",
          { className: "hl-title-wrap" },
          h("h1", null, "👁 Hermes Lookout"),
          h("p", { className: "hl-subtitle" }, "Zero-token proactive inbox triage, adaptive silence & read-only Mail/Calendar rules")
        ),
        h(
          "div",
          { className: "hl-actions-row" },
          h(
            "div",
            { className: "hl-mode-group", role: "group", "aria-label": "Operating mode" },
            ["off", "shadow", "suggest", "full"].map(function (m) {
              return h(
                "button",
                {
                  key: m,
                  type: "button",
                  disabled: busy,
                  className: "hl-mode-btn" + (lo.mode === m ? " active" : ""),
                  onClick: function () { handleSaveSettings({ mode: m }); },
                },
                m
              );
            })
          ),
          h(
            "button",
            { type: "button", className: "hl-btn", disabled: busy || loading, onClick: refresh },
            loading ? "Refreshing…" : "↻ Refresh"
          )
        )
      ),

      // Status banner
      notice && h("div", { className: "hl-banner" + (notice.kind === "err" ? " err" : "") }, notice.text),

      // Summary metrics
      h(
        "div",
        { className: "hl-stats-grid" },
        h(
          "div",
          { className: "hl-stat-card" },
          h("div", { className: "hl-stat-label" }, "Open Inbox"),
          h("div", { className: "hl-stat-value" }, String(counts.open || 0)),
          h("div", { className: "hl-stat-sub" }, (counts.snoozed || 0) + " snoozed · " + (counts.declines || 0) + " declines")
        ),
        h(
          "div",
          { className: "hl-stat-card" },
          h("div", { className: "hl-stat-label" }, "Pushes Today"),
          h(
            "div",
            { className: "hl-stat-value" },
            String(lo.pushes_today || 0) + " / " + (lo.max_pushes_per_day === 0 ? "∞" : String(lo.max_pushes_per_day || 5))
          ),
          h("div", { className: "hl-stat-sub" }, "Channel: " + (lo.notify_channel || "auto") + " · Buttons: " + (lo.telegram_inline_buttons ? "on" : "off"))
        ),
        h(
          "div",
          { className: "hl-stat-card" },
          h("div", { className: "hl-stat-label" }, "Quiet & Silence"),
          h("div", { className: "hl-stat-value" }, lo.quiet_hours || "off"),
          h("div", { className: "hl-stat-sub" }, "Adaptive: " + (lo.adaptive_silence ? "on" : "off") + " (" + (lo.unanswered_pushes || 0) + ") · Saved 7d: " + ((lo.delivery_stats_7d && lo.delivery_stats_7d.saved_interruptions) || 0))
        ),
        h(
          "div",
          { className: "hl-stat-card" },
          h("div", { className: "hl-stat-label" }, "Mail & Calendar"),
          h(
            "div",
            { className: "hl-stat-value" },
            comms.installed
              ? (function () {
                  var deg = (comms.source_health || []).filter(function (x) { return x && x.degraded; });
                  return deg.length > 0 ? String(comms.mode || "shadow") + " · " + deg.length + " degraded" : String(comms.mode || "shadow");
                })()
              : "not installed"
          ),
          h(
            "div",
            { className: "hl-stat-sub" },
            comms.installed
              ? "IDLE: " + (comms.realtime_idle ? "on" : "off") + " · AI Triage: " + (comms.llm_triage ? "on" : "off") + " · VIP: " + (comms.vip_senders || []).length
              : "Install hermes-lookout-comms"
          )
        )
      ),

      // Main section tabs
      h(
        "div",
        { className: "hl-tabs" },
        [
          ["inbox", "Inbox (" + (counts.total_open || 0) + ")"],
          ["declines", "Declines (" + (counts.declines || 0) + ")"],
          ["controls", "Controls & Delivery"],
          ["comms", "Mail & Calendar Rules"],
        ].map(function (entry) {
          return h(
            "button",
            {
              key: entry[0],
              type: "button",
              className: "hl-tab" + (tab === entry[0] ? " active" : ""),
              onClick: function () { setTab(entry[0]); },
            },
            entry[1]
          );
        })
      ),

      // TAB 1: INBOX
      tab === "inbox" && h(
        "div",
        null,
        h(
          "div",
          { className: "hl-subfilters" },
          [
            ["open", "Open (" + (inbox.open || []).length + ")"],
            ["snoozed", "Snoozed (" + (inbox.snoozed || []).length + ")"],
            ["history", "History (" + (inbox.history || []).length + ")"],
          ].map(function (f) {
            return h(
              "button",
              {
                key: f[0],
                type: "button",
                className: "hl-pill" + (inboxFilter === f[0] ? " active" : ""),
                onClick: function () { setInboxFilter(f[0]); },
              },
              f[1]
            );
          })
        ),
        visibleItems.length === 0
          ? h("div", { className: "hl-empty" }, "No items in this view. Lookout only surfaces genuinely new items.")
          : h(
              "div",
              { className: "hl-list" },
              visibleItems.map(function (it) {
                const isHigh = it.priority === "high";
                return h(
                  "div",
                  { key: it.id, className: "hl-card" + (isHigh ? " high" : "") },
                  h(
                    "div",
                    { className: "hl-card-head" },
                    h(
                      "div",
                      { className: "hl-card-meta" },
                      h("strong", null, "#" + it.id),
                      isHigh && h("span", { className: "hl-badge high" }, "HIGH"),
                      h("span", { className: "hl-badge" }, it.source),
                      it.is_snoozed && h("span", { className: "hl-badge snoozed" }, "Snoozed until " + it.snooze_until),
                      it.state !== "open" && h("span", { className: "hl-badge ok" }, it.state),
                      h("span", null, it.created_at)
                    )
                  ),
                  h("div", { className: "hl-card-title" }, it.title),
                  it.reason && h("div", { className: "hl-card-detail" }, h("strong", null, "Why: "), it.reason),
                  it.suggested_action && h("div", { className: "hl-card-detail" }, h("strong", null, "Suggested: "), it.suggested_action),
                  it.state === "open" && h(
                    "div",
                    { className: "hl-card-actions" },
                    h("button", { type: "button", className: "hl-btn primary", disabled: busy, onClick: function () { handleProposal(it.id, "accept"); } }, "✓ Accept"),
                    h("button", { type: "button", className: "hl-btn", disabled: busy, onClick: function () { handleProposal(it.id, "snooze", "2h"); } }, "⏰ 2h"),
                    h("button", { type: "button", className: "hl-btn", disabled: busy, onClick: function () { handleProposal(it.id, "snooze", "evening"); } }, "🌆 Evening"),
                    h("button", { type: "button", className: "hl-btn", disabled: busy, onClick: function () { handleProposal(it.id, "snooze", "tomorrow"); } }, "🌅 Tomorrow"),
                    h("button", { type: "button", className: "hl-btn", disabled: busy, onClick: function () { handleProposal(it.id, "dismiss"); } }, "✓ Done"),
                    h("button", { type: "button", className: "hl-btn danger", disabled: busy, onClick: function () { handleProposal(it.id, "decline"); } }, "🚫 Decline")
                  )
                );
              })
            )
      ),

      // TAB 2: DECLINES
      tab === "declines" && (
        declines.length === 0
          ? h("div", { className: "hl-empty" }, "No active remembered declines.")
          : h(
              "div",
              { className: "hl-list" },
              declines.map(function (d) {
                return h(
                  "div",
                  { key: d.id, className: "hl-card" },
                  h(
                    "div",
                    { className: "hl-card-head" },
                    h("div", { className: "hl-card-title" }, "#" + d.id + " · " + d.summary),
                    h(
                      "button",
                      { type: "button", className: "hl-btn danger", disabled: busy, onClick: function () { handleForgetDecline(d.id); } },
                      "Forget"
                    )
                  ),
                  h("div", { className: "hl-card-detail" }, "Target: " + d.target_key + " · Created: " + d.created_at + " · Expires: " + d.expires_at)
                );
              })
            )
      ),

      // TAB 3: CONTROLS & DELIVERY
      tab === "controls" && h(
        "div",
        { className: "hl-grid-2" },
        h(
          "div",
          { className: "hl-card" },
          h("h2", { className: "hl-section-title" }, "Delivery & Anti-Noise"),
          h(
            "div",
            { className: "hl-form-row" },
            h("span", null, "Background Radar (read-only)"),
            h("button", { type: "button", className: "hl-btn" + (lo.radar_enabled ? " primary" : ""), disabled: busy, onClick: function () { handleSaveSettings({ radar_enabled: !lo.radar_enabled }); } }, lo.radar_enabled ? "ON" : "OFF")
          ),
          h(
            "div",
            { className: "hl-form-row" },
            h("span", null, "Active Gateway Pushes"),
            h("button", { type: "button", className: "hl-btn" + (lo.notify_via_gateway ? " primary" : ""), disabled: busy, onClick: function () { handleSaveSettings({ notify_via_gateway: !lo.notify_via_gateway }); } }, lo.notify_via_gateway ? "ON" : "OFF")
          ),
          h(
            "div",
            { className: "hl-form-row" },
            h("span", null, "One-Tap Telegram Buttons (0 tokens)"),
            h("button", { type: "button", className: "hl-btn" + (lo.telegram_inline_buttons ? " primary" : ""), disabled: busy, onClick: function () { handleSaveSettings({ telegram_inline_buttons: !lo.telegram_inline_buttons }); } }, lo.telegram_inline_buttons ? "ON" : "OFF")
          ),
          h(
            "div",
            { className: "hl-form-row" },
            h("span", null, "Adaptive Silence (Ignore-Backoff)"),
            h("button", { type: "button", className: "hl-btn" + (lo.adaptive_silence ? " primary" : ""), disabled: busy, onClick: function () { handleSaveSettings({ adaptive_silence: !lo.adaptive_silence }); } }, lo.adaptive_silence ? "ON" : "OFF")
          ),
          h(
            "div",
            { className: "hl-form-row" },
            h("span", null, "Interactive Desktop Chat Nudge"),
            h("button", { type: "button", className: "hl-btn" + (lo.desktop_nudge_on_chat ? " primary" : ""), disabled: busy, onClick: function () { handleSaveSettings({ desktop_nudge_on_chat: !lo.desktop_nudge_on_chat }); } }, lo.desktop_nudge_on_chat ? "ON" : "OFF")
          ),
          h(
            "div",
            { className: "hl-form-row" },
            h("span", null, "Overnight Background Catch-up"),
            h("button", { type: "button", className: "hl-btn" + (lo.overnight_catchup !== false ? " primary" : ""), disabled: busy, onClick: function () { handleSaveSettings({ overnight_catchup: lo.overnight_catchup === false }); } }, lo.overnight_catchup !== false ? "ON" : "OFF")
          )
        ),
        h(
          "div",
          { className: "hl-card" },
          h("h2", { className: "hl-section-title" }, "Quiet Hours, Channel & Housekeeping"),
          h(
            "div",
            { className: "hl-form-row" },
            h("span", null, "Notify Channel"),
            h(
              "select",
              {
                className: "hl-input",
                value: lo.notify_channel || "auto",
                disabled: busy,
                onChange: function (e) { handleSaveSettings({ notify_channel: e.target.value }); },
              },
              ["auto", "telegram", "desktop", "both"].map(function (c) {
                return h("option", { key: c, value: c }, c);
              })
            )
          ),
          h(
            "div",
            { className: "hl-form-row" },
            h("span", null, "Quiet Hours (HH:MM-HH:MM or off)"),
            h(
              "div",
              { className: "hl-actions-row" },
              h("input", { className: "hl-input", style: { width: "130px" }, value: quietInput, onChange: function (e) { setQuietInput(e.target.value); } }),
              h("button", { type: "button", className: "hl-btn primary", disabled: busy, onClick: function () { handleSaveSettings({ quiet_hours: quietInput }); } }, "Save")
            )
          ),
          h(
            "div",
            { className: "hl-form-row" },
            h("span", null, "Inbox Auto-TTL (days, 0 = off)"),
            h(
              "div",
              { className: "hl-actions-row" },
              h("input", { className: "hl-input", type: "number", min: 0, max: 365, style: { width: "80px" }, value: ttlInput, onChange: function (e) { setTtlInput(e.target.value); } }),
              h("button", { type: "button", className: "hl-btn primary", disabled: busy, onClick: function () { handleSaveSettings({ proposal_expire_days: parseInt(ttlInput, 10) || 0 }); } }, "Save")
            )
          ),
          h(
            "div",
            { className: "hl-form-row" },
            h("span", null, "Daily Push Cap (0 = unlimited)"),
            h(
              "div",
              { className: "hl-actions-row" },
              h("input", { className: "hl-input", type: "number", min: 0, max: 100, style: { width: "80px" }, value: limitInput, onChange: function (e) { setLimitInput(e.target.value); } }),
              h("button", { type: "button", className: "hl-btn primary", disabled: busy, onClick: function () { handleSaveSettings({ max_pushes_per_day: parseInt(limitInput, 10) || 0 }); } }, "Save")
            )
          )
        )
      ),

      // TAB 4: MAIL & CALENDAR RULES
      tab === "comms" && h(
        "div",
        { className: "hl-grid-2" },
        h(
          "div",
          { className: "hl-card" },
          h("h2", { className: "hl-section-title" }, "VIP Senders (always [HIGH] priority)"),
          h(
            "div",
            { className: "hl-inline-form" },
            h("input", {
              className: "hl-input",
              placeholder: "email@example.org or @domain.org",
              value: vipInput,
              onChange: function (e) { setVipInput(e.target.value); },
            }),
            h("button", {
              type: "button",
              className: "hl-btn primary",
              disabled: busy || !vipInput.trim(),
              onClick: function () { handleCommsRule("vip", "add", vipInput); setVipInput(""); },
            }, "+ Add")
          ),
          h(
            "div",
            { className: "hl-chip-list", style: { marginBottom: "14px" } },
            (comms.vip_senders || []).length === 0
              ? h("span", { className: "hl-card-detail" }, "No VIP senders yet.")
              : (comms.vip_senders || []).map(function (s) {
                  return h(
                    "span",
                    { key: s, className: "hl-chip" },
                    s,
                    h("button", { type: "button", className: "hl-chip-x", disabled: busy, onClick: function () { handleCommsRule("vip", "remove", s); } }, "×")
                  );
                })
          ),
          h("h2", { className: "hl-section-title" }, "Ignored Senders (always dropped)"),
          h(
            "div",
            { className: "hl-inline-form" },
            h("input", {
              className: "hl-input",
              placeholder: "promo@shop.example or @newsletter.org",
              value: ignoreInput,
              onChange: function (e) { setIgnoreInput(e.target.value); },
            }),
            h("button", {
              type: "button",
              className: "hl-btn",
              disabled: busy || !ignoreInput.trim(),
              onClick: function () { handleCommsRule("ignore", "add", ignoreInput); setIgnoreInput(""); },
            }, "+ Add")
          ),
          h(
            "div",
            { className: "hl-chip-list", style: { marginBottom: "14px" } },
            (comms.ignore_senders || []).length === 0
              ? h("span", { className: "hl-card-detail" }, "No ignored senders yet.")
              : (comms.ignore_senders || []).map(function (s) {
                  return h(
                    "span",
                    { key: s, className: "hl-chip" },
                    s,
                    h("button", { type: "button", className: "hl-chip-x", disabled: busy, onClick: function () { handleCommsRule("ignore", "remove", s); } }, "×")
                  );
                })
          ),
          h(
            "div",
            { style: { marginTop: "8px" } },
            h("button", { type: "button", className: "hl-btn", disabled: busy, onClick: handleWarmup }, "✨ Suggest VIPs (Read-Only Header Warmup)")
          ),
          warmupResult && (warmupResult.candidates || []).length > 0 && h(
            "div",
            { className: "hl-list", style: { marginTop: "10px" } },
            warmupResult.candidates.map(function (c) {
              return h(
                "div",
                { key: c.email, className: "hl-form-row" },
                h("span", null, (c.name ? c.name + " · " : "") + c.email + " (" + c.count + " emails)"),
                h("button", { type: "button", className: "hl-btn primary", disabled: busy, onClick: function () { handleCommsRule("vip", "add", c.email); } }, "+ Promote VIP")
              );
            })
          )
        ),
        h(
          "div",
          { className: "hl-card" },
          h("h2", { className: "hl-section-title" }, "Monitored Accounts & Google Calendars"),
          h("div", { className: "hl-card-detail", style: { marginBottom: "10px" } }, "Mail accounts (read-only): " + (comms.mail_accounts || ["default"]).join(", ") + " · IMAP IDLE: " + (comms.realtime_idle ? "on" : "off")),
          h(
            "div",
            { className: "hl-form-row", style: { marginBottom: "6px" } },
            h("span", null, "Stage 2 AI Header Triage (opt-in, From+Subject only)"),
            h("button", {
              type: "button",
              className: "hl-btn" + (comms.llm_triage ? " primary" : ""),
              disabled: busy,
              onClick: function () { handleCommsTriage({ enabled: !comms.llm_triage }); },
            }, comms.llm_triage ? "ON (cached)" : "OFF (0 tokens)")
          ),
          h(
            "div",
            { className: "hl-form-row", style: { marginBottom: "8px" } },
            h("span", { className: "hl-card-detail" }, "Max uncached calls/scan (cached: " + String(comms.triage_cache_count || 0) + ")"),
            h(
              "div",
              { className: "hl-actions-row" },
              h("input", {
                className: "hl-input",
                type: "number",
                min: 1,
                max: 20,
                style: { width: "70px" },
                value: triageCapInput,
                onChange: function (e) { setTriageCapInput(e.target.value); },
              }),
              h("button", {
                type: "button",
                className: "hl-btn",
                disabled: busy,
                onClick: function () { handleCommsTriage({ max_per_scan: parseInt(triageCapInput, 10) || 5 }); },
              }, "Save")
            )
          ),
          h("div", { className: "hl-card-detail", style: { marginBottom: "14px" } }, "Runs only on ambiguous unread human emails (never bodies, never bulk/promo). Pin a dedicated model via auxiliary.lookout_mail_triage."),
          h(
            "div",
            { className: "hl-inline-form" },
            h("input", {
              className: "hl-input",
              placeholder: "primary or shared@group.calendar.google.com",
              value: calInput,
              onChange: function (e) { setCalInput(e.target.value); },
            }),
            h("button", {
              type: "button",
              className: "hl-btn primary",
              disabled: busy || !calInput.trim(),
              onClick: function () { handleCommsRule("calendar", "add", calInput); setCalInput(""); },
            }, "+ Add")
          ),
          h(
            "div",
            { className: "hl-chip-list", style: { marginBottom: "14px" } },
            (comms.calendar_ids || ["primary"]).map(function (cid) {
              return h(
                "span",
                { key: cid, className: "hl-chip" },
                cid,
                cid !== "primary" && h("button", { type: "button", className: "hl-chip-x", disabled: busy, onClick: function () { handleCommsRule("calendar", "remove", cid); } }, "×")
              );
            })
          ),
          h("button", { type: "button", className: "hl-btn", disabled: busy, onClick: handleDiscoverCalendars }, "🔍 Discover Google Calendars (Read-Only GET)"),
          discoveredCals && discoveredCals.length > 0 && h(
            "div",
            { className: "hl-list", style: { marginTop: "10px" } },
            discoveredCals.map(function (c) {
              return h(
                "div",
                { key: c.id, className: "hl-form-row" },
                h("span", null, c.summary + (c.active ? " (active)" : "")),
                !c.active && h("button", { type: "button", className: "hl-btn primary", disabled: busy, onClick: function () { handleCommsRule("calendar", "add", c.id); } }, "+ Add")
              );
            })
          )
        )
      )
    );
  }

  window.__HERMES_PLUGINS__.register("hermes-lookout", LookoutPage);
})();
