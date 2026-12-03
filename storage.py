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
                eyes_since INTEGER,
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
                has_reaction INTEGER NOT NULL DEFAULT 0,
                other_reaction INTEGER NOT NULL DEFAULT 0,
                observed_at INTEGER,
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
            CREATE TABLE IF NOT EXISTS discussion_posts (
                channel_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                discussion_id INTEGER NOT NULL,
                discussion_message_id INTEGER NOT NULL,
                PRIMARY KEY (channel_id, message_id, discussion_id)
            );
            CREATE TABLE IF NOT EXISTS request_reminders (
                request_id INTEGER NOT NULL REFERENCES requests(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                attempted_at INTEGER,
                sent_at INTEGER,
                PRIMARY KEY (request_id, kind)
            );
        """)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(requests)")}
            if "contact" not in columns:
                self.db.execute("ALTER TABLE requests ADD COLUMN contact TEXT")
            if "eyes_since" not in columns:
                self.db.execute("ALTER TABLE requests ADD COLUMN eyes_since INTEGER")
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(reactions)")}
            if "planned" not in columns:
                self.db.execute("ALTER TABLE reactions ADD COLUMN planned INTEGER NOT NULL DEFAULT 0")
                self.db.execute("UPDATE requests SET status = ? WHERE status = 'В работе'", (STATUS_VIEWED,))
            if "has_reaction" not in columns:
                self.db.execute("ALTER TABLE reactions ADD COLUMN has_reaction INTEGER NOT NULL DEFAULT 0")
                self.db.execute("UPDATE reactions SET has_reaction = (eyes OR handshake OR planned)")
            if "other_reaction" not in columns:
                self.db.execute("ALTER TABLE reactions ADD COLUMN other_reaction INTEGER NOT NULL DEFAULT 0")
                self.db.execute(
                    "UPDATE reactions SET other_reaction = 1 WHERE has_reaction AND NOT (eyes OR handshake OR planned)"
                )
            if "observed_at" not in columns:
                self.db.execute("ALTER TABLE reactions ADD COLUMN observed_at INTEGER")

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

    def record_reactions(self, channel_id, message_id, actor, eyes, handshake, planned, *,
                         has_reaction=False, other_reaction=False, changed_at=None):
        with self.db:
            request = self.db.execute(
                "SELECT id FROM requests WHERE channel_id = ? AND message_id = ?",
                (channel_id, message_id),
            ).fetchone()
            if request is None:
                return
            request_id = request["id"]
            if changed_at is not None:
                last_seen = self.db.execute(
                    "SELECT MAX(observed_at) FROM reactions WHERE request_id = ? AND actor IN (?, 'total')",
                    (request_id, actor),
                ).fetchone()[0]
                if last_seen is not None and changed_at < last_seen:
                    return
            if actor == "total":
                # The full snapshot replaces older per-user updates, but may be
                # delivered after a more recent change by an individual.
                self.db.execute(
                    """DELETE FROM reactions WHERE request_id = ?
                       AND (? IS NULL OR observed_at IS NULL OR observed_at <= ?)""",
                    (request_id, changed_at, changed_at),
                )
            has_reaction = has_reaction or eyes or handshake or planned or other_reaction
            other_reaction = other_reaction or (has_reaction and not (eyes or handshake or planned))
            if has_reaction or changed_at is not None:
                self.db.execute(
                    """INSERT INTO reactions
                         (request_id, actor, eyes, handshake, planned, has_reaction, other_reaction, observed_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(request_id, actor) DO UPDATE
                       SET eyes = excluded.eyes, handshake = excluded.handshake, planned = excluded.planned,
                           has_reaction = excluded.has_reaction, other_reaction = excluded.other_reaction,
                           observed_at = excluded.observed_at""",
                    (request_id, actor, eyes, handshake, planned, has_reaction, other_reaction, changed_at),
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
            self.db.execute(
                """UPDATE requests SET status = ?,
                   eyes_since = CASE WHEN ? THEN COALESCE(eyes_since, ?) ELSE NULL END WHERE id = ?""",
                (status, bool(totals["eyes"]), changed_at, request_id),
            )

    def record_discussion_post(self, channel_id, message_id, discussion_id, discussion_message_id):
        with self.db:
            self.db.execute(
                """INSERT OR IGNORE INTO discussion_posts
                   (channel_id, message_id, discussion_id, discussion_message_id) VALUES (?, ?, ?, ?)""",
                (channel_id, message_id, discussion_id, discussion_message_id),
            )

    def reply_targets(self, channel_id, discussion_id, kind, request_id=None):
        return self.db.execute(
            """SELECT q.id, q.category, q.message_id, q.published_at, q.eyes_since, q.status,
                      d.discussion_message_id, r.sent_at, r.attempted_at,
                      EXISTS (SELECT 1 FROM reactions x WHERE x.request_id = q.id AND x.has_reaction) AS reacted
               FROM requests q
               JOIN discussion_posts d ON q.channel_id = d.channel_id AND q.message_id = d.message_id
               LEFT JOIN request_reminders r ON r.request_id = q.id AND r.kind = ?
               WHERE q.channel_id = ? AND d.discussion_id = ? AND q.posting = 'published'
                 AND q.published_at IS NOT NULL AND q.status IN (?, ?)
                 AND (? IS NULL OR q.id = ?)
               ORDER BY q.id""",
            (kind, channel_id, discussion_id, STATUS_NEW, STATUS_VIEWED, request_id, request_id),
        ).fetchall()

    def claim_reminder(self, request_id, kind, now, cutoff):
        with self.db:
            return bool(self.db.execute(
                """INSERT INTO request_reminders (request_id, kind, attempted_at) VALUES (?, ?, ?)
                   ON CONFLICT(request_id, kind) DO UPDATE SET attempted_at = excluded.attempted_at
                   WHERE COALESCE(request_reminders.attempted_at, 0) <= ?
                     AND COALESCE(request_reminders.sent_at, 0) <= ?""",
                (request_id, kind, now, cutoff, cutoff),
            ).rowcount)

    def finish_reminder(self, request_id, kind, attempt, sent_at):
        with self.db:
            self.db.execute(
                """UPDATE request_reminders SET attempted_at = NULL, sent_at = COALESCE(?, sent_at)
                   WHERE request_id = ? AND kind = ? AND attempted_at = ?""",
                (sent_at, request_id, kind, attempt),
            )

    def requests_for_period(self, channel_id, start, end):
        return self.db.execute(
            """SELECT * FROM requests
               WHERE channel_id = ? AND message_id IS NOT NULL AND published_at IS NOT NULL
                 AND published_at >= ? AND published_at < ?
               ORDER BY id""",
            (channel_id, start, end),
        ).fetchall()

    def requests_for_report(self, channel_id, end):
        return self.db.execute(
            """SELECT q.*, COALESCE(MAX(r.eyes), 0) AS has_eyes
               FROM requests q LEFT JOIN reactions r ON r.request_id = q.id
               WHERE q.channel_id = ? AND q.message_id IS NOT NULL AND q.published_at IS NOT NULL
                 AND q.status NOT IN (?, ?)
               GROUP BY q.id
               HAVING COALESCE(MAX(r.handshake), 0) = 0 AND COALESCE(MAX(r.planned), 0) = 0
                 AND COALESCE(MAX(r.other_reaction), 0) = 0
                 AND (has_eyes = 1 OR (COALESCE(MAX(r.has_reaction), 0) = 0
                                      AND q.status = ? AND q.published_at < ?))
               ORDER BY q.id""",
            (channel_id, STATUS_PLANNED, STATUS_DONE, STATUS_NEW, end),
        ).fetchall()

    def report_reserved(self, channel_id, day):
        return self.db.execute(
            "SELECT 1 FROM daily_reports WHERE channel_id = ? AND day = ?", (channel_id, day)
        ).fetchone() is not None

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
