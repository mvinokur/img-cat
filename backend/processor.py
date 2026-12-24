import io
import os
import re
import tempfile
import time
from datetime import datetime
from PIL import Image
from database import get_db, log_activity
from config import ORIGINALS_DIR, THUMBS_DIR, ALLOWED_ROOT_PREFIXES

THUMB_JPG_BOX = (420, 420)
THUMB_WEBP_BOX = (640, 640)  # Для 2560×1920 (4:3) и 2560×1919 даёт ровно 640×480 (ровно ÷4)
THUMB_WEBP_QUALITY = 82
THUMB_WEBP_ALPHA_QUALITY = 92
THUMB_WEBP_METHOD = 4
_RESAMPLE_LANCZOS = getattr(getattr(Image, "Resampling", Image), "LANCZOS")


def make_safe_sku(sku: str) -> str:
    return re.sub(r'[^\w\-. ]', '_', sku).strip()


def build_angle_rel_path(cat1: str, sku: str, angle_num: int, ext: str) -> str:
    safe_sku = make_safe_sku(sku)
    suffix_str = "" if angle_num == 0 else f"_{angle_num}"
    return os.path.join(cat1, f"{safe_sku}{suffix_str}.{ext}")


def parse_sku_metadata(sku_raw: str) -> dict | None:
    """
    Проверяет артикул и выделяет уровни категорий.
    Возвращает None, если артикул некорректен или не содержит разделителя.
    """
    sku = (sku_raw or "").strip()
    if not sku or "/" in sku or "\\" in sku or "\x00" in sku:
        return None
    if sku in (".", "..") or ".." in sku.split("/"):
        return None

    sku_norm = re.sub(r'\s+', ' ', sku).upper()
    parts = [p for p in re.split(r'[-\s]+', sku_norm) if p]
    if len(parts) < 2:
        return None

    cat1 = parts[0]
    if cat1 in (".", "..") or "/" in cat1 or "\\" in cat1:
        return None
    if ALLOWED_ROOT_PREFIXES and cat1 not in ALLOWED_ROOT_PREFIXES:
        return None

    if not make_safe_sku(sku) or make_safe_sku(sku) in (".", ".."):
        return None

    cat2 = f"{parts[0]}-{parts[1]}" if len(parts) >= 2 else None
    cat3 = f"{parts[0]}-{parts[1]}-{parts[2]}" if len(parts) >= 3 else None

    return {
        "sku": sku,
        "sku_norm": sku_norm,
        "cat1": cat1,
        "cat2": cat2,
        "cat3": cat3,
    }


def parse_filename(filename: str):
    clean_name = os.path.basename(filename.replace("\\", "/"))
    base, ext = os.path.splitext(clean_name)
    ext = ext.lower().lstrip('.')
    if ext not in ('jpg', 'jpeg', 'png'):
        return None
    if ext == 'jpeg':
        ext = 'jpg'

    # Номер ракурса ТОЛЬКО после нижнего подчеркивания (_1, _(1)) или пробела перед скобкой (1)
    match = re.match(
        r'^(?P<sku>.+?)(?:_\s*\(?(?P<angle>\d+)\)?|\s+\((?P<angle_paren>\d+)\))$',
        base.strip(),
    )
    if match:
        sku_raw = match.group('sku').strip()
        angle_num = int(match.group('angle') or match.group('angle_paren'))
    else:
        sku_raw = base.strip()
        angle_num = 0  # Файл без суффикса получает индекс 0 и идет первым

    meta = parse_sku_metadata(sku_raw)
    if not meta:
        return None

    return {
        **meta,
        "angle_num": angle_num,
        "ext": ext,
    }


def _validate_image_bytes(file_bytes: bytes) -> None:
    with Image.open(io.BytesIO(file_bytes)) as img:
        img.verify()


def make_thumbnail_to_path(file_bytes: bytes, dest_path: str) -> None:
    with Image.open(io.BytesIO(file_bytes)) as img:
        if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (248, 250, 252))
            bg.paste(rgba, mask=rgba.split()[3])
            img = bg
        else:
            img = img.convert("RGB")
        img.thumbnail(THUMB_JPG_BOX, _RESAMPLE_LANCZOS)
        img.save(dest_path, "JPEG", quality=82)


def make_webp_thumbnail_to_path(file_bytes: bytes, dest_path: str) -> tuple[int, int]:
    """Создаёт лёгкое WebP-превью с сохранением прозрачности (640×480 для 2560×1920/1919)."""
    with Image.open(io.BytesIO(file_bytes)) as img:
        has_alpha = img.mode in ("RGBA", "LA", "PA") or (
            img.mode == "P" and "transparency" in img.info
        )
        img = img.convert("RGBA" if has_alpha else "RGB")
        img.thumbnail(THUMB_WEBP_BOX, _RESAMPLE_LANCZOS)
        img.save(
            dest_path,
            "WEBP",
            quality=THUMB_WEBP_QUALITY,
            alpha_quality=THUMB_WEBP_ALPHA_QUALITY,
            method=THUMB_WEBP_METHOD,
        )
        return img.size


def _ensure_dir_readable(dir_path: str, stop_dir: str) -> None:
    os.makedirs(dir_path, exist_ok=True)
    real_stop = os.path.realpath(stop_dir)
    cur_dir = os.path.realpath(dir_path)
    while True:
        try:
            mode = os.stat(cur_dir).st_mode
            if (mode & 0o555) != 0o555:
                os.chmod(cur_dir, mode | 0o755)
        except OSError:
            pass
        if cur_dir == real_stop or os.path.commonpath([real_stop, cur_dir]) != real_stop:
            break
        parent = os.path.dirname(cur_dir)
        if parent == cur_dir:
            break
        cur_dir = parent


def _safe_remove(path: str | None) -> None:
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass


def process_single_file(
    filename: str,
    file_bytes: bytes,
    mtime: float,
    report: dict,
    username: str = "system",
):
    display_name = os.path.basename(filename.replace("\\", "/"))
    parsed = parse_filename(display_name)
    if not parsed:
        report["rejected"].append(f"{display_name} (не удалось определить категорию или формат)")
        return

    conn = get_db()
    tmp_orig_path = None
    tmp_thumb_path = None
    tmp_thumb_webp_path = None
    try:
        cur = conn.cursor()

        cur.execute("SELECT id, sku, cat_level1 FROM products WHERE sku_normalized = ?", (parsed["sku_norm"],))
        product_row = cur.fetchone()
        product_id = product_row["id"] if product_row else None
        canonical_sku = product_row["sku"] if product_row else parsed["sku"]
        canonical_cat1 = product_row["cat_level1"] if product_row else parsed["cat1"]

        angle_row = None
        if product_id is not None:
            cur.execute("""
                SELECT id, jpg_path, jpg_mtime, png_path, png_mtime, thumb_path, thumb_webp_path
                FROM media_angles WHERE product_id = ? AND angle_num = ?
            """, (product_id, parsed["angle_num"]))
            angle_row = cur.fetchone()

        ext = parsed["ext"]
        existing_mtime = angle_row[f"{ext}_mtime"] if angle_row else 0

        if existing_mtime > 0 and mtime <= (existing_mtime + 2):
            old_dt = datetime.fromtimestamp(existing_mtime).strftime("%d.%m.%Y %H:%M")
            new_dt = datetime.fromtimestamp(mtime).strftime("%d.%m.%Y %H:%M")
            report["outdated"].append(
                f"{display_name} (загружаемый от {new_dt} не новее текущего от {old_dt})"
            )
            return

        rel_file_path = build_angle_rel_path(canonical_cat1, canonical_sku, parsed["angle_num"], ext)
        full_file_path = os.path.join(ORIGINALS_DIR, rel_file_path)

        existing_thumb = angle_row["thumb_path"] if angle_row else None
        existing_thumb_exists = bool(
            existing_thumb and os.path.exists(os.path.join(THUMBS_DIR, existing_thumb))
        )
        need_thumb = (
            ext == "jpg"
            or not angle_row
            or not angle_row["jpg_path"]
            or not existing_thumb_exists
        )
        existing_thumb_webp = angle_row["thumb_webp_path"] if angle_row else None
        need_thumb_webp = ext == "png"

        # Сначала проверяем картинку (не создавая пустых папок и записей в БД при ошибке)
        try:
            _validate_image_bytes(file_bytes)
        except Exception as e:
            report["rejected"].append(f"{display_name} (ошибка чтения картинки: {e})")
            return

        new_thumb_rel_path = build_angle_rel_path(canonical_cat1, canonical_sku, parsed["angle_num"], "jpg")
        full_thumb_path = os.path.join(THUMBS_DIR, new_thumb_rel_path)

        new_thumb_webp_rel_path = build_angle_rel_path(canonical_cat1, canonical_sku, parsed["angle_num"], "webp")
        full_thumb_webp_path = os.path.join(THUMBS_DIR, new_thumb_webp_rel_path)

        if need_thumb:
            _ensure_dir_readable(os.path.dirname(full_thumb_path), THUMBS_DIR)
            fd_t, tmp_thumb_path = tempfile.mkstemp(
                prefix=".tmp_thumb_", suffix=".jpg", dir=os.path.dirname(full_thumb_path)
            )
            os.close(fd_t)
            try:
                make_thumbnail_to_path(file_bytes, tmp_thumb_path)
            except Exception as e:
                report["rejected"].append(f"{display_name} (ошибка генерации превью: {e})")
                return
            os.chmod(tmp_thumb_path, 0o644)
            os.utime(tmp_thumb_path, (mtime, mtime))

        if need_thumb_webp:
            _ensure_dir_readable(os.path.dirname(full_thumb_webp_path), THUMBS_DIR)
            fd_w, tmp_thumb_webp_path = tempfile.mkstemp(
                prefix=".tmp_webp_", suffix=".webp", dir=os.path.dirname(full_thumb_webp_path)
            )
            os.close(fd_w)
            try:
                make_webp_thumbnail_to_path(file_bytes, tmp_thumb_webp_path)
            except Exception as e:
                report["rejected"].append(f"{display_name} (ошибка генерации WebP-превью: {e})")
                return
            os.chmod(tmp_thumb_webp_path, 0o644)
            os.utime(tmp_thumb_webp_path, (mtime, mtime))

        _ensure_dir_readable(os.path.dirname(full_file_path), ORIGINALS_DIR)
        fd_o, tmp_orig_path = tempfile.mkstemp(
            prefix=".tmp_orig_", suffix=f".{ext}", dir=os.path.dirname(full_file_path)
        )
        with os.fdopen(fd_o, "wb") as f:
            f.write(file_bytes)
        os.chmod(tmp_orig_path, 0o644)
        os.utime(tmp_orig_path, (mtime, mtime))

        final_thumb_rel_path = new_thumb_rel_path if need_thumb else existing_thumb
        final_thumb_webp_rel_path = new_thumb_webp_rel_path if need_thumb_webp else existing_thumb_webp
        old_rel_path = angle_row[f"{ext}_path"] if angle_row else None
        now_ts = time.time()

        if product_id is None:
            cur.execute("""
                INSERT INTO products (sku, sku_normalized, cat_level1, cat_level2, cat_level3, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (parsed["sku"], parsed["sku_norm"], parsed["cat1"], parsed["cat2"], parsed["cat3"], now_ts, now_ts))
            product_id = cur.lastrowid

        if not angle_row:
            cur.execute(f"""
                INSERT INTO media_angles (product_id, angle_num, {ext}_path, {ext}_mtime, thumb_path, thumb_webp_path, sort_order)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (product_id, parsed["angle_num"], rel_file_path, mtime, final_thumb_rel_path, final_thumb_webp_rel_path, parsed["angle_num"]))
        else:
            cur.execute(f"""
                UPDATE media_angles SET {ext}_path = ?, {ext}_mtime = ?, thumb_path = ?, thumb_webp_path = ?
                WHERE id = ?
            """, (rel_file_path, mtime, final_thumb_rel_path, final_thumb_webp_rel_path, angle_row["id"]))

        cur.execute("UPDATE products SET updated_at = ? WHERE id = ?", (now_ts, product_id))

        is_update = existing_mtime > 0
        fmt_label = ext.upper()
        angle_label = "главный" if parsed["angle_num"] == 0 else f"ракурс #{parsed['angle_num']}"
        log_action = "updated" if is_update else "added"
        log_msg = (
            f"Обновлён {fmt_label} ({angle_label})"
            if is_update
            else f"Добавлен {fmt_label} ({angle_label})"
        )
        log_activity(
            conn,
            action=log_action,
            username=username,
            sku=canonical_sku,
            message=log_msg,
            product_id=product_id,
            angle_num=parsed["angle_num"],
            fmt=fmt_label,
            created_at=now_ts,
        )

        os.replace(tmp_orig_path, full_file_path)
        tmp_orig_path = None
        if tmp_thumb_path is not None:
            os.replace(tmp_thumb_path, full_thumb_path)
            tmp_thumb_path = None
        if tmp_thumb_webp_path is not None:
            os.replace(tmp_thumb_webp_path, full_thumb_webp_path)
            tmp_thumb_webp_path = None

        conn.commit()

        # Если сменился регистр имени файла — удаляем старую версию
        if old_rel_path and old_rel_path != rel_file_path:
            _safe_remove(os.path.join(ORIGINALS_DIR, old_rel_path))
        if need_thumb and existing_thumb and existing_thumb != final_thumb_rel_path:
            _safe_remove(os.path.join(THUMBS_DIR, existing_thumb))
        if need_thumb_webp and existing_thumb_webp and existing_thumb_webp != final_thumb_webp_rel_path:
            _safe_remove(os.path.join(THUMBS_DIR, existing_thumb_webp))

        action_label = "Обновлен (новая версия)" if is_update else "Добавлен"
        report["uploaded"].append(f"{display_name} — {action_label}")
    except Exception as e:
        conn.rollback()
        report["rejected"].append(f"{display_name} (ошибка сохранения: {e})")
    finally:
        _safe_remove(tmp_orig_path)
        _safe_remove(tmp_thumb_path)
        _safe_remove(tmp_thumb_webp_path)
        conn.close()