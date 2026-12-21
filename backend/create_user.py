import getpass
import hashlib
import os
import sqlite3
import sys
from config import DB_PATH


def hash_password(password: str, salt: bytes | None = None) -> str:
    if salt is None:
        salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return f"{salt.hex()}${dk.hex()}"


def ensure_users_table(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL
        )
    """)
    conn.commit()


def main() -> None:
    if len(sys.argv) < 2:
        print("Использование: python create_user.py <имя_пользователя> [пароль]")
        sys.exit(1)

    username = sys.argv[1].strip()
    if not username:
        print("Имя пользователя не может быть пустым")
        sys.exit(1)

    password = sys.argv[2] if len(sys.argv) >= 3 else getpass.getpass("Введите пароль: ")
    if not password:
        print("Пароль не может быть пустым")
        sys.exit(1)

    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    try:
        ensure_users_table(conn)
        pw_hash = hash_password(password)
        import time

        conn.execute(
            """
            INSERT INTO users (username, password_hash, is_active, created_at)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(username) DO UPDATE SET
                password_hash = excluded.password_hash,
                is_active = 1
            """,
            (username, pw_hash, time.time()),
        )
        conn.commit()
        print(f"Пользователь '{username}' сохранён в {DB_PATH}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()