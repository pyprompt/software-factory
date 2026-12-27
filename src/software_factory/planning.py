import asyncio

from agents import Agent
import pyprompt.assistant as assistant
from views import alert

from software_factory.task_store import TaskRecord, TaskStore


class PlanningSession:
    """Live handle only. The plan and conversation identity live in SQLite."""

    def __init__(self, store: TaskStore, plan_id: int) -> None:
        self.store = store
        self.plan_id = plan_id
        self.agent: Agent | None = None
        self.turn: asyncio.Task[None] | None = None
        self.monitor: asyncio.Task[None] | None = None
        self.lock = asyncio.Lock()

    def record(self) -> TaskRecord:
        return self.store.get_plan(self.plan_id)

    @property
    def busy(self) -> bool:
        return self.turn is not None or self.monitor is not None or bool(self.agent and self.agent.is_responding)

    async def open(self, *, restore: bool = False) -> None:
        async with self.lock:
            record = self.record()
            if restore and (record.status != 'planning' or self.busy):
                return
            if self.agent is None and record.assistant_id:
                try:
                    self.agent = await assistant.agent(record.assistant_id)
                except (KeyError, ValueError):
                    self.store.missing_conversation(record)
                    raise ValueError('Conversation not found. Tap Planning to retry.') from None
            if restore:
                # A previous runtime may have stopped mid-turn. Never resend on launch.
                self.monitor = asyncio.create_task(self._monitor())
                return
            if record.status in ('idle', 'failed') and not self.busy:
                self.store.claim(record)
                try:
                    title = self.record().conversation_title
                    assert title is not None
                    if self.agent is None:
                        self.agent = await assistant.new(title=title)
                    elif record.assistant_id:
                        assistant.rename(record.assistant_id, title)
                    self.start(f'/planning {self.plan_id} {record.idea_markdown}')
                except (Exception, asyncio.CancelledError):
                    self.store.fail(self.plan_id)
                    raise

    async def show(self) -> None:
        await self.open()
        # A new conversation cannot be shown until PyPrompt saves its first prompt.
        conversation_id = self.record().assistant_id
        while conversation_id is None and self.turn is not None:
            await asyncio.sleep(0.1)
            conversation_id = self.record().assistant_id
        if conversation_id is None:
            raise ValueError('The planning conversation has not been saved yet.')
        await assistant.show(conversation_id)

    def start(self, prompt: str) -> None:
        if self.agent is None:
            raise ValueError('No conversation available.')
        self.turn = asyncio.create_task(self._respond(self.agent, prompt))
        # Also runs if cancelled before the coroutine gets its first timeslice.
        self.turn.add_done_callback(self._finished)

    def _finished(self, turn: asyncio.Task[None]) -> None:
        if self.turn is turn:
            self.turn = None
            # Only an unfinished planning turn fails. Never undo a completed save.
            self.store.fail(self.plan_id)

    async def _respond(self, agent: Agent, prompt: str) -> None:
        try:
            reply = asyncio.ensure_future(agent.respond(prompt))
            try:
                # PyPrompt allocates the ID only when the first message is saved.
                if not self.record().assistant_id:
                    while not agent.conversation_id and not reply.done():
                        await asyncio.sleep(0.1)
                    if agent.conversation_id:
                        self.store.attach(self.plan_id, agent.conversation_id)
                await reply
                if not agent.conversation_id:
                    raise RuntimeError('Conversation could not be saved.')
            finally:
                if not reply.done():
                    reply.cancel()
        except Exception as error:
            alert(error)

    async def _monitor(self) -> None:
        try:
            while self.agent and self.agent.is_responding:
                await asyncio.sleep(0.5)
            self.store.fail(self.plan_id)
        finally:
            self.monitor = None
