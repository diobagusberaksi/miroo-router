"""
Miroo Router — local AI gateway v4
Aggressive key rotator (fail=2 skip + auto-recovery)
Dynamic model discovery from /models endpoint
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, AsyncIterator, Optional, Union

import httpx
import yaml
from pydantic import BaseModel, field_validator

logger = logging.getLogger("miroo_router")

# ── data models ──
class ModelConfig(BaseModel):
    name: str
    alias: Optional[str] = None
    rpm: int = 9999
    tpm: int = 999999

class ProviderConfig(BaseModel):
    name: str
    base_url: str
    api_key: Union[str, list[str]] = ""
    models: list[ModelConfig] = []
    weight: int = 100
    timeout: int = 60
    credit_check: bool = False
    auto_discover: bool = True  # ← dynamic discovery on/off

    @field_validator("api_key", mode="before")
    @classmethod
    def _ensure_list(cls, v):
        if isinstance(v, str):
            if not v.strip():
                return []
            return [v.strip()]
        return v or []

    def all_keys(self) -> list[str]:
        return self.api_key if isinstance(self.api_key, list) else [self.api_key] if self.api_key else []

class Settings(BaseModel):
    health_check_interval: int = 30
    slow_threshold: int = 15
    failure_threshold: int = 2
    max_retries: int = 3
    retry_backoff: int = 2
    default_model_alias: str = "deepseek"
    host: str = "0.0.0.0"
    port: int = 8765
    log_level: str = "INFO"
    circuit_halfopen_after: int = 60
    discover_ttl: int = 300  # cached model list TTL (detik)

class RouterConfig(BaseModel):
    providers: list[ProviderConfig]
    settings: Settings = Settings()

    @classmethod
    def from_yaml(cls, path: str | Path) -> "RouterConfig":
        with open(path) as f:
            data = yaml.safe_load(f)
        return cls.model_validate(data)

    def to_yaml(self, path: str | Path):
        with open(path, "w") as f:
            yaml.dump(self.model_dump(mode="json"), f, default_flow_style=False, sort_keys=False)

# ── circuit breaker ──
class CBState(Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"

@dataclass
class CircuitBreaker:
    failures: int = 0
    successes: int = 0
    state: CBState = CBState.CLOSED
    opened_at: float = 0.0

    def record_success(self):
        self.successes += 1
        self.failures = max(0, self.failures - 1)
        if self.state == CBState.HALF_OPEN:
            self.state = CBState.CLOSED
            self.opened_at = 0.0
            logger.info("Circuit CLOSED")

    def record_failure(self):
        self.failures += 1
        if self.failures >= 2 and self.state == CBState.CLOSED:
            self.state = CBState.OPEN
            self.opened_at = time.monotonic()
            logger.warning("Circuit OPENED")

    def tick(self, halfopen_after: int) -> bool:
        if self.state == CBState.OPEN:
            if time.monotonic() - self.opened_at > halfopen_after:
                self.state = CBState.HALF_OPEN
                logger.info("Circuit HALF_OPEN")
                return True
            return False
        return True

    @property
    def failure_rate(self) -> float:
        total = self.successes + self.failures
        return self.failures / total if total else 0.0

# ── aggressive key rotator ──
@dataclass
class KeyRotator:
    keys: list[str]
    key_idx: int = 0
    key_failures: dict[int, int] = field(default_factory=dict)
    key_banned_until: dict[int, float] = field(default_factory=dict)
    FAIL_THRESHOLD: int = 2
    BAN_TIME: float = 30.0  # detik

    def next(self) -> str:
        n = len(self.keys)
        if n == 0:
            return ""
        now = time.monotonic()
        tries = 0
        while tries < n:
            idx = self.key_idx % n
            banned_until = self.key_banned_until.get(idx, 0)
            if now < banned_until:
                self.key_idx = (idx + 1) % n
                tries += 1
                continue
            fails = self.key_failures.get(idx, 0)
            if fails < self.FAIL_THRESHOLD:
                self.key_idx = (idx + 1) % n
                return self.keys[idx]
            # ban key yang kebanyakan fail
            self.key_banned_until[idx] = now + self.BAN_TIME
            self.key_failures[idx] = 0
            logger.warning(f"Key #{idx} BANNED for {int(self.BAN_TIME)}s")
            self.key_idx = (idx + 1) % n
            tries += 1
        # semua key banned → pakai yang paling lama expirasi
        earliest = min(range(n), key=lambda i: self.key_banned_until.get(i, 0))
        return self.keys[earliest]

    def record_key_failure(self, key: str):
        try:
            idx = self.keys.index(key)
            self.key_failures[idx] = self.key_failures.get(idx, 0) + 1
            if self.key_failures[idx] >= self.FAIL_THRESHOLD:
                self.key_banned_until[idx] = time.monotonic() + self.BAN_TIME
                self.key_failures[idx] = 0
                logger.warning(f"Key #{idx} INSTANT BAN (fail >= {self.FAIL_THRESHOLD})")
        except ValueError:
            pass

    def record_key_success(self, key: str):
        try:
            idx = self.keys.index(key)
            self.key_failures[idx] = max(0, self.key_failures.get(idx, 0) - 1)
            # clear ban kalau key jadi healthy lagi
            if idx in self.key_banned_until and time.monotonic() > self.key_banned_until[idx]:
                del self.key_banned_until[idx]
        except ValueError:
            pass

    def unban_all(self):
        """Reset semua ban (dipanggil dari health check sukses)."""
        if self.key_banned_until:
            self.key_banned_until.clear()
            self.key_failures.clear()
            logger.info("All keys unbanned")

    @property
    def banned_count(self) -> int:
        now = time.monotonic()
        return sum(1 for t in self.key_banned_until.values() if now < t)

# ── discovered model registry ──
@dataclass
class DiscoveredModel:
    name: str
    provider: str
    last_seen: float

# ── provider state ──
@dataclass
class ProviderState:
    cfg: ProviderConfig
    healthy: bool = True
    last_failures: int = 0
    last_latency: float = 0.0
    last_checked: float = 0.0
    requests_total: int = 0
    requests_failed: int = 0
    credit_remaining: Optional[float] = None
    circuit: CircuitBreaker = field(default_factory=CircuitBreaker)
    rotator: KeyRotator = field(default_factory=lambda: KeyRotator(keys=[]))
    discovered_models: dict[str, DiscoveredModel] = field(default_factory=dict)
    discover_at: float = 0.0

    @property
    def score(self) -> float:
        lat = self.last_latency or 0.1
        fail_penalty = 9999.0 if not self.healthy else (self.circuit.failure_rate * 10)
        weight_bonus = max(1, self.cfg.weight) / 100.0
        key_bonus = len(self.cfg.all_keys()) / 10.0
        disc_bonus = len(self.discovered_models) / 100.0
        return (lat + fail_penalty) / (weight_bonus + key_bonus + disc_bonus)

    def all_model_names(self) -> set[str]:
        """Return union of manual + discovered model names."""
        manual = set(m.name for m in self.cfg.models)
        manual.update(m.alias for m in self.cfg.models if m.alias)
        disc = set(self.discovered_models.keys())
        return manual | disc

# ── request queue ──
@dataclass
class QueuedRequest:
    body: dict[str, Any]
    stream: bool
    preferred_alias: Optional[str]
    future: asyncio.Future
    enqueued_at: float = field(default_factory=time.monotonic)

# ── router core ──
class MirooRouter:
    def __init__(self, config: RouterConfig):
        self.cfg = config
        self.providers: dict[str, ProviderState] = {}
        for p in config.providers:
            ks = p.all_keys()
            self.providers[p.name] = ProviderState(
                cfg=p,
                rotator=KeyRotator(keys=ks),
            )
        self.alias_map: dict[str, list[str]] = {}
        self._build_alias_map()
        self._lock = asyncio.Lock()
        self._queue: asyncio.Queue[QueuedRequest] = asyncio.Queue()
        self._queue_worker: Optional[asyncio.Task] = None

    def _build_alias_map(self):
        for p in self.cfg.providers:
            for m in p.models:
                alias = m.alias or m.name
                self.alias_map.setdefault(alias, []).append(p.name)
                self.alias_map.setdefault(m.name, []).append(p.name)

    # ── lifecycle ──
    async def start_queue_worker(self):
        if self._queue_worker is None or self._queue_worker.done():
            self._queue_worker = asyncio.create_task(self._process_queue())
            logger.info("Queue worker started")

    async def stop_queue_worker(self):
        if self._queue_worker:
            self._queue_worker.cancel()
            try:
                await self._queue_worker
            except asyncio.CancelledError:
                pass
            self._queue_worker = None

    async def _process_queue(self):
        while True:
            req = await self._queue.get()
            try:
                if req.stream:
                    req.future.set_exception(RuntimeError("Streaming ga support queue"))
                else:
                    result = await self._try_chat(req.body, req.preferred_alias, stream=False)
                    req.future.set_result(result)
            except Exception as exc:
                if not req.future.done():
                    req.future.set_exception(exc)
            finally:
                self._queue.task_done()

    # ── health check + model discovery ──
    async def health_check_all(self):
        tasks = [self._check_one(name) for name in self.providers]
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _discover_models(self, state: ProviderState, key: str):
        """Fetch /models dari provider, cache discovered names."""
        if not state.cfg.auto_discover:
            return
        now = time.monotonic()
        if now - state.discover_at < self.cfg.settings.discover_ttl:
            return
        url = f"{state.cfg.base_url.rstrip('/')}/models"
        try:
            async with httpx.AsyncClient(timeout=state.cfg.timeout) as client:
                r = await client.get(url, headers={"Authorization": f"Bearer {key}"})
                if r.status_code == 200:
                    data = r.json()
                    discovered = {}
                    for item in data.get("data", data if isinstance(data, list) else []):
                        name = item.get("id") or item.get("name")
                        if name and isinstance(name, str):
                            discovered[name] = DiscoveredModel(
                                name=name, provider=state.cfg.name, last_seen=now
                            )
                    state.discovered_models = discovered
                    state.discover_at = now
                    logger.info(f"Discovered {len(discovered)} models from {state.cfg.name}")
        except Exception as exc:
            logger.debug(f"Model discovery failed for {state.cfg.name}: {exc}")

    async def _check_one(self, name: str):
        state = self.providers[name]
        cfg = state.cfg
        halfopen = self.cfg.settings.circuit_halfopen_after

        if state.circuit.state == CBState.OPEN and not state.circuit.tick(halfopen):
            return

        any_ok = False
        best_latency = 9999.0
        first_key = None

        for key in cfg.all_keys():
            test_url = f"{cfg.base_url.rstrip('/')}/models"
            start = time.monotonic()
            try:
                async with httpx.AsyncClient(timeout=cfg.timeout + 2) as client:
                    r = await client.get(test_url, headers={"Authorization": f"Bearer {key}"})
                    latency = time.monotonic() - start
                    best_latency = min(best_latency, latency)

                    if r.status_code == 429:
                        state.rotator.record_key_failure(key)
                    elif r.status_code >= 400:
                        state.rotator.record_key_failure(key)
                    else:
                        any_ok = True
                        state.rotator.record_key_success(key)
                        if first_key is None:
                            first_key = key

                    if cfg.credit_check:
                        try:
                            state.credit_remaining = float(r.headers.get("x-ratelimit-remaining-tokens", 0))
                        except Exception:
                            pass
            except Exception:
                state.rotator.record_key_failure(key)

        state.last_latency = best_latency if any_ok else 0.0
        state.last_checked = time.monotonic()

        if any_ok:
            state.healthy = True
            state.last_failures = max(0, state.last_failures - 1)
            state.circuit.record_success()
            state.rotator.unban_all() if state.rotator.banned_count > 0 else None
            # discover models pakai key pertama yang works
            if first_key:
                await self._discover_models(state, first_key)
        else:
            state.last_failures += 1
            state.healthy = False
            state.circuit.record_failure()
            if state.last_failures >= self.cfg.settings.failure_threshold:
                logger.warning(f"Provider {name} flagged UNHEALTHY")

    # ── routing logic (manual + discovered) ──
    def _candidates_for_alias(self, alias: str) -> list[tuple[ProviderState, str, str]]:
        """Return list of (ProviderState, model_name_for_request, display_name) sorted by score."""
        alias = alias or self.cfg.settings.default_model_alias
        results = []
        seen = set()

        # 1. Manual aliases dulu (static config = priority)
        for prov_name in self.alias_map.get(alias, []):
            state = self.providers.get(prov_name)
            if not state:
                continue
            if not state.circuit.tick(self.cfg.settings.circuit_halfopen_after):
                continue
            for m in state.cfg.models:
                if (m.alias == alias) or (m.name == alias):
                    key = (prov_name, m.name)
                    if key not in seen:
                        seen.add(key)
                        results.append((state, m.name, m.alias or m.name))

        # 2. Discovered models → pakai exact name dari discovery
        for prov_name, state in self.providers.items():
            if not state.circuit.tick(self.cfg.settings.circuit_halfopen_after):
                continue
            if alias in state.discovered_models:
                key = (prov_name, alias)
                if key not in seen:
                    seen.add(key)
                    results.append((state, alias, alias))

        # 3. Manual fallback: alias match di semua provider
        for name, state in sorted(self.providers.items(), key=lambda x: x[1].score):
            if not state.circuit.tick(self.cfg.settings.circuit_halfopen_after):
                continue
            for m in state.cfg.models:
                if (m.alias == alias) or (m.name == alias):
                    key = (name, m.name)
                    if key not in seen:
                        seen.add(key)
                        results.append((state, m.name, m.alias or m.name))

        results.sort(key=lambda x: x[0].score)
        return results

    # ── retry wrapper ──
    async def _try_chat(self, body: dict, preferred: Optional[str], stream: bool):
        alias = preferred or body.get("model") or self.cfg.settings.default_model_alias
        candidates = self._candidates_for_alias(alias)

        if not candidates:
            raise ProviderError(f"No available provider for model '{alias}'")

        last_exc = None
        max_retry = self.cfg.settings.max_retries
        backoff = self.cfg.settings.retry_backoff

        for attempt, (state, real_name, display_name) in enumerate(candidates):
            retries = min(max_retry, len(candidates) - attempt - 1)
            for r in range(retries + 1):
                try:
                    logger.info(f"Attempt {alias} -> {state.cfg.name}/{real_name} (try {r+1})")
                    if stream:
                        return self.stream_request(state, real_name, body)
                    return await self.non_stream_request(state, real_name, body)
                except RateLimitedError as exc:
                    last_exc = exc
                    if len(state.cfg.all_keys()) > 1:
                        logger.warning(f"Rate limit {state.cfg.name}, rotate key")
                        continue
                    wait = backoff * (2 ** r)
                    logger.warning(f"Rate limit {state.cfg.name}, backoff {wait}s")
                    await asyncio.sleep(wait)
                    state.circuit.record_failure()
                except ProviderError as exc:
                    last_exc = exc
                    state.circuit.record_failure()
                    break
                except Exception as exc:
                    last_exc = exc
                    state.circuit.record_failure()
                    break

        raise ProviderError(f"Semua provider gagal untuk '{alias}'. Last: {last_exc}")

    # ── public interface ──
    async def chat(self, body: dict, *, stream: bool = False, preferred_alias: Optional[str] = None):
        return await self._try_chat(body, preferred_alias, stream)

    async def enqueue_chat(self, body: dict, preferred_alias: Optional[str] = None) -> asyncio.Future:
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        req = QueuedRequest(body=body, stream=False, preferred_alias=preferred_alias, future=fut)
        await self._queue.put(req)
        return fut

    # ── proxy helpers ──
    async def stream_request(self, state: ProviderState, model_name: str, body: dict) -> AsyncIterator[str]:
        base = state.cfg.base_url.rstrip("/")
        url = f"{base}/chat/completions"
        key = state.rotator.next()
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://squareguy.xyz",
            "X-Title": "MirooRouter",
        }
        payload = {**body, "model": model_name}

        start = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=state.cfg.timeout) as client:
                async with client.stream("POST", url, headers=headers, json=payload) as resp:
                    latency = time.monotonic() - start
                    state.last_latency = latency

                    if resp.status_code == 429:
                        state.rotator.record_key_failure(key)
                        state.circuit.record_failure()
                        raise RateLimitedError(f"Rate limited on {state.cfg.name}")
                    if resp.status_code == 401:
                        state.rotator.record_key_failure(key)
                        state.circuit.record_failure()
                        raise ProviderError(f"Key invalid for {state.cfg.name}")
                    if resp.status_code >= 500:
                        state.circuit.record_failure()
                        raise ProviderError(f"Provider {state.cfg.name} HTTP {resp.status_code}")
                    resp.raise_for_status()

                    state.requests_total += 1
                    state.rotator.record_key_success(key)
                    state.circuit.record_success()
                    async for chunk in resp.aiter_text():
                        yield chunk
        except httpx.HTTPStatusError:
            state.requests_failed += 1
            state.circuit.record_failure()
            raise
        except Exception:
            state.requests_failed += 1
            raise

    async def non_stream_request(self, state: ProviderState, model_name: str, body: dict) -> dict:
        base = state.cfg.base_url.rstrip("/")
        url = f"{base}/chat/completions"
        key = state.rotator.next()
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://squareguy.xyz",
            "X-Title": "MirooRouter",
        }
        payload = {**body, "model": model_name}

        start = time.monotonic()
        async with httpx.AsyncClient(timeout=state.cfg.timeout) as client:
            resp = await client.post(url, headers=headers, json=payload)
            latency = time.monotonic() - start
            state.last_latency = latency

            if resp.status_code == 429:
                state.rotator.record_key_failure(key)
                state.circuit.record_failure()
                raise RateLimitedError(f"Rate limited on {state.cfg.name}")
            if resp.status_code == 401:
                state.rotator.record_key_failure(key)
                state.circuit.record_failure()
                raise ProviderError(f"Key invalid for {state.cfg.name}")
            if resp.status_code >= 500:
                state.circuit.record_failure()
                raise ProviderError(f"Provider {state.cfg.name} HTTP {resp.status_code}")
            resp.raise_for_status()

            state.requests_total += 1
            state.rotator.record_key_success(key)
            state.circuit.record_success()
            return resp.json()

    def list_all_models(self) -> list[dict]:
        """Union of manual + discovered models untuk /v1/models."""
        models = []
        seen = set()
        for state in self.providers.values():
            # manual
            for m in state.cfg.models:
                aid = m.alias or m.name
                if aid not in seen:
                    seen.add(aid)
                    models.append({"id": aid, "object": "model", "owned_by": state.cfg.name})
            # discovered
            for name in state.discovered_models:
                if name not in seen:
                    seen.add(name)
                    models.append({"id": name, "object": "model", "owned_by": state.cfg.name})
        return models

    def stats(self) -> dict:
        return {
            name: {
                "healthy": s.healthy,
                "circuit": s.circuit.state.value,
                "last_latency": round(s.last_latency, 3),
                "last_failures": s.last_failures,
                "requests_total": s.requests_total,
                "requests_failed": s.requests_failed,
                "credit_remaining": s.credit_remaining,
                "keys": len(s.cfg.all_keys()),
                "banned_keys": s.rotator.banned_count,
                "active_key_index": s.rotator.key_idx,
                "score": round(s.score, 3),
                "discovered": len(s.discovered_models),
                "models": [{"name": m.name, "alias": m.alias or m.name} for m in s.cfg.models],
            }
            for name, s in self.providers.items()
        }


class ProviderError(Exception):
    pass

class RateLimitedError(ProviderError):
    pass
