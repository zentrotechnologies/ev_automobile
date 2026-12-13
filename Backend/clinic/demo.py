from django.core.management import call_command
from django.db import transaction
from rest_framework.response import Response

from .common import API, ensure, require
from .management.commands.seed_demo import reset


class Demo(API):
    @transaction.atomic
    def reset(self, request):
        require(request.user, "admin")
        ensure(request.data.get("confirm") == "RESET DEMO", "Confirm with RESET DEMO")
        reset()
        call_command("seed_demo")
        return Response({"login_required": True})
