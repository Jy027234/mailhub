# The dependency stage contains the pinned SDKs, never copy any pilot app code.
ARG SDK_IMAGE=mailhub-online:imaging
FROM ${SDK_IMAGE} AS sdk
FROM python:3.12-slim
COPY --from=sdk /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
WORKDIR /srv
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/srv/packages/mailhub/src:/srv/local-host:/srv/apps/hosted
COPY packages/mailhub/src/mailhub/ packages/mailhub/src/mailhub/
COPY apps/bff/src/ apps/bff/src/
COPY local-host/local_host/ local-host/local_host/
COPY apps/hosted/ apps/hosted/
COPY web/ web/
USER 65534:65534
CMD ["python","-m","uvicorn","server:create_app","--factory","--loop","asyncio","--host","0.0.0.0","--port","8000","--no-proxy-headers","--no-access-log"]
