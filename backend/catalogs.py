import os
import re
import threading
import time

from config import (
    CATALOG_SYNC_COOLDOWN_SEC,
    CATALOGS_DIR,
    FULL_CATALOG_DIR,
    FULL_CATALOG_FILENAME,
)
from database import get_db, log_activity

try:
    from pypdf import PdfReader  # type: ignore

    PYPDF_AVAILABLE = True
except ImportError:
    PdfReader = None
    PYPDF_AVAILABLE = False

_INVISIBLE_RE = re.compile(r"[\uFEFF\u200B-\u200F\u2060\uFFFD\x00-\x1F\x7F-\x9F]")
_PDF_NAME_RE = re.compile(r"^\(([^)]+)\)_(.+?)(?:_+\[([^\]]*)\])?\.pdf$", re.IGNORECASE)
_TEMP_SUFFIXES = (".tmp", ".part", ".crdownload", ".swp", ".bak")

_sync_lock = threading.Lock()
_last_sync_ts = 0.0
_full_sync_lock = threading.Lock()

# Паттерны поиска кода версии на 1-й странице полного каталога (напр. "Версия: #M0326001221")
_VERSION_CODE_PATTERNS = (
    re.compile(r"версия\s*[:：]?\s*#\s*([A-Za-zА-Яа-яЁё])\s*(03)\s*(\d{2})\s*(\d{2})\s*(\d{2})\s*(\d{2})(?!\d)", re.IGNORECASE),
    re.compile(r"#\s*([A-Za-zА-Яа-яЁё])\s*(03)\s*(\d{2})\s*(\d{2})\s*(\d{2})\s*(\d{2})(?!\d)"),
    re.compile(r"#\s*([A-Za-zА-Яа-яЁё])\s*(\d{2})\s*(\d{2})\s*(\d{2})\s*(\d{2})\s*(\d{2})(?!\d)"),
)

_RU_MONTHS = {
    "01": "январь",
    "02": "февраль",
    "03": "март",
    "04": "апрель",
    "05": "май",
    "06": "июнь",
    "07": "июль",
    "08": "август",
    "09": "сентябрь",
    "10": "октябрь",
    "11": "ноябрь",
    "12": "декабрь",
}

_DESIGNER_NAMES = {
    "M": "Максим",
    "М": "Максим",
}


def clean_invisible(text: str) -> str:
    """Убирает BOM (U+FEFF), невидимые символы форматирования и управляющие коды."""
    cleaned = _INVISIBLE_RE.sub("", text).replace("\u00A0", " ")
    return re.sub(r"\s+", " ", cleaned).strip()


def format_file_size(num_bytes: int | None) -> str:
    size = int(num_bytes or 0)
    if size < 1024:
        return f"{size} Б"
    if size < 1024 * 1024:
        kb = size / 1024
        return f"{kb:.0f} КБ" if kb >= 100 else f"{kb:.1f} КБ"
    mb = size / (1024 * 1024)
    if mb < 1024:
        return f"{mb:.1f} МБ" if mb < 100 else f"{mb:.0f} МБ"
    return f"{mb / 1024:.2f} ГБ"


def make_safe_segment(text: str) -> str:
    safe = re.sub(r'[^\w\-. (),]+', "_", text).strip()
    safe = re.sub(r'_+', "_", safe).strip(" .")
    return safe or "section"


def parse_catalog_filename(filename: str) -> dict | None:
    """
    Разбирает имя файла вида '(Раздел)_Серия.pdf' или '(Раздел)_Серия_[Описание].pdf'.
    Раздел отделяется по ПЕРВОМУ подчёркиванию после ')', внутренние подчёркивания
    в серии (например, QBY_BFD) сохраняются, а необязательное описание берётся из
    завершающего блока '_[...]'. Исходное имя сохраняется для доступа к файлу.
    """
    if "/" in filename or "\\" in filename or "\x00" in filename:
        return None
    if filename.startswith("."):
        return None
    lower_name = filename.lower()
    if any(lower_name.endswith(sfx) for sfx in _TEMP_SUFFIXES):
        return None
    if not lower_name.endswith(".pdf"):
        return None

    cleaned = clean_invisible(filename)
    match = _PDF_NAME_RE.match(cleaned)
    if not match:
        return None

    section = clean_invisible(match.group(1))
    series = clean_invisible(match.group(2))
    raw_desc = match.group(3)
    description = clean_invisible(raw_desc) if raw_desc is not None else ""
    if not section or not series:
        return None

    download_name = f"({section})_{series}.pdf"
    return {
        "filename": filename,
        "download_name": download_name,
        "section": section,
        "section_norm": section.upper(),
        "series": series,
        "series_norm": series.upper(),
        "description": description,
        "description_norm": description.upper(),
    }


_PT_TO_MM = 25.4 / 72.0
_SPREAD_MIN_WIDTH_MM = 350.0  # A4 альб. = 297 мм, разворот 2×A4 = 420 мм


def _get_logical_page_count_for_sheet(page) -> int:
    """Считает лист за 2 стр., если это горизонтальный разворот (ширина >= 350 мм)."""
    width_pt = None
    height_pt = None

    for box_attr in ("trimbox", "cropbox", "mediabox"):
        try:
            box = getattr(page, box_attr, None)
            if box is not None:
                w = abs(float(box.width))
                h = abs(float(box.height))
                if w > 0 and h > 0:
                    width_pt, height_pt = w, h
                    break
        except Exception:
            continue

    if width_pt is None or height_pt is None:
        return 1

    try:
        rotation = int(page.rotation or 0) % 360
    except Exception:
        rotation = 0
    if rotation in (90, 270):
        width_pt, height_pt = height_pt, width_pt

    try:
        user_unit = float(getattr(page, "user_unit", 1) or 1)
    except Exception:
        user_unit = 1.0

    width_mm = width_pt * user_unit * _PT_TO_MM
    height_mm = height_pt * user_unit * _PT_TO_MM

    if width_mm > height_mm and width_mm >= _SPREAD_MIN_WIDTH_MM:
        return 2
    return 1


def _count_pdf_pages(full_path: str) -> tuple[int | None, str | None]:
    if not PYPDF_AVAILABLE or PdfReader is None:
        return None, None
    try:
        reader = PdfReader(full_path, strict=False)
        if getattr(reader, "is_encrypted", False):
            try:
                reader.decrypt("")
            except Exception:
                return None, "PDF защищён паролем"
        total_pages = 0
        for page in reader.pages:
            try:
                total_pages += _get_logical_page_count_for_sheet(page)
            except Exception:
                total_pages += 1
        return total_pages, None
    except Exception as e:
        return None, f"не удалось прочитать страницы ({e})"


def _serialize_catalog_row(row) -> dict:
    d = dict(row)
    d["description"] = d.get("description") or ""
    d["description_norm"] = d.get("description_norm") or ""
    d["display_title"] = f"Серия {d['series']}"
    d["size_human"] = format_file_size(d.get("file_size"))
    d["version"] = int(d.get("file_mtime") or 0)
    return d


def is_pypdf_available() -> bool:
    return PYPDF_AVAILABLE


def _ensure_readable_mode(path: str, st: os.stat_result | None = None, is_dir: bool = False) -> None:
    """Выставляет права 0755 для папки и 0644 для PDF, если Nginx (www-data) не хватает чтения."""
    try:
        mode = (st if st is not None else os.stat(path)).st_mode
        required = 0o555 if is_dir else 0o444
        target = 0o755 if is_dir else 0o644
        if (mode & required) != required:
            os.chmod(path, target)
    except OSError:
        pass


def sync_catalogs(username: str = "auto", force: bool = False) -> dict:
    """
    Синхронизирует папку CATALOGS_DIR с таблицей catalog_pdfs.
    По умолчанию срабатывает не чаще чем раз в CATALOG_SYNC_COOLDOWN_SEC секунд.
    """
    global _last_sync_ts

    now_check = time.time()
    if not force and (now_check - _last_sync_ts) < CATALOG_SYNC_COOLDOWN_SEC:
        return {"skipped_cooldown": True, "pypdf_available": PYPDF_AVAILABLE}

    acquired = _sync_lock.acquire(blocking=force)
    if not acquired:
        return {"skipped_cooldown": True, "pypdf_available": PYPDF_AVAILABLE}

    try:
        now_ts = time.time()
        if not force and (now_ts - _last_sync_ts) < CATALOG_SYNC_COOLDOWN_SEC:
            return {"skipped_cooldown": True, "pypdf_available": PYPDF_AVAILABLE}

        os.makedirs(CATALOGS_DIR, exist_ok=True)
        _ensure_readable_mode(CATALOGS_DIR, is_dir=True)

        report = {
            "skipped_cooldown": False,
            "pypdf_available": PYPDF_AVAILABLE,
            "added": [],
            "updated": [],
            "renamed": [],
            "removed": [],
            "invalid": [],
            "errors": [],
            "skipped": [],
            "total": 0,
        }

        # Читаем состояние папки на диске
        disk_entries: dict[str, tuple[str, dict, os.stat_result]] = {}
        skip_delete_names: set[str] = set()
        try:
            with os.scandir(CATALOGS_DIR) as it:
                for entry in it:
                    try:
                        if not entry.is_file(follow_symlinks=True):
                            continue
                    except OSError as e:
                        skip_delete_names.add(entry.name)
                        report["errors"].append(f"{entry.name}: ошибка проверки файла ({e})")
                        continue

                    name = entry.name
                    if name.startswith("."):
                        continue
                    lower = name.lower()
                    if any(lower.endswith(sfx) for sfx in _TEMP_SUFFIXES):
                        continue
                    if not lower.endswith(".pdf"):
                        continue

                    try:
                        st = entry.stat()
                    except OSError as e:
                        skip_delete_names.add(name)
                        report["errors"].append(f"{name}: не удалось прочитать метаданные ({e})")
                        continue

                    if st.st_size == 0:
                        skip_delete_names.add(name)
                        report["skipped"].append(f"{name} (пустой файл, возможно ещё копируется)")
                        continue

                    if not force and (now_ts - st.st_mtime) < 2.0:
                        skip_delete_names.add(name)
                        report["skipped"].append(f"{name} (изменён меньше 2 сек. назад)")
                        continue

                    _ensure_readable_mode(entry.path, st=st)
                    parsed = parse_catalog_filename(name)
                    if not parsed:
                        report["invalid"].append(
                            f"{clean_invisible(name)} (ожидается формат (Раздел)_Серия.pdf или (Раздел)_Серия_[Описание].pdf)"
                        )
                        continue

                    disk_entries[name] = (entry.path, parsed, st)
        except OSError as e:
            report["errors"].append(f"Не удалось прочитать папку {CATALOGS_DIR}: {e}")
            return report

        # Не удаляем из БД файлы, которые просто пропущены из-за свежей записи/ошибки чтения

        conn = get_db()
        try:
            cur = conn.cursor()
            cur.execute("SELECT * FROM catalog_pdfs")
            db_rows = {r["filename"]: dict(r) for r in cur.fetchall()}
            is_initial_import = len(db_rows) == 0

            # Подготовка бесшовного сопоставления переименованных файлов (например, добавили _[Описание])
            # Совпадение по (section_norm, series_norm) считается валидным только при однозначной паре 1-к-1.
            unmatched_db_by_key: dict[tuple[str, str], list[str]] = {}
            for old_fname, row in db_rows.items():
                if old_fname not in disk_entries and old_fname not in skip_delete_names:
                    key = (row["section_norm"], row["series_norm"])
                    unmatched_db_by_key.setdefault(key, []).append(old_fname)

            unmatched_disk_by_key: dict[tuple[str, str], list[str]] = {}
            for new_fname, (_, parsed, _) in disk_entries.items():
                if new_fname not in db_rows:
                    key = (parsed["section_norm"], parsed["series_norm"])
                    unmatched_disk_by_key.setdefault(key, []).append(new_fname)

            rename_map: dict[str, str] = {}  # new_fname -> old_fname
            matched_old_fnames: set[str] = set()
            for key, new_list in unmatched_disk_by_key.items():
                old_list = unmatched_db_by_key.get(key)
                if old_list and len(new_list) == 1 and len(old_list) == 1:
                    rename_map[new_list[0]] = old_list[0]
                    matched_old_fnames.add(old_list[0])

            renamed_log_items: list[tuple[int, dict]] = []

            # 1. Добавляем новые, перепривязываем переименованные и обновляем изменённые файлы
            for fname, (full_path, parsed, st) in sorted(disk_entries.items()):
                was_renamed = fname in rename_map
                existing = db_rows.get(rename_map[fname]) if was_renamed else db_rows.get(fname)
                file_size = int(st.st_size)
                file_mtime = float(st.st_mtime)

                if existing is None:
                    page_count, err = _count_pdf_pages(full_path)
                    if err:
                        report["errors"].append(f"{parsed['download_name']}: {err}")

                    change_ts = file_mtime if is_initial_import else now_ts
                    cur.execute(
                        """
                        INSERT INTO catalog_pdfs (
                            filename, download_name, section, section_norm, series, series_norm,
                            description, description_norm,
                            file_size, file_mtime, page_count, change_type, last_change_at, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?, ?)
                        """,
                        (
                            fname,
                            parsed["download_name"],
                            parsed["section"],
                            parsed["section_norm"],
                            parsed["series"],
                            parsed["series_norm"],
                            parsed["description"],
                            parsed["description_norm"],
                            file_size,
                            file_mtime,
                            page_count,
                            change_ts,
                            now_ts,
                            now_ts,
                        ),
                    )
                    new_id = cur.lastrowid
                    size_str = format_file_size(file_size)
                    pages_str = f"{page_count} стр." if page_count is not None else "стр. н/д"
                    log_activity(
                        conn,
                        action="catalog_added",
                        username=username,
                        sku=f"Серия {parsed['series']}",
                        message=f"Добавлен PDF ({parsed['section']}, {size_str}, {pages_str})",
                        fmt="PDF",
                        created_at=now_ts,
                        entity_type="catalog",
                        catalog_id=new_id,
                    )
                    report["added"].append(f"{parsed['download_name']} ({size_str}, {pages_str})")
                    continue

                file_changed = (
                    existing["file_size"] != file_size
                    or abs(float(existing["file_mtime"]) - file_mtime) > 1.0
                )
                meta_changed = (
                    was_renamed
                    or existing["download_name"] != parsed["download_name"]
                    or existing["section"] != parsed["section"]
                    or existing["series"] != parsed["series"]
                    or (existing.get("description") or "") != parsed["description"]
                    or (existing.get("description_norm") or "") != parsed["description_norm"]
                )
                need_page_backfill = (
                    not file_changed and existing["page_count"] is None and PYPDF_AVAILABLE
                )

                if file_changed:
                    page_count, err = _count_pdf_pages(full_path)
                    if err:
                        report["errors"].append(f"{parsed['download_name']}: {err}")

                    cur.execute(
                        """
                        UPDATE catalog_pdfs
                        SET filename = ?, download_name = ?, section = ?, section_norm = ?,
                            series = ?, series_norm = ?, description = ?, description_norm = ?,
                            file_size = ?, file_mtime = ?, page_count = ?,
                            change_type = 'updated', last_change_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            fname,
                            parsed["download_name"],
                            parsed["section"],
                            parsed["section_norm"],
                            parsed["series"],
                            parsed["series_norm"],
                            parsed["description"],
                            parsed["description_norm"],
                            file_size,
                            file_mtime,
                            page_count,
                            now_ts,
                            now_ts,
                            existing["id"],
                        ),
                    )
                    size_str = format_file_size(file_size)
                    pages_str = f"{page_count} стр." if page_count is not None else "стр. н/д"
                    log_activity(
                        conn,
                        action="catalog_updated",
                        username=username,
                        sku=f"Серия {parsed['series']}",
                        message=f"Обновлён PDF ({parsed['section']}, {size_str}, {pages_str})",
                        fmt="PDF",
                        created_at=now_ts,
                        entity_type="catalog",
                        catalog_id=existing["id"],
                    )
                    report["updated"].append(f"{parsed['download_name']} ({size_str}, {pages_str})")
                elif need_page_backfill or meta_changed:
                    page_count = existing["page_count"]
                    if need_page_backfill:
                        counted, err = _count_pdf_pages(full_path)
                        if err:
                            report["errors"].append(f"{parsed['download_name']}: {err}")
                        else:
                            page_count = counted
                    cur.execute(
                        """
                        UPDATE catalog_pdfs
                        SET filename = ?, download_name = ?, section = ?, section_norm = ?,
                            series = ?, series_norm = ?, description = ?, description_norm = ?,
                            page_count = ?
                        WHERE id = ?
                        """,
                        (
                            fname,
                            parsed["download_name"],
                            parsed["section"],
                            parsed["section_norm"],
                            parsed["series"],
                            parsed["series_norm"],
                            parsed["description"],
                            parsed["description_norm"],
                            page_count,
                            existing["id"],
                        ),
                    )
                    if was_renamed:
                        desc_note = f"[{parsed['description']}]" if parsed["description"] else "без описания"
                        report["renamed"].append(f"{parsed['download_name']} — {desc_note}")
                        renamed_log_items.append((existing["id"], parsed))

            # Логируем переименования аккуратно, чтобы массовая миграция не засоряла журнал
            if len(renamed_log_items) > 5:
                log_activity(
                    conn,
                    action="catalog_renamed",
                    username=username,
                    sku="Миграция имён PDF",
                    message=f"Обновлены имена/описания файлов: {len(renamed_log_items)} шт. (корзины и ID сохранены)",
                    fmt="PDF",
                    created_at=now_ts,
                    entity_type="catalog",
                    catalog_id=None,
                )
            else:
                for cat_id, parsed_item in renamed_log_items:
                    desc_note = parsed_item["description"] or "без описания"
                    log_activity(
                        conn,
                        action="catalog_renamed",
                        username=username,
                        sku=f"Серия {parsed_item['series']}",
                        message=f"Обновлено имя файла ({parsed_item['section']}: {desc_note})",
                        fmt="PDF",
                        created_at=now_ts,
                        entity_type="catalog",
                        catalog_id=cat_id,
                    )

            # 2. Удаляем из БД записи для файлов, которых больше нет в папке (и не переименованы)
            for fname, existing in db_rows.items():
                if fname not in disk_entries and fname not in skip_delete_names and fname not in matched_old_fnames:
                    cur.execute("DELETE FROM catalog_pdfs WHERE id = ?", (existing["id"],))
                    log_activity(
                        conn,
                        action="catalog_deleted",
                        username=username,
                        sku=f"Серия {existing['series']}",
                        message=f"Файл удалён с диска ({existing['section']})",
                        fmt="PDF",
                        created_at=now_ts,
                        entity_type="catalog",
                        catalog_id=None,
                    )
                    report["removed"].append(existing["download_name"])

            cur.execute("SELECT COUNT(*) AS cnt FROM catalog_pdfs")
            report["total"] = cur.fetchone()["cnt"]
            conn.commit()
            _last_sync_ts = time.time()
        except Exception as e:
            conn.rollback()
            report["errors"].append(f"Ошибка синхронизации БД: {e}")
        finally:
            conn.close()

    finally:
        _sync_lock.release()

    try:
        full_info = sync_full_catalog(username=username, force=False)
        report["full_catalog_event"] = full_info.get("event")
        report["full_catalog"] = full_info
    except Exception as e:
        report["errors"].append(f"Полный каталог: {e}")

    return report


def recount_all_pages() -> dict:
    """
    Пересчитывает page_count для всех уже проиндексированных PDF-каталогов
    по новой логике разворотов, не трогая change_type, last_change_at и журнал.
    """
    report = {
        "pypdf_available": PYPDF_AVAILABLE,
        "total": 0,
        "updated": 0,
        "unchanged": 0,
        "missing": [],
        "errors": [],
        "examples": [],
    }
    if not PYPDF_AVAILABLE:
        report["errors"].append("Библиотека pypdf не установлена")
        return report

    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT id, filename, download_name, page_count FROM catalog_pdfs ORDER BY id ASC")
        rows = [dict(r) for r in cur.fetchall()]
        report["total"] = len(rows)

        for r in rows:
            full_path = os.path.join(CATALOGS_DIR, r["filename"])
            if not os.path.exists(full_path):
                report["missing"].append(r["download_name"])
                continue

            new_count, err = _count_pdf_pages(full_path)
            if err or new_count is None:
                report["errors"].append(f"{r['download_name']}: {err or 'не удалось посчитать'}")
                continue

            old_count = r["page_count"]
            if new_count != old_count:
                cur.execute(
                    "UPDATE catalog_pdfs SET page_count = ? WHERE id = ?",
                    (new_count, r["id"]),
                )
                report["updated"] += 1
                if len(report["examples"]) < 20:
                    report["examples"].append(f"{r['download_name']}: {old_count} -> {new_count} стр.")
            else:
                report["unchanged"] += 1

        conn.commit()
    except Exception as e:
        conn.rollback()
        report["errors"].append(f"Ошибка пересчёта БД: {e}")
    finally:
        conn.close()

    return report


# --- Полный электронный каталог (отдельная папка, не попадает в ленту серий) ---
def extract_version_code_from_text(raw_text: str | None) -> str | None:
    """Ищет на 1-й странице метку вида '#M0326001221' и возвращает её без лишних пробелов."""
    if not raw_text:
        return None
    cleaned = clean_invisible(raw_text)
    if not cleaned:
        return None
    for pattern in _VERSION_CODE_PATTERNS:
        m = pattern.search(cleaned)
        if m:
            letter, brandbook, year, reserve, month, day = m.groups()
            return f"#{letter.upper()}{brandbook}{year}{reserve}{month}{day}"
    return None


def parse_version_segments(version_code: str | None) -> dict | None:
    """Разбивает '#M0326001221' на смысловые сегменты для инфографики."""
    if not version_code:
        return None
    m = re.fullmatch(r"#([A-Za-zА-Яа-яЁё])(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})", version_code.strip())
    if not m:
        return None
    letter, brandbook, year, reserve, month, day = m.groups()
    letter_u = letter.upper()
    return {
        "code": f"#{letter_u}{brandbook}{year}{reserve}{month}{day}",
        "designer": letter_u,
        "designer_name": _DESIGNER_NAMES.get(letter_u, "код дизайнера"),
        "brandbook": brandbook,
        "year": year,
        "year_full": f"20{year}",
        "reserve": reserve,
        "month": month,
        "month_name": _RU_MONTHS.get(month, f"месяц {month}"),
        "day": day,
    }


def _inspect_full_catalog_pdf(full_path: str) -> tuple[int | None, str | None, str | None]:
    """Читает PDF один раз: считает логические страницы (с разворотами) и ищет код версии на 1-й стр."""
    if not PYPDF_AVAILABLE or PdfReader is None:
        return None, None, None
    try:
        reader = PdfReader(full_path, strict=False)
        if getattr(reader, "is_encrypted", False):
            try:
                reader.decrypt("")
            except Exception:
                return None, None, "PDF защищён паролем"

        total_pages = 0
        for page in reader.pages:
            try:
                total_pages += _get_logical_page_count_for_sheet(page)
            except Exception:
                total_pages += 1

        version_code = None
        if len(reader.pages) > 0:
            try:
                first_text = reader.pages[0].extract_text() or ""
                version_code = extract_version_code_from_text(first_text)
            except Exception:
                version_code = None

        return total_pages, version_code, None
    except Exception as e:
        return None, None, f"не удалось прочитать PDF ({e})"


def _serialize_full_catalog(row: dict | None, exists: bool, event: str | None = None, error: str | None = None) -> dict:
    if not exists or not row:
        return {
            "exists": False,
            "filename": FULL_CATALOG_FILENAME,
            "file_size": 0,
            "size_human": "0 Б",
            "file_mtime": 0,
            "version": 0,
            "page_count": None,
            "version_code": None,
            "version_parts": None,
            "pypdf_available": PYPDF_AVAILABLE,
            "event": event,
            "error": error,
        }
    vcode = row.get("version_code")
    fmtime = float(row.get("file_mtime") or 0)
    fsize = int(row.get("file_size") or 0)
    return {
        "exists": True,
        "filename": row.get("filename") or FULL_CATALOG_FILENAME,
        "file_size": fsize,
        "size_human": format_file_size(fsize),
        "file_mtime": fmtime,
        "version": int(fmtime),
        "page_count": row.get("page_count"),
        "version_code": vcode,
        "version_parts": parse_version_segments(vcode),
        "pypdf_available": PYPDF_AVAILABLE,
        "event": event,
        "error": error,
    }


def sync_full_catalog(username: str = "auto", force: bool = False) -> dict:
    """
    Проверяет файл FULL_CATALOG_FILENAME в FULL_CATALOG_DIR и кэширует метаданные
    в таблице full_catalog_meta. Не трогает catalog_pdfs (в ленту не попадает),
    при добавлении/обновлении/удалении пишет запись в activity_log (entity_type='catalog').
    """
    acquired = _full_sync_lock.acquire(blocking=force)
    if not acquired:
        conn = get_db()
        try:
            row = conn.execute("SELECT * FROM full_catalog_meta WHERE id = 1").fetchone()
            return _serialize_full_catalog(dict(row) if row else None, exists=bool(row))
        finally:
            conn.close()

    try:
        os.makedirs(FULL_CATALOG_DIR, exist_ok=True)
        _ensure_readable_mode(FULL_CATALOG_DIR, is_dir=True)
        full_path = os.path.join(FULL_CATALOG_DIR, FULL_CATALOG_FILENAME)
        now_ts = time.time()

        conn = get_db()
        try:
            cur = conn.cursor()
            prev_row = cur.execute("SELECT * FROM full_catalog_meta WHERE id = 1").fetchone()
            prev = dict(prev_row) if prev_row else None

            if not os.path.isfile(full_path):
                event = None
                if prev is not None:
                    cur.execute("DELETE FROM full_catalog_meta WHERE id = 1")
                    log_activity(
                        conn,
                        action="full_catalog_deleted",
                        username=username,
                        sku="Полный каталог",
                        message=f"Файл удалён с диска ({FULL_CATALOG_FILENAME})",
                        fmt="PDF",
                        created_at=now_ts,
                        entity_type="catalog",
                        catalog_id=None,
                    )
                    conn.commit()
                    event = "removed"
                return _serialize_full_catalog(None, exists=False, event=event)

            st = os.stat(full_path)
            _ensure_readable_mode(full_path, st=st)
            file_size = int(st.st_size)
            file_mtime = float(st.st_mtime)

            if file_size <= 0:
                return _serialize_full_catalog(prev, exists=bool(prev), error="Файл пустой или ещё загружается")

            # Защита от чтения файла прямо в процессе копирования по SFTP/WinSCP
            if not force and 0 <= (now_ts - file_mtime) < 2.0:
                return _serialize_full_catalog(prev, exists=bool(prev), error="Файл обновляется, попробуйте через пару секунд")

            same_file = (
                prev is not None
                and prev.get("filename") == FULL_CATALOG_FILENAME
                and int(prev.get("file_size") or 0) == file_size
                and abs(float(prev.get("file_mtime") or 0) - file_mtime) < 1.0
            )
            need_backfill = prev is not None and prev.get("page_count") is None and PYPDF_AVAILABLE

            if same_file and not force and not need_backfill:
                return _serialize_full_catalog(prev, exists=True)

            page_count, version_code, err = _inspect_full_catalog_pdf(full_path)
            if err:
                # Сохраняем размер/дату, чтобы файл можно было скачать, но возвращаем текст замечания
                if prev is not None and same_file:
                    return _serialize_full_catalog(prev, exists=True, error=err)
                page_count = prev.get("page_count") if same_file and prev else None
                version_code = prev.get("version_code") if same_file and prev else None

            cur.execute(
                """
                INSERT INTO full_catalog_meta (id, filename, file_size, file_mtime, page_count, version_code, updated_at)
                VALUES (1, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    filename = excluded.filename,
                    file_size = excluded.file_size,
                    file_mtime = excluded.file_mtime,
                    page_count = excluded.page_count,
                    version_code = excluded.version_code,
                    updated_at = excluded.updated_at
                """,
                (FULL_CATALOG_FILENAME, file_size, file_mtime, page_count, version_code, now_ts),
            )

            event = None
            if not same_file and not err:
                parts = []
                if page_count is not None:
                    parts.append(f"{page_count} стр.")
                parts.append(format_file_size(file_size))
                if version_code:
                    parts.append(version_code)
                details = ", ".join(parts)
                if prev is None:
                    event = "added"
                    action = "full_catalog_added"
                    msg = f"Добавлен полный каталог ({details})"
                else:
                    event = "updated"
                    action = "full_catalog_updated"
                    msg = f"Обновлён полный каталог ({details})"
                log_activity(
                    conn,
                    action=action,
                    username=username,
                    sku="Полный каталог",
                    message=msg,
                    fmt="PDF",
                    created_at=now_ts,
                    entity_type="catalog",
                    catalog_id=None,
                )

            conn.commit()
            updated_row = {
                "filename": FULL_CATALOG_FILENAME,
                "file_size": file_size,
                "file_mtime": file_mtime,
                "page_count": page_count,
                "version_code": version_code,
            }
            return _serialize_full_catalog(updated_row, exists=True, event=event, error=err)
        except Exception as e:
            conn.rollback()
            return _serialize_full_catalog(None, exists=False, error=f"Ошибка чтения полного каталога: {e}")
        finally:
            conn.close()
    finally:
        _full_sync_lock.release()
