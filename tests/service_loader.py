"""Load a service's main.py under a unique module name.

Every service entrypoint is called main.py (so `uvicorn main:app --app-dir services/<x>` works), which
makes `import main` ambiguous inside one pytest process. Tests load services through this helper instead.
Each service dir is put on sys.path while loading so sibling imports (e.g. iam_routes) resolve.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parent.parent
_cache: dict[str, ModuleType] = {}


def load_service(name: str) -> ModuleType:
    """name: gateway | control-plane | trace-worker | refund-agent"""
    if name in _cache:
        return _cache[name]
    svc_dir = ROOT / "services" / name
    mod_name = "svc_" + name.replace("-", "_")
    spec = importlib.util.spec_from_file_location(mod_name, svc_dir / "main.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    sys.path.insert(0, str(svc_dir))
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(str(svc_dir))
    _cache[name] = mod
    return mod
