"""Embeddings through the local Ollama server, with a cache keyed by model tag and text.

Nothing leaves the station: the only address used is `embedding.ollama_url` (127.0.0.1).
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np

from .core import RegistryError, Repo


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class Ollama:
    def __init__(self, repo: Repo, model: str | None = None):
        emb = repo.config["embedding"]
        self.url = emb["ollama_url"].rstrip("/")
        self.model = model or repo.model
        self.batch = int(emb.get("batch_size", 32))
        self.timeout = int(emb.get("request_timeout_s", 600))
        self.keep_alive = emb.get("keep_alive", "10m")
        self.dimensions = int(emb.get("dimensions", 768))
        self.max_chars = int(emb.get("max_text_chars", 2000))
        self.env_name = emb.get("env_override", "INGREDIENTS_EMBED_MODEL")
        self._checked = False

    def _request(self, path: str, body: dict | None = None, timeout: int | None = None) -> dict:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.url + path, data=data,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise RegistryError(f"Ollama answered {exc.code} on {path}: {detail}") from exc
        except (urllib.error.URLError, OSError) as exc:
            raise RegistryError(f"no Ollama server at {self.url} ({exc}). Start it: ollama serve") from exc

    def check(self) -> None:
        """Fail clearly when the server is down or the model tag is not on this station."""
        if self._checked:
            return
        tags = [m.get("name") for m in self._request("/api/tags", timeout=10).get("models", [])]
        if self.model not in tags and f"{self.model}:latest" not in tags:
            present = ", ".join(sorted(t for t in tags if t)) or "none"
            raise RegistryError(
                f"embedding model {self.model} is not on this station.\n"
                f"  Pull it:  ollama pull {self.model}\n"
                f"  or use a tag you have: {self.env_name}=<tag> (present: {present})")
        self._checked = True

    def embed(self, texts: list[str]) -> np.ndarray:
        self.check()
        out = []
        for i in range(0, len(texts), self.batch):
            chunk = [t[: self.max_chars] for t in texts[i: i + self.batch]]
            data = self._request("/api/embed", {"model": self.model, "input": chunk,
                                                "keep_alive": self.keep_alive})
            vecs = data.get("embeddings")
            if not vecs or len(vecs) != len(chunk):
                raise RegistryError("Ollama returned no embeddings for a batch")
            out.extend(vecs)
        arr = np.asarray(out, dtype=np.float32).reshape(len(out), -1) if out else np.zeros((0, self.dimensions), np.float32)
        return normalise(arr)


def normalise(arr: np.ndarray) -> np.ndarray:
    if arr.size == 0:
        return arr
    norms = np.linalg.norm(arr, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return (arr / norms).astype(np.float32)


class Cache:
    """Vectors by (model, sha256 of text) in `.cache/embeddings.sqlite`, outside git."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.execute("CREATE TABLE IF NOT EXISTS vec (model TEXT, hash TEXT, dim INTEGER, v BLOB, "
                        "PRIMARY KEY (model, hash))")

    def get_many(self, model: str, hashes: list[str]) -> dict[str, np.ndarray]:
        out = {}
        for i in range(0, len(hashes), 500):
            chunk = hashes[i: i + 500]
            q = f"SELECT hash, v FROM vec WHERE model = ? AND hash IN ({','.join('?' * len(chunk))})"
            for h, blob in self.db.execute(q, [model, *chunk]):
                out[h] = np.frombuffer(blob, dtype=np.float32)
        return out

    def put_many(self, model: str, items: list[tuple[str, np.ndarray]]) -> None:
        self.db.executemany("INSERT OR REPLACE INTO vec VALUES (?, ?, ?, ?)",
                            [(model, h, int(v.shape[0]), v.astype(np.float32).tobytes()) for h, v in items])
        self.db.commit()

    def close(self) -> None:
        self.db.close()


def embed_cached(embedder, cache: Cache | None, texts: list[str], progress=None) -> np.ndarray:
    """Vectors for texts, embedding only those the cache lacks."""
    hashes = [text_hash(t) for t in texts]
    have = cache.get_many(embedder.model, list(set(hashes))) if cache else {}
    missing = [(h, t) for h, t in dict(zip(hashes, texts)).items() if h not in have]
    step = max(1, getattr(embedder, "batch", 32)) * 4
    for i in range(0, len(missing), step):
        part = missing[i: i + step]
        vecs = embedder.embed([t for _, t in part])
        new = list(zip([h for h, _ in part], vecs))
        if cache:
            cache.put_many(embedder.model, new)
        have.update(dict(new))
        if progress:
            progress(min(i + step, len(missing)), len(missing))
    if not texts:
        return np.zeros((0, 0), np.float32)
    return np.vstack([have[h] for h in hashes]).astype(np.float32)
