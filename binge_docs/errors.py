"""User-facing application errors."""


class BingeDocsError(Exception):
    """Base class for errors that should be shown without a traceback."""


class CatalogError(BingeDocsError):
    """Raised when a documentation catalog cannot be loaded."""


class PageError(BingeDocsError):
    """Raised when a documentation page cannot be loaded or parsed."""


class SourceError(BingeDocsError):
    """Raised when a documentation source URL is invalid."""


class ModelError(BingeDocsError):
    """Raised when speech model assets cannot be prepared."""


class PlaybackError(BingeDocsError):
    """Raised when speech cannot be generated or played."""
