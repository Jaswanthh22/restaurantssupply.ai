import asyncio
import os

os.environ.setdefault("PROVIDER_MODE", "mock")

from app.evals.runner import run_all


def test_all_ten_mandatory_evaluation_tasks_pass():
    r = asyncio.run(run_all())
    failed = [(t["id"], t["name"], t["error"], [c["name"] for c in t["cases"] if not c["passed"]])
              for t in r["tasks"] if not t["passed"]]
    assert r["summary"] == {"passed": 10, "total": 10}, failed
