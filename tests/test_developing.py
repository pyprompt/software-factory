import asyncio
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

import software_factory.developing as developing
from software_factory.development_git import Baseline, Candidate, GitError, StaleReview, UncertainCommit
from software_factory.task_store import DevelopmentRecord, TaskStore


class FakeBuilder:
    def __init__(self, store: TaskStore, build_id: int) -> None:
        self.store = store
        self.build_id = build_id
        self.conversation_id: str | None = None
        self.is_responding = False
        self.prompts: list[str] = []
        self.reports = True
        self.release = asyncio.Event()
        self.started = asyncio.Event()

    async def respond(self, prompt: str) -> None:
        self.prompts.append(prompt)
        self.is_responding = True
        self.conversation_id = 'development-conversation'
        self.started.set()
        await self.release.wait()
        self.is_responding = False
        if self.reports:
            record = self.store.get_build(self.build_id)
            self.store.report_build(self.build_id, record.attempt, 'Summary and checks')


class DevelopmentSessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = TaskStore(Path(tmp.name) / 'factory.sqlite')
        idea = self.store.add_idea('# Idea')
        self.store.update_plan(idea.plan_id, '# Accepted plan')
        self.store.accept(self.store.get_plan(idea.plan_id))
        self.build = self.store.load_developments()[0]
        self.session = developing.DevelopmentSession(self.store, self.build.id)
        self.fake = FakeBuilder(self.store, self.build.id)
        self.new_calls = 0
        self.agent_calls: list[str] = []
        self.show_calls: list[str] = []
        self.capture_calls = 0
        self.commit_calls = 0
        self.recover_calls = 0
        self.capture_error: GitError | None = None
        self.commit_error: GitError | None = None

        async def new(**_kwargs: str) -> FakeBuilder:
            self.new_calls += 1
            return self.fake

        async def saved_agent(saved_id: str) -> FakeBuilder:
            self.agent_calls.append(saved_id)
            return self.fake

        async def show_saved(saved_id: str) -> None:
            self.show_calls.append(saved_id)

        def capture(*_args: object) -> Candidate:
            self.capture_calls += 1
            if self.capture_error:
                raise self.capture_error
            return Candidate('t', 'diff', ('file',))

        def commit(*_args: object) -> str:
            self.commit_calls += 1
            if self.commit_error:
                raise self.commit_error
            return 'c'

        def recover(*_args: object) -> str:
            self.recover_calls += 1
            return 'c'

        def replace(module: ModuleType, name: str, replacement: Callable[..., object]) -> None:
            self.addCleanup(setattr, module, name, getattr(module, name))
            setattr(module, name, replacement)

        replace(developing.assistant, 'new', new)
        replace(developing.assistant, 'agent', saved_agent)
        replace(developing.assistant, 'show', show_saved)
        replace(developing.git, 'preflight', lambda _root: Baseline('refs/heads/main', 'a'))
        replace(developing.git, 'ensure_baseline', lambda *_args: None)
        replace(developing.git, 'capture', capture)
        replace(developing.git, 'commit_review', commit)
        replace(developing.git, 'recover_commit', recover)

    async def finish(self, session: developing.DevelopmentSession | None = None) -> None:
        session = session or self.session
        self.fake.release.set()
        if session.task is not None:
            await asyncio.wait_for(session.task, timeout=5)
        await asyncio.sleep(0)

    async def build_to_review(self) -> DevelopmentRecord:
        await self.session.start(self.build)
        await self.finish()
        current = self.session.record()
        self.assertEqual(current.status, 'review')
        return current

    async def test_open_never_dispatches_and_duplicate_start_fails(self) -> None:
        await self.session.open()
        self.assertEqual(self.new_calls, 0)
        await self.session.start(self.build)
        await asyncio.wait_for(self.fake.started.wait(), timeout=5)
        other = developing.DevelopmentSession(self.store, self.build.id)
        await other.restore()
        with self.assertRaises(ValueError):
            await other.start(self.build)
        await self.finish()
        await other.open()
        self.assertEqual(self.show_calls, [])
        await other.show()
        self.assertEqual(self.fake.prompts, [f'/developing {self.build.id}'])
        self.assertEqual(self.session.record().status, 'review')
        self.assertEqual(self.agent_calls, ['development-conversation'])
        self.assertEqual(self.show_calls, ['development-conversation'])
        self.assertEqual(self.commit_calls, 0)

    async def test_revision_and_explicit_approval(self) -> None:
        first = await self.build_to_review()
        await self.session.start(first, 'Make this smaller.')
        await self.finish()
        second = self.session.record()
        self.assertEqual(second.status, 'review')
        self.assertGreater(second.review_revision, first.review_revision)
        self.assertIn('Make this smaller.', self.fake.prompts[-1])
        self.assertEqual(self.new_calls, 1)
        with self.assertRaises(ValueError):
            await self.session.approve(first)
        self.assertEqual(self.commit_calls, 0)
        await self.session.approve(second)
        with self.assertRaises(ValueError):
            await self.session.approve(second)
        self.assertEqual(self.commit_calls, 1)
        self.assertEqual(self.session.record().commit_id, 'c')

    async def test_missing_report_and_empty_candidate_fail_without_commit(self) -> None:
        self.fake.reports = False
        await self.session.start(self.build)
        await self.finish()
        self.assertIn('without a build report', self.session.record().error or '')
        self.assertEqual(self.capture_calls, 0)
        self.fake.reports = True
        self.capture_error = GitError('No reviewable changes.')
        await self.session.start(self.session.record())
        await self.finish()
        self.assertEqual(self.session.record().status, 'failed')
        self.assertIn('No reviewable changes', self.session.record().error or '')
        self.assertEqual(self.commit_calls, 0)

    async def test_restore_reattaches_to_active_turn_without_resending(self) -> None:
        current = self.store.claim_build(self.build, 'refs/heads/main', 'a')
        self.fake.conversation_id = 'development-conversation'
        self.fake.is_responding = True
        self.store.attach_build(current, self.fake.conversation_id)
        await self.session.restore()
        self.assertEqual(self.session.record().status, 'building')
        self.store.report_build(self.build.id, current.attempt, 'Done')
        self.fake.is_responding = False
        await self.finish()
        self.assertEqual(self.session.record().status, 'review')
        self.assertEqual(self.fake.prompts, [])

    async def test_restore_interrupted_turn_prompts_manual_resume(self) -> None:
        self.store.claim_build(self.build, 'refs/heads/main', 'a')
        await self.session.restore()
        self.assertEqual(self.session.record().status, 'failed')
        self.assertTrue(self.session.record().owns_checkout)
        self.assertEqual(self.new_calls, 0)
        self.assertEqual(self.commit_calls, 0)

    async def test_stale_review_and_uncertain_commit_reconciliation(self) -> None:
        first = await self.build_to_review()
        self.commit_error = StaleReview('Worktree changed.')
        await self.session.approve(first)
        self.assertEqual(self.session.record().status, 'failed')
        await self.session.start(self.session.record())
        await self.finish()
        self.commit_error = UncertainCommit('Interrupted after ref update.')
        await self.session.approve(self.session.record())
        self.assertEqual(self.session.record().status, 'committing')
        await self.session.restore()
        self.assertEqual(self.session.record().status, 'committed')
        self.assertEqual(self.commit_calls, 2)
        self.assertEqual(self.recover_calls, 1)
