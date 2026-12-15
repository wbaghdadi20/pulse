"""Domain errors become HTTP answers in one place: core/exception_handler.py."""

from core.errors import (
    ConflictError,
    InvalidInputError,
    TooManyAttemptsError,
    UnavailableError,
)
from core.exception_handler import exception_handler


def test_invalid_input_is_a_400_on_its_field():
    response = exception_handler(InvalidInputError("Too short.", field="slug"), {})

    assert response is not None
    assert (response.status_code, response.data) == (400, {"slug": ["Too short."]})


def test_invalid_input_with_several_messages_answers_each():
    error = InvalidInputError("Too weak.", field="password", messages=["A.", "B."])

    response = exception_handler(error, {})

    assert response is not None
    assert (response.status_code, response.data) == (400, {"password": ["A.", "B."]})


def test_unavailable_is_a_503_that_says_when_to_try_again():
    response = exception_handler(UnavailableError("Try again shortly.", 30), {})

    assert response is not None
    assert response.status_code == 503
    assert response.data == {"detail": "Try again shortly."}
    assert response.headers["Retry-After"] == "30"


def test_too_many_attempts_is_a_429_that_says_when_to_try_again():
    response = exception_handler(TooManyAttemptsError(42), {})

    assert response is not None
    assert response.status_code == 429
    assert response.data == {
        "detail": "Request was throttled. Expected available in 42 seconds."
    }
    assert response.headers["Retry-After"] == "42"


def test_a_429_names_the_limit_it_reached_when_there_is_one():
    response = exception_handler(
        TooManyAttemptsError(42, limit="api_key_requests_per_minute"), {}
    )

    assert response is not None
    assert response.status_code == 429
    assert response.data == {
        "detail": "Request was throttled. Expected available in 42 seconds.",
        "limit": "api_key_requests_per_minute",
    }
    assert response.headers["Retry-After"] == "42"


def test_a_conflict_is_a_409_with_its_detail_only():
    response = exception_handler(ConflictError("It clashes."), {})

    assert response is not None
    assert (response.status_code, response.data) == (409, {"detail": "It clashes."})


def test_a_conflict_with_a_code_adds_it_and_its_values_to_the_body():
    error = ConflictError("Two are open.", code="open_incidents", count=2)

    response = exception_handler(error, {})

    assert response is not None
    assert (response.status_code, response.data) == (
        409,
        {"detail": "Two are open.", "code": "open_incidents", "count": 2},
    )
