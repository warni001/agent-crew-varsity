"""task app entrypoint (scale-to-zero).

Run as `python -m varsity.task_app` — the bicep template sets this
argv explicitly for the task Container App. Healthz/wake server plus
admission queue consumer; see varsity/entrypoints.py for the
configuration contract and varsity/task_queue.py for the design.
"""

from varsity.entrypoints import task_app_main

if __name__ == "__main__":
    raise SystemExit(task_app_main())
