-- owner: ingest (schreibt, scripts/build_stats_jahr.py) / frontend (liest)
-- Migration 034: vorberechnete Jahres-Übersicht für die öffentliche Seite (06.12.2026)
--
-- Die öffentliche Seite hat wenig Speicher (F-01) und soll nie die 62 Mio Zeilen
-- von rating_history durchsuchen. Ein Lauf je Monat (Monatslauf, nach dem Import)
-- füllt diese Tabellen komplett neu; die Seite liest nur sie.
--
-- stats_jahr        Jahr × Land × Geschlecht × Altersgruppe × 100er-Elo-Band,
--                   nur summierbare Kennzahlen (Zellen frei zusammenfassbar).
-- stats_jahr_stand  je Jahr: welche Liste war Stichtag, woher das Land stammt,
--                   ab wann aktiv/Partien bekannt sind.
-- stats_datenqualitaet  heutiger Stand je Land (players).
-- stats_brueche     von Hand gepflegte Hinweise für Grafiken (Brüche in den Reihen).
--
-- Rückweg: DROP TABLE stats_jahr, stats_jahr_stand, stats_datenqualitaet, stats_brueche;

CREATE TABLE IF NOT EXISTS stats_jahr_stand (
    jahr          SMALLINT PRIMARY KEY,
    stichtag      DATE        NOT NULL,   -- Dezember-Liste, vor 2012 letzte Liste des Jahres
    land_quelle   TEXT        NOT NULL,   -- 'liste' (Land laut Stichtag-Liste) | 'heute' (players.federation)
    mit_aktiv     BOOLEAN     NOT NULL,   -- Spalte aktiv befüllt (Inaktiv-Flag je Periode bekannt)
    mit_partien   BOOLEAN     NOT NULL,   -- num_games im Jahr bekannt (ab 2013)
    berechnet_am  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS stats_jahr (
    jahr           SMALLINT NOT NULL REFERENCES stats_jahr_stand(jahr) ON DELETE CASCADE,
    land           CHAR(3)  NOT NULL,     -- '???' = unbekannt
    geschlecht     CHAR(1)  NOT NULL,     -- 'M' | 'F' | '?'
    -- 0 = bis 7 Jahre, 8 … 19 einzeln, 20/30/…/70 Jahrzehnt, 80 = 80+, NULL = unbekannt
    -- (Geburtsjahr fehlt oder Alter unter 4 bzw. über 100)
    alter_von      SMALLINT,
    elo_band       SMALLINT NOT NULL,     -- Untergrenze des 100er-Bands
    spieler        INTEGER  NOT NULL,     -- in der Stichtag-Liste mit Rating
    aktiv          INTEGER,               -- davon ohne Inaktiv-Flag (NULL: nicht bekannt)
    mit_partien    INTEGER,               -- davon mit ≥ 1 gewerteter Partie im Jahr (NULL vor 2013)
    partien        INTEGER,               -- Σ num_games im Jahr, je Spieler gezählt (NULL vor 2013)
    neu            INTEGER,               -- erstmals in einer Liste in diesem Jahr (NULL im ersten Jahr)
    elo_summe      BIGINT   NOT NULL,     -- Schnitt = elo_summe / spieler
    elo_max        SMALLINT NOT NULL,
    vorjahr_n      INTEGER,               -- standen auch in der Stichtag-Liste des Vorjahres
    vorjahr_delta  BIGINT                 -- Σ (Rating jetzt − Rating Vorjahr) dieser Spieler
);

-- kein PRIMARY KEY: alter_von darf NULL sein; Eindeutigkeit über den Index
CREATE UNIQUE INDEX IF NOT EXISTS stats_jahr_zelle
    ON stats_jahr (jahr, land, geschlecht, COALESCE(alter_von, -1), elo_band);
CREATE INDEX IF NOT EXISTS stats_jahr_land ON stats_jahr (land, jahr);

CREATE TABLE IF NOT EXISTS stats_datenqualitaet (
    land                     CHAR(3) PRIMARY KEY,   -- '???' = unbekannt
    spieler                  INTEGER NOT NULL,      -- alle FIDE-IDs in players
    mit_elo                  INTEGER NOT NULL,      -- std_rating > 0 (Stand neueste Liste)
    mit_elo_ohne_geburtsjahr INTEGER NOT NULL,
    mit_elo_geburtsjahr_unplausibel INTEGER NOT NULL,  -- Alter unter 4 oder über 100
    mit_elo_ohne_geschlecht  INTEGER NOT NULL,
    berechnet_am             TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS stats_brueche (
    id     SERIAL PRIMARY KEY,
    ab     DATE    NOT NULL,
    bis    DATE,                -- NULL = einmaliger Sprung
    land   CHAR(3),             -- NULL = alle Länder
    art    TEXT    NOT NULL,    -- 'register' | 'rating' | 'aktivitaet'
    text   TEXT    NOT NULL
);

-- Startbestand nur in eine leere Tabelle (Migration bleibt wiederholbar)
INSERT INTO stats_brueche (ab, bis, land, art, text)
SELECT * FROM (VALUES
    (DATE '2026-02-01', NULL::date, 'SUI', 'register',
     'Der SSB stellt die nationale Elo ein: rund 1.690 Spieler stehen auf einen Schlag in der FIDE-Liste.'),
    (DATE '2024-03-01', NULL::date, NULL, 'rating',
     'FIDE-Korrektur: Spieler unter 2000 erhalten einmalig +0,4 × (2000 − Rating).'),
    (DATE '2020-03-01', DATE '2021-12-01', NULL, 'aktivitaet',
     'Corona: kaum gewertete Turniere am Brett.')
) AS v(ab, bis, land, art, text)
WHERE NOT EXISTS (SELECT 1 FROM stats_brueche);

-- SELECT für alle Rollen kommt über die Default-Privilegien aus Migration 022;
-- Schreibrechte für neue public-Tabellen nicht, also hier.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fide_ingest') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE
            ON stats_jahr, stats_jahr_stand, stats_datenqualitaet, stats_brueche TO fide_ingest;
        GRANT USAGE, SELECT ON SEQUENCE stats_brueche_id_seq TO fide_ingest;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fide_qc') THEN
        GRANT SELECT ON stats_jahr, stats_jahr_stand, stats_datenqualitaet, stats_brueche TO fide_qc;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fide_reader') THEN
        GRANT SELECT ON stats_jahr, stats_jahr_stand, stats_datenqualitaet, stats_brueche TO fide_reader;
    END IF;
END $$;
