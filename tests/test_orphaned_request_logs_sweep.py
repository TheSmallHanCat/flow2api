import json
import os
import tempfile
import unittest

from src.core.database import Database
from src.core.models import RequestLog


class TestOrphanedRequestLogsSweep(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmpdir.name, "test_sweep.db")
        self.db = Database(db_path=self.db_path, pool_connections=True)
        await self.db.init_db()

    async def asyncTearDown(self):
        await self.db.close()
        self._tmpdir.cleanup()

    async def test_overlapping_startup_preserves_active_request(self):
        log_id = await self.db.add_request_log(
            RequestLog(
                operation="generate_video",
                status_code=102,
                duration=0,
                status_text="rendering_frames",
            )
        )
        other = Database(db_path=self.db_path, pool_connections=True)
        try:
            self.assertEqual(await other.fail_orphaned_request_logs(), 0)
            await other.init_db()
            self.assertEqual((await other.get_log_detail(log_id))["status_code"], 102)
            await self.db.update_request_log(
                log_id, status_code=200, status_text="completed"
            )
            self.assertEqual((await other.get_log_detail(log_id))["status_code"], 200)
        finally:
            await other.close()

    async def test_no_sweep_without_a_service_pool(self):
        await self.db.close()
        standalone = Database(db_path=self.db_path)
        log_id = await standalone.add_request_log(
            RequestLog(operation="generate_image", status_code=102, duration=0)
        )
        self.assertEqual(await standalone.fail_orphaned_request_logs(), 0)
        self.assertEqual((await standalone.get_log_detail(log_id))["status_code"], 102)

    async def test_sweeps_only_orphaned_102_rows_and_preserves_completed_logs(self):
        id_json = await self.db.add_request_log(
            RequestLog(
                token_id=None,
                operation="generate_image",
                request_body="{}",
                response_body=json.dumps({"model": "imagen-4", "status": "processing"}),
                status_code=102,
                duration=1.2,
                status_text="rendering_frames",
                progress=40,
            )
        )
        id_plain = await self.db.add_request_log(
            RequestLog(
                token_id=None,
                operation="generate_video",
                request_body="{}",
                response_body="not-json",
                status_code=102,
                duration=0.5,
                status_text="uploading",
                progress=10,
            )
        )
        id_done = await self.db.add_request_log(
            RequestLog(
                token_id=None,
                operation="generate_image",
                request_body="{}",
                response_body=json.dumps({"status": "ok"}),
                status_code=200,
                duration=3.4,
                status_text="done",
                progress=100,
            )
        )

        await self.db.close()
        self.db = Database(db_path=self.db_path, pool_connections=True)
        swept = await self.db.fail_orphaned_request_logs()
        self.assertEqual(swept, 2)

        row_json = await self.db.get_log_detail(id_json)
        self.assertIsNotNone(row_json)
        self.assertEqual(row_json["status_code"], 503)
        self.assertEqual(row_json["status_text"], "interrupted_by_restart")
        parsed_json = json.loads(row_json["response_body"])
        self.assertEqual(parsed_json["model"], "imagen-4")
        self.assertEqual(parsed_json["interrupted_stage"], "rendering_frames")
        self.assertEqual(parsed_json["status"], "failed")
        self.assertEqual(parsed_json["status_text"], "interrupted_by_restart")
        self.assertIn("restarted", parsed_json["error"].lower())

        row_plain = await self.db.get_log_detail(id_plain)
        self.assertIsNotNone(row_plain)
        self.assertEqual(row_plain["status_code"], 503)
        self.assertEqual(row_plain["status_text"], "interrupted_by_restart")
        parsed_plain = json.loads(row_plain["response_body"])
        self.assertEqual(parsed_plain["interrupted_stage"], "uploading")
        self.assertEqual(parsed_plain["status"], "failed")

        row_done = await self.db.get_log_detail(id_done)
        self.assertIsNotNone(row_done)
        self.assertEqual(row_done["status_code"], 200)
        self.assertEqual(row_done["status_text"], "done")

        # Idempotent on subsequent restarts
        await self.db.close()
        self.assertEqual(await self.db.fail_orphaned_request_logs(), 0)


if __name__ == "__main__":
    unittest.main()
