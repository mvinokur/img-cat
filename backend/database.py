import sqlite3
from config import DB_PATH


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _table_columns(cur: sqlite3.Cursor, table_name: str) -> set[str]:
    cur.execute(f'PRAGMA table_info("{table_name}")')
    return {row["name"] for row in cur.fetchall()}


def ensure_users_table(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()
    cur.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL,
        can_upload INTEGER NOT NULL DEFAULT 0,
        can_delete INTEGER NOT NULL DEFAULT 0
    )
    """)
    cols = _table_columns(cur, "users")
    if "can_upload" not in cols:
        cur.execute("ALTER TABLE users ADD COLUMN can_upload INTEGER NOT NULL DEFAULT 0")
    if "can_delete" not in cols:
        cur.execute("ALTER TABLE users ADD COLUMN can_delete INTEGER NOT NULL DEFAULT 0")
    conn.commit()


def init_db() -> None:
    conn = get_db()
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        cur = conn.cursor()

        cur.execute("""
        CREATE TABLE IF NOT EXISTS products (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sku TEXT UNIQUE NOT NULL,
            sku_normalized TEXT UNIQUE NOT NULL,
            cat_level1 TEXT NOT NULL,
            cat_level2 TEXT,
            cat_level3 TEXT,
            in_google_sheet INTEGER DEFAULT 0,
            updated_at REAL
        )
        """)

        cur.execute("""
        CREATE TABLE IF NOT EXISTS media_angles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            product_id INTEGER NOT NULL,
            angle_num INTEGER NOT NULL,
            jpg_path TEXT,
            jpg_mtime REAL DEFAULT 0,
            png_path TEXT,
            png_mtime REAL DEFAULT 0,
            thumb_path TEXT,
            sort_order INTEGER NOT NULL DEFAULT 0,
            UNIQUE(product_id, angle_num),
            FOREIGN KEY(product_id) REFERENCES products(id) ON DELETE CASCADE
        )
        """)

        angle_cols = _table_columns(cur, "media_angles")
        if "sort_order" not in angle_cols:
            cur.execute("ALTER TABLE media_angles ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0")
            cur.execute("UPDATE media_angles SET sort_order = angle_num")

        cur.execute("""
        CREATE TABLE IF NOT EXISTS category_dictionary (
            prefix TEXT PRIMARY KEY,
            title TEXT NOT NULL
        )
        """)

        ensure_users_table(conn)

        cur.execute("CREATE INDEX IF NOT EXISTS idx_sku_norm ON products(sku_normalized)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_cat1 ON products(cat_level1)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_cat2 ON products(cat_level2)")

        conn.commit()
    finally:
        conn.close()
