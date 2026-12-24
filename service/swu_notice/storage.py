import json
import re
import sqlite3
import unicodedata
from contextlib import contextmanager
from datetime import timedelta
from hashlib import sha256
from urllib.parse import urlsplit

from .audience import normalize_audience_profile
from .config import now
from .fetcher import STATIC_NAV_TITLES, is_noise_title, is_truncated_title, prefer_full_title

PUBLIC, CAMPUS_ONLY, PRIVATE_ONLY = VISIBILITIES = ('public', 'campus_only', 'private_only')
PRIVATE_IM_TYPES = ('dingtalk', 'feishu')
PRIVATE_IM_PREFIXES = tuple(f'{kind}:' for kind in PRIVATE_IM_TYPES)
PRIVATE_IM_SQL = ', '.join('?' for _ in PRIVATE_IM_TYPES)
VISIBILITY_COLUMN = "visibility TEXT NOT NULL CHECK (visibility IN ('public', 'campus_only', 'private_only'))"

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS notices (
    id TEXT PRIMARY KEY, source_id TEXT NOT NULL, source_name TEXT NOT NULL,
    source_type TEXT NOT NULL, college TEXT, title TEXT NOT NULL, url TEXT UNIQUE NOT NULL,
    public_url TEXT, published_at TEXT, fetched_at TEXT NOT NULL, {VISIBILITY_COLUMN},
    detail_pending INTEGER NOT NULL, body_text TEXT, is_notice INTEGER NOT NULL,
    relevance_score INTEGER NOT NULL, audience TEXT, category TEXT,
    notice_kind TEXT NOT NULL DEFAULT 'upcoming',
    deadline TEXT, event_date TEXT, audience_profile TEXT, summary TEXT,
    summary_source TEXT NOT NULL DEFAULT '',
    ai_reason TEXT, title_fingerprint TEXT NOT NULL, notified_mode TEXT NOT NULL, notified_at TEXT
);
CREATE INDEX IF NOT EXISTS notices_publish ON notices(is_notice, published_at);
CREATE INDEX IF NOT EXISTS notices_mail ON notices(notified_mode, is_notice, relevance_score);
CREATE INDEX IF NOT EXISTS notices_fingerprint ON notices(title_fingerprint, notified_at);
CREATE TABLE IF NOT EXISTS mail_log (
    id INTEGER PRIMARY KEY, kind TEXT NOT NULL, dedupe_key TEXT UNIQUE NOT NULL,
    subject TEXT NOT NULL, status TEXT NOT NULL, error TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_state (
    source_id TEXT PRIMARY KEY, last_ok_at TEXT, last_error TEXT,
    fail_count INTEGER NOT NULL DEFAULT 0, initialized INTEGER NOT NULL DEFAULT 0,
    last_cursor_ts TEXT
);
CREATE TABLE IF NOT EXISTS alert_cooldown (alert_key TEXT PRIMARY KEY, last_sent_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS digest_slots (slot TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS competition_state (
    competition_id TEXT PRIMARY KEY,
    content_hash TEXT,
    registration_deadline TEXT,
    competition_date TEXT,
    season_label TEXT,
    source_url TEXT,
    summary_note TEXT,
    confidence TEXT NOT NULL DEFAULT 'catalog_fallback',
    fetched_at TEXT,
    last_ok_at TEXT,
    last_error TEXT,
    fail_count INTEGER NOT NULL DEFAULT 0,
    initialized INTEGER NOT NULL DEFAULT 0
);
"""

UPSERT_NOTICE = """
INSERT INTO notices (id, source_id, source_name, source_type, college, title, url, public_url,
    published_at, fetched_at, visibility, detail_pending, body_text, is_notice, relevance_score,
    audience, category, notice_kind, deadline, event_date, audience_profile, summary, summary_source,
    ai_reason, title_fingerprint, notified_mode)
VALUES (:id, :source_id, :source_name, :source_type, :college, :title, :url, :public_url,
    :published_at, :fetched_at, :visibility, :detail_pending, :body_text, :is_notice, :relevance_score,
    :audience, :category, :notice_kind, :deadline, :event_date, :audience_profile, :summary, :summary_source,
    :ai_reason, :title_fingerprint, :notified_mode)
ON CONFLICT(id) DO UPDATE SET
    title = excluded.title,
    title_fingerprint = excluded.title_fingerprint,
    public_url = coalesce(excluded.public_url, notices.public_url),
    detail_pending = excluded.detail_pending, body_text = excluded.body_text,
    published_at = coalesce(excluded.published_at, notices.published_at),
    is_notice = excluded.is_notice, relevance_score = excluded.relevance_score,
    audience = excluded.audience, category = excluded.category,
    notice_kind = excluded.notice_kind,
    deadline = excluded.deadline, summary = excluded.summary,
    event_date = CASE WHEN notices.visibility = 'public' THEN excluded.event_date END,
    audience_profile = CASE WHEN notices.visibility = 'public' THEN excluded.audience_profile END,
    summary_source = excluded.summary_source, ai_reason = excluded.ai_reason
WHERE notices.detail_pending AND NOT excluded.detail_pending
"""


def title_fingerprint(title):
    normalized = unicodedata.normalize("NFKC", title).casefold()
    return re.sub(r"[\W_]+", "", normalized) or normalized.strip()


def canonical_url(url):
    parts = urlsplit((url or "").strip())
    path = re.sub(r";jsessionid=[^/;?#]*", "", parts.path, flags=re.I)
    return parts._replace(scheme=parts.scheme.lower(), netloc=parts.netloc.lower(), path=path, fragment="").geturl()


def visibility_level(item):
    visibility = item.get('visibility', PUBLIC)
    if (is_private_im(item.get('type'), item.get('url') or '') or item.get('source_type') in PRIVATE_IM_TYPES
            or visibility not in VISIBILITIES):
        return PRIVATE_ONLY
    if visibility == PUBLIC and item.get('campus_only'):
        return CAMPUS_ONLY
    return visibility


def is_private_im(source_type, url):
    return source_type in PRIVATE_IM_TYPES or url.lower().startswith(PRIVATE_IM_PREFIXES)


def public_schedule_fields(result, *, confirmed_public):
    if not confirmed_public:
        return None, None
    event_date = result.get('event_date') if result.get('notice_kind') != 'report' else None
    profile = normalize_audience_profile(result.get('audience_profile'))
    return event_date, json.dumps(profile, separators=(',', ':')) if profile is not None else None


class Storage:
    def __init__(self, data_dir):
        data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = data_dir / "swu_notice.db"
        self.path.touch(mode=0o600, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
        with self.connect(write=True) as db:
            columns = {row['name'] for row in db.execute('PRAGMA table_info(notices)')}
            if 'visibility' not in columns:
                db.execute(f"ALTER TABLE notices ADD COLUMN {VISIBILITY_COLUMN} DEFAULT 'public'")
                db.execute(f"""UPDATE notices SET visibility = CASE
                    WHEN source_type IN ({PRIVATE_IM_SQL}) OR url LIKE ? OR url LIKE ? THEN 'private_only'
                    WHEN campus_only THEN 'campus_only' ELSE 'public' END""",
                           (*PRIVATE_IM_TYPES, *(prefix + '%' for prefix in PRIVATE_IM_PREFIXES)))
                db.execute('ALTER TABLE notices DROP COLUMN campus_only')
            if 'summary_source' not in columns:
                db.execute("ALTER TABLE notices ADD COLUMN summary_source TEXT NOT NULL DEFAULT ''")
                db.execute("""UPDATE notices SET summary_source = CASE
                    WHEN coalesce(summary, '') = '' THEN ''
                    WHEN ai_reason = '关键词规则' OR coalesce(ai_reason, '') = '' THEN 'rule'
                    ELSE 'ai' END""")
            if 'notice_kind' not in columns:
                db.execute("ALTER TABLE notices ADD COLUMN notice_kind TEXT NOT NULL DEFAULT 'upcoming'")
            for name in ('event_date', 'audience_profile'):
                if name not in columns:
                    db.execute(f'ALTER TABLE notices ADD COLUMN {name} TEXT')
            if 'last_cursor_ts' not in {row['name'] for row in db.execute('PRAGMA table_info(source_state)')}:
                db.execute('ALTER TABLE source_state ADD COLUMN last_cursor_ts TEXT')
            comp_cols = {row['name'] for row in db.execute('PRAGMA table_info(competition_state)')}
            if comp_cols and 'initialized' not in comp_cols:
                db.execute('ALTER TABLE competition_state ADD COLUMN initialized INTEGER NOT NULL DEFAULT 0')

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.path, timeout=45)
        db.row_factory = sqlite3.Row
        try:
            if write:
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    def known_urls(self):
        with self.connect() as db:
            return {row['url']: row['visibility'] != PUBLIC for row in
                    db.execute("SELECT url, visibility FROM notices WHERE NOT detail_pending")}

    def last_cursor(self, source_id):
        with self.connect() as db:
            state = db.execute('SELECT last_cursor_ts FROM source_state WHERE source_id = ?', (source_id,)).fetchone()
            return state['last_cursor_ts'] if state else None

    def digest_sent(self, slot):
        with self.connect() as db:
            return db.execute('SELECT 1 FROM digest_slots WHERE slot = ?', (slot,)).fetchone() is not None

    def record_source(self, source, records, error=None, *, cursor=None, stream=False):
        stamp = now().isoformat(timespec="seconds")
        source_visibility = visibility_level(source)
        with self.connect(write=True) as db:
            state = db.execute("SELECT initialized, last_cursor_ts FROM source_state WHERE source_id = ?",
                               (source['id'],)).fetchone()
            initialized = state and state['last_cursor_ts' if cursor is not None else 'initialized']
            notified_mode = 'none' if stream or initialized else 'baseline'
            for record in records:
                url = canonical_url(record['url'])
                key = sha256(url.encode()).hexdigest()
                visibility = max((source_visibility, visibility_level(record)), key=VISIBILITIES.index)
                if visibility != PUBLIC:
                    db.execute("""UPDATE notices SET visibility = ?, public_url = coalesce(?, public_url),
                                      event_date = NULL, audience_profile = NULL
                                  WHERE id = ? AND visibility <> 'private_only'""",
                               (visibility, record.get('public_url'), key))
                existing = db.execute(
                    "SELECT title, published_at FROM notices WHERE id = ? AND visibility <> 'private_only'",
                    (key,),
                ).fetchone()
                better_title = (
                    prefer_full_title(existing['title'], record.get('title'))
                    if existing else (record.get('title') or '').strip()
                )
                if existing:
                    if better_title and better_title != existing['title']:
                        db.execute(
                            "UPDATE notices SET title = ?, title_fingerprint = ? "
                            "WHERE id = ? AND visibility <> 'private_only'",
                            (better_title, title_fingerprint(better_title), key),
                        )
                    # A list refresh can repair a missing or impossible date. Never
                    # replace a plausible detail-page date with lower-quality list data.
                    original = (existing['published_at'] or '')[:10]
                    candidate = record.get('published_at')
                    today = stamp[:10]
                    if candidate and (not original or original > today) and candidate[:10] <= today:
                        db.execute(
                            "UPDATE notices SET published_at = ? WHERE id = ? AND visibility <> 'private_only'",
                            (candidate, key),
                        )
                if 'is_notice' not in record:
                    continue
                conversation = record.get('conversation_name') if source['type'] in PRIVATE_IM_TYPES else None
                account_name = record.get('account_name') if source['type'] == 'wechat' else None
                upsert_title = better_title or record['title']
                detail_pending = bool(record.get('detail_pending'))
                event_date, audience_profile = public_schedule_fields(
                    record, confirmed_public=visibility == PUBLIC and not detail_pending,
                )
                db.execute(UPSERT_NOTICE, {
                    **record, 'id': key, 'url': url, 'public_url': record.get('public_url'),
                    'source_id': source['id'], 'source_name': conversation or account_name or source['name'],
                    'source_type': source['type'],
                    'college': record.get('college') or source.get('college'),
                    'title': upsert_title,
                    'published_at': record.get('published_at'),
                    'fetched_at': stamp, 'body_text': record.get('body_text', '')[:3000],
                    'visibility': visibility, 'detail_pending': detail_pending,
                    'event_date': event_date, 'audience_profile': audience_profile,
                    'notice_kind': record.get('notice_kind') or 'upcoming',
                    'summary_source': record.get('summary_source', ''),
                    'title_fingerprint': title_fingerprint(upsert_title),
                    'notified_mode': notified_mode,
                })
            if error:
                db.execute("""INSERT INTO source_state (source_id, last_error, fail_count) VALUES (?, ?, 1)
                              ON CONFLICT(source_id) DO UPDATE SET last_error = excluded.last_error,
                              fail_count = source_state.fail_count + 1""", (source['id'], error))
            elif not stream:
                db.execute("""INSERT INTO source_state (source_id, last_ok_at, initialized, last_cursor_ts) VALUES (?, ?, ?, ?)
                              ON CONFLICT(source_id) DO UPDATE SET last_ok_at = excluded.last_ok_at,
                              last_error = NULL, fail_count = 0,
                              initialized = max(source_state.initialized, excluded.initialized),
                              last_cursor_ts = coalesce(max(source_state.last_cursor_ts, excluded.last_cursor_ts),
                                                        excluded.last_cursor_ts, source_state.last_cursor_ts)""",
                           (source['id'], stamp, bool(records) or cursor is not None, cursor))

    def public_snapshot(self, db, days=180, limit=2000, *, private_sources=()):
        cutoff = (now().date() - timedelta(days=days - 1)).isoformat()
        excluded = ','.join('?' for _ in private_sources)
        rows = [dict(row) for row in db.execute(f"""
            SELECT * FROM notices WHERE is_notice AND visibility IN ('public', 'campus_only')
            AND source_type NOT IN ({PRIVATE_IM_SQL}) AND url NOT LIKE ? AND url NOT LIKE ?
            AND source_id NOT IN ({excluded})
            AND coalesce(published_at, substr(fetched_at, 1, 10)) >= ?
            ORDER BY (published_at IS NULL) ASC, coalesce(published_at, substr(fetched_at, 1, 10)) DESC, id LIMIT ?
        """, (*PRIVATE_IM_TYPES, *(prefix + '%' for prefix in PRIVATE_IM_PREFIXES), *private_sources, cutoff, limit))]
        sources = {row['source_id']: row['last_ok_at'] for row in db.execute("SELECT * FROM source_state")}
        return rows, sources

    def competition_notice_snapshot(self, db, days=365, limit=5000, *, private_sources=()):
        """Return recent public and campus_only notices for competition matching, excluding private sources."""
        cutoff = (now().date() - timedelta(days=days - 1)).isoformat()
        excluded = ','.join('?' for _ in private_sources)
        private_clause = f"AND source_id NOT IN ({excluded})" if private_sources else ""
        return [dict(row) for row in db.execute(f"""
            SELECT * FROM notices WHERE is_notice = 1 AND visibility IN ('public', 'campus_only')
            AND source_type NOT IN ({PRIVATE_IM_SQL}) AND url NOT LIKE ? AND url NOT LIKE ?
            {private_clause}
            AND coalesce(published_at, substr(fetched_at, 1, 10)) >= ?
            ORDER BY (published_at IS NULL) ASC, coalesce(published_at, substr(fetched_at, 1, 10)) DESC, id LIMIT ?
        """, (*PRIVATE_IM_TYPES, *(prefix + '%' for prefix in PRIVATE_IM_PREFIXES), *private_sources, cutoff, limit))]

    def competition_states(self, db=None):
        """Return all persisted competition schedule states keyed by competition_id."""
        if db is not None:
            return {row['competition_id']: dict(row) for row in db.execute("SELECT * FROM competition_state")}
        with self.connect() as conn:
            return {row['competition_id']: dict(row) for row in conn.execute("SELECT * FROM competition_state")}

    def upsert_competition_state(
        self,
        competition_id,
        *,
        content_hash=None,
        registration_deadline=None,
        competition_date=None,
        season_label=None,
        source_url=None,
        summary_note=None,
        confidence='catalog_fallback',
        fetched_at=None,
        last_ok_at=None,
        last_error=None,
        initialized=None,
        record_baseline_mail=False,
        db=None,
    ):
        """Upsert competition schedule state, preserving last known good dates on errors."""
        stamp = fetched_at or now().isoformat(timespec='seconds')

        def _apply(conn):
            existing = conn.execute(
                "SELECT * FROM competition_state WHERE competition_id = ?",
                (competition_id,),
            ).fetchone()
            if last_error is not None:
                conn.execute("""
                    INSERT INTO competition_state (competition_id, fetched_at, last_error, fail_count)
                    VALUES (?, ?, ?, 1)
                    ON CONFLICT(competition_id) DO UPDATE SET
                        fetched_at = excluded.fetched_at,
                        last_error = excluded.last_error,
                        fail_count = competition_state.fail_count + 1
                """, (competition_id, stamp, str(last_error)[:500]))
                return
            was_initialized = bool(existing and existing['initialized'])
            next_initialized = int(bool(initialized)) if initialized is not None else 1
            ok_stamp = last_ok_at or stamp
            conn.execute("""
                INSERT INTO competition_state (
                    competition_id, content_hash, registration_deadline, competition_date,
                    season_label, source_url, summary_note, confidence,
                    fetched_at, last_ok_at, last_error, fail_count, initialized
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?)
                ON CONFLICT(competition_id) DO UPDATE SET
                    content_hash = excluded.content_hash,
                    registration_deadline = excluded.registration_deadline,
                    competition_date = excluded.competition_date,
                    season_label = excluded.season_label,
                    source_url = excluded.source_url,
                    summary_note = excluded.summary_note,
                    confidence = excluded.confidence,
                    fetched_at = excluded.fetched_at,
                    last_ok_at = excluded.last_ok_at,
                    last_error = NULL,
                    fail_count = 0,
                    initialized = max(competition_state.initialized, excluded.initialized)
            """, (
                competition_id, content_hash, registration_deadline, competition_date,
                season_label, source_url, summary_note, confidence or 'catalog_fallback',
                stamp, ok_stamp, next_initialized,
            ))
            if record_baseline_mail and not was_initialized and next_initialized == 1 and registration_deadline:
                created = now().isoformat(timespec='microseconds')
                for prefix in ('comp-new', 'comp-digest'):
                    conn.execute("""
                        INSERT OR IGNORE INTO mail_log (kind, dedupe_key, subject, status, error, created_at)
                        VALUES ('competition', ?, 'baseline', 'baseline', NULL, ?)
                    """, (f'{prefix}:{competition_id}:{registration_deadline}', created))

        if db is not None:
            _apply(db)
            return
        with self.connect(write=True) as conn:
            _apply(conn)

    def pending_ai_summaries(self, limit=100, days=30):
        """Return recent public notices lacking an AI-generated summary, prioritizing upcoming deadlines."""
        if limit <= 0:
            return []
        today_date = now().date()
        today = today_date.isoformat()
        soon = (today_date + timedelta(days=14)).isoformat()
        cutoff = (today_date - timedelta(days=days - 1)).isoformat()
        with self.connect() as db:
            rows = db.execute(f"""
                SELECT id, title, body_text, published_at, source_id, source_name, source_type, college
                FROM notices
                WHERE visibility = 'public' AND detail_pending = 0 AND is_notice = 1
                  AND source_type NOT IN ({PRIVATE_IM_SQL})
                  AND summary_source <> 'ai' AND coalesce(body_text, '') <> ''
                  AND coalesce(ai_reason, '') <> '招采预筛'
                  AND (
                      coalesce(published_at, substr(fetched_at, 1, 10)) >= ?
                      OR (deadline IS NOT NULL AND substr(deadline, 1, 10) >= ?)
                  )
                ORDER BY
                    CASE
                        WHEN deadline IS NOT NULL AND substr(deadline, 1, 10) BETWEEN ? AND ? THEN 0
                        WHEN deadline IS NOT NULL AND substr(deadline, 1, 10) > ? THEN 1
                        WHEN coalesce(notice_kind, 'upcoming') <> 'report' THEN 2
                        ELSE 3
                    END ASC,
                    CASE
                        WHEN deadline IS NOT NULL AND substr(deadline, 1, 10) >= ? THEN deadline
                        ELSE '9999-12-31'
                    END ASC,
                    (published_at IS NULL) ASC,
                    coalesce(published_at, substr(fetched_at, 1, 10)) DESC,
                    id
                LIMIT ?
            """, (*PRIVATE_IM_TYPES, cutoff, today, today, soon, soon, today, limit)).fetchall()
        return [dict(row) for row in rows]

    def update_ai_analysis(self, notice_id, result):
        """Persist updated AI analysis fields for a public notice only."""
        event_date, audience_profile = public_schedule_fields(result, confirmed_public=True)
        with self.connect(write=True) as db:
            db.execute("""
                UPDATE notices
                SET is_notice = ?, relevance_score = ?, audience = ?, category = ?,
                    notice_kind = ?, deadline = ?, summary = ?, ai_reason = ?, summary_source = ?,
                    event_date = CASE WHEN NOT detail_pending THEN ? END,
                    audience_profile = CASE WHEN NOT detail_pending THEN ? END
                WHERE id = ? AND visibility = 'public'
            """, (
                bool(result['is_notice']), result['relevance_score'], result.get('audience', ''),
                result.get('category', '其他'), result.get('notice_kind', 'upcoming'),
                result.get('deadline'), result.get('summary', ''),
                result.get('ai_reason', ''), result.get('summary_source', ''),
                event_date, audience_profile, notice_id,
            ))

    def reclassify_public_rows(self, classifier, source_configs=None):
        """Reclassify non-AI public notices using classifier(record, source) in one write transaction."""
        category_counts = {}
        kind_counts = {}
        updates = []
        source_configs = source_configs or {}
        with self.connect(write=True) as db:
            rows = db.execute("""
                SELECT id, source_id, source_name, source_type, college, title, published_at,
                       body_text, detail_pending, visibility
                FROM notices
                WHERE visibility = 'public' AND is_notice = 1 AND coalesce(summary_source, '') <> 'ai'
            """).fetchall()
            for row in rows:
                source = {
                    **source_configs.get(row['source_id'], {}),
                    'id': row['source_id'],
                    'name': row['source_name'],
                    'type': row['source_type'],
                    'college': row['college'],
                    'visibility': row['visibility'],
                }
                record = {
                    'id': row['id'],
                    'title': row['title'],
                    'body_text': row['body_text'] or '',
                    'published_at': row['published_at'],
                    'visibility': row['visibility'],
                    'detail_pending': bool(row['detail_pending']),
                }
                result = classifier(record, source)
                category = result.get('category', '其他')
                notice_kind = result.get('notice_kind', 'upcoming')
                category_counts[category] = category_counts.get(category, 0) + 1
                kind_counts[notice_kind] = kind_counts.get(notice_kind, 0) + 1
                updates.append((
                    category,
                    notice_kind,
                    result.get('deadline'),
                    result.get('summary', ''),
                    result.get('summary_source', ''),
                    result['relevance_score'],
                    result.get('audience', ''),
                    *public_schedule_fields(result, confirmed_public=not row['detail_pending']),
                    row['id'],
                ))
            db.executemany("""
                UPDATE notices
                SET category = ?, notice_kind = ?, deadline = ?, summary = ?,
                    summary_source = ?, relevance_score = ?, audience = ?,
                    event_date = ?, audience_profile = ?
                WHERE id = ? AND visibility = 'public'
            """, updates)
        return len(updates), category_counts, kind_counts

    def corrupted_title_rows(self):
        """Return active public/campus_only rows whose title is noise, truncated, or an undated static nav label."""
        with self.connect() as db:
            rows = db.execute("""
                SELECT id, source_id, url, title, published_at, visibility
                FROM notices
                WHERE is_notice = 1 AND visibility IN ('public', 'campus_only')
            """).fetchall()
        return [
            dict(row) for row in rows
            if is_noise_title(row['title'])
            or is_truncated_title(row['title'])
            or (not row['published_at'] and (row['title'] or '').strip() in STATIC_NAV_TITLES)
        ]

    def active_link_rows(self):
        """Return active public/campus_only web notice rows eligible for dead-link pruning."""
        with self.connect() as db:
            rows = db.execute(f"""
                SELECT id, source_id, url, visibility
                FROM notices
                WHERE is_notice = 1 AND visibility IN ('public', 'campus_only')
                  AND source_type NOT IN ({PRIVATE_IM_SQL}, 'wechat')
                  AND url NOT LIKE 'dingtalk:%' AND url NOT LIKE 'feishu:%'
                  AND url LIKE 'http%'
            """, PRIVATE_IM_TYPES).fetchall()
        return [dict(row) for row in rows]

    def mark_notices_missing(self, notice_ids):
        """Hide confirmed missing/dead public or campus_only notices."""
        if not notice_ids:
            return 0
        with self.connect(write=True) as db:
            cursor = db.executemany(
                """UPDATE notices
                   SET is_notice = 0, ai_reason = '原文不存在或已删除', detail_pending = 0
                   WHERE id = ? AND visibility IN ('public', 'campus_only')""",
                [(notice_id,) for notice_id in notice_ids],
            )
            return cursor.rowcount

    def repair_notice_title(self, notice_id, *, title=None, is_notice=None, ai_reason=None, detail_pending=None):
        """Update repaired title/fingerprint and/or visibility status on a non-private notice."""
        assignments, params = [], []
        if title is not None:
            cleaned = title.strip()
            assignments.extend(["title = ?", "title_fingerprint = ?"])
            params.extend([cleaned, title_fingerprint(cleaned)])
        if is_notice is not None:
            assignments.append("is_notice = ?")
            params.append(int(bool(is_notice)))
        if ai_reason is not None:
            assignments.append("ai_reason = ?")
            params.append(ai_reason)
        if detail_pending is not None:
            assignments.append("detail_pending = ?")
            params.append(int(bool(detail_pending)))
        if not assignments:
            return
        params.append(notice_id)
        with self.connect(write=True) as db:
            db.execute(
                f"UPDATE notices SET {', '.join(assignments)} WHERE id = ? AND visibility <> 'private_only'",
                params,
            )

    def clear_alert(self, key):
        with self.connect(write=True) as db:
            db.execute("DELETE FROM alert_cooldown WHERE alert_key = ?", (key,))
