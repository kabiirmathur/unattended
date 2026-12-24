"""Model calls, with record and replay.

UA_MODEL picks the model: `ollama/<name>` (local, the default), or `groq/<name>`, `cerebras/<name>`, `gemini/<name>`
(their OpenAI-compatible APIs, free tiers; keys from GROQ_API_KEY, CEREBRAS_API_KEY, GEMINI_API_KEY).

Every reply can be recorded in a cassette, keyed by a hash of everything that shapes it (model, messages, schema,
temperature, seed). In replay mode the eval suite runs with no model at all: free, fast and the same every time,
which is what lets CI gate on scores. A changed prompt changes the key, so replay fails loudly with a cassette
miss instead of quietly scoring something else; re-record with UA_CASSETTE=record.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import threading
import time
from dataclasses import dataclass

import httpx

from . import obs
from .config import ROOT, S

OPENAI_COMPAT = {
    "groq": ("https://api.groq.com/openai/v1", "GROQ_API_KEY"),
    "cerebras": ("https://api.cerebras.ai/v1", "CEREBRAS_API_KEY"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai", "GEMINI_API_KEY"),
}


class CassetteMiss(Exception):
    pass


class QuotaExhausted(Exception):
    """A free tier's daily limit is used up. Runs stop and keep what they recorded; never retried in a loop."""


def _quota_note(text: str) -> str:
    """The provider's own words about the limit, without anything that could identify the account."""
    m = re.search(r"(Limit \d+, Used \d+[^.]*|quotaValue\W+\d+|requests per day[^.]*)", text)
    return m.group(0)[:120] if m else "see the provider's dashboard"


class Fallback:
    """Try models in order; a model whose daily quota is gone is skipped from then on. For the live service,
    not for evals: an eval measures one model at a time."""

    def __init__(self, llms: list):
        self.llms, self.dead = llms, set()
        self.model = "+".join(x.model for x in llms)
        self.mode = llms[0].mode
        self.cassette = llms[0].cassette

    def chat(self, *a, **kw):
        for x in self.llms:
            if x.model in self.dead:
                continue
            try:
                return x.chat(*a, **kw)
            except (QuotaExhausted, RuntimeError):
                self.dead.add(x.model)
        raise QuotaExhausted("every model's quota is used up")


@dataclass
class Reply:
    content: str
    prompt_tokens: int
    completion_tokens: int
    ms: float
    replayed: bool = False


class Cassette:
    """Recorded replies, one gzipped JSON-lines file per suite."""

    def __init__(self, name: str):
        self.path = ROOT / "cassettes" / (re.sub(r"[^A-Za-z0-9._-]+", "_", name) + ".jsonl.gz")  # safe on every OS
        self.items: dict[str, dict] = {}
        self.lock = threading.Lock()
        self.new: list[dict] = []
        self.pending = self.path.with_suffix(".pending")  # each new reply lands here at once: a killed run keeps it
        if self.path.exists():
            with gzip.open(self.path, "rt") as f:
                for line in f:
                    d = json.loads(line)
                    self.items[d["k"]] = d
        if self.pending.exists():
            for line in self.pending.read_text().splitlines():
                try:
                    d = json.loads(line)
                except ValueError:  # a line cut off by a kill
                    continue
                self.items[d["k"]] = d
                self.new.append(d)

    def get(self, k: str) -> dict | None:
        return self.items.get(k)

    def put(self, d: dict) -> None:
        with self.lock:
            self.items[d["k"]] = d
            self.new.append(d)
            self.pending.parent.mkdir(exist_ok=True)
            with open(self.pending, "a") as f:
                f.write(json.dumps(d, sort_keys=True) + "\n")

    def save(self) -> None:
        with self.lock:
            if not self.new:
                return
            self.path.parent.mkdir(exist_ok=True)
            rows = sorted(self.items.values(), key=lambda d: d["k"])
            tmp = self.path.with_suffix(".tmp")
            with gzip.open(tmp, "wt", compresslevel=9) as f:
                for d in rows:
                    f.write(json.dumps(d, sort_keys=True) + "\n")
            os.replace(tmp, self.path)
            self.pending.unlink(missing_ok=True)
            self.new.clear()


class LLM:
    def __init__(self, model: str | None = None, cassette: Cassette | None = None, mode: str | None = None):
        self.model = model or S.model
        self.provider, _, self.name = self.model.partition("/")
        self.cassette = cassette
        self.mode = mode or S.cassette_mode
        self.http = httpx.Client(timeout=120)
        self.calls = self.misses = 0

    def key(self, messages: list, schema: dict | None, temperature: float, seed: int) -> str:
        blob = json.dumps(
            [self.model, messages, schema, round(temperature, 3), seed], sort_keys=True, ensure_ascii=False
        )
        return hashlib.sha256(blob.encode()).hexdigest()[:32]

    def chat(
        self, messages: list, schema: dict | None = None, temperature: float = 0.0, seed: int = 0, tag: str = ""
    ) -> Reply:
        k = self.key(messages, schema, temperature, seed)
        self.calls += 1
        with obs.span(
            "llm.chat", {"llm.model_name": self.model, "llm.tag": tag, "llm.cassette_key": k}, kind="LLM"
        ) as sp:
            hit = self.cassette.get(k) if self.cassette and self.mode in ("replay", "auto") else None
            if hit:
                r = Reply(hit["content"], hit["pt"], hit["ct"], hit["ms"], True)
            elif self.mode == "replay":
                self.misses += 1
                raise CassetteMiss(f"no recording for {tag} ({k}); re-record with UA_CASSETTE=record")
            else:
                r = self._live(messages, schema, temperature, seed)
                if self.cassette and self.mode in ("record", "auto"):
                    self.cassette.put(
                        {
                            "k": k,
                            "content": r.content,
                            "pt": r.prompt_tokens,
                            "ct": r.completion_tokens,
                            "ms": round(r.ms, 1),
                            "tag": tag,
                        }
                    )
            sp.set_attribute("llm.token_count.prompt", r.prompt_tokens)
            sp.set_attribute("llm.token_count.completion", r.completion_tokens)
            sp.set_attribute("llm.replayed", r.replayed)
            sp.set_attribute("llm.recorded_ms", r.ms)
            return r

    def _live(self, messages: list, schema: dict | None, temperature: float, seed: int) -> Reply:
        t = time.perf_counter()
        for attempt in range(6):
            try:
                if self.provider == "ollama":
                    body = {"model": self.name, "messages": messages, "stream": False, "keep_alive": "30m",
                            "options": {"temperature": temperature, "seed": seed, "num_ctx": 4096, "num_predict": 400}}  # fmt: skip
                    if schema:
                        body["format"] = schema
                    j = self.http.post(f"{S.ollama_url}/api/chat", json=body).raise_for_status().json()
                    return Reply(
                        j["message"]["content"],
                        j.get("prompt_eval_count", 0),
                        j.get("eval_count", 0),
                        (time.perf_counter() - t) * 1000,
                    )
                base, keyvar = OPENAI_COMPAT[self.provider]
                body = {"model": self.name, "messages": messages, "temperature": temperature, "max_tokens": 1200}
                if self.provider != "gemini":
                    body["seed"] = seed
                if "gpt-oss" in self.name:
                    body["reasoning_effort"] = "low"  # free tiers count reasoning tokens too
                if schema:
                    body["response_format"] = {"type": "json_object"}
                t = time.perf_counter()  # latency of the attempt that answered, not of rate-limit waits
                r = self.http.post(
                    f"{base}/chat/completions", json=body, headers={"Authorization": f"Bearer {os.environ[keyvar]}"}
                )
                if (
                    r.status_code == 400 and "failed_generation" in r.text
                ):  # Groq refused malformed output: it is still the reply
                    bad = (r.json().get("error") or {}).get("failed_generation") or ""
                    return Reply(bad, 0, 0, (time.perf_counter() - t) * 1000)  # the agent asks it to fix that
                if 400 <= r.status_code < 500 and r.status_code != 429:
                    raise RuntimeError(f"{self.model}: HTTP {r.status_code}: {r.text[:300]}")
                if r.status_code == 429:  # free tiers: a per-minute limit waits; a per-day limit stops the run
                    text = r.text
                    if re.search(r"per day|PerDay|RPD|TPD|daily", text, re.I):
                        raise QuotaExhausted(f"{self.model}: daily free-tier quota used up: {_quota_note(text)}")
                    time.sleep(min(60.0, float(r.headers.get("retry-after", 2 ** (attempt + 1)))))
                    continue
                if r.status_code in (500, 502, 503):  # "high demand": try again shortly
                    time.sleep(2 ** (attempt + 1))
                    continue
                j = r.raise_for_status().json()
                u = j.get("usage") or {}
                content = j["choices"][0]["message"].get("content") or ""
                return Reply(
                    content,
                    u.get("prompt_tokens", 0),
                    u.get("completion_tokens", 0),
                    (time.perf_counter() - t) * 1000,
                )
            except httpx.TransportError:
                time.sleep(1 + attempt)
        raise RuntimeError(f"model {self.model} unavailable after retries")


def embed(texts: list[str], kind: str = "search_query") -> list[list[float]]:
    """nomic-embed-text through Ollama, with its task prefix, cut to 256 dimensions (Matryoshka) and renormalised."""
    r = httpx.post(
        f"{S.ollama_url}/api/embed",
        json={"model": S.embed_model, "input": [f"{kind}: {t}" for t in texts]},
        timeout=300,
    )
    out = []
    for v in r.raise_for_status().json()["embeddings"]:
        v = v[:256]
        n = sum(x * x for x in v) ** 0.5 or 1.0
        out.append([x / n for x in v])
    return out
