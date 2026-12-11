"""Temporary diagnostic: where do the ~1.5 s of a NEW Pinecone connection go?  DNS lookup, TCP connect or TLS handshake,
and is IPv4 or IPv6 the slow one?  Run from the backend folder:   python test_pinecone_connect.py
(Optional: python test_pinecone_connect.py your-index-host.svc.pinecone.io). Reads nothing, changes nothing."""
import socket, ssl, sys, time


def host_from_app() -> str:
    from app.config import pinecone_index
    for obj in (pinecone_index, getattr(pinecone_index, "_config", None), getattr(pinecone_index, "config", None)):
        h = getattr(obj, "host", None)
        if h:
            return h.replace("https://", "").strip("/")
    raise SystemExit("Could not read the host from the index: pass it as an argument (see the Pinecone console).")


host = sys.argv[1] if len(sys.argv) > 1 else host_from_app()
print("host:", host)
ctx = ssl.create_default_context()
for name, family in (("IPv4", socket.AF_INET), ("IPv6", socket.AF_INET6)):
    for attempt in (1, 2, 3):
        t0 = time.perf_counter()
        try:
            addr = socket.getaddrinfo(host, 443, family, socket.SOCK_STREAM)[0][4]
        except Exception as e:
            print(f"{name} #{attempt}: DNS failed after {time.perf_counter() - t0:.2f}s ({e})"); continue
        t1 = time.perf_counter()
        try:
            sock = socket.create_connection(addr[:2], timeout=10)
            t2 = time.perf_counter()
            tls = ctx.wrap_socket(sock, server_hostname=host)
            t3 = time.perf_counter()
            tls.close()
            print(f"{name} #{attempt}: DNS {t1 - t0:.2f}s | TCP connect {t2 - t1:.2f}s | TLS handshake {t3 - t2:.2f}s | total {t3 - t0:.2f}s")
        except Exception as e:
            print(f"{name} #{attempt}: DNS {t1 - t0:.2f}s | connect FAILED after {time.perf_counter() - t1:.2f}s ({type(e).__name__})")