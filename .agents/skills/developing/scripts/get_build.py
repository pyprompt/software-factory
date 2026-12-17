import json
import sys

import software_factory
from software_factory.task_store import TaskStore


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit('Expected one build ID.')
    try:
        record = TaskStore().get_build(int(sys.argv[1]))
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    print(json.dumps({
        'id': record.id, 'plan_id': record.plan_id, 'plan': record.accepted_plan,
        'attempt': record.attempt, 'status': record.status,
    }, ensure_ascii=False))


if __name__ == '__main__':
    main()
