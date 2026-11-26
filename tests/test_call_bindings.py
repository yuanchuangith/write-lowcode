"""Child action arguments follow native declarations, not JSON insertion order."""
from pathlib import Path
import subprocess
import unittest


class CallBindingTests(unittest.TestCase):
    def test_call_bindings(self):
        script = Path(__file__).with_name('call_bindings.test.cjs')
        result = subprocess.run(['node', '--test', str(script)], capture_output=True,
                                encoding='utf-8', timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
