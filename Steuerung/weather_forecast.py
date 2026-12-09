import asyncio
import logging
import aiohttp
import os
import aiofiles
# aiofiles.os ist KEIN Unterpaket von aiofiles: ohne diesen Import existiert
# `aiofiles.os` nicht (AttributeError zur Laufzeit, nicht beim Modul-Import).
import aiofiles.os
from datetime import datetime, timedelta
import pytz
from atomic_io import atomic_write_text
from constants import (
    DEFAULT_TIMEZONE,
    FORECAST_API_TIMEOUT_SEC,
    FORECAST_MAX_RETRIES,
    FORECAST_RETRY_DELAY_SEC,
)

# Erwarteter Header der Forecast-CSV (8 Spalten inkl. Day2 seit Sommer-Modus)
EXPECTED_FORECAST_HEADER = (
    "Zeitstempel,Today_kWh,Tomorrow_kWh,Day2_kWh,"
    "Sunrise_Today,Sunset_Today,Sunrise_Tomorrow,Sunset_Tomorrow"
)


async def _ensure_forecast_csv_header(csv_file):
    """Stellt sicher, dass die Forecast-CSV den aktuellen 8-Spalten-Header besitzt.

    Alte Dateien mit 7 Spalten (ohne Day2_kWh) werden migriert: Der Header wird
    ersetzt und bestehenden Datenzeilen wird ein leeres Day2-Feld eingefuegt,
    damit Spalten und Header wieder zusammenpassen."""
    erwartete_felder = len(EXPECTED_FORECAST_HEADER.split(","))

    if not await aiofiles.os.path.exists(csv_file):
        await asyncio.to_thread(
            atomic_write_text, csv_file, EXPECTED_FORECAST_HEADER + "\n"
        )
        return

    # Billiger Check: nur die erste Zeile lesen
    async with aiofiles.open(csv_file, mode="r", encoding="utf-8") as f:
        erste_zeile = (await f.readline()).strip()

    if erste_zeile == EXPECTED_FORECAST_HEADER:
        return  # Header aktuell -> nichts zu tun

    # Migration: komplette Datei einlesen und mit korrektem Header neu schreiben
    async with aiofiles.open(csv_file, mode="r", encoding="utf-8") as f:
        inhalte = await f.read()
    zeilen = [z for z in inhalte.splitlines() if z.strip()]
    neue_zeilen = [EXPECTED_FORECAST_HEADER]
    for zeile in zeilen[1:]:
        felder = zeile.split(",")
        if len(felder) == erwartete_felder - 1:
            felder.insert(3, "")  # Altformat: Day2_kWh fehlte -> leeres Feld einfuegen
        neue_zeilen.append(",".join(felder))
    await asyncio.to_thread(
        atomic_write_text, csv_file, "\n".join(neue_zeilen) + "\n"
    )
    logging.info(
        "sonnen_prognose.csv: Header auf %d Spalten migriert (Day2_kWh ergaenzt)."
        % erwartete_felder
    )

async def get_solar_forecast(session: aiohttp.ClientSession, config=None, csv_path=None):
    """
    Fetches solar radiation forecast from Open-Meteo.

    Returns (9 Werte, in dieser Reihenfolge):
        rad_today, rad_tomorrow, rad_day2,
        sunrise_today, sunset_today, sunrise_tomorrow, sunset_tomorrow,
        hourly_today_wm2, forecast_tage

        Radiation in kWh/m², Zeiten als Strings "HH:MM",
        ``hourly_today_wm2`` ist Dict[Stunde: W/m²],
        ``forecast_tage`` ist Dict[ISO-Datum: Wh/m²] fuer die 7 Tage
        (Tagesprognose der kommenden Woche, Basis der Legionellen-Planung).

    Vertrag: IMMER genau 9 Werte liefern (Fehlerpfade inklusive).
    BUGFIX (24.10.2026): Der Docstring nannte noch 8 Werte - der 9.
    (`forecast_tage`, seit dem 7-Tage-Upgrade am 21.10.2026) fehlte.
    `tests/test_weather_forecast.py` nagelt die Tupellaenge an allen
    Erfolgs- und Fehlerpfaden fest.

    ERWEITERUNG (Befund 21.10.2026): Die Abfrage holt 7 Tage statt 3. Die
    Legionellenplanung soll den BESTEN der drei Tage Freitag/Samstag/Sonntag
    nach Prognose waehlen - mit einer 3-Tage-Prognose war das nicht moeglich:
    von Montag bis Mittwoch liegen die drei prognostizierten Tage ausserhalb
    des Wochenendes, es gab also gar keine Auswahlbasis (nur der Freitag ab
    Donnerstag war absehbar).

    Die taegliche Strahlungs-Summe wird deshalb fuer alle 7 Tage berechnet
    und als `forecast_tage` mitgegeben. Die ersten drei Tage bleiben
    unveraendert (rad_today/rad_tomorrow/rad_day2), damit alle bestehenden
    Aufrufer weiter funktionieren.
    """
    # Use config values or defaults
    lat = config.Wetterprognose.LATITUDE if config else 46.7142
    lon = config.Wetterprognose.LONGITUDE if config else 13.6361
    tilt = config.Wetterprognose.TILT if config else 30
    
    url = "https://api.open-meteo.com/v1/forecast"
    params = {
        "latitude": lat,
        "longitude": lon,
        "daily": "sunrise,sunset",
        "hourly": "direct_radiation,diffuse_radiation",
        "timezone": DEFAULT_TIMEZONE,
        # 7 Tage: noetig, damit die Legionellenplanung Freitag/Samstag/
        # Sonntag VORLÄUFIG beurteilen kann - nicht erst, wenn der Tag
        # selbst erreicht ist. Mit 3 Tagen war die Auswahlbasis in der
        # ersten halben Woche leer.
        "forecast_days": 7,
        "tilt": tilt
    }
    
    try:
        # Nutze den zentralen robusten API-Client mit Retry und Timeout-Handling
        from api_client import robust_get
        result = await robust_get(
            session, url, params=params,
            timeout_sec=FORECAST_API_TIMEOUT_SEC,
            max_retries=FORECAST_MAX_RETRIES,
            retry_delay_sec=FORECAST_RETRY_DELAY_SEC,
            logger=logging.getLogger(__name__),
        )

        if result.success:
            data = result.data  # JSON-Daten aus dem ApiResult
            
            # Extract Hourly Data (Radiation)
            hourly = data.get("hourly", {})
            times = hourly.get("time", [])
            direct = hourly.get("direct_radiation", [])
            diffuse = hourly.get("diffuse_radiation", [])
            
            if not times or not direct or not diffuse:
                logging.warning("Open-Meteo API returned empty hourly data.")
                return None, None, None, None, None, None, None, None, None
            
            # strict=False: Externe API-Felder duerfen in der Laenge
            # abweichen - der kuerzere (validierte) Teil zaehlt.
            total_radiation = [
                dir + diff for dir, diff in zip(direct, diffuse, strict=False)]
            daily_totals = {}
            for t_str, rad in zip(times, total_radiation, strict=False):
                date_str = t_str.split("T")[0]
                daily_totals[date_str] = daily_totals.get(date_str, 0) + rad
            
            for date in daily_totals:
                daily_totals[date] = daily_totals[date] / 1000.0
            
            # Extract Daily Data (Sunrise/Sunset)
            daily = data.get("daily", {})
            daily_times = daily.get("time", [])
            sunrises = daily.get("sunrise", [])
            sunsets = daily.get("sunset", [])
            
            sun_data = {}
            # strict=False: Externe API-Felder duerfen abweichen - der
            # kuerzeste der drei Array-Teile bestimmt die Iterationen.
            for d_str, sr, ss in zip(
                    daily_times, sunrises, sunsets, strict=False):
                sun_data[d_str] = {
                    "sunrise": sr.split("T")[1] if "T" in sr else None,
                    "sunset": ss.split("T")[1] if "T" in ss else None
                }
            
            tz = pytz.timezone(DEFAULT_TIMEZONE)
            now = datetime.now(tz)
            today_str = now.strftime("%Y-%m-%d")
            tomorrow_str = (now + timedelta(days=1)).strftime("%Y-%m-%d")

            # Hourly forecast for today (W/m² per hour)
            hourly_today_wm2 = {}
            for t_str, rad in zip(times, total_radiation, strict=False):
                dt = datetime.fromisoformat(t_str.replace('Z','+00:00'))
                if dt.strftime("%Y-%m-%d") == today_str:
                    hourly_today_wm2[dt.hour] = rad
            
            rad_today = daily_totals.get(today_str)
            rad_tomorrow = daily_totals.get(tomorrow_str)
            day2_str = (now + timedelta(days=2)).strftime("%Y-%m-%d")
            rad_day2 = daily_totals.get(day2_str)
            
            sunrise_today = sun_data.get(today_str, {}).get("sunrise")
            sunset_today = sun_data.get(today_str, {}).get("sunset")
            sunrise_tomorrow = sun_data.get(tomorrow_str, {}).get("sunrise")
            sunset_tomorrow = sun_data.get(tomorrow_str, {}).get("sunset")

            # Tagesprognose fuer ALLE Tage (bis 7 Tage im Voraus).
            # Key = ISO-Datum, Value = Wh/m².
            # Die Legionellenplanung braucht die Prognose fuer
            # Freitag/Samstag/Sonntag VORLAEUFIG - mit den 3 Tageswerten
            # allein war das in der ersten halben Woche nicht moeglich.
            #
            # BUGFIX (21.10.2026): Die Werte werden hier in Wh/m² umgerechnet
            # (x1000), weil ALLE Schwellen in der Legionellenkonfiguration
            # (mindest_prognose_wh_qm, erforderliche_wh_qm,
            # pv_prognose_schwelle_gut) in Wh/m² angegeben sind. Ohne die
            # Umrechnung lage ein Tag mit 2,5 kWh/m² bei 2,5 statt 2500
            # Wh/m² und damit immer unter der Mindestprognose.
            forecast_tage = {
                d: round(v * 1000.0, 2) for d, v in daily_totals.items()
                if d >= today_str
            }
            
            # Nur loggen wenn Daten vorhanden, sonst None safe behandeln
            rad_today_str = f"{rad_today:.2f}" if rad_today is not None else "None"
            rad_tomorrow_str = f"{rad_tomorrow:.2f}" if rad_tomorrow is not None else "None"
            rad_day2_str = f"{rad_day2:.2f}" if rad_day2 is not None else "None"
            sr_str = sunrise_today if sunrise_today is not None else "None"
            ss_str = sunset_today if sunset_today is not None else "None"
            logging.info(f"Solar forecast updated: Today={rad_today_str} kWh/m² ({sr_str}-{ss_str}), Tomorrow={rad_tomorrow_str} kWh/m², Day2={rad_day2_str} kWh/m²")
            logging.info(
                "Tagesprognose (%d Tage): %s", len(forecast_tage),
                ", ".join(f"{d[5:]}={v:.0f}" for d, v in sorted(forecast_tage.items()))
            )
            
            # Log to dedicated CSV
            await log_forecast_to_csv(rad_today, rad_tomorrow, rad_day2, sunrise_today, sunset_today, sunrise_tomorrow, sunset_tomorrow, csv_path=csv_path)
            
            # Rueckgabe: die 8 bisherigen Werte PLUS die Tagesprognose
            # (9. Wert). Der 8-Werte-Vertrag der ersten Positionen bleibt
            # unveraendert - bestehende Aufrufer und Tests bleiben gueltig.
            return (rad_today, rad_tomorrow, rad_day2, sunrise_today,
                    sunset_today, sunrise_tomorrow, sunset_tomorrow,
                    hourly_today_wm2, forecast_tage)
        # API-Fehler (Timeout, HTTP-Fehler, etc.) - wurde bereits im api_client geloggt
        logging.error(
            f"Error fetching solar forecast: {result.error_type} - {result.error_message[:100] if result.error_message else 'Unbekannter Fehler'}"
        )
        return None, None, None, None, None, None, None, None, None
    except Exception as e:
        logging.error(f"Unexpected error in get_solar_forecast: {e}")
        return None, None, None, None, None, None, None, None, None

async def log_forecast_to_csv(rad_today, rad_tomorrow, rad_day2, sunrise_today, sunset_today, sunrise_tomorrow, sunset_tomorrow, csv_path=None):
    """Logs the forecast results to a separate CSV file.

    csv_path: Optionaler Pfad (fuer Tests); ohne Angabe wird die
    Produktions-CSV im Skriptverzeichnis verwendet."""
    if csv_path is None:
        # Use path relative to this script's directory for consistency
        # (reine Zeichenketten-Berechnung, kein Dateizugriff - ASYNC240 trifft
        # hier nur die Hilfsfunktion os.path.dirname, nicht ein Blocking-I/O).
        script_dir = os.path.dirname(os.path.abspath(__file__))  # noqa: ASYNC240
        csv_path = os.path.join(script_dir, "sonnen_prognose.csv")
    csv_file = csv_path
    try:
        # Stellt sicher, dass Header und Datenformat zusammenpassen
        # (migriert alte 7-Spalten-Dateien einmalig auf 8 Spalten)
        await _ensure_forecast_csv_header(csv_file)

        async with aiofiles.open(csv_file, mode="a", encoding="utf-8") as f:
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            # None-Werte sicher behandeln (z.B. bei Test mit Zukunfts-Daten)
            rad_t_str = f"{rad_today:.2f}" if rad_today is not None else ""
            rad_tom_str = f"{rad_tomorrow:.2f}" if rad_tomorrow is not None else ""
            rad_d2_str = f"{rad_day2:.2f}" if rad_day2 is not None else ""
            sr_t_str = sunrise_today if sunrise_today is not None else ""
            ss_t_str = sunset_today if sunset_today is not None else ""
            sr_tom_str = sunrise_tomorrow if sunrise_tomorrow is not None else ""
            ss_tom_str = sunset_tomorrow if sunset_tomorrow is not None else ""
            line = f"{timestamp},{rad_t_str},{rad_tom_str},{rad_d2_str},{sr_t_str},{ss_t_str},{sr_tom_str},{ss_tom_str}\n"
            await f.write(line)
            logging.debug(f"Logged solar forecast to {csv_file}")
    except Exception as e:
        logging.error(f"Error logging solar forecast to CSV: {e}")
