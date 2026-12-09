import time

from typing import Optional, Tuple

import requests

from authlib.jose import jwt
from simple_salesforce import Salesforce
from simple_salesforce.bulk import (
    SFBulkHandler as BaseSFBulkHandler,
    SFBulkType as BaseSFBulkType,
)
from simple_salesforce.exceptions import (
    SalesforceAuthenticationFailed,
    SalesforceMalformedRequest,
)


class SFBulkType(BaseSFBulkType):
    def __init__(self, object_name, bulk_url, headers, session):
        # used for backoff logic on Connection interrupts
        self.attempts = 0
        self.max_attempts = 5
        super().__init__(object_name, bulk_url, headers, session)

    def _bulk_operation(
        self,
        *args,
        batch_size=10000,
        **kwargs,
    ):
        try:
            return super()._bulk_operation(
                *args,
                batch_size=batch_size,
                **kwargs,
            )
        except SalesforceMalformedRequest as exception:
            if "Exceeded max size limit" in str(exception):
                new_batch_size = batch_size - 1000
                assert new_batch_size > 0, "Batch Size Too Low!"
                print(
                    f"Payload too large. Retrying with a lower batch size. {batch_size} -> {new_batch_size}"
                )
                return super()._bulk_operation(
                    *args,
                    batch_size=new_batch_size,
                    **kwargs,
                )
            raise exception

    def _get_batch_results(self, job_id, batch_id, operation):
        try:
            batch_result = super()._get_batch_results(job_id, batch_id, operation)
        except requests.ConnectionError as reason:
            if self.attempts < self.max_attempts:
                self.attempts += 1
                time.sleep(2 ** self.attempts)
                return self._get_batch_results(job_id, batch_id, operation)
            raise reason
        return batch_result

    def _add_batch(self, job_id, data, operation):
        try:
            result = super()._add_batch(job_id, data, operation)
        except requests.ConnectionError as reason:
            if self.attempts < self.max_attempts:
                self.attempts += 1
                time.sleep(2 ** self.attempts)
                return self._add_batch(job_id, data, operation)
            raise reason
        return result


class SFBulkHandler(BaseSFBulkHandler):
    def __getattr__(self, name):
        """
        Source code from simple salesforce, but with SFBulkType swapped out
        for a subclassed version with back-off handling due to excessive
        payload size
        """
        return SFBulkType(
            object_name=name,
            bulk_url=self.bulk_url,
            headers=self.headers,
            session=self.session,
        )


class SfClient(Salesforce):
    """
    simple-salesforce client with retry on SERVER_UNAVAILABLE and a Bulk
    handler that backs off on oversized payloads.

    Authentication:
    - OAuth 2.0 JWT bearer flow when ``consumer_key`` and ``private_key`` are
      given. No password or security token is used, and no SOAP login() call
      is made.
    - Otherwise, username + password + security token via SOAP login()
      (legacy; Salesforce retires SOAP login() in Summer '27).
    """

    JWT_EXPIRY_SECONDS = 180

    def __init__(
        self,
        username,
        password=None,
        security_token=None,
        domain=None,
        consumer_key=None,
        private_key=None,
        version=None,
    ):
        if domain and domain.lower() == "na":
            domain = None

        use_jwt = bool(consumer_key and private_key)
        if use_jwt:
            config = {"domain": domain}
        else:
            config = {
                "username": username,
                "password": password,
                "security_token": security_token,
            }
            if domain:
                config["domain"] = domain
        if version:
            config["version"] = version

        login_attempts = 0
        max_login_attempts = 5

        while login_attempts < max_login_attempts:
            try:
                if use_jwt:
                    session_id, instance_url = self.jwt_login(
                        username, consumer_key, private_key, domain
                    )
                    super().__init__(
                        session_id=session_id, instance_url=instance_url, **config
                    )
                else:
                    super().__init__(**config)
                break
            except SalesforceAuthenticationFailed as reason:
                login_attempts += 1
                if reason.code == "SERVER_UNAVAILABLE":
                    time.sleep(2 ** login_attempts)
                    continue
                raise reason

    @staticmethod
    def _normalize_private_key(private_key: str) -> str:
        # Keys pasted into a JSON secret sometimes keep literal "\n" escapes
        if "\\n" in private_key and "\n" not in private_key:
            private_key = private_key.replace("\\n", "\n")
        return private_key.strip()

    @classmethod
    def jwt_login(
        cls,
        username: str,
        consumer_key: str,
        private_key: str,
        domain: Optional[str] = None,
    ) -> Tuple[str, str]:
        """
        Exchange a signed JWT for an access token (OAuth 2.0 JWT bearer flow).
        Returns (access_token, instance_url).
        """
        domain = domain or "login"
        # The audience is the login server, not a My Domain URL
        audience = (
            "https://test.salesforce.com"
            if domain == "test" or ".sandbox" in domain or "--" in domain
            else "https://login.salesforce.com"
        )
        claims = {
            "iss": consumer_key,
            "sub": username,
            "aud": audience,
            "exp": int(time.time()) + cls.JWT_EXPIRY_SECONDS,
        }
        assertion = jwt.encode(
            {"alg": "RS256"}, claims, cls._normalize_private_key(private_key)
        )
        if isinstance(assertion, bytes):
            assertion = assertion.decode("utf-8")

        try:
            response = requests.post(
                f"https://{domain}.salesforce.com/services/oauth2/token",
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": assertion,
                },
                timeout=30,
            )
        except requests.RequestException as reason:
            raise SalesforceAuthenticationFailed(
                "SERVER_UNAVAILABLE", f"JWT token request failed: {reason}"
            ) from reason

        if response.status_code >= 500:
            raise SalesforceAuthenticationFailed(
                "SERVER_UNAVAILABLE",
                f"JWT token request failed with HTTP {response.status_code}",
            )
        try:
            body = response.json()
        except ValueError:
            body = {}
        if response.status_code != 200 or "access_token" not in body:
            raise SalesforceAuthenticationFailed(
                body.get("error", f"HTTP {response.status_code}"),
                body.get("error_description", response.text[:500]),
            )
        return body["access_token"], body["instance_url"]

    def __getattr__(self, name):
        """
        This is the source code from simple salesforce, but we swap out
        SFBulkHandler with our own
        """
        if name == "bulk":
            # Deal with bulk API functions
            return SFBulkHandler(
                self.session_id, self.bulk_url, self.proxies, self.session
            )
        return super().__getattr__(name)
