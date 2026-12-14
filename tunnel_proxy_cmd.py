#!/usr/bin/env python3
"""Tunnel one TCP connection through the runtime HTTP proxy (port 3130) to a
tailnet host. Used as ssh ProxyCommand: tunnel_proxy_cmd.py %h %p
Reads the proxy URL (including credentials) from the HTTPS_PROXY environment
variable only -- never from argv, so no credential appears in any command line.
"""
import base64
import os
import select
import socket
import sys
import urllib.parse


def main():
    host, port = sys.argv[1], int(sys.argv[2])
    u = urllib.parse.urlparse(os.environ["HTTPS_PROXY"])
    phost, pport = u.hostname, 3130
    s = socket.create_connection((phost, pport), timeout=20)
    req = "CONNECT %s:%d HTTP/1.1\r\nHost: %s:%d\r\n" % (host, port, host, port)
    if u.username:
        auth = base64.b64encode(
            ("%s:%s" % (u.username, u.password or "")).encode()
        ).decode()
        req += "Proxy-Authorization: Basic %s\r\n" % auth
    req += "\r\n"
    s.sendall(req.encode())
    resp = b""
    while b"\r\n\r\n" not in resp:
        chunk = s.recv(4096)
        if not chunk:
            sys.exit(1)
        resp += chunk
    if b" 200 " not in resp.split(b"\r\n")[0]:
        sys.exit(1)
    s.setblocking(False)
    infd, outfd = 0, 1
    while True:
        r, _, _ = select.select([s, infd], [], [])
        if s in r:
            data = s.recv(65536)
            if not data:
                break
            os.write(outfd, data)
        if infd in r:
            data = os.read(infd, 65536)
            if not data:
                break
            s.sendall(data)


if __name__ == "__main__":
    main()
