import hashlib
import json
import struct

import httpx
import pytest
from fastapi.testclient import TestClient

from modellocker import aya_catalog as catalog, aya_jobs as jobs, ayahub


@pytest.fixture
def client(tmp_path, monkeypatch):
    for name in ("ROOT", "ARCHIVE", "DATA"):
        directory = tmp_path / name
        directory.mkdir()
        monkeypatch.setattr(jobs, name, directory)
    (jobs.DATA / "password").write_text("x" * 24)
    with TestClient(ayahub.create_app()) as api:
        assert api.get("/").status_code == 401
        api.auth = ("ayahub", "x" * 24)
        assert api.post("/api/hash", json=[]).status_code == 403
        api.headers["X-AyaHub"] = "1"
        yield api


def test_inventory(client):
    p = jobs.ROOT / "sample"
    p.mkdir()
    data = struct.pack("<4sIQQQ1sIQIQ", b"GGUF", 3, 1, 0, 1, b"x", 1, 2, 1, 0).ljust(
        68, b"\0"
    )
    for name in ["main", "mmproj-f16"]:
        (p / (name + ".gguf")).write_bytes(data)
    (p / "link.gguf").symlink_to(p / "main.gguf")
    jobs.write(jobs.DATA / "mounts.json", {"sample": ["inference"]})
    m, a = client.get("/api/models").json()["items"]
    assert m["types"] == {"F16": 1} and m["params"] == 2
    assert m["used"] == ["inference"] and m["related"] == [a["id"]]
    url = "/api/models/" + m["id"]
    assert client.post(url + "/delete", json={}).status_code == 403
    assert (p / "main.gguf").exists()
    assert client.post(url + "/links", json=[]).is_success
    assert client.post(
        url + "/record",
        json=dict(
            engine="AyaCore",
            status="待测",
            version="test",
            gpu="test",
            context=512,
            concurrency=1,
            prefill=0,
            decode=0,
            note="",
        ),
    ).is_success
    key = client.post("/api/hash", json=[m["id"], a["id"]]).json()["id"]
    client.post("/api/jobs/" + key + "/pause")
    jobs.execute(key)
    assert client.get("/api/jobs").json()[0]["state"] == "paused"
    assert client.post("/api/jobs/" + key + "/resume").is_success
    jobs.execute(key)
    inventory = client.get("/api/models?refresh=true").json()
    assert len(inventory["duplicates"]) == 1
    row = inventory["items"][0]
    assert not row["related"] and row["history"][0]["engine"] == "AyaCore"
    assert (p / "main.gguf").read_bytes() == data


def test_shards(client):
    p = jobs.ROOT
    mapping = {}
    for i in (1, 2):
        name = f"model-{i:05}-of-00002.safetensors"
        mapping[str(i)] = name
        header = json.dumps(
            {str(i): dict(dtype="BF16", shape=[2], data_offsets=[0, 4])}
        ).encode()
        (p / name).write_bytes(struct.pack("<Q", len(header)) + header + b"1234")
    jobs.write(p / "model.safetensors.index.json", {"weight_map": mapping})
    jobs.write(
        p / "config.json",
        {
            "model_type": "test",
            "quantization_config": {"quant_method": "awq", "bits": 4},
        },
    )
    for name in ("tokenizer.json", "tokenizer_config.json"):
        jobs.write(p / name, {})

    def scan():
        return catalog.scan(p, jobs.ARCHIVE)[0]

    item = scan()
    assert not item["issues"] and item["params"] == 4 and item["quant"] == "awq"
    (p / name).unlink()
    (p / "config.json").unlink()
    (p / mapping["1"]).unlink()
    assert len(scan()["issues"]) >= 3 and scan()["types"] == {"BF16": 1}
    (p / mapping["2"]).write_bytes(b"bad")
    assert "异常" in scan()["issues"][-1]


@pytest.mark.parametrize("source", ["hf", "ms"])
def test_download(client, monkeypatch, source):
    sha = hashlib.sha256(b"abc").hexdigest()
    rev = "a" * 40
    name = "folder/test.gguf"

    def handle(request):
        if request.url.path.startswith("/api/models/"):
            return httpx.Response(
                200,
                json=dict(
                    sha=rev,
                    siblings=[dict(rfilename=name, size=3, lfs=dict(sha256=sha))],
                ),
            )
        assert rev in str(request.url)
        assert request.headers["Range"] == "bytes=1-"
        return httpx.Response(206, content=b"bc")

    real = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handle), **kw)
    )
    monkeypatch.setattr(jobs.providers, "modelscope_head", lambda *a: rev)
    monkeypatch.setattr(
        jobs.providers,
        "modelscope_files",
        lambda *a: [dict(Path=name, Size=3, Sha256=sha)],
    )
    req = dict(repo="sample/model", source=source, files=[name])
    assert client.post("/api/download", json=req).status_code == 409
    req["rev"] = rev
    key = client.post("/api/download", json=req).json()["id"]
    part = jobs.ARCHIVE / ".partial" / key / (name + ".part")
    part.parent.mkdir(parents=True)
    part.write_bytes(b"a")
    jobs.execute(key)
    item = client.get("/api/models").json()["items"][0]
    assert item["revision"] == rev and item["files"][0]["expected"] == sha
    assert client.get("/api/jobs").json()[0]["state"] == "done"
    folder = jobs.ARCHIVE / item["family"]
    url = "/api/models/" + item["id"] + "/delete"
    body = {"snapshot": item["snapshot"]}
    assert client.post(url, json=body).status_code == 409
    mounts = jobs.DATA / "mounts.json"
    jobs.write(mounts, {"AyaHub/" + item["family"] + "/folder": ["inference"]})
    assert client.post(url, json=body).status_code == 409
    jobs.write(mounts, {})
    assert client.post(url, json={"snapshot": "old"}).status_code == 409
    assert (folder / name).read_bytes() == b"abc"
    records = jobs.DATA / "records.json"
    jobs.write(records, {item["id"]: {}, "other": {"related": [item["id"]]}})
    assert client.post(url, json=body).json() == {"deleted": 1}
    assert not folder.exists()
    assert jobs.read(records) == {"other": {"related": []}}
    assert client.get("/api/models").json()["items"] == []
    assert client.post(url, json=body).status_code == 404


def test_site_icon(client):
    assert (
        'rel="icon" type="image/svg+xml" href="/static/ayahub.svg"'
        in client.get("/").text
    )
    icon = client.get("/static/ayahub.svg")
    assert icon.headers["content-type"].startswith("image/svg+xml")
    assert "<svg" in icon.text


def test_navigation_reuses_headers(client, monkeypatch):
    scans = []
    original = catalog.scan

    def track(root, archive):
        scans.append(root)
        return original(root, archive)

    monkeypatch.setattr(catalog, "scan", track)
    for _ in range(2):
        assert client.get("/api/models").json()["items"] == []
    assert len(scans) == 1
    (jobs.ROOT / "new.gguf").write_bytes(b"test")
    for _ in range(2):
        assert len(client.get("/api/models").json()["items"]) == 1
    assert len(scans) == 2
    assert client.get("/api/models?refresh=true").is_success
    assert len(scans) == 3


def test_delete_snapshot_scope(client):
    manifest = dict(source="hf", repo="sample/model", rev="a" * 40,
                    files={"main.gguf": {}, "sub/mmproj.gguf": {}, "config.json": {}})
    folder = jobs.destination(manifest)
    (folder / "sub").mkdir(parents=True)
    jobs.write(folder / ".verified.json", manifest)
    for name in manifest["files"]:
        (folder / name).write_bytes(b"{}")
    jobs.write(jobs.DATA / "mounts.json", {})
    sibling = folder.parent / "other"
    sibling.mkdir()
    extra = folder / "extra"
    extra.symlink_to(sibling)
    item = client.get("/api/models").json()["items"][0]
    url = "/api/models/" + item["id"] + "/delete"
    body = {"snapshot": item["snapshot"]}
    assert client.post(url, json=body).status_code == 409
    extra.unlink()
    extra.write_bytes(b"keep")
    assert client.post(url, json=body).status_code == 409
    extra.unlink()
    assert client.post(url, json=body).json() == {"deleted": 2}
    assert sibling.exists() and not folder.exists()
