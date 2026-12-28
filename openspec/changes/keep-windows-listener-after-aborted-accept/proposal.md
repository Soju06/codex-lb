## Why

On Windows the server can stop accepting connections while the process and its
open connections keep working. When a client resets its connection before the
proactor loop has accepted it, `AcceptEx` fails with Win32 error 64
(`ERROR_NETNAME_DELETED`), and CPython closes the listening socket on any accept
error (python/cpython#93821). A busy event loop widens the window. The process
does not exit, so nothing restarts it. CPython fixed this on 3.14 and later;
3.13, which codex-lb supports, keeps the bug.

## What Changes

- Start the next accept when an accept fails with Win32 error 64.
- Log one warning for each such client.
- Leave every other accept error to CPython's handling.

## Impact

Windows only. It adds no setting, dependency, schema change, dashboard surface,
or required setup step.
