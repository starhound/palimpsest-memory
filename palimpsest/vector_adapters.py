"""Dependency-light remote vector adapters.

Each adapter speaks a small JSON-over-HTTP gateway contract so deployments can put
an authenticated gateway in front of the selected native vector service. Native
SDKs are intentionally optional; the memory engine only depends on this contract.
"""
from __future__ import annotations
import json, math
from ipaddress import ip_address
from http.client import HTTPException
from .vector_store import VectorMatch, available_backends
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import Request, HTTPRedirectHandler, ProxyHandler, build_opener
from .vector_identity import unit_vector, validate_record


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


# A configured endpoint must not redirect credentials or use ambient proxies.
urlopen = build_opener(ProxyHandler({}), _NoRedirect()).open


def _endpoint(base_url, allow_remote):
    url = str(base_url).rstrip('/')
    parsed = urlparse(url)
    if (parsed.scheme not in {'http', 'https'} or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or any(c.isspace() for c in url)):
        raise ValueError('invalid vector endpoint')
    parsed.port  # Validate the port before any network request.
    try:
        loopback = ip_address(parsed.hostname).is_loopback
    except ValueError:
        loopback = parsed.hostname.lower() == 'localhost'
    if not loopback and not allow_remote:
        raise ValueError('vector endpoint must be loopback unless explicitly allowed')
    return url

# Backward-compatible import name; one payload implementation.
RemoteVectorMatch = VectorMatch

class RemoteVectorAdapter:
    backend = "remote"
    def __init__(self, base_url, *, api_key=None, timeout=10.0, allow_remote=False):
        self.base_url = _endpoint(base_url, allow_remote)
        if not math.isfinite(float(timeout)) or float(timeout) <= 0:
            raise ValueError('timeout must be finite and positive')
        if api_key is not None and (not isinstance(api_key, str) or '\r' in api_key or '\n' in api_key):
            raise ValueError('invalid vector API key')
        self.api_key=api_key; self.timeout=float(timeout)
    def _call(self, action, payload):
        req=Request(f"{self.base_url}/{self.backend}/vectors/{action}", data=json.dumps(payload).encode(), headers={"Content-Type":"application/json", **({"Authorization":"Bearer "+self.api_key} if self.api_key else {})}, method="POST")
        try:
            with urlopen(req, timeout=self.timeout) as response: document=json.loads(response.read())
        except HTTPError as exc:
            exc.close()
            raise RuntimeError(f"{self.backend} vector request failed") from None
        except (OSError, ValueError, HTTPException):
            raise RuntimeError(f"{self.backend} vector request failed") from None
        return document
    def _ack(self, action, payload):
        document = self._call(action, payload)
        if not isinstance(document, dict) or document.get('ok') is not True:
            raise ValueError('malformed vector acknowledgement')
    def upsert(self,key,vector,metadata=None):
        values=validate_record(vector, {} if metadata is None else metadata)
        self._ack("upsert", {"key":key,"vector":list(values),"metadata":metadata or {}})
    def delete(self,key): self._ack("delete", {"key":key})
    def close(self):
        """No persistent connections are owned by the gateway adapter."""
    def search(self,vector,limit=10):
        values=unit_vector(vector)
        if type(limit) is not int:
            raise ValueError('limit must be an integer')
        if limit < 1:
            return []
        document=self._call("search", {"vector":list(values),"limit":limit})
        if not isinstance(document, dict) or not isinstance(document.get('matches'), list):
            raise ValueError('malformed vector response')
        rows=document['matches']
        matches = []
        try:
            seen = set()
            for row in rows:
                score = float(row['score'])
                metadata = row.get('metadata', {})
                if (not isinstance(row['id'], str) or not row['id']
                        or row['id'] in seen or type(row['score']) not in (int, float)
                        or not math.isfinite(score) or not isinstance(metadata, dict)
                        or ('dimension' in metadata and (type(metadata['dimension']) is not int
                                                         or metadata['dimension'] != len(values)))):
                    raise ValueError('malformed vector match')
                seen.add(row['id'])
                matches.append(RemoteVectorMatch(row['id'], score, metadata))
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            raise ValueError('malformed vector match') from None
        if len(matches) > limit:
            raise ValueError('vector response exceeded limit')
        return matches

_BACKENDS=tuple(name for name in available_backends() if name != 'sqlite3')

def _class_name(name): return "".join(part.capitalize() for part in name.split("_"))+"Adapter"
for _name in _BACKENDS:
    globals()[_class_name(_name)] = type(_class_name(_name),(RemoteVectorAdapter,),{"backend":_name})
ADAPTERS={name:globals()[_class_name(name)] for name in _BACKENDS}
ADAPTERS["sqlite3"] = None  # local implementation is SQLiteVectorStore, not HTTP
