"""Isolated HTTP/Chromium list benchmark; never opens the user's data directory.

python tests/benchmark_task_pagination.py --output /tmp/pagination-before.json
Use --endpoint /api/tasks/page for the paginated implementation.
"""
import argparse
import gc
import json
import socket
import statistics
import sys
import tempfile
import threading
import time
import tracemalloc
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
import uvicorn
from playwright.sync_api import sync_playwright

from app.config import Settings
from app.main import create_app


def seed(db, count):
    """Deterministic completed tasks with realistic detail-only text and one turn each."""
    with db._lock, db._conn:
        db._conn.executemany(
            "INSERT INTO tasks (id,name,repository,worktree,branch,base_ref,base_sha,prompt,status,"
            "created_at,model,task_outcome,completion_checks,last_prompt,semantic_result) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ((f"task-{i:05d}", f"Task {i:05d}", f"/fixture/repo-{i % 5}", f"/fixture/wt/{i}",
              f"task/{i}", "main", "abc", "prompt " * 600, "completed", "2026-01-01T00:00:00Z",
              "gpt-test", "success", json.dumps([{"output": "check " * 400}]),
              "follow-up " * 200, '{"status":"SUCCESS","reason":"done"}') for i in range(count)))
        db._conn.executemany(
            "INSERT INTO turns (task_id,turn,session,thread_id,created_at,input_tokens,cached_input_tokens,"
            "output_tokens,total_json,kind,model) VALUES (?,1,1,?,'2026-01-01',1000,800,100,'{}','turn','gpt-test')",
            ((f"task-{i:05d}", f"thread-{i}") for i in range(count)))


def measure(count, endpoint, repeats, browser):
    with tempfile.TemporaryDirectory(prefix="pagination-benchmark-") as temp:
        settings = Settings(home=Path(temp), backend="exec")
        app = create_app(settings)
        db = app.state.manager.db
        seed(db, count)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        while not server.started:
            time.sleep(.01)
        try:
            times, peaks = [], []
            with httpx.Client(base_url=url, timeout=120) as client:
                for _ in range(repeats):
                    gc.collect()
                    tracemalloc.start()
                    start = time.perf_counter()
                    response = client.get(endpoint)
                    response.raise_for_status()
                    times.append((time.perf_counter() - start) * 1000)
                    peaks.append(tracemalloc.get_traced_memory()[1])
                    tracemalloc.stop()
                size = len(response.content)
                returned = len(response.json()["tasks"])
            render, heap, nodes = [], [], []
            for _ in range(repeats):
                context = browser.new_context()
                page = context.new_page()
                # Measure task-list work only; auxiliary account/settings requests and periodic polling are excluded.
                page.add_init_script("window.setInterval = () => 0")
                page.route("**/api/**", lambda route: route.continue_()
                           if route.request.url.split("?")[0] in (url + "/api/tasks", url + "/api/tasks/page")
                           else route.abort())
                page.goto(url, wait_until="domcontentloaded", timeout=120000)
                page.wait_for_function("document.querySelectorAll('#tasks-body tr[data-id]').length > 0", timeout=120000)
                render.append(page.evaluate("""() => new Promise(resolve => requestAnimationFrame(() =>
                    requestAnimationFrame(() => resolve(performance.now()))))"""))
                session = context.new_cdp_session(page)
                session.send("HeapProfiler.collectGarbage")
                heap.append(session.send("Runtime.getHeapUsage")["usedSize"])
                nodes.append(page.locator("*").count())
                context.close()
            return dict(tasks=count, returned=returned, api_ms=round(statistics.median(times), 2),
                        response_bytes=size, python_peak_bytes=int(statistics.median(peaks)),
                        initial_render_ms=round(statistics.median(render), 2),
                        browser_heap_bytes=int(statistics.median(heap)), dom_nodes=int(statistics.median(nodes)))
        finally:
            server.should_exit = True
            thread.join(15)
            sock.close()
            db.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True)
    parser.add_argument("--endpoint", default="/api/tasks")
    parser.add_argument("--sizes", type=int, nargs="+", default=[100, 1000, 10000])
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    results = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            for count in args.sizes:
                result = measure(count, args.endpoint, args.repeats, browser)
                results.append(result)
                print(json.dumps(result), flush=True)
        finally:
            browser.close()
    Path(args.output).write_text(json.dumps(dict(endpoint=args.endpoint, repeats=args.repeats, results=results), indent=2) + "\n")


if __name__ == "__main__":
    main()
