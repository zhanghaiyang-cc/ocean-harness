"""Shared configuration for Aliyun IQS search tools.

Both the text and multimodal search tools authenticate with the same IQS API
key, so they deliberately point at one settings row.
"""

IQS_CONFIG_KEY = "iqs_search"

IQS_CONFIG_SCHEMA = {
    "type": "object",
    "properties": {
        "api_key": {
            "type": "string",
            "title": "API Key",
            "description": "阿里云信息查询服务（IQS）的 API Key，仅在服务端加密保存。",
            "secret": True,
        }
    },
    "required": ["api_key"],
}
