"""Static registrations for trusted, bundled plugins."""

from core.plugins.registry import (
    DOCLING, DOCLING_ENABLED, MINERU, MINERU_ENABLED, OutboundHttpClient, PLUGIN_REGISTRY,
    PluginPageResult, PluginRegistry,
)

__all__ = ["DOCLING", "DOCLING_ENABLED", "MINERU", "MINERU_ENABLED", "OutboundHttpClient",
           "PluginPageResult", "PLUGIN_REGISTRY", "PluginRegistry"]
