from __future__ import annotations

import json
import plistlib
import unittest

from tests.test_codex_plugin_install import CodexPluginInstallFixture


class SchedulerPythonInstallTests(CodexPluginInstallFixture, unittest.TestCase):
    def test_installer_binds_all_scheduler_consumers_to_runtime_python(self):
        result = self.run_installer()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 'generation_verified')
        launcher = json.loads((self.kb_home / 'bin/.sulde-launchers.json').read_text(encoding='utf-8'))
        declaration = plistlib.loads((self.root / 'Library/LaunchAgents/com.sulde.hook-observer.plist').read_bytes())
        arguments = declaration['ProgramArguments']
        self.assertEqual(arguments[0], launcher['interpreter'])
        self.assertEqual(arguments[arguments.index('--python') + 1], launcher['interpreter'])
        self.assertEqual(arguments[arguments.index('--result-file') + 3], launcher['interpreter'])


if __name__ == '__main__':
    unittest.main()
