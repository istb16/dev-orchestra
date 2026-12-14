"""Each module of the package imports first, alone, with the 1.x package blocked (N2).

One test per module, each in a fresh ``python -I`` child that installs the
blocker and puts ``scripts/`` first, as a hook or a detached worker starts.
The same child is the control: a fake ``orchestrator`` package on its path
must not import, so a pass is never the blocker missing.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

import import_closure as ic
from helpers import blocker_bootstrap

#: Run in the child after the bootstrap: the control, then the module.
_CHILD = """\
sys.path.insert(0, %(fake)r)
try:
    import orchestrator
except ModuleNotFoundError:
    pass
else:
    raise SystemExit("the fake orchestrator package was imported from " + orchestrator.__file__)
import importlib
importlib.import_module(%(module)r)
leaked = sorted(name for name in sys.modules if name.split(".")[0] == "orchestrator")
if leaked:
    raise SystemExit("imported %%s" %% leaked)
"""


def kept_modules():
    """Dotted names of the modules PR 1 keeps: the closure, the carried facade, the added ones."""
    modules = ic.module_files(ic.PACKAGE_DIR)
    reached, _ = ic.closure(ic.SEEDS, modules)
    names = set(reached) | set(ic.CARRIED) | set(ic.ADDED)
    found = []
    for name in sorted(names):
        dotted = name[: -len(".__init__")] if name.endswith(".__init__") else name
        found.append(ic.PACKAGE_NAME if dotted == "__init__" else "%s.%s" % (ic.PACKAGE_NAME, dotted))
    return found


class TestEachModuleImportsAlone(unittest.TestCase):
    fake: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.fake = tempfile.mkdtemp(prefix="fake-orchestrator-")
        os.makedirs(os.path.join(cls.fake, "orchestrator"))
        with open(os.path.join(cls.fake, "orchestrator", "__init__.py"), "w", encoding="utf-8") as handle:
            handle.write("IMPORTED = True\n")

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.fake, ignore_errors=True)

    def import_alone(self, module: str) -> None:
        code = blocker_bootstrap() + _CHILD % {"fake": self.fake, "module": module}
        env = {**os.environ, "DEV_ORCHESTRA2_NO_USER_PROVIDERS": "1"}
        result = subprocess.run(
            [sys.executable, "-I", "-c", code], capture_output=True, text=True, env=env, timeout=120
        )
        self.assertEqual(result.returncode, 0, "%s: %s" % (module, result.stderr))
        self.assertEqual(result.stderr, "", module)

    def test_the_list_is_the_package(self):
        self.assertIn("orchestra", kept_modules())
        self.assertIn("orchestra.providers", kept_modules())
        self.assertIn("orchestra.worker", kept_modules())
        self.assertIn("orchestra.roles", kept_modules())
        self.assertIn("orchestra.push_guard", kept_modules())
        self.assertIn("orchestra.config_v2", kept_modules())
        # T2 PR 1: the two ported modules and the stage core.
        for name in (
            "review_tests",
            "review_loop",
            "home_state",
            "cast",
            "pipeline",
            "stage_context",
            "stage_gate",
            "stage_runner",
            "prompts",
            "round_state",
            # and its commands: the host, the parser, the design stages, status, the stage worker
            "host",
            "commands",
            "stages_design",
            "status",
            "stage_worker",
        ):
            self.assertIn("orchestra." + name, kept_modules())

    def test_the_read_only_commands_load_no_stage_module(self):
        """F11: ``status`` and ``jobs`` take their context from ``stage_context``, not a stage module."""
        code = blocker_bootstrap() + (
            "import importlib, sys\n"
            "for name in ('orchestra.status', 'orchestra.stage_context', 'orchestra.commands'):\n"
            "    importlib.import_module(name)\n"
            "loaded = sorted(n for n in sys.modules if n == 'orchestra.stages_design')\n"
            "if loaded:\n"
            "    raise SystemExit('loaded %s' % loaded)\n"
        )
        env = {**os.environ, "DEV_ORCHESTRA2_NO_USER_PROVIDERS": "1"}
        result = subprocess.run(
            [sys.executable, "-I", "-c", code], capture_output=True, text=True, env=env, timeout=120
        )
        self.assertEqual(result.returncode, 0, result.stderr)


def _add_tests() -> None:
    for module in kept_modules():

        def test(self, module=module):
            self.import_alone(module)

        name = "test_import_" + module.replace(".", "_")
        test.__name__ = name
        test.__doc__ = "%s imports first, alone, with orchestrator blocked." % module
        setattr(TestEachModuleImportsAlone, name, test)


_add_tests()


if __name__ == "__main__":
    unittest.main()
