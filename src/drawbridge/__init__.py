"""Drawbridge: one container that runs AI workloads on Tenstorrent cards."""

__version__ = "0.1.0.dev0"
PLUGIN_API = 1            # runner contract version (plan section 3b); this release supports PLUGIN_API and PLUGIN_API-1
SUPPORTED_PLUGIN_APIS = (PLUGIN_API - 1, PLUGIN_API)
