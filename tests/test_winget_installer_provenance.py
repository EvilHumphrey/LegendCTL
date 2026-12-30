"""Contract checks for winget-publish.yml attestation and manifest hash verification."""

from __future__ import annotations

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "winget-publish.yml"


class WingetInstallerProvenanceTests(unittest.TestCase):
    def test_workflow_attests_installer_and_compares_manifest_hash_before_submit(self) -> None:
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("GitHub CLI 2.102.0 or newer is required", workflow)
        self.assertIn("gh attestation verify", workflow)
        self.assertIn("--repo $env:GITHUB_REPOSITORY", workflow)
        self.assertIn('--signer-workflow "$env:GITHUB_REPOSITORY/.github/workflows/release-build.yml"', workflow)
        self.assertIn('--source-ref "refs/tags/$tag"', workflow)
        self.assertIn('"INSTALLER_SHA256=$localHash"', workflow)
        self.assertGreaterEqual(workflow.count("InstallerSha256"), 4)
        self.assertGreaterEqual(workflow.count("$env:INSTALLER_SHA256"), 2)
        self.assertGreaterEqual(workflow.count("$env:INSTALLER_URL"), 2)
        self.assertLess(workflow.rindex("$env:INSTALLER_SHA256"), workflow.index("& .\\wingetcreate.exe submit"))

    def test_one_line_commands_are_valid_yaml(self) -> None:
        # An unquoted value can't contain ": ". GitHub then rejects the whole workflow.
        for path in sorted(WORKFLOW.parent.glob("*.yml")):
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                command = re.match(r"\s*(?:- )?run: ([^|>'\"].*)", line)
                if command:
                    self.assertNotIn(": ", command[1], f"{path.name}:{number}")


if __name__ == "__main__":
    unittest.main()
