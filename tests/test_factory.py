import asyncio
import importlib
import sqlite3
import tempfile
import unittest
import weakref
from pathlib import Path

from software_factory.task_store import TaskStore


class RefreshTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = TaskStore(Path(directory.name) / 'factory.sqlite')
        # Importing it opens the default database: not the project's own here.
        self.addCleanup(setattr, TaskStore.__init__, '__defaults__', TaskStore.__init__.__defaults__)
        TaskStore.__init__.__defaults__ = (Path(directory.name) / 'default.sqlite',)
        self.factory = importlib.import_module('software_factory.factory')
        self.alerts: list[object] = []
        self.addCleanup(setattr, self.factory, 'alert', self.factory.alert)
        self.factory.alert = self.alerts.append

    async def test_cards_refresh_again_once_database_opens(self) -> None:
        refreshed = asyncio.Event()

        def refresh() -> None:
            self.store.load_tasks()
            refreshed.set()

        polling = asyncio.create_task(self.factory._poll(weakref.ref(refresh)))
        self.addCleanup(polling.cancel)
        await asyncio.wait_for(refreshed.wait(), timeout=5)
        self.store.path.chmod(0)
        try:
            await asyncio.sleep(1.2)
        finally:
            self.store.path.chmod(0o644)
        self.assertEqual(len(self.alerts), 1)  # Not one each half second.
        self.assertIsInstance(self.alerts[0], sqlite3.OperationalError)
        refreshed.clear()
        await asyncio.wait_for(refreshed.wait(), timeout=5)


if __name__ == '__main__':
    unittest.main()
