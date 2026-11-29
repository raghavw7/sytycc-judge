FROM docker:27-cli AS docker-cli
FROM python:3.13-slim
WORKDIR /judge
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
COPY runner.py server.py benchmark.py ./
CMD ["python", "server.py"]
