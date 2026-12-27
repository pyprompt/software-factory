import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import software_factory.task_store as task_store

from software_factory.task_store import DevelopmentRecord, TaskStore


class DevelopmentStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'factory.sqlite'
        self.store = TaskStore(self.path)

    def accept(self, plan: str = '# Accepted plan\n\nDo the work.') -> DevelopmentRecord:
        task = self.store.add_idea('idea')
        self.store.update_plan(task.plan_id, plan)
        self.store.accept(self.store.get_plan(task.plan_id))
        return next(build for build in self.store.load_developments() if build.plan_id == task.plan_id)

    def review(self, build: DevelopmentRecord) -> DevelopmentRecord:
        active = self.store.claim_build(build, 'main', 'base')
        self.store.report_build(active.id, active.attempt, 'Summary and checks')
        return self.store.review_build(active, 'tree', 'diff', ('file.txt',))

    def test_existing_database_backfill_is_idempotent_and_skips_blank_plans(self) -> None:
        accepted = self.store.add_idea('accepted idea')
        blank = self.store.add_idea('empty legacy plan')
        draft = self.store.add_idea('not accepted')
        self.store.update_plan(accepted.plan_id, 'original plan')
        self.store.update_plan(draft.plan_id, 'draft plan')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('DROP TABLE developments')
            db.execute("UPDATE plans SET status='accepted' WHERE id=?", (accepted.plan_id,))
            db.execute("UPDATE plans SET plan=?, status='accepted' WHERE id=?", ('\n\t', blank.plan_id))
            # The trigger prevents a blank accepted plan in the current schema.
            db.execute("UPDATE plans SET status='accepted' WHERE id=?", (blank.plan_id,))

        migrated = TaskStore(self.path)
        builds = migrated.load_developments()
        self.assertEqual([(build.plan_id, build.accepted_plan) for build in builds],
                         [(accepted.plan_id, 'original plan')])
        self.assertEqual(TaskStore(self.path).load_developments(), builds)

    def test_acceptance_snapshots_exact_plan_and_rejects_later_delivery(self) -> None:
        snapshot = '  # Plan\n\nKeep this exact spacing.\n'
        build = self.accept(snapshot)
        self.assertEqual(build.status, 'ready')
        self.assertEqual(build.accepted_plan, snapshot)
        with self.assertRaises(ValueError):
            self.store.accept(self.store.get_plan(build.plan_id))
        self.store.update_plan(build.plan_id, 'Revised plan')
        with self.assertRaisesRegex(ValueError, 'new idea'):
            self.store.accept(self.store.get_plan(build.plan_id))
        self.assertEqual(self.store.get_plan(build.plan_id).status, 'ready')
        self.assertEqual(self.store.load_developments(), [build])

    def test_concurrent_claim_reserves_checkout_for_only_one_build(self) -> None:
        first, second = self.accept(), self.accept()
        barrier = Barrier(2, timeout=5)

        def claim(build: DevelopmentRecord) -> DevelopmentRecord | None:
            barrier.wait()
            try:
                return self.store.claim_build(build, 'main', 'base')
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(claim, (first, second)))
        self.assertEqual(sum(result is not None for result in results), 1)
        self.assertEqual(sum(build.owns_checkout for build in self.store.load_developments()), 1)

    def test_reports_review_and_resume_require_current_attempt_and_checkout(self) -> None:
        first, second = self.accept(), self.accept()
        active = self.store.claim_build(first, 'main', 'base')
        with self.assertRaises(ValueError):
            self.store.claim_build(first, 'main', 'base')
        with self.assertRaises(ValueError):
            self.store.claim_build(second, 'main', 'base')
        with self.assertRaises(ValueError):
            self.store.review_build(active, 'tree', 'diff', ('file.txt',))
        active = self.store.attach_build(active, 'conversation')
        with self.assertRaises(ValueError):
            self.store.attach_build(active, 'another conversation')
        self.store.report_build(active.id, active.attempt, 'Summary and checks')
        with self.assertRaises(ValueError):
            self.store.report_build(active.id, active.attempt, 'Late duplicate')
        with self.assertRaises(ValueError):
            self.store.review_build(active, 'tree', 'diff', ())
        review = self.store.review_build(active, 'tree', '', ('binary.bin',))
        self.assertEqual((review.report, review.review_diff, review.review_files),
                         ('Summary and checks', '', ('binary.bin',)))
        with self.assertRaises(ValueError):
            self.store.claim_build(review, 'other branch', 'base')
        revised = self.store.claim_build(review, 'main', 'base')
        self.assertEqual(revised.attempt, active.attempt + 1)
        self.assertEqual(revised.assistant_id, 'conversation')
        self.assertIsNone(revised.report)
        with self.assertRaises(ValueError):
            self.store.fail_build(active, 'Stale failure')
        with self.assertRaises(ValueError):
            self.store.report_build(active.id, active.attempt, 'Stale report')
        with self.assertRaises(ValueError):
            self.store.claim_approval(review, 'stale approval')
        failed = self.store.fail_build(revised, 'Interrupted')
        with self.assertRaises(ValueError):
            self.store.claim_build(failed, 'main', 'moved')
        with self.assertRaises(ValueError):
            self.store.claim_build(second, 'main', 'base')

    def test_operation_recovery_and_retry_cannot_use_an_old_approval(self) -> None:
        first, second = self.accept(), self.accept()
        review = self.review(first)
        approval = self.store.claim_approval(review, 'op1')
        with self.assertRaises(ValueError):
            self.store.claim_approval(review, 'duplicate')
        with self.assertRaises(ValueError):
            self.store.delete_task(self.store.get_plan(first.plan_id))
        blocked = self.store.block_approval(approval, 'Unknown Git outcome')
        self.assertEqual(TaskStore(self.path).get_build(first.id), blocked)
        self.assertEqual(blocked.status, 'committing')
        self.assertTrue(blocked.owns_checkout)
        with self.assertRaises(ValueError):
            self.store.abandon_build(blocked)
        retryable = self.store.reject_approval(blocked, 'Verified Git did not commit')
        with self.assertRaises(ValueError):
            self.store.claim_approval(review, 'queued duplicate')
        retry = self.store.claim_approval(retryable, 'op2')
        with self.assertRaises(ValueError):
            self.store.finish_approval(approval, 'old commit')
        with self.assertRaises(ValueError):
            self.store.reject_approval(approval, 'stale error')
        done = self.store.finish_approval(retry, 'commit')
        self.assertEqual(done.status, 'committed')
        self.assertEqual((done.commit_id, done.reviewed_tree, done.operation_id), ('commit', 'tree', 'op2'))
        self.assertFalse(done.owns_checkout)
        self.store.claim_build(second, 'main', 'commit')
        with self.assertRaisesRegex(ValueError, 'retained'):
            self.store.delete_task(self.store.get_plan(first.plan_id))
        reloaded = TaskStore(self.path)
        self.assertEqual(reloaded.get_build(first.id), done)
        self.assertEqual(reloaded.get_plan(first.plan_id).status, 'accepted')

    def test_stale_review_and_abandonment_preserve_monotonic_revision_and_attempt(self) -> None:
        first, second = self.accept(), self.accept()
        review = self.review(first)
        approval = self.store.claim_approval(review, 'op')
        stale = self.store.reject_approval(approval, 'Files changed', stale=True)
        self.assertEqual(stale.status, 'failed')
        self.assertTrue(stale.owns_checkout)
        self.assertIsNone(stale.reviewed_tree)
        with self.assertRaises(ValueError):
            self.store.claim_approval(review, 'op2')
        with self.assertRaises(ValueError):
            self.store.delete_task(self.store.get_plan(first.plan_id))
        ready = self.store.abandon_build(stale)
        self.assertFalse(ready.owns_checkout)
        self.assertEqual(ready.attempt, stale.attempt)
        self.assertEqual(ready.review_revision, stale.review_revision)
        with self.assertRaises(ValueError):
            self.store.claim_build(first, 'main', 'base')
        new_review = self.review(ready)
        self.assertEqual(new_review.review_revision, review.review_revision + 1)
        self.assertEqual(new_review.attempt, review.attempt + 1)
        self.store.abandon_build(new_review)
        self.assertEqual(self.store.claim_build(second, 'main', 'base').status, 'building')

    def test_title_and_coordinator_columns_migrate_without_reinterpreting_legacy_routes(self) -> None:
        build = self.accept()
        legacy = self.store.claim_build(build, 'main', 'base')
        legacy = self.store.attach_build(legacy, 'standalone')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('ALTER TABLE plans DROP COLUMN conversation_title')
            db.execute('ALTER TABLE developments DROP COLUMN coordination')
            db.execute('ALTER TABLE developments DROP COLUMN coordinator_id')
        reopened = TaskStore(self.path)
        self.assertIsNone(reopened.get_plan(build.plan_id).conversation_title)
        self.assertEqual(reopened.get_build(build.id), legacy)
        self.assertEqual(TaskStore(self.path).get_build(build.id).conversation_id, 'standalone')
        failed = reopened.fail_build(legacy, 'Interrupted')
        coordinated = reopened.claim_build(failed, 'main', 'base', coordinated=True, coordinator_id='parent')
        self.assertEqual(coordinated.assistant_id, 'standalone')
        self.assertEqual(coordinated.conversation_id, 'parent')

    def test_fantasy_title_is_saved_only_on_claim_and_survives_retry_and_acceptance(self) -> None:
        idea = self.store.add_idea('# Idea title\n\nOriginal text')
        self.assertIsNone(idea.conversation_title)
        def fantasy_title() -> str:
            return next(names)

        names = iter(('The Lanternforge', 'The Mistkeep'))
        self.addCleanup(setattr, task_store, 'fantasy_title', task_store.fantasy_title)
        task_store.fantasy_title = fantasy_title
        self.store.claim(idea)
        with self.assertRaises(ValueError):
            self.store.claim(idea)
        self.store.fail(idea.plan_id)
        self.store.claim(self.store.get_plan(idea.plan_id))
        self.store.update_plan(idea.plan_id, '# Different plan heading')
        self.store.accept(self.store.get_plan(idea.plan_id))
        updated = TaskStore(self.path).load_tasks()[0]
        self.assertEqual(updated.conversation_title, 'The Lanternforge')
        self.assertEqual(updated.idea_markdown, idea.idea_markdown)
        self.assertEqual(updated.status, 'accepted')

    def test_coordination_rejects_duplicate_and_stale_callbacks(self) -> None:
        build = self.accept()
        active = self.store.claim_build(build, 'main', 'base', coordinated=True)
        with self.assertRaises(ValueError):
            self.store.coordinate(active.id, active.attempt, 'begin')
        self.store.attach_coordinator(active, 'parent')
        self.store.coordinate(active.id, active.attempt, 'begin')
        with self.assertRaises(ValueError):
            self.store.coordinate(active.id, active.attempt, 'begin')
        self.store.report_build(active.id, active.attempt, 'Report without join')
        with self.assertRaises(ValueError):
            self.store.review_build(active, 'tree', 'diff', ('file',))
        failed = self.store.fail_build(active, 'Parent stopped')
        with self.assertRaises(ValueError):
            self.store.claim_build(failed, 'main', 'base', coordinated=True)
        with self.assertRaises(ValueError):
            self.store.abandon_build(failed)
        stopped = self.store.coordinate(active.id, active.attempt, 'stopped')
        resumed = self.store.claim_build(stopped, 'main', 'base', coordinated=True)
        self.assertEqual(resumed.coordination, 'waiting')
        self.assertEqual(resumed.coordinator_id, 'parent')
        self.assertIsNone(resumed.report)
        for callback in ('begin', 'join', 'stopped'):
            with self.assertRaises(ValueError):
                self.store.coordinate(active.id, active.attempt, callback)
        self.store.coordinate(resumed.id, resumed.attempt, 'begin')
        self.store.coordinate(resumed.id, resumed.attempt, 'join')
        with self.assertRaises(ValueError):
            self.store.review_build(resumed, 'tree', 'diff', ('file',))

    def test_deleted_build_ids_are_not_reused_by_late_assistant_reports(self) -> None:
        old = self.accept()
        self.store.delete_task(self.store.get_plan(old.plan_id))
        new = self.store.claim_build(self.accept(), 'main', 'base')
        self.assertGreater(new.id, old.id)
        with self.assertRaises(ValueError):
            self.store.report_build(old.id, new.attempt, 'late report')


if __name__ == '__main__':
    unittest.main()
