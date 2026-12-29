class ServiceError(Exception):
    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


NETWORK_ERROR_KEYWORDS = (
    "timeout",
    "timed out",
    "network",
    "connection",
    "connect",
    "socket",
    "dns",
    "超时",
    "连接失败",
    "连接中断",
    "无法连接",
    "网络",
)


def is_network_error(text: str) -> bool:
    lowered = (text or "").lower()
    return any(keyword in lowered for keyword in NETWORK_ERROR_KEYWORDS)


# Protocol-level failures repeat with identical arguments: retrying the same call
# only burns time, the caller must change the request instead.
DETERMINISTIC_PROTOCOL_KEYWORDS = (
    "peer closed connection without sending complete message body",
    "incomplete message body",
    "remoteprotocolerror",
    "protocol error",
)


def is_deterministic_protocol_error(text: str) -> bool:
    lowered = (text or "").lower()
    return any(keyword in lowered for keyword in DETERMINISTIC_PROTOCOL_KEYWORDS)


# Failures that cannot change within one request: missing credentials or a
# restricted upstream account. Retrying only burns the request budget, the plan
# must switch tools or report the limitation instead. Parameter errors stay
# retryable because rebuilding the arguments can fix them.
NON_RETRYABLE_TOOL_ERROR_CODES = frozenset(
    {
        "auth_failed",
        "config_missing",
        "config_unavailable",
        "quota_exceeded",
        "upstream_restricted",
        "upstream_not_filed",
        "upstream_unavailable",
        "dns_failed",
    }
)

# Fallback for tools that only emit a human-readable message, not a code.
NON_RETRYABLE_TOOL_ERROR_MARKERS = (
    "尚未配置 api key",
    "被上游账号限流",
    "40009",
    "域名解析失败",
    "name or service not known",
    "getaddrinfo",
)


def is_non_retryable_tool_error(error_code: str, text: str = "") -> bool:
    code = (error_code or "").strip().lower()
    if code in NON_RETRYABLE_TOOL_ERROR_CODES:
        return True
    lowered = (text or "").lower()
    return any(marker in lowered for marker in NON_RETRYABLE_TOOL_ERROR_MARKERS)
