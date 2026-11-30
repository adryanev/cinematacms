import json
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, override_settings
from django.utils import timezone

from files import tasks
from files.models import EncodeProfile, Encoding, chunk_groups_awaiting_merge
from files.tests.helpers import create_test_media, create_test_user

LOST = timedelta(seconds=settings.PENDING_STATE_STALE + 60)
QUEUED = timedelta(seconds=settings.PENDING_STATE_STALE - 60)


class EncodingRowsMixin:
    def setUp(self):
        self.media = create_test_media(create_test_user(), video_height=1080, media_file="original/source.mp4")
        self.profile = EncodeProfile.objects.create(name="h264-720", extension="mp4", codec="h264", resolution=720)

    def _encoding(self, dispatched_ago=timedelta(0), **fields):
        fields = {"status": "pending", "task_dispatched": True, **fields}
        encoding = Encoding.objects.create(media=self.media, profile=self.profile, **fields)
        # update_date is auto_now, so only a queryset update can backdate it
        Encoding.objects.filter(pk=encoding.pk).update(update_date=timezone.now() - dispatched_ago)
        return encoding


class RecoverLostPendingEncodingsTests(EncodingRowsMixin, TestCase):
    """A message lost before a worker reserved it leaves its row 'pending' and dispatched for good."""

    def setUp(self):
        super().setUp()
        queue_patch = patch.object(tasks.encode_media, "apply_async")
        self.encode_queue = queue_patch.start()
        self.addCleanup(queue_patch.stop)

    def _queued_encoding_ids(self):
        return [call.kwargs["args"][2] for call in self.encode_queue.call_args_list]

    def test_requeues_a_lost_encode_once(self):
        lost = self._encoding(LOST)

        result = tasks.recover_lost_pending_encodings()
        tasks.dispatch_deferred_encodings()
        tasks.recover_lost_pending_encodings()
        tasks.dispatch_deferred_encodings()

        self.assertEqual(self._queued_encoding_ids(), [lost.id])
        lost.refresh_from_db()
        self.assertEqual((lost.status, lost.task_dispatched), ("pending", True))
        self.assertEqual(
            result, {"outcome": "succeeded", "reason_code": "none", "processed": 1, "changed": 1, "failed": 0}
        )

    def test_leaves_an_encode_dispatched_within_the_queue_wait_alone(self):
        queued = self._encoding(QUEUED)

        result = tasks.recover_lost_pending_encodings()
        tasks.dispatch_deferred_encodings()

        self.encode_queue.assert_not_called()
        self.assertTrue(Encoding.objects.get(pk=queued.pk).task_dispatched)
        self.assertEqual(result["processed"], 0)

    def test_dispatch_restarts_the_queue_wait_of_a_long_deferred_encode(self):
        deferred_for_days = self._encoding(timedelta(days=3), task_dispatched=False)

        tasks.dispatch_deferred_encodings()
        result = tasks.recover_lost_pending_encodings()

        self.assertEqual(self._queued_encoding_ids(), [deferred_for_days.id])
        self.assertEqual(result["processed"], 0)

    def test_leaves_a_deferred_encode_to_the_drain(self):
        deferred = self._encoding(LOST, task_dispatched=False)

        result = tasks.recover_lost_pending_encodings()

        self.assertEqual(result["processed"], 0)
        self.assertFalse(Encoding.objects.get(pk=deferred.pk).task_dispatched)

    def test_leaves_started_and_finished_encodes_alone(self):
        for status in ("running", "success", "fail"):
            self._encoding(LOST, status=status)

        result = tasks.recover_lost_pending_encodings()

        self.assertEqual(result["processed"], 0)
        self.assertFalse(Encoding.objects.filter(task_dispatched=False).exists())

    def test_requeues_at_most_the_per_run_cap_oldest_first(self):
        cap = tasks.LOST_PENDING_ENCODINGS_PER_RUN
        newest = self._encoding(LOST)
        older = [self._encoding(LOST + timedelta(minutes=cap - index)) for index in range(cap)]

        first_run = tasks.recover_lost_pending_encodings()

        self.assertEqual(first_run["changed"], cap)
        self.assertEqual(
            set(Encoding.objects.filter(task_dispatched=False).values_list("id", flat=True)),
            {encoding.id for encoding in older},
        )
        self.assertEqual(tasks.recover_lost_pending_encodings()["changed"], 1)
        self.assertFalse(Encoding.objects.get(pk=newest.pk).task_dispatched)

    def test_requeues_a_lost_chunk_as_the_same_chunk_without_merging_its_group(self):
        chunk_paths = ["/tmp/00_source.mkv", "/tmp/01_source.mkv"]
        chunks_info = json.dumps(dict.fromkeys(chunk_paths, "md5"))
        self._encoding(
            LOST,
            status="success",
            chunk=True,
            chunk_file_path=chunk_paths[0],
            chunks_info=chunks_info,
            media_file="encoded/00_source.mp4",
        )
        lost_chunk = self._encoding(LOST, chunk=True, chunk_file_path=chunk_paths[1], chunks_info=chunks_info)

        tasks.recover_lost_pending_encodings()
        self.assertEqual(chunk_groups_awaiting_merge(), [])
        tasks.dispatch_deferred_encodings()

        self.encode_queue.assert_called_once()
        call = self.encode_queue.call_args
        self.assertEqual(call.kwargs["args"][2], lost_chunk.id)
        self.assertEqual(call.kwargs["kwargs"], {"force": True, "chunk": True, "chunk_file_path": chunk_paths[1]})


@patch("files.tasks.produce_ffmpeg_commands", return_value=[])
class EncodeDeliveryTests(EncodingRowsMixin, TestCase):
    """Only the message of a row's latest dispatch, or a retry of it, encodes the row."""

    def setUp(self):
        super().setUp()
        queue_patch = patch.object(tasks.encode_media, "apply_async")
        self.encode_queue = queue_patch.start()
        self.addCleanup(queue_patch.stop)

    def _deliver(self, encoding_id, task_id):
        return tasks.encode_media.apply(
            args=[self.media.friendly_token, self.profile.id, encoding_id, "url"], task_id=task_id
        ).result

    def _dispatch_from_the_drain(self):
        tasks.dispatch_deferred_encodings()
        return self.encode_queue.call_args.kwargs.get("task_id")

    def _lose_and_recover(self, encoding):
        Encoding.objects.filter(pk=encoding.pk).update(update_date=timezone.now() - LOST)
        tasks.recover_lost_pending_encodings()

    def test_a_recovered_encode_is_encoded_by_its_resent_message_only(self, commands):
        encoding = self._encoding(task_dispatched=False)
        original_task_id = self._dispatch_from_the_drain()
        self._lose_and_recover(encoding)
        resent_task_id = self._dispatch_from_the_drain()

        self._deliver(encoding.id, original_task_id)
        commands.assert_not_called()
        self._deliver(encoding.id, resent_task_id)

        commands.assert_called_once()
        encoding.refresh_from_db()
        self.assertEqual((encoding.status, encoding.task_id), ("fail", resent_task_id))

    @override_settings(MAX_USER_CONCURRENT_ENCODES=1)
    def test_the_original_message_of_a_recovered_encode_does_not_run_over_the_users_cap(self, commands):
        recovered = self._encoding(task_dispatched=False)
        original_task_id = self._dispatch_from_the_drain()
        self._lose_and_recover(recovered)
        other_profile = EncodeProfile.objects.create(name="h264-480", extension="mp4", codec="h264", resolution=480)
        slot_taker = Encoding.objects.create(media=self.media, profile=other_profile, task_dispatched=False)
        self.assertTrue(self.media._dispatch_encoding(slot_taker, other_profile, force=True))

        self._deliver(recovered.id, original_task_id)

        commands.assert_not_called()
        recovered.refresh_from_db()
        self.assertEqual((recovered.status, recovered.task_dispatched), ("pending", False))

    def test_a_message_whose_send_raised_does_not_start_the_deferred_row(self, commands):
        self.encode_queue.side_effect = ConnectionError("broker unavailable")
        from_the_drain = self._encoding(task_dispatched=False)
        failed_drain_task_id = self._dispatch_from_the_drain()
        from_an_upload = Encoding.objects.create(media=self.media, profile=self.profile, task_dispatched=False)
        self.assertFalse(self.media._dispatch_encoding(from_an_upload, self.profile, force=True))
        failed_upload_task_id = self.encode_queue.call_args.kwargs.get("task_id")

        for encoding, task_id in ((from_the_drain, failed_drain_task_id), (from_an_upload, failed_upload_task_id)):
            self._deliver(encoding.id, task_id)

            commands.assert_not_called()
            encoding.refresh_from_db()
            self.assertEqual((encoding.status, encoding.task_dispatched), ("pending", False))

    def test_a_message_dispatched_before_task_ids_were_recorded_encodes_its_row(self, commands):
        encoding = self._encoding()

        self._deliver(encoding.id, "original")

        encoding.refresh_from_db()
        self.assertEqual((encoding.status, encoding.task_id), ("fail", "original"))

    def test_a_message_dispatched_before_task_ids_were_recorded_does_not_start_a_recovered_row(self, commands):
        encoding = self._encoding(LOST)
        tasks.recover_lost_pending_encodings()

        self._deliver(encoding.id, "original")

        commands.assert_not_called()
        encoding.refresh_from_db()
        self.assertEqual((encoding.status, encoding.task_dispatched), ("pending", False))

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
        queued_past_the_running_stale_limit = timedelta(seconds=settings.RUNNING_STATE_STALE + 60)
        encoding = self._encoding(queued_past_the_running_stale_limit, task_id="original")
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

    def test_a_started_encode_counts_toward_the_rate_limits_even_if_a_dispatch_marked_it_deferred(self, commands):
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
