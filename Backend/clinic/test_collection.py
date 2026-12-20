import json
import os
import re
import tempfile
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.core.management import call_command
from django.test import LiveServerTestCase, override_settings
from rest_framework.test import APIClient


@unittest.skipUnless(
    os.getenv("RUN_NEWMAN"), "Set RUN_NEWMAN to run Postman integration tests"
)
@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class Collection(LiveServerTestCase):
    def test_postman(self):
        from django.core.cache import cache

        cache.clear()
        call_command("seed_demo")
        with patch("User.views.secrets") as random_source:
            random_source.randbelow.return_value = 456789
            response = APIClient().post(
                "/api/user/login", {"email": "rahul@example.com"}
            )
            self.assertEqual(response.status_code, 200)
        runner = settings.BASE_DIR / ".venv/postman/node_modules/newman/bin/newman.js"
        collection = json.loads(
            (settings.BASE_DIR / "EV-Automobile.postman_collection.json").read_text(
                encoding="utf8"
            )
        )

        # The mobile team browses by screen, while the demo alternates between roles.
        def steps(group):
            for item in group["item"]:
                if "item" in item:
                    yield from steps(item)
                else:
                    match = re.match(
                        r"Demo step (\d+)\.", item["request"].get("description", "")
                    )
                    if match:
                        yield int(match[1]), item

        sequence = sorted(steps(collection), key=lambda pair: pair[0])
        self.assertEqual([n for n, _ in sequence], list(range(1, 105)))
        collection["item"] = [item for _, item in sequence]
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        workflow = Path(temp.name) / "workflow.json"
        workflow.write_text(json.dumps(collection), encoding="utf8")
        subprocess.run(
            [
                "node",
                str(runner),
                "run",
                str(workflow),
                "--env-var",
                "preRequestedLoginOtp=true",
                "--env-var",
                "customerEmail=rahul@example.com",
                "--env-var",
                "loginOtp=456789",
                "--env-var",
                "deliveryOtp=123456",
                "--env-var",
                "baseUrl=" + self.live_server_url + "/api",
                "--bail",
                "--reporter-cli-no-assertions",
                "--color",
                "off",
            ],
            check=True,
        )
