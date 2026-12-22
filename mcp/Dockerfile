FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt constraints.txt ./
# Direct dependencies are declared in requirements.txt; constraints.txt is the exact accepted baseline.
# The diff fails the build if the installed set differs from the lock in any way (missing, extra, or other version).
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt \
    && pip list --format=freeze | grep -viE '^(pip|setuptools|wheel)==' | tr 'A-Z_' 'a-z-' | LC_ALL=C sort > /tmp/installed.lock \
    && grep -vE '^[[:space:]]*(#|$)' constraints.txt | tr 'A-Z_' 'a-z-' | LC_ALL=C sort | diff -u - /tmp/installed.lock \
    && rm -f /tmp/installed.lock

COPY server.py common.py allowed_hosts.py ./
COPY tools/ ./tools/

RUN useradd -r -u 10001 -d /app docsmcp
USER docsmcp

EXPOSE 8049
CMD ["python", "server.py"]
