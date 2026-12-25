"""Resolve the tested main push for an annotated release tag, without write access."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from urllib.parse import quote


REQUIRED_JOBS = {
    'Build wheel (ubuntu-latest)',
    'Build wheel (windows-latest)',
    'Build and verify sdist',
    'Assemble and validate core distributions',
    'PDF extra (real pypdf, zero skips)',
    *(f'Offline ({system}-latest, Python {version})'
      for system in ('windows', 'ubuntu') for version in ('3.10', '3.12')),
}


def resolve(api, repo, ref, sha):
    if not re.fullmatch(r'refs/tags/v[0-9]+\.[0-9]+\.[0-9]+', ref) or not re.fullmatch('[0-9a-f]{40}', sha):
        raise ValueError('An exact release tag and commit are required')
    tag = api('git/ref/' + quote(ref.removeprefix('refs/')))['object']
    if tag['type'] != 'tag' or not re.fullmatch('[0-9a-f]{40}', tag['sha']):
        raise ValueError('Production requires an annotated tag')
    annotation = api(f"git/tags/{tag['sha']}")
    target = annotation['object']
    if annotation['tag'] != ref.removeprefix('refs/tags/') or target['type'] != 'commit' or target['sha'] != sha:
        raise ValueError('Tag does not reference this release commit')
    runs = api(f'actions/workflows/ci.yml/runs?event=push&branch=main&head_sha={sha}&per_page=1')['workflow_runs']
    if not runs:
        raise ValueError('No main push CI for this release')
    run = runs[0]
    if (run['repository']['full_name'] != repo or run['head_repository']['full_name'] != repo
            or run['event'] != 'push' or run['head_branch'] != 'main' or run['head_sha'] != sha
            or run['path'] != '.github/workflows/ci.yml' or run['status'] != 'completed'
            or run['conclusion'] != 'success'):
        raise ValueError('Latest same-repository push CI must be successful')
    run_id, attempt = run['id'], run['run_attempt']
    if any(type(value) is not int or value <= 0 for value in (run_id, attempt)):
        raise ValueError('Invalid run identity')
    page = api(f'actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100')
    jobs = page['jobs']
    if (len(jobs) != page['total_count'] or any(job['conclusion'] != 'success' for job in jobs)
            or not REQUIRED_JOBS.issubset(job['name'].rsplit(' / ', 1)[-1] for job in jobs)):
        raise ValueError('A full successful CI attempt is required, including PDF and all platforms')
    main = api('git/ref/heads/main')['object']
    if main['type'] != 'commit' or main['sha'] != sha:
        raise ValueError('main no longer points to the tested commit')
    return run_id, attempt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--expect-run', type=int)
    parser.add_argument('--expect-attempt', type=int)
    args = parser.parse_args()
    repo = os.environ['GITHUB_REPOSITORY']
    sha = os.environ['GITHUB_SHA']
    if subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip() != sha:
        raise ValueError('Checkout does not match release commit')

    def api(path):
        return json.loads(subprocess.check_output(['gh', 'api', f'repos/{repo}/{path}']))

    identity = resolve(api, repo, os.environ['GITHUB_REF'], sha)
    if args.expect_run is not None or args.expect_attempt is not None:
        if identity != (args.expect_run, args.expect_attempt):
            raise ValueError('Latest run or attempt changed during verification')
    else:
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as output:
            print(f'run_id={identity[0]}\nattempt={identity[1]}', file=output)


if __name__ == '__main__':
    main()
