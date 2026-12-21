import os

STORAGE_DIR = "/mnt/storage-drive/catalog-data"
BASE_DIR = "/opt/catalog-app"
DB_PATH = os.path.join(BASE_DIR, "data", "catalog.db")
ORIGINALS_DIR = os.path.join(STORAGE_DIR, "originals")
THUMBS_DIR = os.path.join(STORAGE_DIR, "thumbs")
GOOGLE_CREDS_PATH = os.path.join(BASE_DIR, "data", "gsheets.json")

# Настройки Google Таблицы
# Вставьте сюда ID вашей таблицы (из URL между /d/ и /edit)
GOOGLE_SHEET_ID = "1qy9t1D5zPnTirnky-0OoR6EUrJrX1LYNs8z1fELanz8"
SHEET_NAME = 0  # 0 означает первый лист

# Настройки разбора категорий:
# Разрешенные корневые префиксы (если пусто — принимает любые валидные префиксы с дефисом/пробелом)
# Если хотите принимать только известные семейства, перечислите их, например: {"SV", "SC", "QBY3"}
ALLOWED_ROOT_PREFIXES = set()
