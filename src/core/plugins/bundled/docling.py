"""Request/response and pure-HTTP DocumentParserPlugin for bundled Docling protocols."""
from __future__ import annotations

import base64
import time
from typing import Any

from core.storage.settings import SettingsError
from core.plugins.registry import PluginPageResult


_LANGUAGES = {"zh_en": ["zh-Hans", "en"], "zh": ["zh-Hans"], "en": ["en"]}


class DoclingOcrPlugin:
    plugin_id = "plugin.docling"
    capabilities = frozenset({"page_ocr", "pdf_async", "table_html", "bbox_layout"})

    def __init__(self, protocol: str) -> None:
        self.protocol = protocol
        self._bridge = protocol == "bridge_v1"
        self._async = protocol == "docling_serve_async_v1"
        if self._async:
            self.route = "/v1/convert/file/async"
        elif self._bridge:
            self.route = "/extract"
        else:
            self.route = "/v1/convert/source"

    def payload(self, image: str, doc_id: str, page_no: int, language: str) -> dict:
        if language not in _LANGUAGES:
            raise SettingsError("SETTINGS_INVALID_INPUT", 422)
        if self._bridge:
            payload = {"image_base64": image, "doc_id": doc_id, "physical_page_no": page_no}
            if language != "zh_en":
                payload["language"] = language
            return payload
        return {
            "file_sources": [{"base64_string": image, "filename": "page.png"}],
            "options": {"to_formats": ["text"], "do_ocr": True, "force_ocr": True, "ocr_lang": _LANGUAGES[language]},
        }

    def credential_headers(self, key: str) -> dict[str, str]:
        if not key:
            return {}
        return {"Authorization": f"Bearer {key}"} if self._bridge else {"X-Api-Key": key}

    def response_text(self, response: dict, status: int) -> object:
        if self._bridge:
            return response.get("text")
        document = response.get("document")
        if response.get("status") not in ("success", "partial_success") or not isinstance(document, dict):
            raise SettingsError("SETTINGS_UPSTREAM_BAD_RESPONSE", 502, {"upstream_status": status})
        return document.get("text_content")


    def build_health_request(self, base_url: str) -> tuple[str, str]:
        del base_url
        return ("/health", "GET") if self._bridge else ("/v1/health", "GET")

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
        if language not in _LANGUAGES:
            raise SettingsError("SETTINGS_INVALID_INPUT", 422)
        deadline = time.monotonic() + max(1.0, float(timeout_s))
        headers = self.credential_headers(api_key)
        encoded = base64.b64encode(pdf_bytes).decode("ascii")
        if self._async:
            payload = {
                "file_sources": [{"base64_string": encoded, "filename": "source.pdf"}],
                "options": {"to_formats": ["md", "json"], "table_mode": "accurate",
                            "do_ocr": True, "ocr_lang": _LANGUAGES[language]},
            }
            status, data = self._req(http_client, base_url, "/v1/convert/file/async",
                                     method="POST", payload=payload, headers=headers, deadline=deadline)
            if not 200 <= status < 300:
                raise SettingsError("SETTINGS_UPSTREAM_BAD_RESPONSE", 502, {"upstream_status": status})
            task_id = str(data.get("task_id") or data.get("taskId") or data.get("id") or "")
            if not task_id:
                raise SettingsError("SETTINGS_UPSTREAM_BAD_RESPONSE", 502)
            delay = 1.0
            while True:
                if time.monotonic() >= deadline:
                    raise SettingsError("SETTINGS_PROBE_TIMEOUT", 504)
                status, poll = self._req(http_client, base_url, f"/v1/status/poll/{task_id}",
                                         method="GET", headers=headers, deadline=deadline)
                if not 200 <= status < 300:
                    raise SettingsError("SETTINGS_UPSTREAM_BAD_RESPONSE", 502, {"upstream_status": status})
                state = str(poll.get("task_status") or poll.get("status") or "").lower()
                if state in {"success", "succeeded", "completed", "done"}:
                    break
                if state in {"failure", "failed", "error"}:
                    raise SettingsError("SETTINGS_UPSTREAM_BAD_RESPONSE", 502)
                time.sleep(min(delay, max(0.0, deadline - time.monotonic())))
                delay = min(5.0, delay + 1.0)
            status, result = self._req(http_client, base_url, f"/v1/result/{task_id}",
                                       method="GET", headers=headers, deadline=deadline)
            if not 200 <= status < 300:
                raise SettingsError("SETTINGS_UPSTREAM_BAD_RESPONSE", 502, {"upstream_status": status})
            return _map_docling_result(result, page_numbers, "plugin.docling")
        payload = self.payload(encoded, "doc", page_numbers[0] if page_numbers else 1, language)
        status, data = self._req(http_client, base_url, self.route, method="POST",
                                 payload=payload, headers=headers, deadline=deadline)
        if not 200 <= status < 300:
            raise SettingsError("SETTINGS_UPSTREAM_BAD_RESPONSE", 502, {"upstream_status": status})
        doc = data.get("document") if isinstance(data, dict) else {}
        text = str((doc or {}).get("text_content") or (data or {}).get("text") or "")
        return [PluginPageResult(page_no=p, text=text, engine="plugin.docling", raw=data or {})
                for p in (page_numbers or [1])]


def _map_docling_result(result: dict[str, Any], page_numbers: list[int], engine: str) -> list[PluginPageResult]:
    document = result.get("document") if isinstance(result, dict) else None
    doc = document if isinstance(document, dict) else (result if isinstance(result, dict) else {})
    pages = doc.get("pages") or doc.get("blocks") or []
    out: list[PluginPageResult] = []
    if isinstance(pages, list) and pages:
        for idx, page in enumerate(pages):
            if not isinstance(page, dict):
                continue
            pno = int(page.get("page_no") or page.get("page") or (page_numbers[idx] if idx < len(page_numbers) else idx + 1))
            text = str(page.get("text") or page.get("md") or page.get("markdown") or "")
            tables = page.get("tables") or []
            html_tables = [str(t.get("html") if isinstance(t, dict) else t) for t in tables if t]
            out.append(PluginPageResult(page_no=pno, text=text, html_tables=html_tables,
                                        bbox_layout=list(page.get("bbox_layout") or page.get("bboxes") or []),
                                        engine=engine, raw=page))
        if out:
            return out
    text = str(doc.get("text_content") or doc.get("md_content") or doc.get("markdown") or doc.get("text") or "")
    tables = doc.get("tables") or []
    html_tables = [str(t.get("html") if isinstance(t, dict) else t) for t in tables if t]
    return [PluginPageResult(page_no=p, text=text, html_tables=html_tables, engine=engine, raw=doc)
            for p in (page_numbers or [1])]


DoclingDocumentParser = DoclingOcrPlugin
DoclingParserPlugin = DoclingOcrPlugin
