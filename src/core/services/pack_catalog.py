"""Safe, whitelisted Pack catalog projection for API/Web/MCP discovery."""

from __future__ import annotations

from core.contracts.workflow import PackCatalogItem, PackCatalogPage
from core.packs.loader import PackRegistry


class PackCatalogService:
    def __init__(self, packs: PackRegistry) -> None:
        self.packs = packs

    def list_catalog(self) -> PackCatalogPage:
        items: list[PackCatalogItem] = []
        for pack in self.packs.list_packs():
            items.append(pack.manifest.to_safe_catalog_item(content_digest=pack.content_digest))
        return PackCatalogPage(items=items)

    def get_catalog_item(self, pack_id: str, version: str | None = None) -> PackCatalogItem:
        page = self.list_catalog()
        for item in page.items:
            if item.pack_id == pack_id and (version is None or item.version == version):
                return item
        from core.errors import NotFoundError

        raise NotFoundError(f"Pack 不存在或版本不匹配: {pack_id}/{version}", field="pack_id")
