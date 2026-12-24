FROM python:3.11-slim
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
COPY evals ./evals
RUN pip install --no-cache-dir . && useradd -r -u 10001 app
USER app
ENV UA_TRACE=on
CMD ["python", "-m", "unattended.gateway"]
