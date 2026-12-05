"""The disposable database runner must report failed cleanup."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import redis

from scripts import demo_ml216_worker_health, verify_ml216_postgres


def test_database_cleanup_failure_causes_failure_exit():
    database_action = AsyncMock(side_effect=[None, None, RuntimeError("cleanup failed"), None])
    with (
        patch.object(verify_ml216_postgres, "database_action", database_action),
        patch.object(
            verify_ml216_postgres.subprocess, "run", return_value=SimpleNamespace(returncode=0)
        ),
    ):
        assert verify_ml216_postgres.main() == 1
    assert database_action.await_count == 4


def test_demo_does_not_shutdown_unrelated_redis():
    client = Mock()
    client.ping.side_effect = redis.AuthenticationError("unrelated server")
    demo_ml216_worker_health.stop_owned_redis(client, Mock())
    client.shutdown.assert_not_called()


def test_demo_reports_redis_cleanup_failure():
    client = Mock()
    client.ping.return_value = True
    with pytest.raises(RuntimeError, match="still running"):
        demo_ml216_worker_health.stop_owned_redis(client, Mock())
    client.shutdown.assert_called_once_with(nosave=True)


def test_demo_accepts_verified_redis_shutdown():
    client = Mock()
    client.ping.side_effect = [True, redis.ConnectionError("closed")]
    demo_ml216_worker_health.stop_owned_redis(client, Mock())
    client.shutdown.assert_called_once_with(nosave=True)
