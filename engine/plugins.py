"""Generic plugin/provider registry with Python entry_points discovery."""
from __future__ import annotations

from dataclasses import dataclass, field
import importlib.metadata
import logging
import threading
from typing import Any, Callable

logger = logging.getLogger("Matrix_Plugins")


@dataclass(frozen=True)
class ProviderSpec:
    """Descriptor for a built-in, runtime-registered, or entry-point provider."""

    key: str
    metadata: dict[str, Any]
    factory: Callable[[], Any]
    aliases: tuple[str, ...] = ()
    availability_check: Callable[[], dict[str, Any]] | None = None
    source: str = "builtin"
    extra: dict[str, Any] = field(default_factory=dict)


class ProviderRegistry:
    """Thread-safe registry for pluggable ASR and speaker providers."""

    def __init__(
        self,
        *,
        kind: str,
        entry_point_group: str | None = None,
        config_mirror: dict[str, dict[str, Any]] | None = None,
        valid_keys_mirror: set[str] | None = None,
    ) -> None:
        self.kind = kind
        self.entry_point_group = entry_point_group
        self._lock = threading.RLock()
        self._specs: dict[str, ProviderSpec] = {}
        self._aliases: dict[str, str] = {}
        self._config_mirror = config_mirror
        self._valid_keys_mirror = valid_keys_mirror
        self._entry_points_loaded = False

    @staticmethod
    def _clean_key(key: str) -> str:
        return key.lower().strip().replace("-", "_")

    def register(self, spec: ProviderSpec, *, replace: bool = True) -> None:
        key = self._clean_key(spec.key)
        if not key:
            raise ValueError("Provider key must not be empty")
        with self._lock:
            if not replace and key in self._specs:
                raise ValueError(f"{self.kind} provider {key!r} is already registered")
            normalized_spec = ProviderSpec(
                key=key,
                metadata=dict(spec.metadata),
                factory=spec.factory,
                aliases=tuple(self._clean_key(a) for a in spec.aliases if a),
                availability_check=spec.availability_check,
                source=spec.source,
                extra=dict(spec.extra),
            )
            self._specs[key] = normalized_spec
            self._aliases[key] = key
            for alias in normalized_spec.aliases:
                self._aliases[alias] = key
            if self._config_mirror is not None:
                self._config_mirror[key] = dict(normalized_spec.metadata)
            if self._valid_keys_mirror is not None:
                self._valid_keys_mirror.add(key)

    def unregister(self, key: str) -> bool:
        cleaned = self._clean_key(key)
        with self._lock:
            canonical = self._aliases.get(cleaned, cleaned)
            spec = self._specs.pop(canonical, None)
            if spec is None:
                return False
            for alias_key, target in list(self._aliases.items()):
                if target == canonical:
                    self._aliases.pop(alias_key, None)
            if self._config_mirror is not None:
                self._config_mirror.pop(canonical, None)
            if self._valid_keys_mirror is not None:
                self._valid_keys_mirror.discard(canonical)
            return True

    def ensure_discovered(self) -> None:
        if self._entry_points_loaded or not self.entry_point_group:
            return
        with self._lock:
            if self._entry_points_loaded:
                return
            self._entry_points_loaded = True
            self.discover_entry_points(self.entry_point_group)

    def discover_entry_points(self, group: str) -> int:
        loaded = 0
        try:
            eps = importlib.metadata.entry_points(group=group)
        except Exception as exc:
            logger.warning("[Plugins] 读取 entry_points(%s) 失败: %s", group, exc)
            return 0
        for ep in eps:
            try:
                plugin = ep.load()
                result = plugin(self) if callable(plugin) else plugin
                if isinstance(result, ProviderSpec):
                    self.register(result, replace=True)
                    loaded += 1
                elif result is not None and not callable(plugin):
                    logger.warning(
                        "[Plugins] entry_point %s 返回非 ProviderSpec 对象: %r",
                        ep.name,
                        type(result).__name__,
                    )
                elif callable(plugin):
                    loaded += 1
            except Exception as exc:
                logger.warning(
                    "[Plugins] 加载 %s 插件 %r 失败,已跳过: %s",
                    group,
                    ep.name,
                    exc,
                )
        return loaded

    def normalize(self, key: str | None, *, default: str) -> str:
        self.ensure_discovered()
        if not key:
            return default
        cleaned = self._clean_key(key)
        with self._lock:
            return self._aliases.get(cleaned, cleaned)

    def get(self, key: str) -> ProviderSpec | None:
        self.ensure_discovered()
        cleaned = self._clean_key(key)
        with self._lock:
            canonical = self._aliases.get(cleaned, cleaned)
            return self._specs.get(canonical)

    def keys(self) -> list[str]:
        self.ensure_discovered()
        with self._lock:
            return list(self._specs.keys())

    def contains(self, key: str) -> bool:
        return self.get(key) is not None

    def create(self, key: str) -> Any:
        spec = self.get(key)
        if spec is None:
            raise ValueError(
                f"Invalid {self.kind} provider={key!r}. Valid: {sorted(self.keys())}"
            )
        return spec.factory()
