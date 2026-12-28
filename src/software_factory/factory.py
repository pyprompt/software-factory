import asyncio
import sqlite3
import weakref
from collections.abc import Callable

from views import (
    Button, Font, Image, Markdown, MarkdownEditor, ScrollView,
    Text, View, VStack, Window, alert,
)

# PyPrompt's direct-file runner needs the parent package loaded before these submodules.
import software_factory
from software_factory.conversation_titles import idea_title as _idea_title
from software_factory.developing import DevelopmentSession
from software_factory.development_ui import development_card
from software_factory.planning import PlanningSession
from software_factory.task_store import DevelopmentRecord, TaskRecord, TaskStore, is_unavailable
from software_factory.views.production_card import Step, Task, add_production_card_button


async def _poll(callback: weakref.ReferenceType[Callable[[], None]]) -> None:
    # The mounted view owns the callback, not this background task.
    reported = False
    while (refresh := callback()) is not None:
        try:
            refresh()
            reported = False
        except sqlite3.OperationalError as error:
            if not is_unavailable(error):
                alert(error)
                return
            # Goes on, or the cards would stay as they are once it opens again.
            if not reported and 'locked' not in str(error):
                reported = True
                alert(error)
        del refresh
        await asyncio.sleep(0.5)


def _live(view: View, refresh: Callable[[], None]) -> View:
    task: asyncio.Task[None] | None = None

    async def appear() -> None:
        nonlocal task
        if task is None or task.done():
            task = asyncio.create_task(_poll(weakref.ref(refresh)))

    return view.on_appear(appear)


_STATUS = {
    'idle': 'Idea', 'planning': 'Planning…', 'waiting_for_input': 'Your reply is needed',
    'ready': 'Ready for review', 'accepted': 'Accepted', 'failed': 'Planning failed',
}


async def _conversation(session: PlanningSession) -> None:
    try:
        await session.show()
    except Exception as error:
        alert(error)


def _review(session: PlanningSession) -> None:
    document = Markdown('')
    status = Text('')

    def refresh() -> None:
        record = session.record()
        if document.text != (record.plan or ''):
            document.text = record.plan or ''
        status.text = _STATUS[record.status]

    async def discuss() -> None:
        await _conversation(session)

    refresh()
    viewer = ScrollView(VStack(status.font(Font.CAPTION).foreground('secondary'), document,
                               alignment='leading').padding())
    chat = Button(Image.system('bubble.left.and.bubble.right'), action=discuss)
    Window(_live(viewer, refresh).toolbar(chat), title='Plan', sheet=True).show()


def _show_idea_editor(title: str, markdown: str, on_save: Callable[[str], None]) -> None:
    editor = MarkdownEditor(markdown)

    def save() -> None:
        try:
            on_save(editor.text)
        except ValueError as error:
            alert(error)
            return
        except sqlite3.Error:
            alert(RuntimeError("Couldn't save the idea to SQLite. Try again."))
            return
        sheet.close()

    sheet = Window(
        editor.toolbar(Button("Save", action=save)),
        title=title,
        sheet=True,
    )
    sheet.show()


def build_factory_view(store: TaskStore) -> View:
    sessions: dict[int, PlanningSession] = {}
    build_sessions: dict[int, DevelopmentSession] = {}
    records: list[tuple[TaskRecord, DevelopmentRecord | None]] = []
    version: tuple[int, int] | None = None
    builds_restored = False

    def delete(record: TaskRecord) -> None:
        try:
            session = sessions.get(record.plan_id)
            if session is not None and session.busy:
                raise ValueError('Cancel planning or wait for the assistant to finish before deleting this card.')
            store.delete_task(record)
            refresh()
        except (ValueError, sqlite3.Error) as error:
            alert(error)

    def task_view(record: TaskRecord) -> Task:
        if record.plan_id not in sessions:
            sessions[record.plan_id] = PlanningSession(store, record.plan_id)
        session = sessions[record.plan_id]
        state = record.status

        def save_edit(markdown: str) -> None:
            store.update_idea(record.id, markdown)
            refresh()

        def edit_idea() -> None:
            _show_idea_editor('Edit idea', record.idea_markdown, save_edit)

        async def plan() -> None:
            await _conversation(session)

        def review() -> None:
            _review(session)

        def accept() -> None:
            try:
                store.accept(record)
                refresh()
            except (ValueError, sqlite3.Error) as error:
                alert(error)

        icon = {'waiting_for_input': 'questionmark.bubble.fill',
                'failed': 'exclamationmark'}.get(state, 'brain.head.profile')
        footer = None
        if state in ('waiting_for_input', 'failed'):
            hint = 'Reply in Planning' if state == 'waiting_for_input' else 'Planning failed · Tap to retry'
            footer = Button(
                Text(hint).font(Font.CAPTION).bold().foreground('#F59E0B'), action=plan,
            ).button_style('plain')
        return Task(record.conversation_title or _idea_title(record.idea_markdown), [
            Step('Idea', 'lightbulb', state == 'idle', edit_idea),
            Step('Planning', icon, state in ('planning', 'waiting_for_input', 'failed'),
                 plan if record.idea_markdown.strip() else None, working=state == 'planning'),
            Step('Plan', 'list.bullet', state == 'ready', review if record.plan else None),
            Step('Accept', 'checkmark', state == 'accepted', accept if state == 'ready' else None),
        ], footer, on_delete=lambda: delete(record))

    def row_view(record: TaskRecord, build: DevelopmentRecord | None) -> View:
        if build is None:
            return task_view(record)
        if build.id not in build_sessions:
            build_sessions[build.id] = DevelopmentSession(store, build.id)
        return development_card(
            record.conversation_title or _idea_title(record.idea_markdown), build, build_sessions[build.id], _live,
            on_delete=lambda: delete(record),
        )

    def refresh() -> None:
        nonlocal version, records
        # Every commit writes the file. A connection to watch it with would stay open
        # after each import: PyPrompt imports the project again for every run.
        file = store.path.stat()
        current = file.st_mtime_ns, file.st_size
        if version == current:
            return
        builds = {record.plan_id: record for record in store.load_developments()}
        updated = [(record, build) for record in store.load_tasks()
                   if (build := builds.get(record.plan_id)) is None or build.status != 'committed']
        for index, pair in enumerate(updated):
            if index >= len(records):
                rows.content.insert(index, row_view(*pair))
            elif records[index] != pair:
                rows.content[index] = row_view(*pair)
        for index in range(len(records) - 1, len(updated) - 1, -1):
            del rows.content[index]
        removed_plans = sessions.keys() - {record.plan_id for record, _ in updated}
        for plan_id in removed_plans:
            sessions.pop(plan_id)
        removed_builds = build_sessions.keys() - {build.id for _, build in updated if build is not None}
        for build_id in removed_builds:
            build_sessions.pop(build_id)
        records, version = updated, current

    def add_idea() -> None:
        def save_new(markdown: str) -> None:
            store.add_idea(markdown)
            refresh()

        _show_idea_editor('New idea', '', save_new)

    async def restore() -> None:
        nonlocal builds_restored
        snapshot = records
        if not builds_restored:
            builds_restored = True
            for _, build in snapshot:
                if build and build.status in ('building', 'committing'):
                    try:
                        if commit_id := await build_sessions[build.id].restore():
                            alert('Local commit verified', commit_id)
                    except Exception as error:
                        alert(error)
        for record, build in records:
            if build is None and record.status == 'planning':
                session = sessions.get(record.plan_id)
                if session is None:
                    continue
                try:
                    await session.open(restore=True)
                except Exception as error:
                    alert(error)

    rows = VStack(add_production_card_button(add_idea), alignment='leading', spacing=12)
    refresh()
    return _live(ScrollView(rows.padding(16)), refresh).on_appear(restore)


content = build_factory_view(TaskStore())
