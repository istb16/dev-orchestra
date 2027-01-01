"""Each module of the package imports first, alone.

One test per module, each in a fresh ``python -I`` child that puts
``scripts/`` first, as a hook or a detached worker starts.
"""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from typing import List

from helpers import SCRIPTS_DIR, CliCase, scripts_bootstrap

PACKAGE = "orchestra"


def package_modules() -> List[str]:
    """The dotted name of every module of the package, the packages themselves included."""
    found = []
    for directory, dirs, files in os.walk(os.path.join(SCRIPTS_DIR, PACKAGE)):
        dirs[:] = sorted(d for d in dirs if d != "__pycache__")
        parts = os.path.relpath(directory, SCRIPTS_DIR).split(os.sep)
        for name in sorted(files):
            if name == "__init__.py":
                found.append(".".join(parts))
            elif name.endswith(".py"):
                found.append(".".join([*parts, name[: -len(".py")]]))
    return found


class TestEachModuleImportsAlone(unittest.TestCase):
    def import_alone(self, module: str) -> None:
        code = scripts_bootstrap() + "import importlib\nimportlib.import_module(%r)\n" % module
        env = {**os.environ, "DEV_ORCHESTRA2_NO_USER_PROVIDERS": "1"}
        result = subprocess.run(
            [sys.executable, "-I", "-c", code], capture_output=True, text=True, env=env, timeout=120
        )
        self.assertEqual(result.returncode, 0, "%s: %s" % (module, result.stderr))
        self.assertEqual(result.stderr, "", module)

    def test_the_list_holds_the_package_and_its_subpackage(self):
        for name in ("orchestra", "orchestra.providers", "orchestra.providers.base", "orchestra.worker"):
            self.assertIn(name, package_modules())


class TestTheReadOnlyCommands(CliCase):
    def test_the_read_only_commands_load_no_stage_module(self):
        """``status`` and ``jobs list`` run through ``commands.main`` without loading a stage module."""
        self.start()  # in this process: the child only reads the started workflow
        code = scripts_bootstrap() + (
            "from orchestra import commands\n"
            "for argv in (['status'], ['jobs', 'list']):\n"
            "    code = commands.main(argv)\n"
            "    if code != 0:\n"
            "        raise SystemExit('%s exited %s' % (argv, code))\n"
            "    if 'orchestra.stages_design' in sys.modules:\n"
            "        raise SystemExit('%s loaded orchestra.stages_design' % argv)\n"
            "# The control: a stage command does load it, so the check above can fail.\n"
            "commands.main(['design', 'review'])\n"
            "if 'orchestra.stages_design' not in sys.modules:\n"
            "    raise SystemExit('the control did not load orchestra.stages_design')\n"
        )
        env = {**os.environ, "DEV_ORCHESTRA2_NO_USER_PROVIDERS": "1"}
        result = subprocess.run(
            [sys.executable, "-I", "-c", code],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
            cwd=self.project,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


def _add_tests() -> None:
    for module in package_modules():

        def test(self, module=module):
            self.import_alone(module)

        name = "test_import_" + module.replace(".", "_")
        test.__name__ = name
        test.__doc__ = "%s imports first, alone." % module
        setattr(TestEachModuleImportsAlone, name, test)


_add_tests()


if __name__ == "__main__":
    unittest.main()
