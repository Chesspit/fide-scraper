"""Jahres-Übersicht (Migration 034, scripts/build_stats_jahr.py).

Reine Regeln laufen immer; die DB-Tests nur mit ORCH_TEST_DATABASE_URL
(Wegwerf-PG, nie DATABASE_URL – siehe tests/test_db.py).
"""

import os
from datetime import date

import pytest

from core import migrations as mig
from scripts import build_stats_jahr as st

try:
    import psycopg2
    HAS_PSYCOPG2 = True
except ImportError:
    HAS_PSYCOPG2 = False

DB_URL = os.environ.get("ORCH_TEST_DATABASE_URL", "")
requires_db = pytest.mark.skipif(
    not DB_URL or not HAS_PSYCOPG2,
    reason="ORCH_TEST_DATABASE_URL not set or psycopg2 not installed",
)
DB = "fide_stats_jahr_test"


@pytest.mark.parametrize("age,group", [
    (None, None), (3, None), (4, 0), (7, 0), (8, 8), (19, 19), (20, 20), (29, 20),
    (39, 30), (79, 70), (80, 80), (100, 80), (101, None), (-5, None),
])
def test_age_group(age, group):
    assert st.age_group(age) == group


def test_stichtage_dezember_sonst_letzte_liste():
    periods = [date(2008, 1, 1), date(2008, 10, 1), date(2008, 7, 1),
               date(2013, 11, 1), date(2013, 12, 1), date(2026, 1, 1), date(2026, 3, 1)]
    assert st.stichtage(periods) == {
        2008: date(2008, 10, 1), 2013: date(2013, 12, 1), 2026: date(2026, 3, 1)}


# --- DB ----------------------------------------------------------------------

@pytest.fixture
def conn():
    admin = psycopg2.connect(psycopg2.extensions.make_dsn(DB_URL, dbname="postgres"))
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS {DB}")
        cur.execute(f"CREATE DATABASE {DB}")
    admin.close()
    c = psycopg2.connect(psycopg2.extensions.make_dsn(DB_URL, dbname=DB))
    c.autocommit = True
    for m in mig.list_migrations():
        mig.ensure_table(c)
        mig.apply(c, m)
    c.autocommit = False
    yield c
    c.close()


def q(conn, sql, params=()):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def seed(conn):
    """Zwei Jahre: 2012 (Okt.-Liste ohne Partienzahl im Juli → Partien unbekannt),
    2013 (Dez.-Liste, Partien bekannt, Land/Inaktiv laut Liste)."""
    players = [
        # fide_id, fed, sex, birth_year, std_rating
        (1, "SUI", "M", 1990, 2105),
        (2, "SUI", "F", 2001, 1850),
        (3, "GER", "M", None, 2400),
        (4, "GER", None, 1900, 1500),   # 2013 − 1900 = 113 → Alter unbekannt
        (5, "SUI", "M", 2006, 1610),    # neu 2013, 7 Jahre → Gruppe 0
    ]
    rh = [
        # fide_id, period, published_rating, num_games, federation, inactive
        (1, "2012-07-01", 2080, None, None, None),
        (1, "2012-10-01", 2090, 4, None, None),
        (2, "2012-10-01", 1800, 0, None, None),
        (3, "2012-10-01", 2390, 2, None, None),
        (4, "2012-10-01", 1490, 0, None, None),
        (1, "2013-06-01", 2100, 3, "SUI", False),
        (1, "2013-12-01", 2105, 2, "SUI", False),
        (2, "2013-12-01", 1850, 0, "SUI", True),
        (3, "2013-12-01", 2400, 5, "AUT", False),   # Land laut Liste ≠ heute
        (4, "2013-12-01", 1500, 0, "GER", True),
        (5, "2013-12-01", 1610, 6, "SUI", False),
        (3, "2013-06-01", None, None, None, None),  # Scraper-Zeile ohne Liste: zählt nicht
    ]
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO players (fide_id, name, federation, sex, birth_year, std_rating) "
            "VALUES (%s, 'x', %s, %s, %s, %s)", players)
        cur.executemany(
            "INSERT INTO rating_history (fide_id, period, published_rating, num_games, "
            "federation, inactive) VALUES (%s, %s, %s, %s, %s, %s)", rh)
    conn.commit()


@requires_db
def test_build_full(conn):
    seed(conn)
    st.run(conn)

    stand = {r[0]: r[1:] for r in q(conn, "SELECT jahr, stichtag, land_quelle, mit_aktiv, "
                                          "mit_partien FROM stats_jahr_stand")}
    assert stand[2012] == (date(2012, 10, 1), "heute", False, False)
    assert stand[2013] == (date(2013, 12, 1), "liste", True, True)

    # 2012: Summen, keine Partien/aktiv/neu (erstes Jahr)
    r = q(conn, "SELECT sum(spieler), sum(aktiv), sum(mit_partien), sum(partien), "
                "sum(neu), sum(vorjahr_n) FROM stats_jahr WHERE jahr = 2012")[0]
    assert r == (4, None, None, None, None, None)

    # 2013: Land laut Liste (Spieler 3 bei AUT), Partien = Σ num_games im Jahr
    r = q(conn, "SELECT land, sum(spieler), sum(aktiv), sum(mit_partien), sum(partien), "
                "sum(neu) FROM stats_jahr WHERE jahr = 2013 GROUP BY land ORDER BY land")
    assert r == [("AUT", 1, 1, 1, 5, 0),
                 ("GER", 1, 0, 0, 0, 0),
                 ("SUI", 3, 2, 2, 11, 1)]

    # Vorjahresvergleich: 1–4 standen im Okt. 2012, Δ = 15 + 50 + 10 + 10
    r = q(conn, "SELECT sum(vorjahr_n), sum(vorjahr_delta), sum(elo_summe), max(elo_max) "
                "FROM stats_jahr WHERE jahr = 2013")[0]
    assert r == (4, 85, 2105 + 1850 + 2400 + 1500 + 1610, 2400)

    # Altersgruppen und Geschlecht
    r = q(conn, "SELECT geschlecht, alter_von, elo_band FROM stats_jahr "
                "WHERE jahr = 2013 ORDER BY elo_band")
    assert r == [("?", None, 1500), ("M", 0, 1600), ("F", 12, 1800),
                 ("M", 20, 2100), ("M", None, 2400)]

    # Datenqualität (heutiges Land)
    r = q(conn, "SELECT land, spieler, mit_elo, mit_elo_ohne_geburtsjahr, "
                "mit_elo_geburtsjahr_unplausibel, mit_elo_ohne_geschlecht "
                "FROM stats_datenqualitaet ORDER BY land")
    assert r == [("GER", 2, 2, 1, 1, 1), ("SUI", 3, 3, 0, 0, 0)]


@requires_db
def test_single_year_and_rerun(conn):
    seed(conn)
    st.run(conn)
    before = q(conn, "SELECT * FROM stats_jahr WHERE jahr = 2012 ORDER BY elo_band")
    with conn.cursor() as cur:
        cur.execute("UPDATE rating_history SET published_rating = 1900 "
                    "WHERE fide_id = 2 AND period = '2013-12-01'")
    conn.commit()
    st.run(conn, only_year=2013)
    assert q(conn, "SELECT * FROM stats_jahr WHERE jahr = 2012 ORDER BY elo_band") == before
    assert q(conn, "SELECT elo_band FROM stats_jahr WHERE jahr = 2013 AND geschlecht = 'F'") == [(1900,)]
    assert q(conn, "SELECT count(*) FROM stats_jahr_stand") == [(2,)]


@requires_db
def test_brueche_seeded(conn):
    assert q(conn, "SELECT land FROM stats_brueche WHERE art = 'register'") == [("SUI",)]



def test_year_flags():
    f = st.year_flags(n=1000, n_land=995, n_inaktiv=0, n_listen=12000, n_ng=11000)
    assert f == {"n_liste": 1000, "land_liste": True, "mit_aktiv": False, "mit_partien": False}
    assert st.year_flags(0, 0, 0, 0, 0)["land_liste"] is False
    assert st.year_flags(10, 0, 10, 100, 99)["mit_partien"] is True


@requires_db
def test_third_year_and_neu(conn):
    seed(conn)
    with conn.cursor() as cur:   # Spieler 6 erstmals in einer Nicht-Stichtag-Liste 2013
        cur.execute("INSERT INTO players (fide_id, name, federation, sex, birth_year) "
                    "VALUES (6, 'x', 'SUI', 'F', 2000)")
        cur.execute("INSERT INTO rating_history (fide_id, period, published_rating, num_games, "
                    "federation, inactive) VALUES "
                    "(6, '2013-06-01', 1400, 4, 'SUI', false), "
                    "(6, '2014-12-01', 1450, 2, 'SUI', false), "
                    "(1, '2014-12-01', 2110, 1, 'SUI', false)")
    conn.commit()
    st.run(conn)
    # 2013: Spieler 6 nicht am Stichtag → zählt nicht; 2014: nicht neu (erste Liste 2013)
    assert q(conn, "SELECT sum(spieler) FROM stats_jahr WHERE jahr = 2013") == [(5,)]
    assert q(conn, "SELECT sum(spieler), sum(neu), sum(vorjahr_n), sum(vorjahr_delta) "
                   "FROM stats_jahr WHERE jahr = 2014") == [(2, 0, 1, 5)]
