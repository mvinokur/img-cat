"""backend/admin.py — API панели администратора (управление пользователями, правами, аудит и инструменты)."""

from __future__ import annotations

import re
import secrets
import sqlite3
import time
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from auth import (
    MIN_PASSWORD_LENGTH,
    has_permission,
    hash_password,
    require_perm,
    set_session_cookie,
)
from catalogs import (
    format_file_size,
    is_pypdf_available,
    recount_all_pages,
)
from config import CATALOG_SYNC_COOLDOWN_SEC
from database import (
    get_db,
    get_user_permissions,
    log_admin_action,
    set_user_permissions,
)
from permissions import (
    ALL_PERMISSIONS,
    DEFAULT_MIGRATED_PERMS,
    ROLE_PRESETS,
    filter_valid_permissions,
    permission_label,
    serialize_registry,
)

PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
USERNAME_RE = re.compile(r"^[A-Za-zА-Яа-яЁё0-9._-]{2,64}$")
MAX_BULK_USERS = 200

_INVISIBLE_CHARS_RE = re.compile(r"[\uFEFF\u200B-\u200F\u2060\uFFFD\x00-\x1F\x7F-\x9F]")
_LEADING_INDEX_RE = re.compile(r"^\s*\d+[.)]\s+")

_RU_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
}

router = APIRouter(prefix="/api/admin", tags=["admin"])


def _clean_display_name(raw: str) -> str:
    s = _INVISIBLE_CHARS_RE.sub("", str(raw or "")).replace("\u00A0", " ")
    s = _LEADING_INDEX_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip(" ,;\t\r\n")
    return s[:120]


def _transliterate_token(token: str) -> str:
    out: list[str] = []
    for ch in token.lower():
        if ch in _RU_TRANSLIT:
            out.append(_RU_TRANSLIT[ch])
        elif ("a" <= ch <= "z") or ("0" <= ch <= "9") or ch in ("-", "_"):
            out.append(ch)
    res = "".join(out)
    res = re.sub(r"[-_]{2,}", "-", res).strip(".-_")
    return res


def _name_to_login(display_name: str) -> str:
    """Преобразует 'Иван Петров' -> 'i.petrov', 'Алексей' -> 'aleksey'."""
    parts = [p for p in re.split(r"\s+", _clean_display_name(display_name)) if p]
    if not parts:
        return ""
    trans_parts = [_transliterate_token(p) for p in parts]
    trans_parts = [p for p in trans_parts if p]
    if not trans_parts:
        return ""
    if len(trans_parts) == 1:
        login = trans_parts[0]
    else:
        # Для 2+ слов: инициал первого слова (имя) + точка + последнее слово (фамилия)
        first_initial = trans_parts[0][0]
        last_name = trans_parts[-1]
        # Сохраняем многобуквенный инициал только для ё/ж/ц/ч/ш/щ/ю/я/х
        raw_first_ch = parts[0][0].lower()
        if raw_first_ch in ("ж", "х", "ц", "ч", "ш", "щ", "ю", "я"):
            first_initial = _RU_TRANSLIT.get(raw_first_ch, first_initial)
        login = f"{first_initial}.{last_name}"
    login = re.sub(r"\.{2,}", ".", login).strip(".-_")
    return login[:64].strip(".-_")


def _parse_bulk_names_lines(names_text: str) -> list[dict]:
    rows: list[dict] = []
    for raw_line in re.split(r"[\r\n]+", str(names_text or "")):
        cleaned = _clean_display_name(raw_line)
        if not cleaned:
            continue
        rows.append({
            "display_name": cleaned,
            "username": _name_to_login(cleaned),
        })
    return rows


def _load_existing_users_list(cur) -> list[dict]:
    rows = cur.execute(
        "SELECT username, display_name FROM users ORDER BY LOWER(username) ASC"
    ).fetchall()
    return [
        {"username": r["username"], "display_name": r["display_name"] or ""}
        for r in rows
    ]


def _generate_temp_password(length: int = 12) -> str:
    return "".join(secrets.choice(PASSWORD_ALPHABET) for _ in range(length))


def _validate_username(raw: str) -> str:
    uname = (raw or "").strip()
    if not uname:
        raise HTTPException(status_code=400, detail="Логин не может быть пустым")
    if not USERNAME_RE.fullmatch(uname):
        raise HTTPException(
            status_code=400,
            detail="Логин должен быть длиной 2–64 символа и содержать только буквы, цифры, точку, дефис или подчёркивание",
        )
    return uname


def _validate_password(raw: str) -> str:
    if not raw or not raw.strip():
        raise HTTPException(status_code=400, detail="Пароль не может быть пустым")
    if len(raw) < MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Пароль должен содержать не менее {MIN_PASSWORD_LENGTH} символов",
        )
    return raw


def _serialize_admin_user(cur, row) -> dict:
    is_super = bool(row["is_superadmin"])
    perms = sorted(ALL_PERMISSIONS) if is_super else get_user_permissions(cur, row["id"])
    return {
        "id": int(row["id"]),
        "username": row["username"],
        "display_name": row["display_name"] or "",
        "is_active": bool(row["is_active"]),
        "is_designer": bool(row["is_designer"]),
        "is_superadmin": is_super,
        "created_at": row["created_at"],
        "last_login_at": row["last_login_at"],
        "token_version": int(row["token_version"] or 0),
        "permissions": perms,
        "permissions_count": len(perms),
    }


def _fetch_user_row(cur, user_id: int):
    row = cur.execute(
        """
        SELECT id, username, display_name, is_active, created_at,
               last_login_at, token_version, is_designer, is_superadmin
        FROM users
        WHERE id = ?
        """,
        (user_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    return row


def _check_can_manage_target(actor: dict, target_row) -> None:
    if bool(target_row["is_superadmin"]) and not bool(actor.get("is_superadmin")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Изменять аккаунт superadmin может только другой superadmin",
        )


def _count_other_active_superadmins(cur, exclude_user_id: int) -> int:
    row = cur.execute(
        """
        SELECT COUNT(*) AS cnt FROM users
        WHERE is_active = 1 AND is_superadmin = 1 AND id != ?
        """,
        (exclude_user_id,),
    ).fetchone()
    return int(row["cnt"] or 0)


def _count_other_active_admins(cur, exclude_user_id: int) -> int:
    row = cur.execute(
        """
        SELECT COUNT(DISTINCT u.id) AS cnt
        FROM users u
        LEFT JOIN user_permissions p ON p.user_id = u.id AND p.perm_key = 'tab.admin'
        WHERE u.is_active = 1 AND (p.perm_key IS NOT NULL OR u.is_superadmin = 1) AND u.id != ?
        """,
        (exclude_user_id,),
    ).fetchone()
    return int(row["cnt"] or 0)


def _compute_users_stats(cur) -> dict:
    total_row = cur.execute(
        """
        SELECT
            COUNT(*) AS total,
            COALESCE(SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END), 0) AS active,
            COALESCE(SUM(CASE WHEN is_active = 0 THEN 1 ELSE 0 END), 0) AS disabled,
            COALESCE(SUM(CASE WHEN is_designer = 1 THEN 1 ELSE 0 END), 0) AS designers,
            COALESCE(SUM(CASE WHEN is_superadmin = 1 THEN 1 ELSE 0 END), 0) AS superadmins
        FROM users
        """
    ).fetchone()
    admins_row = cur.execute(
        """
        SELECT COUNT(DISTINCT u.id) AS cnt
        FROM users u
        LEFT JOIN user_permissions p ON p.user_id = u.id AND p.perm_key = 'tab.admin'
        WHERE p.perm_key IS NOT NULL OR u.is_superadmin = 1
        """
    ).fetchone()
    return {
        "total": int(total_row["total"] or 0),
        "active": int(total_row["active"] or 0),
        "disabled": int(total_row["disabled"] or 0),
        "designers": int(total_row["designers"] or 0),
        "admins": int(admins_row["cnt"] or 0),
        "superadmins": int(total_row["superadmins"] or 0),
    }


def _format_perm_diff(old_perms: list[str], new_perms: list[str]) -> str:
    old_set = set(old_perms)
    new_set = set(new_perms)
    added = sorted(new_set - old_set)
    removed = sorted(old_set - new_set)
    parts: list[str] = []
    if added:
        if len(added) <= 3:
            labels = ", ".join(permission_label(k) for k in added)
            parts.append(f"+{len(added)} ({labels})")
        else:
            parts.append(f"+{len(added)} прав")
    if removed:
        if len(removed) <= 3:
            labels = ", ".join(permission_label(k) for k in removed)
            parts.append(f"−{len(removed)} ({labels})")
        else:
            parts.append(f"−{len(removed)} прав")
    return "; ".join(parts)


# ============================================================================
# СХЕМЫ ЗАПРОСОВ
# ============================================================================

class CreateUserPayload(BaseModel):
    username: str
    display_name: str = ""
    password: str = ""
    generate_password: bool = True
    permissions: Optional[List[str]] = None
    preset: Optional[str] = None
    is_designer: bool = False
    is_superadmin: bool = False
    is_active: bool = True


class UpdateUserPayload(BaseModel):
    display_name: Optional[str] = None
    is_active: Optional[bool] = None
    is_designer: Optional[bool] = None
    is_superadmin: Optional[bool] = None
    permissions: Optional[List[str]] = None


class ResetPasswordPayload(BaseModel):
    new_password: str = ""
    generate_password: bool = True


class BulkPreviewPayload(BaseModel):
    names_text: str = ""


class BulkUserItem(BaseModel):
    username: str
    display_name: str = ""


class BulkCreateUsersPayload(BaseModel):
    users: List[BulkUserItem]
    permissions: Optional[List[str]] = None
    preset: Optional[str] = None
    is_designer: bool = False
    is_superadmin: bool = False
    is_active: bool = True


# ============================================================================
# ЭНДПОИНТЫ
# ============================================================================

@router.get("/registry")
def admin_registry(_: dict = Depends(require_perm("tab.admin"))):
    return {
        **serialize_registry(),
        "min_password_length": MIN_PASSWORD_LENGTH,
        "all_permissions_count": len(ALL_PERMISSIONS),
    }


@router.get("/users")
def admin_list_users(
    q: str = Query("", max_length=100),
    status_filter: str = Query("all", alias="status"),
    _: dict = Depends(require_perm("tab.admin")),
):
    conn = get_db()
    try:
        cur = conn.cursor()
        where_clauses = ["1=1"]
        params: list = []

        if status_filter == "active":
            where_clauses.append("is_active = 1")
        elif status_filter == "disabled":
            where_clauses.append("is_active = 0")

        if q.strip():
            needle = q.strip().lower()
            # SQLite LOWER() не всегда корректно работает с кириллицей, поэтому фильтруем точно в Python
            rows = cur.execute(
                f"""
                SELECT id, username, display_name, is_active, created_at,
                       last_login_at, token_version, is_designer, is_superadmin
                FROM users
                WHERE {' AND '.join(where_clauses)}
                ORDER BY is_active DESC, is_superadmin DESC, LOWER(username) ASC
                """,
                params,
            ).fetchall()
            items = [
                _serialize_admin_user(cur, r)
                for r in rows
                if needle in (r["username"] or "").lower()
                or needle in (r["display_name"] or "").lower()
            ]
        else:
            rows = cur.execute(
                f"""
                SELECT id, username, display_name, is_active, created_at,
                       last_login_at, token_version, is_designer, is_superadmin
                FROM users
                WHERE {' AND '.join(where_clauses)}
                ORDER BY is_active DESC, is_superadmin DESC, LOWER(username) ASC
                """,
                params,
            ).fetchall()
            items = [_serialize_admin_user(cur, r) for r in rows]

        return {
            "items": items,
            "stats": _compute_users_stats(cur),
        }
    finally:
        conn.close()


@router.post("/users/bulk-preview")
def admin_bulk_preview_users(
    payload: BulkPreviewPayload,
    _: dict = Depends(require_perm("tab.admin")),
):
    rows = _parse_bulk_names_lines(payload.names_text)
    if len(rows) > MAX_BULK_USERS:
        raise HTTPException(
            status_code=400,
            detail=f"За один раз можно добавить не более {MAX_BULK_USERS} пользователей (сейчас строк: {len(rows)})",
        )
    conn = get_db()
    try:
        existing_users = _load_existing_users_list(conn.cursor())
    finally:
        conn.close()
    return {
        "rows": rows,
        "existing_users": existing_users,
        "max_bulk_users": MAX_BULK_USERS,
    }


@router.post("/users/bulk")
def admin_bulk_create_users(
    payload: BulkCreateUsersPayload,
    actor: dict = Depends(require_perm("tab.admin")),
):
    if payload.is_superadmin and not bool(actor.get("is_superadmin")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Выдавать статус superadmin может только другой superadmin",
        )
    if not payload.users:
        raise HTTPException(status_code=400, detail="Список пользователей пуст")
    if len(payload.users) > MAX_BULK_USERS:
        raise HTTPException(
            status_code=400,
            detail=f"За один раз можно создать не более {MAX_BULK_USERS} пользователей",
        )

    if payload.is_superadmin:
        final_perms = sorted(ALL_PERMISSIONS)
    elif payload.permissions is not None:
        final_perms = filter_valid_permissions(payload.permissions)
    elif payload.preset and payload.preset in ROLE_PRESETS:
        final_perms = filter_valid_permissions(ROLE_PRESETS[payload.preset]["permissions"])
    else:
        final_perms = filter_valid_permissions(DEFAULT_MIGRATED_PERMS)

    prepared: list[tuple[str, str]] = []
    seen_lower: dict[str, int] = {}
    conflicts: list[dict] = []

    conn = get_db()
    try:
        cur = conn.cursor()
        existing_users = _load_existing_users_list(cur)
        existing_map = {u["username"].lower(): u for u in existing_users}

        for idx, item in enumerate(payload.users):
            uname = str(item.username or "").strip()
            dname = _clean_display_name(item.display_name)
            prepared.append((uname, dname))

            if not uname or not USERNAME_RE.fullmatch(uname):
                conflicts.append({
                    "index": idx,
                    "username": uname,
                    "reason": "invalid",
                    "message": "Логин должен быть 2–64 символа (буквы, цифры, . _ -)",
                })
                continue

            low = uname.lower()
            if low in existing_map:
                ex = existing_map[low]
                conflicts.append({
                    "index": idx,
                    "username": uname,
                    "reason": "exists",
                    "existing_username": ex["username"],
                    "existing_name": ex["display_name"],
                    "message": f"Логин «{ex['username']}» уже занят в базе",
                })
                continue

            if low in seen_lower:
                conflicts.append({
                    "index": idx,
                    "username": uname,
                    "reason": "duplicate",
                    "first_index": seen_lower[low],
                    "message": f"Повторяется со строкой #{seen_lower[low] + 1}",
                })
                continue

            seen_lower[low] = idx

        if conflicts:
            return JSONResponse(
                status_code=409,
                content={
                    "detail": (
                        f"Список не создан: найдено проблемных логинов ({len(conflicts)}). "
                        "Исправьте все конфликты и повторите попытку."
                    ),
                    "conflicts": conflicts,
                    "existing_users": existing_users,
                },
            )

        now_ts = time.time()
        created: list[dict] = []
        created_usernames: list[str] = []
        try:
            for uname, dname in prepared:
                raw_pw = _generate_temp_password(12)
                cur.execute(
                    """
                    INSERT INTO users (
                        username, display_name, password_hash, is_active, created_at,
                        token_version, is_designer, is_superadmin, permissions_migrated,
                        can_upload, can_delete
                    )
                    VALUES (?, ?, ?, ?, ?, 0, ?, ?, 1, 0, 0)
                    """,
                    (
                        uname,
                        dname,
                        hash_password(raw_pw),
                        1 if payload.is_active else 0,
                        now_ts,
                        1 if payload.is_designer else 0,
                        1 if payload.is_superadmin else 0,
                    ),
                )
                new_id = int(cur.lastrowid)
                set_user_permissions(cur, new_id, final_perms)
                created.append({
                    "id": new_id,
                    "username": uname,
                    "display_name": dname,
                    "password": raw_pw,
                })
                created_usernames.append(uname)

            preview_logins = ", ".join(created_usernames[:8])
            if len(created_usernames) > 8:
                preview_logins += f" и ещё {len(created_usernames) - 8}"

            details_parts = [f"логины: {preview_logins}", f"прав: {len(final_perms)}"]
            if payload.is_superadmin:
                details_parts.append("superadmin (все права)")
            if payload.is_designer:
                details_parts.append("дизайнер")
            if not payload.is_active:
                details_parts.append("созданы отключёнными")

            log_admin_action(
                conn,
                action="users_bulk_created",
                actor_username=actor["username"],
                target_username=f"{len(created)} польз.",
                details="; ".join(details_parts),
                created_at=now_ts,
            )
            conn.commit()
        except sqlite3.IntegrityError:
            conn.rollback()
            fresh_existing = _load_existing_users_list(cur)
            return JSONResponse(
                status_code=409,
                content={
                    "detail": "Один из логинов только что был занят. Проверьте список и попробуйте снова.",
                    "conflicts": [],
                    "existing_users": fresh_existing,
                },
            )

        return {
            "status": "ok",
            "count": len(created),
            "created": created,
        }
    finally:
        conn.close()


@router.post("/users")
def admin_create_user(
    payload: CreateUserPayload,
    actor: dict = Depends(require_perm("tab.admin")),
):
    username = _validate_username(payload.username)
    display_name = (payload.display_name or "").strip()[:120]

    if payload.is_superadmin and not bool(actor.get("is_superadmin")):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Выдавать статус superadmin может только другой superadmin",
        )

    generated_password: str | None = None
    if payload.generate_password:
        raw_password = _generate_temp_password(12)
        generated_password = raw_password
    else:
        raw_password = _validate_password(payload.password)

    if payload.is_superadmin:
        final_perms = sorted(ALL_PERMISSIONS)
    elif payload.permissions is not None:
        final_perms = filter_valid_permissions(payload.permissions)
    elif payload.preset and payload.preset in ROLE_PRESETS:
        final_perms = filter_valid_permissions(ROLE_PRESETS[payload.preset]["permissions"])
    else:
        final_perms = filter_valid_permissions(DEFAULT_MIGRATED_PERMS)

    conn = get_db()
    try:
        cur = conn.cursor()
        existing = cur.execute(
            "SELECT username FROM users WHERE LOWER(username) = LOWER(?) LIMIT 1",
            (username,),
        ).fetchone()
        if existing:
            raise HTTPException(
                status_code=409,
                detail=f"Пользователь с логином «{existing['username']}» уже существует",
            )

        now_ts = time.time()
        cur.execute(
            """
            INSERT INTO users (
                username, display_name, password_hash, is_active, created_at,
                token_version, is_designer, is_superadmin, permissions_migrated,
                can_upload, can_delete
            )
            VALUES (?, ?, ?, ?, ?, 0, ?, ?, 1, 0, 0)
            """,
            (
                username,
                display_name,
                hash_password(raw_password),
                1 if payload.is_active else 0,
                now_ts,
                1 if payload.is_designer else 0,
                1 if payload.is_superadmin else 0,
            ),
        )
        new_id = int(cur.lastrowid)
        saved_perms = set_user_permissions(cur, new_id, final_perms)

        details_parts = [f"прав: {len(saved_perms)}"]
        if payload.is_superadmin:
            details_parts.append("superadmin")
        if payload.is_designer:
            details_parts.append("дизайнер")
        if not payload.is_active:
            details_parts.append("создан отключённым")
        if generated_password:
            details_parts.append("временный пароль")

        log_admin_action(
            conn,
            action="user_created",
            actor_username=actor["username"],
            target_username=username,
            details=", ".join(details_parts),
            created_at=now_ts,
        )
        conn.commit()
        created_row = _fetch_user_row(cur, new_id)
        return {
            "status": "ok",
            "user": _serialize_admin_user(cur, created_row),
            "generated_password": generated_password,
        }
    finally:
        conn.close()


@router.patch("/users/{user_id}")
def admin_update_user(
    user_id: int,
    payload: UpdateUserPayload,
    actor: dict = Depends(require_perm("tab.admin")),
):
    conn = get_db()
    try:
        cur = conn.cursor()
        target = _fetch_user_row(cur, user_id)
        _check_can_manage_target(actor, target)

        is_self = int(target["id"]) == int(actor["id"])
        old_perms = get_user_permissions(cur, user_id)
        old_active = bool(target["is_active"])
        old_designer = bool(target["is_designer"])
        old_super = bool(target["is_superadmin"])
        old_name = target["display_name"] or ""

        new_name = old_name if payload.display_name is None else payload.display_name.strip()[:120]
        new_active = old_active if payload.is_active is None else bool(payload.is_active)
        new_designer = old_designer if payload.is_designer is None else bool(payload.is_designer)
        new_super = old_super if payload.is_superadmin is None else bool(payload.is_superadmin)
        if new_super:
            new_perms = sorted(ALL_PERMISSIONS)
        else:
            new_perms = old_perms if payload.permissions is None else filter_valid_permissions(payload.permissions)

        if new_super != old_super and not bool(actor.get("is_superadmin")):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Менять статус superadmin может только другой superadmin",
            )

        if is_self:
            if not new_active:
                raise HTTPException(status_code=400, detail="Нельзя отключить собственный аккаунт")
            if "tab.admin" not in new_perms:
                raise HTTPException(status_code=400, detail="Нельзя снять у себя доступ к вкладке «Админка»")
            if old_super and not new_super:
                raise HTTPException(status_code=400, detail="Нельзя снять у себя статус superadmin")

        if old_super and old_active and (not new_super or not new_active):
            if _count_other_active_superadmins(cur, user_id) == 0:
                raise HTTPException(
                    status_code=400,
                    detail="В системе должен оставаться хотя бы один активный superadmin",
                )

        had_admin = old_super or ("tab.admin" in old_perms)
        has_admin_now = new_super or ("tab.admin" in new_perms)
        if old_active and had_admin and (not new_active or not has_admin_now):
            if _count_other_active_admins(cur, user_id) == 0:
                raise HTTPException(
                    status_code=400,
                    detail="В системе должен оставаться хотя бы один активный администратор с доступом к «Админке»",
                )

        changes: list[str] = []
        if new_name != old_name:
            changes.append(f"имя: «{old_name or '—'}» → «{new_name or '—'}»")
        if new_active != old_active:
            changes.append("активирован" if new_active else "отключён (сессии сброшены)")
        if new_designer != old_designer:
            changes.append("метка «Дизайнер» выдана" if new_designer else "метка «Дизайнер» снята")
        if new_super != old_super:
            changes.append("статус superadmin выдан" if new_super else "статус superadmin снят")
        perm_diff = _format_perm_diff(old_perms, new_perms)
        if new_super and not old_super:
            changes.append("автоматически выданы все права (superadmin)")
        elif perm_diff:
            changes.append(f"права: {perm_diff}")

        new_tv = int(target["token_version"] or 0)
        if old_active and not new_active:
            new_tv += 1

        cur.execute(
            """
            UPDATE users
            SET display_name = ?, is_active = ?, is_designer = ?, is_superadmin = ?, token_version = ?
            WHERE id = ?
            """,
            (
                new_name,
                1 if new_active else 0,
                1 if new_designer else 0,
                1 if new_super else 0,
                new_tv,
                user_id,
            ),
        )
        set_user_permissions(cur, user_id, new_perms)

        if changes:
            log_admin_action(
                conn,
                action="user_updated",
                actor_username=actor["username"],
                target_username=target["username"],
                details="; ".join(changes),
            )
        conn.commit()
        updated_row = _fetch_user_row(cur, user_id)
        return {
            "status": "ok",
            "user": _serialize_admin_user(cur, updated_row),
            "is_self": is_self,
            "changed": bool(changes),
        }
    finally:
        conn.close()


@router.post("/users/{user_id}/reset-password")
def admin_reset_password(
    user_id: int,
    payload: ResetPasswordPayload,
    response: Response,
    actor: dict = Depends(require_perm("tab.admin")),
):
    generated_password: str | None = None
    if payload.generate_password:
        raw_password = _generate_temp_password(12)
        generated_password = raw_password
    else:
        raw_password = _validate_password(payload.new_password)

    conn = get_db()
    try:
        cur = conn.cursor()
        target = _fetch_user_row(cur, user_id)
        _check_can_manage_target(actor, target)

        is_self = int(target["id"]) == int(actor["id"])
        new_tv = int(target["token_version"] or 0) + 1
        cur.execute(
            "UPDATE users SET password_hash = ?, token_version = ? WHERE id = ?",
            (hash_password(raw_password), new_tv, user_id),
        )
        log_admin_action(
            conn,
            action="password_reset",
            actor_username=actor["username"],
            target_username=target["username"],
            details="временный пароль, сессии сброшены" if generated_password else "пароль задан вручную, сессии сброшены",
        )
        conn.commit()

        if is_self:
            set_session_cookie(response, target["username"], new_tv)

        return {
            "status": "ok",
            "username": target["username"],
            "generated_password": generated_password,
            "sessions_reset": True,
            "is_self": is_self,
        }
    finally:
        conn.close()


@router.post("/users/{user_id}/revoke-sessions")
def admin_revoke_sessions(
    user_id: int,
    response: Response,
    actor: dict = Depends(require_perm("tab.admin")),
):
    conn = get_db()
    try:
        cur = conn.cursor()
        target = _fetch_user_row(cur, user_id)
        _check_can_manage_target(actor, target)

        is_self = int(target["id"]) == int(actor["id"])
        new_tv = int(target["token_version"] or 0) + 1
        cur.execute("UPDATE users SET token_version = ? WHERE id = ?", (new_tv, user_id))
        log_admin_action(
            conn,
            action="sessions_revoked",
            actor_username=actor["username"],
            target_username=target["username"],
            details="завершены все другие сессии" if is_self else "завершены все активные сессии",
        )
        conn.commit()

        if is_self:
            set_session_cookie(response, target["username"], new_tv)

        return {
            "status": "ok",
            "username": target["username"],
            "is_self": is_self,
        }
    finally:
        conn.close()


@router.delete("/users/{user_id}")
def admin_delete_user(
    user_id: int,
    actor: dict = Depends(require_perm("tab.admin")),
):
    conn = get_db()
    try:
        cur = conn.cursor()
        target = _fetch_user_row(cur, user_id)
        _check_can_manage_target(actor, target)

        if int(target["id"]) == int(actor["id"]):
            raise HTTPException(status_code=400, detail="Нельзя удалить собственный аккаунт")

        target_perms = get_user_permissions(cur, user_id)
        if bool(target["is_superadmin"]) and bool(target["is_active"]):
            if _count_other_active_superadmins(cur, user_id) == 0:
                raise HTTPException(
                    status_code=400,
                    detail="Нельзя удалить последнего активного superadmin",
                )

        if bool(target["is_active"]) and (bool(target["is_superadmin"]) or "tab.admin" in target_perms):
            if _count_other_active_admins(cur, user_id) == 0:
                raise HTTPException(
                    status_code=400,
                    detail="Нельзя удалить последнего активного администратора с доступом к «Админке»",
                )

        deleted_username = target["username"]
        cur.execute("DELETE FROM users WHERE id = ?", (user_id,))
        log_admin_action(
            conn,
            action="user_deleted",
            actor_username=actor["username"],
            target_username=deleted_username,
            details="аккаунт и права удалены (история в журналах сохранена)",
        )
        conn.commit()
        return {"status": "ok", "deleted_id": user_id, "username": deleted_username}
    finally:
        conn.close()


@router.get("/audit")
def admin_audit_log(
    limit: int = Query(100, ge=1, le=300),
    _: dict = Depends(require_perm("tab.admin")),
):
    conn = get_db()
    try:
        cur = conn.cursor()
        rows = cur.execute(
            """
            SELECT id, actor_username, target_username, action, details, created_at
            FROM admin_audit_log
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return {"items": [dict(r) for r in rows]}
    finally:
        conn.close()


@router.get("/system")
def admin_system_info(_: dict = Depends(require_perm("tab.admin"))):
    conn = get_db()
    try:
        cur = conn.cursor()
        users_stats = _compute_users_stats(cur)

        prod_row = cur.execute("SELECT COUNT(*) AS cnt FROM products").fetchone()
        media_row = cur.execute(
            """
            SELECT
                COUNT(*) AS total_angles,
                COALESCE(SUM(CASE WHEN jpg_path IS NOT NULL THEN 1 ELSE 0 END), 0) AS total_jpg,
                COALESCE(SUM(CASE WHEN png_path IS NOT NULL THEN 1 ELSE 0 END), 0) AS total_png
            FROM media_angles
            """
        ).fetchone()
        cat_row = cur.execute(
            """
            SELECT
                COUNT(*) AS total,
                COALESCE(SUM(COALESCE(page_count, 0)), 0) AS pages,
                COALESCE(SUM(file_size), 0) AS total_size
            FROM catalog_pdfs
            """
        ).fetchone()
        full_row = cur.execute("SELECT * FROM full_catalog_meta WHERE id = 1").fetchone()
        act_cnt = cur.execute("SELECT COUNT(*) AS cnt FROM activity_log").fetchone()["cnt"]
        aud_cnt = cur.execute("SELECT COUNT(*) AS cnt FROM admin_audit_log").fetchone()["cnt"]
    finally:
        conn.close()

    decoder_info = {
        "available": False,
        "version": None,
        "encoders_count": 0,
        "lookups_count": 0,
    }
    try:
        import decoder as dec_mod

        dec_ok = dec_mod._ensure_loaded()
        decoder_info = {
            "available": bool(dec_ok),
            "version": dec_mod._cache.get("release_version"),
            "encoders_count": len(dec_mod._cache.get("encoders") or []),
            "lookups_count": len(dec_mod._cache.get("lookup_tables") or []),
        }
    except Exception:
        pass

    full_info = {
        "exists": bool(full_row),
        "filename": full_row["filename"] if full_row else "",
        "size_human": format_file_size(full_row["file_size"]) if full_row else "0 Б",
        "page_count": full_row["page_count"] if full_row else None,
        "file_mtime": full_row["file_mtime"] if full_row else 0,
        "version_code": full_row["version_code"] if full_row else None,
    }

    return {
        "users": users_stats,
        "photos": {
            "products": int(prod_row["cnt"] or 0),
            "angles": int(media_row["total_angles"] or 0),
            "jpg": int(media_row["total_jpg"] or 0),
            "png": int(media_row["total_png"] or 0),
        },
        "catalogs": {
            "total": int(cat_row["total"] or 0),
            "pages": int(cat_row["pages"] or 0),
            "size_human": format_file_size(cat_row["total_size"]),
            "pypdf_available": is_pypdf_available(),
            "sync_cooldown_sec": CATALOG_SYNC_COOLDOWN_SEC,
        },
        "full_catalog": full_info,
        "decoder": decoder_info,
        "logs": {
            "activity_log_count": int(act_cnt or 0),
            "admin_audit_count": int(aud_cnt or 0),
        },
    }


@router.post("/catalogs/recount-pages")
async def admin_recount_catalog_pages(actor: dict = Depends(require_perm("tab.admin"))):
    if not has_permission(actor, "catalog.upload"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Недостаточно прав: {permission_label('catalog.upload')}",
        )
    report = await run_in_threadpool(recount_all_pages)
    conn = get_db()
    try:
        log_admin_action(
            conn,
            action="catalogs_recounted",
            actor_username=actor["username"],
            target_username="PDF-каталоги",
            details=(
                f"всего: {report.get('total', 0)}, "
                f"изменено: {report.get('updated', 0)}, "
                f"ошибок: {len(report.get('errors') or [])}"
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return report
