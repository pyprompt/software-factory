import asyncio
import sqlite3
import sys
import threading
import uuid
from collections.abc import Callable, Coroutine
from concurrent.futures import Future
from math import inf
from pathlib import Path
from typing import Any, Protocol, TypeVar

from agents import Agent
import pyprompt.assistant as assistant

import software_factory.development_git as git
from software_factory.conversation_titles import idea_title
from software_factory.task_store import DevelopmentRecord, TaskStore, is_unavailable


T = TypeVar('T')
# How long a tap waits for the database, in seconds, before it says what's wrong.
_TAP_PATIENCE = 3.0


class _Lease(Protocol):
    def close(self) -> None: ...


def _uses_mobile_lease() -> bool:
    # CPython reports 'ios' on both iPhone and iPad.
    return sys.platform == 'ios'


class _MobileLease:
    def __init__(self, path: Path) -> None:
        self._path = path

    def close(self) -> None:
        with _mobile_lock:
            if _mobile_leases.get(self._path) is self:
                del _mobile_leases[self._path]


# This module is shared by all Factory windows and entry-point runs.
_mobile_lock = threading.Lock()
_mobile_leases: dict[Path, _MobileLease] = {}


def _try_mobile_lease(path: Path) -> _MobileLease | None:
    path = path.resolve()
    with _mobile_lock:
        if path in _mobile_leases:
            return None
        lease = _MobileLease(path)
        _mobile_leases[path] = lease
        return lease


def _try_sqlite_lease(path: Path) -> sqlite3.Connection | None:
    # Preserve the nonblocking cross-process lease outside iOS, separate
    # from the database that the builder writes progress to.
    db = sqlite3.connect(f'{path}-operations', timeout=0)
    try:
        db.execute('BEGIN IMMEDIATE')
    except BaseException as error:
        db.close()
        if isinstance(error, sqlite3.OperationalError) and 'locked' in str(error):
            return None
        raise
    return db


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
        self.approval_pending = False

    def record(self) -> DevelopmentRecord:
        return self.store.get_build(self.build_id)

    @staticmethod
    async def _stored(call: Callable[[], T], seconds: float = inf) -> T:
        """Calls the store again while SQLite can't open it: a build goes on for longer than that."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while True:
            try:
                return call()
            except sqlite3.OperationalError as error:
                if not is_unavailable(error) or loop.time() >= deadline:
                    raise
            await asyncio.sleep(0.25)

    def _lease(self, *, restoring: bool = False) -> _Lease | None:
        lease = (_try_mobile_lease(self.store.path) if _uses_mobile_lease()
                 else _try_sqlite_lease(self.store.path))
        if lease is None and not restoring:
            raise ValueError('A development operation is already running. Please wait.')
        return lease

    async def open(self) -> None:
        """Only attach to the saved conversation; never show it or dispatch work."""
        async with self._opening:
            conversation_id = self.record().conversation_id
            if conversation_id and (self.agent is None or self.agent.conversation_id != conversation_id):
                self.agent = await assistant.agent(conversation_id)

    async def show(self) -> None:
        conversation_id = self.record().conversation_id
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
            try:
                current = await self._stored(self.record, _TAP_PATIENCE)
            except sqlite3.OperationalError as error:
                code = getattr(error, 'sqlite_errorcode', 0)
                saved = rendered.conversation_id
                if (code & 0xFF) != sqlite3.SQLITE_CANTOPEN or not saved:
                    raise
                # The card already knows the saved route. Opening it does not
                # need a factory write or permission to start any work.
                await assistant.show(saved)
                return
            if rendered.status == current.status == 'ready':
                current = await self.start(rendered)
            if current.conversation_id:
                await assistant.show(current.conversation_id)
            else:
                await self._show_attempt(current.attempt)
        finally:
            self._presenting = False

    async def _show_attempt(self, attempt: int) -> None:
        task = self.task
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 30
        while True:
            current = await self._stored(self.record, deadline - loop.time())
            if current.attempt != attempt:
                raise ValueError('The build attempt changed. Tap Building again to reopen it.')
            if current.conversation_id:
                await assistant.show(current.conversation_id)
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

    def _spawn(self, work: Coroutine[Any, Any, None], lease: _Lease) -> None:
        try:
            task = asyncio.create_task(work)
        except BaseException:
            work.close()
            raise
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
            if record.coordination == 'running':
                raise ValueError(self._unknown_helper(record))
            # Never reinterpret a standalone builder's conversation as the coordinator.
            if record.coordination is None and record.assistant_id:
                await self.open()
                if self.agent and self.agent.is_responding:
                    raise ValueError('Wait for the standalone builder to finish and try again.')
            plan = self.store.get_plan(record.plan_id)
            parent = None
            route = record.coordinator_id or plan.assistant_id
            if route:
                try:
                    parent = (self.agent if self.agent and self.agent.conversation_id == route
                              else await assistant.agent(route))
                except (KeyError, ValueError):
                    if record.coordinator_id:
                        raise ValueError('The linked coordinator conversation is unavailable. Reopen it and try again.') from None
            if parent and parent.is_responding:
                raise ValueError('The planning assistant is busy. Wait for it to finish, then tap Building or retry.')
            coordinator_id = parent.conversation_id if parent else None
            current = await self._stored(lambda: self.store.claim_build(
                record, branch, head, coordinated=True, coordinator_id=coordinator_id,
            ), _TAP_PATIENCE)
            try:
                if parent is None:
                    parent = await assistant.new(title=plan.conversation_title or idea_title(plan.idea_markdown))
                    if parent is None:
                        raise RuntimeError('Could not start a coordinator conversation.')
                self.agent = parent
                prompt = f'/coordinate-build {self.build_id} {current.attempt}'
                if feedback is not None:
                    prompt += f'\n\nRevision request (attempt {current.attempt}):\n{feedback.strip()}'
                elif record.status == 'failed':
                    prompt += f'\n\nResume build attempt {current.attempt}. Preserve existing edits.'
                self._spawn(self._respond(current, parent, prompt), lease)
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
        problem = 'Could not complete the coordinator turn'
        try:
            reply = asyncio.ensure_future(agent.respond(prompt))
            if not record.coordinator_id:
                while not agent.conversation_id and not reply.done():
                    await asyncio.sleep(0.1)
                if conversation_id := agent.conversation_id:
                    problem = 'Could not save the coordinator link in the Factory database'
                    await self._stored(lambda: self.store.attach_coordinator(record, conversation_id))
                    problem = 'Could not complete the coordinator turn'
            await reply
            if not agent.conversation_id:
                raise RuntimeError('The coordinator conversation could not be saved.')
            problem = 'Could not prepare the build review'
            await self._settle(record)
        except asyncio.CancelledError:
            if reply is not None:
                reply.cancel()
                await asyncio.gather(reply, return_exceptions=True)
            await self._fail_turn(record, 'Build was interrupted. Existing edits were left in place.')
            raise
        except Exception as error:
            if reply is not None and not reply.done():
                reply.cancel()
                await asyncio.gather(reply, return_exceptions=True)
            await self._fail_turn(record, f'{problem}: {str(error) or type(error).__name__}')

    @staticmethod
    def _unknown_helper(record: DevelopmentRecord) -> str:
        return (f'Helper exit is unverified. In the coordinator conversation, ask it to verify or stop '
                f'the previous helper for build {record.id}, attempt {record.attempt}. The checkout stays reserved.')

    async def _fail_turn(self, record: DevelopmentRecord, error: str) -> None:
        current = await self._stored(self.record)
        if current.status == 'building' and current.attempt == record.attempt:
            if current.coordination == 'running':
                error += '\n' + self._unknown_helper(current)
            await self._stored(lambda: self.store.fail_build(current, error))

    async def _settle(self, record: DevelopmentRecord) -> None:
        # A parent turn can end with a product question while the helper is
        # still unverified. Follow the durable marker across subsequent turns.
        while True:
            current = await self._stored(self.record)
            if current.status != 'building' or current.attempt != record.attempt:
                return
            if current.coordination != 'running':
                await self._publish(current)
                return
            await asyncio.sleep(0.25)

    async def _publish(self, record: DevelopmentRecord) -> None:
        current = await self._stored(self.record)
        if current.status != 'building' or current.attempt != record.attempt:
            return
        if current.coordination not in (None, 'joined'):
            if current.coordination == 'running':
                raise ValueError(self._unknown_helper(current))
            raise ValueError('The coordinator finished without starting an implementation helper. Resume to retry.')
        if not current.report:
            raise ValueError('The assistant finished without a build report. Resume the build to try again.')
        branch, head = self._baseline(current)
        candidate = await _worker(lambda: git.capture(self.root, branch, head))
        await self._stored(lambda: self.store.review_build(
            current, candidate.tree, candidate.diff, candidate.files,
        ))

    async def _reattach(self, record: DevelopmentRecord, agent: Agent) -> None:
        try:
            while agent.is_responding:
                await asyncio.sleep(0.5)
            await self._settle(record)
        except Exception as error:
            await self._fail_turn(record, str(error) or type(error).__name__)

    async def restore(self) -> str | None:
        if self.record().status not in ('building', 'committing'):
            return None
        lease = self._lease(restoring=True)
        if lease is None:
            return None
        handed_off = False
        try:
            record = self.record()
            if record.status == 'committing':
                await self._reconcile(record)
                current = self.record()
                return current.commit_id if current.status == 'committed' else None
            elif record.status == 'building':
                try:
                    await self.open()
                except Exception as error:
                    await self._fail_turn(record, f'Could not reopen the development conversation: {error}')
                    return None
                if self.agent and (self.agent.is_responding or record.coordination in ('running', 'joined')):
                    # A saved parent can also be idle between questions and answers,
                    # or the helper can have joined just before an app exit.
                    self._spawn(self._reattach(record, self.agent), lease)
                    handed_off = True
                else:
                    await self._fail_turn(record, 'No active build turn was found. Resume manually; existing edits were left in place.')
        finally:
            if not handed_off:
                lease.close()
        return None

    async def approve(self, record: DevelopmentRecord) -> str | None:
        self._check_record(record)
        if not record.complete_review:
            raise ValueError('There is no complete review to approve.')
        branch, head = self._baseline(record)
        tree = record.reviewed_tree
        assert tree is not None
        lease = self._lease()
        assert lease is not None
        self.approval_pending = True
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
                self.store.reject_approval(
                    current,
                    f'{error}\nOpen the status message on the build card and choose Resume Build. '
                    'Review the new diff before approving.',
                    stale=True,
                )
            except git.UncertainCommit as error:
                self.store.block_approval(current, str(error))
            except git.GitError as error:
                self.store.reject_approval(current, str(error))
            except Exception as error:
                self.store.block_approval(current, f'Commit outcome is unknown: {error}')
            else:
                self.store.finish_approval(current, commit_id)
                return commit_id
        finally:
            self.approval_pending = False
            lease.close()
        return None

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
            if record.coordination == 'running':
                raise ValueError(self._unknown_helper(record))
            await self.open()
            if self.agent and self.agent.is_responding:
                raise ValueError('Wait for the development assistant to finish.')
            baseline = await _worker(lambda: git.preflight(self.root))
            if (baseline.branch, baseline.head) != (branch, head):
                raise ValueError('Return to the original branch and baseline before abandoning the build.')
            self.store.abandon_build(record)
        finally:
            lease.close()
