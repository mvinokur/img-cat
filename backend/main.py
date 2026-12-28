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
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from auth import (
    authenticate_user,
    change_own_password,
    clear_session_cookie,
    get_current_user,
    require_any_perm,
    require_perm,
    serialize_user_for_client,
    set_session_cookie,
)
from catalogs import (
    _serialize_catalog_row,
    format_file_size,
    is_pypdf_available,
    make_safe_segment,
    sync_catalogs,
    sync_full_catalog,
)
from config import BASE_DIR, CATALOGS_DIR, FULL_CATALOG_DIR, ORIGINALS_DIR, THUMBS_DIR, ZIP_TZ_OFFSET_HOURS
from database import get_db, init_db, log_activity
from admin import router as admin_router
from analytics import (
    record_usage_event,
    record_usage_events_batch,
    router as analytics_router,
    start_archive_scheduler,
    stop_archive_scheduler,
)
from decoder import router as decoder_router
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
    os.makedirs(CATALOGS_DIR, exist_ok=True)
    os.makedirs(FULL_CATALOG_DIR, exist_ok=True)
    init_db()
    start_archive_scheduler()
    try:
        yield
    finally:
        stop_archive_scheduler()


app = FastAPI(lifespan=lifespan)
app.include_router(decoder_router)
app.include_router(admin_router)
app.include_router(analytics_router)

os.makedirs(ORIGINALS_DIR, exist_ok=True)
os.makedirs(THUMBS_DIR, exist_ok=True)
os.makedirs(CATALOGS_DIR, exist_ok=True)
os.makedirs(FULL_CATALOG_DIR, exist_ok=True)
app.mount("/storage/originals", StaticFiles(directory=ORIGINALS_DIR), name="originals")
app.mount("/storage/thumbs", StaticFiles(directory=THUMBS_DIR), name="thumbs")
app.mount("/storage/catalogs", StaticFiles(directory=CATALOGS_DIR), name="catalogs")
app.mount("/storage/full-catalog", StaticFiles(directory=FULL_CATALOG_DIR), name="full-catalog")

FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")
FRONTEND_ASSETS_DIR = os.path.join(FRONTEND_DIR, "assets")
FRONTEND_INDEX = os.path.join(FRONTEND_DIR, "index.html")
os.makedirs(FRONTEND_ASSETS_DIR, exist_ok=True)
app.mount("/assets", StaticFiles(directory=FRONTEND_ASSETS_DIR), name="frontend-assets")

ZIP_FALLBACK_TZ = timezone(timedelta(hours=ZIP_TZ_OFFSET_HOURS))


_INCLUDE_RE = re.compile(r"<!--\s*@include\s+([A-Za-z0-9_./-]+)\s*-->")
_LOCAL_ASSET_RE = re.compile(r'((?:href|src)="/assets/)([A-Za-z0-9_./-]+)(")')


def _asset_version(rel_path: str) -> int:
    try:
        real_base = os.path.realpath(FRONTEND_ASSETS_DIR)
        real_target = os.path.realpath(os.path.join(FRONTEND_ASSETS_DIR, rel_path))
        if os.path.commonpath([real_base, real_target]) != real_base:
            return 0
        return int(os.path.getmtime(real_target))
    except OSError:
        return 0


def _expand_html_includes(html: str, seen: set[str] | None = None, depth: int = 0) -> str:
    if depth > 5:
        return html
    if seen is None:
        seen = set()
    real_root = os.path.realpath(FRONTEND_DIR)

    def _replace(match: re.Match) -> str:
        rel_path = match.group(1)
        real_file = os.path.realpath(os.path.join(FRONTEND_DIR, rel_path))
        if os.path.commonpath([real_root, real_file]) != real_root:
            return ""
        if real_file in seen or not os.path.isfile(real_file):
            return ""
        seen.add(real_file)
        try:
            with open(real_file, "r", encoding="utf-8") as f:
                content = f.read()
            return _expand_html_includes(content, seen, depth + 1)
        finally:
            seen.discard(real_file)

    return _INCLUDE_RE.sub(_replace, html)


def _render_frontend_index() -> HTMLResponse:
    with open(FRONTEND_INDEX, "r", encoding="utf-8") as f:
        html = f.read()
    html = _expand_html_includes(html)

    def _stamp_asset(match: re.Match) -> str:
        prefix, rel_path, quote = match.groups()
        ver = _asset_version(rel_path)
        if ver:
            return f"{prefix}{rel_path}?v={ver}{quote}"
        return match.group(0)

    html = _LOCAL_ASSET_RE.sub(_stamp_asset, html)
    return HTMLResponse(content=html, headers={"Cache-Control": "no-cache"})


@app.get("/")
def serve_index():
    return _render_frontend_index()


@app.get("/upload-items")
def serve_upload():
    return _render_frontend_index()


def _compute_angle_version(angle_dict: dict) -> int:
    ver = max(int(angle_dict.get("jpg_mtime") or 0), int(angle_dict.get("png_mtime") or 0))
    for base_dir, key in (
        (ORIGINALS_DIR, "jpg_path"),
        (ORIGINALS_DIR, "png_path"),
        (THUMBS_DIR, "thumb_path"),
        (THUMBS_DIR, "thumb_webp_path"),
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
    user: dict = Depends(require_perm("tab.photos")),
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

        # Записываем явную выборку по списку артикулов (и ненайденные позиции)
        if skus.strip() and page == 1:
            sku_tokens = list(dict.fromkeys(
                re.split(r'\s+', line.strip(), maxsplit=1)[0].strip().upper()
                for line in re.split(r'[\r\n,;]+', skus)
                if line.strip()
            ))
            if sku_tokens:
                preview = ", ".join(sku_tokens[:5])
                if len(sku_tokens) > 5:
                    preview += f" (+{len(sku_tokens) - 5})"
                record_usage_event(
                    "photo_search",
                    user,
                    target_type="sku_list",
                    target_key=preview,
                    meta={"mode": "skus", "tokens_count": len(sku_tokens), "results_count": total},
                    dedupe_sec=8.0,
                )
                if unmatched_skus:
                    record_usage_events_batch(
                        [
                            {
                                "event_type": "search_miss",
                                "target_type": "sku",
                                "target_key": miss,
                            }
                            for miss in unmatched_skus[:100]
                        ],
                        user=user,
                        dedupe_sec=10.0,
                    )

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
def get_single_product(product_id: int, _: dict = Depends(require_perm("tab.photos"))):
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
    user: dict = Depends(require_perm("photos.upload")),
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
        angle_updates: list[tuple[str | None, str | None, str | None, str | None, int]] = []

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
            new_thumb_webp = (
                build_angle_rel_path(meta["cat1"], meta["sku"], a["angle_num"], "webp")
                if a.get("thumb_webp_path")
                else None
            )
            angle_updates.append((new_jpg, new_png, new_thumb, new_thumb_webp, a["id"]))

            for base_dir, old_rel, new_rel in (
                (ORIGINALS_DIR, a["jpg_path"], new_jpg),
                (ORIGINALS_DIR, a["png_path"], new_png),
                (THUMBS_DIR, a["thumb_path"], new_thumb),
                (THUMBS_DIR, a.get("thumb_webp_path"), new_thumb_webp),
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
            "UPDATE media_angles SET jpg_path = ?, png_path = ?, thumb_path = ?, thumb_webp_path = ? WHERE id = ?",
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
    user: dict = Depends(require_perm("photos.upload")),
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
    user: dict = Depends(require_perm("photos.delete")),
):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, sku FROM products WHERE id = ?", (product_id,))
        product = cur.fetchone()
        if not product:
            raise HTTPException(status_code=404, detail="Товар не найден")

        cur.execute(
            "SELECT jpg_path, png_path, thumb_path, thumb_webp_path FROM media_angles WHERE product_id = ?",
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
            (THUMBS_DIR, "thumb_webp_path"),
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
    user: dict = Depends(require_perm("photos.delete")),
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
        (THUMBS_DIR, "thumb_webp_path"),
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
def get_activity_log(
    limit: int = 150,
    entity_type: str = "all",
    user: dict = Depends(require_any_perm("tab.photos", "tab.catalog")),
):
    safe_limit = max(1, min(limit, 150))
    perms = set(user.get("permissions") or ())
    can_photos = "tab.photos" in perms
    can_catalog = "tab.catalog" in perms

    et = entity_type if entity_type in ("photo", "catalog") else "all"
    if et == "photo" and not can_photos:
        raise HTTPException(status_code=403, detail="Нет прав на просмотр журнала фото")
    if et == "catalog" and not can_catalog:
        raise HTTPException(status_code=403, detail="Нет прав на просмотр журнала каталогов")

    conn = get_db()
    try:
        cur = conn.cursor()
        if et != "all":
            where_sql = "WHERE l.entity_type = ?"
            params = (et, safe_limit)
        elif can_photos and not can_catalog:
            where_sql = "WHERE l.entity_type = 'photo'"
            params = (safe_limit,)
        elif can_catalog and not can_photos:
            where_sql = "WHERE l.entity_type = 'catalog'"
            params = (safe_limit,)
        else:
            where_sql = ""
            params = (safe_limit,)
        cur.execute(
            f"""
            SELECT
                l.id, l.action, l.username, l.entity_type,
                l.product_id, l.catalog_id, l.sku, l.angle_num, l.fmt, l.message, l.created_at,
                p.id AS live_product_id,
                c.id AS live_catalog_id
            FROM activity_log l
            LEFT JOIN products p ON p.id = l.product_id
            LEFT JOIN catalog_pdfs c ON c.id = l.catalog_id
            {where_sql}
            ORDER BY l.id DESC
            LIMIT ?
            """,
            params,
        )
        items = [dict(r) for r in cur.fetchall()]
        return {"items": items, "entity_type": et}
    finally:
        conn.close()


@app.get("/api/recent-media")
def get_recent_media(limit: int = 50, _: dict = Depends(require_perm("tab.photos"))):
    """Возвращает последние добавленные товары строго по created_at (без учёта правок/обновлений)."""
    safe_limit = max(1, min(limit, 100))
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT *
            FROM products
            ORDER BY COALESCE(created_at, 0) DESC, id DESC
            LIMIT ?
            """,
            (safe_limit,),
        )
        ordered_products = [dict(r) for r in cur.fetchall()]
        if not ordered_products:
            return {"items": []}

        ordered_ids = [p["id"] for p in ordered_products]
        ph = ",".join("?" for _ in ordered_ids)
        cur.execute(
            f"""
            SELECT product_id, username
            FROM activity_log
            WHERE action = 'added' AND product_id IN ({ph})
            ORDER BY id ASC
            """,
            ordered_ids,
        )
        added_by_map: dict[int, str] = {}
        for r in cur.fetchall():
            pid = r["product_id"]
            if pid not in added_by_map:
                added_by_map[pid] = r["username"] or ""

        _attach_angles_batch(cur, ordered_products)
        for p in ordered_products:
            has_added_log = p["id"] in added_by_map
            p["recent_meta"] = {
                "last_event_at": p.get("created_at") or 0,
                "last_username": added_by_map.get(p["id"], ""),
                "badge": "new" if has_added_log else "recent",
            }

        return {"items": ordered_products}
    finally:
        conn.close()


# --- API Дерева категорий и словаря ---
@app.get("/api/categories")
def get_categories(_: dict = Depends(require_any_perm("tab.photos", "photos.upload"))):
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

        cur.execute("""
            SELECT
                COUNT(*) AS total_angles,
                COALESCE(SUM(CASE WHEN jpg_path IS NOT NULL THEN 1 ELSE 0 END), 0) AS total_jpg,
                COALESCE(SUM(CASE WHEN png_path IS NOT NULL THEN 1 ELSE 0 END), 0) AS total_png
            FROM media_angles
        """)
        media_stats = cur.fetchone()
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

    total_products = sum(r["cnt"] for r in rows)
    total_angles = media_stats["total_angles"]
    total_jpg = media_stats["total_jpg"]
    total_png = media_stats["total_png"]
    total_photos = total_jpg + total_png

    return {
        "tree": tree,
        "dictionary": dictionary,
        "stats": {
            "total_products": total_products,
            "total_angles": total_angles,
            "total_jpg": total_jpg,
            "total_png": total_png,
            "total_photos": total_photos,
        },
    }


class DictItem(BaseModel):
    prefix: str
    title: str


@app.post("/api/dictionary")
def update_dictionary(item: DictItem, _: dict = Depends(require_perm("photos.upload"))):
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
    user: dict = Depends(require_perm("photos.upload")),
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
def validate_cart(req: CartValidateRequest, _: dict = Depends(require_perm("tab.photos"))):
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


def _build_export_response(
    angle_ids: List[int],
    format_choice: str,
    group_by_sku: bool,
    user: dict | None = None,
) -> StreamingResponse:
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

    zs = zipstream.ZipStream(compress_type=zipfile.ZIP_STORED)  # pyright: ignore[reportAttributeAccessIssue]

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

    if user is not None and rows:
        unique_skus = list(dict.fromkeys(r["sku"] for r in rows if r.get("sku")))
        record_usage_event(
            "photo_zip",
            user,
            target_type="photo_zip",
            target_key=f"ZIP ({len(unique_skus)} серий, {len(rows)} рак.)",
            meta={
                "count": len(rows),
                "series_count": len(unique_skus),
                "format": format_choice,
                "skus": unique_skus[:80],
            },
        )

    date_str = datetime.now().strftime("%Y-%m-%d")
    dl_name = f"catalog_{format_choice}_{date_str}.zip"
    return StreamingResponse(
        zs,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{dl_name}"'},
    )


@app.post("/api/export")
def export_cart(req: ExportRequest, user: dict = Depends(require_perm("photos.download"))):
    return _build_export_response(req.angle_ids, req.format_choice, req.group_by_sku, user=user)


@app.post("/api/export/download")
def export_cart_form(
    angle_ids: str = Form("[]"),
    format_choice: str = Form("both"),
    group_by_sku: str = Form("true"),
    user: dict = Depends(require_perm("photos.download")),
):
    try:
        ids = [int(x) for x in json.loads(angle_ids)]
    except Exception:
        raise HTTPException(status_code=400, detail="Неверный список ракурсов")
    grouped = group_by_sku.lower() in ("true", "1", "yes", "on")
    return _build_export_response(ids, format_choice, grouped, user=user)


# --- API PDF-каталогов ---
@app.get("/api/catalogs/sections")
async def get_catalog_sections(_: dict = Depends(require_perm("tab.catalog"))):
    await run_in_threadpool(sync_catalogs, "auto", False)
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                section,
                COUNT(*) AS count,
                COALESCE(SUM(COALESCE(page_count, 0)), 0) AS total_pages,
                COALESCE(SUM(file_size), 0) AS total_size,
                SUM(CASE WHEN page_count IS NULL THEN 1 ELSE 0 END) AS unknown_pages_count
            FROM catalog_pdfs
            GROUP BY section
            ORDER BY section ASC
            """
        )
        sections = [
            {
                "name": r["section"],
                "count": r["count"],
                "total_pages": r["total_pages"],
                "total_size": r["total_size"],
                "size_human": format_file_size(r["total_size"]),
                "unknown_pages_count": r["unknown_pages_count"],
            }
            for r in cur.fetchall()
        ]
        total_catalogs = sum(s["count"] for s in sections)
        total_pages = sum(s["total_pages"] for s in sections)
        total_size = sum(s["total_size"] for s in sections)
        unknown_pages_count = sum(s["unknown_pages_count"] for s in sections)
        return {
            "sections": sections,
            "stats": {
                "total_catalogs": total_catalogs,
                "total_pages": total_pages,
                "total_size": total_size,
                "size_human": format_file_size(total_size),
                "unknown_pages_count": unknown_pages_count,
                "pypdf_available": is_pypdf_available(),
            },
        }
    finally:
        conn.close()


@app.get("/api/catalogs/recent")
async def get_recent_catalogs(limit: int = 50, _: dict = Depends(require_perm("tab.catalog"))):
    await run_in_threadpool(sync_catalogs, "auto", False)
    safe_limit = max(1, min(limit, 100))
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT * FROM catalog_pdfs
            ORDER BY COALESCE(last_change_at, file_mtime, 0) DESC, id DESC
            LIMIT ?
            """,
            (safe_limit,),
        )
        items = [_serialize_catalog_row(r) for r in cur.fetchall()]
        return {"items": items}
    finally:
        conn.close()


@app.get("/api/catalogs")
async def list_catalogs(
    q: str = "",
    section: str = "",
    sort: str = "name",
    page: int = 1,
    limit: int = 48,
    _: dict = Depends(require_perm("tab.catalog")),
):
    await run_in_threadpool(sync_catalogs, "auto", False)
    page = max(1, page)
    limit = max(1, min(limit, 200))
    sort_mode = sort if sort in ("name", "mtime", "updated") else "name"

    conn = get_db()
    try:
        cur = conn.cursor()
        where_clauses = ["1=1"]
        params = []

        if q.strip():
            q_norm = re.sub(r"\s+", " ", q.strip()).upper()
            where_clauses.append("(series_norm LIKE ? OR section_norm LIKE ? OR description_norm LIKE ?)")
            params.extend([f"%{q_norm}%", f"%{q_norm}%", f"%{q_norm}%"])

        if section.strip():
            where_clauses.append("section = ?")
            params.append(section.strip())

        where_sql = " AND ".join(where_clauses)
        offset = (page - 1) * limit

        cur.execute(f"SELECT COUNT(*) AS total FROM catalog_pdfs WHERE {where_sql}", params)
        total = cur.fetchone()["total"]

        if sort_mode == "mtime":
            order_sql = "file_mtime DESC, id DESC"
        elif sort_mode == "updated":
            order_sql = "COALESCE(last_change_at, file_mtime, 0) DESC, id DESC"
        else:
            order_sql = "section ASC, series ASC"

        cur.execute(
            f"""
            SELECT * FROM catalog_pdfs
            WHERE {where_sql}
            ORDER BY {order_sql}
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        )
        items = [_serialize_catalog_row(r) for r in cur.fetchall()]
        return {
            "total": total,
            "page": page,
            "limit": limit,
            "sort": sort_mode,
            "items": items,
        }
    finally:
        conn.close()


@app.post("/api/catalogs/sync")
async def trigger_catalog_sync(user: dict = Depends(require_perm("catalog.upload"))):
    report = await run_in_threadpool(sync_catalogs, user["username"], True)
    return report


@app.get("/api/catalogs/map")
async def get_catalog_map(_: dict = Depends(require_perm("tab.catalog"))):
    await run_in_threadpool(sync_catalogs, "auto", False)
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT * FROM catalog_pdfs
            ORDER BY section ASC, description ASC, series ASC
            """
        )
        rows = [_serialize_catalog_row(r) for r in cur.fetchall()]
    finally:
        conn.close()

    sections_map: dict[str, dict] = {}
    for item in rows:
        sec_name = item["section"]
        if sec_name not in sections_map:
            sections_map[sec_name] = {
                "name": sec_name,
                "count": 0,
                "total_pages": 0,
                "_groups": {},
            }
        sec_obj = sections_map[sec_name]
        sec_obj["count"] += 1
        sec_obj["total_pages"] += int(item.get("page_count") or 0)

        raw_desc = (item.get("description") or "").strip()
        group_key = raw_desc.upper() if raw_desc else ""
        if group_key not in sec_obj["_groups"]:
            sec_obj["_groups"][group_key] = {
                "description": raw_desc if raw_desc else "Без описания",
                "has_description": bool(raw_desc),
                "count": 0,
                "items": [],
            }
        grp = sec_obj["_groups"][group_key]
        grp["count"] += 1
        grp["items"].append(item)

    sections_list = []
    total_groups = 0
    for sec_name in sorted(sections_map.keys(), key=lambda s: s.upper()):
        sec_obj = sections_map[sec_name]
        groups_sorted = sorted(
            sec_obj["_groups"].values(),
            key=lambda g: (0 if g["has_description"] else 1, g["description"].upper()),
        )
        for g in groups_sorted:
            g["items"].sort(key=lambda x: x["series"].upper())
        total_groups += len(groups_sorted)
        sections_list.append(
            {
                "name": sec_obj["name"],
                "count": sec_obj["count"],
                "total_pages": sec_obj["total_pages"],
                "groups": groups_sorted,
            }
        )

    return {
        "sections": sections_list,
        "stats": {
            "total_sections": len(sections_list),
            "total_groups": total_groups,
            "total_catalogs": len(rows),
        },
    }


@app.get("/api/catalogs/full")
async def get_full_catalog_info(_: dict = Depends(require_perm("tab.catalog"))):
    return await run_in_threadpool(sync_full_catalog, "auto", False)


@app.get("/api/catalogs/{catalog_id}")
def get_single_catalog(catalog_id: int, _: dict = Depends(require_perm("tab.catalog"))):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM catalog_pdfs WHERE id = ?", (catalog_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="PDF-каталог не найден")
        return _serialize_catalog_row(row)
    finally:
        conn.close()


@app.delete("/api/catalogs/{catalog_id}")
def delete_catalog_pdf(catalog_id: int, user: dict = Depends(require_perm("catalog.delete"))):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM catalog_pdfs WHERE id = ?", (catalog_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="PDF-каталог не найден")

        filename = row["filename"]
        series = row["series"]
        section = row["section"]
        cur.execute("DELETE FROM catalog_pdfs WHERE id = ?", (catalog_id,))
        log_activity(
            conn,
            action="catalog_deleted",
            username=user["username"],
            sku=f"Серия {series}",
            message=f"Удалён PDF ({section})",
            fmt="PDF",
            entity_type="catalog",
            catalog_id=None,
        )
        conn.commit()
    finally:
        conn.close()

    full_path = _is_safe_child(CATALOGS_DIR, filename)
    if full_path:
        _safe_remove_file(full_path)

    return {"status": "ok", "deleted_id": catalog_id, "series": series}


class CatalogCartValidateRequest(BaseModel):
    catalog_ids: List[int]


@app.post("/api/catalogs/cart/validate")
def validate_catalog_cart(req: CatalogCartValidateRequest, _: dict = Depends(require_perm("tab.catalog"))):
    if not req.catalog_ids:
        return {"items": []}
    unique_ids = list(dict.fromkeys(req.catalog_ids))
    conn = get_db()
    try:
        cur = conn.cursor()
        ph = ",".join("?" for _ in unique_ids)
        cur.execute(f"SELECT * FROM catalog_pdfs WHERE id IN ({ph})", unique_ids)
        rows = {}
        for r in cur.fetchall():
            rows[r["id"]] = {
                "catalog_id": r["id"],
                "series": r["series"],
                "section": r["section"],
                "description": r["description"] or "" if "description" in r.keys() else "",
                "display_title": f"Серия {r['series']}",
                "download_name": r["download_name"],
                "file_size": r["file_size"],
                "size_human": format_file_size(r["file_size"]),
                "page_count": r["page_count"],
                "file_mtime": r["file_mtime"],
            }
        return {"items": [rows[cid] for cid in unique_ids if cid in rows]}
    finally:
        conn.close()


@app.post("/api/catalogs/export/download")
def export_catalogs_zip(
    catalog_ids: str = Form("[]"),
    group_by_section: str = Form("true"),
    user: dict = Depends(require_perm("catalog.download")),
):
    try:
        ids = [int(x) for x in json.loads(catalog_ids)]
    except Exception:
        raise HTTPException(status_code=400, detail="Неверный список каталогов")
    if not ids:
        raise HTTPException(status_code=400, detail="Корзина каталогов пуста")

    grouped = group_by_section.lower() in ("true", "1", "yes", "on")
    conn = get_db()
    try:
        cur = conn.cursor()
        ph = ",".join("?" for _ in ids)
        cur.execute(
            f"SELECT * FROM catalog_pdfs WHERE id IN ({ph}) ORDER BY section ASC, series ASC",
            ids,
        )
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        conn.close()

    zs = zipstream.ZipStream(compress_type=zipfile.ZIP_STORED)
    used_arcnames: set[str] = set()
    added_count = 0

    for r in rows:
        full_path = _is_safe_child(CATALOGS_DIR, r["filename"])
        if not full_path:
            continue
        if grouped:
            folder = make_safe_segment(r["section"])
            base_name = f"{make_safe_segment(r['series'])}.pdf"
            arcname = f"{folder}/{base_name}"
        else:
            # Без раскладки по папкам оставляем префикс раздела, но убираем описание _[...]
            flat_stem = make_safe_segment(f"({r['section']})_{r['series']}")
            base_name = f"{flat_stem}.pdf"
            arcname = base_name

        if arcname in used_arcnames:
            stem, ext = os.path.splitext(base_name)
            candidate = f"{stem}_{r['id']}{ext}"
            arcname = f"{make_safe_segment(r['section'])}/{candidate}" if grouped else candidate

        used_arcnames.add(arcname)
        zs.add_path(full_path, arcname)
        added_count += 1

    if added_count == 0:
        raise HTTPException(status_code=404, detail="Выбранные PDF-файлы не найдены на диске")

    unique_series = list(dict.fromkeys(r["series"] for r in rows if r.get("series")))
    record_usage_event(
        "catalog_zip",
        user,
        target_type="catalog_zip",
        target_key=f"ZIP PDF ({added_count} шт.)",
        meta={
            "count": added_count,
            "series": unique_series[:80],
        },
    )

    date_str = datetime.now().strftime("%Y-%m-%d")
    return StreamingResponse(
        zs,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="catalogs_pdf_{date_str}.zip"'},
    )


# --- API Авторизации ---
class LoginPayload(BaseModel):
    username: str
    password: str


class PasswordChangePayload(BaseModel):
    current_password: str
    new_password: str


@app.post("/api/login")
def api_login(payload: LoginPayload, response: Response):
    user = authenticate_user(payload.username, payload.password)
    if not user:
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")
    set_session_cookie(response, user["username"], user["token_version"])
    record_usage_event("login", user, target_type="auth", target_key=user["username"])
    return {"status": "ok", **serialize_user_for_client(user)}


@app.post("/api/logout")
def api_logout(response: Response):
    clear_session_cookie(response)
    return {"status": "ok"}


@app.get("/api/me")
def api_me(user: dict = Depends(get_current_user)):
    return {"authenticated": True, **serialize_user_for_client(user)}


@app.post("/api/me/password")
def api_change_own_password(
    payload: PasswordChangePayload,
    response: Response,
    user: dict = Depends(get_current_user),
):
    updated = change_own_password(
        user["id"],
        payload.current_password,
        payload.new_password,
    )
    set_session_cookie(response, updated["username"], updated["token_version"])
    return {"status": "ok", "message": "Пароль обновлён. Остальные сессии завершены."}
