"""用固定版本重建专用演出目录。政策语料与测试真值不写入业务表。"""
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SEEDS = Path(os.getenv("PW_SEED_DIR", ROOT.parent / "datasets/ticketing/v1"))
CATALOG = Path(os.getenv("PW_CATALOG_DB", ROOT / "data/ticketing/catalog.sqlite3"))
TABLES = {
    "programs": "program",
    "stations": "station",
    "sessions": "performance_session",
    "ticket_tiers": "ticket_tier",
}


def instant(value):
    result = datetime.fromisoformat(value)
    if result.utcoffset() != timedelta(hours=8):
        raise ValueError("模拟数据需使用东八区时间")
    return result


def load_seeds(directory=SEEDS):
    def read(name):
        return json.loads((Path(directory) / (name + ".json")).read_text(encoding="utf-8"))

    manifest = read("manifest")
    if manifest["version"] != "v1" or manifest["simulated"] is not True:
        raise ValueError("无法识别模拟数据版本")
    instant(manifest["as_of"])
    data = {key: read(key) for key in (*TABLES, "policies")}
    for key, rows in data.items():
        if len(rows) != manifest["counts"][key]:
            raise ValueError(f"{key} 数量与清单不一致")
    for row in data["sessions"]:
        if instant(row["sale_start_at"]) >= instant(row["start_at"]):
            raise ValueError("开售时间必须早于开演时间")
    for row in data["ticket_tiers"]:
        if type(row["price_fen"]) is not int or row["price_fen"] < 0:
            raise ValueError("票价须为非负整数分")
    programs = {p["program_id"] for p in data["programs"]}
    stations = {s["station_id"]: s["program_id"] for s in data["stations"]}
    chunks = set()
    for policy in data["policies"]:
        pid, sid = policy["program_id"], policy["station_id"]
        scope = "station" if sid else "program" if pid else "platform"
        if (policy["scope_level"] != scope or (pid and pid not in programs)
                or (sid and (not pid or stations.get(sid) != pid))):
            raise ValueError("政策项目与站点不匹配")
        if (not all(policy[k] for k in ("source", "document_id", "chunk_id", "policy_type", "content"))
                or policy["version"] < 1 or policy["chunk_id"] in chunks
                or instant(policy["effective_from"]) >= instant(policy["effective_to"])):
            raise ValueError("政策元数据无效")
        chunks.add(policy["chunk_id"])
    return manifest, data


def initialize(path=CATALOG, directory=SEEDS):
    manifest, data = load_seeds(directory)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA foreign_keys = ON")
        existing = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not existing:
            db.executescript(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))
        elif existing != set(TABLES.values()):
            raise ValueError("仅允许初始化专用演出数据库")
        with db:
            for table in reversed(TABLES.values()):
                db.execute(f"DELETE FROM {table}")
            for key, table in TABLES.items():
                columns = [col[1] for col in db.execute(f"PRAGMA table_info({table})")]
                for row in data[key]:
                    if set(row) != set(columns):
                        raise ValueError(f"{table} 字段不符合定义")
                    values = [json.dumps(row[c], ensure_ascii=False) if c == "aliases" else row[c] for c in columns]
                    db.execute(f"INSERT INTO {table} VALUES ({','.join('?' for _ in columns)})", values)
    return manifest


def open_catalog(path=CATALOG):
    from ticketing.program_service import ProgramService
    from ticketing.repository import ProgramRepository

    path = Path(path).resolve()
    if path.exists():
        manifest, _ = load_seeds()
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables != set(TABLES.values()):
                raise ValueError("演出库缺少必要的表，请核对路径")
    else:
        manifest = initialize(path)
    as_of = instant(manifest["as_of"])
    return ProgramService(ProgramRepository(path), clock=lambda: as_of)


if __name__ == "__main__":
    print(initialize())
