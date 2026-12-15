"""Charge each actual run-simulation launch to its owning synchronous workflow."""
from contextvars import ContextVar
from contextlib import contextmanager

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
    if _project(args) and active['launches'] >= active['limit']:
        from pvsyst_auto.native.errors import PVsystError
        raise PVsystError('Iteration simulation budget exhausted before native launch')


def record_launch(args):
    project = _project(args)
    if not project:
        return
    active = _active.get()
    active['launches'] += 1
    active['projects'].append(project)
