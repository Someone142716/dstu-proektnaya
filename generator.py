import os
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from db import DAYS, Database

# С какого балла трудности (шкала СанПиН) предмет считается сложным.
HARD_SUBJECT = 8
# Предметы, которые не стоит ставить первым уроком.
NOT_FIRST_SUBJECTS = {"Физкультура", "Труд", "Технология"}
# Больше двух уроков одного предмета в день у класса не бывает.
MAX_SAME_SUBJECT_PER_DAY = 2
# Типы кабинетов, подходящие для предметов без особых требований.
PLAIN_ROOM_TYPES = (None, "обычный")

# Веса штрафов за мягкие ограничения. Чем больше вес, тем важнее пожелание.
W_CLASS_GAP = 10         # "окно" у класса
W_LATE_START = 2         # у класса пустые уроки в начале дня
W_TEACHER_GAP = 3        # "окно" у учителя
W_SAME_SUBJECT = 8       # предмет уже есть у класса в этот день
W_SOFT_UNAVAILABLE = 6   # учитель просил не ставить ему уроки в это время
W_HARD_AT_EDGE = 3       # сложный предмет первым или после 4-го урока
W_HARD_AT_WEEK_EDGE = 1  # сложный предмет в понедельник, пятницу или субботу
W_NOT_FIRST = 4          # физкультура / труд первым уроком
W_DAY_LOAD = 1           # за каждый уже стоящий урок класса в этот день


@dataclass
class Task:
    """Один урок, который нужно поставить в расписание."""
    class_id: int
    subject_id: int
    teacher_id: int
    label: str  # "5А - Математика (Иванова А.П.)" для сообщений


@dataclass
class GenerationResult:
    placed: int = 0
    total_penalty: int = 0
    seconds: float = 0.0
    unplaced: list = field(default_factory=list)
    warnings: list = field(default_factory=list)

    @property
    def success(self):
        return not self.unplaced

    def report(self):
        lines = [
            f"Поставлено уроков: {self.placed}",
            f"Не поставлено: {len(self.unplaced)}",
            f"Сумма штрафов за мягкие ограничения: {self.total_penalty}",
            f"Время генерации: {self.seconds:.3f} с",
        ]
        for label, reason in self.unplaced:
            lines.append(f"  ! {label}: {reason}")
        if self.warnings:
            lines.append("Предупреждения:")
            for text in self.warnings:
                lines.append(f"  - {text}")
        return "\n".join(lines)


def count_gaps(numbers):
    """Количество пустых уроков между первым и последним уроком дня."""
    if not numbers:
        return 0
    return max(numbers) - min(numbers) + 1 - len(numbers)


class Generator:
    def __init__(self, db):
        self.db = db

    # ---------- загрузка данных ----------

    def _load(self):
        """Читает из базы всё, что нужно алгоритму, в словари в памяти."""
        db = self.db
        school = db.get_school()
        if school is None:
            raise ValueError("Сначала задайте настройки школы (Database.set_school)")
        self.days = range(1, school["days_per_week"] + 1)
        self.numbers = range(1, school["lessons_per_day"] + 1)

        self.classes = {c["id"]: c for c in db.get_classes()}
        self.subjects = {s["id"]: s for s in db.get_subjects()}
        self.teachers = {t["id"]: t for t in db.get_teachers()}
        self.rooms = db.get_rooms()
        self.curriculum = db.get_curriculum()
        # Чей "свой" кабинет: room_id -> class_id.
        self.home_owner = {c["home_room_id"]: c["id"] for c in self.classes.values()
                           if c["home_room_id"] is not None}

        # Запреты учителей: (teacher_id, day, lesson_number или None).
        self.hard_off = set()
        self.soft_off = set()
        for teacher_id in self.teachers:
            for item in db.get_unavailability(teacher_id):
                key = (teacher_id, item["day"], item["lesson_number"])
                (self.hard_off if item["is_hard"] else self.soft_off).add(key)

    def _reset_state(self):
        """Пустая "сетка" занятости. Её заполняем по мере расстановки уроков."""
        self.class_busy = set()                    # (class_id, day, number)
        self.teacher_busy = set()                  # (teacher_id, day, number)
        self.room_busy = set()                     # (room_id, day, number)
        self.class_day = defaultdict(set)          # (class_id, day) -> номера уроков
        self.teacher_day = defaultdict(set)        # (teacher_id, day) -> номера уроков
        self.subject_day = Counter()               # (class_id, subject_id, day) -> сколько
        self.room_cache = {}                       # (class_id, subject_id) -> кабинеты
        self.placed = []                           # (subject_id, teacher_id, day, number)

    def _occupy(self, class_id, subject_id, teacher_id, room_id, day, number):
        """Отмечает ячейку как занятую."""
        self.class_busy.add((class_id, day, number))
        self.teacher_busy.add((teacher_id, day, number))
        self.room_busy.add((room_id, day, number))
        self.class_day[(class_id, day)].add(number)
        self.teacher_day[(teacher_id, day)].add(number)
        self.subject_day[(class_id, subject_id, day)] += 1
        self.placed.append((subject_id, teacher_id, day, number))

    # ---------- подготовка задач ----------

    def _build_tasks(self, result, locked_lessons):
        """Разбивает учебный план на отдельные уроки с учётом уже закреплённых."""
        already_placed = Counter()
        for lesson in locked_lessons:
            already_placed[(lesson["class_id"], lesson["subject_id"])] += 1

        tasks = []
        for item in self.curriculum:
            need = item["hours_per_week"] - already_placed[(item["class_id"], item["subject_id"])]
            label = f"{item['class_name']} - {item['subject_name']}"
            if item["teacher_id"] is None:
                for _ in range(need):
                    result.unplaced.append((label, "в учебном плане не назначен учитель"))
                continue
            label += f" ({item['teacher_name']})"
            if not self.db.teacher_can_teach(item["teacher_id"], item["subject_id"]):
                for _ in range(need):
                    result.unplaced.append((label, "учитель не ведёт этот предмет "
                                                   "(нет записи в teacher_subjects)"))
                continue
            for _ in range(need):
                tasks.append(Task(item["class_id"], item["subject_id"], item["teacher_id"], label))
        return tasks

    def _sort_by_hardness(self, tasks):
        """
        Сортирует задачи: самые трудные - первыми.
        Главный критерий - "запас" учителя: сколько у него свободных ячеек
        сверх нужных часов. Чем запас меньше, тем раньше надо ставить его уроки.
        """
        teacher_load = Counter(task.teacher_id for task in tasks)
        slack = {}
        for teacher_id, load in teacher_load.items():
            max_per_day = self.teachers[teacher_id]["max_lessons_per_day"]
            free = 0
            for day in self.days:
                # Свободные ячейки дня: без запретов и без закреплённых уроков.
                free_cells = sum(
                    1 for number in self.numbers
                    if not self._teacher_blocked(teacher_id, day, number)
                    and (teacher_id, day, number) not in self.teacher_busy
                )
                # Дневной лимит учитываем для каждого дня отдельно.
                left_today = max_per_day - len(self.teacher_day[(teacher_id, day)])
                free += max(0, min(free_cells, left_today))
            slack[teacher_id] = free - load

        hours = Counter((task.class_id, task.subject_id) for task in tasks)

        def hardness(task):
            return (
                slack[task.teacher_id],                         # мало запаса у учителя
                len(self._suitable_rooms(task)),                # редкий кабинет
                -hours[(task.class_id, task.subject_id)],       # много часов в неделю
                -self.subjects[task.subject_id]["difficulty"],  # сложный предмет
            )

        tasks.sort(key=hardness)

    # ---------- проверки ----------

    def _teacher_blocked(self, teacher_id, day, number):
        return ((teacher_id, day, None) in self.hard_off
                or (teacher_id, day, number) in self.hard_off)

    def _suitable_rooms(self, task):
        """Кабинеты нужного типа и вместимости (без учёта занятости)."""
        key = (task.class_id, task.subject_id)
        if key not in self.room_cache:
            need_type = self.subjects[task.subject_id]["room_type"]
            students = self.classes[task.class_id]["students_count"]
            home = self.classes[task.class_id]["home_room_id"]
            rooms = [
                r for r in self.rooms
                if r["capacity"] >= students
                and (r["room_type"] == need_type if need_type else r["room_type"] in PLAIN_ROOM_TYPES)
            ]
            # Сначала свой кабинет класса, потом ничьи кабинеты, и только в конце
            # "свои" кабинеты других классов. Внутри групп - самые маленькие
            # подходящие, чтобы большие кабинеты оставались для больших классов.
            def order(r):
                if r["id"] == home:
                    group = 0
                elif r["id"] in self.home_owner:
                    group = 2
                else:
                    group = 1
                return group, r["capacity"]
            rooms.sort(key=order)
            self.room_cache[key] = [r["id"] for r in rooms]
        return self.room_cache[key]

    def _check_slot(self, task, day, number):
        """
        Проверяет жёсткие ограничения для ячейки.
        Возвращает (причина отказа, None) или (None, id кабинета).
        """
        cls = self.classes[task.class_id]
        teacher = self.teachers[task.teacher_id]
        rooms = self._suitable_rooms(task)
        if not rooms:
            need_type = self.subjects[task.subject_id]["room_type"] or "обычный"
            return (f"в школе нет кабинета типа '{need_type}' "
                    f"на {cls['students_count']} учеников"), None
        if (task.class_id, day, number) in self.class_busy:
            return "у класса уже есть урок", None
        if (task.teacher_id, day, number) in self.teacher_busy:
            return "учитель занят в другом классе", None
        if self._teacher_blocked(task.teacher_id, day, number):
            return "методический день / запрет учителя", None
        if len(self.class_day[(task.class_id, day)]) >= cls["max_lessons_per_day"]:
            return "превышена дневная норма класса", None
        if len(self.teacher_day[(task.teacher_id, day)]) >= teacher["max_lessons_per_day"]:
            return "превышена дневная норма учителя", None
        if self.subject_day[(task.class_id, task.subject_id, day)] >= MAX_SAME_SUBJECT_PER_DAY:
            return "предмет уже дважды стоит в этот день", None
        borrowed = None  # свободный "свой" кабинет другого класса
        for room_id in rooms:
            if (room_id, day, number) in self.room_busy:
                continue
            owner = self.home_owner.get(room_id)
            if owner is None or owner == task.class_id:
                return None, room_id
            # Чужой кабинет берём сразу, только если его класс в это время
            # уже на уроке (значит, кабинет ему сейчас не нужен).
            if (owner, day, number) in self.class_busy:
                return None, room_id
            if borrowed is None:
                borrowed = room_id
        if borrowed is not None:
            return None, borrowed
        return "все подходящие кабинеты заняты", None

    @staticmethod
    def _class_day_penalty(numbers):
        """Штраф за "форму" дня класса: окна и пустые уроки в начале."""
        if not numbers:
            return 0
        return W_CLASS_GAP * count_gaps(numbers) + W_LATE_START * (min(numbers) - 1)

    @staticmethod
    def _teacher_day_penalty(numbers):
        """Штраф за окна учителя в этот день."""
        return W_TEACHER_GAP * count_gaps(numbers)

    def _lesson_penalty(self, subject_id, teacher_id, day, number):
        """Штрафы, которые зависят только от самого урока и его ячейки."""
        subject = self.subjects[subject_id]
        penalty = 0
        if ((teacher_id, day, None) in self.soft_off
                or (teacher_id, day, number) in self.soft_off):
            penalty += W_SOFT_UNAVAILABLE
        if subject["difficulty"] >= HARD_SUBJECT:
            if number == 1 or number >= 5:
                penalty += W_HARD_AT_EDGE
            if day in (1, 5, 6):
                penalty += W_HARD_AT_WEEK_EDGE
        if subject["name"] in NOT_FIRST_SUBJECTS and number == 1:
            penalty += W_NOT_FIRST
        return penalty

    def _penalty(self, task, day, number):
        """
        На сколько вырастет сумма штрафов, если поставить урок сюда.
        Окна и поздний старт считаем как разницу "после минус до", поэтому
        уже существующее окно не штрафуется повторно, а урок, который окно
        закрывает, получает отрицательный вклад (то есть поощряется).
        """
        class_before = self.class_day[(task.class_id, day)]
        teacher_before = self.teacher_day[(task.teacher_id, day)]

        penalty = (self._class_day_penalty(class_before | {number})
                   - self._class_day_penalty(class_before))
        penalty += (self._teacher_day_penalty(teacher_before | {number})
                    - self._teacher_day_penalty(teacher_before))
        penalty += W_SAME_SUBJECT * self.subject_day[(task.class_id, task.subject_id, day)]
        penalty += W_DAY_LOAD * len(class_before)
        penalty += self._lesson_penalty(task.subject_id, task.teacher_id, day, number)
        return penalty

    def _evaluate(self):
        """
        Сумма штрафов готового расписания (вместе с закреплёнными уроками).
        Считается по итоговой сетке, а не накоплением при расстановке.
        """
        total = sum(self._class_day_penalty(nums) for nums in self.class_day.values())
        total += sum(self._teacher_day_penalty(nums) for nums in self.teacher_day.values())
        # k уроков одного предмета в день: 0 + 1 + ... + (k-1) повторов.
        total += sum(W_SAME_SUBJECT * k * (k - 1) // 2 for k in self.subject_day.values())
        total += sum(W_DAY_LOAD * len(nums) * (len(nums) - 1) // 2
                     for nums in self.class_day.values())
        total += sum(self._lesson_penalty(*item) for item in self.placed)
        return total

    def _diagnose(self, task):
        """Объясняет, почему урок не удалось поставить ни в одну ячейку."""
        if not self._suitable_rooms(task):
            reason, _ = self._check_slot(task, 1, 1)  # причина не зависит от ячейки
            return reason
        reasons = Counter()
        for day in self.days:
            for number in self.numbers:
                reason, _ = self._check_slot(task, day, number)
                reasons[reason] += 1
        top = ", ".join(f"{reason} ({count})" for reason, count in reasons.most_common(3))
        return "нет подходящей ячейки: " + top

    # ---------- основной метод ----------

    def generate(self):
        """Строит расписание и сохраняет его в базу. Возвращает GenerationResult."""
        start = time.perf_counter()
        result = GenerationResult()

        self._load()
        self._reset_state()
        # Старое расписание пока не трогаем: оно заменится только в конце,
        # одной транзакцией (Database.replace_schedule).
        locked_lessons = self.db.get_locked_lessons()
        for lesson in locked_lessons:
            if lesson["day"] not in self.days or lesson["lesson_number"] not in self.numbers:
                result.warnings.append(
                    f"закреплённый урок {lesson['class_name']} - {lesson['subject_name']} "
                    f"({DAYS.get(lesson['day'], lesson['day'])}, урок №{lesson['lesson_number']}) "
                    f"вне сетки школы - перенесите или удалите его"
                )
            self._occupy(lesson["class_id"], lesson["subject_id"], lesson["teacher_id"],
                         lesson["room_id"], lesson["day"], lesson["lesson_number"])
        for problem in self.db.check_bells():
            result.warnings.append("звонковое расписание: " + problem)

        tasks = self._build_tasks(result, locked_lessons)
        self._sort_by_hardness(tasks)

        new_lessons = []
        for task in tasks:
            best = None  # (штраф, день, номер урока, кабинет)
            for day in self.days:
                for number in self.numbers:
                    reason, room_id = self._check_slot(task, day, number)
                    if reason is not None:
                        continue
                    penalty = self._penalty(task, day, number)
                    if best is None or penalty < best[0]:
                        best = (penalty, day, number, room_id)

            if best is None:
                result.unplaced.append((task.label, self._diagnose(task)))
                continue

            _, day, number, room_id = best
            self._occupy(task.class_id, task.subject_id, task.teacher_id, room_id, day, number)
            new_lessons.append((task.class_id, task.subject_id, task.teacher_id,
                                room_id, day, number))

        self.db.replace_schedule(new_lessons)
        result.placed = len(new_lessons)
        result.total_penalty = self._evaluate()
        result.seconds = time.perf_counter() - start
        return result


def generate_schedule(db):
    """Короткий способ запустить генерацию: generate_schedule(db)."""
    return Generator(db).generate()


def print_class_schedule(db, class_row):
    """Печатает расписание класса таблицей: строки - уроки, столбцы - дни."""
    school = db.get_school()
    days = range(1, school["days_per_week"] + 1)
    grid = {(l["day"], l["lesson_number"]): l for l in db.get_class_schedule(class_row["id"])}
    width = 16
    prefix = len(str(school["lessons_per_day"])) + 2  # "10. " шире, чем "1. "
    print(f"\nКласс {class_row['name']}")
    print(" " * prefix + "".join(DAYS[d].ljust(width) for d in days))
    for number in range(1, school["lessons_per_day"] + 1):
        cells = []
        for day in days:
            lesson = grid.get((day, number))
            text = lesson["subject_name"][:12] if lesson else "-"
            if lesson and lesson["is_locked"]:
                text += "*"
            cells.append(text.ljust(width))
        print(f"{number}.".ljust(prefix) + "".join(cells))


def fill_demo_data(db):
    """Небольшая учебная школа для демонстрации: 3 класса, 8 предметов."""
    db.set_school("Демонстрационная школа", days_per_week=5, lessons_per_day=7)
    bells = [("08:30", "09:15"), ("09:25", "10:10"), ("10:25", "11:10"),
             ("11:25", "12:10"), ("12:20", "13:05"), ("13:15", "14:00"),
             ("14:10", "14:55")]
    for number, (start_time, end_time) in enumerate(bells, start=1):
        db.set_bell(number, start_time, end_time)

    r101 = db.add_room("101", capacity=30)
    r102 = db.add_room("102", capacity=30)
    r103 = db.add_room("103", capacity=28)
    db.add_room("Спортзал", capacity=60, room_type="спортзал")
    db.add_room("Кабинет информатики", capacity=30, room_type="кабинет информатики")

    # (название, балл трудности, тип кабинета)
    subjects = {name: db.add_subject(name, difficulty, room_type) for name, difficulty, room_type in [
        ("Математика", 10, None), ("Русский язык", 8, None), ("Литература", 5, None),
        ("Английский язык", 9, None), ("История", 6, None), ("Биология", 7, None),
        ("Физкультура", 3, "спортзал"), ("Информатика", 7, "кабинет информатики"),
    ]}
    teachers = {
        "Иванова А.П.": db.add_teacher("Иванова А.П.", subject_ids=[subjects["Математика"]]),
        "Петрова Е.С.": db.add_teacher("Петрова Е.С.", subject_ids=[subjects["Русский язык"],
                                                                     subjects["Литература"]]),
        "Смирнов Д.В.": db.add_teacher("Смирнов Д.В.", subject_ids=[subjects["Английский язык"]]),
        "Козлова Н.И.": db.add_teacher("Козлова Н.И.", subject_ids=[subjects["История"],
                                                                     subjects["Биология"]]),
        "Орлов С.А.": db.add_teacher("Орлов С.А.", subject_ids=[subjects["Физкультура"]]),
        "Белова М.Ю.": db.add_teacher("Белова М.Ю.", subject_ids=[subjects["Информатика"]]),
    }
    # Методический день у учителя истории и биологии - среда (жёсткий запрет),
    # учитель математики просит не ставить ему первые уроки по понедельникам.
    db.add_unavailability(teachers["Козлова Н.И."], 3, is_hard=True)
    db.add_unavailability(teachers["Иванова А.П."], 1, 1, is_hard=False)

    plan = [("Математика", 5, "Иванова А.П."), ("Русский язык", 4, "Петрова Е.С."),
            ("Литература", 2, "Петрова Е.С."), ("Английский язык", 3, "Смирнов Д.В."),
            ("История", 2, "Козлова Н.И."), ("Биология", 1, "Козлова Н.И."),
            ("Физкультура", 2, "Орлов С.А."), ("Информатика", 1, "Белова М.Ю.")]
    class_ids = []
    for name, home in (("5А", r101), ("5Б", r102), ("6А", r103)):
        grade = int(name[0])
        class_id = db.add_class(name, grade, students_count=26 if grade == 5 else 27,
                                max_lessons_per_day=6, home_room_id=home)
        class_ids.append(class_id)
        for subject_name, hours, teacher_name in plan:
            db.add_curriculum(class_id, subjects[subject_name], hours, teachers[teacher_name])

    # Один урок закрепляем вручную, чтобы показать работу is_locked.
    db.add_lesson(class_ids[0], subjects["Математика"], teachers["Иванова А.П."], r101,
                  day=2, lesson_number=2, is_locked=True)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        path = sys.argv[1]
        if not os.path.exists(path):
            sys.exit(f"Файл базы данных не найден: {path}")
        database = Database(path)
    else:
        database = Database(":memory:")
        fill_demo_data(database)

    with database as db:
        try:
            result = generate_schedule(db)
        except ValueError as error:
            sys.exit(f"Ошибка: {error}")
        for class_row in db.get_classes():
            print_class_schedule(db, class_row)
        print("\n* - урок закреплён вручную\n")
        print(result.report())