"""Exact approval tests; all Git writes occur only in temporary repositories."""

from contextlib import closing, contextmanager
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from typing import Any, Iterator, TYPE_CHECKING

import software_factory.development_git as git


@contextmanager
def replace_attr(owner: Any, name: str, replacement: Any) -> Iterator[None]:
    previous = getattr(owner, name)
    setattr(owner, name, replacement)
    try:
        yield
    finally:
        setattr(owner, name, previous)


if TYPE_CHECKING:
    _Case = unittest.TestCase
else:
    _Case = object


class GitReviewCases(_Case):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.initialize()
        self.baseline = git.preflight(self.root)
        self.index = self.root / '.git' / 'index'

    def initialize(self) -> None:
        raise NotImplementedError

    def stage(self, path: str) -> None:
        raise NotImplementedError

    def advance(self) -> None:
        raise NotImplementedError

    def verify_commit(self, oid: str, tree: str) -> None:
        raise NotImplementedError

    def base_files(self) -> None:
        (self.root / '.gitignore').write_text('ignored\n')
        (self.root / 'modified').write_text('before\n')
        (self.root / 'deleted').write_text('remove me\n')

    def changes(self) -> git.Candidate:
        (self.root / 'modified').write_text('after\n')
        (self.root / 'deleted').unlink()
        (self.root / 'new.bin').write_bytes(b'\x00\x01')
        (self.root / 'ignored').write_text('must stay out')
        return self.capture()

    def capture(self) -> git.Candidate:
        return git.capture(self.root, self.baseline.branch, self.baseline.head)

    def approve(self, candidate: git.Candidate) -> str:
        return git.commit_review(self.root, self.baseline.branch, self.baseline.head, candidate.tree, 'op123', 'Approved change')

    def recover(self, candidate: git.Candidate, op: str = 'op123') -> str | None:
        return git.recover_commit(self.root, self.baseline.branch, self.baseline.head, candidate.tree, op)

    def test_exact_commit_capture_duplicate_and_recovery(self) -> None:
        original_index = self.index.read_bytes()
        candidate = self.changes()
        self.assertEqual(self.index.read_bytes(), original_index)
        self.assertEqual(set(candidate.files), {'M\tmodified', 'D\tdeleted', 'A\tnew.bin'})
        self.assertIn('-before', candidate.diff)
        self.assertIn('+after', candidate.diff)
        self.assertIn('Binary files', candidate.diff)
        self.assertNotIn('must stay out', candidate.diff)
        self.assertIsNone(self.recover(candidate))
        oid = self.approve(candidate)
        self.verify_commit(oid, candidate.tree)
        self.assertEqual(self.recover(candidate), oid)
        self.assertEqual(git.preflight(self.root).head, oid)
        with self.assertRaises(git.StaleReview):
            self.approve(candidate)
        with self.assertRaises(git.UncertainCommit):
            self.recover(candidate, 'wrong-operation')

    def test_edits_after_review_do_not_commit_or_stage(self) -> None:
        original_index = self.index.read_bytes()
        candidate = self.changes()
        (self.root / 'modified').write_text('not reviewed\n')
        with self.assertRaises(git.StaleReview):
            self.approve(candidate)
        self.assertEqual(self.index.read_bytes(), original_index)
        self.assertEqual((self.root / 'modified').read_text(), 'not reviewed\n')
        self.assertIsNone(self.recover(candidate))

    def test_dirty_index_and_untracked_preflight(self) -> None:
        candidate = self.changes()
        with self.assertRaises(git.GitError):
            git.preflight(self.root)
        self.stage('modified')
        staged = self.index.read_bytes()
        with self.assertRaises(git.StaleReview):
            self.approve(candidate)
        with self.assertRaises(git.UncertainCommit):
            self.recover(candidate)
        self.assertEqual(self.index.read_bytes(), staged)

    def test_moved_head(self) -> None:
        candidate = self.changes()
        self.advance()
        with self.assertRaises(git.StaleReview):
            self.approve(candidate)
        with self.assertRaises(git.UncertainCommit):
            self.recover(candidate)
        self.assertEqual((self.root / 'modified').read_text(), 'after\n')

    def test_git_operation_and_empty_review(self) -> None:
        with self.assertRaisesRegex(git.GitError, 'no reviewable'):
            self.capture()
        (self.root / '.git' / 'MERGE_HEAD').write_text(self.baseline.head)
        with self.assertRaisesRegex(git.GitError, 'in progress'):
            git.preflight(self.root)

    def test_failure_after_ref_publication_does_not_retry(self) -> None:
        original_index = self.index.read_bytes()
        candidate = self.changes()
        def interrupt(_lock: Any, _index: Path) -> None:
            raise OSError('interrupted index publication')

        with replace_attr(git, '_install_index', interrupt):
            with self.assertRaises(git.UncertainCommit):
                self.approve(candidate)
        self.assertEqual(self.index.read_bytes(), original_index)
        with self.assertRaises(git.UncertainCommit):
            self.recover(candidate)
        with self.assertRaises(git.StaleReview):
            self.approve(candidate)
        self.assertEqual((self.root / 'modified').read_text(), 'after\n')


class NativeGitTests(GitReviewCases, unittest.TestCase):
    def initialize(self) -> None:
        try:
            import pygit2
        except ImportError:
            self.skipTest('pygit2 is not installed')
        self.pygit2 = pygit2
        override = replace_attr(git.shutil, 'which', lambda _name: None)
        override.__enter__()
        self.addCleanup(override.__exit__, None, None, None)
        repo = self.pygit2.init_repository(str(self.root))
        repo.config['user.name'] = 'Test User'
        repo.config['user.email'] = 'test@example.org'
        self.base_files()
        index = repo.index
        for name in ('.gitignore', 'modified', 'deleted'):
            index.add(name)
        index.write()
        identity = repo.default_signature
        repo.create_commit('HEAD', identity, identity, 'baseline', index.write_tree(), [])

    def stage(self, path: str) -> None:
        repo = self.pygit2.Repository(str(self.root))
        index = repo.index
        index.add(path)
        index.write()

    def advance(self) -> None:
        repo = self.pygit2.Repository(str(self.root))
        identity = repo.default_signature
        tree = repo[self.baseline.head].tree_id
        repo.create_commit(self.baseline.branch, identity, identity, 'other commit', tree, [self.baseline.head])

    def verify_commit(self, oid: str, tree: str) -> None:
        repo = self.pygit2.Repository(str(self.root))
        tip = repo[oid]
        self.assertEqual(str(tip.tree_id), tree)
        self.assertEqual([str(parent) for parent in tip.parent_ids], [self.baseline.head])
        self.assertIn('Development-Approval: op123', tip.message)

    def test_factory_sqlite_writes_do_not_change_the_review_tree(self) -> None:
        # Use the real factory ignore rules in this temporary checkout.
        ignores = Path(__file__).resolve().parents[1] / '.gitignore'
        (self.root / '.git' / 'info' / 'exclude').write_text(ignores.read_text())
        candidate = self.changes()
        for name in ('factory.sqlite', 'factory.sqlite-operations', 'factory.sqlite3'):
            with closing(sqlite3.connect(self.root / name)) as db:
                db.execute('CREATE TABLE probe (value INTEGER)')
                db.execute('INSERT INTO probe VALUES (1)')
                self.assertTrue((self.root / (name + '-journal')).is_file())
                self.assertEqual(self.capture(), candidate)
                db.commit()
            self.assertEqual(self.capture(), candidate)

    def test_unsupported_hook_fails_before_ref_or_index_update(self) -> None:
        original_index = self.index.read_bytes()
        candidate = self.changes()
        hook = self.root / '.git' / 'hooks' / 'pre-commit'
        hook.parent.mkdir(exist_ok=True)
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o755)
        with self.assertRaisesRegex(git.GitError, 'hooks'):
            self.approve(candidate)
        self.assertEqual(self.index.read_bytes(), original_index)
        self.assertIsNone(self.recover(candidate))


@unittest.skipUnless(shutil.which('git'), 'Git executable is not installed')
class CLIGitTests(GitReviewCases, unittest.TestCase):
    def cli(self, *args: str) -> str:
        return subprocess.check_output(['git', '-C', str(self.root), *args], env=git._env()).decode().strip()

    def initialize(self) -> None:
        self.cli('init', '-q')
        self.cli('config', 'user.name', 'Test User')
        self.cli('config', 'user.email', 'test@example.org')
        self.cli('config', 'commit.gpgSign', 'false')
        self.cli('config', 'core.hooksPath', str(self.root / '.git' / 'hooks'))
        self.base_files()
        self.stage('.')
        self.cli('commit', '-qm', 'baseline')

    def stage(self, path: str) -> None:
        self.cli('add', '--', path)

    def advance(self) -> None:
        self.cli('commit', '--allow-empty', '-qm', 'other commit')

    def verify_commit(self, oid: str, tree: str) -> None:
        self.assertEqual(self.cli('show', '-s', '--format=%T %P', oid), f'{tree} {self.baseline.head}')
        self.assertIn('Development-Approval: op123', self.cli('show', '-s', '--format=%B', oid))

    def test_failing_hook_leaves_original_index_and_edits(self) -> None:
        candidate = self.changes()
        original_index = self.index.read_bytes()
        hook = self.root / '.git' / 'hooks' / 'pre-commit'
        hook.write_text('#!/bin/sh\ngit add -A\nexit 1\n')
        hook.chmod(0o755)
        with self.assertRaises(git.GitError):
            self.approve(candidate)
        self.assertEqual(self.index.read_bytes(), original_index)
        self.assertEqual((self.root / 'modified').read_text(), 'after\n')
        self.assertIsNone(self.recover(candidate))
