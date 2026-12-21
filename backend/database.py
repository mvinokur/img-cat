import sqlite3
from config import DB_PATH

def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    cur = conn.cursor()

    # Таблица товаров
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

    # Таблица ракурсов (для каждого ракурса храним пути и даты модификации JPG и PNG отдельно)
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
        UNIQUE(product_id, angle_num),
        FOREIGN KEY(product_id) REFERENCES products(id) ON DELETE CASCADE
    )
    """)

    # Словарь расшифровки категорий (префикс -> человекочитаемое название)
    cur.execute("""
    CREATE TABLE IF NOT EXISTS category_dictionary (
        prefix TEXT PRIMARY KEY,
        title TEXT NOT NULL
    )
    """)

    # Индексы для мгновенного поиска
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sku_norm ON products(sku_normalized)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_cat1 ON products(cat_level1)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_cat2 ON products(cat_level2)")

    conn.commit()
    conn.close()
