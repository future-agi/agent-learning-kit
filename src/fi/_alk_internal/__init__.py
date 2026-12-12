"""Private HTTP and utility helpers bundled with agent-learning-kit.

Kept under ``fi._alk_internal`` (and without a root ``fi/__init__.py``) so
``agent-learning-kit`` participates as a pure PEP 420 namespace package under
``fi`` and never overwrites ``futureagi``'s ``fi/__init__.py``, ``fi/api``, or
``fi/utils`` when co-installed in the same environment.
"""
