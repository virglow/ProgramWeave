"""仅提供公开字段。运行时查询只打开已有的只读 SQLite 文件。"""
import sqlite3
from contextlib import closing
from pathlib import Path

BROWSE_LIMIT = 5


class ProgramRepository:
    def __init__(self, path):
        self.path = Path(path).resolve()

    def _query(self, sql, args):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(sql, args)]

    def search(self, name, artist, kind):
        return self._query("""
            SELECT program_id,name,artist,program_type FROM program p
            WHERE (instr(name, :name) OR EXISTS (
                SELECT 1 FROM json_each(p.aliases) WHERE instr(value, :name)))
              AND instr(artist, :artist) AND (:kind='' OR program_type=:kind)
            ORDER BY program_id""", dict(name=name, artist=artist, kind=kind))

    def program(self, program_id):
        return self._query("SELECT program_id,name,artist,program_type FROM program WHERE program_id=?",
                           (program_id,))

    def browse_programs(self):
        return self._query("""SELECT program_id,name,artist,program_type FROM program
                            ORDER BY program_id LIMIT ?""", (BROWSE_LIMIT,))

    def stations(self, program_id):
        return self._query("""SELECT station_id,program_id,city,station_name FROM station
                            WHERE program_id=? ORDER BY station_id""", (program_id,))

    def tiers(self, session_id):
        return self._query("""SELECT tier_id,session_id,tier_name,price_fen FROM ticket_tier
                            WHERE session_id=? ORDER BY price_fen,tier_id""", (session_id,))

    _SESSION_ROWS = """
            SELECT p.program_id,p.name,p.program_type,p.artist,t.city,t.station_id,t.station_name,
                   s.session_id,s.venue_name,s.venue_address,s.start_at,s.sale_start_at
            FROM performance_session s JOIN station t USING(station_id) JOIN program p USING(program_id)"""

    def venue_sessions(self, name):
        return self._query(self._SESSION_ROWS + """
            WHERE s.venue_name = ? ORDER BY s.start_at,s.session_id""", (name,))

    def session(self, session_id):
        return self._query(self._SESSION_ROWS + " WHERE s.session_id=?", (session_id,))

    def sessions(self, *, station_id=None, program_id=None, name="", city="", day=None, price=None):
        return self._query(self._SESSION_ROWS + """
            WHERE (:station IS NULL OR t.station_id=:station)
              AND (:program IS NULL OR p.program_id=:program)
              AND (instr(p.name, :name) OR EXISTS (
                    SELECT 1 FROM json_each(p.aliases) WHERE instr(value, :name)))
              AND (:city='' OR t.city=:city)
              AND (:day IS NULL OR substr(s.start_at,1,10)=:day)
              AND (:price IS NULL OR EXISTS (
                    SELECT 1 FROM ticket_tier q WHERE q.session_id=s.session_id AND q.price_fen=:price))
            ORDER BY s.start_at,s.session_id""",
            dict(station=station_id, program=program_id, name=name, city=city,
                 day=day.isoformat() if day else None, price=price))
