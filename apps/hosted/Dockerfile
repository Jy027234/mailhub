# Take the platform libraries only. Replace the inherited Agentctl with the
# same verified private wheel as the desktop launcher, without network access.
ARG SDK_IMAGE=mailhub-online:imaging
FROM ${SDK_IMAGE} AS sdk
FROM python:3.12-slim AS dependencies
COPY --from=sdk /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY local-host/agentctl.lock.json agentctl_core-*.whl /opt/agentctl/
WORKDIR /opt/agentctl
RUN --network=none python -I -B - <<'PY'
import hashlib, json, pathlib, subprocess, sys
pin = json.loads(pathlib.Path("agentctl.lock.json").read_text())
wheel = pathlib.Path(pin["wheel"])
if hashlib.sha256(wheel.read_bytes()).hexdigest() != pin["sha256"]:
    sys.exit("Agentctl wheel checksum mismatch")
subprocess.check_call([
    sys.executable, "-m", "pip", "install", "--no-index", "--no-deps",
    "--no-compile", "--force-reinstall", str(wheel),
])
import agentctl
from agentctl.embed.task_assist import TaskAssist
from agentctl.embed.assist import InProcessAssist
if agentctl.__version__ != pin["version"] or "after_read_ids" not in InProcessAssist.__dataclass_fields__:
    sys.exit("Unexpected Frontdesk runtime")
PY
FROM python:3.12-slim
COPY --from=dependencies /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
WORKDIR /srv
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/srv/packages/mailhub/src:/srv/local-host:/srv/apps/hosted
COPY packages/mailhub/src/mailhub/ packages/mailhub/src/mailhub/
COPY apps/bff/src/ apps/bff/src/
COPY local-host/local_host/ local-host/local_host/
COPY apps/hosted/ apps/hosted/
COPY web/ web/
# Release archives can inherit a restrictive umask on the build host.
# Only static application files are present here. Runtime secrets mount later.
RUN --network=none chmod -R a+rX packages apps local-host web
USER 65534:65534
RUN --network=none python -B -c "import server, local_host.frontdesk, local_host.plan_check; from pathlib import Path; Path('web/index.html').read_bytes()"
CMD ["python","-m","uvicorn","server:create_app","--factory","--loop","asyncio","--host","0.0.0.0","--port","8000","--no-proxy-headers","--no-access-log"]
