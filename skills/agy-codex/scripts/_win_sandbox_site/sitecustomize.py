"""Preserve inherited sandbox ACLs for Python scratch directories on Windows."""
from importlib.machinery import PathFinder
from importlib.util import module_from_spec
import os
import sys


def _resolved(path):
    return os.path.normcase(os.path.realpath(os.fsdecode(path)))


def _mkdir_with_inherited_acl(original, temp):
    root = _resolved(temp)

    class Mkdir:
        def __call__(self, path, mode=0o777, *, dir_fd=None):
            if mode == 0o700 and dir_fd is None:
                try:
                    target = _resolved(path)
                    if target != root and os.path.commonpath((root, target)) == root:
                        mode = 0o777
                except (OSError, TypeError, ValueError):
                    pass  # Let native mkdir handle unresolvable or invalid paths.
            return original(path, mode, dir_fd=dir_fd)

    return Mkdir()


def _chain_sitecustomize():
    here = _resolved(os.path.dirname(__file__))
    downstream = [entry for entry in sys.path if isinstance(entry, str) and _resolved(entry or ".") != here]
    spec = PathFinder.find_spec(__name__, downstream)
    if spec is not None and spec.loader is not None:
        module = module_from_spec(spec)
        sys.modules[__name__] = module
        spec.loader.exec_module(module)


if __name__ == "sitecustomize":
    temp = os.environ.get("AGY_CODEX_SANDBOX_TEMP")
    if os.name == "nt" and temp and os.environ.get("AGY_CODEX_DISABLE_TEMP_ACL_SHIM") != "1":
        os.mkdir = _mkdir_with_inherited_acl(os.mkdir, temp)
    _chain_sitecustomize()
