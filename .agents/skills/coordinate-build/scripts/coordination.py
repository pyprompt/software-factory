import json
import sys

import software_factory
from software_factory.task_store import TaskStore


def main() -> None:
    if len(sys.argv) != 4:
        raise SystemExit('Expected build ID, attempt and action: inspect, begin, join or stopped.')
    try:
        build_id, attempt = map(int, sys.argv[1:3])
        action = sys.argv[3]
        store = TaskStore()
        if action == 'inspect':
            record = store.get_build(build_id)
            if record.attempt != attempt or record.coordination is None:
                raise ValueError('This is not the current coordinated attempt.')
        else:
            record = store.coordinate(build_id, attempt, action)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    print(json.dumps({
        'id': record.id,
        'attempt': record.attempt,
        'status': record.status,
        'phase': record.coordination,
        'parent_linked': bool(record.coordinator_id),
        'has_report': bool(record.report),
        'helper': f'builder-{record.id}',
    }))


if __name__ == '__main__':
    main()
