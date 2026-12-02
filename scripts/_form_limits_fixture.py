"""App fixture for the native form/query field-cap tests. Not a showcase app.

Three routes that each make the framework parse peer-supplied fields, so
``DATA_UPLOAD_MAX_NUMBER_FIELDS`` can be observed on the wire rather than only
at the Python call that used to count an already-built dict.
"""

from hyperdjango import HyperApp, Request, Response

app = HyperApp(title="form-limits-fixture")


@app.get("/q")
async def query(request: Request) -> Response:
    return Response.json({"fields": sum(len(v) for v in request.query_params.values())})


@app.post("/form")
async def form(request: Request) -> Response:
    parsed = await request.form()
    return Response.json({"fields": sum(len(v) for v in parsed.values())})


@app.post("/upload")
async def upload(request: Request) -> Response:
    parsed = await request.form()
    files = await request.files()
    return Response.json({"fields": len(parsed), "files": len(files)})


app.mount_health()
