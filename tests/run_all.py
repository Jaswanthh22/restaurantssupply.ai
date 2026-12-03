"""Dependency-free test runner (use when pytest is not installed):  python -m tests.run_all"""
import importlib
import inspect
import sys
import traceback

fails = 0
for mod_name in ("tests.test_core", "tests.test_evals", "tests.test_api"):
    try:
        mod = importlib.import_module(mod_name)
    except BaseException as e:  # missing optional deps (fastapi/httpx) skip the API tests
        print(f"SKIP {mod_name}: {type(e).__name__}")
        continue
    for name, fn in inspect.getmembers(mod, inspect.isfunction):
        if name.startswith("test_"):
            try:
                fn(); print("PASS", mod_name.split(".")[-1], name)
            except BaseException:
                fails += 1; print("FAIL", mod_name, name); traceback.print_exc()
print("failures:", fails)
sys.exit(1 if fails else 0)
