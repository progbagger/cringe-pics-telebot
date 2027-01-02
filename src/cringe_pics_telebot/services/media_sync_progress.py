from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum, auto


class MediaSyncOperation(Enum):
    list_files = auto()
    download = auto()
    analyze = auto()
    move_duplicates = auto()
    identify_content = auto()
    save_catalog = auto()


@dataclass(frozen=True, slots=True)
class MediaOperationCount:
    processed: int
    total: int


@dataclass(frozen=True, slots=True)
class MediaSyncProgress:
    categories_processed: int
    categories_total: int
    category_name: str | None
    operation: MediaSyncOperation | None
    counts: tuple[tuple[MediaSyncOperation, MediaOperationCount], ...]


type ReportMediaOperation = Callable[[MediaSyncOperation, MediaOperationCount | None], None]
type ReportMediaSync = Callable[[MediaSyncProgress], None]
