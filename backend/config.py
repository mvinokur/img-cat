import os

STORAGE_DIR = "/mnt/storage-drive/catalog-data"
BASE_DIR = "/opt/catalog-app"
DB_PATH = os.path.join(BASE_DIR, "data", "catalog.db")
ORIGINALS_DIR = os.path.join(STORAGE_DIR, "originals")
THUMBS_DIR = os.path.join(STORAGE_DIR, "thumbs")
CATALOGS_DIR = os.path.join(STORAGE_DIR, "catalogs")
FULL_CATALOG_DIR = os.path.join(STORAGE_DIR, "full-catalog")
FULL_CATALOG_FILENAME = "SPC-PNEUMATIC (Электронная версия).pdf"

# Настройки разбора категорий фото:
# Разрешенные корневые префиксы (если пусто — принимает любые валидные префиксы с дефисом/пробелом)
# Если хотите принимать только известные семейства, перечислите их, например: {"SV", "SC", "QBY3"}
ALLOWED_ROOT_PREFIXES = set()

# Смещение часового пояса (в часах) для старых ZIP-архивов без UTC-меток (NTFS / Extended Timestamp).
# Например, для архивов с Windows в часовом поясе МСК укажите 3. По умолчанию 0 (UTC).
ZIP_TZ_OFFSET_HOURS = 0

# Минимальный интервал (в секундах) между автоматическими проверками папки с PDF-каталогами.
CATALOG_SYNC_COOLDOWN_SEC = 10

# Настройки аналитики и ежегодной архивации (перед очисткой > 12 мес.)
ANALYTICS_ARCHIVES_DIR = os.environ.get(
    "ANALYTICS_ARCHIVES_DIR",
    os.path.join(BASE_DIR, "data", "analytics-archives"),
)
ANALYTICS_RETENTION_DAYS = int(os.environ.get("ANALYTICS_RETENTION_DAYS", "365"))
ANALYTICS_ARCHIVE_MONTH = int(os.environ.get("ANALYTICS_ARCHIVE_MONTH", "12"))
ANALYTICS_ARCHIVE_DAY = int(os.environ.get("ANALYTICS_ARCHIVE_DAY", "30"))
