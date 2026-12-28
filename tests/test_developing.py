import asyncio
import sqlite3
import tempfile
import threading
import unittest
from collections.abc import Callable, Coroutine, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from types import CoroutineType, ModuleType
from typing import Any

import software_factory.developing as developing
from software_factory.development_git import Baseline, Candidate, GitError, StaleReview, UncertainCommit
from software_factory.task_store import DevelopmentRecord, TaskStore


@contextmanager
def patched(target: object, name: str, replacement: object) -> Iterator[None]:
    previous = getattr(target, name)
    setattr(target, name, replacement)
    try:
        yield
    finally:
        setattr(target, name, previous)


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
        self.running = asyncio.Event()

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
        self.running.set()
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

    async def test_saved_chat_reopens_when_factory_database_cannot_open(self) -> None:
        review = await self.build_to_review()
        original = self.store.path
        self.store.path = original.parent / 'missing-directory' / original.name
        try:
            await self.session.show_building(review)
            with self.assertRaises(sqlite3.OperationalError) as failure:
                await self.session.show_building(self.build)
            self.assertEqual(failure.exception.sqlite_errorcode, sqlite3.SQLITE_CANTOPEN)
        finally:
            self.store.path = original
        self.assertEqual(self.show_calls, ['coordinator-conversation'])
        self.assertEqual(self.fake.prompts, [f'/coordinate-build {self.build.id} 1'])
        self.assertEqual(self.session.record(), review)

    async def test_build_goes_on_after_database_could_not_open(self) -> None:
        # The coordinator's turn ends while its helper works, as after a question to the user.
        self.fake.joins = False
        self.fake.release.set()
        await self.session.start(self.build)
        task = self.session.task
        assert task is not None
        while self.fake.is_responding or not self.fake.running.is_set():
            await asyncio.sleep(0.01)
        self.store.path.chmod(0)
        try:
            with self.assertRaises(sqlite3.OperationalError) as failure:
                self.store.get_build(self.build.id)
            self.assertEqual(failure.exception.sqlite_errorcode, sqlite3.SQLITE_CANTOPEN)
            self.assertIn('no access to the file', str(failure.exception))
            await asyncio.sleep(0.6)
        finally:
            self.store.path.chmod(0o644)
        self.store.coordinate(self.build.id, self.build.attempt + 1, 'join')
        await asyncio.wait_for(task, timeout=5)
        self.assertEqual(self.session.record().status, 'review')

    async def test_failed_turn_is_saved_once_database_opens(self) -> None:
        self.store.attach(self.build.plan_id, 'saved-coordinator')
        self.fake.launch_error = RuntimeError('The turn failed.')
        self.fake.save.clear()
        await self.session.start(self.build)
        task = self.session.task
        assert task is not None
        await asyncio.wait_for(self.fake.started.wait(), timeout=5)
        self.store.path.chmod(0)
        try:
            self.fake.save.set()
            await asyncio.sleep(0.6)
        finally:
            self.store.path.chmod(0o644)
        await asyncio.wait_for(task, timeout=5)
        self.assertEqual(self.session.record().status, 'failed')
        self.assertIn('The turn failed.', self.session.record().error or '')

    async def test_building_waits_for_database_then_opens_chat(self) -> None:
        self.store.attach(self.build.plan_id, 'saved-coordinator')
        self.store.path.chmod(0)
        opening = asyncio.create_task(self.session.show_building(self.build))
        try:
            await asyncio.sleep(0.6)
        finally:
            self.store.path.chmod(0o644)
        await asyncio.wait_for(opening, timeout=5)
        self.assertEqual(self.show_calls, ['saved-coordinator'])
        await self.finish()
        self.assertEqual(self.session.record().status, 'review')

    async def test_raw_coordinator_failure_keeps_saved_chat_and_reports_its_stage(self) -> None:
        self.store.attach(self.build.plan_id, 'saved-coordinator')
        self.fake.launch_error = RuntimeError('unable to open database file')
        await self.session.start(self.build)
        await self.finish()
        failed = self.session.record()
        self.assertEqual(failed.status, 'failed')
        self.assertEqual(failed.coordinator_id, 'saved-coordinator')
        self.assertEqual(failed.coordination, 'waiting')
        self.assertTrue(failed.owns_checkout)
        self.assertIn('Could not complete the coordinator turn: unable to open database file', failed.error or '')
        await self.session.show_building(failed)
        self.assertEqual(self.show_calls, ['saved-coordinator'])
        self.assertEqual(self.fake.prompts, [f'/coordinate-build {self.build.id} 1'])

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
        failed = self.session.record()
        self.assertEqual(failed.status, 'failed')
        self.assertTrue(failed.owns_checkout)
        self.assertIsNone(failed.reviewed_tree)
        self.assertIsNone(failed.commit_id)
        self.assertIn('Resume Build', failed.error or '')
        with self.assertRaises(ValueError):
            await self.session.approve(first)
        self.assertEqual(self.commit_calls, 1)
        await self.session.start(failed)
        await self.finish()
        self.commit_error = UncertainCommit('Interrupted after ref update.')
        await self.session.approve(self.session.record())
        self.assertEqual(self.session.record().status, 'committing')
        await self.session.restore()
        self.assertEqual(self.session.record().status, 'committed')
        self.assertEqual(self.commit_calls, 2)
        self.assertEqual(self.recover_calls, 1)

    def force_mobile_lease(self, mobile: bool = True) -> None:
        self.enterContext(patched(developing, '_uses_mobile_lease', lambda: mobile))

    def assert_database_writable(self, path: Path) -> None:
        with closing(sqlite3.connect(path, timeout=0)) as writer, writer:
            writer.execute('CREATE TABLE lease_probe (value INTEGER)')
            writer.execute('INSERT INTO lease_probe VALUES (42)')
        with closing(sqlite3.connect(path, timeout=0)) as reader:
            self.assertEqual(reader.execute('SELECT value FROM lease_probe').fetchall(), [(42,)])

    async def test_mobile_live_build_leaves_databases_writable_and_blocks_other_windows(self) -> None:
        self.force_mobile_lease()
        operations = Path(f'{self.store.path}-operations')
        with closing(sqlite3.connect(operations)):
            pass  # An operations database left behind by a previous version.
        idea = self.store.add_idea('# Another idea')
        self.store.update_plan(idea.plan_id, '# Another accepted plan')
        self.store.accept(self.store.get_plan(idea.plan_id))
        alias = self.store.path.with_name('alias.sqlite')
        alias.symlink_to(self.store.path)
        reopened_store = TaskStore(alias)
        reopened = developing.DevelopmentSession(reopened_store, self.build.id)
        other_build = next(b for b in reopened_store.load_developments() if b.id != self.build.id)
        competing = developing.DevelopmentSession(reopened_store, other_build.id)
        independent = developing.DevelopmentSession(TaskStore(self.store.path.with_name('second.sqlite')), 1)

        await self.session.start(self.build)
        try:
            await asyncio.wait_for(self.fake.running.wait(), timeout=5)
            self.assert_database_writable(self.store.path)
            self.assert_database_writable(operations)
            self.assert_database_writable(independent.store.path)
            live = self.session.record()
            self.assertIsNone(await reopened.restore())
            self.assertIsNone(reopened.task)
            self.assertEqual(reopened.record(), live)
            self.assertEqual(self.agent_calls, [])
            await reopened.show_building(live)
            self.assertEqual(self.show_calls, ['coordinator-conversation'])
            for session, record in ((reopened, self.build), (competing, other_build)):
                with self.assertRaisesRegex(ValueError, 'development operation is already running'):
                    await session.start(record)
            independent_lease = independent._lease()
            assert independent_lease is not None
            independent_lease.close()
            self.assertEqual(self.fake.prompts, [f'/coordinate-build {self.build.id} 1'])
        finally:
            await self.finish()

        self.assertEqual(await reopened.approve(reopened.record()), 'c')
        self.assertEqual(reopened.record().status, 'committed')

    async def test_desktop_live_build_locks_only_the_operations_database(self) -> None:
        self.force_mobile_lease(False)
        operations = Path(f'{self.store.path}-operations')
        await self.session.start(self.build)
        try:
            await asyncio.wait_for(self.fake.running.wait(), timeout=5)
            self.assert_database_writable(self.store.path)
            with closing(sqlite3.connect(operations, timeout=0)) as writer:
                with self.assertRaisesRegex(sqlite3.OperationalError, 'locked'):
                    writer.execute('BEGIN IMMEDIATE')
        finally:
            await self.finish()
        with closing(sqlite3.connect(operations, timeout=0)) as writer:
            writer.execute('BEGIN IMMEDIATE')
        self.assert_database_writable(operations)

    async def test_desktop_propagates_unexpected_sqlite_errors(self) -> None:
        self.force_mobile_lease(False)
        Path(f'{self.store.path}-operations').mkdir()
        with self.assertRaises(sqlite3.OperationalError):
            self.session._lease(restoring=True)

    async def test_mobile_release_is_idempotent_and_does_not_remove_a_new_owner(self) -> None:
        self.force_mobile_lease()
        first = self.session._lease()
        assert first is not None
        first.close()
        second = self.session._lease()
        assert second is not None
        try:
            first.close()
            self.assertIsNone(self.session._lease(restoring=True))
        finally:
            second.close()
        self.assertFalse(Path(f'{self.store.path}-operations').exists())

    async def test_mobile_lease_releases_after_preflight_and_scheduling_failures(self) -> None:
        self.force_mobile_lease()
        self.preflight_error = GitError('Checkout is not clean.')
        with self.assertRaises(GitError):
            await self.session.start(self.build)
        self.assertEqual(self.session.record(), self.build)
        self.preflight_error = None

        rejected: list[Coroutine[Any, Any, None]] = []

        def fail_schedule(work: Coroutine[Any, Any, None]) -> None:
            rejected.append(work)
            raise RuntimeError('Cannot schedule task')

        with patched(asyncio, 'create_task', fail_schedule):
            with self.assertRaisesRegex(RuntimeError, 'Cannot schedule task'):
                await self.session.start(self.build)
        self.assertEqual(len(rejected), 1)
        assert isinstance(rejected[0], CoroutineType)
        self.assertIsNone(rejected[0].cr_frame)
        self.assertIsNone(self.session.task)
        failed = self.session.record()
        self.assertEqual(failed.status, 'failed')
        self.assertEqual(self.fake.prompts, [])
        await self.session.start(failed)
        await self.finish()
        self.assertEqual(self.session.record().status, 'review')
        self.assertFalse(Path(f'{self.store.path}-operations').exists())

    async def test_mobile_cancellation_keeps_lease_until_git_worker_finishes(self) -> None:
        self.force_mobile_lease()
        entered = threading.Event()
        release = threading.Event()

        def blocked_preflight(_root: Path) -> Baseline:
            entered.set()
            if not release.wait(timeout=10):
                raise RuntimeError('Test did not release Git worker')
            return Baseline('refs/heads/main', 'a')

        async def wait_for_worker() -> None:
            while not entered.is_set():
                await asyncio.sleep(0.01)

        second = developing.DevelopmentSession(TaskStore(self.store.path), self.build.id)
        with patched(developing.git, 'preflight', blocked_preflight):
            start = asyncio.create_task(self.session.start(self.build))
            try:
                await asyncio.wait_for(wait_for_worker(), timeout=5)
                start.cancel()
                await asyncio.sleep(0)  # Let the worker await process cancellation.
                self.assertFalse(start.done())
                with self.assertRaisesRegex(ValueError, 'development operation is already running'):
                    await second.start(self.build)
            finally:
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(start, timeout=5)
        self.assertEqual(second.record(), self.build)
        await second.start(self.build)
        await self.finish(second)
        self.assertEqual(second.record().status, 'review')

    async def test_mobile_cancelled_spawn_releases_lease_but_not_helper_safety(self) -> None:
        self.force_mobile_lease()
        second = developing.DevelopmentSession(TaskStore(self.store.path), self.build.id)
        await self.session.start(self.build)
        task = self.session.task
        assert task is not None
        try:
            await asyncio.wait_for(self.fake.running.wait(), timeout=5)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)
        failed = second.record()
        self.assertEqual(failed.status, 'failed')
        self.assertTrue(failed.owns_checkout)
        with self.assertRaisesRegex(ValueError, 'Helper exit is unverified'):
            await second.start(failed)

    async def test_mobile_fresh_registry_restores_without_dispatch_then_resumes_manually(self) -> None:
        self.force_mobile_lease()
        active = self.store.claim_build(self.build, 'refs/heads/main', 'a', coordinated=True,
                                        coordinator_id='saved-coordinator')
        changed_file = self.store.path.with_name('existing-edit.txt')
        changed_file.write_text('keep this edit')
        fresh_registry: dict[Path, developing._MobileLease] = {}
        self.enterContext(patched(developing, '_mobile_leases', fresh_registry))
        relaunched = developing.DevelopmentSession(TaskStore(self.store.path), self.build.id)
        self.assertIsNone(await relaunched.restore())
        self.assertIsNone(relaunched.task)
        self.assertEqual(self.fake.prompts, [])
        failed = relaunched.record()
        self.assertEqual(failed.status, 'failed')
        self.assertEqual(failed.attempt, active.attempt)
        self.assertTrue(failed.owns_checkout)
        self.assertEqual((failed.branch, failed.baseline), (active.branch, active.baseline))
        self.assertEqual(changed_file.read_text(), 'keep this edit')

        await relaunched.start(failed)
        await self.finish(relaunched)
        self.assertEqual(relaunched.record().status, 'review')
        self.assertEqual(len(self.fake.prompts), 1)
        self.assertIn(f'Resume build attempt {active.attempt + 1}. Preserve existing edits.', self.fake.prompts[0])
        self.assertEqual(changed_file.read_text(), 'keep this edit')
