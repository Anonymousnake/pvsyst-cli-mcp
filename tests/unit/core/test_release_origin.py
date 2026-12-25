from copy import deepcopy
from pathlib import Path
import re
import unittest

from scripts.release_origin import REQUIRED_JOBS, resolve


WORKFLOWS = Path(__file__).resolve().parents[3] / '.github' / 'workflows'


class PromotionWorkflowTests(unittest.TestCase):
    def test_production_only_consumes_verified_artifacts(self):
        workflow = (WORKFLOWS / 'publish-pypi.yml').read_text(encoding='utf-8')
        sections = re.split(r'(?m)^  ([\w-]+):\s*$', workflow.split('\njobs:\n', 1)[1])
        jobs = dict(zip(sections[1::2], sections[2::2]))
        self.assertNotIn('offline.yml', workflow)
        self.assertEqual(workflow.count('uses: ./.github/workflows/build.yml'), 1)
        self.assertIn("inputs.repository == 'testpypi'", jobs['build-test'])
        gate = jobs['verify-main-ci']
        self.assertNotIn('id-token:', gate)
        self.assertIn('run-id: ${{ steps.origin.outputs.run_id }}', gate)
        self.assertIn('name: candidate-${{ steps.origin.outputs.run_id }}-${{ steps.origin.outputs.attempt }}', gate)
        self.assertIn('digest-mismatch: error', gate)
        self.assertIn('--tag "$GITHUB_REF_NAME"', gate)
        self.assertLess(gate.index('release_bundle.py verify'), gate.index('release_origin.py --expect-run'))
        self.assertLess(gate.index('release_origin.py --expect-run'), gate.index('actions/upload-artifact'))
        for name in ('publish-pypi', 'attach-release-assets'):
            self.assertIn('needs: verify-main-ci', jobs[name])
            self.assertIn('ARTIFACT_ID: ${{ needs.verify-main-ci.outputs.artifact_id }}', jobs[name])
            self.assertLess(jobs[name].index('"$ARTIFACT_ID" =~ ^[1-9][0-9]*$'),
                            jobs[name].index('actions/download-artifact'))
            self.assertIn('artifact-ids: ${{ needs.verify-main-ci.outputs.artifact_id }}', jobs[name])
            self.assertIn('digest-mismatch: error', jobs[name])
            self.assertNotIn('actions/checkout', jobs[name])

    def test_main_keeps_installed_wheel_matrix_and_sensitive_gates(self):
        ci = (WORKFLOWS / 'ci.yml').read_text(encoding='utf-8')
        build = (WORKFLOWS / 'build.yml').read_text(encoding='utf-8')
        offline = (WORKFLOWS / 'offline.yml').read_text(encoding='utf-8')
        self.assertIn('uses: ./.github/workflows/build.yml', ci)
        self.assertIn('uses: ./.github/workflows/offline.yml', ci)
        for required in ('cargo test', 'test_rust_parity', 'twine check', 'release_bundle.py create',
                         'candidate-${{ github.run_id }}-${{ github.run_attempt }}'):
            self.assertIn(required, build)
        for required in ("python: ['3.10', '3.12']", 'runs-on: windows-latest',
                         'import pypdf', 'windows_shortpath.py', 'ci_checks.py', '--exclude-ci-checks',
                         'digest-mismatch: error', 'rust_accelerator_info'):
            self.assertIn(required, offline)
        self.assertNotIn('--suite mcp', offline)


class ReleaseOriginTests(unittest.TestCase):
    def setUp(self):
        self.repo = 'sample/project'
        self.sha = '1' * 40
        self.ref = 'refs/tags/v3.2.1'
        self.run = {
            'repository': {'full_name': self.repo}, 'head_repository': {'full_name': self.repo},
            'id': 73, 'run_attempt': 2, 'event': 'push', 'head_branch': 'main', 'head_sha': self.sha,
            'path': '.github/workflows/ci.yml', 'status': 'completed', 'conclusion': 'success',
        }
        self.jobs = [{'name': 'group / ' + name, 'conclusion': 'success'} for name in sorted(REQUIRED_JOBS)]
        self.pushes = {'workflow_runs': [self.run]}
        self.responses = {
            'git/ref/tags/v3.2.1': {'object': {'type': 'tag', 'sha': '2' * 40}},
            'git/tags/' + '2' * 40: {'tag': 'v3.2.1', 'object': {'type': 'commit', 'sha': self.sha}},
            f'actions/workflows/ci.yml/runs?event=push&branch=main&head_sha={self.sha}&per_page=1': self.pushes,
            'actions/runs/73/attempts/2/jobs?per_page=100': {'total_count': len(self.jobs), 'jobs': self.jobs},
            'git/ref/heads/main': {'object': {'type': 'commit', 'sha': self.sha}},
        }

    def check(self):
        return resolve(self.responses.__getitem__, self.repo, self.ref, self.sha)

    def test_only_latest_successful_push_attempt_is_eligible(self):
        self.assertEqual(self.check(), (73, 2))
        self.pushes['workflow_runs'].append(deepcopy(self.run))
        for key, value in (('status', 'in_progress'), ('conclusion', 'cancelled'), ('conclusion', 'failure'),
                           ('head_sha', '3' * 40), ('head_branch', 'other'), ('id', 0), ('run_attempt', True),
                           ('event', 'pull_request'), ('head_repository', {'full_name': 'other/fork'}),
                           ('repository', {'full_name': 'other/repo'}), ('path', 'another.yml')):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.pushes['workflow_runs'][0] = {**self.run, key: value}
                self.check()
        self.pushes['workflow_runs'] = []
        with self.assertRaises(ValueError):
            self.check()

    def test_missing_skipped_or_partial_matrix_fails_closed(self):
        for job in self.jobs:
            with self.subTest(name=job['name']), self.assertRaises(ValueError):
                job['conclusion'] = 'skipped'
                self.check()
            job['conclusion'] = 'success'
        self.jobs[0]['name'] = 'Unexpected build'
        with self.assertRaises(ValueError):
            self.check()
        self.jobs.pop()
        with self.assertRaises(ValueError):
            self.check()

    def test_other_platform_and_duplicate_jobs_do_not_certify_a_windows_attempt(self):
        page = self.responses['actions/runs/73/attempts/2/jobs?per_page=100']
        for name in ('Build wheel (ubuntu-latest)', self.jobs[0]['name']):
            with self.subTest(name=name), self.assertRaises(ValueError):
                page['jobs'] = [*self.jobs, {'name': name, 'conclusion': 'success'}]
                page['total_count'] = len(page['jobs'])
                self.check()

    def test_tag_must_be_annotated_and_named_even_at_the_correct_commit(self):
        tag = self.responses['git/ref/tags/v3.2.1']
        original = tag['object']
        tag['object'] = {'type': 'commit', 'sha': self.sha}
        with self.assertRaisesRegex(ValueError, 'annotated tag'):
            self.check()
        tag['object'] = original
        self.responses['git/tags/' + original['sha']]['tag'] = 'v3.2.0'
        with self.assertRaisesRegex(ValueError, 'release commit'):
            self.check()

    def test_moved_main_wrong_or_lightweight_tag(self):
        for path in ('git/ref/heads/main', 'git/tags/' + '2' * 40, 'git/ref/tags/v3.2.1'):
            original = self.responses[path]['object']
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.responses[path]['object'] = {'type': 'commit', 'sha': '3' * 40}
                self.check()
            self.responses[path]['object'] = original
        self.ref = 'refs/heads/main'
        with self.assertRaises(ValueError):
            self.check()
