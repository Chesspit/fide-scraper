#!/usr/bin/env python3
"""Import historical FIDE snapshots into the database.

Two effects on the DB:

1. `players` table: INSERT-only for fide_ids that are not yet known. This fills the
   gaps for deceased or long-inactive players (Landa †2022, Bukavshin †2016, etc.)
   who are no longer in the current April-2026 snapshot but appear as opponents in
   older games. **Existing rows are never overwritten** — the current snapshot
   remains the authoritative source for active-player metadata.

2. `rating_history.published_rating`: one row per (fide_id, snapshot period). This
   gives the resolver period-accurate ratings for disambiguation, which is
   dramatically better than comparing current std_rating against an opponent rating
   from five years ago.

Supported input file formats:

- `players_list_foa_YYYY-MM.txt` / `.zip` (current convention)
- `standard_{mmm}{YY}frl.txt` / `.zip` (original FIDE archive format, e.g.
  `standard_feb15frl.zip` → 2015-02-01, `standard_jan26frl.zip` → 2026-01-01)

- `rapid_{mmm}{YY}frl.zip` / `blitz_{mmm}{YY}frl.zip` (seit 06.12.2026): gleiches
  Format, landen in `rapid_blitz_history` (Migration 033), nie in `rating_history`.

ZIP files are streamed without extracting to disk.

Seit Migration 033 (06.12.2026) schreibt der Standard-Import je Periode auch Land,
Inaktiv-Kennzeichen und Titel nach `rating_history`, und der Import der neuesten
Liste führt `players` nach (Elo, Land, Titel, aktiv; wer nicht mehr in der Liste
steht, bekommt std_rating = 0). Ältere Perioden ändern `players` nie.
"""

import argparse
import logging
import re
import sys
from pathlib import Path

import psycopg2
import psycopg2.extras


from core.config import get_database_url
from core.fide_list import (
    detect_columns_from_header,
    open_player_list,
    parse_player_line,
)

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

CURRENT_PATTERN  = re.compile(r"players_list_foa_(\d{4})-(\d{2})\.(?:txt|zip)$", re.IGNORECASE)
FIDE_PATTERN     = re.compile(r"standard_([a-z]{3})(\d{2})frl\.(?:txt|zip)$", re.IGNORECASE)
# New FIDE format since 2026-05: standard_rating_list_may26.zip
FIDE_NEW_PATTERN = re.compile(r"standard_rating_list_([a-z]{3})(\d{2})\.(?:txt|zip)$", re.IGNORECASE)
# Pre-2013 files lack the "standard_" prefix (e.g. sep09frl.zip, aug12frl.zip)
FIDE_OLD_PATTERN = re.compile(r"^([a-z]{3})(\d{2})frl\.(?:txt|zip)$", re.IGNORECASE)
# Rapid-/Blitz-Listen (gleiches Festbreitenformat wie standard_…frl). Bewusst NICHT
# in period_from_filename: das liefert nur Standard-Listen (monthly_update.sh sucht
# damit die Importdatei der Standard-Periode).
FAST_PATTERN     = re.compile(r"^(rapid|blitz)_([a-z]{3})(\d{2})frl\.(?:txt|zip)$", re.IGNORECASE)
FAST_KINDS = ("rapid", "blitz")

# Sicherung beim Nachführen von players: enthält die neueste Liste weniger als
# diesen Anteil der Vorperiode, ist sie vermutlich unvollständig — dann niemanden
# auf "ohne Rating" zurücksetzen (sonst verlören zehntausende ihr Rating).
MIN_LIST_RATIO = 0.9

MONTH_MAP = {
    "jan": "01", "feb": "02", "mar": "03", "apr": "04",
    "may": "05", "jun": "06", "jul": "07", "aug": "08",
    "sep": "09", "oct": "10", "nov": "11", "dec": "12",
}


def period_from_filename(filepath: Path) -> str | None:
    """Extract period (YYYY-MM-01) from filename, supporting all naming conventions."""
    name = filepath.name
    m = CURRENT_PATTERN.search(name)
    if m:
        return f"{m.group(1)}-{m.group(2)}-01"
    m = FIDE_PATTERN.search(name)
    if m:
        month = MONTH_MAP.get(m.group(1).lower())
        if not month:
            return None
        year = 2000 + int(m.group(2))
        return f"{year}-{month}-01"
    m = FIDE_NEW_PATTERN.search(name)
    if m:
        month = MONTH_MAP.get(m.group(1).lower())
        if not month:
            return None
        year = 2000 + int(m.group(2))
        return f"{year}-{month}-01"
    # Pre-2013 files without "standard_" prefix (e.g. sep09frl.zip)
    m = FIDE_OLD_PATTERN.search(name)
    if m:
        month = MONTH_MAP.get(m.group(1).lower())
        if not month:
            return None
        year = 2000 + int(m.group(2))
        return f"{year}-{month}-01"
    return None


def fast_list_from_filename(filepath: Path) -> tuple[str, str] | None:
    """(kind, period) für rapid_/blitz_{mmm}{YY}frl-Dateien, sonst None."""
    m = FAST_PATTERN.search(filepath.name)
    if not m:
        return None
    month = MONTH_MAP.get(m.group(2).lower())
    if not month:
        return None
    return m.group(1).lower(), f"{2000 + int(m.group(3))}-{month}-01"


def find_fast_list_files(data_dir: Path) -> list[tuple[Path, str, str]]:
    """Alle Rapid-/Blitz-Dateien in data_dir als (Pfad, kind, period), nach Periode."""
    results, seen = [], set()
    for f in sorted(list(data_dir.glob("*.txt")) + list(data_dir.glob("*.zip"))):
        hit = fast_list_from_filename(f)
        if not hit or hit in seen:
            continue
        seen.add(hit)
        results.append((f, *hit))
    results.sort(key=lambda x: (x[2], x[1]))
    return results


def find_snapshot_files(data_dir: Path) -> list[tuple[Path, str]]:
    """Find all snapshot files in data_dir and extract their periods."""
    results = []
    seen = set()
    # Sort by period (ascending) via extracted date
    for f in sorted(list(data_dir.glob("*.txt")) + list(data_dir.glob("*.zip"))):
        period = period_from_filename(f)
        if not period or period in seen:
            continue
        seen.add(period)
        results.append((f, period))
    results.sort(key=lambda x: x[1])
    return results


def parse_snapshot(filepath: Path) -> list[dict]:
    """Parse a snapshot file (TXT or ZIP) and return all player dicts."""
    lines = open_player_list(filepath)
    header = next(lines)
    columns = detect_columns_from_header(header)

    players = []
    for line in lines:
        p = parse_player_line(line.rstrip("\n\r"), columns)
        if p:
            players.append(p)
    return players


def insert_new_players(conn, players: list[dict], std_list: bool = True) -> int:
    """INSERT fide_ids that don't exist yet. Returns number of rows actually inserted.

    Uses ON CONFLICT DO NOTHING so existing rows (from the current snapshot) are never
    overwritten. This only adds players whose records have since been removed from
    FIDE's current list.

    std_list=False (Rapid-/Blitz-Liste): die Rating-Spalte ist dort NICHT das
    Standard-Rating, neue Spieler kommen deshalb ohne std_rating hinein.
    """
    if not players:
        return 0

    sql = """
        INSERT INTO players (fide_id, name, federation, title, women_title,
                             sex, birth_year, std_rating, active, updated_at)
        VALUES %s
        ON CONFLICT (fide_id) DO NOTHING
    """
    # We mark these as inactive=True ONLY if the snapshot says so; but since these
    # players don't appear in the current snapshot, they're effectively inactive now.
    # We still preserve the active flag from the historical snapshot for reference.
    rows = [
        (
            p["fide_id"],
            p["name"],
            p["federation"],
            p["title"],
            p["women_title"],
            p["sex"],
            p["birth_year"],
            (p["std_rating"] or None) if std_list else None,
            # Kennzeichen einer Rapid-/Blitz-Liste sagt nichts über Standard
            p["active"] if std_list else True,
        )
        for p in players
    ]

    with conn:
        with conn.cursor() as cur:
            psycopg2.extras.execute_values(
                cur,
                sql,
                rows,
                template="(%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW())",
                page_size=5000,
            )
            inserted = cur.rowcount
    return max(inserted, 0)


def upsert_rating_history(conn, players: list[dict], period: str) -> int:
    """Upsert published_rating, num_games and the per-period list details.

    Land, Inaktiv-Kennzeichen und Titel (Migration 033) gelten genau für diese
    Liste und werden deshalb immer überschrieben. Pre-2013-Listen ohne WTit/Sex
    liefern dort NULL.
    """
    seen: dict[int, tuple] = {}
    for p in players:
        if p["std_rating"]:
            seen[p["fide_id"]] = (
                p["fide_id"],
                period,
                p["std_rating"],
                p.get("std_games"),  # None for pre-2013 snapshots without SGm
                p.get("federation") or None,
                not p["active"],
                p.get("title"),
                p.get("women_title"),
            )
    rows = list(seen.values())
    if not rows:
        return 0

    sql = """
        INSERT INTO rating_history (fide_id, period, published_rating, num_games,
                                    federation, inactive, title, women_title)
        VALUES %s
        ON CONFLICT (fide_id, period)
        DO UPDATE SET
            published_rating = EXCLUDED.published_rating,
            num_games = COALESCE(EXCLUDED.num_games, rating_history.num_games),
            federation = EXCLUDED.federation,
            inactive = EXCLUDED.inactive,
            title = EXCLUDED.title,
            women_title = EXCLUDED.women_title
    """
    with conn:
        with conn.cursor() as cur:
            psycopg2.extras.execute_values(cur, sql, rows, page_size=5000)
    return len(rows)


def period_already_imported(conn, period: str) -> bool:
    """Return True if rating_history already has published_rating rows for this period."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT 1 FROM rating_history WHERE period = %s AND published_rating IS NOT NULL LIMIT 1",
            (period,),
        )
        return cur.fetchone() is not None


def _list_count(cur, table: str, rating_col: str, period) -> int:
    cur.execute(
        f"SELECT count(*) FROM {table} WHERE period = %s AND {rating_col} > 0",
        (period,),
    )
    return cur.fetchone()[0]


def _previous_period(cur, table: str, rating_col: str, period):
    cur.execute(
        f"SELECT max(period) FROM {table} WHERE period < %s AND {rating_col} IS NOT NULL",
        (period,),
    )
    return cur.fetchone()[0]


def _list_looks_complete(cur, table: str, rating_col: str, period) -> bool:
    """Neueste Liste mindestens MIN_LIST_RATIO so gross wie die vorige?"""
    prev = _previous_period(cur, table, rating_col, period)
    if prev is None:
        return True
    now_n = _list_count(cur, table, rating_col, period)
    prev_n = _list_count(cur, table, rating_col, prev)
    if prev_n and now_n < MIN_LIST_RATIO * prev_n:
        logger.warning(
            "  %s %s: nur %d Einträge gegenüber %d in %s — Liste unvollständig? "
            "Niemand wird auf 'ohne Rating' zurückgesetzt.",
            table, period, now_n, prev_n, prev,
        )
        return False
    return True


def sync_players_from_latest(conn, period: str) -> dict:
    """players auf den Stand der neuesten Standard-Liste bringen.

    Für alle in der Liste: std_rating, federation, title, women_title, active.
    Wer nicht (mehr) drinsteht, bekommt std_rating = 0 ("ohne Elo", Konvention
    im ganzen Projekt) — vorher behielt er seinen alten Wert (06.12.2026:
    9.430 Spieler). Land/Titel/aktiv der Nicht-Gelisteten bleiben unverändert.

    Nur wenn 'period' die global neueste importierte Periode ist: ein späterer
    Import einer älteren Lücke darf keinen neueren Stand überschreiben. Das
    Zurücksetzen entfällt, wenn die Liste verdächtig klein ist (MIN_LIST_RATIO).

    Hintergrund std_rating: die FOA-Gesamtliste April 2026 druckt bei ~19k
    Spielern 0, obwohl sie in den Monatslisten ein Rating haben; scrape_groups
    nach Föderation filtern auf players.std_rating.
    """
    result = {"updated": 0, "reset": 0}
    with conn.cursor() as cur:
        cur.execute(
            "SELECT MAX(period) FROM rating_history WHERE published_rating IS NOT NULL"
        )
        global_latest = cur.fetchone()[0]
        if global_latest is None or str(global_latest) != str(period):
            logger.info(
                "  players sync skipped: period=%s is not the global latest (%s) "
                "— an older gap-fill import, leaving players alone",
                period, global_latest,
            )
            return result

    with conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE players p
                SET std_rating  = n.std_rating,
                    federation  = n.federation,
                    title       = n.title,
                    women_title = n.women_title,
                    active      = n.active,
                    updated_at  = NOW()
                FROM (
                    -- details = Zeile mit Listen-Details (Migration 033); ältere
                    -- Zeilen lassen Land/Titel/aktiv unangetastet
                    SELECT pp.fide_id,
                           rh.published_rating AS std_rating,
                           CASE WHEN d THEN rh.federation  ELSE pp.federation  END AS federation,
                           CASE WHEN d THEN rh.title       ELSE pp.title       END AS title,
                           CASE WHEN d THEN rh.women_title ELSE pp.women_title END AS women_title,
                           CASE WHEN d THEN NOT rh.inactive ELSE pp.active    END AS active
                    FROM rating_history rh
                    JOIN players pp ON pp.fide_id = rh.fide_id
                    CROSS JOIN LATERAL (SELECT rh.federation IS NOT NULL
                                           AND rh.inactive IS NOT NULL AS d) dd
                    WHERE rh.period = %s AND rh.published_rating IS NOT NULL
                ) n
                WHERE n.fide_id = p.fide_id
                  AND (p.std_rating, p.federation, p.title, p.women_title, p.active)
                      IS DISTINCT FROM
                      (n.std_rating, n.federation, n.title, n.women_title, n.active)
                """,
                (period,),
            )
            result["updated"] = cur.rowcount
            if _list_looks_complete(cur, "rating_history", "published_rating", period):
                cur.execute(
                    """
                    UPDATE players p
                    SET std_rating = 0, updated_at = NOW()
                    WHERE p.std_rating > 0
                      AND NOT EXISTS (
                          SELECT 1 FROM rating_history rh
                          WHERE rh.fide_id = p.fide_id AND rh.period = %s
                            AND rh.published_rating > 0)
                    """,
                    (period,),
                )
                result["reset"] = cur.rowcount
    return result


def fast_period_imported(conn, kind: str, period: str) -> bool:
    """Gibt es für diese Periode schon Zeilen aus der Rapid- bzw. Blitz-Liste?"""
    assert kind in FAST_KINDS
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT 1 FROM rapid_blitz_history WHERE period = %s "
            f"AND {kind}_rating IS NOT NULL LIMIT 1",
            (period,),
        )
        return cur.fetchone() is not None


def upsert_fast_history(conn, players: list[dict], kind: str, period: str) -> int:
    """Rapid- oder Blitz-Liste nach rapid_blitz_history; die andere Hälfte bleibt."""
    assert kind in FAST_KINDS
    seen: dict[int, tuple] = {}
    for p in players:
        if p["std_rating"]:          # = Rating-Spalte dieser Liste
            seen[p["fide_id"]] = (
                p["fide_id"], period, p.get("federation") or None,
                p["std_rating"], p.get("std_games"), p.get("k_factor"),
                not p["active"],
            )
    rows = list(seen.values())
    if not rows:
        return 0
    sql = f"""
        INSERT INTO rapid_blitz_history (fide_id, period, federation,
            {kind}_rating, {kind}_games, {kind}_k, {kind}_inactive)
        VALUES %s
        ON CONFLICT (fide_id, period) DO UPDATE SET
            federation       = EXCLUDED.federation,
            {kind}_rating    = EXCLUDED.{kind}_rating,
            {kind}_games     = EXCLUDED.{kind}_games,
            {kind}_k         = EXCLUDED.{kind}_k,
            {kind}_inactive  = EXCLUDED.{kind}_inactive
    """
    with conn:
        with conn.cursor() as cur:
            psycopg2.extras.execute_values(cur, sql, rows, page_size=5000)
    return len(rows)


def sync_players_fast_rating(conn, kind: str, period: str) -> dict:
    """players.rapid_rating / blitz_rating auf die neueste Liste; Rest NULL."""
    assert kind in FAST_KINDS
    col = f"{kind}_rating"
    result = {"updated": 0, "reset": 0}
    with conn.cursor() as cur:
        cur.execute(f"SELECT MAX(period) FROM rapid_blitz_history WHERE {col} IS NOT NULL")
        latest = cur.fetchone()[0]
        if latest is None or str(latest) != str(period):
            logger.info("  players.%s sync skipped: %s is not the latest (%s)",
                        col, period, latest)
            return result
    with conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                UPDATE players p SET {col} = h.{col}, updated_at = NOW()
                FROM rapid_blitz_history h
                WHERE h.fide_id = p.fide_id AND h.period = %s AND h.{col} > 0
                  AND p.{col} IS DISTINCT FROM h.{col}
                """,
                (period,),
            )
            result["updated"] = cur.rowcount
            if _list_looks_complete(cur, "rapid_blitz_history", col, period):
                cur.execute(
                    f"""
                    UPDATE players p SET {col} = NULL, updated_at = NOW()
                    WHERE p.{col} IS NOT NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM rapid_blitz_history h
                          WHERE h.fide_id = p.fide_id AND h.period = %s AND h.{col} > 0)
                    """,
                    (period,),
                )
                result["reset"] = cur.rowcount
    return result


def import_fast_snapshot(conn, filepath: Path, kind: str, period: str,
                         force: bool = False) -> None:
    if not force and fast_period_imported(conn, kind, period):
        logger.info("Skipping %s (%s %s already imported — use --force to re-import)",
                    filepath.name, kind, period)
        return
    logger.info("Reading %s (%s, period=%s)...", filepath.name, kind, period)
    players = parse_snapshot(filepath)
    logger.info("  Parsed %d players", len(players))
    inserted = insert_new_players(conn, players, std_list=False)
    logger.info("  players: %d newly inserted (ohne std_rating)", inserted)
    n = upsert_fast_history(conn, players, kind, period)
    logger.info("  rapid_blitz_history: %d %s rows written for period=%s", n, kind, period)
    r = sync_players_fast_rating(conn, kind, period)
    logger.info("  players.%s_rating: %d aktualisiert, %d auf NULL (nicht mehr gelistet)",
                kind, r["updated"], r["reset"])


def backfill_details(conn, filepath: Path, period: str) -> int:
    """Nur Land/inaktiv/Titel einer schon importierten Periode nachtragen.

    Für Perioden, die vor Migration 033 importiert wurden. Ändert weder
    published_rating noch num_games noch players und legt keine Zeilen an —
    sicher auch dann, wenn die DB eine spätere FIDE-Revision der Liste enthält
    als die Datei (Nov. 2026: data/ hält die Originalfassung, die DB die
    Korrektur). Spieler, die in der Datei fehlen, bleiben NULL.
    """
    players = parse_snapshot(filepath)
    rows = [(p["fide_id"], p.get("federation") or None, not p["active"],
             p.get("title"), p.get("women_title"))
            for p in players if p["std_rating"]]
    updated = 0
    with conn:
        with conn.cursor() as cur:
            period_sql = cur.mogrify("%s::date", (period,)).decode()
            sql = f"""
                UPDATE rating_history rh
                SET federation = v.federation, inactive = v.inactive,
                    title = v.title, women_title = v.women_title
                FROM (VALUES %s) AS v(fide_id, federation, inactive, title, women_title)
                WHERE rh.fide_id = v.fide_id AND rh.period = {period_sql}
                  AND (rh.federation, rh.inactive, rh.title, rh.women_title)
                      IS DISTINCT FROM (v.federation, v.inactive, v.title, v.women_title)
            """
            for i in range(0, len(rows), 5000):
                chunk = rows[i:i + 5000]
                psycopg2.extras.execute_values(
                    cur, sql, chunk,
                    template="(%s::integer, %s::char(3), %s::boolean, %s::text, %s::text)",
                    page_size=len(chunk))
                updated += cur.rowcount
    logger.info("  %s: Details für %d Zeilen nachgetragen (period=%s)",
                filepath.name, updated, period)
    return updated


def import_snapshot(conn, filepath: Path, period: str, force: bool = False):
    if not force and period_already_imported(conn, period):
        logger.info("Skipping %s (period=%s already imported — use --force to re-import)",
                    filepath.name, period)
        return

    logger.info("Reading %s (period=%s)...", filepath.name, period)
    players = parse_snapshot(filepath)
    logger.info("  Parsed %d players", len(players))

    inserted = insert_new_players(conn, players)
    logger.info("  players: %d newly inserted (existing rows untouched)", inserted)

    upserted = upsert_rating_history(conn, players, period)
    logger.info("  rating_history: %d rows written for period=%s", upserted, period)

    synced = sync_players_from_latest(conn, period)
    logger.info("  players: %d nachgeführt (Elo/Land/Titel/aktiv), %d auf std_rating=0 "
                "(nicht mehr in der Liste)", synced["updated"], synced["reset"])


def show_validation(conn):
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT fide_id, period, std_rating, published_rating,
                   std_rating - published_rating AS diff
            FROM rating_history
            WHERE std_rating IS NOT NULL AND published_rating IS NOT NULL
              AND std_rating != published_rating
            ORDER BY ABS(std_rating - published_rating) DESC
            LIMIT 20
            """
        )
        rows = cur.fetchall()

    if not rows:
        print("\nValidation: No mismatches between scraped and published ratings.")
        return

    print(f"\nValidation: {len(rows)} mismatches (showing top 20):")
    print(f"{'FIDE ID':>10} {'Period':<12} {'Scraped':>8} {'Published':>10} {'Diff':>6}")
    print("-" * 50)
    for fide_id, period, std, pub, diff in rows:
        print(f"{fide_id:>10} {period!s:<12} {std:>8} {pub:>10} {diff:>+6}")


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    parser = argparse.ArgumentParser(
        description="Import historical FIDE snapshots into players + rating_history"
    )
    parser.add_argument("--file", type=str, help="Import a specific file")
    parser.add_argument("--validate", action="store_true",
                        help="Show scraped-vs-published mismatches")
    parser.add_argument("--force", action="store_true",
                        help="Re-import already-imported periods (default: skip)")
    parser.add_argument("--details-only", action="store_true",
                        help="Nur Land/inaktiv/Titel schon importierter Standard-Perioden "
                             "nachtragen (Migration 033); Ratings/Partien/players bleiben")
    parser.add_argument("--from-period", type=str, default=None,
                        help="Only import snapshots from this period onwards (YYYY-MM-01)")
    args = parser.parse_args()

    conn = psycopg2.connect(
        get_database_url("ingest"),
        options="-c statement_timeout=900000",
    )
    try:
        if args.file and args.details_only:
            period = period_from_filename(Path(args.file))
            if not period:
                logger.error("--details-only braucht eine Standard-Liste: %s", args.file)
                sys.exit(1)
            backfill_details(conn, Path(args.file), period)
            sync_players_from_latest(conn, period)
        elif args.file and fast_list_from_filename(Path(args.file)):
            kind, period = fast_list_from_filename(Path(args.file))
            import_fast_snapshot(conn, Path(args.file), kind, period, force=args.force)
        elif args.file:
            filepath = Path(args.file)
            period = period_from_filename(filepath)
            if not period:
                logger.error("Cannot extract period from filename: %s", filepath.name)
                logger.error(
                    "Expected: players_list_foa_YYYY-MM.{txt,zip}, standard_mmmYYfrl.{txt,zip} "
                    "or rapid_/blitz_mmmYYfrl.{txt,zip}"
                )
                sys.exit(1)
            import_snapshot(conn, filepath, period, force=args.force)
        else:
            snapshots = find_snapshot_files(DATA_DIR)
            if not snapshots and not find_fast_list_files(DATA_DIR):
                logger.info("No snapshot files found in %s", DATA_DIR)
                sys.exit(0)

            if args.from_period:
                snapshots = [(f, p) for f, p in snapshots if p >= args.from_period]
                logger.info("Filtered to %d snapshot files (from %s)", len(snapshots), args.from_period)
            else:
                logger.info("Found %d snapshot files", len(snapshots))

            if args.details_only:
                # Nur echte Standard-Monatslisten: die FOA-Gesamtliste würde für
                # April 2026 sonst die standard_apr26frl verdrängen (gleiche Periode)
                done = set()
                for f in sorted(DATA_DIR.glob("*.zip")) + sorted(DATA_DIR.glob("*.txt")):
                    period = period_from_filename(f)
                    if (not period or period in done or CURRENT_PATTERN.search(f.name)
                            or (args.from_period and period < args.from_period)):
                        continue
                    done.add(period)
                    backfill_details(conn, f, period)
                # players erst jetzt nachführen, wenn die neueste Periode dabei war
                # (sync prüft selbst, ob es die global neueste ist)
                if done:
                    r = sync_players_from_latest(conn, max(done))
                    logger.info("  players: %d nachgeführt, %d auf std_rating=0",
                                r["updated"], r["reset"])
                return

            for filepath, period in snapshots:
                import_snapshot(conn, filepath, period, force=args.force)

            fast = find_fast_list_files(DATA_DIR)
            if args.from_period:
                fast = [x for x in fast if x[2] >= args.from_period]
            for filepath, kind, period in fast:
                import_fast_snapshot(conn, filepath, kind, period, force=args.force)

        if args.validate:
            show_validation(conn)

    finally:
        conn.close()


if __name__ == "__main__":
    main()
