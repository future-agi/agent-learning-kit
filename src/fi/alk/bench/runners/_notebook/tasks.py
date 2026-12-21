"""Bundled 46-task Jupyter Agent prompt pack (36 train / 10 test, Apache-2.0).

Ported from FineEnvs ``00-environments-101/envs/jupyter/core/tasks.py`` (Apache-2.0).

Architecture invariant (INV-2):
- This installed package module ships ONLY task prompts, splits, and metadata
  (``expected_output`` is ``None``).
- Expected outputs are NEVER embedded anywhere under ``src/``. They live outside
  the installable package in ``scripts/notebook_task_answers.json`` and are loaded
  strictly at seal time into the held-out verifier archive (``suite_release.tar.gz``).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..._errors import BenchError

DEFAULT_MAX_TURNS = 10
DEFAULT_GRADER_MODE = "literal"
VALID_GRADER_MODES: frozenset[str] = frozenset({"literal", "normalized"})

JUPYTER_TRAIN_COUNT = 36
JUPYTER_TEST_COUNT = 10


def default_notebook_answers_path() -> Path:
    """Return the repo-root ``scripts/notebook_task_answers.json`` seal-time path."""
    rel = Path("scripts") / "notebook_task_answers.json"
    here = Path(__file__).resolve()
    cwd = Path.cwd().resolve()
    candidates: list[Path] = []
    if len(here.parents) > 6:
        candidates.append(here.parents[6])
    candidates.extend([cwd, *cwd.parents])
    for base in candidates:
        candidate = base / rel
        if candidate.is_file():
            return candidate
    if len(here.parents) > 6:
        return here.parents[6] / rel
    return rel


def load_notebook_task_answers(
    answers_path: str | Path | None = None,
) -> dict[str, str]:
    """Load held-out ``{task_id: expected_output}`` mapping from an external JSON file.

    Raises :class:`BenchError` with code ``notebook_answers_missing`` whenever the
    answers file is absent, unreadable, or malformed.
    """
    path = (
        Path(answers_path).expanduser().resolve()
        if answers_path is not None
        else default_notebook_answers_path()
    )
    if not path.is_file():
        raise BenchError(
            f"notebook_answers_missing: held-out notebook answers file not found at {path}"
        )
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise BenchError(
            f"notebook_answers_missing: failed to read {path}: {exc}"
        ) from exc
    if not isinstance(raw, Mapping):
        raise BenchError(
            f"notebook_answers_missing: expected JSON object in {path}"
        )
    out: dict[str, str] = {}
    for k, v in raw.items():
        tid = str(k).strip()
        if not tid or not isinstance(v, str) or not v.strip():
            raise BenchError(
                f"notebook_answers_missing: invalid answer entry for {k!r} in {path}"
            )
        out[tid] = v
    return out


@dataclass(frozen=True)
class NotebookTask:
    """Single Jupyter Agent task definition.

    ``expected_output`` defaults to ``None`` in the installed package (INV-2) and
    is populated strictly from an external seal-time answers file or held-out
    verifier archive.
    """

    task_id: str
    prompt: str
    expected_output: str | None = None
    split: str = "test"
    grader_mode: str = DEFAULT_GRADER_MODE
    max_turns: int = DEFAULT_MAX_TURNS

    def __post_init__(self) -> None:
        if not str(self.task_id or "").strip():
            raise BenchError("NotebookTask requires a non-empty task_id")
        if not str(self.prompt or "").strip():
            raise BenchError(f"NotebookTask {self.task_id!r} requires a non-empty prompt")
        if self.expected_output is not None and not str(self.expected_output).strip():
            raise BenchError(
                f"NotebookTask {self.task_id!r} requires a non-empty expected_output when set"
            )
        if self.grader_mode not in VALID_GRADER_MODES:
            raise BenchError(
                f"invalid grader_mode {self.grader_mode!r} for task {self.task_id!r}; "
                f"expected one of {sorted(VALID_GRADER_MODES)}"
            )

    @property
    def expected_sha256(self) -> str | None:
        if self.expected_output is None:
            return None
        return hashlib.sha256(self.expected_output.strip().encode("utf-8")).hexdigest()

    def to_agent_visible_dict(self, benchmark_id: str) -> dict[str, Any]:
        """Serialize ONLY agent-visible task fields (INV-2: zero expected_output)."""
        full_prompt = (
            "Solve this task using the stateful Jupyter notebook tools:\n\n"
            f"{self.prompt}\n\n"
            "Execute Python code to verify your work, print the result, and call "
            "final_answer(answer=...) when ready."
        )
        return {
            "task_id": self.task_id,
            "benchmark_id": benchmark_id,
            "split": self.split,
            "domain": "jupyter",
            "prompt": full_prompt,
            "task_prompt": self.prompt,
            "max_turns": int(self.max_turns),
            "grader_mode": self.grader_mode,
            "metadata": {
                "domain": "jupyter",
                "max_turns": int(self.max_turns),
                "grader_mode": self.grader_mode,
            },
        }

    def to_verifier_dict(self) -> dict[str, Any]:
        """Serialize held-out verifier fields stored strictly inside suite_files."""
        if self.expected_output is None or not self.expected_output.strip():
            raise BenchError(
                f"notebook_answers_missing: task {self.task_id!r} has no expected_output loaded"
            )
        return {
            "task_id": self.task_id,
            "expected_output": self.expected_output,
            "expected_sha256": self.expected_sha256,
            "grader_mode": self.grader_mode,
            "max_turns": int(self.max_turns),
            "expected_verdict": "pass",
        }


# All 46 upstream prompts from FineEnvs 00-environments-101/envs/jupyter/core/tasks.py
# (Apache-2.0): indices 0..35 -> train (36), indices 36..45 -> test (10).
# INV-2: ZERO expected outputs are stored here.
_RAW_UPSTREAM_PROMPTS: tuple[str, ...] = (
    "Install the 'sympy' library using pip, then use sympy.isprime to count how many numbers between 900 and 1000 are prime. Print the count.",
    "Install 'scipy' using pip. Generate 500 random numbers from a normal distribution (mean=100, std=15) using numpy seed 0. Use scipy.stats.describe to get the variance. Print the variance rounded to 1 decimal place.",
    "Step 1: Create a CSV file 'employees.csv' with columns name,department,salary and these rows: Alice,Engineering,95000 / Bob,Marketing,72000 / Carol,Engineering,88000 / Dave,Marketing,68000 / Eve,Engineering,102000. Step 2: Read it with pandas. Step 3: Print the average salary in the Engineering department rounded to the nearest integer.",
    'Write a JSON file called \'config.json\' containing {"model": "qwen3", "layers": 36, "hidden_size": 2560}. Then read it back, multiply the hidden_size by the number of layers, and print the result.',
    "Write a function to find all twin prime pairs (primes that differ by 2) less than 100. Print the total number of twin prime pairs found.",
    "Implement the Sieve of Eratosthenes to find all primes up to 200. Then find the largest prime gap (difference between consecutive primes) in that range. Print the largest gap.",
    "Create a 10x10 multiplication table as a numpy array where element [i,j] = (i+1)*(j+1). Print the sum of all elements in the table.",
    "Using numpy with seed 42: generate 100 random integers between 1-100, compute the 25th percentile, 50th percentile (median), and 75th percentile. Print the IQR (75th - 25th percentile) rounded to 1 decimal place.",
    "Create a pandas DataFrame with 50 rows and columns 'x' (integers 1-50) and 'y' (x squared plus a random noise from numpy seed 7, noise = numpy.random.normal(0, 50, 50)). Compute the Pearson correlation between x and y. Print the correlation rounded to 3 decimal places.",
    "Use a shell command to check the Python version, then write a Python script that parses the version string and prints just the major version number (e.g., if Python 3.13.1, print 3).",
    "Try to compute 1/0 in Python. When you get a ZeroDivisionError, catch it and instead compute the factorial of 12. Print the factorial result.",
    "Write a recursive function to compute the nth Fibonacci number. First test it with n=10 (should print 55). Then test with n=30 and print the result.",
    "Calculate the sum of all prime numbers less than 50 and print the result.",
    "Calculate 2^20 and print the result.",
    "Calculate the factorial of 10 and print the result.",
    "Calculate the sum of integers from 1 to 100 and print the result.",
    "Calculate the greatest common divisor of 48 and 180 and print the result.",
    "Calculate how many integers between 1 and 100 are divisible by 3 or 5 and print the count.",
    "Calculate the 20th Fibonacci number (starting from F(1)=1, F(2)=1) and print it.",
    "Calculate the sum of digits of 99999 and print the result.",
    "Count the number of vowels (a, e, i, o, u) in the string 'reinforcement learning' and print the count.",
    "Reverse the string 'hello world' and print the result.",
    "Count the number of unique characters in 'mississippi' and print the count.",
    "Convert 'hello world' to uppercase and print it.",
    "Count the number of words in 'the quick brown fox jumps over the lazy dog' and print the count.",
    "Find the longest word in 'the quick brown fox jumps over the lazy dog' and print it.",
    "Create a numpy array of integers from 1 to 10 inclusive, compute the mean, and print it.",
    "Create a numpy array [1, 4, 9, 16, 25], compute the standard deviation, and print the result rounded to 2 decimal places.",
    "Generate the first 10 square numbers (1, 4, 9, ..., 100) using numpy and print their sum.",
    "Create a 3x3 identity matrix using numpy and print the sum of all its elements.",
    "Calculate the dot product of vectors [1, 2, 3] and [4, 5, 6] using numpy and print the result.",
    "Create a pandas DataFrame with columns 'name' = ['Alice', 'Bob', 'Carol'] and 'score' = [95, 82, 91]. Print the mean of the 'score' column rounded to 1 decimal place.",
    "Create a pandas DataFrame with column 'values' = [10, 20, 30, 40, 50]. Print the sum of the column.",
    "Create a pandas DataFrame with columns A=[1,2,3,4,5] and B=[5,4,3,2,1]. Print the correlation between A and B rounded to 1 decimal place.",
    "Create a pandas Series with values [3, 1, 4, 1, 5, 9, 2, 6]. Print the median.",
    "Create a dictionary with keys 'a'=1, 'b'=2, 'c'=3. Print the sum of all values.",
    "Create a list of the first 10 even numbers (2, 4, ..., 20) and print their sum.",
    "Create a set from the list [1, 2, 2, 3, 3, 3, 4, 4, 4, 4] and print the length of the set.",
    "Sort the list [5, 3, 8, 1, 9, 2, 7, 4, 6] in ascending order and print it.",
    "Check if the number 997 is prime and print True or False.",
    "Count the number of prime numbers between 1 and 100 and print the count.",
    "Find the second largest number in the list [15, 3, 42, 8, 27, 42, 1] and print it.",
    "Convert the decimal number 255 to binary (as a string without '0b' prefix) and print it.",
    "Write the text 'hello from jupyter' to a file called 'test.txt', then read it back and print the contents.",
    "Create a list of numbers from 1 to 20, filter out the odd numbers, square the remaining even numbers, and print the sum.",
    "Create a pandas DataFrame with 3 columns: 'x' = range(1,6), 'y' = [2,4,6,8,10], 'z' = [1,3,5,7,9]. Print the column with the highest sum.",
)


def get_bundled_notebook_tasks(
    *,
    grader_mode: str = DEFAULT_GRADER_MODE,
    max_turns: int = DEFAULT_MAX_TURNS,
    answers: Mapping[str, str] | None = None,
) -> tuple[NotebookTask, ...]:
    """Return all 46 upstream Jupyter tasks (36 train / 10 test).

    By default ``expected_output`` is ``None`` (INV-2). Pass an explicit
    ``answers`` mapping (loaded via :func:`load_notebook_task_answers`) only
    at seal time to attach held-out verifier ground truth.
    """
    if grader_mode not in VALID_GRADER_MODES:
        raise BenchError(
            f"invalid grader_mode {grader_mode!r}; expected one of {sorted(VALID_GRADER_MODES)}"
        )
    tasks: list[NotebookTask] = []
    for idx, prompt in enumerate(_RAW_UPSTREAM_PROMPTS, start=1):
        task_id = f"jupyter-{idx:03d}"
        split = "train" if idx <= JUPYTER_TRAIN_COUNT else "test"
        expected = answers.get(task_id) if answers is not None else None
        tasks.append(
            NotebookTask(
                task_id=task_id,
                prompt=prompt,
                expected_output=expected,
                split=split,
                grader_mode=grader_mode,
                max_turns=max_turns,
            )
        )
    return tuple(tasks)


JUPYTER_TASKS: tuple[NotebookTask, ...] = get_bundled_notebook_tasks()


__all__ = [
    "DEFAULT_GRADER_MODE",
    "DEFAULT_MAX_TURNS",
    "JUPYTER_TASKS",
    "JUPYTER_TEST_COUNT",
    "JUPYTER_TRAIN_COUNT",
    "VALID_GRADER_MODES",
    "NotebookTask",
    "default_notebook_answers_path",
    "get_bundled_notebook_tasks",
    "load_notebook_task_answers",
]
