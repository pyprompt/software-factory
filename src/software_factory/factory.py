import sqlite3
from collections.abc import Callable
from pathlib import Path

from pyprompt.notebook import alert
from views import Button, MarkdownEditor, ScrollView, View, VStack, Window

# PyPrompt's direct-file runner needs the parent package loaded before this submodule.
import software_factory
from software_factory.task_store import TaskRecord, TaskStore
from software_factory.views.production_card import Step, Task, add_production_card_button


DATABASE_PATH = Path(__file__).resolve().parents[2] / "factory.sqlite3"
STEP_ICONS = {"Idea": "lightbulb", "Plan": "list.bullet"}


def _idea_title(markdown: str) -> str:
    first_line = markdown.strip().partition("\n")[0]
    return first_line.lstrip("#").strip() or "Untitled idea"


def _show_idea_editor(title: str, markdown: str, on_save: Callable[[str], None]) -> None:
    editor = MarkdownEditor(markdown)

    def save() -> None:
        try:
            on_save(editor.text)
        except ValueError as error:
            alert(error)
            return
        except sqlite3.Error:
            alert(RuntimeError("Couldn't save the idea to SQLite. Try again."))
            return
        sheet.close()

    sheet = Window(
        editor.toolbar(Button("Save", action=save)),
        title=title,
        sheet=True,
    )
    sheet.show()


def build_factory_view(store: TaskStore) -> View:
    def task_view(record: TaskRecord) -> Task:
        markdown = record.idea_markdown

        def save_edit(updated_markdown: str) -> None:
            nonlocal markdown
            store.update_idea(record.id, updated_markdown)
            markdown = updated_markdown
            card.title_text.text = _idea_title(markdown)

        def edit_idea() -> None:
            _show_idea_editor("Edit idea", markdown, save_edit)

        card = Task(
            _idea_title(markdown),
            [
                Step(name, STEP_ICONS.get(name, "circle"), action=edit_idea if name == "Idea" else None)
                for name in record.steps
            ],
        )
        return card

    def add_idea() -> None:
        def save_new(markdown: str) -> None:
            task = store.add_idea(markdown)
            rows.content.insert(len(rows.content) - 1, task_view(task))

        _show_idea_editor("New idea", "", save_new)

    rows = VStack(
        *[task_view(task) for task in store.load_tasks()],
        add_production_card_button(add_idea),
        alignment="leading",
        spacing=12,
    )
    return ScrollView(rows.padding(16))


content = build_factory_view(TaskStore(DATABASE_PATH))
