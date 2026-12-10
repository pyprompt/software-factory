from collections.abc import Sequence
from dataclasses import dataclass
from math import inf

from views import Circle, Font, HStack, Image, Rectangle, Text, View, VStack, ZStack


@dataclass(frozen=True)
class Step:
    label: str
    sf_symbol: str


class Task(View):
    """A production card with a title and an ordered row of steps."""

    def __init__(self, title: str, steps: Sequence[Step] = ()) -> None:
        super().__init__()
        self._card = (
            VStack(
                Text(title)
                    .font(Font.TITLE2)
                    .bold()
                    .foreground("#FFFFFF")
                    .align("leading"),
                *(_step_row(steps),) if steps else (),
                alignment="leading",
                spacing=16,
            )
            .padding(14)
            .background(Rectangle("#1C1C1C", corner_radius=13))
            .padding(1)
            .background(Rectangle("#353535", corner_radius=14))
        )

    def body(self) -> View:
        return self._card


def _step_row(steps: Sequence[Step]) -> View:
    return HStack(
        *[
            _step_view(step, first=index == 0, last=index == len(steps) - 1)
            for index, step in enumerate(steps)
        ],
        alignment="top",
        spacing=0,
    )


def _step_view(step: Step, *, first: bool, last: bool) -> View:
    # Each step owns half of the connector on either side of its badge.
    return VStack(
        ZStack(
            HStack(
                _connector(visible=not first),
                _connector(visible=not last),
                spacing=0,
            ),
            Circle("#292929").size(width=28, height=28),
            Image.system(step.sf_symbol)
                .font(Font.FOOTNOTE)
                .foreground("#F3F3F3"),
        ),
        Text(step.label)
            .font(Font.CAPTION)
            .foreground("#B8B8B8"),
        spacing=7,
    ).size(min_width=0, max_width=inf)


def _connector(*, visible: bool) -> View:
    return Rectangle(
        "#383838" if visible else "#00000000",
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
