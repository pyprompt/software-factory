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
    if record.status == 'building' and record.coordination == 'running':
        return 'Helper active or awaiting confirmation · Open Building for updates'
    return {
        'ready': 'Ready to build',
        'building': 'Assistant is working…',
        'review': 'Changes are ready for review',
        'failed': 'Build needs attention',
        'committing': 'Checking and committing the approved changes…',
    }.get(record.status, record.status)


async def _conversation(session: DevelopmentSession) -> None:
    try:
        await session.show()
    except Exception as error:
        alert(error)


async def _approve_review(session: DevelopmentSession, record: DevelopmentRecord,
                          on_success: Callable[[], None] | None = None) -> None:
    if session.approval_pending:
        return
    commit_id = await session.approve(record)
    if commit_id:
        if on_success:
            on_success()
        alert('Local commit created', commit_id)


def _build_sheet(session: DevelopmentSession, record: DevelopmentRecord, live: _Live) -> None:
    is_review = record.status in ('review', 'committing', 'committed') and bool(record.reviewed_tree)
    can_approve = record.complete_review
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
    closed = False

    def close_sheet() -> None:
        nonlocal closed
        if not closed:
            closed = True
            sheet.close()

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
                close_sheet()
        finally:
            busy = ''
            refresh()

    async def dispatch(feedback_text: str | None = None) -> None:
        attempt = await session.start(record, feedback=feedback_text)
        close_sheet()
        await session.show_building(attempt)

    async def start() -> None:
        await perform(dispatch, 'Starting the assistant…')

    async def revise() -> None:
        message = editor.text.strip()
        if not message:
            alert(ValueError('Describe what the assistant should change.'))
            return
        await perform(lambda: dispatch(message), 'Sending feedback…')

    async def approve() -> None:
        await perform(lambda: _approve_review(session, record, close_sheet),
                      'Checking and committing the approved changes…', close=False)

    async def abandon() -> None:
        await perform(lambda: session.abandon(record), 'Checking whether the checkout can be released…')

    async def check_commit() -> None:
        async def recover() -> None:
            if commit_id := await session.restore():
                close_sheet()
                alert('Local commit verified', commit_id)

        await perform(recover, 'Checking the outcome of the previous attempt…', close=False)

    async def show_chat() -> None:
        await _conversation(session)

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
        if closed:
            return
        same_candidate = (current.attempt, current.review_revision, current.reviewed_tree) == (
            record.attempt, record.review_revision, record.reviewed_tree,
        )
        if same_candidate and current.status == 'committed' and is_review:
            close_sheet()
            return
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
        state = (same, same_candidate, mode, busy, current.status, current.conversation_id,
                 current.owns_checkout, current.coordination, current.error, session.approval_pending)
        if previous == state:
            return
        previous = state
        controls.content.clear()
        if busy or session.approval_pending:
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
            elif current.status == 'failed' and current.coordination != 'running':
                controls.content.append(Button('Resume Build', action=start))
            elif current.status == 'review':
                controls.content.append(Text(
                    'Approval creates one local commit; it does not push or merge.'
                ).font(Font.CAPTION).foreground('secondary'))
                controls.content.append(Button('Request Changes', action=lambda: set_mode('feedback')))
                if can_approve:
                    controls.content.append(Button('Accept & Commit', action=approve))
                else:
                    controls.content.append(Text('The review is incomplete and cannot be approved.').font(Font.CAPTION))
            if (not mode and current.owns_checkout and current.status in ('failed', 'review')
                    and current.coordination != 'running'):
                controls.content.append(Button('Abandon Build', action=lambda: set_mode('abandon')))
        if same_candidate and current.status == 'committing' and current.error and not mode:
            controls.content.append(Button('Check Commit Outcome', action=check_commit))
        if current.conversation_id and not mode:
            controls.content.append(Button('Development Conversation', action=show_chat))

    sections = (document, controls) if is_review else (controls, document)
    viewer = ScrollView(VStack(status.font(Font.CAPTION), *sections, alignment='leading', spacing=16).padding())
    title = 'Review Changes' if is_review else 'Development Plan'
    sheet = Window(live(viewer, refresh), title=title, sheet=True)
    refresh()
    if not closed:
        sheet.show()


def development_card(
    title: str, record: DevelopmentRecord, session: DevelopmentSession, live: _Live,
    *, on_delete: Callable[[], None],
) -> Task:
    def details() -> None:
        _build_sheet(session, record, live)

    async def accept() -> None:
        try:
            await _approve_review(session, record)
        except Exception as error:
            alert(error)

    def accepted_plan() -> None:
        viewer = ScrollView(VStack(
            Text(_CHECKOUT_NOTICE).font(Font.CAPTION).foreground('secondary'),
            Markdown(record.accepted_plan),
            alignment='leading', spacing=16,
        ).padding())
        Window(viewer, title='Accepted Plan', sheet=True).show()

    async def conversation() -> None:
        try:
            await session.show_building(record)
        except Exception as error:
            alert(error)

    state = record.status
    ready = state == 'ready'
    failed = state == 'failed'
    building = state == 'building'
    in_review = state in ('review', 'committing')
    can_accept = record.complete_review and not session.approval_pending
    hint = 'Tap Building to start' if ready else _status(record)
    footer: View = Text(hint).font(Font.CAPTION).foreground('#F3F3F3')
    if failed:
        footer = Button(footer, action=details).button_style('plain')
    elif can_accept:
        footer = VStack(footer, Text('Accept & Commit creates one local commit.').font(Font.CAPTION),
                        alignment='leading', spacing=4)
    return Task(title, [
        Step('Ready', 'doc.text', ready, accepted_plan),
        Step('Building', 'exclamationmark' if failed else 'hammer', building or failed,
             conversation if ready or building or record.conversation_id else None, working=building),
        Step('Review', 'arrow.triangle.branch', in_review, details if in_review else None),
        Step('Accept & Commit', 'checkmark', can_accept or state == 'committing', accept if can_accept else None,
             working=state == 'committing' and not record.error),
    ], footer, on_delete=on_delete, delete_prompt=(
        'Permanently delete this card and its saved idea, plan, and development record? '
        'This does not delete Git files or commits.'
    ))
