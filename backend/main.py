import json
import os
import posixpath
import re
import shutil
import struct
import tempfile
import time
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import List

import zipstream
from fastapi import Depends, FastAPI, File, Form, HTTPException, Response, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from auth import (
    authenticate_user,
    clear_session_cookie,
    get_current_user,
    require_delete,
    require_upload,
    set_session_cookie,
)
from config import BASE_DIR, ORIGINALS_DIR, THUMBS_DIR, ZIP_TZ_OFFSET_HOURS
from database import get_db, init_db, log_activity
from processor import (
    build_angle_rel_path,
    make_safe_sku,
    parse_sku_metadata,
    process_single_file,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    os.makedirs(ORIGINALS_DIR, exist_ok=True)
    os.makedirs(THUMBS_DIR, exist_ok=True)
    init_db()
    yield


app = FastAPI(lifespan=lifespan)

os.makedirs(ORIGINALS_DIR, exist_ok=True)
os.makedirs(THUMBS_DIR, exist_ok=True)
app.mount("/storage/originals", StaticFiles(directory=ORIGINALS_DIR), name="originals")
app.mount("/storage/thumbs", StaticFiles(directory=THUMBS_DIR), name="thumbs")

FRONTEND_INDEX = os.path.join(BASE_DIR, "frontend", "index.html")
ZIP_FALLBACK_TZ = timezone(timedelta(hours=ZIP_TZ_OFFSET_HOURS))


@app.get("/")
def serve_index():
    return FileResponse(FRONTEND_INDEX)


@app.get("/upload-items")
def serve_upload():
    return FileResponse(FRONTEND_INDEX)


def _compute_angle_version(angle_dict: dict) -> int:
    ver = max(int(angle_dict.get("jpg_mtime") or 0), int(angle_dict.get("png_mtime") or 0))
    for base_dir, key in (
        (ORIGINALS_DIR, "jpg_path"),
        (ORIGINALS_DIR, "png_path"),
        (THUMBS_DIR, "thumb_path"),
    ):
        rel = angle_dict.get(key)
        if rel:
            full = os.path.join(base_dir, rel)
            if os.path.exists(full):
                try:
                    ver = max(ver, int(os.path.getmtime(full)))
                except OSError:
                    pass
    return ver


def _attach_angles_batch(cur, products: list[dict]) -> None:
    """Подгружает ракурсы для списка товаров одним SQL-запросом (без N+1)."""
    if not products:
        return
    product_ids = [p["id"] for p in products]
    ph = ",".join("?" for _ in product_ids)
    cur.execute(
        f"""
        SELECT * FROM media_angles
        WHERE product_id IN ({ph})
        ORDER BY product_id ASC, sort_order ASC, angle_num ASC
        """,
        product_ids,
    )
    angles_by_product: dict[int, list[dict]] = {pid: [] for pid in product_ids}
    for a in cur.fetchall():
        angle_dict = dict(a)
        angle_dict["version"] = _compute_angle_version(angle_dict)
        angles_by_product[angle_dict["product_id"]].append(angle_dict)
    for p in products:
        p["angles"] = angles_by_product.get(p["id"], [])


def _fetch_single_product(cur, product_id: int) -> dict | None:
    cur.execute("SELECT * FROM products WHERE id = ?", (product_id,))
    row = cur.fetchone()
    if not row:
        return None
    prod = dict(row)
    _attach_angles_batch(cur, [prod])
    return prod


def _safe_remove_file(path: str | None) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def _try_remove_empty_dir(dir_path: str, stop_dir: str) -> None:
    real_stop = os.path.realpath(stop_dir)
    real_dir = os.path.realpath(dir_path)
    if real_dir != real_stop and os.path.commonpath([real_stop, real_dir]) == real_stop:
        try:
            os.rmdir(real_dir)
        except OSError:
            pass


def _decode_zip_filename(info: zipfile.ZipInfo) -> str:
    """Корректно декодирует кириллицу в ZIP-архивах (UTF-8, Windows CP866, CP1251)."""
    if info.flag_bits & 0x800:
        return info.filename
    try:
        raw = info.filename.encode("cp437")
    except UnicodeEncodeError:
        return info.filename

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass

    cp866_name = raw.decode("cp866", errors="replace")
    cp1251_name = raw.decode("cp1251", errors="replace")
    if "экспорт" in cp1251_name.lower() and "экспорт" not in cp866_name.lower():
        return cp1251_name
    return cp866_name


def _get_zip_entry_mtime(info: zipfile.ZipInfo, fallback_mtime: float) -> float:
    """Извлекает точный UTC timestamp из extra-полей ZIP (NTFS 0x000a / Extended Timestamp 0x5455)."""
    extra = info.extra or b""
    idx = 0
    ext_ts = None
    while idx + 4 <= len(extra):
        header_id, data_size = struct.unpack_from("<HH", extra, idx)
        idx += 4
        if idx + data_size > len(extra):
            break
        data = extra[idx : idx + data_size]
        idx += data_size

        # NTFS Extra Field (Windows / 7-Zip): точный UTC FILETIME
        if header_id == 0x000A and data_size >= 32:
            sub_idx = 4  # reserved 4 bytes
            while sub_idx + 4 <= len(data):
                tag, tag_size = struct.unpack_from("<HH", data, sub_idx)
                sub_idx += 4
                if sub_idx + tag_size > len(data):
                    break
                if tag == 0x0001 and tag_size >= 24:
                    mtime_filetime = struct.unpack_from("<Q", data, sub_idx)[0]
                    if mtime_filetime > 0:
                        ts = (mtime_filetime / 10_000_000.0) - 11644473600.0
                        if 315532800 <= ts <= 4102444800:  # 1980..2100
                            return ts
                sub_idx += tag_size

        # Extended Timestamp (Info-ZIP / macOS / Linux): UTC Unix timestamp
        elif header_id == 0x5455 and data_size >= 5:
            flags = data[0]
            if flags & 0x01:
                ts = float(struct.unpack_from("<I", data, 1)[0])
                if 315532800 <= ts <= 4102444800:
                    ext_ts = ts

    if ext_ts is not None:
        return ext_ts

    try:
        dt = datetime(*info.date_time, tzinfo=ZIP_FALLBACK_TZ)
        return dt.timestamp()
    except (ValueError, TypeError):
        return fallback_mtime


# --- API Каталога и Поиска ---
@app.get("/api/products")
def get_products(
    q: str = "",
    skus: str = "",
    cat1: str = "",
    cat2: str = "",
    cat3: str = "",
    incomplete_only: bool = False,
    sort: str = "sku",
    page: int = 1,
    limit: int = 48,
    _: dict = Depends(get_current_user),
):
    page = max(1, page)
    limit = max(1, min(limit, 200))
    sort_mode = "newest" if sort == "newest" else "sku"

    conn = get_db()
    try:
        cur = conn.cursor()

        where_clauses = ["1=1"]
        params = []
        unmatched_skus: list[str] = []

        if skus.strip():
            cleaned_skus = []
            for line in re.split(r'[\r\n,;]+', skus):
                part = line.strip()
                if not part:
                    continue
                sku_token = re.split(r'\s+', part, maxsplit=1)[0].strip().upper()
                if sku_token:
                    cleaned_skus.append(sku_token)

            cleaned_skus = list(dict.fromkeys(cleaned_skus))

            if cleaned_skus:
                sku_clauses = []
                match_params = []
                for token in cleaned_skus:
                    sku_clauses.append(
                        "(p.sku_normalized = ? OR p.sku_normalized LIKE ? ESCAPE '\\' OR p.sku_normalized LIKE ? ESCAPE '\\')"
                    )
                    escaped = token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    match_params.extend([token, f"{escaped}-%", f"{escaped}_%"])
                where_clauses.append("(" + " OR ".join(sku_clauses) + ")")
                params.extend(match_params)

                # Проверяем по всему каталогу, какие позиции из списка отсутствуют
                cur.execute(
                    f"SELECT DISTINCT p.sku_normalized FROM products p WHERE {' OR '.join(sku_clauses)}",
                    match_params,
                )
                matched_norm_skus = [r["sku_normalized"] for r in cur.fetchall()]
                for token in cleaned_skus:
                    found = any(
                        norm == token or norm.startswith(f"{token}-") or norm.startswith(f"{token}_")
                        for norm in matched_norm_skus
                    )
                    if not found:
                        unmatched_skus.append(token)
            else:
                where_clauses.append("1=0")
        elif q.strip():
            q_norm = re.sub(r'\s+', ' ', q.strip()).upper()
            where_clauses.append("p.sku_normalized LIKE ?")
            params.append(f"%{q_norm}%")

        if cat1:
            where_clauses.append("p.cat_level1 = ?")
            params.append(cat1)
        if cat2:
            where_clauses.append("p.cat_level2 = ?")
            params.append(cat2)
        if cat3:
            where_clauses.append("p.cat_level3 = ?")
            params.append(cat3)
        if incomplete_only:
            where_clauses.append(
                "EXISTS (SELECT 1 FROM media_angles m WHERE m.product_id = p.id AND (m.jpg_path IS NULL OR m.png_path IS NULL))"
            )

        where_sql = " AND ".join(where_clauses)
        offset = (page - 1) * limit

        cur.execute(f"SELECT COUNT(*) as total FROM products p WHERE {where_sql}", params)
        total = cur.fetchone()["total"]

        order_sql = (
            "COALESCE(p.created_at, p.updated_at, 0) DESC, p.id DESC"
            if sort_mode == "newest"
            else "p.sku ASC"
        )
        cur.execute(f"""
            SELECT p.* FROM products p
            WHERE {where_sql}
            ORDER BY {order_sql}
            LIMIT ? OFFSET ?
        """, params + [limit, offset])
        products = [dict(r) for r in cur.fetchall()]

        _attach_angles_batch(cur, products)

        return {
            "total": total,
            "page": page,
            "limit": limit,
            "sort": sort_mode,
            "items": products,
            "unmatched_skus": unmatched_skus,
        }
    finally:
        conn.close()


@app.get("/api/products/{product_id}")
def get_single_product(product_id: int, _: dict = Depends(get_current_user)):
    conn = get_db()
    try:
        prod = _fetch_single_product(conn.cursor(), product_id)
        if not prod:
            raise HTTPException(status_code=404, detail="Товар не найден")
        return prod
    finally:
        conn.close()


class RenameRequest(BaseModel):
    new_sku: str


@app.post("/api/products/{product_id}/rename")
def rename_product_series(
    product_id: int,
    req: RenameRequest,
    user: dict = Depends(require_upload),
):
    meta = parse_sku_metadata(req.new_sku)
    if not meta:
        raise HTTPException(
            status_code=400,
            detail="Некорректный артикул: нужны минимум 2 части через дефис или пробел, без символов / \\",
        )

    conn = get_db()
    moved_files: list[tuple[str, str, float, float]] = []
    old_dirs: set[tuple[str, str]] = set()
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM products WHERE id = ?", (product_id,))
        product = cur.fetchone()
        if not product:
            raise HTTPException(status_code=404, detail="Товар не найден")

        old_sku = product["sku"]
        if meta["sku"] == old_sku:
            return {
                "status": "ok",
                "old_sku": old_sku,
                "product": _fetch_single_product(cur, product_id),
            }

        cur.execute(
            "SELECT id, sku FROM products WHERE sku_normalized = ? AND id != ?",
            (meta["sku_norm"], product_id),
        )
        conflict = cur.fetchone()
        if conflict:
            raise HTTPException(
                status_code=409,
                detail=f"Артикул '{conflict['sku']}' уже существует в каталоге",
            )

        cur.execute(
            "SELECT * FROM media_angles WHERE product_id = ? ORDER BY sort_order ASC, angle_num ASC",
            (product_id,),
        )
        angles = [dict(a) for a in cur.fetchall()]

        # Строим план переноса файлов и проверяем отсутствие конфликтов на диске
        move_plan: list[tuple[str, str, str]] = []  # (base_dir, old_abs, new_abs)
        old_abs_set: set[str] = set()
        angle_updates: list[tuple[str | None, str | None, str | None, int]] = []

        for a in angles:
            new_jpg = (
                build_angle_rel_path(meta["cat1"], meta["sku"], a["angle_num"], "jpg")
                if a["jpg_path"]
                else None
            )
            new_png = (
                build_angle_rel_path(meta["cat1"], meta["sku"], a["angle_num"], "png")
                if a["png_path"]
                else None
            )
            new_thumb = (
                build_angle_rel_path(meta["cat1"], meta["sku"], a["angle_num"], "jpg")
                if a["thumb_path"]
                else None
            )
            angle_updates.append((new_jpg, new_png, new_thumb, a["id"]))

            for base_dir, old_rel, new_rel in (
                (ORIGINALS_DIR, a["jpg_path"], new_jpg),
                (ORIGINALS_DIR, a["png_path"], new_png),
                (THUMBS_DIR, a["thumb_path"], new_thumb),
            ):
                if old_rel and new_rel and old_rel != new_rel:
                    old_abs = os.path.join(base_dir, old_rel)
                    new_abs = os.path.join(base_dir, new_rel)
                    old_abs_set.add(os.path.normpath(old_abs))
                    move_plan.append((base_dir, old_abs, new_abs))

        for _, old_abs, new_abs in move_plan:
            if os.path.exists(new_abs) and os.path.normpath(new_abs) not in old_abs_set:
                raise HTTPException(
                    status_code=409,
                    detail=f"Конфликт файлов на диске: {os.path.basename(new_abs)} уже существует",
                )

        # Выполняем перенос файлов с сохранением mtime
        for base_dir, old_abs, new_abs in move_plan:
            if os.path.exists(old_abs):
                st = os.stat(old_abs)
                os.makedirs(os.path.dirname(new_abs), exist_ok=True)
                os.replace(old_abs, new_abs)
                os.utime(new_abs, (st.st_atime, st.st_mtime))
                moved_files.append((old_abs, new_abs, st.st_atime, st.st_mtime))
                old_dirs.add((os.path.dirname(old_abs), base_dir))

        now_ts = time.time()
        cur.execute(
            """
            UPDATE products
            SET sku = ?, sku_normalized = ?, cat_level1 = ?, cat_level2 = ?, cat_level3 = ?, updated_at = ?
            WHERE id = ?
            """,
            (meta["sku"], meta["sku_norm"], meta["cat1"], meta["cat2"], meta["cat3"], now_ts, product_id),
        )
        cur.executemany(
            "UPDATE media_angles SET jpg_path = ?, png_path = ?, thumb_path = ? WHERE id = ?",
            angle_updates,
        )
        log_activity(
            conn,
            action="renamed",
            username=user["username"],
            sku=meta["sku"],
            message=f"Переименована серия: {old_sku} → {meta['sku']} (ракурсов: {len(angles)})",
            product_id=product_id,
            created_at=now_ts,
        )
        conn.commit()

        for old_dir, base_dir in old_dirs:
            _try_remove_empty_dir(old_dir, base_dir)

        updated_prod = _fetch_single_product(cur, product_id)
        return {"status": "ok", "old_sku": old_sku, "product": updated_prod}
    except HTTPException:
        conn.rollback()
        for old_abs, new_abs, atime, mtime in reversed(moved_files):
            try:
                if os.path.exists(new_abs):
                    os.replace(new_abs, old_abs)
                    os.utime(old_abs, (atime, mtime))
            except OSError:
                pass
        raise
    except Exception as e:
        conn.rollback()
        for old_abs, new_abs, atime, mtime in reversed(moved_files):
            try:
                if os.path.exists(new_abs):
                    os.replace(new_abs, old_abs)
                    os.utime(old_abs, (atime, mtime))
            except OSError:
                pass
        raise HTTPException(status_code=500, detail=f"Ошибка переименования: {e}")
    finally:
        conn.close()


class ReorderRequest(BaseModel):
    angle_ids: List[int]


@app.post("/api/products/{product_id}/reorder")
def reorder_product_angles(
    product_id: int,
    req: ReorderRequest,
    user: dict = Depends(require_upload),
):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, sku FROM products WHERE id = ?", (product_id,))
        product = cur.fetchone()
        if not product:
            raise HTTPException(status_code=404, detail="Товар не найден")

        cur.execute("SELECT id FROM media_angles WHERE product_id = ?", (product_id,))
        existing_ids = {r["id"] for r in cur.fetchall()}

        if len(req.angle_ids) != len(existing_ids) or set(req.angle_ids) != existing_ids:
            raise HTTPException(status_code=400, detail="Передан неполный или неверный список ракурсов")

        now_ts = time.time()
        cur.executemany(
            "UPDATE media_angles SET sort_order = ? WHERE id = ? AND product_id = ?",
            [(idx, aid, product_id) for idx, aid in enumerate(req.angle_ids)],
        )
        cur.execute("UPDATE products SET updated_at = ? WHERE id = ?", (now_ts, product_id))
        log_activity(
            conn,
            action="reordered",
            username=user["username"],
            sku=product["sku"],
            message="Изменён порядок ракурсов",
            product_id=product_id,
            created_at=now_ts,
        )
        conn.commit()
        return {"status": "ok", "product": _fetch_single_product(cur, product_id)}
    finally:
        conn.close()


@app.delete("/api/products/{product_id}")
def delete_product_series(
    product_id: int,
    user: dict = Depends(require_delete),
):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, sku FROM products WHERE id = ?", (product_id,))
        product = cur.fetchone()
        if not product:
            raise HTTPException(status_code=404, detail="Товар не найден")

        cur.execute(
            "SELECT jpg_path, png_path, thumb_path FROM media_angles WHERE product_id = ?",
            (product_id,),
        )
        angles = cur.fetchall()

        cur.execute("DELETE FROM products WHERE id = ?", (product_id,))
        log_activity(
            conn,
            action="deleted",
            username=user["username"],
            sku=product["sku"],
            message=f"Удалена вся серия (ракурсов: {len(angles)})",
            product_id=None,
        )
        conn.commit()
    finally:
        conn.close()

    for a in angles:
        for base_dir, rel_key in (
            (ORIGINALS_DIR, "jpg_path"),
            (ORIGINALS_DIR, "png_path"),
            (THUMBS_DIR, "thumb_path"),
        ):
            rel_path = a[rel_key]
            if rel_path:
                full_path = os.path.join(base_dir, rel_path)
                _safe_remove_file(full_path)
                _try_remove_empty_dir(os.path.dirname(full_path), base_dir)

    return {"status": "ok", "deleted_id": product_id, "sku": product["sku"]}


@app.delete("/api/angles/{angle_id}")
def delete_single_angle(
    angle_id: int,
    user: dict = Depends(require_delete),
):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT m.*, p.sku
            FROM media_angles m
            JOIN products p ON m.product_id = p.id
            WHERE m.id = ?
            """,
            (angle_id,),
        )
        angle = cur.fetchone()
        if not angle:
            raise HTTPException(status_code=404, detail="Ракурс не найден")

        product_id = angle["product_id"]
        sku = angle["sku"]
        angle_num = angle["angle_num"]
        angle_label = "главный" if angle_num == 0 else f"ракурс #{angle_num}"

        cur.execute("DELETE FROM media_angles WHERE id = ?", (angle_id,))
        cur.execute("SELECT COUNT(*) AS cnt FROM media_angles WHERE product_id = ?", (product_id,))
        remaining = cur.fetchone()["cnt"]

        now_ts = time.time()
        product_deleted = False
        updated_prod = None
        if remaining == 0:
            cur.execute("DELETE FROM products WHERE id = ?", (product_id,))
            product_deleted = True
            log_activity(
                conn,
                action="deleted",
                username=user["username"],
                sku=sku,
                message=f"Удалён последний {angle_label} — карточка удалена",
                product_id=None,
                angle_num=angle_num,
                created_at=now_ts,
            )
        else:
            cur.execute("UPDATE products SET updated_at = ? WHERE id = ?", (now_ts, product_id))
            log_activity(
                conn,
                action="angle_deleted",
                username=user["username"],
                sku=sku,
                message=f"Удалён {angle_label}",
                product_id=product_id,
                angle_num=angle_num,
                created_at=now_ts,
            )
            updated_prod = _fetch_single_product(cur, product_id)

        conn.commit()
    finally:
        conn.close()

    for base_dir, rel_key in (
        (ORIGINALS_DIR, "jpg_path"),
        (ORIGINALS_DIR, "png_path"),
        (THUMBS_DIR, "thumb_path"),
    ):
        rel_path = angle[rel_key]
        if rel_path:
            full_path = os.path.join(base_dir, rel_path)
            _safe_remove_file(full_path)
            _try_remove_empty_dir(os.path.dirname(full_path), base_dir)

    return {
        "status": "ok",
        "deleted_angle_id": angle_id,
        "product_id": product_id,
        "product_deleted": product_deleted,
        "product": updated_prod,
    }


# --- API Ленты новинок и Журнала ---
@app.get("/api/activity-log")
def get_activity_log(limit: int = 150, _: dict = Depends(get_current_user)):
    safe_limit = max(1, min(limit, 150))
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                l.id, l.action, l.username, l.product_id, l.sku, l.angle_num, l.fmt, l.message, l.created_at,
                p.id AS live_product_id
            FROM activity_log l
            LEFT JOIN products p ON p.id = l.product_id
            ORDER BY l.id DESC
            LIMIT ?
            """,
            (safe_limit,),
        )
        items = [dict(r) for r in cur.fetchall()]
        return {"items": items}
    finally:
        conn.close()


@app.get("/api/recent-media")
def get_recent_media(limit: int = 20, _: dict = Depends(get_current_user)):
    safe_limit = max(1, min(limit, 40))
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                l.product_id,
                MAX(l.created_at) AS last_event_at,
                COUNT(*) AS event_count,
                SUM(CASE WHEN l.action = 'added' THEN 1 ELSE 0 END) AS added_count,
                SUM(CASE WHEN l.action = 'updated' THEN 1 ELSE 0 END) AS updated_count,
                (
                    SELECT l2.username
                    FROM activity_log l2
                    WHERE l2.product_id = l.product_id AND l2.action IN ('added', 'updated')
                    ORDER BY l2.id DESC
                    LIMIT 1
                ) AS last_username
            FROM activity_log l
            JOIN products p ON p.id = l.product_id
            WHERE l.action IN ('added', 'updated')
            GROUP BY l.product_id
            ORDER BY last_event_at DESC
            LIMIT ?
            """,
            (safe_limit,),
        )
        meta_rows = [dict(r) for r in cur.fetchall()]
        ordered_ids = [r["product_id"] for r in meta_rows]
        meta_by_id = {}
        for r in meta_rows:
            added_c = r["added_count"] or 0
            upd_c = r["updated_count"] or 0
            if added_c > 0 and upd_c > 0:
                badge = "mixed"
            elif added_c > 0:
                badge = "new"
            else:
                badge = "updated"
            meta_by_id[r["product_id"]] = {
                "last_event_at": r["last_event_at"],
                "event_count": r["event_count"],
                "added_count": added_c,
                "updated_count": upd_c,
                "last_username": r["last_username"] or "",
                "badge": badge,
            }

        # Если лог ещё пустой/короткий — дополняем последними обновлёнными товарами из БД
        if len(ordered_ids) < safe_limit:
            need = safe_limit - len(ordered_ids)
            if ordered_ids:
                ph = ",".join("?" for _ in ordered_ids)
                cur.execute(
                    f"""
                    SELECT id, COALESCE(updated_at, created_at, 0) AS ts
                    FROM products
                    WHERE id NOT IN ({ph})
                    ORDER BY ts DESC, id DESC
                    LIMIT ?
                    """,
                    ordered_ids + [need],
                )
            else:
                cur.execute(
                    """
                    SELECT id, COALESCE(updated_at, created_at, 0) AS ts
                    FROM products
                    ORDER BY ts DESC, id DESC
                    LIMIT ?
                    """,
                    (need,),
                )
            for r in cur.fetchall():
                pid = r["id"]
                ordered_ids.append(pid)
                meta_by_id[pid] = {
                    "last_event_at": r["ts"],
                    "event_count": 0,
                    "added_count": 0,
                    "updated_count": 0,
                    "last_username": "",
                    "badge": "recent",
                }

        if not ordered_ids:
            return {"items": []}

        ph = ",".join("?" for _ in ordered_ids)
        cur.execute(f"SELECT * FROM products WHERE id IN ({ph})", ordered_ids)
        prod_map = {r["id"]: dict(r) for r in cur.fetchall()}
        ordered_products = [prod_map[pid] for pid in ordered_ids if pid in prod_map]
        _attach_angles_batch(cur, ordered_products)
        for p in ordered_products:
            p["recent_meta"] = meta_by_id.get(p["id"], {})

        return {"items": ordered_products}
    finally:
        conn.close()


# --- API Дерева категорий и словаря ---
@app.get("/api/categories")
def get_categories(_: dict = Depends(get_current_user)):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT prefix, title FROM category_dictionary")
        dictionary = {r["prefix"]: r["title"] for r in cur.fetchall()}

        cur.execute("""
            SELECT cat_level1, cat_level2, cat_level3, COUNT(*) as cnt
            FROM products
            GROUP BY cat_level1, cat_level2, cat_level3
            ORDER BY cat_level1 ASC, cat_level2 ASC, cat_level3 ASC
        """)
        rows = cur.fetchall()
    finally:
        conn.close()

    tree = {}
    for r in rows:
        c1, c2, c3, cnt = r["cat_level1"], r["cat_level2"], r["cat_level3"], r["cnt"]
        if c1 not in tree:
            tree[c1] = {"code": c1, "title": dictionary.get(c1, c1), "count": 0, "children": {}}
        tree[c1]["count"] += cnt

        if c2:
            if c2 not in tree[c1]["children"]:
                tree[c1]["children"][c2] = {
                    "code": c2,
                    "title": dictionary.get(c2, c2),
                    "count": 0,
                    "children": {},
                }
            tree[c1]["children"][c2]["count"] += cnt

            if c3:
                if c3 not in tree[c1]["children"][c2]["children"]:
                    tree[c1]["children"][c2]["children"][c3] = {
                        "code": c3,
                        "title": dictionary.get(c3, c3),
                        "count": 0,
                    }
                tree[c1]["children"][c2]["children"][c3]["count"] += cnt

    return {"tree": tree, "dictionary": dictionary}


class DictItem(BaseModel):
    prefix: str
    title: str


@app.post("/api/dictionary")
def update_dictionary(item: DictItem, _: dict = Depends(require_upload)):
    prefix_clean = item.prefix.strip().upper()
    if not prefix_clean:
        raise HTTPException(status_code=400, detail="Пустой префикс")
    conn = get_db()
    try:
        cur = conn.cursor()
        if item.title.strip():
            cur.execute(
                "INSERT OR REPLACE INTO category_dictionary (prefix, title) VALUES (?, ?)",
                (prefix_clean, item.title.strip()),
            )
        else:
            cur.execute("DELETE FROM category_dictionary WHERE prefix = ?", (prefix_clean,))
        conn.commit()
    finally:
        conn.close()
    return {"status": "ok"}


# --- API Загрузки файлов и ZIP ---
def process_saved_temp_file(
    temp_path: str,
    fname: str,
    file_mtime: float,
    report: dict,
    username: str = "system",
):
    try:
        clean_fname = os.path.basename(fname.replace("\\", "/"))
        if clean_fname.lower().endswith(".zip"):
            try:
                with zipfile.ZipFile(temp_path, 'r') as zf:
                    entries = []
                    for info in zf.infolist():
                        decoded = _decode_zip_filename(info).replace("\\", "/")
                        entries.append((info, decoded))

                    norm_paths = [d.lower().replace(" ", "") for _, d in entries]
                    has_no_bg = any("экспорт(безфона)/" in p for p in norm_paths)
                    has_white_bg = any("экспорт(белыйфон)/" in p for p in norm_paths)

                    if not (has_no_bg and has_white_bg):
                        report["rejected"].append(
                            f"Архив {clean_fname} отклонен: внутри должны быть обе папки 'Экспорт(без фона)' и 'Экспорт(белый фон)'"
                        )
                        return

                    for info, decoded_name in entries:
                        if info.is_dir():
                            continue
                        norm_entry = decoded_name.lower().replace(" ", "")
                        if "экспорт(безфона)/" in norm_entry or "экспорт(белыйфон)/" in norm_entry:
                            inner_name = posixpath.basename(decoded_name)
                            if not inner_name or inner_name.startswith("."):
                                continue
                            zip_mtime = _get_zip_entry_mtime(info, file_mtime)
                            file_bytes = zf.read(info.filename)
                            process_single_file(
                                inner_name,
                                file_bytes,
                                zip_mtime,
                                report,
                                username=username,
                            )
            except zipfile.BadZipFile:
                report["rejected"].append(f"{clean_fname} — поврежденный ZIP-архив")
        else:
            with open(temp_path, "rb") as f:
                process_single_file(
                    clean_fname,
                    f.read(),
                    file_mtime,
                    report,
                    username=username,
                )
    finally:
        _safe_remove_file(temp_path)


@app.post("/api/upload")
async def upload_files(
    files: List[UploadFile] = File(...),
    mtimes: str = Form("[]"),
    user: dict = Depends(require_upload),
):
    report = {"uploaded": [], "outdated": [], "rejected": []}
    try:
        client_mtimes = json.loads(mtimes)
    except Exception:
        client_mtimes = []

    for idx, upload in enumerate(files):
        fname = os.path.basename((upload.filename or "file").replace("\\", "/"))
        file_mtime = (
            (client_mtimes[idx] / 1000.0)
            if idx < len(client_mtimes)
            else datetime.now().timestamp()
        )

        suffix = os.path.splitext(fname)[1]
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                temp_path = tmp.name
                shutil.copyfileobj(upload.file, tmp)
        except Exception:
            _safe_remove_file(temp_path)
            raise

        await run_in_threadpool(
            process_saved_temp_file,
            temp_path,
            fname,
            file_mtime,
            report,
            user["username"],
        )

    return report


# --- API Валидации корзины (тихая чистка удалённых/переименованных позиций) ---
class CartValidateRequest(BaseModel):
    angle_ids: List[int]


@app.post("/api/cart/validate")
def validate_cart(req: CartValidateRequest, _: dict = Depends(get_current_user)):
    if not req.angle_ids:
        return {"items": []}
    unique_ids = list(dict.fromkeys(req.angle_ids))
    conn = get_db()
    try:
        cur = conn.cursor()
        ph = ",".join("?" for _ in unique_ids)
        cur.execute(
            f"""
            SELECT m.id AS angle_id, p.sku, m.angle_num, m.jpg_path, m.png_path
            FROM media_angles m
            JOIN products p ON m.product_id = p.id
            WHERE m.id IN ({ph})
            """,
            unique_ids,
        )
        rows = {
            r["angle_id"]: {
                "angle_id": r["angle_id"],
                "sku": r["sku"],
                "angle_num": r["angle_num"],
                "has_jpg": bool(r["jpg_path"]),
                "has_png": bool(r["png_path"]),
            }
            for r in cur.fetchall()
        }
        return {"items": [rows[aid] for aid in unique_ids if aid in rows]}
    finally:
        conn.close()


# --- API Скачивания корзины (Потоковый ZIP) ---
class ExportRequest(BaseModel):
    angle_ids: List[int]
    format_choice: str  # "jpg", "png", "both"
    group_by_sku: bool = True


def _is_safe_child(base_dir: str, rel_path: str) -> str | None:
    full_path = os.path.join(base_dir, rel_path)
    real_base = os.path.realpath(base_dir)
    real_full = os.path.realpath(full_path)
    if os.path.commonpath([real_base, real_full]) != real_base:
        return None
    return full_path if os.path.exists(full_path) else None


def _build_export_response(angle_ids: List[int], format_choice: str, group_by_sku: bool) -> StreamingResponse:
    if not angle_ids:
        raise HTTPException(status_code=400, detail="Корзина пуста")
    if format_choice not in ("jpg", "png", "both"):
        raise HTTPException(status_code=400, detail="Неверный формат экспорта")

    conn = get_db()
    try:
        cur = conn.cursor()
        placeholders = ",".join("?" for _ in angle_ids)
        cur.execute(f"""
            SELECT m.*, p.sku
            FROM media_angles m
            JOIN products p ON m.product_id = p.id
            WHERE m.id IN ({placeholders})
            ORDER BY p.sku ASC, m.sort_order ASC, m.angle_num ASC
        """, angle_ids)
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()

    zs = zipstream.ZipStream(compress_type=zipfile.ZIP_STORED)

    for r in rows:
        safe_folder = make_safe_sku(r['sku']) or f"product_{r['product_id']}"
        folder_prefix = f"{safe_folder}/" if group_by_sku else ""
        if format_choice in ("jpg", "both") and r["jpg_path"]:
            full_path = _is_safe_child(ORIGINALS_DIR, r["jpg_path"])
            if full_path:
                arcname = (
                    f"{folder_prefix}JPG/{os.path.basename(full_path)}"
                    if format_choice == "both"
                    else f"{folder_prefix}{os.path.basename(full_path)}"
                )
                zs.add_path(full_path, arcname)

        if format_choice in ("png", "both") and r["png_path"]:
            full_path = _is_safe_child(ORIGINALS_DIR, r["png_path"])
            if full_path:
                arcname = (
                    f"{folder_prefix}PNG/{os.path.basename(full_path)}"
                    if format_choice == "both"
                    else f"{folder_prefix}{os.path.basename(full_path)}"
                )
                zs.add_path(full_path, arcname)

    date_str = datetime.now().strftime("%Y-%m-%d")
    dl_name = f"catalog_{format_choice}_{date_str}.zip"
    return StreamingResponse(
        zs,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{dl_name}"'},
    )


@app.post("/api/export")
def export_cart(req: ExportRequest, _: dict = Depends(get_current_user)):
    return _build_export_response(req.angle_ids, req.format_choice, req.group_by_sku)


@app.post("/api/export/download")
def export_cart_form(
    angle_ids: str = Form("[]"),
    format_choice: str = Form("both"),
    group_by_sku: str = Form("true"),
    _: dict = Depends(get_current_user),
):
    try:
        ids = [int(x) for x in json.loads(angle_ids)]
    except Exception:
        raise HTTPException(status_code=400, detail="Неверный список ракурсов")
    grouped = group_by_sku.lower() in ("true", "1", "yes", "on")
    return _build_export_response(ids, format_choice, grouped)


# --- API Авторизации ---
class LoginPayload(BaseModel):
    username: str
    password: str


@app.post("/api/login")
def api_login(payload: LoginPayload, response: Response):
    user = authenticate_user(payload.username, payload.password)
    if not user:
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")
    set_session_cookie(response, user["username"])
    return {
        "status": "ok",
        "username": user["username"],
        "can_upload": user["can_upload"],
        "can_delete": user["can_delete"],
    }


@app.post("/api/logout")
def api_logout(response: Response):
    clear_session_cookie(response)
    return {"status": "ok"}


@app.get("/api/me")
def api_me(user: dict = Depends(get_current_user)):
    return {
        "authenticated": True,
        "username": user["username"],
        "can_upload": user["can_upload"],
        "can_delete": user["can_delete"],
    }
