FROM python:3.12-slim-bookworm

ARG SINGBOX_VERSION=1.14.10
ARG TARGETARCH

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTEST_ADDOPTS="-p no:cacheprovider"

WORKDIR /app

COPY scripts/install_singbox.py /tmp/install_singbox.py
RUN python /tmp/install_singbox.py "$SINGBOX_VERSION" "${TARGETARCH:-amd64}" && rm /tmp/install_singbox.py

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .
