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
        self.joins = True
        self.launch_error: RuntimeError | None = None
        self.save = asyncio.Event()
        self.save.set()
        self.release = asyncio.Event()
        self.started = asyncio.Event()

    async def respond(self, prompt: str) -> None:
        self.prompts.append(prompt)
        self.is_responding = True
        self.started.set()
        await self.save.wait()
        if self.launch_error:
            self.is_responding = False
            raise self.launch_error
        if self.conversation_id is None:
            self.conversation_id = 'coordinator-conversation'
        record = self.store.get_build(self.build_id)
        while not record.coordinator_id:
            await asyncio.sleep(0.01)
            record = self.store.get_build(self.build_id)
        self.store.coordinate(record.id, record.attempt, 'begin')
        await self.release.wait()
        if self.reports:
            self.store.report_build(self.build_id, record.attempt, 'Summary and checks')
        if self.joins:
            self.store.coordinate(record.id, record.attempt, 'join')
        self.is_responding = False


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
        self.new_titles: list[str] = []
        self.missing_agents: set[str] = set()
        self.agent_calls: list[str] = []
        self.show_calls: list[str] = []
        self.capture_calls = 0
        self.commit_calls = 0
        self.recover_calls = 0
        self.preflight_error: GitError | None = None
        self.capture_error: GitError | None = None
        self.commit_error: GitError | None = None

        async def new(*, title: str) -> FakeBuilder:
            self.new_calls += 1
            self.new_titles.append(title)
            self.fake.conversation_id = None
            return self.fake

        async def saved_agent(saved_id: str) -> FakeBuilder:
            self.agent_calls.append(saved_id)
            if saved_id in self.missing_agents:
                raise KeyError(saved_id)
            self.fake.conversation_id = saved_id
            return self.fake

        async def show_saved(saved_id: str) -> None:
            self.show_calls.append(saved_id)

        def preflight(_root: Path) -> Baseline:
            if self.preflight_error:
                raise self.preflight_error
            return Baseline('refs/heads/main', 'a')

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
        replace(developing.git, 'preflight', preflight)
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
        self.assertEqual(self.fake.prompts, [f'/coordinate-build {self.build.id} 1'])
        self.assertEqual(self.session.record().status, 'review')
        self.assertEqual(self.agent_calls, ['coordinator-conversation'])
        self.assertEqual(self.show_calls, ['coordinator-conversation'])
        self.assertEqual(self.commit_calls, 0)

    async def test_building_waits_for_save_and_coalesces_overlapping_taps(self) -> None:
        self.fake.save.clear()
        opening = asyncio.create_task(self.session.show_building(self.build))
        duplicate = asyncio.create_task(self.session.show_building(self.build))
        try:
            await asyncio.wait_for(self.fake.started.wait(), timeout=5)
            await asyncio.wait_for(duplicate, timeout=1)
            building = self.session.record()
            self.assertEqual(building.status, 'building')
            self.assertIsNone(building.conversation_id)
            await self.session.show_building(building)
            self.assertEqual(self.show_calls, [])
            self.assertFalse(opening.done())

            self.fake.save.set()
            await asyncio.wait_for(opening, timeout=5)
            self.assertTrue(self.fake.is_responding)
            self.assertEqual(self.show_calls, ['coordinator-conversation'])
            self.assertEqual(self.fake.prompts, [f'/coordinate-build {self.build.id} 1'])
            self.assertEqual(self.new_calls, 1)
            self.assertEqual(self.session.record().attempt, self.build.attempt + 1)
        finally:
            self.fake.save.set()
            await self.finish()

    async def test_building_reopens_existing_attempt_without_dispatch(self) -> None:
        review = await self.build_to_review()
        reloaded = developing.DevelopmentSession(self.store, self.build.id)
        await reloaded.show_building(review)
        await reloaded.show_building(self.build)  # A stale Ready card cannot restart it.
        self.assertEqual(self.show_calls, ['coordinator-conversation'] * 2)
        self.assertEqual(self.fake.prompts, [f'/coordinate-build {self.build.id} 1'])
        self.assertEqual(self.session.record().attempt, review.attempt)

    async def test_building_reports_launch_failure_without_opening_chat(self) -> None:
        self.fake.launch_error = RuntimeError('Launch stopped before saving.')
        with self.assertRaisesRegex(ValueError, 'Launch stopped before saving'):
            await asyncio.wait_for(self.session.show_building(self.build), timeout=5)
        self.assertEqual(self.session.record().status, 'failed')
        self.assertIsNone(self.session.record().assistant_id)
        self.assertEqual(self.show_calls, [])

    async def test_building_preflight_failure_leaves_attempt_ready(self) -> None:
        self.preflight_error = GitError('Checkout is not clean.')
        with self.assertRaisesRegex(GitError, 'Checkout is not clean'):
            await asyncio.wait_for(self.session.show_building(self.build), timeout=5)
        self.assertEqual(self.session.record(), self.build)
        self.assertEqual(self.new_calls, 0)
        self.assertEqual(self.fake.prompts, [])
        self.assertEqual(self.show_calls, [])

    async def test_waiting_building_tap_does_not_open_a_replacement_attempt(self) -> None:
        current = self.store.claim_build(self.build, 'refs/heads/main', 'a')
        opening = asyncio.create_task(self.session.show_building(current))
        await asyncio.sleep(0)
        failed = self.store.fail_build(current, 'Interrupted.')
        replacement = self.store.claim_build(failed, 'refs/heads/main', 'a')
        self.store.attach_build(replacement, 'different-conversation')
        with self.assertRaisesRegex(ValueError, 'attempt changed'):
            await asyncio.wait_for(opening, timeout=5)
        self.assertEqual(self.show_calls, [])
        self.assertEqual(self.fake.prompts, [])

    async def test_waiting_building_tap_stops_when_build_is_deleted(self) -> None:
        current = self.store.claim_build(self.build, 'refs/heads/main', 'a')
        opening = asyncio.create_task(self.session.show_building(current))
        await asyncio.sleep(0)
        failed = self.store.fail_build(current, 'Interrupted.')
        self.store.abandon_build(failed)
        self.store.delete_task(self.store.get_plan(current.plan_id))
        with self.assertRaisesRegex(ValueError, 'Build not found'):
            await asyncio.wait_for(opening, timeout=5)
        self.assertEqual(self.show_calls, [])
        self.assertEqual(self.fake.prompts, [])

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

    async def test_saved_planner_is_the_parent_and_busy_parent_is_retryable(self) -> None:
        self.store.attach(self.build.plan_id, 'planning-conversation')
        self.fake.is_responding = True
        with self.assertRaisesRegex(ValueError, 'planning assistant is busy'):
            await self.session.show_building(self.build)
        self.assertEqual(self.session.record(), self.build)
        self.assertEqual(self.fake.prompts, [])
        self.fake.is_responding = False
        await self.session.show_building(self.build)
        await self.finish()
        record = self.session.record()
        self.assertEqual(self.new_calls, 0)
        self.assertEqual(self.show_calls, ['planning-conversation'])
        self.assertEqual(record.coordinator_id, 'planning-conversation')
        self.assertIsNone(record.assistant_id)
        self.assertEqual(record.status, 'review')

    async def test_missing_legacy_planner_gets_one_fallback_with_saved_title(self) -> None:
        idea = self.store.get_plan(self.build.plan_id)
        self.store.update_idea(idea.id, '# Revised idea')
        self.store.claim(self.store.get_plan(idea.plan_id))
        self.store.attach(idea.plan_id, 'missing-planning-conversation')
        title = self.store.get_plan(idea.plan_id).conversation_title
        self.missing_agents.add('missing-planning-conversation')
        first = await self.build_to_review()
        self.assertEqual(self.new_titles, [title])
        self.assertEqual(self.agent_calls, ['missing-planning-conversation'])
        reloaded = developing.DevelopmentSession(self.store, self.build.id)
        await reloaded.start(first, 'Reply from the planner.')
        await self.finish(reloaded)
        self.assertEqual(self.new_calls, 1)
        self.assertEqual(self.agent_calls[-1], first.coordinator_id)
        self.assertIn('Reply from the planner.', self.fake.prompts[-1])
        self.assertEqual(reloaded.record().accepted_plan, self.build.accepted_plan)

    async def test_report_without_join_survives_idle_parent_restore_and_blocks_review(self) -> None:
        active = self.store.claim_build(self.build, 'refs/heads/main', 'a',
                                        coordinated=True, coordinator_id='planning-conversation')
        self.store.coordinate(active.id, active.attempt, 'begin')
        self.store.report_build(active.id, active.attempt, 'Helper reported before finishing')
        await self.session.restore()
        await asyncio.sleep(0)
        self.assertEqual(self.capture_calls, 0)
        self.assertEqual(self.session.record().status, 'building')
        self.assertTrue(self.session.record().owns_checkout)
        self.assertEqual(self.fake.prompts, [])
        self.store.coordinate(active.id, active.attempt, 'join')
        await self.finish()
        self.assertEqual(self.session.record().status, 'review')
        self.assertEqual(self.capture_calls, 1)

    async def test_interrupted_helper_must_be_verified_before_resume_or_abandon(self) -> None:
        active = self.store.claim_build(self.build, 'refs/heads/main', 'a',
                                        coordinated=True, coordinator_id='lost-parent')
        self.store.coordinate(active.id, active.attempt, 'begin')
        self.missing_agents.add('lost-parent')
        await self.session.restore()
        failed = self.session.record()
        self.assertEqual(failed.status, 'failed')
        self.assertIn('exit is unverified', failed.error or '')
        with self.assertRaisesRegex(ValueError, 'exit is unverified'):
            await self.session.start(failed)
        with self.assertRaisesRegex(ValueError, 'exit is unverified'):
            await self.session.abandon(failed)
        self.assertEqual(self.session.record(), failed)
        self.assertTrue(failed.owns_checkout)
        stopped = self.store.coordinate(active.id, active.attempt, 'stopped')
        self.missing_agents.clear()
        await self.session.abandon(stopped)
        self.assertEqual(self.session.record().status, 'ready')
        self.assertFalse(self.session.record().owns_checkout)
        self.assertEqual(self.fake.prompts, [])

    async def test_known_commit_failure_keeps_review_but_old_callback_cannot_retry(self) -> None:
        review = await self.build_to_review()
        self.commit_error = GitError('Commit cannot be made.')
        self.assertIsNone(await self.session.approve(review))
        current = self.session.record()
        self.assertEqual(current.status, 'review')
        self.assertEqual(current.error, 'Commit cannot be made.')
        self.assertTrue(current.owns_checkout)
        self.assertIsNone(current.commit_id)
        with self.assertRaises(ValueError):
            await self.session.approve(review)
        self.assertEqual(self.commit_calls, 1)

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
