from __future__ import annotations

import pytest

from app.meta import errors as e
from tests.meta_fakes import meta_error


@pytest.mark.parametrize(
    ("status", "code", "subcode", "cls"),
    [
        (400, 190, None, e.MetaTokenError),
        (400, 190, 463, e.MetaTokenError),
        (403, 10, None, e.MetaPermissionError),
        (403, 200, None, e.MetaPermissionError),
        (400, 4, None, e.MetaRateLimitError),
        (400, 17, None, e.MetaRateLimitError),
        (400, 32, None, e.MetaRateLimitError),
        (400, 613, None, e.MetaRateLimitError),
        (400, 9, 2207042, e.MetaQuotaError),
        (400, 9, None, e.MetaQuotaError),
        (400, 4, 2207051, e.MetaRateLimitError),
        (400, 25, 2207050, e.MetaPermissionError),
        (400, 24, 2207006, e.MetaPermissionError),
        (400, 24, 2207008, e.MetaTransientError),
        (400, -2, 2207003, e.MetaTransientError),
        (400, -1, 2207001, e.MetaTransientError),
        (400, -1, 2207032, e.MetaContainerExpiredError),
        (400, -1, 2207053, e.MetaContainerExpiredError),
        (400, -2, 2207020, e.MetaContainerExpiredError),
        (400, 9007, 2207027, e.MetaContainerNotReadyError),
        (400, 9004, 2207052, e.MetaMediaFetchError),
        (400, 9004, None, e.MetaMediaFetchError),
        (400, 352, 2207026, e.MetaValidationError),
        (400, 36000, 2207004, e.MetaValidationError),
        (400, 36001, 2207005, e.MetaValidationError),
        (400, 36003, 2207009, e.MetaValidationError),
        (400, 36004, 2207010, e.MetaValidationError),
        (400, 100, 2207028, e.MetaValidationError),
        (400, 100, None, e.MetaValidationError),
        (400, 1, None, e.MetaTransientError),
        (400, 2, None, e.MetaTransientError),
        (500, 12345, None, e.MetaTransientError),
        (429, 12345, None, e.MetaRateLimitError),
        (400, 12345, None, e.MetaError),
    ],
)
def test_classification(
    status: int, code: int, subcode: int | None, cls: type[e.MetaError]
) -> None:
    err = e.classify_error(status, meta_error(code, subcode), request_id="rid")
    assert type(err) is cls
    assert err.code == code
    assert err.subcode == subcode
    assert err.request_id == "rid"
    assert err.fbtrace_id == "TRACE"


def test_retry_semantics() -> None:
    assert e.MetaTransientError.retryable
    assert e.MetaRateLimitError.retryable
    assert e.MetaMediaFetchError.retryable
    assert e.MetaContainerExpiredError.recreate_container
    for cls in (
        e.MetaTokenError,
        e.MetaPermissionError,
        e.MetaValidationError,
        e.MetaContainerError,
        e.MetaQuotaError,
        e.MetaReconcileError,
    ):
        assert not cls.retryable


def test_is_transient_flag_and_garbage() -> None:
    assert type(e.classify_error(400, meta_error(999, is_transient=True))) is e.MetaTransientError
    garbage = e.classify_error(502, None)
    assert type(garbage) is e.MetaTransientError
    assert "HTTP 502" in str(garbage)
    assert e.classify_error(400, {"error": {"code": "x"}}).code is None


def test_display_prefers_user_message() -> None:
    err = e.classify_error(400, meta_error(100, error_user_msg="Foto troppo grande"))
    assert err.display == "Foto troppo grande"
    plain = e.classify_error(400, meta_error(100, 2207028))
    assert "carousel" in plain.display
    assert "(codice 100/2207028)" in str(plain)
