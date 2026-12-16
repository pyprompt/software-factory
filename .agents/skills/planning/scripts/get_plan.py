import json
import sys

import software_factory
from software_factory.task_store import TaskStore


if __name__ == '__main__':
    record = TaskStore().get_plan(int(sys.argv[1]))
    print(json.dumps({
        'id': record.plan_id, 'idea': record.idea_markdown, 'plan': record.plan,
        'assistant_id': record.assistant_id, 'status': record.status,
    }, ensure_ascii=False))
