from collections.abc import Awaitable, Callable

from views import (
    Button, Font, Markdown, MarkdownEditor, ScrollView, Text, View, VStack, Window, alert,
)

from software_factory.developing import DevelopmentSession
from software_factory.task_store import DevelopmentRecord
from software_factory.views.production_card import Step, Task


_Live = Callable[[View, Callable[[], None]], View]
_CHECKOUT_NOTICE = (
    'Only one build or review can use this checkout at a time. Start with a clean Git '
    'working tree and index. Do not edit or stage files here during the build or review.'
)


def _status(record: DevelopmentRecord) -> str:
    if record.error:
        return record.error
    if record.status == 'committed':
        return f'Local commit: {record.commit_id}'
    return {
        'ready': 'Ready to build',
        'building': 'Assistant is working…',
        'review': 'Changes are ready for review',
        'failed': 'Build needs attention',
        'committing': 'Checking and committing the approved changes…',
    }.get(record.status, record.status)


async def _conversation(session: DevelopmentSession, live: _Live) -> None:
    try:
        await session.open()  # Read existing messages; opening never starts another build turn.
    except Exception as error:
        alert(error)
        return

    status = Text('')
    messages = VStack(alignment='leading', spacing=16)
    empty = Text('The conversation has not been saved yet.').foreground('secondary')
    messages.content.append(empty)
    previous_agent = None
    count = 0
    has_messages = False

    def refresh() -> None:
        nonlocal previous_agent, count, has_messages
        try:
            record = session.record()
        except ValueError as error:
            status.text = str(error)
            return
        status.text = _status(record)
        agent = session.agent
        if agent is None:
            return
        history = agent.messages
        if agent is not previous_agent or len(history) < count:
            previous_agent, count, has_messages = agent, 0, False
            messages.content.clear()
            messages.content.append(empty)
        for entry in history[count:]:
            if entry.role not in ('prompt', 'response') or entry.sender or not entry.text:
                continue
            if not has_messages:
                messages.content.clear()
                has_messages = True
            mine = entry.role == 'prompt'
            body = ('Start Build' if mine and entry.text == f'/developing {record.id}' else entry.text)
            messages.content.insert(0, VStack(
                Text('You' if mine else 'Builder').font(Font.CAPTION).bold().foreground('secondary'),
                Markdown(body), alignment='leading', spacing=4,
            ))
        count = len(history)

    refresh()
    chat = VStack(ScrollView(messages), status.font(Font.CAPTION)).padding()
    Window(live(chat, refresh), title='Development Conversation', sheet=True).show()


def _build_sheet(session: DevelopmentSession, record: DevelopmentRecord, live: _Live) -> None:
    is_review = record.status in ('review', 'committing', 'committed') and bool(record.reviewed_tree)
    can_approve = is_review and bool(record.report and record.review_diff and record.review_files)
    status = Text('')
    controls = VStack(alignment='leading', spacing=8)
    document = VStack(alignment='leading', spacing=16)
    if is_review:
        document.content.append(Text('Summary and verification').font(Font.HEADLINE))
        document.content.append(Markdown(record.report or 'No build report was saved.'))
        document.content.append(Text('Affected files').font(Font.HEADLINE))
        document.content.append(Text('\n'.join(record.review_files)).font(Font.CAPTION).monospaced())
        document.content.append(Text('Git diff').font(Font.HEADLINE))
        document.content.append(Text(record.review_diff or '').font(Font.CAPTION).monospaced())
    else:
        document.content.append(Text('Accepted plan').font(Font.HEADLINE))
        document.content.append(Markdown(record.accepted_plan))

    editor = MarkdownEditor()
    feedback = editor.size(height=120)
    mode = ''
    busy = ''
    previous: tuple[object, ...] | None = None

    async def perform(operation: Callable[[], Awaitable[object]], message: str, *, close: bool = True) -> None:
        nonlocal busy, mode
        if busy:
            return
        busy = message
        refresh()
        try:
            await operation()
        except Exception as error:
            alert(error)
        else:
            mode = ''
            if close:
                sheet.close()
        finally:
            busy = ''
            refresh()

    async def start() -> None:
        await perform(lambda: session.start(record), 'Starting the assistant…')

    async def revise() -> None:
        message = editor.text.strip()
        if not message:
            alert(ValueError('Describe what the assistant should change.'))
            return
        await perform(lambda: session.start(record, feedback=message), 'Sending feedback…')

    async def approve() -> None:
        await perform(lambda: session.approve(record), 'Checking and committing the approved changes…', close=False)

    async def abandon() -> None:
        await perform(lambda: session.abandon(record), 'Checking whether the checkout can be released…')

    async def check_commit() -> None:
        await perform(session.restore, 'Checking the outcome of the previous attempt…', close=False)

    async def show_chat() -> None:
        await _conversation(session, live)

    def set_mode(value: str) -> None:
        nonlocal mode
        mode = value
        refresh()

    def refresh() -> None:
        nonlocal previous
        try:
            current = session.record()
        except ValueError as error:
            status.text = str(error)
            controls.content.clear()
            return
        same_candidate = (current.attempt, current.review_revision, current.reviewed_tree) == (
            record.attempt, record.review_revision, record.reviewed_tree,
        )
        same = same_candidate and current.status == record.status
        if busy:
            hint = busy
        elif not same and not (same_candidate and current.status in ('committing', 'committed')):
            hint = 'This sheet is no longer current. Reopen the Development card.'
            if current.error:
                hint += '\n' + current.error
        else:
            hint = _status(current)
        status.text = hint
        state = same, same_candidate, mode, busy, current.status, current.assistant_id, current.owns_checkout, current.error
        if previous == state:
            return
        previous = state
        controls.content.clear()
        if busy:
            return
        if same:
            if mode == 'abandon':
                controls.content.append(Text(
                    'Release this build only if the original checkout is clean. This does not reset Git or delete files.'
                ).font(Font.CAPTION))
                controls.content.append(Button('Release Checkout', action=abandon))
                controls.content.append(Button('Cancel', action=lambda: set_mode('')))
            elif mode == 'feedback':
                controls.content.append(Text('What should the assistant change?').font(Font.HEADLINE))
                controls.content.append(feedback)
                controls.content.append(Button('Send Feedback', action=revise))
                controls.content.append(Button('Cancel', action=lambda: set_mode('')))
            elif current.status == 'ready':
                controls.content.append(Text(_CHECKOUT_NOTICE).font(Font.CAPTION).foreground('secondary'))
                controls.content.append(Button('Start Build', action=start))
            elif current.status == 'failed':
                controls.content.append(Button('Resume Build', action=start))
            elif current.status == 'review':
                controls.content.append(Text(
                    'Approval creates one local commit; it does not push or merge.'
                ).font(Font.CAPTION).foreground('secondary'))
                controls.content.append(Button('Request Changes', action=lambda: set_mode('feedback')))
                if can_approve:
                    controls.content.append(Button('Accept Changes & Commit', action=approve))
                else:
                    controls.content.append(Text('The review is incomplete and cannot be approved.').font(Font.CAPTION))
            if not mode and current.owns_checkout and current.status in ('failed', 'review'):
                controls.content.append(Button('Abandon Build', action=lambda: set_mode('abandon')))
        if same_candidate and current.status == 'committing' and current.error and not mode:
            controls.content.append(Button('Check Commit Outcome', action=check_commit))
        if current.assistant_id and not mode:
            controls.content.append(Button('Development Conversation', action=show_chat))

    refresh()
    sections = (document, controls) if is_review else (controls, document)
    viewer = ScrollView(VStack(status.font(Font.CAPTION), *sections, alignment='leading', spacing=16).padding())
    title = 'Review Changes' if is_review else 'Development Plan'
    sheet = Window(live(viewer, refresh), title=title, sheet=True)
    sheet.show()


def development_card(record: DevelopmentRecord, session: DevelopmentSession, live: _Live) -> Task:
    def details() -> None:
        _build_sheet(session, session.record(), live)

    def accepted_plan() -> None:
        if session.record().status == 'ready':
            details()
            return
        viewer = ScrollView(Markdown(record.accepted_plan).padding())
        Window(viewer, title='Accepted Plan', sheet=True).show()

    async def conversation() -> None:
        await _conversation(session, live)

    state = record.status
    ready = state == 'ready'
    failed = state == 'failed'
    building = state == 'building'
    in_review = state in ('review', 'committing')
    committed = state == 'committed'
    footer: View = Text(_status(record)).font(Font.CAPTION).foreground('#F3F3F3')
    if failed:
        footer = Button(footer, action=details).button_style('plain')
    return Task('Development', [
        Step('Ready', 'doc.text', ready, accepted_plan),
        Step('Building', 'exclamationmark' if failed else 'hammer', building or failed,
             conversation if building or record.assistant_id else None, working=building),
        Step('Review', 'arrow.triangle.branch', in_review, details if in_review or committed else None,
             working=state == 'committing' and not record.error),
        Step('Committed', 'checkmark', committed, details if committed else None),
    ], footer)
