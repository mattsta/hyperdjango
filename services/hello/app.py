"""
Example: Hello World with HyperDjango.

The simplest possible app — two routes, no dependencies.
"""

import sys

from hyperdjango import HyperApp
from hyperdjango.openapi import mount_docs
from hyperdjango.web_stack import WebProfile, use_web_stack

app = HyperApp(title="Hello")
# The skeleton every service starts from: the standard API middleware stack
# (timing, security headers), then the routes, the health probes and the docs.
use_web_stack(app, WebProfile.API)


@app.get("/")
async def index(request):
    return {"message": "Hello from HyperDjango!"}


@app.get("/greet/{name}")
async def greet(request, name):
    return {"greeting": f"Hello, {name}!"}


app.mount_health()
mount_docs(app)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    app.run(port=port)
