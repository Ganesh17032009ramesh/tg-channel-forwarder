"""SQLite storage layer for channels, groups, per-channel routes, and settings."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class ChannelRow:
    chat_id: int
    title: str
    enabled: bool
    route_count: int
    sent_count: int
    failed_count: int


@dataclass(frozen=True)
class GroupRow:
    chat_id: int
    title: str
    channel_count: int


@dataclass(frozen=True)
class RouteRow:
    channel_id: int
    group_id: int
    group_title: str
    enabled: bool
    sent_count: int
    failed_count: int
    last_error: str | None
    last_sent_at: str | None


@dataclass(frozen=True)
class SummaryStats:
    total_channels: int
    enabled_channels: int
    total_groups: int
    total_routes: int
    enabled_routes: int
    total_sent: int
    total_failed: int


class Database:
    """Synchronous SQLite repository (safe for single asyncio event-loop thread)."""

    def __init__(self, path: Path, default_delay_seconds: float = 1.5) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path))
        self._conn.row_factory = sqlite3.Row
        self._default_delay = default_delay_seconds
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS channels (
                chat_id    INTEGER PRIMARY KEY,
                title      TEXT NOT NULL,
                enabled    INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS groups (
                chat_id    INTEGER PRIMARY KEY,
                title      TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS routes (
                channel_id   INTEGER NOT NULL,
                group_id     INTEGER NOT NULL,
                enabled      INTEGER NOT NULL DEFAULT 1,
                sent_count   INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                last_error   TEXT,
                last_sent_at TEXT,
                PRIMARY KEY (channel_id, group_id),
                FOREIGN KEY (channel_id) REFERENCES channels(chat_id) ON DELETE CASCADE,
                FOREIGN KEY (group_id)   REFERENCES groups(chat_id)   ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        self._conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('paused', '0')"
        )
        self._conn.execute(
            "INSERT OR IGNORE INTO settings (key, value) VALUES ('delay_seconds', ?)",
            (str(self._default_delay),),
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------
    def is_paused(self) -> bool:
        row = self._conn.execute(
            "SELECT value FROM settings WHERE key = 'paused'"
        ).fetchone()
        return bool(row and row["value"] == "1")

    def set_paused(self, paused: bool) -> None:
        self._conn.execute(
            "INSERT INTO settings (key, value) VALUES ('paused', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            ("1" if paused else "0",),
        )
        self._conn.commit()

    def get_delay_seconds(self) -> float:
        row = self._conn.execute(
            "SELECT value FROM settings WHERE key = 'delay_seconds'"
        ).fetchone()
        if not row:
            return self._default_delay
        try:
            return max(0.0, float(row["value"]))
        except ValueError:
            return self._default_delay

    def set_delay_seconds(self, seconds: float) -> None:
        safe = max(0.0, min(60.0, float(seconds)))
        self._conn.execute(
            "INSERT INTO settings (key, value) VALUES ('delay_seconds', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (f"{safe:.2f}".rstrip("0").rstrip(".") or "0",),
        )
        self._conn.commit()

    # ------------------------------------------------------------------
    # Channels
    # ------------------------------------------------------------------
    def upsert_channel(self, chat_id: int, title: str) -> bool:
        """Add or update a source channel. Returns True if newly inserted."""
        existing = self._conn.execute(
            "SELECT 1 FROM channels WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        if existing:
            self._conn.execute(
                "UPDATE channels SET title = ? WHERE chat_id = ?", (title, chat_id)
            )
            self._conn.commit()
            return False

        self._conn.execute(
            "INSERT INTO channels (chat_id, title, enabled, created_at) VALUES (?, ?, 1, ?)",
            (chat_id, title, _utc_now_iso()),
        )
        self._conn.commit()
        return True

    def get_channel(self, chat_id: int) -> ChannelRow | None:
        row = self._conn.execute(
            """
            SELECT
                c.chat_id,
                c.title,
                c.enabled,
                COUNT(r.group_id) AS route_count,
                COALESCE(SUM(r.sent_count), 0) AS sent_count,
                COALESCE(SUM(r.failed_count), 0) AS failed_count
            FROM channels c
            LEFT JOIN routes r ON r.channel_id = c.chat_id
            WHERE c.chat_id = ?
            GROUP BY c.chat_id
            """,
            (chat_id,),
        ).fetchone()
        if not row:
            return None
        return ChannelRow(
            chat_id=row["chat_id"],
            title=row["title"],
            enabled=bool(row["enabled"]),
            route_count=row["route_count"],
            sent_count=row["sent_count"],
            failed_count=row["failed_count"],
        )

    def list_channels(self) -> list[ChannelRow]:
        rows = self._conn.execute(
            """
            SELECT
                c.chat_id,
                c.title,
                c.enabled,
                COUNT(r.group_id) AS route_count,
                COALESCE(SUM(r.sent_count), 0) AS sent_count,
                COALESCE(SUM(r.failed_count), 0) AS failed_count
            FROM channels c
            LEFT JOIN routes r ON r.channel_id = c.chat_id
            GROUP BY c.chat_id
            ORDER BY LOWER(c.title), c.chat_id
            """
        ).fetchall()
        return [
            ChannelRow(
                chat_id=r["chat_id"],
                title=r["title"],
                enabled=bool(r["enabled"]),
                route_count=r["route_count"],
                sent_count=r["sent_count"],
                failed_count=r["failed_count"],
            )
            for r in rows
        ]

    def toggle_channel(self, chat_id: int) -> bool | None:
        """Toggle channel enabled flag. Returns new state or None if not found."""
        row = self._conn.execute(
            "SELECT enabled FROM channels WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        if not row:
            return None
        new_state = 0 if row["enabled"] else 1
        self._conn.execute(
            "UPDATE channels SET enabled = ? WHERE chat_id = ?", (new_state, chat_id)
        )
        self._conn.commit()
        return bool(new_state)

    def remove_channel(self, chat_id: int) -> bool:
        cur = self._conn.execute("DELETE FROM channels WHERE chat_id = ?", (chat_id,))
        self._conn.commit()
        return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Groups
    # ------------------------------------------------------------------
    def upsert_group(self, chat_id: int, title: str) -> bool:
        """Add or update a target group. Returns True if newly inserted."""
        existing = self._conn.execute(
            "SELECT 1 FROM groups WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        if existing:
            self._conn.execute(
                "UPDATE groups SET title = ? WHERE chat_id = ?", (title, chat_id)
            )
            self._conn.commit()
            return False

        self._conn.execute(
            "INSERT INTO groups (chat_id, title, created_at) VALUES (?, ?, ?)",
            (chat_id, title, _utc_now_iso()),
        )
        self._conn.commit()
        return True

    def get_group(self, chat_id: int) -> GroupRow | None:
        row = self._conn.execute(
            """
            SELECT g.chat_id, g.title, COUNT(r.channel_id) AS channel_count
            FROM groups g
            LEFT JOIN routes r ON r.group_id = g.chat_id
            WHERE g.chat_id = ?
            GROUP BY g.chat_id
            """,
            (chat_id,),
        ).fetchone()
        if not row:
            return None
        return GroupRow(
            chat_id=row["chat_id"],
            title=row["title"],
            channel_count=row["channel_count"],
        )

    def list_groups(self) -> list[GroupRow]:
        rows = self._conn.execute(
            """
            SELECT g.chat_id, g.title, COUNT(r.channel_id) AS channel_count
            FROM groups g
            LEFT JOIN routes r ON r.group_id = g.chat_id
            GROUP BY g.chat_id
            ORDER BY LOWER(g.title), g.chat_id
            """
        ).fetchall()
        return [
            GroupRow(
                chat_id=r["chat_id"],
                title=r["title"],
                channel_count=r["channel_count"],
            )
            for r in rows
        ]

    def remove_group(self, chat_id: int) -> bool:
        cur = self._conn.execute("DELETE FROM groups WHERE chat_id = ?", (chat_id,))
        self._conn.commit()
        return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Per-channel routes
    # ------------------------------------------------------------------
    def link_route(self, channel_id: int, group_id: int) -> bool:
        """Link a target group to a source channel. Returns True if newly linked."""
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO routes (channel_id, group_id, enabled) VALUES (?, ?, 1)",
            (channel_id, group_id),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def unlink_route(self, channel_id: int, group_id: int) -> bool:
        cur = self._conn.execute(
            "DELETE FROM routes WHERE channel_id = ? AND group_id = ?",
            (channel_id, group_id),
        )
        self._conn.commit()
        return cur.rowcount > 0

    def is_linked(self, channel_id: int, group_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM routes WHERE channel_id = ? AND group_id = ?",
            (channel_id, group_id),
        ).fetchone()
        return bool(row)

    def list_routes_for_channel(self, channel_id: int) -> list[RouteRow]:
        rows = self._conn.execute(
            """
            SELECT
                r.channel_id,
                r.group_id,
                g.title AS group_title,
                r.enabled,
                r.sent_count,
                r.failed_count,
                r.last_error,
                r.last_sent_at
            FROM routes r
            JOIN groups g ON g.chat_id = r.group_id
            WHERE r.channel_id = ?
            ORDER BY LOWER(g.title), r.group_id
            """,
            (channel_id,),
        ).fetchall()
        return [
            RouteRow(
                channel_id=r["channel_id"],
                group_id=r["group_id"],
                group_title=r["group_title"],
                enabled=bool(r["enabled"]),
                sent_count=r["sent_count"],
                failed_count=r["failed_count"],
                last_error=r["last_error"],
                last_sent_at=r["last_sent_at"],
            )
            for r in rows
        ]

    def get_active_targets(self, channel_id: int) -> list[tuple[int, str]]:
        """Return active (group_id, group_title) targets if channel is enabled."""
        rows = self._conn.execute(
            """
            SELECT g.chat_id, g.title
            FROM channels c
            JOIN routes r ON r.channel_id = c.chat_id
            JOIN groups g ON g.chat_id = r.group_id
            WHERE c.chat_id = ? AND c.enabled = 1 AND r.enabled = 1
            ORDER BY LOWER(g.title), g.chat_id
            """,
            (channel_id,),
        ).fetchall()
        return [(r["chat_id"], r["title"]) for r in rows]

    def record_success(self, channel_id: int, group_id: int) -> None:
        self._conn.execute(
            """
            UPDATE routes
            SET sent_count = sent_count + 1,
                last_error = NULL,
                last_sent_at = ?
            WHERE channel_id = ? AND group_id = ?
            """,
            (_utc_now_iso(), channel_id, group_id),
        )
        self._conn.commit()

    def record_failure(self, channel_id: int, group_id: int, error_msg: str) -> None:
        short_error = error_msg[:240]
        self._conn.execute(
            """
            UPDATE routes
            SET failed_count = failed_count + 1,
                last_error = ?
            WHERE channel_id = ? AND group_id = ?
            """,
            (short_error, channel_id, group_id),
        )
        self._conn.commit()

    def seed_routes_if_empty(self, seed_data: list[dict[str, object]]) -> int:
        """Seed channels, groups, and links only when the database has no channels yet."""
        count = self._conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0]
        if count > 0:
            return 0
        seeded = 0
        for item in seed_data:
            ch_id = int(item["channel_id"])  # type: ignore[arg-type]
            ch_title = str(item.get("channel_title") or ch_id)
            self.upsert_channel(ch_id, ch_title)
            for grp in item.get("groups", []):  # type: ignore[union-attr]
                gr_id = int(grp["group_id"])
                gr_title = str(grp.get("group_title") or gr_id)
                self.upsert_group(gr_id, gr_title)
                if self.link_route(ch_id, gr_id):
                    seeded += 1
        return seeded

    def get_summary_stats(self) -> SummaryStats:
        ch_row = self._conn.execute(
            """
            SELECT
                COUNT(*) AS total_channels,
                COALESCE(SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END), 0) AS enabled_channels
            FROM channels
            """
        ).fetchone()
        gr_row = self._conn.execute("SELECT COUNT(*) AS total_groups FROM groups").fetchone()
        rt_row = self._conn.execute(
            """
            SELECT
                COUNT(*) AS total_routes,
                COALESCE(SUM(CASE WHEN enabled = 1 THEN 1 ELSE 0 END), 0) AS enabled_routes,
                COALESCE(SUM(sent_count), 0) AS total_sent,
                COALESCE(SUM(failed_count), 0) AS total_failed
            FROM routes
            """
        ).fetchone()
        return SummaryStats(
            total_channels=ch_row["total_channels"],
            enabled_channels=ch_row["enabled_channels"],
            total_groups=gr_row["total_groups"],
            total_routes=rt_row["total_routes"],
            enabled_routes=rt_row["enabled_routes"],
            total_sent=rt_row["total_sent"],
            total_failed=rt_row["total_failed"],
        )
