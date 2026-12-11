"""Stage barriers and bounded extraction for the internal queue entry point."""

from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import TypeVar

from pipeline_runtime import CancellationToken, PipelineCancelled


Job = TypeVar("Job")


def run_staged_queue(
    jobs: Sequence[Job],
    *,
    extract: Callable[[Job], None],
    transcribe: Callable[[Job], None],
    finish: Callable[[Job], None],
    extraction_workers: int,
    cancel_token: CancellationToken,
    can_continue: Callable[[Exception], bool],
    prepare_asr: Callable[[Job], None] | None = None,
    release_vad: Callable[[], None] | None = None,
    generate_asr_text: Callable[[Job], None] | None = None,
    release_asr_text: Callable[[], None] | None = None,
    release_asr: Callable[[], None] | None = None,
    translate: Callable[[Job], None] | None = None,
    release_translator: Callable[[], None] | None = None,
) -> list[tuple[Job, Exception]]:
    """Run each stage for eligible jobs, draining all extraction workers before ASR."""
    if extraction_workers not in (1, 2):
        raise ValueError("Expected one or two extraction workers")
    failures: list[tuple[Job, Exception]] = []

    def attempt(operation: Callable[[Job], None], job: Job) -> Exception | None:
        cancel_token.raise_if_cancelled()
        try:
            operation(job)
        except PipelineCancelled:
            raise
        except Exception as exc:
            if not can_continue(exc):
                raise
            return exc
        return None

    ready: set[int] = set()
    remaining = iter(enumerate(jobs))
    with ThreadPoolExecutor(max_workers=extraction_workers) as pool:
        pending: dict[Future[Exception | None], int] = {}

        def submit_next() -> None:
            cancel_token.raise_if_cancelled()
            next_job = next(remaining, None)
            if next_job is not None:
                index, job = next_job
                pending[pool.submit(attempt, extract, job)] = index

        try:
            for _ in range(extraction_workers):
                submit_next()
            while pending:
                done, _ = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
                cancel_token.raise_if_cancelled()
                for future in sorted(done, key=pending.__getitem__):
                    index = pending.pop(future)
                    error = future.result()
                    if error is None:
                        ready.add(index)
                    else:
                        failures.append((jobs[index], error))
                for _ in done:
                    submit_next()
        except BaseException:
            cancel_token.request()
            for future in pending:
                future.cancel()
            raise

    eligible = [jobs[index] for index in sorted(ready)]
    if prepare_asr is not None:
        prepared = []
        try:
            for job in eligible:
                error = attempt(prepare_asr, job)
                if error is None:
                    prepared.append(job)
                else:
                    failures.append((job, error))
        finally:
            if release_vad is not None:
                release_vad()
        eligible = prepared

    if generate_asr_text is not None:
        generated = []
        try:
            for job in eligible:
                error = attempt(generate_asr_text, job)
                if error is None:
                    generated.append(job)
                else:
                    failures.append((job, error))
        finally:
            if release_asr_text is not None:
                release_asr_text()
        eligible = generated

    recognised = []
    try:
        for job in eligible:
            error = attempt(transcribe, job)
            if error is None:
                recognised.append(job)
            else:
                failures.append((job, error))
    finally:
        if release_asr is not None:
            release_asr()

    if translate is not None:
        translated = []
        try:
            for job in recognised:
                error = attempt(translate, job)
                if error is None:
                    translated.append(job)
                else:
                    failures.append((job, error))
        finally:
            if release_translator is not None:
                release_translator()
        recognised = translated

    for job in recognised:
        error = attempt(finish, job)
        if error is not None:
            failures.append((job, error))
    cancel_token.raise_if_cancelled()
    return failures
