#!/usr/bin/env python3
"""Unit test sederhana untuk CI Doctor (stdlib unittest)."""

import unittest

import ci_doctor

SAMPLE_WORKFLOW = """name: Deploy Dev

jobs:
  sonarqube:
    name: SonarQube
    runs-on:
      group: server local
      labels: [fedora]
    steps:
      - uses: actions/checkout@v4

  ci:
    name: CI
    needs: sonarqube
    runs-on:
      group: server local
      labels: [self-hosted]
"""


class TestCIDoctor(unittest.TestCase):
    def test_diagnose_runner_group_not_found(self):
        run = {
            "name": "Deploy Dev",
            "path": ".github/workflows/ci-cd.yml",
            "created_at": "2026-12-16T09:05:30Z",
            "updated_at": "2026-12-16T09:05:32Z",
        }
        failed_jobs = [{"name": "SonarQube"}]
        skipped_jobs = [{"name": "CI"}, {"name": "Deploy"}]
        errors = [("SonarQube", "Required runner group 'server local' not found")]

        short_reason, explanation, fix = ci_doctor.diagnose(
            run, failed_jobs, skipped_jobs, errors, SAMPLE_WORKFLOW
        )

        self.assertIn("server local", short_reason)
        self.assertIn("2 detik", explanation)
        self.assertIn("CI, Deploy", explanation)
        self.assertIn("-      group: server local", fix)
        # Maksimal 5 kalimat
        sentence_count = len([s for s in explanation.split(".") if s.strip()])
        self.assertLessEqual(sentence_count, 5)

    def test_build_runner_group_diff_with_yaml(self):
        diff = ci_doctor.build_runner_group_diff(
            ".github/workflows/ci-cd.yml", SAMPLE_WORKFLOW, "server local"
        )
        self.assertIn("--- a/.github/workflows/ci-cd.yml", diff)
        self.assertIn("+++ b/.github/workflows/ci-cd.yml", diff)
        self.assertEqual(diff.count("-      group: server local"), 2)
        self.assertIn("labels: [fedora]", diff)
        self.assertIn("labels: [self-hosted]", diff)

    def test_build_runner_group_diff_fallback_without_yaml(self):
        diff = ci_doctor.build_runner_group_diff(".github/workflows/ci-cd.yml", "", "server local")
        self.assertIn("-      group: server local", diff)

    def test_apply_runner_group_patch(self):
        patched, removed = ci_doctor.apply_runner_group_patch(SAMPLE_WORKFLOW, "server local")
        self.assertEqual(removed, 2)
        self.assertNotIn("group: server local", patched)
        self.assertIn("labels: [fedora]", patched)
        self.assertIn("labels: [self-hosted]", patched)

    def test_compute_health_score_trends(self):
        # Kosong
        empty = ci_doctor.compute_health_score([])
        self.assertEqual(empty["total"], 0)
        self.assertEqual(empty["trend"], "stabil")

        # 100% sukses
        all_ok = ci_doctor.compute_health_score([{"conclusion": "success"}] * 10)
        self.assertEqual(all_ok["success_pct"], 100)
        self.assertEqual(all_ok["trend"], "stabil")

        # 0% sukses
        all_fail = ci_doctor.compute_health_score([{"conclusion": "failure"}] * 20)
        self.assertEqual(all_fail["success_pct"], 0)
        self.assertEqual(all_fail["trend"], "stabil")

        # Membaik (newer first: 4 success, older 4 failure)
        improving = ci_doctor.compute_health_score(
            [{"conclusion": "success"}] * 4 + [{"conclusion": "failure"}] * 4
        )
        self.assertEqual(improving["success_pct"], 50)
        self.assertEqual(improving["trend"], "membaik")

        # Memburuk (newer first: 4 failure, older 4 success)
        worsening = ci_doctor.compute_health_score(
            [{"conclusion": "failure"}] * 4 + [{"conclusion": "success"}] * 4
        )
        self.assertEqual(worsening["success_pct"], 50)
        self.assertEqual(worsening["trend"], "memburuk")


if __name__ == "__main__":
    unittest.main()
