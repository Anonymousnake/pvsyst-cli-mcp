"""Charge each actual run-simulation launch to its owning synchronous workflow."""
from contextvars import ContextVar
from contextlib import contextmanager

from pvsyst_auto.project.paths import write_json

_active = ContextVar('native_simulation_budget',default=None)


@contextmanager
def simulation_budget(limit):
    if _active.get() is not None:
        raise ValueError('Nested simulation budgets are not supported')
    usage = {'limit':limit,'launches':0,'projects':[]}
    token = _active.set(usage)
    try:
        yield usage
    finally:
        _active.reset(token)


def _project(args):
    active = _active.get()
    if active is None or not args or args[0]!='run-simulation':
        return
    project = next((item[3:] for item in args if item.startswith('-p:')),None)
    return project


def check_budget(args):
    active = _active.get()
    project = _project(args)
    if project and active['launches'] >= active['limit']:
        from pvsyst_auto.native.errors import PVsystError
        raise PVsystError('Iteration simulation budget exhausted before native launch')
    if project and active.get('guard'):
        active['guard'](project)


def record_launch(args):
    project = _project(args)
    if not project:
        return
    active = _active.get()
    active['launches'] += 1
    active['projects'].append(project)
    if active.get('started'):
        active['started'](project, active['launches'])


class LaunchJournal:
    def __init__(self, path, plan_sha256, usage, budget):
        self.path = path
        self.record = dict(plan_sha256=plan_sha256, limit=usage['limit'], attempts=usage['attempts'])
        write_json(path, self.record, first=True)
        budget['started'] = self.started

    def started(self, project, launch_id):
        self.row['launch_ids'].append(launch_id)
        attempts = self.record['attempts']
        attempts.append(dict(launch_id=launch_id, candidate_id=self.row['candidate_id'],
                             project=project, outcome='unknown'))
        write_json(self.path, self.record)

    def finish(self, project, completed):
        attempts = self.record['attempts']
        for identifier in self.row['launch_ids']:
            attempt = attempts[identifier - 1]
            if attempt['project'] != project:
                continue
            attempt['outcome'] = 'completed' if completed and identifier == len(attempts) else 'failed'
        write_json(self.path, self.record)

    def seal(self, study_hash, outer_hash):
        self.record.update(study_sha256=study_hash, outer_sha256=outer_hash)
        write_json(self.path, self.record)
