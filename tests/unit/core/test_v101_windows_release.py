"""Offline checks for Windows CI and the production promotion boundary."""
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

from scripts import release_origin


WORKFLOWS = Path(__file__).resolve().parents[3] / '.github' / 'workflows'


def _jobs(workflow):
    text = (WORKFLOWS / workflow).read_text(encoding='utf-8')
    sections = re.split(r'(?m)^  ([\w-]+):\s*$', text.split('\njobs:\n', 1)[1])
    return dict(zip(sections[1::2], sections[2::2]))


class WindowsWorkflowTests(unittest.TestCase):
    def test_only_native_windows_jobs_or_local_reusable_workflows(self):
        for workflow in ('ci.yml', 'offline.yml', 'build.yml', 'publish-pypi.yml'):
            for name, job in _jobs(workflow).items():
                with self.subTest(workflow=workflow, job=name):
                    self.assertNotRegex(job.lower(), r'ubuntu|linux|macos|docker://|gh-action-pypi-publish')
                    if 'runs-on:' in job:
                        self.assertEqual(re.findall(r'(?m)^    runs-on: (.+)$', job), ['windows-latest'])
                    else:
                        self.assertRegex(job, r'(?m)^    uses: \./\.github/workflows/(?:build|offline)\.yml$')
                    self.assertEqual(job.count('actions/download-artifact@'), job.count('digest-mismatch: error'))

    def test_required_attempt_matches_main_push_and_both_installed_python_versions(self):
        ci = (WORKFLOWS / 'ci.yml').read_text(encoding='utf-8')
        self.assertIn('  pull_request:\n  push:\n    branches: [main]', ci)
        self.assertIn('needs: build', _jobs('ci.yml')['offline'])
        build = _jobs('build.yml')
        offline = _jobs('offline.yml')
        names = set()
        for job in (*build.values(), *offline.values()):
            name = re.search(r'(?m)^    name: (.+)$', job)[1]
            for version in ('3.10', '3.12'):
                names.add(name.replace('${{ matrix.python }}', version))
        self.assertEqual(names, release_origin.REQUIRED_JOBS)
        wheel = 'name: wheel-windows-latest-${{ github.run_attempt }}'
        for job in (build['build-wheels'], build['assemble'], offline['offline'], offline['pdf']):
            self.assertEqual(job.count(wheel), 1)
        self.assertIn("suffix == '.pyd'", build['build-wheels'])
        self.assertIn('sdist-${{ github.run_attempt }}', build['assemble'])
        self.assertIn('pip wheel --no-deps --no-build-isolation', build['sdist-check'])
        self.assertIn('twine==7.0.0', build['assemble'])
        self.assertNotIn('python -m pip install twine', build['assemble'])

    def test_real_pdf_coverage_cannot_be_skipped_or_replaced_by_base_tests(self):
        offline = _jobs('offline.yml')
        self.assertIn("find_spec('pypdf') is None", offline['offline'])
        for required in ('${wheels[0]}[pdf]', "PdfReader.__module__.startswith('pypdf.')",
                         'pdf_multicolumn_datasheets', 'LayoutAwarePdfTests', 'w1_sources.SourceTests',
                         'test_userdata_pdf_uses_selected_model', 'not result.testsRun or result.skipped'):
            self.assertIn(required, offline['pdf'])
        self.assertNotIn('continue-on-error', offline['pdf'])

    def test_oidc_and_attestations_are_limited_to_isolated_publishers(self):
        jobs = _jobs('publish-pypi.yml')
        publishers = {'publish-testpypi': 'test.pypi.org', 'publish-pypi': 'upload.pypi.org'}
        self.assertEqual({name for name, body in jobs.items() if 'id-token:' in body}, set(publishers))
        for name, host in publishers.items():
            with self.subTest(name=name):
                job = jobs[name]
                self.assertIn('permissions:\n      id-token: write\n    steps:', job)
                self.assertIn('environment:\n      name: ' + name.removeprefix('publish-'), job)
                self.assertNotRegex(job, r'actions/checkout|secrets\.|--password|--skip-existing')
                self.assertLess(job.index('pip --isolated install'), job.index('actions/download-artifact'))
                self.assertLess(job.index('actions/download-artifact'), job.index('pypi_attestations sign'))
                self.assertIn('ACTIONS_ID_TOKEN_REQUEST_URL', job)
                self.assertIn('keyring.backends.null.Keyring', job)
                self.assertIn('python -I -X utf8 -m pypi_attestations sign', job)
                self.assertIn('python -I -X utf8 -m twine upload --non-interactive --attestations', job)
                self.assertIn(f'--repository-url https://{host}/legacy/', job)
                self.assertIn('*.publish.attestation', job)


class PromotionRecheckTests(unittest.TestCase):
    def test_checkout_and_both_run_coordinates_must_survive_promotion(self):
        sha = 'a' * 40
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'outputs'
            env = dict(GITHUB_REPOSITORY='sample/project', GITHUB_REF='refs/tags/v1.2.3',
                       GITHUB_SHA=sha, GITHUB_OUTPUT=str(output))
            with patch.dict(os.environ, env), patch('scripts.release_origin.subprocess.check_output') as git, \
                    patch.object(release_origin, 'resolve', return_value=(91, 2)) as resolve:
                git.return_value = 'b' * 40
                with patch('sys.argv', ['release_origin.py']), self.assertRaisesRegex(ValueError, 'Checkout'):
                    release_origin.main()
                resolve.assert_not_called()
                git.return_value = sha + '\n'
                args = ['release_origin.py', '--expect-run', '91', '--expect-attempt', '2']
                with patch('sys.argv', args):
                    release_origin.main()
                    for identity in ((92, 2), (91, 3)):
                        resolve.return_value = identity
                        with self.subTest(identity=identity), self.assertRaisesRegex(ValueError, 'changed'):
                            release_origin.main()
                self.assertFalse(output.exists())
