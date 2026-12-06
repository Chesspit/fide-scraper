"""Listen-Import: Details je Periode, players-Abgleich, Rapid/Blitz (Migration 033).

Dateiprüfungen laufen immer; die DB-Tests nur mit ORCH_TEST_DATABASE_URL
(Wegwerf-PG, nie DATABASE_URL – siehe tests/test_db.py).
"""

import os
from pathlib import Path

import pytest

from core import migrations as mig
from core.fide_list import detect_columns_from_header, parse_player_line
from scripts import import_rating_snapshots as imp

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
DB = "fide_import_lists_test"

# Kopf wie in standard_/rapid_/blitz_dec26frl.txt (geprüft 06.12.2026)
HEADER = ("ID Number      Name                                                         "
          "Fed Sex Tit  WTit OTit           FOA {m} Gms K  B-day Flag")


def make_line(header: str, fid: int, name: str, fed: str, rating: int, games: int = 0,
              k: int = 20, sex: str = "M", tit: str = "", wtit: str = "",
              born: int = 1990, flag: str = "") -> str:
    """Datenzeile im Festbreitenformat, Positionen aus dem Kopf."""
    cols = detect_columns_from_header(header)
    buf = [" "] * 140

    def put(key, text):
        start = cols[key][0]
        buf[start:start + len(text)] = list(text)

    put("id", str(fid))
    put("name", name)
    put("federation", fed)
    put("sex", sex)
    put("title", tit)
    put("women_title", wtit)
    put("std_rating", str(rating))
    put("std_games", str(games))
    put("k_factor", str(k))
    put("birth_year", str(born))
    put("flag", flag)
    return "".join(buf).rstrip()


def write_list(path: Path, month: str, rows: list[dict]) -> Path:
    header = HEADER.format(m=month)
    lines = [header] + [make_line(header, **r) for r in rows]
    path.write_text("\r\n".join(lines) + "\r\n", encoding="latin-1")
    return path


# ── Dateien ───────────────────────────────────────────────────────────────────

def test_real_rapid_line_parses_with_k_factor():
    header = HEADER.format(m="DEC26")
    line = ("10245154       A B M Jobair, Hossain                                        "
            "BAN M                                1738  0   20 1998  i   ")
    p = parse_player_line(line, detect_columns_from_header(header))
    assert (p["fide_id"], p["federation"], p["std_rating"], p["std_games"],
            p["k_factor"], p["active"]) == (10245154, "BAN", 1738, 0, 20, False)


def test_foa_header_has_no_k_factor():
    foa = ("ID Number      Name                                                         Fed Sex "
           "Tit  WTit OTit           FOA SRtng SGm SK RRtng RGm Rk BRtng BGm BK B-day Flag")
    assert "k_factor" not in detect_columns_from_header(foa)


@pytest.mark.parametrize("name,expected", [
    ("rapid_dec26frl.zip", ("rapid", "2026-12-01")),
    ("blitz_jan27frl.txt", ("blitz", "2027-01-01")),
    ("standard_dec26frl.zip", None),
    ("dec26frl.zip", None),
])
def test_fast_list_from_filename(name, expected):
    assert imp.fast_list_from_filename(Path(name)) == expected


@pytest.mark.parametrize("name", ["rapid_dec26frl.zip", "blitz_dec26frl.zip"])
def test_standard_period_ignores_fast_lists(name):
    # monthly_update.sh findet die Standard-Importdatei über period_from_filename
    assert imp.period_from_filename(Path(name)) is None


# ── Datenbank ─────────────────────────────────────────────────────────────────

@pytest.fixture
def conn():
    # Verwaltung über die Datenbank "postgres" derselben Instanz: die Ziel-DB aus
    # ORCH_TEST_DATABASE_URL muss dafür noch nicht existieren.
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
        rows = cur.fetchall()
    conn.commit()
    return rows


A = dict(fid=101, name="Alpha, Anna", fed="SUI", rating=2000, games=3, sex="F", wtit="WFM")
B = dict(fid=102, name="Beta, Bert", fed="GER", rating=1800, flag="i")
C = dict(fid=103, name="Gamma, Gus", fed="AUT", rating=1600, games=1, tit="FM")


@requires_db
def test_standard_import_writes_details_and_syncs_players(conn, tmp_path):
    imp.import_snapshot(conn, write_list(tmp_path / "standard_nov26frl.txt", "NOV26",
                                         [A, B, C]), "2026-11-01")
    rows = q(conn, "SELECT fide_id, federation, inactive, title, women_title, num_games "
                   "FROM rating_history WHERE period='2026-11-01' ORDER BY 1")
    assert rows == [(101, "SUI", False, None, "WFM", 3),
                    (102, "GER", True, None, None, 0),
                    (103, "AUT", False, "FM", None, 1)]

    # Dez: A wechselt nach GER und wird WIM, B fällt aus der Liste, C wird inaktiv
    a2 = {**A, "fed": "GER", "wtit": "WIM", "rating": 2010}
    c2 = {**C, "flag": "i"}
    # Füllspieler, damit die Liste nicht als unvollständig gilt (B fehlt)
    extra = [dict(fid=200 + i, name=f"Fill, {i}", fed="FRA", rating=1500) for i in range(30)]
    imp.import_snapshot(conn, write_list(tmp_path / "standard_dec26frl.txt", "DEC26",
                                         [a2, c2] + extra), "2026-12-01")
    imp.import_snapshot(conn, write_list(tmp_path / "standard_nov26frl.txt", "NOV26",
                                         [A, B, C] + extra), "2026-11-01", force=True)
    players = q(conn, "SELECT fide_id, std_rating, federation, women_title, active "
                      "FROM players WHERE fide_id < 200 ORDER BY 1")
    assert players == [(101, 2010, "GER", "WIM", True),
                       (102, 0, "GER", None, False),     # nicht mehr gelistet → 0
                       (103, 1600, "AUT", None, False)]  # inaktiv übernommen
    # Älterer Import (force) hat den neueren Stand nicht überschrieben
    assert q(conn, "SELECT federation FROM rating_history "
                   "WHERE fide_id=101 AND period='2026-11-01'") == [("SUI",)]


@requires_db
def test_small_latest_list_does_not_reset(conn, tmp_path):
    fill = [dict(fid=300 + i, name=f"Fill, {i}", fed="FRA", rating=1500) for i in range(20)]
    imp.import_snapshot(conn, write_list(tmp_path / "standard_nov26frl.txt", "NOV26",
                                         fill), "2026-11-01")
    # Dez-Liste mit nur 2 von 20 Spielern: verdächtig → niemand verliert sein Rating
    imp.import_snapshot(conn, write_list(tmp_path / "standard_dec26frl.txt", "DEC26",
                                         fill[:2]), "2026-12-01")
    assert q(conn, "SELECT count(*) FROM players WHERE std_rating = 1500") == [(20,)]


@requires_db
def test_rows_without_details_keep_player_titles(conn, tmp_path):
    imp.import_snapshot(conn, write_list(tmp_path / "standard_nov26frl.txt", "NOV26",
                                         [C]), "2026-11-01")
    # Zeile wie vor Migration 033 importiert: keine Details
    q(conn, "UPDATE rating_history SET federation=NULL, inactive=NULL, title=NULL "
            "RETURNING 1")
    imp.sync_players_from_latest(conn, "2026-11-01")
    assert q(conn, "SELECT title, federation, active FROM players WHERE fide_id=103") \
        == [("FM", "AUT", True)]


@requires_db
def test_rapid_blitz_import_separate_from_standard(conn, tmp_path):
    imp.import_snapshot(conn, write_list(tmp_path / "standard_dec26frl.txt", "DEC26",
                                         [A]), "2026-12-01")
    d = {**B, "fid": 104, "rating": 1450, "games": 7, "k": 40}   # nur Rapid/Blitz
    imp.import_fast_snapshot(conn, write_list(tmp_path / "rapid_dec26frl.txt", "DEC26",
                                              [{**A, "rating": 1950}, d]),
                             "rapid", "2026-12-01")
    imp.import_fast_snapshot(conn, write_list(tmp_path / "blitz_dec26frl.txt", "DEC26",
                                              [{**d, "rating": 1500}]),
                             "blitz", "2026-12-01")
    assert q(conn, "SELECT fide_id, rapid_rating, rapid_games, rapid_k, rapid_inactive, "
                   "blitz_rating FROM rapid_blitz_history ORDER BY 1") \
        == [(101, 1950, 3, 20, False, None), (104, 1450, 7, 40, True, 1500)]
    # Rapid-only-Spieler: in players, aber ohne Standard-Rating und nicht in rating_history
    assert q(conn, "SELECT std_rating, rapid_rating, blitz_rating FROM players "
                   "WHERE fide_id=104") == [(None, 1450, 1500)]
    assert q(conn, "SELECT count(*) FROM rating_history WHERE fide_id=104") == [(0,)]
    assert q(conn, "SELECT std_rating FROM players WHERE fide_id=101") == [(2000,)]
    assert imp.fast_period_imported(conn, "rapid", "2026-12-01")
    assert not imp.fast_period_imported(conn, "rapid", "2026-11-01")


@requires_db
def test_rapid_reimport_is_idempotent_and_drops_unlisted(conn, tmp_path):
    fill = [dict(fid=400 + i, name=f"Fill, {i}", fed="IND", rating=1400) for i in range(20)]
    f_nov = write_list(tmp_path / "rapid_nov26frl.txt", "NOV26", fill + [A])
    imp.import_fast_snapshot(conn, f_nov, "rapid", "2026-11-01")
    imp.import_fast_snapshot(conn, f_nov, "rapid", "2026-11-01")          # übersprungen
    imp.import_fast_snapshot(conn, write_list(tmp_path / "rapid_dec26frl.txt", "DEC26",
                                              fill), "rapid", "2026-12-01")
    assert q(conn, "SELECT count(*) FROM rapid_blitz_history") == [(41,)]
    assert q(conn, "SELECT rapid_rating FROM players WHERE fide_id=101") == [(None,)]
    assert q(conn, "SELECT count(*) FROM players WHERE rapid_rating = 1400") == [(20,)]


@requires_db
def test_details_only_keeps_revised_ratings(conn, tmp_path):
    f = write_list(tmp_path / "standard_nov26frl.txt", "NOV26", [A, C])
    imp.import_snapshot(conn, f, "2026-11-01")
    # Stand wie vor Migration 033 + spätere FIDE-Revision in der DB
    q(conn, "UPDATE rating_history SET federation=NULL, inactive=NULL, title=NULL, "
            "women_title=NULL, published_rating=published_rating+5, num_games=9 RETURNING 1")
    q(conn, "UPDATE players SET federation='XXX' RETURNING 1")
    assert imp.backfill_details(conn, f, "2026-11-01") == 2
    assert q(conn, "SELECT fide_id, published_rating, num_games, federation, inactive, title, "
                   "women_title FROM rating_history ORDER BY 1") \
        == [(101, 2005, 9, "SUI", False, None, "WFM"), (103, 1605, 9, "AUT", False, "FM", None)]
    assert q(conn, "SELECT DISTINCT federation FROM players") == [("XXX",)]   # players unberührt
    assert imp.backfill_details(conn, f, "2026-11-01") == 0                   # nichts mehr zu tun
