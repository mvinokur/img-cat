"""Единый реестр прав доступа и пресетов ролей (источник правды для бэкенда и админки)."""

PERMISSION_GROUPS: list[dict] = [
    {
        "id": "photos",
        "label": "Фото",
        "description": "Медиатека товаров, загрузка, переименование и экспорт изображений",
        "permissions": [
            {"key": "tab.photos", "label": "Просмотр вкладки «Фото»"},
            {"key": "photos.upload", "label": "Загрузка, правка, переименование и словарь"},
            {"key": "photos.download", "label": "Скачивание фото и ZIP-экспорт"},
            {"key": "photos.delete", "label": "Удаление серий и ракурсов"},
        ],
    },
    {
        "id": "catalog",
        "label": "Каталог PDF",
        "description": "Каталоги серий, карта каталога, полный PDF и генератор",
        "permissions": [
            {"key": "tab.catalog", "label": "Просмотр вкладки «Каталог»"},
            {"key": "catalog.upload", "label": "Синхронизация каталогов PDF"},
            {"key": "catalog.download", "label": "Скачивание PDF, полного каталога и ZIP"},
            {"key": "catalog.delete", "label": "Удаление PDF-каталогов"},
            {"key": "catalog.generator", "label": "Генератор для клиента"},
        ],
    },
    {
        "id": "decoder",
        "label": "Декодер",
        "description": "Расшифровка артикулов и подбор исполнений",
        "permissions": [
            {"key": "tab.decoder", "label": "Просмотр вкладки «Декодер»"},
        ],
    },
    {
        "id": "admin",
        "label": "Админка",
        "description": "Управление пользователями, правами и сброс паролей",
        "permissions": [
            {"key": "tab.admin", "label": "Просмотр вкладки «Админка»"},
        ],
    },
    {
        "id": "analytics",
        "label": "Анализ",
        "description": "Статистика использования сайта и выгрузка отчётов",
        "permissions": [
            {"key": "tab.analytics", "label": "Просмотр вкладки «Анализ»"},
            {"key": "analytics.export", "label": "Выгрузка отчётов в CSV и Excel"},
        ],
    },
    {
        "id": "feedback",
        "label": "Обратная связь",
        "description": "Отправка сообщений об ошибках (зарезервировано под будущую реализацию)",
        "permissions": [
            {"key": "feedback.report_bug", "label": "Кнопка «Сообщить об ошибке»"},
        ],
    },
    {
        "id": "engraving",
        "label": "Гравировка (задел)",
        "description": "Права для будущего раздела сотрудников гравировки",
        "permissions": [
            {"key": "tab.engraving", "label": "Просмотр вкладки «Гравировка»"},
            {"key": "engraving.upload", "label": "Загрузка файлов гравировки"},
            {"key": "engraving.download", "label": "Скачивание файлов гравировки"},
            {"key": "engraving.delete", "label": "Удаление файлов гравировки"},
        ],
    },
]

PERMISSION_LABELS: dict[str, str] = {
    p["key"]: p["label"]
    for group in PERMISSION_GROUPS
    for p in group["permissions"]
}

ALL_PERMISSIONS: set[str] = set(PERMISSION_LABELS.keys())

# Права, выдаваемые при разовой миграции существующих пользователей.
DEFAULT_MIGRATED_PERMS: tuple[str, ...] = (
    "tab.photos",
    "tab.catalog",
    "tab.decoder",
    "photos.download",
    "catalog.download",
)

ROLE_PRESETS: dict[str, dict] = {
    "manager": {
        "label": "Менеджер",
        "permissions": [
            "tab.photos",
            "photos.download",
            "tab.catalog",
            "catalog.download",
            "tab.decoder",
        ],
        "is_designer": False,
    },
    "designer": {
        "label": "Дизайнер",
        "permissions": [
            "tab.photos",
            "photos.upload",
            "photos.download",
            "photos.delete",
            "tab.catalog",
            "catalog.upload",
            "catalog.download",
            "catalog.delete",
            "catalog.generator",
            "tab.decoder",
        ],
        "is_designer": True,
    },
    "director": {
        "label": "Руководитель",
        "permissions": [
            "tab.photos",
            "photos.download",
            "tab.catalog",
            "catalog.download",
            "tab.decoder",
            "tab.analytics",
            "analytics.export",
        ],
        "is_designer": False,
    },
    "engraver": {
        "label": "Гравировщик",
        "permissions": [
            "tab.engraving",
            "engraving.upload",
            "engraving.download",
        ],
        "is_designer": False,
    },
    "admin": {
        "label": "Администратор",
        "permissions": sorted(ALL_PERMISSIONS),
        "is_designer": False,
    },
}


def filter_valid_permissions(perms) -> list[str]:
    """Оставляет только известные ключи прав, без дублей, в стабильном порядке."""
    if not perms:
        return []
    return sorted({str(k).strip() for k in perms if str(k).strip() in ALL_PERMISSIONS})


def permission_label(perm_key: str) -> str:
    return PERMISSION_LABELS.get(perm_key, perm_key)


def compute_legacy_flags(perms) -> tuple[int, int]:
    """Возвращает (can_upload, can_delete) для синхронизации со старыми колонками users."""
    perm_set = set(perms)
    return (1 if "photos.upload" in perm_set else 0, 1 if "photos.delete" in perm_set else 0)


def migrate_legacy_user_permissions(can_upload: bool | int, can_delete: bool | int) -> list[str]:
    """Формирует начальный набор прав для пользователя из старой схемы БД."""
    perms = set(DEFAULT_MIGRATED_PERMS)
    if can_upload:
        perms.add("photos.upload")
        perms.add("catalog.upload")
    if can_delete:
        perms.add("photos.delete")
        perms.add("catalog.delete")
    return sorted(perms)


def serialize_registry() -> dict:
    """Отдаёт дерево прав и пресеты ролей в формате, удобном для фронтенда."""
    return {
        "groups": PERMISSION_GROUPS,
        "presets": [
            {
                "id": preset_id,
                "label": meta["label"],
                "permissions": list(meta["permissions"]),
                "is_designer": bool(meta.get("is_designer", False)),
            }
            for preset_id, meta in ROLE_PRESETS.items()
        ],
    }
