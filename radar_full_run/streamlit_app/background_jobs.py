from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock, Thread
from time import monotonic

import streamlit as st

ROOT = Path(__file__).resolve().parents[1]


@dataclass
class Job:
    title: str
    started: float = field(default_factory=monotonic)
    lines: list[str] = field(default_factory=list)
    returncode: int | None = None
    finished: float | None = None
    lock: Lock = field(default_factory=Lock)

    def run(self, command: list[str]) -> None:
        returncode = 1
        try:
            with subprocess.Popen(
                command, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"},
            ) as process:
                for line in process.stdout:
                    with self.lock:
                        self.lines.append(line.rstrip())
                returncode = process.wait()
        except OSError as exc:
            with self.lock:
                self.lines.append(f"Не удалось выполнить команду: {exc}")
        finally:
            with self.lock:
                self.returncode = returncode
                self.finished = monotonic()


def is_busy() -> bool:
    job = st.session_state.get("background_job")
    if job is None:
        return False
    with job.lock:
        return job.returncode is None


def start_job(title: str, script: Path, *args: object, trial_run: Path | None = None) -> None:
    if is_busy():
        st.warning("Дождитесь завершения текущей задачи.")
        return
    job = Job(title)
    st.session_state["background_job"] = job
    st.session_state["background_trial_run"] = trial_run
    st.session_state["background_job_handled"] = False
    command = [sys.executable, "-X", "utf8", str(script), *map(str, args)]
    Thread(target=job.run, args=(command,), daemon=True).start()
    st.rerun()


def _sync_job_result(job: Job) -> bool:
    with job.lock:
        returncode = job.returncode
    if returncode is None or st.session_state["background_job_handled"]:
        return False
    trial_run = st.session_state["background_trial_run"]
    if returncode == 0 and trial_run is not None:
        st.session_state["stage1_run_dir"] = trial_run
        st.session_state["selected_run"] = trial_run
    st.session_state["background_job_handled"] = True
    return True


@st.fragment(run_every=1)
def _render_live_job() -> None:
    job = st.session_state["background_job"]
    if _sync_job_result(job):
        st.rerun()
    _render_job(job)


def _render_job(job: Job) -> None:
    with job.lock:
        returncode = job.returncode
        lines = job.lines[-12:] if returncode is None else job.lines.copy()
        elapsed = int((job.finished or monotonic()) - job.started)
    if returncode is None:
        state = f"Выполняется · {elapsed // 60}:{elapsed % 60:02d}"
    else:
        state = "Завершено" if returncode == 0 else "Ошибка"
    with st.expander(f"{job.title} · {state}", expanded=returncode != 0):
        if lines:
            st.code("\n".join(lines), language=None)
        else:
            st.caption("Ожидаем вывод команды…" if returncode is None else state)


def render_job_sidebar() -> None:
    job = st.session_state.get("background_job")
    if job is None:
        return
    _sync_job_result(job)
    if st.session_state["background_job_handled"]:
        _render_job(job)
    else:
        _render_live_job()
