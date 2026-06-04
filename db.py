import sqlite3
import os
import time
from contextlib import contextmanager

DB_PATH = os.environ.get('DB_PATH', 'bot.db')

@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()

class Database:
    def __init__(self):
        self._init()

    def _init(self):
        with get_conn() as c:
            c.executescript('''
                CREATE TABLE IF NOT EXISTS bot_groups (
                    group_id   INTEGER PRIMARY KEY,
                    title      TEXT    NOT NULL,
                    username   TEXT,
                    joined_at  DATETIME DEFAULT CURRENT_TIMESTAMP
                );

                CREATE TABLE IF NOT EXISTS user_groups (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id    INTEGER NOT NULL,
                    group_id   INTEGER NOT NULL,
                    title      TEXT    NOT NULL,
                    level      INTEGER NOT NULL,
                    added_at   DATETIME DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(user_id, group_id, level)
                );

                CREATE TABLE IF NOT EXISTS user_level_names (
                    user_id  INTEGER NOT NULL,
                    level    INTEGER NOT NULL,
                    name     TEXT    NOT NULL,
                    PRIMARY KEY (user_id, level)
                );

                CREATE TABLE IF NOT EXISTS calls (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id    INTEGER NOT NULL,
                    ca         TEXT    NOT NULL,
                    level      INTEGER NOT NULL,
                    symbol     TEXT    NOT NULL,
                    name       TEXT    NOT NULL,
                    mcap       REAL,
                    price_usd  REAL,
                    pair_addr  TEXT,
                    caller     TEXT,
                    called_at  INTEGER NOT NULL,
                    UNIQUE(user_id, ca, level)
                );

                CREATE TABLE IF NOT EXISTS call_log (
                    id        INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id   INTEGER NOT NULL,
                    ca        TEXT    NOT NULL,
                    group_id  INTEGER NOT NULL,
                    symbol    TEXT    NOT NULL,
                    caller    TEXT    NOT NULL,
                    call_mcap REAL,
                    pair_addr TEXT,
                    called_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_call_log_group ON call_log (group_id, called_at);

                CREATE TABLE IF NOT EXISTS call_watch (
                    ca             TEXT    PRIMARY KEY,
                    dex_paid       INTEGER NOT NULL DEFAULT 0,
                    boost_count    INTEGER NOT NULL DEFAULT 0,
                    socials_count  INTEGER NOT NULL DEFAULT 0,
                    ath_mcap       REAL    NOT NULL DEFAULT 0,
                    ath_mcap_ts    INTEGER NOT NULL DEFAULT 0,
                    migrated       INTEGER NOT NULL DEFAULT 0,
                    last_boost_ts  INTEGER NOT NULL DEFAULT 0,
                    last_checked   INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS group_messages (
                    id        INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id  INTEGER NOT NULL,
                    user_id   INTEGER NOT NULL,
                    username  TEXT,
                    full_name TEXT,
                    message   TEXT NOT NULL,
                    msg_date  INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_gm_group ON group_messages (group_id, msg_date);

                CREATE TABLE IF NOT EXISTS shadow_calls (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    ca          TEXT    NOT NULL,
                    group_id    INTEGER NOT NULL,
                    user_id     INTEGER NOT NULL,
                    caller      TEXT    NOT NULL,
                    symbol      TEXT    NOT NULL DEFAULT '',
                    call_mcap   REAL    NOT NULL DEFAULT 0,
                    pair_addr   TEXT    NOT NULL DEFAULT '',
                    called_at   INTEGER NOT NULL,
                    scan_was_on INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_shadow_group  ON shadow_calls (group_id, called_at);
                CREATE INDEX IF NOT EXISTS idx_shadow_ca     ON shadow_calls (ca);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_shadow_dedup ON shadow_calls (ca, group_id, user_id, called_at);

                CREATE TABLE IF NOT EXISTS wallet_funded_by (
                    owner      TEXT PRIMARY KEY,
                    funded_by  TEXT,
                    funded_at  INTEGER
                );

                CREATE TABLE IF NOT EXISTS user_settings (
                    user_id           INTEGER PRIMARY KEY,
                    hide_level_names  INTEGER NOT NULL DEFAULT 0
                );
            ''')
            # Migrations for older schemas
            for stmt in [
                'ALTER TABLE call_watch ADD COLUMN socials_count INTEGER NOT NULL DEFAULT 0',
                'ALTER TABLE call_watch ADD COLUMN ath_mcap REAL NOT NULL DEFAULT 0',
                'ALTER TABLE call_watch ADD COLUMN migrated INTEGER NOT NULL DEFAULT 0',
                'ALTER TABLE call_watch ADD COLUMN last_boost_ts INTEGER NOT NULL DEFAULT 0',
                'ALTER TABLE call_watch ADD COLUMN ath_mcap_ts INTEGER NOT NULL DEFAULT 0',
                'ALTER TABLE bot_groups ADD COLUMN monitored INTEGER NOT NULL DEFAULT 0',
                'ALTER TABLE bot_groups ADD COLUMN call_scan INTEGER NOT NULL DEFAULT 1',
                'ALTER TABLE bot_groups ADD COLUMN commands_enabled INTEGER NOT NULL DEFAULT 1',
            ]:
                try:
                    c.execute(stmt)
                except Exception:
                    pass

    # ── Bot-group tracking ─────────────────────────────────────────────────

    def upsert_bot_group(self, group_id, title, username=None):
        with get_conn() as c:
            c.execute(
                'INSERT OR REPLACE INTO bot_groups (group_id, title, username) VALUES (?,?,?)',
                (group_id, title, username)
            )

    def delete_bot_group(self, group_id):
        with get_conn() as c:
            c.execute('DELETE FROM bot_groups WHERE group_id = ?', (group_id,))

    def is_monitored(self, group_id):
        with get_conn() as c:
            r = c.execute('SELECT monitored FROM bot_groups WHERE group_id=?', (group_id,)).fetchone()
            return bool(r and r['monitored'])

    def get_call_scan(self, group_id: int) -> bool:
        with get_conn() as c:
            r = c.execute('SELECT call_scan FROM bot_groups WHERE group_id=?', (group_id,)).fetchone()
            return r is None or bool(r['call_scan'])  # unknown group defaults to on

    def set_call_scan(self, group_id: int, val: bool):
        with get_conn() as c:
            c.execute('UPDATE bot_groups SET call_scan=? WHERE group_id=?', (int(val), group_id))

    def get_commands_enabled(self, group_id: int) -> bool:
        with get_conn() as c:
            r = c.execute('SELECT commands_enabled FROM bot_groups WHERE group_id=?', (group_id,)).fetchone()
            return r is None or bool(r['commands_enabled'])

    def set_commands_enabled(self, group_id: int, val: bool):
        with get_conn() as c:
            c.execute('UPDATE bot_groups SET commands_enabled=? WHERE group_id=?', (int(val), group_id))

    def log_group_message(self, group_id, user_id, username, full_name, message, msg_date):
        with get_conn() as c:
            c.execute(
                'INSERT INTO group_messages (group_id, user_id, username, full_name, message, msg_date) VALUES (?,?,?,?,?,?)',
                (group_id, user_id, username or '', full_name or '', message, int(msg_date))
            )

    def delete_group_everywhere(self, group_id):
        with get_conn() as c:
            c.execute('DELETE FROM user_groups WHERE group_id = ?', (group_id,))

    def get_bot_groups(self):
        with get_conn() as c:
            return [dict(r) for r in c.execute('SELECT * FROM bot_groups').fetchall()]

    def get_bot_group(self, group_id):
        with get_conn() as c:
            r = c.execute('SELECT * FROM bot_groups WHERE group_id = ?', (group_id,)).fetchone()
            return dict(r) if r else None

    # ── User-group management ──────────────────────────────────────────────

    def add_user_group(self, user_id, group_id, title, level):
        with get_conn() as c:
            c.execute(
                'INSERT OR REPLACE INTO user_groups (user_id, group_id, title, level) VALUES (?,?,?,?)',
                (user_id, group_id, title, level)
            )

    def remove_user_group(self, user_id, entry_id):
        with get_conn() as c:
            c.execute(
                'DELETE FROM user_groups WHERE id = ? AND user_id = ?',
                (entry_id, user_id)
            )

    def get_level_groups(self, user_id, level):
        with get_conn() as c:
            return [dict(r) for r in c.execute(
                'SELECT * FROM user_groups WHERE user_id = ? AND level = ? ORDER BY added_at',
                (user_id, level)
            ).fetchall()]

    def get_all_groups(self, user_id):
        with get_conn() as c:
            return [dict(r) for r in c.execute(
                'SELECT * FROM user_groups WHERE user_id = ? ORDER BY level, added_at',
                (user_id,)
            ).fetchall()]

    def get_user_group(self, user_id, entry_id):
        with get_conn() as c:
            r = c.execute(
                'SELECT * FROM user_groups WHERE id = ? AND user_id = ?', (entry_id, user_id)
            ).fetchone()
            return dict(r) if r else None

    def move_user_group(self, user_id, entry_id, new_level):
        with get_conn() as c:
            c.execute(
                'UPDATE user_groups SET level = ? WHERE id = ? AND user_id = ?',
                (new_level, entry_id, user_id)
            )

    def is_group_caller(self, user_id: int, group_id: int) -> bool:
        with get_conn() as c:
            r = c.execute(
                'SELECT 1 FROM user_groups WHERE user_id=? AND group_id=?',
                (user_id, group_id)
            ).fetchone()
            return r is not None

    def already_added(self, user_id, group_id, level):
        with get_conn() as c:
            r = c.execute(
                'SELECT id FROM user_groups WHERE user_id=? AND group_id=? AND level=?',
                (user_id, group_id, level)
            ).fetchone()
            return r is not None

    def get_group_level_map(self, user_id):
        """Return {group_id: min_level} for all groups this user has assigned."""
        with get_conn() as c:
            rows = c.execute(
                'SELECT group_id, MIN(level) AS min_level FROM user_groups WHERE user_id=? GROUP BY group_id',
                (user_id,)
            ).fetchall()
        return {r['group_id']: r['min_level'] for r in rows}

    # ── Level names ────────────────────────────────────────────────────────

    def set_level_name(self, user_id, level, name):
        with get_conn() as c:
            c.execute(
                'INSERT OR REPLACE INTO user_level_names (user_id, level, name) VALUES (?,?,?)',
                (user_id, level, name)
            )

    def get_level_names(self, user_id):
        with get_conn() as c:
            rows = c.execute(
                'SELECT level, name FROM user_level_names WHERE user_id = ?', (user_id,)
            ).fetchall()
            return {r['level']: r['name'] for r in rows}

    # ── User settings ──────────────────────────────────────────────────────

    def get_hide_level_names(self, user_id: int) -> bool:
        with get_conn() as c:
            r = c.execute('SELECT hide_level_names FROM user_settings WHERE user_id=?', (user_id,)).fetchone()
            return bool(r and r['hide_level_names'])

    def set_hide_level_names(self, user_id: int, val: bool):
        with get_conn() as c:
            c.execute(
                'INSERT INTO user_settings (user_id, hide_level_names) VALUES (?,?) '
                'ON CONFLICT(user_id) DO UPDATE SET hide_level_names=excluded.hide_level_names',
                (user_id, int(val))
            )

    # ── Call history ───────────────────────────────────────────────────────

    def log_call_to_groups(self, user_id, ca, group_ids, symbol, caller, call_mcap, pair_addr, called_at):
        if not group_ids:
            return
        with get_conn() as c:
            c.executemany(
                'INSERT INTO call_log (user_id, ca, group_id, symbol, caller, call_mcap, pair_addr, called_at) VALUES (?,?,?,?,?,?,?,?)',
                [(user_id, ca, gid, symbol, caller, call_mcap, pair_addr, called_at) for gid in group_ids]
            )

    def get_call_log(self, group_id, since_ts):
        with get_conn() as c:
            return [dict(r) for r in c.execute(
                'SELECT * FROM call_log WHERE group_id=? AND called_at>=? ORDER BY called_at DESC',
                (group_id, since_ts)
            ).fetchall()]

    def get_group_call(self, group_id, ca):
        with get_conn() as c:
            r = c.execute(
                'SELECT * FROM call_log WHERE group_id=? AND ca=? ORDER BY called_at ASC LIMIT 1',
                (group_id, ca)
            ).fetchone()
            return dict(r) if r else None

    def get_group_call_by_symbol(self, group_id, symbol):
        """Latest call in this group matching symbol (case-insensitive)."""
        with get_conn() as c:
            r = c.execute(
                'SELECT * FROM call_log WHERE group_id=? AND UPPER(symbol)=? ORDER BY called_at DESC LIMIT 1',
                (group_id, symbol.upper())
            ).fetchone()
            return dict(r) if r else None

    def get_latest_call_by_symbol(self, user_id, symbol):
        """Latest broadcast call by this user matching symbol (case-insensitive)."""
        with get_conn() as c:
            r = c.execute(
                'SELECT * FROM calls WHERE user_id=? AND UPPER(symbol)=? ORDER BY called_at DESC LIMIT 1',
                (user_id, symbol.upper())
            ).fetchone()
            return dict(r) if r else None

    def save_call(self, user_id, ca, level, symbol, name, mcap, price_usd, pair_addr, caller, called_at):
        with get_conn() as c:
            c.execute(
                '''INSERT OR IGNORE INTO calls
                   (user_id, ca, level, symbol, name, mcap, price_usd, pair_addr, caller, called_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)''',
                (user_id, ca, level, symbol, name, mcap, price_usd, pair_addr, caller, called_at)
            )

    def get_calls(self, user_id, ca):
        with get_conn() as c:
            return [dict(r) for r in c.execute(
                'SELECT * FROM calls WHERE user_id=? AND ca=? ORDER BY level, called_at',
                (user_id, ca)
            ).fetchall()]

    def get_call_for_level(self, user_id, ca, level):
        with get_conn() as c:
            r = c.execute(
                'SELECT * FROM calls WHERE user_id=? AND ca=? AND level=? ORDER BY called_at LIMIT 1',
                (user_id, ca, level)
            ).fetchone()
            if r:
                return dict(r)
            # fall back to "send all" record (level 0)
            r = c.execute(
                'SELECT * FROM calls WHERE user_id=? AND ca=? AND level=0 ORDER BY called_at LIMIT 1',
                (user_id, ca)
            ).fetchone()
            return dict(r) if r else None

    # ── DEX watch ──────────────────────────────────────────────────────────────

    def upsert_call_watch(self, ca, dex_paid, boost_count, socials_count=0, call_mcap=0.0, migrated=0, last_boost_ts=0):
        now = int(time.time())
        with get_conn() as c:
            c.execute(
                '''INSERT INTO call_watch (ca, dex_paid, boost_count, socials_count, ath_mcap, ath_mcap_ts, migrated, last_boost_ts, last_checked)
                   VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(ca) DO UPDATE SET
                       dex_paid=excluded.dex_paid,
                       boost_count=excluded.boost_count,
                       socials_count=excluded.socials_count,
                       ath_mcap=MAX(ath_mcap, excluded.ath_mcap),
                       ath_mcap_ts=CASE WHEN excluded.ath_mcap > ath_mcap THEN excluded.ath_mcap_ts ELSE ath_mcap_ts END,
                       migrated=MAX(migrated, excluded.migrated),
                       last_boost_ts=MAX(last_boost_ts, excluded.last_boost_ts),
                       last_checked=excluded.last_checked''',
                (ca, int(dex_paid), boost_count, socials_count, float(call_mcap), now, int(migrated), int(last_boost_ts), now)
            )

    def update_ath_if_higher(self, ca, mcap):
        with get_conn() as c:
            c.execute(
                '''UPDATE call_watch
                   SET ath_mcap    = CASE WHEN ? > ath_mcap THEN ? ELSE ath_mcap END,
                       ath_mcap_ts = CASE WHEN ? > ath_mcap THEN ? ELSE ath_mcap_ts END
                   WHERE ca=?''',
                (float(mcap), float(mcap), float(mcap), int(time.time()), ca)
            )

    def get_watches_batch(self, cas: list) -> dict:
        if not cas:
            return {}
        with get_conn() as c:
            ph   = ','.join('?' * len(cas))
            rows = c.execute(f'SELECT * FROM call_watch WHERE ca IN ({ph})', cas).fetchall()
            return {r['ca']: dict(r) for r in rows}

    def get_active_watches(self, since_ts):
        """Return distinct CAs that have had a call since since_ts."""
        with get_conn() as c:
            return [r['ca'] for r in c.execute(
                'SELECT DISTINCT ca FROM call_log WHERE called_at >= ?', (since_ts,)
            ).fetchall()]

    def get_watch(self, ca):
        with get_conn() as c:
            r = c.execute('SELECT * FROM call_watch WHERE ca=?', (ca,)).fetchone()
            return dict(r) if r else None

    def update_watch_state(self, ca, dex_paid, boost_count, socials_count=0, migrated=0, last_boost_ts=0):
        with get_conn() as c:
            c.execute(
                'UPDATE call_watch SET dex_paid=MAX(dex_paid,?), boost_count=?, socials_count=MAX(socials_count,?), migrated=MAX(migrated,?), last_boost_ts=MAX(last_boost_ts,?), last_checked=? WHERE ca=?',
                (int(dex_paid), boost_count, socials_count, int(migrated), int(last_boost_ts), int(time.time()), ca)
            )

    def get_groups_for_ca(self, ca):
        """All distinct group_ids that received a call for this CA."""
        with get_conn() as c:
            return [r['group_id'] for r in c.execute(
                'SELECT DISTINCT group_id FROM call_log WHERE ca=?', (ca,)
            ).fetchall()]

    # ── Shadow call tracking ───────────────────────────────────────────────────

    def log_shadow_call(self, ca, group_id, user_id, caller, symbol, call_mcap, pair_addr, called_at, scan_was_on=0):
        with get_conn() as c:
            c.execute(
                '''INSERT OR IGNORE INTO shadow_calls
                   (ca, group_id, user_id, caller, symbol, call_mcap, pair_addr, called_at, scan_was_on)
                   VALUES (?,?,?,?,?,?,?,?,?)''',
                (ca, group_id, user_id, caller, symbol, float(call_mcap), pair_addr, int(called_at), int(scan_was_on))
            )

    def get_shadow_calls(self, group_id, since_ts=0, offset=0):
        with get_conn() as c:
            if since_ts:
                rows = c.execute('''
                    SELECT sc.*, cw.ath_mcap,
                           CASE WHEN sc.call_mcap > 0 THEN ROUND(cw.ath_mcap / sc.call_mcap, 2) ELSE 0 END AS multiplier
                    FROM shadow_calls sc
                    LEFT JOIN call_watch cw ON cw.ca = sc.ca
                    WHERE sc.group_id=? AND sc.called_at > ?
                    ORDER BY sc.called_at ASC
                ''', (group_id, since_ts)).fetchall()
            else:
                rows = c.execute('''
                    SELECT sc.*, cw.ath_mcap,
                           CASE WHEN sc.call_mcap > 0 THEN ROUND(cw.ath_mcap / sc.call_mcap, 2) ELSE 0 END AS multiplier
                    FROM shadow_calls sc
                    LEFT JOIN call_watch cw ON cw.ca = sc.ca
                    WHERE sc.group_id=?
                    ORDER BY sc.called_at DESC LIMIT 50 OFFSET ?
                ''', (group_id, offset)).fetchall()
            return [dict(r) for r in rows]

    def get_shadow_leaderboard(self, group_id=None):
        with get_conn() as c:
            rows = c.execute('''
                SELECT sc.caller,
                       COUNT(*)  AS total_calls,
                       SUM(CASE WHEN cw.ath_mcap >= sc.call_mcap * 2 AND sc.call_mcap > 0 THEN 1 ELSE 0 END) AS hits,
                       ROUND(AVG(CASE WHEN sc.call_mcap > 0 AND cw.ath_mcap > 0 THEN cw.ath_mcap / sc.call_mcap ELSE 0 END), 2) AS avg_mult
                FROM shadow_calls sc
                LEFT JOIN call_watch cw ON cw.ca = sc.ca
                WHERE (? IS NULL OR sc.group_id = ?)
                GROUP BY sc.caller
                ORDER BY hits DESC, total_calls DESC
            ''', (group_id, group_id)).fetchall()
            return [dict(r) for r in rows]

    def delete_group_call(self, group_id, ca):
        with get_conn() as c:
            c.execute('DELETE FROM call_log WHERE group_id=? AND ca=?', (group_id, ca))

    # ── Wallet funded-by cache (immutable — never re-fetched once stored) ──────

    def get_wallet_funded_by(self, owner: str) -> tuple[str | None, int | None] | None:
        """Returns (funded_by, funded_at) if cached, or None if not yet looked up."""
        with get_conn() as c:
            r = c.execute('SELECT funded_by, funded_at FROM wallet_funded_by WHERE owner=?', (owner,)).fetchone()
            if r is None:
                return None  # not in DB — needs Helius fetch
            return (r['funded_by'], r['funded_at'])

    def set_wallet_funded_by(self, owner: str, funded_by: str | None, funded_at: int | None):
        """Persist funded-by result. Call even when funded_by is None (marks wallet as checked)."""
        with get_conn() as c:
            c.execute('INSERT OR REPLACE INTO wallet_funded_by (owner, funded_by, funded_at) VALUES (?,?,?)',
                      (owner, funded_by, funded_at))
