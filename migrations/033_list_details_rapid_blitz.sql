-- owner: ingest
-- Migration 033: Listen vollständig übernehmen (Import-Paket 06.12.2026)
--
-- 1. rating_history: Land, Inaktiv-Kennzeichen und Titel laut Standard-Liste je
--    Periode. Bisher kannte die DB nur das heutige Land (players.federation),
--    Länderwechsel und «in der Liste, aber inaktiv» waren unsichtbar.
--    NULL = Periode vor diesem Paket importiert und (noch) nicht nachgetragen.
--    ADD COLUMN ohne DEFAULT schreibt die 61-Mio-Zeilen-Tabelle nicht um.
--
-- 2. rapid_blitz_history: Rapid- und Blitz-Liste je Periode, bewusst eigene
--    Tabelle. Viele Stellen lesen «Zeile in rating_history» als «steht in der
--    Standard-Liste» (Datenprüfung, Listen-Gruppen, Frontend); ~205k Spieler
--    haben nur Rapid/Blitz und dürfen sich dort nicht untermischen.
--
-- 3. players.rapid_rating / blitz_rating: aktueller Stand aus der neuesten
--    Rapid-/Blitz-Liste; NULL = steht dort nicht.
--
-- Rückweg: DROP TABLE rapid_blitz_history; ALTER TABLE rating_history DROP COLUMN
-- federation, DROP COLUMN inactive, DROP COLUMN title, DROP COLUMN women_title;
-- ALTER TABLE players DROP COLUMN rapid_rating, DROP COLUMN blitz_rating.

ALTER TABLE rating_history
    ADD COLUMN IF NOT EXISTS federation  CHAR(3),
    ADD COLUMN IF NOT EXISTS inactive    BOOLEAN,
    ADD COLUMN IF NOT EXISTS title       TEXT,
    ADD COLUMN IF NOT EXISTS women_title TEXT;

CREATE TABLE IF NOT EXISTS rapid_blitz_history (
    fide_id         INTEGER NOT NULL REFERENCES players(fide_id),
    period          DATE    NOT NULL,
    federation      CHAR(3),
    rapid_rating    INTEGER,
    rapid_games     SMALLINT,
    rapid_k         SMALLINT,
    rapid_inactive  BOOLEAN,
    blitz_rating    INTEGER,
    blitz_games     SMALLINT,
    blitz_k         SMALLINT,
    blitz_inactive  BOOLEAN,
    PRIMARY KEY (fide_id, period)
);

CREATE INDEX IF NOT EXISTS idx_rapid_blitz_history_period
    ON rapid_blitz_history (period);

ALTER TABLE players
    ADD COLUMN IF NOT EXISTS rapid_rating INTEGER,
    ADD COLUMN IF NOT EXISTS blitz_rating INTEGER;

-- SELECT für alle Rollen kommt über die Default-Privilegien aus Migration 022;
-- Schreibrechte für neue public-Tabellen nicht, also hier.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fide_ingest') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON rapid_blitz_history TO fide_ingest;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fide_qc') THEN
        GRANT SELECT ON rapid_blitz_history TO fide_qc;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fide_reader') THEN
        GRANT SELECT ON rapid_blitz_history TO fide_reader;
    END IF;
END $$;
