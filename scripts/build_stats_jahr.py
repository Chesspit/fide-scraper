#!/usr/bin/env python3
"""Jahres-Übersicht für die öffentliche Seite vorberechnen (Migration 034).

Füllt stats_jahr / stats_jahr_stand (Jahr × Land × Geschlecht × Altersgruppe ×
100er-Elo-Band) und stats_datenqualitaet neu, in einer Transaktion: die Seite
sieht nie eine halbe Tabelle. Läuft im Monatslauf nach dem Import (Schritt 6).

Normal rechnet es nur das neueste und das vorletzte Jahr (plus Jahre, die noch
fehlen): ältere Stichtag-Listen ändern sich nicht mehr. --all rechnet alles neu,
z. B. nachdem Land/Geschlecht/Geburtsjahr in players breit nachgeführt wurden
(Jahre mit land_quelle 'heute' hängen am heutigen Land). Erster Volllauf
06.12.2026: rund 1,5 h mit der alten Neu-Prüfung je Spieler.

Regeln (Entscheide Pit 06.12.2026, docs/auswertungen/ENTWURF_jahresuebersicht_*.md):
- Stichtag je Jahr = Dezember-Liste; gibt es keine (vor 2012), die letzte Liste
  des Jahres; laufendes Jahr = neueste Liste.
- «Spieler mit Elo» = steht in der Stichtag-Liste mit Rating (published_rating > 0).
- Land laut Stichtag-Liste, wenn sie es kennt (Migration 033, ab 2026), sonst
  das heutige Land (players.federation) — stats_jahr_stand.land_quelle sagt, welches.
- Alter = Jahr − Geburtsjahr: bis 7 zusammen, 8–19 einzeln, dann Jahrzehnte, 80+;
  unter 4 oder über 100 gilt als unbekannt.
- Alle Kennzahlen summierbar (kein Median): die Seite fasst Zellen frei zusammen.

Eingebaute Summenprobe: Σ spieler je Jahr muss der Zeilenzahl der Stichtag-Liste
entsprechen, sonst Abbruch ohne Änderung (Exit 1).

    python scripts/build_stats_jahr.py              # neuestes + vorletztes Jahr, fehlende Jahre
    python scripts/build_stats_jahr.py --all        # alles neu
    python scripts/build_stats_jahr.py --year 2026  # nur ein Jahr (+ Datenqualität)
"""

import argparse
import logging
import sys
import time
from datetime import date

from core.db import connect

logger = logging.getLogger(__name__)

# Anteil der Stichtag-Zeilen, die Land/Inaktiv-Flag bzw. Partienzahl tragen müssen,
# damit das Jahr als «bekannt» gilt (Nachzügler aus Revisionen lassen einzelne NULL).
KNOWN_RATIO = 0.99

# Python-Zwilling der SQL-Regel in AGE_GROUP_SQL (tests/test_stats_jahr.py prüft beide).
def age_group(age: int | None) -> int | None:
    if age is None or age < 4 or age > 100:
        return None
    if age <= 7:
        return 0
    if age < 20:
        return age
    if age >= 80:
        return 80
    return age // 10 * 10


AGE_GROUP_SQL = """
    CASE WHEN {a} IS NULL OR {a} < 4 OR {a} > 100 THEN NULL
         WHEN {a} <= 7  THEN 0
         WHEN {a} < 20  THEN {a}
         WHEN {a} >= 80 THEN 80
         ELSE {a} / 10 * 10 END
"""

PERIODS_SQL = """
    -- Loose Index Scan über idx_rating_history_period_pubrating: eine Abfrage je
    -- Periode statt DISTINCT über 62 Mio Zeilen
    WITH RECURSIVE p(period) AS (
        SELECT min(period) FROM rating_history WHERE published_rating IS NOT NULL
        UNION ALL
        SELECT (SELECT min(period) FROM rating_history
                WHERE published_rating IS NOT NULL AND period > p.period)
        FROM p WHERE p.period IS NOT NULL
    )
    SELECT period FROM p WHERE period IS NOT NULL ORDER BY period
"""

YEAR_INSERT_SQL = f"""
    INSERT INTO stats_jahr (jahr, land, geschlecht, alter_von, elo_band, spieler, aktiv,
                            mit_partien, partien, neu, elo_summe, elo_max, vorjahr_n, vorjahr_delta)
    WITH liste AS (
        SELECT rh.fide_id,
               rh.published_rating AS r,
               rh.inactive,
               CASE WHEN %(land_liste)s THEN COALESCE(rh.federation, p.federation)
                    ELSE p.federation END AS land,
               p.sex,
               %(jahr)s - p.birth_year AS a,
               e.erste >= %(jahr_ab)s AS neu
        FROM rating_history rh
        JOIN players p ON p.fide_id = rh.fide_id
        JOIN tmp_erste_liste e ON e.fide_id = rh.fide_id
        WHERE rh.period = %(stichtag)s AND rh.published_rating > 0
    ),
    partien AS (
        SELECT fide_id, sum(num_games) AS g
        FROM rating_history
        WHERE %(mit_partien)s AND period >= %(jahr_ab)s AND period < %(jahr_bis)s
          AND num_games IS NOT NULL
        GROUP BY fide_id
    ),
    vor AS (
        SELECT fide_id, published_rating AS r
        FROM rating_history
        WHERE period = %(vorjahr_stichtag)s AND published_rating > 0
    )
    SELECT %(jahr)s,
           COALESCE(NULLIF(TRIM(l.land), ''), '???'),
           CASE WHEN l.sex IN ('M', 'F') THEN l.sex ELSE '?' END,
           ({AGE_GROUP_SQL.format(a="l.a")}) AS alter_von,
           l.r / 100 * 100,
           count(*),
           CASE WHEN %(mit_aktiv)s THEN count(*) FILTER (WHERE l.inactive IS FALSE) END,
           CASE WHEN %(mit_partien)s THEN count(*) FILTER (WHERE pa.g > 0) END,
           CASE WHEN %(mit_partien)s THEN COALESCE(sum(pa.g), 0) END,
           CASE WHEN %(erstes_jahr)s THEN NULL ELSE count(*) FILTER (WHERE l.neu) END,
           sum(l.r),
           max(l.r),
           CASE WHEN %(mit_vorjahr)s THEN count(v.fide_id) END,
           CASE WHEN %(mit_vorjahr)s THEN COALESCE(sum(l.r - v.r), 0) END
    FROM liste l
    LEFT JOIN partien pa ON pa.fide_id = l.fide_id
    LEFT JOIN vor v ON v.fide_id = l.fide_id
    GROUP BY 1, 2, 3, 4, 5
"""

# Erste Liste je Spieler, einmal je Lauf. Vorher prüfte je Jahr eine Unterabfrage
# pro Spieler (NOT EXISTS über den Primärschlüssel) die älteren Listen: 2018 rund
# 320.000 verstreute Heap-Zugriffe, 2016 allein 12,5 Minuten. Ein Seq Scan über
# die ganze Tabelle kostet einmal ein paar Minuten.
ERSTE_LISTE_SQL = """
    CREATE TEMP TABLE tmp_erste_liste ON COMMIT DROP AS
    SELECT fide_id, min(period) AS erste
    FROM rating_history
    WHERE published_rating > 0
    GROUP BY fide_id
"""

QUALITY_SQL = f"""
    INSERT INTO stats_datenqualitaet (land, spieler, mit_elo, mit_elo_ohne_geburtsjahr,
                                      mit_elo_geburtsjahr_unplausibel, mit_elo_ohne_geschlecht)
    SELECT COALESCE(NULLIF(TRIM(federation), ''), '???'),
           count(*),
           count(*) FILTER (WHERE std_rating > 0),
           count(*) FILTER (WHERE std_rating > 0 AND birth_year IS NULL),
           count(*) FILTER (WHERE std_rating > 0 AND birth_year IS NOT NULL
                              AND (%(jahr)s - birth_year < 4 OR %(jahr)s - birth_year > 100)),
           count(*) FILTER (WHERE std_rating > 0 AND sex IS DISTINCT FROM 'M'
                              AND sex IS DISTINCT FROM 'F')
    FROM players
    GROUP BY 1
"""


def stichtage(periods: list[date]) -> dict[int, date]:
    """Jahr → Stichtag: Dezember-Liste, sonst die letzte Liste des Jahres."""
    result: dict[int, date] = {}
    for p in sorted(periods):
        result[p.year] = p          # sortiert → am Ende steht die letzte des Jahres
    return result


def years_to_build(jahre: list[int], vorhanden: set[int], alle: bool) -> list[int]:
    """Welche Jahre neu rechnen: alle, sonst die zwei neuesten und fehlende."""
    if alle:
        return list(jahre)
    neueste = set(jahre[-2:])
    return [j for j in jahre if j in neueste or j not in vorhanden]


def year_facts(cur, jahr: int, stichtag: date) -> dict:
    """Was ist für dieses Jahr bekannt? (Land/Inaktiv laut Liste, Partienzahl)"""
    cur.execute(
        """SELECT count(*), count(federation), count(inactive)
           FROM rating_history WHERE period = %s AND published_rating > 0""",
        (stichtag,))
    n, n_land, n_inaktiv = cur.fetchone()
    cur.execute(
        """SELECT period, count(*), count(num_games)
           FROM rating_history
           WHERE period >= %s AND period < %s AND published_rating > 0
           GROUP BY period""",
        (date(jahr, 1, 1), date(jahr + 1, 1, 1)))
    per = cur.fetchall()
    mit_partien = bool(per) and all(ng >= KNOWN_RATIO * cnt for _, cnt, ng in per)
    return {
        "n_liste": n,
        "land_liste": n > 0 and n_land >= KNOWN_RATIO * n,
        "mit_aktiv": n > 0 and n_inaktiv >= KNOWN_RATIO * n,
        "mit_partien": mit_partien,
    }


def build_year(cur, jahr: int, stichtag: date, vorjahr_stichtag: date | None,
               erstes_jahr: bool) -> dict:
    facts = year_facts(cur, jahr, stichtag)
    cur.execute("DELETE FROM stats_jahr_stand WHERE jahr = %s", (jahr,))   # CASCADE → stats_jahr
    cur.execute(
        """INSERT INTO stats_jahr_stand (jahr, stichtag, land_quelle, mit_aktiv, mit_partien)
           VALUES (%s, %s, %s, %s, %s)""",
        (jahr, stichtag, "liste" if facts["land_liste"] else "heute",
         facts["mit_aktiv"], facts["mit_partien"]))
    cur.execute(YEAR_INSERT_SQL, {
        "jahr": jahr,
        "jahr_ab": date(jahr, 1, 1),
        "jahr_bis": date(jahr + 1, 1, 1),
        "stichtag": stichtag,
        "vorjahr_stichtag": vorjahr_stichtag,
        "erstes_jahr": erstes_jahr,
        "mit_vorjahr": vorjahr_stichtag is not None,
        "land_liste": facts["land_liste"],
        "mit_aktiv": facts["mit_aktiv"],
        "mit_partien": facts["mit_partien"],
    })
    zellen = cur.rowcount
    cur.execute("SELECT COALESCE(sum(spieler), 0) FROM stats_jahr WHERE jahr = %s", (jahr,))
    summe = cur.fetchone()[0]
    if summe != facts["n_liste"]:
        raise RuntimeError(
            f"Summenprobe {jahr}: Σ spieler {summe} ≠ Stichtag-Liste {facts['n_liste']} "
            f"({stichtag}) — Abbruch, nichts geändert")
    return {**facts, "zellen": zellen}


def build_quality(cur, jahr: int) -> int:
    cur.execute("DELETE FROM stats_datenqualitaet")
    cur.execute(QUALITY_SQL, {"jahr": jahr})
    return cur.rowcount


def run(conn, only_year: int | None = None, alle: bool = False) -> None:
    with conn.cursor() as cur:
        # VPS-Container: kleines /dev/shm, parallele Hash-Joins scheitern dort (vgl. PR #34)
        cur.execute("SET LOCAL max_parallel_workers_per_gather = 0")
        cur.execute("SET LOCAL statement_timeout = 0")
        # JIT kompiliert je Abfrage ~50 Funktionen, ohne Nutzen bei diesem Plan
        cur.execute("SET LOCAL jit = off")
        cur.execute(PERIODS_SQL)
        periods = [r[0] for r in cur.fetchall()]
        if not periods:
            logger.info("Keine Listen in rating_history — nichts zu tun.")
            return
        tage = stichtage(periods)
        jahre = sorted(tage)
        if only_year is not None:
            if only_year not in tage:
                raise SystemExit(f"Keine Liste für {only_year} in rating_history")
            ziel = [only_year]
        else:
            cur.execute("DELETE FROM stats_jahr_stand WHERE jahr <> ALL(%s)", (jahre,))
            cur.execute("SELECT jahr FROM stats_jahr_stand")
            vorhanden = {r[0] for r in cur.fetchall()}
            ziel = years_to_build(jahre, vorhanden, alle)
        logger.info("Jahre: %s", ", ".join(map(str, ziel)))

        t0 = time.monotonic()
        cur.execute(ERSTE_LISTE_SQL)
        n_erste = cur.rowcount
        cur.execute("ALTER TABLE tmp_erste_liste ADD PRIMARY KEY (fide_id)")
        cur.execute("ANALYZE tmp_erste_liste")
        logger.info("  erste Liste je Spieler: %d Spieler (%.0f s)", n_erste, time.monotonic() - t0)

        for jahr in ziel:
            t0 = time.monotonic()
            vor = tage.get(jahr - 1)
            info = build_year(cur, jahr, tage[jahr], vor, erstes_jahr=(jahr == jahre[0]))
            logger.info(
                "  %d: Stichtag %s, %d Spieler, %d Zellen, Land %s, aktiv %s, Partien %s (%.0f s)",
                jahr, tage[jahr], info["n_liste"], info["zellen"],
                "laut Liste" if info["land_liste"] else "heutiges",
                "ja" if info["mit_aktiv"] else "nein",
                "ja" if info["mit_partien"] else "nein",
                time.monotonic() - t0)

        n = build_quality(cur, date.today().year)
        logger.info("  Datenqualität: %d Länder", n)
    conn.commit()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    grp = ap.add_mutually_exclusive_group()
    grp.add_argument("--year", type=int, help="nur dieses Jahr neu rechnen")
    grp.add_argument("--all", action="store_true", help="alle Jahre neu rechnen")
    args = ap.parse_args()

    conn = connect(role="ingest")
    try:
        t0 = time.monotonic()
        run(conn, args.year, alle=args.all)
        logger.info("Jahres-Übersicht fertig (%.0f s)", time.monotonic() - t0)
    except RuntimeError as e:
        conn.rollback()
        logger.error("%s", e)
        return 1
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
