import asyncio
import sqlite3
import threading
import uuid
from collections.abc import Callable, Coroutine
from concurrent.futures import Future
from pathlib import Path
from typing import Any, TypeVar

from agents import Agent
import pyprompt.assistant as assistant

import software_factory.development_git as git
from software_factory.task_store import DevelopmentRecord, TaskStore


T = TypeVar('T')


async def _worker(call: Callable[[], T]) -> T:
    # PyPrompt has threads but does not implement asyncio's default executor.
    result: Future[T] = Future()

    def run() -> None:
        try:
            result.set_result(call())
        except BaseException as error:
            result.set_exception(error)

    threading.Thread(target=run, daemon=True).start()
    cancelled = False
    while not result.done():
        try:
            await asyncio.sleep(0.025)
        except asyncio.CancelledError:
            # Keep the lease until any in-flight Git writes have stopped.
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
    return result.result()


class DevelopmentSession:
    """The app owns Git operations; the assistant only edits and reports."""

    def __init__(self, store: TaskStore, build_id: int, root: Path | None = None) -> None:
        self.store = store
        self.build_id = build_id
        self.root = (root if root is not None else store.path.parent).resolve()
        self.agent: Agent | None = None
        self.task: asyncio.Task[None] | None = None
        self._opening = asyncio.Lock()
        self._presenting = False

    def record(self) -> DevelopmentRecord:
        return self.store.get_build(self.build_id)

    def _lease(self, *, restoring: bool = False) -> sqlite3.Connection | None:
        # A separate DB gives us a crash-released, nonblocking operation lease
        # without holding a lock on the database the builder needs to report to.
        db = sqlite3.connect(f'{self.store.path}-operations', timeout=0)
        try:
            db.execute('BEGIN IMMEDIATE')
        except sqlite3.OperationalError as error:
            db.close()
            if 'locked' not in str(error):
                raise
            if restoring:
                return None
            raise ValueError('A development operation is already running. Please wait.') from None
        return db

    async def open(self) -> None:
        """Only attach to the saved conversation; never show it or dispatch work."""
        async with self._opening:
            record = self.record()
            if record.assistant_id and (
                self.agent is None or self.agent.conversation_id != record.assistant_id
            ):
                self.agent = await assistant.agent(record.assistant_id)

    async def show(self) -> None:
        conversation_id = self.record().assistant_id
        if conversation_id is None:
            raise ValueError('The development conversation has not been saved yet.')
        await assistant.show(conversation_id)

    async def show_building(self, rendered: DevelopmentRecord) -> None:
        """Start from a ready card, or reopen the current attempt without dispatching."""
        self._check_record(rendered)
        if self._presenting:
            return
        self._presenting = True
        try:
            current = self.record()
            if rendered.status == current.status == 'ready':
                current = await self.start(rendered)
            await self._show_attempt(current.attempt)
        finally:
            self._presenting = False

    async def _show_attempt(self, attempt: int) -> None:
        task = self.task
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 30
        while True:
            current = self.record()
            if current.attempt != attempt:
                raise ValueError('The build attempt changed. Tap Building again to reopen it.')
            if current.assistant_id:
                await assistant.show(current.assistant_id)
                return
            if current.status != 'building' or (task is not None and task.done()):
                raise ValueError(current.error or 'The development conversation was not saved.')
            if loop.time() >= deadline:
                raise ValueError('The development conversation is not saved yet. Tap Building again to retry opening it.')
            await asyncio.sleep(0.1)

    @staticmethod
    def _baseline(record: DevelopmentRecord) -> tuple[str, str]:
        if not record.branch or not record.baseline:
            raise ValueError('The reserved checkout baseline is missing. No Git changes were made.')
        return record.branch, record.baseline

    def _spawn(self, work: Coroutine[Any, Any, None], lease: sqlite3.Connection) -> None:
        task = asyncio.create_task(work)
        self.task = task

        def finished(done: asyncio.Task[None]) -> None:
            lease.close()
            if self.task is done:
                self.task = None
            if not done.cancelled() and (error := done.exception()) is not None:
                done.get_loop().call_exception_handler({
                    'message': 'Development operation failed', 'exception': error, 'task': done,
                })

        task.add_done_callback(finished)

    def _check_record(self, record: DevelopmentRecord) -> None:
        if record.id != self.build_id:
            raise ValueError('This action belongs to a different build.')

    async def start(self, record: DevelopmentRecord, feedback: str | None = None) -> DevelopmentRecord:
        self._check_record(record)
        if record.status not in ('ready', 'failed', 'review'):
            raise ValueError('This build cannot be started now.')
        if record.status == 'review' and not (feedback and feedback.strip()):
            raise ValueError('Enter the changes you want the builder to make.')
        lease = self._lease()
        assert lease is not None
        handed_off = False
        try:
            if record.status == 'ready':
                baseline = await _worker(lambda: git.preflight(self.root))
                branch, head = baseline.branch, baseline.head
            else:
                branch, head = self._baseline(record)
                await _worker(lambda: git.ensure_baseline(self.root, branch, head))
            await self.open()
            if self.agent and self.agent.is_responding:
                raise ValueError('Wait for the development assistant to finish.')
            current = self.store.claim_build(record, branch, head)
            try:
                agent = self.agent
                if agent is None:
                    agent = await assistant.new(title=f'Development · {self.build_id}')
                    if agent is None:
                        raise RuntimeError('Could not start a development conversation.')
                    self.agent = agent
                prompt = f'/developing {self.build_id}'
                if feedback is not None:
                    prompt += f'\n\nRevision request (attempt {current.attempt}):\n{feedback.strip()}'
                elif record.status == 'failed':
                    prompt += f'\n\nResume build attempt {current.attempt}. Preserve existing edits.'
                self._spawn(self._respond(current, agent, prompt), lease)
                handed_off = True
                return current
            except (Exception, asyncio.CancelledError) as error:
                self.store.fail_build(current, str(error) or 'Build start was interrupted.')
                raise
        finally:
            if not handed_off:
                lease.close()

    async def _respond(self, record: DevelopmentRecord, agent: Agent, prompt: str) -> None:
        reply: asyncio.Future[Any] | None = None
        try:
            reply = asyncio.ensure_future(agent.respond(prompt))
            if not record.assistant_id:
                while not agent.conversation_id and not reply.done():
                    await asyncio.sleep(0.1)
                if agent.conversation_id:
                    self.store.attach_build(record, agent.conversation_id)
            await reply
            if not agent.conversation_id:
                raise RuntimeError('The development conversation could not be saved.')
            await self._publish(record)
        except asyncio.CancelledError:
            if reply is not None:
                reply.cancel()
                await asyncio.gather(reply, return_exceptions=True)
            self.store.fail_build(record, 'Build was interrupted. Existing edits were left in place.')
            raise
        except Exception as error:
            if reply is not None and not reply.done():
                reply.cancel()
                await asyncio.gather(reply, return_exceptions=True)
            self.store.fail_build(record, str(error) or type(error).__name__)

    async def _publish(self, record: DevelopmentRecord) -> None:
        current = self.record()
        if current.status != 'building' or current.attempt != record.attempt:
            return
        if not current.report:
            raise ValueError('The assistant finished without a build report. Resume the build to try again.')
        branch, head = self._baseline(current)
        candidate = await _worker(lambda: git.capture(self.root, branch, head))
        self.store.review_build(current, candidate.tree, candidate.diff, candidate.files)

    async def _reattach(self, record: DevelopmentRecord, agent: Agent) -> None:
        try:
            while agent.is_responding:
                await asyncio.sleep(0.5)
            await self._publish(record)
        except Exception as error:
            self.store.fail_build(record, str(error) or type(error).__name__)

    async def restore(self) -> None:
        if self.record().status not in ('building', 'committing'):
            return
        lease = self._lease(restoring=True)
        if lease is None:
            return
        handed_off = False
        try:
            record = self.record()
            if record.status == 'committing':
                await self._reconcile(record)
            elif record.status == 'building':
                try:
                    await self.open()
                except Exception as error:
                    self.store.fail_build(record, f'Could not reopen the development conversation: {error}')
                    return
                if self.agent and self.agent.is_responding:
                    self._spawn(self._reattach(record, self.agent), lease)
                    handed_off = True
                else:
                    self.store.fail_build(record, 'No active build turn was found. Resume manually; existing edits were left in place.')
        finally:
            if not handed_off:
                lease.close()

    async def approve(self, record: DevelopmentRecord) -> None:
        self._check_record(record)
        branch, head = self._baseline(record)
        if record.status != 'review' or not record.reviewed_tree:
            raise ValueError('There is no review to approve.')
        tree = record.reviewed_tree
        lease = self._lease()
        assert lease is not None
        try:
            current = self.store.claim_approval(record, uuid.uuid4().hex)
            assert current.operation_id
            operation_id = current.operation_id
            subject = next((line.lstrip('# ').strip() for line in current.accepted_plan.splitlines()
                            if line.strip()), '')
            message = f'Build: {subject[:100] or f"plan {current.plan_id}"}'
            try:
                commit_id = await _worker(lambda: git.commit_review(
                    self.root, branch, head, tree, operation_id, message,
                ))
            except git.StaleReview as error:
                self.store.reject_approval(current, str(error), stale=True)
            except git.UncertainCommit as error:
                self.store.block_approval(current, str(error))
            except git.GitError as error:
                self.store.reject_approval(current, str(error))
            except Exception as error:
                self.store.block_approval(current, f'Commit outcome is unknown: {error}')
            else:
                self.store.finish_approval(current, commit_id)
        finally:
            lease.close()

    async def _reconcile(self, record: DevelopmentRecord) -> None:
        branch, head = self._baseline(record)
        tree, operation_id = record.reviewed_tree, record.operation_id
        if not tree or not operation_id:
            self.store.block_approval(record, 'Approval details are missing. No further Git writes are allowed.')
            return
        try:
            commit_id = await _worker(lambda: git.recover_commit(self.root, branch, head, tree, operation_id))
        except Exception as error:
            self.store.block_approval(record, f'Cannot verify the commit outcome: {error}')
        else:
            if commit_id:
                self.store.finish_approval(record, commit_id)
            else:
                self.store.reject_approval(record, 'No commit was found. Review the changes before approving again.')

    async def abandon(self, record: DevelopmentRecord) -> None:
        self._check_record(record)
        branch, head = self._baseline(record)
        lease = self._lease()
        assert lease is not None
        try:
            await self.open()
            if self.agent and self.agent.is_responding:
                raise ValueError('Wait for the development assistant to finish.')
            baseline = await _worker(lambda: git.preflight(self.root))
            if (baseline.branch, baseline.head) != (branch, head):
                raise ValueError('Return to the original branch and baseline before abandoning the build.')
            self.store.abandon_build(record)
        finally:
            lease.close()
