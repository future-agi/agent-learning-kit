"""Public exception types raised by Future AGI evaluation and protect SDK APIs."""

from fi._alk_internal.utils.errors import (
    DatasetNotFoundError,
    EvaluationBadRequestError,
    EvaluationBatchDenied,
    EvaluationRefused,
    FileNotFoundException,
    InvalidAdditionalHeaders,
    InvalidAuthError,
    InvalidValueType,
    MissingAuthError,
    MissingRequiredConfigForEvalTemplate,
    MissingRequiredKey,
    SDKException,
    UnsupportedFileType,
)

__all__ = [
    "DatasetNotFoundError",
    "EvaluationBadRequestError",
    "EvaluationBatchDenied",
    "EvaluationRefused",
    "FileNotFoundException",
    "InvalidAdditionalHeaders",
    "InvalidAuthError",
    "InvalidValueType",
    "MissingAuthError",
    "MissingRequiredConfigForEvalTemplate",
    "MissingRequiredKey",
    "SDKException",
    "UnsupportedFileType",
]
