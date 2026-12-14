"""Error model: every error response is {"error": {"code", "message", "details"}}.

`code` is a stable machine-readable string clients can branch on; HTTP status gives
the category (400 malformed input, 404 missing resource in the path, 409 conflict with
current state, 422 well-formed request referencing something unusable).
"""
import logging

from django.http import JsonResponse
from pymongo.errors import PyMongoError
from rest_framework import exceptions
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler


class ApiError(Exception):
    status = 400
    code = "BAD_REQUEST"

    def __init__(self, message, details=None, *, status=None, code=None):
        super().__init__(message)
        self.message = message
        self.details = details or {}
        if status is not None:
            self.status = status
        if code is not None:
            self.code = code


class ValidationFailed(ApiError):
    status, code = 400, "VALIDATION_ERROR"


class NotFound(ApiError):
    status = 404


class Conflict(ApiError):
    status = 409


class Unprocessable(ApiError):
    status = 422


def error_body(code, message, details=None):
    return {"error": {"code": code, "message": message, "details": details or {}}}


def exception_handler(exc, context):
    if isinstance(exc, ApiError):
        return Response(error_body(exc.code, exc.message, exc.details), status=exc.status)
    if isinstance(exc, exceptions.ParseError):
        return Response(error_body("MALFORMED_JSON", str(exc.detail)), status=400)
    if isinstance(exc, exceptions.ValidationError):
        return Response(error_body("VALIDATION_ERROR", "Invalid request body.", exc.detail), status=400)
    if isinstance(exc, PyMongoError):
        # Includes a transaction that could not commit within with_transaction's retry
        # window. Nothing was committed, so a client retry is safe (checkout replays).
        logging.getLogger(__name__).exception("database error")
        return Response(error_body("SERVICE_UNAVAILABLE",
                                   "Temporary database failure; retry the request."),
                        status=503, headers={"Retry-After": "1"})
    response = drf_exception_handler(exc, context)
    if response is not None:
        code = getattr(exc, "default_code", "error").upper()
        response.data = error_body(code, str(getattr(exc, "detail", exc)))
    return response


def not_found_view(request, exception=None):
    return JsonResponse(error_body("ROUTE_NOT_FOUND", "No such endpoint."), status=404)


def server_error_view(request):
    return JsonResponse(error_body("INTERNAL_ERROR", "Unexpected server error."), status=500)
