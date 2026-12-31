# Backup image (week 12 Task 4): pg_dump/pg_restore 16, age and boto3, plus the backup scripts.
# Built from the `deploy` directory: compose.prod.yml (service `backup`) and
# compose.restore-test.yml. The official postgres:16 image gives client tools of the same major
# version as the server; Debian bookworm packages give age (1.1) and boto3, so no pip and no
# AWS CLI download. The database server inside this image never starts.
FROM postgres:16-bookworm
RUN apt-get update \
    && apt-get install -y --no-install-recommends age python3-boto3 tzdata \
    && rm -rf /var/lib/apt/lists/*
COPY backup.sh restore.sh backup-loop.sh backup-health.sh /opt/ustoiman-backup/
COPY backup/s3_backup.py backup/ping.py /opt/ustoiman-backup/backup/
RUN chmod 0755 /opt/ustoiman-backup/*.sh
ENV PATH="/opt/ustoiman-backup:$PATH"
# The image's docker-entrypoint.sh would set up a server; the scripts need none of it.
ENTRYPOINT []
USER postgres
WORKDIR /tmp
CMD ["backup-loop.sh"]
