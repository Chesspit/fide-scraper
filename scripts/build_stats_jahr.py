#!/usr/bin/env python3
"""Jahres-Übersicht für die öffentliche Seite vorberechnen (Migration 034).

Füllt stats_jahr / stats_jahr_stand (Jahr × Land × Geschlecht × Altersgruppe ×
100er-Elo-Band) und stats_datenqualitaet neu, in einer Transaktion: die Seite
sieht nie eine halbe Tabelle. Läuft im Monatslauf nach dem Import (Schritt 6).

Ein einziger Seq Scan über rating_history sammelt je Spieler und Jahr alles
Nötige (Rating/Land/inaktiv am Stichtag, Partien im Jahr, Zahl der Listen) in
der temporären Tabelle tmp_spj; alle Jahre werden danach nur aus ihr gerechnet.
Grund: die Zeilen einer Periode liegen über die ganze Tabelle verstreut
(pg_stats.correlation für period ≈ 0,03). Abfragen je Jahr über den
Perioden-Index lesen deshalb zufällig von der Platte — auf ELO rund 5 MB/s,
15 Minuten je Jahr, Erstlauf 06.12.2026 fast 2½ Stunden. Ein Seq Scan über die
ganze Tabelle dauerte dagegen 2½ Minuten.

Regeln (Entscheide Pit 06.12.2026, docs/auswertungen/ENTWURF_jahresuebersicht_*.md):
- Stichtag je Jahr = Dezember-Liste; gibt es keine (vor 2012), die letzte Liste
  des Jahres; laufendes Jahr = neueste Liste.
- «Spieler mit Elo» = steht in der Stichtag-Liste mit Rating (published_rating > 0).
- Land laut Stichtag-Liste, wenn sie es kennt (Migration 033, ab 2026), sonst
  das heutige Land (players.federation) — stats_jahr_stand.land_quelle sagt, welches.
- Alter = Jahr − Geburtsjahr: bis 7 zusammen, 8–19 einzeln, dann Jahrzehnte, 80+;
  unter 4 oder über 100 gilt als unbekannt.
- Partien nur für Jahre, in denen ≥ 99 % der Listeneinträge num_games tragen.
- Alle Kennzahlen summierbar (kein Median): die Seite fasst Zellen frei zusammen.

Eingebaute Summenprobe: Σ spieler je Jahr muss der Zahl der Spieler in der
Stichtag-Liste entsprechen, sonst Abbruch ohne Änderung (Exit 1).

    python scripts/build_stats_jahr.py              # alle Jahre neu
    python scripts/build_stats_jahr.py --year 2026  # nur ein Jahr (+ Datenqualität)
"""

import argparse
import logging
import sys
import time
from datetime import date

from core.db import connect

logger = logging.getLogger(__name__)

# Anteil der Einträge, die Land/Inaktiv-Flag bzw. Partienzahl tragen müssen,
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

# Ein Durchgang: je (Spieler, Jahr) eine Zeile; r = Rating am Stichtag des Jahres
# (NULL: im Jahr gelistet, aber nicht am Stichtag)
SPJ_SQL = """
    CREATE TEMP TABLE tmp_spj ON COMMIT DROP AS
    SELECT rh.fide_id,
           s.jahr,
           count(*)                                                    AS n_listen,
           count(rh.num_games)                                         AS n_ng,
           sum(rh.num_games)                                           AS g,
           max(rh.published_rating) FILTER (WHERE rh.period = s.stichtag) AS r,
           bool_or(rh.inactive)     FILTER (WHERE rh.period = s.stichtag) AS inactive,
           max(rh.federation)       FILTER (WHERE rh.period = s.stichtag) AS federation
    FROM rating_history rh
    JOIN unnest(%(jahre)s::int[], %(tage)s::date[]) AS s(jahr, stichtag)
      ON s.jahr = extract(year FROM rh.period)::int
    WHERE rh.published_rating > 0
    GROUP BY rh.fide_id, s.jahr
"""

FACTS_SQL = """
    SELECT jahr,
           count(*)          FILTER (WHERE r IS NOT NULL) AS n,
           count(federation) FILTER (WHERE r IS NOT NULL) AS n_land,
           count(inactive)   FILTER (WHERE r IS NOT NULL) AS n_inaktiv,
           sum(n_listen)::bigint AS n_listen,   -- sum(bigint) wäre numeric → Decimal
           sum(n_ng)::bigint     AS n_ng
    FROM tmp_spj GROUP BY jahr
"""

YEAR_INSERT_SQL = f"""
    INSERT INTO stats_jahr (jahr, land, geschlecht, alter_von, elo_band, spieler, aktiv,
                            mit_partien, partien, neu, elo_summe, elo_max, vorjahr_n, vorjahr_delta)
    WITH liste AS (
        SELECT t.r,
               t.inactive,
               t.g,
               CASE WHEN %(land_liste)s THEN COALESCE(t.federation, p.federation)
                    ELSE p.federation END AS land,
               p.sex,
               %(jahr)s - p.birth_year AS a,
               e.erstes_jahr = %(jahr)s AS neu,
               v.r AS r_vor
        FROM tmp_spj t
        JOIN players p ON p.fide_id = t.fide_id
        JOIN tmp_erste e ON e.fide_id = t.fide_id
        LEFT JOIN tmp_spj v ON v.fide_id = t.fide_id AND v.jahr = %(jahr)s - 1
                           AND v.r IS NOT NULL
        WHERE t.jahr = %(jahr)s AND t.r IS NOT NULL
    )
    SELECT %(jahr)s,
           COALESCE(NULLIF(TRIM(l.land), ''), '???'),
           CASE WHEN l.sex IN ('M', 'F') THEN l.sex ELSE '?' END,
           ({AGE_GROUP_SQL.format(a="l.a")}) AS alter_von,
           l.r / 100 * 100,
           count(*),
           CASE WHEN %(mit_aktiv)s THEN count(*) FILTER (WHERE l.inactive IS FALSE) END,
           CASE WHEN %(mit_partien)s THEN count(*) FILTER (WHERE l.g > 0) END,
           CASE WHEN %(mit_partien)s THEN COALESCE(sum(l.g), 0) END,
           CASE WHEN %(erstes_jahr)s THEN NULL ELSE count(*) FILTER (WHERE l.neu) END,
           sum(l.r),
           max(l.r),
           CASE WHEN %(mit_vorjahr)s THEN count(l.r_vor) END,
           CASE WHEN %(mit_vorjahr)s THEN COALESCE(sum(l.r - l.r_vor), 0) END
    FROM liste l
    GROUP BY 1, 2, 3, 4, 5
"""

QUALITY_SQL = """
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


def year_flags(n: int, n_land: int, n_inaktiv: int, n_listen: int, n_ng: int) -> dict:
    """Was ist für ein Jahr bekannt? (Land/Inaktiv laut Liste, Partienzahl)"""
    return {
        "n_liste": n,
        "land_liste": n > 0 and n_land >= KNOWN_RATIO * n,
        "mit_aktiv": n > 0 and n_inaktiv >= KNOWN_RATIO * n,
        "mit_partien": n_listen > 0 and n_ng >= KNOWN_RATIO * n_listen,
    }


def collect(cur, tage: dict[int, date]) -> dict[int, dict]:
    """Der eine Durchgang durch rating_history; liefert die Kennzeichen je Jahr."""
    jahre = sorted(tage)
    # Seq Scan erzwingen: über den Perioden-Index würde Postgres verstreut lesen
    cur.execute("SET LOCAL enable_indexscan = off")
    cur.execute("SET LOCAL enable_bitmapscan = off")
    cur.execute("SET LOCAL work_mem = '128MB'")
    cur.execute(SPJ_SQL, {"jahre": jahre, "tage": [tage[j] for j in jahre]})
    n_zeilen = cur.rowcount
    cur.execute("SET LOCAL enable_indexscan = on")
    cur.execute("SET LOCAL enable_bitmapscan = on")
    cur.execute("CREATE INDEX ON tmp_spj (jahr, fide_id)")
    cur.execute("""CREATE TEMP TABLE tmp_erste ON COMMIT DROP AS
                   SELECT fide_id, min(jahr) AS erstes_jahr FROM tmp_spj GROUP BY fide_id""")
    cur.execute("ALTER TABLE tmp_erste ADD PRIMARY KEY (fide_id)")
    cur.execute("ANALYZE tmp_spj")
    cur.execute("ANALYZE tmp_erste")
    cur.execute(FACTS_SQL)
    flags = {row[0]: year_flags(*row[1:]) for row in cur.fetchall()}
    logger.info("  Durchgang: %d Zeilen Spieler × Jahr", n_zeilen)
    return flags


def build_year(cur, jahr: int, stichtag: date, facts: dict, mit_vorjahr: bool,
               erstes_jahr: bool) -> int:
    cur.execute("DELETE FROM stats_jahr_stand WHERE jahr = %s", (jahr,))   # CASCADE → stats_jahr
    cur.execute(
        """INSERT INTO stats_jahr_stand (jahr, stichtag, land_quelle, mit_aktiv, mit_partien)
           VALUES (%s, %s, %s, %s, %s)""",
        (jahr, stichtag, "liste" if facts["land_liste"] else "heute",
         facts["mit_aktiv"], facts["mit_partien"]))
    cur.execute(YEAR_INSERT_SQL, {
        "jahr": jahr,
        "erstes_jahr": erstes_jahr,
        "mit_vorjahr": mit_vorjahr,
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
    return zellen


def build_quality(cur, jahr: int) -> int:
    cur.execute("DELETE FROM stats_datenqualitaet")
    cur.execute(QUALITY_SQL, {"jahr": jahr})
    return cur.rowcount


def run(conn, only_year: int | None = None) -> None:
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
            ziel = jahre

        t0 = time.monotonic()
        flags = collect(cur, tage)     # immer alle Jahre: «neu» braucht die ganze Geschichte
        logger.info("  (%.0f s)", time.monotonic() - t0)

        for jahr in ziel:
            t0 = time.monotonic()
            f = flags[jahr]
            zellen = build_year(cur, jahr, tage[jahr], f, mit_vorjahr=(jahr - 1) in tage,
                                erstes_jahr=(jahr == jahre[0]))
            logger.info(
                "  %d: Stichtag %s, %d Spieler, %d Zellen, Land %s, aktiv %s, Partien %s (%.0f s)",
                jahr, tage[jahr], f["n_liste"], zellen,
                "laut Liste" if f["land_liste"] else "heutiges",
                "ja" if f["mit_aktiv"] else "nein",
                "ja" if f["mit_partien"] else "nein",
                time.monotonic() - t0)

        n = build_quality(cur, date.today().year)
        logger.info("  Datenqualität: %d Länder", n)
    conn.commit()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--year", type=int, help="nur dieses Jahr neu rechnen")
    args = ap.parse_args()

    conn = connect(role="ingest")
    try:
        t0 = time.monotonic()
        run(conn, args.year)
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
