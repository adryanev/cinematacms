"""Find the dispatched encodes whose encode_media message no longer exists anywhere.

A live message waits in a queue list at the broker, then sits in the broker's unacked hash
once a worker took it, then exists only in the memory of the worker that acknowledged it until
the task marks its row running. The broker shows the first two places and a worker's inspect
answer shows the third.
"""

import base64
import json

from kombu.exceptions import KombuError
from redis.exceptions import RedisError

from cms import celery_app
from cms.redis_telemetry import BrokerSnapshotTooLarge, observability_redis

ENCODE_TASK = "encode_media"
ENCODE_QUEUE = "long_tasks"
ENCODING_ID_ARG = 2
# long_tasks also carries create_hls and sprite tasks. A longer queue is not read in full, so nothing is called lost.
BROKER_MESSAGES_READ_PER_RUN = 5000
WORKER_ANSWER_TIMEOUT_SECONDS = 2
UNREADABLE_ENTRY = (ValueError, TypeError, LookupError)


class EncodeMessagesUnknown(Exception):
    """The broker or a worker could not be read in full, so no encode can be called lost."""


def encodings_without_a_message(encodings):
    """Return the given dispatched encodes that have no message at the broker or at a worker.

    A message only moves forward, from the broker to a worker, so the broker is read first:
    a message that left it before the read is with a worker by the time the workers answer.
    A worker can answer before it records a delivery it has already taken, so the broker is
    read once more after the workers.
    """
    missing = _without_a_message_in(_messages_at_the_broker(), encodings)
    if not missing:
        return []
    missing = _without_a_message_in(_messages_at_the_workers(), missing)
    if not missing:
        return []
    return _without_a_message_in(_messages_at_the_broker(), missing)


def _without_a_message_in(messages, encodings):
    task_ids = {task_id for task_id, _ in messages}
    encoding_ids = {encoding_id for _, encoding_id in messages}
    # A row dispatched before dispatch recorded task ids can only be matched by the row id its message carries
    return [
        encoding
        for encoding in encodings
        if (encoding.task_id not in task_ids if encoding.task_id else encoding.id not in encoding_ids)
    ]


def _messages_at_the_broker():
    try:
        payloads = observability_redis.unacknowledged_messages(ENCODE_QUEUE, BROKER_MESSAGES_READ_PER_RUN)
        return [
            (payload["headers"]["id"], _encoding_id(json.loads(base64.b64decode(payload["body"]))[0]))
            for payload in payloads
            if payload["headers"].get("task") == ENCODE_TASK
        ]
    except (RedisError, BrokerSnapshotTooLarge, *UNREADABLE_ENTRY) as error:
        raise EncodeMessagesUnknown(f"the broker could not be read: {error!r}") from error


def _messages_at_the_workers():
    inspect = celery_app.control.inspect(timeout=WORKER_ANSWER_TIMEOUT_SECONDS)
    try:
        answers = [inspect.active(), inspect.reserved(), inspect.scheduled()]
    except (KombuError, RedisError, OSError) as error:
        raise EncodeMessagesUnknown(f"the workers could not be asked: {error!r}") from error
    # Celery cannot say which workers exist. A worker that answered one broadcast and not the next is the only
    # sign that an answer is missing.
    answered = [set(answer or ()) for answer in answers]
    if not answered[0] or answered.count(answered[0]) != len(answered):
        raise EncodeMessagesUnknown(f"the workers did not all answer: {[sorted(names) for names in answered]}")
    try:
        requests = [entry.get("request", entry) for answer in answers for held in answer.values() for entry in held]
        return [
            (request["id"], _encoding_id(request["args"])) for request in requests if request["name"] == ENCODE_TASK
        ]
    except UNREADABLE_ENTRY as error:
        raise EncodeMessagesUnknown(f"a worker's answer could not be read: {error!r}") from error


def _encoding_id(encode_media_args):
    encoding_id = encode_media_args[ENCODING_ID_ARG] if isinstance(encode_media_args, list) else None
    if not isinstance(encoding_id, int):
        raise TypeError(f"encode_media arguments without an encoding id: {encode_media_args!r}")
    return encoding_id
