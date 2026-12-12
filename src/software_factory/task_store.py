import sqlite3
from contextlib import closing
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path


DEFAULT_STEPS = ("Idea", "Plan")


@dataclass(frozen=True)
class TaskRecord:
    id: int
    idea_markdown: str
    steps: tuple[str, ...]


def _task_key(row: tuple[int, str, str]) -> tuple[int, str]:
    return row[0], row[1]


class TaskStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        with closing(self._connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY,
                    idea_markdown TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS task_steps (
                    task_id INTEGER NOT NULL REFERENCES tasks(id),
                    position INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    PRIMARY KEY (task_id, position)
                );
            """)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def load_tasks(self) -> list[TaskRecord]:
        with closing(self._connect()) as db:
            rows = db.execute("""
                SELECT tasks.id, tasks.idea_markdown, task_steps.name
                FROM tasks JOIN task_steps ON tasks.id = task_steps.task_id
                ORDER BY tasks.id, task_steps.position
            """)
            return [
                TaskRecord(task_id, markdown, tuple(row[2] for row in task_rows))
                for (task_id, markdown), task_rows in groupby(rows, key=_task_key)
            ]

    def add_idea(self, markdown: str) -> TaskRecord:
        if not markdown.strip():
            raise ValueError("An idea cannot be blank.")

        with closing(self._connect()) as db, db:
            task_id = db.execute(
                "INSERT INTO tasks (idea_markdown) VALUES (?)", (markdown,)
            ).lastrowid
            if task_id is None:
                raise sqlite3.DatabaseError("Could not retrieve the new task ID")
            db.executemany(
                "INSERT INTO task_steps (task_id, position, name) VALUES (?, ?, ?)",
                [(task_id, position, name) for position, name in enumerate(DEFAULT_STEPS)],
            )

        return TaskRecord(task_id, markdown, DEFAULT_STEPS)

    def update_idea(self, task_id: int, markdown: str) -> None:
        if not markdown.strip():
            raise ValueError("An idea cannot be blank.")

        with closing(self._connect()) as db, db:
            updated = db.execute(
                "UPDATE tasks SET idea_markdown = ? WHERE id = ?",
                (markdown, task_id),
            )
            if updated.rowcount != 1:
                raise ValueError("This idea no longer exists.")
