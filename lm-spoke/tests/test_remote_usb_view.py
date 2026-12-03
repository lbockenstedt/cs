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


def test_remote_usb_missing_delivery_status_is_not_reported_as_success():
    """Require both known host outcomes before showing an acknowledged toast."""
    assert "delivery.length !== 2" in _VIEW
    assert "knownDeliveryStatuses.has(item.status)" in _VIEW
    assert "delivery status is incomplete; verify both hosts." in _VIEW
    delivery = _VIEW.split("const failed = delivery.some", 1)[1]
    assert delivery.index("if (failed)") < delivery.index("if (incomplete)")


def test_remote_usb_missing_runtime_status_is_not_reported_as_waiting():
    """Distinguish unavailable or unreported agents from a waiting state."""
    assert "remote.runtime_status || 'not reported'" in _VIEW
    assert ": 'unavailable'" in _VIEW


def test_remote_usb_runtime_messages_have_diagnostic_rows():
    """Source contains labeled diagnostic rows from runtime_message fields."""
    assert "runtime_message" in _VIEW
    assert "Exporter:" in _VIEW
    assert "Importer:" in _VIEW
    assert "mt-1 text-slate-600" in _VIEW
    assert "csEscape(exporterMsg)" in _VIEW
    assert "csEscape(importerMsg)" in _VIEW
