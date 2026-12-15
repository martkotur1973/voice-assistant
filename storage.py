"""SQLite conversation history, persistent model mode, summaries and explicit memories."""
from __future__ import annotations
import os, sqlite3, time
from contextlib import contextmanager
from pathlib import Path

import paths

DB_PATH = paths.db_path()
HISTORY_TTL_DAYS = int(os.getenv('ASSISTANT_HISTORY_DAYS', '90') or 90)
_PURGE_SETTING = '_history_purge_ts'


def _secure_db_file() -> None:
    """Права 600 на файл БД (секреты настроек и диалоги)."""
    try:
        if DB_PATH.exists():
            os.chmod(DB_PATH, 0o600)
            for suffix in ('-wal', '-shm'):
                side = Path(str(DB_PATH) + suffix)
                if side.exists():
                    os.chmod(side, 0o600)
    except OSError:
        pass


@contextmanager
def _db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        con.execute('PRAGMA journal_mode=WAL')
        con.execute('PRAGMA synchronous=NORMAL')
        con.execute("""CREATE TABLE IF NOT EXISTS settings
                      (key TEXT PRIMARY KEY, value TEXT NOT NULL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS turns
                      (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
                       role TEXT NOT NULL, content TEXT NOT NULL, topic INTEGER NOT NULL DEFAULT 0)""")
        con.execute("""CREATE TABLE IF NOT EXISTS summaries
                      (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
                       through_id INTEGER NOT NULL, content TEXT NOT NULL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS memories
                      (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
                       content TEXT NOT NULL, tags TEXT NOT NULL DEFAULT '')""")
        con.commit()
        _secure_db_file()
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


_LEGACY_PATH_KEYS = ('wake_vosk_model', 'wake_model_path')


def migrate_legacy_path_settings() -> int:
    """Переписать пути настроек с ``/root/gemini-assistant*``, если новый файл уже есть.

    Чужие ключи и секреты не трогает. Если целевого файла нет — значение остаётся.
    """
    with _db() as con:
        rows = [
            (str(row['key']), str(row['value'] or ''))
            for row in con.execute(
                'SELECT key, value FROM settings WHERE key IN (?, ?)',
                _LEGACY_PATH_KEYS,
            )
        ]
    changed = 0
    for key, current in rows:
        mapped = paths.map_legacy_path(current)
        if mapped == current or not mapped:
            continue
        if not Path(mapped).exists():
            continue
        set_setting(key, mapped)
        changed += 1
    return changed


def get_setting(key: str, default: str) -> str:
    with _db() as con:
        row = con.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        return row['value'] if row else default


def set_setting(key: str, value: str) -> None:
    with _db() as con:
        con.execute('INSERT INTO settings(key,value) VALUES(?,?) '
                    'ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, value))


def add_turn(role: str, content: str) -> int:
    with _db() as con:
        cur = con.execute('INSERT INTO turns(ts,role,content) VALUES(?,?,?)',
                          (time.time(), role, content[:12000]))
        return int(cur.lastrowid)


def recent_turns(limit: int = 14) -> list[dict]:
    with _db() as con:
        rows = con.execute('SELECT role,content FROM turns ORDER BY id DESC LIMIT ?',
                           (limit,)).fetchall()
    return [dict(r) for r in reversed(rows)]


def latest_summary() -> str:
    with _db() as con:
        row = con.execute('SELECT content FROM summaries ORDER BY id DESC LIMIT 1').fetchone()
    return row['content'] if row else ''


def turns_since_summary() -> tuple[int, list[dict]]:
    with _db() as con:
        row = con.execute('SELECT COALESCE(MAX(through_id),0) AS n FROM summaries').fetchone()
        last = int(row['n'])
        rows = con.execute('SELECT id,role,content FROM turns WHERE id>? ORDER BY id', (last,)).fetchall()
    return last, [dict(r) for r in rows]


def save_summary(through_id: int, content: str) -> None:
    with _db() as con:
        con.execute('INSERT INTO summaries(ts,through_id,content) VALUES(?,?,?)',
                    (time.time(), through_id, content[:10000]))


def clear_current_topic() -> None:
    # Deliberately clears dialogue turns only; explicit long-term memories remain.
    with _db() as con:
        con.execute('DELETE FROM turns')
        con.execute('DELETE FROM summaries')


def save_memory(content: str, tags: str = '') -> None:
    with _db() as con:
        con.execute('INSERT INTO memories(ts,content,tags) VALUES(?,?,?)',
                    (time.time(), content[:4000], tags[:500]))


def backup_database(dest: Path | None = None) -> Path:
    """Консистентный снимок SQLite (sqlite3.Connection.backup)."""
    target = dest or Path(str(DB_PATH) + '.backup')
    target.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(DB_PATH, timeout=30)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
    finally:
        src.close()
    _secure_db_file()
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return target


def purge_old_dialogue(*, now: float | None = None) -> tuple[int, int]:
    """Удалить turns/summaries старше HISTORY_TTL_DAYS (пакетно)."""
    now = now if now is not None else time.time()
    cutoff = now - max(1, HISTORY_TTL_DAYS) * 86400
    with _db() as con:
        n_turns = con.execute('DELETE FROM turns WHERE ts < ?', (cutoff,)).rowcount
        n_summ = con.execute('DELETE FROM summaries WHERE ts < ?', (cutoff,)).rowcount
    return int(n_turns), int(n_summ)


def maybe_daily_purge() -> tuple[int, int] | None:
    """Раз в сутки — TTL истории. Возвращает счётчики или None если рано."""
    try:
        last = float(get_setting(_PURGE_SETTING, '0') or 0)
    except ValueError:
        last = 0.0
    now = time.time()
    if now - last < 86400:
        return None
    counts = purge_old_dialogue(now=now)
    set_setting(_PURGE_SETTING, str(now))
    return counts


def find_memories(query: str = '', limit: int = 8) -> list[str]:
    with _db() as con:
        rows = con.execute('SELECT content FROM memories ORDER BY id DESC LIMIT 100').fetchall()
    words = {w.lower() for w in query.split() if len(w) > 3}
    scored = []
    for row in rows:
        text = row['content']
        score = sum(1 for w in words if w in text.lower())
        if not words or score:
            scored.append((score, text))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [x[1] for x in scored[:limit]]
