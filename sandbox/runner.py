#!/usr/bin/env python3
"""Python sandbox runner. Runs INSIDE the hardened sandbox container (see docker-compose.yml and sandbox/Dockerfile).

POST /run   {"code": "...", "files": {"data.csv": "<base64>"}, "timeout": 20}      (Bearer token)
         -> {"ok", "stdout", "stderr", "error", "files": [{"name", "b64"}], "duration_ms"}
GET  /health

Layers of protection (the container boundary is the main one; the rest is defence in depth):
  1. Fork per run. The libraries (numpy, scipy, sympy, pandas, matplotlib) are imported ONCE when this service starts, and every
     request is handled by a fork of that process. A run therefore starts in milliseconds, and nothing one run does to its memory
     can be seen by the next one (the process just exits).
  2. Own user id per run. When started as root (the compose setup), each run switches to a random unprivileged uid that owns
     only its own empty work folder, so two runs can never read each other's files. All privileges are dropped for good.
  3. Resource limits: CPU time, address space, file size, open files, processes, no core dumps, wall-clock timeout, and a
     process-group SIGKILL if a run ignores the timeout.
  4. Audit hook (cannot be removed once installed): refuses network sockets, spawning processes, ctypes loading, and any
     write or delete outside the run's own folder.
  5. Results leave through a pipe that the untrusted code cannot name; the supervisor never opens a file the run controls.
  6. Environment scrubbed, every inherited file descriptor closed, stdin/stdout/stderr pointed at /dev/null.
The container adds: no network (internal-only Docker network), read-only root filesystem, tmpfs work area, all capabilities
dropped except SETUID/SETGID/CHOWN, no-new-privileges, memory/CPU/pids limits.
"""
import base64, hmac, http.server, io, json, multiprocessing, os, re, resource, secrets, select, shutil, signal, socketserver
import sys, tempfile, time, traceback

HOST = os.environ.get("SANDBOX_HOST", "0.0.0.0")
PORT = int(os.environ.get("SANDBOX_PORT", "8765"))
TOKEN = os.environ.pop("SANDBOX_TOKEN", "")          # removed from the environment so no run can ever see it
WORK_ROOT = os.environ.get("SANDBOX_WORK_DIR", "/work")
MAX_PARALLEL = int(os.environ.get("SANDBOX_MAX_PARALLEL", "2"))
QUEUE_WAIT_S = float(os.environ.get("SANDBOX_QUEUE_WAIT", "10"))
MEM_MB = int(os.environ.get("SANDBOX_MEMORY_MB", "2048"))   # address-space cap per run (the container's own limit is the hard one)
DEFAULT_TIMEOUT, MAX_TIMEOUT = 20, 60

MAX_BODY = 8 * 1024 * 1024
MAX_CODE = 100_000
MAX_INPUT_FILES, MAX_INPUT_BYTES = 6, 4 * 1024 * 1024
MAX_STREAM = 20_000                                   # characters of stdout / stderr returned
MAX_OUT_FILES, MAX_OUT_FILE, MAX_OUT_TOTAL = 8, 2 * 1024 * 1024, 6 * 1024 * 1024
MAX_RESULT = 12 * 1024 * 1024
OUT_EXT = {"png", "jpg", "jpeg", "svg", "csv", "txt", "json", "md", "pdf"}
NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0

# ---- preload the heavy libraries once, BEFORE serving: forked runs inherit them already imported ----
os.environ.setdefault("MPLBACKEND", "Agg")
for _v in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(_v, "1")
_mpl = tempfile.mkdtemp(prefix="mpl-")
os.chmod(_mpl, 0o755)
os.environ["MPLCONFIGDIR"] = _mpl
LIBS: dict[str, str] = {}
try:
    import numpy, scipy, sympy, pandas, matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import scipy.integrate, scipy.optimize, scipy.stats, scipy.linalg, scipy.interpolate, scipy.special, scipy.signal
    LIBS = {m.__name__: m.__version__ for m in (numpy, scipy, sympy, pandas, matplotlib)}
    # warm the lazy parts so the first real request is as quick as the next ones
    x = sympy.Symbol("x"); sympy.integrate(sympy.sin(x) * x, x); sympy.diff(x ** 3, x); sympy.solve(x ** 2 - 2, x)
    sympy.dsolve(sympy.Function("f")(x).diff(x) - sympy.Function("f")(x))
    scipy.integrate.solve_ivp(lambda t, y: -y, (0, 1), [1.0]); scipy.optimize.minimize(lambda v: (v[0] - 1) ** 2, [0.0])
    _f = plt.figure(); plt.plot([0, 1], [0, 1]); _f.savefig(io.BytesIO(), format="png"); plt.close("all")
    pandas.DataFrame({"a": [1, 2]}).describe()
except Exception as e:  # the service still starts; every run will then report the import problem
    print(f"[sandbox] preload failed: {type(e).__name__}: {e}", flush=True)

SLOTS = multiprocessing.BoundedSemaphore(MAX_PARALLEL)


# ------------------------------------------------------------------ the untrusted side (runs in the grandchild)
class Capped(io.TextIOBase):
    """A stdout/stderr replacement that stops growing at MAX_STREAM characters."""
    def __init__(self):
        self.parts, self.n, self.cut = [], 0, False
    def writable(self): return True
    def isatty(self): return False
    def flush(self): pass
    def write(self, s):
        s = str(s)
        room = MAX_STREAM - self.n
        if room > 0:
            self.parts.append(s[:room]); self.n += min(len(s), room)
        if len(s) > room:
            self.cut = True
        return len(s)
    def text(self): return "".join(self.parts) + ("\n…[output cut]" if self.cut else "")


_DENY = {
    "socket.__new__", "socket.connect", "socket.bind", "socket.sendto", "socket.getaddrinfo", "socket.gethostbyname",
    "socket.gethostbyaddr", "socket.getnameinfo", "urllib.Request", "http.client.connect", "ftplib.connect", "smtplib.connect",
    "webbrowser.open", "subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork", "os.forkpty",
    "os.kill", "os.killpg", "os.setuid", "os.setgid", "os.setgroups", "os.seteuid", "os.setegid", "os.chroot",
    "ctypes.dlopen", "ctypes.dlsym", "ctypes.call_function",
    "resource.setrlimit", "resource.prlimit", "pty.spawn", "os.startfile",
}
_PATH_EVENTS = {"os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.chmod", "os.chown", "os.symlink", "os.link", "os.truncate",
                "os.utime", "os.setxattr", "os.removexattr", "shutil.copyfile", "shutil.copymode", "shutil.copystat", "shutil.move",
                "shutil.rmtree", "shutil.copytree", "tempfile.mkdtemp", "tempfile.mkstemp"}
_SECRET_PROC = re.compile(r"^/proc/[^/]+/(environ|mem|maps|cmdline|fd|root|cwd|exe|mountinfo)")


def install_guard(base: str) -> None:
    """After this call the process can no longer touch the network, start programs, or write outside `base`."""
    root = os.path.realpath(base)

    def inside(p) -> bool:
        try:
            rp = os.path.realpath(os.fsdecode(p))
        except Exception:
            return False
        return rp == root or rp.startswith(root + os.sep)

    write_flags = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC

    def hook(event, args):
        if event in _DENY:
            raise PermissionError(f"not allowed in the sandbox: {event}")
        if event == "open":
            path, mode, flags = args
            if isinstance(path, (str, bytes, os.PathLike)):
                writing = bool(flags & write_flags) if isinstance(flags, int) else False
                if isinstance(mode, str) and any(c in mode for c in "wax+"):
                    writing = True
                if writing and not inside(path):
                    raise PermissionError("files can only be written inside the working folder")
                if _SECRET_PROC.match(os.fsdecode(path)):
                    raise PermissionError("not allowed in the sandbox: process internals")
        elif event in _PATH_EVENTS:
            for a in args:
                if isinstance(a, (str, bytes, os.PathLike)) and not inside(a):
                    raise PermissionError("files can only be changed inside the working folder")
    sys.addaudithook(hook)


def _limit(which, value):
    try:
        resource.setrlimit(which, (value, value))
    except (ValueError, OSError):
        pass


def untrusted_main(w_fd: int, base: str, uid: int, code: str, timeout: int) -> None:
    """Runs in the grandchild. Never returns: it writes ONE JSON document to the pipe and exits."""
    started = time.perf_counter()
    out, err, error, files = Capped(), Capped(), None, []
    try:
        os.setsid()                                                    # own process group, so the supervisor can kill all of it
        devnull = os.open(os.devnull, os.O_RDWR)
        for fd in (0, 1, 2):
            os.dup2(devnull, fd)
        os.closerange(3, w_fd); os.closerange(w_fd + 1, 4096)          # inherited sockets/files (the HTTP connection!) are closed
        os.environ.clear()
        os.environ.update({"HOME": base, "TMPDIR": os.path.join(base, "tmp"), "MPLCONFIGDIR": os.path.join(base, ".mpl"),
                           "PATH": "/nonexistent", "LANG": "C.UTF-8", "MPLBACKEND": "Agg", "OPENBLAS_NUM_THREADS": "1",
                           "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1", "NUMEXPR_NUM_THREADS": "1"})
        tempfile.tempdir = os.environ["TMPDIR"]
        sys.dont_write_bytecode = True

        _limit(resource.RLIMIT_CPU, timeout + 2)
        _limit(resource.RLIMIT_AS, MEM_MB * 1024 * 1024)
        _limit(resource.RLIMIT_FSIZE, 32 * 1024 * 1024)
        _limit(resource.RLIMIT_NOFILE, 128)
        _limit(resource.RLIMIT_NPROC, 64)
        _limit(resource.RLIMIT_CORE, 0)

        if IS_ROOT:                                                    # give up every privilege, permanently
            try:
                import ctypes
                ctypes.CDLL(None).prctl(38, 1, 0, 0, 0)                # PR_SET_NO_NEW_PRIVS
            except Exception:
                pass
            os.setgroups([]); os.setgid(uid); os.setuid(uid)
            try:
                os.setuid(0)
            except PermissionError:
                pass
            else:
                os._exit(97)                                           # privileges could be regained: refuse to run anything
        os.chdir(base)                                                 # only now: as the run's own uid, inside its own folder
        os.makedirs("tmp", exist_ok=True)
        install_guard(base)

        def on_alarm(_sig, _frm):
            raise TimeoutError(f"Time limit of {timeout} seconds exceeded")
        signal.signal(signal.SIGALRM, on_alarm)
        signal.setitimer(signal.ITIMER_REAL, timeout)

        sys.stdout, sys.stderr = out, err
        try:
            exec(compile(code, "script.py", "exec"), {"__name__": "__main__"})
        except SystemExit:
            pass
        except BaseException as e:
            tb = traceback.format_exception(type(e), e, e.__traceback__.tb_next if e.__traceback__ else None)
            error = "".join(tb)[-3000:]
        signal.setitimer(signal.ITIMER_REAL, 0)
        sys.stdout, sys.stderr = sys.__stdout__, sys.__stderr__

        # ---- collect results: every open matplotlib figure becomes a PNG, plus anything the script put in outputs/ ----
        try:
            import matplotlib.pyplot as plt
            os.makedirs("outputs", exist_ok=True)
            for i, num in enumerate(plt.get_fignums()[:MAX_OUT_FILES], 1):
                plt.figure(num).savefig(os.path.join("outputs", f"figure-{i}.png"), dpi=110, bbox_inches="tight")
            plt.close("all")
        except Exception:
            pass
        total = 0
        for name in sorted(os.listdir("outputs"))[:MAX_OUT_FILES * 3] if os.path.isdir("outputs") else []:
            p = os.path.join("outputs", name)
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if (len(files) >= MAX_OUT_FILES or not NAME_RE.match(name) or ext not in OUT_EXT
                    or os.path.islink(p) or not os.path.isfile(p)):
                continue
            size = os.path.getsize(p)
            if size == 0 or size > MAX_OUT_FILE or total + size > MAX_OUT_TOTAL:
                continue
            with open(p, "rb") as fh:
                files.append({"name": name, "b64": base64.b64encode(fh.read()).decode()})
            total += size
    except BaseException as e:                                         # the sandbox itself failed (not the user's code)
        error = error or f"sandbox error: {type(e).__name__}: {e}"
    result = {"ok": error is None, "stdout": out.text(), "stderr": err.text(), "error": error, "files": files,
              "duration_ms": round((time.perf_counter() - started) * 1000)}
    payload = json.dumps(result).encode()
    if len(payload) > MAX_RESULT:
        result["files"] = []; result["error"] = (error or "") + "\n[outputs were too large and were dropped]"
        payload = json.dumps(result).encode()
    try:
        view = memoryview(payload)
        while view:
            view = view[os.write(w_fd, view):]
    finally:
        os._exit(0)


# ------------------------------------------------------------------ the trusted side (supervisor, one per request)
def clean_files(files) -> dict[str, bytes]:
    if not isinstance(files, dict) or len(files) > MAX_INPUT_FILES:
        raise ValueError("bad files")
    out, total = {}, 0
    for name, b64 in files.items():
        if not isinstance(name, str) or not NAME_RE.match(name) or name.startswith("."):
            raise ValueError("bad file name")
        data = base64.b64decode(b64, validate=True)
        total += len(data)
        if total > MAX_INPUT_BYTES:
            raise ValueError("input files too large")
        out[name] = data
    return out


def reclaim(path: str) -> None:
    """Gives a finished run's files back to us so they can be deleted. The container has no CAP_DAC_OVERRIDE (on purpose), so
    root cannot enter a folder owned by the run's throw-away uid. We CAN chown, so we take every folder back top-down."""
    stack, seen = [path], 0
    while stack and seen < 50_000:
        d = stack.pop()
        try:
            os.lchown(d, 0, 0)
            os.chmod(d, 0o700)
            with os.scandir(d) as entries:
                for e in entries:
                    seen += 1
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
        except OSError:
            pass


def describe_exit(status: int) -> str:
    if os.WIFSIGNALED(status):
        sig = os.WTERMSIG(status)
        if sig == signal.SIGXCPU:
            return "CPU time limit exceeded"
        if sig == signal.SIGKILL:
            return "The run was stopped (probably out of memory or too slow)"
        return f"The run crashed (signal {sig})"
    if os.WIFEXITED(status) and os.WEXITSTATUS(status) == 97:
        return "Sandbox refused to start: privileges could not be dropped"
    return "The run ended without a result (it may have run out of memory)"


def execute(req: dict) -> dict:
    code = req.get("code")
    if not isinstance(code, str) or not code.strip() or len(code) > MAX_CODE:
        return {"ok": False, "error": "No code, or the code is too long.", "stdout": "", "stderr": "", "files": []}
    try:
        timeout = max(1, min(MAX_TIMEOUT, int(req.get("timeout") or DEFAULT_TIMEOUT)))
        inputs = clean_files(req.get("files") or {})
    except (ValueError, TypeError):
        return {"ok": False, "error": "Invalid request.", "stdout": "", "stderr": "", "files": []}

    if not SLOTS.acquire(timeout=QUEUE_WAIT_S):
        return {"ok": False, "error": "The sandbox is busy. Please try again in a moment.", "stdout": "", "stderr": "", "files": []}
    base = home = None
    try:
        uid = 20000 + secrets.randbelow(40000)
        base = tempfile.mkdtemp(prefix="run-", dir=WORK_ROOT)      # stays ours (root); only `home` below belongs to the run
        os.chmod(base, 0o711)                                      # the run's uid may pass through it, not list it
        home = os.path.join(base, "home")
        os.makedirs(os.path.join(home, "outputs"))
        for name, data in inputs.items():
            with open(os.path.join(home, name), "wb") as fh:
                fh.write(data)
        os.chmod(home, 0o700)                                      # modes first: after chown we may no longer change them
        os.chmod(os.path.join(home, "outputs"), 0o700)
        if IS_ROOT:
            for dirpath, dirs, names in os.walk(home):
                for n in dirs + names:
                    os.chown(os.path.join(dirpath, n), uid, uid)
            os.chown(home, uid, uid)

        r, w = os.pipe()
        started = time.monotonic()
        pid = os.fork()
        if pid == 0:                                                   # the untrusted grandchild
            os.close(r)
            untrusted_main(w, home, uid, code, timeout)
            os._exit(0)
        os.close(w)

        chunks, total, problem = [], 0, None
        deadline = started + timeout + 4                               # 4 s of slack for saving charts after the soft timeout
        try:
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    problem = f"Time limit of {timeout} seconds exceeded"
                    break
                if not select.select([r], [], [], min(left, 0.5))[0]:
                    continue
                data = os.read(r, 65536)
                if not data:
                    break
                total += len(data)
                chunks.append(data)
                if total > MAX_RESULT + 4096:
                    problem = "The output was too large."
                    break
        finally:
            os.close(r)
            try:
                os.killpg(pid, signal.SIGKILL)                         # nothing from this run may outlive it
            except (ProcessLookupError, PermissionError):
                pass
            try:
                _, status = os.waitpid(pid, 0)
            except ChildProcessError:
                status = 0
        if problem:
            return {"ok": False, "error": problem, "stdout": "", "stderr": "", "files": [], "duration_ms": round((time.monotonic() - started) * 1000)}
        try:
            return json.loads(b"".join(chunks))
        except ValueError:
            return {"ok": False, "error": describe_exit(status), "stdout": "", "stderr": "", "files": [],
                    "duration_ms": round((time.monotonic() - started) * 1000)}
    finally:
        if base:
            if IS_ROOT and home:
                reclaim(home)
            shutil.rmtree(base, ignore_errors=True)
        SLOTS.release()


class Handler(http.server.BaseHTTPRequestHandler):
    timeout = 15                                                       # a stalled client cannot hold a worker
    server_version = "sandbox"
    protocol_version = "HTTP/1.0"

    def log_message(self, *_args):                                     # never log request bodies (they contain user code)
        pass

    def send_json(self, status: int, obj: dict):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            return self.send_json(200, {"ok": True, "isolation": "uid" if IS_ROOT else "process", "libs": LIBS})
        self.send_json(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/run":
            return self.send_json(404, {"error": "not found"})
        if TOKEN and not hmac.compare_digest(self.headers.get("Authorization", ""), f"Bearer {TOKEN}"):
            return self.send_json(401, {"error": "unauthorized"})
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            size = -1
        if not 0 < size <= MAX_BODY:
            return self.send_json(413, {"error": "bad or too large request"})
        try:
            req = json.loads(self.rfile.read(size))
            if not isinstance(req, dict):
                raise ValueError
        except ValueError:
            return self.send_json(400, {"error": "invalid JSON"})
        self.send_json(200, execute(req))


class Server(socketserver.ForkingMixIn, http.server.HTTPServer):
    """One forked process per request, started from the already-warmed parent."""
    request_queue_size = 32
    max_children = 16
    allow_reuse_address = True


if __name__ == "__main__":
    os.makedirs(WORK_ROOT, exist_ok=True)
    if IS_ROOT:
        os.chmod(WORK_ROOT, 0o711)
    if not TOKEN:
        print("[sandbox] WARNING: SANDBOX_TOKEN is empty, requests are not authenticated (only safe on an internal network).", flush=True)
    print(f"[sandbox] listening on {HOST}:{PORT} | libs: {LIBS} | isolation: {'per-run uid' if IS_ROOT else 'process only (not root)'}", flush=True)
    Server((HOST, PORT), Handler).serve_forever()