import sqlite3
import time
from config import DB_PATH
from permissions import (
    compute_legacy_flags,
    filter_valid_permissions,
    migrate_legacy_user_permissions,
)


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def _table_columns(cur: sqlite3.Cursor, table_name: str) -> set[str]:
    cur.execute(f'PRAGMA table_info("{table_name}")')
    return {row["name"] for row in cur.fetchall()}


def get_user_permissions(cur: sqlite3.Cursor, user_id: int) -> list[str]:
    rows = cur.execute(
        "SELECT perm_key FROM user_permissions WHERE user_id = ? ORDER BY perm_key ASC",
        (user_id,),
    ).fetchall()
    return [r["perm_key"] for r in rows]


def set_user_permissions(cur: sqlite3.Cursor, user_id: int, perms) -> list[str]:
    """Полностью заменяет набор прав пользователя и синхронизирует legacy-поля users."""
    clean_perms = filter_valid_permissions(perms)
    cur.execute("DELETE FROM user_permissions WHERE user_id = ?", (user_id,))
    if clean_perms:
        cur.executemany(
            "INSERT INTO user_permissions (user_id, perm_key) VALUES (?, ?)",
            [(user_id, key) for key in clean_perms],
        )
    can_upload, can_delete = compute_legacy_flags(clean_perms)
    cur.execute(
        """
        UPDATE users
        SET can_upload = ?, can_delete = ?, permissions_migrated = 1
        WHERE id = ?
        """,
        (can_upload, can_delete, user_id),
    )
    return clean_perms


def ensure_users_table(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()
    cur.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        display_name TEXT NOT NULL DEFAULT '',
        password_hash TEXT NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL,
        last_login_at REAL,
        token_version INTEGER NOT NULL DEFAULT 0,
        is_designer INTEGER NOT NULL DEFAULT 0,
        is_superadmin INTEGER NOT NULL DEFAULT 0,
        permissions_migrated INTEGER NOT NULL DEFAULT 0,
        can_upload INTEGER NOT NULL DEFAULT 0,
        can_delete INTEGER NOT NULL DEFAULT 0
    )
    """)

    cols = _table_columns(cur, "users")
    migrations = [
        ("display_name", "ALTER TABLE users ADD COLUMN display_name TEXT NOT NULL DEFAULT ''"),
        ("last_login_at", "ALTER TABLE users ADD COLUMN last_login_at REAL"),
        ("token_version", "ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0"),
        ("is_designer", "ALTER TABLE users ADD COLUMN is_designer INTEGER NOT NULL DEFAULT 0"),
        ("is_superadmin", "ALTER TABLE users ADD COLUMN is_superadmin INTEGER NOT NULL DEFAULT 0"),
        ("permissions_migrated", "ALTER TABLE users ADD COLUMN permissions_migrated INTEGER NOT NULL DEFAULT 0"),
        ("can_upload", "ALTER TABLE users ADD COLUMN can_upload INTEGER NOT NULL DEFAULT 0"),
        ("can_delete", "ALTER TABLE users ADD COLUMN can_delete INTEGER NOT NULL DEFAULT 0"),
    ]
    for col_name, sql in migrations:
        if col_name not in cols:
            cur.execute(sql)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS user_permissions (
        user_id INTEGER NOT NULL,
        perm_key TEXT NOT NULL,
        PRIMARY KEY (user_id, perm_key),
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    )
    """)
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_user_permissions_key ON user_permissions(perm_key)"
    )

    # Уникальный индекс по LOWER(username) — ставим только если нет старых дублей по регистру
    dup_row = cur.execute(
        "SELECT LOWER(username) AS uname, COUNT(*) AS cnt FROM users GROUP BY LOWER(username) HAVING cnt > 1 LIMIT 1"
    ).fetchone()
    if not dup_row:
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username_lower ON users(LOWER(username))"
        )

    # Разовая миграция прав со старых колонок can_upload / can_delete
    pending_users = cur.execute(
        """
        SELECT id, can_upload, can_delete
        FROM users
        WHERE permissions_migrated = 0
        """
    ).fetchall()
    for row in pending_users:
        migrated = migrate_legacy_user_permissions(row["can_upload"], row["can_delete"])
        cur.executemany(
            "INSERT OR IGNORE INTO user_permissions (user_id, perm_key) VALUES (?, ?)",
            [(row["id"], key) for key in migrated],
        )
        cur.execute("UPDATE users SET permissions_migrated = 1 WHERE id = ?", (row["id"],))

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


def log_admin_action(
    conn: sqlite3.Connection,
    action: str,
    actor_username: str,
    target_username: str = "",
    details: str = "",
    created_at: float | None = None,
) -> None:
    """Записывает действие администратора в admin_audit_log внутри текущей транзакции (без commit)."""
    ts = time.time() if created_at is None else created_at
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO admin_audit_log (actor_username, target_username, action, details, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (actor_username or "system", target_username or "", action, details or "", ts),
    )
    cur.execute(
        """
        DELETE FROM admin_audit_log
        WHERE id NOT IN (
            SELECT id FROM admin_audit_log
            ORDER BY id DESC
            LIMIT 1000
        )
        """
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

        cur.execute("""
        CREATE TABLE IF NOT EXISTS admin_audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            actor_username TEXT NOT NULL,
            target_username TEXT NOT NULL DEFAULT '',
            action TEXT NOT NULL,
            details TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        )
        """)

        cur.execute("CREATE INDEX IF NOT EXISTS idx_activity_log_id ON activity_log(id DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_activity_log_entity ON activity_log(entity_type, id DESC)")
        cur.execute(
            "CREATE INDEX IF NOT EXISTS idx_activity_log_recent ON activity_log(action, product_id, created_at DESC)"
        )
        cur.execute("""
        CREATE TABLE IF NOT EXISTS usage_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT NOT NULL,
            user_id INTEGER,
            username TEXT NOT NULL,
            is_designer_snap INTEGER NOT NULL DEFAULT 0,
            is_superadmin_snap INTEGER NOT NULL DEFAULT 0,
            target_type TEXT NOT NULL DEFAULT '',
            target_id INTEGER,
            target_key TEXT NOT NULL DEFAULT '',
            meta_json TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        )
        """)

        cur.execute("""
        CREATE TABLE IF NOT EXISTS analytics_archives (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            archive_year INTEGER NOT NULL,
            trigger_mode TEXT NOT NULL DEFAULT 'auto',
            status TEXT NOT NULL DEFAULT 'ok',
            exported_count INTEGER NOT NULL DEFAULT 0,
            pruned_count INTEGER NOT NULL DEFAULT 0,
            xlsx_filename TEXT NOT NULL DEFAULT '',
            csv_filename TEXT NOT NULL DEFAULT '',
            pruned_csv_filename TEXT NOT NULL DEFAULT '',
            total_size_bytes INTEGER NOT NULL DEFAULT 0,
            details TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        )
        """)

        cur.execute("CREATE INDEX IF NOT EXISTS idx_admin_audit_id ON admin_audit_log(id DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_usage_events_ts ON usage_events(created_at DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_usage_events_type_ts ON usage_events(event_type, created_at DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_usage_events_user_ts ON usage_events(user_id, created_at DESC)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_usage_events_target ON usage_events(event_type, target_key)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_analytics_archives_yr ON analytics_archives(archive_year DESC, id DESC)")

        conn.commit()
    finally:
        conn.close()
