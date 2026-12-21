import os
import re
import gspread
from oauth2client.service_account import ServiceAccountCredentials
from database import get_db
from config import GOOGLE_CREDS_PATH, GOOGLE_SHEET_ID, SHEET_NAME

def normalize_sku(s: str) -> str:
    return re.sub(r'\s+', ' ', str(s).strip()).upper()

def sync_google_sheet():
    if not os.path.exists(GOOGLE_CREDS_PATH):
        return {"status": "error", "message": "Не найден файл ключа gsheets.json в папке data/"}

    scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
    creds = ServiceAccountCredentials.from_json_keyfile_name(GOOGLE_CREDS_PATH, scope)
    client = gspread.authorize(creds)

    sheet = client.open_by_key(GOOGLE_SHEET_ID).get_worksheet(SHEET_NAME)
    all_rows = sheet.get_all_values()

    conn = get_db()
    cur = conn.cursor()

    # Загружаем все артикулы из БД
    cur.execute("SELECT id, sku, sku_normalized FROM products")
    db_products = {row["sku_normalized"]: dict(row) for row in cur.fetchall()}

    # Сбрасываем флаг наличия в таблице перед сверкой
    cur.execute("UPDATE products SET in_google_sheet = 0")

    target_statuses = {"", "нет в наличии", "в работе"}
    updates = []
    seen_in_sheet = set()
    updated_count = 0

    for idx, row in enumerate(all_rows, start=1):
        if not row or not row[0].strip():
            continue
        raw_sku = row[0].strip()
        norm_sku = normalize_sku(raw_sku)
        seen_in_sheet.add(norm_sku)

        current_status = row[1].strip().lower() if len(row) > 1 else ""

        if norm_sku in db_products:
            # Отмечаем в локальной БД, что артикул есть в таблице
            cur.execute("UPDATE products SET in_google_sheet = 1 WHERE id = ?", (db_products[norm_sku]["id"],))
            
            # Если статус подходит под замену — ставим "Сделано"
            if current_status in target_statuses:
                updates.append({
                    "range": f"B{idx}",
                    "values": [["Сделано"]]
                })
                updated_count += 1

    # Пакетно обновляем существующие строки
    if updates:
        sheet.batch_update(updates)

    # Находим фото, которые есть в БД, но отсутствуют в таблице
    new_rows = []
    for norm_sku, prod in db_products.items():
        if norm_sku not in seen_in_sheet:
            new_rows.append([prod["sku"], "Сделано"])
            cur.execute("UPDATE products SET in_google_sheet = 1 WHERE id = ?", (prod["id"],))

    if new_rows:
        sheet.append_rows(new_rows)

    conn.commit()
    conn.close()

    return {
        "status": "ok",
        "updated_rows": updated_count,
        "added_rows": len(new_rows)
    }
