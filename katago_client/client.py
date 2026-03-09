from __future__ import annotations

import copy
import json
import os
import queue
import subprocess
import threading
import time
import traceback
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol


RULESETS_ABBR = [
    ("jp", "japanese"),
    ("cn", "chinese"),
    ("ko", "korean"),
    ("aga", "aga"),
    ("tt", "tromp-taylor"),
    ("nz", "new zealand"),
    ("stone_scoring", "stone_scoring"),
]
RULESETS = {from_key: name for abbr, name in RULESETS_ABBR for from_key in [abbr, name]}
KATAGO_EXCEPTION = "KATAGO-INTERNAL-ERROR"
PONDERING_REPORT_DT = 0.25


class MoveLike(Protocol):
    player: str

    def gtp(self) -> str: ...


class AnalysisNodeLike(Protocol):
    nodes_from_root: Sequence["AnalysisNodeLike"]
    moves: Sequence[MoveLike]
    placements: Sequence[MoveLike]
    clear_placements: Sequence[MoveLike]
    next_player: str
    board_size: tuple[int, int]
    komi: float
    ruleset: str | dict
    analysis: dict
    analysis_visits_requested: int


class KataGoClientError(RuntimeError):
    def __init__(self, message: str, code: str | int | None = None):
        super().__init__(message)
        self.code = code


@dataclass(slots=True)
class QueryState:
    callback: Callable | None
    error_callback: Callable | None
    start_time: float
    next_move: MoveLike | None
    node: AnalysisNodeLike | None


class JsonKataGoClient:
    PONDER_KEY = "_kt_continuous"

    def __init__(
        self,
        command: Sequence[str] | str,
        config: dict,
        *,
        logger: Callable[[str, float], None] | None = None,
        on_error: Callable[[str, str | int | None, bool], None] | None = None,
        allow_recovery: bool = True,
        override_settings: dict | None = None,
        auto_start: bool = True,
    ):
        self.command = command
        self.config = config
        self.logger = logger or (lambda _message, _level=0: None)
        self._on_error = on_error or (lambda message, code=None, allow_popup=True: None)
        self.allow_recovery = allow_recovery
        self.override_settings = {"reportAnalysisWinratesAs": "BLACK", **(override_settings or {})}

        self.queries: dict[str, QueryState] = {}
        self.ponder_query = None
        self.query_counter = 0
        self.katago_process = None
        self.base_priority = 0
        self.analysis_thread = None
        self.stderr_thread = None
        self.write_stdin_thread = None
        self.shell = isinstance(command, str)
        self.write_queue = queue.Queue()
        self.thread_lock = threading.Lock()

        if auto_start:
            self.start()

    @staticmethod
    def get_rules(ruleset: str | dict) -> str | dict:
        if isinstance(ruleset, str) and ruleset.strip().startswith("{"):
            try:
                ruleset = json.loads(ruleset)
            except json.JSONDecodeError:
                pass
        if isinstance(ruleset, dict):
            return ruleset
        return RULESETS.get(str(ruleset).lower(), "japanese")

    def on_error(self, message: str, code: str | int | None = None, allow_popup: bool = True):
        self._on_error(message, code, allow_popup and self.allow_recovery)

    def start(self):
        with self.thread_lock:
            self.write_queue = queue.Queue()
            try:
                startupinfo = None
                if hasattr(subprocess, "STARTUPINFO"):
                    startupinfo = subprocess.STARTUPINFO()
                    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                self.katago_process = subprocess.Popen(
                    self.command,
                    startupinfo=startupinfo,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    shell=self.shell,
                    start_new_session=os.name != "nt",
                )
            except (FileNotFoundError, PermissionError, OSError) as exc:
                self.on_error(f"Starting KataGo failed: {exc}", code="start")
                return
            self.analysis_thread = threading.Thread(target=self._analysis_read_thread, daemon=True)
            self.stderr_thread = threading.Thread(target=self._read_stderr_thread, daemon=True)
            self.write_stdin_thread = threading.Thread(target=self._write_stdin_thread, daemon=True)
            self.analysis_thread.start()
            self.stderr_thread.start()
            self.write_stdin_thread.start()

    def on_new_game(self):
        self.base_priority += 1
        if not self.is_idle():
            with self.thread_lock:
                self.write_queue = queue.Queue()
                self.terminate_queries(only_for_node=None, lock=False)
                self.ponder_query = None
                self.queries = {}

    def terminate_queries(self, only_for_node=None, lock=True):
        if lock:
            with self.thread_lock:
                return self.terminate_queries(only_for_node=only_for_node, lock=False)
        for query_id, state in list(self.queries.items()):
            if only_for_node is None or only_for_node is state.node:
                self.terminate_query(query_id)

    def stop_pondering(self):
        pq = self.ponder_query
        if pq:
            self.terminate_query(pq["id"], ignore_further_results=False)
        self.ponder_query = None

    def terminate_query(self, query_id, ignore_further_results=True):
        if query_id is not None:
            self.send_query({"action": "terminate", "terminateId": query_id}, None, None)
            if ignore_further_results:
                self.queries.pop(query_id, None)

    def restart(self):
        self.queries = {}
        self.shutdown(finish=False)
        self.start()

    def check_alive(self, os_error="", exception_if_dead=False, maybe_open_recovery=False):
        ok = self.katago_process and self.katago_process.poll() is None
        if not ok and exception_if_dead:
            if self.katago_process:
                code = self.katago_process.poll()
                message = f"Engine died unexpectedly: {os_error} status {code}"
                if code != 1:
                    self.on_error(message, code, allow_popup=maybe_open_recovery)
                self.katago_process = None
            else:
                self.logger(f"Engine died unexpectedly: {os_error}", 1)
        return ok

    def wait_to_finish(self):
        while self.queries and self.katago_process and self.katago_process.poll() is None:
            time.sleep(0.1)

    def shutdown(self, finish=False):
        process = self.katago_process
        if finish and process:
            self.wait_to_finish()
        if process:
            self.katago_process = None
            process.terminate()
        if finish is not None:
            for thread in [self.write_stdin_thread, self.analysis_thread, self.stderr_thread]:
                if thread:
                    thread.join()

    def is_idle(self):
        return not self.queries and self.write_queue.empty()

    def queries_remaining(self):
        return len(self.queries) + int(not self.write_queue.empty())

    def _read_stderr_thread(self):
        while self.katago_process is not None:
            try:
                line = self.katago_process.stderr.readline()
                if line:
                    if b"Uncaught exception" in line or b"what()" in line:
                        msg = f"KataGo Engine Failed: {line.decode(errors='ignore').strip()}"
                        self.on_error(msg, KATAGO_EXCEPTION)
                        return
                    self.logger(line.decode(errors="ignore").strip(), -0.5)
                elif not self.check_alive(exception_if_dead=True):
                    return
            except Exception as exc:  # noqa: BLE001
                self.logger(f"Exception in reading stderr: {exc}", 1)
                return

    def _analysis_read_thread(self):
        while self.katago_process is not None:
            try:
                line = self.katago_process.stdout.readline().strip()
                if self.katago_process and not line:
                    if not self.check_alive(exception_if_dead=True, maybe_open_recovery=True):
                        return
            except OSError as exc:
                self.check_alive(os_error=str(exc), exception_if_dead=True, maybe_open_recovery=True)
                return

            if not line:
                continue
            if b"Uncaught exception" in line:
                self.on_error(f"KataGo Engine Failed: {line.decode(errors='ignore')}", KATAGO_EXCEPTION)
                return
            try:
                analysis = json.loads(line)
                query_id = analysis.get("id")
                if not query_id:
                    self.logger(f"Error without ID received from KataGo: {analysis}", -1)
                    continue
                if query_id not in self.queries:
                    continue
                state = self.queries[query_id]
                callback = state.callback
                error_callback = state.error_callback
                partial_result = analysis.get("isDuringSearch", False)
                if "error" in analysis:
                    del self.queries[query_id]
                    if error_callback:
                        error_callback(analysis)
                    continue
                if "warning" in analysis or "terminateId" in analysis:
                    continue
                if not partial_result:
                    del self.queries[query_id]
                if callback and not analysis.get("noResults", False):
                    callback(analysis, partial_result)
            except Exception as exc:  # noqa: BLE001
                self.logger(f"Unexpected exception {exc} while processing KataGo output {line}", -1)
                traceback.print_exc()

    def _write_stdin_thread(self):
        while self.katago_process is not None:
            try:
                query, callback, error_callback, next_move, node = self.write_queue.get(block=True, timeout=0.1)
            except queue.Empty:
                continue
            with self.thread_lock:
                process = self.katago_process
                if process is None:
                    return
                if "id" not in query:
                    self.query_counter += 1
                    query["id"] = f"QUERY:{self.query_counter}"

                ponder = query.pop(self.PONDER_KEY, False)
                if ponder:
                    pq = self.ponder_query or {}
                    differences = {
                        key: (pq.get(key), query.get(key))
                        for key in (query.keys() | pq.keys()) - {"id", "maxVisits", "reportDuringSearchEvery"}
                        if pq.get(key) != query.get(key)
                    }
                    if differences:
                        self.stop_pondering()
                        query["maxVisits"] = 10_000_000
                        query["reportDuringSearchEvery"] = PONDERING_REPORT_DT
                        self.ponder_query = query
                    else:
                        continue

                terminate = query.get("action") == "terminate"
                if not terminate:
                    self.queries[query["id"]] = QueryState(callback, error_callback, time.time(), next_move, node)
                try:
                    process.stdin.write((json.dumps(query) + "\n").encode())
                    process.stdin.flush()
                except OSError:
                    return

    def send_query(self, query, callback, error_callback, next_move=None, node=None):
        self.write_queue.put((query, callback, error_callback, next_move, node))

    def build_analysis_query(
        self,
        analysis_node: AnalysisNodeLike,
        *,
        visits: int | None = None,
        analyze_fast: bool = False,
        time_limit=True,
        find_alternatives: bool = False,
        priority: int = 0,
        ponder=False,
        ownership: bool | None = None,
        next_move: MoveLike | None = None,
        extra_settings: dict | None = None,
        include_policy=True,
        report_every: float | None = None,
    ) -> dict | None:
        nodes = analysis_node.nodes_from_root
        moves = [move for node in nodes for move in node.moves]
        initial_stones = [move for node in nodes for move in node.placements]
        clear_placements = [move for node in nodes for move in node.clear_placements]
        if clear_placements:
            return None
        if next_move:
            moves.append(next_move)
        if ownership is None:
            ownership = self.config.get("_enable_ownership", True) and not next_move
        if visits is None:
            visits = self.config["max_visits"]
            if analyze_fast and self.config.get("fast_visits"):
                visits = self.config["fast_visits"]

        size_x, size_y = analysis_node.board_size
        avoid = []
        if find_alternatives:
            avoid = [
                {
                    "moves": list(analysis_node.analysis["moves"].keys()),
                    "player": analysis_node.next_player,
                    "untilDepth": 1,
                }
            ]

        settings = copy.copy(self.override_settings)
        if "wide_root_noise" in self.config:
            settings["wideRootNoise"] = self.config["wide_root_noise"]
        if time_limit and "max_time" in self.config:
            settings["maxTime"] = self.config["max_time"]

        query = {
            "rules": self.get_rules(analysis_node.ruleset),
            "priority": self.base_priority + priority,
            "analyzeTurns": [len(moves)],
            "maxVisits": visits,
            "komi": analysis_node.komi,
            "boardXSize": size_x,
            "boardYSize": size_y,
            "includeOwnership": ownership and not next_move,
            "includeMovesOwnership": ownership and not next_move,
            "includePolicy": include_policy,
            "initialStones": [[move.player, move.gtp()] for move in initial_stones],
            "initialPlayer": analysis_node.initial_player,
            "moves": [[move.player, move.gtp()] for move in moves],
            "overrideSettings": {**settings, **(extra_settings or {})},
            self.PONDER_KEY: ponder,
        }
        if report_every is not None:
            query["reportDuringSearchEvery"] = report_every
        if avoid:
            query["avoidMoves"] = avoid
        return query

    def request_analysis(
        self,
        analysis_node: AnalysisNodeLike,
        callback: Callable,
        error_callback: Callable | None = None,
        visits: int | None = None,
        analyze_fast: bool = False,
        time_limit=True,
        find_alternatives: bool = False,
        priority: int = 0,
        ponder=False,
        ownership: bool | None = None,
        next_move: MoveLike | None = None,
        extra_settings: dict | None = None,
        include_policy=True,
        report_every: float | None = None,
    ):
        query = self.build_analysis_query(
            analysis_node,
            visits=visits,
            analyze_fast=analyze_fast,
            time_limit=time_limit,
            find_alternatives=find_alternatives,
            priority=priority,
            ponder=ponder,
            ownership=ownership,
            next_move=next_move,
            extra_settings=extra_settings,
            include_policy=include_policy,
            report_every=report_every,
        )
        if query is None:
            self.logger(f"Skipping analysis for node with AE commands in path: {analysis_node}", 1)
            return
        self.send_query(query, callback, error_callback, next_move, analysis_node)
        analysis_node.analysis_visits_requested = max(analysis_node.analysis_visits_requested, query["maxVisits"])
