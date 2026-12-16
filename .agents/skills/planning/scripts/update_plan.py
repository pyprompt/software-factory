import sys

import software_factory
from software_factory.task_store import TaskStore


if __name__ == '__main__':
    if len(sys.argv) not in (2, 3):
        raise ValueError('Expected plan ID and one Markdown argument or stdin.')
    document = sys.argv[2] if len(sys.argv) == 3 else sys.stdin.read()
    TaskStore().update_plan(int(sys.argv[1]), document)
    print('Ready for review.')
