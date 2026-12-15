"""receiver entrypoint.

Run as `python -m varsity.receiver` — the bicep template sets this
argv explicitly for receiver/task; the sandbox job template
defaults to `false` and the pipeline supplies the real
per-execution command at start. See varsity/entrypoints.py for the
configuration contract.
"""

from varsity.entrypoints import receiver_main

if __name__ == "__main__":
    raise SystemExit(receiver_main())
