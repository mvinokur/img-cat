import argparse
import getpass
import os
import secrets
import sys
import time
from auth import hash_password
from config import DB_PATH
from database import ensure_users_table, get_db, get_user_permissions, set_user_permissions
from permissions import (
    ALL_PERMISSIONS,
    DEFAULT_MIGRATED_PERMS,
    ROLE_PRESETS,
    filter_valid_permissions,
)

PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def generate_temp_password(length: int = 12) -> str:
    return "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(length))


def _resolve_flag(yes: bool, no: bool, default: int | None) -> int | None:
    if yes:
        return 1
    if no:
        return 0
    return default


def _parse_perm_csv(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _warn_unknown_perms(items: list[str]) -> None:
    unknown = [p for p in items if p not in ALL_PERMISSIONS]
    if unknown:
        print(f"Внимание: неизвестные ключи прав проигнорированы: {', '.join(unknown)}")


def _apply_perm_updates(
    base_perms: set[str],
    args,
) -> set[str]:
    perms = set(base_perms)
    if args.preset:
        preset = ROLE_PRESETS[args.preset]
        perms = set(preset["permissions"])
    if args.admin:
        perms.update(ALL_PERMISSIONS)
    if args.upload:
        perms.update(("photos.upload", "catalog.upload"))
    if args.no_upload:
        perms.discard("photos.upload")
        perms.discard("catalog.upload")
    if args.delete:
        perms.update(("photos.delete", "catalog.delete"))
    if args.no_delete:
        perms.discard("photos.delete")
        perms.discard("catalog.delete")
    grant_items = _parse_perm_csv(args.grant)
    revoke_items = _parse_perm_csv(args.revoke)
    _warn_unknown_perms(grant_items + revoke_items)
    for k in filter_valid_permissions(grant_items):
        perms.add(k)
    for k in filter_valid_permissions(revoke_items):
        perms.discard(k)
    return perms


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Управление пользователями, правами и паролями каталога"
    )
    parser.add_argument("username", nargs="?", help="Логин пользователя")
    parser.add_argument("password", nargs="?", help="Пароль (если не указан — запросит скрыто)")
    parser.add_argument("--name", help="Отображаемое имя (ФИО)")
    parser.add_argument("--list", action="store_true", help="Показать всех пользователей и права")
    parser.add_argument("--perms", metavar="USER", help="Изменить права/статус/имя без смены пароля")
    parser.add_argument("--reset-password", metavar="USER", help="Сбросить пароль (сгенерировать разовый или ввести) и сбросить сессии")
    parser.add_argument("--random", action="store_true", help="При --reset-password или создании сгенерировать случайный пароль")
    parser.add_argument("--preset", choices=sorted(ROLE_PRESETS.keys()), help="Применить пресет роли")
    parser.add_argument("--grant", metavar="KEYS", help="Добавить права через запятую (напр. tab.admin,catalog.generator)")
    parser.add_argument("--revoke", metavar="KEYS", help="Отобрать права через запятую")
    parser.add_argument("--admin", action="store_true", help="Выдать все права (включая админку и анализ)")
    parser.add_argument("--superadmin", action="store_true", help="Выдать флаг superadmin (защита от самоблокировки)")
    parser.add_argument("--no-superadmin", action="store_true", help="Снять флаг superadmin")
    parser.add_argument("--designer", action="store_true", help="Установить метку «Дизайнер»")
    parser.add_argument("--no-designer", action="store_true", help="Снять метку «Дизайнер»")
    parser.add_argument("--upload", action="store_true", help="Legacy: разрешить photos.upload и catalog.upload")
    parser.add_argument("--no-upload", action="store_true", help="Legacy: запретить photos.upload и catalog.upload")
    parser.add_argument("--delete", action="store_true", help="Legacy: разрешить photos.delete и catalog.delete")
    parser.add_argument("--no-delete", action="store_true", help="Legacy: запретить photos.delete и catalog.delete")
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
                """
                SELECT id, username, display_name, is_active, is_superadmin, is_designer
                FROM users ORDER BY LOWER(username) ASC
                """
            ).fetchall()
            if not rows:
                print("Пользователей нет")
                return
            print(f"{'USER':<18} {'NAME':<24} {'ACT':<4} {'SUP':<4} {'DSG':<4} {'PERMS'}")
            for r in rows:
                perms = get_user_permissions(cur, r["id"])
                name_short = (r["display_name"] or "—")[:22]
                print(
                    f"{r['username']:<18} "
                    f"{name_short:<24} "
                    f"{'да' if r['is_active'] else 'нет':<4} "
                    f"{'да' if r['is_superadmin'] else '—':<4} "
                    f"{'да' if r['is_designer'] else '—':<4} "
                    f"{len(perms)}: {', '.join(perms)}"
                )
            return

        if args.reset_password:
            target = args.reset_password.strip()
            row = cur.execute(
                "SELECT id, username, token_version FROM users WHERE LOWER(username) = LOWER(?)",
                (target,),
            ).fetchone()
            if not row:
                print(f"Пользователь '{target}' не найден")
                sys.exit(1)
            if args.random:
                new_password = generate_temp_password()
            else:
                new_password = args.password if args.password is not None else getpass.getpass("Новый пароль: ")
            if not new_password:
                print("Пароль не может быть пустым")
                sys.exit(1)
            new_tv = int(row["token_version"] or 0) + 1
            cur.execute(
                "UPDATE users SET password_hash = ?, token_version = ? WHERE id = ?",
                (hash_password(new_password), new_tv, row["id"]),
            )
            conn.commit()
            print(f"Пароль '{row['username']}' обновлён, активные сессии сброшены (token_version={new_tv}).")
            if args.random:
                print(f"Новый одноразовый пароль: {new_password}")
            return

        if args.perms:
            target = args.perms.strip()
            row = cur.execute(
                """
                SELECT id, username, display_name, is_active, is_designer, is_superadmin
                FROM users WHERE LOWER(username) = LOWER(?)
                """,
                (target,),
            ).fetchone()
            if not row:
                print(f"Пользователь '{target}' не найден")
                sys.exit(1)

            current_perms = set(get_user_permissions(cur, row["id"]))
            new_perms = _apply_perm_updates(current_perms, args)
            new_active = _resolve_flag(args.active, args.disable, row["is_active"])
            default_desig = 1 if (args.preset and ROLE_PRESETS[args.preset].get("is_designer")) else row["is_designer"]
            new_designer = _resolve_flag(args.designer, args.no_designer, default_desig)
            new_super = _resolve_flag(args.superadmin, args.no_superadmin, row["is_superadmin"])
            if new_super:
                new_perms = set(ALL_PERMISSIONS)
            new_name = args.name.strip() if args.name is not None else (row["display_name"] or "")

            cur.execute(
                """
                UPDATE users
                SET display_name = ?, is_active = ?, is_designer = ?, is_superadmin = ?
                WHERE id = ?
                """,
                (new_name, new_active, new_designer, new_super, row["id"]),
            )
            saved_perms = set_user_permissions(cur, row["id"], new_perms)
            conn.commit()
            print(
                f"Пользователь '{row['username']}' обновлён: "
                f"active={bool(new_active)}, superadmin={bool(new_super)}, "
                f"designer={bool(new_designer)}, perms={len(saved_perms)} ({', '.join(saved_perms)})"
            )
            return

        if not args.username:
            parser.print_help()
            sys.exit(1)

        username = args.username.strip()
        if not username:
            print("Имя пользователя не может быть пустым")
            sys.exit(1)

        if args.random:
            password = generate_temp_password()
        else:
            password = args.password if args.password is not None else getpass.getpass("Введите пароль: ")
        if not password:
            print("Пароль не может быть пустым")
            sys.exit(1)

        existing = cur.execute(
            """
            SELECT id, username, display_name, is_designer, is_superadmin, token_version
            FROM users WHERE LOWER(username) = LOWER(?)
            """,
            (username,),
        ).fetchone()

        if existing:
            base_perms = set(get_user_permissions(cur, existing["id"]))
            new_perms = _apply_perm_updates(base_perms, args)
            default_desig = 1 if (args.preset and ROLE_PRESETS[args.preset].get("is_designer")) else existing["is_designer"]
            is_designer = _resolve_flag(args.designer, args.no_designer, default_desig)
            is_super = _resolve_flag(args.superadmin, args.no_superadmin, existing["is_superadmin"])
            display_name = args.name.strip() if args.name is not None else (existing["display_name"] or "")
            new_tv = int(existing["token_version"] or 0) + 1
            cur.execute(
                """
                UPDATE users
                SET display_name = ?, password_hash = ?, is_active = 1,
                    is_designer = ?, is_superadmin = ?, token_version = ?
                WHERE id = ?
                """,
                (display_name, hash_password(password), is_designer, is_super, new_tv, existing["id"]),
            )
            user_id = existing["id"]
            saved_username = existing["username"]
        else:
            base_perms = set(DEFAULT_MIGRATED_PERMS) if not (args.preset or args.admin or args.grant) else set()
            new_perms = _apply_perm_updates(base_perms, args)
            default_desig = 1 if (args.preset and ROLE_PRESETS[args.preset].get("is_designer")) else 0
            is_designer = _resolve_flag(args.designer, args.no_designer, default_desig)
            is_super = _resolve_flag(args.superadmin, args.no_superadmin, 0)
            display_name = args.name.strip() if args.name is not None else ""
            cur.execute(
                """
                INSERT INTO users (
                    username, display_name, password_hash, is_active, created_at,
                    token_version, is_designer, is_superadmin, permissions_migrated,
                    can_upload, can_delete
                )
                VALUES (?, ?, ?, 1, ?, 0, ?, ?, 1, 0, 0)
                """,
                (username, display_name, hash_password(password), time.time(), is_designer, is_super),
            )
            user_id = cur.lastrowid
            saved_username = username

        if is_super:
            new_perms = set(ALL_PERMISSIONS)
        saved_perms = set_user_permissions(cur, user_id, new_perms)
        conn.commit()
        print(
            f"Пользователь '{saved_username}' сохранён "
            f"(superadmin={bool(is_super)}, designer={bool(is_designer)}, "
            f"perms={len(saved_perms)}: {', '.join(saved_perms)})"
        )
        if args.random:
            print(f"Одноразовый пароль: {password}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
