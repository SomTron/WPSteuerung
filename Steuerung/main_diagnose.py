"""Diagnose-/RAM-/Startup-Helfer (aus main.py ausgelagert).

Die Funktionen greifen fuer gemeinsame Globals (state-Helfer, Konstanten,
startup_diagnose/alert_throttle/code_revision) zur Laufzeit auf ``main`` zu
(``main.<name>``). So bleiben etwaige ``patch.object(main, ...)``-Tests wirksam
und die Konstanten/Module existieren weiterhin unter ``main``.
"""
import logging

import main


def _git_revision() -> str:
    """Git-Identitaet des laufenden Standes (fuer das Startup-Log).

    Liefert 'kurzer-Hash [Branch] Betreff' oder 'unbekannt', falls kein
    Git-Repo verfuegbar ist. So ist spaeter jedem Log eindeutig zuzuordnen,
    mit welcher GitHub-Version die Steuerung gelaufen ist.

    Die Ermittlung liegt in ``code_revision`` (gemeinsame Quelle fuer Journal,
    Entscheidungslog und Zyklus-CSV); hier bleibt der Name erhalten, weil der
    Start-Up-Test und das Log-Format daran haengen.
    """
    return main.code_revision.startup_text()


async def _melde_unsauberen_lauf(session, state):
    """Meldet einen nicht sauber beendeten Vorlauf (OOM-Kill, Crash, Reset).

    Ohne diese Meldung sieht ein OOM-Kill im Steuerungs-Log wie ein voellig
    normaler Neustart aus (Incident 15.09.: der Kernel killte den Prozess mit
    SIGKILL, sichtbar nur im Kernel-Journal).
    """
    info = getattr(state, "letzter_lauf", None) or {}
    if not info.get("unsauber"):
        return

    start = info.get("vorheriger_start") or "unbekannt"
    ende = info.get("vorheriges_ende") or "kein sauberes Ende verzeichnet"
    logging.warning(
        f"Letzter Lauf wurde NICHT sauber beendet (Start: {start}, Ende: {ende})."
    )

    oom = info.get("oom_hinweis")
    if oom:
        logging.warning(f"Kernel-Log: {oom} -> Verdacht: OOM-Kill.")
        grund = "OOM-Kill (Speicher)"
    else:
        logging.warning(
            "Kein OOM-Hinweis im Kernel-Log lesbar -> Ursache unklar "
            "(Crash, harter Reset oder Stromausfall)."
        )
        grund = "unklar (Crash/Reset/Strom?)"

    if not (state.bot_token and state.chat_id):
        return

    # Absturz-Sturm: `Restart=always` mit `RestartSec=10` laesst den Dienst im
    # Zehn-Sekunden-Takt neu starten. Jede Instanz wuerde hier erneut melden
    # und Telegram flatten. Deshalb stufen:
    #   1-2 Absturze  -> normale Einzelmeldung (die wichtige erste)
    #   ab 3          -> Sturm-Meldung, danach nur Log
    #   ab 10         -> Sturm-Meldung mit Maximal-Hinweis
    abstuerze = int(info.get("absturze_stunde") or 0)
    stufe_1 = main.startup_diagnose.ABSTURZ_STUFE_1
    stufe_2 = main.startup_diagnose.ABSTURZ_STUFE_2
    if abstuerze > stufe_1:
        if not main.alert_throttle.soll_senden(
            state, "tg_absturz_sturm", main._state_now(state), state.local_tz,
            main.alert_throttle.NEUSTART_STEPS_MIN,
        ):
            return
        zusatz = (
            f"\n🚨 Der Dienst startet wiederholt neu: {abstuerze} unsaubere "
            f"Beendigungen in der letzten Stunde."
        )
        if abstuerze > stufe_2:
            zusatz += (
                f"\n⚠️ Mehr als {stufe_2} - Neustart-Schleife, bitte "
                "LOG und Kernel-Journal pruefen."
            )
    else:
        zusatz = ""

    try:
        speicher = main.startup_diagnose.formatiere_speicher(
            main.startup_diagnose.speicher_werte()
        )
        from telegram_api import send_telegram_message as _send_tg

        await _send_tg(
            session,
            state.chat_id,
            f"⚠️ Steuerung wurde unsauber beendet – Verdacht: {grund}.\n"
            f"Start {start}, Ende {ende}.\nSpeicher jetzt: {speicher}{zusatz}",
            state.bot_token,
        )
    except Exception as e:
        logging.debug(f"Telegram-Warnung (unsauberer Lauf) nicht gesendet: {e}")


def _logge_speicher(state, letzter_log):
    """Loggt stuendlich RSS/verfuegbaren Speicher (OOM-Nachvollziehbarkeit)."""
    jetzt = main._state_now(state)
    if letzter_log is not None and (jetzt - letzter_log).total_seconds() < main.MEMORY_LOG_INTERVAL_SEC:
        return letzter_log
    try:
        werte = main.startup_diagnose.speicher_werte()
        # VmPeak (Hoechststand seit Prozessstart) unterscheidet ein Leck von
        # einem einmaligen Ausschlag - genau die Frage, die nach dem
        # OOM-Kill am 23.10.2026 offen war.
        spitze = main.startup_diagnose.spitze_kb()
        logging.info(
            f"Speicher: {main.startup_diagnose.formatiere_speicher(werte)}"
            f"{main.startup_diagnose.formatiere_spitze(spitze)}"
        )
    except Exception:
        # Diagnose darf den Loop nie anhalten - aber sie darf auch nicht
        # still ausfallen: genau diese Werte fehlen bei einem OOM-Kill.
        logging.debug("Speicher-Werte konnten nicht gelesen werden", exc_info=True)
    return jetzt


def _pruefe_ram_schwelle(state) -> None:
    """Warnt, wenn der freie RAM unter die OOM-Vorstufe faellt (1x je Episode).

    BUGFIX (23.10.2026): Bisher wurde nur stuendlich geloggt. Der OOM-Kill
    trifft aber innerhalb von Minuten (Log 23.10.: letzter Status 08:22,
    Kill 08:26) - im Log stand dazu nichts. Jetzt gibt es eine WARNUNG beim
    Unterschreiten und eine INFO bei Erholung, dazu ein gc-Lauf, der nicht
    mehr erreichbare Objekte sofort freigibt.
    """
    jetzt = main._state_monotonic(state)
    letzte_pruefung = getattr(state, "_ram_schwelle_ts", None)
    if isinstance(letzte_pruefung, (int, float)) and jetzt - letzte_pruefung < 60:
        return
    state._ram_schwelle_ts = jetzt
    try:
        verfuegbar = main.startup_diagnose.speicher_werte().get("verfuegbar_kb")
    except Exception:
        return
    if not isinstance(verfuegbar, (int, float)):
        return
    knapp = verfuegbar < main.RAM_KRITISCH_VERFUEGBAR_KB
    aktiv = bool(getattr(state, "_ram_knapp_aktiv", False))
    if knapp and not aktiv:
        state._ram_knapp_aktiv = True
        logging.warning(
            "RAM knapp: nur %d MB frei (Schwelle %d MB) - OOM-Gefahr. "
            "Teure /status-Auswertungen sind pausiert.",
            verfuegbar // 1024, main.RAM_KRITISCH_VERFUEGBAR_KB // 1024,
        )
        try:
            import gc
            gc.collect()
        except Exception:
            logging.debug("gc.collect bei knappem RAM fehlgeschlagen", exc_info=True)
    elif not knapp and aktiv:
        state._ram_knapp_aktiv = False
        logging.info(
            "RAM wieder ausreichend (%d MB frei) - OOM-Gefahr vorbei",
            verfuegbar // 1024,
        )


def _markiere_sensor_update_fehler(state) -> None:
    """Bei fehlgeschlagenem Datenupdate fail-safe ungueltige Sensorwerte markieren.

    Die beiden except-Zweige sind bewusst fail-safe: wenn das Setzen selbst
    scheitert, ist der Sensorwert bereits ungueltig - ein zweiter Versuch waere
    sinnlos. Ohne Log wuesste man aber nicht, dass die Maskierung nicht griff.
    """
    for name in ("t_oben", "t_unten", "t_mittig", "t_verd", "t_boiler"):
        try:
            setattr(state.sensors, name, None)
        except Exception:
            logging.debug(
                "Sensor %s konnte nicht auf ungültig gesetzt werden", name,
                exc_info=True,
            )
    try:
        state.last_data_update_ok = False
    except Exception:
        logging.debug(
            "last_data_update_ok konnte nicht gesetzt werden", exc_info=True)