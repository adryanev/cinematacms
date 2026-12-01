import base64
import json
import uuid
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.conf import settings
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from redis.exceptions import ConnectionError as BrokerConnectionError

from cms import celery_app
from cms.redis_telemetry import observability_redis
from files import tasks
from files.models import ENCODE_PRIORITY_FIRST, EncodeProfile, Encoding
from files.tests.helpers import create_test_media, create_test_user

PRIORITY_STEPS = (9, 6, 3, 0)


def encode_message(task_id, args, kwargs=None, priority=0, task="encode_media"):
    """Build a task message as kombu's Redis transport stores it (kombu 5.6, task protocol 2)."""
    body = json.dumps([args, kwargs or {"force": True}, {"callbacks": None, "errbacks": None}])
    return {
        "body": base64.b64encode(body.encode()).decode(),
        "content-encoding": "utf-8",
        "content-type": "application/json",
        "headers": {"lang": "py", "task": task, "id": task_id, "retries": 0, "root_id": task_id},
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

    def publish(self, args, kwargs=None, task_id=None, priority=0, task="encode_media", **options):
        step = next(step for step in PRIORITY_STEPS if step <= priority)
        name = f"long_tasks\x06\x16{step}" if step else "long_tasks"
        self.lists.setdefault(name, []).insert(0, json.dumps(encode_message(task_id, args, kwargs, priority, task)))

    def purge(self):
        self.lists.clear()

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


class EncodingRowsMixin:
    def setUp(self):
        # Row ids restart with each test database, while redelivery counts stay in the cache
        cache.clear()
        self.media = create_test_media(create_test_user(), video_height=1080, media_file="original/source.mp4")
        self.profile = EncodeProfile.objects.create(name="h264-720", extension="mp4", codec="h264", resolution=720)
        self.broker = BrokerStub()
        patches = (
            patch.object(observability_redis, "broker", self.broker),
            patch.object(tasks.encode_media, "apply_async", side_effect=self.broker.publish),
        )
        for boundary in patches:
            self.addCleanup(boundary.stop)
        self.encode_queue = [boundary.start() for boundary in patches][-1]

    def _encoding(self, **fields):
        """A row as a dispatch before task ids were recorded left it: dispatched, with no task id."""
        fields = {"profile": self.profile, "status": "pending", "task_dispatched": True, **fields}
        return Encoding.objects.create(media=self.media, **fields)

    def _dispatched_encoding(self, profile=None, media=None):
        encoding = Encoding.objects.create(
            media=media or self.media, profile=profile or self.profile, task_dispatched=False
        )
        tasks.dispatch_deferred_encodings()
        encoding.refresh_from_db()
        return encoding

    def _sent(self):
        return [(call.kwargs["args"][2], call.kwargs["task_id"]) for call in self.encode_queue.call_args_list]


class EncodeTaskAcknowledgementTests(SimpleTestCase):
    """A worker that dies mid-encode leaves the encode's message at the broker instead of losing it."""

    def test_encode_media_is_acknowledged_only_after_it_returns(self):
        self.assertTrue(tasks.encode_media.acks_late)

    def test_encode_media_goes_back_to_the_queue_when_its_worker_process_dies(self):
        self.assertTrue(tasks.encode_media.reject_on_worker_lost)

    def test_a_worker_holds_one_unacknowledged_encode_per_process_for_at_most_a_day(self):
        self.assertEqual(celery_app.conf.worker_prefetch_multiplier, 1)
        self.assertEqual(celery_app.conf.broker_transport_options["visibility_timeout"], 60 * 60 * 24)


@patch("files.tasks.kill_ffmpeg_process")
@patch("files.tasks.produce_ffmpeg_commands", return_value=[])
class EncodeDeliveryTests(EncodingRowsMixin, TestCase):
    """Only the message of a row's latest dispatch encodes the row, and only one copy of it at a time."""

    def _deliver(self, encoding_id, task_id, retries=0):
        return tasks.encode_media.apply(
            args=[self.media.friendly_token, self.profile.id, encoding_id, "url"], task_id=task_id, retries=retries
        ).result

    def _redeliver(self, encoding_id, task_id):
        """Run the task as a worker runs a message the broker restored after the worker holding it lost it."""
        tasks.encode_media.push_request(id=task_id, retries=0, delivery_info={"redelivered": True})
        try:
            return tasks.encode_media.run(self.media.friendly_token, self.profile.id, encoding_id, "url")
        finally:
            tasks.encode_media.pop_request()

    def _dispatch_from_the_drain(self):
        encoding = self._encoding(task_dispatched=False)
        tasks.dispatch_deferred_encodings()
        return encoding

    def _dispatch_from_an_upload(self):
        encoding = self._encoding(task_dispatched=False)
        self.media._dispatch_encoding(encoding, self.profile, force=True)
        return encoding

    def test_a_redelivered_message_takes_over_the_row_its_dead_worker_left_running(self, commands, kill_ffmpeg):
        encoding = self._encoding(status="running", task_id="original", temp_file="/tmp/dead-worker.mp4")

        self._redeliver(encoding.id, "original")

        commands.assert_called_once()
        kill_ffmpeg.assert_called_once_with("/tmp/dead-worker.mp4")
        self.assertEqual(Encoding.objects.get(pk=encoding.pk).status, "fail")

    def test_an_encode_that_keeps_killing_its_worker_is_left_to_the_dead_worker_check(self, commands, kill_ffmpeg):
        encoding = self._encoding(status="running", task_id="original")
        results = []
        commands.side_effect = SystemExit("the worker process dies mid-encode")

        for _ in range(tasks.MAX_REDELIVERED_TAKEOVERS + 1):
            try:
                results.append(self._redeliver(encoding.id, "original"))
            except SystemExit:
                results.append("died")

        self.assertEqual(results, ["died"] * tasks.MAX_REDELIVERED_TAKEOVERS + [False])
        self.assertEqual(Encoding.objects.get(pk=encoding.pk).status, "running")

    def test_a_second_copy_of_a_message_does_nothing_while_the_first_copy_encodes(self, commands, kill_ffmpeg):
        encoding = self._encoding(task_dispatched=False)
        self.media._dispatch_encoding(encoding, self.profile, force=True)
        ((_, task_id),) = self._sent()
        second_copy_results = []
        commands.side_effect = lambda *args, **kwargs: second_copy_results.append(self._deliver(encoding.id, task_id))

        self._deliver(encoding.id, task_id)

        self.assertEqual(second_copy_results, [False])
        commands.assert_called_once()

    def test_a_second_copy_of_a_retry_does_nothing_while_the_retry_encodes(self, commands, kill_ffmpeg):
        encoding = self._encoding(status="running", task_id="original", retries=1)

        self.assertFalse(self._deliver(encoding.id, "original", retries=1))

        commands.assert_not_called()

    def test_a_redelivery_of_a_message_its_retry_replaced_does_nothing(self, commands, kill_ffmpeg):
        encoding = self._encoding(status="running", task_id="original", retries=1)

        self.assertFalse(self._redeliver(encoding.id, "original"))

        commands.assert_not_called()

    def test_a_retry_of_the_task_that_started_the_row_continues(self, commands, kill_ffmpeg):
        encoding = self._encoding(status="running", task_id="original")

        self._deliver(encoding.id, "original", retries=1)

        commands.assert_called_once()
        self.assertEqual(Encoding.objects.get(pk=encoding.pk).status, "fail")

    def test_a_redelivery_leaves_a_row_silent_past_the_dead_worker_check_to_that_check(self, commands, kill_ffmpeg):
        encoding = self._encoding(status="running", task_id="original")
        silent_since = timezone.now() - timedelta(seconds=settings.RUNNING_STATE_STALE + 60)
        Encoding.objects.filter(pk=encoding.pk).update(update_date=silent_since)

        self.assertFalse(self._redeliver(encoding.id, "original"))

        commands.assert_not_called()
        self.assertEqual(Encoding.objects.get(pk=encoding.pk).update_date, silent_since)

    def test_a_redelivery_of_a_finished_row_does_nothing(self, commands, kill_ffmpeg):
        for status in ("success", "fail"):
            with self.subTest(status=status):
                commands.reset_mock()
                encoding = self._encoding(status=status, task_id="original")

                self.assertFalse(self._redeliver(encoding.id, "original"))

                self.assertEqual(Encoding.objects.get(pk=encoding.pk).status, status)
                commands.assert_not_called()

    def test_a_delivery_with_another_task_id_does_nothing(self, commands, kill_ffmpeg):
        for status in ("pending", "running"):
            with self.subTest(status=status):
                commands.reset_mock()
                encoding = self._encoding(status=status, task_id="original")

                self.assertFalse(self._deliver(encoding.id, "superseded"))
                self.assertFalse(self._redeliver(encoding.id, "superseded"))

                encoding.refresh_from_db()
                self.assertEqual((encoding.status, encoding.task_id), (status, "original"))
                commands.assert_not_called()

    def test_a_message_whose_send_raised_does_not_start_the_deferred_row(self, commands, kill_ffmpeg):
        self.encode_queue.side_effect = BrokerConnectionError("broker unavailable")
        from_the_drain = self._dispatch_from_the_drain()
        from_an_upload = self._dispatch_from_an_upload()

        for encoding, (_, task_id) in zip((from_the_drain, from_an_upload), self._sent(), strict=True):
            self._deliver(encoding.id, task_id)

            commands.assert_not_called()
            encoding.refresh_from_db()
            self.assertEqual((encoding.status, encoding.task_dispatched), ("pending", False))

    def test_a_send_that_raised_late_does_not_mark_a_started_row_deferred(self, commands, kill_ffmpeg):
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
    def test_a_rate_limited_dispatch_leaves_a_row_the_drain_already_sent_dispatched(self, commands, kill_ffmpeg):
        sent_by_the_drain = self._dispatched_encoding()

        self.assertFalse(self.media._dispatch_encoding(sent_by_the_drain, self.profile, force=True))

        self.assertTrue(Encoding.objects.get(pk=sent_by_the_drain.pk).task_dispatched)

    def test_a_message_dispatched_before_task_ids_were_recorded_encodes_its_row(self, commands, kill_ffmpeg):
        encoding = self._encoding()

        self._deliver(encoding.id, "never-recorded")

        encoding.refresh_from_db()
        self.assertEqual((encoding.status, encoding.task_id), ("fail", "never-recorded"))

    def test_a_message_for_a_retired_encode_creates_nothing(self, commands, kill_ffmpeg):
        retired = self._encoding(task_id="original")
        retired_id = retired.id
        with patch("files.models._schedule_storage_usage_refresh_for_media"):
            retired.delete()
        replacement = self._encoding(task_id="replacement")

        self.assertFalse(self._deliver(retired_id, "original"))

        commands.assert_not_called()
        self.assertEqual(list(Encoding.objects.values_list("id", "status")), [(replacement.id, "pending")])

    def test_a_started_encode_is_not_taken_for_a_dead_worker_before_its_first_save(self, commands, kill_ffmpeg):
        encoding = self._encoding(task_id="original")
        Encoding.objects.filter(pk=encoding.pk).update(update_date=timezone.now() - timedelta(days=3))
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

    def test_a_started_encode_counts_toward_the_rate_limits_even_if_its_row_was_marked_deferred(
        self, commands, kill_ffmpeg
    ):
        encoding = self._encoding(task_dispatched=False, task_id="original")
        counted_while_encoding = []
        commands.side_effect = lambda *args, **kwargs: counted_while_encoding.append(
            Encoding.objects.filter(pk=encoding.pk, status="running", task_dispatched=True).exists()
        )

        self._deliver(encoding.id, "original")

        self.assertEqual(counted_while_encoding, [True])


class PreviewPriorityTests(EncodingRowsMixin, TestCase):
    """The GIF preview goes out ahead of the video encodes whichever path sends it."""

    def setUp(self):
        super().setUp()
        self.preview = EncodeProfile.objects.create(name="preview", extension="gif", codec="", resolution=480)

    def _sent_priorities(self):
        return {call.kwargs["args"][1]: call.kwargs["priority"] for call in self.encode_queue.call_args_list}

    def test_an_upload_sends_the_preview_first(self):
        self.media.encode(profiles=[self.preview, self.profile])

        self.assertEqual(self._sent_priorities()[self.preview.id], ENCODE_PRIORITY_FIRST)

    def test_a_long_upload_sends_the_preview_first(self):
        self.media.duration = settings.CHUNKIZE_VIDEO_DURATION + 1
        with patch.object(tasks.chunkize_media, "delay"):
            self.media.encode(profiles=[self.preview, self.profile])

        self.assertEqual(self._sent_priorities()[self.preview.id], ENCODE_PRIORITY_FIRST)

    def test_the_drain_sends_a_deferred_preview_first(self):
        self._dispatched_encoding(profile=self.preview)

        self.assertEqual(self._sent_priorities()[self.preview.id], ENCODE_PRIORITY_FIRST)


@patch.object(celery_app.control, "ping", return_value=[])
class ResendLostEncodingsCommandTests(EncodingRowsMixin, TestCase):
    """After a purge with every worker stopped, the operator resends the dispatched encodes whose message is gone."""

    def _run(self, *args):
        out = StringIO()
        call_command("resend_lost_encodings", *args, stdout=out)
        return out.getvalue()

    def _rows(self):
        return list(Encoding.objects.order_by("id").values_list("id", "status", "task_dispatched", "task_id"))

    def test_a_dry_run_lists_the_lost_encodes_and_changes_nothing(self, ping):
        lost = self._dispatched_encoding()
        self.broker.purge()
        self.encode_queue.reset_mock()
        rows_before = self._rows()

        output = self._run()

        self.assertIn(
            f"encoding={lost.id} media={self.media.friendly_token} action=would_resend result=dry_run", output
        )
        self.assertIn("lost=1 resent=0 deferred=0 mode=dry_run", output)
        self.assertEqual(self._rows(), rows_before)
        self.encode_queue.assert_not_called()

    def test_resends_only_the_encodes_with_no_message_at_the_broker(self, ping):
        other_profiles = [
            EncodeProfile.objects.create(
                name=f"h264-{resolution}", extension="mp4", codec="h264", resolution=resolution
            )
            for resolution in (240, 360, 480)
        ]
        delivered_to_a_stopped_worker = self._dispatched_encoding()
        self.broker.deliver_every_message_to_a_worker()
        still_queued = self._dispatched_encoding(profile=other_profiles[0])
        lost = self._dispatched_encoding(profile=other_profiles[1])
        self.broker.lists = {
            name: [message for message in messages if lost.task_id not in message]
            for name, messages in self.broker.lists.items()
        }
        deferred = Encoding.objects.create(media=self.media, profile=other_profiles[2], task_dispatched=False)
        running = self._encoding(status="running", task_id="running-task")
        untouched = [delivered_to_a_stopped_worker, still_queued, deferred, running]
        untouched_before = [row for row in self._rows() if row[0] in {encoding.id for encoding in untouched}]
        self.encode_queue.reset_mock()

        output = self._run("--resend")

        ((resent_id, resent_task_id),) = self._sent()
        self.assertEqual(resent_id, lost.id)
        self.assertNotIn(resent_task_id, {lost.task_id, ""})
        self.assertEqual(Encoding.objects.get(pk=lost.pk).task_id, resent_task_id)
        self.assertEqual([row for row in self._rows() if row[0] != lost.id], untouched_before)
        self.assertIn("lost=1 resent=1 deferred=0 mode=resend", output)

    def test_a_resent_encode_keeps_the_priority_its_upload_sent_it_with(self, ping):
        preview = EncodeProfile.objects.create(name="preview", extension="gif", codec="", resolution=480)
        low = EncodeProfile.objects.create(name="h264-360", extension="mp4", codec="h264", resolution=360)
        self.media.encode(profiles=[preview, low, self.profile])
        uploaded_with = {call.kwargs["args"][1]: call.kwargs["priority"] for call in self.encode_queue.call_args_list}
        self.broker.purge()
        self.encode_queue.reset_mock()

        self._run("--resend")

        resent_with = {call.kwargs["args"][1]: call.kwargs["priority"] for call in self.encode_queue.call_args_list}
        self.assertEqual(resent_with, uploaded_with)
        self.assertEqual(resent_with[preview.id], ENCODE_PRIORITY_FIRST)

    def test_a_resent_chunk_is_sent_as_the_same_chunk(self, ping):
        chunk = self._dispatched_encoding()
        Encoding.objects.filter(pk=chunk.pk).update(chunk=True, chunk_file_path="/media/chunks/01_source.mkv")
        self.broker.purge()
        self.encode_queue.reset_mock()

        self._run("--resend")

        (call,) = self.encode_queue.call_args_list
        self.assertEqual(call.kwargs["args"][2], chunk.id)
        self.assertEqual(
            call.kwargs["kwargs"], {"force": True, "chunk": True, "chunk_file_path": "/media/chunks/01_source.mkv"}
        )

    def test_an_encode_dispatched_before_task_ids_were_recorded_is_matched_by_its_encoding_id(self, ping):
        queued = self._encoding()
        self.broker.publish([self.media.friendly_token, self.profile.id, queued.id, "url"], task_id="never-recorded")
        lost = self._encoding(profile=EncodeProfile.objects.create(name="h264-480", extension="mp4", resolution=480))

        self._run("--resend")

        self.assertEqual([encoding_id for encoding_id, _ in self._sent()], [lost.id])
        self.assertEqual(Encoding.objects.get(pk=queued.pk).task_id, "")

    def test_messages_of_other_long_tasks_do_not_count_as_an_encode(self, ping):
        lost = self._dispatched_encoding()
        self.broker.purge()
        self.broker.publish([self.media.friendly_token], task_id=lost.task_id, task="create_hls")
        self.encode_queue.reset_mock()

        self._run("--resend")

        self.assertEqual([encoding_id for encoding_id, _ in self._sent()], [lost.id])

    @override_settings(MAX_USER_CONCURRENT_ENCODES=1)
    def test_a_lost_encode_over_the_rate_limit_is_left_for_the_drain(self, ping):
        first = self._dispatched_encoding()
        second = self._encoding(
            profile=EncodeProfile.objects.create(name="h264-480", extension="mp4", resolution=480), task_id="lost"
        )
        self.broker.purge()
        self.encode_queue.reset_mock()

        output = self._run("--resend")

        self.assertEqual([encoding_id for encoding_id, _ in self._sent()], [first.id])
        self.assertEqual(Encoding.objects.get(pk=second.pk).task_dispatched, False)
        self.assertIn("lost=2 resent=1 deferred=1 mode=resend", output)

    def test_refuses_while_a_worker_answers(self, ping):
        ping.return_value = [{"long@host": {"ok": "pong"}}]
        self._dispatched_encoding()
        self.broker.purge()
        self.encode_queue.reset_mock()
        rows_before = self._rows()

        for args in ((), ("--resend",)):
            with self.subTest(args=args), self.assertRaisesMessage(CommandError, "long@host"):
                self._run(*args)

        self.assertEqual(self._rows(), rows_before)
        self.encode_queue.assert_not_called()

    def test_refuses_when_the_workers_or_the_broker_cannot_be_read(self, ping):
        self._dispatched_encoding()
        self.broker.purge()
        self.encode_queue.reset_mock()
        rows_before = self._rows()

        def unreadable_broker():
            self.broker.unreadable = True

        def oversized_snapshot():
            self.broker.unreadable = False
            self.broker.lists = {"long_tasks": [json.dumps(encode_message("other", ["token", 1, 1, "url"]))] * 3}

        def ping_fails():
            ping.side_effect = BrokerConnectionError("broker unavailable")

        for make_unreadable in (unreadable_broker, oversized_snapshot, ping_fails):
            with (
                self.subTest(make_unreadable.__name__),
                patch("files.management.commands.resend_lost_encodings.BROKER_MESSAGES_READ", 2),
            ):
                make_unreadable()
                with self.assertRaises((CommandError, BrokerConnectionError)):
                    self._run("--resend")

        self.assertEqual(self._rows(), rows_before)
        self.encode_queue.assert_not_called()
