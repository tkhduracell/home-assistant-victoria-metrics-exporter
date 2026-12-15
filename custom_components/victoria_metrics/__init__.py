"""Victoria Metrics Exporter integration for Home Assistant."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import timedelta
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import (
    CALLBACK_TYPE,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .attributes import extract_attribute_lines
from .const import (
    CONF_BATCH_INTERVAL,
    CONF_ENTITY_SETTINGS,
    CONF_EXPORT_ENTITIES,
    CONF_HOST,
    CONF_METRIC_PREFIX,
    CONF_PORT,
    CONF_SOURCES,
    CONF_SSL,
    CONF_TOKEN,
    CONF_VERIFY_SSL,
    DEFAULT_BATCH_INTERVAL,
    DEFAULT_METRIC_PREFIX,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    PLATFORMS,
    STATE_MAP,
    build_metric_name,
)
from .panel import async_register_more_info_js, async_register_panel
from .reader import VictoriaMetricsReader
from .websocket import async_register_websocket_commands
from .writer import VictoriaMetricsWriter

SourceCoordinator = DataUpdateCoordinator[dict[str, Any] | None]

_LOGGER = logging.getLogger(__name__)


def _build_tags(entity_id: str, state: State) -> dict[str, str]:
    """Build tag dict for a state object."""
    domain = entity_id.split(".", 1)[0]
    tags: dict[str, str] = {
        "entity_id": entity_id,
        "domain": domain,
    }

    attrs = state.attributes
    if friendly_name := attrs.get("friendly_name"):
        tags["friendly_name"] = str(friendly_name)
    if device_class := attrs.get("device_class"):
        tags["device_class"] = str(device_class)
    if unit := attrs.get("unit_of_measurement"):
        tags["unit"] = str(unit)

    return tags


def _process_state(state_value: str) -> float | str | None:
    """Convert a state string to a numeric value, mapped boolean, or string.

    Returns None for states that should be skipped.
    """
    if state_value in ("unknown", "unavailable"):
        return None

    try:
        return float(state_value)
    except (ValueError, TypeError):
        pass

    lower = state_value.lower()
    if lower in STATE_MAP:
        return STATE_MAP[lower]

    return state_value


def _state_to_timestamp_ns(state: State) -> int:
    """Convert state's last_updated to nanoseconds since epoch."""
    return int(state.last_updated.timestamp() * 1e9)


def _build_entity_configs_from_options(
    options: Mapping[str, Any],
) -> tuple[dict[str, EntityConfig], int]:
    """Build EntityConfig dict from config entry options.

    Returns (entity_configs, global_batch_interval).
    """
    prefix = options.get(CONF_METRIC_PREFIX, DEFAULT_METRIC_PREFIX)
    global_batch_interval = int(
        options.get(CONF_BATCH_INTERVAL, DEFAULT_BATCH_INTERVAL)
    )
    entity_ids: list[str] = options.get(CONF_EXPORT_ENTITIES, [])
    entity_settings: dict[str, dict[str, Any]] = options.get(CONF_ENTITY_SETTINGS, {})

    entity_configs: dict[str, EntityConfig] = {}
    for entity_id in entity_ids:
        settings = entity_settings.get(entity_id, {})
        metric_name = build_metric_name(
            prefix, entity_id, settings.get("metric_name") or None
        )
        entity_configs[entity_id] = EntityConfig(
            entity_id=entity_id,
            metric_name=metric_name,
            batch_interval=int(settings.get("batch_interval", global_batch_interval)),
        )

    return entity_configs, global_batch_interval


class EntityConfig:
    """Parsed entity configuration."""

    __slots__ = ("batch_interval", "entity_id", "metric_name")

    def __init__(
        self,
        entity_id: str,
        metric_name: str,
        batch_interval: int = DEFAULT_BATCH_INTERVAL,
    ) -> None:
        self.entity_id = entity_id
        self.metric_name = metric_name
        self.batch_interval = batch_interval


@dataclass(slots=True)
class AuditLogEntry:
    """A single audit log entry for an export event."""

    timestamp: float
    entity_id: str
    metric_name: str
    value: float | str | None
    mode: str
    lines_count: int


class ExportManager:
    """Manages per-entity export listeners and periodic state sampling."""

    def __init__(
        self,
        hass: HomeAssistant,
        writer: VictoriaMetricsWriter,
        entity_configs: dict[str, EntityConfig],
        batch_interval: int,
    ) -> None:
        self.hass = hass
        self.writer = writer
        self.entity_configs = entity_configs
        self.batch_interval = batch_interval
        self._batch_timers: dict[int, CALLBACK_TYPE] = {}
        self._audit_log: deque[AuditLogEntry] = deque(maxlen=100)
        # Last exported primary value per entity, kept apart from the audit
        # log so it survives the ring buffer rolling over.
        self._last_exports: dict[str, AuditLogEntry] = {}

    def _record_audit_entry(
        self,
        entity_id: str,
        value: float | str | None,
        mode: str,
        lines_count: int,
    ) -> AuditLogEntry | None:
        """Record an export event in the audit log and return the entry."""
        ec = self.entity_configs.get(entity_id)
        if ec is None:
            return None
        entry = AuditLogEntry(
            timestamp=time.time(),
            entity_id=entity_id,
            metric_name=ec.metric_name,
            value=value,
            mode=mode,
            lines_count=lines_count,
        )
        self._audit_log.append(entry)
        return entry

    def get_audit_log(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return recent audit log entries as dicts, newest first."""
        entries = list(self._audit_log)
        entries.reverse()
        return [asdict(e) for e in entries[:limit]]

    def get_last_exports(self) -> dict[str, dict[str, Any]]:
        """Return the last export per entity as {entity_id: {value, timestamp}}."""
        return {
            eid: {"value": e.value, "timestamp": e.timestamp}
            for eid, e in self._last_exports.items()
        }

    def _format_state_lines(
        self, entity_id: str, state: State, *, timestamp_ns: int | None = None
    ) -> list[str]:
        """Format a state and its attributes into InfluxDB line protocol strings."""
        ec = self.entity_configs.get(entity_id)
        if ec is None:
            return []

        tags = _build_tags(entity_id, state)
        ts = timestamp_ns if timestamp_ns is not None else _state_to_timestamp_ns(state)
        lines: list[str] = []

        # Primary state line
        value = _process_state(state.state)
        if value is not None:
            lines.append(self.writer.format_line(ec.metric_name, tags, value, ts))

        # Domain-specific attribute lines
        lines.extend(
            extract_attribute_lines(
                state, ec.metric_name, tags, ts, self.writer.format_line
            )
        )

        return lines

    def start(self) -> None:
        """Register batch timers for all entity configs."""
        self._sync_batch_timers()

        entity_ids = list(self.entity_configs)
        if entity_ids:
            _LOGGER.info(
                "Tracking %d entities in batch mode: %s",
                len(entity_ids),
                ", ".join(entity_ids),
            )

    def _get_needed_batch_intervals(self) -> set[int]:
        """Return the set of batch intervals currently in use."""
        return {ec.batch_interval for ec in self.entity_configs.values()}

    def _sync_batch_timers(self) -> None:
        """Ensure one timer is running per unique batch interval in use."""
        needed = self._get_needed_batch_intervals()

        # Stop timers that are no longer needed
        for interval in list(self._batch_timers):
            if interval not in needed:
                self._batch_timers.pop(interval)()

        # Start timers that are missing
        for interval in needed:
            if interval not in self._batch_timers:
                self._batch_timers[interval] = async_track_time_interval(
                    self.hass,
                    self._make_flush_callback(interval),
                    timedelta(seconds=interval),
                )

    def _make_flush_callback(self, interval: int) -> Callable[..., Any]:
        """Create a periodic sampling callback for a specific batch interval."""

        async def _flush(_now: object = None) -> None:
            entity_ids = {
                eid
                for eid, ec in self.entity_configs.items()
                if ec.batch_interval == interval
            }
            now_ns = int(time.time() * 1e9)
            lines: list[str] = []
            recorded: list[AuditLogEntry] = []
            for eid in entity_ids:
                state = self.hass.states.get(eid)
                if state is None:
                    continue
                entity_lines = self._format_state_lines(eid, state, timestamp_ns=now_ns)
                if entity_lines:
                    value = _process_state(state.state)
                    entry = self._record_audit_entry(
                        eid, value, "batch", len(entity_lines)
                    )
                    if entry is not None:
                        recorded.append(entry)
                lines.extend(entity_lines)
            # Only count values as exported once Victoria Metrics accepted them.
            if lines and await self.writer.write_batch(lines):
                for entry in recorded:
                    self._last_exports[entry.entity_id] = entry

        return _flush

    @callback
    def set_batch_interval(self, entity_id: str, interval: int) -> None:
        """Change the batch flush interval for an entity."""
        ec = self.entity_configs.get(entity_id)
        if ec is None:
            return
        if ec.batch_interval == interval:
            return
        ec.batch_interval = interval
        self._sync_batch_timers()
        _LOGGER.info("Changed batch interval for %s to %ds", entity_id, interval)

    @callback
    def set_metric_name(self, entity_id: str, metric_name: str) -> None:
        """Change the metric name for an entity."""
        ec = self.entity_configs.get(entity_id)
        if ec is None:
            return
        if ec.metric_name == metric_name:
            return
        ec.metric_name = metric_name
        _LOGGER.info("Changed metric name for %s to %s", entity_id, metric_name)

    async def shutdown(self) -> None:
        """Clean up all listeners and send final sample."""
        for unsub in self._batch_timers.values():
            unsub()
        self._batch_timers.clear()

        # Final sample of all entities before closing
        now_ns = int(time.time() * 1e9)
        lines: list[str] = []
        for eid in self.entity_configs:
            state = self.hass.states.get(eid)
            if state is None:
                continue
            lines.extend(self._format_state_lines(eid, state, timestamp_ns=now_ns))
        if lines:
            await self.writer.write_batch(lines)
        await self.writer.close()


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up Victoria Metrics Exporter."""
    domain_data = hass.data.setdefault(DOMAIN, {})
    async_register_websocket_commands(hass)
    await async_register_panel(hass)
    async_register_more_info_js(hass)
    domain_data["panel_registered"] = True
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Victoria Metrics connection from config entry (UI)."""
    writer = VictoriaMetricsWriter(
        host=entry.data[CONF_HOST],
        port=entry.data[CONF_PORT],
        ssl=entry.data.get(CONF_SSL, False),
        verify_ssl=entry.data.get(CONF_VERIFY_SSL, True),
        token=entry.data.get(CONF_TOKEN) or None,
    )

    if not await writer.test_connection():
        await writer.close()
        # Raise rather than returning False: returning False marks the entry
        # permanently failed (state setup_error) and Home Assistant never
        # retries it, so a transient failure is fatal until someone reloads by
        # hand. On a host reboot HA regularly starts before Victoria Metrics is
        # accepting connections, which silently stopped every exported metric
        # for 13 hours. ConfigEntryNotReady puts the entry in setup_retry and
        # HA retries with backoff, and surfaces this message on the
        # integrations page. Deliberately no log call here: HA logs the retry
        # itself at debug level, and integrations are told not to log non-debug
        # messages about it.
        # https://developers.home-assistant.io/docs/integration_setup_failures/
        raise ConfigEntryNotReady(
            f"Cannot connect to Victoria Metrics at "
            f"{entry.data[CONF_HOST]}:{entry.data[CONF_PORT]}"
        )

    _LOGGER.info(
        "Connected to Victoria Metrics at %s:%s",
        entry.data[CONF_HOST],
        entry.data[CONF_PORT],
    )

    domain_data = hass.data.setdefault(DOMAIN, {})
    entity_configs, batch_interval = _build_entity_configs_from_options(entry.options)

    source_configs: list[dict[str, Any]] = list(entry.options.get(CONF_SOURCES, []))

    if not entity_configs and not source_configs:
        _LOGGER.warning(
            "No entity mappings or source sensors configured for Victoria Metrics. "
            "Use Settings > Devices & Services > Victoria Metrics > Configure "
            "to select entities for export, or add a Victoria Metrics source.",
        )

    manager = ExportManager(hass, writer, entity_configs, batch_interval)
    manager.start()

    reader: VictoriaMetricsReader | None = None
    source_coordinators: dict[str, SourceCoordinator] = {}
    if source_configs:
        reader = VictoriaMetricsReader(
            host=entry.data[CONF_HOST],
            port=entry.data[CONF_PORT],
            ssl=entry.data.get(CONF_SSL, False),
            verify_ssl=entry.data.get(CONF_VERIFY_SSL, True),
            token=entry.data.get(CONF_TOKEN) or None,
        )
        for src in source_configs:
            source_id = src.get("id")
            if not source_id:
                _LOGGER.warning(
                    "Skipping Victoria Metrics source without 'id': %s", src
                )
                continue
            coordinator = _build_source_coordinator(hass, reader, src)
            source_coordinators[source_id] = coordinator
        if source_coordinators:
            # Refresh concurrently so setup latency is bounded by the slowest
            # source rather than the sum of all sources.
            await asyncio.gather(
                *(
                    c.async_config_entry_first_refresh()
                    for c in source_coordinators.values()
                )
            )
            _LOGGER.info(
                "Configured %d Victoria Metrics source sensor(s)",
                len(source_coordinators),
            )

    # Store runtime data keyed by entry_id
    domain_data[entry.entry_id] = {
        "manager": manager,
        "writer": writer,
        "reader": reader,
        "source_configs": source_configs,
        "source_coordinators": source_coordinators,
    }

    # Forward platform setup
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


def _build_source_coordinator(
    hass: HomeAssistant,
    reader: VictoriaMetricsReader,
    source_config: dict[str, Any],
) -> SourceCoordinator:
    """Create a DataUpdateCoordinator for a single Victoria Metrics source."""
    name = str(source_config.get("name") or source_config["id"])
    query = str(source_config["query"])
    scan_interval = int(source_config.get("scan_interval", DEFAULT_SCAN_INTERVAL))

    async def _async_update() -> dict[str, Any] | None:
        result = await reader.query_instant(query)
        if result is None:
            return None
        value, labels, timestamp_s = result
        return {"value": value, "labels": labels, "timestamp": timestamp_s}

    return SourceCoordinator(
        hass,
        _LOGGER,
        name=f"victoria_metrics source {name}",
        update_method=_async_update,
        update_interval=timedelta(seconds=scan_interval),
    )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    domain_data = hass.data.get(DOMAIN, {})
    entry_data = domain_data.pop(entry.entry_id, None)
    if entry_data:
        manager = entry_data.get("manager")
        if manager:
            await manager.shutdown()
        reader = entry_data.get("reader")
        if reader is not None:
            await reader.close()

    return unload_ok
