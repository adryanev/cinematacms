# Resend lost encodes after a broker purge

A worker acknowledges an encode only after it finishes, and Redis keeps the
queues on disk, so a worker crash or a Redis restart leaves the encode's message
in place. A deliberate purge of the Celery queues removes it. Redis writes the
queue to disk once a second, so a power loss or a killed Redis can also drop the
messages of its last second. Follow this procedure after a purge and after
Redis stops uncleanly. Each encode whose message is gone keeps its row `pending` and dispatched. The drain task skips that row, and the
row still counts toward `MAX_ENCODING_QUEUE_DEPTH` and
`MAX_USER_CONCURRENT_ENCODES`.

`resend_lost_encodings` finds those rows and sends them again. Run it only while
every Celery worker is stopped. It reads the queue and the messages that workers
took but did not acknowledge, and a running worker moves messages between the
two while the command reads them. The command refuses to run while any worker
answers a ping.

1. Stop every Celery worker:

   ```bash
   sudo systemctl stop celery_long celery_short celery_whisper celery_email
   ```

2. Purge the queues, if that is the reason for this procedure.

3. List the lost encodes. The default run changes nothing:

   ```bash
   uv run python manage.py resend_lost_encodings
   ```

4. Review the list, then resend them:

   ```bash
   uv run python manage.py resend_lost_encodings --resend
   ```

5. Start the workers:

   ```bash
   sudo systemctl start celery_long celery_short celery_whisper celery_email
   ```

Each resent encode gets a new task id and goes through the normal dispatch, at
the priority its upload used: the GIF preview and the
`MINIMUM_RESOLUTIONS_TO_ENCODE` resolutions first, larger resolutions later. An
encode over a rate limit stays deferred, and the drain task sends it when a slot
frees up. The output marks each encode `resent` or `deferred`. A message of the
old task id that turns up later finds a different id on the row and does
nothing.

The command fails without changing anything when it cannot read the broker or
when the queues hold more messages than it reads in one run.
