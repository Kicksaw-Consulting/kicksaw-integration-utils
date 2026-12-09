import json
import time

import pytest

from authlib.jose import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from simple_salesforce.exceptions import SalesforceAuthenticationFailed

from kicksaw_integration_utils import salesforce_client
from kicksaw_integration_utils.salesforce_client import SfClient


@pytest.fixture(scope="module")
def key_pair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()
    return private_pem, public_pem


class FakeResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body
        self.text = json.dumps(body)

    def json(self):
        return self._body


def test_jwt_login_posts_signed_assertion(monkeypatch, key_pair):
    private_pem, public_pem = key_pair
    calls = {}

    def fake_post(url, data, timeout):
        calls["url"] = url
        calls["data"] = data
        return FakeResponse(
            200, {"access_token": "TOKEN", "instance_url": "https://x.my.salesforce.com"}
        )

    monkeypatch.setattr(salesforce_client.requests, "post", fake_post)

    token, instance_url = SfClient.jwt_login("user@example.com", "CK", private_pem, "test")

    assert (token, instance_url) == ("TOKEN", "https://x.my.salesforce.com")
    assert calls["url"] == "https://test.salesforce.com/services/oauth2/token"
    assert calls["data"]["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
    claims = jwt.decode(calls["data"]["assertion"], public_pem)
    assert claims["iss"] == "CK"
    assert claims["sub"] == "user@example.com"
    assert claims["aud"] == "https://test.salesforce.com"
    assert isinstance(claims["exp"], int) and claims["exp"] > time.time()


def test_jwt_login_production_audience(monkeypatch, key_pair):
    private_pem, public_pem = key_pair
    calls = {}

    def fake_post(url, data, timeout):
        calls["url"] = url
        calls["data"] = data
        return FakeResponse(200, {"access_token": "T", "instance_url": "https://p"})

    monkeypatch.setattr(salesforce_client.requests, "post", fake_post)
    SfClient.jwt_login("u", "CK", private_pem, None)

    assert calls["url"] == "https://login.salesforce.com/services/oauth2/token"
    assert jwt.decode(calls["data"]["assertion"], public_pem)["aud"] == (
        "https://login.salesforce.com"
    )


def test_jwt_login_accepts_escaped_newlines(monkeypatch, key_pair):
    private_pem, _ = key_pair
    monkeypatch.setattr(
        salesforce_client.requests,
        "post",
        lambda url, data, timeout: FakeResponse(
            200, {"access_token": "T", "instance_url": "https://p"}
        ),
    )
    escaped = private_pem.replace("\n", "\\n")
    assert SfClient.jwt_login("u", "CK", escaped)[0] == "T"


def test_jwt_login_error_raises(monkeypatch, key_pair):
    private_pem, _ = key_pair
    monkeypatch.setattr(
        salesforce_client.requests,
        "post",
        lambda url, data, timeout: FakeResponse(
            400, {"error": "invalid_grant", "error_description": "user hasn't approved"}
        ),
    )
    with pytest.raises(SalesforceAuthenticationFailed) as info:
        SfClient.jwt_login("u", "CK", private_pem)
    assert info.value.code == "invalid_grant"


def test_client_uses_jwt_when_keys_present(monkeypatch):
    monkeypatch.setattr(
        SfClient, "jwt_login", classmethod(lambda cls, *a: ("TOKEN", "https://x.my.salesforce.com"))
    )

    def no_soap(*args, **kwargs):
        raise AssertionError("SOAP login must not be called")

    monkeypatch.setattr("simple_salesforce.api.SalesforceLogin", no_soap)

    client = SfClient(
        username="u",
        password="p",
        security_token="t",
        domain="test",
        consumer_key="CK",
        private_key="KEY",
        version="59.0",
    )
    assert client.session_id == "TOKEN"
    assert client.sf_instance == "x.my.salesforce.com"
    assert client.sf_version == "59.0"


def test_client_falls_back_to_password_login(monkeypatch):
    seen = {}

    def fake_soap(**kwargs):
        seen.update(kwargs)
        return "SOAP_SESSION", "y.my.salesforce.com"

    monkeypatch.setattr("simple_salesforce.api.SalesforceLogin", fake_soap)

    client = SfClient(username="u", password="p", security_token="t", domain="test")
    assert client.session_id == "SOAP_SESSION"
    assert seen["username"] == "u" and seen["domain"] == "test"


def test_client_retries_jwt_when_server_unavailable(monkeypatch):
    attempts = {"n": 0}

    def flaky(cls, *args):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise SalesforceAuthenticationFailed("SERVER_UNAVAILABLE", "down")
        return "TOKEN", "https://x.my.salesforce.com"

    monkeypatch.setattr(SfClient, "jwt_login", classmethod(flaky))
    monkeypatch.setattr(salesforce_client.time, "sleep", lambda s: None)

    client = SfClient(username="u", consumer_key="CK", private_key="KEY")
    assert client.session_id == "TOKEN"
    assert attempts["n"] == 2
