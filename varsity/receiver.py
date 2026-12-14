"""receiver entrypoint shell (Phase 2 wave 1; wave 2 fills the logic).

Run as `python -m varsity.receiver` — the bicep template sets this
argv explicitly for receiver/task; the sandbox job template
defaults to `false` and wave-2 pipeline code supplies the real
per-execution command. See varsity/entrypoints.py for the
configuration contract and stub behavior.
"""

from varsity.entrypoints import receiver_main

if __name__ == "__main__":
    raise SystemExit(receiver_main())
