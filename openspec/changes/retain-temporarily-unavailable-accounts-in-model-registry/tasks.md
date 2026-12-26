## Tasks

- [x] Retain `RATE_LIMITED` and `QUOTA_EXCEEDED` accounts in `ModelRefreshScheduler` catalog retention without fetching upstream using those accounts.
- [x] Avoid clearing the model registry when remaining accounts are only temporarily rate/quota limited.
- [x] Add unit tests covering `RATE_LIMITED`, `QUOTA_EXCEEDED`, all-limited non-clear, and pruning of `PAUSED`/`DEACTIVATED`/`REAUTH_REQUIRED`.
- [x] Validate OpenSpec, Ruff, and focused pytest suites.
