"""Local development review. No operation resets a worktree or pushes a ref."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from difflib import unified_diff
from hashlib import sha1
from pathlib import Path
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
from typing import Any, Iterator


class GitError(RuntimeError):
    """Git stopped without publishing the approval."""


class StaleReview(GitError):
    """Approval no longer describes the checkout."""


class UncertainCommit(GitError):
    """Do not retry or write Git until the outcome has been reconciled."""


@dataclass(frozen=True)
class Baseline:
    branch: str
    head: str


@dataclass(frozen=True)
class Candidate:
    tree: str
    diff: str
    files: tuple[str, ...]


_OPERATIONS = (
    'MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'REBASE_HEAD',
    'rebase-apply', 'rebase-merge', 'sequencer', 'BISECT_START',
    'AUTO_MERGE', 'index.lock', 'HEAD.lock',
)
_TRAILER = 'Development-Approval: '


def _message(message: str, operation_id: str) -> str:
    if not re.fullmatch(r'[A-Za-z0-9_-]+', operation_id):
        raise GitError('Invalid approval operation ID.')
    if '\x00' in message or any(line.startswith(_TRAILER) for line in message.splitlines()):
        raise GitError('The commit message already contains reserved approval data.')
    return f'{message.strip() or "Implement accepted plan"}\n\n{_TRAILER}{operation_id}\n'


def _has_trailer(message: str, operation_id: str) -> bool:
    return message.rstrip('\n').endswith(f'\n\n{_TRAILER}{operation_id}') and sum(
        line.startswith(_TRAILER) for line in message.splitlines()
    ) == 1


def _check_operations(git_dir: Path, own_locks: bool = False) -> None:
    for name in (_OPERATIONS[:-2] if own_locks else _OPERATIONS):
        if (git_dir / name).exists():
            raise GitError(f'Another Git operation is in progress ({name}). Finish it before continuing.')


def _git(root: Path, *args: str, index: Path | None = None, data: bytes | None = None) -> bytes:
    try:
        result = subprocess.run(
            ['git', '-C', str(root), *args], env=_env(index), input=data,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
        )
    except OSError as exc:
        raise GitError(str(exc)) from exc
    if result.returncode:
        raise GitError(result.stderr.decode(errors='replace').strip() or f'Git {args[0]} failed.')
    return result.stdout


def _env(index: Path | None = None) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    env['GIT_OPTIONAL_LOCKS'] = '0'
    env['GIT_NO_REPLACE_OBJECTS'] = '1'
    if index is not None:
        env['GIT_INDEX_FILE'] = str(index)
    return env


def _git_text(root: Path, *args: str, index: Path | None = None) -> str:
    return _git(root, *args, index=index).decode().rstrip('\n')


def _cli_checkout(root: Path, own_locks: bool = False) -> tuple[Path, Baseline]:
    if Path(_git_text(root, 'rev-parse', '--show-toplevel')).resolve() != root:
        raise GitError('Open the root of a Git worktree before starting development.')
    git_dir = Path(_git_text(root, 'rev-parse', '--absolute-git-dir'))
    _check_operations(git_dir, own_locks)
    try:
        branch = _git_text(root, 'symbolic-ref', 'HEAD')
        head = _git_text(root, 'rev-parse', '--verify', 'HEAD^{commit}')
    except GitError as exc:
        raise GitError('Development requires an attached branch with an existing commit.') from exc
    if not branch.startswith('refs/heads/'):
        raise GitError('Development requires a local branch.')
    return git_dir, Baseline(branch, head)


def _cli_index(root: Path, head: str) -> None:
    flags = _git(root, 'ls-files', '-v', '-z')
    if any(entry[:1] == b'S' or entry[:1].islower() for entry in flags.split(b'\0')):
        raise GitError('Skip-worktree and assume-unchanged index entries are not supported.')
    if _git(root, 'ls-files', '--unmerged', '-z'):
        raise GitError('Resolve the unmerged index entries before continuing.')
    if _git(root, 'diff-index', '--cached', '--raw', '--no-renames', '-z', head, '--'):
        raise GitError('The real Git index is not clean. Unstage your own changes before continuing.')


def _cli_candidate(root: Path, head: str, index: Path) -> str:
    _git(root, 'read-tree', head, index=index)
    _git(root, 'add', '-A', '--', '.', index=index)
    return _git_text(root, 'write-tree', index=index)


def _cli_files(root: Path, tree: str) -> dict[str, tuple[int, str]]:
    files: dict[str, tuple[int, str]] = {}
    for row in _git(root, 'ls-tree', '-r', '-z', tree).split(b'\0'):
        if row:
            record, path = row.split(b'\t', 1)
            mode, kind, oid = record.split()
            if kind != b'blob':
                raise GitError('Submodules and nested Git repositories are not supported for development review.')
            files[os.fsdecode(path)] = (int(mode, 8), oid.decode())
    return files


def _native_bool(repo: Any, key: str) -> bool:
    try:
        return bool(repo.config.get_bool(key))
    except KeyError:
        return False


def _native_repo(root: Path, own_locks: bool = False) -> tuple[Any, Path, Baseline]:
    try:
        import pygit2
        repo = pygit2.Repository(str(root))
        git_dir = root / '.git'
        if (
            repo.is_bare or not repo.workdir or Path(repo.workdir).resolve() != root
            or Path(repo.path).resolve() != git_dir or git_dir.is_symlink()
            or (git_dir / 'commondir').exists() or (git_dir / 'HEAD').is_symlink()
            or (git_dir / 'index').is_symlink()
        ):
            raise GitError('On this device development requires a standard checkout with its own .git directory.')
        _check_operations(git_dir, own_locks)
        if repo.head_is_detached or repo.head_is_unborn:
            raise GitError('Development requires an attached branch with an existing commit.')
        branch = repo.head.name
        head = str(repo.head.target)
        if not branch.startswith('refs/heads/') or len(head) != 40:
            raise GitError('On this device development requires a standard SHA-1 local branch.')
        if (git_dir / 'HEAD').read_text().strip() != f'ref: {branch}':
            raise GitError('Nested symbolic Git branches are not supported on this device.')
        if (git_dir / 'info' / 'sparse-checkout').exists() or _native_bool(repo, 'core.sparseCheckout'):
            raise GitError('Sparse checkouts are not supported for development on this device.')
        return repo, git_dir, Baseline(branch, head)
    except GitError:
        raise
    except (ImportError, OSError, ValueError, KeyError) as exc:
        raise GitError(f'Cannot inspect the Git checkout: {exc}') from exc
    except Exception as exc:
        raise GitError(f'Cannot inspect the Git checkout: {exc}') from exc


def _native_index_format(git_dir: Path) -> None:
    # The bundled binding does not expose index-entry flags. Check them before using
    # status or replacing the index, rather than overlooking paths marked invisible.
    raw = (git_dir / 'index').read_bytes()
    if len(raw) < 32 or raw[:4] != b'DIRC' or sha1(raw[:-20]).digest() != raw[-20:]:
        raise GitError('Cannot validate the real Git index on this device.')
    version, count = struct.unpack_from('!II', raw, 4)
    if version not in (2, 3):
        raise GitError('This device supports only Git index versions 2 and 3.')
    end = len(raw) - 20
    start = 12
    for _ in range(count):
        if start + 62 >= end:
            raise GitError('Invalid Git index entry.')
        flags = struct.unpack_from('!H', raw, start + 60)[0]
        if flags & 0xC000:
            raise GitError('Extended or assume-unchanged index entries are not supported on this device.')
        nul = raw.find(b'\0', start + 62, end)
        if nul < 0:
            raise GitError('Invalid Git index path.')
        start += (nul + 1 - start + 7) & ~7
    while start < end:
        if start + 8 > end or not raw[start:start + 1].isupper():
            raise GitError('Split, sparse, and other required index extensions are not supported on this device.')
        start += 8 + struct.unpack_from('!I', raw, start + 4)[0]
    if start != end:
        raise GitError('Invalid Git index extensions.')


def _native_index(repo: Any, git_dir: Path, head: str) -> dict[str, Any]:
    _native_index_format(git_dir)
    status = repo.status(untracked_files='all', ignored=False)
    if any(int(flag) & ~(128 | 256 | 512 | 1024) for flag in status.values()):
        raise GitError('The Git index is not clean, or the worktree contains unreadable paths.')
    if str(repo.index.write_tree()) != str(repo[head].tree_id):
        raise GitError('The real Git index is not clean. Unstage your own changes before continuing.')
    return status


def _native_files(repo: Any, tree: Any, prefix: str = '') -> dict[str, tuple[int, str]]:
    files: dict[str, tuple[int, str]] = {}
    for entry in tree:
        path = prefix + entry.name
        if int(entry.filemode) == 0o40000:
            files.update(_native_files(repo, repo[entry.id], path + '/'))
        elif int(entry.filemode) in (0o100644, 0o100755, 0o120000):
            files[path] = (int(entry.filemode), str(entry.id))
        else:
            raise GitError('Submodules and unsupported file modes cannot be reviewed on this device.')
    return files


def _native_candidate(repo: Any, status: dict[str, Any]) -> str:
    index = repo.index  # Private in-memory index; never call write() on it.
    # Remove old paths first, including file-to-directory transitions.
    for path, flag in status.items():
        if int(flag) & 512:
            index.remove(path)
    for path, flag in status.items():
        if int(flag) & (128 | 256 | 1024):
            index.add(path)
    return str(index.write_tree())


def _check_baseline(actual: Baseline, branch: str, head: str) -> None:
    if actual != Baseline(branch, head):
        raise StaleReview('The branch or HEAD changed. Return to the reserved checkout and baseline.')


def preflight(root: str | Path) -> Baseline:
    root = Path(root).resolve()
    try:
        if shutil.which('git'):
            _, baseline = _cli_checkout(root)
            _cli_index(root, baseline.head)
            _cli_files(root, baseline.head)
            dirty = _git(root, 'status', '--porcelain=v1', '-z', '--untracked-files=all', '--ignore-submodules=none')
        else:
            repo, git_dir, baseline = _native_repo(root)
            dirty = _native_index(repo, git_dir, baseline.head)
            _native_files(repo, repo[baseline.head].tree)
        if dirty:
            raise GitError('The Git checkout must be clean, including non-ignored untracked files.')
        return baseline
    except GitError:
        raise
    except Exception as exc:
        raise GitError(f'Cannot check the Git checkout: {exc}') from exc


def ensure_baseline(root: str | Path, branch: str, head: str) -> None:
    root = Path(root).resolve()
    try:
        if shutil.which('git'):
            _, actual = _cli_checkout(root)
            _check_baseline(actual, branch, head)
            _cli_index(root, head)
        else:
            repo, git_dir, actual = _native_repo(root)
            _check_baseline(actual, branch, head)
            _native_index(repo, git_dir, head)
    except GitError:
        raise
    except Exception as exc:
        raise GitError(f'Cannot verify the Git baseline: {exc}') from exc


def _native_diff(repo: Any, before: dict[str, tuple[int, str]], after: dict[str, tuple[int, str]]) -> Candidate:
    chunks: list[str] = []
    files: list[str] = []
    for path in sorted(before.keys() | after.keys()):
        old = before.get(path)
        new = after.get(path)
        if old == new:
            continue
        label = json.dumps(path, ensure_ascii=False) if any(c.isspace() or c in '\\"' for c in path) else path
        files.append(f'{"A" if old is None else "D" if new is None else "M"}\t{label}')
        chunks.append(f'diff --git a/{label} b/{label}\n')
        if old is None and new is not None:
            chunks.append(f'new file mode {new[0]:06o}\n')
        elif new is None and old is not None:
            chunks.append(f'deleted file mode {old[0]:06o}\n')
        elif old is not None and new is not None and old[0] != new[0]:
            chunks.append(f'old mode {old[0]:06o}\nnew mode {new[0]:06o}\n')
        if old is not None and new is not None and old[1] == new[1]:
            continue
        raw_before = repo[old[1]].read_raw() if old else b''
        raw_after = repo[new[1]].read_raw() if new else b''
        try:
            if b'\0' in raw_before or b'\0' in raw_after:
                raise ValueError('binary')
            a = raw_before.decode().splitlines(keepends=True)
            b = raw_after.decode().splitlines(keepends=True)
        except (UnicodeError, ValueError):
            chunks.append('Binary files differ\n')
            continue
        for line in unified_diff(a, b, f'a/{label}' if old else '/dev/null', f'b/{label}' if new else '/dev/null'):
            chunks.append(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n')
    return Candidate('', ''.join(chunks), tuple(files))


def capture(root: str | Path, branch: str, head: str) -> Candidate:
    root = Path(root).resolve()
    try:
        if shutil.which('git'):
            ensure_baseline(root, branch, head)
            with tempfile.TemporaryDirectory() as temp:
                tree = _cli_candidate(root, head, Path(temp) / 'index')
            _cli_files(root, tree)
            files = tuple(_git_text(root, 'diff', '--name-status', '--no-renames', head, tree, '--').splitlines())
            diff = _git(root, 'diff', '--no-ext-diff', '--no-textconv', '--no-renames', head, tree, '--')
            result = Candidate(tree, diff.decode(errors='backslashreplace'), files)
        else:
            repo, git_dir, actual = _native_repo(root)
            _check_baseline(actual, branch, head)
            status = _native_index(repo, git_dir, head)
            before = _native_files(repo, repo[head].tree)
            tree = _native_candidate(repo, status)
            after = _native_files(repo, repo[tree])
            preview = _native_diff(repo, before, after)
            result = Candidate(tree, preview.diff, preview.files)
        ensure_baseline(root, branch, head)
        if not result.files:
            raise GitError('There are no reviewable Git changes.')
        return result
    except GitError:
        raise
    except Exception as exc:
        raise GitError(f'Cannot capture a Git review: {exc}') from exc


@contextmanager
def _locked(path: Path) -> Iterator[Any]:
    try:
        lock = path.open('xb')
    except FileExistsError as exc:
        raise GitError(f'Another Git operation owns {path.name}. Finish it before continuing.') from exc
    inode = os.fstat(lock.fileno()).st_ino
    try:
        yield lock
    finally:
        lock.close()
        try:
            if path.stat().st_ino == inode:
                path.unlink()
        except FileNotFoundError:
            pass


def _install_index(lock: Any, index_path: Path) -> None:
    lock.flush()
    os.fsync(lock.fileno())
    os.replace(lock.name, index_path)


def _native_index_image(files: dict[str, tuple[int, str]]) -> bytes:
    # Standard index v2 with zeroed stat-cache fields (Git re-checks the worktree).
    image = bytearray(struct.pack('!4sII', b'DIRC', 2, len(files)))
    for path in sorted(files, key=os.fsencode):
        mode, oid = files[path]
        raw_path = os.fsencode(path)
        entry = struct.pack('!10I20sH', 0, 0, 0, 0, 0, 0, mode, 0, 0, 0, bytes.fromhex(oid), min(4095, len(raw_path)))
        entry += raw_path + b'\0'
        image += entry + b'\0' * (-len(entry) % 8)
    return bytes(image) + sha1(image).digest()


def _native_policy(repo: Any, git_dir: Path) -> None:
    if repo.config.get('core.hooksPath') is not None or any(
        (git_dir / 'hooks' / hook).exists() or (git_dir / 'hooks' / hook).is_symlink()
        for hook in ('pre-commit', 'prepare-commit-msg', 'commit-msg', 'post-commit', 'reference-transaction')
    ):
        raise GitError('This device cannot run Git commit hooks. Use a Git CLI checkout to approve this review.')
    if _native_bool(repo, 'commit.gpgSign'):
        raise GitError('This device cannot sign commits. Use a Git CLI checkout to approve this review.')


def _native_publish(root: Path, branch: str, head: str, tree: str, message: str) -> str:
    _, git_dir, actual = _native_repo(root)
    _check_baseline(actual, branch, head)
    index_path = git_dir / 'index'
    with _locked(git_dir / 'HEAD.lock'), _locked(git_dir / 'index.lock') as lock:
        repo, _, actual = _native_repo(root, own_locks=True)
        _check_baseline(actual, branch, head)
        _native_policy(repo, git_dir)
        status = _native_index(repo, git_dir, head)
        if _native_candidate(repo, status) != tree:
            raise StaleReview('Working files changed after review. Capture a fresh review before approving.')
        files = _native_files(repo, repo[tree])
        try:
            identity = repo.default_signature
        except KeyError as exc:
            raise GitError('No Git author identity is configured for this repository.') from exc
        if not identity.name.strip() or not identity.email.strip():
            raise GitError('No Git author identity is configured for this repository.')
        lock.write(_native_index_image(files))
        lock.flush()
        os.fsync(lock.fileno())
        _check_operations(git_dir, own_locks=True)
        try:
            # With HEAD locked, libgit2 updates the named branch only if its tip is
            # still the supplied first parent. It takes the branch lock internally.
            oid = str(repo.create_commit(branch, identity, identity, message, tree, [head]))
            _install_index(lock, index_path)
            return oid
        except Exception as exc:
            raise UncertainCommit(f'Git could not finish publishing the approval: {exc}') from exc


def _transactional_update(root: Path, git_dir: Path, branch: str, head: str, oid: str) -> None:
    # Preparing an update through symbolic HEAD locks it and locks the target ref.
    # Verify the symbolic identity while those locks are held; equal-tip branches
    # cannot be mistaken for the branch the user approved.
    with tempfile.TemporaryFile() as errors, subprocess.Popen(
        ['git', '-C', str(root), 'update-ref', '-m', 'commit: development approval', '--stdin'],
        env=_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
    ) as process:
        writer, reader = process.stdin, process.stdout
        if writer is None or reader is None:
            raise GitError('Could not open the Git ref transaction.')
        try:
            writer.write(f'start\nupdate HEAD {oid} {head}\nprepare\n'.encode())
            writer.flush()
            if reader.readline() != b'start: ok\n' or reader.readline() != b'prepare: ok\n':
                errors.seek(0)
                detail = errors.read().decode(errors='replace').strip()
                raise StaleReview(detail or 'Git could not lock the approved branch and HEAD.')
            if not (git_dir / 'HEAD.lock').is_file():
                raise GitError('This Git reference backend did not lock symbolic HEAD; no commit was published.')
            if _git_text(root, 'symbolic-ref', 'HEAD') != branch:
                raise StaleReview('The branch changed after review. Capture a fresh review before approving.')
            try:
                writer.write(b'commit\n')
                writer.close()
                if reader.readline() != b'commit: ok\n' or process.wait():
                    raise UncertainCommit('Git did not confirm the approval ref transaction.')
            except OSError as exc:
                raise UncertainCommit('Git did not confirm the approval ref transaction.') from exc
        finally:
            try:
                writer.close()  # EOF aborts any transaction that never got "commit".
            except BrokenPipeError:
                pass


def _cli_publish(root: Path, branch: str, head: str, tree: str, operation_id: str, message: str) -> str:
    git_dir, actual = _cli_checkout(root)
    _check_baseline(actual, branch, head)
    index_path = git_dir / 'index'
    with tempfile.TemporaryDirectory() as temp:
        temporary = Path(temp)
        index = temporary / 'index'
        msg_path = temporary / 'message'
        _git(root, 'read-tree', tree, index=index)
        msg_path.write_text(message, encoding='utf-8')
        with _locked(git_dir / 'index.lock') as lock:
            _, actual = _cli_checkout(root, own_locks=True)
            _check_baseline(actual, branch, head)
            _cli_index(root, head)
            if _cli_candidate(root, head, temporary / 'candidate') != tree:
                raise StaleReview('Working files changed after review. Capture a fresh review before approving.')
            _git(root, 'hook', 'run', '--ignore-missing', 'pre-commit', index=index)
            _git(root, 'hook', 'run', '--ignore-missing', 'prepare-commit-msg', '--', str(msg_path), 'message', index=index)
            _git(root, 'hook', 'run', '--ignore-missing', 'commit-msg', '--', str(msg_path), index=index)
            if not _has_trailer(msg_path.read_text(encoding='utf-8'), operation_id):
                raise GitError('A commit hook changed the approval trailer. No commit was published.')
            if _git_text(root, 'write-tree', index=index) != tree:
                raise StaleReview('A commit hook changed the staged candidate. No commit was published.')
            if _cli_candidate(root, head, temporary / 'candidate') != tree:
                raise StaleReview('A commit hook or editor changed working files. Capture a fresh review.')
            _, actual = _cli_checkout(root, own_locks=True)
            _check_baseline(actual, branch, head)
            _cli_index(root, head)
            signing = _git_text(root, 'config', '--type=bool', '--default=false', 'commit.gpgSign')
            args = ('-S',) if signing == 'true' else ()
            oid = _git_text(root, 'commit-tree', *args, tree, '-p', head, '-F', str(msg_path), index=index)
            lock.write(index.read_bytes())
            lock.flush()
            os.fsync(lock.fileno())
            _transactional_update(root, git_dir, branch, head, oid)
            try:
                _install_index(lock, index_path)
            except Exception as exc:
                raise UncertainCommit('The approval commit may exist, but Git could not publish the matching index.') from exc
        try:
            _git(root, 'hook', 'run', '--ignore-missing', 'post-commit')
        except GitError:
            pass  # Like git commit, a post-commit hook cannot veto an existing commit.
        return oid


def commit_review(root: str | Path, branch: str, head: str, tree: str, operation_id: str, message: str) -> str:
    root = Path(root).resolve()
    try:
        if capture(root, branch, head).tree != tree:
            raise StaleReview('Working files changed after review. Capture a fresh review before approving.')
    except GitError as exc:
        raise StaleReview(str(exc)) from exc
    payload = _message(message, operation_id)
    try:
        oid = (
            _cli_publish(root, branch, head, tree, operation_id, payload) if shutil.which('git')
            else _native_publish(root, branch, head, tree, payload)
        )
    except GitError:
        raise
    except Exception as exc:
        raise UncertainCommit(f'Git approval was interrupted: {exc}') from exc
    if recover_commit(root, branch, head, tree, operation_id) != oid:
        raise UncertainCommit('Git did not confirm the approved commit and index.')
    return oid


def recover_commit(root: str | Path, branch: str, head: str, tree: str, operation_id: str) -> str | None:
    """Return the verified commit, or None only for the unchanged reserved checkout/index."""
    root = Path(root).resolve()
    try:
        if shutil.which('git'):
            _, actual = _cli_checkout(root)
            if actual.branch != branch:
                raise GitError('Return to the reserved branch before reconciling this approval.')
            if actual.head == head:
                _cli_index(root, head)
                return None
            record = _git_text(root, 'show', '-s', '--format=%T%x00%P%x00%B', actual.head)
            approved_tree, parents, message = record.split('\0', 2)
            matches = approved_tree == tree and parents == head and _has_trailer(message, operation_id)
            if matches:
                _cli_index(root, actual.head)
                return actual.head
        else:
            repo, git_dir, actual = _native_repo(root)
            if actual.branch != branch:
                raise GitError('Return to the reserved branch before reconciling this approval.')
            if actual.head == head:
                _native_index(repo, git_dir, head)
                return None
            tip = repo[actual.head]
            if (
                str(tip.tree_id) == tree and [str(oid) for oid in tip.parent_ids] == [head]
                and _has_trailer(tip.message, operation_id)
            ):
                _native_index(repo, git_dir, actual.head)
                return actual.head
        raise GitError('HEAD is neither the original commit nor the exact approved commit.')
    except Exception as exc:
        raise UncertainCommit(f'Approval needs manual reconciliation before any further Git writes: {exc}') from exc
