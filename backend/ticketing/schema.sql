PRAGMA foreign_keys = ON;
CREATE TABLE program (
    program_id TEXT PRIMARY KEY, name TEXT NOT NULL, program_type TEXT NOT NULL,
    artist TEXT NOT NULL, aliases TEXT NOT NULL CHECK(json_valid(aliases))
) STRICT;
CREATE TABLE station (
    station_id TEXT PRIMARY KEY, program_id TEXT NOT NULL REFERENCES program,
    city TEXT NOT NULL, station_name TEXT NOT NULL,
    UNIQUE(program_id, city)
) STRICT;
CREATE TABLE performance_session (
    session_id TEXT PRIMARY KEY, station_id TEXT NOT NULL REFERENCES station,
    venue_name TEXT NOT NULL, venue_address TEXT NOT NULL,
    start_at TEXT NOT NULL, sale_start_at TEXT NOT NULL,
    CHECK(julianday(sale_start_at) < julianday(start_at))
) STRICT;
CREATE TABLE ticket_tier (
    tier_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES performance_session,
    tier_name TEXT NOT NULL, price_fen INTEGER NOT NULL CHECK(price_fen >= 0),
    UNIQUE(session_id, tier_name)
) STRICT;
CREATE INDEX station_time ON performance_session(station_id, start_at);
