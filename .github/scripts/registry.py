"""Read and copy an image's manifests in an OCI registry, for the release workflow.

    registry.py digest IMAGE TAG
        Prints the digest of the manifest the registry holds under TAG, or nothing when the
        registry answers that it holds none. Any other answer fails: a lookup the registry
        refuses, or one that does not reach it, is never taken for a missing tag.

    registry.py promote IMAGE DIGEST TAG
        Puts the manifest stored under DIGEST under TAG as well, byte for byte, so that TAG names
        the very image that was attested, and reads TAG back to check it. Refuses when TAG already
        names another manifest, and a manifest that is not one image's: GHCR links a package to
        its repository by the image's labels, and an index, such as the one BuildKit makes to
        carry its own provenance beside the image, has none.

IMAGE is `host/name`, such as `ghcr.io/owner/image`. The registry is reached over HTTPS, or over
plain HTTP on the loopback address, as Docker does. When the registry asks for a token, the script
signs in with REGISTRY_USER and REGISTRY_PASSWORD if they are set, and anonymously otherwise.
Credentials go to the registry's own origin only: a token endpoint elsewhere is refused, and no
redirect is followed, since it would carry the request's credentials with it.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from email.message import Message
from http import HTTPStatus

MANIFEST_TYPES = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
IMAGE_MANIFESTS = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
LOOPBACK = ("localhost", "127.0.0.1")
TIMEOUT_SECONDS = 30
USAGE = "usage: registry.py digest IMAGE TAG | registry.py promote IMAGE DIGEST TAG"


class RegistryError(Exception):
    """The registry did not answer as the release needs; the message says what it answered."""


@dataclass(frozen=True)
class Answer:
    status: int
    headers: Message
    body: bytes


class Registry:
    """Speaks to one image's manifests, signing in once when the registry asks."""

    def __init__(self, image: str, *, push: bool) -> None:
        host, _, name = image.partition("/")
        if not host or not name:
            raise RegistryError(f"{image} is not an image of the form host/name")
        scheme = "http" if host.split(":")[0] in LOOPBACK else "https"
        self._image = image
        self._origin = f"{scheme}://{host}"
        self._manifests = f"{self._origin}/v2/{name}/manifests/"
        self._scope = f"repository:{name}:{'pull,push' if push else 'pull'}"
        self._token: str | None = None

    def manifest(
        self, method: str, reference: str, body: bytes | None = None, content_type: str = ""
    ) -> Answer:
        answer = self._send(method, reference, body, content_type)
        if answer.status == HTTPStatus.UNAUTHORIZED and self._token is None:
            self._token = self._sign_in(answer.headers.get("WWW-Authenticate", ""))
            answer = self._send(method, reference, body, content_type)
        return answer

    def _send(self, method: str, reference: str, body: bytes | None, content_type: str) -> Answer:
        headers = {"Accept": MANIFEST_TYPES}
        if content_type:
            headers["Content-Type"] = content_type
        if self._token is not None:
            headers["Authorization"] = f"Bearer {self._token}"
        url = self._manifests + urllib.parse.quote(reference, safe=":")
        return _call(urllib.request.Request(url, data=body, headers=headers, method=method))

    def _sign_in(self, challenge: str) -> str:
        scheme, _, parameters = challenge.partition(" ")
        fields = dict(re.findall(r'(\w+)="([^"]*)"', parameters))
        if scheme.lower() != "bearer" or "realm" not in fields:
            raise RegistryError(f"{self._image}: the registry asked for a sign-in it does not name")
        realm = urllib.parse.urlsplit(fields["realm"])
        if f"{realm.scheme}://{realm.netloc}" != self._origin:
            raise RegistryError(f"{self._image}: the registry sends its sign-in to another origin")
        query = {"scope": self._scope}
        if "service" in fields:
            query["service"] = fields["service"]
        request = urllib.request.Request(f"{fields['realm']}?{urllib.parse.urlencode(query)}")
        user, password = os.environ.get("REGISTRY_USER"), os.environ.get("REGISTRY_PASSWORD")
        if user and password:
            pair = base64.b64encode(f"{user}:{password}".encode()).decode()
            request.add_header("Authorization", f"Basic {pair}")
        answer = _call(request)
        if answer.status != HTTPStatus.OK:
            raise RegistryError(f"{self._image}: the registry refused a token ({answer.status})")
        try:
            granted = json.loads(answer.body)
            token = granted.get("token") or granted.get("access_token")
        except (ValueError, AttributeError) as error:
            raise RegistryError(f"{self._image}: the registry's token is unreadable") from error
        if not isinstance(token, str) or not token:
            raise RegistryError(f"{self._image}: the registry granted no token")
        return token


class _Unredirected(urllib.request.HTTPRedirectHandler):
    """Answers a redirect as the error it is here, instead of following it."""

    def redirect_request(self, *_: object, **__: object) -> None:
        return None


_OPENER = urllib.request.build_opener(_Unredirected)


def _call(request: urllib.request.Request) -> Answer:
    try:
        return _answer(request)
    except (OSError, http.client.HTTPException) as error:
        raise RegistryError(f"{request.full_url} did not answer in full: {error!r}") from error


def _answer(request: urllib.request.Request) -> Answer:
    try:
        with _OPENER.open(request, timeout=TIMEOUT_SECONDS) as response:
            return Answer(response.status, response.headers, response.read())
    except urllib.error.HTTPError as error:
        with error:
            return Answer(error.code, error.headers, error.read())


def _digest_of(answer: Answer, image: str, reference: str) -> str:
    digest = answer.headers.get("Docker-Content-Digest", "")
    if not digest.startswith("sha256:"):
        raise RegistryError(f"{image}:{reference}: the registry gave no digest")
    return digest


def digest(image: str, tag: str) -> str | None:
    """The digest the registry holds under the tag, or None when it answers that it holds none."""
    answer = Registry(image, push=False).manifest("HEAD", tag)
    if answer.status == HTTPStatus.NOT_FOUND:
        return None
    if answer.status != HTTPStatus.OK:
        raise RegistryError(f"{image}:{tag}: the registry answered {answer.status}")
    return _digest_of(answer, image, tag)


def promote(image: str, attested: str, tag: str) -> None:
    """Gives the manifest stored under the attested digest the tag, unless it names another."""
    registry = Registry(image, push=True)
    current = registry.manifest("HEAD", tag)
    if current.status == HTTPStatus.OK:
        if _digest_of(current, image, tag) == attested:
            return
        raise RegistryError(f"{image}:{tag} already names another image")
    if current.status != HTTPStatus.NOT_FOUND:
        raise RegistryError(f"{image}:{tag}: the registry answered {current.status}")
    source = registry.manifest("GET", attested)
    if source.status != HTTPStatus.OK:
        raise RegistryError(f"{image}@{attested}: the registry answered {source.status}")
    if f"sha256:{hashlib.sha256(source.body).hexdigest()}" != attested:
        raise RegistryError(f"{image}@{attested}: the registry sent a manifest of another digest")
    content_type = source.headers.get("Content-Type", "")
    if content_type not in IMAGE_MANIFESTS:
        raise RegistryError(
            f"{image}@{attested} is {content_type or 'of no type'}, not one image's manifest,"
            " whose labels link the package to its repository"
        )
    put = registry.manifest("PUT", tag, source.body, content_type)
    if put.status != HTTPStatus.CREATED:
        raise RegistryError(f"{image}:{tag}: the registry answered {put.status} to the tag")
    written = registry.manifest("HEAD", tag)
    if written.status != HTTPStatus.OK or _digest_of(written, image, tag) != attested:
        raise RegistryError(f"{image}:{tag} does not name {attested} after it was tagged")


def main(argv: list[str]) -> int:
    try:
        match argv:
            case ["digest", image, tag]:
                print(digest(image, tag) or "")
            case ["promote", image, source, tag]:
                promote(image, source, tag)
                print(f"{image}:{tag} names {source}")
            case _:
                print(USAGE, file=sys.stderr)
                return 2
    except RegistryError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
