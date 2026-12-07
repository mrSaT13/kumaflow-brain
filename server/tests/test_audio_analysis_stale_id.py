from app.services import audio_analysis as aa


class _JsonErrorStream:
    headers = {"content-type": "application/json"}

    def __init__(self, params):
        self.params = params

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def raise_for_status(self):
        return None

    def read(self):
        return b""

    def json(self):
        return {
            "subsonic-response": {
                "status": "failed",
                "error": {"code": 70, "message": "data not found"},
            }
        }


class _AudioStream:
    headers = {"content-type": "audio/mpeg"}

    def __init__(self, params):
        self.params = params

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def raise_for_status(self):
        return None

    def iter_bytes(self, chunk_size):
        yield b"audio-placeholder"


class _JsonResponse:
    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload


def test_stale_external_id_is_resolved_and_retried(monkeypatch):
    cfg = {
        "url": "http://music.invalid",
        "user": "user",
        "password": "pw",
        "token": "api-key-placeholder",
    }
    calls = []

    def fake_stream(method, url, params, timeout):
        track_id = params.get("id")
        calls.append(track_id)
        if track_id == "old-id":
            return _JsonErrorStream(params)
        return _AudioStream(params)

    def fake_get(url, params, timeout):
        if url.endswith("/rest/getSong.view"):
            return _JsonResponse({
                "subsonic-response": {
                    "status": "failed",
                    "error": {"code": 70},
                }
            })
        if url.endswith("/rest/search3.view"):
            return _JsonResponse({
                "subsonic-response": {
                    "searchResult2": {
                        "song": [{
                            "id": "new-id",
                            "title": "WOLFGANG",
                            "artist": "Stray Kids",
                            "album": "NOEASY",
                            "duration": 191,
                        }]
                    }
                }
            })
        raise AssertionError("unexpected url")

    resolved = []

    monkeypatch.setattr(aa.httpx, "stream", fake_stream)
    monkeypatch.setattr(aa.httpx, "get", fake_get)

    path = aa.download_from_navidrome(
        "old-id",
        cfg,
        title="WOLFGANG",
        artist="Stray Kids",
        album="NOEASY",
        duration_sec=191,
        on_id_resolved=lambda old, new: resolved.append((old, new)),
    )

    assert calls == ["old-id", "new-id"]
    assert resolved == [("old-id", "new-id")]
    assert path.read_bytes() == b"audio-placeholder"
    path.unlink(missing_ok=True)


def test_stale_id_without_metadata_still_raises(monkeypatch):
    cfg = {"url": "http://music.invalid", "user": "user", "password": "pw", "token": "api-key-placeholder"}
    monkeypatch.setattr(aa.httpx, "stream", lambda method, url, params, timeout: _JsonErrorStream(params))
    try:
        aa.download_from_navidrome("old-id", cfg)
    except RuntimeError as exc:
        assert "subsonic_error_code=70" in str(exc)
    else:
        raise AssertionError("expected RuntimeError")
