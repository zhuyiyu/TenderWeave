"""MinerU pure-HTTP client adapter (no MinerU source, SDK or model weights)."""
from __future__ import annotations

import base64
import time
from typing import Any

from core.plugins.registry import PluginPageResult
from core.storage.settings import SettingsError


class MineruDocumentParser:
    plugin_id = "plugin.mineru"
    capabilities = frozenset({"page_ocr", "pdf_async", "table_html", "bbox_layout"})

    def __init__(self, protocol: str = "mineru_cloud_v4") -> None:
        if protocol not in {"mineru_cloud_v4", "mineru_selfhosted_v1"}:
            raise SettingsError("SETTINGS_INVALID_INPUT", 422, {"field": "parsing.mineru.protocol"})
        self.protocol = protocol

    def credential_headers(self, key: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {key}"} if key else {}

    def build_health_request(self, base_url: str) -> tuple[str, str]:
        del base_url
        return ("/health", "GET") if self.protocol == "mineru_selfhosted_v1" else ("/api/v4/health", "GET")

    def _req(self, http_client: Any, base_url: str, path: str, *, method: str = "GET",
             payload: dict | None = None, headers: dict | None = None,
             deadline: float | None = None) -> tuple[int, dict]:
        if hasattr(http_client, "request_json"):
            try:
                return http_client.request_json(base_url, path, kind="docling", method=method,
                                                payload=payload, headers=headers, deadline=deadline)
            except TypeError:
                return http_client.request_json(base_url, path, method=method, payload=payload,
                                                headers=headers, deadline=deadline)
        from core.services import outbound_http
        return outbound_http.request_json(http_client, base_url, path, kind="docling",
                                          method=method, payload=payload, headers=headers,
                                          deadline=deadline, limit=outbound_http.MODEL_LIMIT)

    def parse_pdf_pages(self, *, http_client: Any, base_url: str, api_key: str, pdf_bytes: bytes,
                        page_numbers: list[int], language: str, timeout_s: float) -> list[PluginPageResult]:
        from core.security.outbound_privacy import assert_outbound_allowed, get_parse_classification

        operation = "mineru_cloud_v4" if self.protocol == "mineru_cloud_v4" else "mineru_selfhosted_v1"
        assert_outbound_allowed(
            operation=operation,
            classification=get_parse_classification(),
            public_endpoint=(self.protocol == "mineru_cloud_v4" or
                             __import__("core.security.outbound_privacy", fromlist=["_is_public_endpoint"])._is_public_endpoint(base_url)),
        )
        deadline = time.monotonic() + max(1.0, float(timeout_s))
        headers = self.credential_headers(api_key)
        encoded = base64.b64encode(pdf_bytes).decode("ascii")
        if self.protocol == "mineru_cloud_v4":
            payload = {"file_name": "source.pdf", "file_base64": encoded, "language": language,
                       "page_numbers": list(page_numbers or [1])}
            status, data = self._req(http_client, base_url, "/api/v4/extract/task", method="POST",
                                     payload=payload, headers=headers, deadline=deadline)
            if not 200 <= status < 300:
                raise SettingsError("SETTINGS_UPSTREAM_BAD_RESPONSE", 502, {"upstream_status": status})
            task_id = str(data.get("task_id") or data.get("taskId") or data.get("id") or "")
            if not task_id:
                return _map_mineru_result(data, page_numbers)
            delay = 1.0
            while True:
                if time.monotonic() >= deadline:
                    raise SettingsError("SETTINGS_PROBE_TIMEOUT", 504)
                status, poll = self._req(http_client, base_url, f"/api/v4/extract/task/{task_id}",
                                         method="GET", headers=headers, deadline=deadline)
                if not 200 <= status < 300:
                    raise SettingsError("SETTINGS_UPSTREAM_BAD_RESPONSE", 502, {"upstream_status": status})
                state = str(poll.get("status") or poll.get("state") or "").lower()
                if state in {"done", "success", "succeeded", "completed"}:
                    return _map_mineru_result(poll, page_numbers)
                if state in {"failed", "error"}:
                    raise SettingsError("SETTINGS_UPSTREAM_BAD_RESPONSE", 502)
                time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
                delay = min(5.0, delay + 1.0)
        payload = {"base64": encoded, "file_name": "source.pdf", "language": language,
                   "page_numbers": list(page_numbers or [1])}
        status, data = self._req(http_client, base_url, "/file_parse", method="POST",
                                 payload=payload, headers=headers, deadline=deadline)
        if not 200 <= status < 300:
            raise SettingsError("SETTINGS_UPSTREAM_BAD_RESPONSE", 502, {"upstream_status": status})
        return _map_mineru_result(data, page_numbers)


def _map_mineru_result(data: dict[str, Any], page_numbers: list[int]) -> list[PluginPageResult]:
    pages = data.get("pages") or data.get("results") or data.get("layout_blocks") or []
    out: list[PluginPageResult] = []
    if isinstance(pages, list) and pages:
        grouped: dict[int, dict[str, Any]] = {}
        for item in pages:
            if not isinstance(item, dict):
                continue
            pno = int(item.get("page_no") or item.get("page") or (page_numbers[0] if page_numbers else 1))
            slot = grouped.setdefault(pno, {"text": [], "tables": [], "bbox": []})
            if item.get("text") or item.get("content"):
                slot["text"].append(str(item.get("text") or item.get("content")))
            if item.get("html") or item.get("table_html"):
                slot["tables"].append(str(item.get("html") or item.get("table_html")))
            if isinstance(item.get("bbox"), list):
                slot["bbox"].append({"bbox": item.get("bbox"), "page_no": pno})
        for pno in sorted(grouped):
            slot = grouped[pno]
            out.append(PluginPageResult(page_no=pno, text="\n".join(slot["text"]),
                                        html_tables=slot["tables"], bbox_layout=slot["bbox"],
                                        engine="plugin.mineru", raw=data, status="ok"))
        if out:
            return out
    text = str(data.get("text") or data.get("md") or data.get("markdown") or "")
    return [PluginPageResult(page_no=p, text=text, engine="plugin.mineru", raw=data)
            for p in (page_numbers or [1])]


MineruParserPlugin = MineruDocumentParser
