import os
from zoneinfo import ZoneInfo
from dotenv import load_dotenv

load_dotenv()


class Config:
    DEBUG = os.environ.get("DEBUG", "False").lower() == "true"
    PORT = int(os.environ.get("PORT", 5000))
    BASE_URL = os.environ.get("BASE_URL", "http://localhost:5000").rstrip("/")

    DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///beauty_salon.db")
    SALON_TIMEZONE = os.environ.get("SALON_TIMEZONE", "Europe/Moscow")

    GOOGLE_SERVICE_ACCOUNT_FILE = os.environ.get("GOOGLE_SERVICE_ACCOUNT_FILE", "service-account.json")
    ADMIN_PHONE = os.environ.get("ADMIN_PHONE", "")

    # Секрет для проверки запросов от телефонной платформы.
    WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")

    # Рабочие часы по умолчанию; у мастера могут быть свои (в таблице masters).
    WORK_START_HOUR = int(os.environ.get("WORK_START_HOUR", 9))
    WORK_END_HOUR = int(os.environ.get("WORK_END_HOUR", 21))
    SLOT_STEP_MINUTES = int(os.environ.get("SLOT_STEP_MINUTES", 30))
    SLOT_SEARCH_DAYS = int(os.environ.get("SLOT_SEARCH_DAYS", 7))

    @classmethod
    def validate_required_settings(cls) -> None:
        required = [
            "BASE_URL",
            "GOOGLE_SERVICE_ACCOUNT_FILE",
            "ADMIN_PHONE",
        ]

        missing = []
        for key in required:
            value = str(getattr(cls, key, "") or "").strip()
            if not value or value.startswith("your_") or "your-domain" in value:
                missing.append(key)

        if missing:
            raise RuntimeError("Заполните .env: " + ", ".join(missing))

        secret = cls.WEBHOOK_SECRET.strip()
        if not secret or secret.lower().startswith("change_me") or len(secret) < 16:
            raise RuntimeError(
                "WEBHOOK_SECRET не задан или слишком слабый: нужна случайная строка от 16 символов"
            )

        if not os.path.isfile(cls.GOOGLE_SERVICE_ACCOUNT_FILE):
            raise RuntimeError(f"Файл сервис-аккаунта не найден: {cls.GOOGLE_SERVICE_ACCOUNT_FILE}")

        if not (0 <= cls.WORK_START_HOUR < cls.WORK_END_HOUR <= 24):
            raise RuntimeError(f"Некорректные рабочие часы: {cls.WORK_START_HOUR}-{cls.WORK_END_HOUR}")

        if cls.SLOT_STEP_MINUTES <= 0:
            raise RuntimeError("SLOT_STEP_MINUTES должен быть больше 0.")

        if cls.SLOT_SEARCH_DAYS <= 0:
            raise RuntimeError("SLOT_SEARCH_DAYS должен быть больше 0.")

        try:
            ZoneInfo(cls.SALON_TIMEZONE)
        except Exception as e:
            raise RuntimeError(f"Некорректный SALON_TIMEZONE={cls.SALON_TIMEZONE}") from e