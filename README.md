# hermes-proactive

Ein modulares, stdlib-basiertes All-in-One-Plugin für **Hermes Agent**, das die Proaktivitäts-Bausteine aus [NousResearch/hermes-agent#158538](https://github.com/NousResearch/hermes-agent/issues/158538) ohne Core-Patches bereitstellt – **spurlos an- und abschaltbar** und auf jeder Hermes-Installation nutzbar.

## Zero-Residue-Garantie

* Verändert **niemals** `SOUL.md`, `MEMORY.md`, `USER.md`, `cron/jobs.json`, `state.db` oder fremde Sektionen in `config.yaml`.
* Alle Hooks, Commands und System-Prompt-Abschnitte existieren nur im Arbeitsspeicher und verschwinden sofort bei `hermes plugins disable hermes-proactive`.
* Der gesamte persistente Zustand liegt isoliert in `<HERMES_HOME>/plugin-data/hermes-proactive/ledger.db` (`0700`/`0600`) und wird durch `hermes proactive teardown --purge` restlos entfernt.
* Keine externen Python-Abhängigkeiten (reine Python-Standardbibliothek), besteht `hermes plugins validate` mit `security scan — safe` und `no core override`.
* Startet nach Installation standardmäßig im **`shadow`-Modus** (rein beobachtend, null Eingriffe).

## Module (`v0.6.1`)

1. **Gesprächs-Proaktivität (`conversation_guard`)**
   * Injiziert im aktiven Modus (`suggest`/`full`) auf interaktiven Surfaces (nie auf `api_server` oder Cron) eine kompakte Proaktivitäts- & **Kalender-zuerst-Regel**: feste Termine zuerst in den Kalender, Aufgaben/Notizen in Vault/Family Brain, zeitversetzte Erinnerungen/Watcher als Cronjob.
   * Validiert `script`- und `monitor_script`-Pfade in `pre_tool_call` (streng *read-only*), bevor eine Bestätigungskarte erscheint, und blockt fehlende Dateien oder leere `no_agent`-Jobs sofort.
   * Prüft `cronjob_manage` (`create`/`update`) gegen `cron/jobs.json` (*read-only*) auf Duplikate (Name, Prompt, Skript) sowie gegen gemerkte Ablehnungen (`declines`, inkl. Entity-Ankern wie `#158538`, bereinigten Kern-Betreffs und 2-Wort-Subset-Abgleich).
   * Erzwingt eine Vorschau-Bestätigung (`approve`, inkl. Mode/Skript/Repeat/Delivery), solange Upstream-PR `#158289` noch nicht im Core ist.
   * **Phantom- & Dangling-Schedule-Guard** für lokale Modelle: Erkennt falsche Erinnerungs-Zusagen und abgebrochene Ankündigungen, ohne legitime Reminder-Tools (`family_brain_*`, `calendar_*`) oder Terminal-Kalender-Skills (`google_api.py calendar create`, `gog calendar`, `gcalcli`) sowie Streaming (`hold_stream=False`) zu stören.
2. **Read-Only Background Scanner + Telegram- & App-Zustellung (`background_radar`)** *(Opt-in, Default AUS)*
   * Läuft über Hermes' nativen Idle-Task-Scheduler (`ctx.register_idle_task`) – kein Eintrag in `cron/jobs.json`.
   * Streng **read-only** über 4 eingebaute Quellen + Companion-Event-Bus:
     * `cron_health`: fehlgeschlagene Jobs (`failure_streak`), überfällige/stille aktive Jobs (`next_run_at`), hängender Cron-Ticker (`ticker_last_success` Dead-Man-Check), ungated Agent-Watcher, `deliver: all`.
     * `recent_sessions`: SQLite `?mode=ro` auf `state.db`, erkennt offene Zusagen ohne passenden Job (optional mit `/proact car on` auch aus `api_server`/CarPlay-Sessions, während CarPlay selbst 100 % passiv bleibt).
     * `markdown_tasks`: liest Markdown-/Obsidian-/Family-Brain-Vaults (*read-only*, Auto-Discovery für `family-brain/config.json`) und erkennt überfällige Aufgaben, anstehende Termine ohne Erinnerung sowie Konflikte.
     * `mcp_sources` *(optional)*: nur explizit freigegebene Read-Only-MCP-Tools.
     * **Multi-Profil-Eskalations-Trichter (`/proact funnel add <profil>`):** Liest optional offene Funde aus anderen Hermes-Profilen (z. B. `jarvis`, `vision`) streng **read-only** (`?mode=ro`) in eine zentrale Triage-Inbox zusammen — ohne jemals in fremde Profile zu schreiben.
     * **Automatische Inbox-Bereinigung (Auto-Resolve & Auto-TTL):** Erledigte Aufgaben (`markdown_tasks`), wieder grüne Cronjobs (`cron_health`) sowie gelesene Mails / vergangene Termine (`hermes-proactive-comms:resolve`) schließen sich automatisch (`resolved`). Ältere offene Einträge ohne aktiven Snooze laufen nach `proposal_expire_days` (Default **7 Tage**, steuerbar per `/proact inbox ttl <tage|off>`) automatisch ab (`expired`), ohne später erneut gemeldet zu werden.
   * **Zustellung & Snooze (`/proact notify`, `/proact inbox snooze`, `/proact quiet`):**
     * **Messaging / Telegram (`auto` / `telegram` / `both`):** Proaktiver Push außerhalb der Ruhezeiten (konfigurierbar über `/proact notify limit <0..100>` und `/proact quiet <HH:MM-HH:MM|off>`, Default `5/Tag`, erfordert `plugins.entries.hermes-proactive.allow_gateway_injection: true` + konfigurierten Home-Channel wie `TELEGRAM_HOME_CHANNEL`). Nachts während Quiet Hours geparkte sowie per `/proact inbox snooze <id> <30m|2h|1d|abend|morgen>` verschobene Funde werden alle 5 Min. geprüft und pünktlich nach Ablauf zugestellt.
     * **Hermes Desktop- / iOS-App (`desktop` / `both`):** Einmaliger **interaktiver** In-Chat-Hinweis über `pre_llm_call`-Kontext beim nächsten Chat-Turn, sodass der Hinweis im echten Verlauf steht und du direkt darauf antworten kannst.
3. **Anti-Noise Delivery Gate (`delivery_gate`)** *(für agent-backed Cron-Läufe)*
   * **Repeat-Guard:** Nach *N* identischen normalisierten Ausgaben (Default 3, Zahlen/Zeiten ignoriert) einmaliger Pause-Hinweis, danach `[SILENT]`.
   * **Per-Target Tagesbudget + Quiet Hours + Held-Digest:** Atomares SQLite-Ledger (`BEGIN IMMEDIATE`) pro Ziel; Überlauf und Nacht-Meldungen (`22:00-07:30`) werden geparkt und an die nächste reguläre Nachricht angehängt.
   * **Fail-Open-Bypass:** `[CRON_FAILURE]`, beobachtete Tool-Fehler und explizite One-Shot-Jobs werden niemals unterdrückt.
4. **Steuerung & Rollback (`commands`)**
   * Im Chat: `/proact status | mode <off|shadow|suggest|full> | inbox [accept|snooze <id> <2h|morgen>|dismiss|decline <id>|ttl <tage|off>] | quiet [HH:MM-HH:MM|off] | scan | radar <on|off> | notify <on|off|test|channel <auto|telegram|desktop|both>|limit <0..100>|desktop <on|off>> | car <on|off> | funnel <list|add|remove|clear> | declines | repeats | budget | audit | doctor`
   * Im Terminal: `hermes proactive status | mode | inbox | quiet | scan | radar | notify | car | funnel | doctor | audit | teardown --purge`

## Ein-Befehl-Installation (auf jeder Hermes-Installation)

```bash
# Nur Proaktivitäts-Basis (ohne E-Mail & Kalender)
hermes plugins pack install https://raw.githubusercontent.com/Cesarus85/hermes-proactive/main/hermes-pack.yaml

# Komplett-Paket (Proaktivität + read-only E-Mail & Kalender)
hermes plugins pack install https://raw.githubusercontent.com/Cesarus85/hermes-proactive-comms/main/hermes-pack-comms.yaml

# Für ein bestimmtes Profil:
hermes --profile <profilname> plugins pack install https://raw.githubusercontent.com/Cesarus85/hermes-proactive/main/hermes-pack.yaml
```

### Schnellstart nach der Installation

```text
/proact doctor              # Prüfung (startet sicher im shadow-Modus)
/proact mode suggest        # Gesprächs-Guard & Delivery-Gate aktivieren
/proact radar on            # Read-Only Background-Radar aktivieren
/proact notify on           # Optional: aktive Pushes (erfordert allow_gateway_injection: true in config.yaml)
/proact notify channel both # Telegram-Push + interaktiver App-Hinweis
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
python3 -W error -m unittest discover -s tests -v
```
