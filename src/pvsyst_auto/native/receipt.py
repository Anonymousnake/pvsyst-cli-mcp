"""Profile-local launch ledger. A committed reservation precedes any process creation."""

from contextlib import closing, contextmanager
import logging
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from ..domain import (
    Attempt, NativeExecutionPlan, NativeReceipt, VerificationFinding, fingerprint, require,
)
from .materialize import guard_path, inventory
from .windows import UncertainLaunch, check_recovery_lock, track_reservation


@contextmanager
def journal(directory: Path):
    path = directory / "native-attempts.sqlite3"
    for suffix in ("", "-journal", "-wal", "-shm"):
        guard_path(path.with_name(path.name + suffix), within=directory)
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=30)) as database:
        database.row_factory = sqlite3.Row
        database.execute("PRAGMA synchronous=FULL")
        database.executescript("""
            CREATE TABLE IF NOT EXISTS cases (case_id TEXT PRIMARY KEY, budget INTEGER NOT NULL, head TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS requests (request_id TEXT PRIMARY KEY, case_id TEXT NOT NULL,
                binding TEXT NOT NULL, run_id TEXT);
            CREATE TABLE IF NOT EXISTS attempts (sequence INTEGER PRIMARY KEY, launch_id TEXT UNIQUE NOT NULL,
                request_id TEXT NOT NULL, status TEXT NOT NULL, evidence TEXT, checksum TEXT NOT NULL);
        """)
        yield database


def _checksum(previous, binding, launch_id, status, evidence):
    require(re.fullmatch("[a-f0-9]{32}", launch_id), "invalid journal launch ID")
    return fingerprint("native-attempt", previous, binding, launch_id, status, evidence)


def _advance(database, case_id, previous, checksum):
    change = database.execute("UPDATE cases SET head=? WHERE case_id=? AND head=?", (checksum, case_id, previous))
    require(change.rowcount == 1, "attempt journal head conflict")


def _transition(database, row, status, evidence=None):
    checksum = _checksum(row["previous"], row["binding"], row["launch_id"], status, evidence)
    change = database.execute("""UPDATE attempts SET status=?, evidence=?, checksum=?
                                 WHERE launch_id=? AND status=? AND checksum=?""",
                              (status, evidence, checksum, row["launch_id"], row["status"], row["checksum"]))
    require(change.rowcount == 1, "journal transition conflict")
    _advance(database, row["case_id"], row["checksum"], checksum)


def _history(database, case_id):
    case = database.execute("SELECT budget, head FROM cases WHERE case_id=?", (case_id,)).fetchone()
    require(case is not None, "missing journal case")
    previous = fingerprint("native-case", case_id, case["budget"])
    rows = []
    entries = database.execute("""SELECT attempts.*, case_id, binding FROM attempts JOIN requests USING(request_id)
                                  WHERE case_id=? ORDER BY sequence""", (case_id,))
    for row in entries:
        expected = _checksum(previous, row["binding"], row["launch_id"], row["status"], row["evidence"])
        require(row["checksum"] == expected,
                "attempt journal checksum mismatch")
        rows.append(dict(row, previous=previous))
        previous = expected
    require(previous == case["head"], "incomplete attempt journal")
    return rows


def reconcile(database, case_id: str, launch_id: str, *, resumed: bool, evidence_sha256: str) -> None:
    require(type(resumed) is bool and type(evidence_sha256) is str and re.fullmatch("[0-9a-f]{64}", evidence_sha256),
            "independent reconciliation evidence required")
    with database:
        database.execute("BEGIN IMMEDIATE")
        matches = [row for row in _history(database, case_id) if row["launch_id"] == launch_id]
        require(len(matches) == 1 and matches[0]["status"] in ("reserved", "started"), "no pending launch")
        require(resumed or matches[0]["status"] == "reserved", "cannot reverse an observed resume")
        _transition(database, matches[0], "post_start_failure" if resumed else "pre_start_failure", evidence_sha256)


def _recover_stale(database, case_id):
    pending = database.execute("""SELECT launch_id FROM attempts JOIN requests USING(request_id)
                                  WHERE case_id=? AND status IN ('reserved', 'started')""", (case_id,)).fetchone()
    if pending is None:
        return
    # Commit recovery even when the next reservation will exceed the new allowance.
    with database:
        database.execute("BEGIN IMMEDIATE")
        rows = _history(database, case_id)
        require(rows and rows[-1]["launch_id"] == pending["launch_id"]
                and rows[-1]["status"] in ("reserved", "started"), "pending launch changed during recovery")
        directory = Path(database.execute("PRAGMA database_list").fetchone()["file"]).parent
        row = rows[-1]
        check_recovery_lock(directory, row["launch_id"])
        status = "post_start_failure" if row["status"] == "started" else "pre_start_failure"
        evidence = fingerprint("recovered_interrupted", row["status"], row["checksum"])
        _transition(database, row, status, evidence)
    logging.getLogger(__name__).warning("recovered_interrupted launch %s (%s)", row["launch_id"], row["status"])


class Launch:
    def __init__(self, database, case_id, budget, request_id, plan, original, effective):
        self.database = database
        self.case_id = case_id
        self.request_id = request_id
        self.plan = plan
        self.original = original
        self.effective = effective
        self.binding = fingerprint("native-request", case_id, request_id, plan, original, effective)
        self.resumed = False
        self.finished = False
        self.prior = ()
        self.run_id = None
        require(budget is None or type(budget) is int and 0 < budget < 2**63, "invalid launch budget")
        _recover_stale(database, case_id)
        with database:
            database.execute("BEGIN IMMEDIATE")
            # The original budget seeds the immutable checksum chain. Only the caller's
            # current allowance limits new starts. Zero is the seed for an unbounded case.
            initial = budget if budget is not None else 0
            seed = fingerprint("native-case", case_id, initial)
            database.execute("INSERT OR IGNORE INTO cases VALUES (?, ?, ?)", (case_id, initial, seed))
            self._reserve(budget)

    def _reserve(self, budget):
        database = self.database
        database.execute("INSERT OR IGNORE INTO requests VALUES (?, ?, ?, NULL)",
                         (self.request_id, self.case_id, self.binding))
        request = database.execute("SELECT * FROM requests WHERE request_id=?", (self.request_id,)).fetchone()
        require(request["binding"] == self.binding and request["case_id"] == self.case_id,
                "request ID already bound to a different payload")
        rows = _history(database, self.case_id)
        require(not any(row["status"] in ("reserved", "started") for row in rows), "pending launch for this case")
        self.prior = tuple(Attempt(row["launch_id"], row["status"], row["checksum"]) for row in rows
                           if row["request_id"] == self.request_id)
        self.run_id = request["run_id"]
        if self.run_id is not None:
            require(self.prior and self.prior[-1].status == "success", "incomplete receipt journal")
            self.launch_id = self.prior[-1].launch_id
            self.finished = True
            return
        require(not any(item.status == "success" for item in self.prior), "missing sealed run ID")
        spent = sum(row["status"] != "pre_start_failure" for row in rows)
        require(budget is None or spent < budget, "launch budget exhausted")
        self.launch_id = uuid4().hex
        self.previous = database.execute("SELECT head FROM cases WHERE case_id=?", (self.case_id,)).fetchone()[0]
        checksum = _checksum(self.previous, self.binding, self.launch_id, "reserved", None)
        database.execute("INSERT INTO attempts VALUES (NULL, ?, ?, 'reserved', NULL, ?)",
                         (self.launch_id, self.request_id, checksum))
        _advance(database, self.case_id, self.previous, checksum)
        track_reservation(self.launch_id)

    def _current(self):
        rows = _history(self.database, self.case_id)
        require(rows and rows[-1]["launch_id"] == self.launch_id, "reservation lost")
        return rows[-1]

    def started(self) -> None:
        require(not self.resumed and not self.finished, "duplicate process resume")
        self.resumed = True
        try:
            with self.database:
                row = self._current()
                require(row["status"] == "reserved", "missing reservation")
                _transition(self.database, row, "started")
        except Exception as error:
            raise UncertainLaunch("resume accounting failed. Retry after PVsystCLI.exe exits") from error

    def failed(self, error: BaseException) -> None:
        if self.finished or isinstance(error, UncertainLaunch) or not isinstance(error, Exception):
            return
        status = "pre_start_failure"
        if self.resumed:
            status = "timeout" if isinstance(error, TimeoutError) else "post_start_failure"
        with self.database:
            row = self._current()
            require(row["status"] == ("started" if self.resumed else "reserved"), "uncertain journal state")
            _transition(self.database, row, status, fingerprint("native-failure", type(error).__name__))
        self.finished = True

    def seal(self, observations) -> NativeReceipt:
        saved, readback, result_sha256 = observations
        findings = (
            VerificationFinding("dependencies", fingerprint("native-inventory", self.plan.dependencies), "verified"),
            VerificationFinding("saved_model", saved.saved_sha256, "verified"),
            VerificationFinding("intervals", fingerprint("native-intervals", result_sha256, readback), "verified"),
        )
        attempts = self.prior
        if self.run_id is None:
            require(self.resumed and not self.finished, "cannot seal an unstarted process")
            checksum = _checksum(self.previous, self.binding, self.launch_id, "success", result_sha256)
            attempts += (Attempt(self.launch_id, "success", checksum),)
        receipt = NativeReceipt(self.plan, self.original, self.effective, attempts, result_sha256, saved,
                                readback, findings, self.plan.model.holds)
        if self.run_id is not None:
            require(receipt.run_id == self.run_id, "sealed native evidence changed")
            return receipt
        with self.database:
            self.database.execute("BEGIN IMMEDIATE")
            row = self._current()
            require(row["status"] == "started", "process resume not journaled")
            _transition(self.database, row, "success", result_sha256)
            updated = self.database.execute("UPDATE requests SET run_id=? WHERE request_id=? AND run_id IS NULL",
                                            (receipt.run_id, self.request_id))
            require(updated.rowcount == 1, "duplicate receipt")
        self.finished = True
        return receipt


def replay_inputs(root: Path, plan: NativeExecutionPlan, *, redistribute: bool) -> dict[str, bytes]:
    inputs = inventory(root, plan, completed=True)
    require(not redistribute or all(item.redistributable for item in plan.dependencies),
            "restricted dependency: local replay only")
    return inputs
