"""Windows: start the logging git shim wherever a Python process starts a bare ``git``.

``CreateProcess`` finds only ``git.exe`` on ``PATH``, so the shim -- a Python
script -- cannot be put first there. ``helpers.git_shim`` adds this
directory to ``PYTHONPATH`` after the CLI guard's, which loads this module
as the next ``sitecustomize`` in every Python process the test starts (the
stage workers, the units, the fake writer's CLI). From then on
``subprocess.Popen(["git", ...])`` starts ``[sys.executable, SHIM, ...]``.

Only a bare ``git`` (or ``git.exe``) is rewritten: the shim runs the real git
by its absolute path, which is left alone, so it never starts itself. Nothing
is done unless ``$DEV_ORCHESTRA_TEST_GIT_SHIM`` names the shim.
"""

import os
import subprocess
import sys

SHIM_ENV = "DEV_ORCHESTRA_TEST_GIT_SHIM"


def rewritten(args, shim):
    """``args`` with a bare git replaced by the shim, or None when there is nothing to replace."""
    if isinstance(args, (str, bytes, os.PathLike)):
        return None
    words = list(args)
    if not words or not isinstance(words[0], str) or words[0].lower() not in ("git", "git.exe"):
        return None
    return [sys.executable, shim, *words[1:]]


def install(shim):
    """Wrap ``Popen.__init__``; the original, which :func:`uninstall` puts back."""
    original = subprocess.Popen.__init__

    def init(self, args, *rest, **kwargs):
        found = rewritten(args, shim)
        original(self, found if found is not None else args, *rest, **kwargs)

    init.dev_orchestra_git_shim = original
    subprocess.Popen.__init__ = init
    return original


def uninstall(original):
    subprocess.Popen.__init__ = original


if os.environ.get(SHIM_ENV) and not hasattr(subprocess.Popen.__init__, "dev_orchestra_git_shim"):
    install(os.environ[SHIM_ENV])
