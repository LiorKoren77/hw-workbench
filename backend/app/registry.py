import importlib
import inspect
import logging
import pkgutil
from pathlib import Path

import yaml

import app.adapters as adapters_pkg
from app.adapters.base import ToolAdapter

logger = logging.getLogger(__name__)

# <repo>/tools.yaml, independent of the process working directory.
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[2] / "tools.yaml"


class ToolRegistry:
    def __init__(self, config_path: str | Path = DEFAULT_CONFIG_PATH) -> None:
        self._config_path = Path(config_path).resolve()
        self._adapters: dict[str, ToolAdapter] = {}
        self._enabled: dict[str, bool] = {}

    def discover(self) -> None:
        """Discover adapters and load enabled flags. Never writes to disk."""
        self._load()

    def discover_and_sync(self) -> None:
        """Discover adapters and persist newly found tools to tools.yaml."""
        config, updated = self._load()
        if updated or not self._config_path.is_file():
            try:
                self._config_path.write_text(
                    yaml.safe_dump({"tools": config}, sort_keys=False),
                    encoding="utf-8",
                )
            except OSError as exc:
                # The deployed image keeps tools.yaml read-only (root-owned) so a tool run
                # cannot change which tools exist; the in-memory config still applies.
                logger.warning("Could not update %s: %s", self._config_path, exc)

    def _load(self) -> tuple[dict[str, bool], bool]:
        # 1. Auto-discover all concrete ToolAdapter subclasses in app/adapters/
        for module_info in pkgutil.iter_modules(adapters_pkg.__path__):
            if module_info.name == "base":
                continue
            module = importlib.import_module(f"app.adapters.{module_info.name}")
            for _, obj in inspect.getmembers(module, inspect.isclass):
                if (
                    issubclass(obj, ToolAdapter)
                    and obj is not ToolAdapter
                    and not inspect.isabstract(obj)
                ):
                    instance = obj()
                    self._adapters[instance.tool_id] = instance

        # 2. Load existing tools.yaml (if present)
        config: dict[str, bool] = {}
        if self._config_path.is_file():
            raw = yaml.safe_load(self._config_path.read_text(encoding="utf-8")) or {}
            config = raw.get("tools", {})

        # 3. Add newly discovered tools. Without a tools.yaml too, the mock simulator is off: its
        # result is always "passed".
        updated = False
        for tool_id in sorted(self._adapters):
            if tool_id not in config:
                config[tool_id] = self._adapters[tool_id].enabled_by_default
                updated = True

        self._enabled = config
        return config, updated

    def get(self, tool_id: str) -> ToolAdapter | None:
        if not self._enabled.get(tool_id, False):
            return None
        return self._adapters.get(tool_id)

    def list_tools(self) -> list[dict]:
        return [
            {
                "tool_id": a.tool_id,
                "display_name": a.display_name,
                "capability": a.capability.value,
                "params_schema": a.params_schema(),
            }
            for tool_id, a in self._adapters.items()
            if self._enabled.get(tool_id, False)
        ]


registry = ToolRegistry()
registry.discover()
