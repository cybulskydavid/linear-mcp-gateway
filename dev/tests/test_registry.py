"""The release workflow's registry script tells a missing tag from a lookup that failed."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import socket
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import ClassVar
from urllib.parse import parse_qs, urlsplit

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / ".github/scripts/registry.py"
IMAGE = "application/vnd.oci.image.manifest.v1+json"
DOCKER_IMAGE = "application/vnd.docker.distribution.manifest.v2+json"
INDEX = "application/vnd.oci.image.index.v1+json"


def _of(media_type: str, rest: bytes) -> bytes:
    return b'{"schemaVersion":2,"mediaType":"' + media_type.encode() + b'",' + rest + b"}"


MANIFEST = _of(IMAGE, b'"config":{},"layers":[]')
OTHER = _of(IMAGE, b'"config":{},"layers":[],"annotations":{"other":"image"}')
TOKEN = "granted"


def _digest(body: bytes) -> str:
    return f"sha256:{hashlib.sha256(body).hexdigest()}"


@dataclass
class Fake:
    """What the fake registry holds, how it answers, and what it was asked."""

    port: int = 0
    manifests: dict[str, bytes] = field(default_factory=dict)
    tags: dict[str, str] = field(default_factory=dict)
    status: int | None = None
    challenge: bool = False
    token_status: int = HTTPStatus.OK
    misdirect: bool = False
    rewrite: bool = False
    truncate: bool = False
    realm: str = ""
    redirect: str = ""
    scopes: list[str] = field(default_factory=list)
    sign_ins: list[str] = field(default_factory=list)
    puts: list[tuple[str, str]] = field(default_factory=list)
    log: list[str] = field(default_factory=list)

    def hold(self, body: bytes, *tags: str) -> str:
        digest = _digest(body)
        self.manifests[digest] = body
        for tag in tags:
            self.tags[tag] = digest
        return digest


class FakeRegistry(BaseHTTPRequestHandler):
    """Answers as a registry would, from the state a test gives it."""

    fake: ClassVar[Fake]

    def log_message(self, format: str, *args: object) -> None:
        self.fake.log.append(format % args)

    def do_HEAD(self) -> None:
        self._manifest(send_body=False)

    def do_GET(self) -> None:
        if self.path.startswith("/token"):
            self._token()
        else:
            self._manifest(send_body=True)

    def do_PUT(self) -> None:
        if not self._allowed():
            return
        body = self.rfile.read(int(self.headers["Content-Length"]))
        reference = self.path.rsplit("/", 1)[1]
        self.fake.puts.append((reference, self.headers.get("Content-Type", "")))
        self.fake.hold(OTHER if self.fake.rewrite else body, reference)
        self._answer(HTTPStatus.CREATED, {"Docker-Content-Digest": _digest(body)})

    def _allowed(self) -> bool:
        if self.fake.status is not None:
            self._answer(self.fake.status)
            return False
        if not self.fake.challenge or self.headers.get("Authorization") == f"Bearer {TOKEN}":
            return True
        realm = self.fake.realm or f"http://127.0.0.1:{self.fake.port}/token"
        challenge = f'Bearer realm="{realm}",service="fake",scope="repository:o/i:pull"'
        self._answer(HTTPStatus.UNAUTHORIZED, {"WWW-Authenticate": challenge})
        return False

    def _manifest(self, *, send_body: bool) -> None:
        if not self._allowed():
            return
        if self.fake.redirect:
            self._answer(
                HTTPStatus.TEMPORARY_REDIRECT, {"Location": self.fake.redirect + self.path}
            )
            return
        reference = self.path.rsplit("/", 1)[1]
        digest = reference if reference.startswith("sha256:") else self.fake.tags.get(reference)
        if digest is None or digest not in self.fake.manifests:
            self._answer(HTTPStatus.NOT_FOUND)
            return
        body = OTHER if self.fake.misdirect else self.fake.manifests[digest]
        headers = {"Content-Type": json.loads(body)["mediaType"], "Docker-Content-Digest": digest}
        length = len(body) + 1 if self.fake.truncate else len(body)
        self._answer(HTTPStatus.OK, headers, body if send_body else b"", length)

    def _token(self) -> None:
        self.fake.scopes.extend(parse_qs(urlsplit(self.path).query).get("scope", []))
        self.fake.sign_ins.append(self.headers.get("Authorization", ""))
        if self.fake.token_status != HTTPStatus.OK:
            self._answer(self.fake.token_status)
            return
        body = json.dumps({"token": TOKEN}).encode()
        self._answer(HTTPStatus.OK, {"Content-Type": "application/json"}, body, len(body))

    def _answer(
        self,
        status: int,
        headers: dict[str, str] | None = None,
        body: bytes = b"",
        length: int = 0,
    ) -> None:
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(length))
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def _serving() -> Iterator[Fake]:
    state = Fake()

    class Handler(FakeRegistry):
        fake = state

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def fake() -> Iterator[Fake]:
    """Serves a fake registry on the loopback address for one test."""
    with _serving() as state:
        yield state


@pytest.fixture
def elsewhere() -> Iterator[Fake]:
    """Serves a second fake registry, on another origin than the first."""
    with _serving() as state:
        yield state


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Loads the script as the workflow runs it."""
    spec = importlib.util.spec_from_file_location("release_registry", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Its dataclass resolves its annotations through the module's entry in `sys.modules`.
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def _image(fake: Fake) -> str:
    return f"127.0.0.1:{fake.port}/o/i"


def test_digest_names_the_manifest_under_a_tag(registry: ModuleType, fake: Fake) -> None:
    """Asks for a tag the registry holds and gets its manifest's digest."""
    digest = fake.hold(MANIFEST, "1.0.0")

    assert registry.digest(_image(fake), "1.0.0") == digest


def test_a_tag_the_registry_does_not_hold_has_no_digest(registry: ModuleType, fake: Fake) -> None:
    """Asks for a tag the registry answers 404 for and gets None."""
    fake.hold(MANIFEST, "candidate")

    assert registry.digest(_image(fake), "1.0.0") is None


@pytest.mark.parametrize(
    "status",
    [
        HTTPStatus.UNAUTHORIZED,
        HTTPStatus.FORBIDDEN,
        HTTPStatus.TOO_MANY_REQUESTS,
        HTTPStatus.INTERNAL_SERVER_ERROR,
    ],
)
def test_a_refused_lookup_is_not_taken_for_a_missing_tag(
    registry: ModuleType, fake: Fake, status: HTTPStatus
) -> None:
    """Has the registry answer the lookup with an error and checks the script fails."""
    fake.status = status

    with pytest.raises(registry.RegistryError):
        registry.digest(_image(fake), "1.0.0")


def test_a_registry_out_of_reach_is_not_taken_for_a_missing_tag(registry: ModuleType) -> None:
    """Looks a tag up on a port nothing listens on and checks the script fails."""
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        port = unused.getsockname()[1]

        with pytest.raises(registry.RegistryError):
            registry.digest(f"127.0.0.1:{port}/o/i", "1.0.0")


def test_the_lookup_signs_in_when_the_registry_asks(
    registry: ModuleType, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Has the registry ask for a token and checks it is fetched with the credentials given."""
    monkeypatch.setenv("REGISTRY_USER", "actor")
    monkeypatch.setenv("REGISTRY_PASSWORD", "secret")
    fake.challenge = True
    digest = fake.hold(MANIFEST, "1.0.0")

    assert registry.digest(_image(fake), "1.0.0") == digest
    assert fake.sign_ins == [f"Basic {base64.b64encode(b'actor:secret').decode()}"]
    assert fake.scopes == ["repository:o/i:pull"]


def test_a_refused_token_fails_the_lookup(registry: ModuleType, fake: Fake) -> None:
    """Has the registry refuse the token and checks the lookup fails instead of finding nothing."""
    fake.challenge = True
    fake.token_status = HTTPStatus.FORBIDDEN

    with pytest.raises(registry.RegistryError):
        registry.digest(_image(fake), "1.0.0")


def test_the_command_prints_nothing_for_a_missing_tag_and_fails_on_an_error(
    registry: ModuleType, fake: Fake, capsys: pytest.CaptureFixture[str]
) -> None:
    """Runs the digest command for a missing tag, then against a failing registry."""
    assert registry.main(["digest", _image(fake), "1.0.0"]) == 0
    assert capsys.readouterr().out == "\n"

    fake.status = HTTPStatus.INTERNAL_SERVER_ERROR
    assert registry.main(["digest", _image(fake), "1.0.0"]) == 1
    printed = capsys.readouterr()
    assert printed.out == ""
    assert printed.err.startswith("::error::")


@pytest.mark.parametrize("media_type", [IMAGE, DOCKER_IMAGE])
def test_promote_gives_the_attested_manifest_the_tag_byte_for_byte(
    registry: ModuleType, fake: Fake, media_type: str
) -> None:
    """Promotes an image's digest, OCI's or Docker's, to a version.

    Checks the registry holds the same bytes under the version, of the same type.
    """
    fake.challenge = True
    digest = fake.hold(_of(media_type, b'"config":{},"layers":[]'), "candidate")

    registry.promote(_image(fake), digest, "1.0.0")

    assert fake.tags["1.0.0"] == digest
    assert fake.puts == [("1.0.0", media_type)]
    assert fake.scopes == ["repository:o/i:pull,push"]


def test_promote_refuses_an_index(registry: ModuleType, fake: Fake) -> None:
    """Promotes the digest of an index, as BuildKit makes to carry its provenance by default.

    Checks it is refused, naming the type, and that the version gets no tag.
    """
    digest = fake.hold(_of(INDEX, b'"manifests":[]'), "candidate")

    with pytest.raises(registry.RegistryError, match=r"index\.v1\+json, not one image's manifest"):
        registry.promote(_image(fake), digest, "1.0.0")

    assert fake.puts == []
    assert "1.0.0" not in fake.tags


def test_promote_leaves_a_tag_that_already_names_the_image(
    registry: ModuleType, fake: Fake
) -> None:
    """Promotes a digest its version already names and checks nothing is written."""
    digest = fake.hold(MANIFEST, "candidate", "1.0.0")

    registry.promote(_image(fake), digest, "1.0.0")

    assert fake.puts == []


def test_promote_refuses_a_tag_that_names_another_image(registry: ModuleType, fake: Fake) -> None:
    """Promotes a digest to a version that names another image and checks it is refused."""
    digest = fake.hold(MANIFEST, "candidate")
    fake.hold(OTHER, "1.0.0")

    with pytest.raises(registry.RegistryError):
        registry.promote(_image(fake), digest, "1.0.0")
    assert fake.puts == []


def test_promote_refuses_a_manifest_that_is_not_the_attested_one(
    registry: ModuleType, fake: Fake
) -> None:
    """Has the registry send other bytes for the digest and checks nothing is tagged."""
    digest = fake.hold(MANIFEST, "candidate")
    fake.misdirect = True

    with pytest.raises(registry.RegistryError):
        registry.promote(_image(fake), digest, "1.0.0")
    assert fake.puts == []


def test_promote_fails_when_the_tag_reads_back_as_another_image(
    registry: ModuleType, fake: Fake
) -> None:
    """Has the registry store other bytes under the tag and checks the promotion fails."""
    digest = fake.hold(MANIFEST, "candidate")
    fake.rewrite = True

    with pytest.raises(registry.RegistryError):
        registry.promote(_image(fake), digest, "1.0.0")


def test_promote_fails_when_the_manifest_arrives_cut_short(
    registry: ModuleType, fake: Fake
) -> None:
    """Has the registry close the connection before the whole manifest is sent, and checks the
    promotion fails as the registry's failure and tags nothing."""
    digest = fake.hold(MANIFEST, "candidate")
    fake.truncate = True

    with pytest.raises(registry.RegistryError):
        registry.promote(_image(fake), digest, "1.0.0")
    assert fake.puts == []


def test_a_redirect_is_not_followed_with_the_credentials(
    registry: ModuleType, fake: Fake, elsewhere: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Has the registry, once signed in to, redirect the lookup to another origin.

    Checks the lookup fails, and the other origin is asked nothing.
    """
    monkeypatch.setenv("REGISTRY_USER", "actor")
    monkeypatch.setenv("REGISTRY_PASSWORD", "secret")
    fake.challenge = True
    fake.redirect = f"http://127.0.0.1:{elsewhere.port}"
    fake.hold(MANIFEST, "1.0.0")

    with pytest.raises(registry.RegistryError):
        registry.digest(_image(fake), "1.0.0")
    assert elsewhere.log == []


def test_a_sign_in_at_another_origin_is_refused(
    registry: ModuleType, fake: Fake, elsewhere: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Has the registry name a token endpoint on another origin.

    Checks the lookup fails, and the credentials are not sent there.
    """
    monkeypatch.setenv("REGISTRY_USER", "actor")
    monkeypatch.setenv("REGISTRY_PASSWORD", "secret")
    fake.challenge = True
    fake.realm = f"http://127.0.0.1:{elsewhere.port}/token"
    fake.hold(MANIFEST, "1.0.0")

    with pytest.raises(registry.RegistryError):
        registry.digest(_image(fake), "1.0.0")
    assert elsewhere.log == []
