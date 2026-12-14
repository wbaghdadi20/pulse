# restic copies the dumps off-site (docs/adr/0052-offsite-backups.md): the release
# binary for the build's architecture, checked against the sha256 of the release's
# signed SHA256SUMS. Only the stage of the target architecture is built.
ARG TARGETARCH

FROM scratch AS restic-amd64
ADD --checksum=sha256:0ccd9fa7885074a24603b051e01bf9bd8b5e45d6a1791e9d9887e9e9372107f7 \
    https://github.com/restic/restic/releases/download/v0.20.0/restic_0.20.0_linux_amd64.bz2 /restic.bz2

FROM scratch AS restic-arm64
ADD --checksum=sha256:1188daded239bccb5952a01d2ad33e77a0d3dc34f9d9fc1e7fdda618d44938ef \
    https://github.com/restic/restic/releases/download/v0.20.0/restic_0.20.0_linux_arm64.bz2 /restic.bz2

FROM restic-${TARGETARCH} AS restic

# The same Postgres major version as the postgres service: pg_dump refuses a newer
# server, and its dumps are read by the same pg_restore.
FROM postgres:16@sha256:ce81150802644ddfac1db4da9e63be6f2a3818aa6ee98a7a28838aeea65dc37a

# Python for backup.py (standard library only), pytest for its own tests, ssh for
# restic's sftp: repositories. The official image lags Debian's security fixes,
# hence the upgrade (docs/adr/0043).
RUN apt-get update \
    && apt-get upgrade --yes \
    && apt-get install --yes --no-install-recommends python3 python3-pytest openssh-client \
    && rm -rf /var/lib/apt/lists/*

RUN --mount=type=bind,from=restic,source=/restic.bz2,target=/tmp/restic.bz2 \
    python3 -c "import bz2, shutil; shutil.copyfileobj(bz2.open('/tmp/restic.bz2'), open('/usr/local/bin/restic', 'wb'))" \
    && chmod 0755 /usr/local/bin/restic \
    && restic version

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTEST_ADDOPTS="-p no:cacheprovider"

# The dumps' volume: a new named volume takes this owner and mode, so only the
# postgres user (uid 999) can open it.
RUN mkdir /backups && chown postgres:postgres /backups && chmod 700 /backups

WORKDIR /app
COPY backup.py test_backup.py ./

USER postgres
# postgres:16 stops with SIGINT, Postgres's fast shutdown; backup.py ends cleanly on
# SIGTERM.
STOPSIGNAL SIGTERM
CMD ["python3", "backup.py", "serve"]
