from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from openctopus_server.errors.codes import ErrorCode
from openctopus_server.errors.exceptions import OpenOctopusError, WorkspaceError

ERROR_STATUS: dict[ErrorCode, int] = {
    ErrorCode.DEVICE_NOT_FOUND: 404,
    ErrorCode.DEVICE_INVALID_REQUEST: 400,
    ErrorCode.DEVICE_NAME_TAKEN: 409,
    ErrorCode.DEVICE_CONFIG_CONFLICT: 409,
    ErrorCode.DEVICE_OFFLINE: 409,
    ErrorCode.DEVICE_PAIRING_CODE_INVALID: 400,
    ErrorCode.DEVICE_PAIRING_CODE_EXPIRED: 410,
    ErrorCode.WORKSPACE_NOT_FOUND: 404,
    ErrorCode.WORKSPACE_PERMISSION_DENIED: 403,
    ErrorCode.WORKSPACE_BLOCKED_PATH: 400,
    ErrorCode.WORKSPACE_SYMLINK_ESCAPE: 403,
    ErrorCode.WORKSPACE_SOFT_LOCKED: 409,
    ErrorCode.WORKSPACE_UPLOAD_TOO_LARGE: 409,
    ErrorCode.WORKSPACE_QUOTA_EXCEEDED: 409,
    ErrorCode.WORKSPACE_FILE_CHANGED: 409,
    ErrorCode.WORKSPACE_INVALID_SKILL_FORMAT: 422,
    ErrorCode.WORKSPACE_FILE_TOO_LARGE_TO_EDIT: 413,
    ErrorCode.WORKSPACE_DIRECTORY_TOO_LARGE: 413,
    ErrorCode.WORKSPACE_STORAGE_UNAVAILABLE: 503,
    ErrorCode.WORKSPACE_STORAGE_ERROR: 503,
    ErrorCode.WORKSPACE_TRANSFER_BUSY: 429,
    ErrorCode.WORKSPACE_TRANSFER_TIMEOUT: 408,
    ErrorCode.WORKSPACE_TRANSFER_INTEGRITY_FAILED: 502,
    ErrorCode.WORKSPACE_INVALID_REQUEST: 400,
    ErrorCode.WORKSPACE_REF_CONFLICT: 409,
    ErrorCode.TOOL_DEVICE_UNREACHABLE: 409,
    ErrorCode.TOOL_DEVICE_BUSY: 429,
    ErrorCode.TOOL_MCP_BUSY: 429,
    ErrorCode.TOOL_EXECUTION_OUTCOME_UNKNOWN: 409,
    ErrorCode.TOOL_PATH_OUTSIDE_WORKSPACE: 403,
    ErrorCode.TOOL_NO_MATCH: 409,
    ErrorCode.TOOL_AMBIGUOUS_EDIT: 409,
    ErrorCode.TOOL_IS_DIRECTORY: 409,
    ErrorCode.TOOL_IS_FILE: 409,
    ErrorCode.TOOL_NOT_A_DIRECTORY: 409,
    ErrorCode.TOOL_INVALID_ARGS: 400,
    ErrorCode.TOOL_INVALID_REGEX: 400,
    ErrorCode.TOOL_INVALID_GLOB: 400,
    ErrorCode.TOOL_INVALID_NOTEBOOK: 400,
    ErrorCode.TOOL_CELL_INDEX_OUT_OF_RANGE: 400,
    ErrorCode.AUTH_UNAUTHORIZED: 401,
    ErrorCode.AUTH_INVALID_CREDENTIALS: 401,
    ErrorCode.AUTH_FORBIDDEN: 403,
    ErrorCode.AUTH_EMAIL_TAKEN: 409,
    ErrorCode.AUTH_LAST_ADMIN_REQUIRED: 409,
    ErrorCode.AUTH_EMAIL_TOKEN_INVALID: 400,
    ErrorCode.AUTH_EMAIL_UNVERIFIED: 403,
    ErrorCode.USER_NOT_FOUND: 404,
    ErrorCode.CONFIG_VALIDATION_FAILED: 400,
    ErrorCode.MCP_SPAWN_FAILED: 422,
    ErrorCode.MCP_MESSAGE_TOO_LARGE: 422,
    ErrorCode.MCP_WITHIN_SERVER_COLLISION: 409,
    ErrorCode.MCP_SCHEMA_COLLISION: 409,
    ErrorCode.MCP_OWNER_SCHEMA_LIMIT: 409,
    ErrorCode.MCP_NAME_RESERVED_BY_SERVER: 409,
    ErrorCode.MCP_SERVER_SCHEMA_LIMIT: 409,
    ErrorCode.MCP_SECRET_TRANSPORT_INSECURE: 409,
    ErrorCode.SERVER_MCP_CONFIG_CONFLICT: 409,
    ErrorCode.CHANNEL_NOT_SUPPORTED: 400,
    ErrorCode.CHANNEL_CONFIG_NOT_FOUND: 404,
    ErrorCode.CHANNEL_CREDENTIALS_INVALID: 400,
    ErrorCode.CHANNEL_CREDENTIALS_UNVERIFIED: 503,
    ErrorCode.CHANNEL_BOT_ALREADY_BOUND: 409,
    ErrorCode.CHANNEL_PAIRING_UNAVAILABLE: 409,
    ErrorCode.CHANNEL_OAUTH_NOT_CONFIGURED: 409,
    ErrorCode.CHANNEL_OAUTH_FAILED: 502,
    ErrorCode.CHANNEL_BINDING_NOT_FOUND: 404,
    ErrorCode.CHANNEL_BINDING_CONFLICT: 409,
    ErrorCode.IDENTITY_LINK_INVALID: 400,
    ErrorCode.IDENTITY_LINK_EXPIRED: 410,
    ErrorCode.IDENTITY_ALREADY_LINKED: 409,
    ErrorCode.IDENTITY_NOT_FOUND: 404,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.INVALID_MESSAGE_CONTENT: 400,
    ErrorCode.INVALID_CURSOR: 400,
    ErrorCode.INVALID_REQUEST: 400,
    ErrorCode.SESSION_INVALID_REQUEST: 400,
    ErrorCode.NETWORK_SSRF_BLOCKED: 422,
    ErrorCode.CRON_INVALID_SCHEDULE: 400,
    ErrorCode.CRON_JOB_NOT_FOUND: 404,
    ErrorCode.TIMEZONE_INVALID: 400,
    ErrorCode.PROVIDER_NOT_CONFIGURED: 503,
    ErrorCode.PROVIDER_UNAVAILABLE: 503,
    ErrorCode.PROVIDER_PROTOCOL_ERROR: 502,
    ErrorCode.CHAT_STREAM_BUSY: 429,
    ErrorCode.SELF_MANAGE_PERMISSION_DENIED: 403,
}


async def openoctopus_error_handler(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, OpenOctopusError)
    status = ERROR_STATUS.get(exc.code, 500)
    if (
        exc.code is ErrorCode.CONFIG_VALIDATION_FAILED
        and (
            (
                request.url.path.startswith("/api/devices/")
                and request.url.path.endswith("/config")
            )
            or request.url.path.startswith("/api/mcp/")
        )
    ):
        status = 422
    return JSONResponse(
        status_code=status,
        content={"code": exc.code.value, "message": exc.message},
        headers=exc.headers if isinstance(exc, WorkspaceError) else None,
    )


def register_error_handler(app: FastAPI) -> None:
    app.add_exception_handler(OpenOctopusError, openoctopus_error_handler)
    app.add_exception_handler(RequestValidationError, message_validation_handler)
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)


async def http_exception_handler(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    del request
    assert isinstance(exc, StarletteHTTPException)
    if exc.status_code == 404:
        return JSONResponse(
            status_code=404,
            content={
                "code": ErrorCode.NOT_FOUND.value,
                "message": "Route not found",
            },
        )
    if exc.status_code == 405:
        return JSONResponse(
            status_code=405,
            content={
                "code": ErrorCode.INVALID_REQUEST.value,
                "message": "Method not allowed",
            },
            headers={"Allow": exc.headers["Allow"]} if exc.headers and "Allow" in exc.headers else None,
        )
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "code": ErrorCode.INVALID_REQUEST.value,
            "message": "Request failed",
        },
        headers=exc.headers,
    )


async def message_validation_handler(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    if request.method == "PATCH" and request.url.path == "/api/me":
        errors = exc.errors()
        if errors and all(
            len(error["loc"]) >= 2
            and error["loc"][0] == "body"
            and error["loc"][1] == "timezone"
            for error in errors
        ):
            return JSONResponse(
                status_code=400,
                content={
                    "code": ErrorCode.TIMEZONE_INVALID.value,
                    "message": "Timezone must be a valid IANA name",
                },
            )
    if request.url.path == "/api/cron" or request.url.path.startswith("/api/cron/"):
        return JSONResponse(
            status_code=400,
            content={
                "code": ErrorCode.CRON_INVALID_SCHEDULE.value,
                "message": "Cron schedule is invalid",
            },
        )
    if request.url.path == "/api/admin/config":
        return JSONResponse(
            status_code=400,
            content={
                "code": ErrorCode.CONFIG_VALIDATION_FAILED.value,
                "message": "Admin configuration is invalid",
            },
        )
    if request.url.path.startswith("/api/mcp/"):
        return JSONResponse(
            status_code=422,
            content={
                "code": ErrorCode.CONFIG_VALIDATION_FAILED.value,
                "message": "Connection configuration is invalid",
            },
        )
    if request.url.path.startswith("/api/devices"):
        return JSONResponse(
            status_code=400,
            content={
                "code": ErrorCode.DEVICE_INVALID_REQUEST.value,
                "message": "Device request is invalid",
            },
        )
    if request.url.path.startswith("/api/workspace"):
        return JSONResponse(
            status_code=400,
            content={
                "code": ErrorCode.WORKSPACE_INVALID_REQUEST.value,
                "message": "Workspace request is invalid",
            },
        )
    is_messages_route = request.url.path.startswith("/api/sessions/") and request.url.path.endswith(
        "/messages"
    )
    if request.method == "POST" and is_messages_route:
        return JSONResponse(
            status_code=400,
            content={
                "code": ErrorCode.INVALID_MESSAGE_CONTENT.value,
                "message": "Message request is invalid",
            },
        )
    if request.method == "GET" and is_messages_route:
        errors = exc.errors()
        query_fields = {"before", "after", "limit"}
        if errors and all(
            len(error["loc"]) >= 2
            and error["loc"][0] == "query"
            and error["loc"][1] in query_fields
            for error in errors
        ):
            return JSONResponse(
                status_code=400,
                content={
                    "code": ErrorCode.INVALID_CURSOR.value,
                    "message": "Message query parameters are invalid",
                },
            )
    if request.method == "PATCH" and request.url.path.startswith("/api/sessions/"):
        return JSONResponse(
            status_code=400,
            content={
                "code": ErrorCode.SESSION_INVALID_REQUEST.value,
                "message": "Session request is invalid",
            },
        )
    return JSONResponse(
        status_code=400,
        content={
            "code": ErrorCode.INVALID_REQUEST.value,
            "message": "Request is invalid",
        },
    )
