"""Architecture tests: an AST scan of imports, no extra dependency."""

import ast
from pathlib import Path

SOURCE_ROOT = Path(__file__).parent.parent / "src"
ACTIONS_PREFIX = "waypost/actions/"
RESTRICTED_MODULES = {"subprocess", "neonize"}
ALLOWED_RESTRICTED_DIRS = ("waypost/services/", "waypost/whatsapp/")


def _imports(path: Path) -> list[str]:
  """Every imported module name in a file (`from a.b import c` yields `a.b`)."""
  names: list[str] = []
  for node in ast.walk(ast.parse(path.read_text())):
    if isinstance(node, ast.Import):
      names.extend(alias.name for alias in node.names)
    elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
      names.append(node.module)
  return names


def _relative(path: Path) -> str:
  return path.relative_to(SOURCE_ROOT).as_posix()


def _all_source_files() -> list[Path]:
  return sorted(
    path
    for path in (SOURCE_ROOT / "waypost").rglob("*.py")
    if not path.name.startswith(".") and path.is_file()
  )


def _core_files() -> list[Path]:
  return [path for path in _all_source_files() if not _relative(path).startswith(ACTIONS_PREFIX)]


def _action_files() -> list[Path]:
  return [path for path in _all_source_files() if _relative(path).startswith(ACTIONS_PREFIX)]


def test_core_does_not_import_actions_except_build_registry():
  for path in _core_files():
    if _relative(path) == "waypost/app.py":
      continue  # build_registry() is the one sanctioned import
    offenders = [
      name
      for name in _imports(path)
      if name == "waypost.actions" or name.startswith("waypost.actions.")
    ]
    assert not offenders, f"{_relative(path)} imports {offenders}"


PUBLIC_API_MODULES = {"waypost.api", "waypost.parsing"}


def test_actions_import_only_the_public_api():
  for path in _action_files():
    for name in _imports(path):
      if name == "waypost" or name.startswith("waypost."):
        if name == "waypost.actions" or name.startswith("waypost.actions."):
          continue
        assert name in PUBLIC_API_MODULES, f"{_relative(path)} imports {name}"


def test_actions_do_not_import_each_other():
  actions_root = SOURCE_ROOT / "waypost" / "actions"
  for path in _action_files():
    parts = path.relative_to(actions_root).parts
    if len(parts) < 2:
      continue  # package-level files (waypost/actions/__init__.py) may import all actions
    own_action = parts[0]
    for name in _imports(path):
      segments = name.split(".")
      if len(segments) >= 3 and segments[0] == "waypost" and segments[1] == "actions":
        assert segments[2] == own_action, f"{_relative(path)} imports {name}"


def test_process_and_neonize_imports_stay_in_services_and_whatsapp():
  for path in _all_source_files():
    if _relative(path).startswith(ALLOWED_RESTRICTED_DIRS):
      continue
    offenders = [name for name in _imports(path) if name.split(".")[0] in RESTRICTED_MODULES]
    assert not offenders, f"{_relative(path)} imports {offenders}"
