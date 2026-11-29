"""上传走 Request.form()，FastAPI 本身不会替应用安装必需的 multipart 解析器。"""
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib


def test_multipart_is_required_runtime_dependency():
    config = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text())
    assert any(dep.startswith("python-multipart>=") for dep in config["project"]["dependencies"])


def test_request_form_parses_uploaded_file_without_upstream_calls():
    app = FastAPI()

    @app.post("/upload")
    async def upload(request: Request):
        async with request.form() as form:
            file = form["file"]
            return {"filename": file.filename, "content": (await file.read()).decode()}

    with TestClient(app) as client:
        response = client.post("/upload", files={"file": ("sample.txt", b"local test", "text/plain")})
    assert response.status_code == 200
    assert response.json() == {"filename": "sample.txt", "content": "local test"}
