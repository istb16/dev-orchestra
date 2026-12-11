# dev-orchestra hook relay (relay-version: 1). Written by `dev-orchestra hooks install`
# and refreshed by dev-orchestra itself: edits are overwritten. Runs the reply-language
# hook of the plugin checkout named in plugin.json beside it; prints nothing and exits 0
# when anything is missing or fails.
import json, os, runpy, sys


def trusted(path):
    # A file another user owns or can write could be swapped for their code.
    if not hasattr(os, "getuid"):
        return True
    info = os.stat(path)
    if info.st_uid not in (os.getuid(), 0) or info.st_mode & 0o002:
        return False
    return not info.st_mode & 0o020 or info.st_gid == os.getgid()


def main():
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, "plugin.json"), encoding="utf-8") as handle:
            record = json.load(handle)
        root = record["plugin_root"]
        scripts = os.path.join(root, "scripts")
        script = os.path.join(scripts, "hooks", "reply_language.py")
        if not os.path.isfile(script):
            return
        package = os.path.join(scripts, "orchestrator")
        for path in (root, scripts, os.path.dirname(script), script, package):
            if os.path.exists(path) and not trusted(path):
                return
        os.environ["DEV_ORCHESTRA_HOME"] = record["home"]
        os.environ["DEV_ORCHESTRA_CONFIG"] = record["config"]
        sys.argv = [script] + sys.argv[1:2]
        runpy.run_path(script, run_name="__main__")
    except BaseException:
        pass


main()
sys.exit(0)
