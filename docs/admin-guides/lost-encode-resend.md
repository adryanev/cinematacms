# Resend lost encodes after a broker purge

A worker acknowledges an encode only after it finishes, and Redis keeps the
queues on disk, so a worker crash or a Redis restart leaves the encode's message
in place. Three events still remove a message:

- A deliberate purge of the Celery queues.
- A power loss or a killed Redis. Redis writes the queue to disk once a second,
  so the messages of its last second can be gone.
- A web or worker process that dies between the moment it marks a row
  dispatched and the moment the message reaches Redis, or a worker that dies in
  the moment it takes a message from the queue. Both gaps are a few
  milliseconds wide, and this procedure is their recovery.

What a lost message leaves behind depends on whether a worker had started the
encode:

- An encode that no worker started keeps its row `pending` and dispatched. The
  drain task skips that row, and the row still counts toward
  `MAX_ENCODING_QUEUE_DEPTH` and `MAX_USER_CONCURRENT_ENCODES`. This procedure
  recovers these rows.
- An encode that a worker started has a `running` row. When that worker dies,
  the row stays `running`, and this procedure does not list it. The
  `check_running_states` task encodes it again once the row has been silent for
  `RUNNING_STATE_STALE` (two hours by default).

An empty report from the command therefore shows that no waiting encode was
lost. It does not show that every encode recovered: check for `running` rows
that stopped making progress, and give `check_running_states` its two hours.

Follow this procedure after a purge, after Redis stops uncleanly, and when an
encode stays pending while the workers are idle.

`resend_lost_encodings` finds those rows and sends them again. Run it only while
every Celery worker is stopped, on every host. It reads the queue and the
messages that workers took but did not acknowledge, and a running worker moves
messages between the two while the command reads them. An encode that a running
worker holds can then look lost, and the command sends it a second time.

The command cannot see whether a worker runs. It pings the workers and refuses
to run when one answers, but a worker that is busy, or cut off from Redis, does
not answer. So the command also refuses to run until you pass
`--workers-stopped`. Pass the flag only after you stopped the worker units
yourself and checked every host.

1. Stop every Celery worker, on every host that runs one:

   ```bash
   sudo systemctl stop celery_long celery_short celery_whisper celery_email
   systemctl is-active celery_long celery_short celery_whisper celery_email
   ```

   The second command must print `inactive` four times.

2. Purge the queues, if that is the reason for this procedure.

3. List the lost encodes. Without `--resend` the command changes nothing:

   ```bash
   uv run python manage.py resend_lost_encodings --workers-stopped
   ```

4. Review the list, then resend them:

   ```bash
   uv run python manage.py resend_lost_encodings --workers-stopped --resend
   ```

5. Start the workers:

   ```bash
   sudo systemctl start celery_long celery_short celery_whisper celery_email
   ```

Each resent encode gets a new task id and goes through the normal dispatch. The
output marks each encode `resent` or `deferred`. An encode over a rate limit
stays deferred, and the drain task sends it when a slot frees up. A message of
the old task id that turns up later finds a different id on the row and does
nothing.

The row does not record the priority or the `force` choice of the first
dispatch, so the command cannot repeat them. It works both out again:

- The priority follows from the profile, as it does on every dispatch: the GIF
  preview and the `MINIMUM_RESOLUTIONS_TO_ENCODE` resolutions first, larger
  resolutions later. A resent encode has the priority it had before.
- Every encode is resent with `force`, so it replaces the current rendition of
  its profile when it succeeds. `force` is the default of every dispatch in the
  application. An encode that custom code sent without `force` is resent with
  it.

The command fails without changing anything when it cannot read the broker or
when the queues hold more messages than it reads in one run.
