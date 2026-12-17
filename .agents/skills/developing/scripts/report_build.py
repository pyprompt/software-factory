import sys

import software_factory
from software_factory.task_store import TaskStore


def main() -> None:
    if len(sys.argv) not in (3, 4):
        raise SystemExit('Expected a build ID, attempt, and one Markdown argument or stdin.')
    report = sys.argv[3] if len(sys.argv) == 4 else sys.stdin.read()
    try:
        TaskStore().report_build(int(sys.argv[1]), int(sys.argv[2]), report)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    print('Saved the development report. Finish the turn so the app can capture a review.')


if __name__ == '__main__':
    main()
