import os
import re
import threading
import time

from config import CATALOG_SYNC_COOLDOWN_SEC, CATALOGS_DIR
from database import get_db, log_activity

try:
    from pypdf import PdfReader  # type: ignore

    PYPDF_AVAILABLE = True
except ImportError:
    PdfReader = None
    PYPDF_AVAILABLE = False

_INVISIBLE_RE = re.compile(r"[\uFEFF\u200B-\u200F\u2060\uFFFD\x00-\x1F\x7F-\x9F]")
_PDF_NAME_RE = re.compile(r"^\(([^)]+)\)_(.+?)\.pdf$", re.IGNORECASE)
_TEMP_SUFFIXES = (".tmp", ".part", ".crdownload", ".swp", ".bak")

_sync_lock = threading.Lock()
_last_sync_ts = 0.0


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
    safe = re.sub(r'[^\w\-. ()]+', "_", text).strip()
    return safe or "section"


def parse_catalog_filename(filename: str) -> dict | None:
    """
    Разбирает имя файла вида '(Раздел)_Серия.pdf' строго по ПЕРВОМУ подчёркиванию после ')'.
    Исходное имя файла сохраняется отдельно для точного обращения к файловой системе.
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
    # Берём всё после первого '_' до '.pdf', сохраняя внутренние подчёркивания (например, QBY_BFD)
    series = clean_invisible(match.group(2))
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
    }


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
        return len(reader.pages), None
    except Exception as e:
        return None, f"не удалось прочитать страницы ({e})"


def _serialize_catalog_row(row) -> dict:
    d = dict(row)
    d["display_title"] = f"Серия {d['series']}"
    d["size_human"] = format_file_size(d.get("file_size"))
    d["version"] = int(d.get("file_mtime") or 0)
    return d


def is_pypdf_available() -> bool:
    return PYPDF_AVAILABLE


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

        report = {
            "skipped_cooldown": False,
            "pypdf_available": PYPDF_AVAILABLE,
            "added": [],
            "updated": [],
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

                    parsed = parse_catalog_filename(name)
                    if not parsed:
                        report["invalid"].append(
                            f"{clean_invisible(name)} (ожидается формат (Раздел)_Серия.pdf)"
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

            # 1. Добавляем новые и обновляем изменённые файлы
            for fname, (full_path, parsed, st) in sorted(disk_entries.items()):
                existing = db_rows.get(fname)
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
                            file_size, file_mtime, page_count, change_type, last_change_at, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?, ?, ?)
                        """,
                        (
                            fname,
                            parsed["download_name"],
                            parsed["section"],
                            parsed["section_norm"],
                            parsed["series"],
                            parsed["series_norm"],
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
                    existing["download_name"] != parsed["download_name"]
                    or existing["section"] != parsed["section"]
                    or existing["series"] != parsed["series"]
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
                        SET download_name = ?, section = ?, section_norm = ?, series = ?, series_norm = ?,
                            file_size = ?, file_mtime = ?, page_count = ?,
                            change_type = 'updated', last_change_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            parsed["download_name"],
                            parsed["section"],
                            parsed["section_norm"],
                            parsed["series"],
                            parsed["series_norm"],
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
                        SET download_name = ?, section = ?, section_norm = ?, series = ?, series_norm = ?,
                            page_count = ?
                        WHERE id = ?
                        """,
                        (
                            parsed["download_name"],
                            parsed["section"],
                            parsed["section_norm"],
                            parsed["series"],
                            parsed["series_norm"],
                            page_count,
                            existing["id"],
                        ),
                    )

            # 2. Удаляем из БД записи для файлов, которых больше нет в папке
            for fname, existing in db_rows.items():
                if fname not in disk_entries and fname not in skip_delete_names:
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

        return report
    finally:
        _sync_lock.release()
