"""
Main entry point for Raspberry Pi 4 Smart Desk & KVM Controller (MQTT Native).
"""

import json
import logging
import math
import platform
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional
from uuid import UUID, uuid4

import uvicorn

from desk_controller import __version__
from desk_controller.config import load_config, resolve_config_path
from desk_controller.core.kvm import (
    KVM_REQUEST_TOPIC,
    KVMHardwareCommand,
    KVMHardwareResult,
    KVMSwitchRequest,
    kvm_hardware_command_topic,
    kvm_hardware_result_topic,
    parse_kvm_hardware_result_topic,
)
from desk_controller.core.models import DeviceStatus
from desk_controller.core.mqtt_client import MQTTClientHelper
from desk_controller.core.network import get_lan_ip
from desk_controller.core.pending_requests import PendingWorkstationRequests
from desk_controller.core.usb_observation import (
    USB_OBSERVATION_CONFIG_TOPIC,
    USBPresenceObservation,
    USBSentinelConfig,
    parse_usb_observation_topic,
    usb_observation_topic,
)
from desk_controller.core.workstation_slots import (
    WorkstationSlotCommand,
    WorkstationSlotResult,
    parse_slot_result_topic,
    parse_workstation_topic,
    slot_command_topic,
    slot_result_topic,
)
from desk_controller.pi_controller.api.app import (
    app,
    configure_command_publisher,
    configure_usb_hub_api,
    ingest_mqtt_telemetry,
)
from desk_controller.pi_controller.api.config_ui import configure_config_ui
from desk_controller.pi_controller.deck_visual import (
    StatusKey,
    ha_toggle_status,
    host_status,
    keypad_status,
)
from desk_controller.pi_controller.drivers.monitor_ddc import MonitorDDCController
from desk_controller.pi_controller.drivers.streamdeck_mgr import (
    StreamDeckKeyPress,
    StreamDeckManager,
)
from desk_controller.pi_controller.drivers.usb_switch import (
    create_usb_controller,
)
from desk_controller.pi_controller.ha_keypad import (
    press_keypad_button,
    read_keypad_led,
)
from desk_controller.pi_controller.ha_scene_state import SceneObserver
from desk_controller.pi_controller.ha_toggle import (
    press_state_action,
    press_toggle,
    read_toggle_state,
)
from desk_controller.pi_controller.integrations.homeassistant import HomeAssistantClient
from desk_controller.pi_controller.kvm_convergence import (
    TOGGLE,
    KVMConvergence,
    KVMConvergenceState,
)
from desk_controller.pi_controller.release_update import PiReleaseUpdate
from desk_controller.pi_controller.streamdeck_layout import (
    DYNAMIC_DATETIME_ACTIONS,
    MAX_STREAMDECK_KEY_COUNT,
    configured_streamdeck_buttons,
    configured_usb_ports,
    datetime_button_label,
)
from desk_controller.pi_controller.workstation_deck import (
    SelectedWorkstationDeck,
)

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("MainController")


class DeskControllerApp:
    DEVICE_ID = "rpi_desk_controller"
    DEVICE_NAME = "Raspberry Pi Desk Controller"
    STREAMDECK_TOPIC = "desk/rpi_desk_controller/streamdeck"
    USB_HUB_TOPIC = "desk/rpi_desk_controller/usb_hub"

    @property
    def device_id(self) -> str:
        return getattr(self, "_device_id", None) or self.DEVICE_ID

    @device_id.setter
    def device_id(self, val: str) -> None:
        self._device_id = val

    @property
    def device_name(self) -> str:
        return getattr(self, "_device_name", None) or self.DEVICE_NAME

    @device_name.setter
    def device_name(self, val: str) -> None:
        self._device_name = val

    def __init__(self, config_path: Optional[str] = None):
        self.config_path = resolve_config_path(config_path)
        self.config = load_config(str(self.config_path))
        self._stop_event = threading.Event()

        controller_conf = self.config.get("controller", {})
        self.device_id = str(controller_conf.get("device_id") or self.DEVICE_ID).strip()
        self.device_name = str(controller_conf.get("name") or self.DEVICE_NAME).strip()
        self.STREAMDECK_TOPIC = f"desk/{self.device_id}/streamdeck"
        self.USB_HUB_TOPIC = f"desk/{self.device_id}/usb_hub"
        acroname_conf = self.config.get("acroname", {})
        usb_switch_conf = self.config.get("usb_switch", {})
        monitors_conf = self.config.get("monitors", [{}])
        monitor_conf = monitors_conf[0] if monitors_conf else {}
        simulate_hardware = self.config.get("hardware", {}).get("simulate", False)
        # ``acroname`` remains as a compatibility alias because older
        # integrations and tests access that attribute directly.
        self.acroname = create_usb_controller(
            self.config,
            simulate=simulate_hardware,
        )
        self.monitor = MonitorDDCController(
            display_id=monitor_conf.get("display_id", 1),
            simulate=simulate_hardware,
            use_alt_addressing=bool(monitor_conf.get("use_alt_addressing", False)),
            verify_writes=(
                getattr(self.acroname, "DRIVER", "") == "none"
                and not bool(monitor_conf.get("use_alt_addressing", False))
            ),
        )

        ha_conf = self.config.get("homeassistant", {})
        self.homeassistant_enabled = bool(ha_conf.get("enabled", True))
        self.ha = HomeAssistantClient(
            base_url=ha_conf.get("url", "http://homeassistant.local:8123"),
            token=ha_conf.get("token", ""),
        )
        self._scene_observer = SceneObserver(self.ha)

        sd_brightness = self.config.get("streamdeck", {}).get("brightness", 85)
        streamdeck_conf = self.config.get("streamdeck", {})
        try:
            pending_timeout = float(streamdeck_conf.get("pending_request_timeout", 300))
        except (TypeError, ValueError):
            pending_timeout = 300.0
        if not math.isfinite(pending_timeout) or pending_timeout <= 0:
            pending_timeout = 300.0
        try:
            pending_retry_interval = float(
                streamdeck_conf.get("pending_retry_interval", 5)
            )
        except (TypeError, ValueError):
            pending_retry_interval = 5.0
        if not math.isfinite(pending_retry_interval) or pending_retry_interval <= 0:
            pending_retry_interval = 5.0
        self._pending_workstation_requests = PendingWorkstationRequests(
            timeout=pending_timeout,
            retry_interval=pending_retry_interval,
        )
        self.streamdeck = StreamDeckManager(
            key_callback=self._handle_key_press, brightness=sd_brightness
        )
        self.physical_buttons = configured_streamdeck_buttons(self.config)
        self.buttons = dict(self.physical_buttons)
        self.usb_ports = {
            index: values["name"]
            for index, values in configured_usb_ports(self.config).items()
        }
        usb_hub_conf = self.config.get("usb_hub", {})
        self._hub_telemetry_interval = max(
            2,
            int(usb_hub_conf.get("telemetry_interval", 10)),
        )
        self._last_hub_telemetry = 0.0
        self._lan_ip = ""
        self.current_pc = int(
            usb_switch_conf.get(
                "default_channel",
                acroname_conf.get("default_channel", 0),
            )
        )
        if self.current_pc not in (0, 1):
            raise ValueError("usb_switch.default_channel must be 0 or 1")
        self._kvm_lock = threading.RLock()
        self._kvm_admission_lock = threading.RLock()
        self._remote_kvm_lock = threading.RLock()
        self._remote_kvm_waiters: Dict[str, Dict[str, Any]] = {}
        self._kvm_request_ids: Dict[str, float] = {}
        self._kvm_worker: Optional[threading.Thread] = None
        self._usb_observation_condition = threading.Condition(threading.RLock())
        self._usb_observations: Dict[str, Dict[str, Any]] = {}
        self.workstation_deck = SelectedWorkstationDeck(self.physical_buttons)
        self.buttons = self.workstation_deck.resolve(self._get_active_hostname())
        self.kvm_fault = False
        self._kvm_switch_in_flight = False
        self._kvm_pending_target: Optional[int] = None
        self.active_audio_device = ""
        self._audio_state_by_host: Dict[str, str] = {}
        self.active_groups: Dict[str, int] = {}
        self._ha_toggle_states: Dict[int, str] = {}
        self._keypad_led_states: Dict[int, str] = {}
        self._keypad_led_generation: Dict[int, int] = {}
        self._keypad_pending: set[int] = set()
        self._keypad_failures: set[int] = set()
        self._keypad_ack_until: Dict[int, float] = {}
        self._keypad_lock = threading.RLock()
        self._deck_render_lock = threading.RLock()
        self._last_keypad_poll = 0.0
        self._ha_toggle_in_flight: set[str] = set()
        self._ha_toggle_pending: Dict[str, Dict[str, Any]] = {}
        self._ha_toggle_failures: set[int] = set()
        self._ha_toggle_lock = threading.RLock()
        self._last_ha_toggle_poll = 0.0
        # Scene presses wait for Home Assistant to report the scene (or "off")
        # before the key settles; group -> {"key", "want", "deadline"}.
        self._scene_pending: Dict[str, Dict[str, Any]] = {}
        # key -> monotonic time until which a failed press shows a red border
        self._scene_error_until: Dict[int, float] = {}
        self._scene_lock = threading.RLock()
        self._last_monitor_check = 0.0
        self._monitor_observer: Optional[threading.Thread] = None
        self._monitor_generation = 0
        self._monitor_source = (
            "unknown"
            if getattr(self.acroname, "DRIVER", "") == "none"
            and self.config.get("kvm", {}).get("usb_controller", "pi") == "pi"
            and self.config.get("kvm", {}).get("monitor_controller", "pi") == "pi"
            else None
        )
        self._clock_display_minute: Optional[str] = None
        # When the Pi owns a hub that reports its real upstream host, that
        # reading *is* the selected computer, and the convergence loop keeps
        # USB and then the monitor working toward each request until both
        # arrive. Other ownership modes keep the one-shot transaction below.
        self._kvm_convergence: Optional[KVMConvergence] = None
        if self._usb_host_is_observable():
            self._kvm_convergence = KVMConvergence(
                read_usb=self.acroname.read_upstream_channel,
                set_usb=self.acroname.switch_upstream_channel,
                set_monitor=self._converge_monitor,
                on_change=self._on_kvm_convergence_change,
            )

        # Setup MQTT Client with HA credentials
        mqtt_conf = self.config.get("mqtt", {})
        mqtt_mode = str(mqtt_conf.get("mode", "external")).strip().lower()
        broker_ip = (
            "127.0.0.1"
            if mqtt_mode == "local"
            else mqtt_conf.get("broker", "homeassistant.local")
        )
        port = mqtt_conf.get("port", 1883)
        username = mqtt_conf.get("username", "")
        password = mqtt_conf.get("password", "")

        self.mqtt = MQTTClientHelper(
            client_id=self.device_id,
            broker=broker_ip,
            port=port,
            username=username,
            password=password,
            on_message_callback=self._on_mqtt_message,
            on_connect_callback=self._on_mqtt_connected,
        )
        configure_command_publisher(self.mqtt.publish)
        configure_usb_hub_api(
            self._get_usb_hub_status,
            self._control_usb_hub_port,
            self._control_usb_hub,
        )
        self._release_update = PiReleaseUpdate(Path.cwd(), self._request_restart)
        updates_conf = self.config.get("updates", {})
        if not isinstance(updates_conf, dict):
            updates_conf = {}
        self._auto_update_enabled = bool(updates_conf.get("auto_update", True))
        try:
            check_minutes = float(updates_conf.get("check_interval_minutes", 60))
        except (TypeError, ValueError):
            check_minutes = 60.0
        if not math.isfinite(check_minutes) or check_minutes < 5:
            check_minutes = 60.0
        self._auto_update_interval = check_minutes * 60.0
        self._auto_update_thread: Optional[threading.Thread] = None
        configure_config_ui(
            self.config_path,
            restart_callback=self._request_restart,
            connection_status_provider=self._connection_status,
            streamdeck_layout_provider=self.streamdeck.layout,
            streamdeck_visual_provider=self._status_visuals,
            streamdeck_image_size_provider=self.streamdeck.key_image_size,
            release_update_service=self._release_update,
        )

    def _connection_status(self) -> Dict[str, Any]:
        """Return current, secret-free connection and authentication health."""
        mqtt_conf = self.config.get("mqtt", {})
        mqtt_mode = str(mqtt_conf.get("mode", "external")).strip().lower()
        mqtt_connected = self.mqtt.is_connected
        health_provider = getattr(self.mqtt, "connection_health", None)
        mqtt_health = (
            health_provider()
            if callable(health_provider)
            else {
                "disconnected_seconds": None,
                "last_disconnect_reason": None,
                "recovery_count": 0,
            }
        )
        mqtt_username = str(mqtt_conf.get("username", "")).strip()
        if mqtt_connected and mqtt_username:
            mqtt_detail = f"Broker accepted credentials for {mqtt_username}."
        elif mqtt_connected:
            mqtt_detail = "Connected without a username."
        else:
            mqtt_detail = "The controller is not connected to the broker."

        if self.homeassistant_enabled:
            homeassistant_status = self.ha.connection_status()
            homeassistant_status["enabled"] = True
            homeassistant_status["url"] = self.ha.base_url
        else:
            homeassistant_status = {
                "enabled": False,
                "status": "disabled",
                "authenticated": False,
                "http_status": None,
                "url": self.ha.base_url,
                "detail": "Home Assistant integration is disabled.",
            }

        return {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "mqtt": {
                "status": ("connected" if mqtt_connected else "disconnected"),
                "connected": mqtt_connected,
                "mode": mqtt_mode,
                "broker": self.mqtt.broker,
                "port": self.mqtt.port,
                "detail": mqtt_detail,
                "disconnected_seconds": mqtt_health.get("disconnected_seconds"),
                "last_disconnect_reason": mqtt_health.get("last_disconnect_reason"),
                "recovery_count": mqtt_health.get("recovery_count", 0),
            },
            "homeassistant": homeassistant_status,
            "ha_toggles": dict(getattr(self, "_ha_toggle_states", {})),
            "ha_pending": self._ha_pending_keys(),
            "ha_failures": list(getattr(self, "_ha_toggle_failures", set())),
            "scene_status": self._scene_statuses(),
            "scene_pending": self._scene_pending_keys(),
            "scene_errors": self._scene_error_keys(),
            "keypad_leds": dict(getattr(self, "_keypad_led_states", {})),
            "keypad_pending": list(getattr(self, "_keypad_pending", set())),
            "keypad_failures": list(getattr(self, "_keypad_failures", set())),
            "keypad_ack": list(getattr(self, "_keypad_ack_until", {})),
            "deck_visuals": self._status_visuals(),
            "active_host": self._observed_host(),
            "kvm_fault": getattr(self, "kvm_fault", False),
        }

    def _auto_update_loop(self) -> None:
        """Periodically check for verified newer GitHub releases and apply them."""
        # Wait after startup so a freshly booted controller settles and confirms
        # health before considering another update.
        if self._stop_event.wait(120):
            return
        while not self._stop_event.is_set():
            try:
                result = self._release_update.check_and_schedule_auto_update()
                if result.get("action") == "scheduled":
                    return
            except Exception:
                logger.exception("Pi auto-update check failed")
            if self._stop_event.wait(self._auto_update_interval):
                return

    def _start_auto_updater(self) -> None:
        if not getattr(self, "_auto_update_enabled", True):
            logger.info("Pi automatic updates are disabled in configuration")
            return
        thread = threading.Thread(
            target=self._auto_update_loop,
            name="pi-auto-updater",
            daemon=True,
        )
        self._auto_update_thread = thread
        thread.start()
        logger.info(
            "Pi automatic updates enabled (checking every %.0f minutes)",
            self._auto_update_interval / 60.0,
        )

    def _request_restart(self):
        """Ask the main loop to shut down cleanly for systemd to restart it."""
        logger.info("Controller restart requested from configuration UI")
        timer = threading.Timer(0.75, self._stop_event.set)
        timer.daemon = True
        timer.start()

    def _on_mqtt_connected(self):
        """Restore retained discovery and KVM state after every connection."""
        self._lan_ip = get_lan_ip(self.mqtt.broker, self.mqtt.port)
        if getattr(self, "homeassistant_enabled", True):
            self.register_ha_kvm_discovery()
            self.register_ha_streamdeck_discovery()
            self.register_ha_usb_hub_discovery()
        status = DeviceStatus(
            device_id=self.device_id,
            hostname=platform.node(),
            os_type="linux",
            lan_ip=self._lan_ip,
            app_version=__version__,
        ).model_dump(mode="json")
        if not self.mqtt.publish(
            f"desk/{self.device_id}/status",
            status,
            retain=True,
        ):
            logger.warning("Failed publishing retained controller status")
        with self._kvm_lock:
            observed_host = self._observed_host()
            kvm_fault = self.kvm_fault
        self.mqtt.publish(
            "desk/kvm/state",
            (observed_host or "unknown").upper(),
            retain=True,
        )
        self.mqtt.publish(
            "desk/kvm/availability",
            "offline" if kvm_fault or observed_host not in {"pc1", "pc2"} else "online",
            retain=True,
        )
        self._publish_streamdeck_layout()
        self._publish_streamdeck_state()
        self._publish_usb_observation_config()
        self._publish_usb_hub_config()
        self._publish_usb_hub_state()

    def _get_active_hostname(self) -> str:
        """Returns the active workstation device_id based on KVM channel."""
        workstations = self.config.get(
            "workstations",
            {"pc1": "computer-one", "pc2": "computer-two"},
        )
        return workstations.get(
            f"pc{self.current_pc + 1}",
            "computer-one" if self.current_pc == 0 else "computer-two",
        )

    def _configured_workstation_ids(self) -> set:
        workstations = self.config.get("workstations", {})
        return {
            str(device_id).strip()
            for device_id in workstations.values()
            if str(device_id).strip()
        }

    def _resolve_kvm_controller(
        self,
        component: str,
        active_pc: Optional[int] = None,
    ) -> str:
        """Resolve a component owner to ``pi`` or an exact workstation ID."""
        if component not in {"monitor", "usb"}:
            raise ValueError("KVM component must be monitor or usb")
        owner = str(
            self.config.get("kvm", {}).get(
                f"{component}_controller",
                "pi",
            )
        ).strip()
        if not owner or owner == "pi":
            return "pi"
        if active_pc is None:
            active_pc = self.current_pc
        workstations = self.config.get("workstations", {})
        if owner == "active_workstation":
            owner = f"pc{active_pc + 1}"
        if owner in {"pc1", "pc2"}:
            return str(workstations.get(owner, "")).strip()
        if owner in self._configured_workstation_ids():
            return owner
        logger.error("Invalid %s KVM controller owner: %s", component, owner)
        return ""

    def _pi_controls_usb(self) -> bool:
        return self._resolve_kvm_controller("usb") == "pi"

    def _usb_host_is_observable(self) -> bool:
        """The Pi owns a USB hub whose current host can be read back."""
        return (
            self._pi_controls_usb()
            and getattr(self.acroname, "DRIVER", "") == "acroname"
            and callable(getattr(self.acroname, "read_upstream_channel", None))
        )

    def _converge_monitor(self, host: int) -> bool:
        """Send the monitor to ``host`` through whoever can currently reach it.

        An ``active_workstation`` monitor is often only reachable from the
        computer it is showing, so try the owner for the last host it was
        sent to first, then the destination's owner.
        """
        shown = getattr(self, "_monitor_shown_pc", None)
        # The monitor may have been changed by hand, so whichever computer it
        # shows now is the last fallback even when a previous host is known.
        hosts = ([shown] if shown in (0, 1) else []) + [host, 1 - host]
        owners = []
        for candidate in hosts:
            owner = self._resolve_kvm_controller("monitor", candidate)
            if owner and owner not in owners:
                owners.append(owner)
        if not owners:
            logger.error("Monitor owner is not configured correctly")
            return False
        for owner in owners:
            if self._kvm_monitor_set(owner, host, uuid4()):
                self._monitor_shown_pc = host
                return True
        return False

    def _on_kvm_convergence_change(self, state: KVMConvergenceState) -> None:
        """Make every consumer follow the host the USB hub reports."""
        with self._kvm_lock:
            host_changed = (
                state.usb_host is not None and state.usb_host != self.current_pc
            )
            if state.usb_host is not None:
                self.current_pc = state.usb_host
            self.kvm_fault = state.usb_host is None
            # Workstation actions wait only while USB itself is moving; a
            # monitor that is still being retried must not block them.
            self._kvm_switch_in_flight = (
                state.target is not None and state.usb_host != state.target
            )
            self._kvm_pending_target = state.target if state.pending else None
            if host_changed:
                self._refresh_workstation_deck()
                self._apply_active_audio_state()
        host = self._observed_host()
        self.mqtt.publish("desk/kvm/state", (host or "unknown").upper(), retain=True)
        self.mqtt.publish(
            "desk/kvm/availability",
            "online" if host else "offline",
            retain=True,
        )
        self._update_sd_keys()
        if host_changed:
            self._publish_streamdeck_layout()
        self._publish_streamdeck_state()

    def _kvm_view(self) -> tuple[Optional[str], bool, Optional[int], bool]:
        """(selected host, switch pending, destination, fault) for displays."""
        convergence = getattr(self, "_kvm_convergence", None)
        if convergence is not None:
            state = convergence.state()
            return (
                self._observed_host(),
                state.pending,
                state.target if state.pending else None,
                state.retrying or state.usb_host is None,
            )
        return (
            self._observed_host(),
            bool(getattr(self, "_kvm_switch_in_flight", False)),
            getattr(self, "_kvm_pending_target", None),
            bool(getattr(self, "kvm_fault", False)),
        )

    def _usb_sentinel_config(self) -> USBSentinelConfig:
        values = self.config.get("usb_switch", {})
        if not isinstance(values, dict):
            values = {}
        enabled = str(
            values.get("driver", "acroname")
        ).strip().lower() == "ugreen_cm691_gpio" and bool(
            values.get("observation_enabled", False)
        )
        return USBSentinelConfig(
            enabled=enabled,
            vendor_id=values.get("sentinel_vendor_id"),
            product_id=values.get("sentinel_product_id"),
            serial_number=values.get("sentinel_serial_number"),
            poll_interval=values.get("observation_poll_interval", 2),
        )

    def _publish_usb_observation_config(self) -> bool:
        config = self._usb_sentinel_config()
        return self.mqtt.publish(
            USB_OBSERVATION_CONFIG_TOPIC,
            config.model_dump(mode="json"),
            qos=1,
            retain=True,
        )

    def _ingest_usb_observation(
        self,
        device_id: str,
        payload: str,
    ) -> bool:
        if device_id not in self._configured_workstation_ids():
            return False
        try:
            observation = USBPresenceObservation.model_validate_json(payload)
        except ValueError:
            return False
        config = self._usb_sentinel_config()
        if (
            observation.device_id != device_id
            or not config.is_complete()
            or not config.matches(observation)
        ):
            return False
        condition = getattr(self, "_usb_observation_condition", None)
        if condition is None:
            return False
        with condition:
            self._usb_observations[device_id] = {
                "observation": observation,
                "received_at": time.monotonic(),
            }
            condition.notify_all()
        if (
            getattr(self, "kvm_fault", False)
            and self._observed_usb_channel() is not None
        ):
            self._start_kvm_reconcile()
        return True

    def _observed_usb_channel(self) -> Optional[int]:
        """Return the one workstation that freshly reports the sentinel."""
        config = self._usb_sentinel_config()
        if not config.is_complete():
            return None
        timeout = float(
            self.config.get("usb_switch", {}).get(
                "observation_timeout",
                8,
            )
        )
        max_age = max(timeout, config.poll_interval * 3)
        now_monotonic = time.monotonic()
        now_utc = datetime.now(timezone.utc)
        workstations = self.config.get("workstations", {})
        present_channels = []
        condition = getattr(self, "_usb_observation_condition", None)
        if condition is None:
            return None
        with condition:
            for channel in (0, 1):
                device_id = str(workstations.get(f"pc{channel + 1}", "")).strip()
                item = self._usb_observations.get(device_id)
                if not device_id or item is None:
                    continue
                observation = item["observation"]
                received_age = now_monotonic - item["received_at"]
                observed_age = (
                    now_utc - observation.observed_at.astimezone(timezone.utc)
                ).total_seconds()
                workstation_deck = getattr(self, "workstation_deck", None)
                online = workstation_deck is None or workstation_deck.selected_state(
                    device_id
                ).get(
                    "agent_online",
                    False,
                )
                if (
                    online
                    and observation.available
                    and received_age <= max_age
                    and -60 <= observed_age <= max_age
                    and observation.present
                ):
                    present_channels.append(channel)
        return present_channels[0] if len(present_channels) == 1 else None

    def _wait_for_observed_usb_channel(
        self,
        target: Optional[int] = None,
    ) -> Optional[int]:
        timeout = float(
            self.config.get("usb_switch", {}).get(
                "observation_timeout",
                8,
            )
        )
        deadline = time.monotonic() + max(3.0, min(timeout, 60.0))
        condition = self._usb_observation_condition
        with condition:
            while True:
                observed = self._observed_usb_channel()
                if observed is not None and (target is None or observed == target):
                    return observed
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                condition.wait(min(remaining, 1.0))

    def _ingest_remote_kvm_result(
        self,
        device_id: str,
        payload: str,
    ) -> bool:
        try:
            result = KVMHardwareResult.model_validate_json(payload)
        except ValueError:
            return False
        command_id = str(result.command_id)
        with self._remote_kvm_lock:
            waiter = self._remote_kvm_waiters.get(command_id)
            if (
                waiter is None
                or waiter["device_id"] != device_id
                or waiter["transaction_id"] != result.transaction_id
                or waiter["operation"] != result.operation
            ):
                return False
            waiter["result"] = result
            waiter["event"].set()
        return True

    def _accept_kvm_request(self, request_id: UUID) -> bool:
        """Accept a workstation request once despite MQTT QoS 1 redelivery."""
        now = time.monotonic()
        request_ids = getattr(self, "_kvm_request_ids", None)
        if request_ids is None:
            request_ids = {}
            self._kvm_request_ids = request_ids
        with self._remote_kvm_lock:
            for cached_id, received_at in list(request_ids.items()):
                if now - received_at > 300:
                    request_ids.pop(cached_id, None)
            key = str(request_id)
            if key in request_ids:
                return False
            request_ids[key] = now
            while len(request_ids) > 128:
                request_ids.pop(next(iter(request_ids)), None)
        return True

    def _execute_remote_kvm_step(
        self,
        device_id: str,
        transaction_id: UUID,
        operation: str,
        target_pc: Optional[int] = None,
    ) -> Optional[KVMHardwareResult]:
        if not device_id:
            return None
        command = KVMHardwareCommand(
            transaction_id=transaction_id,
            operation=operation,
            target_pc=target_pc,
        )
        command_id = str(command.command_id)
        waiter = {
            "device_id": device_id,
            "transaction_id": transaction_id,
            "operation": operation,
            "event": threading.Event(),
            "result": None,
        }
        with self._remote_kvm_lock:
            self._remote_kvm_waiters[command_id] = waiter
        try:
            if not self.mqtt.publish(
                kvm_hardware_command_topic(device_id),
                command.model_dump(mode="json"),
                qos=1,
            ):
                return None
            timeout = float(self.config.get("kvm", {}).get("remote_timeout", 10))
            if not waiter["event"].wait(max(2.0, min(timeout, 30.0))):
                logger.error(
                    "Timed out waiting for %s KVM step from '%s'",
                    operation,
                    device_id,
                )
                return None
            return waiter["result"]
        finally:
            with self._remote_kvm_lock:
                self._remote_kvm_waiters.pop(command_id, None)

    def _kvm_usb_set(
        self,
        owner: str,
        target_pc: int,
        transaction_id: UUID,
    ) -> bool:
        if owner == "pi":
            sentinel = self._usb_sentinel_config()
            verified_toggle = (
                getattr(self.acroname, "DRIVER", "") == "ugreen_cm691_gpio"
                and sentinel.is_complete()
            )
            if not verified_toggle:
                return self.acroname.switch_upstream_channel(target_pc)

            observed = self._wait_for_observed_usb_channel()
            if observed is None:
                logger.error(
                    "Cannot target the UGREEN switch: USB sentinel state is unknown"
                )
                return False
            self.acroname.active_channel = observed
            if observed == target_pc:
                return True
            if not self.acroname.switch_upstream_channel(target_pc):
                return False
            if self._wait_for_observed_usb_channel(target_pc) is None:
                logger.error(
                    "UGREEN switched but PC%s did not observe the USB sentinel",
                    target_pc + 1,
                )
                return False
            return True
        result = self._execute_remote_kvm_step(
            owner,
            transaction_id,
            "usb_set",
            target_pc,
        )
        if result is not None and not result.success:
            logger.error("Remote USB switch failed: %s", result.detail)
        return bool(result and result.success)

    def _kvm_monitor_get(
        self,
        owner: str,
        transaction_id: UUID,
    ) -> Optional[int]:
        if owner == "pi":
            return self.monitor.get_input_source()
        result = self._execute_remote_kvm_step(
            owner,
            transaction_id,
            "monitor_get",
        )
        if result is None or not result.success:
            if result is not None:
                logger.error("Remote monitor read failed: %s", result.detail)
            return None
        return result.input_source

    def _kvm_monitor_set(
        self,
        owner: str,
        target_pc: int,
        transaction_id: UUID,
    ) -> bool:
        if owner == "pi":
            codes = self._monitor_input_codes()
            if codes is None:
                logger.error("Monitor input mapping is invalid or ambiguous")
                return False
            input_code = codes[f"pc{target_pc + 1}"]
            return self.monitor.set_input_source(f"0x{input_code:02x}")
        result = self._execute_remote_kvm_step(
            owner,
            transaction_id,
            "monitor_set",
            target_pc,
        )
        if result is not None and not result.success:
            logger.error("Remote monitor switch failed: %s", result.detail)
        return bool(result and result.success)

    def _start_kvm_switch(self, target_pc: Optional[int]) -> bool:
        """Start a non-blocking switch, giving immediate Stream Deck feedback.

        A ``None`` target is a physical toggle. It reads the actual monitor
        input in the worker before choosing a destination, so manual source
        changes never invert a stale cached host on the input-reader thread.

        Runs the transaction on a background thread so callers on the MQTT
        network loop or the Stream Deck key-press thread never block on the
        (up to remote_timeout-second) round trip to a workstation agent.
        Repeated calls while a switch is already running are ignored rather
        than queued, so rapid button mashing doesn't pile up serial delays.

        With an observable USB hub the request goes to the convergence loop
        instead: the latest request wins and is retried until it arrives.
        """
        convergence = getattr(self, "_kvm_convergence", None)
        if convergence is not None:
            convergence.request(TOGGLE if target_pc is None else target_pc)
            self._update_sd_keys()
            self._publish_streamdeck_state()
            return True
        with getattr(self, "_kvm_admission_lock", self._kvm_lock):
            worker = getattr(self, "_kvm_worker", None)
            if getattr(self, "_kvm_switch_in_flight", False) or (
                worker is not None and worker.is_alive()
            ):
                logger.warning("Ignoring KVM request while a switch is already running")
                return False
            self._kvm_pending_target = target_pc
            self._kvm_switch_in_flight = True
            self._monitor_generation = getattr(self, "_monitor_generation", 0) + 1

        def _run():
            try:
                destination = target_pc
                if destination is None:
                    if (
                        getattr(self.acroname, "DRIVER", "") == "none"
                        and self._resolve_kvm_controller("usb") == "pi"
                        and self._resolve_kvm_controller("monitor") == "pi"
                    ):
                        source = self._monitor_source_for_input(
                            self.monitor.get_input_source()
                        )
                        with self._kvm_lock:
                            self._monitor_source = source
                            if source == "unknown":
                                self._set_kvm_fault(
                                    "Cannot toggle KVM: monitor input is unknown"
                                )
                                return
                            if source in {"pc1", "pc2"}:
                                self.current_pc = 0 if source == "pc1" else 1
                            destination = 1 if source == "pc1" else 0
                    elif self.kvm_fault:
                        logger.warning("Cannot toggle KVM from an unverified host")
                        return
                    else:
                        destination = 1 - self.current_pc
                self._kvm_pending_target = destination
                self._update_sd_keys()
                self._switch_kvm(destination)
            finally:
                with getattr(self, "_kvm_admission_lock", self._kvm_lock):
                    self._kvm_pending_target = None
                    self._kvm_switch_in_flight = False
                self._update_sd_keys()
                self._publish_streamdeck_state()

        try:
            self._update_sd_keys()
            self._publish_streamdeck_state()
            self._kvm_worker = threading.Thread(
                target=_run,
                name="kvm-transaction",
                daemon=True,
            )
            self._kvm_worker.start()
        except Exception:
            with getattr(self, "_kvm_admission_lock", self._kvm_lock):
                self._kvm_pending_target = None
                self._kvm_switch_in_flight = False
            raise
        return True

    def _reconcile_kvm_state(self) -> bool:
        """Re-read ownership state and align USB without changing the monitor."""
        convergence = getattr(self, "_kvm_convergence", None)
        if convergence is not None:
            convergence.retry_now()
            return convergence.state().usb_host is not None
        with self._kvm_lock:
            success = self._initialize_kvm_state()
            self._apply_active_audio_state()
            self.mqtt.publish(
                "desk/kvm/state",
                (self._observed_host() or "unknown").upper(),
                retain=True,
            )
            self.mqtt.publish(
                "desk/kvm/availability",
                "online" if success else "offline",
                retain=True,
            )
            self._update_sd_keys()
            self._publish_streamdeck_layout()
            self._publish_streamdeck_state()
            return success

    def _start_kvm_reconcile(self) -> bool:
        convergence = getattr(self, "_kvm_convergence", None)
        if convergence is not None:
            convergence.retry_now()
            return True
        with getattr(self, "_kvm_admission_lock", self._kvm_lock):
            worker = getattr(self, "_kvm_worker", None)
            if getattr(self, "_kvm_switch_in_flight", False) or (
                worker is not None and worker.is_alive()
            ):
                return False
            self._kvm_worker = threading.Thread(
                target=self._reconcile_kvm_state,
                name="kvm-reconcile",
                daemon=True,
            )
            self._kvm_worker.start()
        return True

    def _observe_monitor_source(self) -> bool:
        """Follow manual monitor changes without moving video or USB."""
        generation = getattr(self, "_monitor_generation", 0)
        source = self._monitor_source_for_input(self.monitor.get_input_source())
        with self._kvm_lock:
            if getattr(self, "_monitor_generation", 0) != generation or getattr(
                self, "_kvm_switch_in_flight", False
            ):
                return False  # A switch superseded this slow read.
            previous = self._observed_host()
            if source == previous or (
                source == "unknown" and previous is None and self.kvm_fault
            ):
                return False
            self._monitor_source = source
            self.kvm_fault = source == "unknown"
            if source in {"pc1", "pc2"}:
                self.current_pc = 0 if source == "pc1" else 1
                self._refresh_workstation_deck()
                self._apply_active_audio_state()
            self.mqtt.publish("desk/kvm/state", source.upper(), retain=True)
            self.mqtt.publish(
                "desk/kvm/availability",
                "online" if source in {"pc1", "pc2"} else "offline",
                retain=True,
            )
            self._update_sd_keys()
            self._publish_streamdeck_layout()
            self._publish_streamdeck_state()
            return True

    def _start_monitor_observation(self) -> bool:
        """Inspect local monitor state off the Stream Deck and main-loop threads."""
        if (
            getattr(self.acroname, "DRIVER", "") != "none"
            or self._resolve_kvm_controller("usb") != "pi"
            or self._resolve_kvm_controller("monitor") != "pi"
            or getattr(self, "_kvm_switch_in_flight", False)
        ):
            return False
        worker = getattr(self, "_kvm_worker", None)
        observer = getattr(self, "_monitor_observer", None)
        if (worker and worker.is_alive()) or (observer and observer.is_alive()):
            return False
        self._monitor_observer = threading.Thread(
            target=self._observe_monitor_source,
            name="monitor-observation",
            daemon=True,
        )
        self._monitor_observer.start()
        return True

    def _selected_agent_online(self) -> bool:
        """Return whether the agent for the committed KVM host is online."""
        workstation_deck = getattr(self, "workstation_deck", None)
        if workstation_deck is None:
            return False
        return bool(
            workstation_deck.selected_state(self._get_active_hostname()).get(
                "agent_online"
            )
        )

    def _workstation_agent_online(self, device_id: str) -> bool:
        workstation_deck = getattr(self, "workstation_deck", None)
        if workstation_deck is None:
            return False
        return bool(workstation_deck.selected_state(device_id).get("agent_online"))

    def _queue_workstation_request(
        self,
        key: int,
        device_id: str,
        action_type: str,
        target: str,
    ) -> bool:
        pending = getattr(self, "_pending_workstation_requests", None)
        if pending is None:
            return False
        request = pending.add(
            key,
            device_id,
            action_type,
            target,
            replace_action_type=action_type == "audio_output",
        )
        logger.info(
            "Queued workstation request %s for '%s' key %s",
            request.request_id,
            device_id,
            key,
        )
        self._process_pending_workstation_requests(
            device_id=device_id,
            force=True,
        )
        return True

    def _process_pending_workstation_requests(
        self,
        device_id: Optional[str] = None,
        *,
        force: bool = False,
    ) -> bool:
        """Retry deliverable requests and expire requests that are no longer tried."""
        pending = getattr(self, "_pending_workstation_requests", None)
        if pending is None:
            return False

        changed = pending.expire()
        requests = pending.snapshot()
        device_ids = {
            request.device_id
            for request in requests
            if device_id is None or request.device_id == device_id
        }
        for pending_device_id in device_ids:
            if not self._workstation_agent_online(pending_device_id):
                continue
            for request in pending.due(
                pending_device_id,
                force=force and pending_device_id == device_id,
            ):
                if request.action_type == "audio_output":
                    published = self.mqtt.publish(
                        f"desk/{request.device_id}/audio/set",
                        request.target,
                        qos=1,
                    )
                elif request.action_type == "workstation_slot":
                    command = WorkstationSlotCommand(
                        request_id=request.request_id,
                        slot_id=request.target,
                    )
                    published = self.mqtt.publish(
                        slot_command_topic(request.device_id),
                        command.model_dump(mode="json"),
                        qos=1,
                    )
                else:
                    published = False
                if not published:
                    logger.warning(
                        "Pending workstation request %s attempt %s was not published",
                        request.request_id,
                        request.attempts,
                    )
        return changed

    def _acknowledge_audio_request(
        self,
        device_id: str,
        active_target: str,
    ) -> bool:
        pending = getattr(self, "_pending_workstation_requests", None)
        return bool(
            pending
            and pending.acknowledge_audio(
                device_id,
                active_target,
                self._audio_names_match,
            )
        )

    def _key_has_pending_request(
        self,
        device_id: str,
        key: int,
    ) -> bool:
        pending = getattr(self, "_pending_workstation_requests", None)
        return bool(pending and pending.is_pending(device_id, key))

    @staticmethod
    def _audio_state_host(topic: str) -> Optional[str]:
        """Extract a workstation ID from an exact desk audio state topic."""
        parts = topic.split("/")
        if (
            len(parts) == 4
            and parts[0] == "desk"
            and parts[1]
            and parts[2:] == ["audio", "state"]
        ):
            return parts[1]
        return None

    def _apply_active_audio_state(self) -> None:
        """Restore the cached audio selection for the committed KVM host."""
        active_host = self._get_active_hostname()
        self.active_audio_device = self._audio_state_by_host.get(
            active_host,
            "",
        )

        audio_groups = {
            str(button.get("group", "")).strip()
            for button in self.buttons.values()
            if button.get("enabled", True)
            and button.get("action_type") == "audio_output"
            and str(button.get("group", "")).strip()
        }
        for group in audio_groups:
            self.active_groups.pop(group, None)

        for key, button in self.buttons.items():
            if (
                self.active_audio_device
                and button.get("enabled", True)
                and button.get("action_type") == "audio_output"
                and self._audio_names_match(
                    self.active_audio_device,
                    str(button.get("target", "")),
                )
            ):
                group = str(button.get("group", "")).strip()
                if group:
                    self.active_groups[group] = key
                break

        logger.info(
            "Active audio state for workstation '%s': %s",
            active_host,
            self.active_audio_device or "unknown",
        )

    def _refresh_workstation_deck(self) -> None:
        """Atomically replace the resolved deck for the committed KVM host."""
        workstation_deck = getattr(self, "workstation_deck", None)
        if workstation_deck is None:
            return
        self.buttons = workstation_deck.resolve(self._get_active_hostname())

    def _on_mqtt_message(self, topic: str, payload: str):
        """Fired when an MQTT message arrives on subscribed topics."""
        logger.info(f"MQTT Message Received [{topic}]: {payload}")

        if (
            getattr(self, "homeassistant_enabled", True)
            and topic == "homeassistant/status"
        ):
            if payload.strip().lower() == "online":
                self.register_ha_kvm_discovery()
                self.register_ha_streamdeck_discovery()
                self.register_ha_usb_hub_discovery()
            return

        if (observation_device_id := parse_usb_observation_topic(topic)) is not None:
            if not self._ingest_usb_observation(
                observation_device_id,
                payload,
            ):
                logger.warning(
                    "Rejected USB sentinel observation on '%s'",
                    topic,
                )
            return

        if (remote_device_id := parse_kvm_hardware_result_topic(topic)) is not None:
            if (
                remote_device_id not in self._configured_workstation_ids()
                or not self._ingest_remote_kvm_result(
                    remote_device_id,
                    payload,
                )
            ):
                logger.warning(
                    "Rejected unexpected remote KVM result on '%s'",
                    topic,
                )
            return

        if topic == KVM_REQUEST_TOPIC:
            try:
                request = KVMSwitchRequest.model_validate_json(payload)
            except ValueError:
                logger.warning("Rejected invalid workstation KVM request")
                return
            if request.source_device_id not in self._configured_workstation_ids():
                logger.warning(
                    "Rejected KVM request from unconfigured workstation '%s'",
                    request.source_device_id,
                )
                return
            if not self._accept_kvm_request(request.request_id):
                logger.info(
                    "Ignored duplicate KVM request %s",
                    request.request_id,
                )
                return
            target_pc = {
                "toggle": None,
                "pc1": 0,
                "pc2": 1,
            }[request.target]
            self._start_kvm_switch(target_pc)
            return

        workstation_topic = parse_workstation_topic(topic)
        if (
            workstation_topic is not None
            and workstation_topic[0] in self._configured_workstation_ids()
            and workstation_topic[1] in {"availability", "manifest", "state"}
        ):
            workstation_deck = getattr(self, "workstation_deck", None)
            updated_host = (
                workstation_deck.ingest(topic, payload)
                if workstation_deck is not None
                else None
            )
            if updated_host is None:
                logger.warning(
                    "Rejected invalid workstation deck message on '%s'",
                    topic,
                )
            elif updated_host == self._get_active_hostname():
                self._refresh_workstation_deck()
                self._update_sd_keys()
                self._publish_streamdeck_layout()
                self._publish_streamdeck_state()
            if (
                workstation_topic[1] == "availability"
                and payload.strip().lower() == "online"
                and updated_host
            ):
                self._process_pending_workstation_requests(
                    device_id=updated_host,
                    force=True,
                )
            if (
                workstation_topic[1] == "availability"
                and payload.strip().lower() == "online"
                and self.kvm_fault
                and updated_host
                in {
                    self._resolve_kvm_controller("monitor"),
                    self._resolve_kvm_controller("usb"),
                }
            ):
                self._start_kvm_reconcile()
            return

        slot_result_host = parse_slot_result_topic(topic)
        if (
            slot_result_host is not None
            and slot_result_host in self._configured_workstation_ids()
        ):
            try:
                result = WorkstationSlotResult.model_validate_json(payload)
            except ValueError:
                logger.warning(
                    "Rejected invalid workstation slot result on '%s'",
                    topic,
                )
                return
            pending = getattr(self, "_pending_workstation_requests", None)
            if pending and pending.acknowledge(
                str(result.request_id),
                device_id=slot_result_host,
            ):
                logger.info(
                    "Workstation request %s completed (success=%s)",
                    result.request_id,
                    result.success,
                )
                if slot_result_host == self._get_active_hostname():
                    self._update_sd_keys()
                    self._publish_streamdeck_state()
            return

        if topic.startswith(f"{self.USB_HUB_TOPIC}/port/") and topic.endswith("/set"):
            self._handle_usb_hub_command(topic, payload)

        elif topic == "desk/kvm/set":
            target_pc = payload.strip().upper()
            if target_pc in ["PC1", "1"]:
                self._start_kvm_switch(0)
            elif target_pc in ["PC2", "2"]:
                self._start_kvm_switch(1)
            elif target_pc == "TOGGLE":
                self._start_kvm_switch(None)

        elif topic.endswith("/telemetry"):
            if not ingest_mqtt_telemetry(topic, payload):
                logger.warning("Rejected invalid MQTT telemetry on '%s'", topic)

        elif (audio_host := self._audio_state_host(topic)) is not None:
            self._audio_state_by_host[audio_host] = payload.strip()
            acknowledged = self._acknowledge_audio_request(
                audio_host,
                payload.strip(),
            )
            if not self.kvm_fault and audio_host == self._get_active_hostname():
                self._apply_active_audio_state()
                self._update_sd_keys()
                self._publish_streamdeck_state()
            elif acknowledged:
                logger.info(
                    "Confirmed pending audio request for '%s'",
                    audio_host,
                )

        else:
            self._apply_configured_mqtt_state(topic, payload)

    def _set_kvm_fault(self, message: str):
        self.kvm_fault = True
        if (
            getattr(self.acroname, "DRIVER", "") == "none"
            and self._resolve_kvm_controller("usb") == "pi"
            and self._resolve_kvm_controller("monitor") == "pi"
        ):
            self._monitor_source = "unknown"
        logger.error(message)
        self.mqtt.publish("desk/kvm/availability", "offline", retain=True)
        self._update_sd_keys()

    @staticmethod
    def _monitor_input_value(input_code: Any) -> Optional[int]:
        if isinstance(input_code, int):
            return input_code
        try:
            return int(str(input_code), 16)
        except (TypeError, ValueError):
            return None

    def _monitor_input_codes(self) -> Optional[Dict[str, int]]:
        """Reject ambiguous raw YAML mappings as well as UI-edited mappings."""
        monitors_cfg = self.config.get("monitors", [{}])
        inputs = (monitors_cfg[0] if monitors_cfg else {}).get("inputs", {})
        configured = {
            name: self._monitor_input_value(inputs.get(name, fallback))
            for name, fallback in (("pc1", "0x0f"), ("pc2", "0x11"), ("pi", None))
        }
        if configured["pc1"] is None or configured["pc2"] is None:
            return None
        codes = {name: value for name, value in configured.items() if value is not None}
        if len(codes) != len(set(codes.values())):
            return None
        return codes

    def _monitor_source_for_input(self, input_source: Optional[int]) -> str:
        """Map a DDC reading to PC 1, PC 2, Pi, or an honest unknown."""
        if input_source is None:
            return "unknown"
        codes = self._monitor_input_codes()
        if codes is None:
            return "unknown"
        return next(
            (name for name, code in codes.items() if code == input_source), "unknown"
        )

    def _observed_host(self) -> Optional[str]:
        convergence = getattr(self, "_kvm_convergence", None)
        if convergence is not None:
            usb_host = convergence.state().usb_host
            return f"pc{usb_host + 1}" if usb_host in (0, 1) else None
        source = getattr(self, "_monitor_source", None)
        if source in {"pc1", "pc2", "pi"}:
            return source
        if source == "unknown" or getattr(self, "kvm_fault", False):
            return None
        current_pc = getattr(self, "current_pc", None)
        return f"pc{current_pc + 1}" if current_pc in (0, 1) else None

    def _observed_usb_pc(self, usb_owner: str) -> Optional[int]:
        """Best-effort direct hardware read of which PC currently owns USB.

        This is the actual ground truth for "who has keyboard/mouse control
        right now" - unlike the configured default channel, which only
        reflects the last-known/assumed state and can silently lie after a
        restart if reality has since diverged (e.g. someone switched inputs
        by hand, or the service simply started with stale config).
        """
        if usb_owner != "pi":
            return None
        driver = getattr(self.acroname, "DRIVER", "acroname")
        if driver == "ugreen_cm691_gpio":
            sentinel = self._usb_sentinel_config()
            if not sentinel.is_complete():
                return None
            return self._observed_usb_channel()
        try:
            status = self.acroname.get_hub_status(self.usb_ports)
        except Exception:
            logger.warning(
                "Could not read USB hub upstream state at startup",
                exc_info=True,
            )
            return None
        observed = status.get("active_upstream")
        return observed if observed in (0, 1) else None

    def _initialize_kvm_state(self) -> bool:
        """Detect the KVM's real hardware state at startup and track that,
        instead of trusting the configured default channel, which can be
        stale or simply wrong for the PC that's actually plugged in."""
        configured_pc = self.current_pc
        target_pc = configured_pc
        transaction_id = uuid4()
        monitor_owner = self._resolve_kvm_controller(
            "monitor",
            configured_pc,
        )
        usb_owner = self._resolve_kvm_controller("usb", configured_pc)
        if not monitor_owner or not usb_owner:
            self.kvm_fault = True
            logger.error("KVM hardware ownership is not configured correctly")
            return False

        # The USB hub can usually be read directly and instantly, with no
        # dependency on a remote workstation agent being awake/reachable -
        # so prefer it over the configured fallback as our starting guess.
        observed_usb_pc = self._observed_usb_pc(usb_owner)
        if observed_usb_pc is not None:
            target_pc = observed_usb_pc
            logger.info(
                "USB hub reports upstream is already on PC%s; using it as "
                "the startup host instead of the configured default",
                target_pc + 1,
            )

        input_source = self._kvm_monitor_get(
            monitor_owner,
            transaction_id,
        )

        mismatch_detected = False
        monitor_routes_usb = (
            usb_owner == "pi" and getattr(self.acroname, "DRIVER", "") == "none"
        )
        if monitor_routes_usb:
            source = self._monitor_source_for_input(input_source)
            self._monitor_source = source
            if source == "unknown":
                self.kvm_fault = True
                logger.error(
                    "Monitor routes USB but input %s maps to no configured source",
                    f"0x{input_source:02x}"
                    if input_source is not None
                    else "unreadable",
                )
                return False
            if source == "pi":
                self.kvm_fault = False
                logger.info("Pi monitor input is selected; no workstation owns USB")
                return False
            self.current_pc = 0 if source == "pc1" else 1
            self.kvm_fault = False
            self._refresh_workstation_deck()
            logger.info("Monitor input identifies %s", source.upper())
            return True
        if input_source is None:
            logger.info(
                "Monitor input unavailable; using %s host PC%s",
                "the observed USB state"
                if observed_usb_pc is not None
                else "configured fallback",
                target_pc + 1,
            )
        else:
            monitors_cfg = self.config.get("monitors", [{}])
            inputs_cfg = (monitors_cfg[0] if monitors_cfg else {}).get("inputs", {})
            matching_pc = next(
                (
                    pc_index
                    for pc_index in (0, 1)
                    if self._monitor_input_value(
                        inputs_cfg.get(
                            f"pc{pc_index + 1}",
                            "0x0f" if pc_index == 0 else "0x11",
                        )
                    )
                    == input_source
                ),
                None,
            )
            if matching_pc is None:
                logger.warning(
                    "Monitor input 0x%02x does not map to a configured host; "
                    "using %s host PC%s",
                    input_source,
                    "the observed USB state"
                    if observed_usb_pc is not None
                    else "fallback",
                    target_pc + 1,
                )
            elif observed_usb_pc is None:
                target_pc = matching_pc
                logger.info(
                    "Monitor input 0x%02x maps to PC%s; using it as the startup host",
                    input_source,
                    target_pc + 1,
                )
            elif matching_pc != observed_usb_pc:
                # USB (keyboard/mouse) is the more trustworthy signal of
                # who's actually in control; keep it and just flag the
                # disagreement rather than silently trusting the monitor.
                mismatch_detected = True
                logger.warning(
                    "Monitor input maps to PC%s but the USB hub is already "
                    "on PC%s; trusting USB and flagging a mismatch",
                    matching_pc + 1,
                    observed_usb_pc + 1,
                )

        if not self._kvm_usb_set(usb_owner, target_pc, transaction_id):
            self.kvm_fault = True
            logger.error(
                "%s USB controller refused startup routing to PC%s",
                usb_owner,
                target_pc + 1,
            )
            return False

        self.current_pc = target_pc
        self.kvm_fault = mismatch_detected
        self._refresh_workstation_deck()
        return True

    def _switch_kvm(self, target_pc_index: int) -> bool:
        if target_pc_index not in (0, 1):
            raise ValueError("KVM target must be 0 or 1")

        with self._kvm_lock:
            return self._switch_kvm_transaction(target_pc_index)

    def _switch_kvm_transaction(self, target_pc_index: int) -> bool:
        previous_pc = self.current_pc
        transaction_id = uuid4()
        usb_owner = self._resolve_kvm_controller("usb", previous_pc)
        monitor_owner = self._resolve_kvm_controller(
            "monitor",
            previous_pc,
        )
        logger.info(
            "Switching KVM from PC %s to PC %s", previous_pc + 1, target_pc_index + 1
        )

        if not usb_owner or not monitor_owner:
            self._set_kvm_fault("KVM hardware ownership is not configured correctly")
            return False

        if not self._kvm_usb_set(
            usb_owner,
            target_pc_index,
            transaction_id,
        ):
            self._set_kvm_fault(
                f"USB hub refused KVM switch to PC {target_pc_index + 1}; state was not committed"
            )
            return False

        if not self._kvm_monitor_set(
            monitor_owner,
            target_pc_index,
            transaction_id,
        ):
            if usb_owner == "pi" and getattr(self.acroname, "DRIVER", "") == "none":
                self._set_kvm_fault(
                    "Monitor did not confirm the input change; no USB switch "
                    "was configured and the active host was not changed"
                )
                return False
            # Don't roll back the USB switch here: keyboard/mouse control is
            # often more valuable to a guest than the video, and a monitor
            # step commonly fails simply because the target owner's desktop
            # agent isn't running (e.g. a visitor's laptop). Commit the USB
            # switch and surface a visible warning instead of undoing it.
            self.current_pc = target_pc_index
            self._refresh_workstation_deck()
            self._apply_active_audio_state()
            self._set_kvm_fault(
                f"USB switched to PC {target_pc_index + 1}, but the monitor did not "
                "confirm the input change; it may still be showing the old input "
                "(host software may not be running)"
            )
            return False

        self.current_pc = target_pc_index
        self.kvm_fault = False
        if usb_owner == "pi" and getattr(self.acroname, "DRIVER", "") == "none":
            self._monitor_source = f"pc{target_pc_index + 1}"

        # Retained state from every workstation is cached as it arrives, so a
        # committed host switch can immediately restore the correct highlight.
        self._refresh_workstation_deck()
        self._apply_active_audio_state()

        kvm_label = f"PC{self.current_pc + 1}"
        if not self.mqtt.publish("desk/kvm/state", kvm_label, retain=True):
            logger.warning("KVM switched successfully, but MQTT state publish failed")
        self.mqtt.publish("desk/kvm/availability", "online", retain=True)

        self._update_sd_keys()
        self._publish_streamdeck_layout()
        self._publish_streamdeck_state()
        return True

    def register_ha_kvm_discovery(self):
        """Registers the KVM switch as an MQTT entity in Home Assistant."""
        if not getattr(self, "homeassistant_enabled", True):
            return
        kvm_select_config = {
            "name": f"{self.device_name} KVM Active Host",
            "unique_id": f"{self.device_id}_kvm_active_host_select",
            "command_topic": f"desk/{self.device_id}/kvm/set",
            "state_topic": f"desk/{self.device_id}/kvm/state",
            "availability_topic": f"desk/{self.device_id}/kvm/availability",
            "payload_available": "online",
            "payload_not_available": "offline",
            "options": ["PC1", "PC2"],
            "icon": "mdi:monitor-switch",
            "device": self._controller_device_info(),
        }
        if not self.mqtt.publish(
            f"homeassistant/select/{self.device_id}_kvm/config",
            kvm_select_config,
            retain=True,
        ):
            logger.warning("Failed publishing Home Assistant KVM discovery")

    def _configuration_url(self) -> str:
        port = self.config.get("server", {}).get("port", 8080)
        host = self._lan_ip or platform.node()
        return f"http://{host}:{port}/config"

    def _controller_device_info(self) -> Dict[str, Any]:
        return {
            "identifiers": [self.device_id],
            "name": self.device_name,
            "model": "RPi Smart Desk Controller",
            "manufacturer": "Antigravity Smart Desk",
            "sw_version": __version__,
            "configuration_url": self._configuration_url(),
        }

    def _usb_hub_device_info(self) -> Dict[str, Any]:
        return {
            "identifiers": [f"{self.device_id}_usb_hub"],
            "name": getattr(
                self.acroname,
                "DISPLAY_NAME",
                "USB Host Switch",
            ),
            "model": getattr(self.acroname, "MODEL", "USB switch"),
            "manufacturer": getattr(
                self.acroname,
                "MANUFACTURER",
                "Unknown",
            ),
            "via_device": self.device_id,
            "configuration_url": self._configuration_url(),
        }

    def _deck_dimensions(self) -> tuple[int, int]:
        """Use actual attached geometry, retaining a preview when no deck exists."""
        deck = getattr(self, "streamdeck", None)
        layout = deck.layout() if deck is not None else None
        if (
            isinstance(layout, tuple)
            and len(layout) == 2
            and all(isinstance(value, int) and value > 0 for value in layout)
        ):
            return layout
        return 3, 5

    def register_ha_streamdeck_discovery(self):
        """Expose every physical key as a native Home Assistant device trigger."""
        if not getattr(self, "homeassistant_enabled", True):
            return
        action_topic = f"{self.STREAMDECK_TOPIC}/action"
        rows, columns = self._deck_dimensions()
        for key in range(rows * columns, MAX_STREAMDECK_KEY_COUNT):
            # HA discovery is retained; clear keys from a previously larger deck.
            self.mqtt.publish(
                f"homeassistant/device_automation/{self.device_id}/streamdeck_key_{key}/config",
                "",
                retain=True,
            )
        for key in range(rows * columns):
            payload = {
                "automation_type": "trigger",
                "type": "button_short_press",
                "subtype": f"button_{key + 1}",
                "payload": f"key_{key}",
                "topic": action_topic,
                "device": self._controller_device_info(),
            }
            self.mqtt.publish(
                (
                    "homeassistant/device_automation/"
                    f"{self.device_id}/streamdeck_key_{key}/config"
                ),
                payload,
                retain=True,
            )

    def register_ha_usb_hub_discovery(self):
        """Expose live hub controls and diagnostics to Home Assistant."""
        if not getattr(self, "homeassistant_enabled", True):
            return
        if not getattr(self.acroname, "SUPPORTS_PORT_CONTROL", True):
            return
        device = self._usb_hub_device_info()

        def publish(component: str, object_id: str, payload: Dict[str, Any]):
            full_object_id = (
                object_id
                if object_id.startswith(f"{self.device_id}_")
                else f"{self.device_id}_{object_id}"
            )
            payload["unique_id"] = full_object_id
            payload["device"] = device
            self.mqtt.publish(
                f"homeassistant/{component}/{full_object_id}/config",
                payload,
                retain=True,
            )

        hub_state_topic = f"{self.USB_HUB_TOPIC}/state"
        hub_entities = [
            (
                "sensor",
                "input_voltage",
                {
                    "name": "Input voltage",
                    "unit_of_measurement": "V",
                    "device_class": "voltage",
                    "state_class": "measurement",
                    "value_template": "{{ value_json.input_voltage_v }}",
                },
            ),
            (
                "sensor",
                "temperature",
                {
                    "name": "Temperature",
                    "unit_of_measurement": "°C",
                    "device_class": "temperature",
                    "state_class": "measurement",
                    "value_template": "{{ value_json.temperature_c }}",
                },
            ),
            (
                "sensor",
                "firmware",
                {
                    "name": "Firmware",
                    "value_template": "{{ value_json.firmware_version }}",
                    "entity_category": "diagnostic",
                },
            ),
        ]
        for component, suffix, entity in hub_entities:
            object_id = f"{self.device_id}_usb_hub_{suffix}"
            publish(
                component,
                object_id,
                {
                    **entity,
                    "unique_id": object_id,
                    "state_topic": hub_state_topic,
                    "device": device,
                },
            )

        for port, name in self.usb_ports.items():
            object_prefix = f"{self.device_id}_usb_port_{port}"
            state_topic = f"{self.USB_HUB_TOPIC}/port/{port}/state"
            command_topic = f"{self.USB_HUB_TOPIC}/port/{port}/set"

            switches = [
                ("", name, "enabled", "mdi:usb-port"),
                ("_power", f"{name} power", "power_enabled", "mdi:power-plug"),
                ("_usb2", f"{name} USB 2", "usb2_data_enabled", "mdi:usb"),
                ("_usb3", f"{name} USB 3", "usb3_data_enabled", "mdi:usb-c-port"),
            ]
            for suffix, entity_name, field, icon in switches:
                object_id = f"{object_prefix}{suffix}"
                publish(
                    "switch",
                    object_id,
                    {
                        "name": entity_name,
                        "unique_id": object_id,
                        "icon": icon,
                        "command_topic": command_topic,
                        "state_topic": state_topic,
                        "value_template": (
                            f"{{{{ 'ON' if value_json.{field} else 'OFF' }}}}"
                        ),
                        "payload_on": json.dumps({field: True}),
                        "payload_off": json.dumps({field: False}),
                        "device": device,
                    },
                )

            sensors = [
                (
                    "device",
                    f"{name} device",
                    (
                        "{{ value_json.device.product_name "
                        "if value_json.device else 'None' }}"
                    ),
                    None,
                    None,
                ),
                (
                    "current",
                    f"{name} current",
                    "{{ value_json.current_a }}",
                    "A",
                    "current",
                ),
                (
                    "voltage",
                    f"{name} voltage",
                    "{{ value_json.voltage_v }}",
                    "V",
                    "voltage",
                ),
                (
                    "power",
                    f"{name} power draw",
                    "{{ value_json.power_w }}",
                    "W",
                    "power",
                ),
                (
                    "speed",
                    f"{name} data speed",
                    "{{ value_json.data_speed }}",
                    None,
                    None,
                ),
                (
                    "errors",
                    f"{name} errors",
                    "{{ value_json.errors | join(', ') or 'None' }}",
                    None,
                    None,
                ),
            ]
            for suffix, entity_name, template, unit, device_class in sensors:
                object_id = f"{object_prefix}_{suffix}"
                payload = {
                    "name": entity_name,
                    "unique_id": object_id,
                    "state_topic": state_topic,
                    "value_template": template,
                    "device": device,
                }
                if unit:
                    payload["unit_of_measurement"] = unit
                    payload["state_class"] = "measurement"
                if device_class:
                    payload["device_class"] = device_class
                publish("sensor", object_id, payload)

            attached_id = f"{object_prefix}_attached"
            publish(
                "binary_sensor",
                attached_id,
                {
                    "name": f"{name} attached",
                    "unique_id": attached_id,
                    "state_topic": state_topic,
                    "value_template": (
                        "{{ 'ON' if value_json.device_attached else 'OFF' }}"
                    ),
                    "device_class": "connectivity",
                    "device": device,
                },
            )

            limit_id = f"{object_prefix}_current_limit"
            publish(
                "number",
                limit_id,
                {
                    "name": f"{name} current limit",
                    "unique_id": limit_id,
                    "state_topic": state_topic,
                    "value_template": (
                        "{{ (value_json.current_limit_a * 1000) | int }}"
                    ),
                    "command_topic": command_topic,
                    "command_template": ('{"current_limit_ma": {{ value | int }}}'),
                    "min": 0,
                    "max": self.acroname.MAX_CURRENT_LIMIT_MA,
                    "step": 1,
                    "unit_of_measurement": "mA",
                    "device": device,
                },
            )

            mode_id = f"{object_prefix}_power_mode"
            publish(
                "select",
                mode_id,
                {
                    "name": f"{name} charging mode",
                    "unique_id": mode_id,
                    "state_topic": state_topic,
                    "value_template": (
                        "{{ 'CDP' if value_json.mode == 1 else 'SDP' }}"
                    ),
                    "command_topic": command_topic,
                    "command_template": (
                        "{\"port_mode\": {{ 1 if value == 'CDP' else 0 }}}"
                    ),
                    "options": ["SDP", "CDP"],
                    "device": device,
                },
            )

            for action, label, icon in (
                ("reset_data", "Re-enumerate", "mdi:restart"),
                ("reset_power", "Power cycle", "mdi:power-cycle"),
                ("clear_errors", "Clear errors", "mdi:alert-circle-check"),
            ):
                object_id = f"{object_prefix}_{action}"
                publish(
                    "button",
                    object_id,
                    {
                        "name": f"{name} {label}",
                        "unique_id": object_id,
                        "icon": icon,
                        "command_topic": command_topic,
                        "payload_press": json.dumps({"action": action}),
                        "device": device,
                    },
                )

    def _publish_streamdeck_layout(self):
        buttons = []
        physical_buttons = getattr(self, "physical_buttons", {})
        rows, columns = self._deck_dimensions()
        for key in range(rows * columns):
            configured = key in physical_buttons
            button = self.buttons.get(key, {})
            buttons.append(
                {
                    "key": key,
                    "row": key // columns,
                    "column": key % columns,
                    "configured": configured,
                    **button,
                }
            )
        server_conf = self.config.get("server", {})
        port = server_conf.get("port", 8080)
        lan_ip = getattr(self, "_lan_ip", None)
        if not lan_ip:
            broker = getattr(self.mqtt, "broker", None)
            mqtt_port = getattr(self.mqtt, "port", None)
            if isinstance(broker, str) and isinstance(mqtt_port, int):
                try:
                    lan_ip = get_lan_ip(broker, mqtt_port)
                except Exception:
                    lan_ip = None

        controller_url = (
            f"http://{lan_ip}:{port}/config"
            if lan_ip
            else f"http://localhost:{port}/config"
        )

        self.mqtt.publish(
            f"{self.STREAMDECK_TOPIC}/layout",
            {
                "rows": rows,
                "columns": columns,
                "device_detected": getattr(self, "streamdeck", None) is not None
                and self.streamdeck.layout() is not None,
                "buttons": buttons,
                "controller_url": controller_url,
            },
            retain=True,
        )

    def _publish_streamdeck_state(self):
        active_workstation = self._get_active_hostname()
        workstation_state = (
            self.workstation_deck.selected_state(active_workstation)
            if hasattr(self, "workstation_deck")
            else {
                "device_id": active_workstation,
                "agent_online": False,
                "active": {},
            }
        )
        self.mqtt.publish(
            f"{self.STREAMDECK_TOPIC}/state",
            {
                "active_groups": self.active_groups,
                "ha_toggles": dict(getattr(self, "_ha_toggle_states", {})),
                "ha_pending": self._ha_pending_keys(),
                "ha_failures": list(getattr(self, "_ha_toggle_failures", set())),
                "scene_status": self._scene_statuses(),
                "scene_pending": self._scene_pending_keys(),
                "scene_errors": self._scene_error_keys(),
                "keypad_leds": dict(getattr(self, "_keypad_led_states", {})),
                "keypad_pending": list(getattr(self, "_keypad_pending", set())),
                "keypad_failures": list(getattr(self, "_keypad_failures", set())),
                "keypad_ack": list(getattr(self, "_keypad_ack_until", {})),
                "deck_visuals": self._status_visuals(),
                "active_audio_device": self.active_audio_device or None,
                "active_host": (self._observed_host() or "unknown").upper(),
                "active_workstation": workstation_state,
                "kvm_fault": self.kvm_fault,
            },
            retain=True,
        )

    def _publish_button_event(
        self, key: int, button: Dict[str, Any], press: StreamDeckKeyPress | None = None
    ):
        if press is not None:
            row, column = press.row, press.column
        else:
            _, columns = self._deck_dimensions()
            row, column = key // columns, key % columns
        action_payload = f"key_{key}"
        self.mqtt.publish(
            f"{self.STREAMDECK_TOPIC}/action",
            action_payload,
            qos=1,
        )
        self.mqtt.publish(
            f"{self.STREAMDECK_TOPIC}/event",
            {
                "event": "press",
                "key": key,
                "button_number": key + 1,
                "row": row,
                "column": column,
                "configured": bool(button),
                "label": button.get("label", f"Key {key + 1}"),
                "group": button.get("group", ""),
                "action_type": button.get("action_type", "none"),
                "slot_id": button.get("slot_id"),
                "workstation_id": button.get("_workstation_id"),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
            qos=1,
        )

    def _publish_usb_hub_config(self):
        supported_commands = getattr(
            self.acroname,
            "SUPPORTED_COMMANDS",
            None,
        )
        if not isinstance(supported_commands, (list, tuple)):
            supported_commands = (
                "enabled",
                "power_enabled",
                "data_enabled",
                "usb2_data_enabled",
                "usb3_data_enabled",
                "current_limit_ma",
                "port_mode",
                "reset_data",
                "reset_power",
                "clear_errors",
            )
        self.mqtt.publish(
            f"{self.USB_HUB_TOPIC}/config",
            {
                "driver": getattr(self.acroname, "DRIVER", "acroname"),
                "port_count": self.acroname.PORT_COUNT,
                "telemetry_interval": self._hub_telemetry_interval,
                "sentinel_observation": self._usb_sentinel_config().model_dump(
                    mode="json"
                ),
                "supported_commands": list(supported_commands),
                "ports": [
                    {"index": port, "name": name}
                    for port, name in self.usb_ports.items()
                    if port < self.acroname.PORT_COUNT
                ],
            },
            retain=True,
        )

    def _publish_usb_hub_state(self):
        status = self._get_usb_hub_status()
        self.mqtt.publish(
            f"{self.USB_HUB_TOPIC}/state",
            status,
            retain=True,
        )
        for port in status["ports"]:
            self.mqtt.publish(
                f"{self.USB_HUB_TOPIC}/port/{port['index']}/state",
                port,
                retain=True,
            )
            if "enabled" in port:
                self.mqtt.publish(
                    f"{self.USB_HUB_TOPIC}/port/{port['index']}/enabled",
                    "ON" if port["enabled"] else "OFF",
                    retain=True,
                )
        self._last_hub_telemetry = time.monotonic()
        return status

    def _get_usb_hub_status(self) -> Dict[str, Any]:
        status = self.acroname.get_hub_status(self.usb_ports)
        driver = getattr(self.acroname, "DRIVER", "acroname")
        if driver == "ugreen_cm691_gpio":
            sentinel = self._usb_sentinel_config()
            observed = self._observed_usb_channel() if sentinel.is_complete() else None
            status["desired_upstream"] = self.current_pc
            status["observed_upstream"] = observed
            status["observation_enabled"] = sentinel.is_complete()
            if not sentinel.is_complete():
                status["sync_status"] = "unverified"
            elif observed is None:
                status["sync_status"] = "unknown"
            elif observed == self.current_pc:
                status["sync_status"] = "synced"
            else:
                status["sync_status"] = "diverged"
            status["active_upstream"] = observed
            status["state_feedback"] = sentinel.is_complete()
            status.setdefault("capabilities", {})["state_feedback"] = (
                sentinel.is_complete()
            )
        else:
            observed = status.get("active_upstream")
            convergence = getattr(self, "_kvm_convergence", None)
            desired = (
                convergence.state().target
                if convergence is not None and convergence.state().target is not None
                else self.current_pc
            )
            status["desired_upstream"] = desired
            status["observed_upstream"] = observed
            status["sync_status"] = (
                "not_applicable"
                if driver == "none"
                else "unknown"
                if observed is None
                else "synced"
                if observed == desired
                else "diverged"
            )
        return status

    def _control_usb_hub(
        self,
        settings: Dict[str, Any],
    ) -> Dict[str, Any]:
        if "name" in settings:
            success = self.acroname.set_name(settings["name"])
            return {
                "success": success,
                "error": None if success else "Hub name update failed",
                "state": self._get_usb_hub_status(),
            }
        target = settings.get("active_upstream")
        if target not in (0, 1):
            return {"success": False, "error": "Invalid upstream host"}
        convergence = getattr(self, "_kvm_convergence", None)
        if convergence is not None:
            generation = convergence.request(target)
            success = convergence.wait_for_usb(target, generation, timeout=10)
        else:
            success = self._switch_kvm(target)
        return {
            "success": success,
            "error": None if success else "KVM switch failed",
            "state": self._get_usb_hub_status(),
        }

    def _control_usb_hub_port(
        self,
        port: int,
        settings: Dict[str, Any],
    ) -> Dict[str, Any]:
        if not getattr(self.acroname, "SUPPORTS_PORT_CONTROL", True):
            return {
                "port": port,
                "success": False,
                "error": (
                    f"{getattr(self.acroname, 'DISPLAY_NAME', 'USB switch')} "
                    "does not support per-port control"
                ),
            }
        if not isinstance(port, int) or not 0 <= port < self.acroname.PORT_COUNT:
            return {
                "port": port,
                "success": False,
                "error": (
                    f"USB port must be between 0 and {self.acroname.PORT_COUNT - 1}"
                ),
            }

        action = settings.get("action")
        if action is not None:
            if set(settings) != {"action"}:
                success = False
                error = "USB hub actions cannot be combined with settings"
            elif action == "reset_data":
                success = self.acroname.reset_port(port, reset_type="data")
                error = "" if success else "USB data reset failed"
            elif action == "reset_power":
                success = self.acroname.reset_port(port, reset_type="power")
                error = "" if success else "USB power reset failed"
            elif action == "clear_errors":
                success = self.acroname.clear_port_errors(port)
                error = "" if success else "Clearing USB port errors failed"
            else:
                success = False
                error = "Unknown USB hub action"
        else:
            allowed = {
                "enabled",
                "power_enabled",
                "data_enabled",
                "usb2_data_enabled",
                "usb3_data_enabled",
                "current_limit_ma",
                "port_mode",
            }
            if not settings or set(settings) - allowed:
                success = False
                error = "Invalid USB hub command"
            else:
                bool_fields_valid = all(
                    field not in settings or isinstance(settings[field], bool)
                    for field in (
                        "enabled",
                        "power_enabled",
                        "data_enabled",
                        "usb2_data_enabled",
                        "usb3_data_enabled",
                    )
                )
                limit = settings.get("current_limit_ma")
                limit_valid = limit is None or (
                    isinstance(limit, int)
                    and not isinstance(limit, bool)
                    and 0 <= limit <= self.acroname.MAX_CURRENT_LIMIT_MA
                )
                port_mode = settings.get("port_mode")
                mode_valid = port_mode is None or (
                    isinstance(port_mode, int)
                    and not isinstance(port_mode, bool)
                    and port_mode in (0, 1)
                )
                if not bool_fields_valid or not limit_valid or not mode_valid:
                    success = False
                    error = "Invalid USB hub command values"
                else:
                    success = self.acroname.set_port_settings(
                        port,
                        **settings,
                    )
                    error = "" if success else "USB hub rejected the command"

        result = {
            "port": port,
            "name": self.usb_ports.get(port, f"USB Port {port}"),
            "success": success,
            "error": error or None,
        }
        self.mqtt.publish(
            f"{self.USB_HUB_TOPIC}/command_result",
            result,
        )
        status = self._publish_usb_hub_state()
        result["state"] = next(
            (
                port_state
                for port_state in status.get("ports", [])
                if port_state.get("index") == port
            ),
            None,
        )
        return result

    def _handle_usb_hub_command(self, topic: str, payload: str):
        try:
            port = int(topic.split("/")[-2])
        except (ValueError, IndexError):
            return

        raw_payload = payload.strip()
        if raw_payload.upper() in {"ON", "OFF"}:
            settings = {"enabled": raw_payload.upper() == "ON"}
        else:
            try:
                settings = json.loads(raw_payload)
            except json.JSONDecodeError:
                settings = {}

        if not isinstance(settings, dict):
            settings = {}
        return self._control_usb_hub_port(port, settings)

    @staticmethod
    def _audio_names_match(active: str, configured: str) -> bool:
        active = active.strip().lower()
        configured = configured.strip().lower()
        return bool(
            active and configured and (active in configured or configured in active)
        )

    def _apply_configured_mqtt_state(self, topic: str, payload: str):
        matching_key = None
        matching_group = ""
        groups_on_topic = set()
        for key, button in self.buttons.items():
            state_topic = str(button.get("state_topic", "")).strip()
            group = str(button.get("group", "")).strip()
            if state_topic != topic or not group:
                continue
            groups_on_topic.add(group)
            if payload.strip() == str(button.get("state_payload", "")):
                matching_key = key
                matching_group = group

        changed = False
        if matching_key is not None:
            changed = self.active_groups.get(matching_group) != matching_key
            self.active_groups[matching_group] = matching_key
        else:
            for group in groups_on_topic:
                if group in self.active_groups:
                    del self.active_groups[group]
                    changed = True
        if changed:
            self._update_sd_keys()
            self._publish_streamdeck_state()

    @staticmethod
    def _ha_state_group(button: Dict[str, Any]) -> str:
        """Opposite keys observing the same HA entities share a pending command."""
        return ",".join(
            sorted(
                entity.strip()
                for entity in str(button.get("state_entity", "")).split(",")
            )
        )

    def _ha_pending_keys(self) -> Dict[int, str]:
        lock = getattr(self, "_ha_toggle_lock", None)
        if lock is None:
            return {}
        with lock:
            return {
                item["key"]: item.get("target", "requesting")
                for item in self._ha_toggle_pending.values()
            }

    def _start_ha_toggle(self, key: int, button: Dict[str, Any]) -> bool:
        """Keep HA network I/O off the Stream Deck's input-reader thread."""
        group = self._ha_state_group(button)
        with self._ha_toggle_lock:
            if group in self._ha_toggle_in_flight or group in self._ha_toggle_pending:
                logger.info(
                    "Ignoring key %s while an HA request for %s is pending", key, group
                )
                return False
            self._ha_toggle_in_flight.add(group)
            self._ha_toggle_pending[group] = {
                "key": key,
                "target": "requesting",
                "deadline": time.monotonic() + (90 if "cover." in group else 30),
            }
            self._ha_toggle_failures.discard(key)

        def run():
            try:
                one_way = button.get("action_type") == "ha_state_action"
                success, observed_state = (
                    press_state_action(button, self.ha)
                    if one_way
                    else press_toggle(button, self.ha)
                )
                self._ha_toggle_states[key] = observed_state
                with self._ha_toggle_lock:
                    if not success or (one_way and observed_state == "active"):
                        self._ha_toggle_pending.pop(group, None)
                        if not success:
                            self._ha_toggle_failures.add(key)
                    else:
                        self._ha_toggle_pending[group]["target"] = (
                            "inactive"
                            if not one_way and observed_state == "active"
                            else "active"
                        )
                if not success:
                    logger.warning("Home Assistant state request on key %s failed", key)
            except Exception:
                logger.exception("Home Assistant state request on key %s failed", key)
                self._ha_toggle_states[key] = "unavailable"
                with self._ha_toggle_lock:
                    self._ha_toggle_pending.pop(group, None)
                    self._ha_toggle_failures.add(key)
            finally:
                with self._ha_toggle_lock:
                    self._ha_toggle_in_flight.discard(group)
                self._last_ha_toggle_poll = 0.0
                self._update_sd_keys()
                self._publish_streamdeck_state()

        worker = threading.Thread(target=run, name=f"ha-state-{key}", daemon=True)
        worker.start()
        self._update_sd_keys()
        self._publish_streamdeck_state()
        return True

    def _start_keypad_press(self, key: int, button: Dict[str, Any]) -> bool:
        """Dispatch one programmed HA keypad tap, independently of its LED."""
        with self._keypad_lock:
            if key in self._keypad_pending:
                return False
            self._keypad_pending.add(key)
            self._keypad_failures.discard(key)
            self._keypad_ack_until.pop(key, None)

        def run():
            try:
                accepted = press_keypad_button(button, self.ha)
            except Exception:
                logger.exception("HA keypad button on key %s failed", key)
                accepted = False
            with self._keypad_lock:
                self._keypad_pending.discard(key)
                if accepted:
                    self._keypad_ack_until[key] = time.monotonic() + 2
                else:
                    self._keypad_failures.add(key)
            # The command result is independent of the LED. Show SENT now,
            # even if the LED remains unchanged or its read is slow/failed.
            self._update_sd_keys()
            self._publish_streamdeck_state()
            if self._observe_keypad_led(key, button):
                self._update_sd_keys()
                self._publish_streamdeck_state()

        threading.Thread(target=run, name=f"ha-keypad-{key}", daemon=True).start()
        self._update_sd_keys()
        self._publish_streamdeck_state()
        return True

    def _handle_key_press(self, key: int | StreamDeckKeyPress):
        press = key if isinstance(key, StreamDeckKeyPress) else None
        key = press.key if press is not None else key
        logger.info("Stream Deck key pressed: %s", key)
        # HA/Deck presses must not wait for a slow monitor read/write holding
        # the KVM hardware lock. Workstation-bound actions are gated below.
        button = dict(self.buttons.get(key, {}))
        selected_workstation = self._get_active_hostname()
        self._publish_button_event(key, button, press)
        if not button or not button.get("enabled", True):
            self._publish_streamdeck_state()
            return

        action_type = button.get("action_type", "none")
        target = str(button.get("target", "")).strip()
        group = str(button.get("group", "")).strip()
        action_succeeded = False

        if action_type == "kvm_toggle":
            # Choose from fresh observed hardware state in the worker, not a
            # cached index that manual monitor changes may have invalidated.
            action_succeeded = self._start_kvm_switch(None)

        elif action_type == "kvm_select":
            requested_pc = 0 if target == "pc1" else 1 if target == "pc2" else None
            if requested_pc is None:
                logger.error("Invalid direct KVM target on key %s", key)
            elif getattr(self, "_kvm_convergence", None) is not None:
                action_succeeded = self._start_kvm_switch(requested_pc)
            elif (
                requested_pc == self.current_pc
                and not self.kvm_fault
                and not (
                    getattr(self.acroname, "DRIVER", "") == "none"
                    and self._resolve_kvm_controller("monitor") == "pi"
                    and self._resolve_kvm_controller("usb") == "pi"
                )
            ):
                action_succeeded = True
            else:
                action_succeeded = self._start_kvm_switch(requested_pc)

        elif action_type == "audio_output":
            if self.kvm_fault or getattr(self, "_kvm_switch_in_flight", False):
                logger.error("Ignoring audio switch while KVM state is uncertain")
            elif target:
                action_succeeded = self._queue_workstation_request(
                    key,
                    selected_workstation,
                    action_type,
                    target,
                )
            if not action_succeeded:
                logger.warning("Failed queuing audio switch command")

        elif action_type == "ha_scene":
            if not getattr(self, "homeassistant_enabled", True):
                logger.warning(
                    "Ignoring Home Assistant action on key %s because the "
                    "integration is disabled",
                    key,
                )
            elif target:
                self._start_scene_press(key, button)
                return

        elif action_type in {"ha_toggle", "ha_state_action"}:
            if not getattr(self, "homeassistant_enabled", True):
                logger.warning("Ignoring Home Assistant toggle: integration disabled")
            else:
                self._start_ha_toggle(key, button)
                return

        elif action_type == "ha_button":
            if not getattr(self, "homeassistant_enabled", True):
                logger.warning("Ignoring keypad press: Home Assistant disabled")
            else:
                self._start_keypad_press(key, button)
                return

        elif action_type == "ha_service":
            if not getattr(self, "homeassistant_enabled", True):
                logger.warning(
                    "Ignoring Home Assistant action on key %s because the "
                    "integration is disabled",
                    key,
                )
            else:
                action_succeeded = self.ha.call_service(
                    str(button.get("service", "")),
                    target,
                    button.get("service_data", {}),
                )
                if action_succeeded and group:
                    self.active_groups[group] = key

        elif action_type == "mqtt":
            mqtt_topic = str(button.get("mqtt_topic", "")).strip()
            if mqtt_topic:
                action_succeeded = self.mqtt.publish(
                    mqtt_topic,
                    button.get("mqtt_payload", ""),
                )
                # Sending a request is not evidence the observed scene changed.
                if (
                    action_succeeded
                    and group
                    and not str(button.get("state_topic") or "").strip()
                ):
                    self.active_groups[group] = key

        elif action_type == "workstation_slot":
            slot_id = str(button.get("slot_id", "")).strip()
            if (
                not getattr(self, "_kvm_switch_in_flight", False)
                and button.get("_slot_configured")
                and slot_id
            ):
                action_succeeded = self._queue_workstation_request(
                    key,
                    selected_workstation,
                    action_type,
                    slot_id,
                )
            else:
                logger.warning(
                    "Ignoring unavailable workstation slot '%s' for '%s'",
                    slot_id,
                    selected_workstation,
                )

        elif action_type == "none" or action_type in DYNAMIC_DATETIME_ACTIONS:
            action_succeeded = True

        if (
            action_succeeded
            and group
            and action_type
            not in {
                "audio_output",
                "ha_scene",
                "ha_service",
                "ha_toggle",
                "ha_state_action",
                "ha_button",
                "kvm_select",
                "mqtt",
                "workstation_slot",
                *DYNAMIC_DATETIME_ACTIONS,
            }
        ):
            self.active_groups[group] = key

        self._update_sd_keys()
        self._publish_streamdeck_state()

    def _status_visual(self, key: int, button: Dict[str, Any]) -> Optional[StatusKey]:
        action = button.get("action_type")
        if action == "kvm_toggle":
            host, pending, destination, fault = self._kvm_view()
            return host_status(
                host,
                pending=pending,
                pending_pc=destination,
                fault=fault,
            )
        if action == "ha_toggle":
            return ha_toggle_status(
                button,
                getattr(self, "_ha_toggle_states", {}).get(key, "unavailable"),
                pending=self._ha_pending_keys().get(key),
                failed=key in getattr(self, "_ha_toggle_failures", set()),
            )
        if action == "ha_button":
            return keypad_status(
                str(button.get("label") or f"BT{key + 1}"),
                getattr(self, "_keypad_led_states", {}).get(key, "unavailable"),
                pending=key in getattr(self, "_keypad_pending", set()),
                acknowledged=getattr(self, "_keypad_ack_until", {}).get(key, 0)
                > time.monotonic(),
                failed=key in getattr(self, "_keypad_failures", set()),
            )
        return None

    def _status_visuals(self) -> Dict[int, Dict[str, Any]]:
        buttons = getattr(self, "physical_buttons", {})
        return {
            key: presentation.as_dict()
            for key, button in buttons.items()
            if button.get("enabled", True)
            and (presentation := self._status_visual(key, button)) is not None
        }

    def _update_sd_keys(self):
        """Serialize complete frames so an older render cannot finish last."""
        lock = getattr(self, "_deck_render_lock", None)
        if (
            lock is None
        ):  # Lightweight controller fixtures constructed without __init__.
            return self._render_sd_keys()
        with lock:
            return self._render_sd_keys()

    def _render_sd_keys(self):
        selected_workstation = self._get_active_hostname()
        selected_agent_online = self._selected_agent_online()
        rendered_at = datetime.now().astimezone()
        rows, columns = self._deck_dimensions()
        for key in range(rows * columns):
            button = self.buttons.get(key)
            if not button or not button.get("enabled", True):
                self.streamdeck.render_scene_key(
                    key=key,
                    label="",
                    icon_type="none",
                    is_active=False,
                )
                continue

            presentation = self._status_visual(key, button)
            if presentation is not None:
                self.streamdeck.render_status_key(key=key, **presentation.as_dict())
                continue

            action_type = button.get("action_type", "none")
            group = str(button.get("group", "")).strip()
            label = str(button.get("label", ""))
            if action_type in DYNAMIC_DATETIME_ACTIONS:
                label = datetime_button_label(action_type, rendered_at)
            color = tuple(button.get("accent_color", [100, 100, 110]))
            active = bool(group and self.active_groups.get(group) == key)
            is_available = None
            is_pending = self._key_has_pending_request(
                selected_workstation,
                key,
            )

            if action_type == "audio_output":
                is_available = bool(selected_agent_online and not self.kvm_fault)
                active = bool(
                    is_available
                    and self._audio_names_match(
                        self.active_audio_device,
                        str(button.get("target", "")),
                    )
                )
            elif action_type == "kvm_select":
                host, is_pending, _destination, kvm_fault = self._kvm_view()
                # The key for the computer USB is on stays lit even while a
                # monitor step is retrying; red only marks the retry.
                active = str(button.get("target")) == host and (
                    getattr(self, "_kvm_convergence", None) is not None or not kvm_fault
                )
                if kvm_fault:
                    color = (255, 60, 60)
            elif action_type == "ha_scene":
                # Same pending look as every other key: the dotted border, over
                # whatever Home Assistant currently reports for the key.
                is_pending = self._scene_key_status(key) in {"pending", "turning_off"}
            elif action_type == "workstation_slot":
                is_available = bool(
                    button.get("_agent_online") and button.get("_slot_configured")
                )
                active = bool(button.get("_slot_active") and is_available)
            elif action_type == "ha_state_action":
                state = getattr(self, "_ha_toggle_states", {}).get(key, "unavailable")
                pending = self._ha_pending_keys().get(key)
                failed = key in getattr(self, "_ha_toggle_failures", set())
                is_pending = bool(pending)
                is_available = state != "unavailable" or is_pending
                active = state == "active"
                if active:
                    label = str(button.get("active_label") or label)
                elif action_type == "ha_toggle":
                    if state == "mixed":
                        label = "MIXED"
                    elif state == "moving":
                        label = "MOVING"
                    elif state == "other":
                        label = "PARTIAL\nCUSTOM"
                    elif state == "unavailable":
                        label = "UNAVAILABLE"
                if is_pending:
                    desired_label = (
                        button.get("active_label")
                        if pending == "active"
                        else button.get("label")
                    ) or button.get("label", "")
                    label = f"{desired_label}..."
                elif failed:
                    label = "NOT\nCONFIRMED"

            self.streamdeck.render_scene_key(
                key=key,
                label=label,
                icon_type=str(
                    button.get("active_icon")
                    if active and button.get("active_icon")
                    else button.get("icon", "none")
                ),
                has_error=bool(
                    (
                        action_type in {"ha_toggle", "ha_state_action"}
                        and not is_pending
                        and key in getattr(self, "_ha_toggle_failures", set())
                    )
                    or (action_type == "ha_scene" and key in self._scene_error_keys())
                ),
                is_active=active,
                accent_color=color,
                host_num=self.current_pc + 1,
                is_available=is_available,
                is_pending=is_pending,
                display_style=(
                    action_type if action_type in DYNAMIC_DATETIME_ACTIONS else "button"
                ),
            )

    SCENE_CONFIRM_SECONDS = 20

    def _start_scene_press(self, key: int, button: Dict[str, Any]) -> None:
        """Run a scene key: pending until Home Assistant reports the result.

        Pressing the key of the scene that is active runs its ``off_target``
        instead. The key shows the dotted pending border until Home Assistant
        reports that scene (or no scene, for off). If Home Assistant rejects
        the call or the result does not appear within ``SCENE_CONFIRM_SECONDS``,
        the key shows a short red border, then returns to its observed state.
        A newer press in the same group replaces an older pending one.
        """
        group = str(button.get("group", "")).strip() or f"key-{key}"
        off_target = str(button.get("off_target", "")).strip()
        turning_off = bool(off_target and self.active_groups.get(group) == key)
        with self._scene_lock:
            request = uuid4()
            self._scene_pending[group] = {
                "id": request,
                "phase": "requesting",  # until Home Assistant answers the call
                "key": key,
                "want": None if turning_off else key,
                "deadline": time.monotonic() + self.SCENE_CONFIRM_SECONDS,
                "scene": str(button["target"]).strip(),
                # For off: the scene's lights that must report off; None until
                # Home Assistant has told us who they are.
                "lights": None,
            }
            self._scene_error_until.pop(key, None)
        # Draw pending before Home Assistant is asked, so even an instant
        # rejection is seen; it stays up at least half a second from here.
        self._update_sd_keys()
        self._publish_streamdeck_state()
        pressed_at = time.monotonic()

        def run():
            if turning_off:
                lights = self._scene_lights(str(button["target"]).strip())
                with self._scene_lock:
                    item = self._scene_pending.get(group)
                    if item and item["id"] == request:
                        item["lights"] = lights
            try:
                accepted = (
                    self.ha.trigger_automation(off_target)
                    if turning_off
                    else self.ha.activate_scene(str(button["target"]).strip())
                )
            except Exception:
                logger.exception("Home Assistant scene call on key %s failed", key)
                accepted = False
            if not accepted:
                # Let the pending border be seen before the error replaces it.
                time.sleep(max(0.0, pressed_at + 0.5 - time.monotonic()))
            with self._scene_lock:
                item = self._scene_pending.get(group)
                if item is not None and item["id"] == request:
                    if not accepted or not button.get("group"):
                        # Ungrouped scenes have no observed state to wait for.
                        self._scene_pending.pop(group, None)
                        if not accepted:
                            logger.warning("Home Assistant rejected scene key %s", key)
                            self._flash_scene_error(key)
                    else:
                        item["phase"] = "accepted"
                        # Count the confirmation window from Home Assistant's
                        # answer, not from the press.
                        item["deadline"] = time.monotonic() + self.SCENE_CONFIRM_SECONDS
            if accepted:
                self._last_ha_toggle_poll = 0.0  # confirm promptly
                self._start_scene_refresh()
            self._update_sd_keys()
            self._publish_streamdeck_state()

        threading.Thread(target=run, name=f"ha-scene-{key}", daemon=True).start()

    SCENE_ERROR_SECONDS = 2.0

    def _flash_scene_error(self, key: int) -> None:
        """Show a short red border on ``key``, then redraw it as observed."""
        with self._scene_lock:
            self._scene_error_until[key] = time.monotonic() + self.SCENE_ERROR_SECONDS

        def clear():
            with self._scene_lock:
                if self._scene_error_until.get(key, 0.0) <= time.monotonic():
                    self._scene_error_until.pop(key, None)
            self._update_sd_keys()
            self._publish_streamdeck_state()

        timer = threading.Timer(self.SCENE_ERROR_SECONDS + 0.05, clear)
        timer.daemon = True
        timer.start()

    def _scene_error_keys(self) -> list[int]:
        """Scene keys currently showing the short red error border."""
        now = time.monotonic()
        with getattr(self, "_scene_lock", threading.RLock()):
            return [
                key
                for key, until in getattr(self, "_scene_error_until", {}).items()
                if until > now
            ]

    def _scene_key_status(self, key: int) -> Optional[str]:
        """``pending``/``turning_off``, ``active``, or ``None``."""
        button = getattr(self, "physical_buttons", {}).get(key, {})
        group = str(button.get("group", "")).strip() or f"key-{key}"
        with getattr(self, "_scene_lock", threading.RLock()):
            pending = getattr(self, "_scene_pending", {}).get(group)
            if pending and pending["key"] == key:
                return "pending" if pending["want"] == key else "turning_off"
        return "active" if self.active_groups.get(group) == key else None

    def _scene_statuses(self) -> Dict[int, str]:
        """Scene keys Home Assistant reports active, for the web preview."""
        return {
            key: "active"
            for key, button in getattr(self, "physical_buttons", {}).items()
            if button.get("action_type") == "ha_scene"
            and self.active_groups.get(
                str(button.get("group", "")).strip() or f"key-{key}"
            )
            == key
        }

    def _scene_pending_keys(self) -> list[int]:
        """Scene keys waiting for Home Assistant to report a press's result."""
        with getattr(self, "_scene_lock", threading.RLock()):
            return [
                item["key"] for item in getattr(self, "_scene_pending", {}).values()
            ]

    def _confirm_scene_presses(
        self,
        observed: set[str],
        lights_off: Optional[Dict[str, bool]] = None,
        settleable: Optional[set] = None,
    ) -> bool:
        """Settle pending scene presses against a fresh Home Assistant reading.

        Only presses Home Assistant had accepted before this reading started
        (``settleable`` request ids) are settled, and only from groups
        ``observed`` in it. A scene press is confirmed when its
        key becomes the group's active scene. An off press is confirmed when
        the scene's lights all report off (``lights_off[group]``); for a scene
        with no lights Home Assistant can observe, when no scene of the group
        is active any more.
        """
        lights_off = lights_off or {}
        changed = False
        with self._scene_lock:
            for group, item in list(self._scene_pending.items()):
                if item["phase"] != "accepted":
                    continue
                done = False
                fresh = settleable is None or item["id"] in settleable
                if fresh and group in observed:
                    if item["want"] is None:
                        done = (
                            lights_off.get(group, False)
                            if item["lights"] != []  # unknown or real lights
                            else self.active_groups.get(group) != item["key"]
                        )
                    else:
                        done = self.active_groups.get(group) == item["want"]
                if done:
                    self._scene_pending.pop(group)
                    changed = True
                elif time.monotonic() >= item["deadline"]:
                    logger.warning(
                        "Home Assistant never reported the result of scene key %s",
                        item["key"],
                    )
                    self._scene_pending.pop(group)
                    self._flash_scene_error(item["key"])
                    changed = True
        return changed

    def _scene_lights(self, scene: str) -> Optional[list]:
        """The lights, switches and fans a scene controls; None if unknown."""
        state = self.ha.get_state(scene)
        if not state or state.get("state") == "unavailable":
            return None
        members = (state.get("attributes") or {}).get("entity_id", [])
        return [e for e in members if str(e).startswith(("light.", "switch.", "fan."))]

    def _scene_lights_off(self) -> Dict[str, bool]:
        """For pending off presses: whether their scene's lights all read off."""
        with self._scene_lock:
            wanted = {
                group: (item["id"], item["scene"], item["lights"])
                for group, item in self._scene_pending.items()
                if item["want"] is None and item["lights"] != []
            }
        result = {}
        for group, (request, scene, lights) in wanted.items():
            if lights is None:
                lights = self._scene_lights(scene)
                if lights is None:
                    result[group] = False  # still unknown: cannot confirm off
                    continue
                with self._scene_lock:
                    item = self._scene_pending.get(group)
                    if item and item["id"] == request:
                        item["lights"] = lights
                if not lights:
                    continue  # no observable lights: decided by the scene state
            result[group] = all(
                self.ha.get_state(e).get("state") == "off" for e in lights
            )
        return result

    def _start_scene_refresh(self) -> bool:
        """Refresh scene keys off the main loop; one refresh at a time."""
        worker = getattr(self, "_scene_worker", None)
        if worker is not None and worker.is_alive():
            return False
        self._scene_worker = threading.Thread(
            target=self._refresh_scene_keys, name="ha-scene-keys", daemon=True
        )
        self._scene_worker.start()
        return True

    def _refresh_scene_keys(self) -> bool:
        """Light the scene keys Home Assistant reports as current."""
        # Scene keys show what Home Assistant reports right now, wherever the
        # scene was started, rather than what this deck pressed since start.
        with self._scene_lock:
            # Only requests already accepted when this reading starts can be
            # settled by it; a newer one waits for a reading taken after it.
            settleable = {
                item["id"]
                for item in self._scene_pending.values()
                if item["phase"] == "accepted"
            }
        try:
            scene_groups = self._scene_observer.refresh(self.physical_buttons)
        except Exception:
            logger.exception("Could not read Home Assistant scene states")
            return False
        changed = False
        for group, key in scene_groups.items():
            if self.active_groups.get(group) != key:
                if key is None:
                    self.active_groups.pop(group, None)
                else:
                    self.active_groups[group] = key
                changed = True
        changed = (
            self._confirm_scene_presses(
                set(scene_groups), self._scene_lights_off(), settleable
            )
            or changed
        )
        if changed:
            self._update_sd_keys()
            self._publish_streamdeck_state()
        return changed

    def _refresh_ha_toggles(self) -> bool:
        """Refresh observed states without inferring success from service calls."""
        if not self.homeassistant_enabled:
            return False
        changed = False
        for key, button in self.physical_buttons.items():
            if button.get("enabled", True) and button.get("action_type") in {
                "ha_toggle",
                "ha_state_action",
            }:
                try:
                    state = read_toggle_state(button, self.ha)
                except Exception:
                    state = "unavailable"
                if self._ha_toggle_states.get(key) != state:
                    self._ha_toggle_states[key] = state
                    changed = True
        self._start_scene_refresh()
        with self._ha_toggle_lock:
            for group, item in list(self._ha_toggle_pending.items()):
                if item["target"] == "requesting":
                    continue
                key = item["key"]
                if self._ha_toggle_states.get(key) == item["target"]:
                    self._ha_toggle_pending.pop(group)
                    self._ha_toggle_failures.discard(key)
                    changed = True
                elif time.monotonic() >= item["deadline"]:
                    logger.warning("HA state request on key %s was not confirmed", key)
                    self._ha_toggle_pending.pop(group)
                    self._ha_toggle_failures.add(key)
                    changed = True
        if changed:
            self._update_sd_keys()
            self._publish_streamdeck_state()
        return changed

    def _observe_keypad_led(self, key: int, button: Dict[str, Any]) -> bool:
        """Ignore an older HA response if a newer LED read was started."""
        with self._keypad_lock:
            generations = getattr(self, "_keypad_led_generation", None)
            if generations is None:
                generations = self._keypad_led_generation = {}
            generation = generations.get(key, 0) + 1
            generations[key] = generation
        try:
            state = read_keypad_led(button, self.ha)
        except Exception:
            state = "unavailable"
        with self._keypad_lock:
            if generations.get(key) != generation:
                return False
            changed = self._keypad_led_states.get(key) != state
            self._keypad_led_states[key] = state
            return changed

    def _refresh_keypad_leds(self) -> bool:
        """Reflect external Lutron keypad LED changes without driving the LED."""
        if not self.homeassistant_enabled:
            return False
        changed = False
        for key, button in self.physical_buttons.items():
            if button.get("enabled", True) and button.get("action_type") == "ha_button":
                changed = self._observe_keypad_led(key, button) or changed
        with self._keypad_lock:
            for key, deadline in list(self._keypad_ack_until.items()):
                if time.monotonic() >= deadline:
                    self._keypad_ack_until.pop(key)
                    changed = True
        if changed:
            self._update_sd_keys()
            self._publish_streamdeck_state()
        return changed

    def _refresh_datetime_buttons(self, now: Optional[datetime] = None) -> bool:
        """Redraw date/time buttons when the displayed local minute changes."""
        if not any(
            button.get("enabled", True)
            and button.get("action_type") in DYNAMIC_DATETIME_ACTIONS
            for button in self.buttons.values()
        ):
            return False

        local_now = now or datetime.now().astimezone()
        minute = local_now.strftime("%Y-%m-%d %H:%M")
        if minute == self._clock_display_minute:
            return False

        self._clock_display_minute = minute
        self._update_sd_keys()
        return True

    def _start_api_server(self):
        """Start telemetry and configuration HTTP routes in the background."""
        server_conf = self.config.get("server", {})
        # nosec B104: gated by the private-LAN subnet check just below.
        host = server_conf.get("host", "0.0.0.0")  # nosec B104
        port = server_conf.get("port", 8080)
        if str(host).strip().lower() not in {
            "127.0.0.1",
            "::1",
            "localhost",
        }:
            logger.warning(
                "The unauthenticated HTTP API is listening on %s. "
                "Use loopback unless an authenticated reverse proxy and "
                "firewall protect this endpoint.",
                host,
            )
        self._api_server = uvicorn.Server(
            uvicorn.Config(app=app, host=host, port=port, log_level="warning")
        )
        self._api_thread = threading.Thread(target=self._serve_api, daemon=True)
        self._api_thread.start()

    def _serve_api(self) -> None:
        try:
            self._api_server.run()
        except (Exception, SystemExit):
            logger.exception("HTTP server stopped unexpectedly")

    def _refresh_streamdeck(self) -> bool:
        """Repaint and reannounce only when the physical deck changes."""
        if not self.streamdeck.refresh_connection():
            return False
        self._update_sd_keys()
        self._publish_streamdeck_layout()
        self._publish_streamdeck_state()
        if self.streamdeck.layout() is not None and self.homeassistant_enabled:
            self.register_ha_streamdeck_discovery()
        return True

    def _api_ready(self) -> bool:
        """Uvicorn has completed startup and is still serving requests."""
        return bool(
            getattr(self, "_api_server", None)
            and self._api_server.started
            and getattr(self, "_api_thread", None)
            and self._api_thread.is_alive()
        )

    def run(self):
        logger.info("Starting MQTT Desk Controller Application...")
        self._start_api_server()

        # Only connect hardware physically assigned to the Pi. Remote hardware
        # steps are available after MQTT starts below.
        local_usb_ready = True
        if self._pi_controls_usb():
            local_usb_ready = self.acroname.connect()
            if not local_usb_ready:
                self.kvm_fault = True
        self.streamdeck.initialize()
        last_streamdeck_probe = time.monotonic()
        self._update_sd_keys()
        self._clock_display_minute = (
            datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
        )

        # Remember subscriptions before connecting so on_connect can apply them.
        self.mqtt.subscribe("desk/+/audio/state")
        self.mqtt.subscribe("desk/+/telemetry")
        for workstation_id in self._configured_workstation_ids():
            self.mqtt.subscribe(
                f"desk/{workstation_id}/availability",
                qos=1,
            )
            self.mqtt.subscribe(
                f"desk/{workstation_id}/deck/manifest",
                qos=1,
            )
            self.mqtt.subscribe(
                f"desk/{workstation_id}/deck/state",
                qos=1,
            )
            self.mqtt.subscribe(
                slot_result_topic(workstation_id),
                qos=1,
            )
            self.mqtt.subscribe(
                kvm_hardware_result_topic(workstation_id),
                qos=1,
            )
            self.mqtt.subscribe(
                usb_observation_topic(workstation_id),
                qos=1,
            )
        self.mqtt.subscribe("desk/kvm/set")
        self.mqtt.subscribe(KVM_REQUEST_TOPIC, qos=1)
        if getattr(self, "homeassistant_enabled", True):
            self.mqtt.subscribe("homeassistant/status")
        self.mqtt.subscribe(f"{self.USB_HUB_TOPIC}/port/+/set")
        for button in self.buttons.values():
            state_topic = str(button.get("state_topic", "")).strip()
            if state_topic:
                self.mqtt.subscribe(state_topic)
        mqtt_started = self.mqtt.start()
        if not mqtt_started:
            logger.error("MQTT network loop failed to start")
            if self._release_update.status().get("state") == "awaiting_health":
                raise RuntimeError("New release could not start the MQTT network loop")
        elif not self.mqtt.wait_until_connected(timeout=10):
            logger.warning(
                "MQTT did not connect within 10 seconds; retrying in background"
            )
        if self._kvm_convergence is not None:
            self._kvm_convergence.start()
        elif local_usb_ready:
            self._reconcile_kvm_state()
        self._last_monitor_check = time.monotonic()
        update_health_after = time.monotonic() + 15
        self._start_auto_updater()

        try:
            while not self._stop_event.is_set():
                if time.monotonic() - last_streamdeck_probe >= 5:
                    last_streamdeck_probe = time.monotonic()
                    try:
                        self._refresh_streamdeck()
                    except Exception:
                        logger.exception("Stream Deck USB check failed; will retry")
                if update_health_after and time.monotonic() >= update_health_after:
                    if self._release_update.status().get("state") == "awaiting_health":
                        if not self._api_ready():
                            raise RuntimeError(
                                "New release could not start the web interface"
                            )
                        if self._release_update.mark_healthy():
                            update_health_after = None
                    else:
                        update_health_after = None
                monitor_poll_interval = 20 if self._observed_host() is None else 5
                if time.monotonic() - self._last_monitor_check >= monitor_poll_interval:
                    if self._start_monitor_observation():
                        self._last_monitor_check = time.monotonic()
                poll_interval = (
                    2 if self._ha_toggle_pending or self._scene_pending else 10
                )
                if time.monotonic() - self._last_ha_toggle_poll >= poll_interval:
                    self._last_ha_toggle_poll = time.monotonic()
                    self._refresh_ha_toggles()
                if time.monotonic() - self._last_keypad_poll >= (
                    2 if self._keypad_ack_until else 5
                ):
                    self._last_keypad_poll = time.monotonic()
                    self._refresh_keypad_leds()
                self._refresh_datetime_buttons()
                if self._process_pending_workstation_requests():
                    self._update_sd_keys()
                    self._publish_streamdeck_state()
                if (
                    time.monotonic() - self._last_hub_telemetry
                    >= self._hub_telemetry_interval
                ):
                    self._publish_usb_hub_state()
                self._stop_event.wait(2)
        except KeyboardInterrupt:
            logger.info("Stopping application...")
        finally:
            if self._kvm_convergence is not None:
                self._kvm_convergence.stop()
            self.mqtt.stop()
            self.streamdeck.close()
            self.acroname.disconnect()


def main():
    app_instance = DeskControllerApp()
    app_instance.run()


if __name__ == "__main__":
    main()
