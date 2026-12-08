"""Domain errors for the thin-archive packager.

Every expected failure is a :class:`PackagingError` carrying a structured
``location`` (an archive offset / record / filesystem path) so the API can
report *where* the problem is instead of failing opaquely.
"""

from __future__ import annotations

from typing import Any


class PackagingError(Exception):
    """Base class for all expected, user-facing packaging failures."""

    code = "packaging_error"
    http_status = 422

    def __init__(
        self,
        message: str,
        location: dict[str, Any] | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.location = location or {}
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "location": self.location,
                "details": self.details,
            }
        }


class RequestValidation(PackagingError):
    code = "bad_request"
    http_status = 400


class PathSafety(PackagingError):
    code = "path_outside_build_root"
    http_status = 422


class ArchiveMagic(PackagingError):
    code = "archive_bad_magic"
    http_status = 422


class ArchiveTruncated(PackagingError):
    code = "archive_truncated"
    http_status = 422


class ArchiveHeader(PackagingError):
    code = "archive_bad_member_record"
    http_status = 422


class ArchiveFormat(PackagingError):
    code = "archive_format_error"
    http_status = 422


class ObjectInvalid(PackagingError):
    """A thin member / entry is not an ordinary relocatable C object."""

    code = "object_invalid"
    http_status = 422


class RequiredObjectMissing(PackagingError):
    code = "required_object_missing"
    http_status = 422
