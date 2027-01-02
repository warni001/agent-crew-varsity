# Slice-0 stall classification

This slice-0 classification is the measurement phase's rubric.

| Cause | Instances | Fix |
| --- | --- | --- |
| Model-output format | #293 run 1: the reviewer's prose carried no Verdict line, and the ship gate held the run. | Typed verdict, #295 / PR #296. |
| Fence-modeling gaps | #317 and #318 runs: the sandbox fence could not model a command form (`env -S` split strings) and refused what it could not model. | PR #320 — provable-worst-case judging; malformed strings refuse. |
| State machine vs GitHub | #302: ship armed auto-merge only after approval, so already-CLEAN PRs never armed (#301 stranded). Also #293 run 2: the builder's in-session main merge counted as out-of-scope edits. | PR #306 resequenced ship. For #293 run 2, #297 / PR #298 moved `sync_base` before the builder session. |
| Provider transport | #293 run 3: NIM transport died at the reviewer call; the all-roles streaming reversal, PR #292, after pydantic-ai's retry proved unable to recover a post-delta stream error. | Roles moved to Foundry Luna Dec 31; NIM-caused stalls are attributed to NIM, not investigated as machinery. |
| Composition waste (measured, not a stall) | #321 trace: two command paths in the builder, the harness shell polling an output log around a 3-minute test gate. | #324 / PR #327 — one shell, the streamed run. |
