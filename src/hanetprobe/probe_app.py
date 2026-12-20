"""Probe service."""

from __future__ import annotations

import argparse
import asyncio
import collections
import logging
import logging.config
import math
import os
import platform
import re
import signal
import sys
from asyncio.events import AbstractEventLoop
from asyncio.exceptions import CancelledError
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Final

import asyncio_paho
import box
import confuse
import yaml
from paho.mqtt.reasoncodes import ReasonCode

from . import __version__, common, dns_probe, ping_probe, publish

CONF_PROBE_DNS: Final = "dns"
CONF_PROBE_PING: Final = "ping"

DEFAULT_LOG_LEVEL: Final = "INFO"
DEFAULT_MQTT_PORT: Final = 1883
# Paho opens the connection on the event loop, which is blocked until then,
# so a broker that does not answer must not hold it for long.
DEFAULT_MQTT_CONNECT_TIMEOUT: Final = 1.0
DEFAULT_PROBE_PUBLISH_PRECISION: Final = 1
DEFAULT_PROBE_PING_PAYLOAD_SIZE: Final = 56
DEFAULT_PROBE_PING_PRIVILEGED: Final = False
DEFAULT_PROBE_INTERVAL: Final = 1.0
DEFAULT_PROBE_TIMEOUT: Final = 1.0
DEFAULT_QUERY_NAMES: list[str] = [
    "amazon.com",
    "apple.com",
    "facebook.com",
    "google.com",
    "microsoft.com",
    "netflix.com",
    "snapchat.com",
    "tiktok.com",
    "youtube.com",
]
DEFAULT_SENSOR_HISTORY_LEN: Final = 100
DEFAULT_SERVICE_NAME: Final = "Net probe service"
DEFAULT_TRANSPORT: Final = "tcp"

CONF_TEMPLATE: Final = {
    "service": {
        "id": confuse.Optional(str, default=None),
        "name": confuse.Optional(str, default=DEFAULT_SERVICE_NAME),
        "log-level": confuse.Choice(
            ["CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", None],
            default=None,
        ),
    },
    "mqtt": {
        "host": str,
        "port": confuse.Optional(int, DEFAULT_MQTT_PORT),
        "transport": confuse.Choice(["websockets", "tcp"], default=DEFAULT_TRANSPORT),
        "connect-timeout": confuse.Optional(float, DEFAULT_MQTT_CONNECT_TIMEOUT),
        "username": confuse.Optional(str),
        "password": confuse.Optional(str),
    },
    "probes": {
        CONF_PROBE_DNS: confuse.Sequence(
            {
                "name": str,
                "target-adr": str,
                "interval": confuse.Optional(float, DEFAULT_PROBE_INTERVAL),
                "timeout": confuse.Optional(float, DEFAULT_PROBE_TIMEOUT),
                "query-names": confuse.Optional(confuse.StrSeq(), DEFAULT_QUERY_NAMES),
                "history-len": confuse.Optional(int, DEFAULT_SENSOR_HISTORY_LEN),
                "publish-precision": confuse.Optional(
                    int, DEFAULT_PROBE_PUBLISH_PRECISION
                ),
            }
        ),
        CONF_PROBE_PING: confuse.Sequence(
            {
                "name": str,
                "target-adr": str,
                "interval": confuse.Optional(float, DEFAULT_PROBE_INTERVAL),
                "timeout": confuse.Optional(float, DEFAULT_PROBE_TIMEOUT),
                "history-len": confuse.Optional(int, DEFAULT_SENSOR_HISTORY_LEN),
                "payload-size": confuse.Optional(int, None),
                "payload_size": confuse.Optional(int, None),  # deprecated
                "publish-precision": confuse.Optional(
                    int, DEFAULT_PROBE_PUBLISH_PRECISION
                ),
                "privileged": confuse.Optional(bool, DEFAULT_PROBE_PING_PRIVILEGED),
            }
        ),
    },
    "compound": {
        "all-down": confuse.Sequence(
            {
                "name": str,
                "probes": confuse.Sequence(
                    {
                        "type": confuse.Choice([CONF_PROBE_DNS, CONF_PROBE_PING]),
                        "name": str,
                    }
                ),
            }
        ),
    },
    "logging": confuse.Optional({}, default=None),
}


logging.basicConfig(format="%(levelname)7s: %(message)s")

logger = logging.getLogger()

shutdown_event = asyncio.Event()

OFFLINE_PUBLISH_TIMEOUT: Final = 5.0
# How long to wait for the broker to answer a connection it has accepted.
MQTT_ANSWER_TIMEOUT: Final = 10.0
EXIT_CONFIGURATION_ERROR: Final = 1
# Docker and Podman name a container's host the first 12 hex digits of its ID.
CONTAINER_ID_HOSTNAME: Final = re.compile("[0-9a-f]{12}")


class ProbeService:
    """Probe service."""

    def __init__(self, loop: AbstractEventLoop, config: box.Box) -> None:
        """Initialize ProbeService."""
        self._loop = loop
        self._config = config
        self._node_id = f"{common.APPNAME}_{config.service.id}"
        self._mqtt = asyncio_paho.AsyncioPahoClient(
            client_id=self._node_id, loop=loop, transport=config.mqtt.transport
        )
        self._mqtt.connect_timeout = config.mqtt.connect_timeout

        dns_probes = [dns_probe.DnsProbe(cfg) for cfg in self._config.probes.dns]
        ping_probes = [ping_probe.PingProbe(cfg) for cfg in self._config.probes.ping]
        self._probes: Sequence[common.ProbeBase] = [*dns_probes, *ping_probes]

        self._compound_publisher: list[publish.CompositeAllConnectedPublisher] = []
        for publisher_config in self._config.compound.all_down:
            publisher = publish.create_composite_publisher(
                publisher_config, self._probes, self._node_id, self._mqtt
            )
            self._compound_publisher.append(publisher)

        self._online_sensor: publish.HassEntity | None = None
        # Discovery configs to republish after reconnect (broker may have lost retained messages)
        self._config_senders: list[Callable[[], Awaitable[None]]] = []
        self._run_task: asyncio.Task[None] | None = None
        self._stop_requested = False
        self._background: set[asyncio.Task[None]] = set()

    def stop(self) -> None:
        """Stop the service: publish the offline state and disconnect.

        A repeated stop, such as a second signal, does not interrupt that.
        """
        if self._stop_requested:
            return
        self._stop_requested = True
        if self._run_task is not None:
            self._run_task.cancel()

    async def _run_probes(self) -> None:
        publisher_lookup: dict[
            common.ProbeBase, list[publish.CompositeAllConnectedPublisher]
        ] = {}
        for pub in self._compound_publisher:
            self._config_senders.append(pub.send_configuration)

            # make lookup dictionary (from probe instance to compound publisher)
            for probe in pub.probes:
                publisher_lookup.setdefault(probe, []).append(pub)
        await asyncio.gather(
            *(pub.send_configuration() for pub in self._compound_publisher)
        )

        async def on_update_published(probe: common.ProbeBase) -> None:
            publishers = publisher_lookup.get(probe, [])
            await asyncio.gather(*(publisher.send_state() for publisher in publishers))

        # A task group cancels the other probes if one fails.
        async with asyncio.TaskGroup() as probes:
            for probe in self._probes:
                probes.create_task(self._run_probe(probe, on_update_published))
            logger.info(
                "%d probe(s) started: %s",
                len(self._probes),
                [p.name for p in self._probes],
            )

    async def _run_probe(
        self,
        probe: common.ProbeBase,
        published_callback: Callable[[common.ProbeBase], Awaitable[None]],
    ) -> None:
        logger.debug("Start probe query loop '%s'.", probe.name)
        # A publish waiting for a broker that does not answer must not stop the
        # measurements, so it is given until the next measurement is due.
        deadline = probe.probe_config.interval
        what = f"{probe.probe_type} probe {probe.name}"
        try:
            publisher = publish.ProbePublisher(probe, self._mqtt, self._node_id)
            self._config_senders.append(publisher.send_configuration)
            # The configuration is not given up at the deadline: without it,
            # Home Assistant has no entities for the probe until a reconnect.
            configuring = asyncio.create_task(publisher.send_configuration())
            self._background.add(configuring)
            configuring.add_done_callback(self._background.discard)
            await asyncio.wait({configuring}, timeout=deadline)

            while True:
                await probe.probe()
                await _publish_within(
                    deadline,
                    asyncio.gather(publisher.send_state(), published_callback(probe)),
                    f"{what} measurement",
                )
        except CancelledError:
            logger.debug("Probe query loop '%s' cancelled.", probe.name)
            raise

    async def _on_mqtt_connect(self, reason_code: ReasonCode) -> None:
        if not reason_code.is_failure:
            logger.info(
                "Connected to MQTT server %s on port %d",
                self._config.mqtt.host,
                self._config.mqtt.port,
            )
            await self._republish_after_reconnect()
        else:
            logger.warning(
                "Error connecting to MQTT server %s on port %d: %s",
                self._config.mqtt.host,
                self._config.mqtt.port,
                reason_code,
            )

    async def _republish_after_reconnect(self) -> None:
        """Restore online state (cleared by last will) and discovery configs."""
        if self._online_sensor is None:
            return
        try:
            await self._online_sensor.send_configuration()
            await asyncio.gather(*(sender() for sender in self._config_senders))
        except Exception as ex:
            logger.warning("Error republishing configuration after reconnect: %s", ex)
        if self._stop_requested:
            # The offline state is being published; online must not follow it.
            return
        await self._online_sensor.send_state(
            publish.HASS_STATE_CONNECTED, qos=1, retain=True
        )
        logger.info("Online state and configurations republished after reconnect.")

    def _on_mqtt_disconnect(self, reason_code: ReasonCode) -> None:
        if not reason_code.is_failure:
            logger.info(
                "Disconnected from MQTT server %s",
                self._config.mqtt.host,
            )
        else:
            logger.warning(
                "Unexpected disconnected from MQTT server %s: %s",
                self._config.mqtt.host,
                reason_code,
            )

    def _configure_mqtt(self, will_topic: str) -> None:
        self._mqtt.enable_logger(logger)

        if self._config.mqtt.username:
            self._mqtt.username_pw_set(
                self._config.mqtt.username,
                self._config.mqtt.password,
            )

        # Set MQTT last will message (ungracefully disconnected message) before connect
        self._mqtt.will_set(
            will_topic,
            publish.HASS_STATE_DISCONNECTED,
            qos=1,
            retain=True,
        )

    async def _connect_mqtt(self) -> None:
        sleep_on_error = 0
        max_sleep_on_error = 10
        while True:
            try:
                if sleep_on_error > 0:
                    sleep_time = (
                        sleep_on_error
                        if sleep_on_error < max_sleep_on_error
                        else max_sleep_on_error
                    )
                    logger.debug(
                        "Sleep %f sec before mqtt retry.",
                        sleep_time,
                    )
                    await asyncio.sleep(sleep_time)

                # A broker that accepts the connection may still never answer.
                answer = asyncio.timeout(MQTT_ANSWER_TIMEOUT)
                async with answer:
                    await self._mqtt.asyncio_connect(
                        self._config.mqtt.host,
                        port=self._config.mqtt.port,
                    )

                logger.info(
                    "Connected to MQTT server %s on port %d",
                    self._config.mqtt.host,
                    self._config.mqtt.port,
                )

                # Paho mqtt will reconnect automatic when first connected
                # add callbacks after initial connect
                # Paho's callback API version 2: the client, userdata, flags,
                # reason code and properties.
                self._mqtt.on_disconnect = (
                    lambda _client, _userdata, _flags, reason_code, _properties: (
                        self._on_mqtt_disconnect(reason_code)
                    )
                )
                self._mqtt.asyncio_listeners.add_on_connect(
                    lambda _client, _userdata, _flags, reason_code, _properties: (
                        self._on_mqtt_connect(reason_code)
                    )
                )

                break

            except CancelledError as ex:
                raise ex
            except Exception as ex:
                if isinstance(ex, TimeoutError) and answer.expired():
                    # Not the socket's own timeout, which is a TimeoutError too.
                    ex = TimeoutError(f"no answer within {MQTT_ANSWER_TIMEOUT} sec")
                logger.warning(
                    "Unable to connect to mqtt host %s: %s",
                    self._config.mqtt.host,
                    ex,
                )
                sleep_on_error += 2

    async def run(self) -> None:
        """Run service."""
        service_online_sensor = make_online_sensor(
            self._mqtt, self._node_id, self._config.service.name
        )

        self._online_sensor = service_online_sensor
        self._configure_mqtt(service_online_sensor.state_topic)

        self._run_task = asyncio.current_task()
        if self._stop_requested:
            return
        # Leaving the context disconnects and waits until DISCONNECT is sent.
        async with self._mqtt:
            try:
                await self._connect_mqtt()
                await service_online_sensor.send_configuration()
                logger.info("Sensor configurations published to MQTT.")
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(self._run_probes())
                    tasks.create_task(
                        service_online_sensor.send_state(
                            publish.HASS_STATE_CONNECTED, qos=1, retain=True
                        )
                    )
            except CancelledError:
                if not self._stop_requested:
                    raise
                if self._run_task is not None:
                    self._run_task.uncancel()
            finally:
                # Also when the service ends with an error: a clean disconnect
                # keeps the broker from publishing the last will. From here on,
                # a stop must not interrupt this, nor a reconnect publish online.
                self._stop_requested = True
                await self._publish_offline(service_online_sensor)
        logger.debug("Probe run-task complete")

    async def _publish_offline(self, online_sensor: publish.HassEntity) -> None:
        """Publish the offline state before a planned disconnect.

        When the client is not connected, the broker has already published the
        last will, which is the same offline state.
        """
        if not self._mqtt.is_connected():
            return
        try:
            await asyncio.wait_for(
                online_sensor.send_state(
                    publish.HASS_STATE_DISCONNECTED, qos=1, retain=True
                ),
                OFFLINE_PUBLISH_TIMEOUT,
            )
        except TimeoutError:
            logger.warning("Timed out publishing the offline state.")


async def _publish_within(
    deadline: float, publishing: Awaitable[Any], what: str
) -> None:
    """Publish, or stop waiting for it when the deadline passes."""
    try:
        await asyncio.wait_for(publishing, deadline)
    except TimeoutError:
        publish.publish_errors.failed(
            what, f"not published within {deadline} s, measuring goes on"
        )


def make_online_sensor(
    mqtt: asyncio_paho.AsyncioPahoClient, node_id: str, service_name: str
) -> publish.HassEntity:
    """Create the binary sensor for the service's online state."""
    return publish.HassEntity(
        mqtt=mqtt,
        component=publish.HASS_COMPONENT_BINARY_SENSOR,
        node_id=node_id,
        object_id=common.APPNAME,
        hass_config={
            publish.HASS_CONF_DEVICE_CLASS: publish.HASS_DEVICE_CLASS_CONNECTIVITY,
            publish.HASS_CONF_ENTITY_CATEGORY: publish.HASS_ENTITY_CATEGORY_DIAGNOSTIC,
            publish.HASS_CONF_DEVICE: {
                publish.HASS_ATTR_NAME: service_name,
                publish.HASS_ATTR_IDENTIFIERS: node_id,
                publish.HASS_ATTR_MANUFACTURER: "Tore Amundsen",
                publish.HASS_ATTR_MODEL: "Python",
                publish.HASS_ATTR_SW_VERSION: __version__,
            },
        },
        update_interval=None,
    )


def load_configuration(config_file: str) -> box.Box:
    """Load configuration."""
    config = confuse.Configuration(common.APPNAME, read=False)
    config.set_file(config_file)
    template_config = config.get(CONF_TEMPLATE)

    if template_config.service["id"] is None:
        template_config.service["id"] = _default_service_id()
    for ping_config in template_config.probes.ping:
        _resolve_ping_payload_size(ping_config)

    raw_config = yaml.safe_load(config.dump())
    _warn_about_unknown_keys(raw_config, CONF_TEMPLATE, "")
    if "logging" in raw_config:
        template_config["logging"] = raw_config["logging"]
        if (
            "log-level" in template_config.service
            and template_config.service["log-level"] is not None
        ):
            logger.warning(
                (
                    "Logging configuration found in config file. Ignoring log-level "
                    "setting %s from service setting."
                ),
                template_config.service["log-level"],
            )
    elif template_config.service["log-level"] is None:
        template_config.service["log-level"] = DEFAULT_LOG_LEVEL

    boxed_config = box.Box(template_config, frozen_box=True)
    validate_config(boxed_config)

    return boxed_config


def _warn_about_unknown_keys(value: Any, template: Any, path: str) -> None:
    """Warn about keys the template does not know, such as misspelled settings."""
    if isinstance(template, confuse.Optional):
        template = template.subtemplate
    if isinstance(template, confuse.MappingTemplate):
        template = template.subtemplates
    if isinstance(template, confuse.Sequence) and isinstance(value, list):
        for index, item in enumerate(value):
            _warn_about_unknown_keys(item, template.subtemplate, f"{path}[{index}]")
    elif isinstance(template, dict) and template and isinstance(value, dict):
        # An empty template, as for the logging section, takes any keys.
        for key, item in value.items():
            key_path = f"{path}.{key}" if path else str(key)
            if key in template:
                _warn_about_unknown_keys(item, template[key], key_path)
            else:
                logger.warning("Unknown configuration key %s is ignored.", key_path)


def _default_service_id() -> str:
    """Use the host name, and warn if it is one a container got from its ID."""
    hostname = platform.node()
    if CONTAINER_ID_HOSTNAME.fullmatch(hostname):
        logger.warning(
            "service.id is not set, so the host name %s is used. It looks like a "
            "container ID, which changes when the container is recreated, and "
            "Home Assistant then sees a new device. Set service.id, or the "
            "container's hostname.",
            hostname,
        )
    return hostname


def _resolve_ping_payload_size(ping_config: dict[str, Any]) -> None:
    """Use payload-size, falling back to the deprecated payload_size key."""
    deprecated_size = ping_config.pop("payload_size")
    if deprecated_size is not None:
        logger.warning(
            "ping probe %s: payload_size is deprecated, use payload-size.",
            ping_config["name"],
        )
    if ping_config["payload-size"] is None:
        ping_config["payload-size"] = (
            DEFAULT_PROBE_PING_PAYLOAD_SIZE
            if deprecated_size is None
            else deprecated_size
        )


def configure_logging(config: box.Box) -> None:
    """Apply the logging section of the configuration, or the log level."""
    if config.logging is not None:
        # Unlike dictConfig's default, keep the loggers the section does not name.
        logging.config.dictConfig(
            {"disable_existing_loggers": False, **config.logging.to_dict()}
        )
        logger.debug("Logging configuration updated from config file.")
    else:
        logger.setLevel(config.service.log_level)
        logger.debug(
            "Using default logging configuration with level %s.",
            logger.level,
        )


def validate_config(config: box.Box) -> None:
    """Validate configuration."""

    def check_duplicate_name(probes: Sequence[box.Box], element_type: str) -> None:
        probe_names = [probe.name for probe in probes]
        duplicates = [
            item
            for item, count in collections.Counter(probe_names).items()
            if count > 1
        ]
        if duplicates:
            raise confuse.ConfigError(
                f"Duplicate {element_type} probe name(s): {duplicates}"
            )

    connect_timeout = config.mqtt.connect_timeout
    if not (math.isfinite(connect_timeout) and connect_timeout > 0):
        raise confuse.ConfigError(
            f"mqtt connect-timeout must be a number above 0, not {connect_timeout}."
        )
    check_duplicate_name(config.probes.dns, "dns probe")
    check_duplicate_name(config.probes.ping, "ping probe")
    check_duplicate_name(config.compound.all_down, "compound all-down")

    for probe_type in (CONF_PROBE_DNS, CONF_PROBE_PING):
        for probe_config in config.probes[probe_type]:
            _validate_probe(probe_type, probe_config)
    for cfg in config.compound.all_down:
        if not cfg.probes:
            raise confuse.ConfigError(f"compound all-down {cfg.name} has no probes.")
    _check_entity_ids(config)

    dns_probes = [cfg.name for cfg in config.probes.dns]
    ping_probes = [cfg.name for cfg in config.probes.ping]
    for cfg in config.compound.all_down:
        for probe_cfg in cfg.probes:
            if probe_cfg.type == CONF_PROBE_DNS and probe_cfg.name not in dns_probes:
                raise confuse.ConfigError(
                    f"dns probe {probe_cfg.name} used by {cfg.name} not found."
                )
            if probe_cfg.type == CONF_PROBE_PING and probe_cfg.name not in ping_probes:
                raise confuse.ConfigError(
                    f"ping probe {probe_cfg.name} used by {cfg.name} not found."
                )


def _validate_probe(probe_type: str, probe_config: box.Box) -> None:
    def invalid(setting: str, requirement: str) -> confuse.ConfigError:
        return confuse.ConfigError(
            f"{probe_type} probe {probe_config.name}: {setting} must be "
            f"{requirement}, not {getattr(probe_config, setting.replace('-', '_'))}."
        )

    if probe_config.history_len < 1:
        raise invalid("history-len", "at least 1")
    for setting in ("interval", "timeout"):
        value = getattr(probe_config, setting)
        if not (math.isfinite(value) and value > 0):
            raise invalid(setting, "a number above 0")
    if probe_type == CONF_PROBE_DNS and not probe_config.query_names:
        raise invalid("query-names", "a list of at least one name")
    if probe_type == CONF_PROBE_PING and probe_config.payload_size < 0:
        raise invalid("payload-size", "0 or more")


def _check_entity_ids(config: box.Box) -> None:
    """Fail when names differ but give the same Home Assistant entity id."""
    owners: dict[str, str] = {publish.slugify(common.APPNAME): "the service"}

    def claim(object_id: str, owner: str) -> None:
        slug = publish.slugify(object_id)
        other = owners.setdefault(slug, owner)
        if other != owner:
            raise confuse.ConfigError(
                f"{owner} and {other} give the same Home Assistant entity id "
                f"{slug}. Rename one of them."
            )

    for probe_type in (CONF_PROBE_DNS, CONF_PROBE_PING):
        for probe_config in config.probes[probe_type]:
            owner = f"{probe_type} probe {probe_config.name}"
            for object_id in publish.probe_object_ids(probe_type, probe_config.name):
                claim(object_id, owner)
    for cfg in config.compound.all_down:
        claim(publish.compound_object_id(cfg.name), f"compound all-down {cfg.name}")


async def main() -> int:
    """Start probe service, and return the exit code."""
    parser = argparse.ArgumentParser(description="Home Assistant Net probe service.")
    parser.add_argument(
        "config",
        nargs="?",
        default="probe.yaml",
        help="Yaml configuration file. Default is probe.yaml.",
    )
    args = parser.parse_args()

    loop = asyncio.get_running_loop()
    running: list[ProbeService] = []

    def on_signal(sig: signal.Signals) -> None:
        logger.info(
            "Received %s signal from parent process %s. %s.",
            sig.name,
            os.getppid(),
            "Restarting" if sig == signal.SIGHUP else "Shutting down",
        )
        if sig != signal.SIGHUP:
            shutdown_event.set()
        for service in running:
            service.stop()

    for sig in signal.SIGHUP, signal.SIGTERM, signal.SIGINT:
        loop.add_signal_handler(sig, on_signal, sig)

    while shutdown_event.is_set() is False:
        try:
            config = load_configuration(args.config)
        except confuse.ConfigError as err:
            logger.error("Configuration error: %s", err)
            return EXIT_CONFIGURATION_ERROR
        else:
            try:
                configure_logging(config)
            except (ValueError, TypeError, AttributeError, ImportError) as err:
                logger.error("Logging configuration error: %s", err)
                return EXIT_CONFIGURATION_ERROR
            else:
                if not config.probes.dns and not config.probes.ping:
                    logger.error("No probes configured. Exit.")
                    return EXIT_CONFIGURATION_ERROR

                logger.info("Starting probe service...")

                service = ProbeService(loop, config)
                running.append(service)
                try:
                    await service.run()
                finally:
                    running.remove(service)

                logger.info("Successfully stopped.")
    return 0


def run() -> None:
    """Run probe service until it is stopped."""
    sys.exit(asyncio.run(main()))
