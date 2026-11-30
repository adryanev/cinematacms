import base64
import json
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, override_settings
from django.utils import timezone
from redis.exceptions import ConnectionError as BrokerConnectionError

from cms import celery_app
from cms.redis_telemetry import observability_redis
from files import encode_messages, tasks
from files.models import EncodeProfile, Encoding, chunk_groups_awaiting_merge
from files.tests.helpers import create_test_media, create_test_user

# Longer than any queue wait the recovery could mistake for a publish still in flight
LONG_AGO = timedelta(days=3)
PRIORITY_STEPS = (9, 6, 3, 0)
SUCCEEDED_WITH_NOTHING_LOST = {
    "outcome": "succeeded",
    "reason_code": "none",
    "processed": 0,
    "changed": 0,
    "failed": 0,
}
SKIPPED = {"outcome": "skipped", "reason_code": "dependency_unavailable"}


def encode_message(task_id, args, kwargs=None, priority=0):
    """Build an encode_media message as kombu's Redis transport stores it (kombu 5.6, task protocol 2)."""
    body = json.dumps([args, kwargs or {"force": True}, {"callbacks": None, "errbacks": None}])
    return {
        "body": base64.b64encode(body.encode()).decode(),
        "content-encoding": "utf-8",
        "content-type": "application/json",
        "headers": {"lang": "py", "task": "encode_media", "id": task_id, "retries": 0, "root_id": task_id},
        "properties": {
            "correlation_id": task_id,
            "delivery_info": {"exchange": "", "routing_key": "long_tasks"},
            "priority": priority,
            "body_encoding": "base64",
            "delivery_tag": uuid.uuid4().hex,
        },
    }


class BrokerStub:
    """The broker's Redis: one list per priority step of long_tasks, and the hash of delivered, unacked messages."""

    def __init__(self):
        self.lists = {}
        self.unacked = {}
        self.unreadable = False

    def publish(self, args, kwargs=None, task_id=None, priority=0, **options):
        step = next(step for step in PRIORITY_STEPS if step <= priority)
        name = f"long_tasks\x06\x16{step}" if step else "long_tasks"
        self.lists.setdefault(name, []).insert(0, json.dumps(encode_message(task_id, args, kwargs, priority)))

    def lose_every_message(self):
        self.lists.clear()
        self.unacked.clear()

    def deliver_every_message_to_a_worker(self):
        for name in list(self.lists):
            for message in self.lists.pop(name):
                self.unacked[uuid.uuid4().hex] = json.dumps([json.loads(message), "", "long_tasks"])

    def pipeline(self, transaction=True):
        if self.unreadable:
            raise BrokerConnectionError("broker unavailable")
        if not transaction:
            raise AssertionError("a delivery moves a message between the lists and the hash; read them in one MULTI")
        return _BrokerTransaction(self)


class _BrokerTransaction:
    def __init__(self, broker):
        self.broker = broker
        self.replies = []

    def lrange(self, name, start, end):
        messages = self.broker.lists.get(name, [])
        self.replies.append(messages[start:] if end == -1 else messages[start : end + 1])
        return self

    def hvals(self, name):
        self.replies.append(list(self.broker.unacked.values()) if name == "unacked" else [])
        return self

    def execute(self):
        return self.replies


class WorkersStub:
    """What every worker answers to an inspect broadcast."""

    def __init__(self):
        self.answers = {"long@host": {"active": [], "reserved": [], "scheduled": []}}
        self.on_broadcast = lambda: None

    def inspect(self, timeout=None):
        return self

    def _answers(self, state):
        self.on_broadcast()
        return {worker: states[state] for worker, states in self.answers.items() if state in states} or None

    def active(self):
        return self._answers("active")

    def reserved(self):
        return self._answers("reserved")

    def scheduled(self):
        return self._answers("scheduled")


def worker_request(task_id, encoding):
    return {
        "id": task_id,
        "name": "encode_media",
        "args": [encoding.media.friendly_token, encoding.profile_id, encoding.id, "url"],
        "kwargs": {"force": True},
    }


class EncodingRowsMixin:
    def setUp(self):
        self.media = create_test_media(create_test_user(), video_height=1080, media_file="original/source.mp4")
        self.profile = EncodeProfile.objects.create(name="h264-720", extension="mp4", codec="h264", resolution=720)
        self.broker = BrokerStub()
        self.workers = WorkersStub()
        patches = (
            patch.object(observability_redis, "broker", self.broker),
            patch.object(celery_app.control, "inspect", self.workers.inspect),
            patch.object(tasks.encode_media, "apply_async", side_effect=self.broker.publish),
        )
        for boundary in patches:
            self.addCleanup(boundary.stop)
        self.encode_queue = [boundary.start() for boundary in patches][-1]

    def _encoding(self, **fields):
        """A row as a dispatch before task ids were recorded left it: dispatched, with no task id."""
        fields = {"profile": self.profile, "status": "pending", "task_dispatched": True, **fields}
        return Encoding.objects.create(media=self.media, **fields)

    def _dispatched_encoding(self, **fields):
        encoding = self._encoding(task_dispatched=False, **fields)
        tasks.dispatch_deferred_encodings()
        encoding.refresh_from_db()
        return encoding

    def _sent(self):
        return [(call.kwargs["args"][2], call.kwargs["task_id"]) for call in self.encode_queue.call_args_list]

    def _recover(self):
        # update_date is auto_now, so only a queryset update can backdate a dispatch
        Encoding.objects.filter(status="pending").update(update_date=timezone.now() - LONG_AGO)
        return tasks.recover_lost_pending_encodings()

    def _recover_and_drain(self, rounds):
        results = []
        for _ in range(rounds):
            results.append(self._recover())
            tasks.dispatch_deferred_encodings()
        return results


class RecoverLostPendingEncodingsTests(EncodingRowsMixin, TestCase):
    """A message lost before a worker started it leaves its row 'pending' and dispatched for good."""

    def test_resends_a_lost_encode_once(self):
        lost = self._dispatched_encoding()
        original_task_id = lost.task_id
        self.broker.lose_every_message()

        results = self._recover_and_drain(rounds=3)

        (resent_task_id,) = [task_id for _, task_id in self._sent() if task_id != original_task_id]
        lost.refresh_from_db()
        self.assertEqual((lost.status, lost.task_dispatched, lost.task_id), ("pending", True, resent_task_id))
        self.assertEqual(
            results[0], {"outcome": "succeeded", "reason_code": "none", "processed": 1, "changed": 1, "failed": 0}
        )
        self.assertEqual(results[1:], [SUCCEEDED_WITH_NOTHING_LOST] * 2)

    def test_leaves_an_encode_waiting_in_the_queue_alone_however_long_it_waits(self):
        sent_first = EncodeProfile.objects.create(
            name="h264-minimum", extension="mp4", codec="h264", resolution=settings.MINIMUM_RESOLUTIONS_TO_ENCODE[0]
        )
        queued = [self._dispatched_encoding(), self._dispatched_encoding(profile=sent_first)]
        self.assertEqual(sorted(self.broker.lists), ["long_tasks", "long_tasks\x06\x166"])
        self.encode_queue.reset_mock()

        results = self._recover_and_drain(rounds=3)

        self.assertEqual(self._sent(), [])
        self.assertEqual(
            list(Encoding.objects.order_by("id").values_list("task_id", flat=True)),
            [encoding.task_id for encoding in queued],
        )
        self.assertEqual(results, [SUCCEEDED_WITH_NOTHING_LOST] * 3)

    def test_leaves_an_encode_a_silent_worker_has_reserved_alone(self):
        reserved = self._dispatched_encoding()
        self.broker.deliver_every_message_to_a_worker()
        self.encode_queue.reset_mock()

        results = self._recover_and_drain(rounds=3)

        self.assertEqual(self._sent(), [])
        self.assertEqual(Encoding.objects.get(pk=reserved.pk).task_id, reserved.task_id)
        self.assertEqual(results, [SUCCEEDED_WITH_NOTHING_LOST] * 3)

    def test_leaves_an_encode_a_worker_holds_alone(self):
        for state in ("active", "reserved", "scheduled"):
            with self.subTest(state=state):
                held = self._dispatched_encoding()
                self.broker.lose_every_message()
                request = worker_request(held.task_id, held)
                self.workers.answers["long@host"][state] = [{"request": request} if state == "scheduled" else request]
                self.encode_queue.reset_mock()

                results = self._recover_and_drain(rounds=3)

                self.assertEqual(self._sent(), [])
                self.assertEqual(results, [SUCCEEDED_WITH_NOTHING_LOST] * 3)
                self.workers.answers["long@host"][state] = []
                Encoding.objects.update(status="success")

    def test_leaves_an_encode_alone_when_a_worker_takes_its_message_during_the_check(self):
        taken = self._dispatched_encoding()
        in_flight = dict(self.broker.lists)
        self.broker.lose_every_message()

        def worker_records_the_delivery_after_it_answered():
            self.broker.lists.update(in_flight)
            self.broker.deliver_every_message_to_a_worker()

        self.workers.on_broadcast = worker_records_the_delivery_after_it_answered
        self.encode_queue.reset_mock()

        result = self._recover()

        self.assertEqual(self._sent(), [])
        self.assertEqual(result, SUCCEEDED_WITH_NOTHING_LOST)
        self.assertEqual(Encoding.objects.get(pk=taken.pk).task_id, taken.task_id)

    def test_recovers_nothing_when_the_broker_or_a_worker_cannot_be_read(self):
        lost = self._dispatched_encoding()
        self.encode_queue.reset_mock()

        def no_worker_answers():
            self.workers.answers = {}

        def a_worker_answers_one_broadcast_only():
            self.workers.answers["short@host"] = {"active": []}

        def the_broadcast_fails():
            self.workers.on_broadcast = self._raise_broker_unavailable

        def the_broker_is_unreadable():
            self.broker.unreadable = True

        def the_broker_holds_an_entry_that_is_not_a_message():
            self.broker.lists["long_tasks"] = ["not a kombu message"]

        def the_broker_holds_an_encode_message_with_an_unreadable_body():
            message = encode_message("another", ["token", self.profile.id, 0, "url"])
            self.broker.lists["long_tasks"] = [json.dumps({**message, "body": "not base64 json"})]

        def the_queue_is_longer_than_one_run_reads():
            other_task = json.dumps({"headers": {"task": "create_hls", "id": "other"}, "body": ""})
            self.broker.lists["long_tasks"] = [other_task] * (encode_messages.BROKER_MESSAGES_READ_PER_RUN + 1)

        for make_unreadable in (
            no_worker_answers,
            a_worker_answers_one_broadcast_only,
            the_broadcast_fails,
            the_broker_is_unreadable,
            the_broker_holds_an_entry_that_is_not_a_message,
            the_broker_holds_an_encode_message_with_an_unreadable_body,
            the_queue_is_longer_than_one_run_reads,
        ):
            with self.subTest(make_unreadable.__name__):
                self.broker = BrokerStub()
                self.workers = WorkersStub()
                with (
                    patch.object(observability_redis, "broker", self.broker),
                    patch.object(celery_app.control, "inspect", self.workers.inspect),
                ):
                    make_unreadable()
                    result = self._recover()

                self.assertEqual(result, SKIPPED)
                self.assertEqual(self._sent(), [])
                self.assertEqual(Encoding.objects.get(pk=lost.pk).task_id, lost.task_id)

    def _raise_broker_unavailable(self):
        raise BrokerConnectionError("broker unavailable")

    def test_leaves_an_encode_whose_message_is_still_being_published_alone(self):
        self._dispatched_encoding()
        self.broker.lose_every_message()
        self.encode_queue.reset_mock()

        result = tasks.recover_lost_pending_encodings()

        self.assertEqual(self._sent(), [])
        self.assertEqual(result, SUCCEEDED_WITH_NOTHING_LOST)

    def test_leaves_deferred_started_and_finished_encodes_alone(self):
        self._encoding(task_dispatched=False)
        for status in ("running", "success", "fail"):
            self._encoding(status=status, task_id=status)

        result = self._recover()

        self.assertEqual(self._sent(), [])
        self.assertEqual(result, SUCCEEDED_WITH_NOTHING_LOST)

    def test_a_lost_encode_keeps_its_rate_limit_slot_and_stays_out_of_the_drain(self):
        with override_settings(MAX_USER_CONCURRENT_ENCODES=1):
            lost = self._dispatched_encoding()
            waiting_for_the_slot = self._encoding(task_dispatched=False)
            self.broker.lose_every_message()
            self.encode_queue.reset_mock()
            self.encode_queue.side_effect = [BrokerConnectionError("broker unavailable"), None]

            failed_run, resent_run = self._recover_and_drain(rounds=2)

        self.assertEqual([encoding_id for encoding_id, _ in self._sent()], [lost.id, lost.id])
        self.assertEqual(
            failed_run, {"outcome": "failed", "reason_code": "item_errors", "processed": 1, "changed": 0, "failed": 1}
        )
        self.assertEqual(resent_run["changed"], 1)
        self.assertFalse(Encoding.objects.get(pk=waiting_for_the_slot.pk).task_dispatched)
        lost.refresh_from_db()
        self.assertEqual((lost.task_dispatched, lost.task_id), (True, self._sent()[-1][1]))

    def test_resends_at_most_the_per_run_cap_oldest_dispatch_first(self):
        cap = tasks.LOST_PENDING_ENCODINGS_PER_RUN
        lost = [self._encoding(task_id=f"lost-{index}") for index in range(cap + 1)]
        for age, encoding in enumerate(lost):
            Encoding.objects.filter(pk=encoding.pk).update(update_date=timezone.now() - LONG_AGO - timedelta(hours=age))

        first_run = tasks.recover_lost_pending_encodings()

        self.assertEqual(first_run["changed"], cap)
        self.assertEqual([encoding_id for encoding_id, _ in self._sent()], [encoding.id for encoding in lost[:0:-1]])
        self.assertEqual(Encoding.objects.get(pk=lost[0].pk).task_id, "lost-0")

    def test_resends_a_lost_chunk_as_the_same_chunk_without_merging_its_group(self):
        chunk_paths = ["/tmp/00_source.mkv", "/tmp/01_source.mkv"]
        chunks_info = json.dumps(dict.fromkeys(chunk_paths, "md5"))
        self._encoding(
            status="success",
            chunk=True,
            chunk_file_path=chunk_paths[0],
            chunks_info=chunks_info,
            media_file="encoded/00_source.mp4",
        )
        lost_chunk = self._encoding(chunk=True, chunk_file_path=chunk_paths[1], chunks_info=chunks_info, task_id="lost")

        self._recover()

        self.assertEqual(chunk_groups_awaiting_merge(), [])
        self.encode_queue.assert_called_once()
        call = self.encode_queue.call_args
        self.assertEqual(call.kwargs["args"][2], lost_chunk.id)
        self.assertEqual(call.kwargs["kwargs"], {"force": True, "chunk": True, "chunk_file_path": chunk_paths[1]})

    def test_resends_a_lost_encode_dispatched_before_task_ids_were_recorded(self):
        lost = self._encoding()
        other_media = create_test_media(create_test_user(), video_height=1080, media_file="original/other.mp4")
        queued = Encoding.objects.create(media=other_media, profile=self.profile)
        self.broker.publish([other_media.friendly_token, self.profile.id, queued.id, "url"], task_id="never-recorded")

        self._recover_and_drain(rounds=3)

        ((resent_encoding_id, resent_task_id),) = self._sent()
        self.assertEqual(resent_encoding_id, lost.id)
        self.assertEqual(Encoding.objects.get(pk=lost.pk).task_id, resent_task_id)
        self.assertEqual(Encoding.objects.get(pk=queued.pk).task_id, "")


@patch("files.tasks.produce_ffmpeg_commands", return_value=[])
class EncodeDeliveryTests(EncodingRowsMixin, TestCase):
    """Only the message of a row's latest dispatch, or a retry of it, encodes the row."""

    def _deliver(self, encoding_id, task_id):
        return tasks.encode_media.apply(
            args=[self.media.friendly_token, self.profile.id, encoding_id, "url"], task_id=task_id
        ).result

    def _dispatch_from_the_drain(self):
        encoding = self._encoding(task_dispatched=False)
        tasks.dispatch_deferred_encodings()
        return encoding

    def _dispatch_from_an_upload(self):
        encoding = self._encoding(task_dispatched=False)
        self.media._dispatch_encoding(encoding, self.profile, force=True)
        return encoding

    def test_a_resent_encode_is_encoded_by_its_resent_message_only(self, commands):
        encoding = self._dispatched_encoding()
        original_task_id = encoding.task_id
        self.broker.lose_every_message()
        self._recover()
        resent_task_id = self._sent()[-1][1]

        self._deliver(encoding.id, original_task_id)
        commands.assert_not_called()
        self._deliver(encoding.id, resent_task_id)

        commands.assert_called_once()
        encoding.refresh_from_db()
        self.assertEqual((encoding.status, encoding.task_id), ("fail", resent_task_id))

    def test_an_encode_left_in_the_queue_is_encoded_by_its_original_message(self, commands):
        encoding = self._dispatched_encoding()
        self._recover_and_drain(rounds=3)

        self._deliver(encoding.id, encoding.task_id)

        commands.assert_called_once()

    @override_settings(MAX_USER_CONCURRENT_ENCODES=1)
    def test_the_original_message_of_a_resent_encode_does_not_run_over_the_users_cap(self, commands):
        resent = self._dispatched_encoding()
        original_task_id = resent.task_id
        self.broker.lose_every_message()
        self._recover()
        other_profile = EncodeProfile.objects.create(name="h264-480", extension="mp4", codec="h264", resolution=480)
        waiting_for_the_slot = Encoding.objects.create(media=self.media, profile=other_profile, task_dispatched=False)

        self.assertFalse(self.media._dispatch_encoding(waiting_for_the_slot, other_profile, force=True))
        self._deliver(resent.id, original_task_id)

        commands.assert_not_called()
        resent.refresh_from_db()
        self.assertEqual((resent.status, resent.task_dispatched), ("pending", True))

    def test_a_message_whose_send_raised_does_not_start_the_deferred_row(self, commands):
        self.encode_queue.side_effect = BrokerConnectionError("broker unavailable")
        from_the_drain = self._dispatch_from_the_drain()
        from_an_upload = self._dispatch_from_an_upload()

        for encoding, (_, task_id) in zip((from_the_drain, from_an_upload), self._sent(), strict=True):
            self._deliver(encoding.id, task_id)

            commands.assert_not_called()
            encoding.refresh_from_db()
            self.assertEqual((encoding.status, encoding.task_dispatched), ("pending", False))

    def test_a_send_that_raised_late_does_not_undo_a_resend_of_the_row(self, commands):
        def the_job_resends_the_row_while_the_send_stalls(*args, **kwargs):
            self.encode_queue.side_effect = self.broker.publish
            self._recover()
            raise BrokerConnectionError("publish timed out")

        for dispatch in (self._dispatch_from_the_drain, self._dispatch_from_an_upload):
            with self.subTest(dispatch.__name__):
                self.encode_queue.reset_mock()
                self.encode_queue.side_effect = the_job_resends_the_row_while_the_send_stalls

                encoding = dispatch()

                _stalled_send, (_, resent_task_id) = self._sent()
                encoding.refresh_from_db()
                self.assertEqual((encoding.task_dispatched, encoding.task_id), (True, resent_task_id))

    def test_a_send_that_raised_late_does_not_mark_a_started_row_deferred(self, commands):
        def a_worker_starts_the_row_before_the_send_raises(*args, **kwargs):
            self._deliver(kwargs["args"][2], kwargs["task_id"])
            raise BrokerConnectionError("publish timed out")

        for dispatch in (self._dispatch_from_the_drain, self._dispatch_from_an_upload):
            with self.subTest(dispatch.__name__):
                self.encode_queue.reset_mock()
                self.encode_queue.side_effect = a_worker_starts_the_row_before_the_send_raises

                encoding = dispatch()

                ((_, task_id),) = self._sent()
                encoding.refresh_from_db()
                self.assertEqual((encoding.status, encoding.task_dispatched, encoding.task_id), ("fail", True, task_id))

    @override_settings(MAX_USER_CONCURRENT_ENCODES=1)
    def test_a_rate_limited_dispatch_leaves_a_row_the_drain_already_sent_dispatched(self, commands):
        sent_by_the_drain = self._dispatched_encoding()

        self.assertFalse(self.media._dispatch_encoding(sent_by_the_drain, self.profile, force=True))

        self.assertTrue(Encoding.objects.get(pk=sent_by_the_drain.pk).task_dispatched)

    def test_a_message_dispatched_before_task_ids_were_recorded_encodes_its_row(self, commands):
        encoding = self._encoding()
        self.broker.publish([self.media.friendly_token, self.profile.id, encoding.id, "url"], task_id="never-recorded")
        self._recover_and_drain(rounds=3)

        self._deliver(encoding.id, "never-recorded")

        self.assertEqual(self._sent(), [])
        encoding.refresh_from_db()
        self.assertEqual((encoding.status, encoding.task_id), ("fail", "never-recorded"))

    def test_a_message_dispatched_before_task_ids_were_recorded_does_not_start_a_resent_row(self, commands):
        encoding = self._encoding()
        self._recover()

        self._deliver(encoding.id, "never-recorded")

        commands.assert_not_called()
        encoding.refresh_from_db()
        self.assertEqual((encoding.status, encoding.task_dispatched), ("pending", True))

    def test_a_message_for_a_retired_encode_creates_nothing(self, commands):
        retired = self._encoding(task_id="original")
        retired_id = retired.id
        with patch("files.models._schedule_storage_usage_refresh_for_media"):
            retired.delete()
        replacement = self._encoding(task_id="replacement")

        self.assertFalse(self._deliver(retired_id, "original"))

        commands.assert_not_called()
        self.assertEqual(list(Encoding.objects.values_list("id", "status")), [(replacement.id, "pending")])

    def test_a_started_encode_is_not_taken_for_a_dead_worker_before_its_first_save(self, commands):
        encoding = self._encoding(task_id="original")
        Encoding.objects.filter(pk=encoding.pk).update(update_date=timezone.now() - LONG_AGO)
        running_check = {}
        save = Encoding.save

        def run_the_dead_worker_check_before_the_first_save(instance, *args, **kwargs):
            if "result" not in running_check:
                running_check["result"] = None
                running_check["result"] = tasks.check_running_states()
            return save(instance, *args, **kwargs)

        with patch.object(Encoding, "save", run_the_dead_worker_check_before_the_first_save):
            self._deliver(encoding.id, "original")

        self.assertEqual(running_check["result"]["changed"], 0)
        commands.assert_called_once()

    def test_a_started_encode_counts_toward_the_rate_limits_even_if_its_row_was_marked_deferred(self, commands):
        encoding = self._encoding(task_dispatched=False, task_id="original")
        counted_while_encoding = []
        commands.side_effect = lambda *args, **kwargs: counted_while_encoding.append(
            Encoding.objects.filter(pk=encoding.pk, status="running", task_dispatched=True).exists()
        )

        self._deliver(encoding.id, "original")

        self.assertEqual(counted_while_encoding, [True])

    def test_a_later_delivery_of_a_started_row_does_nothing(self, commands):
        encoding = self._encoding(status="running", task_id="original")

        result = self._deliver(encoding.id, "requeued")

        self.assertFalse(result)
        encoding.refresh_from_db()
        self.assertEqual((encoding.status, encoding.task_id), ("running", "original"))
        commands.assert_not_called()

    def test_a_redelivery_of_a_finished_row_does_nothing(self, commands):
        for task_id in ("original", "requeued"):
            with self.subTest(task_id=task_id):
                commands.reset_mock()
                encoding = self._encoding(status="success", task_id="original")

                self._deliver(encoding.id, task_id)

                self.assertEqual(Encoding.objects.get(pk=encoding.pk).status, "success")
                commands.assert_not_called()

    def test_a_retry_of_the_task_that_started_the_row_continues(self, commands):
        encoding = self._encoding(status="running", task_id="original")

        self._deliver(encoding.id, "original")

        self.assertEqual(Encoding.objects.get(pk=encoding.pk).status, "fail")
