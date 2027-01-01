"""Each module of the package imports first, alone.

In ``python -I`` children that put ``scripts/`` first, as a hook or a detached
worker starts: one child for every module, which drops the whole package before
each import, and a process of its own for each module a process starts at.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from typing import List

from helpers import SCRIPTS_DIR, CliCase, scripts_bootstrap

PACKAGE = "orchestra"

#: Where the worker, the hook script and the entry start.
STARTED_AT = ("orchestra.worker", "orchestra.reply_language", "orchestra.commands")

#: Imports each module named on stdin with nothing of the package loaded, and
#: prints, by module, what it raised or wrote to stderr.
IMPORT_EACH = """
import contextlib, functools, importlib, io, json, traceback
from importlib.machinery import SourceFileLoader

# Each module runs again for every import, but is read from disk once.
SourceFileLoader.get_code = functools.cache(SourceFileLoader.get_code)
said = {}
for name in json.load(sys.stdin):
    for loaded in [m for m in sys.modules if m.partition(".")[0] == "orchestra"]:
        del sys.modules[loaded]
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        try:
            importlib.import_module(name)
        except BaseException:
            traceback.print_exc()
    said[name] = err.getvalue()
print(json.dumps(said))
"""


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
    def child(self, code: str, given: str = "") -> str:
        """What ``code`` printed in a child of its own, which succeeded and wrote nothing to stderr."""
        result = subprocess.run(
            [sys.executable, "-I", "-c", scripts_bootstrap() + code],
            input=given,
            capture_output=True,
            text=True,
            env={**os.environ, "DEV_ORCHESTRA2_NO_USER_PROVIDERS": "1"},
            timeout=300,
        )
        if result.returncode != 0 or result.stderr:
            self.fail("exit %d: %s" % (result.returncode, result.stderr))
        return result.stdout

    def test_each_module(self):
        modules = package_modules()
        said = json.loads(self.child(IMPORT_EACH, json.dumps(modules)))
        self.assertEqual(list(said), modules)
        for module in modules:
            with self.subTest(module=module):
                if said[module]:
                    self.fail(said[module])

    def test_what_a_process_starts_at(self):
        for module in STARTED_AT:
            with self.subTest(module=module):
                self.child("import %s\n" % module)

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


if __name__ == "__main__":
    unittest.main()
