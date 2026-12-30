import sqlite3
from datetime import date, datetime, timezone

from ticketing.models import QueryResult, Status
from ticketing.repository import ProgramRepository


class ProgramService:
    def __init__(self, repository: ProgramRepository, *, clock=lambda: datetime.now(timezone.utc)):
        self.repo = repository
        self.clock = clock

    @staticmethod
    def _lookup(fetch, *, unique=False):
        try:
            rows = fetch()
        except sqlite3.Error:
            return QueryResult(Status.UNAVAILABLE)
        if not rows:
            return QueryResult(Status.NOT_FOUND)
        status = Status.AMBIGUOUS if unique and len(rows) > 1 else Status.SUCCESS
        return QueryResult(status, rows)

    def search_programs(self, name="", *, artist="", program_type=""):
        filters = (name.strip(), artist.strip(), program_type.strip())
        if not any(filters):
            return QueryResult(Status.MISSING_INFO)
        return self._lookup(lambda: self.repo.search(*filters))

    def get_program(self, program_id):
        if not program_id:
            return QueryResult(Status.MISSING_INFO)
        return self._lookup(lambda: self.repo.program(program_id))

    def browse_programs(self):
        return self._lookup(self.repo.browse_programs)

    def list_stations(self, program_id):
        if not program_id:
            return QueryResult(Status.MISSING_INFO)
        return self._lookup(lambda: self.repo.stations(program_id))

    def list_sessions(self, station_id, on_date: date | None = None):
        if not station_id:
            return QueryResult(Status.MISSING_INFO)
        return self._lookup(lambda: self.repo.sessions(station_id=station_id, day=on_date))

    def city_venues(self, *, city):
        """Complete catalog for address disambiguation only."""
        if not city:
            return QueryResult(Status.MISSING_INFO), 0
        result = self._lookup(lambda: self.repo.sessions(city=city))
        return result, len(result.data)

    def venue_sessions(self, *, venue_name):
        if type(venue_name) is not str or not venue_name.strip():
            return QueryResult(Status.MISSING_INFO)
        return self._lookup(lambda: self.repo.venue_sessions(venue_name))

    def get_session(self, session_id):
        if not session_id:
            return QueryResult(Status.MISSING_INFO)
        return self._lookup(lambda: self.repo.session(session_id), unique=True)

    def list_ticket_tiers(self, session_id):
        if not session_id:
            return QueryResult(Status.MISSING_INFO)
        return self._lookup(lambda: self.repo.tiers(session_id))

    def resolve_program_context(self, *, name="", program_id=None, station_id=None, city="",
                                on_date: date | None = None, price_fen: int | None = None):
        """唯一定位才返回 SUCCESS，缺项目时即使城市只匹配一场也不能推断政策范围。"""
        if not (name.strip() or program_id or station_id or (city.strip() and on_date)):
            return QueryResult(Status.MISSING_INFO)
        if price_fen is not None and (type(price_fen) is not int or not 0 <= price_fen < 2**63):
            return QueryResult(Status.MISSING_INFO)
        result = self._lookup(lambda: self.repo.sessions(
            name=name.strip(), program_id=program_id, station_id=station_id, city=city.strip(),
            day=on_date, price=price_fen), unique=True)
        if result.status == Status.SUCCESS and not (name.strip() or program_id or station_id):
            return QueryResult(Status.MISSING_INFO, result.data)
        return result
