
# ============================================================
# ИМПОРТЫ И НАСТРОЙКИ
# ============================================================

import os
import threading
from typing import Optional, Dict, Any, List
import yaml
from datetime import datetime, timedelta, timezone


EXPIRE_AT_MIDNIGHT = False


# ============================================================
# БЛОК 1 - РАБОТА СО ВРЕМЕНЕМ
# ============================================================

# Часовой пояс для хранения времени выдачи купонов.
LOCAL_TZ = timezone(timedelta(hours=3))


# 1.1 - Возвращает текущее время в GMT+3.
def now_local_str() -> str:
    return datetime.now(LOCAL_TZ).isoformat(
        timespec="seconds"
    )


# 1.2 - Приводит сохранённое время к GMT+3.
def _local_date_time(value):
    dt = datetime.fromisoformat(str(value))

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=LOCAL_TZ)

    return dt.astimezone(LOCAL_TZ)


# 1.3 - Получает календарную дату из сохранённого времени.
def _local_date(value):
    return _local_date_time(value).date()


# ============================================================
# БЛОК 2 - РАБОТА С YAML-ФАЙЛАМИ
# ============================================================

_lock = threading.Lock()


# 2.1 - Загружает данные из YAML-файла.
def _load(path: str, default):
    if not os.path.exists(path):
        return default

    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)

    # Проверяем структуру перед использованием данных.
    if not isinstance(data, dict):
        raise ValueError(
            f"Некорректная структура YAML: {path}"
        )

    for key in default:
        if key not in data or not isinstance(data[key], list):
            raise ValueError(
                f"Некорректный раздел {key}: {path}"
            )

        if any(not isinstance(item, dict) for item in data[key]):
            raise ValueError(
                f"Некорректные записи раздела {key}: {path}"
            )

    return data


# 2.2 - Сохраняет данные через временный файл.
def _save(path: str, data):
    # Создаём каталог, если он ещё не существует.
    directory = os.path.dirname(os.path.abspath(path))

    os.makedirs(directory, exist_ok=True)

    tmp = path + ".tmp"

    # Атомарная замена основного файла.
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            yaml.safe_dump(
                data,
                f,
                allow_unicode=True,
                sort_keys=False,
            )

        os.replace(tmp, path)

    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)

            except OSError:
                pass


# ============================================================
# БЛОК 3 - ХРАНИЛИЩЕ ПОЛЬЗОВАТЕЛЕЙ
# ============================================================

class UsersStorage:

    # 3.1 - Инициализирует хранилище пользователей.
    def __init__(self, path: str):
        self.path = path

        with _lock:
            if not os.path.exists(path):
                _save(
                    path,
                    {"users": []},
                )

    # 3.2 - Находит пользователя по Telegram ID.
    def get_by_tg(
        self,
        tg_id: int,
    ) -> Optional[Dict[str, Any]]:

        with _lock:
            data = _load(
                self.path,
                {"users": []},
            )

        for u in data.get("users", []):
            if int(u.get("telegram_id")) == int(tg_id):
                return u

        return None

    # 3.3 - Находит пользователя по email.
    def get_by_email(
        self,
        email: str,
    ) -> Optional[Dict[str, Any]]:

        email = email.lower().strip()

        with _lock:
            data = _load(
                self.path,
                {"users": []},
            )

        for u in data.get("users", []):
            stored_email = str(
                u.get("email", "")
            ).lower().strip()

            if stored_email == email:
                return u

        return None

    # 3.4 - Добавляет пользователя с проверкой уникальности.
    def add_user(
        self,
        telegram_id: int,
        email: str,
        role: str = "user",
    ):
        return self.add_user_unique(
            telegram_id,
            email,
            role,
        )

    # 3.5 - Проверяет уникальность и сохраняет пользователя.
    def add_user_unique(
        self,
        telegram_id: int,
        email: str,
        role: str = "user",
    ) -> str:

        telegram_id = int(telegram_id)
        email = email.lower().strip()

        with _lock:
            data = _load(
                self.path,
                {"users": []},
            )

            users = data.setdefault(
                "users",
                [],
            )

            # 1) Проверка уникальности Telegram ID.
            for u in users:
                if int(u.get("telegram_id")) == telegram_id:
                    return "tg_exists"

            # 2) Проверка уникальности email.
            for u in users:
                stored_email = str(
                    u.get("email", "")
                ).lower().strip()

                if stored_email == email:
                    return "email_exists"

            # 3) Сохранение нового пользователя.
            users.append({
                "telegram_id": telegram_id,
                "email": email,
                "role": role,
            })

            _save(self.path, data)

            return "ok"

    # 3.6 - Обновляет email существующего пользователя.
    def update_email(
        self,
        telegram_id: int,
        email: str,
    ):
        telegram_id = int(telegram_id)
        email = email.lower().strip()

        with _lock:
            data = _load(
                self.path,
                {"users": []},
            )

            users = data.get(
                "users",
                [],
            )

            # 1) Проверка, что email не занят другим пользователем.
            for u in users:
                stored_email = str(
                    u.get("email", "")
                ).lower().strip()

                if (
                    stored_email == email
                    and int(u.get("telegram_id")) != telegram_id
                ):
                    return "email_exists"

            # 2) Обновление email пользователя.
            for u in users:
                if int(u.get("telegram_id")) == telegram_id:
                    u["email"] = email

                    _save(self.path, data)

                    return "ok"

            return "not_found"




# ============================================================
# БЛОК 4 - ХРАНИЛИЩЕ КУПОНОВ
# ============================================================

class CouponsStorage:

    # 4.1 - Инициализирует хранилище купонов.
    def __init__(self, path: str):
        self.path = path

        with _lock:
            if not os.path.exists(path):
                _save(
                    path,
                    {"coupons": []},
                )

    # 4.2 - Проверяет наличие купона за указанный день.
    @staticmethod
    def _has_daily_coupon(
        coupons,
        telegram_id,
        day,
        email=None,
        skip=None,
    ) -> bool:

        telegram_id = int(telegram_id)

        if email:
            email = email.lower().strip()

        for c in coupons:
            if c is skip:
                continue

            stored_tg = int(
                c.get("telegram_id", 0) or 0
            )

            stored_email = str(
                c.get("email", "")
            ).lower().strip()

            # Проверка владельца по Telegram ID или email.
            same_tg = stored_tg == telegram_id

            same_email = bool(
                email and stored_email == email
            )

            if not (same_tg or same_email):
                continue

            issued_at = c.get("issued_at", "")

            if not issued_at:
                if c.get("status") == "reserved":
                    continue

                raise ValueError(
                    "У купона отсутствует дата выдачи"
                )

            if _local_date(issued_at) == day:
                return True

        return False

    # 4.3 - Определяет следующий свободный номер купона.
    @staticmethod
    def _get_next_number(coupons) -> str:
        max_n = 0

        for c in coupons:
            num = str(
                c.get("number", "")
            )

            if num.isdigit():
                max_n = max(
                    max_n,
                    int(num),
                )

        return f"{max_n + 1:04d}"

    # 4.4 - Добавляет купон с проверкой дневного лимита.
    def add(
        self,
        number: str,
        telegram_id: int,
        email: str,
    ) -> Dict[str, Any]:

        telegram_id = int(telegram_id)
        email = email.lower().strip()

        with _lock:
            data = _load(
                self.path,
                {"coupons": []},
            )

            coupons = data.setdefault(
                "coupons",
                [],
            )

            issued_at = now_local_str()
            today = _local_date(issued_at)

            # 1) Проверка уникальности номера.
            if any(
                c.get("number") == number
                for c in coupons
            ):
                raise ValueError(
                    f"Купон {number} уже существует"
                )

            # 2) Проверка дневного лимита пользователя.
            if self._has_daily_coupon(
                coupons,
                telegram_id,
                today,
                email,
            ):
                raise ValueError(
                    "Пользователь уже получал купон сегодня"
                )

            # 3) Сохранение нового купона.
            record = {
                "number": number,
                "telegram_id": telegram_id,
                "email": email,
                "issued_at": issued_at,
                "status": "issued",
            }

            coupons.append(record)

            _save(self.path, data)

            return dict(record)

    # 4.5 - Находит купон по номеру.
    def get_by_number(
        self,
        number: str,
    ) -> Optional[Dict[str, Any]]:

        with _lock:
            data = _load(
                self.path,
                {"coupons": []},
            )

        for c in data.get("coupons", []):
            if c.get("number") == number:
                return c

        return None

    # 4.6 - Резервирует следующий номер купона.
    def next_number(self) -> str:
        with _lock:
            data = _load(
                self.path,
                {"coupons": []},
            )

            coupons = data.setdefault(
                "coupons",
                [],
            )

            number = self._get_next_number(
                coupons
            )

            coupons.append({
                "number": number,
                "telegram_id": 0,
                "email": "",
                "issued_at": now_local_str(),
                "status": "reserved",
            })

            _save(self.path, data)

            return number

    # 4.7 - Проверяет дневной лимит и резервирует купон.
    def reserve_for_user(
        self,
        telegram_id: int,
        email: str,
    ) -> Optional[str]:

        telegram_id = int(telegram_id)
        email = email.lower().strip()

        with _lock:
            data = _load(
                self.path,
                {"coupons": []},
            )

            coupons = data.setdefault(
                "coupons",
                [],
            )

            issued_at = now_local_str()
            today = _local_date(issued_at)

            # 1) Проверка наличия купона за текущий день.
            if self._has_daily_coupon(
                coupons,
                telegram_id,
                today,
                email,
            ):
                return None

            # 2) Получение следующего номера.
            number = self._get_next_number(
                coupons
            )

            # 3) Резервирование номера за пользователем.
            coupons.append({
                "number": number,
                "telegram_id": telegram_id,
                "email": email,
                "issued_at": issued_at,
                "status": "reserved",
            })

            _save(self.path, data)

            return number

    # 4.8 - Завершает выдачу зарезервированного купона.
    def finalize_number(
        self,
        number: str,
        telegram_id: int,
        email: str,
        image_filename: Optional[str] = None,
    ) -> Dict[str, Any]:

        telegram_id = int(telegram_id)
        email = email.lower().strip()

        with _lock:
            data = _load(
                self.path,
                {"coupons": []},
            )

            coupons = data.get(
                "coupons",
                [],
            )

            issued_at = now_local_str()
            today = _local_date(issued_at)

            for c in coupons:
                if c.get("number") != number:
                    continue

                # 1) Проверка статуса резерва.
                if c.get("status") != "reserved":
                    raise RuntimeError(
                        f"Купон {number} уже был оформлен"
                    )

                # 2) Проверка владельца резерва.
                reserved_tg = int(
                    c.get("telegram_id", 0) or 0
                )

                reserved_email = str(
                    c.get("email", "")
                ).lower().strip()

                if reserved_tg not in (0, telegram_id):
                    raise RuntimeError(
                        "Резерв принадлежит другому пользователю"
                    )

                if reserved_email and reserved_email != email:
                    raise RuntimeError(
                        "Email владельца резерва не совпадает"
                    )

                # 3) Проверка даты резервирования.
                reserved_at = c.get("issued_at", "")

                if (
                    not reserved_at
                    or _local_date(reserved_at) != today
                ):
                    raise RuntimeError(
                        "Дата резервирования купона изменилась"
                    )

                # 4) Повторная проверка дневного лимита.
                if self._has_daily_coupon(
                    coupons,
                    telegram_id,
                    today,
                    email,
                    skip=c,
                ):
                    raise RuntimeError(
                        "Пользователь уже получал купон сегодня"
                    )

                # 5) Завершение выдачи купона.
                c["telegram_id"] = telegram_id
                c["email"] = email
                c["issued_at"] = issued_at
                c["status"] = "issued"

                # Ссылка на оригинальное изображение для кнопки «Мой купон».
                if image_filename is not None:
                    c["image_filename"] = image_filename

                _save(self.path, data)

                return dict(c)

            raise RuntimeError(
                f"Резерв {number} не найден"
            )

    # 4.9 - Освобождает номер незавершённого купона.
    def release_number(
        self,
        number: str,
    ) -> None:

        with _lock:
            data = _load(
                self.path,
                {"coupons": []},
            )

            coupons = data.get(
                "coupons",
                [],
            )

            # Удаляем только записи со статусом reserved.
            updated = [
                c for c in coupons
                if not (
                    c.get("number") == number
                    and c.get("status") == "reserved"
                )
            ]

            if len(updated) != len(coupons):
                data["coupons"] = updated

                _save(self.path, data)

    # 4.10 - Проверяет срок действия и погашает купон.
    def mark_used(
        self,
        number: str,
    ) -> str:

        with _lock:
            data = _load(
                self.path,
                {"coupons": []},
            )

            found = None

            for c in data.get("coupons", []):
                if c.get("number") == number:
                    found = c
                    break

            # 1) Проверка существования купона.
            if found is None:
                return "not_found"

            status = found.get(
                "status",
                "issued",
            )

            if status == "reserved":
                return "not_found"

            # 2) Проверка предыдущего погашения.
            if status == "used":
                return "already"

            if status == "expired":
                return "expired"

            if status != "issued":
                return "invalid_status"

            # 3) Проверка срока действия купона.
            if EXPIRE_AT_MIDNIGHT:
                issued_at = found.get(
                    "issued_at",
                    "",
                )

                today = datetime.now(
                    LOCAL_TZ
                ).date()

                if not issued_at:
                    return "invalid_status"

                if _local_date(issued_at) != today:
                    return "expired"

            # 4) Погашение купона.
            found["status"] = "used"

            _save(self.path, data)

            return "ok"

    # 4.11 - Проверяет существование номера купона.
    def exists(
        self,
        number: str,
    ) -> bool:

        with _lock:
            data = _load(
                self.path,
                {"coupons": []},
            )

        return any(
            c.get("number") == number
            for c in data.get("coupons", [])
        )

    # 4.12 - Возвращает все оформленные купоны.
    def list_all(self) -> List[Dict[str, Any]]:
        with _lock:
            data = _load(
                self.path,
                {"coupons": []},
            )

        return [
            c for c in data.get("coupons", [])
            if c.get("status") != "reserved"
        ]

    # 4.13 - Возвращает историю купонов пользователя.
    def list_for_user(
        self,
        telegram_id: int,
    ) -> List[Dict[str, Any]]:

        with _lock:
            data = _load(
                self.path,
                {"coupons": []},
            )

        return [
            c for c in data.get("coupons", [])
            if (
                int(c.get("telegram_id", 0) or 0)
                == int(telegram_id)
                and c.get("status") != "reserved"
            )
        ]

    # 4.14 - Проверяет наличие купона за текущий день.
    def has_today(
        self,
        telegram_id: int,
        email: Optional[str] = None,
    ) -> bool:

        with _lock:
            data = _load(
                self.path,
                {"coupons": []},
            )

            today = datetime.now(
                LOCAL_TZ
            ).date()

            return self._has_daily_coupon(
                data.get("coupons", []),
                telegram_id,
                today,
                email,
            )

    # 4.15 - Возвращает купоны за указанный месяц.
    def list_for_month(
        self,
        month: int,
    ) -> List[Dict[str, Any]]:

        with _lock:
            data = _load(
                self.path,
                {"coupons": []},
            )

        result = []

        for c in data.get("coupons", []):
            if c.get("status") == "reserved":
                continue

            issued = str(
                c.get("issued_at", "")
            )

            try:
                m = int(issued[5:7])

            except (ValueError, IndexError):
                continue

            if m == month:
                result.append(c)

        return result

    # 4.16 - Находит сегодняшний купон только его владельца.
    def get_today_for_user(
        self,
        telegram_id: int,
    ) -> Optional[Dict[str, Any]]:
        telegram_id = int(telegram_id)

        with _lock:
            data = _load(self.path, {"coupons": []})
            today = datetime.now(LOCAL_TZ).date()
            matches = []

            for c in data.get("coupons", []):
                # Email может совпадать у старых дублей.
                # Изображение выдаём только исходному Telegram ID.
                if int(c.get("telegram_id", 0) or 0) != telegram_id:
                    continue

                if c.get("status") == "reserved":
                    continue

                issued_at = c.get("issued_at")

                if not issued_at:
                    continue

                if _local_date(issued_at) == today:
                    matches.append(c)

            if not matches:
                return None

            # При исторических дублях показываем один последний купон.
            latest = max(
                matches,
                key=lambda c: _local_date_time(c["issued_at"]),
            )

            return dict(latest)
