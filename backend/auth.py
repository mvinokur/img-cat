import hashlib
import hmac
import os
from fastapi import Depends, HTTPException, Request, Response, status
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from config import DB_PATH
from database import get_db

COOKIE_NAME = "catalog_session"
MAX_AGE_SECONDS = 60 * 60 * 24 * 30  # 30 дней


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


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        salt_hex, dk_hex = stored_hash.split("$", 1)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(dk_hex)
    except ValueError:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return hmac.compare_digest(actual, expected)


def _user_dict_from_row(row) -> dict:
    return {
        "username": row["username"],
        "can_upload": bool(row["can_upload"]),
        "can_delete": bool(row["can_delete"]),
    }


def authenticate_user(username: str, password: str) -> dict | None:
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT username, password_hash, is_active, can_upload, can_delete
            FROM users WHERE username = ?
            """,
            (username.strip(),),
        )
        row = cur.fetchone()
        if not row or not row["is_active"]:
            return None
        if not verify_password(password, row["password_hash"]):
            return None
        return _user_dict_from_row(row)
    finally:
        conn.close()


def set_session_cookie(response: Response, username: str) -> None:
    token = _serializer.dumps({"u": username})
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
    except (SignatureExpired, BadSignature):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Сессия истекла или недействительна",
        )

    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT username, is_active, can_upload, can_delete
            FROM users WHERE username = ?
            """,
            (username,),
        )
        row = cur.fetchone()
        if not row or not row["is_active"]:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Пользователь отключён или удалён",
            )
        return _user_dict_from_row(row)
    finally:
        conn.close()


def require_upload(user: dict = Depends(get_current_user)) -> dict:
    if not user["can_upload"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Нет прав на загрузку и редактирование каталога",
        )
    return user


def require_delete(user: dict = Depends(get_current_user)) -> dict:
    if not user["can_delete"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Нет прав на удаление из каталога",
        )
    return user
