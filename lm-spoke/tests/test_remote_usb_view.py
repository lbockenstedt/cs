"""Source checks for Remote USB controls in the Client-Sim WebUI copy."""

from pathlib import Path


_VIEW = (Path(__file__).resolve().parents[1] / "static" / "sim-views.js").read_text()


def test_remote_usb_form_stays_guarded_and_outside_telemetry_refresh():
    """Keep the pairing form safe from stale navigation and telemetry rerenders."""
    no_refresh = _VIEW.split("const CS_NO_REFRESH = new Set([", 1)[1].split("]);", 1)[0]
    assert "'VM Server::Remote USB'" in no_refresh
    assert "currentSubChild === 'Remote USB'" in _VIEW
    assert "data-remote-usb-action=\"pair\"" in _VIEW
    assert "data-remote-usb-action=\"unpair\"" in _VIEW


def test_remote_usb_rollback_errors_render_the_structured_status():
    """Show structured transaction outcomes as readable operator feedback."""
    assert "function csRemoteUsbErrorMessage(detail, fallback)" in _VIEW
    assert "detail.compensation || {}" in _VIEW
    assert "csRemoteUsbErrorMessage(data && data.detail, fallback)" in _VIEW
