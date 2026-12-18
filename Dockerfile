# syntax=docker/dockerfile:1
FROM python:3.15-slim AS build
WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip wheel --no-cache-dir --wheel-dir /wheels .

FROM python:3.15-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN useradd --uid 10001 --create-home app && mkdir -p /data && chown app /data
COPY --from=build /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels
# Your own toolkits: either pip-install a package with an entry point, or copy modules in:
# COPY my_toolkits /app/my_toolkits   (and set PYTHONPATH=/app)
USER 10001
EXPOSE 8765 9464
ENTRYPOINT ["mcptemplate", "serve"]
CMD ["--profile", "k8s", "--config", "/etc/mcptemplate/config.yaml"]
