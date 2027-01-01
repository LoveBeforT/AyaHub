"""Pinned public downloads and read-only hash jobs, executable by Dagu."""

import fcntl
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import httpx

from . import fetch, providers
from .aya_catalog import identity, signature

DATA = Path(os.getenv("AYAHUB_DATA", "/data"))
ROOT = Path(os.getenv("AYAHUB_MODELS", "/models"))
ARCHIVE = Path(os.getenv("AYAHUB_ARCHIVE", "/archive"))
JOB = re.compile("[0-9a-f]{32}")
WEIGHT = (".gguf", ".safetensors")


def write(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name("." + uuid.uuid4().hex)
    tmp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def read(path: Path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


def listing(source: str, repo: str) -> dict:
    if source not in ("ms", "hf") or not re.fullmatch(
        r"[\w-][\w.-]{0,100}/[\w-][\w.-]{0,150}", repo, re.ASCII
    ):
        raise ValueError("请填写组织名/仓库名")
    with httpx.Client(timeout=40, follow_redirects=True) as http:
        if source == "ms":
            rev = providers.modelscope_head(http, repo)
            rows = providers.modelscope_files(http, repo, rev)
            files = [(f["Path"], f["Size"], f.get("Sha256"), None) for f in rows]
        else:
            info = (
                http.get(f"https://huggingface.co/api/models/{repo}?blobs=true")
                .raise_for_status()
                .json()
            )
            rev = info["sha"]
            files = [
                (
                    f["rfilename"],
                    f.get("size"),
                    (f.get("lfs") or {}).get("sha256"),
                    f.get("blobId"),
                )
                for f in info["siblings"]
            ]
    if not re.fullmatch("[a-f0-9]{40,64}", rev):
        raise ValueError("无有效版本号")
    entries = {}
    for name, size, sha, git in files:
        if not name.lower().endswith(
            WEIGHT + (".json", ".txt", ".model", ".jinja", ".tiktoken", ".md")
        ):
            continue
        if name != fetch.safe_relpath(name) or any(
            p.startswith(".") for p in Path(name).parts
        ):
            continue
        if not size or not (
            re.fullmatch("[0-9a-f]{64}", sha or "")
            or (
                not name.lower().endswith(WEIGHT)
                and re.fullmatch("[0-9a-f]{40}", git or "")
            )
        ):
            continue
        entries[name] = dict(size=int(size), sha=sha, git=git)
    return dict(repo=repo, source=source, rev=rev, files=entries)


def submit(job: dict) -> str:
    key = uuid.uuid4().hex
    write(DATA / "jobs" / key, dict(job, id=key, state="queued", created=time.time()))
    return key


def local_path(source: str, relative: str) -> Path:
    base = ROOT if source == "local" else ARCHIVE
    path = base / fetch.safe_relpath(relative)
    if path.resolve() != path or not path.is_file():
        raise ValueError("文件已移动或为符号链接")
    return path


def destination(job: dict) -> Path:
    repo, rev = job["repo"], job["rev"]
    return (
        ARCHIVE
        / (job["source"] + "--" + repo.replace("/", "--"))
        / (rev + "-" + identity(json.dumps(sorted(job["files"]))))
    )


def download(job: dict, stop) -> None:
    key, repo, rev = job["id"], job["repo"], job["rev"]
    stage = ARCHIVE / ".partial" / key
    stage.mkdir(parents=True, exist_ok=True)
    dest = destination(job)
    if dest.exists():
        raise ValueError("此版本与所选文件已归档")
    fetch.check_free_space(
        stage,
        sum(f["size"] for f in job["files"].values())
        - sum(p.stat().st_size for p in stage.rglob("*") if p.is_file()),
        2**30,
    )
    with httpx.Client(follow_redirects=True) as http:
        for name, desc in job["files"].items():
            path = stage / fetch.safe_relpath(name)
            if stop():
                raise fetch.Stopped("pause")
            print(name, desc["size"], flush=True)
            url = (
                f"{providers.MODELSCOPE}/{repo}/repo?Revision={rev}&FilePath={quote(name)}"
                if job["source"] == "ms"
                else f"https://huggingface.co/{repo}/resolve/{rev}/{quote(name)}"
            )
            if not path.exists():
                providers.stream_to(http, url, path, stop=stop, max_bytes=desc["size"])
            if path.stat().st_size != desc["size"]:
                path.unlink()
                raise ValueError("文件长度不匹配")
            if desc["sha"]:
                digest = providers._check(path, desc["sha"], name)
            else:
                if fetch.git_blob_sha1(path) != desc["git"]:
                    path.unlink()
                    raise ValueError("Git 文件校验失败")
                digest = fetch.sha256_file(path)
            desc["sha"] = digest
            print("SHA256", digest, flush=True)
    if stop():
        raise fetch.Stopped("pause")
    write(
        stage / ".verified.json",
        dict(repo=repo, rev=rev, source=job["source"], files=job["files"]),
    )
    dest.parent.mkdir(exist_ok=True)
    stage.rename(dest)
    fetch.make_readonly(dest)
    job["folder"] = str(dest.relative_to(ARCHIVE))


def execute(key: str) -> None:
    if not JOB.fullmatch(key):
        raise ValueError("Invalid job")
    path = DATA / "jobs" / key
    with (DATA / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        job = read(path)
        if not job or job["state"] != "queued":
            return
        job.update(state="running", error="")
        write(path, job)

        def stop():
            return "pause" if (DATA / (key + ".pause")).exists() else None

        try:
            if job["kind"] == "download":
                download(job, stop)
            else:
                hashes = read(DATA / "hashes.json", {})
                for entry in job["paths"]:
                    if stop():
                        raise fetch.Stopped("pause")
                    file = local_path(*entry)
                    sig = signature(file)
                    sha = fetch.sha256_file(file)
                    if signature(file) != sig or hashes.get(sig, sha) != sha:
                        raise ValueError(f"文件发生变化 {file.name}")
                    hashes[sig] = sha
                    write(DATA / "hashes.json", hashes)
                    print(file.name, sha, flush=True)
            job["state"] = "done"
        except fetch.Stopped:
            job["state"] = "paused"
        except Exception as exc:
            job.update(state="failed", error=str(exc).split("?")[0][:180])
            raise RuntimeError(job["error"]) from None
        finally:
            write(path, job)


if __name__ == "__main__":
    execute(sys.argv[1])
