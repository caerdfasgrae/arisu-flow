"""Tests for Arisu 2.0 Phase 2.4: Dynamic Guidance Annotation Overlay & Broker Event."""

from __future__ import annotations

import os

from PySide6.QtWidgets import QApplication

from arisu_cua.hud.annotation_overlay import ArisuAnnotationOverlay
from arisu_cua.hud.broker import get_hud_client


def _ensure_qapp() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app  # type: ignore[return-value]


def test_annotation_overlay_geometry_and_clear() -> None:
    _ensure_qapp()
    overlay = ArisuAnnotationOverlay()
    overlay.show_annotation(
        (200, 150, 360, 200),
        label="Click Save",
        accent="#63B3FF",
        ttl_ms=900,
        show_window=False,
    )
    assert overlay._label == "Click Save"
    assert overlay.width() >= 132
    assert overlay.height() >= 60
    assert overlay._fade_timer.isActive() is True

    overlay.clear_annotation()
    assert overlay._fade_timer.isActive() is False
    assert overlay._expires_at == 0.0
    overlay.close()


def test_hud_client_send_annotation_formats_payload(monkeypatch) -> None:
    sent: list[tuple[str, dict]] = []
    client = get_hud_client()
    monkeypatch.setattr(
        client,
        "send_event",
        lambda ev, **kw: (sent.append((ev, kw)) or {"ok": True}),
    )

    res = client.send_annotation((10, 20, 110, 60), label="Target Button", ttl_ms=800)
    assert res["ok"] is True
    assert len(sent) == 1
    ev_type, payload = sent[0]
    assert ev_type == "annotate"
    assert payload["bbox_px"] == [10, 20, 110, 60]
    assert payload["label"] == "Target Button"
    assert payload["ttl_ms"] == 800
