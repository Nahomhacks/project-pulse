from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "Node.js is required for frontend contract checks")
class FrontendContractTests(unittest.TestCase):
    def test_real_frontend_helpers_against_composed_state(self) -> None:
        script = Path(__file__).with_name("frontend_contract.mjs")
        completed = subprocess.run(
            [shutil.which("node") or "node", str(script)],
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(
            completed.returncode,
            0,
            msg=f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}",
        )
        self.assertIn("frontend contract checks passed", completed.stdout)


if __name__ == "__main__":
    unittest.main()
