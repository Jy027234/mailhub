FROM mailhub-api:online-base AS workspace
USER root
COPY --from=core_sdk /pyproject.toml /build/core-sdk/
COPY --from=core_sdk /src/zhiziagent_core_sdk/*.py /build/core-sdk/src/zhiziagent_core_sdk/
RUN python -m pip install --no-cache-dir /build/core-sdk "cryptography==46.0.7" "mailhub[screening]==0.1.0" \
    && python -c "from importlib.metadata import version; assert version('zhiziagent-core-sdk') == '0.1.2'" \
    && python -m pip check
COPY mailhub_online.py browser_auth.py inbox.py pilot_gateway.py /app/
COPY mail_sync.py mail_detail.py online_assistant.py workspace_jobs.py offline.py shared_projects.py /app/
COPY outbox.py ocr.py pilot_check.py /app/
COPY static /app/static
USER nobody
CMD ["uvicorn", "mailhub_online:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers", "--no-access-log"]

FROM workspace AS with-agentctl
USER root
RUN --mount=type=bind,from=agentctl_release,target=/release,ro \
    cd /release && echo "0bf6b03041bd3856dd93a235c1af890eb89f1d3eb5e1a5cdbb4e3eb9baa29680  agentctl_core-0.3.0b8-py3-none-any.whl" | sha256sum -c - \
    && python -m pip install --no-cache-dir ./agentctl_core-0.3.0b8-py3-none-any.whl \
    && python -m pip check
USER nobody

FROM workspace AS default-pilot
