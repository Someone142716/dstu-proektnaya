"""
Графический интерфейс программы составления школьного расписания.

Запуск:
    python app.py                  - откроет (или создаст) schedule.db рядом с программой
    python app.py school_test.db   - откроет указанную базу

Вкладки:
    Школа и звонки - название, число дней и уроков, звонковое расписание
    Кабинеты, Предметы, Учителя, Классы - справочники
    Учебный план   - сколько часов какого предмета у класса и кто ведёт
    Расписание     - генерация, просмотр по классу / учителю / кабинету,
                     ручной перенос, закрепление, добавление и удаление уроков

Нужен только стандартный Python (модуль tkinter входит в поставку).
"""

import functools
import os
import sqlite3
import sys
import tkinter as tk
import tkinter.font as tkfont
from dataclasses import dataclass
from tkinter import filedialog, messagebox, ttk

from db import DAYS, Database
from generator import PLAIN_ROOM_TYPES, Generator

APP_TITLE = "Составление школьного расписания"
NO_VALUE = "— нет —"
STANDARD_ROOM_TYPES = ["обычный", "спортзал", "кабинет информатики", "кабинет физики",
                       "кабинет химии", "мастерская"]

# Цвета ячеек сетки расписания.
COLOR_EMPTY = "#ffffff"
COLOR_LESSON = "#e6f0fb"
COLOR_LOCKED = "#fbe7b5"
COLOR_SELECTED = "#9fc5f0"
COLOR_HEADER = "#dfe3e8"
# Размер ячейки сетки: ширина в символах и ширина переноса строки в пикселях.
CELL_WIDTH = 24
CELL_WRAP = 195


# ---------------------------------------------------------------- общие функции

def friendly_error(error):
    """Переводит ошибки SQLite в понятные пользователю сообщения."""
    text = str(error)
    if isinstance(error, sqlite3.IntegrityError):
        if "UNIQUE" in text:
            if "lessons" in text:
                return "В это время у класса, учителя или в кабинете уже стоит урок."
            if "curriculum" in text:
                return "Этот предмет уже есть в учебном плане класса."
            return "Запись с таким названием уже существует."
        if "FOREIGN KEY" in text:
            return "Запись используется в других данных. Сначала измените или удалите их."
        if "CHECK" in text:
            return "Недопустимое значение поля (" + text.split(":")[-1].strip() + ")."
        if "NOT NULL" in text:
            return "Не заполнено обязательное поле (" + text.split(":")[-1].strip() + ")."
    return text


class Cancelled(Exception):
    """Пользователь сам отменил действие - сообщение об ошибке не нужно."""


def safe(method):
    """Декоратор: показывает ошибку в окне вместо падения программы."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except Cancelled:
            return None
        except (ValueError, sqlite3.Error) as error:
            messagebox.showerror("Ошибка", friendly_error(error), parent=self.winfo_toplevel())
    return wrapper


def short_name(full_name):
    """'Иванова Анна Петровна' -> 'Иванова А.П.'"""
    parts = full_name.split()
    if len(parts) < 2:
        return full_name
    return parts[0] + " " + "".join(p[0] + "." for p in parts[1:3])


def school_grid(db):
    """Дни и номера уроков по настройкам школы (или значения по умолчанию)."""
    school = db.get_school()
    days = school["days_per_week"] if school else 5
    lessons = school["lessons_per_day"] if school else 7
    return list(range(1, days + 1)), list(range(1, lessons + 1))


def suitable_free_rooms(db, class_id, subject_id, day, number, ignore_lesson_id=None):
    """Свободные кабинеты нужного типа и вместимости (свой кабинет класса - первым)."""
    cls = next(c for c in db.get_classes() if c["id"] == class_id)
    subject = next(s for s in db.get_subjects() if s["id"] == subject_id)
    need_type = subject["room_type"]
    busy = {l["room_id"] for l in db.get_all_lessons()
            if l["day"] == day and l["lesson_number"] == number and l["id"] != ignore_lesson_id}
    rooms = [r for r in db.get_rooms()
             if r["capacity"] >= cls["students_count"]
             and (r["room_type"] == need_type if need_type else r["room_type"] in PLAIN_ROOM_TYPES)
             and r["id"] not in busy]
    rooms.sort(key=lambda r: (r["id"] != cls["home_room_id"], r["capacity"]))
    return rooms


# ---------------------------------------------------------------- форма с полями

@dataclass
class Field:
    key: str
    label: str
    kind: str = "text"        # text | int | choice (выбор из списка) | free (список + свой ввод)
    minimum: int = 0
    maximum: int = 100
    default: object = ""
    required: bool = True
    values: object = None     # функция, возвращающая варианты
    width: int = 30
    hint: str = ""
    on_change: object = None


class Form:
    """Набор подписанных полей ввода с проверкой значений."""

    def __init__(self, parent, fields):
        self.fields = {f.key: f for f in fields}
        self.vars = {}
        self.widgets = {}
        self.choices = {}  # key -> [(подпись, значение)]
        row = 0
        for f in fields:
            ttk.Label(parent, text=f.label).grid(row=row, column=0, sticky="w", pady=3, padx=(0, 8))
            var = tk.StringVar()
            if f.kind == "int":
                widget = ttk.Spinbox(parent, from_=f.minimum, to=f.maximum, textvariable=var,
                                     width=8)
            elif f.kind == "choice":
                widget = ttk.Combobox(parent, textvariable=var, state="readonly", width=f.width)
            elif f.kind == "free":
                widget = ttk.Combobox(parent, textvariable=var, width=f.width)
            else:
                widget = ttk.Entry(parent, textvariable=var, width=f.width + 2)
            widget.grid(row=row, column=1, sticky="w" if f.kind == "int" else "we", pady=3)
            if f.on_change is not None:
                widget.bind("<<ComboboxSelected>>", lambda _e, f=f: f.on_change())
            self.vars[f.key] = var
            self.widgets[f.key] = widget
            row += 1
            if f.hint:
                ttk.Label(parent, text=f.hint, foreground="#666666",
                          wraplength=260).grid(row=row, column=1, sticky="w")
                row += 1
        parent.columnconfigure(1, weight=1)

    def reload_choices(self):
        for f in self.fields.values():
            if f.values is not None:
                self.set_choices(f.key, f.values())

    def set_choices(self, key, items):
        f = self.fields[key]
        if f.kind == "choice":
            self.choices[key] = list(items)
            self.widgets[key]["values"] = [label for label, _ in items]
        else:
            self.widgets[key]["values"] = list(items)

    def value(self, key):
        """Текущее значение одного поля без строгой проверки (None, если не выбрано)."""
        f = self.fields[key]
        text = self.vars[key].get().strip()
        if f.kind == "choice":
            return dict(self.choices.get(key, [])).get(text)
        if f.kind == "int":
            try:
                return int(text)
            except ValueError:
                return None
        return text or None

    def get_values(self):
        result = {}
        for key, f in self.fields.items():
            text = self.vars[key].get().strip()
            if f.kind == "int":
                try:
                    number = int(text)
                except ValueError:
                    raise ValueError(f"Поле «{f.label}»: введите целое число") from None
                if not f.minimum <= number <= f.maximum:
                    raise ValueError(
                        f"Поле «{f.label}»: число должно быть от {f.minimum} до {f.maximum}")
                result[key] = number
            elif f.kind == "choice":
                mapping = dict(self.choices.get(key, []))
                if not f.required and text in ("", NO_VALUE):
                    result[key] = None
                    continue
                if text not in mapping:
                    raise ValueError(f"Поле «{f.label}»: выберите значение из списка")
                if f.required and mapping[text] is None:
                    raise ValueError(f"Поле «{f.label}»: выберите значение из списка")
                result[key] = mapping[text]
            else:
                if f.required and not text:
                    raise ValueError(f"Заполните поле «{f.label}»")
                result[key] = text or None
        return result

    def set_value(self, key, value):
        f = self.fields[key]
        if f.kind == "choice":
            for label, item_value in self.choices.get(key, []):
                if item_value == value:
                    self.vars[key].set(label)
                    return
            self.vars[key].set("")
        else:
            self.vars[key].set("" if value is None else str(value))

    def set_values(self, row):
        for key in self.fields:
            self.set_value(key, row.get(key))

    def clear(self):
        for key, f in self.fields.items():
            if f.kind == "choice":
                items = self.choices.get(key, [])
                if f.default is None or f.default == "":
                    if items and not f.required:
                        self.set_value(key, None)
                    elif items:
                        self.vars[key].set(items[0][0])
                    else:
                        self.vars[key].set("")
                else:
                    self.set_value(key, f.default)
            else:
                self.vars[key].set("" if f.default is None else str(f.default))


# ---------------------------------------------------------------- вкладка-справочник

class TableTab(ttk.Frame):
    """Общая вкладка: таблица записей слева, карточка записи справа."""

    title = ""
    table = ""
    columns = []        # (ключ, заголовок, ширина)
    delete_question = "Удалить выбранную запись?"

    def __init__(self, master, app):
        super().__init__(master, padding=8)
        self.app = app
        self.selected_id = None
        self.rows = {}

        left = ttk.Frame(self)
        left.pack(side="left", fill="both", expand=True)
        self.build_top(left)
        holder = ttk.Frame(left)
        holder.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(holder, columns=[c[0] for c in self.columns],
                                 show="headings", selectmode="browse")
        for key, header, width in self.columns:
            self.tree.heading(key, text=header)
            self.tree.column(key, width=width, anchor="w", stretch=True)
        scroll = ttk.Scrollbar(holder, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        self.summary = tk.StringVar()
        ttk.Label(left, textvariable=self.summary, foreground="#444444").pack(anchor="w", pady=(6, 0))

        right = ttk.Frame(self, padding=(12, 0, 0, 0))
        right.pack(side="right", fill="y")
        box = ttk.LabelFrame(right, text="Карточка", padding=8)
        box.pack(fill="x")
        self.form = Form(box, self.make_fields())
        buttons = ttk.Frame(right)
        buttons.pack(fill="x", pady=(8, 4))
        ttk.Button(buttons, text="Новая", command=self.new_record).pack(side="left")
        ttk.Button(buttons, text="Добавить", command=self.add).pack(side="left", padx=4)
        ttk.Button(buttons, text="Сохранить", command=self.save).pack(side="left")
        ttk.Button(buttons, text="Удалить", command=self.remove).pack(side="left", padx=4)
        self.build_extra(right)

    @property
    def db(self):
        return self.app.db

    # --- то, что переопределяют наследники
    def make_fields(self):
        return []

    def build_top(self, parent):
        pass

    def build_extra(self, parent):
        pass

    def load_rows(self):
        return []

    def format_row(self, row):
        return [row.get(key, "") for key, _, _ in self.columns]

    def insert(self, values):
        raise NotImplementedError

    def to_db(self, values):
        return values

    def before_fill(self, row):
        pass

    def after_select(self):
        pass

    def after_save(self, item_id):
        pass

    def update_summary(self):
        self.summary.set(f"Записей: {len(self.rows)}")

    # --- общая логика
    def refresh(self):
        self.form.reload_choices()
        keep = self.selected_id
        self.tree.delete(*self.tree.get_children())
        self.rows = {}
        for row in self.load_rows():
            self.rows[row["id"]] = row
            self.tree.insert("", "end", iid=str(row["id"]), values=self.format_row(row))
        self.update_summary()
        if keep in self.rows:
            self.tree.selection_set(str(keep))
            self.tree.see(str(keep))
            self.on_select()
        else:
            self.new_record()

    def on_select(self, _event=None):
        selection = self.tree.selection()
        if not selection:
            return
        self.selected_id = int(selection[0])
        row = self.rows[self.selected_id]
        self.before_fill(row)
        self.form.set_values(row)
        self.after_select()

    def new_record(self):
        if self.tree.selection():
            self.tree.selection_remove(self.tree.selection())
        self.selected_id = None
        self.form.clear()
        self.after_select()

    @safe
    def add(self):
        values = self.form.get_values()
        new_id = self.insert(values)
        self.after_save(new_id)
        self.selected_id = new_id
        self.refresh()
        self.app.set_status("Запись добавлена")

    @safe
    def save(self):
        if self.selected_id is None:
            raise ValueError("Выберите запись в списке (или нажмите «Добавить» для новой)")
        values = self.form.get_values()
        self.db.update(self.table, self.selected_id, **self.to_db(values))
        self.after_save(self.selected_id)
        self.refresh()
        self.app.set_status("Изменения сохранены")

    @safe
    def remove(self):
        if self.selected_id is None:
            raise ValueError("Выберите запись в списке")
        if not messagebox.askyesno("Удаление", self.delete_question, parent=self):
            return
        self.db.delete(self.table, self.selected_id)
        self.selected_id = None
        self.refresh()
        self.app.set_status("Запись удалена")


# ---------------------------------------------------------------- справочники

class RoomsTab(TableTab):
    title = "Кабинеты"
    table = "rooms"
    columns = [("name", "Кабинет", 160), ("room_type", "Тип", 170),
               ("capacity", "Мест", 60), ("owner", "Свой кабинет класса", 150)]

    def make_fields(self):
        return [
            Field("name", "Название"),
            Field("room_type", "Тип кабинета", "free", required=False, default="обычный",
                  values=self.room_types,
                  hint="Предмет с таким же типом можно ставить только сюда"),
            Field("capacity", "Мест", "int", 1, 500, default=30),
        ]

    def room_types(self):
        types = {r["room_type"] for r in self.db.get_rooms() if r["room_type"]}
        types |= {s["room_type"] for s in self.db.get_subjects() if s["room_type"]}
        return sorted(types | set(STANDARD_ROOM_TYPES))

    def load_rows(self):
        owners = {}
        for cls in self.db.get_classes():
            if cls["home_room_id"] is not None:
                owners.setdefault(cls["home_room_id"], []).append(cls["name"])
        rows = self.db.get_rooms()
        for row in rows:
            row["owner"] = ", ".join(owners.get(row["id"], []))
        return rows

    def to_db(self, values):
        values["room_type"] = values["room_type"] or "обычный"
        return values

    def insert(self, values):
        values = self.to_db(values)
        return self.db.add_room(values["name"], values["capacity"], values["room_type"])


class SubjectsTab(TableTab):
    title = "Предметы"
    table = "subjects"
    columns = [("name", "Предмет", 220), ("difficulty", "Трудность", 80),
               ("room", "Нужен кабинет", 180), ("teachers", "Учителей", 80)]

    def make_fields(self):
        return [
            Field("name", "Название"),
            Field("difficulty", "Трудность (1-13)", "int", 1, 13, default=5,
                  hint="Балл по шкале СанПиН. С 8 баллов предмет считается сложным"),
            Field("room_type", "Тип кабинета", "free", required=False, default="",
                  values=self.room_types,
                  hint="Пусто - подойдёт любой обычный кабинет"),
        ]

    def room_types(self):
        types = {r["room_type"] for r in self.db.get_rooms() if r["room_type"]}
        return sorted((types | set(STANDARD_ROOM_TYPES)) - {"обычный"})

    def load_rows(self):
        rows = self.db.get_subjects()
        for row in rows:
            row["room"] = row["room_type"] or "любой обычный"
            row["teachers"] = len(self.db.get_teachers_for_subject(row["id"]))
        return rows

    def to_db(self, values):
        if values["room_type"] == "обычный":
            values["room_type"] = None
        return values

    def insert(self, values):
        values = self.to_db(values)
        return self.db.add_subject(values["name"], values["difficulty"], values["room_type"])


class TeachersTab(TableTab):
    title = "Учителя"
    table = "teachers"
    columns = [("full_name", "ФИО", 230), ("max_lessons_per_day", "Макс. в день", 100),
               ("hours", "Часов в неделю", 115), ("subjects", "Предметы", 300)]
    delete_question = ("Удалить учителя? В учебном плане его предметы останутся "
                       "без учителя, а незакреплённые уроки будут удалены.")

    def make_fields(self):
        return [
            Field("full_name", "ФИО"),
            Field("max_lessons_per_day", "Макс. уроков в день", "int", 1, 10, default=6),
        ]

    def build_extra(self, parent):
        box = ttk.LabelFrame(parent, text="Предметы учителя (отметьте щелчком)", padding=6)
        box.pack(fill="x", pady=(6, 0))
        self.subject_list = tk.Listbox(box, selectmode="multiple", height=7,
                                       exportselection=False, activestyle="none",
                                       selectbackground="#3d6fb6", selectforeground="#ffffff")
        scroll = ttk.Scrollbar(box, orient="vertical", command=self.subject_list.yview)
        self.subject_list.configure(yscrollcommand=scroll.set)
        self.subject_list.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.subject_ids = []

        box = ttk.LabelFrame(parent, text="Когда учитель не может вести уроки", padding=6)
        box.pack(fill="x", pady=(6, 0))
        self.off_tree = ttk.Treeview(box, columns=("day", "lesson", "kind"), show="headings",
                                     height=4, selectmode="browse")
        for key, header, width in (("day", "День", 50), ("lesson", "Урок", 90),
                                   ("kind", "Тип", 150)):
            self.off_tree.heading(key, text=header)
            self.off_tree.column(key, width=width, anchor="w")
        self.off_tree.pack(fill="x")
        controls = ttk.Frame(box)
        controls.pack(fill="x", pady=(6, 0))
        self.off_day = ttk.Combobox(controls, state="readonly", width=5)
        self.off_day.pack(side="left")
        self.off_lesson = ttk.Combobox(controls, state="readonly", width=10)
        self.off_lesson.pack(side="left", padx=4)
        self.off_hard = tk.BooleanVar(value=True)
        ttk.Checkbutton(controls, text="жёсткий запрет", variable=self.off_hard).pack(side="left")
        buttons = ttk.Frame(box)
        buttons.pack(fill="x", pady=(4, 0))
        ttk.Button(buttons, text="Добавить запрет", command=self.add_off).pack(side="left")
        ttk.Button(buttons, text="Удалить запрет", command=self.remove_off).pack(side="left", padx=4)
        ttk.Label(box, text="Жёсткий запрет (методический день) генератор не нарушает; "
                            "без галочки - это пожелание, которое учитывается по возможности.",
                  foreground="#666666", wraplength=330).pack(anchor="w", pady=(4, 0))

    def load_rows(self):
        subjects = {s["id"]: s["name"] for s in self.db.get_subjects()}
        hours = {}
        for item in self.db.get_curriculum():
            if item["teacher_id"] is not None:
                hours[item["teacher_id"]] = hours.get(item["teacher_id"], 0) + item["hours_per_week"]
        rows = self.db.get_teachers()
        for row in rows:
            names = sorted(subjects[s] for s in self.db.get_teacher_subject_ids(row["id"]))
            row["subjects"] = ", ".join(names)
            row["hours"] = hours.get(row["id"], 0)
        return rows

    def refresh(self):
        subjects = self.db.get_subjects()
        self.subject_ids = [s["id"] for s in subjects]
        self.subject_list.delete(0, "end")
        for s in subjects:
            self.subject_list.insert("end", s["name"])
        days, numbers = school_grid(self.db)
        self.off_day["values"] = [DAYS[d] for d in days]
        self.off_lesson["values"] = ["весь день"] + [f"{n}-й урок" for n in numbers]
        if not self.off_day.get():
            self.off_day.current(0)
        if not self.off_lesson.get():
            self.off_lesson.current(0)
        super().refresh()

    def after_select(self):
        self.subject_list.selection_clear(0, "end")
        self.off_tree.delete(*self.off_tree.get_children())
        if self.selected_id is None:
            return
        chosen = set(self.db.get_teacher_subject_ids(self.selected_id))
        for index, subject_id in enumerate(self.subject_ids):
            if subject_id in chosen:
                self.subject_list.selection_set(index)
        for item in self.db.get_unavailability(self.selected_id):
            lesson = "весь день" if item["lesson_number"] is None else f"{item['lesson_number']}-й урок"
            kind = "жёсткий запрет" if item["is_hard"] else "пожелание"
            self.off_tree.insert("", "end", iid=str(item["id"]),
                                 values=(DAYS.get(item["day"], item["day"]), lesson, kind))

    def after_save(self, item_id):
        chosen = [self.subject_ids[i] for i in self.subject_list.curselection()]
        self.db.set_teacher_subjects(item_id, chosen)

    def insert(self, values):
        return self.db.add_teacher(values["full_name"], values["max_lessons_per_day"])

    @safe
    def add_off(self):
        if self.selected_id is None:
            raise ValueError("Сначала выберите учителя в списке")
        day = self.off_day.current() + 1
        index = self.off_lesson.current()
        number = None if index <= 0 else index
        self.db.add_unavailability(self.selected_id, day, number, self.off_hard.get())
        self.after_select()
        self.app.set_status("Запрет добавлен")

    @safe
    def remove_off(self):
        selection = self.off_tree.selection()
        if not selection:
            raise ValueError("Выберите запрет в списке")
        self.db.delete("teacher_unavailability", int(selection[0]))
        self.after_select()
        self.app.set_status("Запрет удалён")


class ClassesTab(TableTab):
    title = "Классы"
    table = "classes"
    columns = [("name", "Класс", 70), ("grade", "Параллель", 80),
               ("students_count", "Учеников", 80), ("max_lessons_per_day", "Макс. в день", 90),
               ("hours", "Часов в неделю", 160), ("home_room", "Свой кабинет", 140)]
    delete_question = "Удалить класс вместе с его учебным планом и расписанием?"

    def make_fields(self):
        return [
            Field("name", "Название", hint="Например, 5А"),
            Field("grade", "Параллель", "int", 1, 11, default=5),
            Field("students_count", "Учеников", "int", 1, 60, default=25),
            Field("max_lessons_per_day", "Макс. уроков в день", "int", 1, 10, default=6,
                  hint="По СанПиН: 1 кл. - 4 (раз в неделю 5), 2-4 - 5, 5-6 - 6, 7-11 - 7"),
            Field("home_room_id", "Свой кабинет", "choice", required=False, default=None,
                  values=lambda: [(NO_VALUE, None)] + [(r["name"], r["id"])
                                                       for r in self.db.get_rooms()]),
        ]

    def load_rows(self):
        rooms = {r["id"]: r["name"] for r in self.db.get_rooms()}
        days, _ = school_grid(self.db)
        hours = {}
        for item in self.db.get_curriculum():
            hours[item["class_id"]] = hours.get(item["class_id"], 0) + item["hours_per_week"]
        rows = self.db.get_classes()
        for row in rows:
            limit = row["max_lessons_per_day"] * len(days)
            row["hours"] = f"{hours.get(row['id'], 0)} (максимум {limit})"
            row["home_room"] = rooms.get(row["home_room_id"], "")
        return rows

    def insert(self, values):
        return self.db.add_class(values["name"], values["grade"], values["students_count"],
                                 values["max_lessons_per_day"], values["home_room_id"])


class CurriculumTab(TableTab):
    title = "Учебный план"
    table = "curriculum"
    columns = [("class_name", "Класс", 70), ("subject_name", "Предмет", 230),
               ("hours_per_week", "Часов в неделю", 110), ("teacher", "Учитель", 260)]
    delete_question = "Удалить предмет из учебного плана класса?"

    def make_fields(self):
        return [
            Field("class_id", "Класс", "choice",
                  values=lambda: [(c["name"], c["id"]) for c in self.db.get_classes()]),
            Field("subject_id", "Предмет", "choice",
                  values=lambda: [(s["name"], s["id"]) for s in self.db.get_subjects()],
                  on_change=self.on_subject_change),
            Field("hours_per_week", "Часов в неделю", "int", 1, 10, default=2),
            Field("teacher_id", "Учитель", "choice", required=False, default=None,
                  values=self.teacher_choices,
                  hint="В списке только учителя, которые ведут выбранный предмет"),
        ]

    def build_top(self, parent):
        top = ttk.Frame(parent)
        top.pack(fill="x", pady=(0, 6))
        ttk.Label(top, text="Показать класс:").pack(side="left")
        self.filter_var = tk.StringVar(value="Все классы")
        self.filter_box = ttk.Combobox(top, textvariable=self.filter_var, state="readonly", width=12)
        self.filter_box.pack(side="left", padx=6)
        self.filter_box.bind("<<ComboboxSelected>>", lambda _e: self.refresh())

    def teacher_choices(self, subject_id=None):
        if subject_id is None:
            subject_id = self.form.value("subject_id") if hasattr(self, "form") else None
        items = [(NO_VALUE, None)]
        if subject_id is not None:
            items += [(t["full_name"], t["id"]) for t in self.db.get_teachers_for_subject(subject_id)]
        return items

    def on_subject_change(self):
        current = self.form.value("teacher_id")
        items = self.teacher_choices()
        self.form.set_choices("teacher_id", items)
        if current is not None and current in [value for _, value in items]:
            self.form.set_value("teacher_id", current)
        elif len(items) == 2:  # ровно один подходящий учитель - выбираем его
            self.form.set_value("teacher_id", items[1][1])
        else:
            self.form.set_value("teacher_id", None)

    def filter_class_id(self):
        classes = {c["name"]: c["id"] for c in self.db.get_classes()}
        return classes.get(self.filter_var.get())

    def refresh(self):
        names = [c["name"] for c in self.db.get_classes()]
        self.filter_box["values"] = ["Все классы"] + names
        if self.filter_var.get() not in names:
            self.filter_var.set("Все классы")
        super().refresh()

    def load_rows(self):
        rows = self.db.get_curriculum(self.filter_class_id())
        for row in rows:
            row["teacher"] = row["teacher_name"] or "не назначен"
        return rows

    def update_summary(self):
        class_id = self.filter_class_id()
        total = sum(row["hours_per_week"] for row in self.rows.values())
        if class_id is None:
            self.summary.set(f"Строк плана: {len(self.rows)}, всего часов в неделю: {total}")
            return
        cls = next(c for c in self.db.get_classes() if c["id"] == class_id)
        days, _ = school_grid(self.db)
        limit = cls["max_lessons_per_day"] * len(days)
        warning = "  - больше, чем помещается в неделю!" if total > limit else ""
        self.summary.set(f"{cls['name']}: {total} ч в неделю, помещается не больше {limit} "
                         f"({cls['max_lessons_per_day']} в день × {len(days)} дней){warning}")

    def before_fill(self, row):
        self.form.set_choices("teacher_id", self.teacher_choices(row["subject_id"]))

    def new_record(self):
        super().new_record()
        class_id = self.filter_class_id()
        if class_id is not None:
            self.form.set_value("class_id", class_id)
        self.on_subject_change()

    def insert(self, values):
        return self.db.add_curriculum(values["class_id"], values["subject_id"],
                                      values["hours_per_week"], values["teacher_id"])


# ---------------------------------------------------------------- школа и звонки

class SchoolTab(ttk.Frame):
    title = "Школа и звонки"

    def __init__(self, master, app):
        super().__init__(master, padding=8)
        self.app = app

        left = ttk.Frame(self)
        left.pack(side="left", fill="y")
        box = ttk.LabelFrame(left, text="Настройки школы", padding=8)
        box.pack(fill="x")
        self.form = Form(box, [
            Field("name", "Название школы", width=34),
            Field("days_per_week", "Учебных дней", "choice",
                  values=lambda: [("5 (пятидневка)", 5), ("6 (шестидневка)", 6)], default=5),
            Field("lessons_per_day", "Уроков в день (макс.)", "int", 1, 10, default=7),
        ])
        ttk.Button(left, text="Сохранить настройки", command=self.save_school).pack(anchor="w", pady=6)

        box = ttk.LabelFrame(left, text="Сводка", padding=8)
        box.pack(fill="x", pady=(10, 0))
        self.stats = tk.StringVar()
        ttk.Label(box, textvariable=self.stats, justify="left").pack(anchor="w")

        box = ttk.LabelFrame(left, text="С чего начать", padding=8)
        box.pack(fill="x", pady=(10, 0))
        ttk.Label(box, justify="left", wraplength=330, text=(
            "1. Задайте настройки школы и звонки.\n"
            "2. Заполните кабинеты, предметы, учителей и классы.\n"
            "3. Внесите учебный план: часы и учителей.\n"
            "4. На вкладке «Расписание» нажмите «Сгенерировать».\n\n"
            "Готовый пример: меню «Файл» - «Создать тестовую базу»."
        )).pack(anchor="w")

        right = ttk.LabelFrame(self, text="Звонковое расписание", padding=8)
        right.pack(side="left", fill="both", expand=True, padx=(12, 0))
        self.bells = ttk.Treeview(right, columns=("number", "start", "end"), show="headings",
                                  height=10, selectmode="browse")
        for key, header in (("number", "Урок"), ("start", "Начало"), ("end", "Конец")):
            self.bells.heading(key, text=header)
            self.bells.column(key, width=90, anchor="center")
        self.bells.pack(fill="x")
        self.bells.bind("<<TreeviewSelect>>", self.on_bell_select)
        controls = ttk.Frame(right)
        controls.pack(fill="x", pady=8)
        self.bell_form = Form(controls, [
            Field("number", "Урок №", "int", 1, 10, default=1),
            Field("start", "Начало (ЧЧ:ММ)", width=8, default="08:30"),
            Field("end", "Конец (ЧЧ:ММ)", width=8, default="09:15"),
        ])
        self.bell_form.clear()
        buttons = ttk.Frame(right)
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Сохранить звонок", command=self.save_bell).pack(side="left")
        ttk.Button(buttons, text="Удалить звонок", command=self.delete_bell).pack(side="left", padx=4)
        ttk.Button(buttons, text="Заполнить по шаблону", command=self.fill_bells).pack(side="left")
        self.problems = tk.StringVar()
        ttk.Label(right, textvariable=self.problems, foreground="#b00020",
                  wraplength=420, justify="left").pack(anchor="w", pady=(8, 0))

    @property
    def db(self):
        return self.app.db

    def refresh(self):
        self.form.reload_choices()
        school = self.db.get_school()
        if school:
            self.form.set_values(school)
        else:
            self.form.clear()
            self.form.set_value("name", "")
        self.bells.delete(*self.bells.get_children())
        for bell in self.db.get_bells():
            self.bells.insert("", "end", iid=str(bell["lesson_number"]),
                              values=(bell["lesson_number"], bell["start_time"], bell["end_time"]))
        problems = self.db.check_bells() if school else []
        self.problems.set("Проблемы: " + "; ".join(problems) if problems else "")
        lessons = self.db.get_all_lessons()
        hours = sum(item["hours_per_week"] for item in self.db.get_curriculum())
        self.stats.set(
            f"Классов: {len(self.db.get_classes())}\n"
            f"Учителей: {len(self.db.get_teachers())}\n"
            f"Кабинетов: {len(self.db.get_rooms())}\n"
            f"Предметов: {len(self.db.get_subjects())}\n"
            f"Часов в учебном плане: {hours}\n"
            f"Уроков в расписании: {len(lessons)} "
            f"(закреплено: {sum(1 for l in lessons if l['is_locked'])})"
        )

    def on_bell_select(self, _event=None):
        selection = self.bells.selection()
        if not selection:
            return
        bell = next(b for b in self.db.get_bells() if b["lesson_number"] == int(selection[0]))
        self.bell_form.set_values({"number": bell["lesson_number"],
                                   "start": bell["start_time"], "end": bell["end_time"]})

    @safe
    def save_school(self):
        values = self.form.get_values()
        self.db.set_school(values["name"], values["days_per_week"], values["lessons_per_day"])
        outside = [l for l in self.db.get_all_lessons()
                   if l["day"] > values["days_per_week"]
                   or l["lesson_number"] > values["lessons_per_day"]]
        self.refresh()
        self.app.set_status("Настройки школы сохранены")
        if outside:
            messagebox.showwarning(
                "Уроки вне сетки",
                f"{len(outside)} урок(ов) в расписании теперь вне учебной недели. "
                f"Перегенерируйте расписание и проверьте закреплённые уроки.", parent=self)

    @safe
    def save_bell(self):
        values = self.bell_form.get_values()
        self.db.set_bell(values["number"], values["start"], values["end"])
        self.refresh()
        self.app.set_status(f"Звонок для урока №{values['number']} сохранён")

    @safe
    def delete_bell(self):
        selection = self.bells.selection()
        if not selection:
            raise ValueError("Выберите звонок в таблице")
        self.db.delete_bell(int(selection[0]))
        self.refresh()

    @safe
    def fill_bells(self):
        school = self.db.get_school()
        if school is None:
            raise ValueError("Сначала сохраните настройки школы")
        if self.db.get_bells() and not messagebox.askyesno(
                "Звонки", "Заменить звонки шаблоном: начало в 08:30, уроки по 45 минут, "
                          "перемены 10 минут, после 2-го и 3-го урока - 20 минут?", parent=self):
            return
        minutes = 8 * 60 + 30
        for number in range(1, school["lessons_per_day"] + 1):
            start, end = minutes, minutes + 45
            self.db.set_bell(number, f"{start // 60:02d}:{start % 60:02d}",
                             f"{end // 60:02d}:{end % 60:02d}")
            minutes = end + (20 if number in (2, 3) else 10)
        self.refresh()
        self.app.set_status("Звонки заполнены по шаблону")


# ---------------------------------------------------------------- расписание

class ScrollFrame(ttk.Frame):
    """Рамка с прокруткой, чтобы сетка помещалась в маленькое окно."""

    def __init__(self, master):
        super().__init__(master)
        self.canvas = tk.Canvas(self, highlightthickness=0, background="#f4f5f7", height=440)
        ybar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
        xbar = ttk.Scrollbar(self, orient="horizontal", command=self.canvas.xview)
        self.inner = tk.Frame(self.canvas, background="#f4f5f7")
        self.inner.bind("<Configure>",
                        lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.canvas.configure(yscrollcommand=ybar.set, xscrollcommand=xbar.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        ybar.grid(row=0, column=1, sticky="ns")
        xbar.grid(row=1, column=0, sticky="ew")
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)


class ScheduleTab(ttk.Frame):
    title = "Расписание"
    VIEWS = ("Класс", "Учитель", "Кабинет")

    def __init__(self, master, app):
        super().__init__(master, padding=8)
        self.app = app
        self.cells = {}          # (day, number) -> (виджет, урок или None)
        self.selected = None     # (day, number)
        self.moving = None       # урок, который переносим
        self.entities = {}       # подпись -> id

        bar = ttk.Frame(self)
        bar.pack(fill="x")
        ttk.Button(bar, text="Сгенерировать расписание", style="Accent.TButton",
                   command=self.generate).pack(side="left")
        ttk.Button(bar, text="Очистить...", command=self.clear).pack(side="left", padx=4)
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=10)
        ttk.Label(bar, text="Показать:").pack(side="left")
        self.view_var = tk.StringVar(value=self.VIEWS[0])
        view_box = ttk.Combobox(bar, textvariable=self.view_var, values=self.VIEWS,
                                state="readonly", width=9)
        view_box.pack(side="left", padx=4)
        view_box.bind("<<ComboboxSelected>>", lambda _e: self.reload_entities(reset=True))
        self.entity_var = tk.StringVar()
        self.entity_box = ttk.Combobox(bar, textvariable=self.entity_var, state="readonly", width=32)
        self.entity_box.pack(side="left")
        self.entity_box.bind("<<ComboboxSelected>>", lambda _e: self.draw_grid())

        actions = ttk.Frame(self)
        actions.pack(fill="x", pady=(8, 6))
        self.lock_button = ttk.Button(actions, text="Закрепить", command=self.toggle_lock)
        self.lock_button.pack(side="left")
        self.move_button = ttk.Button(actions, text="Перенести...", command=self.start_move)
        self.move_button.pack(side="left", padx=4)
        self.add_button = ttk.Button(actions, text="Поставить урок...", command=self.add_lesson)
        self.add_button.pack(side="left")
        self.delete_button = ttk.Button(actions, text="Удалить урок", command=self.delete_lesson)
        self.delete_button.pack(side="left", padx=4)
        self.info = tk.StringVar()
        ttk.Label(actions, textvariable=self.info, foreground="#1d4f91").pack(side="left", padx=10)

        paned = ttk.PanedWindow(self, orient="vertical")
        paned.pack(fill="both", expand=True)
        self.grid_area = ScrollFrame(paned)
        paned.add(self.grid_area, weight=4)
        report_box = ttk.LabelFrame(paned, text="Отчёт", padding=4)
        paned.add(report_box, weight=1)
        self.report = tk.Text(report_box, height=5, wrap="word", state="disabled",
                              font="TkFixedFont")
        scroll = ttk.Scrollbar(report_box, orient="vertical", command=self.report.yview)
        self.report.configure(yscrollcommand=scroll.set)
        self.report.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        legend = ttk.Frame(self)
        legend.pack(fill="x", pady=(4, 0))
        for color, text in ((COLOR_LESSON, "урок"), (COLOR_LOCKED, "закреплён вручную"),
                            (COLOR_SELECTED, "выбран")):
            tk.Label(legend, background=color, width=2, relief="solid", bd=1).pack(side="left")
            ttk.Label(legend, text=text).pack(side="left", padx=(4, 14))
        ttk.Label(legend, text="Щелчок по ячейке выбирает урок, Esc отменяет перенос.",
                  foreground="#666666").pack(side="left")
        app.bind("<Escape>", lambda _e: self.cancel_move())
        self.report_shown = False

    @property
    def db(self):
        return self.app.db

    # --- отчёт
    def set_report(self, text):
        self.report.configure(state="normal")
        self.report.delete("1.0", "end")
        self.report.insert("1.0", text)
        self.report.configure(state="disabled")

    def plan_text(self):
        progress = self.db.get_plan_progress()
        if not progress:
            return "Учебный план пуст."
        problems = [p for p in progress if p["placed"] != p["planned"]]
        if not problems:
            return f"Учебный план выполнен полностью: {sum(p['planned'] for p in progress)} ч."
        lines = ["Расхождения с учебным планом (поставлено / по плану):"]
        for p in problems:
            lines.append(f"  {p['class_name']} - {p['subject_name']}: {p['placed']} / {p['planned']}")
        return "\n".join(lines)

    # --- выбор класса / учителя / кабинета
    def reload_entities(self, reset=False):
        view = self.view_var.get()
        if view == "Класс":
            items = [(c["name"], c["id"]) for c in self.db.get_classes()]
        elif view == "Учитель":
            items = [(t["full_name"], t["id"]) for t in self.db.get_teachers()]
        else:
            items = [(r["name"], r["id"]) for r in self.db.get_rooms()]
        self.entities = dict(items)
        self.entity_box["values"] = [label for label, _ in items]
        if reset or self.entity_var.get() not in self.entities:
            self.entity_var.set(items[0][0] if items else "")
        self.draw_grid()

    def refresh(self):
        self.cancel_move()
        self.reload_entities()
        if not self.report_shown:
            self.set_report(self.plan_text())

    # --- сетка
    def lessons_for_view(self):
        entity_id = self.entities.get(self.entity_var.get())
        if entity_id is None:
            return []
        view = self.view_var.get()
        if view == "Класс":
            return self.db.get_class_schedule(entity_id)
        if view == "Учитель":
            return self.db.get_teacher_schedule(entity_id)
        return self.db.get_room_schedule(entity_id)

    def cell_text(self, lesson):
        view = self.view_var.get()
        teacher = short_name(lesson["teacher_name"])
        if view == "Класс":
            return f"{lesson['subject_name']}\n{teacher}\nкаб. {lesson['room_name']}"
        if view == "Учитель":
            return f"{lesson['class_name']}\n{lesson['subject_name']}\nкаб. {lesson['room_name']}"
        return f"{lesson['class_name']}\n{lesson['subject_name']}\n{teacher}"

    def draw_grid(self):
        for widget in self.grid_area.inner.winfo_children():
            widget.destroy()
        self.cells = {}
        days, numbers = school_grid(self.db)
        bells = {b["lesson_number"]: b for b in self.db.get_bells()}
        grid = {(l["day"], l["lesson_number"]): l for l in self.lessons_for_view()}
        inner = self.grid_area.inner

        def header(text, row, column, width):
            tk.Label(inner, text=text, background=COLOR_HEADER, width=width, height=2,
                     relief="solid", bd=1, font=self.app.fonts["bold"]
                     ).grid(row=row, column=column, sticky="nsew")

        header("№", 0, 0, 3)
        header("Время", 0, 1, 11)
        for column, day in enumerate(days, start=2):
            header(DAYS[day], 0, column, CELL_WIDTH)
        for row, number in enumerate(numbers, start=1):
            header(str(number), row, 0, 3)
            bell = bells.get(number)
            header(f"{bell['start_time']}–{bell['end_time']}" if bell else "", row, 1, 11)
            for column, day in enumerate(days, start=2):
                lesson = grid.get((day, number))
                cell = tk.Label(inner, text=self.cell_text(lesson) if lesson else "",
                                width=CELL_WIDTH, height=3, relief="solid", bd=1,
                                justify="center", wraplength=CELL_WRAP,
                                font=self.app.fonts["cell"])
                cell.grid(row=row, column=column, sticky="nsew")
                cell.bind("<Button-1>", lambda _e, d=day, n=number: self.on_cell_click(d, n))
                self.cells[(day, number)] = (cell, lesson)
        if self.selected not in self.cells:
            self.selected = None
        self.paint()

    def paint(self):
        for key, (cell, lesson) in self.cells.items():
            if key == self.selected:
                color = COLOR_SELECTED
            elif lesson is None:
                color = COLOR_EMPTY
            elif lesson["is_locked"]:
                color = COLOR_LOCKED
            else:
                color = COLOR_LESSON
            cell.configure(background=color)
        lesson = self.selected_lesson()
        state_if = lambda flag: "normal" if flag else "disabled"
        self.lock_button.configure(text="Открепить" if lesson and lesson["is_locked"] else "Закрепить",
                                   state=state_if(lesson is not None))
        self.move_button.configure(state=state_if(lesson is not None))
        self.delete_button.configure(state=state_if(lesson is not None))
        self.add_button.configure(state=state_if(self.selected is not None and lesson is None
                                                 and self.view_var.get() == "Класс"))
        if self.moving is None:
            if lesson:
                status = "закреплён" if lesson["is_locked"] else "не закреплён"
                self.info.set(f"{DAYS[lesson['day']]}, {lesson['lesson_number']}-й урок: "
                              f"{lesson['class_name']} - {lesson['subject_name']}, "
                              f"{lesson['teacher_name']}, каб. {lesson['room_name']} ({status})")
            elif self.selected:
                self.info.set(f"{DAYS[self.selected[0]]}, {self.selected[1]}-й урок: свободно")
            else:
                self.info.set("")

    def selected_lesson(self):
        if self.selected is None:
            return None
        return self.cells[self.selected][1]

    def on_cell_click(self, day, number):
        if self.moving is not None:
            self.finish_move(day, number)
            return
        self.selected = (day, number)
        self.paint()

    # --- действия
    @safe
    def generate(self):
        if self.db.get_school() is None:
            raise ValueError("Сначала задайте настройки школы на вкладке «Школа и звонки»")
        unlocked = sum(1 for l in self.db.get_all_lessons() if not l["is_locked"])
        if unlocked and not messagebox.askyesno(
                "Генерация", f"Незакреплённые уроки ({unlocked}) будут построены заново. "
                             f"Закреплённые останутся на месте. Продолжить?", parent=self):
            return
        self.cancel_move()
        self.app.config(cursor="watch")
        self.app.update_idletasks()
        try:
            result = Generator(self.db).generate()
        finally:
            self.app.config(cursor="")
        self.set_report(result.report() + "\n\n" + self.plan_text())
        self.report_shown = True
        self.draw_grid()
        if result.success:
            self.app.set_status(f"Расписание построено: {result.placed} уроков")
        else:
            self.app.set_status(f"Не удалось поставить уроков: {len(result.unplaced)} - см. отчёт")

    @safe
    def clear(self):
        answer = messagebox.askyesnocancel(
            "Очистка расписания",
            "Удалить также закреплённые вручную уроки?\n\n"
            "Да - удалить всё расписание\nНет - удалить только незакреплённые\nОтмена - ничего не делать",
            parent=self)
        if answer is None:
            return
        self.db.clear_schedule(keep_locked=not answer)
        self.set_report(self.plan_text())
        self.draw_grid()
        self.app.set_status("Расписание очищено")

    @safe
    def toggle_lock(self):
        lesson = self.selected_lesson()
        if lesson is None:
            return
        self.db.set_locked(lesson["id"], not lesson["is_locked"])
        self.draw_grid()

    @safe
    def delete_lesson(self):
        lesson = self.selected_lesson()
        if lesson is None:
            return
        if not messagebox.askyesno("Удаление", f"Удалить урок {lesson['class_name']} - "
                                               f"{lesson['subject_name']}?", parent=self):
            return
        self.db.delete("lessons", lesson["id"])
        self.draw_grid()
        self.set_report(self.plan_text())

    def start_move(self):
        lesson = self.selected_lesson()
        if lesson is None:
            return
        self.moving = lesson
        self.info.set(f"Щёлкните по ячейке, куда перенести «{lesson['subject_name']}» "
                      f"({lesson['class_name']}). Esc - отмена.")

    def cancel_move(self):
        if self.moving is not None:
            self.moving = None
            self.paint()

    @safe
    def finish_move(self, day, number):
        lesson, self.moving = self.moving, None
        self.paint()
        if (day, number) == (lesson["day"], lesson["lesson_number"]):
            self.paint()
            return
        self.check_time_for(lesson["class_id"], lesson["teacher_id"], day, number, lesson["id"])
        room_id = lesson["room_id"]
        if not self.db.is_slot_free(day, number, room_id=room_id):
            rooms = suitable_free_rooms(self.db, lesson["class_id"], lesson["subject_id"],
                                        day, number, ignore_lesson_id=lesson["id"])
            if not rooms:
                raise ValueError("В это время нет свободного подходящего кабинета")
            room_id = rooms[0]["id"]
        self.db.move_lesson(lesson["id"], day, number, room_id)
        self.db.set_locked(lesson["id"], True)  # иначе следующая генерация его передвинет
        self.selected = (day, number)
        self.draw_grid()
        self.app.set_status("Урок перенесён и закреплён")

    def check_time_for(self, class_id, teacher_id, day, number, ignore_id=None):
        """Проверки перед ручной постановкой урока в ячейку."""
        for l in self.db.get_all_lessons():
            if l["id"] == ignore_id or l["day"] != day or l["lesson_number"] != number:
                continue
            if l["class_id"] == class_id:
                raise ValueError(f"У класса в это время уже стоит {l['subject_name']}")
            if l["teacher_id"] == teacher_id:
                raise ValueError(f"Учитель в это время ведёт урок в {l['class_name']}")
        if not self.db.is_teacher_available(teacher_id, day, number):
            if not messagebox.askyesno("Запрет учителя",
                                       "У учителя в это время жёсткий запрет "
                                       "(методический день). Всё равно поставить?", parent=self):
                raise Cancelled()

    def add_lesson(self):
        if self.selected is None or self.selected_lesson() is not None:
            return
        class_id = self.entities.get(self.entity_var.get())
        if class_id is None:
            return
        AddLessonDialog(self, class_id, *self.selected)


class AddLessonDialog(tk.Toplevel):
    """Окно ручной постановки урока в пустую ячейку класса."""

    def __init__(self, tab, class_id, day, number):
        super().__init__(tab)
        self.tab = tab
        self.db = tab.db
        self.class_id, self.day, self.number = class_id, day, number
        self.title("Поставить урок")
        self.transient(tab.winfo_toplevel())
        self.resizable(False, False)
        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        cls = next(c for c in self.db.get_classes() if c["id"] == class_id)
        ttk.Label(body, text=f"{cls['name']}, {DAYS[day]}, {number}-й урок",
                  font=tab.app.fonts["bold"]).grid(row=0, column=0, columnspan=2,
                                                           sticky="w", pady=(0, 8))
        placed = {}
        for l in self.db.get_class_schedule(class_id):
            placed[l["subject_id"]] = placed.get(l["subject_id"], 0) + 1
        self.plan = [item for item in self.db.get_curriculum(class_id) if item["teacher_id"]]
        labels = [f"{item['subject_name']} - {short_name(item['teacher_name'])} "
                  f"({placed.get(item['subject_id'], 0)} из {item['hours_per_week']})"
                  for item in self.plan]
        ttk.Label(body, text="Предмет").grid(row=1, column=0, sticky="w", padx=(0, 8))
        self.subject_box = ttk.Combobox(body, values=labels, state="readonly", width=44)
        self.subject_box.grid(row=1, column=1, sticky="we", pady=3)
        self.subject_box.bind("<<ComboboxSelected>>", lambda _e: self.reload_rooms())
        ttk.Label(body, text="Кабинет").grid(row=2, column=0, sticky="w", padx=(0, 8))
        self.room_box = ttk.Combobox(body, state="readonly", width=44)
        self.room_box.grid(row=2, column=1, sticky="we", pady=3)
        self.locked = tk.BooleanVar(value=True)
        ttk.Checkbutton(body, text="Закрепить урок (генератор его не сдвинет)",
                        variable=self.locked).grid(row=3, column=1, sticky="w", pady=6)
        buttons = ttk.Frame(body)
        buttons.grid(row=4, column=0, columnspan=2, sticky="e")
        ttk.Button(buttons, text="Поставить", command=self.ok).pack(side="left")
        ttk.Button(buttons, text="Отмена", command=self.destroy).pack(side="left", padx=(6, 0))
        self.rooms = []
        if not self.plan:
            ttk.Label(body, text="В учебном плане класса нет предметов с учителем.",
                      foreground="#b00020").grid(row=5, column=0, columnspan=2, sticky="w")
        else:
            self.subject_box.current(0)
            self.reload_rooms()
        try:  # модальное окно: пока оно открыто, главное окно недоступно
            self.wait_visibility()
            self.grab_set()
        except tk.TclError:
            pass

    def reload_rooms(self):
        item = self.plan[self.subject_box.current()]
        self.rooms = suitable_free_rooms(self.db, self.class_id, item["subject_id"],
                                         self.day, self.number)
        self.room_box["values"] = [r["name"] for r in self.rooms]
        if self.rooms:
            self.room_box.current(0)
        else:
            self.room_box.set("нет свободного подходящего кабинета")

    @safe
    def ok(self):
        if not self.plan:
            return
        if not self.rooms or self.room_box.current() < 0:
            raise ValueError("Нет свободного подходящего кабинета")
        item = self.plan[self.subject_box.current()]
        room = self.rooms[self.room_box.current()]
        self.tab.check_time_for(self.class_id, item["teacher_id"], self.day, self.number)
        self.db.add_lesson(self.class_id, item["subject_id"], item["teacher_id"], room["id"],
                           self.day, self.number, is_locked=self.locked.get())
        self.destroy()
        self.tab.draw_grid()
        self.tab.set_report(self.tab.plan_text())
        self.tab.app.set_status("Урок поставлен")


# ---------------------------------------------------------------- главное окно

class App(tk.Tk):
    def __init__(self, path):
        super().__init__()
        self.title(APP_TITLE)
        self.geometry("1280x780")
        self.minsize(1050, 640)
        style = ttk.Style(self)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        # Шрифты на основе системного, чтобы одинаково выглядело в Windows и Linux.
        base = tkfont.nametofont("TkDefaultFont")
        self.fonts = {"cell": base.copy(), "bold": base.copy()}
        self.fonts["bold"].configure(weight="bold")
        style.configure("Treeview", rowheight=24)
        style.map("Treeview", background=[("selected", "#3d6fb6")],
                  foreground=[("selected", "#ffffff")])
        style.configure("Accent.TButton", font=self.fonts["bold"])

        self.db = None
        self.db_path = None
        self._build_menu()
        self.status = tk.StringVar()
        ttk.Label(self, textvariable=self.status, anchor="w", padding=(8, 3),
                  background="#e9ecef").pack(side="bottom", fill="x")
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=6, pady=6)
        self.tabs = [tab(self.notebook, self) for tab in (
            SchoolTab, RoomsTab, SubjectsTab, TeachersTab, ClassesTab, CurriculumTab, ScheduleTab)]
        for tab in self.tabs:
            self.notebook.add(tab, text=tab.title)
        self.notebook.bind("<<NotebookTabChanged>>", lambda _e: self.refresh_current())
        self.protocol("WM_DELETE_WINDOW", self.quit_app)
        self.open_db(path)

    def _build_menu(self):
        menu = tk.Menu(self)
        file_menu = tk.Menu(menu, tearoff=False)
        file_menu.add_command(label="Новая база...", command=self.new_db)
        file_menu.add_command(label="Открыть базу...", command=self.choose_db)
        file_menu.add_command(label="Создать тестовую базу...", command=self.create_test_db)
        file_menu.add_separator()
        file_menu.add_command(label="Выход", command=self.quit_app)
        menu.add_cascade(label="Файл", menu=file_menu)
        help_menu = tk.Menu(menu, tearoff=False)
        help_menu.add_command(label="Как пользоваться", command=self.show_help)
        menu.add_cascade(label="Справка", menu=help_menu)
        self.config(menu=menu)

    def set_status(self, text):
        name = os.path.basename(self.db_path) if self.db_path else ""
        self.status.set(f"База: {name}    {text}")

    def current_tab(self):
        return self.nametowidget(self.notebook.select())

    def refresh_current(self):
        if self.db is not None:
            self.current_tab().refresh()

    def open_db(self, path):
        try:
            new_db = Database(path)
        except sqlite3.Error as error:
            messagebox.showerror("Ошибка", f"Не удалось открыть базу:\n{error}", parent=self)
            return
        if self.db is not None:
            self.db.close()
        self.db = new_db
        self.db_path = path
        self.title(f"{APP_TITLE} - {os.path.basename(path)}")
        for tab in self.tabs:
            if isinstance(tab, ScheduleTab):
                tab.report_shown = False
                tab.selected = None
        if self.db.get_school() is None:
            self.notebook.select(0)
            self.set_status("Новая база: начните с настроек школы")
        else:
            self.set_status("Открыта")
        self.refresh_current()

    def new_db(self):
        path = filedialog.asksaveasfilename(parent=self, title="Новая база данных",
                                            defaultextension=".db",
                                            filetypes=[("База SQLite", "*.db")])
        if not path:
            return
        if os.path.abspath(path) == os.path.abspath(self.db_path or ""):
            messagebox.showerror("Ошибка", "Эта база сейчас открыта", parent=self)
            return
        if os.path.exists(path):
            os.remove(path)
        self.open_db(path)

    def choose_db(self):
        path = filedialog.askopenfilename(parent=self, title="Открыть базу данных",
                                          filetypes=[("База SQLite", "*.db"), ("Все файлы", "*.*")])
        if path:
            self.open_db(path)

    def create_test_db(self):
        path = filedialog.asksaveasfilename(parent=self, title="Создать тестовую базу",
                                            initialfile="school_test.db", defaultextension=".db",
                                            filetypes=[("База SQLite", "*.db")])
        if not path:
            return
        if os.path.abspath(path) == os.path.abspath(self.db_path or ""):
            self.db.close()
            self.db = None
        try:
            import create_test_db
            create_test_db.create(path).close()
        except (ImportError, ValueError, sqlite3.Error) as error:
            messagebox.showerror("Ошибка", f"Не удалось создать тестовую базу:\n{error}", parent=self)
            return
        self.open_db(path)
        self.set_status("Создана тестовая база: 11 классов, 18 учителей")

    def show_help(self):
        messagebox.showinfo("Как пользоваться", (
            "1. «Школа и звонки»: название, число учебных дней и уроков, звонки.\n"
            "2. «Кабинеты», «Предметы», «Учителя», «Классы»: заполните справочники. "
            "Выберите запись в таблице, чтобы изменить её в карточке справа.\n"
            "3. «Учебный план»: для каждого класса - предметы, часы и учитель.\n"
            "4. «Расписание»: нажмите «Сгенерировать». Щёлкните по уроку, чтобы "
            "закрепить, перенести или удалить его. В пустую ячейку класса можно "
            "поставить урок вручную.\n\n"
            "Закреплённые уроки (жёлтые) генератор не трогает.\n"
            "Все изменения сразу сохраняются в файл базы."
        ), parent=self)

    def quit_app(self):
        if self.db is not None:
            self.db.close()
        self.destroy()


def main():
    if len(sys.argv) > 1:
        path = sys.argv[1]
    else:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schedule.db")
    App(path).mainloop()


if __name__ == "__main__":
    main()
