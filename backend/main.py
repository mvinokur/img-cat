import os
import json
import zipfile
from datetime import datetime
from typing import List, Optional
from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.responses import StreamingResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
import zipstream
import tempfile
import shutil
import re
from fastapi.concurrency import run_in_threadpool
from fastapi import Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel
from auth import authenticate_user, clear_session_cookie, get_current_user, set_session_cookie

from database import init_db, get_db
from processor import process_single_file
# from gsheets_sync import sync_google_sheet
from config import ORIGINALS_DIR, THUMBS_DIR

app = FastAPI()

@app.on_event("startup")
def on_startup():
    init_db()

# Раздача статики (фронтенд и картинки)
app.mount("/storage/originals", StaticFiles(directory=ORIGINALS_DIR), name="originals")
app.mount("/storage/thumbs", StaticFiles(directory=THUMBS_DIR), name="thumbs")

@app.get("/")
def serve_index():
    return FileResponse("/opt/catalog-app/frontend/index.html")

@app.get("/upload-items")
def serve_upload():
    return FileResponse("/opt/catalog-app/frontend/index.html")

# --- API Каталога и Поиска ---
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
    _: str = Depends(get_current_user)
):
    conn = get_db()
    cur = conn.cursor()

    where_clauses = ["1=1"]
    params = []

    if skus.strip():
        cleaned_skus = []
        for line in re.split(r'[\r\n,;]+', skus):
            part = line.strip()
            if not part:
                continue
            # Отбрасываем текстовое описание после пробела/табуляции (например, "SA-RHF-50 Регулятор давления")
            sku_token = re.split(r'\s+', part, maxsplit=1)[0].strip().upper()
            if sku_token:
                cleaned_skus.append(sku_token)

        # Убираем дубликаты, сохраняя порядок
        cleaned_skus = list(dict.fromkeys(cleaned_skus))

        if cleaned_skus:
            sku_clauses = []
            for token in cleaned_skus:
                # Точное совпадение ИЛИ продолжение через дефис/подчёркивание (например, SA-RHF-50 -> SA-RHF-50-25)
                sku_clauses.append("(p.sku_normalized = ? OR p.sku_normalized LIKE ? ESCAPE '\\' OR p.sku_normalized LIKE ? ESCAPE '\\')")
                escaped = token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                params.extend([token, f"{escaped}-%", f"{escaped}_%"])
            where_clauses.append("(" + " OR ".join(sku_clauses) + ")")
        else:
            where_clauses.append("1=0")
    elif q.strip():
        where_clauses.append("p.sku_normalized LIKE ?")
        params.append(f"%{q.strip().upper()}%")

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
        where_clauses.append("EXISTS (SELECT 1 FROM media_angles m WHERE m.product_id = p.id AND (m.jpg_path IS NULL OR m.png_path IS NULL))")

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
        cur.execute("SELECT * FROM media_angles WHERE product_id = ? ORDER BY angle_num ASC", (p["id"],))
        p["angles"] = [dict(a) for a in cur.fetchall()]

    conn.close()
    return {"total": total, "page": page, "items": products}


@app.delete("/api/products/{product_id}")
def delete_product_series(
    product_id: int, 
    _: str = Depends(get_current_user)):
    conn = get_db()
    cur = conn.cursor()

    cur.execute("SELECT id, sku FROM products WHERE id = ?", (product_id,))
    product = cur.fetchone()
    if not product:
        conn.close()
        raise HTTPException(status_code=404, detail="Товар не найден")

    # Собираем пути ко всем файлам ракурсов этого товара
    cur.execute("SELECT jpg_path, png_path, thumb_path FROM media_angles WHERE product_id = ?", (product_id,))
    angles = cur.fetchall()

    # Удаляем запись из products (media_angles удалятся каскадно благодаря ON DELETE CASCADE)
    cur.execute("DELETE FROM products WHERE id = ?", (product_id,))
    conn.commit()
    conn.close()

    # Удаляем файлы с диска (если они существуют)
    for a in angles:
        for base_dir, rel_key in [
            (ORIGINALS_DIR, "jpg_path"),
            (ORIGINALS_DIR, "png_path"),
            (THUMBS_DIR, "thumb_path"),
        ]:
            rel_path = a[rel_key]
            if rel_path:
                full_path = os.path.join(base_dir, rel_path)
                if os.path.exists(full_path):
                    try:
                        os.remove(full_path)
                    except OSError:
                        pass

    return {"status": "ok", "deleted_id": product_id, "sku": product["sku"]}

# --- API Дерева категорий и словаря ---
@app.get("/api/categories")
def get_categories(_: str = Depends(get_current_user)):
    conn = get_db()
    cur = conn.cursor()

    cur.execute("SELECT prefix, title FROM category_dictionary")
    dictionary = {r["prefix"]: r["title"] for r in cur.fetchall()}

    cur.execute("SELECT cat_level1, cat_level2, cat_level3, COUNT(*) as cnt FROM products GROUP BY cat_level1, cat_level2, cat_level3")
    rows = cur.fetchall()
    conn.close()

    tree = {}
    for r in rows:
        c1, c2, c3, cnt = r["cat_level1"], r["cat_level2"], r["cat_level3"], r["cnt"]
        if c1 not in tree:
            tree[c1] = {"code": c1, "title": dictionary.get(c1, c1), "count": 0, "children": {}}
        tree[c1]["count"] += cnt

        if c2:
            if c2 not in tree[c1]["children"]:
                tree[c1]["children"][c2] = {"code": c2, "title": dictionary.get(c2, c2), "count": 0, "children": {}}
            tree[c1]["children"][c2]["count"] += cnt

            if c3:
                if c3 not in tree[c1]["children"][c2]["children"]:
                    tree[c1]["children"][c2]["children"][c3] = {"code": c3, "title": dictionary.get(c3, c3), "count": 0}
                tree[c1]["children"][c2]["children"][c3]["count"] += cnt

    return {"tree": tree, "dictionary": dictionary}

class DictItem(BaseModel):
    prefix: str
    title: str

@app.post("/api/dictionary")
def update_dictionary(item: DictItem, _: str = Depends(get_current_user)):
    conn = get_db()
    cur = conn.cursor()
    prefix_clean = item.prefix.strip().upper()
    if item.title.strip():
        cur.execute("INSERT OR REPLACE INTO category_dictionary (prefix, title) VALUES (?, ?)", (prefix_clean, item.title.strip()))
    else:
        cur.execute("DELETE FROM category_dictionary WHERE prefix = ?", (prefix_clean,))
    conn.commit()
    conn.close()
    return {"status": "ok"}

# --- API Загрузки файлов и ZIP ---
def process_saved_temp_file(temp_path: str, fname: str, file_mtime: float, report: dict):
    """Синхронная обработка временного файла с диска (работает в отдельном потоке)."""
    try:
        if fname.lower().endswith(".zip"):
            try:
                with zipfile.ZipFile(temp_path, 'r') as zf:
                    all_names = zf.namelist()
                    norm_paths = [n.lower().replace(" ", "") for n in all_names]
                    has_no_bg = any("экспорт(безфона)/" in p for p in norm_paths)
                    has_white_bg = any("экспорт(белыйфон)/" in p for p in norm_paths)

                    if not (has_no_bg and has_white_bg):
                        report["rejected"].append(
                            f"Архив {fname} отклонен: внутри должны быть обе папки 'Экспорт(без фона)' и 'Экспорт(белый фон)'"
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
                            # Читаем из архива строго по одному файлу, не забивая RAM
                            file_bytes = zf.read(info.filename)
                            process_single_file(inner_name, file_bytes, zip_mtime, report)
            except zipfile.BadZipFile:
                report["rejected"].append(f"{fname} — поврежденный ZIP-архив")
        else:
            with open(temp_path, "rb") as f:
                process_single_file(fname, f.read(), file_mtime, report)
    finally:
        # Обязательно удаляем временный файл с диска
        if os.path.exists(temp_path):
            os.remove(temp_path)


@app.post("/api/upload")
async def upload_files(
    files: List[UploadFile] = File(...),
    mtimes: str = Form("[]"),
    _: str = Depends(get_current_user)
):
    report = {"uploaded": [], "outdated": [], "rejected": []}
    try:
        client_mtimes = json.loads(mtimes)
    except Exception:
        client_mtimes = []

    for idx, upload in enumerate(files):
        fname = upload.filename
        file_mtime = (client_mtimes[idx] / 1000.0) if idx < len(client_mtimes) else datetime.now().timestamp()

        # Потоково сбрасываем входящий файл на диск без загрузки в RAM
        suffix = os.path.splitext(fname)[1]
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            shutil.copyfileobj(upload.file, tmp)
            temp_path = tmp.name

        # Запускаем разбор архива и генерацию превью в фоновом потоке
        await run_in_threadpool(process_saved_temp_file, temp_path, fname, file_mtime, report)

    return report

# --- API Скачивания корзины (Потоковый ZIP) ---
class ExportRequest(BaseModel):
    angle_ids: List[int]
    format_choice: str  # "jpg", "png", "both"
    group_by_sku: bool = True

@app.post("/api/export")
def export_cart(req: ExportRequest, _: str = Depends(get_current_user)):
    if not req.angle_ids:
        raise HTTPException(status_code=400, detail="Корзина пуста")

    conn = get_db()
    cur = conn.cursor()
    placeholders = ",".join("?" for _ in req.angle_ids)
    cur.execute(f"""
        SELECT m.*, p.sku 
        FROM media_angles m
        JOIN products p ON m.product_id = p.id
        WHERE m.id IN ({placeholders})
    """, req.angle_ids)
    rows = [dict(r) for r in cur.fetchall()]
    conn.close()

    zs = zipstream.ZipStream(compress_type=zipfile.ZIP_STORED)

    for r in rows:
        folder_prefix = f"{r['sku']}/" if req.group_by_sku else ""
        if req.format_choice in ("jpg", "both") and r["jpg_path"]:
            full_path = os.path.join(ORIGINALS_DIR, r["jpg_path"])
            if os.path.exists(full_path):
                arcname = f"{folder_prefix}JPG/{os.path.basename(full_path)}" if req.format_choice == "both" else f"{folder_prefix}{os.path.basename(full_path)}"
                zs.add_path(full_path, arcname)

        if req.format_choice in ("png", "both") and r["png_path"]:
            full_path = os.path.join(ORIGINALS_DIR, r["png_path"])
            if os.path.exists(full_path):
                arcname = f"{folder_prefix}PNG/{os.path.basename(full_path)}" if req.format_choice == "both" else f"{folder_prefix}{os.path.basename(full_path)}"
                zs.add_path(full_path, arcname)

    return StreamingResponse(
        zs,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="catalog_export.zip"'}
    )
class LoginPayload(BaseModel):
    username: str
    password: str


@app.post("/api/login")
def api_login(payload: LoginPayload, response: Response):
    user = authenticate_user(payload.username, payload.password)
    if not user:
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")
    set_session_cookie(response, user)
    return {"status": "ok", "username": user}


@app.post("/api/logout")
def api_logout(response: Response):
    clear_session_cookie(response)
    return {"status": "ok"}


@app.get("/api/me")
def api_me(username: str = Depends(get_current_user)):
    return {"authenticated": True, "username": username}

# --- API Синхронизации Google Sheets ---
# @app.post("/api/sync-sheets")
# def trigger_sync():
#     try:
#         return sync_google_sheet()
#     except Exception as e:
#         raise HTTPException(status_code=500, detail=str(e))