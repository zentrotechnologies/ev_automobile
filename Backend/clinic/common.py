from django.db import IntegrityError
from rest_framework import viewsets
from rest_framework.exceptions import PermissionDenied, ValidationError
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


def error_message(data):
    """Keep the full error payload and summarize its first validation error."""
    if isinstance(data, dict):
        if "detail" in data:
            return error_message(data["detail"])
        if data:
            field, value = next(iter(data.items()))
            message = error_message(value)
            return message if field == "non_field_errors" else f"{field}: {message}"
    elif isinstance(data, list):
        if data:
            return error_message(data[0])
    elif data:
        return str(data)
    return "Please check the submitted fields"


def errors(exc, context):
    if isinstance(exc, IntegrityError):
        return Response(envelope([], "Duplicate or conflicting data", False), 409)
    response = exception_handler(exc, context)
    if response is not None:
        d = response.data
        response.data = envelope(d, error_message(d), False)
    return response


class API(viewsets.GenericViewSet):
    http_method_names = ("get", "post")

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.method == "POST":
            ensure(isinstance(request.data, dict), "Expected an object")

    def finalize_response(self, request, response, *args, **kwargs):
        if isinstance(response, Response):
            code = response.status_code
            if code < 400:
                response.data = envelope(
                    response.data, "Created successfully" if code == 201 else "OK"
                )
            # errors() has already wrapped DRF exceptions. Preserve their error flags.
            if code in {201, 400, 401, 403, 409, 429, 503}:
                response.data["response"]["code"] = code
                response.status_code = 200
                response["Cache-Control"] = "no-store"
            elif code == 204:
                response.status_code = 200
        return super().finalize_response(request, response, *args, **kwargs)
