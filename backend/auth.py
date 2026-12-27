import hashlib
import hmac
import os
import time
from fastapi import Depends, HTTPException, Request, Response, status
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from config import DB_PATH
from database import get_db, get_user_permissions
from permissions import ALL_PERMISSIONS, permission_label

COOKIE_NAME = "catalog_session"
MAX_AGE_SECONDS = 60 * 60 * 24 * 30  # 30 дней
MIN_PASSWORD_LENGTH = 6


def _get_secret_key() -> str:
    env_key = os.environ.get("CATALOG_SECRET_KEY")
    if env_key:
        return env_key
    key_file = os.path.join(os.path.dirname(DB_PATH), ".secret_key")
    os.makedirs(os.path.dirname(key_file), exist_ok=True)
    if os.path.exists(key_file):
        with open(key_file, "r", encoding="utf-8") as f:
            return f.read().strip()
    generated = os.urandom(32).hex()
    with open(key_file, "w", encoding="utf-8") as f:
        f.write(generated)
    os.chmod(key_file, 0o600)
    return generated


_serializer = URLSafeTimedSerializer(_get_secret_key(), salt="catalog-auth-v1")


def hash_password(password: str, salt: bytes | None = None) -> str:
    if salt is None:
        salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return f"{salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        salt_hex, dk_hex = stored_hash.split("$", 1)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(dk_hex)
    except ValueError:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return hmac.compare_digest(actual, expected)


def _user_dict_from_row(cur, row) -> dict:
    is_super = bool(row["is_superadmin"])
    perms = sorted(ALL_PERMISSIONS) if is_super else get_user_permissions(cur, row["id"])
    perm_set = set(perms)
    return {
        "id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"] or "",
        "is_active": bool(row["is_active"]),
        "is_designer": bool(row["is_designer"]),
        "is_superadmin": is_super,
        "token_version": int(row["token_version"] or 0),
        "last_login_at": row["last_login_at"],
        "permissions": perms,
        "can_upload": is_super or ("photos.upload" in perm_set),
        "can_delete": is_super or ("photos.delete" in perm_set),
    }


def serialize_user_for_client(user: dict) -> dict:
    return {
        "username": user["username"],
        "display_name": user.get("display_name") or "",
        "is_designer": bool(user.get("is_designer")),
        "is_superadmin": bool(user.get("is_superadmin")),
        "permissions": list(user.get("permissions") or []),
        "can_upload": bool(user.get("can_upload")),
        "can_delete": bool(user.get("can_delete")),
    }


def authenticate_user(username: str, password: str) -> dict | None:
    clean_username = username.strip()
    if not clean_username or not password:
        return None
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, username, display_name, password_hash, is_active,
                   last_login_at, token_version, is_designer, is_superadmin
            FROM users
            WHERE LOWER(username) = LOWER(?)
            LIMIT 1
            """,
            (clean_username,),
        )
        row = cur.fetchone()
        if not row or not row["is_active"]:
            return None
        if not verify_password(password, row["password_hash"]):
            return None
        now_ts = time.time()
        cur.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now_ts, row["id"]))
        conn.commit()
        user_dict = _user_dict_from_row(cur, row)
        user_dict["last_login_at"] = now_ts
        return user_dict
    finally:
        conn.close()


def change_own_password(user_id: int, current_password: str, new_password: str) -> dict:
    """Проверяет текущий пароль, сохраняет новый и увеличивает token_version."""
    if not current_password:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Введите текущий пароль")
    if not new_password or not new_password.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Новый пароль не может быть пустым")
    if len(new_password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Новый пароль должен содержать не менее {MIN_PASSWORD_LENGTH} символов",
        )

    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, username, display_name, password_hash, is_active,
                   last_login_at, token_version, is_designer, is_superadmin
            FROM users WHERE id = ?
            """,
            (user_id,),
        )
        row = cur.fetchone()
        if not row or not row["is_active"]:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Пользователь отключён или удалён")
        if not verify_password(current_password, row["password_hash"]):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Текущий пароль указан неверно")

        new_hash = hash_password(new_password)
        new_tv = int(row["token_version"] or 0) + 1
        cur.execute(
            "UPDATE users SET password_hash = ?, token_version = ? WHERE id = ?",
            (new_hash, new_tv, row["id"]),
        )
        conn.commit()
        user_dict = _user_dict_from_row(cur, row)
        user_dict["token_version"] = new_tv
        return user_dict
    finally:
        conn.close()


def set_session_cookie(response: Response, username: str, token_version: int = 0) -> None:
    token = _serializer.dumps({"u": username, "tv": int(token_version)})
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=False,  # Локальная сеть работает по HTTP
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=COOKIE_NAME, path="/")


def get_current_user(request: Request) -> dict:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="Требуется вход"
        )
    try:
        data = _serializer.loads(token, max_age=MAX_AGE_SECONDS)
        username = data.get("u")
        if not username:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail="Неверная сессия"
            )
        cookie_tv = int(data.get("tv", 0))
    except (SignatureExpired, BadSignature, ValueError, TypeError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Сессия истекла или недействительна",
        )

    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, username, display_name, is_active,
                   last_login_at, token_version, is_designer, is_superadmin
            FROM users
            WHERE LOWER(username) = LOWER(?)
            LIMIT 1
            """,
            (username,),
        )
        row = cur.fetchone()
        if not row or not row["is_active"]:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Пользователь отключён или удалён",
            )
        if int(row["token_version"] or 0) != cookie_tv:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Сессия была сброшена. Войдите заново",
            )
        return _user_dict_from_row(cur, row)
    finally:
        conn.close()


def has_permission(user: dict, perm_key: str) -> bool:
    if bool(user.get("is_superadmin")):
        return True
    return perm_key in (user.get("permissions") or ())


def require_perm(perm_key: str):
    """Фабрика FastAPI-зависимости для проверки конкретного права."""
    def _dep(user: dict = Depends(get_current_user)) -> dict:
        if not has_permission(user, perm_key):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Недостаточно прав: {permission_label(perm_key)}",
            )
        return user
    return _dep


def require_any_perm(*perm_keys: str):
    """Фабрика FastAPI-зависимости: достаточно хотя бы одного права из списка."""
    def _dep(user: dict = Depends(get_current_user)) -> dict:
        if bool(user.get("is_superadmin")):
            return user
        perms = set(user.get("permissions") or ())
        if not any(k in perms for k in perm_keys):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Недостаточно прав для доступа к разделу",
            )
        return user
    return _dep


# Обратная совместимость для старых импортов
require_upload = require_perm("photos.upload")
require_delete = require_perm("photos.delete")
