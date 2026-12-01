# syntax=docker/dockerfile:1
# The Python sandbox: a tiny HTTP service that runs ONE untrusted script per request, in its own forked process.
# The container itself is locked down by docker-compose.yml (no network, read-only filesystem, all capabilities dropped
# except the three needed to give every run its own throw-away user id, memory/CPU/process limits).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MPLBACKEND=Agg \
    OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1

COPY requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt && rm /tmp/requirements.txt \
    # the sandbox never needs a package manager or network tools
    && pip uninstall -y pip setuptools wheel >/dev/null 2>&1 || true

COPY runner.py /opt/sandbox/runner.py

# Starts as root ON PURPOSE: the supervisor must be able to switch each run to a fresh unprivileged uid. compose drops every
# capability except SETUID/SETGID/CHOWN, and each run gives them up completely before any untrusted code executes.
EXPOSE 8765
HEALTHCHECK --interval=15s --timeout=5s --start-period=40s --retries=5 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=4).status == 200 else 1)"
CMD ["python", "-I", "/opt/sandbox/runner.py"]