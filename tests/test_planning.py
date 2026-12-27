import asyncio
import tempfile
import unittest
from pathlib import Path

import software_factory.planning as planning
import software_factory.task_store as task_store
from software_factory.task_store import TaskStore


class FakePlanner:
    def __init__(self) -> None:
        self.conversation_id: str | None = None
        self.is_responding = False
        self.prompts: list[str] = []

    async def respond(self, prompt: str) -> None:
        self.prompts.append(prompt)
        if self.conversation_id is None:
            self.conversation_id = 'planning-conversation'


class PlanningTitleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = TaskStore(Path(directory.name) / 'factory.sqlite')
        self.idea = self.store.add_idea('# Idea title\n\nOriginal text')
        self.session = planning.PlanningSession(self.store, self.idea.plan_id)
        self.fake = FakePlanner()
        self.created: list[str] = []
        self.renamed: list[tuple[str, str]] = []
        self.missing = False
        self.reject_rename = False

        def fantasy_title() -> str:
            return 'The Lanternforge'

        async def new(title: str) -> FakePlanner:
            self.created.append(title)
            self.fake.conversation_id = None
            return self.fake

        async def saved_agent(conversation_id: str) -> FakePlanner:
            if self.missing:
                raise KeyError(conversation_id)
            self.fake.conversation_id = conversation_id
            return self.fake

        def rename(conversation_id: str, title: str) -> None:
            self.renamed.append((conversation_id, title))
            if self.reject_rename:
                raise RuntimeError('Rename did not save.')

        self.addCleanup(setattr, task_store, 'fantasy_title', task_store.fantasy_title)
        task_store.fantasy_title = fantasy_title
        for name, stub in (('new', new), ('agent', saved_agent), ('rename', rename)):
            self.addCleanup(setattr, planning.assistant, name, getattr(planning.assistant, name))
            setattr(planning.assistant, name, stub)

    async def finish(self) -> None:
        if self.session.turn is not None:
            await asyncio.wait_for(self.session.turn, timeout=5)
        await asyncio.sleep(0)

    async def test_first_prompt_uses_persisted_title(self) -> None:
        await self.session.open(restore=True)
        self.assertEqual(self.created, [])
        await self.session.open()
        await self.finish()
        record = self.session.record()
        self.assertEqual(self.created, ['The Lanternforge'])
        self.assertEqual(record.conversation_title, 'The Lanternforge')
        self.assertEqual(record.idea_markdown, self.idea.idea_markdown)
        self.assertEqual(self.fake.prompts, [f'/planning {self.idea.plan_id} {self.idea.idea_markdown}'])

    async def test_legacy_restart_retries_rename_without_renaming_on_restore(self) -> None:
        self.store.attach(self.idea.plan_id, 'legacy-chat')
        self.store.set_status(self.idea.plan_id, 'failed')
        await self.session.open(restore=True)
        self.assertIsNone(self.session.record().conversation_title)
        self.assertEqual(self.renamed, [])
        self.reject_rename = True
        with self.assertRaisesRegex(RuntimeError, 'Rename did not save'):
            await self.session.open()
        self.assertEqual(self.fake.prompts, [])
        self.assertEqual(self.session.record().conversation_title, 'The Lanternforge')
        self.reject_rename = False
        await self.session.open()
        await self.finish()
        self.assertEqual(self.renamed, [('legacy-chat', 'The Lanternforge')] * 2)
        self.assertEqual(len(self.fake.prompts), 1)

    async def test_missing_planning_chat_retry_reuses_saved_title(self) -> None:
        await self.session.open()
        await self.finish()
        self.session.agent = None
        self.missing = True
        with self.assertRaisesRegex(ValueError, 'Conversation not found'):
            await self.session.open()
        await self.session.open()
        await self.finish()
        self.assertEqual(self.created, ['The Lanternforge'] * 2)
        self.assertEqual(self.session.record().conversation_title, 'The Lanternforge')
