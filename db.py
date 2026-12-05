"""
БД для составления школьного расписания.
Одна база данных = одна школа.
"""

import re
import sqlite3

# Формат времени в звонковом расписании: 'ЧЧ:ММ'.
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

# Дни недели храним числами 1..6, а для вывода используем эти названия.
DAYS = {1: "Пн", 2: "Вт", 3: "Ср", 4: "Чт", 5: "Пт", 6: "Сб"}

SCHEMA = """
-- Общие настройки школы (в таблице всегда одна строка с id = 1).
CREATE TABLE IF NOT EXISTS school (
    id              INTEGER PRIMARY KEY CHECK (id = 1),
    name            TEXT    NOT NULL,
    days_per_week   INTEGER NOT NULL DEFAULT 5 CHECK (days_per_week BETWEEN 5 AND 6),
    lessons_per_day INTEGER NOT NULL DEFAULT 7 CHECK (lessons_per_day BETWEEN 1 AND 10)
);

-- Звонковое расписание: во сколько начинается и заканчивается каждый урок.
CREATE TABLE IF NOT EXISTS bell_schedule (
    lesson_number INTEGER PRIMARY KEY CHECK (lesson_number >= 1),
    start_time    TEXT NOT NULL,   -- 'ЧЧ:ММ'
    end_time      TEXT NOT NULL
);

-- Предметы. difficulty - балл трудности по шкале СанПиН (1..13),
-- нужен, чтобы ставить сложные предметы в середину дня.
-- room_type - какой кабинет нужен (например, 'спортзал'); NULL - любой.
CREATE TABLE IF NOT EXISTS subjects (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT    NOT NULL UNIQUE,
    difficulty INTEGER NOT NULL DEFAULT 5 CHECK (difficulty BETWEEN 1 AND 13),
    room_type  TEXT
);

-- Кабинеты.
CREATE TABLE IF NOT EXISTS rooms (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    name      TEXT    NOT NULL UNIQUE,
    capacity  INTEGER NOT NULL DEFAULT 30 CHECK (capacity > 0),
    room_type TEXT    -- 'обычный', 'спортзал', 'кабинет информатики' и т.п.
);

-- Учителя.
CREATE TABLE IF NOT EXISTS teachers (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    full_name           TEXT    NOT NULL,
    max_lessons_per_day INTEGER NOT NULL DEFAULT 6 CHECK (max_lessons_per_day > 0)
);

-- Какие предметы может вести учитель.
CREATE TABLE IF NOT EXISTS teacher_subjects (
    teacher_id INTEGER NOT NULL REFERENCES teachers(id) ON DELETE CASCADE,
    subject_id INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    PRIMARY KEY (teacher_id, subject_id)
);

-- Когда учитель НЕ может вести уроки.
-- lesson_number = NULL означает, что занят весь день.
-- is_hard = 1 - жёсткий запрет, 0 - только пожелание (мягкое ограничение).
CREATE TABLE IF NOT EXISTS teacher_unavailability (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    teacher_id    INTEGER NOT NULL REFERENCES teachers(id) ON DELETE CASCADE,
    day           INTEGER NOT NULL CHECK (day BETWEEN 1 AND 6),
    lesson_number INTEGER CHECK (lesson_number >= 1),
    is_hard       INTEGER NOT NULL DEFAULT 0 CHECK (is_hard IN (0, 1)),
    UNIQUE (teacher_id, day, lesson_number)
);
-- UNIQUE выше не защищает от повторов, когда lesson_number = NULL
-- (в SQLite все NULL считаются разными), поэтому для запретов
-- "на весь день" нужен отдельный частичный уникальный индекс.
-- Сам индекс создаётся в Database._migrate() после удаления старых дублей.

-- Классы. max_lessons_per_day - дневная норма по СанПиН для этой параллели.
-- home_room_id - "свой" кабинет класса, если он есть.
CREATE TABLE IF NOT EXISTS classes (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    name                TEXT    NOT NULL UNIQUE,      -- '5А'
    grade               INTEGER NOT NULL CHECK (grade BETWEEN 1 AND 11),
    students_count      INTEGER NOT NULL DEFAULT 25 CHECK (students_count > 0),
    max_lessons_per_day INTEGER NOT NULL DEFAULT 6 CHECK (max_lessons_per_day > 0),
    home_room_id        INTEGER REFERENCES rooms(id) ON DELETE SET NULL
);

-- Учебный план: сколько часов в неделю класс изучает предмет и кто ведёт.
CREATE TABLE IF NOT EXISTS curriculum (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id       INTEGER NOT NULL REFERENCES classes(id)  ON DELETE CASCADE,
    subject_id     INTEGER NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    teacher_id     INTEGER REFERENCES teachers(id) ON DELETE SET NULL,
    hours_per_week INTEGER NOT NULL CHECK (hours_per_week BETWEEN 1 AND 10),
    UNIQUE (class_id, subject_id)
);

-- Уроки - готовое расписание.
-- в одно время у класса, у учителя и в кабинете может быть только один урок.
-- is_locked = 1 - урок закреплён вручную, генератор его не трогает.
-- Для предмета, учителя и кабинета стоит RESTRICT: база не даст молча
-- стереть уроки (в том числе закреплённые) при удалении записи.
-- Незакреплённые уроки удаляет сам метод Database.delete().
CREATE TABLE IF NOT EXISTS lessons (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    class_id      INTEGER NOT NULL REFERENCES classes(id)  ON DELETE CASCADE,
    subject_id    INTEGER NOT NULL REFERENCES subjects(id) ON DELETE RESTRICT,
    teacher_id    INTEGER NOT NULL REFERENCES teachers(id) ON DELETE RESTRICT,
    room_id       INTEGER NOT NULL REFERENCES rooms(id)    ON DELETE RESTRICT,
    day           INTEGER NOT NULL CHECK (day BETWEEN 1 AND 6),
    lesson_number INTEGER NOT NULL CHECK (lesson_number >= 1),
    is_locked     INTEGER NOT NULL DEFAULT 0 CHECK (is_locked IN (0, 1)),
    UNIQUE (class_id,   day, lesson_number),
    UNIQUE (teacher_id, day, lesson_number),
    UNIQUE (room_id,    day, lesson_number)
);

CREATE INDEX IF NOT EXISTS idx_lessons_day ON lessons(day, lesson_number);
"""


class Database:
    def __init__(self, path="schedule.db"):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self):
        """Доводит до порядка базы, созданные старой версией программы."""
        with self.conn:
            # Удаляем повторяющиеся запреты "на весь день", оставляя по одному
            # (если среди повторов был жёсткий, оставшийся запрет станет жёстким).
            self.conn.execute(
                "UPDATE teacher_unavailability SET is_hard = 1 "
                "WHERE lesson_number IS NULL AND EXISTS ("
                "  SELECT 1 FROM teacher_unavailability u2 "
                "  WHERE u2.teacher_id = teacher_unavailability.teacher_id "
                "    AND u2.day = teacher_unavailability.day "
                "    AND u2.lesson_number IS NULL AND u2.is_hard = 1)"
            )
            self.conn.execute(
                "DELETE FROM teacher_unavailability "
                "WHERE lesson_number IS NULL AND id NOT IN ("
                "  SELECT MIN(id) FROM teacher_unavailability "
                "  WHERE lesson_number IS NULL GROUP BY teacher_id, day)"
            )
            self.conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_unavailability_whole_day "
                "ON teacher_unavailability(teacher_id, day) WHERE lesson_number IS NULL"
            )

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def _execute(self, sql, params=()):
        with self.conn:
            return self.conn.execute(sql, params)

    def _insert(self, sql, params):
        return self._execute(sql, params).lastrowid

    def _fetch_all(self, sql, params=()):
        return [dict(row) for row in self.conn.execute(sql, params)]

    def _fetch_one(self, sql, params=()):
        row = self.conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    # Для этих таблиц в lessons есть ссылка: таблица -> столбец в lessons.
    _LESSON_REFS = {"subjects": "subject_id", "teachers": "teacher_id", "rooms": "room_id"}

    def delete(self, table, item_id):
        """
        Удаляет запись. Если удаляется предмет, учитель или кабинет, у которых
        есть закреплённые уроки, удаление запрещается: сначала эти уроки нужно
        открепить, перенести или удалить. Незакреплённые уроки удаляются вместе
        с записью - генератор их всё равно пересоздаст.
        """
        allowed = {"subjects", "rooms", "teachers", "classes",
                   "curriculum", "lessons", "teacher_unavailability"}
        if table not in allowed:
            raise ValueError(f"Нельзя удалять из таблицы {table}")
        column = self._LESSON_REFS.get(table)
        with self.conn:
            if column is not None:
                locked = self.conn.execute(
                    f"SELECT COUNT(*) FROM lessons WHERE {column} = ? AND is_locked = 1",
                    (item_id,),
                ).fetchone()[0]
                if locked:
                    raise ValueError(
                        f"Нельзя удалить запись: на неё ссылаются закреплённые уроки "
                        f"({locked} шт.). Сначала открепите, перенесите или удалите их."
                    )
                self.conn.execute(
                    f"DELETE FROM lessons WHERE {column} = ? AND is_locked = 0", (item_id,)
                )
            self.conn.execute(f"DELETE FROM {table} WHERE id = ?", (item_id,))

    def _check_time(self, day, lesson_number=None):
        """Проверяет, что день и номер урока входят в сетку школы."""
        school = self.get_school()
        if school is None:
            raise ValueError("Сначала задайте настройки школы (Database.set_school)")
        if not 1 <= day <= school["days_per_week"]:
            raise ValueError(
                f"День {day} вне учебной недели (дней в неделе: {school['days_per_week']})"
            )
        if lesson_number is not None and not 1 <= lesson_number <= school["lessons_per_day"]:
            raise ValueError(
                f"Урок №{lesson_number} вне сетки (уроков в день: {school['lessons_per_day']})"
            )

    def set_school(self, name, days_per_week=5, lessons_per_day=7):
        self._execute(
            "INSERT OR REPLACE INTO school (id, name, days_per_week, lessons_per_day) "
            "VALUES (1, ?, ?, ?)",
            (name, days_per_week, lessons_per_day),
        )

    def get_school(self):
        return self._fetch_one("SELECT * FROM school WHERE id = 1")

    def set_bell(self, lesson_number, start_time, end_time):
        self._check_time(1, lesson_number)
        for value in (start_time, end_time):
            if not TIME_RE.match(value):
                raise ValueError(f"Время '{value}' должно быть в формате ЧЧ:ММ")
        if start_time >= end_time:  # строки 'ЧЧ:ММ' сравниваются как время
            raise ValueError(f"Урок №{lesson_number}: начало должно быть раньше конца")
        self._execute(
            "INSERT OR REPLACE INTO bell_schedule VALUES (?, ?, ?)",
            (lesson_number, start_time, end_time),
        )

    def get_bells(self):
        return self._fetch_all("SELECT * FROM bell_schedule ORDER BY lesson_number")

    def check_bells(self):
        """
        Проверяет звонковое расписание по настройкам школы.
        Возвращает список проблем (пустой, если всё в порядке).
        """
        school = self.get_school()
        if school is None:
            return ["не заданы настройки школы"]
        problems = []
        bells = {b["lesson_number"]: b for b in self.get_bells()}
        missing = [n for n in range(1, school["lessons_per_day"] + 1) if n not in bells]
        if missing:
            problems.append("нет звонков для уроков: " + ", ".join(map(str, missing)))
        extra = [n for n in bells if n > school["lessons_per_day"]]
        if extra:
            problems.append("звонки для уроков вне сетки: " + ", ".join(map(str, extra)))
        numbers = sorted(n for n in bells if n <= school["lessons_per_day"])
        for prev, cur in zip(numbers, numbers[1:]):
            if bells[cur]["start_time"] < bells[prev]["end_time"]:
                problems.append(f"урок №{cur} начинается раньше конца урока №{prev}")
        return problems

    def add_subject(self, name, difficulty=5, room_type=None):
        return self._insert(
            "INSERT INTO subjects (name, difficulty, room_type) VALUES (?, ?, ?)",
            (name, difficulty, room_type),
        )

    def get_subjects(self):
        return self._fetch_all("SELECT * FROM subjects ORDER BY name")

    def add_room(self, name, capacity=30, room_type="обычный"):
        return self._insert(
            "INSERT INTO rooms (name, capacity, room_type) VALUES (?, ?, ?)",
            (name, capacity, room_type),
        )

    def get_rooms(self, room_type=None):
        if room_type is None:
            return self._fetch_all("SELECT * FROM rooms ORDER BY name")
        return self._fetch_all(
            "SELECT * FROM rooms WHERE room_type = ? ORDER BY name", (room_type,)
        )

    def add_teacher(self, full_name, max_lessons_per_day=6, subject_ids=()):
        teacher_id = self._insert(
            "INSERT INTO teachers (full_name, max_lessons_per_day) VALUES (?, ?)",
            (full_name, max_lessons_per_day),
        )
        for subject_id in subject_ids:
            self.add_teacher_subject(teacher_id, subject_id)
        return teacher_id

    def add_teacher_subject(self, teacher_id, subject_id):
        self._execute(
            "INSERT OR IGNORE INTO teacher_subjects VALUES (?, ?)",
            (teacher_id, subject_id),
        )

    def get_teachers(self):
        return self._fetch_all("SELECT * FROM teachers ORDER BY full_name")

    def get_teachers_for_subject(self, subject_id):
        return self._fetch_all(
            "SELECT t.* FROM teachers t "
            "JOIN teacher_subjects ts ON ts.teacher_id = t.id "
            "WHERE ts.subject_id = ? ORDER BY t.full_name",
            (subject_id,),
        )

    def teacher_can_teach(self, teacher_id, subject_id):
        """Может ли учитель вести этот предмет (есть ли запись в teacher_subjects)."""
        row = self._fetch_one(
            "SELECT 1 AS ok FROM teacher_subjects WHERE teacher_id = ? AND subject_id = ?",
            (teacher_id, subject_id),
        )
        return row is not None

    def _check_teacher_subject(self, teacher_id, subject_id):
        if teacher_id is not None and not self.teacher_can_teach(teacher_id, subject_id):
            raise ValueError(
                f"Учитель id={teacher_id} не ведёт предмет id={subject_id}. "
                f"Сначала добавьте предмет учителю (add_teacher_subject)."
            )

    def add_unavailability(self, teacher_id, day, lesson_number=None, is_hard=False):
        """
        Отмечает, что учитель недоступен (весь день, если lesson_number=None).
        Если такой запрет уже есть, он обновляется, а не дублируется.
        """
        self._check_time(day, lesson_number)
        return self._insert(
            "INSERT OR REPLACE INTO teacher_unavailability "
            "(teacher_id, day, lesson_number, is_hard) VALUES (?, ?, ?, ?)",
            (teacher_id, day, lesson_number, int(is_hard)),
        )

    def get_unavailability(self, teacher_id):
        return self._fetch_all(
            "SELECT * FROM teacher_unavailability WHERE teacher_id = ? "
            "ORDER BY day, lesson_number",
            (teacher_id,),
        )

    def add_class(self, name, grade, students_count=25, max_lessons_per_day=6,
                  home_room_id=None):
        return self._insert(
            "INSERT INTO classes (name, grade, students_count, max_lessons_per_day, "
            "home_room_id) VALUES (?, ?, ?, ?, ?)",
            (name, grade, students_count, max_lessons_per_day, home_room_id),
        )

    def get_classes(self):
        return self._fetch_all("SELECT * FROM classes ORDER BY grade, name")

    def add_curriculum(self, class_id, subject_id, hours_per_week, teacher_id=None):
        self._check_teacher_subject(teacher_id, subject_id)
        return self._insert(
            "INSERT INTO curriculum (class_id, subject_id, teacher_id, hours_per_week) "
            "VALUES (?, ?, ?, ?)",
            (class_id, subject_id, teacher_id, hours_per_week),
        )

    def get_curriculum(self, class_id=None):
        sql = (
            "SELECT cu.*, c.name AS class_name, s.name AS subject_name, "
            "       t.full_name AS teacher_name "
            "FROM curriculum cu "
            "JOIN classes  c ON c.id = cu.class_id "
            "JOIN subjects s ON s.id = cu.subject_id "
            "LEFT JOIN teachers t ON t.id = cu.teacher_id "
        )
        if class_id is None:
            return self._fetch_all(sql + "ORDER BY c.grade, c.name, s.name")
        return self._fetch_all(sql + "WHERE cu.class_id = ? ORDER BY s.name", (class_id,))

    def add_lesson(self, class_id, subject_id, teacher_id, room_id, day,
                   lesson_number, is_locked=False):
        self._check_time(day, lesson_number)
        self._check_teacher_subject(teacher_id, subject_id)
        return self._insert(
            "INSERT INTO lessons (class_id, subject_id, teacher_id, room_id, day, "
            "lesson_number, is_locked) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (class_id, subject_id, teacher_id, room_id, day, lesson_number,
             int(is_locked)),
        )

    def add_lessons(self, lessons):
        with self.conn:
            self.conn.executemany(
                "INSERT INTO lessons (class_id, subject_id, teacher_id, room_id, day, "
                "lesson_number) VALUES (?, ?, ?, ?, ?, ?)",
                lessons,
            )

    def move_lesson(self, lesson_id, day, lesson_number, room_id=None):
        self._check_time(day, lesson_number)
        if room_id is None:
            self._execute(
                "UPDATE lessons SET day = ?, lesson_number = ? WHERE id = ?",
                (day, lesson_number, lesson_id),
            )
        else:
            self._execute(
                "UPDATE lessons SET day = ?, lesson_number = ?, room_id = ? WHERE id = ?",
                (day, lesson_number, room_id, lesson_id),
            )

    def set_locked(self, lesson_id, is_locked=True):
        self._execute(
            "UPDATE lessons SET is_locked = ? WHERE id = ?", (int(is_locked), lesson_id)
        )

    def clear_schedule(self, keep_locked=True):
        """Очищает расписание перед новой генерацией."""
        if keep_locked:
            self._execute("DELETE FROM lessons WHERE is_locked = 0")
        else:
            self._execute("DELETE FROM lessons")

    def replace_schedule(self, lessons):
        """
        Заменяет все незакреплённые уроки новыми в одной транзакции.
        Если вставка не удастся, старое расписание останется нетронутым.
        lessons - список кортежей (class_id, subject_id, teacher_id, room_id,
        day, lesson_number).
        """
        with self.conn:
            self.conn.execute("DELETE FROM lessons WHERE is_locked = 0")
            self.conn.executemany(
                "INSERT INTO lessons (class_id, subject_id, teacher_id, room_id, day, "
                "lesson_number) VALUES (?, ?, ?, ?, ?, ?)",
                lessons,
            )

    _LESSONS_SELECT = (
        "SELECT l.*, c.name AS class_name, s.name AS subject_name, "
        "       t.full_name AS teacher_name, r.name AS room_name "
        "FROM lessons l "
        "JOIN classes  c ON c.id = l.class_id "
        "JOIN subjects s ON s.id = l.subject_id "
        "JOIN teachers t ON t.id = l.teacher_id "
        "JOIN rooms    r ON r.id = l.room_id "
    )

    def get_class_schedule(self, class_id):
        return self._fetch_all(
            self._LESSONS_SELECT + "WHERE l.class_id = ? ORDER BY l.day, l.lesson_number",
            (class_id,),
        )

    def get_teacher_schedule(self, teacher_id):
        return self._fetch_all(
            self._LESSONS_SELECT + "WHERE l.teacher_id = ? ORDER BY l.day, l.lesson_number",
            (teacher_id,),
        )

    def get_room_schedule(self, room_id):
        return self._fetch_all(
            self._LESSONS_SELECT + "WHERE l.room_id = ? ORDER BY l.day, l.lesson_number",
            (room_id,),
        )

    def get_all_lessons(self):
        return self._fetch_all(
            self._LESSONS_SELECT + "ORDER BY c.grade, c.name, l.day, l.lesson_number"
        )

    def get_locked_lessons(self):
        return self._fetch_all(
            self._LESSONS_SELECT + "WHERE l.is_locked = 1 "
            "ORDER BY c.grade, c.name, l.day, l.lesson_number"
        )

    def is_slot_free(self, day, lesson_number, class_id=None, teacher_id=None,
                     room_id=None):
        """
        Свободны ли ВСЕ указанные класс / учитель / кабинет в данное время.
        Нужно указать хотя бы один из них.
        """
        conditions, params = [], [day, lesson_number]
        for column, value in (("class_id", class_id), ("teacher_id", teacher_id),
                              ("room_id", room_id)):
            if value is not None:
                conditions.append(f"{column} = ?")
                params.append(value)
        if not conditions:
            raise ValueError("Укажите класс, учителя или кабинет")
        row = self._fetch_one(
            "SELECT COUNT(*) AS busy FROM lessons "
            "WHERE day = ? AND lesson_number = ? AND (" + " OR ".join(conditions) + ")",
            params,
        )
        return row["busy"] == 0

    def is_teacher_available(self, teacher_id, day, lesson_number):
        """Нет ли у учителя жёсткого запрета на это время."""
        row = self._fetch_one(
            "SELECT COUNT(*) AS cnt FROM teacher_unavailability "
            "WHERE teacher_id = ? AND day = ? AND is_hard = 1 "
            "  AND (lesson_number IS NULL OR lesson_number = ?)",
            (teacher_id, day, lesson_number),
        )
        return row["cnt"] == 0

    def count_lessons_in_day(self, day, class_id=None, teacher_id=None):
        """
        Сколько уроков у класса ИЛИ у учителя в этот день (проверка нормы).
        Нужно указать ровно один из параметров.
        """
        if (class_id is None) == (teacher_id is None):
            raise ValueError("Укажите либо class_id, либо teacher_id")
        column, value = ("class_id", class_id) if class_id is not None else ("teacher_id", teacher_id)
        row = self._fetch_one(
            f"SELECT COUNT(*) AS cnt FROM lessons WHERE day = ? AND {column} = ?",
            (day, value),
        )
        return row["cnt"]

    def get_plan_progress(self):
        """
        Сравнивает учебный план с расписанием
        """
        return self._fetch_all(
            "SELECT c.name AS class_name, s.name AS subject_name, "
            "       cu.hours_per_week AS planned, "
            "       COUNT(l.id) AS placed "
            "FROM curriculum cu "
            "JOIN classes  c ON c.id = cu.class_id "
            "JOIN subjects s ON s.id = cu.subject_id "
            "LEFT JOIN lessons l "
            "       ON l.class_id = cu.class_id AND l.subject_id = cu.subject_id "
            "GROUP BY cu.id "
            "ORDER BY c.grade, c.name, s.name"
        )

    # Какие поля можно менять у записей (нужно для редактирования из интерфейса).
    _UPDATABLE = {
        "subjects": {"name", "difficulty", "room_type"},
        "rooms": {"name", "capacity", "room_type"},
        "teachers": {"full_name", "max_lessons_per_day"},
        "classes": {"name", "grade", "students_count", "max_lessons_per_day", "home_room_id"},
        "curriculum": {"class_id", "subject_id", "teacher_id", "hours_per_week"},
    }

    def update(self, table, item_id, **fields):
        """Изменяет поля записи: db.update("rooms", 5, name="105", capacity=28)."""
        allowed = self._UPDATABLE.get(table)
        if allowed is None:
            raise ValueError(f"Нельзя изменять таблицу {table}")
        wrong = set(fields) - allowed
        if wrong:
            raise ValueError(f"Нельзя изменять поля: {', '.join(sorted(wrong))}")
        if not fields:
            return
        if table == "curriculum":
            row = self._fetch_one("SELECT * FROM curriculum WHERE id = ?", (item_id,))
            if row is None:
                raise ValueError("Строка учебного плана не найдена")
            row.update(fields)
            self._check_teacher_subject(row["teacher_id"], row["subject_id"])
        columns = ", ".join(f"{name} = ?" for name in fields)
        self._execute(f"UPDATE {table} SET {columns} WHERE id = ?",
                      (*fields.values(), item_id))

    def delete_bell(self, lesson_number):
        self._execute("DELETE FROM bell_schedule WHERE lesson_number = ?", (lesson_number,))

    def get_teacher_subject_ids(self, teacher_id):
        rows = self._fetch_all(
            "SELECT subject_id FROM teacher_subjects WHERE teacher_id = ?", (teacher_id,)
        )
        return [row["subject_id"] for row in rows]

    def set_teacher_subjects(self, teacher_id, subject_ids):
        """
        Заменяет список предметов учителя. Нельзя убрать предмет, который
        учитель уже ведёт по учебному плану или в закреплённом уроке.
        """
        subject_ids = set(subject_ids)
        used = self._fetch_all(
            "SELECT DISTINCT s.id, s.name FROM subjects s WHERE s.id IN ("
            "  SELECT subject_id FROM curriculum WHERE teacher_id = ? "
            "  UNION SELECT subject_id FROM lessons WHERE teacher_id = ? AND is_locked = 1)",
            (teacher_id, teacher_id),
        )
        blocked = [row["name"] for row in used if row["id"] not in subject_ids]
        if blocked:
            raise ValueError(
                "Нельзя убрать предметы, которые учитель ведёт по учебному плану "
                "или в закреплённых уроках: " + ", ".join(blocked)
            )
        with self.conn:
            self.conn.execute("DELETE FROM teacher_subjects WHERE teacher_id = ?", (teacher_id,))
            self.conn.executemany(
                "INSERT INTO teacher_subjects VALUES (?, ?)",
                [(teacher_id, subject_id) for subject_id in subject_ids],
            )
