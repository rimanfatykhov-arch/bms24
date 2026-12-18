#!/usr/bin/env python3
import unittest
from check_workflow_policy import validate, WorkflowHold, WORKFLOW, PACKAGE_WORKFLOW

class WorkflowPolicyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = WORKFLOW.read_text(encoding='utf-8')

    def test_actual_policy(self):
        validate(self.text)

    def assert_hold(self, text):
        with self.assertRaises(WorkflowHold):
            validate(text)

    def test_no_pr_trigger(self):
        self.assert_hold(self.text.replace('  pull_request:', '  workflow_dispatch:'))

    def test_no_target_trigger(self):
        self.assert_hold(self.text.replace('  pull_request:', '  pull_request_target:\n  pull_request:'))

    def test_no_write_token(self):
        self.assert_hold(self.text.replace('contents: read', 'contents: write'))

    def test_no_secret(self):
        self.assert_hold(self.text + '\n      - run: echo ${{ secrets.PROD_TOKEN }}\n')

    def test_no_ssh_deploy(self):
        self.assert_hold(self.text + '\n      - run: ssh root@production ./deploy.sh\n')

    def test_no_scp_deploy(self):
        self.assert_hold(self.text + '\n      - run: scp local.zip root@production:/var/www\n')

    def test_no_credentials(self):
        self.assert_hold(self.text + '\n        persist-credentials: true\n')

    def test_no_main_only(self):
        package = PACKAGE_WORKFLOW.read_text(encoding='utf-8')
        with self.assertRaises(WorkflowHold):
            validate(self.text, package.replace('  pull_request:', '  push:'))

    def test_package_must_use_exact_pr_head(self):
        package = PACKAGE_WORKFLOW.read_text(encoding='utf-8')
        with self.assertRaises(WorkflowHold):
            validate(self.text, package.replace('github.event.pull_request.head.sha', 'github.sha'))

    def test_r6_package_fails_closed(self):
        package = PACKAGE_WORKFLOW.read_text(encoding='utf-8')
        for original, replacement in (
            ('main, release/r6-baseline', 'release/r6-baseline'),
            ('release/r6-baseline', 'release/*'),
            ('release/r6-baseline', 'release/r6-baseline, extra'),
            ("if: github.base_ref != 'main'", 'if: false'),
            ('fetch-depth: 0', 'fetch-depth: 1'),
            ('release/r6-on-nav', 'feature/other'),
            ('7dedc8d2', 'invalid-head'),
            ('63a9deed', 'invalid-head'),
            ('12be10b0', 'invalid-base'),
            ('009ec282', 'invalid-head'),
            ('7d07660a', 'invalid-base'),
            ('5e9bf7f7', 'invalid-head'),
            ('0670282c', 'invalid-base'),
            ('f2c0b276', 'invalid-head'),
            ('77006bd5', 'invalid-base'),
            ('76a6404d', '76a6404e'),
            ('8ea21fa1', '8ea21fa2'),
            ('100644', '120000'),
            ('tools/test_workflow_policy_1878.py', 'tools/other.py'),
        ):
            with self.subTest(original=original):
                self.assertIn(original, package)
                with self.assertRaises(WorkflowHold):
                    validate(self.text, package.replace(original, replacement, 1))

    def test_static_workflow_cannot_upload_a_duplicate(self):
        self.assert_hold(self.text + '\n      - uses: actions/upload-artifact@v4\n')

    def test_no_zip_verify(self):
        self.assert_hold(self.text.replace('Build and verify deterministic candidate', 'Build candidate'))

    def test_no_date_gate(self):
        self.assert_hold(self.text.replace('tools/test_business_dates_1876.py','tools/no_date_test.py'))

    def test_no_wrong_build(self):
        self.assert_hold(self.text.replace('--expected-version 2026112401','--expected-version 2026101878'))

if __name__ == '__main__':
    unittest.main(verbosity=2)
