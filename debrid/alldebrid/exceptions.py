"""AllDebrid-specific exceptions"""

from ..base import DebridProviderError


class AllDebridError(DebridProviderError):
    """Base exception for AllDebrid errors"""
    pass


class AllDebridAPIError(AllDebridError):
    """Exception raised for API-level errors"""
    pass


class AllDebridAuthError(AllDebridError):
    """Exception raised for authentication errors"""
    pass


class AllDebridNotFoundError(AllDebridError):
    """The magnet id is unknown to AllDebrid (already deleted).

    Deliberately not an AllDebridAPIError: make_request retries those, and an
    unknown id will never start existing again."""
    pass
