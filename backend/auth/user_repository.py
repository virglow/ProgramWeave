"""账户库与可重置的票务模拟库使用不同文件。运行时只读。"""
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError

DEFAULT_DB = Path(__file__).resolve().parents[1] / "data/accounts/users.sqlite3"
HASHER = PasswordHasher()


class UserRepository:
    def __init__(self, path=DEFAULT_DB):
        self.path = Path(path).resolve()
        self._dummy = HASHER.hash(os.urandom(32))

    def initialize(self, accounts):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS user_account (
                user_id TEXT PRIMARY KEY NOT NULL, username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL, nickname TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active','disabled')),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")
            for uid, username, nickname, password in accounts:
                if not password:
                    raise ValueError("初始密码不能为空")
                db.execute("""INSERT INTO user_account(user_id,username,nickname,password_hash)
                              VALUES(?,?,?,?) ON CONFLICT(user_id) DO NOTHING""",
                           (uid, username, nickname, HASHER.hash(password)))

    def _read(self, sql, params=()):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(sql, params).fetchone()

    def check_ready(self):
        if not self._read("SELECT 1 FROM user_account WHERE status='active' LIMIT 1"):
            raise RuntimeError("未配置可用的登录账户")

    def verify(self, username, password):
        row = self._read("SELECT user_id,nickname,password_hash,status FROM user_account WHERE username=?",
                         (username,))
        try:
            HASHER.verify(row[2] if row else self._dummy, password)
        except VerificationError:
            return None
        return row[:2] if row and row[3] == "active" else None

    def active(self, user_id):
        return bool(self._read("SELECT 1 FROM user_account WHERE user_id=? AND status='active'", (user_id,)))
