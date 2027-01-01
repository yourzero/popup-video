"""The same model request with optional scheduling and usage accounting in Poparr."""
from contextvars import ContextVar
import json
import os
import socket
import time
import urllib.request

active_run = ContextVar("active_run", default=None)


def completion(request, timeout):
    run = active_run.get()
    fd = os.getenv("POPARR_METER_FD")
    if run is None and fd is None:
        return json.load(urllib.request.urlopen(request, timeout=timeout))
    # A child receives only this private local socket, never the Jellyfin token.
    channel = socket.socket(fileno=os.dup(int(fd))) if fd else None
    try:
        if channel:
            channel.sendall(b"ready")
            if channel.recv(1) != b"1":
                raise RuntimeError("Worker disconnected")
        else:
            run.before_call()
        started = time.monotonic()
        response = {}
        try:
            response = json.load(urllib.request.urlopen(request, timeout=timeout))
            return response
        finally:
            usage = response.get("usage") if isinstance(response, dict) else None
            tokens = usage.get("total_tokens") if isinstance(usage, dict) else None
            ended = time.monotonic()
            stats = [ended - started, tokens if type(tokens) is int else None, ended]
            if channel:
                channel.sendall(json.dumps(stats).encode())
            else:
                run.record(*stats)
    finally:
        if channel:
            channel.close()
