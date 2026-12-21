import argparse
import getpass
import hashlib
import os
import sys
import time
from config import DB_PATH
from database import ensure_users_table, get_db


def hash_password(password: str, salt: bytes | None = None) -> str:
    if salt is None:
        salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return f"{salt.hex()}${dk.hex()}"


def _resolve_flag(yes: bool, no: bool, default: int | None) -> int | None:
    if yes:
        return 1
    if no:
        return 0
    return default


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Управление пользователями и правами каталога"
    )
    parser.add_argument("username", nargs="?", help="Имя пользователя")
    parser.add_argument("password", nargs="?", help="Пароль (если не указан — запросит скрыто)")
    parser.add_argument("--list", action="store_true", help="Показать всех пользователей и права")
    parser.add_argument("--perms", metavar="USER", help="Изменить права/статус без смены пароля")
    parser.add_argument("--admin", action="store_true", help="Выдать права загрузки и удаления")
    parser.add_argument("--upload", action="store_true", help="Разрешить загрузку и правку словаря")
    parser.add_argument("--no-upload", action="store_true", help="Запретить загрузку и правку словаря")
    parser.add_argument("--delete", action="store_true", help="Разрешить удаление")
    parser.add_argument("--no-delete", action="store_true", help="Запретить удаление")
    parser.add_argument("--active", action="store_true", help="Активировать пользователя")
    parser.add_argument("--disable", action="store_true", help="Отключить пользователя")
    args = parser.parse_args()

    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = get_db()
    try:
        ensure_users_table(conn)
        cur = conn.cursor()

        if args.list:
            rows = cur.execute(
                "SELECT username, is_active, can_upload, can_delete FROM users ORDER BY username"
            ).fetchall()
            if not rows:
                print("Пользователей нет")
                return
            print(f"{'USER':<20} {'ACTIVE':<8} {'UPLOAD':<8} {'DELETE':<8}")
            for r in rows:
                print(
                    f"{r['username']:<20} "
                    f"{'да' if r['is_active'] else 'нет':<8} "
                    f"{'да' if r['can_upload'] else 'нет':<8} "
                    f"{'да' if r['can_delete'] else 'нет':<8}"
                )
            return

        if args.perms:
            target = args.perms.strip()
            row = cur.execute(
                "SELECT id, is_active, can_upload, can_delete FROM users WHERE username = ?",
                (target,),
            ).fetchone()
            if not row:
                print(f"Пользователь '{target}' не найден")
                sys.exit(1)

            new_upload = _resolve_flag(args.admin or args.upload, args.no_upload, row["can_upload"])
            new_delete = _resolve_flag(args.admin or args.delete, args.no_delete, row["can_delete"])
            new_active = _resolve_flag(args.active, args.disable, row["is_active"])

            cur.execute(
                "UPDATE users SET is_active = ?, can_upload = ?, can_delete = ? WHERE id = ?",
                (new_active, new_upload, new_delete, row["id"]),
            )
            conn.commit()
            print(
                f"Права '{target}' обновлены: active={bool(new_active)}, "
                f"upload={bool(new_upload)}, delete={bool(new_delete)}"
            )
            return

        if not args.username:
            parser.print_help()
            sys.exit(1)

        username = args.username.strip()
        if not username:
            print("Имя пользователя не может быть пустым")
            sys.exit(1)

        password = args.password if args.password is not None else getpass.getpass("Введите пароль: ")
        if not password:
            print("Пароль не может быть пустым")
            sys.exit(1)

        existing = cur.execute(
            "SELECT can_upload, can_delete FROM users WHERE username = ?",
            (username,),
        ).fetchone()
        base_upload = existing["can_upload"] if existing else 0
        base_delete = existing["can_delete"] if existing else 0
        can_upload = _resolve_flag(args.admin or args.upload, args.no_upload, base_upload)
        can_delete = _resolve_flag(args.admin or args.delete, args.no_delete, base_delete)

        pw_hash = hash_password(password)
        cur.execute(
            """
            INSERT INTO users (username, password_hash, is_active, created_at, can_upload, can_delete)
            VALUES (?, ?, 1, ?, ?, ?)
            ON CONFLICT(username) DO UPDATE SET
                password_hash = excluded.password_hash,
                is_active = 1,
                can_upload = excluded.can_upload,
                can_delete = excluded.can_delete
            """,
            (username, pw_hash, time.time(), can_upload, can_delete),
        )
        conn.commit()
        print(
            f"Пользователь '{username}' сохранён (upload={bool(can_upload)}, delete={bool(can_delete)})"
        )
    finally:
        conn.close()


if __name__ == "__main__":
    main()
