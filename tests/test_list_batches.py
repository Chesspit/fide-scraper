"""Listen-Gruppen (update_only=3): Auswahl nach offizieller Liste statt players.active."""

from datetime import date

import pytest

import orchestrator.worker as worker
from orchestrator.generate_list_batches import build_bands, federation_threads
from orchestrator.list_population import UPDATE_ONLY_LIST
from orchestrator.queue_manager import Group
from orchestrator.setup_db import connect

LATEST = "2026-10-01"


@pytest.fixture
def conn(data_db):
    c = connect()
    yield c
    c.close()


def _listed(data_db, fid, rating=1600):
    """Spieler steht in der neuesten Liste (sonst gilt er als 'erklärt')."""
    data_db.insert_rating(fid, LATEST, published_rating=rating, num_games=0)


def test_get_fide_ids_list_based_ignores_active_and_std_rating(data_db, conn):
    data_db.insert_player(1, federation="ESP", std_rating=1600, active=True)
    data_db.insert_player(2, federation="ESP", std_rating=0, active=False)   # inaktiv, unbewertet
    data_db.insert_player(3, federation="ESP", std_rating=1600, active=True)
    data_db.insert_player(4, federation="ESP", std_rating=1600, active=False)
    data_db.insert_player(5, federation="FRA", std_rating=1600, active=True)
    for fid in (1, 2, 3, 5):
        _listed(data_db, fid)
    for fid in (1, 2, 3, 4, 5):
        data_db.insert_rating(fid, "2022-03-01", published_rating=1600, num_games=7)
    data_db.insert_period(3, "2022-03-01")      # schon gescrapt
    # 4 fehlt in der neuesten Liste → erklärt; 5 andere Föderation

    ids = worker.get_fide_ids(conn, "ESP", 0, 9999, list_based=True,
                              period_from="2022-01-01", period_to="2022-12-01")
    assert ids == [1, 2]


def test_get_fide_ids_list_based_bands_on_published_rating(data_db, conn):
    data_db.insert_player(1, federation="ESP", std_rating=2100)   # heute 2100, damals 1500
    _listed(data_db, 1, rating=2100)
    data_db.insert_rating(1, "2022-03-01", published_rating=1450, num_games=4)
    data_db.insert_rating(1, "2022-04-01", published_rating=1500, num_games=4)

    def ids(lo, hi):
        return worker.get_fide_ids(conn, "ESP", lo, hi, list_based=True,
                                   period_from="2022-01-01", period_to="2022-12-01")

    assert ids(1500, 1599) == [1]
    assert ids(2000, 2199) == []


def test_scrape_group_list_based_fetches_only_soll_combos(data_db, conn, monkeypatch):
    data_db.insert_player(1, federation="ESP", std_rating=0, active=False)
    _listed(data_db, 1)
    data_db.insert_rating(1, "2025-01-01", published_rating=1600, num_games=3)  # Soll, offen
    data_db.insert_rating(1, "2025-03-01", published_rating=1600, num_games=0)  # keine Partien
    # übrige Monate 2025: kein Listeneintrag
    seen = {}

    class Stop(Exception):
        pass

    def fake_write_state(**kw):
        seen.update(kw)
        raise Stop

    monkeypatch.setattr(worker, "write_state", fake_write_state)
    group = Group(id=1, federation="ESP", continent="Europe", year=2025, elo_min=0,
                  elo_max=9999, player_count=1, priority=1, update_only=UPDATE_ONLY_LIST)
    with pytest.raises(Stop):
        worker.scrape_group(group, conn, proxy_manager=None, profile={}, qm=None)

    assert seen["combos_total"] == 1
    # Nicht-Soll-Monate werden weder abgefragt noch als no_data markiert
    assert data_db.fetchone("SELECT count(*) FROM public.scrape_periods")[0] == 0


def test_build_bands_contiguous_and_avoids_taken():
    players = [(2000, 900), (1900, 900), (1800, 900), (1700, 900), (1600, 100)]
    bands = build_bands(players, taken={1800}, target=1800)
    assert bands[0]["elo_max"] == 9999
    assert bands[-1]["elo_min"] == 0
    for upper, lower in zip(bands, bands[1:]):
        assert lower["elo_max"] == upper["elo_min"] - 1
    assert 1800 not in [b["elo_min"] for b in bands]
    assert sum(b["combos"] for b in bands) == 3700
    assert sum(b["player_count"] for b in bands) == 5


def test_federation_threads_uses_backfill_majority(data_db, conn):
    for elo, thread in [(1400, "dc_es"), (1500, "dc_es"), (1600, "dc_update_1")]:
        gid = data_db.insert_group(federation="ESP", continent="Europe", elo_min=elo,
                                   elo_max=elo + 99)
        data_db.execute("UPDATE orchestrator.scrape_groups SET thread_affinity=%s WHERE id=%s",
                        (thread, gid))
    gid = data_db.insert_group(federation="P3", continent="GLOBAL", elo_min=0, elo_max=2299)
    data_db.execute("UPDATE orchestrator.scrape_groups SET thread_affinity='dc_us' WHERE id=%s",
                    (gid,))
    with conn.cursor() as cur:
        assert federation_threads(cur) == {"ESP": "dc_es"}


def test_balance_by_region_stays_in_region():
    from orchestrator.generate_list_batches import THREAD_REGION, balance_by_region
    groups = [{"thread_affinity": "dc_uk", "combos": c} for c in (900, 800, 700, 600)]
    groups.append({"thread_affinity": "dc_in", "combos": 5000})
    balance_by_region(groups)
    europe = {g["thread_affinity"] for g in groups[:4]}
    assert all(THREAD_REGION[t] == "Europa" for t in europe)
    assert len(europe) == 4                       # auf vier Europa-Threads verteilt
    assert THREAD_REGION[groups[4]["thread_affinity"]] == "Asien"


def test_list_tier_of_strong_dach_rest():
    from orchestrator.monthly_refresh_tiers import list_tier_of
    assert list_tier_of(2300, "IND") == "GAP1"
    assert list_tier_of(2450, "GER") == "GAP1"      # stark schlägt DACH
    assert list_tier_of(2299, "SUI") == "GAP2"
    assert list_tier_of(1500, " AUT") == "GAP2"
    assert list_tier_of(1500, "IND") == "GAP3"
    assert list_tier_of(1500, None) == "GAP3"


def test_period_priority_strong_then_dach_then_rest():
    from orchestrator.generate_list_batches import assign_priorities

    class Cur:
        def execute(self, *_a):
            pass

        def fetchone(self):
            return (100,)

    groups = [
        {"year": 2026, "tier_rank": 2, "elo_min": 2000},   # Rest, hohes Band
        {"year": 2026, "tier_rank": 1, "elo_min": 0},      # DACH, tiefes Band
        {"year": 2026, "tier_rank": 0, "elo_min": 2300},   # stark
        {"year": 2026, "tier_rank": 1, "elo_min": 1800},   # DACH, hohes Band
    ]
    assign_priorities(Cur(), groups)
    order = [(g["tier_rank"], g["elo_min"]) for g in sorted(groups, key=lambda g: g["priority"])]
    assert order == [(0, 2300), (1, 1800), (1, 0), (2, 2000)]


def test_build_bands_respects_tier_bounds():
    from orchestrator.generate_list_batches import build_bands
    bands = build_bands([(2299, 900), (1800, 900), (1200, 900)], set(), target=1000,
                        floor=0, ceil=2299)
    assert bands[0]["elo_max"] == 2299 and bands[-1]["elo_min"] == 0


def test_vorlauf_periods_six_months_before_across_year():
    from orchestrator.list_population import vorlauf_periods
    assert vorlauf_periods("2026-11-01") == [
        "2026-05-01", "2026-06-01", "2026-07-01", "2026-08-01", "2026-09-01", "2026-10-01"]
    assert vorlauf_periods("2026-02-01", months=3) == ["2025-11-01", "2025-12-01", "2026-01-01"]
    # vor 2012-08 nur gültige FIDE-Perioden (2011: zweimonatlich)
    assert vorlauf_periods("2011-07-01", months=4) == ["2011-03-01", "2011-05-01"]


def test_scrape_group_vorlauf_fetches_months_before_first_rating(data_db, conn, monkeypatch):
    from orchestrator.list_population import UPDATE_ONLY_VORLAUF
    data_db.insert_player(1, federation="ESP", std_rating=1500, active=True)   # Neuling
    data_db.insert_rating(1, LATEST, published_rating=1500, num_games=5)
    data_db.insert_player(2, federation="ESP", std_rating=1600, active=True)   # kein Neuling
    data_db.insert_rating(2, LATEST, published_rating=1600, num_games=4)
    data_db.insert_rating(2, "2026-05-01", published_rating=1580, num_games=2)
    seen = {}

    class Stop(Exception):
        pass

    def fake_write_state(**kw):
        seen.update(kw)
        raise Stop

    monkeypatch.setattr(worker, "write_state", fake_write_state)
    group = Group(id=1, federation="GAP4", continent="GLOBAL", year=2026, elo_min=0,
                  elo_max=9999, player_count=1, priority=1, update_only=UPDATE_ONLY_VORLAUF,
                  only_period=date(2026, 10, 1))
    with pytest.raises(Stop):
        worker.scrape_group(group, conn, proxy_manager=None, profile={}, qm=None)

    assert seen["combos_total"] == 6          # 2026-04 … 2026-09, nur Spieler 1


def test_period_priority_vorlauf_last():
    from orchestrator.generate_list_batches import ALL_PERIOD_TIERS
    assert ALL_PERIOD_TIERS == ("GAP1", "GAP2", "GAP3", "GAP4")


# ── GAP5: Lücken-Nachlauf (05.12.2026) ──

def test_get_fide_ids_backlog_tier_pools_all_federations(data_db, conn):
    for fid, fed in [(1, "ESP"), (2, "FRA"), (3, "IND")]:
        data_db.insert_player(fid, federation=fed, std_rating=1600)
        data_db.insert_rating(fid, "2022-03-01", published_rating=1600, num_games=5)
    _listed(data_db, 1)
    _listed(data_db, 2)                      # 3 nicht in der neuesten Liste → zurückgezogen
    ids = worker.get_fide_ids(conn, "GAP5", 0, 9999, list_based=True,
                              period_from="2022-01-01", period_to="2022-12-01")
    assert ids == [1, 2]


def test_build_backlog_groups_per_year_skips_open_and_withdrawn(data_db, conn):
    from orchestrator.generate_list_batches import build_backlog_groups
    # Wieder aufgetaucht: steht in der neuesten Liste, alte Perioden offen
    data_db.insert_player(1, federation="ESP", std_rating=1600)
    _listed(data_db, 1)
    data_db.insert_rating(1, "2021-05-01", published_rating=1550, num_games=4)
    data_db.insert_rating(1, "2023-02-01", published_rating=1580, num_games=6)
    data_db.insert_rating(1, "2023-03-01", published_rating=1590, num_games=2)
    data_db.insert_period(1, "2023-03-01")               # schon gescrapt
    # Zurückgezogen: fehlt in der neuesten Liste
    data_db.insert_player(2, federation="FRA", std_rating=1700)
    data_db.insert_rating(2, "2022-04-01", published_rating=1700, num_games=3)
    # 2021 hat noch eine offene GAP5-Gruppe → kein zweites Mal
    data_db.insert_group(federation="GAP5", continent="GLOBAL", year=2021, elo_min=0,
                         elo_max=9999, update_only=UPDATE_ONLY_LIST)

    with conn.cursor() as cur:
        groups = build_backlog_groups(cur, 2020, 2024, ["dc_uk", "dc_in"],
                                      date.fromisoformat(LATEST))

    assert [(g["year"], g["combos"], g["player_count"]) for g in groups] == [(2023, 1, 1)]
    g = groups[0]
    assert g["federation"] == "GAP5" and g["only_period"] is None
    assert g["update_only"] == UPDATE_ONLY_LIST
    assert (g["elo_min"], g["elo_max"]) == (0, 9999)
    assert g["thread_affinity"] in ("dc_uk", "dc_in")


def test_build_backlog_groups_shifts_elo_min_after_done_group(data_db, conn):
    from orchestrator.generate_list_batches import build_backlog_groups
    data_db.insert_player(1, federation="ESP", std_rating=1600)
    _listed(data_db, 1)
    data_db.insert_rating(1, "2023-02-01", published_rating=1580, num_games=6)
    data_db.insert_group(federation="GAP5", continent="GLOBAL", year=2023, elo_min=0,
                         elo_max=9999, status="done", update_only=UPDATE_ONLY_LIST)
    with conn.cursor() as cur:
        groups = build_backlog_groups(cur, 2023, 2023, ["dc_uk"], date.fromisoformat(LATEST))
    assert [(g["elo_min"], g["elo_max"]) for g in groups] == [(-1, 9999)]
