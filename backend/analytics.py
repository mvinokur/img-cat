"""backend/analytics.py — Модуль аналитики использования (Этап 3),
экспорта отчётов CSV / Excel (.xlsx) и ежегодной автоархивации (30 декабря).

Политика хранения:
- Перед любой очисткой сначала формируется и проверяется выгрузка на диск
  в ANALYTICS_ARCHIVES_DIR (.csv обязательно + .xlsx при наличии openpyxl).
- Автозапуск проверяется при старте сервера и далее каждые 30 минут:
  начиная с 30 декабря (а также догоняющий запуск 1–14 января, если сервер
  был выключен) сохраняется полный годовой снимок уходящего года и только
  потом удаляются события старше ANALYTICS_RETENTION_DAYS (365 дней).
- Если выгрузка завершилась с ошибкой — ни одна строка из БД не удаляется.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
from collections import Counter
from datetime import date, datetime, timedelta
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse

from auth import get_current_user, require_perm
from catalogs import format_file_size
from config import (
    ANALYTICS_ARCHIVE_DAY,
    ANALYTICS_ARCHIVE_MONTH,
    ANALYTICS_ARCHIVES_DIR,
    ANALYTICS_RETENTION_DAYS,
)
from database import get_db, log_admin_action

try:
    import openpyxl  # type: ignore
    from openpyxl.styles import Alignment, Font, PatternFill  # type: ignore
    from openpyxl.utils import get_column_letter  # type: ignore

    OPENPYXL_AVAILABLE = True
except ImportError:
    openpyxl = None
    Font = PatternFill = Alignment = get_column_letter = None
    OPENPYXL_AVAILABLE = False

router = APIRouter(prefix="/api/analytics", tags=["analytics"])

EVENT_LABELS: dict[str, str] = {
    "login": "Вход в систему",
    "photo_view": "Просмотр фото",
    "photo_download": "Скачивание JPG/PNG",
    "photo_zip": "ZIP-архив фото",
    "photo_search": "Поиск фото",
    "search_miss": "Нет в базе (список)",
    "catalog_view": "Просмотр PDF",
    "catalog_download": "Скачивание PDF",
    "full_catalog_download": "Полный каталог PDF",
    "catalog_zip": "ZIP-архив PDF",
    "catalog_search": "Поиск PDF",
    "catalog_map_open": "Карта каталога",
    "decoder_ok": "Декодер (успех)",
    "decoder_miss": "Декодер (не найдено)",
}

CLIENT_ALLOWED_EVENTS: set[str] = {
    "photo_view",
    "photo_download",
    "photo_search",
    "catalog_view",
    "catalog_download",
    "full_catalog_download",
    "catalog_search",
    "catalog_map_open",
}

EVENT_CATEGORIES: dict[str, str] = {
    "login": "login",
    "photo_view": "view",
    "catalog_view": "view",
    "catalog_map_open": "view",
    "photo_download": "download",
    "photo_zip": "download",
    "catalog_download": "download",
    "full_catalog_download": "download",
    "catalog_zip": "download",
    "photo_search": "search",
    "catalog_search": "search",
    "search_miss": "search",
    "decoder_ok": "decoder",
    "decoder_miss": "decoder",
}

_DEDUPE_LOCK = threading.Lock()
_DEDUPE_CACHE: dict[tuple[Any, ...], float] = {}

_ARCHIVE_LOCK = threading.Lock()
_SCHEDULER_STOP = threading.Event()
_SCHEDULER_THREAD: threading.Thread | None = None
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SAFE_ARCHIVE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.(?:xlsx|csv)$")
_FORMULA_PREFIX_RE = re.compile(r"^[=+\-@\t\r]")


# ============================================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ============================================================================

def is_openpyxl_available() -> bool:
    return OPENPYXL_AVAILABLE


def _csv_escape(val: Any) -> str:
    if val is None:
        return ""
    s = str(val)
    if _FORMULA_PREFIX_RE.match(s):
        return "'" + s
    return s


def _xlsx_safe_val(val: Any) -> Any:
    if isinstance(val, str) and _FORMULA_PREFIX_RE.match(val):
        return "'" + val
    return val


def _fmt_dt(ts: float | None) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%d.%m.%Y %H:%M:%S")
    except (ValueError, OSError, OverflowError):
        return ""


def _fmt_date_short(ts: float | None) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%d.%m.%Y")
    except (ValueError, OSError, OverflowError):
        return ""


def _serialize_meta_safe(meta: dict[str, Any] | None, max_len: int = 2000) -> str:
    """Безопасная сериализация meta в валидный JSON не длиннее max_len символов."""
    if not meta:
        return ""
    try:
        raw = json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
        if len(raw) <= max_len:
            return raw

        trimmed: dict[str, Any] = dict(meta)
        # Сначала аккуратно урезаем списки (skus / series и т.п.), начиная с самого длинного
        while True:
            list_keys = [k for k, v in trimmed.items() if isinstance(v, list) and v]
            if not list_keys:
                break
            longest = max(list_keys, key=lambda k: len(trimmed[k]))
            arr = trimmed[longest]
            new_len = len(arr) // 2
            trimmed[longest] = arr[:new_len]
            trimmed["truncated"] = True
            candidate = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"))
            if len(candidate) <= max_len:
                return candidate

        # Фоллбек: оставляем только короткие скалярные поля (гарантированно валидный JSON)
        compact: dict[str, Any] = {"truncated": True}
        for k in ("count", "series_count", "format", "mode", "tokens_count", "results_count", "angle_num", "via", "lookup"):
            if k in trimmed and isinstance(trimmed[k], (int, float, bool, str)):
                compact[k] = trimmed[k][:80] if isinstance(trimmed[k], str) else trimmed[k]
        candidate = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
        return candidate if len(candidate) <= max_len else '{"truncated":true}'
    except Exception:
        return ""


def _parse_meta(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _format_meta_short(event_type: str, meta: dict[str, Any]) -> str:
    if not meta:
        return ""
    parts: list[str] = []
    if event_type in ("photo_zip", "catalog_zip"):
        if meta.get("count") is not None:
            parts.append(f"{meta['count']} шт.")
        if meta.get("format"):
            parts.append(str(meta["format"]).upper())
    elif event_type == "photo_download":
        if meta.get("format"):
            parts.append(str(meta["format"]).upper())
        if meta.get("angle_num") is not None:
            parts.append("базовый" if meta["angle_num"] == 0 else f"_{meta['angle_num']}")
    elif event_type in ("photo_search", "catalog_search"):
        if meta.get("mode") == "skus":
            parts.append(f"список ({meta.get('tokens_count', 0)})")
        if meta.get("results_count") is not None:
            parts.append(f"найдено: {meta['results_count']}")
    elif event_type == "decoder_ok":
        if meta.get("series"):
            parts.append(f"серия {meta['series']}")
        elif meta.get("lookup"):
            parts.append("справочник")
    elif event_type == "decoder_miss":
        if meta.get("closest_series"):
            parts.append(f"близко к {meta['closest_series']}")
    elif event_type == "catalog_view" or event_type == "catalog_download":
        if meta.get("section"):
            parts.append(str(meta["section"]))
    return " · ".join(parts)


def _should_skip_dedupe(key: tuple[Any, ...], dedupe_sec: float) -> bool:
    if dedupe_sec <= 0:
        return False
    now = time.monotonic()
    with _DEDUPE_LOCK:
        if len(_DEDUPE_CACHE) > 2500:
            cutoff = now - 60.0
            stale = [k for k, ts in _DEDUPE_CACHE.items() if ts < cutoff]
            for k in stale:
                _DEDUPE_CACHE.pop(k, None)
        prev = _DEDUPE_CACHE.get(key)
        if prev is not None and (now - prev) < dedupe_sec:
            return True
        _DEDUPE_CACHE[key] = now
    return False


def record_usage_event(
    event_type: str,
    user: dict | None = None,
    *,
    user_id: int | None = None,
    username: str = "",
    is_designer: bool = False,
    is_superadmin: bool = False,
    target_type: str = "",
    target_id: int | None = None,
    target_key: str = "",
    meta: dict[str, Any] | None = None,
    dedupe_sec: float = 0.0,
    created_at: float | None = None,
) -> bool:
    """Лёгкая, безопасная запись события аналитики. Никогда не роняет основной запрос."""
    if event_type not in EVENT_LABELS:
        return False

    if user is not None:
        uid = int(user["id"]) if user.get("id") is not None else user_id
        uname = str(user.get("username") or username or "")[:80]
        is_des = bool(user.get("is_designer"))
        is_sup = bool(user.get("is_superadmin"))
    else:
        uid = user_id
        uname = str(username or "system")[:80]
        is_des = bool(is_designer)
        is_sup = bool(is_superadmin)

    t_type = str(target_type or "")[:32]
    t_key = str(target_key or "").strip()[:160]
    t_id = int(target_id) if target_id is not None else None

    if dedupe_sec > 0:
        dkey = (uid or uname.lower(), event_type, t_type, t_id, t_key.upper())
        if _should_skip_dedupe(dkey, dedupe_sec):
            return False

    meta_str = _serialize_meta_safe(meta)

    ts = time.time() if created_at is None else float(created_at)
    conn = None
    try:
        conn = get_db()
        conn.execute(
            """
            INSERT INTO usage_events (
                event_type, user_id, username, is_designer_snap, is_superadmin_snap,
                target_type, target_id, target_key, meta_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_type,
                uid,
                uname,
                1 if is_des else 0,
                1 if is_sup else 0,
                t_type,
                t_id,
                t_key,
                meta_str,
                ts,
            ),
        )
        conn.commit()
        return True
    except Exception as exc:
        print(f"[analytics] failed to record {event_type}: {exc}", file=sys.stderr)
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def record_usage_events_batch(
    events: list[dict[str, Any]],
    user: dict | None = None,
    *,
    dedupe_sec: float = 0.0,
    created_at: float | None = None,
) -> int:
    """Пакетная запись событий в одном соединении SQLite и одном commit()."""
    if not events:
        return 0

    ts = time.time() if created_at is None else float(created_at)
    rows_to_insert: list[tuple[Any, ...]] = []
    for ev in events:
        et = str(ev.get("event_type") or "")
        if et not in EVENT_LABELS:
            continue
        ev_user = ev.get("user") if ev.get("user") is not None else user
        if ev_user is not None:
            uid = int(ev_user["id"]) if ev_user.get("id") is not None else ev.get("user_id")
            uname = str(ev_user.get("username") or ev.get("username") or "")[:80]
            is_des = bool(ev_user.get("is_designer"))
            is_sup = bool(ev_user.get("is_superadmin"))
        else:
            uid = ev.get("user_id")
            uname = str(ev.get("username") or "system")[:80]
            is_des = bool(ev.get("is_designer"))
            is_sup = bool(ev.get("is_superadmin"))

        t_type = str(ev.get("target_type") or "")[:32]
        t_key = str(ev.get("target_key") or "").strip()[:160]
        raw_tid = ev.get("target_id")
        t_id = int(raw_tid) if raw_tid is not None else None
        ev_dedupe = float(ev.get("dedupe_sec", dedupe_sec))
        if ev_dedupe > 0:
            dkey = (uid or uname.lower(), et, t_type, t_id, t_key.upper())
            if _should_skip_dedupe(dkey, ev_dedupe):
                continue

        ev_ts = float(ev["created_at"]) if ev.get("created_at") is not None else ts
        meta_str = _serialize_meta_safe(ev.get("meta"))
        rows_to_insert.append((
            et, uid, uname, 1 if is_des else 0, 1 if is_sup else 0,
            t_type, t_id, t_key, meta_str, ev_ts,
        ))

    if not rows_to_insert:
        return 0

    conn = None
    try:
        conn = get_db()
        conn.executemany(
            """
            INSERT INTO usage_events (
                event_type, user_id, username, is_designer_snap, is_superadmin_snap,
                target_type, target_id, target_key, meta_json, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows_to_insert,
        )
        conn.commit()
        return len(rows_to_insert)
    except Exception as exc:
        print(f"[analytics] failed to record batch ({len(rows_to_insert)}): {exc}", file=sys.stderr)
        return 0
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _resolve_period_bounds(
    period: str,
    date_from: str = "",
    date_to: str = "",
    now_dt: datetime | None = None,
) -> tuple[float | None, float | None, str, str, date | None, date | None]:
    """Возвращает (start_ts, end_ts, canon_period, label, start_date, end_date)."""
    now = now_dt or datetime.now()
    today = now.date()
    p = (period or "30d").strip().lower()

    if p == "custom" and (_DATE_RE.fullmatch(date_from or "") or _DATE_RE.fullmatch(date_to or "")):
        sd = date.fromisoformat(date_from) if _DATE_RE.fullmatch(date_from or "") else date(2020, 1, 1)
        ed = date.fromisoformat(date_to) if _DATE_RE.fullmatch(date_to or "") else today
        if sd > ed:
            sd, ed = ed, sd
        start_ts = datetime(sd.year, sd.month, sd.day, 0, 0, 0).timestamp()
        end_ts = datetime(ed.year, ed.month, ed.day, 23, 59, 59, 999999).timestamp()
        lbl = f"{sd.strftime('%d.%m.%Y')} — {ed.strftime('%d.%m.%Y')}"
        return start_ts, end_ts, "custom", lbl, sd, ed

    if p == "today":
        sd = ed = today
        start_ts = datetime(sd.year, sd.month, sd.day, 0, 0, 0).timestamp()
        end_ts = datetime(ed.year, ed.month, ed.day, 23, 59, 59, 999999).timestamp()
        return start_ts, end_ts, "today", f"Сегодня ({today.strftime('%d.%m.%Y')})", sd, ed

    if p == "7d":
        sd = today - timedelta(days=6)
        start_ts = datetime(sd.year, sd.month, sd.day, 0, 0, 0).timestamp()
        end_ts = datetime(today.year, today.month, today.day, 23, 59, 59, 999999).timestamp()
        return start_ts, end_ts, "7d", "Последние 7 дней", sd, today

    if p == "90d":
        sd = today - timedelta(days=89)
        start_ts = datetime(sd.year, sd.month, sd.day, 0, 0, 0).timestamp()
        end_ts = datetime(today.year, today.month, today.day, 23, 59, 59, 999999).timestamp()
        return start_ts, end_ts, "90d", "Последние 90 дней", sd, today

    if p == "all":
        return None, None, "all", "Всё время", None, None

    # Default: 30d
    sd = today - timedelta(days=29)
    start_ts = datetime(sd.year, sd.month, sd.day, 0, 0, 0).timestamp()
    end_ts = datetime(today.year, today.month, today.day, 23, 59, 59, 999999).timestamp()
    return start_ts, end_ts, "30d", "Последние 30 дней", sd, today


def _build_where_sql(
    start_ts: float | None,
    end_ts: float | None,
    exclude_staff: bool,
    extra_clauses: list[str] | None = None,
    extra_params: list[Any] | None = None,
) -> tuple[str, list[Any]]:
    clauses: list[str] = ["1=1"]
    params: list[Any] = []
    if start_ts is not None:
        clauses.append("e.created_at >= ?")
        params.append(start_ts)
    if end_ts is not None:
        clauses.append("e.created_at <= ?")
        params.append(end_ts)
    if exclude_staff:
        clauses.append("COALESCE(u.is_designer, e.is_designer_snap, 0) = 0")
        clauses.append("COALESCE(u.is_superadmin, e.is_superadmin_snap, 0) = 0")
    if extra_clauses:
        clauses.extend(extra_clauses)
    if extra_params:
        params.extend(extra_params)
    return " AND ".join(clauses), params


# ============================================================================
# СБОР ДАННЫХ (ПЕРЕИСПОЛЬЗУЕТСЯ В API И В ЭКСПОРТЕ / АРХИВАХ)
# ============================================================================

def _fetch_overview_data(
    cur,
    start_ts: float | None,
    end_ts: float | None,
    exclude_staff: bool,
    start_date: date | None,
    end_date: date | None,
) -> dict[str, Any]:
    where_sql, params = _build_where_sql(start_ts, end_ts, exclude_staff)
    rows = cur.execute(
        f"""
        SELECT e.event_type, e.user_id, e.username, e.target_key, e.meta_json, e.created_at
        FROM usage_events e
        LEFT JOIN users u ON u.id = e.user_id
        WHERE {where_sql}
        ORDER BY e.created_at ASC
        """,
        params,
    ).fetchall()

    type_counts: Counter[str] = Counter()
    active_users: set[str] = set()
    photo_zip_items = 0
    catalog_zip_items = 0
    daily_buckets: dict[str, dict[str, Any]] = {}
    photo_hits: dict[str, int] = Counter()
    catalog_hits: dict[str, int] = Counter()

    for r in rows:
        et = r["event_type"]
        type_counts[et] += 1
        active_users.add((r["username"] or "").lower())
        meta = _parse_meta(r["meta_json"])

        if et == "photo_zip":
            photo_zip_items += int(meta.get("count") or 0)
            for s in (meta.get("skus") or []):
                if s:
                    photo_hits[str(s)] += 1
        elif et in ("photo_view", "photo_download") and r["target_key"]:
            photo_hits[r["target_key"]] += 1

        if et == "catalog_zip":
            catalog_zip_items += int(meta.get("count") or 0)
            for s in (meta.get("series") or []):
                if s:
                    catalog_hits[str(s)] += 1
        elif et == "full_catalog_download":
            catalog_hits["Полный каталог"] += 1
        elif et in ("catalog_view", "catalog_download") and r["target_key"]:
            catalog_hits[r["target_key"]] += 1

        try:
            dk = datetime.fromtimestamp(float(r["created_at"])).strftime("%Y-%m-%d")
        except (ValueError, OSError, OverflowError):
            continue
        b = daily_buckets.setdefault(dk, {"total": 0, "views": 0, "downloads": 0, "decoder": 0, "logins": 0, "searches": 0})
        b["total"] += 1
        cat = EVENT_CATEGORIES.get(et, "view")
        if cat == "view":
            b["views"] += 1
        elif cat == "download":
            b["downloads"] += 1
        elif cat == "decoder":
            b["decoder"] += 1
        elif cat == "login":
            b["logins"] += 1
        elif cat == "search":
            b["searches"] += 1

    # Формируем непрерывную шкалу дней
    daily: list[dict[str, Any]] = []
    if start_date and end_date and (end_date - start_date).days <= 120:
        cur_d = start_date
        while cur_d <= end_date:
            dk = cur_d.isoformat()
            b = daily_buckets.get(dk) or {"total": 0, "views": 0, "downloads": 0, "decoder": 0, "logins": 0, "searches": 0}
            daily.append({"date": dk, "label": cur_d.strftime("%d.%m"), **b})
            cur_d += timedelta(days=1)
    elif daily_buckets:
        sorted_keys = sorted(daily_buckets.keys())
        # Показываем максимум последние 90 календарных дней с событиями
        if len(sorted_keys) > 90:
            sorted_keys = sorted_keys[-90:]
        for dk in sorted_keys:
            d_obj = date.fromisoformat(dk)
            daily.append({"date": dk, "label": d_obj.strftime("%d.%m"), **daily_buckets[dk]})

    total_events = len(rows)
    dec_ok = int(type_counts.get("decoder_ok", 0))
    dec_miss = int(type_counts.get("decoder_miss", 0))
    dec_total = dec_ok + dec_miss
    dec_rate = round((dec_ok / dec_total) * 100.0, 1) if dec_total > 0 else None

    breakdown = [
        {
            "event_type": et,
            "label": EVENT_LABELS.get(et, et),
            "count": int(cnt),
            "share": round((cnt / total_events) * 100.0, 1) if total_events > 0 else 0.0,
        }
        for et, cnt in type_counts.most_common()
    ]

    return {
        "kpi": {
            "total_events": total_events,
            "active_users": len([u for u in active_users if u]),
            "logins": int(type_counts.get("login", 0)),
            "photo_views": int(type_counts.get("photo_view", 0)),
            "photo_downloads": int(type_counts.get("photo_download", 0)),
            "photo_zips": int(type_counts.get("photo_zip", 0)),
            "photo_zip_items": photo_zip_items,
            "catalog_views": int(type_counts.get("catalog_view", 0)),
            "catalog_downloads": int(type_counts.get("catalog_download", 0)),
            "full_catalog_downloads": int(type_counts.get("full_catalog_download", 0)),
            "catalog_zips": int(type_counts.get("catalog_zip", 0)),
            "catalog_zip_items": catalog_zip_items,
            "searches": int(type_counts.get("photo_search", 0)) + int(type_counts.get("catalog_search", 0)),
            "search_misses": int(type_counts.get("search_miss", 0)),
            "decoder_ok": dec_ok,
            "decoder_miss": dec_miss,
            "decoder_success_rate": dec_rate,
        },
        "daily": daily,
        "breakdown": breakdown,
        "top_photos": [{"sku": k, "total": int(v)} for k, v in photo_hits.most_common(8)],
        "top_catalogs": [{"series": k, "total": int(v)} for k, v in catalog_hits.most_common(8)],
    }


def _fetch_users_stats_data(
    cur,
    start_ts: float | None,
    end_ts: float | None,
    exclude_staff: bool,
) -> list[dict[str, Any]]:
    where_sql, params = _build_where_sql(start_ts, end_ts, exclude_staff)
    live_users_by_name = {
        u["username"].lower(): dict(u)
        for u in cur.execute(
            "SELECT id, username, display_name, is_active, is_designer, is_superadmin, last_login_at FROM users"
        ).fetchall()
    }
    rows = cur.execute(
        f"""
        SELECT
            LOWER(COALESCE(u.username, e.username)) AS uname_key,
            COALESCE(u.username, e.username) AS username,
            MAX(COALESCE(u.is_designer, e.is_designer_snap, 0)) AS is_designer_snap_max,
            MAX(COALESCE(u.is_superadmin, e.is_superadmin_snap, 0)) AS is_superadmin_snap_max,
            MAX(e.created_at) AS last_event_at,
            COUNT(*) AS total_events,
            SUM(CASE WHEN e.event_type = 'login' THEN 1 ELSE 0 END) AS logins,
            SUM(CASE WHEN e.event_type = 'photo_view' THEN 1 ELSE 0 END) AS photo_views,
            SUM(CASE WHEN e.event_type = 'photo_download' THEN 1 ELSE 0 END) AS photo_downloads,
            SUM(CASE WHEN e.event_type = 'photo_zip' THEN 1 ELSE 0 END) AS photo_zips,
            SUM(CASE WHEN e.event_type = 'catalog_view' THEN 1 ELSE 0 END) AS catalog_views,
            SUM(CASE WHEN e.event_type IN ('catalog_download', 'full_catalog_download') THEN 1 ELSE 0 END) AS catalog_downloads,
            SUM(CASE WHEN e.event_type = 'catalog_zip' THEN 1 ELSE 0 END) AS catalog_zips,
            SUM(CASE WHEN e.event_type IN ('photo_search', 'catalog_search') THEN 1 ELSE 0 END) AS searches,
            SUM(CASE WHEN e.event_type = 'decoder_ok' THEN 1 ELSE 0 END) AS decoder_ok,
            SUM(CASE WHEN e.event_type = 'decoder_miss' THEN 1 ELSE 0 END) AS decoder_miss
        FROM usage_events e
        LEFT JOIN users u ON u.id = e.user_id
        WHERE {where_sql}
        GROUP BY LOWER(COALESCE(u.username, e.username))
        ORDER BY total_events DESC, last_event_at DESC
        """,
        params,
    ).fetchall()

    items: list[dict[str, Any]] = []
    seen_usernames: set[str] = set()
    for r in rows:
        ukey = r["uname_key"]
        live = live_users_by_name.get(ukey)
        uname = live["username"] if live else r["username"]
        seen_usernames.add(ukey)
        items.append({
            "user_id": live["id"] if live else None,
            "username": uname,
            "display_name": (live["display_name"] or "") if live else "",
            "is_deleted": live is None,
            "is_active": bool(live["is_active"]) if live else False,
            "is_designer": bool(live["is_designer"]) if live else bool(r["is_designer_snap_max"]),
            "is_superadmin": bool(live["is_superadmin"]) if live else bool(r["is_superadmin_snap_max"]),
            "last_login_at": live["last_login_at"] if live else None,
            "last_event_at": r["last_event_at"],
            "total_events": int(r["total_events"] or 0),
            "logins": int(r["logins"] or 0),
            "photo_views": int(r["photo_views"] or 0),
            "photo_downloads": int(r["photo_downloads"] or 0),
            "photo_zips": int(r["photo_zips"] or 0),
            "catalog_views": int(r["catalog_views"] or 0),
            "catalog_downloads": int(r["catalog_downloads"] or 0),
            "catalog_zips": int(r["catalog_zips"] or 0),
            "searches": int(r["searches"] or 0),
            "decoder_ok": int(r["decoder_ok"] or 0),
            "decoder_miss": int(r["decoder_miss"] or 0),
        })

    # Добавляем существующих пользователей с 0 событий за период (чтобы руководитель видел и "молчащих")
    for u in sorted(live_users_by_name.values(), key=lambda x: x["username"].lower()):
        if exclude_staff and (u["is_designer"] or u["is_superadmin"]):
            continue
        if u["username"].lower() in seen_usernames:
            continue
        items.append({
            "user_id": u["id"],
            "username": u["username"],
            "display_name": u["display_name"] or "",
            "is_deleted": False,
            "is_active": bool(u["is_active"]),
            "is_designer": bool(u["is_designer"]),
            "is_superadmin": bool(u["is_superadmin"]),
            "last_login_at": u["last_login_at"],
            "last_event_at": None,
            "total_events": 0,
            "logins": 0,
            "photo_views": 0,
            "photo_downloads": 0,
            "photo_zips": 0,
            "catalog_views": 0,
            "catalog_downloads": 0,
            "catalog_zips": 0,
            "searches": 0,
            "decoder_ok": 0,
            "decoder_miss": 0,
        })

    return items


def _fetch_content_data(
    cur,
    start_ts: float | None,
    end_ts: float | None,
    exclude_staff: bool,
) -> dict[str, Any]:
    where_sql, params = _build_where_sql(
        start_ts,
        end_ts,
        exclude_staff,
        extra_clauses=[
            "e.event_type IN ('photo_view','photo_download','photo_zip','catalog_view','catalog_download','full_catalog_download','catalog_zip','decoder_ok','decoder_miss','search_miss','photo_search','catalog_search')"
        ],
    )
    rows = cur.execute(
        f"""
        SELECT e.event_type, e.target_id, e.target_key, e.meta_json, e.created_at
        FROM usage_events e
        LEFT JOIN users u ON u.id = e.user_id
        WHERE {where_sql}
        ORDER BY e.created_at DESC
        """,
        params,
    ).fetchall()

    photos_map: dict[str, dict[str, Any]] = {}
    catalogs_map: dict[str, dict[str, Any]] = {}
    touched_catalog_ids: set[int] = set()
    touched_catalog_series: set[str] = set()
    dec_misses: dict[str, dict[str, Any]] = {}
    dec_ok_map: dict[str, dict[str, Any]] = {}
    search_misses: dict[str, dict[str, Any]] = {}
    top_searches: dict[tuple[str, str], dict[str, Any]] = {}

    def bump_photo(sku: str, field: str) -> None:
        key = (sku or "").strip()
        if not key:
            return
        it = photos_map.setdefault(key, {"sku": key, "views": 0, "downloads": 0, "zip_adds": 0, "total": 0})
        it[field] += 1
        it["total"] += 1

    def bump_catalog(series: str, section: str, field: str, cat_id: int | None = None) -> None:
        key = (series or "").strip()
        if not key:
            return
        touched_catalog_series.add(key.upper())
        if cat_id is not None:
            touched_catalog_ids.add(int(cat_id))
        it = catalogs_map.setdefault(key, {"series": key, "section": section or "", "views": 0, "downloads": 0, "zip_adds": 0, "total": 0})
        if section and not it["section"]:
            it["section"] = section
        it[field] += 1
        it["total"] += 1

    for r in rows:
        et = r["event_type"]
        tk = (r["target_key"] or "").strip()
        ts = float(r["created_at"])
        meta = _parse_meta(r["meta_json"])

        if et == "photo_view":
            bump_photo(tk, "views")
        elif et == "photo_download":
            bump_photo(tk, "downloads")
        elif et == "photo_zip":
            for sku in (meta.get("skus") or []):
                bump_photo(str(sku), "zip_adds")
        elif et == "catalog_view":
            bump_catalog(tk, str(meta.get("section") or ""), "views", r["target_id"])
        elif et == "catalog_download":
            bump_catalog(tk, str(meta.get("section") or ""), "downloads", r["target_id"])
        elif et == "full_catalog_download":
            bump_catalog("Полный каталог", "Общий", "downloads", None)
        elif et == "catalog_zip":
            for ser in (meta.get("series") or []):
                bump_catalog(str(ser), "", "zip_adds", None)
        elif et == "decoder_miss" and tk:
            norm_q = tk.upper()
            it = dec_misses.setdefault(norm_q, {"query": tk, "count": 0, "last_at": ts})
            it["count"] += 1
            if ts > it["last_at"]:
                it["last_at"] = ts
        elif et == "decoder_ok" and tk:
            norm_q = tk.upper()
            it = dec_ok_map.setdefault(norm_q, {"query": tk, "series": str(meta.get("series") or ""), "count": 0, "last_at": ts})
            it["count"] += 1
            if ts > it["last_at"]:
                it["last_at"] = ts
        elif et == "search_miss" and tk:
            norm_q = tk.upper()
            it = search_misses.setdefault(norm_q, {"query": tk, "count": 0, "last_at": ts})
            it["count"] += 1
            if ts > it["last_at"]:
                it["last_at"] = ts
        elif et in ("photo_search", "catalog_search") and tk:
            kind = "Фото" if et == "photo_search" else "PDF"
            k = (kind, tk.upper())
            it = top_searches.setdefault(k, {"query": tk, "kind": kind, "count": 0, "last_at": ts})
            it["count"] += 1
            if ts > it["last_at"]:
                it["last_at"] = ts

    # Невостребованные PDF за выбранный период
    unused_catalogs: list[dict[str, Any]] = []
    for c in cur.execute("SELECT id, series, section, file_size, file_mtime FROM catalog_pdfs ORDER BY section ASC, series ASC").fetchall():
        if int(c["id"]) in touched_catalog_ids or (c["series"] or "").upper() in touched_catalog_series:
            continue
        unused_catalogs.append({
            "id": int(c["id"]),
            "series": c["series"],
            "section": c["section"],
            "size_human": format_file_size(c["file_size"]),
            "file_mtime": c["file_mtime"],
        })

    return {
        "top_photos": sorted(photos_map.values(), key=lambda x: (-x["total"], -x["downloads"], x["sku"]))[:30],
        "top_catalogs": sorted(catalogs_map.values(), key=lambda x: (-x["total"], -x["downloads"], x["series"]))[:30],
        "decoder_misses": sorted(dec_misses.values(), key=lambda x: (-x["count"], -x["last_at"]))[:30],
        "decoder_top_ok": sorted(dec_ok_map.values(), key=lambda x: (-x["count"], -x["last_at"]))[:20],
        "search_misses": sorted(search_misses.values(), key=lambda x: (-x["count"], -x["last_at"]))[:30],
        "top_searches": sorted(top_searches.values(), key=lambda x: (-x["count"], -x["last_at"]))[:25],
        "unused_catalogs": unused_catalogs[:40],
        "unused_catalogs_total": len(unused_catalogs),
    }


def _fetch_raw_events(
    cur,
    start_ts: float | None,
    end_ts: float | None,
    exclude_staff: bool,
    *,
    event_type: str = "",
    username: str = "",
    q: str = "",
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[dict[str, Any]], int]:
    extra_c: list[str] = []
    extra_p: list[Any] = []
    if event_type and event_type in EVENT_LABELS:
        extra_c.append("e.event_type = ?")
        extra_p.append(event_type)

    where_sql, params = _build_where_sql(start_ts, end_ts, exclude_staff, extra_c, extra_p)
    rows = cur.execute(
        f"""
        SELECT
            e.id, e.event_type, e.user_id, e.username,
            COALESCE(u.display_name, '') AS display_name,
            COALESCE(u.is_designer, e.is_designer_snap, 0) AS is_designer,
            COALESCE(u.is_superadmin, e.is_superadmin_snap, 0) AS is_superadmin,
            e.target_type, e.target_id, e.target_key, e.meta_json, e.created_at
        FROM usage_events e
        LEFT JOIN users u ON u.id = e.user_id
        WHERE {where_sql}
        ORDER BY e.created_at DESC, e.id DESC
        """,
        params,
    ).fetchall()

    uname_needle = (username or "").strip().lower()
    q_needle = (q or "").strip().lower()

    filtered: list[dict[str, Any]] = []
    for r in rows:
        if uname_needle and (r["username"] or "").lower() != uname_needle:
            continue
        meta = _parse_meta(r["meta_json"])
        meta_short = _format_meta_short(r["event_type"], meta)
        if q_needle:
            hay = f"{r['username']} {r['display_name']} {r['target_key']} {meta_short}".lower()
            if q_needle not in hay:
                continue
        filtered.append({
            "id": int(r["id"]),
            "event_type": r["event_type"],
            "event_label": EVENT_LABELS.get(r["event_type"], r["event_type"]),
            "username": r["username"],
            "display_name": r["display_name"] or "",
            "is_designer": bool(r["is_designer"]),
            "is_superadmin": bool(r["is_superadmin"]),
            "target_type": r["target_type"],
            "target_id": r["target_id"],
            "target_key": r["target_key"],
            "meta": meta,
            "meta_short": meta_short,
            "created_at": r["created_at"],
        })

    total = len(filtered)
    sliced = filtered[offset : offset + limit] if limit > 0 else filtered
    return sliced, total


# ============================================================================
# ЭКСПОРТ В CSV И EXCEL (.XLSX)
# ============================================================================

def _build_csv_bytes(rows: list[dict[str, Any]]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";", quoting=csv.QUOTE_ALL)
    writer.writerow([
        "Дата и время",
        "Тип события",
        "Код события",
        "Пользователь",
        "Имя",
        "Дизайнер",
        "Superadmin",
        "Объект / запрос",
        "Детали",
    ])
    for r in rows:
        writer.writerow([
            _csv_escape(_fmt_dt(r["created_at"])),
            _csv_escape(r["event_label"]),
            _csv_escape(r["event_type"]),
            _csv_escape(r["username"]),
            _csv_escape(r["display_name"]),
            "Да" if r["is_designer"] else "Нет",
            "Да" if r["is_superadmin"] else "Нет",
            _csv_escape(r["target_key"]),
            _csv_escape(r["meta_short"]),
        ])
    return ("\uFEFF" + buf.getvalue()).encode("utf-8")


def _style_sheet_header(ws, ncols: int, widths: list[int] | None = None) -> None:
    fill = PatternFill(start_color="0E7490", end_color="0E7490", fill_type="solid")
    font = Font(color="FFFFFF", bold=True, size=10)
    align = Alignment(horizontal="left", vertical="center", wrap_text=False)
    for col_idx in range(1, ncols + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = fill
        cell.font = font
        cell.alignment = align
        col_letter = get_column_letter(col_idx)
        if widths and col_idx - 1 < len(widths):
            ws.column_dimensions[col_letter].width = widths[col_idx - 1]
    ws.row_dimensions[1].height = 22
    ws.freeze_panes = "A2"
    if ws.max_row >= 1:
        ws.auto_filter.ref = f"A1:{get_column_letter(ncols)}{ws.max_row}"


def _build_xlsx_bytes(
    *,
    title_label: str,
    filter_label: str,
    overview: dict[str, Any],
    users_stats: list[dict[str, Any]],
    content: dict[str, Any],
    raw_events: list[dict[str, Any]],
) -> bytes:
    if not OPENPYXL_AVAILABLE or openpyxl is None:
        raise RuntimeError("openpyxl не установлен на сервере (pip install openpyxl)")

    wb = openpyxl.Workbook()

    # 1. Сводка
    ws1 = wb.active
    ws1.title = "Сводка"
    ws1.append(["Показатель", "Значение"])
    k = overview["kpi"]
    summary_rows = [
        ("Период", title_label),
        ("Фильтр ролей", filter_label),
        ("Сформировано", datetime.now().strftime("%d.%m.%Y %H:%M:%S")),
        ("Всего событий", k["total_events"]),
        ("Активных пользователей", k["active_users"]),
        ("Входов в систему", k["logins"]),
        ("Просмотров фото", k["photo_views"]),
        ("Прямых скачиваний JPG/PNG", k["photo_downloads"]),
        ("ZIP-архивов фото", k["photo_zips"]),
        ("Файлов/ракурсов в ZIP фото", k["photo_zip_items"]),
        ("Просмотров PDF", k["catalog_views"]),
        ("Прямых скачиваний PDF", k["catalog_downloads"]),
        ("Скачиваний полного каталога", k["full_catalog_downloads"]),
        ("ZIP-архивов PDF", k["catalog_zips"]),
        ("Каталогов в ZIP PDF", k["catalog_zip_items"]),
        ("Поисковых запросов", k["searches"]),
        ("Не найдено из списков артикулов", k["search_misses"]),
        ("Декодер: успешных разборов", k["decoder_ok"]),
        ("Декодер: не найдено", k["decoder_miss"]),
        ("Декодер: % успеха", f"{k['decoder_success_rate']}%" if k["decoder_success_rate"] is not None else "—"),
    ]
    for row in summary_rows:
        ws1.append([_xlsx_safe_val(row[0]), _xlsx_safe_val(row[1])])
    _style_sheet_header(ws1, 2, [34, 28])

    # Добавим таблицу разбивки по типам ниже
    start_r = ws1.max_row + 2
    ws1.cell(row=start_r, column=1, value="Тип события").font = Font(bold=True)
    ws1.cell(row=start_r, column=2, value="Количество").font = Font(bold=True)
    ws1.cell(row=start_r, column=3, value="Доля, %").font = Font(bold=True)
    ws1.column_dimensions["C"].width = 14
    for i, b in enumerate(overview["breakdown"], 1):
        ws1.cell(row=start_r + i, column=1, value=b["label"])
        ws1.cell(row=start_r + i, column=2, value=b["count"])
        ws1.cell(row=start_r + i, column=3, value=b["share"])

    # 2. Активность по дням
    ws_d = wb.create_sheet("По дням")
    ws_d.append(["Дата", "Всего", "Просмотры", "Скачивания/ZIP", "Поиск", "Декодер", "Входы"])
    for d in overview["daily"]:
        ws_d.append([d["date"], d["total"], d["views"], d["downloads"], d["searches"], d["decoder"], d["logins"]])
    _style_sheet_header(ws_d, 7, [14, 12, 13, 16, 12, 12, 12])

    # 3. Пользователи
    ws2 = wb.create_sheet("Пользователи")
    ws2.append([
        "Логин", "Имя", "Роль", "Статус", "Последний вход", "Последнее событие",
        "Всего", "Входов", "Фото просм.", "Фото скач.", "Фото ZIP",
        "PDF просм.", "PDF скач.", "PDF ZIP", "Поисков", "Декодер ок", "Декодер мимо",
    ])
    for u in users_stats:
        role_parts = []
        if u["is_superadmin"]:
            role_parts.append("Superadmin")
        if u["is_designer"]:
            role_parts.append("Дизайнер")
        role_str = ", ".join(role_parts) if role_parts else "Менеджер"
        status_str = "Удалён" if u["is_deleted"] else ("Активен" if u["is_active"] else "Отключён")
        ws2.append([
            _xlsx_safe_val(u["username"]),
            _xlsx_safe_val(u["display_name"]),
            role_str,
            status_str,
            _fmt_dt(u["last_login_at"]),
            _fmt_dt(u["last_event_at"]),
            u["total_events"], u["logins"],
            u["photo_views"], u["photo_downloads"], u["photo_zips"],
            u["catalog_views"], u["catalog_downloads"], u["catalog_zips"],
            u["searches"], u["decoder_ok"], u["decoder_miss"],
        ])
    _style_sheet_header(ws2, 17, [16, 22, 14, 11, 19, 19, 9, 9, 12, 11, 10, 11, 10, 9, 9, 11, 13])

    # 4. Топ фото
    ws3 = wb.create_sheet("Топ фото")
    ws3.append(["Артикул", "Просмотры", "Скачивания JPG/PNG", "Добавлено в ZIP", "Всего"])
    for p in content["top_photos"]:
        ws3.append([_xlsx_safe_val(p["sku"]), p["views"], p["downloads"], p["zip_adds"], p["total"]])
    _style_sheet_header(ws3, 5, [28, 12, 18, 16, 10])

    # 5. Топ PDF
    ws4 = wb.create_sheet("Топ PDF")
    ws4.append(["Серия", "Раздел", "Просмотры", "Скачивания PDF", "В ZIP", "Всего"])
    for c in content["top_catalogs"]:
        ws4.append([_xlsx_safe_val(c["series"]), _xlsx_safe_val(c["section"]), c["views"], c["downloads"], c["zip_adds"], c["total"]])
    _style_sheet_header(ws4, 6, [22, 26, 12, 15, 10, 10])

    # 6. Декодер и спрос (промахи + ненайденные артикулы)
    ws5 = wb.create_sheet("Декодер и промахи")
    ws5.append(["Категория", "Запрос / артикул", "Доп. информация", "Количество", "Последний раз"])
    for m in content["decoder_misses"]:
        ws5.append(["Декодер: не найдено", _xlsx_safe_val(m["query"]), "", m["count"], _fmt_dt(m["last_at"])])
    for ok_it in content["decoder_top_ok"]:
        ws5.append(["Декодер: успех", _xlsx_safe_val(ok_it["query"]), _xlsx_safe_val(ok_it["series"]), ok_it["count"], _fmt_dt(ok_it["last_at"])])
    for sm in content["search_misses"]:
        ws5.append(["Нет в списке фото", _xlsx_safe_val(sm["query"]), "", sm["count"], _fmt_dt(sm["last_at"])])
    for sr in content["top_searches"]:
        ws5.append([f"Поиск ({sr['kind']})", _xlsx_safe_val(sr["query"]), "", sr["count"], _fmt_dt(sr["last_at"])])
    _style_sheet_header(ws5, 5, [22, 32, 18, 12, 19])

    # 7. Лог событий
    ws6 = wb.create_sheet("События")
    ws6.append(["Дата и время", "Событие", "Пользователь", "Имя", "Роль", "Объект / запрос", "Детали"])
    for r in raw_events:
        role_parts = []
        if r["is_superadmin"]:
            role_parts.append("Superadmin")
        if r["is_designer"]:
            role_parts.append("Дизайнер")
        ws6.append([
            _fmt_dt(r["created_at"]),
            r["event_label"],
            _xlsx_safe_val(r["username"]),
            _xlsx_safe_val(r["display_name"]),
            ", ".join(role_parts) if role_parts else "Менеджер",
            _xlsx_safe_val(r["target_key"]),
            _xlsx_safe_val(r["meta_short"]),
        ])
    _style_sheet_header(ws6, 7, [19, 22, 16, 22, 14, 28, 30])

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# ============================================================================
# АРХИВАЦИЯ И АВТООЧИСТКА (30 ДЕКАБРЯ)
# ============================================================================

def _write_bytes_atomic(dest_path: str, data: bytes) -> int:
    parent = os.path.dirname(dest_path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_anl_", dir=parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, dest_path)
        return os.path.getsize(dest_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def _next_archive_date_str(cur, now_dt: datetime | None = None) -> str:
    now = now_dt or datetime.now()
    this_year_target = date(now.year, ANALYTICS_ARCHIVE_MONTH, ANALYTICS_ARCHIVE_DAY)
    row = cur.execute(
        "SELECT 1 FROM analytics_archives WHERE archive_year = ? AND trigger_mode = 'auto' AND status = 'ok' LIMIT 1",
        (now.year,),
    ).fetchone()
    if now.date() <= this_year_target and not row:
        return this_year_target.strftime("%d.%m.%Y")
    return date(now.year + 1, ANALYTICS_ARCHIVE_MONTH, ANALYTICS_ARCHIVE_DAY).strftime("%d.%m.%Y")


def _resolve_due_archive_year(now_dt: datetime) -> int | None:
    if (now_dt.month, now_dt.day) >= (ANALYTICS_ARCHIVE_MONTH, ANALYTICS_ARCHIVE_DAY):
        return now_dt.year
    # Догоняющий запуск 1–14 января, если сервер не работал 30–31 декабря
    if now_dt.month == 1 and now_dt.day <= 14:
        return now_dt.year - 1
    return None


def _get_archive_status_summary(cur, now_dt: datetime | None = None) -> dict[str, Any]:
    now = now_dt or datetime.now()
    cnt_row = cur.execute("SELECT COUNT(*) AS cnt, MIN(created_at) AS min_ts FROM usage_events").fetchone()
    last_row = cur.execute(
        "SELECT * FROM analytics_archives WHERE status = 'ok' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    total_archives = cur.execute("SELECT COUNT(*) AS cnt FROM analytics_archives").fetchone()["cnt"]
    return {
        "next_run_date": _next_archive_date_str(cur, now),
        "retention_days": ANALYTICS_RETENTION_DAYS,
        "archive_count": int(total_archives or 0),
        "total_stored_events": int(cnt_row["cnt"] or 0),
        "oldest_event_at": cnt_row["min_ts"],
        "last_archive": dict(last_row) if last_row else None,
        "openpyxl_available": OPENPYXL_AVAILABLE,
    }


def run_archive_job(
    target_year: int,
    *,
    trigger_mode: str = "auto",
    prune_older: bool = True,
    actor_username: str = "system",
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """Сохраняет годовой снимок (CSV + XLSX) и, только после успешной записи,
    выгружает и удаляет события старше ANALYTICS_RETENTION_DAYS (если prune_older=True)."""
    now = now_dt or datetime.now()
    now_ts = now.timestamp()
    with _ARCHIVE_LOCK:
        os.makedirs(ANALYTICS_ARCHIVES_DIR, exist_ok=True)
        conn = get_db()
        try:
            cur = conn.cursor()
            if trigger_mode == "auto":
                already = cur.execute(
                    "SELECT id FROM analytics_archives WHERE archive_year = ? AND trigger_mode = 'auto' AND status = 'ok' LIMIT 1",
                    (target_year,),
                ).fetchone()
                if already:
                    return {"status": "skipped", "reason": "already_archived", "year": target_year}

            yr_start_d = date(target_year, 1, 1)
            yr_end_d = date(target_year, 12, 31)
            start_ts = datetime(target_year, 1, 1, 0, 0, 0).timestamp()
            end_ts = datetime(target_year, 12, 31, 23, 59, 59, 999999).timestamp()

            overview = _fetch_overview_data(cur, start_ts, end_ts, False, yr_start_d, yr_end_d)
            users_stats = _fetch_users_stats_data(cur, start_ts, end_ts, False)
            content = _fetch_content_data(cur, start_ts, end_ts, False)
            raw_events, _ = _fetch_raw_events(cur, start_ts, end_ts, False, limit=0, offset=0)

            suffix = "annual" if trigger_mode == "auto" else now.strftime("manual_%m%d_%H%M%S")
            csv_filename = f"analytics_{target_year}_{suffix}.csv"
            xlsx_filename = ""
            pruned_csv_filename = ""
            total_bytes = 0

            # 1. Всегда сохраняем полный CSV уходящего года
            csv_bytes = _build_csv_bytes(raw_events)
            csv_path = os.path.join(ANALYTICS_ARCHIVES_DIR, csv_filename)
            total_bytes += _write_bytes_atomic(csv_path, csv_bytes)
            if os.path.getsize(csv_path) <= 0:
                raise RuntimeError("Сформированный CSV-архив оказался пустым")

            # 2. Если установлен openpyxl — сохраняем полный многолистовой XLSX
            if OPENPYXL_AVAILABLE:
                xlsx_filename = f"analytics_{target_year}_{suffix}.xlsx"
                xlsx_bytes = _build_xlsx_bytes(
                    title_label=f"{target_year} год (01.01.{target_year} — 31.12.{target_year})",
                    filter_label="Все роли (полный годовой архив)",
                    overview=overview,
                    users_stats=users_stats,
                    content=content,
                    raw_events=raw_events,
                )
                xlsx_path = os.path.join(ANALYTICS_ARCHIVES_DIR, xlsx_filename)
                total_bytes += _write_bytes_atomic(xlsx_path, xlsx_bytes)
                if os.path.getsize(xlsx_path) <= 0:
                    raise RuntimeError("Сформированный XLSX-архив оказался пустым")

            # 3. Очистка старше ANALYTICS_RETENTION_DAYS — строго ПОСЛЕ отдельной выгрузки удаляемых строк
            pruned_count = 0
            if prune_older:
                cutoff_ts = now_ts - (ANALYTICS_RETENTION_DAYS * 86400.0)
                old_events, old_total = _fetch_raw_events(cur, None, cutoff_ts, False, limit=0, offset=0)
                if old_total > 0:
                    pruned_csv_filename = f"analytics_{target_year}_pruned_{now.strftime('%m%d')}.csv"
                    pruned_bytes = _build_csv_bytes(old_events)
                    pruned_path = os.path.join(ANALYTICS_ARCHIVES_DIR, pruned_csv_filename)
                    total_bytes += _write_bytes_atomic(pruned_path, pruned_bytes)
                    if os.path.getsize(pruned_path) <= 0:
                        raise RuntimeError("Файл выгрузки перед очисткой оказался пустым — удаление отменено")
                    del_cur = cur.execute("DELETE FROM usage_events WHERE created_at <= ?", (cutoff_ts,))
                    pruned_count = int(del_cur.rowcount or 0)

            details_parts = [
                f"год: {target_year}",
                f"в снимке: {len(raw_events)}",
                f"удалено >{ANALYTICS_RETENTION_DAYS} дн.: {pruned_count}",
                f"файлы: {', '.join(f for f in (xlsx_filename, csv_filename, pruned_csv_filename) if f)}",
            ]
            details_str = "; ".join(details_parts)

            cur.execute(
                """
                INSERT INTO analytics_archives (
                    archive_year, trigger_mode, status, exported_count, pruned_count,
                    xlsx_filename, csv_filename, pruned_csv_filename,
                    total_size_bytes, details, created_at
                )
                VALUES (?, ?, 'ok', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    target_year,
                    trigger_mode,
                    len(raw_events),
                    pruned_count,
                    xlsx_filename,
                    csv_filename,
                    pruned_csv_filename,
                    total_bytes,
                    details_str,
                    now_ts,
                ),
            )
            archive_id = int(cur.lastrowid)
            log_admin_action(
                conn,
                action="analytics_archived",
                actor_username=actor_username,
                target_username=f"Аналитика {target_year}",
                details=details_str,
                created_at=now_ts,
            )
            conn.commit()
            return {
                "status": "ok",
                "id": archive_id,
                "archive_year": target_year,
                "trigger_mode": trigger_mode,
                "exported_count": len(raw_events),
                "pruned_count": pruned_count,
                "xlsx_filename": xlsx_filename,
                "csv_filename": csv_filename,
                "pruned_csv_filename": pruned_csv_filename,
                "total_size_bytes": total_bytes,
                "size_human": format_file_size(total_bytes),
                "details": details_str,
            }
        except Exception as exc:
            conn.rollback()
            err_msg = f"Ошибка архивации {target_year}: {exc}"
            print(f"[analytics] {err_msg}", file=sys.stderr)
            try:
                conn.execute(
                    """
                    INSERT INTO analytics_archives (
                        archive_year, trigger_mode, status, exported_count, pruned_count,
                        xlsx_filename, csv_filename, pruned_csv_filename,
                        total_size_bytes, details, created_at
                    )
                    VALUES (?, ?, 'error', 0, 0, '', '', '', 0, ?, ?)
                    """,
                    (target_year, trigger_mode, err_msg[:500], now_ts),
                )
                conn.commit()
            except Exception:
                pass
            return {"status": "error", "error": err_msg, "archive_year": target_year}
        finally:
            conn.close()


def maybe_run_scheduled_archive(now_dt: datetime | None = None) -> dict[str, Any] | None:
    """Проверяет, наступило ли 30 декабря (или догоняющий запуск в начале января)."""
    now = now_dt or datetime.now()
    due_year = _resolve_due_archive_year(now)
    if due_year is None:
        return None
    conn = get_db()
    try:
        already = conn.execute(
            "SELECT id FROM analytics_archives WHERE archive_year = ? AND trigger_mode = 'auto' AND status = 'ok' LIMIT 1",
            (due_year,),
        ).fetchone()
    finally:
        conn.close()
    if already:
        return None
    return run_archive_job(due_year, trigger_mode="auto", prune_older=True, actor_username="scheduler", now_dt=now)


def _scheduler_loop() -> None:
    # Небольшая пауза после старта, чтобы init_db() и загрузка роутеров точно завершились
    if _SCHEDULER_STOP.wait(5.0):
        return
    while not _SCHEDULER_STOP.is_set():
        try:
            maybe_run_scheduled_archive()
        except Exception as exc:
            print(f"[analytics] scheduler error: {exc}", file=sys.stderr)
        if _SCHEDULER_STOP.wait(1800.0):  # проверка раз в 30 минут
            break


def start_archive_scheduler() -> None:
    global _SCHEDULER_THREAD
    if _SCHEDULER_THREAD is not None and _SCHEDULER_THREAD.is_alive():
        return
    _SCHEDULER_STOP.clear()
    _SCHEDULER_THREAD = threading.Thread(
        target=_scheduler_loop,
        name="analytics-archive-scheduler",
        daemon=True,
    )
    _SCHEDULER_THREAD.start()


def stop_archive_scheduler() -> None:
    _SCHEDULER_STOP.set()


# ============================================================================
# API ЭНДПОИНТЫ
# ============================================================================

@router.post("/event")
async def analytics_track_client_event(
    request: Request,
    user: dict = Depends(get_current_user),
):
    """Принимает клиентские события (поддерживает JSON и navigator.sendBeacon)."""
    try:
        raw_body = await request.body()
        if not raw_body or len(raw_body) > 4096:
            return {"status": "ignored"}
        payload = json.loads(raw_body.decode("utf-8"))
        if not isinstance(payload, dict):
            return {"status": "ignored"}
    except Exception:
        return {"status": "ignored"}

    event_type = str(payload.get("event_type") or "").strip()
    if event_type not in CLIENT_ALLOWED_EVENTS:
        return {"status": "ignored"}

    target_type = str(payload.get("target_type") or "")[:32]
    target_key = str(payload.get("target_key") or "").strip()[:160]
    raw_tid = payload.get("target_id")
    target_id = int(raw_tid) if isinstance(raw_tid, int) or (isinstance(raw_tid, str) and raw_tid.isdigit()) else None

    raw_meta = payload.get("meta")
    meta = raw_meta if isinstance(raw_meta, dict) else {}

    # Убираем дубли от двойного клика / быстрого повторного открытия
    dedupe = 2.0
    if event_type in ("photo_search", "catalog_search"):
        if len(target_key) < 2:
            return {"status": "ignored"}
        dedupe = 15.0
    elif event_type in ("photo_view", "catalog_view", "catalog_map_open"):
        dedupe = 3.0

    await run_in_threadpool(
        record_usage_event,
        event_type,
        user,
        target_type=target_type,
        target_id=target_id,
        target_key=target_key,
        meta=meta,
        dedupe_sec=dedupe,
    )
    return {"status": "ok"}


@router.get("/overview")
def analytics_overview(
    period: str = Query("30d"),
    exclude_staff: bool = Query(True),
    date_from: str = Query(""),
    date_to: str = Query(""),
    _: dict = Depends(require_perm("tab.analytics")),
):
    start_ts, end_ts, canon_p, label, sd, ed = _resolve_period_bounds(period, date_from, date_to)
    conn = get_db()
    try:
        cur = conn.cursor()
        data = _fetch_overview_data(cur, start_ts, end_ts, exclude_staff, sd, ed)
        archive_status = _get_archive_status_summary(cur)
        return {
            "period": canon_p,
            "range_label": label,
            "exclude_staff": exclude_staff,
            "openpyxl_available": OPENPYXL_AVAILABLE,
            **data,
            "archive_status": archive_status,
        }
    finally:
        conn.close()


@router.get("/users")
def analytics_users(
    period: str = Query("30d"),
    exclude_staff: bool = Query(True),
    date_from: str = Query(""),
    date_to: str = Query(""),
    _: dict = Depends(require_perm("tab.analytics")),
):
    start_ts, end_ts, canon_p, label, _, _ = _resolve_period_bounds(period, date_from, date_to)
    conn = get_db()
    try:
        items = _fetch_users_stats_data(conn.cursor(), start_ts, end_ts, exclude_staff)
        return {
            "period": canon_p,
            "range_label": label,
            "exclude_staff": exclude_staff,
            "items": items,
        }
    finally:
        conn.close()


@router.get("/content")
def analytics_content(
    period: str = Query("30d"),
    exclude_staff: bool = Query(True),
    date_from: str = Query(""),
    date_to: str = Query(""),
    _: dict = Depends(require_perm("tab.analytics")),
):
    start_ts, end_ts, canon_p, label, _, _ = _resolve_period_bounds(period, date_from, date_to)
    conn = get_db()
    try:
        data = _fetch_content_data(conn.cursor(), start_ts, end_ts, exclude_staff)
        return {
            "period": canon_p,
            "range_label": label,
            "exclude_staff": exclude_staff,
            **data,
        }
    finally:
        conn.close()


@router.get("/events")
def analytics_events(
    period: str = Query("30d"),
    exclude_staff: bool = Query(True),
    event_type: str = Query(""),
    username: str = Query(""),
    q: str = Query("", max_length=100),
    limit: int = Query(100, ge=1, le=300),
    offset: int = Query(0, ge=0),
    date_from: str = Query(""),
    date_to: str = Query(""),
    _: dict = Depends(require_perm("tab.analytics")),
):
    start_ts, end_ts, canon_p, label, _, _ = _resolve_period_bounds(period, date_from, date_to)
    conn = get_db()
    try:
        items, total = _fetch_raw_events(
            conn.cursor(),
            start_ts,
            end_ts,
            exclude_staff,
            event_type=event_type,
            username=username,
            q=q,
            limit=limit,
            offset=offset,
        )
        return {
            "period": canon_p,
            "range_label": label,
            "exclude_staff": exclude_staff,
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": items,
            "event_types": [{"id": k, "label": v} for k, v in EVENT_LABELS.items()],
        }
    finally:
        conn.close()


@router.get("/export")
def analytics_export(
    fmt: str = Query("xlsx"),
    period: str = Query("30d"),
    exclude_staff: bool = Query(True),
    date_from: str = Query(""),
    date_to: str = Query(""),
    _: dict = Depends(require_perm("analytics.export")),
):
    clean_fmt = (fmt or "xlsx").strip().lower()
    if clean_fmt not in ("xlsx", "csv"):
        raise HTTPException(status_code=400, detail="Поддерживаются только форматы xlsx и csv")

    if clean_fmt == "xlsx" and not OPENPYXL_AVAILABLE:
        raise HTTPException(
            status_code=503,
            detail="Для выгрузки в Excel установите пакет openpyxl в venv (pip install openpyxl) или скачайте CSV.",
        )

    start_ts, end_ts, canon_p, label, sd, ed = _resolve_period_bounds(period, date_from, date_to)
    conn = get_db()
    try:
        cur = conn.cursor()
        overview = _fetch_overview_data(cur, start_ts, end_ts, exclude_staff, sd, ed)
        users_stats = _fetch_users_stats_data(cur, start_ts, end_ts, exclude_staff)
        content = _fetch_content_data(cur, start_ts, end_ts, exclude_staff)
        raw_events, _ = _fetch_raw_events(cur, start_ts, end_ts, exclude_staff, limit=50_000, offset=0)
    finally:
        conn.close()

    date_stamp = datetime.now().strftime("%Y-%m-%d")
    role_tag = "managers" if exclude_staff else "all_roles"
    filter_label = "Только менеджеры (без дизайнеров и superadmin)" if exclude_staff else "Все роли"

    if clean_fmt == "csv":
        data = _build_csv_bytes(raw_events)
        fname = f"analytics_{canon_p}_{role_tag}_{date_stamp}.csv"
        return StreamingResponse(
            io.BytesIO(data),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{fname}"'},
        )

    data = _build_xlsx_bytes(
        title_label=label,
        filter_label=filter_label,
        overview=overview,
        users_stats=users_stats,
        content=content,
        raw_events=raw_events,
    )
    fname = f"analytics_{canon_p}_{role_tag}_{date_stamp}.xlsx"
    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@router.get("/archives")
def analytics_list_archives(_: dict = Depends(require_perm("tab.analytics"))):
    conn = get_db()
    try:
        cur = conn.cursor()
        status_info = _get_archive_status_summary(cur)
        rows = cur.execute("SELECT * FROM analytics_archives ORDER BY id DESC LIMIT 50").fetchall()
        items: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["size_human"] = format_file_size(d.get("total_size_bytes"))
            d["xlsx_exists"] = bool(
                d.get("xlsx_filename") and os.path.isfile(os.path.join(ANALYTICS_ARCHIVES_DIR, d["xlsx_filename"]))
            )
            d["csv_exists"] = bool(
                d.get("csv_filename") and os.path.isfile(os.path.join(ANALYTICS_ARCHIVES_DIR, d["csv_filename"]))
            )
            d["pruned_csv_exists"] = bool(
                d.get("pruned_csv_filename")
                and os.path.isfile(os.path.join(ANALYTICS_ARCHIVES_DIR, d["pruned_csv_filename"]))
            )
            items.append(d)
        return {
            **status_info,
            "archives_dir": ANALYTICS_ARCHIVES_DIR,
            "items": items,
        }
    finally:
        conn.close()


@router.post("/archives/run")
async def analytics_run_manual_archive(actor: dict = Depends(require_perm("analytics.export"))):
    """Создаёт ручной годовой снимок текущего года БЕЗ удаления данных из БД."""
    now_dt = datetime.now()
    res = await run_in_threadpool(
        run_archive_job,
        now_dt.year,
        trigger_mode="manual",
        prune_older=False,
        actor_username=actor["username"],
        now_dt=now_dt,
    )
    if res.get("status") == "error":
        raise HTTPException(status_code=500, detail=res.get("error") or "Не удалось создать снимок")
    return res


@router.get("/archives/{filename}")
def analytics_download_archive(
    filename: str,
    _: dict = Depends(require_perm("analytics.export")),
):
    if not _SAFE_ARCHIVE_NAME_RE.fullmatch(filename) or os.path.basename(filename) != filename:
        raise HTTPException(status_code=400, detail="Некорректное имя файла")
    real_base = os.path.realpath(ANALYTICS_ARCHIVES_DIR)
    real_target = os.path.realpath(os.path.join(ANALYTICS_ARCHIVES_DIR, filename))
    if os.path.commonpath([real_base, real_target]) != real_base or not os.path.isfile(real_target):
        raise HTTPException(status_code=404, detail="Файл архива не найден")
    media = (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        if filename.lower().endswith(".xlsx")
        else "text/csv; charset=utf-8"
    )
    return FileResponse(real_target, media_type=media, filename=filename)
