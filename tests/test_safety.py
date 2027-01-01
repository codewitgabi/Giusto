"""The checks that stop a test run from emptying a development database."""

import pytest

from tests.conftest import redis_database


@pytest.mark.parametrize(
    "url", ["redis://localhost:6379/0", "redis://localhost", "redis://[::1]:6379/0"]
)
def test_the_same_redis_is_recognised_however_it_is_written(url):
    assert redis_database(url) == redis_database("redis://127.0.0.1:6379/0")


def test_different_redis_databases_are_told_apart():
    assert redis_database("redis://localhost/15") != redis_database("redis://localhost")
