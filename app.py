import hmac
import logging
import re
import threading
from functools import wraps
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import Flask, request, jsonify
from sqlalchemy.exc import IntegrityError

from config import Config
from database import (
    SessionLocal,
    init_db,
    Client,
    Master,
    BeautyService,
    Appointment,
    CallRecord,
)
from services.google_calendar_client import GoogleCalendarClient


logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("BeautySalonApp")

app = Flask(__name__)
app.config.from_object(Config)

Config.validate_required_settings()
init_db()

calendar_client = GoogleCalendarClient()


# Сериализуем "проверка слота -> создание записи" по мастеру в пределах одного
# процесса. Уникальный индекс в БД защищает от дублей с одинаковым временем
# начала, а лок снижает риск пересекающихся записей внутри одного воркера.
_master_locks: dict[int, threading.Lock] = {}
_master_locks_guard = threading.Lock()


def master_lock(master_id: int) -> threading.Lock:
    with _master_locks_guard:
        lock = _master_locks.get(master_id)
        if lock is None:
            lock = threading.Lock()
            _master_locks[master_id] = lock
        return lock


def require_secret(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        provided = request.headers.get("X-Webhook-Secret", "")
        if not Config.WEBHOOK_SECRET or not hmac.compare_digest(provided, Config.WEBHOOK_SECRET):
            return jsonify({"error": "unauthorized"}), 401
        return view(*args, **kwargs)
    return wrapper


def read_json_object():
    data = request.get_json(silent=True)

    if data is None:
        return {}

    if not isinstance(data, dict):
        return None

    return data


def normalize_phone(phone: str) -> str | None:
    if not phone:
        return None

    digits = re.sub(r"\D", "", str(phone))

    if digits.startswith("8") and len(digits) == 11:
        digits = "7" + digits[1:]

    if len(digits) == 11 and digits.startswith("7"):
        return digits

    return None


def parse_datetime(value: str) -> datetime | None:
    if not value:
        return None

    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None

    if parsed.tzinfo is None:
        salon_tz = ZoneInfo(Config.SALON_TIMEZONE)
        parsed = parsed.replace(tzinfo=salon_tz)

    return parsed.astimezone(timezone.utc)


def format_datetime(value: datetime) -> str:
    salon_tz = ZoneInfo(Config.SALON_TIMEZONE)

    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)

    local = value.astimezone(salon_tz)
    # Год добавляем, только если запись не в текущем году.
    if local.year != datetime.now(salon_tz).year:
        return local.strftime("%d.%m.%Y в %H:%M")
    return local.strftime("%d.%m в %H:%M")


def parse_positive_int(value) -> int | None:
    if value in (None, ""):
        return None

    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None

    if parsed <= 0:
        return None

    return parsed


def parse_attempt(value) -> int:
    try:
        attempt = int(value or 1)
    except (TypeError, ValueError):
        return 1

    return max(attempt, 1)


def is_future_time(value: datetime) -> bool:
    return value > datetime.now(timezone.utc)


def get_or_create_client(db, phone: str) -> Client:
    client = db.query(Client).filter_by(phone=phone).first()

    if client:
        return client

    client = Client(phone=phone)
    db.add(client)
    db.commit()

    return client


def find_service(db, service_name: str) -> BeautyService | None:
    if not service_name:
        return None

    return db.query(BeautyService).filter(
        BeautyService.name.ilike(service_name.strip())
    ).first()


def find_master(db, master_name: str) -> Master | None:
    if not master_name:
        return None

    return db.query(Master).filter(
        Master.name.ilike(master_name.strip()),
        Master.is_active.is_(True),
    ).first()


# Активной считаем запись, которая ещё не закончилась, чтобы идущую сейчас
# запись тоже можно было найти и перенести.
def get_active_appointments(db, phone: str) -> list[Appointment]:
    return db.query(Appointment).filter(
        Appointment.client_phone == phone,
        Appointment.status == "active",
        Appointment.ends_at >= datetime.now(timezone.utc),
    ).order_by(Appointment.starts_at.asc()).all()


def get_active_appointment(db, phone: str) -> Appointment | None:
    items = get_active_appointments(db, phone)
    return items[0] if items else None


# Однозначно выбираем запись для переноса/отмены: по id, либо единственную
# активную; при нескольких просим уточнить.
def resolve_appointment(db, phone: str, appointment_id: int | None):
    actives = get_active_appointments(db, phone)

    if appointment_id:
        for a in actives:
            if a.id == appointment_id:
                return "ok", a
        return "not_found", None

    if not actives:
        return "not_found", None

    if len(actives) > 1:
        return "ambiguous", actives

    return "ok", actives[0]


def work_hours(master: Master) -> tuple[int, int]:
    return (
        master.work_start_hour or Config.WORK_START_HOUR,
        master.work_end_hour or Config.WORK_END_HOUR,
    )


# Ответ "слот занят" с альтернативами; пустой список альтернатив переводит на
# администратора, а не отдаёт фразу с дыркой.
def busy_response(master: Master, preferred: datetime, duration_minutes: int,
                  status: str, prefix: str) -> dict:
    ws, we = work_hours(master)
    try:
        slots = calendar_client.find_nearest_free_slots(
            calendar_id=master.calendar_id,
            preferred_start=preferred,
            duration_minutes=duration_minutes,
            limit=2,
            work_start_hour=ws,
            work_end_hour=we,
        )
    except Exception as e:
        logger.error("Ошибка поиска слотов: %s", e)
        slots = []

    if not slots:
        return {
            "status": "manual_check",
            "phrase": "Не нашёл близкого свободного времени. Перевожу на администратора.",
            "transfer_phone": Config.ADMIN_PHONE,
        }

    labels = " или ".join(format_datetime(s) for s in slots)
    return {
        "status": status,
        "phrase": f"{prefix} {labels}.",
        "alternatives": [
            {"start_time": s.isoformat(), "label": format_datetime(s)} for s in slots
        ],
    }


def confirmed_payload(appointment: Appointment) -> dict:
    return {
        "status": "confirmed",
        "phrase": (
            f"Готово. Вы записаны на {appointment.service_name} "
            f"к мастеру {appointment.master_name} на {format_datetime(appointment.starts_at)}."
        ),
        "appointment_id": appointment.id,
        "calendar_event_id": appointment.calendar_event_id,
    }


@app.route("/healthz")
def healthz():
    return jsonify({"status": "ok"}), 200


@app.route("/webhook/voice/incoming-call", methods=["POST"])
@require_secret
def incoming_call():
    data = read_json_object()

    if data is None:
        return jsonify({"error": "json_body_must_be_object"}), 400

    phone = normalize_phone(data.get("phone"))

    if not phone:
        return jsonify({"error": "invalid_phone"}), 400

    db = SessionLocal()
    try:
        # "Клиент найден" = номер уже есть в базе, а не "у него заполнено имя".
        existing = db.query(Client).filter_by(phone=phone).first()
        client_found = existing is not None
        client = existing or get_or_create_client(db, phone)

        call_record = CallRecord(
            phone=phone,
            client_id=client.id,
            client_name=client.name,
            status="started",
        )
        db.add(call_record)
        db.commit()

        has_active = get_active_appointment(db, phone) is not None

        # Вариант "перенести" предлагаем, только если есть что переносить.
        if client.name and has_active:
            phrase = f"{client.name}, здравствуйте. Хотите записаться, перенести запись или соединить с администратором?"
        elif client.name:
            phrase = f"{client.name}, здравствуйте. Хотите записаться или соединить с администратором?"
        elif has_active:
            phrase = "Здравствуйте. Хотите записаться, перенести запись или соединить с администратором?"
        else:
            phrase = "Здравствуйте. Хотите записаться или соединить с администратором?"

        return jsonify({
            "call_id": call_record.id,
            "client_found": client_found,
            "client_name": client.name,
            "has_active_appointment": has_active,
            "phrase": phrase,
            "next_step": "recognize_intent",
        }), 200

    finally:
        db.close()


@app.route("/webhook/voice/intent", methods=["POST"])
@require_secret
def recognize_intent():
    data = read_json_object()

    if data is None:
        return jsonify({"status": "ignored", "reason": "json_body_must_be_object"}), 200

    call_id = data.get("call_id")
    phone = normalize_phone(data.get("phone"))
    intent = str(data.get("intent") or "").strip().lower()
    attempt = parse_attempt(data.get("attempt"))

    db = SessionLocal()
    try:
        call_record = db.query(CallRecord).filter_by(id=call_id).first() if call_id else None

        if call_record:
            call_record.intent = intent
            db.commit()

        if intent in {"book", "booking", "запись", "записаться"}:
            return jsonify({
                "status": "ok",
                "branch": "booking",
                "phrase": "На какую услугу хотите записаться?",
                "next_step": "collect_service",
            }), 200

        if intent in {"reschedule", "cancel", "перенос", "отмена", "перенести", "отменить"}:
            if not phone:
                return jsonify({
                    "status": "transfer_to_admin",
                    "phrase": "Перевожу на администратора, он поможет быстрее.",
                    "transfer_phone": Config.ADMIN_PHONE,
                }), 200

            actives = get_active_appointments(db, phone)

            if not actives:
                if call_record:
                    call_record.status = "transfer_to_admin"
                    call_record.call_result = "transfer"
                    call_record.transfer_reason = "active_appointment_not_found"
                    db.commit()

                return jsonify({
                    "status": "transfer_to_admin",
                    "phrase": "Я не нашёл активной записи. Перевожу на администратора, он поможет быстрее.",
                    "transfer_phone": Config.ADMIN_PHONE,
                }), 200

            if len(actives) > 1:
                options = "; ".join(
                    f"{a.service_name} к мастеру {a.master_name} на {format_datetime(a.starts_at)}"
                    for a in actives
                )
                return jsonify({
                    "status": "need_appointment_id",
                    "branch": "change_appointment",
                    "phrase": f"У вас несколько записей: {options}. Какую перенести или отменить?",
                    "appointments": [
                        {
                            "appointment_id": a.id,
                            "service_name": a.service_name,
                            "master_name": a.master_name,
                            "start_time": a.starts_at.isoformat(),
                        }
                        for a in actives
                    ],
                    "next_step": "confirm_change_type",
                }), 200

            appointment = actives[0]
            return jsonify({
                "status": "ok",
                "branch": "change_appointment",
                "appointment_id": appointment.id,
                "phrase": f"Нашёл запись: {appointment.service_name} к мастеру {appointment.master_name} на {format_datetime(appointment.starts_at)}. Хотите перенести или отменить?",
                "next_step": "confirm_change_type",
            }), 200

        if intent in {"admin", "administrator", "администратор", "оператор"}:
            if call_record:
                call_record.status = "transfer_to_admin"
                call_record.call_result = "transfer"
                call_record.transfer_reason = "client_requested_admin"
                db.commit()

            return jsonify({
                "status": "transfer_to_admin",
                "phrase": "Соединяю с администратором. Ожидайте...",
                "transfer_phone": Config.ADMIN_PHONE,
            }), 200

        # Лестница повторов: 1-я попытка — переспрос, 2-я — "одним словом",
        # 3-я и далее — перевод на администратора.
        MAX_ATTEMPTS = 3
        if attempt >= MAX_ATTEMPTS:
            if call_record:
                call_record.status = "transfer_to_admin"
                call_record.call_result = "transfer"
                call_record.transfer_reason = "intent_not_recognized"
                db.commit()

            return jsonify({
                "status": "transfer_to_admin",
                "phrase": "Перевожу на администратора, он поможет быстрее.",
                "transfer_phone": Config.ADMIN_PHONE,
            }), 200

        if attempt == 1:
            phrase = "Можете повторить? Вас записать, перенести запись или соединить с администратором?"
        else:  # attempt == 2
            phrase = "Скажите одним словом: запись, перенос или администратор."

        return jsonify({
            "status": "retry",
            "phrase": phrase,
            "next_step": "recognize_intent",
            "attempt": attempt + 1,
        }), 200

    finally:
        db.close()


@app.route("/api/v1/booking/check-slot", methods=["POST"])
@require_secret
def check_slot():
    data = read_json_object()

    if data is None:
        return jsonify({"error": "json_body_must_be_object"}), 400

    service_name = str(data.get("service_name") or "").strip()
    master_name = str(data.get("master_name") or "").strip()
    start_at = parse_datetime(data.get("start_time"))

    if not service_name or not master_name or not start_at:
        return jsonify({"error": "invalid_params"}), 400

    if not is_future_time(start_at):
        return jsonify({"error": "time_must_be_in_future"}), 400

    db = SessionLocal()
    try:
        service = find_service(db, service_name)
        master = find_master(db, master_name)

        if not service:
            return jsonify({
                "status": "unknown_service",
                "phrase": "Я не нашёл такую услугу. Повторите, пожалуйста, название услуги.",
            }), 200

        if not master:
            return jsonify({
                "status": "unknown_master",
                "phrase": "Я не нашёл такого мастера. Назовите другого мастера или скажите администратор.",
            }), 200

        # Ошибки Google API не должны ронять сценарий 500-кой.
        try:
            is_free = calendar_client.is_slot_free(
                calendar_id=master.calendar_id,
                start_at=start_at,
                duration_minutes=service.duration_minutes,
            )
        except Exception as e:
            logger.error("Ошибка проверки слота: %s", e)
            return jsonify({
                "status": "manual_check",
                "phrase": "Не получилось проверить расписание. Перевожу на администратора.",
                "transfer_phone": Config.ADMIN_PHONE,
            }), 200

        if is_free:
            return jsonify({
                "status": "free",
                "phrase": f"Есть свободное время у {master.name} на {format_datetime(start_at)}. Записать вас?",
                "service_name": service.name,
                "master_name": master.name,
                "start_time": start_at.isoformat(),
            }), 200

        return jsonify(busy_response(
            master, start_at, service.duration_minutes,
            status="busy", prefix="На это время занято. Могу предложить",
        )), 200

    finally:
        db.close()


@app.route("/api/v1/booking/confirm", methods=["POST"])
@require_secret
def confirm_booking():
    data = read_json_object()

    if data is None:
        return jsonify({"error": "json_body_must_be_object"}), 400

    phone = normalize_phone(data.get("phone"))
    call_id = data.get("call_id")
    client_name = str(data.get("client_name") or "").strip() or None
    service_name = str(data.get("service_name") or "").strip()
    master_name = str(data.get("master_name") or "").strip()
    start_at = parse_datetime(data.get("start_time"))
    idem_key = str(data.get("idempotency_key") or "").strip() or None

    if not phone or not service_name or not master_name or not start_at:
        return jsonify({"error": "invalid_params"}), 400

    if not is_future_time(start_at):
        return jsonify({"error": "time_must_be_in_future"}), 400

    db = SessionLocal()
    try:
        # Повтор того же запроса возвращает прежний результат, а не дубль.
        if idem_key:
            existing = db.query(Appointment).filter_by(idempotency_key=idem_key).first()
            if existing:
                return jsonify(confirmed_payload(existing)), 200

        client = get_or_create_client(db, phone)

        if client_name and not client.name:
            client.name = client_name
            db.commit()

        service = find_service(db, service_name)
        master = find_master(db, master_name)

        if not service or not master:
            return jsonify({
                "status": "manual_check",
                "phrase": "Не получилось найти услугу или мастера. Перевожу на администратора.",
                "transfer_phone": Config.ADMIN_PHONE,
            }), 200

        with master_lock(master.id):
            is_free = calendar_client.is_slot_free(
                calendar_id=master.calendar_id,
                start_at=start_at,
                duration_minutes=service.duration_minutes,
            )

            if not is_free:
                return jsonify(busy_response(
                    master, start_at, service.duration_minutes,
                    status="slot_busy", prefix="Это время уже заняли. Могу предложить",
                )), 200

            # Сначала бронируем слот в БД (flush ловит коллизию по индексу),
            # и только потом создаём событие в календаре — чтобы при гонке не
            # осталось висящее событие без записи.
            appointment = Appointment(
                client_id=client.id,
                master_id=master.id,
                service_id=service.id,
                client_phone=phone,
                client_name=client.name,
                service_name=service.name,
                master_name=master.name,
                starts_at=start_at,
                ends_at=start_at + timedelta(minutes=service.duration_minutes),
                status="active",
                google_calendar_id=master.calendar_id,
                calendar_event_id=None,
                idempotency_key=idem_key,
            )
            db.add(appointment)

            try:
                db.flush()
            except IntegrityError:
                db.rollback()
                # Возможно, параллельно прилетел повтор с тем же idem_key.
                if idem_key:
                    existing = db.query(Appointment).filter_by(idempotency_key=idem_key).first()
                    if existing:
                        return jsonify(confirmed_payload(existing)), 200
                return jsonify(busy_response(
                    master, start_at, service.duration_minutes,
                    status="slot_busy", prefix="Это время уже заняли. Могу предложить",
                )), 200

            event_id = calendar_client.create_appointment_event(
                calendar_id=master.calendar_id,
                client_name=client.name,
                client_phone=phone,
                service_name=service.name,
                master_name=master.name,
                start_at=start_at,
                duration_minutes=service.duration_minutes,
            )
            appointment.calendar_event_id = event_id
            db.commit()

        if call_id:
            call_record = db.query(CallRecord).filter_by(id=call_id).first()
            if call_record:
                call_record.client_id = client.id
                call_record.client_name = client.name
                call_record.intent = "booking"
                call_record.service_name = service.name
                call_record.master_name = master.name
                call_record.selected_time = start_at
                call_record.appointment_id = appointment.id
                call_record.google_calendar_id = master.calendar_id
                call_record.calendar_event_id = appointment.calendar_event_id
                call_record.status = "appointment_created"
                call_record.call_result = "success"
                db.commit()

        return jsonify(confirmed_payload(appointment)), 200

    except Exception as e:
        db.rollback()
        logger.error("Ошибка подтверждения записи: %s", e)
        return jsonify({
            "status": "manual_check",
            "phrase": "Не получилось записать автоматически. Перевожу на администратора.",
            "transfer_phone": Config.ADMIN_PHONE,
        }), 200

    finally:
        db.close()


@app.route("/api/v1/booking/active", methods=["POST"])
@require_secret
def get_active_booking():
    data = read_json_object()

    if data is None:
        return jsonify({"error": "json_body_must_be_object"}), 400

    phone = normalize_phone(data.get("phone"))

    if not phone:
        return jsonify({"error": "invalid_phone"}), 400

    db = SessionLocal()
    try:
        actives = get_active_appointments(db, phone)

        if not actives:
            return jsonify({
                "status": "not_found",
                "phrase": "Я не нашёл активной записи. Перевожу на администратора.",
                "transfer_phone": Config.ADMIN_PHONE,
            }), 200

        appointment = actives[0]
        return jsonify({
            "status": "found",
            "count": len(actives),
            "appointment_id": appointment.id,
            "service_name": appointment.service_name,
            "master_name": appointment.master_name,
            "start_time": appointment.starts_at.isoformat(),
            "phrase": f"Нашёл запись: {appointment.service_name} к мастеру {appointment.master_name} на {format_datetime(appointment.starts_at)}.",
            "appointments": [
                {
                    "appointment_id": a.id,
                    "service_name": a.service_name,
                    "master_name": a.master_name,
                    "start_time": a.starts_at.isoformat(),
                }
                for a in actives
            ],
        }), 200

    finally:
        db.close()


@app.route("/api/v1/booking/cancel", methods=["POST"])
@require_secret
def cancel_booking():
    data = read_json_object()

    if data is None:
        return jsonify({"error": "json_body_must_be_object"}), 400

    phone = normalize_phone(data.get("phone"))
    call_id = data.get("call_id")
    appointment_id = parse_positive_int(data.get("appointment_id"))

    if data.get("appointment_id") and not appointment_id:
        return jsonify({"error": "invalid_appointment_id"}), 400

    if not phone:
        return jsonify({"error": "invalid_phone"}), 400

    db = SessionLocal()
    try:
        state, payload = resolve_appointment(db, phone, appointment_id)

        if state == "not_found":
            return jsonify({
                "status": "not_found",
                "phrase": "Я не нашёл активной записи. Перевожу на администратора.",
                "transfer_phone": Config.ADMIN_PHONE,
            }), 200

        if state == "ambiguous":
            options = "; ".join(
                f"{a.service_name} на {format_datetime(a.starts_at)}" for a in payload
            )
            return jsonify({
                "status": "need_appointment_id",
                "phrase": f"У вас несколько записей: {options}. Какую отменить?",
                "appointments": [
                    {
                        "appointment_id": a.id,
                        "service_name": a.service_name,
                        "master_name": a.master_name,
                        "start_time": a.starts_at.isoformat(),
                    }
                    for a in payload
                ],
            }), 200

        appointment = payload

        if appointment.calendar_event_id:
            try:
                calendar_client.delete_appointment_event(
                    calendar_id=appointment.google_calendar_id,
                    event_id=appointment.calendar_event_id,
                )
            except Exception as calendar_error:
                logger.error("Ошибка удаления события из календаря: %s", calendar_error)
                return jsonify({
                    "status": "manual_check",
                    "phrase": "Не получилось отменить запись автоматически. Перевожу на администратора.",
                    "transfer_phone": Config.ADMIN_PHONE,
                }), 200

        appointment.status = "cancelled"
        db.commit()

        if call_id:
            call_record = db.query(CallRecord).filter_by(id=call_id).first()
            if call_record:
                call_record.intent = "cancel"
                call_record.appointment_id = appointment.id
                call_record.google_calendar_id = appointment.google_calendar_id
                call_record.calendar_event_id = appointment.calendar_event_id
                call_record.status = "appointment_cancelled"
                call_record.call_result = "success"
                db.commit()

        return jsonify({
            "status": "cancelled",
            "phrase": "Готово. Запись отменена.",
        }), 200

    except Exception as e:
        db.rollback()
        logger.error("Ошибка отмены записи: %s", e)
        return jsonify({
            "status": "manual_check",
            "phrase": "Не получилось отменить запись автоматически. Перевожу на администратора.",
            "transfer_phone": Config.ADMIN_PHONE,
        }), 200

    finally:
        db.close()


@app.route("/api/v1/booking/reschedule", methods=["POST"])
@require_secret
def reschedule_booking():
    data = read_json_object()

    if data is None:
        return jsonify({"error": "json_body_must_be_object"}), 400

    phone = normalize_phone(data.get("phone"))
    call_id = data.get("call_id")
    appointment_id = parse_positive_int(data.get("appointment_id"))
    new_start_at = parse_datetime(data.get("new_start_time"))

    if data.get("appointment_id") and not appointment_id:
        return jsonify({"error": "invalid_appointment_id"}), 400

    if not phone or not new_start_at:
        return jsonify({"error": "invalid_params"}), 400

    if not is_future_time(new_start_at):
        return jsonify({"error": "time_must_be_in_future"}), 400

    db = SessionLocal()
    try:
        state, payload = resolve_appointment(db, phone, appointment_id)

        if state == "not_found":
            return jsonify({
                "status": "not_found",
                "phrase": "Я не нашёл активной записи. Перевожу на администратора.",
                "transfer_phone": Config.ADMIN_PHONE,
            }), 200

        if state == "ambiguous":
            options = "; ".join(
                f"{a.service_name} на {format_datetime(a.starts_at)}" for a in payload
            )
            return jsonify({
                "status": "need_appointment_id",
                "phrase": f"У вас несколько записей: {options}. Какую перенести?",
                "appointments": [
                    {
                        "appointment_id": a.id,
                        "service_name": a.service_name,
                        "master_name": a.master_name,
                        "start_time": a.starts_at.isoformat(),
                    }
                    for a in payload
                ],
            }), 200

        appointment = payload

        service = db.query(BeautyService).filter_by(id=appointment.service_id).first()
        master = db.query(Master).filter_by(id=appointment.master_id).first()

        if not service or not master or not appointment.calendar_event_id:
            return jsonify({
                "status": "manual_check",
                "phrase": "Не получилось проверить запись. Перевожу на администратора.",
                "transfer_phone": Config.ADMIN_PHONE,
            }), 200

        with master_lock(master.id):
            is_free = calendar_client.is_slot_free(
                calendar_id=master.calendar_id,
                start_at=new_start_at,
                duration_minutes=service.duration_minutes,
                ignore_event_id=appointment.calendar_event_id,
            )

            if not is_free:
                return jsonify(busy_response(
                    master, new_start_at, service.duration_minutes,
                    status="slot_busy", prefix="Это время занято. Могу предложить",
                )), 200

            # Сначала резервируем новый слот в БД, затем двигаем событие.
            appointment.starts_at = new_start_at
            appointment.ends_at = new_start_at + timedelta(minutes=service.duration_minutes)

            try:
                db.flush()
            except IntegrityError:
                db.rollback()
                return jsonify(busy_response(
                    master, new_start_at, service.duration_minutes,
                    status="slot_busy", prefix="Это время заняли. Могу предложить",
                )), 200

            try:
                calendar_client.update_appointment_event(
                    calendar_id=appointment.google_calendar_id,
                    event_id=appointment.calendar_event_id,
                    start_at=new_start_at,
                    duration_minutes=service.duration_minutes,
                )
            except Exception as calendar_error:
                db.rollback()
                logger.error("Ошибка обновления события в календаре: %s", calendar_error)
                return jsonify({
                    "status": "manual_check",
                    "phrase": "Не получилось перенести запись автоматически. Перевожу на администратора.",
                    "transfer_phone": Config.ADMIN_PHONE,
                }), 200

            db.commit()

        if call_id:
            call_record = db.query(CallRecord).filter_by(id=call_id).first()
            if call_record:
                call_record.intent = "reschedule"
                call_record.appointment_id = appointment.id
                call_record.service_name = appointment.service_name
                call_record.master_name = appointment.master_name
                call_record.selected_time = new_start_at
                call_record.google_calendar_id = appointment.google_calendar_id
                call_record.calendar_event_id = appointment.calendar_event_id
                call_record.status = "appointment_rescheduled"
                call_record.call_result = "success"
                db.commit()

        return jsonify({
            "status": "rescheduled",
            "phrase": f"Готово. Перенёс запись на {format_datetime(new_start_at)}.",
        }), 200

    except Exception as e:
        db.rollback()
        logger.error("Ошибка переноса записи: %s", e)
        return jsonify({
            "status": "manual_check",
            "phrase": "Не получилось перенести запись автоматически. Перевожу на администратора.",
            "transfer_phone": Config.ADMIN_PHONE,
        }), 200

    finally:
        db.close()


@app.route("/webhook/voice/finish", methods=["POST"])
@require_secret
def finish_call():
    data = read_json_object()

    if data is None:
        return jsonify({"status": "ignored"}), 200

    call_id = data.get("call_id")
    result = str(data.get("result") or "").strip() or "finished"
    transfer_reason = data.get("transfer_reason")

    db = SessionLocal()
    try:
        call_record = db.query(CallRecord).filter_by(id=call_id).first() if call_id else None

        if call_record:
            call_record.call_result = result

            if transfer_reason:
                call_record.transfer_reason = str(transfer_reason)

            if result == "transfer":
                call_record.status = "transfer_to_admin"
            elif result == "success":
                call_record.status = "finished"
            else:
                call_record.status = result

            db.commit()

        return jsonify({"status": "ok"}), 200

    finally:
        db.close()


if __name__ == "__main__":
    # Это dev-сервер Flask. В проде запускайте через gunicorn, например:
    #   gunicorn -w 1 --threads 8 -b 0.0.0.0:5000 app:app
    # SQLite не любит несколько процессов-писателей; для масштабирования — Postgres.
    app.run(host="0.0.0.0", port=Config.PORT, debug=Config.DEBUG)