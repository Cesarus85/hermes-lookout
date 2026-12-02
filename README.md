# hermes-proactive

Ein modulares, stdlib-basiertes All-in-One-Plugin für **Hermes Agent**, das die Proaktivitäts-Bausteine aus [NousResearch/hermes-agent#158538](https://github.com/NousResearch/hermes-agent/issues/158538) ohne Core-Patches bereitstellt – **spurlos an- und abschaltbar**.

## Zero-Residue-Garantie

* Verändert **niemals** `SOUL.md`, `MEMORY.md`, `USER.md`, `cron/jobs.json`, `state.db` oder fremde Sektionen in `config.yaml`.
* Alle Hooks, Commands und System-Prompt-Abschnitte existieren nur im Arbeitsspeicher und verschwinden sofort bei `hermes plugins disable hermes-proactive`.
* Der gesamte persistente Zustand liegt isoliert in `<HERMES_HOME>/plugin-data/hermes-proactive/ledger.db` (`0700`/`0600`) und wird durch `hermes proactive teardown --purge` restlos entfernt.
* Startet nach Installation standardmäßig im **`shadow`-Modus** (rein beobachtend, null Eingriffe).

## Module in v0.3

1. **Gesprächs-Proaktivität (`conversation_guard`)**
   * Injiziert im aktiven Modus (`suggest`/`full`) auf interaktiven Surfaces (nie auf `api_server` oder Cron) die evaluierte Proaktivitäts-Guidance aus `#158538`.
   * Prüft `cronjob_manage` (`create`/`update`) gegen `cron/jobs.json` (*read-only*) auf Duplikate (Name, Prompt, Skript) sowie gegen gemerkte Ablehnungen (`declines`, inkl. Entity-Ankern wie `#158538` und längenunabhängiger Token-Überlappung).
   * Erzwingt eine saubere Vorschau-Bestätigung (`approve`, inkl. Mode/Skript/Repeat/Delivery), solange Upstream-PR `#158289` noch nicht im Core ist (schaltet bei Vorhandensein automatisch zurück).
   * **Phantom- & Dangling-Schedule-Guard** für lokale Modelle (z. B. `qwen3.8-flash-next`): Erkennt sowohl falsche Vergangenheits-Zusagen als auch abgebrochene Ankündigungen (`Jetzt der Cron-Job …:`), ohne legitime Reminder-Tools wie `family-brain` oder Streaming (`hold_stream=False`) zu stören.
2. **Read-Only Background Scanner + Aktives Anstupsen (`background_radar`)** *(Opt-in, Default AUS)*
   * Läuft über Hermes' eigenen Idle-Task-Scheduler (`ctx.register_idle_task`) – kein Eintrag in `cron/jobs.json`, verschwindet sofort beim Abschalten.
   * Streng **read-only** über 4 Quellen:
     * `cron_health`: fehlgeschlagene Jobs, ungated Agent-Watcher, `deliver: all`.
     * `recent_sessions`: SQLite `?mode=ro` auf `state.db`, sucht offene Zusagen ohne passenden Job (überspringt im Chat bereits erledigte Turns).
     * `markdown_tasks`: liest Markdown-/Obsidian-/Family-Brain-Vaults (*read-only*, Auto-Discovery für `family-brain/config.json`) und erkennt überfällige Aufgaben, bevorstehende Termine ohne Erinnerung sowie Termin-Konflikte.
     * `mcp_sources` *(optional)*: nur explizit freigegebene Read-Only-MCP-Tools; mutierende Verben im Code hart blockiert.
   * **Kontrolliertes aktives Anstupsen (`/proact notify on`):** Schickt bei echten neuen Funden außerhalb der Ruhezeiten (max. `max_pushes_per_day`, Default 2) automatisch eine kurze, freundliche Nachricht in deinen Home-Channel (z. B. Telegram) – ohne dass du jemals `/proact inbox` tippen musst. Erfordert zusätzlich das explizite Hermes-Recht `allow_gateway_injection: true`.
3. **Anti-Noise Delivery Gate (`delivery_gate`)** *(für agent-backed Cron-Läufe)*
   * **Repeat-Guard:** Nach *N* identischen normalisierten Ausgaben (Default 3, Zahlen/Zeiten ignoriert) einmaliger Pause-Hinweis, danach `[SILENT]`.
   * **Per-Target Tagesbudget + Quiet Hours + Held-Digest:** Atomares SQLite-Ledger (`BEGIN IMMEDIATE`) pro Ziel; Überlauf und Nacht-Meldungen werden geparkt und an die nächste reguläre Nachricht angehängt.
   * **Fail-Open-Bypass:** `[CRON_FAILURE]`, beobachtete Tool-Fehler und explizite One-Shot-Jobs werden niemals unterdrückt.
4. **Steuerung & Rollback (`commands`)**
   * Im Chat: `/proact status | mode <off|shadow|suggest|full> | inbox | scan | radar <on|off> | notify <on|off|test> | declines | repeats | budget | audit | doctor`
   * Im Terminal: `hermes proactive status | mode | inbox | scan | radar <on|off> | notify <on|off|test> | doctor | audit | teardown --purge`

## Installation & Rollout

```bash
# Pro Profil lokal oder aus Git installieren
hermes plugins install /pfad/zu/hermes-proactive
hermes --profile jarvis plugins install /pfad/zu/hermes-proactive

# Status & Diagnose prüfen (startet automatisch im shadow-Mode)
hermes proactive doctor
hermes proactive status

# Aktivieren (im Chat oder CLI)
hermes proactive mode suggest
```

## Spurloses Abschalten / Rückbau

```bash
# Soft-Off (Profil sofort wieder im Originalzustand, Verlauf bleibt für später erhalten)
hermes plugins disable hermes-proactive

# Hard-Rollback (löscht alle Plugin-Daten + entfernt das Plugin)
hermes proactive teardown --purge
hermes plugins remove hermes-proactive
```

## Tests ausführen

```bash
python3 -m unittest discover -s tests -v
```
