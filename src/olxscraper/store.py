"""SQLite persistence: seen ads (dedup) and saved watches for monitoring."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

UTC = timezone.utc
from pathlib import Path

from .models import AdFull

SCHEMA = """
CREATE TABLE IF NOT EXISTS ads (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    price_value REAL,
    price_label TEXT,
    city TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    raw TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS watches (
    name TEXT PRIMARY KEY,
    filters_json TEXT NOT NULL,
    max_ads INTEGER NOT NULL DEFAULT 40,
    last_check TEXT,
    created TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        """Release the sqlite connection (called by OlxService.aclose(); idempotent)."""
        self.db.close()

    def upsert_ads(self, ads: list[AdFull]) -> list[AdFull]:
        """Insert or refresh; return only ads seen for the first time."""
        now = _now()
        new: list[AdFull] = []
        with self.db:
            for ad in ads:
                cur = self.db.execute("SELECT id FROM ads WHERE id=?", (ad.id,))
                if cur.fetchone() is None:
                    self.db.execute(
                        "INSERT INTO ads(id,title,url,price_value,price_label,city,"
                        "first_seen,last_seen,raw) VALUES(?,?,?,?,?,?,?,?,?)",
                        (ad.id, ad.title, ad.url, ad.price.value, ad.price.label,
                         ad.location.city, now, now, ad.model_dump_json()),
                    )
                    new.append(ad)
                else:
                    self.db.execute(
                        "UPDATE ads SET title=?, url=?, city=?, last_seen=?, "
                        "price_value=?, price_label=?, raw=? WHERE id=?",
                        (ad.title, ad.url, ad.location.city, now,
                         ad.price.value, ad.price.label, ad.model_dump_json(), ad.id),
                    )
        return new

    # watches -------------------------------------------------------------
    def add_watch(self, name: str, filters: dict, max_ads: int = 40) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO watches(name,filters_json,max_ads,last_check,created)"
                " VALUES(?,?,?,?,?)",
                (name, json.dumps(filters, ensure_ascii=False), max_ads, None, _now()),
            )

    def get_watch(self, name: str) -> dict | None:
        row = self.db.execute("SELECT * FROM watches WHERE name=?", (name,)).fetchone()
        return dict(row) if row else None

    def list_watches(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM watches ORDER BY name")]

    def touch_watch(self, name: str) -> None:
        with self.db:
            self.db.execute("UPDATE watches SET last_check=? WHERE name=?", (_now(), name))
