# Small official Python image (Debian "slim": no compilers or docs).
FROM python:3.12-slim

# Python and pip settings: no .pyc files, unbuffered output for CI logs,
# no pip download cache in the image, no "new pip version" warnings.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# git is needed for --repo and --context-revision (read-only git commands).
# Clean the apt lists in the same layer so they don't stay in the image.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Exact versions of the runtime libraries, installed before the code is copied,
# so editing the code doesn't reinstall them (Docker layer cache).
COPY requirements.lock ./
RUN pip install -r requirements.lock

# Now the project itself; --no-deps because the libraries are already installed.
COPY pyproject.toml README.md ./
COPY pipelinedoctor ./pipelinedoctor
RUN pip install --no-deps .

# A normal user and a folder it owns, so `run` can write .pipelinedoctor/
# (attempt logs and state.db) without root.
RUN useradd --create-home doctor \
 && mkdir /work \
 && chown doctor:doctor /work
USER doctor
WORKDIR /work

# `docker run image analyze build.log` runs `pipelinedoctor analyze build.log`;
# with no arguments it shows the help.
ENTRYPOINT ["pipelinedoctor"]
CMD ["--help"]
