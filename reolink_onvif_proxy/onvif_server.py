"""ONVIF SOAP server — routes incoming SOAP requests to the appropriate handler."""

import asyncio
import hashlib
import base64
import logging
import time
from datetime import datetime, timezone

from aiohttp import web
from lxml import etree

from . import onvif_responses as responses
from .config import CameraConfig
from .ptz_translator import (
    ZoomCurve,
    absolute_zoom_to_position,
    center_box,
    continuous_move_to_op,
    target_magnification,
)
from .reolink_api import ReolinkAPI, ZoomFocus
from .state import CameraState

logger = logging.getLogger(__name__)

# SOAP namespaces for parsing requests
SOAP_NS = "http://www.w3.org/2003/05/soap-envelope"
WSSE_NS = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
WSU_NS = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
PTZ_NS = "http://www.onvif.org/ver20/ptz/wsdl"
DEVICE_NS = "http://www.onvif.org/ver10/device/wsdl"
MEDIA_NS = "http://www.onvif.org/ver10/media/wsdl"
SCHEMA_NS = "http://www.onvif.org/ver10/schema"


def _extract_credentials(root: etree._Element) -> tuple[str, str, bool] | None:
    """Extract username and password from WS-Security UsernameToken header.

    Returns (username, password_or_digest, is_plaintext) or None if no auth header.
    For plaintext: password_or_digest is the actual password.
    For digest: password_or_digest is the digest value (needs validation against known password).
    """
    security = root.find(f".//{{{WSSE_NS}}}Security")
    if security is None:
        return None

    token = security.find(f"{{{WSSE_NS}}}UsernameToken")
    if token is None:
        return None

    username_el = token.find(f"{{{WSSE_NS}}}Username")
    password_el = token.find(f"{{{WSSE_NS}}}Password")

    if username_el is None or password_el is None:
        return None

    username = username_el.text or ""
    password_value = password_el.text or ""

    password_type = password_el.get("Type", "")
    if "PasswordDigest" in password_type:
        return username, password_value, False
    else:
        return username, password_value, True


def _validate_digest(
    digest: str, root: etree._Element, expected_password: str
) -> bool:
    """Validate a WS-Security PasswordDigest against the expected password.

    Digest = Base64(SHA1(Nonce + Created + Password))
    """
    security = root.find(f".//{{{WSSE_NS}}}Security")
    if security is None:
        return False

    token = security.find(f"{{{WSSE_NS}}}UsernameToken")
    if token is None:
        return False

    nonce_el = token.find(f"{{{WSSE_NS}}}Nonce")
    created_el = token.find(f"{{{WSU_NS}}}Created")

    if nonce_el is None or created_el is None:
        return False

    nonce = base64.b64decode(nonce_el.text or "")
    created = (created_el.text or "").encode("utf-8")

    # Compute expected digest: Base64(SHA1(Nonce + Created + Password))
    expected_digest = base64.b64encode(
        hashlib.sha1(nonce + created + expected_password.encode("utf-8")).digest()
    ).decode("utf-8")

    return digest == expected_digest


def _get_soap_action(root: etree._Element) -> str | None:
    """Determine the SOAP action from the body's first child element."""
    body = root.find(f"{{{SOAP_NS}}}Body")
    if body is None or len(body) == 0:
        return None

    action_el = body[0]
    # Extract local name from the qualified tag
    tag = etree.QName(action_el.tag).localname
    return tag


def _parse_vector(element: etree._Element, attr_x: str = "x", attr_y: str = "y") -> tuple[float, float]:
    """Parse x/y attributes from a PanTilt or Zoom element."""
    x = float(element.get(attr_x, "0"))
    y = float(element.get(attr_y, "0"))
    return x, y


class ONVIFServer:
    """ONVIF SOAP server for a single camera."""

    def __init__(self, camera_config: CameraConfig, reolink_api: ReolinkAPI):
        self.config = camera_config
        self.api = reolink_api
        self.state = CameraState()
        self._app: web.Application | None = None
        self._action_task: asyncio.Task | None = None

    def create_app(self) -> web.Application:
        """Create the aiohttp web application."""
        app = web.Application()
        # ONVIF uses POST to various service endpoints
        app.router.add_post("/onvif/device_service", self._handle_soap)
        app.router.add_post("/onvif/media_service", self._handle_soap)
        app.router.add_post("/onvif/ptz_service", self._handle_soap)
        # Some clients POST to the root
        app.router.add_post("/", self._handle_soap)
        # Handle WSDL/XSD GET requests with a stub
        app.router.add_get("/{path:.*}", self._handle_get)
        self._app = app
        return app

    async def _handle_get(self, request: web.Request) -> web.Response:
        """Handle GET requests (WSDL fetches, etc.) — return 404 for now."""
        return web.Response(status=404, text="Not found")

    async def _handle_soap(self, request: web.Request) -> web.Response:
        """Parse SOAP request and route to the appropriate handler."""
        try:
            body = await request.read()
            root = etree.fromstring(body)
        except Exception as e:
            logger.error("Failed to parse SOAP request: %s", e)
            return web.Response(
                body=responses.fault_device_error("Invalid SOAP request"),
                content_type="application/soap+xml",
                status=400,
            )

        action = _get_soap_action(root)
        if action is None:
            return web.Response(
                body=responses.fault_device_error("No action found in SOAP body"),
                content_type="application/soap+xml",
                status=400,
            )

        logger.info("Camera %s: ONVIF action: %s", self.config.name, action)

        # Build base URL for service discovery responses
        base_url = f"http://{request.host}"

        # These operations don't require auth
        if action == "GetSystemDateAndTime":
            return web.Response(
                body=responses.get_system_date_and_time(),
                content_type="application/soap+xml",
            )

        if action == "GetCapabilities":
            return web.Response(
                body=responses.get_capabilities(base_url),
                content_type="application/soap+xml",
            )

        if action == "GetServices":
            return web.Response(
                body=responses.get_services(base_url),
                content_type="application/soap+xml",
            )

        if action == "GetDeviceInformation":
            return web.Response(
                body=responses.get_device_information(),
                content_type="application/soap+xml",
            )

        # Authenticate the request
        creds = _extract_credentials(root)
        if creds is None:
            logger.warning("Camera %s: %s rejected — no auth credentials in request", self.config.name, action)
            return web.Response(
                body=responses.fault_not_authorized(),
                content_type="application/soap+xml",
                status=401,
            )

        soap_username, password_value, is_plaintext = creds

        if self.config.username and self.config.password:
            # Validate credentials against config
            if soap_username != self.config.username:
                logger.warning("Camera %s: %s rejected — username mismatch", self.config.name, action)
                return web.Response(
                    body=responses.fault_not_authorized(),
                    content_type="application/soap+xml",
                    status=401,
                )
            if is_plaintext:
                if password_value != self.config.password:
                    logger.warning("Camera %s: %s rejected — password mismatch", self.config.name, action)
                    return web.Response(
                        body=responses.fault_not_authorized(),
                        content_type="application/soap+xml",
                        status=401,
                    )
            else:
                # Validate digest
                if not _validate_digest(password_value, root, self.config.password):
                    logger.warning("Camera %s: %s rejected — digest auth failed", self.config.name, action)
                    return web.Response(
                        body=responses.fault_not_authorized(),
                        content_type="application/soap+xml",
                        status=401,
                    )
            # Use config credentials for Reolink API
            username, password = self.config.username, self.config.password
        elif is_plaintext:
            # No config credentials — pass through plaintext
            username, password = soap_username, password_value
        else:
            # Digest auth with no config credentials — can't extract password
            logger.error("Camera %s: digest auth received but no credentials in config", self.config.name)
            return web.Response(
                body=responses.fault_not_authorized(),
                content_type="application/soap+xml",
                status=401,
            )

        try:
            response_body = await self._dispatch(action, root, username, password)
        except Exception as e:
            logger.error("Camera %s: Error handling %s: %s", self.config.name, action, e)
            return web.Response(
                body=responses.fault_device_error(str(e)),
                content_type="application/soap+xml",
                status=500,
            )

        return web.Response(
            body=response_body,
            content_type="application/soap+xml",
        )

    async def _dispatch(self, action: str, root: etree._Element, username: str, password: str) -> bytes:
        """Route an ONVIF action to its handler."""
        body = root.find(f"{{{SOAP_NS}}}Body")

        if action == "GetProfiles":
            return responses.get_profiles()

        elif action == "GetVideoSources":
            return responses.get_video_sources()

        elif action == "GetConfigurationOptions":
            return responses.get_configuration_options()

        elif action == "GetServiceCapabilities":
            return responses.get_service_capabilities()

        elif action == "GetNodes":
            return responses.get_nodes()

        elif action == "GetPresets":
            presets = await self.api.get_presets(username, password)
            return responses.get_presets(presets)

        elif action == "GetStatus":
            pos = await self.api.get_position(username, password)
            zf = await self.api.get_zoom_focus(username, password)
            self.state.update_position(pos, zf)
            logger.info(
                "Camera %s: GetStatus pan=%d tilt=%d zoom=%d/%d status=%s",
                self.config.name, pos.pan, pos.tilt, zf.zoom_pos, zf.zoom_max,
                self.state.move_status.value,
            )
            return responses.get_status(
                pan=pos.pan,
                tilt=pos.tilt,
                zoom_pos=zf.zoom_pos,
                zoom_max=zf.zoom_max,
                move_status=self.state.move_status.value,
            )

        elif action == "ContinuousMove":
            self._cancel_action()
            await self._handle_continuous_move(body, username, password)
            return responses.simple_response("tptz", "ContinuousMove")

        elif action == "RelativeMove":
            await self._handle_relative_move(body, username, password)
            return responses.simple_response("tptz", "RelativeMove")

        elif action == "AbsoluteMove":
            self._cancel_action()
            await self._handle_absolute_move(body, username, password)
            return responses.simple_response("tptz", "AbsoluteMove")

        elif action == "Stop":
            self._cancel_action()
            await self.api.ptz_control(username, password, "Stop")
            self.state.move_status = self.state.move_status.IDLE
            return responses.simple_response("tptz", "Stop")

        elif action == "GotoPreset":
            self._cancel_action()
            await self._handle_goto_preset(body, username, password)
            return responses.simple_response("tptz", "GotoPreset")

        elif action == "SetPreset":
            preset_token = await self._handle_set_preset(body, username, password)
            return responses.set_preset_response(preset_token)

        elif action == "RemovePreset":
            action_el = body[0]
            token_el = action_el.find(f"{{{PTZ_NS}}}PresetToken")
            if token_el is not None and token_el.text:
                preset_id = int(token_el.text)
                await self.api.remove_preset(username, password, preset_id)
                logger.info("Camera %s: RemovePreset id=%d", self.config.name, preset_id)
            return responses.simple_response("tptz", "RemovePreset")

        elif action == "GetConfigurations":
            # Return same PTZ config as in profile
            return responses.get_profiles()  # Close enough for Frigate

        elif action == "GetConfiguration":
            return responses.get_profiles()

        else:
            logger.warning("Camera %s: Unsupported action: %s", self.config.name, action)
            return responses.fault_action_not_supported(action)

    async def _handle_continuous_move(self, body: etree._Element, username: str, password: str):
        """Handle ContinuousMove — translate to PtzCtrl."""
        action_el = body[0]
        velocity = action_el.find(f".//{{{SCHEMA_NS}}}PanTilt")
        zoom_el = action_el.find(f".//{{{SCHEMA_NS}}}Zoom")

        pan_vel, tilt_vel = (0.0, 0.0)
        zoom_vel = 0.0

        if velocity is not None:
            pan_vel, tilt_vel = _parse_vector(velocity)
        if zoom_el is not None:
            zoom_vel = float(zoom_el.get("x", "0"))

        op, speed = continuous_move_to_op(pan_vel, tilt_vel, zoom_vel)
        if op != "Stop":
            await self.api.ptz_control(username, password, op, speed)
            self.state.mark_moving()
        else:
            await self.api.ptz_control(username, password, "Stop")

    async def _handle_relative_move(self, body: etree._Element, username: str, password: str):
        """Handle RelativeMove — use Set3DPos if available, otherwise position-feedback."""
        action_el = body[0]
        translation = action_el.find(f".//{{{SCHEMA_NS}}}PanTilt")
        zoom_el = action_el.find(f".//{{{SCHEMA_NS}}}Zoom")

        pan, tilt = (0.0, 0.0)
        zoom = 0.0
        speed = 1.0

        if translation is not None:
            pan, tilt = _parse_vector(translation)
        if zoom_el is not None:
            zoom = float(zoom_el.get("x", "0"))

        # Get speed from Speed element if present
        speed_parent = action_el.find(f"{{{PTZ_NS}}}Speed")
        if speed_parent is not None:
            speed_pt = speed_parent.find(f"{{{SCHEMA_NS}}}PanTilt")
            if speed_pt is not None:
                speed = float(speed_pt.get("x", "1.0"))

            # Frigate seeds its RelativeMove request from the camera's position
            # at startup and, for cameras with autotracking zoom, never clears
            # Translation/Zoom -- so plain clicks carry a stale zoom position.
            # Its genuine drag-to-zoom always sets Speed/Zoom; trust only that.
            if zoom != 0.0 and speed_parent.find(f"{{{SCHEMA_NS}}}Zoom") is None:
                logger.debug(
                    "Camera %s: ignoring zoom=%.3f without a zoom speed", self.config.name, zoom
                )
                zoom = 0.0

        logger.info(
            "Camera %s: RelativeMove pan=%.3f tilt=%.3f zoom=%.3f speed=%.3f",
            self.config.name, pan, tilt, zoom, speed,
        )

        if self.api.supports_3d_pos:
            # Runs in the background so Frigate gets its response right away;
            # GetStatus reports MOVING until every step has finished.
            self._start_action(self._relative_move_3d(pan, tilt, zoom, speed, username, password))
            return

        self._start_action(self._relative_move_feedback(pan, tilt, zoom, username, password))

    async def _relative_move_feedback(
        self, pan: float, tilt: float, zoom: float, username: str, password: str
    ):
        """No Set3DPos: closed-loop ContinuousMove for pan/tilt, then the zoom step."""
        zf = await self.api.get_zoom_focus(username, password)
        start_step = zf.zoom_pos
        mag = self._zoom_curve(zf).magnification(start_step) if zf.zoom_max > zf.zoom_min else 1.0
        await self.api.relative_move_feedback(
            username=username, password=password,
            pan=pan, tilt=tilt,
            pan_units=self.config.fov_pan_units / mag,
            tilt_units=self.config.fov_tilt_units / mag,
            move_speed=self.config.move_speed,
            min_step=self.config.min_step_units,
        )
        target_step = self._zoom_target(zf, start_step, zoom)
        if target_step != start_step:
            logger.info(
                "Camera %s: zoom %d -> %d (requested %.3f)",
                self.config.name, start_step, target_step, zoom,
            )
            await self.api.set_zoom(username, password, target_step)
            await self._wait_until_settled(username, password)

    async def _relative_move_3d(
        self, pan: float, tilt: float, zoom: float, speed: float, username: str, password: str
    ):
        """Center on the requested point with Set3DPos, then set the exact zoom step.

        Set3DPos centers accurately, but the zoom the camera picks for a box is
        much weaker than the box size implies (a half-frame box gives ~1.3x on
        a lake_view-class camera), and shrunken boxes for left/up targets zoom
        in as a side effect. So the zoom step is always set explicitly after.
        """
        zf = await self.api.get_zoom_focus(username, password)
        start_step = zf.zoom_pos

        resolution = await self.api.get_stream_resolution(username, password)
        box = center_box(pan, tilt, resolution.width, resolution.height, speed)
        if box is not None:
            logger.info(
                "Camera %s: Set3DPos posX=%d posY=%d posW=%d posH=%d (stream %dx%d)",
                self.config.name, box.pos_x, box.pos_y,
                box.pos_width, box.pos_height, box.width, box.height,
            )
            await self.api.set_3d_pos(
                username=username, password=password,
                pos_x=box.pos_x, pos_y=box.pos_y,
                pos_width=box.pos_width, pos_height=box.pos_height,
                stream_width=box.width, stream_height=box.height,
                speed=box.speed,
            )
            zf = await self._wait_until_settled(username, password)

        target_step = self._zoom_target(zf, start_step, zoom)
        if zf.zoom_pos != target_step:
            logger.info(
                "Camera %s: zoom %d -> %d (requested %.3f)",
                self.config.name, zf.zoom_pos, target_step, zoom,
            )
            await self.api.set_zoom(username, password, target_step)
            await self._wait_until_settled(username, password)

    def _zoom_target(self, zf: ZoomFocus, start_step: int, zoom: float) -> int:
        """Zoom step for a RelativeMove zoom value, starting from start_step."""
        if abs(zoom) < 0.01 or zf.zoom_max <= zf.zoom_min:
            return start_step
        curve = self._zoom_curve(zf)
        return curve.step_for(target_magnification(curve.magnification(start_step), zoom))

    def _zoom_curve(self, zf: ZoomFocus) -> ZoomCurve:
        return ZoomCurve(
            zf.zoom_min, zf.zoom_max,
            points=self.config.zoom_magnification,
            max_magnification=self.config.max_zoom_magnification,
        )

    async def _wait_until_settled(
        self, username: str, password: str, timeout: float = 10.0
    ) -> ZoomFocus:
        """Poll until pan/tilt/zoom stop changing; returns the final zoom state."""
        deadline = time.monotonic() + timeout
        started = time.monotonic()
        last = None
        stable = 0
        zf = ZoomFocus()
        while time.monotonic() < deadline:
            await asyncio.sleep(0.3)
            pos = await self.api.get_position(username, password)
            zf = await self.api.get_zoom_focus(username, password)
            current = (pos.pan, pos.tilt, zf.zoom_pos)
            stable = stable + 1 if current == last else 0
            last = current
            # Give the camera time to start moving before trusting a still reading
            if stable >= 2 and time.monotonic() - started > 1.0:
                break
        return zf

    def _start_action(self, coro):
        self._cancel_action()
        self.state.begin_action()
        task = asyncio.create_task(coro)
        self._action_task = task
        task.add_done_callback(self._action_done)

    def _action_done(self, task: asyncio.Task):
        if self._action_task is task:
            self._action_task = None
            self.state.end_action()
        if not task.cancelled() and task.exception() is not None:
            logger.error("Camera %s: move failed: %s", self.config.name, task.exception())

    def _cancel_action(self):
        task, self._action_task = self._action_task, None
        if task is not None and not task.done():
            task.cancel()
        self.state.busy = False

    async def _handle_absolute_move(self, body: etree._Element, username: str, password: str):
        """Handle AbsoluteMove — translate zoom to StartZoomFocus."""
        action_el = body[0]
        zoom_el = action_el.find(f".//{{{SCHEMA_NS}}}Zoom")

        if zoom_el is not None:
            zoom_value = float(zoom_el.get("x", "0"))
            zf = await self.api.get_zoom_focus(username, password)
            zoom_pos = absolute_zoom_to_position(zoom_value, zf.zoom_min, zf.zoom_max)
            await self.api.set_zoom(username, password, zoom_pos)
            self.state.mark_moving()
        else:
            # Pan/tilt absolute not supported
            logger.warning("Camera %s: AbsoluteMove with pan/tilt not supported", self.config.name)

    async def _handle_goto_preset(self, body: etree._Element, username: str, password: str):
        """Handle GotoPreset — forward to PtzCtrl ToPos."""
        action_el = body[0]
        token_el = action_el.find(f"{{{PTZ_NS}}}PresetToken")
        if token_el is not None and token_el.text:
            preset_id = int(token_el.text)
            await self.api.goto_preset(username, password, preset_id)
            self.state.mark_moving()

    async def _handle_set_preset(self, body: etree._Element, username: str, password: str) -> str:
        """Handle SetPreset — save current position as a preset."""
        action_el = body[0]
        token_el = action_el.find(f"{{{PTZ_NS}}}PresetToken")
        name_el = action_el.find(f"{{{PTZ_NS}}}PresetName")

        name = name_el.text if name_el is not None and name_el.text else None

        if token_el is not None and token_el.text:
            # Update existing preset
            preset_id = int(token_el.text)
        else:
            # Create new preset — find lowest unused ID
            existing = await self.api.get_presets(username, password)
            used_ids = {int(p["token"]) for p in existing}
            preset_id = next(i for i in range(1, 65) if i not in used_ids)

        if name is None:
            name = f"Preset {preset_id}"

        await self.api.set_preset(username, password, preset_id, name)
        logger.info("Camera %s: SetPreset id=%d name='%s'", self.config.name, preset_id, name)
        return str(preset_id)
