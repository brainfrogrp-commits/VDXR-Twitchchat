"""A requests.Session that retries a request once or twice if the connection
gets dropped before any response arrives, instead of failing outright.

This matters because llm.py and inworld.py each keep one long-lived Session
for its TLS/connection reuse benefit, but now that chat is read on request
rather than continuously, those connections can sit idle for a while between
calls. A server or a network device in between (a proxy, a router's NAT
table, a firewall) can silently close an idle connection without telling
either side; the first request after that fails with a connection error
(seen in practice as `RemoteDisconnected('Remote end closed connection
without response')`) even though nothing is actually wrong. Retrying is safe
here because a request that fails this way was never seen by the server, so
retrying cannot duplicate a side effect. Real HTTP error responses (4xx/5xx)
are not retried here -- those did reach the server and are handled by each
caller's own status-code check."""

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


def new_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(total=2, connect=2, backoff_factor=0.3, allowed_methods=None)
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session
