# Bounded stream resume — Task 8 acceptance

Tested CLB `1acd236bc01edf11677e132a80cee4613963b438` and plugin `1ef333688efa789599504d5828ef50d9a4a65c1f`. Final whole-branch spec and quality review issues were resolved in Fix 1 and Fix 2; the final scoped re-reviews found zero outstanding Critical or Important findings. This is isolated-worktree acceptance, not a deployment, merge, or green-static-gate claim. `streamResumeRetries` remains **0**.

| Gate | Evidence |
|---|---|
| Plugin (unchanged tested pin) | 33 unit, 65 stock in-place (including trusted adapter), 41 stock stream-resume, no skips |
| Final CLB + archived stock | [65 passed, no skips](<../../../.pytest-task8/final-head/joint/real-joint-60.log#L270>), exit 0 |
| Final CLB plan | [350 passed, no skips](<../../../.pytest-task8/final-head/regression-head/regression.log#L552>), exit 0; all five opt-in legacy stock variants ran; six warnings |
| Exact zero-event baseline `25cb8c89` | [304 passed, no skips](<../../../.pytest-task8/r1/regression-baseline/regression.log#L395>), exit 0 |
| OpenSpec and static | Strict active change and all 67 capability specs passed; Ruff lint and cancellation passed |

The final joint suite proves real stock post-assembly complete-tool followed by exact typed failure in one contiguous failed attempt, one POST/one physical send, no replacement or tool effects; true partial/no-done can replace once. Success and exhaustion observed [1,1,2] physical sends, a fresh replacement socket, explicit replacement retries=0, no fourth send or SSE splicing. Both raw-source modes remain one POST/no bridge send. Quota uses the existing selector/rebind; proven full-pool exhaustion retains its error and reset. The earlier exhausted ASGI end callback failure did not recur and is not classified baseline-only.

Static comparison: format 6 to 3 outstanding files; ty 60 diagnostics on each pin, changed locations only; timing 10 on each pin, one line-number shift; settings T4 97/96 on both. Architecture still fails the same five bounds; three worsen versus baseline: service 2603 to 2605 (limit 2600), load balancer 3086 to 3098 (limit 3021), select_account 552 to 564 (limit 527). Neither those counts nor overall static results are green. The final plan warnings include test teardown event-loop warnings.

Detailed [verification](<bounded-stream-resume/task-8-report.md>), [final fix evidence](<bounded-stream-resume/task-8-fix2-report.md>), [spec re-review](<bounded-stream-resume/task-8-fix2-spec-review.md>) and [quality re-review](<bounded-stream-resume/task-8-fix2-quality-review.md>). No production data or active configuration was touched; no deploy, push, merge, restart or archive.
