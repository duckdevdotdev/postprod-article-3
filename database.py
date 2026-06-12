from datetime import datetime, timezone
from sqlalchemy import (
    create_engine, Column, Integer, String, Boolean,
    DateTime, ForeignKey, Index, event, text,
)
from sqlalchemy.orm import declarative_base, sessionmaker, relationship
from config import Config


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


_is_sqlite = "sqlite" in Config.DATABASE_URL

engine = create_engine(
    Config.DATABASE_URL,
    connect_args={"check_same_thread": False} if _is_sqlite else {},
    pool_pre_ping=True,
)


# Под SQLite включаем WAL и таймаут на блокировку, иначе при параллельных
# звонках легко поймать "database is locked".
if _is_sqlite:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()


SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


class Client(Base):
    __tablename__ = "clients"

    id = Column(Integer, primary_key=True)
    phone = Column(String(20), nullable=False, unique=True, index=True)
    name = Column(String(100), nullable=True)

    created_at = Column(DateTime(timezone=True), default=utc_now)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


class Master(Base):
    __tablename__ = "masters"

    id = Column(Integer, primary_key=True)
    name = Column(String(100), nullable=False)
    calendar_id = Column(String(255), nullable=False)
    is_active = Column(Boolean, default=True)

    work_start_hour = Column(Integer, nullable=False, default=Config.WORK_START_HOUR)
    work_end_hour = Column(Integer, nullable=False, default=Config.WORK_END_HOUR)


class BeautyService(Base):
    __tablename__ = "beauty_services"

    id = Column(Integer, primary_key=True)
    name = Column(String(100), nullable=False, unique=True)
    duration_minutes = Column(Integer, nullable=False)


class Appointment(Base):
    __tablename__ = "appointments"

    id = Column(Integer, primary_key=True)

    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False)
    master_id = Column(Integer, ForeignKey("masters.id"), nullable=False)
    service_id = Column(Integer, ForeignKey("beauty_services.id"), nullable=False)

    client_phone = Column(String(20), nullable=False, index=True)
    client_name = Column(String(100), nullable=True)

    service_name = Column(String(100), nullable=False)
    master_name = Column(String(100), nullable=False)

    starts_at = Column(DateTime(timezone=True), nullable=False)
    ends_at = Column(DateTime(timezone=True), nullable=False)

    status = Column(String(30), default="active")
    google_calendar_id = Column(String(255), nullable=False)
    calendar_event_id = Column(String(255), nullable=True)

    # Ключ идемпотентности: защищает от повторного создания записи, если
    # телефонная платформа ретраит один и тот же запрос.
    idempotency_key = Column(String(80), nullable=True)

    created_at = Column(DateTime(timezone=True), default=utc_now)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)

    client = relationship("Client")
    master = relationship("Master")
    service = relationship("BeautyService")

    __table_args__ = (
        # Индекс защищает от дубля с тем же мастером и временем начала.
        # Пересекающиеся интервалы проверяются через календарь перед созданием записи.
        Index(
            "uq_appt_active_slot",
            "master_id", "starts_at",
            unique=True,
            sqlite_where=text("status = 'active'"),
            postgresql_where=text("status = 'active'"),
        ),
        # Уникальность ключа идемпотентности (несколько NULL допускаются).
        Index(
            "uq_appt_idem",
            "idempotency_key",
            unique=True,
            sqlite_where=text("idempotency_key IS NOT NULL"),
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
    )


class CallRecord(Base):
    __tablename__ = "call_records"

    id = Column(Integer, primary_key=True)

    phone = Column(String(20), nullable=False, index=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=True)
    client_name = Column(String(100), nullable=True)

    intent = Column(String(50), nullable=True)

    service_name = Column(String(100), nullable=True)
    master_name = Column(String(100), nullable=True)
    selected_time = Column(DateTime(timezone=True), nullable=True)

    appointment_id = Column(Integer, ForeignKey("appointments.id"), nullable=True)
    google_calendar_id = Column(String(255), nullable=True)
    calendar_event_id = Column(String(255), nullable=True)

    status = Column(String(50), default="started")
    call_result = Column(String(50), nullable=True)
    transfer_reason = Column(String(255), nullable=True)

    created_at = Column(DateTime(timezone=True), default=utc_now)
    updated_at = Column(DateTime(timezone=True), default=utc_now, onupdate=utc_now)


def _sqlite_migrate() -> None:
    # create_all() добавляет колонки и индексы только при создании таблицы,
    # поэтому для уже существующей SQLite-базы добавляем их вручную.
    # Для Postgres используйте Alembic.
    if not _is_sqlite:
        return

    with engine.begin() as conn:
        masters_cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(masters)").fetchall()}
        if "work_start_hour" not in masters_cols:
            conn.exec_driver_sql(
                f"ALTER TABLE masters ADD COLUMN work_start_hour INTEGER NOT NULL DEFAULT {int(Config.WORK_START_HOUR)}"
            )
        if "work_end_hour" not in masters_cols:
            conn.exec_driver_sql(
                f"ALTER TABLE masters ADD COLUMN work_end_hour INTEGER NOT NULL DEFAULT {int(Config.WORK_END_HOUR)}"
            )

        appt_cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(appointments)").fetchall()}
        if "idempotency_key" not in appt_cols:
            conn.exec_driver_sql("ALTER TABLE appointments ADD COLUMN idempotency_key VARCHAR(80)")

        conn.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_appt_active_slot "
            "ON appointments(master_id, starts_at) WHERE status='active'"
        )
        conn.exec_driver_sql(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_appt_idem "
            "ON appointments(idempotency_key) WHERE idempotency_key IS NOT NULL"
        )


def init_db():
    Base.metadata.create_all(bind=engine)
    _sqlite_migrate()

    db = SessionLocal()
    try:
        if db.query(Master).count() == 0:
            db.add_all([
                Master(
                    name="Анна",
                    calendar_id="anna_master_calendar_id@group.calendar.google.com",
                ),
                Master(
                    name="Мария",
                    calendar_id="maria_master_calendar_id@group.calendar.google.com",
                ),
            ])
            db.commit()

        if db.query(BeautyService).count() == 0:
            db.add_all([
                BeautyService(name="Стрижка", duration_minutes=60),
                BeautyService(name="Маникюр", duration_minutes=90),
                BeautyService(name="Окрашивание", duration_minutes=180),
            ])
            db.commit()

        if db.query(Client).count() == 0:
            db.add(
                Client(
                    phone="79991112233",
                    name="Елена",
                )
            )
            db.commit()

    finally:
        db.close()