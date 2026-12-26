# restic copies the dumps off-site (docs/adr/0052-offsite-backups.md): its release's
# source, checked against the sha256 of the release's signed SHA256SUMS, built with
# restic's own build script for the target architecture, with a newer Go and
# golang.org/x/net than its release binary has (docs/adr/0043). `go get` moves a
# module down as well as up: drop it when a restic release requires that version.
FROM --platform=$BUILDPLATFORM golang:1.27.5-alpine@sha256:8a75a689dd0c842764e6df05ff6d8a06fd2c2824f3668352f747bef28e6b39fa AS restic
ARG TARGETOS
ARG TARGETARCH
ADD --checksum=sha256:7def5bbe05e62640f7b030b865b6f304701fd876f7836f5a6a603b56e1f4e30a \
    https://github.com/restic/restic/releases/download/v0.20.0/restic-0.20.0.tar.gz /restic.tar.gz
WORKDIR /src
RUN tar -xzf /restic.tar.gz --strip-components=1 \
    && go get golang.org/x/net@v0.64.0 \
    && go run build.go --goos "$TARGETOS" --goarch "$TARGETARCH" --output /restic
# The licences restic's binary must travel with (docs/THIRD_PARTY.md): restic's, Go's
# standard library's, and those of every module go mod vendor takes, each under its
# module path.
RUN go mod vendor \
    && mkdir -p /licenses/go /licenses/modules \
    && cp LICENSE /licenses/ \
    && cp "$(go env GOROOT)/LICENSE" /licenses/go/ \
    && cd vendor \
    && find . -type f \( -iname 'licen[cs]e*' -o -iname 'copying*' -o -iname 'notice*' \) \
        | tar -cf - -T - | tar -xf - -C /licenses/modules

# The same Postgres major version as the postgres service: pg_dump refuses a newer
# server, and its dumps are read by the same pg_restore.
FROM postgres:16@sha256:8c56a5f8982cf54400049fdfa1887ac6c3894f9a3c2e1c96646a69a7b9751084

# Python for backup.py (standard library only), pytest for its own tests, ssh for
# restic's sftp: repositories. The official image lags Debian's security fixes,
# hence the upgrade (docs/adr/0043).
RUN apt-get update \
    && apt-get upgrade --yes \
    && apt-get install --yes --no-install-recommends python3 python3-pytest openssh-client \
    && rm -rf /var/lib/apt/lists/*

COPY --from=restic --chmod=0755 /restic /usr/local/bin/restic
COPY --from=restic /licenses /usr/share/doc/restic
RUN restic version

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTEST_ADDOPTS="-p no:cacheprovider"

# The dumps' volume: a new named volume takes this owner and mode, so only the
# postgres user (uid 999) can open it.
RUN mkdir /backups && chown postgres:postgres /backups && chmod 700 /backups
# The status file's volume: read by api, which runs as another user.
RUN mkdir /backup-status && chown postgres:postgres /backup-status && chmod 755 /backup-status

WORKDIR /app
COPY backup.py test_backup.py ./

USER postgres
# postgres:16 stops with SIGINT, Postgres's fast shutdown; backup.py ends cleanly on
# SIGTERM.
STOPSIGNAL SIGTERM
CMD ["python3", "backup.py", "serve"]
