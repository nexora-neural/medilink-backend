"""Architecture guard for transaction-coupled request audit coverage."""

import unittest

from fastapi import APIRouter
from fastapi.routing import APIRoute

from app.database.session import get_session
from app.main import app

HEALTH_OPERATIONS_WITHOUT_REQUEST_SESSIONS = {
    ("GET", "/api/v1/health/database"),
    ("GET", "/health"),
    ("GET", "/health/database"),
}


def _iter_routes(route, prefix=""):
    if isinstance(route, APIRoute):
        yield prefix + route.path, route
    elif isinstance(route, APIRouter):
        for child in route.routes:
            yield from _iter_routes(child, prefix)
    elif hasattr(route, "original_router") and hasattr(route, "include_context"):
        yield from _iter_routes(
            route.original_router,
            prefix + route.include_context.prefix,
        )


def _depends_on_request_session(dependency) -> bool:
    if dependency.call is get_session:
        return True
    return any(_depends_on_request_session(child) for child in dependency.dependencies)


class RequestAwareRouteCoverageTests(unittest.TestCase):
    def test_all_runtime_operations_are_in_openapi_and_use_request_sessions(self):
        routes = {
            (method.upper(), path): route
            for root in app.routes
            for path, route in _iter_routes(root)
            for method in route.methods or ()
            if method not in {"HEAD", "OPTIONS"}
        }
        openapi_operations = {
            (method.upper(), path)
            for path, path_item in app.openapi()["paths"].items()
            for method in path_item
        }

        self.assertEqual(set(routes), openapi_operations)
        without_request_session = {
            operation
            for operation, route in routes.items()
            if not _depends_on_request_session(route.dependant)
        }
        self.assertEqual(
            without_request_session,
            HEALTH_OPERATIONS_WITHOUT_REQUEST_SESSIONS,
        )


if __name__ == "__main__":
    unittest.main()
