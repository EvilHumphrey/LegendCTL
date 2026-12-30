"""Contracts for coordinated GitHub Actions dependency maintenance."""

from __future__ import annotations

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CODEQL_WORKFLOW = ROOT / ".github" / "workflows" / "codeql.yml"
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
DEPENDABOT = ROOT / ".github" / "dependabot.yml"


class DependencyUpdateAutomationTests(unittest.TestCase):
    def test_codeql_init_and_analyze_use_one_full_sha_and_version(self) -> None:
        workflow = CODEQL_WORKFLOW.read_text(encoding="utf-8")
        matches = re.findall(
            r"github/codeql-action/(init|analyze)@([0-9a-f]{40})\s+#\s+(v[^\s]+)",
            workflow,
        )
        self.assertEqual({component for component, _, _ in matches}, {"init", "analyze"})
        self.assertEqual(len({sha for _, sha, _ in matches}), 1, matches)
        self.assertEqual(len({version for _, _, version in matches}), 1, matches)

    def test_dependabot_groups_all_codeql_action_components(self) -> None:
        config = DEPENDABOT.read_text(encoding="utf-8")
        self.assertIn("codeql-components:", config)
        self.assertIn('          - "github/codeql-action/*"', config)

    def test_ci_runs_weekly_schedule_for_audit_only(self) -> None:
        workflow = CI_WORKFLOW.read_text(encoding="utf-8")
        self.assertRegex(workflow, r"(?m)^  schedule:\s*$")
        self.assertRegex(workflow, r"(?m)^    - cron: '[^']+'\s*$")
        self.assertRegex(workflow, r"(?m)^  workflow_dispatch:\s*$")
        self.assertRegex(workflow, r"(?ms)^permissions:\s*\n  contents: read\s*$")
        test_job, audit_job = workflow.split("\n  audit:\n", 1)
        self.assertIn("if: github.event_name != 'schedule'", test_job)
        self.assertNotIn("if: github.event_name != 'schedule'", audit_job)
        self.assertNotIn("unittest", audit_job)

    def test_audit_job_installs_and_checks_only_isolated_hash_locked_closures(self) -> None:
        audit_interpreter = r".\.venv-audit\Scripts\python.exe"
        tools_interpreter = r".\.venv-lock-tools\Scripts\python.exe"
        audit_job = CI_WORKFLOW.read_text(encoding="utf-8").split("\n  audit:\n", 1)[1]
        scripts = re.findall(r"(?ms)^        run: \|\n(.*?)(?=^      - name:|\Z)", audit_job)
        commands = []
        for script in scripts:
            script = re.sub(r"`\s*\n\s*", " ", script)
            lines = [
                line.strip()
                for line in script.splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            ]
            for index, line in enumerate(lines):
                if re.match(r"(?:python\b|\.\\.*python\.exe\b)", line):
                    commands.append(line)
                    self.assertLess(index + 1, len(lines), line)
                    self.assertEqual(lines[index + 1], "if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }", line)

        self.assertEqual(len(commands), 10, commands)
        self.assertEqual(commands[0], "python -m venv .venv-audit")
        rel_download, rel_install, rel_check = commands[1:4]
        for command in (rel_download, rel_install):
            for flag in ("--only-binary=:all:", "--no-deps", "--require-hashes", "-r requirements-release.lock"):
                self.assertIn(flag, command)
        self.assertEqual(rel_check, audit_interpreter + " -m pip check")

        self.assertEqual(commands[4], "python -m venv .venv-lock-tools")
        tools_download, tools_install, tools_check = commands[5:8]
        for command in (tools_download, tools_install):
            for flag in ("--only-binary=:all:", "--no-deps", "--require-hashes", "-r requirements-lock-tools.lock"):
                self.assertIn(flag, command)
        self.assertEqual(tools_check, tools_interpreter + " -m pip check")

        self.assertEqual(commands[8], audit_interpreter + " -m pip_audit")
        self.assertEqual(
            commands[9],
            audit_interpreter + " -m pip_audit -r requirements-lock-tools.lock --no-deps --disable-pip",
        )
        for forbidden in ("--system-site-packages", "--user", "--target", "--ignore-vuln", "continue-on-error"):
            self.assertNotIn(forbidden, audit_job)


if __name__ == "__main__":
    unittest.main()
