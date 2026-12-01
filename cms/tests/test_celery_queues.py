import json
import os
import re
import subprocess
import sys
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

from cms.celery import app
from cms.runtime_config import broker_url_beside_cache

DEPLOY_DIR = Path(settings.BASE_DIR) / "deploy"
WORKER_QUEUE = re.compile(r'^Environment=CELERY_QUEUE="([^"]+)"', re.MULTILINE)


def consumed_queues() -> set[str]:
    queues = set()
    for unit in DEPLOY_DIR.glob("celery_*.service"):
        queues.update(WORKER_QUEUE.findall(unit.read_text()))
    return queues


class CeleryQueueContractTests(SimpleTestCase):
    def test_worker_units_consume_the_queues_the_contract_lists(self):
        self.assertEqual(consumed_queues(), set(settings.OBSERVABILITY_CELERY_QUEUES))

    def test_observability_installer_watches_the_queues_the_contract_lists(self):
        installer = (DEPLOY_DIR / "observability/install.sh").read_text()
        watched = re.search(r"^CELERY_CONSUMED_QUEUES=\(([^)]*)\)", installer, re.MULTILINE).group(1).split()
        self.assertEqual(set(watched), set(settings.OBSERVABILITY_CELERY_QUEUES))

    def test_unrouted_tasks_land_in_a_consumed_queue(self):
        self.assertIn(app.conf.task_default_queue, consumed_queues())

    def test_every_task_with_a_declared_queue_has_a_consumer(self):
        app.loader.import_default_modules()
        for name, task in app.tasks.items():
            declared = getattr(task, "queue", None)
            if declared:
                with self.subTest(task=name):
                    self.assertIn(declared, consumed_queues())

    def test_broker_keeps_the_key_names_the_queue_reader_assumes(self):
        renaming_options = {"global_keyprefix", "unacked_key", "sep", "priority_steps"}
        self.assertEqual(renaming_options & set(app.conf.broker_transport_options), set())


PRINT_REDIS_URLS = (
    "import json; from cms import settings as loaded; "
    "print(json.dumps({'cache': loaded.REDIS_LOCATION, 'broker': loaded.CELERY_BROKER_URL}))"
)


def redis_urls_of_settings_loaded_with(REDIS_LOCATION, CELERY_BROKER_URL="") -> dict:
    """Load the settings module in a fresh interpreter with these Redis URLs.

    An empty broker URL counts as unset, and stops a local .env file from setting one.
    """
    loaded = subprocess.run(
        [sys.executable, "-c", PRINT_REDIS_URLS],
        env={
            **os.environ,
            "SECRET_KEY": "test",
            "REDIS_LOCATION": REDIS_LOCATION,
            "CELERY_BROKER_URL": CELERY_BROKER_URL,
        },
        cwd=settings.BASE_DIR,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if loaded.returncode:
        raise AssertionError(loaded.stderr)
    return json.loads(loaded.stdout)


class BrokerDatabaseTests(SimpleTestCase):
    """Clearing the cache database must not remove the queued tasks, so the broker has a database of its own."""

    def test_the_default_broker_is_the_cache_redis_with_the_next_database(self):
        broker_by_cache = {
            "redis://127.0.0.1:6379/1": "redis://127.0.0.1:6379/2",
            "redis://127.0.0.1:6379": "redis://127.0.0.1:6379/1",
            "redis://127.0.0.1:6379/": "redis://127.0.0.1:6379/1",
            "rediss://:secret@cache.example:6380/3?timeout=5": "rediss://:secret@cache.example:6380/4?timeout=5",
            "redis://127.0.0.1:6379/15": "redis://127.0.0.1:6379/0",
        }
        for cache_url, broker_url in broker_by_cache.items():
            with self.subTest(cache_url=cache_url):
                self.assertEqual(broker_url_beside_cache(cache_url), broker_url)

    def test_a_cache_url_with_no_database_number_in_its_path_gives_no_default_broker(self):
        for cache_url in (
            "unix:///run/redis/redis.sock?db=1",
            "redis://127.0.0.1:6379/cache",
            "redis://127.0.0.1:6379/1?db=3",
        ):
            with self.subTest(cache_url=cache_url), self.assertRaises(ValueError):
                broker_url_beside_cache(cache_url)

    def test_the_broker_defaults_to_a_database_the_cache_does_not_use(self):
        urls = redis_urls_of_settings_loaded_with(REDIS_LOCATION="redis://127.0.0.1:6379/1")

        self.assertEqual(urls, {"cache": "redis://127.0.0.1:6379/1", "broker": "redis://127.0.0.1:6379/2"})

    def test_the_default_broker_never_shares_the_database_of_the_cache(self):
        # Redis serves 16 databases unless its configuration raises the count
        for cache_database in range(40):
            with self.subTest(cache_database=cache_database):
                broker_url = broker_url_beside_cache(f"redis://127.0.0.1:6379/{cache_database}")

                broker_database = int(broker_url.rsplit("/", 1)[1])
                self.assertNotEqual(broker_database, cache_database)
                self.assertIn(broker_database, range(16))

    def test_the_settings_give_the_last_and_the_unnamed_cache_database_another_broker_database(self):
        broker_by_cache = {
            "redis://127.0.0.1:6379/15": "redis://127.0.0.1:6379/0",
            "redis://127.0.0.1:6379": "redis://127.0.0.1:6379/1",
            "redis://127.0.0.1:6379/16": "redis://127.0.0.1:6379/1",
        }
        for cache_url, broker_url in broker_by_cache.items():
            with self.subTest(cache_url=cache_url):
                urls = redis_urls_of_settings_loaded_with(REDIS_LOCATION=cache_url)

                self.assertEqual(urls, {"cache": cache_url, "broker": broker_url})

    def test_an_explicit_broker_url_is_kept(self):
        urls = redis_urls_of_settings_loaded_with(
            REDIS_LOCATION="unix:///run/redis/redis.sock?db=1", CELERY_BROKER_URL="redis://broker.example:6379/1"
        )

        self.assertEqual(urls["broker"], "redis://broker.example:6379/1")

    def test_a_cache_url_that_gives_no_default_broker_stops_the_start_and_names_the_setting(self):
        with self.assertRaisesRegex(AssertionError, "CELERY_BROKER_URL"):
            redis_urls_of_settings_loaded_with(REDIS_LOCATION="unix:///run/redis/redis.sock?db=1")
