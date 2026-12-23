"""Owner-bound Microsoft OneDrive OAuth using the device authorization flow."""

from __future__ import annotations

import json
import re
import secrets
import threading
import time
from urllib.parse import urlencode

from .knowledge_accounts import AccountError, FileCredentialVault, KnowledgeAccounts
from .knowledge_connectors import OneDriveClient
from palimpsest.microsoft_oauth_http import SCOPES, microsoft_oauth_http

DEVICE_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/devicecode"
TOKEN_URL = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
GRAPH_DRIVE_URL = "https://graph.microsoft.com/v1.0/me/drive?$select=id,driveType"
MAX_FLOWS = 128
MAX_DEVICE_CODE = 8192
MAX_USER_CODE = 64


def _tenant(value):
    if not isinstance(value, str) or len(value) > 253:
        raise AccountError("invalid Microsoft tenant")
    if value.lower() in {"common", "consumers", "organizations"}:
        return value.lower()
    if re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
        value,
    ):
        return value.lower()
    labels = value.split(".")
    if all(
        re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
        for label in labels
    ):
        return value.lower()
    raise AccountError("invalid Microsoft tenant")


def _client_id(value):
    if (
        not isinstance(value, str)
        or not re.fullmatch(
            r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
            value,
        )
    ):
        raise AccountError("invalid Microsoft application ID")
    return value


def _valid_refresh_token(value):
    return (
        isinstance(value, str)
        and value.isascii()
        and 1 <= len(value) <= 4096
        and all(33 <= ord(char) < 127 for char in value)
    )


class MicrosoftSourceOAuth:
    """Explicit, owner-scoped device flow; provider tokens remain in the vault."""

    def __init__(self, root, vault, on_connected, *, transport=None, clock=None, graph_transport=None):
        self.apps = FileCredentialVault(root / "microsoft-oauth-apps" / "credentials.json")
        self.vault = vault
        self.on_connected = on_connected
        self.transport = transport or microsoft_oauth_http
        self.clock = clock or time.time
        self.graph_transport = graph_transport
        self.lock = threading.RLock()
        self.flows = {}
        self.refreshing = set()

    def _app(self, principal):
        owner = KnowledgeAccounts.owner_key(principal)
        found = [
            row
            for row in self.apps._load().values()
            if row.get("owner_key") == owner
            and row.get("provider") == "microsoft_onedrive_app"
        ]
        if not found:
            return None
        try:
            value = json.loads(max(found, key=lambda row: row["created_at"])["token"], object_pairs_hook=_unique_object)
            return {"client_id": _client_id(value["client_id"]), "tenant": _tenant(value["tenant"])}
        except (ValueError, KeyError, TypeError, AccountError):
            raise AccountError("Microsoft OAuth configuration unavailable") from None

    def configure(self, principal, client_id, tenant="common"):
        config = {"client_id": _client_id(client_id), "tenant": _tenant(tenant)}
        owner = KnowledgeAccounts.owner_key(principal)
        with self.lock, self.apps._locked():
            if any(flow["owner"] == owner and flow["state"] == "exchanging" for flow in self.flows.values()):
                raise AccountError("Microsoft sign-in is finishing; wait before changing its configuration")
            data = self.apps._load(create=True)
            data = {key: row for key, row in data.items() if row.get("owner_key") != owner}
            if len(data) >= 256:
                raise AccountError("Microsoft OAuth application capacity reached")
            data["app:" + secrets.token_hex(24)] = {
                "owner_key": owner,
                "provider": "microsoft_onedrive_app",
                "created_at": self.clock(),
                "token": json.dumps(config, separators=(",", ":")),
            }
            self.apps._save(data)
            self.flows = {key: flow for key, flow in self.flows.items() if flow["owner"] != owner}
        return self.status(principal)

    def status(self, principal):
        app = self._app(principal)
        return {
            "configured": bool(app),
            "authorization_method": "microsoft-device-code",
            **({"client_id": app["client_id"], "tenant": app["tenant"]} if app else {}),
        }

    def begin(self, principal):
        app = self._app(principal)
        if not app:
            raise AccountError("Set up a Microsoft application before connecting OneDrive")
        owner, now = KnowledgeAccounts.owner_key(principal), self.clock()
        with self.lock:
            if any(flow["owner"] == owner and flow["state"] == "exchanging" for flow in self.flows.values()):
                raise AccountError("Microsoft sign-in is finishing")
            self.flows = {
                key: flow for key, flow in self.flows.items()
                if flow["expires_at"] > now and flow["owner"] != owner
            }
            if len(self.flows) >= MAX_FLOWS:
                raise AccountError("provider authorization capacity reached")
            ident = "microsoft:" + secrets.token_urlsafe(32)
        try:
            result = self._post(
                DEVICE_URL.format(tenant=app["tenant"]),
                {"client_id": app["client_id"], "scope": SCOPES},
            )
            device_code = result.get("device_code")
            user_code = result.get("user_code")
            verification_uri = result.get("verification_uri")
            expires_in = result.get("expires_in")
            interval = result.get("interval", 5)
            if (
                not isinstance(device_code, str) or not device_code.isascii()
                or not 1 <= len(device_code) <= MAX_DEVICE_CODE
                or any(ord(char) < 33 or ord(char) == 127 for char in device_code)
                or not isinstance(user_code, str)
                or not re.fullmatch(r"[A-Za-z0-9-]{4,64}", user_code)
                or verification_uri not in {"https://microsoft.com/devicelogin", "https://www.microsoft.com/devicelogin"}
                or type(expires_in) is not int or not 60 <= expires_in <= 1800
                or type(interval) is not int or not 1 <= interval <= 60
            ):
                raise ValueError
        except Exception:
            raise AccountError("Microsoft sign-in could not be started") from None
        with self.lock:
            if self._app(principal) != app:
                raise AccountError("Microsoft application changed; start a new sign-in")
            self.flows = {
                key: flow for key, flow in self.flows.items()
                if flow["expires_at"] > self.clock()
            }
            if any(flow["owner"] == owner for flow in self.flows.values()):
                raise AccountError("Microsoft sign-in is already pending")
            if len(self.flows) >= MAX_FLOWS:
                raise AccountError("provider authorization capacity reached")
            self.flows[ident] = {
                "owner": owner,
                "principal": principal,
                "app": app,
                "state": "pending",
                "device_code": device_code,
                "user_code": user_code,
                "verification_uri": verification_uri,
                "expires_at": now + expires_in,
                "deadline_monotonic": time.monotonic() + expires_in,
                "interval": interval,
                "next_poll_at": now + interval,
                "provider_slowdown": False,
                "account_id": None,
            }
        return {
            "authorization_id": ident,
            "provider": "onedrive",
            "state": "pending",
            "verification_uri": verification_uri,
            "user_code": user_code,
            "interval": interval,
            "expires_in": expires_in,
            "authorization_expires_in_ms": expires_in * 1000,
            "scopes": SCOPES.split(),
        }

    def _flow(self, principal, ident):
        if not isinstance(ident, str) or len(ident) > 128:
            raise AccountError("provider authorization unavailable")
        flow = self.flows.get(ident)
        if not flow or flow["owner"] != KnowledgeAccounts.owner_key(principal):
            raise AccountError("provider authorization unavailable")
        if (
            (
                flow["expires_at"] <= self.clock()
                or flow["deadline_monotonic"] <= time.monotonic()
            )
            and flow["state"] in {"pending", "exchanging"}
        ):
            flow["state"] = "expired"
            flow.pop("device_code", None)
        return flow

    def poll(self, principal, ident):
        with self.lock:
            flow = self._flow(principal, ident)
            if flow["state"] != "pending":
                return self._public_flow(ident, flow)
            now = self.clock()
            if now < flow["next_poll_at"]:
                return self._public_flow(ident, flow)
            flow["next_poll_at"] = now + flow["interval"]
            flow["state"] = "exchanging"
            snapshot = dict(flow)
        try:
            response = self._post(
                TOKEN_URL.format(tenant=snapshot["app"]["tenant"]),
                {
                    "client_id": snapshot["app"]["client_id"],
                    "device_code": snapshot["device_code"],
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                },
                expected_errors=True,
            )
            if "error" in response:
                error = response.get("error")
                with self.lock:
                    current = self._flow(principal, ident)
                    if error == "authorization_pending":
                        current["state"] = "pending"
                        current["provider_slowdown"] = False
                    elif error == "slow_down":
                        current["interval"] = min(current["interval"] + 5, 120)
                        current["state"] = "pending"
                        current["provider_slowdown"] = True
                    elif error in {"authorization_declined", "access_denied"}:
                        current["state"] = "denied"
                        current.pop("device_code", None)
                    elif error in {"expired_token", "invalid_grant"}:
                        current["state"] = "expired"
                        current.pop("device_code", None)
                    else:
                        current["state"] = "failed"
                        current.pop("device_code", None)
                    if current["state"] == "pending":
                        current["next_poll_at"] = self.clock() + current["interval"]
                    return self._public_flow(ident, current)
            token = self._validate_token(response)
            graph = OneDriveClient(token["access_token"], transport=self.graph_transport)._json(GRAPH_DRIVE_URL)[0]
            drive_id = graph.get("id") if isinstance(graph, dict) else None
            drive_type = graph.get("driveType") if isinstance(graph, dict) else None
            if not isinstance(drive_id, str) or not 1 <= len(drive_id) <= 512 or not isinstance(drive_type, str) or drive_type not in {"business", "personal", "documentLibrary"}:
                raise ValueError
            refresh = token.get("refresh_token")
            if not _valid_refresh_token(refresh):
                raise ValueError
            bundle = {
                "kind": "microsoft-oauth2-token",
                "access_token": token["access_token"],
                "refresh_token": refresh,
                "expires_at": self.clock() + token["expires_in"],
                "client_id": snapshot["app"]["client_id"],
                "tenant": snapshot["app"]["tenant"],
            }
            with self.lock:
                current = self._flow(principal, ident)
                if (
                    current is not flow
                    or current["state"] != "exchanging"
                    or current["expires_at"] <= self.clock()
                    or self._app(principal) != snapshot["app"]
                ):
                    raise AccountError("Microsoft authorization changed; start a new sign-in")
                ref = self.vault.store(principal, json.dumps(bundle, separators=(",", ":")), {"provider": "onedrive"})
                try:
                    account_id = self.on_connected(principal, ref, {
                        "provider": "onedrive", "method": "microsoft-device-code",
                        "scopes": SCOPES.split(), "drive_id": drive_id,
                        "drive_type": drive_type, "external_account_id": drive_id,
                    })
                except Exception:
                    self.vault.delete(ref, principal)
                    raise
                current.update(state="connected", account_id=account_id)
                current.pop("device_code", None)
                return self._public_flow(ident, current)
        except Exception:
            with self.lock:
                current = self.flows.get(ident)
                if current and current["state"] == "exchanging":
                    current["state"] = "failed"
                    current.pop("device_code", None)
            raise AccountError("Microsoft authorization failed; start a new sign-in") from None

    def _public_flow(self, ident, flow):
        result = {"authorization_id": ident, "provider": "onedrive", "state": flow["state"]}
        if flow["state"] == "pending":
            result["interval"] = flow["interval"]
            result["authorization_expires_in_ms"] = max(
                0,
                int(min(
                    flow["expires_at"] - self.clock(),
                    flow["deadline_monotonic"] - time.monotonic(),
                ) * 1000),
            )
            if flow.get("provider_slowdown"):
                result["provider_slowdown"] = True
        if flow.get("account_id"):
            result["account_id"] = flow["account_id"]
        return result

    def _post(self, url, fields, *, expected_errors=False):
        try:
            status, _, body = self.transport(
                "POST", url, {"Content-Type": "application/x-www-form-urlencoded"},
                urlencode(fields).encode("ascii"), 16384,
            )
            if len(body) > 16384:
                raise ValueError
            value = json.loads(body, object_pairs_hook=_unique_object)
            if not isinstance(value, dict):
                raise ValueError
            if status == 200:
                return value
            if expected_errors and status in {400, 401} and isinstance(value.get("error"), str):
                return value
            raise ValueError
        except Exception:
            raise AccountError("Microsoft authorization request failed") from None

    @staticmethod
    def _validate_token(value):
        token, expiry = value.get("access_token"), value.get("expires_in")
        if (
            not isinstance(token, str) or not token.isascii() or not 1 <= len(token) <= 8192
            or any(ord(char) < 33 or ord(char) == 127 for char in token)
            or type(expiry) is not int or not 1 <= expiry <= 86400
            or str(value.get("token_type", "Bearer")).lower() != "bearer"
            or ("scope" in value and "Files.Read" not in str(value["scope"]).split())
            or ("refresh_token" in value and not _valid_refresh_token(value["refresh_token"]))
        ):
            raise ValueError
        return value

    def resolve_access_token(self, ref, principal):
        raw = self.vault.resolve(ref, principal)
        if not raw:
            return None
        try:
            bundle = json.loads(raw, object_pairs_hook=_unique_object)
        except ValueError:
            return raw
        if not isinstance(bundle, dict) or bundle.get("kind") != "microsoft-oauth2-token":
            return raw
        with self.lock:
            latest = self.vault.resolve(ref, principal)
            if not latest:
                return None
            bundle = json.loads(latest, object_pairs_hook=_unique_object)
            app = self._app(principal)
            if not app or app != {"client_id": bundle.get("client_id"), "tenant": bundle.get("tenant")}:
                raise AccountError("Microsoft account requires reauthorization")
            if bundle["expires_at"] > self.clock() + 60:
                return bundle["access_token"]
            if ref in self.refreshing:
                raise AccountError("Microsoft credential refresh is in progress; try again shortly")
            self.refreshing.add(ref)
        try:
            value = self._validate_token(self._post(TOKEN_URL.format(tenant=app["tenant"]), {
                "client_id": app["client_id"], "refresh_token": bundle["refresh_token"],
                "grant_type": "refresh_token", "scope": SCOPES,
            }))
            bundle.update(access_token=value["access_token"], expires_at=self.clock() + value["expires_in"])
            if value.get("refresh_token"):
                if not _valid_refresh_token(value["refresh_token"]):
                    raise AccountError("Microsoft credential refresh failed")
                bundle["refresh_token"] = value["refresh_token"]
            with self.lock, self.vault._locked():
                data = self.vault._load()
                if (
                    not data.get(ref) or data[ref]["owner_key"] != KnowledgeAccounts.owner_key(principal)
                    or data[ref]["token"] != latest or self._app(principal) != app
                ):
                    raise AccountError("Microsoft account changed during credential refresh")
                data[ref]["token"] = json.dumps(bundle, separators=(",", ":"))
                self.vault._save(data)
            return bundle["access_token"]
        finally:
            with self.lock:
                self.refreshing.discard(ref)


__all__ = ["SCOPES", "MicrosoftSourceOAuth"]


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result
