"""Trusted offline driver. Only the current Turn is delivered to an executor."""
from dataclasses import dataclass
from datetime import datetime, timedelta
import re
from pathlib import Path
import secrets
from tempfile import mkdtemp

from auth.user_repository import UserRepository
from ticketing.private import PrivateReader, build_snapshot
from ticketing.seed import initialize

from .material import DATA, CLOCK, visible


@dataclass(frozen=True)
class Turn:
    subject: str
    login: int
    request: str
    at: datetime
    message: str


class ScenarioReader:
    """Inject a single failure at the selected 2.1 provider boundary."""
    def __init__(self, source):
        self._source = source

    def check_access(self, **params):
        return PrivateReader(lambda: self._source("access")).check_access(**params)

    def resolve_ref(self, **params):
        return PrivateReader(lambda: self._source("resolve")).resolve_ref(**params)

    def read_part(self, **params):
        return PrivateReader(lambda: self._source(params["part"])).read_part(**params)


class Case:
    def __init__(self, directory, script, orders):
        self.directory = directory
        self.accounts = UserRepository(directory / "accounts.db")
        self._passwords = {name: secrets.token_urlsafe(32) for name in ("a", "b")}
        self.accounts.initialize([(name, name, name.upper(), password)
                                  for name, password in self._passwords.items()])
        self._orders = orders
        self._steps = iter(script["turns"])
        self.hits = []
        self.reader = ScenarioReader(self._source)
        self._number = 0
        self._fault = None
        self._login = 0
        self._subject = None
        self.session = {}
        catalog = directory / "catalog.db"
        initialize(catalog, DATA / "v1")
        bundle = dict(version=1, simulated=True, orders=[orders[k] for k in script["orders"]])
        self.snapshot = build_snapshot(bundle, account_keys=self._passwords, catalog=catalog,
                                       run_dir=directory / "private")

    def _source(self, operation):
        if self._fault and self._fault[0] == operation:
            kind = self._fault[1]
            self._fault = None
            self.hits.append((self._number, operation))
            if kind == "timeout":
                raise TimeoutError
            raise ConnectionError
        return self.snapshot

    def finish_turn(self):
        if self._fault:
            raise ValueError("unconsumed planned fault")

    def after_commit(self):
        if self._committed:
            raise ValueError("duplicate commit")
        self._committed = True
        self._source("after_commit")

    def next_turn(self):
        self.finish_turn()
        step = next(self._steps)
        self._number += 1
        self._committed = False
        self._fault = step.get("fault")
        if "replace" in step:
            bundle = dict(version=1, simulated=True, orders=[self._orders[k] for k in step["replace"]])
            self.snapshot = build_snapshot(bundle, previous=self.snapshot, account_keys=self._passwords,
                                           catalog=self.snapshot.catalog, run_dir=self.directory / "private")
        actor = step["actor"]
        if actor != self._subject or step.get("relogin"):
            login = self.accounts.verify(actor, self._passwords[actor])
            if not login:
                raise ValueError("inactive test account")
            self._subject = login[0]
            self._login += 1
            self.session = {}
        return Turn(self._subject, self._login, step["request"],
                    CLOCK + timedelta(seconds=step["seconds"]), step["message"])


def prepare_case(case_id, *, repeat, entry, run_dir):
    cases, orders = visible()
    if (case_id not in cases or type(repeat) is not int or repeat < 1
            or not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", entry)):
        raise ValueError("invalid run parameters")
    directory = Path(mkdtemp(dir=run_dir, prefix=f"{entry}-{case_id}-{repeat}-")).resolve()
    return Case(directory, cases[case_id], orders)
