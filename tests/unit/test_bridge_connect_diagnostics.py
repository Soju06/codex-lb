from app.modules.proxy._service.http_bridge.connect_diagnostics import ExceptionMetadata, exception_metadata


def test_redacts_messages_and_preserves_numeric_cause():
    root = ConnectionResetError(10054, "SECRET")
    outer = TimeoutError("SECRET")
    outer.__cause__ = root
    assert exception_metadata(outer) == [
        ExceptionMetadata(type="TimeoutError"),
        ExceptionMetadata(type="ConnectionResetError", errno=10054),
    ]


def test_bounds_unknown_types_and_cycles():
    class SecretError(Exception):
        errno = "SECRET_CODE"

    error: BaseException = SecretError("SECRET")
    error.__cause__ = error
    assert exception_metadata(error) == [ExceptionMetadata(type="Other")]
    for _ in range(9):
        outer = TimeoutError("SECRET")
        outer.__cause__ = error
        error = outer
    assert len(exception_metadata(error)) == 5
