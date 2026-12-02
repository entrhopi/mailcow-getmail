FROM alpine:3.21

WORKDIR /app

ARG UID=2999
ARG GID=2999
# Build stamp logged at startup (Dockerfiles/getmail_imap2lmtp.py: read_build_version).
# 'docker compose build' cannot run git - the build context is this directory and carries no
# .git - so the stamp has to come in as a build arg. .github/workflows/release.yml passes the
# release tag (or the commit sha); a local build can pass `--build-arg GETMAIL_BUILD="$(git
# describe --always --dirty --tags)"`. A plain 'docker compose build' leaves the default
# 'unknown' and the log says so.
ARG GETMAIL_BUILD=unknown

# python3 venv: https://pythonspeed.com/articles/activate-virtualenv-dockerfile/

ENV VIRTUAL_ENV=/opt/venv

RUN apk add --update --no-cache python3 py3-pip py3-virtualenv tzdata \
    && python3 -m venv $VIRTUAL_ENV \
    && addgroup -g $GID -S appuser \
    && adduser  -u $UID -S appuser -G appuser

ENV PATH="$VIRTUAL_ENV/bin:$PATH"

# Pinned: the script relies on imapclient's SocketTimeout (>= 2.1) and on humanfriendly's
# parse_size; an unpinned install lets a future release break the container at build time.
RUN pip install imapclient==4.3.0 humanfriendly==10.0

# Still root here, so the stamp file can be created in /app before USER appuser, and it is
# world-readable straight away (the script reads it as appuser).
RUN echo "$GETMAIL_BUILD" > /app/buildinfo && chmod 644 /app/buildinfo

USER appuser

COPY ./getmail_imap2lmtp.py .
CMD [ "python","-u", "/app/getmail_imap2lmtp.py" ]
