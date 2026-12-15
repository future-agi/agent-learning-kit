"""
Base validator interface for structured output validation.
"""

from abc import ABC, abstractmethod
from typing import Any, Dict, List
from ..types import ValidationResult, ValidationError, ValidationMode


class BaseValidator(ABC):
    """Abstract base class for format validators."""

    format_name: str = "unknown"

    @abstractmethod
    def validate_syntax(self, content: str) -> ValidationResult:
        """
        Validate syntax only (is it parseable?).

        Returns:
            ValidationResult with syntax_valid set
        """
        pass

    @abstractmethod
    def validate_schema(
        self,
        content: str,
        schema: Dict[str, Any],
        mode: ValidationMode = ValidationMode.COERCE,
    ) -> ValidationResult:
        """
        Validate against a schema.

        Args:
            content: Raw string content
            schema: Schema to validate against
            mode: Validation strictness

        Returns:
            ValidationResult with full validation details
        """
        pass

    @abstractmethod
    def parse(self, content: str) -> Any:
        """
        Parse content into Python object.

        Raises:
            ValueError: If content cannot be parsed
        """
        pass

    def compare(
        self,
        content: str,
        expected: Any,
        mode: ValidationMode = ValidationMode.COERCE,
    ) -> ValidationResult:
        """
        Compare parsed content against expected value.

        Default implementation - can be overridden.
        """
        try:
            parsed = self.parse(content)
        except Exception as e:
            return ValidationResult(
                valid=False,
                syntax_valid=False,
                errors=[ValidationError(
                    path="$",
                    message=str(e),
                    error_type="syntax",
                )]
            )

        errors = self._compare_values(parsed, expected, "$", mode)

        return ValidationResult(
            valid=len(errors) == 0,
            syntax_valid=True,
            errors=errors,
            parsed=parsed,
        )

    @staticmethod
    def _coerce(actual: Any, expected: Any) -> Any:
        """Convert ``actual`` to ``type(expected)`` only when nothing is lost.

        Raises ValueError or TypeError for a lossy or ambiguous conversion,
        such as 100.99 to int, "no" to bool, 1 to bool or a dict to a list.
        """
        target = type(expected)
        if target is str:
            if isinstance(actual, (dict, list)):
                raise TypeError("containers are not coerced to str")
            return str(actual)
        if isinstance(actual, bool):
            raise TypeError("bool is only coerced to str")
        if target is bool:
            text = actual.strip().lower() if isinstance(actual, str) else None
            if text not in ("true", "false"):
                raise ValueError("only 'true' or 'false' coerce to bool")
            return text == "true"
        if target is int:
            if isinstance(actual, float):
                if not actual.is_integer():
                    raise ValueError("non-integral number")
                return int(actual)
            if isinstance(actual, str):
                return int(actual)
        if target is float and isinstance(actual, (int, str)):
            return float(actual)
        # A sequence or mapping keeps its items: a JSON list against an
        # expected tuple, or a dict against a dict subclass, is still compared.
        if isinstance(expected, (list, tuple)) and isinstance(actual, (list, tuple)):
            return target(actual)
        if isinstance(expected, dict) and isinstance(actual, dict):
            return target(actual)
        raise TypeError(f"{type(actual).__name__} is not coerced to {target.__name__}")

    def _compare_values(
        self,
        actual: Any,
        expected: Any,
        path: str,
        mode: ValidationMode,
    ) -> List[ValidationError]:
        """Recursively compare values."""
        errors = []

        # Handle None cases
        if expected is None and actual is None:
            return errors
        if expected is None or actual is None:
            if expected != actual:
                errors.append(ValidationError(
                    path=path,
                    message="Value mismatch (None vs non-None)",
                    error_type="value",
                    expected=expected,
                    actual=actual,
                ))
            return errors

        # Type comparison
        if type(actual) is not type(expected):
            if mode == ValidationMode.STRICT:
                errors.append(ValidationError(
                    path=path,
                    message="Type mismatch",
                    error_type="type",
                    expected=type(expected).__name__,
                    actual=type(actual).__name__,
                ))
                return errors
            elif mode == ValidationMode.COERCE:
                # Try to coerce
                try:
                    actual = self._coerce(actual, expected)
                except (ValueError, TypeError, OverflowError):
                    errors.append(ValidationError(
                        path=path,
                        message=f"Cannot coerce {type(actual).__name__} to {type(expected).__name__}",
                        error_type="type",
                        expected=type(expected).__name__,
                        actual=type(actual).__name__,
                    ))
                    return errors

        # Dict comparison
        if isinstance(expected, dict):
            # Check for missing keys
            for key in expected:
                if key not in actual:
                    errors.append(ValidationError(
                        path=f"{path}.{key}",
                        message="Missing required field",
                        error_type="missing",
                        expected=key,
                    ))
                else:
                    errors.extend(self._compare_values(
                        actual[key], expected[key], f"{path}.{key}", mode
                    ))

            # Check for extra keys in strict mode
            if mode == ValidationMode.STRICT:
                for key in actual:
                    if key not in expected:
                        errors.append(ValidationError(
                            path=f"{path}.{key}",
                            message="Unexpected field",
                            error_type="extra",
                            actual=key,
                        ))

        # List comparison
        elif isinstance(expected, list):
            if len(actual) != len(expected):
                errors.append(ValidationError(
                    path=path,
                    message="Array length mismatch",
                    error_type="length",
                    expected=len(expected),
                    actual=len(actual),
                ))
            else:
                for i, (a, e) in enumerate(zip(actual, expected)):
                    errors.extend(self._compare_values(a, e, f"{path}[{i}]", mode))

        # Scalar comparison
        else:
            if actual != expected:
                errors.append(ValidationError(
                    path=path,
                    message="Value mismatch",
                    error_type="value",
                    expected=expected,
                    actual=actual,
                ))

        return errors
