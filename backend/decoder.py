"""
backend/decoder.py — Серверный движок декодера артикулов (v0.0.1).

ВАЖНО:
- catalog_compiled.json НИКОГДА не отдаётся в браузер и не монтируется как StaticFiles.
- Все эндпоинты требуют Depends(require_perm("tab.decoder")) — доступны пользователям с правом на вкладку «Декодер».
- Служебные поля парсера (engineering_issues, note, roundtrip_ok, manual_queue,
  verified_by, verified_at, a4_pdf, header_text и т.п.) наружу НЕ возвращаются.
- Нижнее подчёркивание '_' и дефис '-' интерпретируются равнозначно.
"""

from __future__ import annotations

import json
import os
import random
import re
import threading
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse

from analytics import record_usage_event
from auth import require_perm
from database import get_db

try:
    import config as _app_config
except Exception:
    _app_config = None


def _cfg(name: str, env_name: str, default: str) -> str:
    val = getattr(_app_config, name, None) if _app_config is not None else None
    if val:
        return str(val)
    return os.environ.get(env_name, default)


DECODER_RELEASES_DIR = _cfg(
    "DECODER_RELEASES_DIR",
    "DECODER_RELEASES_DIR",
    "/mnt/storage-drive/catalog-data/decoder-releases",
)
DECODER_EMOJI_DIR = _cfg(
    "DECODER_EMOJI_DIR",
    "DECODER_EMOJI_DIR",
    "/mnt/storage-drive/catalog-data/decoder-emoji",
)
DECODER_SYNC_COOLDOWN_SEC = int(
    os.environ.get(
        "DECODER_SYNC_COOLDOWN_SEC",
        str(getattr(_app_config, "DECODER_SYNC_COOLDOWN_SEC", 10) if _app_config else 10),
    )
)

DEFAULT_CYR_TO_LAT: dict[str, str] = {
    "А": "A", "а": "a", "В": "B", "С": "C", "с": "c",
    "Е": "E", "е": "e", "Н": "H", "К": "K", "к": "k",
    "М": "M", "О": "O", "о": "o", "Р": "P", "р": "p",
    "Т": "T", "Х": "X", "х": "x", "у": "y",
}

ALLOWED_EMOJI_EXTS = {
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
    ".png": "image/png",
}

router = APIRouter(prefix="/api/decoder", tags=["decoder"])


# ============================================================================
# КЭШ И ЗАГРУЗКА СВЕЖЕГО РЕЛИЗА ИЗ /mnt/...
# ============================================================================

_cache_lock = threading.Lock()
_cache: dict[str, Any] = {
    "last_check_ts": 0.0,
    "release_version": None,
    "compiled_path": None,
    "compiled_mtime": 0.0,
    "data": None,
    "encoders": [],
    "encoders_by_id": {},
    "lookup_tables": [],
    "lookup_entries_flat": [],
    "normalization": {},
    "hint_examples": [],
    "emoji_last_check": 0.0,
    "emoji_files": [],
    "ambient_last_check": 0.0,
    "ambient_mtime": -1.0,
    "ambient_config": {"phrases": [], "text_emojis": [], "taglines": []},
}


def _find_latest_release() -> tuple[str | None, str | None]:
    """Ищет самую свежую подпапку в DECODER_RELEASES_DIR с catalog_compiled.json."""
    if not os.path.isdir(DECODER_RELEASES_DIR):
        return None, None

    candidates: list[tuple[str, str, str, str]] = []  # (sort_pub, folder_name, version, json_path)
    try:
        entries = os.listdir(DECODER_RELEASES_DIR)
    except OSError:
        return None, None

    for name in entries:
        if name.startswith("."):
            continue
        folder = os.path.join(DECODER_RELEASES_DIR, name)
        if not os.path.isdir(folder):
            continue
        json_path = os.path.join(folder, "catalog_compiled.json")
        if not os.path.isfile(json_path):
            continue
        pub_at = ""
        ver = name
        manifest_path = os.path.join(folder, "release_manifest.json")
        if os.path.isfile(manifest_path):
            try:
                with open(manifest_path, "r", encoding="utf-8") as mf:
                    m = json.load(mf)
                pub_at = str(m.get("published_at") or "")
                ver = str(m.get("version") or name)
            except Exception:
                pass
        candidates.append((pub_at, name, ver, json_path))

    if candidates:
        candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return candidates[0][2], candidates[0][3]

    # Фоллбек: если catalog_compiled.json лежит прямо в корне DECODER_RELEASES_DIR
    direct = os.path.join(DECODER_RELEASES_DIR, "catalog_compiled.json")
    if os.path.isfile(direct):
        return "direct", direct

    return None, None


def _ensure_loaded(force: bool = False) -> bool:
    now = time.time()
    if not force and _cache["data"] is not None and (now - _cache["last_check_ts"]) < DECODER_SYNC_COOLDOWN_SEC:
        return True

    with _cache_lock:
        now = time.time()
        if not force and _cache["data"] is not None and (now - _cache["last_check_ts"]) < DECODER_SYNC_COOLDOWN_SEC:
            return True
        _cache["last_check_ts"] = now

        ver, json_path = _find_latest_release()
        if not json_path:
            _cache["data"] = None
            _cache["release_version"] = None
            _cache["compiled_path"] = None
            _cache["encoders"] = []
            _cache["encoders_by_id"] = {}
            _cache["lookup_tables"] = []
            _cache["lookup_entries_flat"] = []
            _cache["hint_examples"] = []
            return False

        try:
            st = os.stat(json_path)
        except OSError:
            return _cache["data"] is not None

        if (
            _cache["data"] is not None
            and _cache["compiled_path"] == json_path
            and _cache["compiled_mtime"] == st.st_mtime
        ):
            return True

        with open(json_path, "r", encoding="utf-8-sig") as f:
            raw = json.load(f)

        norm = raw.get("normalization") or {}
        encoders: list[dict[str, Any]] = []
        encoders_by_id: dict[str, dict[str, Any]] = {}
        hint_examples: list[dict[str, Any]] = []
        seen_hints: set[str] = set()

        for idx, enc in enumerate(raw.get("encoders") or []):
            # Стабильный короткий ID (без утечки внутренних путей)
            eid = str(enc.get("id") or f"enc_{idx}")
            enc_copy = dict(enc)
            enc_copy["_eid"] = eid
            enc_copy["_idx"] = idx
            encoders.append(enc_copy)
            encoders_by_id[eid] = enc_copy

            ex = str(enc.get("example_sku") or "").strip()
            if (
                ex
                and enc.get("ready_status") == "READY"
                and enc.get("roundtrip_ok") is True
                and ex.upper() not in seen_hints
                and len(ex) <= 28
            ):
                seen_hints.add(ex.upper())
                hint_examples.append({
                    "sku": _format_sku_display(ex.replace("_", "-")),
                    "series": str(enc.get("series") or ""),
                    "name": str(enc.get("product_name") or ""),
                })

        lookup_tables = list(raw.get("lookup_tables") or [])
        lookup_flat: list[dict[str, Any]] = []
        for tbl in lookup_tables:
            kind = tbl.get("table_kind") or "sku_description"
            for entry in tbl.get("entries") or []:
                if kind == "sku_description":
                    sku = str(entry.get("sku") or "").strip()
                    if sku:
                        k = _make_search_key(sku, norm)
                        lookup_flat.append({"table": tbl, "entry": entry, "role": "sku", "key": k, "display": sku})
                else:
                    m_sku = str(entry.get("model_sku") or "").strip()
                    s_sku = str(entry.get("spare_sku") or "").strip()
                    if s_sku:
                        lookup_flat.append({
                            "table": tbl, "entry": entry, "role": "spare",
                            "key": _make_search_key(s_sku, norm), "display": s_sku,
                        })
                    if m_sku:
                        lookup_flat.append({
                            "table": tbl, "entry": entry, "role": "model",
                            "key": _make_search_key(m_sku, norm), "display": m_sku,
                        })

        _cache["data"] = raw
        _cache["release_version"] = ver
        _cache["compiled_path"] = json_path
        _cache["compiled_mtime"] = st.st_mtime
        _cache["normalization"] = norm
        _cache["encoders"] = encoders
        _cache["encoders_by_id"] = encoders_by_id
        _cache["lookup_tables"] = lookup_tables
        _cache["lookup_entries_flat"] = lookup_flat
        _cache["hint_examples"] = hint_examples
        return True


# ============================================================================
# НОРМАЛИЗАЦИЯ (с равнозначностью '_' и '-')
# ============================================================================

def _normalize_sku(raw: str, norm: dict[str, Any] | None = None) -> str:
    norm = norm if norm is not None else (_cache.get("normalization") or {})
    cyr = norm.get("cyr_to_lat") or DEFAULT_CYR_TO_LAT

    s = str(raw or "").strip()
    if not s:
        return ""

    s = "".join(cyr.get(ch, ch) for ch in s)

    dash_chars = norm.get("dash_chars") or ["–", "—", "−"]
    for d in dash_chars:
        if d and d != "-":
            s = s.replace(d, "-")
    s = re.sub(r"[–—−]", "-", s)

    # '_' равнозначно '-' (по требованию пользователя)
    s = s.replace("_", "-")

    times_chars = norm.get("times_chars") or ["×"]
    for t in times_chars:
        if t and t != "x":
            s = s.replace(t, "x")
    s = s.replace("×", "x")

    q_rep = norm.get("quote_replace")
    if isinstance(q_rep, dict):
        for k, v in q_rep.items():
            s = s.replace(k, v)
    else:
        s = s.replace("″", '"').replace("''", '"')

    e_rep = norm.get("ellipsis_replace")
    if isinstance(e_rep, dict):
        for k, v in e_rep.items():
            s = s.replace(k, v)
    else:
        s = s.replace("…", "..")

    # Пробелы внутри артикула — мягкий визуальный разделитель кубиков (напр. "SC-MHC2-10 D" == "SC-MHC2-10D")
    s = re.sub(r"\s+", "", s)
    return _format_sku_display(s)


def _format_sku_display(raw: str) -> str:
    """Приводит артикул к ВЕРХНЕМУ регистру, сохраняя строчную 'x' между цифрами."""
    s = str(raw or "").upper()
    s = re.sub(r"(?<=\d)X(?=\d)", "x", s)
    return s


def _make_search_key(raw: str, norm: dict[str, Any] | None = None) -> str:
    return re.sub(r"\s+", "", _normalize_sku(raw, norm)).upper()


def _canon_sep(sep: str | None) -> str:
    """Нормализует разделитель из грамматики ('_' -> '-')."""
    if not sep:
        return ""
    return "-" if sep == "_" else str(sep)


def _startswith_ci(text: str, prefix: str) -> bool:
    if not prefix:
        return True
    return len(text) >= len(prefix) and text[: len(prefix)].upper() == prefix.upper()


def _is_prefix_of_ci(typed: str, target: str) -> bool:
    """True, если typed (непустая строка) является началом target."""
    if not typed:
        return False
    return len(typed) <= len(target) and target[: len(typed)].upper() == typed.upper()


# ============================================================================
# ХЕЛПЕРЫ СХЕМЫ СЛОТОВ
# ============================================================================

def _slot_opts(slot: dict[str, Any]) -> list[Any]:
    opts = slot.get("options")
    return opts if isinstance(opts, list) else []


def _opt_code(opt: Any) -> str:
    if opt is None:
        return ""
    if isinstance(opt, (str, int, float)):
        return str(opt)
    return str(opt.get("code") or opt.get("raw") or "")


def _opt_desc(opt: Any) -> str:
    if opt is None:
        return ""
    if isinstance(opt, (str, int, float)):
        return str(opt)
    return str(opt.get("desc") or opt.get("description") or opt.get("label") or "")


def _is_empty_opt(opt: Any) -> bool:
    if opt is None:
        return False
    if not isinstance(opt, dict):
        return str(opt).strip().upper() == "EMPTY"
    c = _opt_code(opt).strip().upper()
    return c in ("EMPTY", "ПУСТО") or opt.get("is_empty") is True or opt.get("kind") == "empty"


def _enc_grammar(enc: dict[str, Any]) -> list[dict[str, Any]]:
    g = enc.get("grammar")
    if isinstance(g, list) and g:
        return g
    return [
        {
            "kind": "slot",
            "slot_pos": sl.get("pos"),
            "sep_before": sl.get("sep_before", "" if i == 0 else "-"),
            "optional": bool(sl.get("optional")),
        }
        for i, sl in enumerate(enc.get("slots") or [])
    ]


_REGEX_CACHE: dict[str, re.Pattern[str] | None] = {}


def _prefix_regex(pattern: str | None) -> re.Pattern[str] | None:
    if not pattern:
        return None
    cached = _REGEX_CACHE.get(pattern)
    if pattern in _REGEX_CACHE:
        return cached
    p = str(pattern)
    flags = re.IGNORECASE
    m_flag = re.match(r"^\(\?([aiLmsux]+)\)", p)
    if m_flag:
        if "s" in m_flag.group(1):
            flags |= re.DOTALL
        p = p[m_flag.end() :]
    p = p.replace("(?i)", "")
    if p.startswith("^"):
        p = p[1:]
    if p.endswith("$"):
        p = p[:-1]
    try:
        comp = re.compile(f"^(?:{p})", flags)
    except re.error:
        comp = None
    _REGEX_CACHE[pattern] = comp
    return comp


def _interpolate_tpl(tpl: str, groups: dict[str, Any] | None, match_obj: re.Match[str] | None = None) -> str:
    if not tpl:
        return ""
    out = str(tpl)
    if groups:
        def _rep(m: re.Match[str]) -> str:
            name = m.group(1)
            if name in groups and groups[name] is not None:
                return str(groups[name])
            low = name.lower()
            for k, v in groups.items():
                if k.lower() == low and v is not None:
                    return str(v)
            return m.group(0)
        out = re.sub(r"\{([A-Za-z_][A-Za-z0-9_]*)\}", _rep, out)
    if match_obj is not None:
        def _rep_idx(m: re.Match[str]) -> str:
            idx = int(m.group(1))
            if idx == 0:
                return match_obj.group(0)
            if idx <= len(match_obj.groups()):
                val = match_obj.group(idx)
                return str(val) if val is not None else m.group(0)
            return m.group(0)
        out = re.sub(r"\{(\d+)\}", _rep_idx, out)
    return out


def _get_wildcard_positions(slot: dict[str, Any]) -> list[dict[str, Any]]:
    raw_pos = slot.get("positions")
    if not raw_pos:
        return []
    out: list[dict[str, Any]] = []
    items = raw_pos if isinstance(raw_pos, list) else [
        {"char_index": int(k), **(v if isinstance(v, dict) else {"options": v})}
        for k, v in sorted(raw_pos.items(), key=lambda kv: int(kv[0]))
    ]
    for idx, p in enumerate(items):
        ci = int(p.get("char_index", idx))
        name = str(p.get("name") or p.get("label") or f"Символ {idx + 1}")
        opt_map: dict[str, str] = {}
        opt_list: list[dict[str, str]] = []
        raw_opts = p.get("options") or p.get("values") or p.get("map") or p.get("chars") or []
        if isinstance(raw_opts, list):
            for it in raw_opts:
                if isinstance(it, dict):
                    k = str(it.get("char") or it.get("code") or it.get("value") or it.get("key") or "").upper()
                    d = str(it.get("desc") or it.get("description") or it.get("label") or "")
                    if k:
                        opt_map[k] = d
                        opt_list.append({"char": k, "desc": d})
        elif isinstance(raw_opts, dict):
            for k, v in raw_opts.items():
                ku = str(k).upper()
                d = v if isinstance(v, str) else str((v or {}).get("desc") or v)
                opt_map[ku] = d
                opt_list.append({"char": ku, "desc": d})
        out.append({"char_index": ci, "name": name, "options": opt_map, "option_list": opt_list})
    return out


def _to_float(v: Any) -> float | None:
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _can_extend_range_digits(digits: str, min_v: float | None, max_v: float | None) -> bool:
    """Проверяет, может ли строка цифр digits превратиться в число внутри [min_v, max_v]."""
    if not digits:
        return True
    cleaned = digits.replace(",", ".")
    if cleaned.endswith("*"):
        cleaned = cleaned[:-1]
    if not cleaned:
        return True
    if not re.fullmatch(r"\d+(?:\.\d*)?", cleaned):
        return False
    if max_v is not None:
        base_int = cleaned.split(".")[0]
        if len(base_int) > len(str(int(max(0, max_v)))) + 1:
            return False
        if _to_float(cleaned) is not None and _to_float(cleaned) > max_v:
            # Если уже строго больше max_v (и при дописывании только растёт)
            return False
    if min_v is None:
        return True
    # Если число уже >= min_v и <= max_v -> да
    val = _to_float(cleaned)
    if val is not None and val >= min_v and (max_v is None or val <= max_v):
        return True
    # Если меньше min_v, проверим, можно ли дописать цифры справа (как "5" -> "50" для 50..600)
    if "." in cleaned:
        return True  # дробная часть может увеличить значение до min_v (если max позволяет)
    # Например, для digits="5" и [50, 600]: диапазоны [50..59], [500..599] пересекаются с [min_v, max_v]
    base = int(cleaned)
    hi = max_v if max_v is not None else float("inf")
    if base == 0:
        return True  # "0" может стать "02" (zero_pad)
    for k in range(1, 6):
        lo_k = base * (10 ** k)
        hi_k = (base + 1) * (10 ** k) - 1
        if lo_k > hi:
            break
        if hi_k >= min_v and lo_k <= hi:
            return True
    return False


# ============================================================================
# МАТЧИНГ ОДНОГО СЛОТА (ПОЛНЫЙ + ЧАСТИЧНЫЙ ПРЕФИКС)
# ============================================================================

def _match_slot_prefix(rest: str, slot: dict[str, Any]) -> list[dict[str, Any]]:
    if not rest:
        return []
    results: list[dict[str, Any]] = []
    seen: set[str] = set()
    prefix = str(slot.get("prefix") or "")
    work = rest
    if prefix:
        if not _startswith_ci(rest, prefix):
            return []
        work = rest[len(prefix) :]

    def push(tok_work: str, desc: str, *, cond: str = "", contexts: Any = None, warn: str = "", ctx_key: str = "") -> None:
        full_tok = prefix + tok_work
        if not full_tok:
            return
        dk = f"{full_tok.upper()}||{ctx_key}"
        if dk in seen:
            return
        seen.add(dk)
        results.append({
            "tok": full_tok,
            "inner_tok": tok_work,
            "prefix_used": prefix,
            "desc": str(desc or ""),
            "condition_hint": cond or "",
            "contexts": contexts,
            "warn": warn or "",
        })

    s_type = str(slot.get("type") or "enum")
    opts = _slot_opts(slot)

    # 1) wildcard_mask
    if s_type == "wildcard_mask":
        m_len = int(slot.get("mask_length") or 0)
        pos_defs = _get_wildcard_positions(slot)
        target_len = m_len or len(pos_defs)
        if target_len > 0 and len(work) >= target_len:
            cand = work[:target_len]
            all_ok = True
            parts: list[str] = []
            for i, pd in enumerate(pos_defs):
                ch = (cand[pd["char_index"]] if pd["char_index"] < len(cand) else "").upper()
                if not ch or (pd["options"] and ch not in pd["options"]):
                    all_ok = False
                    break
                parts.append(f"{pd['options'].get(ch, ch)}")
            if all_ok and parts:
                push(cand, "; ".join(parts))
        for opt in opts:
            if _is_empty_opt(opt):
                continue
            code = _opt_code(opt)
            if code and "*" not in code and _startswith_ci(work, code):
                push(work[: len(code)], _opt_desc(opt), cond=str(opt.get("condition_hint") or ""))
        results.sort(key=lambda x: len(x["tok"]), reverse=True)
        return results

    # 2) inline_kv (TY-1000)
    if s_type == "inline_kv":
        by_tok: dict[str, dict[str, Any]] = {}
        for opt in opts:
            if _is_empty_opt(opt):
                continue
            base_cands = [_opt_code(opt)] + [str(a) for a in (opt.get("aliases") or []) if a]
            cands = []
            for bc in base_cands:
                if bc:
                    cands.append(bc)
                    if not (bc.startswith("(") and bc.endswith(")")):
                        cands.append(f"({bc})")
            for c in cands:
                if not c or not _startswith_ci(work, c):
                    continue
                matched = work[: len(c)]
                key = matched.upper()
                if key not in by_tok:
                    by_tok[key] = {"tok": matched, "contexts": [], "cond": str(opt.get("condition_hint") or "")}
                by_tok[key]["contexts"].append({
                    "context": str(opt.get("context") or ""),
                    "desc": _opt_desc(opt),
                })
        for grp in by_tok.values():
            ctxs = grp["contexts"]
            if len(ctxs) == 1:
                c0 = ctxs[0]
                desc = f"[{c0['context']}] {c0['desc']}" if c0["context"] else c0["desc"]
            else:
                desc = " / ".join(f"[{c['context']}] {c['desc']}" if c["context"] else c["desc"] for c in ctxs)
            push(grp["tok"], desc, contexts=ctxs, cond=grp["cond"])
        results.sort(key=lambda x: len(x["tok"]), reverse=True)
        return results

    # 3) number_from_desc
    if s_type == "number_from_desc":
        allowed = sorted([str(a) for a in (slot.get("allowed_numbers") or []) if str(a)], key=len, reverse=True)
        unit = f" {slot['unit']}" if slot.get("unit") else ""
        if allowed:
            for num_s in allowed:
                if _startswith_ci(work, num_s):
                    push(work[: len(num_s)], f"{num_s}{unit}")
        else:
            for opt in opts:
                if _is_empty_opt(opt):
                    continue
                c = _opt_code(opt)
                if c and _startswith_ci(work, c):
                    push(work[: len(c)], _opt_desc(opt) or f"{c}{unit}")
        results.sort(key=lambda x: len(x["tok"]), reverse=True)
        return results

    # 4) compound_pair (6/4)
    if s_type == "compound_pair":
        pat = _prefix_regex(slot.get("regex")) or re.compile(r"^(\d+(?:[.,]\d+)?)/(\d+(?:[.,]\d+)?)", re.I)
        m = pat.match(work)
        if m:
            gd = m.groupdict()
            outer = gd.get("outer") or (m.group(1) if m.lastindex and m.lastindex >= 1 else "")
            inner = gd.get("inner") or (m.group(2) if m.lastindex and m.lastindex >= 2 else "")
            desc = f"Наружный Ø {outer} мм / внутренний Ø {inner} мм" if outer and inner else m.group(0)
            warn = ""
            ov, iv = _to_float(outer), _to_float(inner)
            if ov is not None and iv is not None and iv >= ov:
                warn = "Внутренний диаметр больше или равен наружному — проверьте совместимость"
            push(m.group(0), desc, warn=warn)
        return results

    # 5) numeric_range
    if s_type == "numeric_range":
        rng = slot.get("range") or {}
        min_v = _to_float(rng.get("min")) if rng.get("min") is not None else None
        max_v = _to_float(rng.get("max")) if rng.get("max") is not None else None
        unit = f" {rng.get('unit') or slot.get('unit')}" if (rng.get("unit") or slot.get("unit")) else ""
        nm = re.match(r"^\d+(?:[.,]\d+)?\*?", work)
        if nm:
            raw_num = nm.group(0)
            has_star = raw_num.endswith("*")
            num_core = raw_num[:-1] if has_star else raw_num
            cands = [raw_num]
            if has_star:
                cands.append(num_core)
            if "." not in num_core and "," not in num_core:
                for ln in range(len(num_core) - 1, 0, -1):
                    cands.append(num_core[:ln])
            for c in cands:
                c_val = c[:-1] if c.endswith("*") else c
                v = _to_float(c_val)
                if v is None:
                    continue
                if (min_v is None or v >= min_v) and (max_v is None or v <= max_v):
                    tpl = slot.get("desc_template")
                    desc = _interpolate_tpl(tpl, {"value": c}) if tpl else f"{c}{unit}"
                    push(c, desc)
        for opt in opts:
            if _is_empty_opt(opt):
                continue
            c = _opt_code(opt)
            if c and _startswith_ci(work, c) and not c.isdigit():
                push(work[: len(c)], _opt_desc(opt))
        results.sort(key=lambda x: len(x["tok"]), reverse=True)
        return results

    # 6) free_number
    if s_type == "free_number":
        pat = _prefix_regex(slot.get("regex")) or re.compile(r"^\d+(?:\.\d+)?")
        m = pat.match(work)
        if m and m.group(0):
            full = m.group(0)
            unit = f" {slot['unit']}" if slot.get("unit") else ""
            tpl = slot.get("desc_template")
            push(full, _interpolate_tpl(tpl, {"value": full}) if tpl else f"{full}{unit}")
            if full.isdigit() and 1 < len(full) <= 8:
                for ln in range(len(full) - 1, 0, -1):
                    sub = full[:ln]
                    push(sub, _interpolate_tpl(tpl, {"value": sub}) if tpl else f"{sub}{unit}")
        return results

    # 7) free_pattern
    if s_type == "free_pattern":
        pat = _prefix_regex(slot.get("regex"))
        if pat:
            m = pat.match(work)
            if m and m.group(0):
                tpl = slot.get("desc_template")
                desc = _interpolate_tpl(tpl, m.groupdict(), m) if tpl else (m.group(0))
                push(m.group(0), desc)
        else:
            m = re.match(r"^[^\s\-_x]+", work, re.I)
            if m and m.group(0):
                push(m.group(0), m.group(0))
        return results

    # 8) enum & pattern_enum
    for opt in opts:
        if _is_empty_opt(opt) or not isinstance(opt, dict):
            continue
        cond = str(opt.get("condition_hint") or "")
        okind = str(opt.get("kind") or "")
        raw_code = _opt_code(opt)
        aliases = [str(a) for a in (opt.get("aliases") or []) if a]
        exact_list: list[str] = []
        if raw_code and okind not in ("pattern", "range"):
            exact_list.append(raw_code)
        exact_list.extend(aliases)

        for c in exact_list:
            if _startswith_ci(work, c):
                push(work[: len(c)], _opt_desc(opt), cond=cond)
            elif c.endswith("*") and len(c) > 1 and _startswith_ci(work, c[:-1]):
                push(work[: len(c) - 1], _opt_desc(opt), cond=cond)

        if opt.get("flex_regex"):
            fre = _prefix_regex(opt["flex_regex"])
            if fre:
                m = fre.match(work)
                if m and m.group(0):
                    tpl = opt.get("desc_template")
                    desc = _interpolate_tpl(tpl, m.groupdict(), m) if tpl else _opt_desc(opt)
                    push(m.group(0), desc, cond=cond)

        if opt.get("regex") and okind != "range" and not isinstance(opt.get("range"), dict) and (okind == "pattern" or s_type == "pattern_enum"):
            pre = _prefix_regex(opt["regex"])
            if pre:
                m = pre.match(work)
                if m and m.group(0):
                    tpl = opt.get("desc_template") or _opt_desc(opt)
                    gd = {"value": m.group(0), "val": m.group(0), **m.groupdict()}
                    push(m.group(0), _interpolate_tpl(tpl, gd, m), cond=cond)

        if okind == "range" or isinstance(opt.get("range"), dict):
            rng = opt.get("range") or {}
            min_v = _to_float(rng.get("min")) if rng.get("min") is not None else None
            max_v = _to_float(rng.get("max")) if rng.get("max") is not None else None
            nm = re.match(r"^\d+(?:[.,]\d+)?", work)
            if nm:
                full = nm.group(0)
                cands = [full]
                if "." not in full and "," not in full:
                    for ln in range(len(full) - 1, 0, -1):
                        cands.append(full[:ln])
                for c in cands:
                    v = _to_float(c)
                    if v is not None and (min_v is None or v >= min_v) and (max_v is None or v <= max_v):
                        tpl = opt.get("desc_template") or _opt_desc(opt) or c
                        desc = _interpolate_tpl(tpl, {"value": c, "val": c, "n": c, "x": c, "xx": c}) if "{" in tpl else f"{c} ({tpl})"
                        push(c, desc, cond=cond)

    if not results and slot.get("regex"):
        pre = _prefix_regex(slot.get("regex"))
        if pre:
            m = pre.match(work)
            if m and m.group(0):
                tpl = slot.get("desc_template")
                push(m.group(0), _interpolate_tpl(tpl, m.groupdict(), m) if tpl else m.group(0))

    results.sort(key=lambda x: len(x["tok"]), reverse=True)
    return results


def _slot_can_accept_partial(rest: str, slot: dict[str, Any]) -> bool:
    """
    Возвращает True, если непустая строка `rest` является допустимым НАЧАЛОМ
    (не обязательно законченным!) значения данного слота.
    Используется для живой валидации (чтобы НЕ красить кубик красным раньше времени).
    """
    if not rest:
        return True

    prefix = str(slot.get("prefix") or "")
    if prefix:
        if _is_prefix_of_ci(rest, prefix):
            return True
        if not _startswith_ci(rest, prefix):
            return False
        work = rest[len(prefix) :]
        if not work:
            return True
    else:
        work = rest

    s_type = str(slot.get("type") or "enum")
    opts = _slot_opts(slot)

    if s_type == "wildcard_mask":
        pos_defs = _get_wildcard_positions(slot)
        m_len = int(slot.get("mask_length") or len(pos_defs))
        if len(work) > m_len:
            return False
        for i, ch in enumerate(work):
            if i >= len(pos_defs):
                return False
            opts_map = pos_defs[i]["options"]
            if opts_map and ch.upper() not in opts_map:
                return False
        return True

    if s_type == "number_from_desc":
        allowed = [str(a) for a in (slot.get("allowed_numbers") or []) if str(a)]
        if allowed:
            return any(_is_prefix_of_ci(work, num) for num in allowed)
        return any(_is_prefix_of_ci(work, _opt_code(o)) for o in opts if not _is_empty_opt(o))

    if s_type == "compound_pair":
        return bool(re.fullmatch(r"\d+(?:[.,]\d*)?(?:/\d*(?:[.,]\d*)?)?", work))

    if s_type == "numeric_range":
        rng = slot.get("range") or {}
        min_v = _to_float(rng.get("min")) if rng.get("min") is not None else None
        max_v = _to_float(rng.get("max")) if rng.get("max") is not None else None
        if _can_extend_range_digits(work, min_v, max_v):
            return True
        return any(
            not _is_empty_opt(o) and _is_prefix_of_ci(work, _opt_code(o))
            for o in opts if isinstance(o, dict)
        )

    if s_type == "free_number":
        return bool(re.fullmatch(r"\d+(?:\.\d*)?", work))

    if s_type == "free_pattern":
        return bool(re.fullmatch(r"\d+(?:/\d*)?", work)) or bool(
            re.fullmatch(r"[A-Za-z0-9/.\"*]+", work)
        )

    # enum / inline_kv / pattern_enum
    for opt in opts:
        if _is_empty_opt(opt) or not isinstance(opt, dict):
            continue
        okind = str(opt.get("kind") or "")
        raw_code = _opt_code(opt)
        aliases = [str(a) for a in (opt.get("aliases") or []) if a]
        if raw_code and okind not in ("pattern", "range"):
            if _is_prefix_of_ci(work, raw_code):
                return True
            if s_type == "inline_kv" and _is_prefix_of_ci(work, f"({raw_code})"):
                return True
            if raw_code.endswith("*") and _is_prefix_of_ci(work, raw_code[:-1]):
                return True
        for a in aliases:
            if _is_prefix_of_ci(work, a):
                return True
        if opt.get("flex_regex") and raw_code:
            # Например AC220-3.5
            if _is_prefix_of_ci(work, raw_code):
                return True
            if _startswith_ci(work, raw_code):
                tail = work[len(raw_code) :]
                if re.fullmatch(r"-\d*(?:\.\d*)?", tail):
                    return True
        if okind == "range" or isinstance(opt.get("range"), dict):
            rng = opt.get("range") or {}
            min_v = _to_float(rng.get("min")) if rng.get("min") is not None else None
            max_v = _to_float(rng.get("max")) if rng.get("max") is not None else None
            if _can_extend_range_digits(work, min_v, max_v):
                return True
        if okind == "pattern" and raw_code:
            # Умная проверка префикса для шаблонов вида xxC2, xx/xC4, Mxx
            pat_rx = _pattern_code_to_prefix_rx(raw_code)
            if pat_rx and pat_rx.fullmatch(work):
                return True

    return False


_PAT_PREFIX_CACHE: dict[str, re.Pattern[str] | None] = {}


def _pattern_code_to_prefix_rx(code: str) -> re.Pattern[str] | None:
    """Строит грубое регулярное выражение префикса для шаблонов типа xxC2, xx/xC4."""
    if code in _PAT_PREFIX_CACHE:
        return _PAT_PREFIX_CACHE[code]
    # Превращаем 'xx' / 'x' в числовой шаблон, а все литералы оставляем опциональным хвостом
    parts: list[str] = []
    i = 0
    while i < len(code):
        if code[i : i + 3] == "...":
            parts.append(r"\d+(?:\.\d*)?")
            i += 3
        elif code[i : i + 2] == "..":
            parts.append(r"\d+(?:\.\d*)?")
            i += 2
        elif code[i : i + 2].lower() == "xx":
            parts.append(r"\d+(?:\.\d*)?")
            i += 2
        elif code[i].lower() == "x":
            parts.append(r"\d+(?:\.\d*)?")
            i += 1
        else:
            parts.append(re.escape(code[i]))
            i += 1
    # Делаем хвост посимвольно опциональным (prefix match!)
    if not parts:
        _PAT_PREFIX_CACHE[code] = None
        return None
    expr = ""
    for p in reversed(parts):
        expr = f"(?:{p}{expr})?"
    try:
        rx = re.compile(expr, re.I)
    except re.error:
        rx = None
    _PAT_PREFIX_CACHE[code] = rx
    return rx


def _slot_empty_desc(slot: dict[str, Any]) -> str:
    ed = str(slot.get("empty_desc") or "").strip()
    if ed:
        return ed
    for opt in _slot_opts(slot):
        if _is_empty_opt(opt):
            d = _opt_desc(opt).strip()
            if d:
                return d
    return "Пропустить (пусто)"


def _slot_next_hints(slot: dict[str, Any], sep_needed: str, limit: int = 12) -> list[dict[str, Any]]:
    """Генерирует подсказки допустимых значений для следующего шага."""
    hints: list[dict[str, Any]] = []
    s_type = str(slot.get("type") or "enum")
    s_name = str(slot.get("name") or "")
    prefix = _format_sku_display(str(slot.get("prefix") or ""))
    opts = _slot_opts(slot)

    if s_type == "wildcard_mask":
        pos_defs = _get_wildcard_positions(slot)
        sample = "".join(pd["option_list"][0]["char"] for pd in pos_defs if pd["option_list"]).upper()
        hints.append({
            "token": prefix + sample,
            "insert": sep_needed + prefix + sample,
            "sep_needed": sep_needed,
            "label": f"Маска из {slot.get('mask_length', len(pos_defs))} цифр (напр. {sample})",
            "slot_name": s_name,
            "kind": "hint",
        })
        return hints

    if s_type == "number_from_desc":
        unit = f" {slot['unit']}" if slot.get("unit") else ""
        for num in (slot.get("allowed_numbers") or [])[:limit]:
            tok = _format_sku_display(f"{prefix}{num}")
            hints.append({
                "token": tok,
                "insert": f"{sep_needed}{tok}",
                "sep_needed": sep_needed,
                "label": f"{num}{unit}",
                "slot_name": s_name,
                "kind": "value",
            })
        return hints

    if s_type == "numeric_range":
        rng = slot.get("range") or {}
        lo = rng.get("min_str") or (int(rng["min"]) if rng.get("min") is not None else "")
        hi = rng.get("max_str") or (int(rng["max"]) if rng.get("max") is not None else "")
        unit = rng.get("unit") or slot.get("unit") or ""
        hints.append({
            "token": f"{lo}..{hi}",
            "insert": sep_needed,
            "sep_needed": sep_needed,
            "label": f"Число от {lo} до {hi} {unit}".strip(),
            "slot_name": s_name,
            "kind": "hint",
        })
        return hints

    if s_type == "free_number":
        unit = slot.get("unit") or ""
        hints.append({
            "token": "ЧИСЛО",
            "insert": sep_needed,
            "sep_needed": sep_needed,
            "label": f"Введите число {unit}".strip(),
            "slot_name": s_name,
            "kind": "hint",
        })
        return hints

    if s_type == "compound_pair":
        hints.append({
            "token": "6/4",
            "insert": f"{sep_needed}{prefix}6/4",
            "sep_needed": sep_needed,
            "label": "Наружный/внутренний Ø (мм)",
            "slot_name": s_name,
            "kind": "hint",
        })
        return hints

    if s_type == "free_pattern":
        hints.append({
            "token": "1/8",
            "insert": sep_needed,
            "sep_needed": sep_needed,
            "label": str(slot.get("note") or "Размер присоединения"),
            "slot_name": s_name,
            "kind": "hint",
        })
        return hints

    seen: set[str] = set()
    for opt in opts:
        if _is_empty_opt(opt) or not isinstance(opt, dict):
            continue
        code = _opt_code(opt)
        if not code:
            continue
        key = code.upper()
        if key in seen:
            continue
        seen.add(key)
        is_pat = opt.get("kind") in ("pattern", "range")
        tok_disp = _format_sku_display(f"{prefix}{code}") if not is_pat else f"{prefix}{code}".upper()
        hints.append({
            "token": tok_disp,
            "insert": sep_needed if is_pat else f"{sep_needed}{tok_disp}",
            "sep_needed": sep_needed,
            "label": _opt_desc(opt),
            "slot_name": s_name,
            "kind": "hint" if is_pat else "value",
        })
        if len(hints) >= limit:
            break
    return hints


# ============================================================================
# ПОЛНЫЙ ДЕКОДЕР (Backtracking DFS + carried_sep + trailing separator)
# ============================================================================

def _resolve_inline_contexts(tokens: list[dict[str, Any]]) -> list[dict[str, Any]]:
    has_multi = any(isinstance(t.get("contexts"), list) and len(t["contexts"]) > 1 for t in tokens)
    if not has_multi:
        return tokens
    s3 = next((t for t in tokens if t.get("slot_pos") == 3 and t.get("value")), None)
    mode = str(s3["value"]).upper() if s3 else ""
    want = (
        ["линей", "yt-1000l", "1000l", "linear"] if mode == "L"
        else (["ротор", "yt-1000r", "1000r", "rotary"] if mode == "R" else [])
    )
    if not want:
        return tokens
    out: list[dict[str, Any]] = []
    for t in tokens:
        ctxs = t.get("contexts")
        if isinstance(ctxs, list) and len(ctxs) > 1:
            filt = [c for c in ctxs if c.get("context") and any(kw in c["context"].lower() for kw in want)]
            if filt:
                t = dict(t)
                t["desc"] = " / ".join(f"[{c['context']}] {c['desc']}" if c["context"] else c["desc"] for c in filt)
                t["context_resolved"] = mode
        out.append(t)
    return out


def _decode_with_encoder(raw_sku: str, enc: dict[str, Any]) -> dict[str, Any]:
    s_norm = _normalize_sku(raw_sku)
    slots_by_pos = {sl["pos"]: sl for sl in (enc.get("slots") or []) if "pos" in sl}
    segs = _enc_grammar(enc)

    steps = 0
    max_steps = 4500
    best_partial: dict[str, Any] = {
        "seg_idx": -1, "consumed": 0, "acc": [], "rest": s_norm, "expected_sep": "", "expected_slot": None,
    }

    def record_partial(seg_idx: int, rest: str, acc: list[dict[str, Any]], exp_sep: str, exp_slot: dict[str, Any] | None) -> None:
        consumed = len(s_norm) - len(rest)
        if consumed > best_partial["consumed"] or (consumed == best_partial["consumed"] and seg_idx > best_partial["seg_idx"]):
            best_partial["seg_idx"] = seg_idx
            best_partial["consumed"] = consumed
            best_partial["acc"] = list(acc)
            best_partial["rest"] = rest
            best_partial["expected_sep"] = exp_sep
            best_partial["expected_slot"] = exp_slot

    def consume_sep(txt: str, sep: str, allow_optional: bool) -> list[str]:
        if not sep:
            return [txt]
        cands: list[str] = []
        if _startswith_ci(txt, sep):
            cands.append(txt[len(sep) :])
        if allow_optional:
            cands.append(txt)
        return cands

    def dfs(seg_i: int, rest: str, carried_sep: str, acc: list[dict[str, Any]]) -> dict[str, Any] | None:
        nonlocal steps
        steps += 1
        if steps > max_steps:
            return None

        if seg_i == len(segs):
            if rest == "" or (carried_sep and rest.upper() == carried_sep.upper()):
                return {"acc": acc, "trailing_sep_trimmed": rest if rest else ""}
            return None

        seg = segs[seg_i]
        eff_sep = _canon_sep(seg.get("sep_before")) or carried_sep or ""

        if seg.get("kind") == "literal":
            val = str(seg.get("value") or "")
            for r1 in consume_sep(rest, eff_sep, False):
                if _startswith_ci(r1, val):
                    res = dfs(
                        seg_i + 1,
                        r1[len(val) :],
                        "",
                        acc + [{"kind": "literal", "value": val, "sep_before": eff_sep, "grammar_sep": _canon_sep(seg.get("sep_before")), "desc": "Фиксированная константа"}],
                    )
                    if res:
                        return res
            record_partial(seg_i, rest, acc, eff_sep, {"name": f"Константа «{val}»", "type": "literal", "value": val})
            return None

        if seg.get("kind") == "repeating_group":
            rep_slots = [slots_by_pos[p] for p in (seg.get("slots") or []) if p in slots_by_pos]
            if not rep_slots:
                return None
            s5 = rep_slots[0]
            s6 = rep_slots[1] if len(rep_slots) > 1 else None
            s7 = rep_slots[2] if len(rep_slots) > 2 else None

            def dfs_rep(r_cur: str, count: int, rep_acc: list[dict[str, Any]]) -> dict[str, Any] | None:
                nonlocal steps
                steps += 1
                if steps > max_steps:
                    return None
                if count >= 1 and r_cur == "":
                    return dfs(seg_i + 1, "", "", acc + rep_acc)
                sep_cands = consume_sep(r_cur, eff_sep, count >= 1)
                matched_any = False
                for r1 in sep_cands:
                    used_sep = eff_sep if (r1 != r_cur) else ""
                    for m5 in _match_slot_prefix(r1, s5):
                        matched_any = True
                        r2 = r1[len(m5["tok"]) :]
                        it5 = {
                            "kind": "slot", "slot_pos": s5["pos"], "slot_name": s5["name"],
                            "sep_before": eff_sep if count == 0 else used_sep,
                            "grammar_sep": _canon_sep(seg.get("sep_before")) if count == 0 else used_sep,
                            "value": m5["tok"], "prefix_used": m5["prefix_used"], "inner_value": m5["inner_tok"],
                            "desc": m5["desc"], "condition_hint": m5["condition_hint"], "warn": m5["warn"],
                            "rep_index": count + 1,
                        }
                        tails: list[tuple[str, list[dict[str, Any]]]] = [(r2, [])]
                        if s6:
                            for m6 in _match_slot_prefix(r2, s6):
                                r3 = r2[len(m6["tok"]) :]
                                e6 = {
                                    "kind": "slot", "slot_pos": s6["pos"], "slot_name": s6["name"], "sep_before": "", "grammar_sep": "",
                                    "value": m6["tok"], "prefix_used": m6["prefix_used"], "inner_value": m6["inner_tok"],
                                    "desc": m6["desc"], "condition_hint": m6["condition_hint"], "warn": m6["warn"],
                                    "rep_index": count + 1,
                                }
                                tails.append((r3, [e6]))
                                if s7:
                                    for m7 in _match_slot_prefix(r3, s7):
                                        e7 = {
                                            "kind": "slot", "slot_pos": s7["pos"], "slot_name": s7["name"], "sep_before": "", "grammar_sep": "",
                                            "value": m7["tok"], "prefix_used": m7["prefix_used"], "inner_value": m7["inner_tok"],
                                            "desc": m7["desc"], "condition_hint": m7["condition_hint"], "warn": m7["warn"],
                                            "rep_index": count + 1,
                                        }
                                        tails.append((r3[len(m7["tok"]) :], [e6, e7]))
                        if s7:
                            for m7 in _match_slot_prefix(r2, s7):
                                e7 = {
                                    "kind": "slot", "slot_pos": s7["pos"], "slot_name": s7["name"], "sep_before": "", "grammar_sep": "",
                                    "value": m7["tok"], "prefix_used": m7["prefix_used"], "inner_value": m7["inner_tok"],
                                    "desc": m7["desc"], "condition_hint": m7["condition_hint"], "warn": m7["warn"],
                                    "rep_index": count + 1,
                                }
                                tails.append((r2[len(m7["tok"]) :], [e7]))
                        tails.sort(key=lambda t: len(t[0]))
                        for r_next, extra in tails:
                            res = dfs_rep(r_next, count + 1, rep_acc + [it5] + extra)
                            if res:
                                return res
                if not matched_any:
                    record_partial(seg_i, r_cur, acc + rep_acc, eff_sep, s5)
                if count >= 1:
                    return dfs(seg_i + 1, r_cur, "", acc + rep_acc)
                return None

            return dfs_rep(rest, 0, [])

        sl = slots_by_pos.get(seg.get("slot_pos"))
        if not sl:
            return dfs(seg_i + 1, rest, carried_sep, acc)

        matched_here = False
        for r1 in consume_sep(rest, eff_sep, seg_i == 0):
            used_sep = eff_sep if (r1 != rest) else ""
            for m in _match_slot_prefix(r1, sl):
                matched_here = True
                tok_obj = {
                    "kind": "slot", "slot_pos": sl["pos"], "slot_name": sl["name"],
                    "sep_before": used_sep, "grammar_sep": _canon_sep(seg.get("sep_before")), "value": m["tok"],
                    "prefix_used": m["prefix_used"], "inner_value": m["inner_tok"],
                    "desc": m["desc"], "condition_hint": m["condition_hint"],
                    "contexts": m["contexts"], "warn": m["warn"],
                }
                res = dfs(seg_i + 1, r1[len(m["tok"]) :], "", acc + [tok_obj])
                if res:
                    return res

        if not matched_here:
            record_partial(seg_i, rest, acc, eff_sep, sl)

        is_opt = bool(seg.get("optional") or sl.get("optional"))
        if is_opt:
            # 1) Явный пропуск через двойной дефис ("--"): первый '-' оставляет этот слот пустым,
            #    второй '-' остаётся в rest для следующего сегмента (если следующий сегмент тоже на '-')
            next_seg = segs[seg_i + 1] if (seg_i + 1) < len(segs) else None
            next_sep = _canon_sep(next_seg.get("sep_before")) if next_seg else ""
            if eff_sep == "-" and next_seg is not None and next_sep == "-" and _startswith_ci(rest, "--"):
                exp_skip_obj = {
                    "kind": "slot", "slot_pos": sl["pos"], "slot_name": sl["name"],
                    "sep_before": "-", "grammar_sep": _canon_sep(seg.get("sep_before")), "value": "",
                    "desc": _slot_empty_desc(sl), "skipped": True, "explicit_empty": True,
                }
                res = dfs(seg_i + 1, rest[1:], "", acc + [exp_skip_obj])
                if res:
                    return res
                return None

            # 2) Неявный пропуск (пользователь просто сразу ввёл следующий слот, напр. SC-SCA-32x100-C11-I-FAF)
            skip_obj = {
                "kind": "slot", "slot_pos": sl["pos"], "slot_name": sl["name"],
                "sep_before": "", "grammar_sep": _canon_sep(seg.get("sep_before")), "value": "",
                "desc": _slot_empty_desc(sl), "skipped": True, "explicit_empty": False,
            }
            res = dfs(seg_i + 1, rest, eff_sep, acc + [skip_obj])
            if res:
                return res

        return None

    res = dfs(0, s_norm, "", [])
    if not res:
        return {"ok": False, "tokens": [], "best_partial": best_partial, "steps": steps}

    tokens = _resolve_inline_contexts(res["acc"])
    return {
        "ok": True,
        "tokens": tokens,
        "trailing_sep_trimmed": res["trailing_sep_trimmed"],
        "steps": steps,
    }


# ============================================================================
# ПРЕФИКС-ДВИЖОК ДЛЯ ЖИВОГО ВВОДА (suggest + next_hints + can_continue)
# ============================================================================

def _prefix_probe_encoder(s_norm: str, enc: dict[str, Any]) -> dict[str, Any]:
    """
    Проверяет, является ли `s_norm` валидным префиксом кодировщика `enc`.
    Возвращает:
      alive: bool (есть ли валидное продолжение или полное совпадение)
      can_continue: bool (можно ли дописать что-то ЕЩЁ после полного совпадения)
      next_hints: list[dict]
      segments: list[dict] (лучшее сопоставление для линий подсказок над/под кубиками)
      active_slot: dict | None
    """
    slots_by_pos = {sl["pos"]: sl for sl in (enc.get("slots") or []) if "pos" in sl}
    segs = _enc_grammar(enc)

    steps = 0
    max_steps = 1200
    alive = False
    can_continue = False
    can_extend_current = False
    expected_seps: set[str] = set()
    collected_hints: list[dict[str, Any]] = []
    seen_hints: set[str] = set()
    collected_groups: list[dict[str, Any]] = []
    groups_by_key: dict[str, dict[str, Any]] = {}
    best_acc: list[dict[str, Any]] = []
    best_consumed = -1
    active_slot_out: dict[str, Any] | None = None
    best_groups_consumed = -1
    best_groups_sig: int = 0  # higher = more specific/deeper

    def add_hints(hints: list[dict[str, Any]]) -> None:
        for h in hints:
            k = f"{h['token'].upper()}|{h['slot_name']}"
            if k not in seen_hints:
                seen_hints.add(k)
                collected_hints.append(h)

    def add_hint_group(grp: dict[str, Any]) -> None:
        gk = f"{grp.get('skip_count', 0)}|{grp.get('optional', False)}|{grp.get('slot_name', '')}"
        existing = groups_by_key.get(gk)
        if existing is None:
            grp_copy = {
                **grp,
                "hints": list(grp.get("hints") or []),
                "_seen": {f"{h.get('kind','')}|{str(h.get('token','')).upper()}|{h.get('insert','')}" for h in (grp.get("hints") or [])},
            }
            groups_by_key[gk] = grp_copy
            collected_groups.append(grp_copy)
        else:
            for h in grp.get("hints") or []:
                hk = f"{h.get('kind','')}|{str(h.get('token','')).upper()}|{h.get('insert','')}"
                if hk not in existing["_seen"] and len(existing["hints"]) < 14:
                    existing["_seen"].add(hk)
                    existing["hints"].append(h)

    def update_best(acc: list[dict[str, Any]], consumed: int, act_slot: dict[str, Any] | None = None) -> None:
        nonlocal best_acc, best_consumed, active_slot_out
        if consumed > best_consumed:
            best_consumed = consumed
            best_acc = list(acc)
            active_slot_out = act_slot
        elif consumed == best_consumed:
            # Предпочитаем ветку с большим числом явно пропущенных слотов (SC-SCA-32x100-- -> #6, а не #5)
            cur_exp = sum(1 for x in acc if x.get("explicit_empty"))
            best_exp = sum(1 for x in best_acc if x.get("explicit_empty"))
            if cur_exp > best_exp:
                best_acc = list(acc)
                active_slot_out = act_slot

    def has_more_required_or_optional(seg_i: int) -> bool:
        for j in range(seg_i, len(segs)):
            sg = segs[j]
            if sg.get("kind") == "literal":
                return True
            if sg.get("kind") == "repeating_group":
                return True
            sl = slots_by_pos.get(sg.get("slot_pos"))
            if sl:
                # Есть ли непустые варианты?
                if sl.get("type") in ("numeric_range", "free_number", "free_pattern", "compound_pair", "wildcard_mask", "number_from_desc"):
                    return True
                if any(not _is_empty_opt(o) for o in _slot_opts(sl)):
                    return True
        return False

    def collect_possible_continuations_after(seg_i: int, carried_sep: str, need_hints: bool, first_sep_already_typed: bool = False) -> bool:
        """
        Проверяет, есть ли что ещё ввести с позиции seg_i при rest == '' (или rest == eff_sep).
        Собирает подсказки по всем подряд опциональным слотам вплоть до ПЕРВОГО обязательного слота
        и формирует структурированные группы `collected_groups` (с вариантом «пусто»).
        """
        found_any = False
        skip_prefix = ""  # дефисы, которые нужно добавить, чтобы пропустить предыдущие опц. слоты
        skip_count = 0
        c_sep = carried_sep

        for j in range(seg_i, len(segs)):
            sg = segs[j]
            raw_seg_sep = _canon_sep(sg.get("sep_before"))
            eff_sep = raw_seg_sep or c_sep or ""

            if sg.get("kind") == "literal":
                val = str(sg.get("value") or "")
                tok_disp = _format_sku_display(val)
                found_any = True
                if skip_count == 0 and not first_sep_already_typed:
                    expected_seps.add(eff_sep)
                if need_hints:
                    ins = (skip_prefix + tok_disp) if (j == seg_i and first_sep_already_typed) else (skip_prefix + eff_sep + tok_disp)
                    h_list = [{
                        "token": tok_disp,
                        "insert": ins,
                        "sep_needed": "" if (j == seg_i and first_sep_already_typed) else eff_sep,
                        "label": "Обязательная константа",
                        "slot_name": "Константа",
                        "kind": "value",
                        "preserve_leading_sep": bool(skip_prefix),
                    }]
                    add_hints(h_list)
                    add_hint_group({
                        "slot_pos": None,
                        "slot_name": "Константа",
                        "optional": False,
                        "skip_count": skip_count,
                        "hints": h_list,
                    })
                break

            if sg.get("kind") == "repeating_group":
                rep_slots = [slots_by_pos[p] for p in (sg.get("slots") or []) if p in slots_by_pos]
                if rep_slots:
                    found_any = True
                    if skip_count == 0 and not first_sep_already_typed:
                        expected_seps.add(eff_sep)
                    if need_hints:
                        local_sep = "" if (j == seg_i and first_sep_already_typed) else eff_sep
                        raw_hs = _slot_next_hints(rep_slots[0], local_sep, limit=8)
                        hs = []
                        for h in raw_hs:
                            hs.append({**h, "insert": skip_prefix + h.get("insert", ""), "preserve_leading_sep": bool(skip_prefix)})
                        add_hints(hs)
                        add_hint_group({
                            "slot_pos": rep_slots[0].get("pos"),
                            "slot_name": str(rep_slots[0].get("name") or ""),
                            "optional": False,
                            "skip_count": skip_count,
                            "hints": hs,
                        })
                break

            sl = slots_by_pos.get(sg.get("slot_pos"))
            if not sl:
                continue

            is_opt = bool(sg.get("optional") or sl.get("optional"))
            # Следующий сегмент нужен, чтобы понять, нужно ли добавлять '-' при явном пропуске (напр. SC vs AV/N/конец схемы)
            next_sg = segs[j + 1] if (j + 1) < len(segs) else None
            next_sg_sep = _canon_sep(next_sg.get("sep_before")) if next_sg else ""

            if j == seg_i and first_sep_already_typed:
                val_sep = ""
            else:
                val_sep = eff_sep
                if skip_count == 0:
                    expected_seps.add(eff_sep)

            # Какой префикс нужен для значений этого слота?
            # Если мы уже пропустили предыдущие опциональные слоты:
            # - когда first_sep_already_typed=True и skip_prefix='-', val_sep='-' -> insert = skip_prefix + value (ровно skip_prefix, БЕЗ дублирования!)
            # - когда first_sep_already_typed=False, skip_prefix='--' -> insert = skip_prefix + value (ровно skip_prefix!)
            if skip_count == 0:
                val_insert_prefix = val_sep
            elif skip_prefix:
                val_insert_prefix = skip_prefix
            else:
                val_insert_prefix = eff_sep

            hs_raw = _slot_next_hints(sl, "", limit=10)
            group_hints: list[dict[str, Any]] = []

            if is_opt:
                ed = _slot_empty_desc(sl)
                if next_sg is None:
                    # Последний опциональный слот в схеме: клик по «пусто» сразу завершает и фиксирует артикул
                    empty_insert = ""
                    empty_kind = "empty_finalize"
                elif next_sg_sep == "-" and eff_sep == "-":
                    # После этого слота тоже идёт '-', поэтому для явного пустого кубика добавляем один '-' сверх уже открывающего
                    if j == seg_i and first_sep_already_typed:
                        empty_insert = "-"
                    else:
                        empty_insert = (skip_prefix or eff_sep) + "-"
                    empty_kind = "empty"
                else:
                    # Следующий слот приклеивается без '-' (как AV, N, AF) или сам слот без '-' -> не вставляем лишний '--'
                    empty_insert = skip_prefix if skip_count > 0 else (val_sep if val_sep else "")
                    empty_kind = "empty"

                group_hints.append({
                    "token": "ПУСТО",
                    "insert": empty_insert,
                    "sep_needed": "",
                    "label": ed,
                    "slot_name": str(sl.get("name") or ""),
                    "kind": empty_kind,
                    "preserve_leading_sep": True,
                    "skip_count": skip_count,
                })

            for h in hs_raw:
                is_val_insert = h.get("kind") == "value" or (h.get("insert") and h.get("kind") != "hint")
                # Для hint-элементов (числовые диапазоны, паттерны xxC2) insert = только разделители (чтобы пользователь сам дописал значение)
                h_ins = (val_insert_prefix + str(h.get("token") or "")) if (is_val_insert and h.get("kind") not in ("hint",)) else val_insert_prefix
                if h.get("kind") == "hint" and h.get("token") in ("6/4",) or str(h.get("label") or "").startswith("Маска из"):
                    h_ins = val_insert_prefix + str(h.get("token") or "")
                group_hints.append({
                    "token": h.get("token"),
                    "insert": h_ins,
                    "sep_needed": "" if (j == seg_i and first_sep_already_typed) else (eff_sep if skip_count == 0 else ""),
                    "label": h.get("label"),
                    "slot_name": str(sl.get("name") or ""),
                    "kind": h.get("kind"),
                    "preserve_leading_sep": bool(skip_count > 0 or (is_opt and eff_sep == "-")),
                    "skip_count": skip_count,
                })

            if group_hints:
                found_any = True
                if need_hints:
                    add_hints(group_hints)
                    add_hint_group({
                        "slot_pos": sl.get("pos"),
                        "slot_name": str(sl.get("name") or ""),
                        "optional": is_opt,
                        "empty_desc": _slot_empty_desc(sl) if is_opt else "",
                        "skip_count": skip_count,
                        "hints": group_hints,
                    })

            if not is_opt:
                break

            # Переходим к следующему слоту после пропуска текущего опционального:
            if next_sg_sep == "-" and eff_sep == "-":
                if j == seg_i and first_sep_already_typed:
                    skip_prefix = "-"
                else:
                    skip_prefix = (skip_prefix or eff_sep) + "-"
            else:
                if skip_count == 0 and not first_sep_already_typed:
                    skip_prefix = eff_sep
            skip_count += 1
            c_sep = eff_sep

        return found_any

    def dfs(seg_i: int, rest: str, carried_sep: str, acc: list[dict[str, Any]]) -> None:
        nonlocal steps, alive, can_continue, can_extend_current
        steps += 1
        if steps > max_steps:
            return

        if seg_i == len(segs):
            if rest == "" or (carried_sep and rest.upper() == carried_sep.upper()):
                alive = True
                update_best(acc, len(s_norm), None)
            return

        seg = segs[seg_i]
        eff_sep = _canon_sep(seg.get("sep_before")) or carried_sep or ""

        if rest == "":
            # Мы дошли до конца введённого текста! Значит s_norm — валидный префикс.
            alive = True
            next_sl = None
            if seg.get("kind") == "slot":
                next_sl = slots_by_pos.get(seg.get("slot_pos"))
            elif seg.get("kind") == "repeating_group":
                rps = [slots_by_pos[p] for p in (seg.get("slots") or []) if p in slots_by_pos]
                next_sl = rps[0] if rps else None
            update_best(acc, len(s_norm), next_sl)
            if collect_possible_continuations_after(seg_i, carried_sep, need_hints=True):
                can_continue = True
            return

        # Литерал
        if seg.get("kind") == "literal":
            val = str(seg.get("value") or "")
            if eff_sep and _is_prefix_of_ci(rest, eff_sep):
                alive = True
                update_best(acc, len(s_norm), {"name": f"Константа {val}", "type": "literal"})
                add_hints([{
                    "token": val, "insert": f"{eff_sep[len(rest):]}{val}",
                    "label": "Константа", "slot_name": "Константа", "kind": "value",
                }])
                can_continue = True
                return
            if not eff_sep or _startswith_ci(rest, eff_sep):
                r1 = rest[len(eff_sep) :] if eff_sep else rest
                if _startswith_ci(r1, val):
                    dfs(
                        seg_i + 1, r1[len(val) :], "",
                        acc + [{"text": val, "sep_before": eff_sep, "kind": "literal", "slot_pos": None, "slot_name": "Константа", "desc": "Фиксированная константа", "status": "ok"}],
                    )
                elif _is_prefix_of_ci(r1, val):
                    alive = True
                    can_continue = True
                    can_extend_current = True
                    update_best(
                        acc + [{"text": r1, "sep_before": eff_sep, "kind": "literal", "slot_pos": None, "slot_name": "Константа", "desc": f"Ожидается {val}", "status": "partial"}],
                        len(s_norm), {"name": f"Константа {val}", "type": "literal"},
                    )
                    add_hints([{"token": val, "insert": val[len(r1):], "label": "Докончить константу", "slot_name": "Константа", "kind": "value"}])
            return

        # Повторяемая группа
        if seg.get("kind") == "repeating_group":
            rep_slots = [slots_by_pos[p] for p in (seg.get("slots") or []) if p in slots_by_pos]
            if not rep_slots:
                return
            s5 = rep_slots[0]
            s6 = rep_slots[1] if len(rep_slots) > 1 else None
            s7 = rep_slots[2] if len(rep_slots) > 2 else None

            def dfs_rep(r_cur: str, count: int, rep_acc: list[dict[str, Any]]) -> None:
                nonlocal steps, alive, can_continue, can_extend_current
                steps += 1
                if steps > max_steps:
                    return
                if r_cur == "":
                    alive = True
                    can_continue = True  # Можно добавить ещё модуль/опцию
                    can_extend_current = True
                    update_best(acc + rep_acc, len(s_norm), s5)
                    add_hints(_slot_next_hints(s5, "" if count > 0 else eff_sep, limit=8))
                    if count >= 1 and s6:
                        add_hints(_slot_next_hints(s6, "", limit=4))
                    return
                if count == 0 and eff_sep and _is_prefix_of_ci(r_cur, eff_sep):
                    alive = True
                    can_continue = True
                    update_best(acc + rep_acc, len(s_norm), s5)
                    add_hints(_slot_next_hints(s5, "", limit=8))
                    return
                sep_cands = []
                if not eff_sep or _startswith_ci(r_cur, eff_sep):
                    sep_cands.append((r_cur[len(eff_sep) :] if eff_sep else r_cur, eff_sep))
                if count >= 1:
                    sep_cands.append((r_cur, ""))

                for r1, used_sep in sep_cands:
                    if not r1:
                        alive = True
                        can_continue = True
                        update_best(acc + rep_acc, len(s_norm), s5)
                        add_hints(_slot_next_hints(s5, "", limit=8))
                        continue
                    matches = _match_slot_prefix(r1, s5)
                    if not matches:
                        if _slot_can_accept_partial(r1, s5):
                            alive = True
                            can_continue = True
                            can_extend_current = True
                            update_best(
                                acc + rep_acc + [{"text": r1, "sep_before": used_sep, "kind": "slot", "slot_pos": s5["pos"], "slot_name": s5["name"], "desc": f"Ввод: {s5['name']}", "status": "partial"}],
                                len(s_norm), s5,
                            )
                            for opt in _slot_opts(s5)[:8]:
                                if not _is_empty_opt(opt) and _is_prefix_of_ci(r1, _opt_code(opt)):
                                    add_hints([{"token": _opt_code(opt), "insert": _opt_code(opt)[len(r1):], "label": _opt_desc(opt), "slot_name": s5["name"], "kind": "value"}])
                        continue
                    for m5 in matches:
                        r2 = r1[len(m5["tok"]) :]
                        e5 = {"text": m5["tok"], "sep_before": used_sep, "kind": "slot", "slot_pos": s5["pos"], "slot_name": s5["name"], "desc": m5["desc"], "status": "ok"}
                        if not r2:
                            alive = True
                            can_continue = True
                            update_best(acc + rep_acc + [e5], len(s_norm), s6 or s5)
                            if s6:
                                add_hints(_slot_next_hints(s6, "", limit=6))
                            add_hints(_slot_next_hints(s5, "", limit=4))
                            continue
                        # Пробуем s6/s7 и переход к следующему модулю
                        tails: list[tuple[str, list[dict[str, Any]]]] = [(r2, [])]
                        if s6:
                            for m6 in _match_slot_prefix(r2, s6):
                                r3 = r2[len(m6["tok"]) :]
                                e6 = {"text": m6["tok"], "sep_before": "", "kind": "slot", "slot_pos": s6["pos"], "slot_name": s6["name"], "desc": m6["desc"], "status": "ok"}
                                tails.append((r3, [e6]))
                                if s7:
                                    for m7 in _match_slot_prefix(r3, s7):
                                        e7 = {"text": m7["tok"], "sep_before": "", "kind": "slot", "slot_pos": s7["pos"], "slot_name": s7["name"], "desc": m7["desc"], "status": "ok"}
                                        tails.append((r3[len(m7["tok"]) :], [e6, e7]))
                                    if r3 and _slot_can_accept_partial(r3, s7):
                                        alive = True; can_continue = True
                                        update_best(acc + rep_acc + [e5, e6, {"text": r3, "sep_before": "", "kind": "slot", "slot_pos": s7["pos"], "slot_name": s7["name"], "desc": f"Ввод: {s7['name']}", "status": "partial"}], len(s_norm), s7)
                            if _slot_can_accept_partial(r2, s6):
                                alive = True; can_continue = True
                                update_best(acc + rep_acc + [e5, {"text": r2, "sep_before": "", "kind": "slot", "slot_pos": s6["pos"], "slot_name": s6["name"], "desc": f"Ввод: {s6['name']}", "status": "partial"}], len(s_norm), s6)
                        if s7:
                            for m7 in _match_slot_prefix(r2, s7):
                                e7 = {"text": m7["tok"], "sep_before": "", "kind": "slot", "slot_pos": s7["pos"], "slot_name": s7["name"], "desc": m7["desc"], "status": "ok"}
                                tails.append((r2[len(m7["tok"]) :], [e7]))
                            if _slot_can_accept_partial(r2, s7):
                                alive = True; can_continue = True
                                update_best(acc + rep_acc + [e5, {"text": r2, "sep_before": "", "kind": "slot", "slot_pos": s7["pos"], "slot_name": s7["name"], "desc": f"Ввод: {s7['name']}", "status": "partial"}], len(s_norm), s7)
                        for r_next, extra in tails:
                            dfs_rep(r_next, count + 1, rep_acc + [e5] + extra)

            dfs_rep(rest, 0, [])
            return

        # Обычный слот
        sl = slots_by_pos.get(seg.get("slot_pos"))
        if not sl:
            dfs(seg_i + 1, rest, carried_sep, acc)
            return

        # Если пользователь ввёл только разделитель (напр. "SV-", "25x", "SC-SCA-32x100-", "SC-SCA-32x100--") -> ожидаем значение этого слота (+ каскад если он опциональный!)
        if eff_sep and rest.upper() == eff_sep.upper():
            alive = True
            can_continue = True
            update_best(acc, len(s_norm), sl)
            collect_possible_continuations_after(seg_i, carried_sep, need_hints=True, first_sep_already_typed=True)
            return

        is_opt = bool(seg.get("optional") or sl.get("optional"))
        next_seg = segs[seg_i + 1] if (seg_i + 1) < len(segs) else None
        next_seg_sep = _canon_sep(next_seg.get("sep_before")) if next_seg else ""
        if is_opt and eff_sep == "-" and next_seg is not None and next_seg_sep == "-" and _startswith_ci(rest, "--"):
            # Явный пропуск опционального слота двойным дефисом: первый '-' закрывает sl как пустой,
            # второй '-' остаётся в rest для следующего сегмента (не даём неявному пропуску перескочить дальше!)
            exp_skip = {
                "text": "", "sep_before": "-", "kind": "slot",
                "slot_pos": sl["pos"], "slot_name": sl["name"],
                "desc": _slot_empty_desc(sl), "status": "skipped", "explicit_empty": True,
            }
            dfs(seg_i + 1, rest[1:], "", acc + [exp_skip])
            return

        sep_cands: list[tuple[str, str]] = []
        if not eff_sep or _startswith_ci(rest, eff_sep):
            sep_cands.append((rest[len(eff_sep) :] if eff_sep else rest, eff_sep))
        elif seg_i == 0:
            sep_cands.append((rest, ""))

        for r1, used_sep in sep_cands:
            matches = _match_slot_prefix(r1, sl)
            exact_consumed_all = False
            for m in matches:
                r2 = r1[len(m["tok"]) :]
                if r2 == "":
                    exact_consumed_all = True
                e_tok = {
                    "text": m["tok"], "sep_before": used_sep, "kind": "slot",
                    "slot_pos": sl["pos"], "slot_name": sl["name"],
                    "desc": m["desc"], "status": "ok",
                }
                # Если этот токен можно ЕЩЁ удлинить (напр., число '5' -> '50', или 'AC220' -> 'AC220-3.5')
                if r2 == "" and _can_token_extend_inside_slot(m["tok"], sl):
                    can_continue = True
                    can_extend_current = True
                    _add_extension_hints(m["tok"], sl, add_hints)
                dfs(seg_i + 1, r2, "", acc + [e_tok])

            # Частичный ввод внутри текущего слота (например "SV-A" -> "AC2", или "5" для "50..600")
            if r1 and not exact_consumed_all and _slot_can_accept_partial(r1, sl):
                alive = True
                can_continue = True
                can_extend_current = True
                # Если ещё не было полного матча, фиксируем частичный
                update_best(
                    acc + [{
                        "text": r1, "sep_before": used_sep, "kind": "slot",
                        "slot_pos": sl["pos"], "slot_name": sl["name"],
                        "desc": f"Ввод: {sl['name']}", "status": "partial",
                    }],
                    len(s_norm), sl,
                )
                prefix = str(sl.get("prefix") or "")
                work = r1[len(prefix):] if (prefix and _startswith_ci(r1, prefix)) else r1
                for opt in _slot_opts(sl):
                    if _is_empty_opt(opt) or not isinstance(opt, dict):
                        continue
                    code = _opt_code(opt)
                    if code and _is_prefix_of_ci(work, code) and code.upper() != work.upper():
                        add_hints([{
                            "token": _format_sku_display(f"{prefix}{code}"),
                            "insert": "" if opt.get("kind") in ("pattern", "range") else _format_sku_display(code[len(work):]),
                            "sep_needed": "",
                            "label": _opt_desc(opt),
                            "slot_name": sl["name"],
                            "kind": "hint" if opt.get("kind") in ("pattern", "range") else "value",
                        }])
                if sl.get("type") == "number_from_desc":
                    for num in (sl.get("allowed_numbers") or []):
                        if _is_prefix_of_ci(work, str(num)) and str(num) != work:
                            add_hints([{
                                "token": f"{prefix}{num}", "insert": str(num)[len(work):],
                                "label": f"{num} {sl.get('unit') or ''}".strip(),
                                "slot_name": sl["name"], "kind": "value",
                            }])
                if sl.get("type") == "wildcard_mask":
                    pos_defs = _get_wildcard_positions(sl)
                    if len(work) < len(pos_defs):
                        pd = pos_defs[len(work)]
                        for o in pd["option_list"]:
                            add_hints([{
                                "token": o["char"], "insert": o["char"],
                                "label": o["desc"], "slot_name": f"{sl['name']} ({len(work)+1}-я цифра)",
                                "kind": "value",
                            }])

        # Неявный пропуск опционального слота (carried_sep переходит дальше!)
        # Если в rest "--" на обязательном/следующем дефисном слоте, явный пропуск уже обработан выше.
        if is_opt and not (eff_sep == "-" and _startswith_ci(rest, "--")):
            dfs(seg_i + 1, rest, eff_sep, acc)

    dfs(0, s_norm, "", [])
    clean_groups = [
        {k: v for k, v in g.items() if k != "_seen"}
        for g in collected_groups
    ]
    return {
        "alive": alive,
        "can_continue": can_continue,
        "can_extend_current": can_extend_current,
        "expected_seps": expected_seps,
        "segments": best_acc,
        "active_slot": active_slot_out,
        "hints": collected_hints[:14],
        "hint_groups": clean_groups[:5],
    }


def _can_token_extend_inside_slot(tok: str, slot: dict[str, Any]) -> bool:
    """True, если токен, который уже сматчил слот, можно продолжить внутри этого же слота."""
    prefix = str(slot.get("prefix") or "")
    work = tok[len(prefix):] if (prefix and _startswith_ci(tok, prefix)) else tok
    s_type = str(slot.get("type") or "enum")

    if s_type == "free_number":
        return True
    if s_type == "free_pattern":
        return True
    if s_type == "compound_pair":
        return True
    if s_type == "numeric_range":
        has_star_flag = "*" in str(slot.get("name") or "") or any(
            "*" in str(o.get("code") or "") for o in _slot_opts(slot) if isinstance(o, dict)
        )
        if has_star_flag and not work.endswith("*"):
            return True
        rng = slot.get("range") or {}
        max_v = _to_float(rng.get("max")) if rng.get("max") is not None else None
        if max_v is None:
            return True
        if "." in work or "," in work:
            return False
        v = _to_float(work)
        return v is not None and (v * 10) <= max_v
    if s_type == "number_from_desc":
        return any(str(a).upper().startswith(work.upper()) and len(str(a)) > len(work) for a in (slot.get("allowed_numbers") or []))

    for opt in _slot_opts(slot):
        if _is_empty_opt(opt) or not isinstance(opt, dict):
            continue
        code = _opt_code(opt)
        if code and opt.get("kind") not in ("pattern", "range") and _is_prefix_of_ci(work, code) and len(code) > len(work):
            return True
        for a in (opt.get("aliases") or []):
            if a and _is_prefix_of_ci(work, str(a)) and len(str(a)) > len(work):
                return True
        if opt.get("flex_regex") and code and _startswith_ci(work, code):
            # У AC220 может быть длина провода: AC220-3 -> AC220-3.5
            if len(work) == len(code):
                return True
            tail = work[len(code):]
            if tail.startswith("-") and "." not in tail:
                return True
        if opt.get("kind") == "pattern" and opt.get("regex"):
            # Шаблон может продолжаться (напр. AC220-3 -> AC220-3.5), пока не введена дробь
            pre = _prefix_regex(opt["regex"])
            if pre and pre.match(work) and "." not in work and len(work) <= len(code) + 2:
                return True
        if opt.get("kind") == "range" or isinstance(opt.get("range"), dict):
            rng = opt.get("range") or {}
            max_v = _to_float(rng.get("max")) if rng.get("max") is not None else None
            v = _to_float(work)
            if v is not None and (max_v is None or (v * 10) <= max_v):
                return True
    return False


def _add_extension_hints(tok: str, slot: dict[str, Any], add_fn: Any) -> None:
    prefix = str(slot.get("prefix") or "")
    work = tok[len(prefix):] if (prefix and _startswith_ci(tok, prefix)) else tok
    for opt in _slot_opts(slot):
        if _is_empty_opt(opt) or not isinstance(opt, dict):
            continue
        code = _opt_code(opt)
        if code and opt.get("kind") not in ("pattern", "range") and _is_prefix_of_ci(work, code) and len(code) > len(work):
            add_fn([{
                "token": _format_sku_display(f"{prefix}{code}"), "insert": _format_sku_display(code[len(work):]), "sep_needed": "",
                "label": _opt_desc(opt), "slot_name": str(slot.get("name") or ""), "kind": "value",
            }])
        if opt.get("flex_regex") and code and work.upper() == code.upper():
            add_fn([{
                "token": f"{_format_sku_display(code)}-ДЛИНА", "insert": "-", "sep_needed": "-",
                "label": "Необязательная длина провода (напр. -3.5)",
                "slot_name": str(slot.get("name") or ""), "kind": "hint",
            }])


# ============================================================================
# СБОРКА АЛЬТЕРНАТИВ («ЧТО МОЖНО КОРРЕКТНО ПОМЕНЯТЬ»)
# ============================================================================

def _build_slot_alternatives(token: dict[str, Any], slot: dict[str, Any] | None) -> dict[str, Any] | None:
    if not slot:
        return None
    s_type = str(slot.get("type") or "enum")
    prefix = str(slot.get("prefix") or "")
    current = str(token.get("value") or "")
    inner_cur = str(token.get("inner_value") or (current[len(prefix):] if prefix and _startswith_ci(current, prefix) else current))
    is_optional = bool(slot.get("optional"))
    ctx_filter = str(token.get("context_resolved") or "").upper()

    if s_type == "wildcard_mask":
        pos_defs = _get_wildcard_positions(slot)
        out_pos = []
        for i, pd in enumerate(pos_defs):
            cur_ch = (inner_cur[pd["char_index"]] if pd["char_index"] < len(inner_cur) else "").upper()
            out_pos.append({
                "index": i,
                "name": pd["name"],
                "current": cur_ch,
                "options": [
                    {"char": o["char"], "desc": o["desc"], "is_current": o["char"] == cur_ch}
                    for o in pd["option_list"]
                ],
            })
        return {
            "kind": "wildcard_mask",
            "prefix": prefix,
            "current": inner_cur,
            "positions": out_pos,
        }

    if s_type == "compound_pair":
        m = re.match(r"^(\d+(?:[.,]\d+)?)/(\d+(?:[.,]\d+)?)$", inner_cur)
        rng = slot.get("range") or {}
        return {
            "kind": "compound_pair",
            "prefix": prefix,
            "min": rng.get("min"),
            "max": rng.get("max"),
            "unit": rng.get("unit") or slot.get("unit") or "мм",
            "current_outer": m.group(1) if m else "",
            "current_inner": m.group(2) if m else "",
        }

    if s_type == "number_from_desc":
        unit = str(slot.get("unit") or "")
        items = []
        for num in slot.get("allowed_numbers") or []:
            snum = str(num)
            ins = _format_sku_display(f"{prefix}{snum}")
            items.append({
                "code": ins,
                "insert_value": ins,
                "desc": f"{snum} {unit}".strip(),
                "is_current": ins.upper() == current.upper(),
                "is_empty": False,
                "condition_hint": "",
            })
        return {"kind": "choices", "optional": is_optional, "items": items}

    if s_type in ("numeric_range", "free_number"):
        rng = slot.get("range") or {}
        return {
            "kind": "number",
            "prefix": prefix,
            "optional": is_optional,
            "min": rng.get("min"),
            "max": rng.get("max"),
            "is_float": bool(rng.get("is_float") or s_type == "free_number"),
            "unit": str(rng.get("unit") or slot.get("unit") or ""),
            "note": str(slot.get("note") or ""),
            "current": inner_cur,
        }

    if s_type == "free_pattern":
        return {
            "kind": "text",
            "prefix": prefix,
            "optional": is_optional,
            "note": str(slot.get("note") or ""),
            "current": inner_cur,
        }

    # enum / inline_kv / pattern_enum
    choices: list[dict[str, Any]] = []
    patterns: list[dict[str, Any]] = []
    ranges: list[dict[str, Any]] = []
    seen_codes: set[str] = set()

    if is_optional:
        choices.append({
            "code": "—",
            "insert_value": "",
            "desc": str(slot.get("empty_desc") or "Пропустить (пусто)"),
            "is_current": bool(token.get("skipped")),
            "is_empty": True,
            "condition_hint": "",
        })

    want_kw = (
        ["линей", "yt-1000l", "1000l", "linear"] if ctx_filter == "L"
        else (["ротор", "yt-1000r", "1000r", "rotary"] if ctx_filter == "R" else [])
    )

    for opt in _slot_opts(slot):
        if _is_empty_opt(opt) or not isinstance(opt, dict):
            continue
        if want_kw and opt.get("context"):
            if not any(kw in str(opt["context"]).lower() for kw in want_kw):
                continue
        okind = str(opt.get("kind") or "")
        raw_code = _opt_code(opt)
        desc = _opt_desc(opt)
        cond = str(opt.get("condition_hint") or "")
        if opt.get("context") and not want_kw:
            desc = f"[{opt['context']}] {desc}"

        if okind == "range" or isinstance(opt.get("range"), dict):
            rng = opt.get("range") or {}
            ranges.append({
                "label": raw_code,
                "desc": desc,
                "min": rng.get("min"),
                "max": rng.get("max"),
                "zero_pad": int(opt.get("zero_pad") or 0),
                "condition_hint": cond,
            })
            continue
        if okind == "pattern":
            patterns.append({"template": raw_code, "desc": desc, "condition_hint": cond})
            continue
        if not raw_code:
            continue
        clean_code = raw_code[:-1] if raw_code.endswith("*") and len(raw_code) > 1 else raw_code
        ins = _format_sku_display(f"{prefix}{clean_code}")
        dk = f"{ins.upper()}|{cond}"
        if dk in seen_codes:
            continue
        seen_codes.add(dk)
        cur_unwrapped = current[1:-1] if (current.startswith("(") and current.endswith(")")) else current
        is_cur = (
            ins.upper() in (current.upper(), cur_unwrapped.upper())
            or (bool(opt.get("flex_regex")) and _startswith_ci(current, ins) and (len(current) == len(ins) or current[len(ins):len(ins)+1] == "-"))
        )
        choices.append({
            "code": ins,
            "insert_value": ins,
            "desc": desc,
            "is_current": is_cur,
            "is_empty": False,
            "condition_hint": cond,
        })

    return {
        "kind": "choices",
        "optional": is_optional,
        "prefix": prefix,
        "items": choices,
        "patterns": patterns,
        "ranges": ranges,
    }


# ============================================================================
# ПОИСК СООТВЕТСТВУЮЩЕГО PDF В БД КАТАЛОГА
# ============================================================================

def _find_catalog_pdf(source_pdf: str | None, section: str | None, series: str | None) -> dict[str, Any] | None:
    if not source_pdf and not series:
        return None
    try:
        conn = get_db()
    except Exception:
        return None
    try:
        cur = conn.cursor()
        if source_pdf:
            row = cur.execute(
                "SELECT id, section, series, download_name FROM catalog_pdfs WHERE download_name = ? OR filename = ? LIMIT 1",
                (source_pdf, source_pdf),
            ).fetchone()
            if row:
                return {"id": row["id"], "title": f"Серия {row['series']}", "section": row["section"]}
        if section and series:
            row = cur.execute(
                "SELECT id, section, series FROM catalog_pdfs WHERE section_norm = ? AND series_norm = ? LIMIT 1",
                (section.strip().upper(), series.strip().upper()),
            ).fetchone()
            if row:
                return {"id": row["id"], "title": f"Серия {row['series']}", "section": row["section"]}
        if series:
            row = cur.execute(
                "SELECT id, section, series FROM catalog_pdfs WHERE series_norm = ? LIMIT 1",
                (series.strip().upper(),),
            ).fetchone()
            if row:
                return {"id": row["id"], "title": f"Серия {row['series']}", "section": row["section"]}
        return None
    except Exception:
        return None
    finally:
        conn.close()


def _clean_footnotes(raw: Any) -> list[str]:
    if not raw or not isinstance(raw, list):
        return []
    out: list[str] = []
    for f in raw:
        if isinstance(f, str) and f.strip():
            out.append(f.strip())
        elif isinstance(f, dict):
            txt = str(f.get("text") or "").strip()
            if txt:
                out.append(txt)
    return out


# ============================================================================
# СЕРВЕРНЫЙ ПОИСК (lookup + encoders + safe serialization)
# ============================================================================

def _search_lookups(raw_sku: str) -> list[dict[str, Any]]:
    key = _make_search_key(raw_sku)
    if not key:
        return []
    hits: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in _cache["lookup_entries_flat"]:
        if item["key"] != key:
            continue
        tbl = item["table"]
        entry = item["entry"]
        role = item["role"]
        dk = f"{tbl.get('id')}|{role}|{item['display']}"
        if dk in seen:
            continue
        seen.add(dk)
        hits.append({"table": tbl, "entry": entry, "role": role})
    return hits


def _serialize_lookup_hit(hit: dict[str, Any]) -> dict[str, Any]:
    tbl = hit["table"]
    entry = hit["entry"]
    role = hit["role"]
    is_spare = role == "spare"
    main_sku = entry.get("spare_sku") if is_spare else (entry.get("sku") or entry.get("model_sku"))
    related_sku = entry.get("model_sku") if is_spare else entry.get("spare_sku")
    pdf_info = _find_catalog_pdf(tbl.get("source_pdf"), tbl.get("section"), tbl.get("series"))
    return {
        "role": role,
        "title": str(tbl.get("title") or ""),
        "series": str(tbl.get("series") or ""),
        "section": str(tbl.get("section") or ""),
        "page_num": tbl.get("page_num"),
        "main_sku": _format_sku_display(str(main_sku or "")),
        "related_sku": _format_sku_display(str(related_sku or "")),
        "desc": str(entry.get("desc") or ""),
        "footnotes": _clean_footnotes(tbl.get("footnotes")),
        "catalog_pdf_id": pdf_info["id"] if pdf_info else None,
        "catalog_pdf_title": pdf_info["title"] if pdf_info else "",
    }


def _reconstruct_sku(tokens: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for t in tokens:
        if t.get("skipped"):
            continue
        sep = str(t.get("sep_before") or "")
        if sep == "X":
            sep = "x"
        val = _format_sku_display(str(t.get("value") or ""))
        if val:
            parts.append(f"{sep}{val}")
    return "".join(parts)


def _check_candidate_alive(cand: str) -> tuple[bool, bool]:
    """Быстро проверяет, допустим ли cand как полный артикул (is_ok) или живой префикс (is_alive)."""
    s_c = _normalize_sku(cand)
    if not s_c:
        return False, False
    is_ok = False
    is_alive = False
    for enc in _cache["encoders"]:
        if _decode_with_encoder(s_c, enc)["ok"]:
            return True, True
        if _prefix_probe_encoder(s_c, enc)["alive"]:
            is_alive = True
    key_c = _make_search_key(cand)
    for item in _cache["lookup_entries_flat"]:
        if item["key"] == key_c:
            return True, True
        if key_c and item["key"].startswith(key_c):
            is_alive = True
    return is_ok, is_alive


def _detect_sep_fix(s_norm: str, base_prefix: str = "") -> dict[str, Any] | None:
    """
    Если пользователь перепутал '-' и 'x' (напр. SC-SDAA-25- или SC-SDAA-25-50),
    пробует подменить разделитель и возвращает готовый вариант исправления.
    """
    if not s_norm:
        return None
    positions_to_try: list[tuple[int, str, str]] = []
    # Сначала — разделитель прямо на границе base_prefix (из partial)
    if base_prefix and len(base_prefix) < len(s_norm):
        ch = s_norm[len(base_prefix)]
        if ch == "-":
            positions_to_try.append((len(base_prefix), "-", "x"))
        elif ch in ("x", "X"):
            positions_to_try.append((len(base_prefix), "x", "-"))
    # Затем — последний '-' или 'x' в строке
    for idx in range(len(s_norm) - 1, 0, -1):
        ch = s_norm[idx]
        if ch == "-" and s_norm[idx - 1] != "-" and (idx, "-", "x") not in positions_to_try:
            positions_to_try.append((idx, "-", "x"))
            break
    for idx in range(len(s_norm) - 1, 0, -1):
        ch = s_norm[idx]
        if ch in ("x", "X") and (idx, "x", "-") not in positions_to_try:
            positions_to_try.append((idx, "x", "-"))
            break

    for idx, wrong, right in positions_to_try:
        cand = s_norm[:idx] + right + s_norm[idx + 1 :]
        is_ok, is_alive = _check_candidate_alive(cand)
        if is_alive or is_ok:
            # Убеждаемся, что строчная 'x' сохраняется на позиции idx, если right == 'x'
            cand_disp = _format_sku_display(cand)
            if right == "x" and idx < len(cand_disp):
                cand_disp = cand_disp[:idx] + "x" + cand_disp[idx + 1 :]
            return {
                "wrong": wrong,
                "expected": right,
                "suggested_sku": cand_disp,
                "is_complete": is_ok,
            }
    return None


def _decode_full(raw_sku: str, preferred_encoder_id: str = "") -> dict[str, Any]:
    s_norm = _normalize_sku(raw_sku)
    key = _make_search_key(raw_sku)
    lookup_hits = _search_lookups(raw_sku) if key else []
    direct_lookups = [_serialize_lookup_hit(h) for h in lookup_hits if h["role"] != "model"]
    model_spares = [_serialize_lookup_hit(h) for h in lookup_hits if h["role"] == "model"]

    matches: list[dict[str, Any]] = []
    partials: list[dict[str, Any]] = []

    if s_norm:
        for enc in _cache["encoders"]:
            res = _decode_with_encoder(s_norm, enc)
            if res["ok"]:
                non_skipped = sum(1 for t in res["tokens"] if not t.get("skipped"))
                skipped = sum(1 for t in res["tokens"] if t.get("skipped"))
                matched_chars = sum(len(str(t.get("value") or "")) for t in res["tokens"])
                is_exact_ex = _make_search_key(str(enc.get("example_sku") or "")) == key
                is_pref = bool(preferred_encoder_id and enc["_eid"] == preferred_encoder_id)
                score = (
                    (1_000_000 if is_pref else 0)
                    + (10_000 if is_exact_ex else 0)
                    + (matched_chars * 10)
                    + (5 if enc.get("ready_status") == "READY" else 0)
                    + (non_skipped * 2)
                    - skipped
                    - (1 if res["trailing_sep_trimmed"] else 0)
                )
                matches.append({
                    "enc": enc,
                    "tokens": res["tokens"],
                    "trailing_sep_trimmed": res["trailing_sep_trimmed"],
                    "score": score,
                })
            elif res["best_partial"]["consumed"] >= 2:
                partials.append({**res["best_partial"], "enc": enc})
        matches.sort(key=lambda m: m["score"], reverse=True)

    primary = None
    alt_matches: list[dict[str, Any]] = []

    if matches:
        m0 = matches[0]
        enc0 = m0["enc"]
        slots_by_pos = {sl["pos"]: sl for sl in (enc0.get("slots") or []) if "pos" in sl}
        pdf_info = _find_catalog_pdf(enc0.get("source_pdf"), enc0.get("section"), enc0.get("series"))
        probe = _prefix_probe_encoder(s_norm, enc0)

        out_tokens: list[dict[str, Any]] = []
        for idx, t in enumerate(m0["tokens"]):
            sl = slots_by_pos.get(t.get("slot_pos")) if t.get("kind") == "slot" else None
            out_tokens.append({
                "index": idx,
                "kind": t.get("kind", "slot"),
                "slot_pos": t.get("slot_pos"),
                "slot_name": str(t.get("slot_name") or ("Константа" if t.get("kind") == "literal" else "")),
                "sep_before": str(t.get("sep_before") or ""),
                "grammar_sep": str(t.get("grammar_sep") if t.get("grammar_sep") is not None else (t.get("sep_before") or "")),
                "value": _format_sku_display(str(t.get("value") or "")),
                "prefix_used": _format_sku_display(str(t.get("prefix_used") or "")),
                "desc": str(t.get("desc") or ""),
                "condition_hint": str(t.get("condition_hint") or ""),
                "context_resolved": str(t.get("context_resolved") or ""),
                "warn": str(t.get("warn") or ""),
                "skipped": bool(t.get("skipped")),
                "explicit_empty": bool(t.get("explicit_empty")),
                "rep_index": t.get("rep_index"),
                "alternatives": _build_slot_alternatives(t, sl) if sl else None,
            })

        primary = {
            "encoder_id": enc0["_eid"],
            "series": str(enc0.get("series") or ""),
            "product_name": str(enc0.get("product_name") or ""),
            "section": str(enc0.get("section") or ""),
            "page_num": enc0.get("page_num"),
            "needs_engineer": enc0.get("ready_status") == "NEEDS_ENGINEER",
            "catalog_pdf_id": pdf_info["id"] if pdf_info else None,
            "catalog_pdf_title": pdf_info["title"] if pdf_info else "",
            "canonical_sku": _reconstruct_sku(m0["tokens"]),
            "trailing_sep_trimmed": m0["trailing_sep_trimmed"],
            "can_continue": bool(probe["can_continue"]),
            "tokens": out_tokens,
            "footnotes": _clean_footnotes(enc0.get("footnotes")),
        }

        for am in matches[1:6]:
            ae = am["enc"]
            alt_matches.append({
                "encoder_id": ae["_eid"],
                "series": str(ae.get("series") or ""),
                "product_name": str(ae.get("product_name") or ""),
                "section": str(ae.get("section") or ""),
                "needs_engineer": ae.get("ready_status") == "NEEDS_ENGINEER",
            })

    partial_out = None
    if not primary and not direct_lookups and partials:
        partials.sort(key=lambda p: (p["consumed"], p["seg_idx"]), reverse=True)
        best_c = partials[0]["consumed"]
        best_s = partials[0]["seg_idx"]
        tied = [p for p in partials if p["consumed"] == best_c and p["seg_idx"] == best_s]
        p0 = tied[0]
        pe = p0["enc"]
        pdf_info = _find_catalog_pdf(pe.get("source_pdf"), pe.get("section"), pe.get("series"))
        base_prefix = _reconstruct_sku(p0["acc"])
        # Если вmatched были явные пустые слоты ('--'), сохраняем их в trim_to_sku, чтобы клик по ошибке не сносил выбранные пустые кубики
        trim_parts = []
        for t in p0["acc"]:
            if t.get("skipped"):
                if t.get("explicit_empty"):
                    trim_parts.append(str(t.get("sep_before") or "-"))
                continue
            sep_t = str(t.get("sep_before") or "")
            if sep_t == "X":
                sep_t = "x"
            val_t = _format_sku_display(str(t.get("value") or ""))
            if val_t:
                trim_parts.append(f"{sep_t}{val_t}")
        base_prefix_with_skips = "".join(trim_parts)

        # Собираем объединённые подсказки со всех схем, совпавших на ту же длину (напр. SCC -> VBA и VBAT!)
        exp_seps: set[str] = set()
        merged_exp_hints: list[dict[str, Any]] = []
        seen_exp: set[str] = set()
        slot_names: list[str] = []

        for pt in tied:
            es = pt.get("expected_slot")
            if not es or not isinstance(es, dict):
                continue
            esep = _canon_sep(pt.get("expected_sep"))
            exp_seps.add(esep)
            sn = str(es.get("name") or ("Константа" if es.get("type") == "literal" else ""))
            if sn and sn not in slot_names:
                slot_names.append(sn)
            if es.get("type") == "literal":
                lv = _format_sku_display(str(es.get("value") or ""))
                hk = f"LIT|{esep}|{lv}"
                if hk not in seen_exp:
                    seen_exp.add(hk)
                    ins_sku = f"{base_prefix_with_skips}{esep}{lv}"
                    merged_exp_hints.append({
                        "token": lv,
                        "label": "Фиксированная часть",
                        "sep": esep,
                        "kind": "value",
                        "insert_sku": ins_sku,
                    })
            else:
                for h in _slot_next_hints(es, "", limit=10):
                    tok_h = str(h.get("token") or "")
                    hk = f"{esep}|{tok_h.upper()}"
                    if hk in seen_exp or len(merged_exp_hints) >= 14:
                        continue
                    seen_exp.add(hk)
                    if h.get("kind") == "value":
                        ins_sku = f"{base_prefix_with_skips}{esep}{tok_h}"
                    else:
                        ins_sku = f"{base_prefix_with_skips}{esep}"
                    merged_exp_hints.append({
                        "token": tok_h,
                        "label": str(h.get("label") or ""),
                        "sep": esep,
                        "kind": str(h.get("kind") or "value"),
                        "insert_sku": ins_sku,
                    })

        primary_exp_sep = next(iter(exp_seps)) if len(exp_seps) == 1 else _canon_sep(p0.get("expected_sep"))
        # Подгоняем регистр 'x' в unmatched_rest/base_prefix
        unmatched_disp = _format_sku_display(p0["rest"])
        if primary_exp_sep == "x" and unmatched_disp.startswith("X"):
            unmatched_disp = "x" + unmatched_disp[1:]

        expected_info = None
        if slot_names or merged_exp_hints:
            expected_info = {
                "slot_name": " / ".join(slot_names[:2]),
                "sep": primary_exp_sep,
                "hints": merged_exp_hints,
            }

        sep_fix = None if (s_norm.endswith("--") or (s_norm.endswith("-") and _check_candidate_alive(s_norm[:-1])[1])) else _detect_sep_fix(s_norm, base_prefix)

        partial_out = {
            "series": str(pe.get("series") or ""),
            "product_name": str(pe.get("product_name") or ""),
            "section": str(pe.get("section") or ""),
            "needs_engineer": pe.get("ready_status") == "NEEDS_ENGINEER",
            "catalog_pdf_id": pdf_info["id"] if pdf_info else None,
            "base_prefix": base_prefix,
            "trim_to_sku": f"{base_prefix_with_skips}{primary_exp_sep}" if primary_exp_sep else base_prefix_with_skips,
            "matched": [
                {
                    "kind": t.get("kind", "slot"),
                    "slot_pos": t.get("slot_pos"),
                    "slot_name": str(t.get("slot_name") or ""),
                    "sep_before": str(t.get("sep_before") or ""),
                    "value": _format_sku_display(str(t.get("value") or "")),
                    "desc": str(t.get("desc") or ""),
                    "skipped": bool(t.get("skipped")),
                    "explicit_empty": bool(t.get("explicit_empty")),
                }
                for t in p0["acc"]
            ],
            "unmatched_rest": unmatched_disp,
            "expected": expected_info,
            "sep_fix": sep_fix,
            "extra_dash": bool(re.search(r"--", s_norm)),
        }

    ok = bool(primary or direct_lookups or model_spares)
    return {
        "available": True,
        "ok": ok,
        "query": raw_sku,
        "normalized": s_norm,
        "canonical_sku": primary["canonical_sku"] if primary else (direct_lookups[0]["main_sku"] if direct_lookups else s_norm),
        "match": primary,
        "alt_matches": alt_matches,
        "lookup_hits": direct_lookups,
        "model_spares": model_spares,
        "partial": partial_out,
    }


def _build_suggest(raw_sku: str) -> dict[str, Any]:
    s_norm = _normalize_sku(raw_sku)
    if not s_norm:
        return {
            "available": True,
            "status": "empty",
            "query": raw_sku,
            "normalized": "",
            "matched_series_count": 0,
            "preview_series": [],
            "segments": [],
            "next_hints": [],
            "hint_groups": [],
            "active_slot_prompt": "",
            "expected_sep": "",
            "auto_sep": "",
            "sep_fix": None,
            "invalid_reason": "",
            "can_finalize": False,
            "has_lookup_hit": False,
            "decode": None,
        }

    key = _make_search_key(raw_sku)
    exact_matches = 0
    best_exact_enc: dict[str, Any] | None = None
    best_exact_score = -1
    any_alive = False
    any_can_continue = False
    any_can_extend_current = False
    all_expected_seps: set[str] = set()
    alive_series: list[str] = []
    seen_alive_series: set[str] = set()
    best_probe: dict[str, Any] | None = None
    best_probe_score = -1
    merged_hints: list[dict[str, Any]] = []
    seen_hint_keys: set[str] = set()
    merged_groups: list[dict[str, Any]] = []
    merged_groups_map: dict[str, dict[str, Any]] = {}

    for enc in _cache["encoders"]:
        dec = _decode_with_encoder(s_norm, enc)
        if dec["ok"]:
            exact_matches += 1
            matched_chars = sum(len(str(t.get("value") or "")) for t in dec["tokens"])
            sc = matched_chars * 10 + (5 if enc.get("ready_status") == "READY" else 0)
            if sc > best_exact_score:
                best_exact_score = sc
                best_exact_enc = enc

        pr = _prefix_probe_encoder(s_norm, enc)
        if pr["alive"] or dec["ok"]:
            any_alive = True
            sname = str(enc.get("series") or "")
            if sname and sname not in seen_alive_series:
                seen_alive_series.add(sname)
                alive_series.append(sname)
            if pr["can_continue"]:
                any_can_continue = True
            if pr.get("can_extend_current"):
                any_can_extend_current = True
            for sp in pr.get("expected_seps") or ():
                all_expected_seps.add(sp)
            p_score = (
                (100 if dec["ok"] else 0)
                + sum(1 for sg in pr["segments"] if sg.get("status") == "ok") * 10
                + (5 if enc.get("ready_status") == "READY" else 0)
            )
            if p_score > best_probe_score:
                best_probe_score = p_score
                best_probe = pr
            for h in pr["hints"]:
                hk = f"{h.get('kind','')}|{h['token'].upper()}|{h['insert']}"
                if hk not in seen_hint_keys and len(merged_hints) < 18:
                    seen_hint_keys.add(hk)
                    merged_hints.append(h)
            for grp in pr.get("hint_groups") or []:
                gk = f"{grp.get('skip_count', 0)}|{grp.get('optional', False)}|{grp.get('slot_name', '')}"
                ex_g = merged_groups_map.get(gk)
                if ex_g is None:
                    if len(merged_groups) >= 5:
                        continue
                    ex_g = {
                        "slot_pos": grp.get("slot_pos"),
                        "slot_name": grp.get("slot_name") or "",
                        "optional": bool(grp.get("optional")),
                        "empty_desc": grp.get("empty_desc") or "",
                        "skip_count": int(grp.get("skip_count") or 0),
                        "hints": [],
                        "_seen": set(),
                    }
                    merged_groups_map[gk] = ex_g
                    merged_groups.append(ex_g)
                for h in grp.get("hints") or []:
                    hk = f"{h.get('kind','')}|{str(h.get('token','')).upper()}|{h.get('insert','')}"
                    if hk not in ex_g["_seen"] and len(ex_g["hints"]) < 14:
                        ex_g["_seen"].add(hk)
                        ex_g["hints"].append(h)

    # Проверяем lookup_tables (точные + префиксные совпадения!)
    exact_lookup = False
    prefix_lookup = False
    for item in _cache["lookup_entries_flat"]:
        if item["role"] == "model" and not key:
            continue
        lk_key = item["key"]
        if lk_key == key:
            exact_lookup = True
            any_alive = True
            sname = str(item["table"].get("series") or "LOOKUP")
            if sname not in seen_alive_series:
                seen_alive_series.add(sname)
                alive_series.append(sname)
        elif key and lk_key.startswith(key):
            prefix_lookup = True
            any_alive = True
            any_can_continue = True
            next_ch = lk_key[len(key)]
            if next_ch == "-":
                all_expected_seps.add("-")
            else:
                any_can_extend_current = True
            sname = str(item["table"].get("series") or "LOOKUP")
            if sname not in seen_alive_series:
                seen_alive_series.add(sname)
                alive_series.append(sname)
            if len(merged_hints) < 16:
                disp = _format_sku_display(_normalize_sku(item["display"]))
                hk = f"LK|{disp.upper()}"
                if hk not in seen_hint_keys:
                    seen_hint_keys.add(hk)
                    merged_hints.append({
                        "token": disp,
                        "insert": disp[len(s_norm):] if _startswith_ci(disp, s_norm) else "",
                        "sep_needed": "",
                        "label": str(item["entry"].get("desc") or item["table"].get("title") or "Справочник"),
                        "slot_name": "Справочник",
                        "kind": "lookup",
                    })

    can_finalize = exact_matches > 0 or exact_lookup
    if can_finalize:
        status = "complete_can_continue" if (any_can_continue or prefix_lookup) else "complete_terminal"
    elif any_alive:
        status = "typing"
    else:
        status = "invalid"

    # Собираем подписи сегментов
    segments = (best_probe["segments"] if best_probe else [])
    if exact_matches > 0 and best_exact_enc is not None:
        dec0 = _decode_with_encoder(s_norm, best_exact_enc)
        if dec0["ok"]:
            segments = [
                {
                    "text": _format_sku_display(t.get("value") or ""),
                    "sep_before": t.get("sep_before") or "",
                    "kind": t.get("kind", "slot"),
                    "slot_pos": t.get("slot_pos"),
                    "slot_name": str(t.get("slot_name") or ""),
                    "desc": str(t.get("desc") or ""),
                    "status": "skipped" if t.get("skipped") else "ok",
                    "explicit_empty": bool(t.get("explicit_empty")),
                }
                for t in dec0["tokens"]
                if (not t.get("skipped")) or t.get("explicit_empty")
            ]
    else:
        segments = [
            {**sg, "text": _format_sku_display(sg.get("text") or "")}
            for sg in segments
        ]

    # Единственный ожидаемый разделитель ('-' или 'x')
    ends_with_sep = bool(s_norm) and s_norm[-1] in ("-", "x", "X", " ")
    expected_sep = next(iter(all_expected_seps)) if len(all_expected_seps) == 1 else ""
    if ends_with_sep:
        expected_sep = ""

    # Автопереход на следующий кубик, когда текущий однозначно завершён и все схемы ждут один разделитель
    auto_sep = ""
    if (
        status == "typing"
        and not ends_with_sep
        and not any_can_extend_current
        and expected_sep in ("-", "x")
    ):
        auto_sep = expected_sep

    # Если строка закончилась на '25X' и это валидный разделитель 'x', держим 'x' строчной
    normalized_disp = s_norm
    if (
        len(normalized_disp) >= 2
        and normalized_disp[-1] == "X"
        and normalized_disp[-2].isdigit()
        and status != "invalid"
    ):
        # Если в конце строка имеет '25X' и это разделитель (не буква опции как DK702...1X), держим строчную 'x'
        ends_as_literal_x = bool(
            best_probe
            and best_probe.get("segments")
            and str(best_probe["segments"][-1].get("text") or "").upper().endswith("X")
        )
        if not ends_as_literal_x:
            normalized_disp = normalized_disp[:-1] + "x"

    # Если ввод стал invalid: проверяем лишний дефис (пропуск обязательного слота) или перепутанный '-'/'x'
    invalid_reason = ""
    sep_fix = None
    if status == "invalid":
        if s_norm.endswith("--") or re.search(r"--", s_norm):
            invalid_reason = "Лишний дефис — пропущен обязательный параметр или конец схемы"
            # Проверим, если без последнего '-' строка жива — не предлагаем замену '-' на 'x'
            if s_norm.endswith("-") and _check_candidate_alive(s_norm[:-1])[1]:
                sep_fix = None
            else:
                sep_fix = _detect_sep_fix(s_norm)
        else:
            sep_fix = _detect_sep_fix(s_norm)

    # Формируем финальные hint_groups (отсортированы по skip_count: 0 -> текущий, 1 -> после 1 пропуска, ...)
    # Если для текущего шага есть несколько опциональных слотов подряд, показываем их строго до первого обязательного!
    final_groups: list[dict[str, Any]] = []
    if status != "invalid" and merged_groups:
        # Когда совпадает только 1 (или несколько, но все начинают с optional), берём аккуратно отсортированные группы
        sorted_groups = sorted(merged_groups, key=lambda g: (g["skip_count"], 0 if g["optional"] else 1))
        zero_groups = [g for g in sorted_groups if g["skip_count"] == 0]
        all_zero_opt = bool(zero_groups) and all(g["optional"] for g in zero_groups)
        if all_zero_opt:
            # Все живые схемы на текущем шаге начинаются с опционального слота — показываем каскад до первого обязательного
            for g in sorted_groups:
                final_groups.append({k: v for k, v in g.items() if k != "_seen"})
        elif len(zero_groups) == 1:
            final_groups.append({k: v for k, v in zero_groups[0].items() if k != "_seen"})
            # Если разных обязательных слотов несколько (напр. префикс 'SC' vs 'SCBF'), фронт использует плоский next_hints

    active_prompt = ""
    if best_probe and best_probe.get("active_slot"):
        asl = best_probe["active_slot"]
        pos_lbl = f"#{asl['pos']} " if asl.get("pos") is not None else ""
        active_prompt = f"{pos_lbl}{asl.get('name') or ''}".strip()

    decode_payload = _decode_full(raw_sku) if status == "complete_terminal" else None

    return {
        "available": True,
        "status": status,
        "query": raw_sku,
        "normalized": normalized_disp,
        "matched_series_count": len(alive_series),
        "preview_series": alive_series[:4],
        "segments": segments,
        "next_hints": merged_hints[:14],
        "hint_groups": final_groups,
        "active_slot_prompt": active_prompt,
        "expected_sep": expected_sep,
        "auto_sep": auto_sep,
        "sep_fix": sep_fix,
        "invalid_reason": invalid_reason,
        "can_finalize": can_finalize,
        "has_lookup_hit": exact_lookup,
        "decode": decode_payload,
    }


# ============================================================================
# СКАНЕР КАСТОМНЫХ ЭМОДЗИ ИЗ /mnt/...
# ============================================================================

def _list_custom_emoji_files() -> list[str]:
    now = time.time()
    if (now - _cache["emoji_last_check"]) < DECODER_SYNC_COOLDOWN_SEC:
        return _cache["emoji_files"]
    _cache["emoji_last_check"] = now
    if not os.path.isdir(DECODER_EMOJI_DIR):
        _cache["emoji_files"] = []
        return []
    files: list[str] = []
    try:
        for fn in sorted(os.listdir(DECODER_EMOJI_DIR)):
            if fn.startswith("."):
                continue
            ext = os.path.splitext(fn)[1].lower()
            if ext not in ALLOWED_EMOJI_EXTS:
                continue
            full = os.path.join(DECODER_EMOJI_DIR, fn)
            if os.path.isfile(full):
                files.append(fn)
    except OSError:
        files = []
    _cache["emoji_files"] = files
    return files


# ============================================================================
# ЗАЩИЩЁННЫЕ API ЭНДПОИНТЫ (Depends(require_perm("tab.decoder")))
# ============================================================================

def _clean_str_list(raw: Any, max_items: int = 200, max_len: int = 180) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for it in raw:
        if not isinstance(it, str):
            continue
        cleaned = it.strip()
        if cleaned:
            out.append(cleaned[:max_len])
        if len(out) >= max_items:
            break
    return out


_AMBIENT_TOKEN_RE = re.compile(r"\{([^{}]+)\}")


def _resolve_emoji_part(tok: str, emoji_set: set[str]) -> dict[str, str] | None:
    t = str(tok or "").strip()
    if not t:
        return None
    if t in emoji_set:
        return {"kind": "img", "src": f"/api/decoder/emoji/{t}"}
    # Безопасно игнорируем подозрительные пути; всё остальное трактуем как эмодзи/символы
    if "/" in t or "\\" in t:
        return None
    return {"kind": "char", "text": t[:24]}


def _parse_ambient_emoji_entries(raw: Any, emoji_files: list[str], max_items: int = 160) -> list[dict[str, Any]]:
    """
    Разбирает background_emojis из ambient.json:
    - обычная строка или пара эмодзи: "👉️👈️" -> {"kind": "char", "text": "👉️👈️"}
    - шифр через {имя_файла}: "{1f449.svg}{1f448.svg}" -> {"kind": "seq", "parts": [...]}
    - массив-последовательность: ["1f449.svg", "1f448.svg"] -> {"kind": "seq", "parts": [...]}
    """
    if not isinstance(raw, list):
        return []
    emoji_set = set(emoji_files)
    out: list[dict[str, Any]] = []
    for item in raw:
        if len(out) >= max_items:
            break
        if isinstance(item, list):
            parts: list[dict[str, str]] = []
            for sub in item[:12]:
                if not isinstance(sub, str):
                    continue
                p = _resolve_emoji_part(sub, emoji_set)
                if p:
                    parts.append(p)
            if len(parts) == 1:
                out.append(parts[0])
            elif len(parts) > 1:
                out.append({"kind": "seq", "parts": parts})
        elif isinstance(item, str):
            s = item.strip()
            if not s:
                continue
            if "{" in s and "}" in s and _AMBIENT_TOKEN_RE.search(s):
                parts = []
                pos = 0
                for m in _AMBIENT_TOKEN_RE.finditer(s):
                    if m.start() > pos:
                        txt = s[pos:m.start()].strip()
                        if txt:
                            parts.append({"kind": "char", "text": txt[:24]})
                    p = _resolve_emoji_part(m.group(1), emoji_set)
                    if p:
                        parts.append(p)
                    pos = m.end()
                if pos < len(s):
                    tail = s[pos:].strip()
                    if tail:
                        parts.append({"kind": "char", "text": tail[:24]})
                if len(parts) == 1:
                    out.append(parts[0])
                elif len(parts) > 1:
                    out.append({"kind": "seq", "parts": parts})
            elif s in emoji_set:
                out.append({"kind": "img", "src": f"/api/decoder/emoji/{s}"})
            else:
                out.append({"kind": "char", "text": s[:48]})
    return out


def _load_ambient_config() -> dict[str, Any]:
    """
    Читает необязательный файл DECODER_EMOJI_DIR/ambient.json:
      {
        "background_phrases": ["..."],
        "background_emojis": ["👉️👈️", ["1f449.svg", "1f448.svg"], "{1f449.svg}{1f448.svg}"],
        "taglines": ["..."]
      }
    Если файла нет или он пуст — возвращает пустые списки.
    """
    now = time.time()
    if (now - _cache["ambient_last_check"]) < DECODER_SYNC_COOLDOWN_SEC:
        return _cache["ambient_config"]
    _cache["ambient_last_check"] = now

    path = os.path.join(DECODER_EMOJI_DIR, "ambient.json")
    if not os.path.isfile(path):
        _cache["ambient_mtime"] = -1.0
        _cache["ambient_config"] = {"phrases": [], "raw_emojis": [], "taglines": []}
        return _cache["ambient_config"]

    try:
        st = os.stat(path)
    except OSError:
        return _cache["ambient_config"]

    if st.st_mtime == _cache["ambient_mtime"]:
        return _cache["ambient_config"]

    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raw = {}
        raw_em = raw.get("background_emojis")
        cfg = {
            "phrases": _clean_str_list(raw.get("background_phrases"), max_items=120, max_len=160),
            "raw_emojis": raw_em if isinstance(raw_em, list) else [],
            "taglines": _clean_str_list(raw.get("taglines"), max_items=120, max_len=200),
        }
        _cache["ambient_mtime"] = st.st_mtime
        _cache["ambient_config"] = cfg
    except Exception:
        # При синтаксической ошибке в JSON не роняем декодер
        _cache["ambient_mtime"] = st.st_mtime
        _cache["ambient_config"] = {"phrases": [], "raw_emojis": [], "taglines": []}
    return _cache["ambient_config"]


@router.get("/meta")
def decoder_meta(_: dict = Depends(require_perm("tab.decoder"))):
    ok = _ensure_loaded()
    emojis = _list_custom_emoji_files()
    amb = _load_ambient_config()
    emoji_entries = _parse_ambient_emoji_entries(amb.get("raw_emojis"), emojis)
    text_emojis = [e["text"] for e in emoji_entries if e.get("kind") == "char"]
    ambient_payload = {
        "emojis": [f"/api/decoder/emoji/{fn}" for fn in emojis],
        "emoji_entries": emoji_entries,
        "text_emojis": text_emojis,
        "phrases": amb["phrases"],
        "taglines": amb["taglines"],
    }
    if not ok:
        return {
            "available": False,
            "version": None,
            "hints": [],
            "custom_emoji_count": len(emojis),
            "ambient": ambient_payload,
        }
    pool = _cache["hint_examples"]
    sample = random.sample(pool, min(8, len(pool))) if pool else []
    return {
        "available": True,
        "version": _cache["release_version"],
        "hints": sample,
        "custom_emoji_count": len(emojis),
        "ambient": ambient_payload,
    }


@router.get("/suggest")
def decoder_suggest(
    q: str = Query("", max_length=200),
    silent: bool = Query(False),
    user: dict = Depends(require_perm("tab.decoder")),
):
    if not _ensure_loaded():
        return {"available": False, "status": "unavailable", "segments": [], "next_hints": [], "hint_groups": []}
    res = _build_suggest(q)
    # Логируем только завершённый авто-финал при реальном наборе (не при клике «Изменить» / Backspace)
    if (not silent) and res.get("status") == "complete_terminal" and res.get("decode") and res["decode"].get("ok"):
        dec = res["decode"]
        match = dec.get("match") or {}
        record_usage_event(
            "decoder_ok",
            user,
            target_type="decoder",
            target_key=str(dec.get("canonical_sku") or res.get("normalized") or q),
            meta={
                "series": str(match.get("series") or ""),
                "lookup": bool(dec.get("lookup_hits")),
                "via": "auto",
            },
            dedupe_sec=6.0,
        )
    return res


@router.get("/decode")
def decoder_decode(
    q: str = Query("", max_length=200),
    encoder_id: str = Query("", max_length=200),
    user: dict = Depends(require_perm("tab.decoder")),
):
    if not _ensure_loaded():
        return {"available": False, "ok": False, "query": q}
    res = _decode_full(q, preferred_encoder_id=encoder_id)
    if (q or "").strip():
        if res.get("ok"):
            match = res.get("match") or {}
            record_usage_event(
                "decoder_ok",
                user,
                target_type="decoder",
                target_key=str(res.get("canonical_sku") or res.get("normalized") or q),
                meta={
                    "series": str(match.get("series") or ""),
                    "lookup": bool(res.get("lookup_hits")),
                    "via": "enter",
                },
                dedupe_sec=4.0,
            )
        else:
            partial = res.get("partial") or {}
            record_usage_event(
                "decoder_miss",
                user,
                target_type="decoder",
                target_key=str(res.get("normalized") or q),
                meta={"closest_series": str(partial.get("series") or "")},
                dedupe_sec=4.0,
            )
    return res


@router.get("/emoji")
def decoder_emoji_list(_: dict = Depends(require_perm("tab.decoder"))):
    files = _list_custom_emoji_files()
    return {
        "count": len(files),
        "items": [f"/api/decoder/emoji/{fn}" for fn in files],
    }


@router.get("/emoji/{filename}")
def decoder_emoji_file(filename: str, _: dict = Depends(require_perm("tab.decoder"))):
    if os.path.basename(filename) != filename or filename.startswith("."):
        raise HTTPException(status_code=400, detail="Некорректное имя файла")
    ext = os.path.splitext(filename)[1].lower()
    media_type = ALLOWED_EMOJI_EXTS.get(ext)
    if not media_type:
        raise HTTPException(status_code=404, detail="Файл не найден")
    real_base = os.path.realpath(DECODER_EMOJI_DIR)
    real_target = os.path.realpath(os.path.join(DECODER_EMOJI_DIR, filename))
    if os.path.commonpath([real_base, real_target]) != real_base or not os.path.isfile(real_target):
        raise HTTPException(status_code=404, detail="Файл не найден")
    headers = {
        "Cache-Control": "private, max-age=3600",
        "X-Content-Type-Options": "nosniff",
    }
    if ext == ".svg":
        headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'"
    return FileResponse(real_target, media_type=media_type, headers=headers)
