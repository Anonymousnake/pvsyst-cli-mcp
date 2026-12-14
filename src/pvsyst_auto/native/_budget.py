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


def charge_simulation(args):
    active = _active.get()
    if active is None or not args or args[0]!='run-simulation':
        return
    project = next((item[3:] for item in args if item.startswith('-p:')),None)
    if not project:
        return
    if active['launches'] >= active['limit']:
        from pvsyst_auto.native.cli import PVsystError
        raise PVsystError('Iteration simulation budget exhausted before native launch')
    active['launches'] += 1
    active['projects'].append(project)
