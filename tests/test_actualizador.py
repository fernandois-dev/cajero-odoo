import hashlib

import pytest

import actualizador as act


def release(tag="v0.2.0", assets=None, **kw):
    data = {"tag_name": tag, "body": "- Nuevo botón", "html_url": "https://x/rel",
            "assets": assets if assets is not None else [{
                "name": f"CajaOdoo-Setup-{tag.lstrip('v')}.exe",
                "browser_download_url": "https://x/setup.exe", "size": 4,
                "digest": "sha256:" + hashlib.sha256(b"data").hexdigest()}]}
    data.update(kw)
    return data


@pytest.mark.parametrize("new,cur,expected", [
    ("0.2.0", "0.1.0", True), ("0.1.10", "0.1.9", True), ("1.0", "0.9.9", True),
    ("0.1.0", "0.1.0", False), ("0.1.0", "0.2.0", False), ("v0.1.1", "0.1.0", True),
])
def test_version_compare(new, cur, expected):
    assert act.es_mas_nueva(new, cur) is expected


def test_release_newer_with_installer():
    a = act.interpretar_release(release(), "0.1.0")
    assert a.version == "0.2.0" and a.url == "https://x/setup.exe" and a.sha256
    assert a.nombre == "CajaOdoo-Setup-0.2.0.exe"


def test_release_ignored_when_same_or_without_installer_or_prerelease():
    assert act.interpretar_release(release("v0.1.0"), "0.1.0") is None
    assert act.interpretar_release(release(assets=[{"name": "otro.zip"}]), "0.1.0") is None
    assert act.interpretar_release(release(prerelease=True), "0.1.0") is None


class FakeResp:
    def __init__(self, data, status=200):
        self.data, self.status_code = data, status
        self.headers = {"Content-Length": str(len(data))}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("http")

    def iter_content(self, chunk_size):
        yield self.data[:2]
        yield self.data[2:]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_download_verifies_hash(tmp_path, monkeypatch):
    monkeypatch.setattr(act.requests, "get", lambda *a, **k: FakeResp(b"data"))
    seen = []
    path = act.descargar(act.interpretar_release(release(), "0.1.0"), tmp_path, lambda d, t: seen.append((d, t)))
    assert path.read_bytes() == b"data" and seen[-1] == (4, 4)


def test_download_rejects_bad_hash(tmp_path, monkeypatch):
    monkeypatch.setattr(act.requests, "get", lambda *a, **k: FakeResp(b"evil"))
    with pytest.raises(RuntimeError, match="SHA-256"):
        act.descargar(act.interpretar_release(release(), "0.1.0"), tmp_path)
    assert not list(tmp_path.iterdir())


def test_installer_args_are_silent(tmp_path):
    args = act.argumentos_instalador(tmp_path / "CajaOdoo-Setup-0.2.0.exe")
    assert "/VERYSILENT" in args and "/SUPPRESSMSGBOXES" in args


def test_not_available_from_source():
    assert act.disponible() is False
