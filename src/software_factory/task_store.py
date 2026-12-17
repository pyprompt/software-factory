import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path


DATABASE_PATH = Path(__file__).resolve().parents[2] / 'factory.sqlite'
DEFAULT_STEPS = ('Idea', 'Planning', 'Plan', 'Accept')


@dataclass(frozen=True)
class TaskRecord:
    id: int
    plan_id: int
    idea_markdown: str
    plan: str | None = None
    assistant_id: str | None = None
    status: str = 'idle'
    steps: tuple[str, ...] = DEFAULT_STEPS


class TaskStore:
    def __init__(self, path: Path = DATABASE_PATH) -> None:
        self.path = path
        legacy = path.with_suffix('.sqlite3')
        if path == DATABASE_PATH and not path.exists() and legacy.exists():
            with closing(sqlite3.connect(legacy)) as src, closing(self._connect()) as dst:
                src.backup(dst)
        with closing(self._connect()) as db, db:
            db.executescript('''
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS deleted_plan_counter (
                    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
                    last_id INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS plans (
                    id INTEGER PRIMARY KEY,
                    idea TEXT NOT NULL DEFAULT '',
                    plan TEXT,
                    assistant_id TEXT,
                    status TEXT NOT NULL DEFAULT 'idle' CHECK (status IN
                        ('idle','planning','waiting_for_input','ready','accepted','failed'))
                );
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY,
                    plan_id INTEGER NOT NULL UNIQUE REFERENCES plans(id)
                );
                CREATE TABLE IF NOT EXISTS task_steps (
                    task_id INTEGER NOT NULL REFERENCES tasks(id),
                    position INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    PRIMARY KEY (task_id, position)
                );
                CREATE TRIGGER IF NOT EXISTS invalidate_acceptance
                AFTER UPDATE OF plan ON plans
                WHEN NEW.status = 'accepted' AND NEW.plan IS NOT OLD.plan
                BEGIN
                    UPDATE plans SET status = CASE WHEN trim(coalesce(NEW.plan,'')) = ''
                        THEN 'idle' ELSE 'ready' END WHERE id = NEW.id;
                END;
            ''')
            if 'idea_markdown' in {row[1] for row in db.execute('PRAGMA table_info(tasks)')}:
                db.execute('INSERT INTO plans(id, idea) SELECT id, idea_markdown FROM tasks')
                db.execute('ALTER TABLE tasks ADD COLUMN plan_id INTEGER REFERENCES plans(id)')
                db.execute('UPDATE tasks SET plan_id=id')
                db.execute('CREATE UNIQUE INDEX task_plan ON tasks(plan_id)')
                db.execute('ALTER TABLE tasks DROP COLUMN idea_markdown')
                db.executemany('''INSERT INTO task_steps(task_id, position, name)
                                SELECT id, ?, ? FROM tasks WHERE true
                                ON CONFLICT(task_id, position) DO UPDATE SET name=excluded.name''',
                               enumerate(DEFAULT_STEPS))

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path)
        db.execute('PRAGMA foreign_keys = ON')
        return db

    def load_tasks(self) -> list[TaskRecord]:
        with closing(self._connect()) as db:
            return [TaskRecord(*row) for row in db.execute('''
                SELECT t.id, p.id, p.idea, p.plan, p.assistant_id, p.status
                FROM tasks t JOIN plans p ON p.id=t.plan_id ORDER BY t.id
            ''')]

    def get_plan(self, plan_id: int) -> TaskRecord:
        with closing(self._connect()) as db:
            row = db.execute('''SELECT t.id, p.id, p.idea, p.plan, p.assistant_id, p.status
                FROM plans p JOIN tasks t ON t.plan_id=p.id WHERE p.id=?''', (plan_id,)).fetchone()
            if not row:
                raise ValueError('Plan not found.')
            return TaskRecord(*row)

    def delete_task(self, record: TaskRecord) -> None:
        with closing(self._connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('''SELECT p.status FROM tasks t JOIN plans p ON t.plan_id=p.id
                WHERE t.id=? AND p.id=?''', (record.id, record.plan_id)).fetchone()
            if not current or current[0] != record.status:
                raise ValueError('This card has changed. Please try again.')
            if current[0] == 'planning':
                raise ValueError('Cancel planning or wait for it to finish before deleting this card.')
            db.execute('''INSERT INTO deleted_plan_counter VALUES (1, ?)
                ON CONFLICT(singleton) DO UPDATE SET last_id=max(last_id, excluded.last_id)''',
                (record.plan_id,))
            db.execute('DELETE FROM task_steps WHERE task_id=?', (record.id,))
            db.execute('DELETE FROM tasks WHERE id=?', (record.id,))
            db.execute('DELETE FROM plans WHERE id=?', (record.plan_id,))

    def add_idea(self, markdown: str) -> TaskRecord:
        if not markdown.strip():
            raise ValueError('An idea cannot be blank.')
        with closing(self._connect()) as db, db:
            # Saved assistant conversations can still reference deleted plan IDs.
            pid = db.execute('''INSERT INTO plans(id, idea)
                SELECT coalesce(max(id), 0)+1, ? FROM (
                    SELECT max(id) AS id FROM plans UNION ALL SELECT last_id FROM deleted_plan_counter
                )''', (markdown,)).lastrowid
            tid = db.execute('INSERT INTO tasks(plan_id) VALUES (?)', (pid,)).lastrowid
            if pid is None or tid is None:
                raise sqlite3.DatabaseError('Could not create task.')
            db.executemany('INSERT INTO task_steps(task_id, position, name) VALUES (?, ?, ?)',
                           [(tid, i, name) for i, name in enumerate(DEFAULT_STEPS)])
            return TaskRecord(tid, pid, markdown)

    def _change(self, sql: str, values: tuple[object, ...]) -> None:
        with closing(self._connect()) as db, db:
            if db.execute(sql, values).rowcount != 1:
                raise ValueError('This plan changed or is busy. Please refresh and try again.')

    def update_idea(self, task_id: int, markdown: str) -> None:
        if not markdown.strip():
            raise ValueError('An idea cannot be blank.')
        self._change('''UPDATE plans SET idea=?, status=CASE WHEN idea=? THEN status ELSE 'idle' END
            WHERE id=(SELECT plan_id FROM tasks WHERE id=?) AND status!='planning' ''',
            (markdown, markdown, task_id))

    def claim(self, record: TaskRecord) -> None:
        if not record.idea_markdown.strip() or record.status not in ('idle','failed','waiting_for_input'):
            raise ValueError('Cannot start planning now.')
        self._change('''UPDATE plans SET status='planning'
            WHERE id=? AND status=? AND idea=? AND assistant_id IS ?''',
            (record.plan_id, record.status, record.idea_markdown, record.assistant_id))

    def attach(self, plan_id: int, conversation_id: str) -> None:
        self._change('UPDATE plans SET assistant_id=? WHERE id=? AND assistant_id IS NULL',
                     (conversation_id, plan_id))

    def fail(self, plan_id: int) -> None:
        with closing(self._connect()) as db, db:
            db.execute("UPDATE plans SET status='failed' WHERE id=? AND status='planning'", (plan_id,))

    def missing_conversation(self, record: TaskRecord) -> None:
        self._change("""UPDATE plans SET assistant_id=NULL, status='failed'
            WHERE id=? AND assistant_id=? AND status=?""",
            (record.plan_id, record.assistant_id, record.status))

    def set_status(self, plan_id: int, status: str) -> None:
        if status not in ('planning', 'waiting_for_input', 'failed'):
            raise ValueError('Use planning, waiting_for_input or failed; save a plan to mark it ready.')
        self._change('UPDATE plans SET status=? WHERE id=?', (status, plan_id))

    def update_plan(self, plan_id: int, markdown: str) -> None:
        if not markdown.strip():
            raise ValueError('A plan cannot be blank.')
        self._change("UPDATE plans SET plan=?, status='ready' WHERE id=?", (markdown, plan_id))

    def accept(self, record: TaskRecord) -> None:
        if not record.plan or not record.plan.strip():
            raise ValueError('There is no plan to accept.')
        self._change("""UPDATE plans SET status='accepted'
            WHERE id=? AND status='ready' AND plan=?""", (record.plan_id, record.plan))
