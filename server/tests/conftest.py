import pytest

from server import security
from server.main import app


@pytest.fixture(autouse=True)
def _feature_tests_skip_token_check():
    """Feature tests call the API without a token; test_security.py removes this override to test auth."""
    security.LIMITER.reset()
    app.dependency_overrides[security.require_api_token] = lambda: None
    yield
    app.dependency_overrides.pop(security.require_api_token, None)
    security.LIMITER.reset()
