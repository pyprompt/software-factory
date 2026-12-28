import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from software_factory.conversation_titles import fantasy_title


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
    conversation_title: str | None = None
    steps: tuple[str, ...] = DEFAULT_STEPS


@dataclass(frozen=True)
class DevelopmentRecord:
    id: int
    plan_id: int
    accepted_plan: str
    assistant_id: str | None = None
    status: str = 'ready'
    attempt: int = 0
    report: str | None = None
    error: str | None = None
    branch: str | None = None
    baseline: str | None = None
    reviewed_tree: str | None = None
    review_revision: int = 0
    operation_id: str | None = None
    commit_id: str | None = None
    owns_checkout: bool = False
    review_diff: str | None = None
    review_files: tuple[str, ...] = ()
    coordinator_id: str | None = None
    coordination: str | None = None

    @property
    def conversation_id(self) -> str | None:
        if self.coordination is not None:
            return self.coordinator_id
        return self.assistant_id

    @property
    def complete_review(self) -> bool:
        return self.status == 'review' and bool(
            self.report and self.reviewed_tree and self.review_diff and self.review_files
            and (self.coordination is None or self.coordination == 'joined')
        )


_BUILD_FIELDS = '''id, plan_id, accepted_plan, assistant_id, status, attempt, report,
    error, branch, baseline, reviewed_tree, review_revision, operation_id, commit_id,
    checkout_slot IS NOT NULL, review_diff, review_files, coordinator_id, coordination'''


def _build_record(row: tuple) -> DevelopmentRecord:
    return DevelopmentRecord(
        id=row[0], plan_id=row[1], accepted_plan=row[2], assistant_id=row[3],
        status=row[4], attempt=row[5], report=row[6], error=row[7], branch=row[8], baseline=row[9],
        reviewed_tree=row[10], review_revision=row[11], operation_id=row[12], commit_id=row[13],
        owns_checkout=bool(row[14]), review_diff=row[15], review_files=tuple(json.loads(row[16])),
        coordinator_id=row[17], coordination=row[18],
    )


def is_unavailable(error: sqlite3.Error) -> bool:
    """Whether SQLite may get through later: the file is locked, or can't be opened now."""
    return getattr(error, 'sqlite_errorcode', 0) & 0xFF in (
        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_CANTOPEN,
    )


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
                CREATE TABLE IF NOT EXISTS developments (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    plan_id INTEGER NOT NULL UNIQUE REFERENCES plans(id),
                    accepted_plan TEXT NOT NULL,
                    assistant_id TEXT,
                    status TEXT NOT NULL DEFAULT 'ready' CHECK (status IN
                        ('ready','building','review','failed','committing','committed')),
                    attempt INTEGER NOT NULL DEFAULT 0,
                    report TEXT,
                    error TEXT,
                    branch TEXT,
                    baseline TEXT,
                    reviewed_tree TEXT,
                    review_revision INTEGER NOT NULL DEFAULT 0,
                    operation_id TEXT,
                    commit_id TEXT,
                    checkout_slot INTEGER UNIQUE CHECK (checkout_slot IS NULL OR checkout_slot=1),
                    review_diff TEXT,
                    review_files TEXT NOT NULL DEFAULT '[]',
                    CHECK (checkout_slot IS NULL OR (branch IS NOT NULL AND baseline IS NOT NULL)),
                    CHECK (status NOT IN ('building','review','committing') OR checkout_slot IS NOT NULL),
                    CHECK (status NOT IN ('ready','committed') OR checkout_slot IS NULL),
                    CHECK (status NOT IN ('review','committing','committed') OR reviewed_tree IS NOT NULL),
                    CHECK (status NOT IN ('committing','committed') OR operation_id IS NOT NULL),
                    CHECK (status != 'committed' OR commit_id IS NOT NULL)
                );
                CREATE TRIGGER IF NOT EXISTS invalidate_acceptance
                AFTER UPDATE OF plan ON plans
                WHEN NEW.status = 'accepted' AND NEW.plan IS NOT OLD.plan
                BEGIN
                    UPDATE plans SET status = CASE WHEN trim(coalesce(NEW.plan,'')) = ''
                        THEN 'idle' ELSE 'ready' END WHERE id = NEW.id;
                END;
            ''')
            for table, columns in (
                ('plans', ('conversation_title',)),
                ('developments', ('coordinator_id', 'coordination')),
            ):
                existing = {row[1] for row in db.execute(f'PRAGMA table_info({table})')}
                for column in columns:
                    if column not in existing:
                        db.execute(f'ALTER TABLE {table} ADD COLUMN {column} TEXT')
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
            # Use Python's whitespace semantics, as in accept(), when backfilling.
            accepted = db.execute('''SELECT p.id, p.plan FROM plans p JOIN tasks t ON t.plan_id=p.id
                WHERE p.status='accepted' AND p.plan IS NOT NULL AND NOT EXISTS
                (SELECT 1 FROM developments d WHERE d.plan_id=p.id)''').fetchall()
            db.executemany('INSERT INTO developments(plan_id, accepted_plan) VALUES (?, ?)',
                           [(plan_id, plan) for plan_id, plan in accepted if plan.strip()])

    def _connect(self) -> sqlite3.Connection:
        try:
            db = sqlite3.connect(self.path)
        except sqlite3.OperationalError as error:
            # SQLite doesn't say why. The file itself isn't opened to find out: closing
            # it would drop the locks of this process's other connections.
            try:
                os.close(os.open(os.devnull, os.O_RDONLY))
                self.path.parent.stat()
                reason = '' if os.access(self.path, os.R_OK | os.W_OK) else 'no access to the file'
            except OSError as problem:
                reason = problem.strerror or str(problem)
            if reason:
                error.args = (f'{error} ({reason})',)
            raise
        db.execute('PRAGMA foreign_keys = ON')
        return db

    def load_tasks(self) -> list[TaskRecord]:
        with closing(self._connect()) as db:
            return [TaskRecord(*row) for row in db.execute('''
                SELECT t.id, p.id, p.idea, p.plan, p.assistant_id, p.status, p.conversation_title
                FROM tasks t JOIN plans p ON p.id=t.plan_id ORDER BY t.id
            ''')]

    def get_plan(self, plan_id: int) -> TaskRecord:
        with closing(self._connect()) as db:
            row = db.execute('''SELECT t.id, p.id, p.idea, p.plan, p.assistant_id, p.status, p.conversation_title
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
            if db.execute('''SELECT 1 FROM developments WHERE plan_id=? AND status='committed' ''',
                          (record.plan_id,)).fetchone():
                raise ValueError('This build is committed; its saved record is retained.')
            if db.execute('''SELECT 1 FROM developments WHERE plan_id=?
                AND (checkout_slot IS NOT NULL OR status='committing')''', (record.plan_id,)).fetchone():
                raise ValueError('This build owns the checkout or needs commit recovery. Resolve it before deleting.')
            db.execute('DELETE FROM developments WHERE plan_id=?', (record.plan_id,))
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
        title = record.conversation_title or fantasy_title()
        self._change('''UPDATE plans SET status='planning', conversation_title=coalesce(conversation_title, ?)
            WHERE id=? AND status=? AND idea=? AND assistant_id IS ?''',
            (title, record.plan_id, record.status, record.idea_markdown, record.assistant_id))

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
        with closing(self._connect()) as db, db:
            if db.execute('''UPDATE plans SET status='accepted'
                WHERE id=? AND status='ready' AND plan=?''', (record.plan_id, record.plan)).rowcount != 1:
                raise ValueError('This plan changed or is busy. Please refresh and try again.')
            snapshot = db.execute('SELECT accepted_plan FROM developments WHERE plan_id=?',
                                  (record.plan_id,)).fetchone()
            if snapshot is None:
                db.execute('INSERT INTO developments(plan_id, accepted_plan) VALUES (?, ?)',
                           (record.plan_id, record.plan))
            elif snapshot[0] != record.plan:
                raise ValueError('This idea already has an accepted build plan. Use a new idea for the revised plan.')

    def load_developments(self) -> list[DevelopmentRecord]:
        with closing(self._connect()) as db:
            return [_build_record(row) for row in db.execute(f'SELECT {_BUILD_FIELDS} FROM developments ORDER BY id')]

    @staticmethod
    def _get_build(db: sqlite3.Connection, build_id: int) -> DevelopmentRecord:
        row = db.execute(f'SELECT {_BUILD_FIELDS} FROM developments WHERE id=?', (build_id,)).fetchone()
        if row is None:
            raise ValueError('Build not found.')
        return _build_record(row)

    def get_build(self, build_id: int) -> DevelopmentRecord:
        with closing(self._connect()) as db:
            return self._get_build(db, build_id)

    def _build_change(self, record: DevelopmentRecord, changes: str, values: tuple[object, ...],
                      *, condition: str = '1', extra: tuple[object, ...] = (),
                      message: str = 'This build changed or is busy. Please refresh and try again.') -> DevelopmentRecord:
        with closing(self._connect()) as db, db:
            changed = db.execute(f'''UPDATE developments SET {changes}
                WHERE id=? AND status=? AND attempt=? AND review_revision=? AND operation_id IS ?
                AND checkout_slot IS ? AND ({condition})''',
                (*values, record.id, record.status, record.attempt, record.review_revision,
                 record.operation_id, 1 if record.owns_checkout else None, *extra)).rowcount
            if changed != 1:
                raise ValueError(message)
            return self._get_build(db, record.id)

    def claim_build(self, record: DevelopmentRecord, branch: str, baseline: str, *,
                    coordinated: bool = False, coordinator_id: str | None = None) -> DevelopmentRecord:
        """Reserve a Git checkout and claim exactly one new development attempt."""
        if not branch or not baseline or record.status not in ('ready', 'failed', 'review'):
            raise ValueError('Cannot start a build now.')
        if record.coordination == 'running':
            raise ValueError('Verify the previous helper has stopped in the coordinator conversation before resuming.')
        coordinated = coordinated or record.coordination is not None
        return self._build_change(record, '''status='building', checkout_slot=1, branch=?, baseline=?,
            attempt=attempt+1, report=NULL, error=NULL, reviewed_tree=NULL,
            review_diff=NULL, review_files='[]', operation_id=NULL, coordination=?,
            coordinator_id=coalesce(coordinator_id, ?)''',
            (branch, baseline, 'waiting' if coordinated else None, coordinator_id),
            condition='''(coordination IS NULL OR coordination!='running')
                AND (checkout_slot IS NULL OR (branch=? AND baseline=?)) AND NOT EXISTS
                (SELECT 1 FROM developments WHERE checkout_slot=1 AND id!=?)''',
            extra=(branch, baseline, record.id),
            message='The build changed, its checkout moved, or another build owns the checkout.')

    def attach_coordinator(self, record: DevelopmentRecord, conversation_id: str) -> DevelopmentRecord:
        if record.status != 'building' or not conversation_id.strip():
            raise ValueError('Cannot attach this coordinator conversation.')
        return self._build_change(record, 'coordinator_id=?', (conversation_id,),
                                  condition='coordination IS NOT NULL AND (coordinator_id IS NULL OR coordinator_id=?)',
                                  extra=(conversation_id,))

    def coordinate(self, build_id: int, attempt: int, action: str) -> DevelopmentRecord:
        """Record helper intent/exit for this exact attempt, never infer it from a report."""
        record = self.get_build(build_id)
        if record.attempt != attempt or record.coordination is None:
            raise ValueError('This is not the current coordinated attempt.')
        if action == 'begin' and record.status == 'building':
            return self._build_change(record, "coordination='running'", (),
                                      condition="coordination='waiting' AND coordinator_id IS NOT NULL")
        if action == 'join' and record.status == 'building':
            return self._build_change(record, "coordination='joined'", (), condition="coordination='running'")
        if action == 'stopped' and record.status in ('building', 'failed'):
            return self._build_change(record, "coordination='joined', status='failed', error=?",
                                      ('Helper stopped. Resume or release the checkout.',),
                                      condition="coordination='running'")
        raise ValueError('That coordination action is not valid for this attempt.')

    def attach_build(self, record: DevelopmentRecord, conversation_id: str) -> DevelopmentRecord:
        if record.status != 'building' or not conversation_id.strip():
            raise ValueError('Cannot attach this development conversation.')
        return self._build_change(record, 'assistant_id=?', (conversation_id,),
                                  condition='coordination IS NULL AND (assistant_id IS NULL OR assistant_id=?)',
                                  extra=(conversation_id,))

    def report_build(self, build_id: int, attempt: int, markdown: str) -> DevelopmentRecord:
        """Store the first report from the currently active attempt; Git review happens separately."""
        if not markdown.strip():
            raise ValueError('A development report cannot be blank.')
        with closing(self._connect()) as db, db:
            changed = db.execute('''UPDATE developments SET report=?
                WHERE id=? AND attempt=? AND status='building' AND report IS NULL''',
                (markdown, build_id, attempt)).rowcount
            if changed != 1:
                raise ValueError('This attempt is no longer active or already has a report.')
            return self._get_build(db, build_id)

    def fail_build(self, record: DevelopmentRecord, error: str) -> DevelopmentRecord:
        if record.status != 'building':
            raise ValueError('Only an active build can fail.')
        return self._build_change(record, "status='failed', error=?", (error,))

    def review_build(self, record: DevelopmentRecord, tree: str, diff: str,
                     files: tuple[str, ...]) -> DevelopmentRecord:
        if record.status != 'building' or not tree or not files:
            raise ValueError('There are no reviewable changes for this attempt.')
        return self._build_change(record, '''status='review', reviewed_tree=?, review_revision=review_revision+1,
            review_diff=?, review_files=?, error=NULL''', (tree, diff, json.dumps(files)),
            condition="report IS NOT NULL AND (coordination IS NULL OR coordination='joined')")

    def claim_approval(self, record: DevelopmentRecord, operation_id: str) -> DevelopmentRecord:
        """Persist the operation before any write to the real Git index."""
        if not record.complete_review or not operation_id.strip():
            raise ValueError('There is no complete review to approve.')
        return self._build_change(record, "status='committing', operation_id=?, error=NULL", (operation_id,),
                                  condition='''reviewed_tree=? AND branch IS ? AND baseline IS ?
                                      AND report IS NOT NULL AND length(review_diff)>0 AND review_files!='[]'
                                      AND (coordination IS NULL OR coordination='joined')''',
                                  extra=(record.reviewed_tree, record.branch, record.baseline))

    def reject_approval(self, record: DevelopmentRecord, error: str,
                        *, stale: bool = False) -> DevelopmentRecord:
        """Handle a known non-commit. An uncertain outcome must use block_approval instead."""
        if record.status != 'committing':
            raise ValueError('There is no approval to reject.')
        if stale:
            return self._build_change(record, '''status='failed', error=?, operation_id=NULL,
                reviewed_tree=NULL, review_diff=NULL, review_files='[]' ''', (error,))
        return self._build_change(record, '''status='review', error=?, operation_id=NULL,
            review_revision=review_revision+1''', (error,))

    def block_approval(self, record: DevelopmentRecord, error: str) -> DevelopmentRecord:
        if record.status != 'committing':
            raise ValueError('There is no approval to recover.')
        return self._build_change(record, 'error=?', (error,))

    def finish_approval(self, record: DevelopmentRecord, commit_id: str) -> DevelopmentRecord:
        """Release the reservation only after the caller has verified the commit."""
        if record.status != 'committing' or not commit_id.strip():
            raise ValueError('There is no approved commit to finish.')
        return self._build_change(record, "status='committed', commit_id=?, checkout_slot=NULL, error=NULL", (commit_id,))

    def abandon_build(self, record: DevelopmentRecord) -> DevelopmentRecord:
        """Release a failed or reviewed build after the caller verifies the clean original checkout."""
        if record.status not in ('failed', 'review') or not record.owns_checkout:
            raise ValueError('Cannot release this checkout while work or commit recovery is active.')
        return self._build_change(record, '''status='ready', checkout_slot=NULL, branch=NULL,
            baseline=NULL, report=NULL, error=NULL, reviewed_tree=NULL,
            review_diff=NULL, review_files='[]', operation_id=NULL''', (),
            condition="coordination IS NULL OR coordination!='running'",
            message='Verify the previous helper has stopped before releasing the checkout.')
