import sqlite3
import time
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


def log_activity(
    conn: sqlite3.Connection,
    action: str,
    username: str,
    sku: str,
    message: str,
    product_id: int | None = None,
    angle_num: int | None = None,
    fmt: str | None = None,
    created_at: float | None = None,
    entity_type: str = "photo",
    catalog_id: int | None = None,
) -> None:
    """Записывает событие в activity_log внутри текущей транзакции (без commit)."""
    ts = time.time() if created_at is None else created_at
    etype = "catalog" if entity_type == "catalog" else "photo"
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO activity_log (
            action, username, product_id, catalog_id, entity_type, sku, angle_num, fmt, message, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (action, username or "system", product_id, catalog_id, etype, sku, angle_num, fmt, message, ts),
    )
    keep_limit = 500 if etype == "catalog" else 1000
    cur.execute(
        """
        DELETE FROM activity_log
        WHERE entity_type = ? AND id NOT IN (
            SELECT id FROM activity_log
            WHERE entity_type = ?
            ORDER BY id DESC
            LIMIT ?
        )
        """,
        (etype, etype, keep_limit),
    )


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
            created_at REAL,
            updated_at REAL
        )
        """)

        product_cols = _table_columns(cur, "products")
        if "created_at" not in product_cols:
            cur.execute("ALTER TABLE products ADD COLUMN created_at REAL")
        now_ts = time.time()
        cur.execute(
            "UPDATE products SET created_at = COALESCE(updated_at, ?) WHERE created_at IS NULL",
            (now_ts,),
        )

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
            thumb_webp_path TEXT,
            sort_order INTEGER NOT NULL DEFAULT 0,
            UNIQUE(product_id, angle_num),
            FOREIGN KEY(product_id) REFERENCES products(id) ON DELETE CASCADE
        )
        """)

        angle_cols = _table_columns(cur, "media_angles")
        if "sort_order" not in angle_cols:
            cur.execute("ALTER TABLE media_angles ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0")
            cur.execute("UPDATE media_angles SET sort_order = angle_num")
        if "thumb_webp_path" not in angle_cols:
            cur.execute("ALTER TABLE media_angles ADD COLUMN thumb_webp_path TEXT")

        cur.execute("""
        CREATE TABLE IF NOT EXISTS category_dictionary (
            prefix TEXT PRIMARY KEY,
            title TEXT NOT NULL
        )
        """)

        cur.execute("""
        CREATE TABLE IF NOT EXISTS catalog_pdfs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT UNIQUE NOT NULL,
            download_name TEXT NOT NULL,
            section TEXT NOT NULL,
            section_norm TEXT NOT NULL,
            series TEXT NOT NULL,
            series_norm TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            description_norm TEXT NOT NULL DEFAULT '',
            file_size INTEGER NOT NULL DEFAULT 0,
            file_mtime REAL NOT NULL DEFAULT 0,
            page_count INTEGER,
            change_type TEXT NOT NULL DEFAULT 'new',
            last_change_at REAL NOT NULL DEFAULT 0,
            created_at REAL NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL DEFAULT 0
        )
        """)

        catalog_cols = _table_columns(cur, "catalog_pdfs")
        if "description" not in catalog_cols:
            cur.execute("ALTER TABLE catalog_pdfs ADD COLUMN description TEXT NOT NULL DEFAULT ''")
        if "description_norm" not in catalog_cols:
            cur.execute("ALTER TABLE catalog_pdfs ADD COLUMN description_norm TEXT NOT NULL DEFAULT ''")

        cur.execute("""
        CREATE TABLE IF NOT EXISTS full_catalog_meta (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            filename TEXT NOT NULL,
            file_size INTEGER NOT NULL DEFAULT 0,
            file_mtime REAL NOT NULL DEFAULT 0,
            page_count INTEGER,
            version_code TEXT,
            updated_at REAL NOT NULL DEFAULT 0
        )
        """)

        cur.execute("""
        CREATE TABLE IF NOT EXISTS activity_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action TEXT NOT NULL,
            username TEXT NOT NULL DEFAULT 'system',
            product_id INTEGER,
            catalog_id INTEGER,
            entity_type TEXT NOT NULL DEFAULT 'photo',
            sku TEXT NOT NULL,
            angle_num INTEGER,
            fmt TEXT,
            message TEXT NOT NULL,
            created_at REAL NOT NULL
        )
        """)

        # Миграция activity_log для существующих БД
        log_cols = _table_columns(cur, "activity_log")
        if "entity_type" not in log_cols:
            cur.execute("ALTER TABLE activity_log ADD COLUMN entity_type TEXT NOT NULL DEFAULT 'photo'")
        if "catalog_id" not in log_cols:
            cur.execute("ALTER TABLE activity_log ADD COLUMN catalog_id INTEGER")

        ensure_users_table(conn)

        cur.execute("CREATE INDEX IF NOT EXISTS idx_sku_norm ON products(sku_normalized)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_cat1 ON products(cat_level1)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_cat2 ON products(cat_level2)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_cat3 ON products(cat_level3)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_products_created ON products(created_at DESC, id DESC)")

        cur.execute("CREATE INDEX IF NOT EXISTS idx_catalog_section ON catalog_pdfs(section_norm)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_catalog_series_norm ON catalog_pdfs(series_norm)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_catalog_desc_norm ON catalog_pdfs(description_norm)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_catalog_last_change ON catalog_pdfs(last_change_at DESC, id DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_catalog_mtime ON catalog_pdfs(file_mtime DESC, id DESC)")

        cur.execute("CREATE INDEX IF NOT EXISTS idx_activity_log_id ON activity_log(id DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_activity_log_entity ON activity_log(entity_type, id DESC)")
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_activity_log_recent ON activity_log(action, product_id, created_at DESC)"
        )

        conn.commit()
    finally:
        conn.close()
