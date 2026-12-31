"""Static catalog of trusted plugins bundled with the application."""

from collections.abc import Callable
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Protocol, cast


DOCLING_ID = "plugin.docling"
DOCLING_ENABLED = "plugins.docling.enabled"


@dataclass
class PluginPageResult:
    page_no: int
    text: str = ""
    html_tables: list[str] = field(default_factory=list)
    bbox_layout: list[dict[str, Any]] = field(default_factory=list)
    engine: str = ""
    raw: dict[str, Any] = field(default_factory=dict)
    status: str = "ok"


class OutboundHttpClient:
    """Thin adapter that keeps every plugin egress on core.services.outbound_http."""

    def __init__(self, policy: Any = None) -> None:
        self.policy = policy

    def _policy(self):
        from core.services.outbound_http import OutboundPolicy
        return self.policy or OutboundPolicy.from_env()

    def request_json(self, base_url: str, path: str, *, kind: str = "docling",
                     method: str = "GET", payload: dict | None = None,
                     headers: dict | None = None, deadline: float | None = None,
                     limit: int | None = None) -> tuple[int, dict]:
        from core.services import outbound_http
        return outbound_http.request_json(
            self._policy(), base_url, path, kind=kind, method=method, payload=payload,
            headers=headers, deadline=deadline, limit=limit or outbound_http.MODEL_LIMIT,
        )


class DocumentParserPlugin(Protocol):
    plugin_id: str
    capabilities: frozenset[str]

    def credential_headers(self, key: str) -> dict[str, str]: ...
    def build_health_request(self, base_url: str) -> tuple[str, str]: ...
    def parse_pdf_pages(self, *, http_client: Any, base_url: str, api_key: str,
                        pdf_bytes: bytes, page_numbers: list[int], language: str,
                        timeout_s: float) -> list[PluginPageResult]: ...


class OcrPlugin(Protocol):
    route: str

    def payload(self, image: str, doc_id: str, page_no: int, language: str) -> dict: ...

    def credential_headers(self, key: str) -> dict[str, str]: ...

    def response_text(self, response: dict, status: int) -> object: ...


@dataclass(frozen=True)
class PluginDescriptor:
    id: str
    name: str
    version: str
    protocols: tuple[str, ...]
    _factory: Callable[[str], OcrPlugin] = field(repr=False)


def _docling_factory(protocol: str) -> OcrPlugin:
    from core.plugins.bundled.docling import DoclingOcrPlugin

    return DoclingOcrPlugin(protocol)


def _mineru_factory(protocol: str) -> OcrPlugin:
    from core.plugins.bundled.mineru import MineruDocumentParser
    return MineruDocumentParser(protocol)

DOCLING = PluginDescriptor(
    id=DOCLING_ID, name="Docling 高级文档解析", version="1.0.0",
    protocols=("bridge_v1", "docling_serve_v1", "docling_serve_async_v1"), _factory=_docling_factory,
)
MINERU_ID = "plugin.mineru"
MINERU_ENABLED = "plugins.mineru.enabled"
MINERU = PluginDescriptor(
    id=MINERU_ID, name="MinerU 纯 HTTP 文档解析", version="1.0.0",
    protocols=("mineru_cloud_v4", "mineru_selfhosted_v1"), _factory=_mineru_factory,
)
_BUNDLED_PLUGINS = MappingProxyType({DOCLING.id: DOCLING})
_DOCUMENT_PLUGINS = MappingProxyType({DOCLING.id: DOCLING, MINERU.id: MINERU})


class PluginRegistry:
    @property
    def descriptors(self) -> tuple[PluginDescriptor, ...]:
        return tuple(_BUNDLED_PLUGINS.values())

    @property
    def document_descriptors(self) -> tuple[PluginDescriptor, ...]:
        return tuple(_DOCUMENT_PLUGINS.values())

    def create_document_parser(self, plugin_id: str, *, protocol: str, enabled: bool,
                               authorized: bool) -> DocumentParserPlugin:
        from core.storage.settings import SettingsError

        descriptor = _DOCUMENT_PLUGINS[plugin_id]
        if not enabled:
            raise SettingsError("OCR_DISABLED", 422)
        if not authorized:
            raise SettingsError("SCOPE_DENIED", 403)
        if protocol not in descriptor.protocols:
            raise SettingsError("SETTINGS_INVALID_INPUT", 422, {"field": "protocol"})
        return cast(DocumentParserPlugin, descriptor._factory(protocol))

    def create(self, plugin_id: str, *, protocol: str, enabled: bool, authorized: bool) -> OcrPlugin:
        from core.storage.settings import SettingsError

        descriptor = _BUNDLED_PLUGINS[plugin_id]
        if not enabled:
            raise SettingsError("OCR_DISABLED", 422)
        if not authorized:
            raise SettingsError("SCOPE_DENIED", 403)
        if protocol not in descriptor.protocols:
            raise SettingsError("SETTINGS_INVALID_INPUT", 422, {"field": "ocr.docling.protocol"})
        return descriptor._factory(protocol)


PLUGIN_REGISTRY = PluginRegistry()
