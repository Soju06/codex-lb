from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.codex_sessions_retag import RetagProgress, RetagResult, default_codex_home, retag_codex_sessions
from app.core.ingress_limits import MAX_DECOMPRESSED_RESPONSES_BODY_BYTES

if TYPE_CHECKING:
    from app.core.runtime_logging import LogConfig


class _CliHelpFormatter(argparse.HelpFormatter):
    def __init__(self, prog: str) -> None:
        super().__init__(prog, max_help_position=36, width=120)


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the codex-lb API server.",
        formatter_class=_CliHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="command")

    codex_sessions = subparsers.add_parser(
        "codex-sessions",
        help="Manage local Codex session metadata.",
        formatter_class=_CliHelpFormatter,
    )
    codex_sessions_subparsers = codex_sessions.add_subparsers(dest="codex_sessions_command")
    retag = codex_sessions_subparsers.add_parser(
        "retag",
        help="Re-tag Codex threads between the openai and codex-lb model providers.",
        formatter_class=_CliHelpFormatter,
    )
    retag.add_argument(
        "--from", dest="source_provider", metavar="PROVIDER", required=True, help="Provider tag to replace."
    )
    retag.add_argument("--to", dest="target_provider", metavar="PROVIDER", required=True, help="Provider tag to write.")
    retag.add_argument(
        "--codex-home",
        type=Path,
        metavar="PATH",
        default=None,
        help="Codex data directory. Defaults to CODEX_HOME, /codex-home in Docker, or ~/.codex.",
    )
    retag.add_argument("--progress-json", action="store_true", help="Emit JSONL phase progress on stderr.")
    retag.add_argument("--dry-run", action="store_true", help="Show what would change without writing files.")
    retag.add_argument(
        "--yes",
        action="store_true",
        help="Confirm that Codex/Codex CLI is closed and allow a non-interactive write.",
    )

    admin = subparsers.add_parser(
        "admin",
        help="Host recovery commands that act on the database directly (see docs/sso.md).",
        formatter_class=_CliHelpFormatter,
    )
    admin_subparsers = admin.add_subparsers(dest="admin_command")
    reset_password = admin_subparsers.add_parser(
        "reset-password",
        help="Set a new password for one account. The password is prompted for, never taken from the arguments.",
        formatter_class=_CliHelpFormatter,
    )
    reset_password.add_argument("username", help="Account whose password to reset.")
    reset_password.add_argument(
        "--clear-two-factor",
        action="store_true",
        help="Also remove the account's two-factor secret. Use when the authenticator is lost too.",
    )
    local_login = admin_subparsers.add_parser(
        "local-login",
        help="Re-open local password sign-in.",
        formatter_class=_CliHelpFormatter,
    )
    local_login_subparsers = local_login.add_subparsers(dest="admin_local_login_command")
    local_login_subparsers.add_parser(
        "enable",
        help="Set the local sign-in policy back to enabled.",
        formatter_class=_CliHelpFormatter,
    )
    disable_provider = admin_subparsers.add_parser(
        "disable-provider",
        help="Turn one company sign-in provider off.",
        formatter_class=_CliHelpFormatter,
    )
    disable_provider.add_argument(
        "provider_id",
        metavar="ID",
        help="Provider row id. Run with an unknown id to list the providers in the database.",
    )
    reset_login_policy = admin_subparsers.add_parser(
        "reset-login-policy",
        help="Re-open local sign-in and disable every company sign-in provider.",
        formatter_class=_CliHelpFormatter,
    )
    reset_login_policy.add_argument(
        "--yes",
        action="store_true",
        help="Confirm the reset and allow a non-interactive run.",
    )
    from app.codex_session_metadata_cli import add_metadata_commands

    add_metadata_commands(codex_sessions_subparsers)

    parser.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"))
    parser.add_argument("--port", default=os.getenv("PORT", "2455"))
    parser.add_argument("--ssl-certfile", default=os.getenv("SSL_CERTFILE"))
    parser.add_argument("--ssl-keyfile", default=os.getenv("SSL_KEYFILE"))
    parser.add_argument(
        "--timeout-keep-alive",
        default=os.getenv("UVICORN_TIMEOUT_KEEP_ALIVE", "300"),
        help=(
            "Seconds an idle keep-alive HTTP connection stays open between requests "
            "(env: UVICORN_TIMEOUT_KEEP_ALIVE). Keep it above any client's connection-pool "
            "idle timeout (reqwest default 90s; Codex CLI opens a fresh connection per "
            "/responses request, so this mainly matters for other SDKs and reverse proxies) "
            "and well under an hour, because every idle connection is held for the full "
            "window. uvicorn's stock 5s default is too short for pooled clients."
        ),
    )
    parser.add_argument(
        "--log-level",
        default="info",
        choices=("critical", "error", "warning", "info", "debug"),
        help=(
            "Log level for codex-lb's own (app.*) loggers (default: info). uvicorn and "
            "third-party loggers stay at info, or at this level when it is stricter."
        ),
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=None,
        help=(
            "Also write every log record (application, server and access) to this file, "
            "rotated at 50 MiB with 10 backups and redacted like stderr. Put it on durable "
            "storage (for example the data volume); the directory is created if missing and "
            "startup fails if it cannot be written."
        ),
    )
    parser.add_argument(
        "--ws-max-size",
        default=os.getenv("UVICORN_WS_MAX_SIZE", str(MAX_DECOMPRESSED_RESPONSES_BODY_BYTES)),
        help=(
            "Maximum decompressed size in bytes of a single incoming websocket message. "
            "Codex clients resend the full conversation history (inline screenshots "
            "included) as one response.create message after a reconnect; messages above "
            "this budget are closed at the protocol layer with 1009 before the "
            "application-level slimming guard can run."
        ),
    )

    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> None:
    args = _parse_args(argv)

    if args.command == "codex-sessions":
        if args.codex_sessions_command == "retag":
            _run_codex_sessions_retag(args)
            return
        if args.codex_sessions_command in {"metadata-mismatches", "repair-metadata"}:
            from app.codex_session_metadata_cli import run_metadata_command

            run_metadata_command(args)
            return
        raise SystemExit("codex-sessions requires a subcommand")

    if args.command == "admin":
        _run_admin_command(args)
        return

    if bool(args.ssl_certfile) ^ bool(args.ssl_keyfile):
        raise SystemExit("Both --ssl-certfile and --ssl-keyfile must be provided together.")

    port = _parse_server_port(args.port)
    timeout_keep_alive = _parse_server_timeout_keep_alive(args.timeout_keep_alive)
    ws_max_size = _parse_server_ws_max_size(args.ws_max_size)
    os.environ["PORT"] = str(port)
    try:
        # Creates the --log-file parent directory; fail with a message, not a traceback.
        log_config = _build_log_config(args.log_level, args.log_file)
    except OSError as exc:
        raise SystemExit(f"Unable to prepare log file {args.log_file}: {exc}") from None

    _run_server(
        "app.main:app",
        host=args.host,
        port=port,
        ssl_certfile=args.ssl_certfile,
        ssl_keyfile=args.ssl_keyfile,
        timeout_keep_alive=timeout_keep_alive,
        ws_max_size=ws_max_size,
        proxy_headers=False,
        log_level=_uvicorn_log_level(args.log_level),
        log_config=log_config,
        log_file=args.log_file,
        app_log_level=args.log_level,
    )


def _run_admin_command(args: argparse.Namespace) -> None:
    """Host recovery commands (docs/sso.md). Imported late: the server path must not pay for them."""

    from app.admin_cli import run_admin_command

    run_admin_command(args)


def _load_uvicorn():
    import uvicorn

    return uvicorn


def _load_graceful_drain_server():
    from app.core.server import GracefulDrainServer

    return GracefulDrainServer


def _load_http_protocol_class() -> Any:
    from app.core.http_protocol import load_http_protocol_class

    return load_http_protocol_class()


def _load_shutdown_drain_timeout_seconds() -> int:
    from app.core.config.settings import get_settings

    return get_settings().shutdown_drain_timeout_seconds


def _uvicorn_log_level(level: str) -> str:
    from app.core.runtime_logging import uvicorn_log_level

    return uvicorn_log_level(level)


def _announce_log_configuration(level: str | None, log_file: Path | None) -> None:
    from app.core.runtime_logging import LOG_FILE_BACKUP_COUNT, LOG_FILE_MAX_BYTES

    # Named explicitly: under ``python -m app.cli`` this module's __name__ is
    # "__main__", which would sit outside the app.* logger tree.
    # At INFO, or at the configured level when that is stricter, so the record
    # survives --log-level warning/error/critical.
    record_level = max(logging.INFO, logging.getLevelNamesMapping()[(level or "info").upper()])
    logging.getLogger("app.cli").log(
        record_level,
        "Logging configured level=%s file=%s rotation=%s",
        level or "info",
        log_file if log_file is not None else "none",
        f"{LOG_FILE_MAX_BYTES // (1024 * 1024)}MiBx{LOG_FILE_BACKUP_COUNT}" if log_file is not None else "none",
    )


def _run_server(app: str, *, log_file: Path | None = None, app_log_level: str | None = None, **kwargs: Any) -> None:
    # Route warnings.warn() output (for example aiohttp ResourceWarning reprs
    # that embed connection keys) through the redacting log handlers instead
    # of raw stderr.
    logging.captureWarnings(True)
    uvicorn = _load_uvicorn()
    drain_timeout_seconds = _load_shutdown_drain_timeout_seconds()
    try:
        config = _build_uvicorn_config(uvicorn, app, drain_timeout_seconds=drain_timeout_seconds, **kwargs)
    except (OSError, ValueError) as exc:
        if log_file is None:
            raise
        # uvicorn applies the log config (and opens the file handler) in Config();
        # dictConfig wraps the open failure in ValueError.
        raise SystemExit(f"Unable to prepare log file {log_file}: {exc}") from None

    # uvicorn applied the log config in Config(); state it so the log itself
    # records which level and file are in force.
    # Announce the configured (app.*) level, not uvicorn's clamped one.
    _announce_log_configuration(app_log_level or kwargs.get("log_level"), log_file)
    try:
        config.load_app()
        server = _load_graceful_drain_server()(
            config,
            drain_timeout_seconds=drain_timeout_seconds,
        )
        server.run()
    except KeyboardInterrupt:
        return
    if not server.started:
        from uvicorn.main import STARTUP_FAILURE

        raise SystemExit(STARTUP_FAILURE)


def _build_uvicorn_config(uvicorn: Any, app: str, *, drain_timeout_seconds: int, **kwargs: Any) -> Any:
    return uvicorn.Config(
        app,
        # One process per instance is the binding topology contract. Passing
        # this explicitly prevents Uvicorn from treating ambient
        # WEB_CONCURRENCY as an unsupported multiprocess launch.
        workers=1,
        # Serve valid HTTP/1.1 requests that opportunistically offer an h2c
        # upgrade (JetBrains/Ktor clients) instead of rejecting them; the
        # stock httptools protocol drops the body or answers 400. See
        # app/core/http_protocol.py and issue #1757.
        http=_load_http_protocol_class(),
        timeout_graceful_shutdown=drain_timeout_seconds,
        **kwargs,
    )


def _build_log_config(level: str, log_file: Path | None) -> "LogConfig":
    from app.core.runtime_logging import build_log_config

    return build_log_config(level, log_file)


def _parse_server_port(raw_port: str) -> int:
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise SystemExit(f"--port/PORT must be an integer between 0 and 65535 inclusive, got {raw_port!r}.") from exc
    if not 0 <= port <= 65535:
        raise SystemExit(f"--port/PORT must be between 0 and 65535 inclusive, got {raw_port!r}.")
    return port


def _parse_server_timeout_keep_alive(raw_timeout: str) -> int:
    try:
        return int(raw_timeout)
    except ValueError as exc:
        message = f"--timeout-keep-alive/UVICORN_TIMEOUT_KEEP_ALIVE must be an integer, got {raw_timeout!r}."
        raise SystemExit(message) from exc


def _parse_server_ws_max_size(raw_ws_max_size: str) -> int:
    try:
        ws_max_size = int(raw_ws_max_size)
    except ValueError as exc:
        message = f"--ws-max-size/UVICORN_WS_MAX_SIZE must be an integer, got {raw_ws_max_size!r}."
        raise SystemExit(message) from exc
    if ws_max_size <= 0:
        raise SystemExit(f"--ws-max-size/UVICORN_WS_MAX_SIZE must be positive, got {raw_ws_max_size!r}.")
    return ws_max_size


def _run_codex_sessions_retag(args: argparse.Namespace) -> None:
    codex_home = args.codex_home or default_codex_home()
    if not args.dry_run:
        _confirm_retag_write(args.yes, progress_json=args.progress_json)

    progress_closed = False

    def report_progress(event: RetagProgress) -> None:
        nonlocal progress_closed
        if progress_closed:
            return
        line = json.dumps(asdict(event))
        try:
            if sys.stderr is sys.__stderr__:
                # Avoid leaving a failed progress write buffered for interpreter shutdown.
                os.write(sys.stderr.fileno(), (line + "\n").encode("ascii"))
            else:
                print(line, file=sys.stderr, flush=True)
        except (OSError, ValueError):
            progress_closed = True

    try:
        result = retag_codex_sessions(
            codex_home=codex_home,
            source_provider=args.source_provider,
            target_provider=args.target_provider,
            dry_run=args.dry_run,
            progress_logger=lambda message: print(message, flush=True),
            progress_callback=report_progress if args.progress_json else None,
        )
    except (sqlite3.OperationalError, ValueError, OSError) as exc:
        message = str(exc)
        if isinstance(exc, sqlite3.OperationalError) and "locked" in message.casefold():
            message = (
                f"{message}\n"
                "Close Codex/Codex CLI and retry. The state_*.sqlite database can be locked while Codex is running."
            )
        if isinstance(exc, OSError):
            message = f"Unable to read or write Codex session files: {message}"
        if progress_closed:
            print(message, flush=True)
            raise SystemExit(1) from exc
        raise SystemExit(message) from exc

    _print_retag_summary(result)


def _confirm_retag_write(yes: bool, *, progress_json: bool = False) -> None:
    warning = (
        "This command rewrites Codex session metadata, including state_*.sqlite when present.\n"
        "Close Codex/Codex CLI before continuing to avoid SQLite locks or stale writes."
    )
    print(warning, file=sys.stdout if progress_json else sys.stderr)
    if yes:
        return
    if not sys.stdin.isatty():
        raise SystemExit("Refusing to write without --yes in a non-interactive shell.")
    answer = input("Continue? [y/N] ").strip().casefold()
    if answer not in {"y", "yes"}:
        raise SystemExit("Aborted.")


def _print_retag_summary(result: RetagResult) -> None:
    action = "Would update" if result.dry_run else "Updated"
    methods = ", ".join(result.methods_used) if result.methods_used else "none"
    print("")
    print("Codex session retag summary")
    print(f"- Codex home: {result.codex_home}")
    print(f"- Methods used: {methods}")
    print(f"- JSONL files scanned: {result.jsonl_files_scanned}")
    print(f"- JSONL files matched: {result.jsonl_files_matched}")
    print(f"- SQLite DBs scanned: {result.sqlite_dbs_scanned}")
    print(f"- SQLite DBs matched: {result.sqlite_dbs_matched}")
    print(f"- {action} JSONL files: {result.jsonl_files_matched if result.dry_run else result.jsonl_files_updated}")
    print(f"- {action} SQLite rows: {result.sqlite_rows_matched if result.dry_run else result.sqlite_rows_updated}")
    if result.backup_path is not None:
        print(f"- Backup: {result.backup_path}")


if __name__ == "__main__":
    main()
