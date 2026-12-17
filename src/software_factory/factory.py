import asyncio
import sqlite3
import weakref
from collections.abc import Callable

from views import (
    Button, Font, HStack, Image, Markdown, MarkdownEditor, ScrollView,
    Text, TextField, View, VStack, Window, alert,
)

# PyPrompt's direct-file runner needs the parent package loaded before these submodules.
import software_factory
from software_factory.developing import DevelopmentSession
from software_factory.development_ui import development_card
from software_factory.planning import PlanningSession
from software_factory.task_store import DevelopmentRecord, TaskRecord, TaskStore
from software_factory.views.production_card import Step, Task, add_production_card_button


async def _poll(callback: weakref.ReferenceType[Callable[[], None]]) -> None:
    # The mounted view owns the callback, not this background task.
    while (refresh := callback()) is not None:
        try:
            refresh()
        except sqlite3.OperationalError as error:
            if 'locked' not in str(error):
                alert(error)
                return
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
        await session.open()
    except Exception as error:
        alert(error)
        return
    agent = session.agent
    if not agent:
        alert(ValueError('The conversation is starting. Try again shortly.'))
        return

    messages = VStack(alignment='leading', spacing=16)
    status = Text('')
    field = TextField('Reply, ask a question or request a change')
    controls = HStack()
    previous: tuple[str, bool] | None = None
    count = 0

    def refresh() -> None:
        nonlocal previous, count
        record = session.record()
        state = record.status, session.busy
        if state != previous:
            previous = state
            status.text = _STATUS[record.status]
            controls.content.clear()
            if session.busy:
                status.text = 'Assistant is working…'
                if session.turn and record.status == 'planning':
                    controls.content.append(Button('Cancel', action=cancel))
            elif record.status in ('failed', 'idle'):
                controls.content.append(Button('Retry', action=retry))
            else:
                controls.content.append(field)
                controls.content.append(Button(Image.system('arrow.up.circle.fill'), action=send))
        # Show newest first so the latest question stays visible without scrolling.
        history = agent.messages
        for entry in history[count:]:
            if entry.role not in ('prompt', 'response') or entry.sender or not entry.text:
                continue
            mine = entry.role == 'prompt'
            body = entry.text.removeprefix(f'/planning {session.plan_id} ') if mine else entry.text
            messages.content.insert(0, VStack(
                Text('You' if mine else 'Planner').font(Font.CAPTION).bold().foreground('secondary'),
                Markdown(body), alignment='leading', spacing=4,
            ))
        count = len(history)

    async def send() -> None:
        if not field.text.strip():
            return
        try:
            session.send(field.text)
            field.text = ''
            refresh()
        except (ValueError, sqlite3.Error) as error:
            alert(error)

    async def retry() -> None:
        try:
            await session.open()
            refresh()
        except Exception as error:
            alert(error)

    def cancel() -> None:
        if session.turn:
            session.turn.cancel()

    field.on_submit = send
    refresh()
    chat = VStack(ScrollView(messages), status.font(Font.CAPTION), controls).padding()
    Window(_live(chat, refresh), title='Planning', sheet=True).show()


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


def _idea_title(markdown: str) -> str:
    first_line = markdown.strip().partition("\n")[0]
    return first_line.lstrip("#").strip() or "Untitled idea"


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
    watcher = sqlite3.connect(store.path, check_same_thread=False, timeout=0.2)
    version = -1
    builds_restored = False

    def task_view(record: TaskRecord) -> Task:
        session = sessions.setdefault(record.plan_id, PlanningSession(store, record.plan_id))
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

        def delete() -> None:
            try:
                if session.busy:
                    raise ValueError('Cancel planning or wait for the assistant to finish before deleting this card.')
                store.delete_task(record)
                sessions.pop(record.plan_id, None)
                refresh()
            except (ValueError, sqlite3.Error) as error:
                alert(error)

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
        return Task(_idea_title(record.idea_markdown), [
            Step('Idea', 'lightbulb', state == 'idle', edit_idea),
            Step('Planning', icon, state in ('planning', 'waiting_for_input', 'failed'),
                 plan if record.idea_markdown.strip() else None, working=state == 'planning'),
            Step('Plan', 'list.bullet', state == 'ready', review if record.plan else None),
            Step('Accept', 'checkmark', state == 'accepted', accept if state == 'ready' else None),
        ], footer, on_delete=delete)

    def row_view(record: TaskRecord, build: DevelopmentRecord | None) -> View:
        idea = task_view(record)
        if build is None:
            return idea
        if build.id not in build_sessions:
            build_sessions[build.id] = DevelopmentSession(store, build.id)
        development = development_card(build, build_sessions[build.id], _live)
        return VStack(idea, development.padding(12, edges='leading'), alignment='leading', spacing=8)

    def refresh() -> None:
        nonlocal version, records
        current = watcher.execute('PRAGMA data_version').fetchone()[0]
        if version == current:
            return
        builds = {record.plan_id: record for record in store.load_developments()}
        updated = [(record, builds.get(record.plan_id)) for record in store.load_tasks()]
        for index, pair in enumerate(updated):
            if index >= len(records):
                rows.content.insert(index, row_view(*pair))
            elif records[index] != pair:
                rows.content[index] = row_view(*pair)
        for index in range(len(records) - 1, len(updated) - 1, -1):
            del rows.content[index]
        removed = build_sessions.keys() - {build.id for _, build in updated if build is not None}
        for build_id in removed:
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
                        await build_sessions[build.id].restore()
                    except Exception as error:
                        alert(error)
        for record, _ in snapshot:
            if record.status == 'planning':
                try:
                    await sessions[record.plan_id].open(restore=True)
                except Exception as error:
                    alert(error)

    rows = VStack(add_production_card_button(add_idea), alignment='leading', spacing=12)
    refresh()
    return _live(ScrollView(rows.padding(16)), refresh).on_appear(restore)


content = build_factory_view(TaskStore())
