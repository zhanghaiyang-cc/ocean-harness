"""Langfuse tracing: dual-protocol writer (v3 ingestion / v4 OTLP) + trace reader.

The pipeline produces its trace after each stage finishes, so spans are reported
post-hoc with explicit start/end times derived from ``route_trace`` instead of
relying on the SDK's "now" timestamps. Both the legacy ingestion API (v3) and the
OTLP endpoint (v4) are supported because the target server version is not fixed.
"""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
from loguru import logger

from app.core.config import settings

FLAVOR_V3 = "v3"
FLAVOR_V4 = "v4"

OBSERVATION_TYPES = ("span", "generation", "event")


class LangfuseError(RuntimeError):
    pass


class LangfuseNotConfigured(LangfuseError):
    pass


class LangfuseNotFound(LangfuseError):
    pass


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime | None) -> str:
    if value is None:
        return _now().isoformat().replace("+00:00", "Z")
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _unix_nano(value: datetime | None) -> str:
    moment = value or _now()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return str(int(moment.timestamp() * 1_000_000_000))


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _latency_ms(started: Any, ended: Any, fallback: Any = None) -> int:
    start = _parse_time(started)
    end = _parse_time(ended)
    if start is not None and end is not None:
        return max(0, int((end - start).total_seconds() * 1000))
    try:
        seconds = float(fallback)
    except (TypeError, ValueError):
        return 0
    # Langfuse reports latency in seconds; values above 10k are already ms.
    return int(seconds * 1000) if seconds < 10_000 else int(seconds)


def _clip_text(value: Any, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        try:
            value = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            value = str(value)
    return value if len(value) <= limit else value[:limit] + "…(truncated)"


def _json_safe(value: Any) -> Any:
    try:
        json.dumps(value, ensure_ascii=False, default=str)
        return value
    except (TypeError, ValueError):
        return str(value)


@dataclass
class TraceObservation:
    id: str
    name: str
    type: str = "span"
    parent_id: str = ""
    start_time: datetime | None = None
    end_time: datetime | None = None
    input: Any = None
    output: Any = None
    metadata: dict[str, Any] = field(default_factory=dict)
    model: str = ""
    usage: dict[str, int] = field(default_factory=dict)
    cost: float = 0.0
    level: str = "DEFAULT"
    status_message: str = ""

    def __post_init__(self) -> None:
        if self.type not in OBSERVATION_TYPES:
            self.type = "span"
        if not self.id or len(self.id) != 16:
            self.id = uuid.uuid4().hex[:16]
        self.start_time = self.start_time or _now()
        if self.type != "event" and self.end_time is None:
            self.end_time = self.start_time


@dataclass
class TraceRecord:
    trace_id: str
    name: str = "chat_request"
    session_id: str = ""
    user_id: str = ""
    input: Any = None
    output: Any = None
    metadata: dict[str, Any] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    start_time: datetime | None = None
    end_time: datetime | None = None
    observations: list[TraceObservation] = field(default_factory=list)


class LangfuseClient:
    def __init__(
        self,
        *,
        host: str,
        public_key: str,
        secret_key: str,
        timeout: float = 5.0,
        flavor: str = "auto",
    ) -> None:
        self.host = (host or "").rstrip("/")
        token = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()
        self._http = httpx.AsyncClient(
            base_url=self.host,
            timeout=timeout,
            trust_env=False,
            headers={
                "Authorization": f"Basic {token}",
                "Content-Type": "application/json",
            },
        )
        pinned = (flavor or "").strip().lower()
        self._flavor = pinned if pinned in {FLAVOR_V3, FLAVOR_V4} else ""
        self._lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._http.aclose()

    @property
    def flavor(self) -> str:
        return self._flavor

    async def detect_flavor(self, *, refresh: bool = False) -> str:
        if self._flavor and not refresh:
            return self._flavor
        async with self._lock:
            if self._flavor and not refresh:
                return self._flavor
            self._flavor = await self._probe_flavor()
            return self._flavor

    async def _probe_flavor(self) -> str:
        probe_id = "0" * 32
        try:
            response = await self._http.get(
                "/api/public/v2/observations",
                params={"traceId": probe_id, "limit": 1},
            )
            if response.status_code in (401, 403):
                raise LangfuseError("Langfuse 鉴权失败，请检查 public/secret key")
            if response.status_code != 404:
                return FLAVOR_V4
        except httpx.HTTPError as exc:
            raise LangfuseError(f"无法连接 Langfuse：{exc}") from exc

        try:
            response = await self._http.get("/api/public/traces", params={"limit": 1})
            if response.status_code in (401, 403):
                raise LangfuseError("Langfuse 鉴权失败，请检查 public/secret key")
            if response.status_code != 404:
                return FLAVOR_V3
        except httpx.HTTPError as exc:
            raise LangfuseError(f"无法连接 Langfuse：{exc}") from exc

        raise LangfuseError("无法识别 Langfuse 服务端版本（v3/v4 探测均失败）")

    async def probe(self) -> dict[str, Any]:
        """Best-effort connectivity check used at startup; never raises."""
        try:
            flavor = await self.detect_flavor(refresh=True)
            return {"ok": True, "host": self.host, "flavor": flavor}
        except LangfuseError as exc:
            return {"ok": False, "host": self.host, "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - diagnostics must not break startup
            return {"ok": False, "host": self.host, "error": str(exc)[:200]}

    # ---------------------------------------------------------------- write

    async def write(self, record: TraceRecord) -> None:
        flavor = await self.detect_flavor()
        if flavor == FLAVOR_V4:
            path = "/api/public/otel/v1/traces"
            payload = _otlp_payload(record)
            headers = {"x-langfuse-ingestion-version": "4"}
        else:
            path = "/api/public/ingestion"
            payload = _ingestion_payload(record)
            headers = {}
        try:
            response = await self._http.post(path, json=payload, headers=headers)
        except httpx.HTTPError as exc:
            raise LangfuseError(f"Langfuse 上报失败：{exc}") from exc
        if response.status_code >= 400:
            raise LangfuseError(
                f"Langfuse 上报失败（HTTP {response.status_code}）：{response.text[:200]}"
            )

    # ---------------------------------------------------------------- read

    async def read_trace(self, trace_id: str) -> dict[str, Any]:
        flavor = await self.detect_flavor()
        if flavor == FLAVOR_V4:
            observations = await self._read_v4_observations(trace_id)
            return _normalize_v4(trace_id, observations)
        return await self._read_v3_trace(trace_id)

    async def _read_v4_observations(self, trace_id: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        page = 1
        while page <= 5:
            try:
                response = await self._http.get(
                    "/api/public/v2/observations",
                    params={"traceId": trace_id, "limit": 100, "page": page},
                )
            except httpx.HTTPError as exc:
                raise LangfuseError(f"读取 Langfuse trace 失败：{exc}") from exc
            if response.status_code == 404:
                raise LangfuseNotFound("Langfuse 中找不到该 trace")
            if response.status_code >= 400:
                raise LangfuseError(
                    f"读取 Langfuse trace 失败（HTTP {response.status_code}）：{response.text[:200]}"
                )
            data = response.json()
            batch = _extract_rows(data)
            rows.extend(batch)
            meta = data.get("meta") if isinstance(data, dict) else None
            total_pages = meta.get("totalPages") if isinstance(meta, dict) else None
            if not batch:
                break
            if isinstance(total_pages, int):
                if page >= total_pages:
                    break
            elif len(batch) < 100:
                break
            page += 1
        return rows

    async def _read_v3_trace(self, trace_id: str) -> dict[str, Any]:
        try:
            response = await self._http.get(f"/api/public/traces/{trace_id}")
        except httpx.HTTPError as exc:
            raise LangfuseError(f"读取 Langfuse trace 失败：{exc}") from exc
        if response.status_code == 404:
            raise LangfuseNotFound("Langfuse 中找不到该 trace")
        if response.status_code >= 400:
            raise LangfuseError(
                f"读取 Langfuse trace 失败（HTTP {response.status_code}）：{response.text[:200]}"
            )
        return _normalize_v3(trace_id, response.json())


def _extract_rows(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [row for row in data if isinstance(row, dict)]
    if not isinstance(data, dict):
        return []
    for key in ("data", "observations", "items"):
        rows = data.get(key)
        if isinstance(rows, list):
            return [row for row in rows if isinstance(row, dict)]
    return []


def _normalize_observation(row: dict[str, Any]) -> dict[str, Any]:
    obs_type = str(row.get("type") or "SPAN").lower()
    if obs_type not in OBSERVATION_TYPES:
        obs_type = "span"
    usage = row.get("usageDetails") or row.get("usage") or {}
    usage_out: dict[str, int] = {}
    if isinstance(usage, dict):
        for key, value in usage.items():
            try:
                usage_out[str(key)] = int(value or 0)
            except (TypeError, ValueError):
                continue
    cost = row.get("totalCost")
    if cost is None:
        details = row.get("costDetails") or {}
        if isinstance(details, dict):
            cost = details.get("total")
    try:
        cost_value = float(cost or 0)
    except (TypeError, ValueError):
        cost_value = 0.0
    metadata = row.get("metadata")
    return {
        "id": str(row.get("id") or ""),
        "parent_id": str(row.get("parentObservationId") or row.get("parent_id") or ""),
        "type": obs_type,
        "name": str(row.get("name") or ""),
        "start_time": _parse_time(row.get("startTime") or row.get("start_time")),
        "end_time": _parse_time(row.get("endTime") or row.get("end_time")),
        "latency_ms": _latency_ms(
            row.get("startTime") or row.get("start_time"),
            row.get("endTime") or row.get("end_time"),
            row.get("latency"),
        ),
        "level": str(row.get("level") or "DEFAULT").upper(),
        "status_message": str(row.get("statusMessage") or ""),
        "model": str(row.get("model") or ""),
        "input": row.get("input"),
        "output": row.get("output"),
        "metadata": metadata if isinstance(metadata, dict) else {},
        "usage": usage_out,
        "cost": cost_value,
    }


def _root_observation(observations: list[dict[str, Any]]) -> dict[str, Any]:
    roots = [row for row in observations if not row.get("parent_id")]
    pool = roots or observations
    return min(pool, key=lambda row: row.get("start_time") or _now())


def _normalize_v4(trace_id: str, raw_rows: list[dict[str, Any]]) -> dict[str, Any]:
    observations = [_normalize_observation(row) for row in raw_rows]
    observations.sort(key=lambda row: row.get("start_time") or _now())
    root = _root_observation(observations) if observations else {}
    total_cost = sum(float(row.get("cost") or 0) for row in observations)
    return {
        "trace_id": trace_id,
        "name": str(root.get("name") or "chat_request"),
        "session_id": str((raw_rows[0].get("sessionId") if raw_rows else "") or ""),
        "user_id": str((raw_rows[0].get("userId") if raw_rows else "") or ""),
        "timestamp": root.get("start_time"),
        "latency_ms": root.get("latency_ms") or 0,
        "total_cost": total_cost,
        "input": root.get("input"),
        "output": root.get("output"),
        "metadata": root.get("metadata") or {},
        "observations": observations,
    }


def _normalize_v3(trace_id: str, data: Any) -> dict[str, Any]:
    trace = data if isinstance(data, dict) else {}
    raw_observations = trace.get("observations")
    observations = [
        _normalize_observation(row)
        for row in (raw_observations if isinstance(raw_observations, list) else [])
        if isinstance(row, dict)
    ]
    observations.sort(key=lambda row: row.get("start_time") or _now())
    metadata = trace.get("metadata")
    try:
        total_cost = float(trace.get("totalCost") or trace.get("total_cost") or 0)
    except (TypeError, ValueError):
        total_cost = 0.0
    return {
        "trace_id": trace_id,
        "name": str(trace.get("name") or "chat_request"),
        "session_id": str(trace.get("sessionId") or trace.get("session_id") or ""),
        "user_id": str(trace.get("userId") or trace.get("user_id") or ""),
        "timestamp": _parse_time(trace.get("timestamp")),
        "latency_ms": _latency_ms(None, None, trace.get("latency")),
        "total_cost": total_cost,
        "input": trace.get("input"),
        "output": trace.get("output"),
        "metadata": metadata if isinstance(metadata, dict) else {},
        "observations": observations,
    }


# ---------------------------------------------------------------- payloads


def _any_value(value: Any) -> dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, (dict, list)):
        return {"stringValue": json.dumps(value, ensure_ascii=False, default=str)}
    return {"stringValue": str(value)}


def _attrs(**items: Any) -> list[dict[str, Any]]:
    return [
        {"key": key, "value": _any_value(value)}
        for key, value in items.items()
        if value is not None and value != ""
    ]


def _metadata_attrs(metadata: dict[str, Any], prefix: str) -> list[dict[str, Any]]:
    attrs: list[dict[str, Any]] = []
    for key, value in metadata.items():
        if value is None:
            continue
        attrs.append({"key": f"{prefix}.{key}", "value": _any_value(value)})
    return attrs


def _usage_attrs(usage: dict[str, int]) -> list[dict[str, Any]]:
    return [
        {"key": f"langfuse.observation.usage_details.{key}", "value": {"intValue": str(value)}}
        for key, value in usage.items()
        if value
    ]


def _otlp_span(
    *,
    trace_id: str,
    span_id: str,
    parent_id: str,
    name: str,
    obs_type: str,
    start_time: datetime | None,
    end_time: datetime | None,
    attributes: list[dict[str, Any]],
    level: str = "DEFAULT",
) -> dict[str, Any]:
    span: dict[str, Any] = {
        "traceId": trace_id,
        "spanId": span_id,
        "name": name,
        "kind": 1,
        "startTimeUnixNano": _unix_nano(start_time),
        "endTimeUnixNano": _unix_nano(end_time or start_time),
        "attributes": [
            {"key": "langfuse.observation.type", "value": {"stringValue": obs_type}},
            *attributes,
        ],
        "status": {"code": 2 if level == "ERROR" else 0},
    }
    if parent_id:
        span["parentSpanId"] = parent_id
    return span


def _otlp_payload(record: TraceRecord) -> dict[str, Any]:
    root_id = uuid.uuid4().hex[:16]
    spans: list[dict[str, Any]] = [
        _otlp_span(
            trace_id=record.trace_id,
            span_id=root_id,
            parent_id="",
            name=record.name,
            obs_type="span",
            start_time=record.start_time,
            end_time=record.end_time,
            attributes=[
                *_attrs(
                    **{
                        "langfuse.trace.name": record.name,
                        "langfuse.session.id": record.session_id,
                        "langfuse.user.id": record.user_id,
                        "langfuse.trace.input": _clip_text(record.input, settings.langfuse_max_chars),
                        "langfuse.trace.output": _clip_text(
                            record.output, settings.langfuse_max_chars
                        ),
                        "langfuse.observation.input": _clip_text(
                            record.input, settings.langfuse_max_chars
                        ),
                        "langfuse.observation.output": _clip_text(
                            record.output, settings.langfuse_max_chars
                        ),
                        "langfuse.trace.environment": settings.env,
                    }
                ),
                *_metadata_attrs(record.metadata, "langfuse.trace.metadata"),
                *_metadata_attrs(record.metadata, "langfuse.observation.metadata"),
            ],
        )
    ]
    known_ids = {root_id, *(observation.id for observation in record.observations)}
    for observation in record.observations:
        parent_id = observation.parent_id if observation.parent_id in known_ids else root_id
        attributes: list[dict[str, Any]] = []
        attributes.extend(
            _attrs(
                **{
                    "langfuse.observation.input": _clip_text(
                        observation.input, settings.langfuse_max_chars
                    ),
                    "langfuse.observation.output": _clip_text(
                        observation.output, settings.langfuse_max_chars
                    ),
                    "langfuse.observation.level": observation.level,
                    "langfuse.observation.status_message": observation.status_message,
                }
            )
        )
        if observation.type == "generation" and observation.model:
            attributes.extend(_attrs(**{"langfuse.observation.model.name": observation.model}))
        attributes.extend(_metadata_attrs(observation.metadata, "langfuse.observation.metadata"))
        attributes.extend(_usage_attrs(observation.usage))
        if observation.cost:
            attributes.append(
                {
                    "key": "langfuse.observation.cost_details.total",
                    "value": {"doubleValue": observation.cost},
                }
            )
        spans.append(
            _otlp_span(
                trace_id=record.trace_id,
                span_id=observation.id,
                parent_id=parent_id,
                name=observation.name,
                obs_type=observation.type,
                start_time=observation.start_time,
                end_time=observation.end_time,
                attributes=attributes,
                level=observation.level,
            )
        )
    return {
        "resourceSpans": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "ocean-harness"}}
                    ]
                },
                "scopeSpans": [
                    {
                        "scope": {"name": "ocean-harness", "version": "0.1.0"},
                        "spans": spans,
                    }
                ],
            }
        ]
    }


def _ingestion_payload(record: TraceRecord) -> dict[str, Any]:
    now = _iso(_now())
    root_id = uuid.uuid4().hex[:16]
    batch: list[dict[str, Any]] = [
        {
            "id": uuid.uuid4().hex,
            "type": "trace-create",
            "timestamp": now,
            "body": {
                "id": record.trace_id,
                "name": record.name,
                "sessionId": record.session_id,
                "userId": record.user_id,
                "input": _json_safe(record.input),
                "output": _json_safe(record.output),
                "metadata": _json_safe(record.metadata),
                "tags": record.tags,
                "timestamp": _iso(record.start_time),
            },
        }
    ]
    known_ids = {root_id, *(observation.id for observation in record.observations)}
    for observation in record.observations:
        parent_id = observation.parent_id if observation.parent_id in known_ids else root_id
        event_type = {
            "span": "span-create",
            "generation": "generation-create",
            "event": "event-create",
        }[observation.type]
        body: dict[str, Any] = {
            "id": observation.id,
            "traceId": record.trace_id,
            "parentObservationId": parent_id,
            "name": observation.name,
            "startTime": _iso(observation.start_time),
            "endTime": _iso(observation.end_time),
            "input": _json_safe(observation.input),
            "output": _json_safe(observation.output),
            "metadata": _json_safe(observation.metadata),
            "level": observation.level,
            "statusMessage": observation.status_message,
        }
        if observation.type == "generation":
            body["model"] = observation.model
            body["usageDetails"] = dict(observation.usage)
            body["costDetails"] = {"total": observation.cost} if observation.cost else {}
        batch.append(
            {"id": uuid.uuid4().hex, "type": event_type, "timestamp": now, "body": body}
        )
    return {"batch": batch}


# ---------------------------------------------------------------- singleton

_client: LangfuseClient | None = None


def is_configured() -> bool:
    return bool(
        settings.langfuse_enabled
        and settings.langfuse_public_key.strip()
        and settings.langfuse_secret_key.strip()
    )


def get_client() -> LangfuseClient | None:
    global _client
    if not is_configured():
        return None
    if _client is None:
        _client = LangfuseClient(
            host=settings.langfuse_host,
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key,
            timeout=settings.langfuse_timeout_seconds,
            flavor=settings.langfuse_api_flavor,
        )
    return _client


def reset_for_tests() -> None:
    global _client
    _client = None


async def close_client() -> None:
    global _client
    if _client is not None:
        try:
            await _client.aclose()
        except Exception:  # noqa: BLE001 - shutdown is best-effort
            logger.warning("[langfuse] close failed")
        _client = None