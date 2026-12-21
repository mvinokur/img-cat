import os
import re
import time
from datetime import datetime
from PIL import Image
from database import get_db
from config import ORIGINALS_DIR, THUMBS_DIR, ALLOWED_ROOT_PREFIXES

def parse_filename(filename: str):
    """
    Разбирает имя файла на (sku, sku_norm, angle_num, ext, categories_tuple).
    Возвращает None, если невозможно определить категорию.
    """
    base, ext = os.path.splitext(filename)
    ext = ext.lower().lstrip('.')
    if ext not in ('jpg', 'jpeg', 'png'):
        return None
    if ext == 'jpeg':
        ext = 'jpg'

    # Выделяем номер ракурса ТОЛЬКО после нижнего подчеркивания (_1, _(1)) или пробела перед скобкой (1)
    match = re.match(r'^(?P<sku>.+?)(?:_\s*\(?(?P<angle>\d+)\)?|\s+\((?P<angle_paren>\d+)\))$', base.strip())
    if match:
        sku = match.group('sku').strip()
        angle_num = int(match.group('angle') or match.group('angle_paren'))
    else:
        sku = base.strip()
        angle_num = 0  # Файл без суффикса получает индекс 0 и идет первым

    sku_norm = re.sub(r'\s+', ' ', sku).upper()

    # Разбиваем артикул по дефису или пробелу для определения категорий
    parts = [p for p in re.split(r'[-\s]+', sku_norm) if p]
    
    # Если меньше 2 частей (нет ни дефиса, ни пробела) — отклоняем
    if len(parts) < 2:
        return None

    cat1 = parts[0]
    if ALLOWED_ROOT_PREFIXES and cat1 not in ALLOWED_ROOT_PREFIXES:
        return None

    cat2 = f"{parts[0]}-{parts[1]}" if len(parts) >= 2 else None
    cat3 = f"{parts[0]}-{parts[1]}-{parts[2]}" if len(parts) >= 3 else None

    return {
        "sku": sku,
        "sku_norm": sku_norm,
        "angle_num": angle_num,
        "ext": ext,
        "cat1": cat1,
        "cat2": cat2,
        "cat3": cat3
    }

def make_thumbnail(source_path: str, thumb_rel_path: str):
    full_thumb_path = os.path.join(THUMBS_DIR, thumb_rel_path)
    os.makedirs(os.path.dirname(full_thumb_path), exist_ok=True)
    with Image.open(source_path) as img:
        if img.mode in ("RGBA", "P"):
            bg = Image.new("RGB", img.size, (248, 250, 252))
            bg.paste(img, mask=img.split()[3] if img.mode == "RGBA" else None)
            img = bg
        else:
            img = img.convert("RGB")
        img.thumbnail((420, 420))
        img.save(full_thumb_path, "JPEG", quality=82)

def process_single_file(filename: str, file_bytes: bytes, mtime: float, report: dict):
    """
    Обрабатывает один файл, проверяет актуальность даты и сохраняет в БД.
    """
    parsed = parse_filename(filename)
    if not parsed:
        report["rejected"].append(f"{filename} (не удалось определить категорию или формат)")
        return

    conn = get_db()
    cur = conn.cursor()

    # 1. Находим или создаем карточку товара
    cur.execute("SELECT id FROM products WHERE sku_normalized = ?", (parsed["sku_norm"],))
    row = cur.fetchone()
    if row:
        product_id = row["id"]
    else:
        cur.execute("""
            INSERT INTO products (sku, sku_normalized, cat_level1, cat_level2, cat_level3, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (parsed["sku"], parsed["sku_norm"], parsed["cat1"], parsed["cat2"], parsed["cat3"], time.time()))
        product_id = cur.lastrowid

    # 2. Проверяем существующий ракурс
    cur.execute("""
        SELECT id, jpg_path, jpg_mtime, png_path, png_mtime, thumb_path 
        FROM media_angles WHERE product_id = ? AND angle_num = ?
    """, (product_id, parsed["angle_num"]))
    angle_row = cur.fetchone()

    ext = parsed["ext"]
    existing_mtime = angle_row[f"{ext}_mtime"] if angle_row else 0

    if existing_mtime > 0 and mtime <= (existing_mtime + 2):
        old_dt = datetime.fromtimestamp(existing_mtime).strftime("%d.%m.%Y %H:%M")
        new_dt = datetime.fromtimestamp(mtime).strftime("%d.%m.%Y %H:%M")
        report["outdated"].append(f"{filename} (загружаемый от {new_dt} не новее текущего от {old_dt})")
        conn.close()
        return

    # 3. Сохраняем файл на диск (если ракурс 0 — без цифры в конце, иначе с _1, _2)
    safe_sku = re.sub(r'[^\w\-. ]', '_', parsed["sku"])
    suffix_str = "" if parsed["angle_num"] == 0 else f"_{parsed['angle_num']}"
    
    rel_file_path = os.path.join(parsed["cat1"], f"{safe_sku}{suffix_str}.{ext}")
    full_file_path = os.path.join(ORIGINALS_DIR, rel_file_path)
    os.makedirs(os.path.dirname(full_file_path), exist_ok=True)

    with open(full_file_path, "wb") as f:
        f.write(file_bytes)
    os.utime(full_file_path, (mtime, mtime))

    # 4. Генерируем миниатюру с тем же суффиксом
    thumb_rel_path = os.path.join(parsed["cat1"], f"{safe_sku}{suffix_str}.jpg")
    need_thumb = False
    if ext == "jpg":
        need_thumb = True
    elif not angle_row or not angle_row["jpg_path"]:
        need_thumb = True

    if need_thumb:
        try:
            make_thumbnail(full_file_path, thumb_rel_path)
        except Exception as e:
            report["rejected"].append(f"{filename} (ошибка чтения картинки: {e})")
            conn.close()
            return

    # 5. Обновляем запись в БД
    if not angle_row:
        cur.execute(f"""
            INSERT INTO media_angles (product_id, angle_num, {ext}_path, {ext}_mtime, thumb_path)
            VALUES (?, ?, ?, ?, ?)
        """, (product_id, parsed["angle_num"], rel_file_path, mtime, thumb_rel_path))
    else:
        cur.execute(f"""
            UPDATE media_angles SET {ext}_path = ?, {ext}_mtime = ?, thumb_path = ?
            WHERE id = ?
        """, (rel_file_path, mtime, thumb_rel_path, angle_row["id"]))

    cur.execute("UPDATE products SET updated_at = ? WHERE id = ?", (time.time(), product_id))
    conn.commit()
    conn.close()

    action_label = "Обновлен (новая версия)" if existing_mtime > 0 else "Добавлен"
    report["uploaded"].append(f"{filename} — {action_label}")