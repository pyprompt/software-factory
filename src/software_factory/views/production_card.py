from collections.abc import Callable, Sequence
from dataclasses import dataclass
from math import inf

from views import Button, Circle, Font, HStack, Image, Progress, Rectangle, Text, View, VStack, ZStack


@dataclass(frozen=True)
class Step:
    label: str
    sf_symbol: str
    highlighted: bool = False
    action: Callable[[], object] | None = None
    working: bool = False


class Task(View):
    """A production card with a title and an ordered row of steps."""

    def __init__(self, title: str, steps: Sequence[Step] = (), footer: View | None = None,
                 *, on_delete: Callable[[], None] | None = None,
                 delete_prompt: str = 'Permanently delete this card, idea and plan?') -> None:
        super().__init__()
        self._steps = tuple(steps)
        self._active_step: int | None = next(
            (index for index, step in enumerate(self._steps) if step.highlighted),
            0 if self._steps else None,
        )
        self._row = HStack(
            *(self._render_step(index) for index in range(len(self._steps))),
            alignment="top",
            spacing=0,
        )
        self.title_text = Text(title)
        header = HStack(self.title_text.font(Font.TITLE2).bold().foreground('#FFFFFF').align('leading'))
        details = VStack(self._row.size(max_width=inf), spacing=12)
        if footer is not None:
            details.content.append(footer)
        body = VStack(header, details, spacing=12)
        if on_delete is not None:
            def cancel() -> None:
                body.content[1] = details

            def confirm() -> None:
                body.content[1] = VStack(
                    Text(delete_prompt)
                        .font(Font.SUBHEADLINE).foreground('#FFFFFF'),
                    HStack(Button('Cancel', action=cancel, role='cancel'),
                           Button('Delete', action=on_delete, role='destructive'), spacing=16),
                    spacing=10,
                )

            header.content.append(Button(
                Image.system('trash').foreground('#B8B8B8').size(width=40, height=40),
                action=confirm,
            ).button_style('plain'))
        self._card = _card_shell(body)

    @property
    def active_step(self) -> int | None:
        """The zero-based index of the last highlighted step, or None."""
        return self._active_step

    @active_step.setter
    def active_step(self, index: int | None) -> None:
        if index is not None and not 0 <= index < len(self._steps):
            raise IndexError("Active step index out of range")
        previous = self._active_step
        if index == previous:
            return
        self._active_step = index
        start, end = sorted((
            -1 if previous is None else previous,
            -1 if index is None else index,
        ))
        # Both endpoints can change because they own halves of the connector.
        for changed in range(max(0, start), end + 1):
            self._row.content[changed] = self._render_step(changed)

    def _render_step(self, index: int) -> View:
        active_step = self._active_step
        return _step_view(
            self._steps[index],
            first=index == 0,
            last=index == len(self._steps) - 1,
            highlighted=active_step is not None and index <= active_step,
            highlight_next=active_step is not None and index < active_step,
        )

    def body(self) -> View:
        return self._card


def add_production_card_button(action: Callable[[], None]) -> View:
    """A production card-shaped button for starting a new card."""
    return Button(
        _card_shell(
            VStack(
                ZStack(
                    Circle("#292929").size(width=34, height=34),
                    Image.system("plus").font(Font.HEADLINE),
                ),
                Text("Add an idea").font(Font.CAPTION),
                spacing=6,
            )
            .foreground("#F3F3F3")
            .size(max_width=inf, min_height=74)
        ),
        action=action,
    ).button_style("plain")


def _card_shell(content: View) -> View:
    return (
        content
        .padding(14)
        .background(Rectangle("#1C1C1C", corner_radius=13))
        .padding(1)
        .background(Rectangle("#353535", corner_radius=14))
    )


_PROGRESS_COLOR = "#F59E0B"


def _step_view(
    step: Step, *, first: bool, last: bool, highlighted: bool, highlight_next: bool
) -> View:
    label = Text(step.label).font(Font.CAPTION)
    if highlighted:
        label = label.bold()

    # Each step owns half of the connector on either side of its badge.
    content = VStack(
        ZStack(
            HStack(
                _connector(visible=not first, highlighted=highlighted),
                _connector(visible=not last, highlighted=highlight_next),
                spacing=0,
            ),
            Circle(_PROGRESS_COLOR if highlighted and not highlight_next else '#292929',
                   stroke=_PROGRESS_COLOR if highlight_next else None, line_width=1.5)
                .size(width=34, height=34),
            Progress().tint('#1C1C1C') if step.working else
            Image.system(step.sf_symbol)
                .font(Font.BODY)
                .foreground(_PROGRESS_COLOR if highlight_next else '#1C1C1C' if highlighted else '#F3F3F3'),
        ),
        label.foreground(_PROGRESS_COLOR if highlighted else "#B8B8B8"),
        spacing=7,
    )
    if step.action is not None:
        content = Button(content, action=step.action).button_style("plain")
    return content.size(min_width=0, max_width=inf)


def _connector(*, visible: bool, highlighted: bool) -> View:
    color = _PROGRESS_COLOR if highlighted else "#383838"
    return Rectangle(
        color if visible else "#00000000",
        corner_radius=0,
    ).size(max_width=inf, height=2)


preview_task = Task(
    "App icon generator",
    steps=[
        Step("Research", "magnifyingglass"),
        Step("Plan", "list.bullet"),
        Step("Build", "hammer"),
        Step("Test", "flask"),
        Step("Review", "arrow.triangle.branch"),
        Step("Ship", "shippingbox"),
    ],
)
