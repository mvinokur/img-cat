import json
import os
import re
import shutil
import tempfile
import zipfile
from contextlib import asynccontextmanager
from datetime import datetime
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
from config import BASE_DIR, ORIGINALS_DIR, THUMBS_DIR
from database import get_db, init_db
from processor import process_single_file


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


@app.get("/api/products")
def get_products(
    q: str = "",
    skus: str = "",
    cat1: str = "",
    cat2: str = "",
    cat3: str = "",
    incomplete_only: bool = False,
    page: int = 1,
    limit: int = 48,
    _: dict = Depends(get_current_user),
):
    page = max(1, page)
    limit = max(1, min(limit, 200))

    conn = get_db()
    try:
        cur = conn.cursor()

        where_clauses = ["1=1"]
        params = []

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
                for token in cleaned_skus:
                    sku_clauses.append(
                        "(p.sku_normalized = ? OR p.sku_normalized LIKE ? ESCAPE '\\' OR p.sku_normalized LIKE ? ESCAPE '\\')"
                    )
                    escaped = token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    params.extend([token, f"{escaped}-%", f"{escaped}_%"])
                where_clauses.append("(" + " OR ".join(sku_clauses) + ")")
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

        cur.execute(f"""
            SELECT p.* FROM products p
            WHERE {where_sql}
            ORDER BY p.sku ASC
            LIMIT ? OFFSET ?
        """, params + [limit, offset])
        products = [dict(r) for r in cur.fetchall()]

        for p in products:
            cur.execute(
                """
                SELECT * FROM media_angles
                WHERE product_id = ?
                ORDER BY sort_order ASC, angle_num ASC
                """,
                (p["id"],),
            )
            angles = []
            for a in cur.fetchall():
                angle_dict = dict(a)
                angle_dict["version"] = _compute_angle_version(angle_dict)
                angles.append(angle_dict)
            p["angles"] = angles

        return {"total": total, "page": page, "items": products}
    finally:
        conn.close()


@app.delete("/api/products/{product_id}")
def delete_product_series(
    product_id: int,
    _: dict = Depends(require_delete),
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
                if os.path.exists(full_path):
                    try:
                        os.remove(full_path)
                    except OSError:
                        pass

    return {"status": "ok", "deleted_id": product_id, "sku": product["sku"]}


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


def process_saved_temp_file(temp_path: str, fname: str, file_mtime: float, report: dict):
    try:
        clean_fname = os.path.basename(fname)
        if clean_fname.lower().endswith(".zip"):
            try:
                with zipfile.ZipFile(temp_path, 'r') as zf:
                    all_names = zf.namelist()
                    norm_paths = [n.lower().replace(" ", "") for n in all_names]
                    has_no_bg = any("экспорт(безфона)/" in p for p in norm_paths)
                    has_white_bg = any("экспорт(белыйфон)/" in p for p in norm_paths)

                    if not (has_no_bg and has_white_bg):
                        report["rejected"].append(
                            f"Архив {clean_fname} отклонен: внутри должны быть обе папки 'Экспорт(без фона)' и 'Экспорт(белый фон)'"
                        )
                        return

                    for info in zf.infolist():
                        if info.is_dir():
                            continue
                        norm_entry = info.filename.lower().replace(" ", "")
                        if "экспорт(безфона)/" in norm_entry or "экспорт(белыйфон)/" in norm_entry:
                            inner_name = os.path.basename(info.filename)
                            if not inner_name or inner_name.startswith("."):
                                continue
                            dt = datetime(*info.date_time)
                            zip_mtime = dt.timestamp()
                            file_bytes = zf.read(info.filename)
                            process_single_file(inner_name, file_bytes, zip_mtime, report)
            except zipfile.BadZipFile:
                report["rejected"].append(f"{clean_fname} — поврежденный ZIP-архив")
        else:
            with open(temp_path, "rb") as f:
                process_single_file(clean_fname, f.read(), file_mtime, report)
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


@app.post("/api/upload")
async def upload_files(
    files: List[UploadFile] = File(...),
    mtimes: str = Form("[]"),
    _: dict = Depends(require_upload),
):
    report = {"uploaded": [], "outdated": [], "rejected": []}
    try:
        client_mtimes = json.loads(mtimes)
    except Exception:
        client_mtimes = []

    for idx, upload in enumerate(files):
        fname = os.path.basename(upload.filename or "file")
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
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
            raise

        await run_in_threadpool(process_saved_temp_file, temp_path, fname, file_mtime, report)

    return report


class ExportRequest(BaseModel):
    angle_ids: List[int]
    format_choice: str  # "jpg", "png", "both"
    group_by_sku: bool = True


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
        safe_folder = re.sub(r'[^\w\-. ]', '_', r['sku']).strip() or f"product_{r['product_id']}"
        folder_prefix = f"{safe_folder}/" if group_by_sku else ""
        if format_choice in ("jpg", "both") and r["jpg_path"]:
            full_path = os.path.join(ORIGINALS_DIR, r["jpg_path"])
            if os.path.exists(full_path):
                arcname = (
                    f"{folder_prefix}JPG/{os.path.basename(full_path)}"
                    if format_choice == "both"
                    else f"{folder_prefix}{os.path.basename(full_path)}"
                )
                zs.add_path(full_path, arcname)

        if format_choice in ("png", "both") and r["png_path"]:
            full_path = os.path.join(ORIGINALS_DIR, r["png_path"])
            if os.path.exists(full_path):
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
