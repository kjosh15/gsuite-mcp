"""Every third-party module the server imports must be a declared dependency.

The Docker image runs `pip install .`, so only [project].dependencies (and
what they pull in) exist in production. A module that is only present in the
dev environment passes every local test and then fails live — this happened
with httpx in oauth_server.GoogleSignIn (2026-11-14, a 500 on the Google
sign-in callback).
"""

import ast
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "gsuite_mcp"

# import name -> distribution name, where they differ
DIST_FOR_MODULE = {
    "googleapiclient": "google-api-python-client",
    "google": "google-auth",
    "google_auth_oauthlib": "google-auth-oauthlib",
    "jwt": "pyjwt",
}
# Provided by fastmcp, which is the framework this server is built on.
VIA_FASTMCP = {"starlette", "mcp", "pydantic"}


def _imported_top_level_modules() -> set[str]:
    modules: set[str] = set()
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules.add(node.module.split(".")[0])
    return modules


def _declared_distributions() -> set[str]:
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    names = set()
    for dep in deps:
        name = dep
        for sep in "<>=!~[; ":
            name = name.split(sep)[0]
        names.add(name.lower().replace("_", "-"))
    return names


def test_every_third_party_import_is_declared():
    third_party = {
        m
        for m in _imported_top_level_modules()
        if m not in sys.stdlib_module_names and m != "gsuite_mcp" and m not in VIA_FASTMCP
    }
    declared = _declared_distributions()
    missing = sorted(
        m for m in third_party if DIST_FOR_MODULE.get(m, m).lower().replace("_", "-") not in declared
    )
    assert not missing, f"imported but not in [project].dependencies: {missing}"
