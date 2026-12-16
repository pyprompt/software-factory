import sys

import software_factory
from software_factory.task_store import TaskStore


if __name__ == '__main__':
    _, plan_id, status = sys.argv
    TaskStore().set_status(int(plan_id), status)
    print(status)
