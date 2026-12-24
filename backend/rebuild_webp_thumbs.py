#!/usr/bin/env python3
"""
Разовый (и идемпотентный) генератор прозрачных WebP-превью для всех уже
загруженных PNG в каталоге.

Не трогает оригиналы, thumb_path (JPEG), created_at/updated_at и activity_log.

Использование:
    /opt/catalog-app/backend/venv/bin/python rebuild_webp_thumbs.py --dry-run
    /opt/catalog-app/backend/venv/bin/python rebuild_webp_thumbs.py
    /opt/catalog-app/backend/venv/bin/python rebuild_webp_thumbs.py --force
"""
import argparse
import os
import tempfile
import time

from config import ORIGINALS_DIR, THUMBS_DIR
from database import get_db, init_db
from processor import (
    THUMB_WEBP_ALPHA_QUALITY,
    THUMB_WEBP_BOX,
    THUMB_WEBP_METHOD,
    THUMB_WEBP_QUALITY,
    _ensure_dir_readable,
    build_angle_rel_path,
    make_webp_thumbnail_to_path,
)


def _format_bytes(n: int) -> str:
    size = float(n)
    if size < 1024:
        return f"{int(size)} Б"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} КБ"
    if size < 1024 * 1024 * 1024:
        return f"{size / (1024 * 1024):.2f} МБ"
    return f"{size / (1024 * 1024 * 1024):.2f} ГБ"


def rebuild_webp_thumbs(dry_run: bool = False, force: bool = False, limit: int = 0) -> dict:
    init_db()
    stats = {
        "total_png": 0,
        "generated": 0,
        "skipped": 0,
        "missing": 0,
        "errors": [],
        "orig_bytes": 0,
        "webp_bytes": 0,
        "sizes_seen": {},
        "elapsed_sec": 0.0,
    }
    t_start = time.perf_counter()

    conn = get_db()
    try:
        cur = conn.cursor()
        sql = """
            SELECT m.id, m.product_id, m.angle_num, m.png_path, m.png_mtime, m.thumb_webp_path,
                   p.sku, p.cat_level1
            FROM media_angles m
            JOIN products p ON p.id = m.product_id
            WHERE m.png_path IS NOT NULL
            ORDER BY m.id ASC
        """
        rows = [dict(r) for r in cur.execute(sql).fetchall()]
        if limit > 0:
            rows = rows[:limit]
        stats["total_png"] = len(rows)

        mode_label = "DRY-RUN" if dry_run else ("FORCE" if force else "NORMAL")
        print(
            f"Найдено ракурсов с PNG: {len(rows)} | режим: {mode_label} | "
            f"box={THUMB_WEBP_BOX}, q={THUMB_WEBP_QUALITY}, alpha_q={THUMB_WEBP_ALPHA_QUALITY}, method={THUMB_WEBP_METHOD}"
        )

        pending_commits = 0
        for idx, row in enumerate(rows, 1):
            src_abs = os.path.join(ORIGINALS_DIR, row["png_path"])
            if not os.path.exists(src_abs):
                stats["missing"] += 1
                stats["errors"].append(f"#{row['id']} ({row['sku']}): не найден PNG {row['png_path']}")
                continue

            rel_webp = build_angle_rel_path(row["cat_level1"], row["sku"], row["angle_num"], "webp")
            dst_abs = os.path.join(THUMBS_DIR, rel_webp)
            old_rel_webp = row["thumb_webp_path"]

            if not force and old_rel_webp == rel_webp and os.path.exists(dst_abs) and os.path.getsize(dst_abs) > 0:
                stats["skipped"] += 1
                continue

            try:
                src_stat = os.stat(src_abs)
                src_size = src_stat.st_size
                src_mtime = src_stat.st_mtime
            except OSError as e:
                stats["errors"].append(f"#{row['id']} ({row['sku']}): stat error {e}")
                continue

            if dry_run:
                stats["generated"] += 1
                stats["orig_bytes"] += src_size
                continue

            tmp_path = None
            try:
                dst_dir = os.path.dirname(dst_abs)
                _ensure_dir_readable(dst_dir, THUMBS_DIR)
                with open(src_abs, "rb") as f:
                    raw_bytes = f.read()

                fd, tmp_path = tempfile.mkstemp(prefix=".tmp_webp_", suffix=".webp", dir=dst_dir)
                os.close(fd)
                out_w, out_h = make_webp_thumbnail_to_path(raw_bytes, tmp_path)
                os.chmod(tmp_path, 0o644)
                os.utime(tmp_path, (src_mtime, src_mtime))
                webp_size = os.path.getsize(tmp_path)
                os.replace(tmp_path, dst_abs)
                tmp_path = None

                cur.execute(
                    "UPDATE media_angles SET thumb_webp_path = ? WHERE id = ?",
                    (rel_webp, row["id"]),
                )
                pending_commits += 1
                if pending_commits >= 25:
                    conn.commit()
                    pending_commits = 0

                if old_rel_webp and old_rel_webp != rel_webp:
                    old_abs = os.path.join(THUMBS_DIR, old_rel_webp)
                    if os.path.exists(old_abs):
                        try:
                            os.remove(old_abs)
                        except OSError:
                            pass

                stats["generated"] += 1
                stats["orig_bytes"] += src_size
                stats["webp_bytes"] += webp_size
                dim_key = f"{out_w}x{out_h}"
                stats["sizes_seen"][dim_key] = stats["sizes_seen"].get(dim_key, 0) + 1
            except Exception as e:
                stats["errors"].append(f"#{row['id']} ({row['sku']}): {e}")
            finally:
                if tmp_path and os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass

            if idx % 50 == 0 or idx == len(rows):
                print(
                    f"  [{idx}/{len(rows)}] готово={stats['generated']} "
                    f"пропущено={stats['skipped']} ошибок={len(stats['errors'])}"
                )

        if not dry_run and pending_commits > 0:
            conn.commit()
    finally:
        conn.close()

    stats["elapsed_sec"] = time.perf_counter() - t_start
    print("\n=== ИТОГ ===")
    print(f"Всего PNG:    {stats['total_png']}")
    print(f"{'К генерации' if dry_run else 'Сгенерировано'}: {stats['generated']}")
    print(f"Пропущено:    {stats['skipped']}")
    print(f"Не найдено:   {stats['missing']}")
    print(f"Ошибок:       {len(stats['errors'])}")
    if dry_run:
        print(f"Объём исходников: {_format_bytes(stats['orig_bytes'])}")
    elif stats["generated"] > 0:
        ratio = (stats["orig_bytes"] / stats["webp_bytes"]) if stats["webp_bytes"] else 0.0
        print(
            f"Исходники PNG: {_format_bytes(stats['orig_bytes'])} -> "
            f"WebP-превью: {_format_bytes(stats['webp_bytes'])} (меньше в {ratio:.1f}×)"
        )
        top_dims = sorted(stats["sizes_seen"].items(), key=lambda kv: -kv[1])[:10]
        print("Размеры превью:", ", ".join(f"{k}: {v} шт." for k, v in top_dims))
    print(f"Время:        {stats['elapsed_sec']:.1f} сек.")
    if stats["errors"]:
        print("\nПервые ошибки:")
        for err in stats["errors"][:20]:
            print("  -", err)
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Генерация прозрачных WebP-превью для существующих PNG.")
    parser.add_argument("--dry-run", action="store_true", help="Только показать план без записи файлов и изменений БД")
    parser.add_argument("--force", action="store_true", help="Пересобрать все WebP заново, даже если уже существуют")
    parser.add_argument("--limit", type=int, default=0, help="Ограничить количество обрабатываемых записей (для пробы)")
    args = parser.parse_args()
    rebuild_webp_thumbs(dry_run=args.dry_run, force=args.force, limit=max(0, args.limit))


if __name__ == "__main__":
    main()
