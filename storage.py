import sqlite3
from pathlib import Path


STATUS_NEW = "Не обработано"
STATUS_VIEWED = "Просмотрено"
STATUS_PLANNED = "Задача запланирована"
STATUS_DONE = "Обработано"


class Storage:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode = WAL;
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                confirmation TEXT NOT NULL UNIQUE,
                channel_id INTEGER NOT NULL,
                category TEXT NOT NULL,
                description TEXT NOT NULL,
                contact TEXT,
                media_kind TEXT NOT NULL,
                file_id TEXT NOT NULL,
                status TEXT NOT NULL,
                message_id INTEGER,
                published_at INTEGER,
                caption_ready INTEGER NOT NULL DEFAULT 0,
                posting TEXT NOT NULL DEFAULT 'pending',
                UNIQUE (channel_id, message_id)
            );
            CREATE TABLE IF NOT EXISTS reactions (
                request_id INTEGER NOT NULL REFERENCES requests(id),
                actor TEXT NOT NULL,
                eyes INTEGER NOT NULL,
                handshake INTEGER NOT NULL,
                planned INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (request_id, actor)
            );
            CREATE TABLE IF NOT EXISTS request_attachments (
                request_id INTEGER NOT NULL REFERENCES requests(id),
                position INTEGER NOT NULL,
                media_kind TEXT NOT NULL,
                file_id TEXT NOT NULL,
                PRIMARY KEY (request_id, position)
            );
            CREATE TABLE IF NOT EXISTS daily_reports (
                channel_id INTEGER NOT NULL,
                day TEXT NOT NULL,
                state TEXT NOT NULL,
                PRIMARY KEY (channel_id, day)
            );
            CREATE TABLE IF NOT EXISTS critical_alerts (
                operation TEXT NOT NULL,
                scope TEXT NOT NULL,
                recipient INTEGER NOT NULL,
                PRIMARY KEY (operation, scope, recipient)
            );
        """)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            columns = self.db.execute("PRAGMA table_info(requests)")
            if not any(column["name"] == "contact" for column in columns.fetchall()):
                self.db.execute("ALTER TABLE requests ADD COLUMN contact TEXT")
            columns = self.db.execute("PRAGMA table_info(reactions)")
            if not any(column["name"] == "planned" for column in columns.fetchall()):
                self.db.execute("ALTER TABLE reactions ADD COLUMN planned INTEGER NOT NULL DEFAULT 0")
                self.db.execute("UPDATE requests SET status = ? WHERE status = 'В работе'", (STATUS_VIEWED,))

    def reserve_request(self, confirmation, channel_id, category, description, attachments, contact=None):
        media_kind, file_id = attachments[0] if attachments else ("text", "")
        with self.db:
            cursor = self.db.execute(
                """INSERT INTO requests
                   (confirmation, channel_id, category, description, media_kind, file_id, status, contact)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(confirmation) DO NOTHING""",
                (confirmation, channel_id, category, description, media_kind, file_id, STATUS_NEW, contact),
            )
            request = self.find_request(confirmation)
            if cursor.rowcount:
                self.db.executemany(
                    "INSERT INTO request_attachments VALUES (?, ?, ?, ?)",
                    ((request["id"], position, kind, media_id)
                     for position, (kind, media_id) in enumerate(attachments[1:], start=1)),
                )
                return request, True
            retry = self.db.execute(
                "UPDATE requests SET posting = 'pending' WHERE id = ? AND posting = 'failed'",
                (request["id"],),
            )
            return request, bool(retry.rowcount)

    def attachments_for_request(self, request):
        if request["media_kind"] == "text":
            return []
        # The first attachment also covers rows created before album support.
        extra_attachments = self.db.execute(
            "SELECT media_kind, file_id FROM request_attachments WHERE request_id = ? ORDER BY position",
            (request["id"],),
        )
        return [(request["media_kind"], request["file_id"]), *map(tuple, extra_attachments)]

    def find_request(self, confirmation):
        return self.db.execute(
            "SELECT * FROM requests WHERE confirmation = ?", (confirmation,)
        ).fetchone()

    def find_pending_publication(self, channel_id, request_id):
        return self.db.execute(
            "SELECT * FROM requests WHERE channel_id = ? AND id = ? AND posting = 'pending'",
            (channel_id, request_id),
        ).fetchone()

    def fail_request(self, request_id):
        with self.db:
            self.db.execute("UPDATE requests SET posting = 'failed' WHERE id = ?", (request_id,))

    def record_publication(self, request_id, message_id, published_at):
        with self.db:
            self.db.execute(
                """UPDATE requests SET message_id = ?, published_at = ?, posting = 'published'
                   WHERE id = ? AND posting = 'pending'""",
                (message_id, published_at, request_id),
            )

    def unfinished_captions(self, channel_id):
        return self.db.execute(
            """SELECT * FROM requests WHERE channel_id = ?
               AND posting = 'published' AND caption_ready = 0""",
            (channel_id,),
        ).fetchall()

    def finish_caption(self, request_id):
        with self.db:
            self.db.execute("UPDATE requests SET caption_ready = 1 WHERE id = ?", (request_id,))

    def record_reactions(self, channel_id, message_id, actor, eyes, handshake, planned):
        with self.db:
            request = self.db.execute(
                "SELECT id FROM requests WHERE channel_id = ? AND message_id = ?",
                (channel_id, message_id),
            ).fetchone()
            if request is None:
                return
            request_id = request["id"]
            if actor == "total":
                self.db.execute("DELETE FROM reactions WHERE request_id = ?", (request_id,))
            else:
                # A named update carries the current actor's reactions, not a chat total.
                self.db.execute(
                    "DELETE FROM reactions WHERE request_id = ? AND actor = 'total'", (request_id,)
                )
            if eyes or handshake or planned:
                self.db.execute(
                    """INSERT INTO reactions (request_id, actor, eyes, handshake, planned)
                       VALUES (?, ?, ?, ?, ?)
                       ON CONFLICT(request_id, actor) DO UPDATE
                       SET eyes = excluded.eyes, handshake = excluded.handshake, planned = excluded.planned""",
                    (request_id, actor, eyes, handshake, planned),
                )
            else:
                self.db.execute(
                    "DELETE FROM reactions WHERE request_id = ? AND actor = ?", (request_id, actor)
                )
            totals = self.db.execute(
                """SELECT MAX(eyes) AS eyes, MAX(handshake) AS handshake, MAX(planned) AS planned
                   FROM reactions WHERE request_id = ?""",
                (request_id,),
            ).fetchone()
            status = STATUS_NEW
            if totals["handshake"]:
                status = STATUS_DONE
            elif totals["planned"]:
                status = STATUS_PLANNED
            elif totals["eyes"]:
                status = STATUS_VIEWED
            self.db.execute("UPDATE requests SET status = ? WHERE id = ?", (status, request_id))

    def requests_for_period(self, channel_id, start, end, *, include_backlog=False):
        return self.db.execute(
            """SELECT * FROM requests
               WHERE channel_id = ? AND message_id IS NOT NULL AND published_at IS NOT NULL
                 AND ((published_at >= ? AND published_at < ?) OR (? AND status = ?))
               ORDER BY id""",
            (channel_id, start, end, include_backlog, STATUS_NEW),
        ).fetchall()

    def reserve_report(self, channel_id, day):
        with self.db:
            return bool(self.db.execute(
                "INSERT OR IGNORE INTO daily_reports VALUES (?, ?, 'pending')", (channel_id, day)
            ).rowcount)

    def finish_report(self, channel_id, day):
        with self.db:
            self.db.execute(
                "UPDATE daily_reports SET state = 'sent' WHERE channel_id = ? AND day = ?",
                (channel_id, day),
            )

    def claim_critical_alert(self, operation, scope, recipient):
        with self.db:
            return bool(self.db.execute(
                "INSERT OR IGNORE INTO critical_alerts VALUES (?, ?, ?)", (operation, scope, recipient)
            ).rowcount)

    def clear_critical_alert(self, operation, scope):
        with self.db:
            self.db.execute("DELETE FROM critical_alerts WHERE operation = ? AND scope = ?", (operation, scope))
