"""Build a real HTTPResponse over an isolated local socket pair."""

from contextlib import contextmanager
from http.client import HTTPResponse
from socket import socketpair


@contextmanager
def embedding_response(payload: bytes):
    sending, receiving = socketpair()
    with sending, receiving:
        sending.sendall(f'HTTP/1.1 200 OK\r\nContent-Length: {len(payload)}\r\n\r\n'.encode() + payload)
        with HTTPResponse(receiving) as response:
            response.begin()
            yield response