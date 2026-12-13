from django.db import IntegrityError
from rest_framework import viewsets
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.metadata import SimpleMetadata
from rest_framework.response import Response
from rest_framework.views import exception_handler

TEAM = ("admin", "team", "sales", "service", "technician", "delivery")
SALES = ("admin", "team", "sales")
SERVICE = ("admin", "team", "service", "technician", "delivery")


def require(user, *roles):
    if user.userRole not in roles:
        raise PermissionDenied()


def ensure(condition, message):
    if not condition:
        raise ValidationError(message)


def envelope(data, msg="OK", ok=True):
    return {
        "data": data,
        "response": {"n": int(ok), "msg": msg, "status": "success" if ok else "error"},
    }


def errors(exc, context):
    if isinstance(exc, IntegrityError):
        return Response(envelope([], "Duplicate or conflicting data", False), 409)
    response = exception_handler(exc, context)
    if response is not None:
        d = response.data
        msg = (
            d.get("detail", "Please check the submitted fields")
            if isinstance(d, dict)
            else d[0]
            if isinstance(d, list) and d
            else "Invalid input"
        )
        response.data = envelope(d, str(msg), False)
    return response


class ActionMetadata(SimpleMetadata):
    def determine_actions(self, request, view):
        # Custom actions like login select their form from the submitted payload.
        if view.serializer_class is None:
            return {}
        return super().determine_actions(request, view)


class API(viewsets.GenericViewSet):
    metadata_class = ActionMetadata

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.method in ("POST", "PATCH", "PUT"):
            ensure(isinstance(request.data, dict), "Expected an object")

    def finalize_response(self, request, response, *args, **kwargs):
        if isinstance(response, Response) and response.status_code < 400:
            response.data = envelope(response.data)
            if response.status_code == 204:
                response.status_code = 200
        return super().finalize_response(request, response, *args, **kwargs)
