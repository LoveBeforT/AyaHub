"""Read-only, header-only inventory of local GGUF and Safetensors releases."""

import hashlib
import json
import math
import os
import re
from collections import Counter, defaultdict
from pathlib import Path

from . import gguf

TYPES = dict(
    enumerate(
        "F32 F16 Q4_0 Q4_1 - - Q5_0 Q5_1 Q8_0 Q8_1 Q2_K Q3_K Q4_K Q5_K Q6_K Q8_K IQ2_XXS IQ2_XS IQ3_XXS IQ1_S IQ4_NL IQ3_S IQ2_S IQ4_XS I8 I16 I32 I64 F64 IQ1_M BF16".split()
    )
)
SHARD = re.compile(r"^(.*)-(\d{5})-of-(\d{5})$")
LIMIT = 64 * 1024 * 1024


def identity(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:24]


def signature(path: Path) -> str:
    s = path.stat()
    return f"{s.st_dev}:{s.st_ino}:{s.st_size}:{s.st_mtime_ns}"


def metadata(path: Path) -> dict:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > LIMIT:
        raise ValueError(f"无法读取 {path.name}")
    data = json.loads(path.read_bytes())
    if not isinstance(data, dict):
        raise ValueError(path.name)
    return data


def safe_header(path: Path) -> tuple[Counter, int, set]:
    with path.open("rb") as stream:
        size = int.from_bytes(stream.read(8), "little")
        if not 2 <= size <= LIMIT:
            raise ValueError("权重头长度异常")
        header = json.loads(stream.read(size))
    header.pop("__metadata__", None)
    params, offset, types = 0, 0, Counter()
    for item in sorted(header.values(), key=lambda x: x["data_offsets"]):
        start, end = item["data_offsets"]
        shape = item["shape"]
        if (
            start != offset
            or end < start
            or any(type(n) != int or n < 0 for n in shape)
        ):
            raise ValueError("张量偏移或维度异常")
        count = math.prod(shape)
        dtype = item["dtype"]
        bits = re.match(r"^(?:BF|F|I|U)(64|32|16|8|4)", dtype)
        if bits and (end - start) * 8 != count * int(bits[1]):
            raise ValueError("张量长度异常")
        types[dtype] += 1
        params += count
        offset = end
    if not types or offset + size + 8 != path.stat().st_size:
        raise ValueError("文件截断或长度不符")
    return types, params, set(header)


def describe(paths: list[Path], info: dict) -> None:
    first = paths[0]
    parent = first.parent
    issues = info["issues"]
    types = Counter()
    keys = {}
    params = 0
    config = {}
    if first.suffix == ".safetensors":
        try:
            config = metadata(parent / "config.json")
        except (ValueError, OSError):
            issues.append("缺少或无法解析 config.json")
        text = config.get("text_config") or config
        quant = (
            config.get("quantization_config") or text.get("quantization_config") or {}
        )
        info.update(
            architecture=text.get("model_type") or config.get("model_type"),
            context=text.get("max_position_embeddings"),
            experts=text.get("num_experts") or text.get("n_routed_experts"),
            active=text.get("num_experts_per_tok"),
            quant=quant.get("quant_method"),
            bits=quant.get("bits"),
            layers=text.get("num_hidden_layers"),
            heads=text.get("num_key_value_heads") or text.get("num_attention_heads"),
            dim=text.get("head_dim")
            or (text.get("hidden_size", 0) // (text.get("num_attention_heads") or 1)),
        )
        tokens = [
            parent / n
            for n in ("tokenizer.json", "tokenizer.model", "spiece.model", "vocab.json")
        ]
        if not any(
            p.is_file() and not p.is_symlink() and p.stat().st_size for p in tokens
        ):
            issues.append("未找到本地 tokenizer 词表")
        if not (parent / "tokenizer_config.json").is_file():
            issues.append("缺少 tokenizer_config.json")
        for name in ("tokenizer_config.json", "tokenizer.json"):
            if (parent / name).exists():
                try:
                    metadata(parent / name)
                except (ValueError, OSError):
                    issues.append("无法解析 " + name)
    for path in paths:
        if first.suffix == ".gguf":
            counts = {}
            with path.open("rb") as f:
                h = gguf.read_header_from(f, types=counts)
                if not counts or f.tell() >= path.stat().st_size:
                    raise ValueError("GGUF 缺少张量数据")
            params += h["parameters"]
            types.update({TYPES.get(k, f"GGML_{k}"): v for k, v in counts.items()})
            m = h["metadata"]
            if m.get("split.count", len(paths)) != len(paths):
                issues.append("GGUF 分片声明不匹配")
            if path == first:
                summary = gguf.summarize(h)
                arch = summary["architecture"]
                info.update(
                    architecture=arch,
                    context=summary["context_length"],
                    quant=summary["file_type"],
                    experts=m.get(arch + ".expert_count"),
                    active=m.get(arch + ".expert_used_count"),
                    layers=m.get(arch + ".block_count"),
                    heads=m.get(arch + ".attention.head_count_kv"),
                    dim=m.get(arch + ".attention.key_length")
                    or (
                        m.get(arch + ".embedding_length", 0)
                        // (m.get(arch + ".attention.head_count") or 1)
                    ),
                )
        else:
            counts, count, names = safe_header(path)
            if names.intersection(keys):
                issues.append("分片含重复张量")
            keys.update(dict.fromkeys(names, path.name))
            types.update(counts)
            params += count
    if keys:
        idx = parent / (info["name"] + ".safetensors.index.json")
        if idx.exists():
            if metadata(idx)["weight_map"] != keys:
                issues.append("分片索引与实际张量不匹配")
        elif len(paths) > 1:
            issues.append("缺少权重索引")
    info.update(params=params, types=dict(types), tensors=sum(types.values()))
    info["quant"] = info.get("quant") or types.most_common(1)[0][0]


def fingerprint(root: Path, archive: Path) -> dict[Path, tuple[int, int, int]]:
    """Detect new, removed or replaced models and sidecars without opening weights."""
    files = {}
    for base in (root, archive):
        for directory, dirs, names in os.walk(base, followlinks=False):
            folder = Path(directory)
            dirs[:] = [
                d
                for d in dirs
                if not d.startswith(".") and folder / d != root / "AyaHub"
            ]
            for name in names:
                if name.startswith(".") or not name.endswith(
                    (".gguf", ".safetensors", ".json", ".model")
                ):
                    continue
                path = folder / name
                try:
                    stat = path.lstat()
                except FileNotFoundError:
                    continue
                files[path] = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
    return files


def scan(root: Path, archive: Path) -> list[dict]:
    groups = defaultdict(list)
    for prefix, base in (("local", root), ("archive", archive)):
        for directory, dirs, files in os.walk(base, followlinks=False):
            folder = Path(directory)
            dirs[:] = [
                d
                for d in dirs
                if not d.startswith(".") and not (folder == root and d == "AyaHub")
            ]
            for file in files:
                path = folder / file
                if path.is_symlink() or not path.is_file() or file.startswith("."):
                    continue
                if path.suffix not in (".gguf", ".safetensors"):
                    continue
                shard = SHARD.match(path.stem)
                name = shard[1] if shard else path.stem
                groups[
                    prefix,
                    str(folder.relative_to(base)),
                    name,
                    path.suffix,
                    bool(shard),
                ].append(path)
    result = []
    for (prefix, folder, name, ext, split), paths in sorted(groups.items()):
        paths.sort()
        parts = Path(folder).parts
        family = "/".join(parts[: 2 if prefix == "archive" else 1])
        role = next(
            (
                label
                for word, label in (
                    ("mmproj", "视觉"),
                    ("dflash", "DFlash"),
                    ("mtp", "MTP"),
                    ("draft", "草稿"),
                )
                if re.match(word + r"([-_.]|$)", name, re.I)
                or re.match(word + r"([-_.]|$)", Path(folder).name, re.I)
            ),
            "主模型",
        )
        key = identity(json.dumps([prefix, folder, name, ext, split]))
        item = dict(
            id=key,
            name=name,
            format=ext[1:],
            source=prefix,
            folder=folder,
            family=family,
            role=role,
            issues=[],
            size=sum(p.stat().st_size for p in paths),
            files=[
                dict(name=p.name, size=p.stat().st_size, sig=signature(p))
                for p in paths
            ],
        )
        if split:
            matches = [SHARD.fullmatch(p.stem) for p in paths]
            if any(
                int(m[2]) != i or int(m[3]) != len(paths)
                for i, m in enumerate(matches, 1)
            ):
                item["issues"].append(
                    f"分片不完整，找到 {len(paths)} / {int(matches[0][3])}"
                )
        try:
            describe(paths, item)
        except (
            ValueError,
            OSError,
            KeyError,
            TypeError,
            AttributeError,
            IndexError,
            OverflowError,
            RecursionError,
        ) as exc:
            item["issues"].append(f"元数据异常 · {str(exc)[:100]}")
        result.append(item)
    for item in result:
        item["related"] = [
            r["id"]
            for r in result
            if r["family"] == item["family"]
            and item["family"]
            and r["source"] == item["source"]
            and r["role"] != "主模型"
            and item["role"] == "主模型"
        ]
    return result
