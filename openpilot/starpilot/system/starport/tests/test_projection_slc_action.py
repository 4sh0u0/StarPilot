import json
import tempfile
from pathlib import Path

from openpilot.starpilot.system.starport.projection_slc_action import MAX_AGE_NS, SlcActionReceiver, SlcActionSender
from openpilot.starpilot.ui.onroad_state import SlcActionKind, SlcUiRequest


def test_request_round_trips_and_malformed_input_is_dropped():
  # AF_UNIX paths are short on macOS; pytest's tmp_path is not.
  with tempfile.TemporaryDirectory(dir='/tmp') as directory:
    path = Path(directory) / 's.sock'
    receiver, sender = SlcActionReceiver(path), SlcActionSender(path)
    try:
      request = SlcUiRequest(SlcActionKind.ADOPT, 'drive-1', 7, 9, 22.0)
      assert sender.send(request)
      sender.sock.sendto(b'not json', str(path))
      sender.sock.sendto(b'{"kind": "explode"}', str(path))
      assert receiver.drain() == [request]
      assert receiver.drain() == []
    finally:
      sender.close()
      receiver.close()


def test_experimental_request_round_trips_and_rejects_malformed_values():
  from openpilot.starpilot.ui.onroad_state import OnroadRequest
  now = 2 * MAX_AGE_NS
  with tempfile.TemporaryDirectory(dir='/tmp') as directory:
    path = Path(directory) / 's.sock'
    receiver, sender = SlcActionReceiver(path), SlcActionSender(path, clock=lambda: now)
    try:
      # The native token is not visible to the projection and is not sent.
      assert sender.send(OnroadRequest('set_experimental', True, 'projection-token'))
      assert not sender.send(OnroadRequest('set_experimental', None))
      assert not sender.send(OnroadRequest('open_settings', True))
      sender.sock.sendto(b'{"kind": "set_experimental", "value": "yes", "requested": 1}', str(path))
      sender.sock.sendto(b'{"kind": "set_experimental", "value": false}', str(path))
      sender.sock.sendto(b'{"kind": "set_experimental", "value": false, "requested": true}', str(path))
      sender.sock.sendto(b'[1]', str(path))
      assert receiver.drain(now) == [OnroadRequest('set_experimental', True)]
      sender.sock.sendto(json.dumps({'kind': 'set_experimental', 'value': False,
                                     'requested': now - MAX_AGE_NS - 1}).encode(), str(path))
      assert receiver.drain(now) == []
    finally:
      sender.close()
      receiver.close()


def _native_session():
  from unittest.mock import Mock
  from openpilot.starpilot.ui import runtime_app
  session = runtime_app.StarShellSession.__new__(runtime_app.StarShellSession)
  session._unavailable = Mock()
  session.slc_actions = Mock()
  return session


def test_native_poll_routes_speed_limit_requests_and_drops_retired_experimental_taps(monkeypatch):
  from types import SimpleNamespace as NS
  from openpilot.starpilot.ui import runtime_app
  from openpilot.starpilot.ui.onroad_state import OnroadRequest
  slc = SlcUiRequest(SlcActionKind.ACCEPT, 'drive-1', 7, 9, 22.0)
  session = _native_session()
  session._projection_slc = NS(drain=lambda _now: [OnroadRequest('set_experimental', True), slc])
  monkeypatch.setattr(runtime_app, 'ui_state', NS(started=True, replay_clock=None))
  session._poll_projection_slc(0)
  # The native End to End binding was retired upstream: only the speed-limit request is dispatched.
  session.slc_actions.dispatch.assert_called_once_with(slc)

  session.slc_actions.dispatch.reset_mock()
  monkeypatch.setattr(runtime_app, 'ui_state', NS(started=False, replay_clock=None))
  session._poll_projection_slc(0)
  session.slc_actions.dispatch.assert_not_called()


def test_projected_wheel_tap_hits_the_drawn_wheel_on_a_1280x720_head_unit():
  from dataclasses import replace
  from openpilot.starpilot.system.starport.projection_geometry import projection_geometry
  from openpilot.starpilot.system.starport.projection_layout import default_layout_for_viewport, projection_customization
  from openpilot.starpilot.ui.onroad_customization import default_document, offset, widget_size
  from openpilot.starpilot.ui.onroad_state import OnroadInput, OnroadRequest, OnroadState, SpeedLimitObservation
  geometry = projection_geometry(1280, 720)
  width = geometry.logical_width
  assert width == 1920
  customization = projection_customization(default_layout_for_viewport((width, geometry.logical_height)), default_document())
  state = replace(OnroadState(True, True, 15, 80, SpeedLimitObservation()), customization=customization,
                  experimental_available=True, viewport_width=width)
  # Where SteeringWheelWidget.render draws it on a canvas `width` wide.
  dx, dy = offset(customization, 'large', 'steering_wheel')
  size, _ = widget_size(customization, 'large', 'steering_wheel')
  x, y = width - 146 - 96 + dx + size / 2, 45 + dy + size / 2
  emitted = []
  gesture = OnroadInput(emitted.append)
  gesture.press(x, y, state)
  assert gesture.claimed
  gesture.release(x, y, state)
  assert emitted == [OnroadRequest('set_experimental', True, '')]
  # The comma's default width put the target off the drawn wheel.
  gesture.press(x, y, replace(state, viewport_width=2160.0))
  assert not gesture.claimed


def test_projected_taps_tolerate_touchscreen_drift():
  from dataclasses import replace
  from openpilot.starpilot.system.starport.projection_geometry import projection_geometry
  from openpilot.starpilot.system.starport.projection_layout import default_layout_for_viewport, projection_customization
  from openpilot.starpilot.ui.onroad_customization import default_document, offset, widget_size
  from openpilot.starpilot.ui.onroad_state import OnroadInput, OnroadRequest, OnroadState, SpeedLimitObservation
  geometry = projection_geometry(1280, 720)
  width = geometry.logical_width
  customization = projection_customization(default_layout_for_viewport((width, geometry.logical_height)), default_document())
  state = replace(OnroadState(True, True, 15, 80, SpeedLimitObservation()), customization=customization,
                  experimental_available=True, viewport_width=width)
  dx, dy = offset(customization, 'large', 'steering_wheel')
  size, _ = widget_size(customization, 'large', 'steering_wheel')
  x, y = width - 146 - 96 + dx + size / 2, 45 + dy + size / 2
  emitted = []
  gesture = OnroadInput(emitted.append, slop=30)
  gesture.press(x, y, state)
  gesture.move(x + 12, y - 9, state)
  gesture.release(x + 15, y - 12, state)
  assert emitted == [OnroadRequest('set_experimental', True, '')]
  gesture.press(x, y, state)
  gesture.release(x + 40, y, state)
  assert len(emitted) == 1
