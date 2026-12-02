# hermes-proactive

Ein modulares, stdlib-basiertes All-in-One-Plugin für **Hermes Agent**, das die Proaktivitäts-Bausteine aus [NousResearch/hermes-agent#158538](https://github.com/NousResearch/hermes-agent/issues/158538) ohne Core-Patches bereitstellt – **spurlos an- und abschaltbar**.

## Zero-Residue-Garantie

* Verändert **niemals** `SOUL.md`, `MEMORY.md`, `USER.md`, `cron/jobs.json`, `state.db` oder fremde Sektionen in `config.yaml`.
* Alle Hooks, Commands und System-Prompt-Abschnitte existieren nur im Arbeitsspeicher und verschwinden sofort bei `hermes plugins disable hermes-proactive`.
* Der gesamte persistente Zustand liegt isoliert in `<HERMES_HOME>/plugin-data/hermes-proactive/ledger.db` (`0700`/`0600`) und wird durch `hermes proactive teardown --purge` restlos entfernt.
* Startet nach Installation standardmäßig im **`shadow`-Modus** (rein beobachtend, null Eingriffe).

## Module in v0.1

1. **Gesprächs-Proaktivität (`conversation_guard`)**
   * Injiziert im aktiven Modus (`suggest`/`full`) auf interaktiven Surfaces (nie auf `api_server` oder Cron) die evaluierte Proaktivitäts-Guidance aus `#158538`.
   * Prüft `cronjob_manage` (`create`/`update`) gegen `cron/jobs.json` (*read-only*) auf Duplikate sowie gegen gemerkte Ablehnungen (`declines`).
   * Erzwingt eine saubere Vorschau-Bestätigung (`approve`), solange Upstream-PR `#158289` noch nicht im Core ist (schaltet bei Vorhandensein automatisch zurück).
   * **Phantom-Schedule-Guard** für lokale Modelle (z. B. `qwen3.8-flash-next`): Erkennt, wenn das Modell im Text behauptet, eine Erinnerung/Aufgabe geplant zu haben, obwohl kein erfolgreicher `cronjob_manage`-Aufruf stattfand – ohne Streaming im Chat zu blockieren (`hold_stream=False`).
2. **Anti-Noise Delivery Gate (`delivery_gate`)** *(für agent-backed Cron-Läufe)*
   * **Repeat-Guard:** Nach *N* identischen normalisierten Ausgaben (Default 3, Zahlen/Zeiten ignoriert) einmaliger Pause-Hinweis, danach `[SILENT]`.
   * **Per-Target Tagesbudget + Quiet Hours + Held-Digest:** Atomares SQLite-Ledger (`BEGIN IMMEDIATE`) pro Ziel; Überlauf und Nacht-Meldungen werden geparkt und an die nächste reguläre Nachricht angehängt.
   * **Fail-Open-Bypass:** `[CRON_FAILURE]`, beobachtete Tool-Fehler und explizite One-Shot-Jobs werden niemals unterdrückt.
3. **Steuerung & Rollback (`commands`)**
   * Im Chat: `/proactive status | mode <off|shadow|suggest|full> | declines | repeats | budget | audit | doctor`
   * Im Terminal: `hermes proactive status | mode | doctor | audit | teardown --purge`

*(v0.2 Roadmap: opt-in Read-Only Background Scanner via `ctx.register_idle_task` für die Grok-Bot- / Step-7-Initiative-Schicht.)*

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
