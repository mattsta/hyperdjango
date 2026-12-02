"""
hyperdjango — Django extended with native Zig performance.

Self-contained validation engine, pg.zig database, turboAPI HTTP server.
Zero external Python dependencies for core functionality.

Usage:
    from hyperdjango import HyperApp, Model, Field, Request, Response

    app = HyperApp(title="My App")

    @app.get("/")
    async def index(request):
        return Response.json({"hello": "world"})
"""

__version__ = "20260917000653575"
# Which of the installed native builds `hyperdjango._hyperdjango_native` means
# in this process. The finder answers that one module name and defers to the
# ordinary machinery for the production variant, so a checkout with a single
# build is unaffected and no shared object is touched here — the selection
# happens on the first real native import, which is also where a variant that
# was asked for and never built has to be refused by name.
from pathlib import Path as _Path

from hyperdjango import _native_variant

_native_variant.install_finder(_Path(__file__).resolve().parent)

# The native Zig extension is NOT imported at package init, so build tools
# (hyper-build, hyper-test) import the package while the .so is missing or
# broken after a failed build. Every public name is a PEP 810 lazy import:
# the binding exists from the start, the module behind it is imported the
# first time the name is used (`hyperdjango.HyperApp`, `from hyperdjango
# import Model`), and from then on it is the object itself. To export a new
# name, add it to its module's line here and to __all__.

lazy from hyperdjango.app import HyperApp
lazy from hyperdjango.auth.api_keys import APIKeyAuth
lazy from hyperdjango.auth.decorators import require_auth
lazy from hyperdjango.auth.sessions import SessionAuth
lazy from hyperdjango.body import QueryParams
lazy from hyperdjango.exceptions import HTTPException
lazy from hyperdjango.guard import Require, guard
lazy from hyperdjango.models import (
    DatabaseDefault,
    Field,
    ManyToManyField,
    Model,
    VectorField,
)
lazy from hyperdjango.openapi import mount_docs
lazy from hyperdjango.ratelimit import RateLimitMiddleware
lazy from hyperdjango.request import Request
lazy from hyperdjango.response import (
    CookiePolicy,
    Response,
    content_disposition_attachment,
)
lazy from hyperdjango.signing import (
    SignedAPIKeyMixin,
    SignedSessionMixin,
    SigningKey,
    TokenEngine,
)
lazy from hyperdjango.standalone_middleware import (
    CORSMiddleware,
    SecurityHeadersMiddleware,
    TimingMiddleware,
)
lazy from hyperdjango.staticfiles import StaticFilesMiddleware
lazy from hyperdjango.testing import TestClient
lazy from hyperdjango.timeline import StatusRecord, StatusTimelineMixin
lazy from hyperdjango.validation.core import BaseModel

__all__ = [
    "APIKeyAuth",
    "BaseModel",
    "CORSMiddleware",
    "CookiePolicy",
    "DatabaseDefault",
    "Field",
    "HTTPException",
    "HyperApp",
    "ManyToManyField",
    "Model",
    "QueryParams",
    "RateLimitMiddleware",
    "Request",
    "Require",
    "Response",
    "SecurityHeadersMiddleware",
    "SessionAuth",
    "SignedAPIKeyMixin",
    "SignedSessionMixin",
    "SigningKey",
    "StaticFilesMiddleware",
    "StatusRecord",
    "StatusTimelineMixin",
    "TestClient",
    "TimingMiddleware",
    "TokenEngine",
    "VectorField",
    "content_disposition_attachment",
    "guard",
    "mount_docs",
    "require_auth",
]
