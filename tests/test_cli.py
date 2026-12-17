import json
import os

import pytest

from bulk_fhir_log_summary import cli

EXAMPLE = os.path.join(os.path.dirname(__file__), "..", "example.ndjson")


class Log:
    """Builds the log of one export, one event per minute"""

    def __init__(self, export_id: str = "export1"):
        self.export_id = export_id
        self.rows = []

    def add(self, event_id: str, **detail) -> "Log":
        minute = len(self.rows)
        self.rows.append(
            {
                "exportId": self.export_id,
                "timestamp": f"2026-12-01T{minute // 60:02}:{minute % 60:02}:00-05:00",
                "eventId": event_id,
                "eventDetail": detail,
            }
        )
        return self

    def kickoff(self, **params) -> "Log":
        return self.add("kickoff", exportUrl="https://example.com/fhir/$export", requestParameters=params)

    def download(self, url: str, count: int, item_type: str = "output", resource_type: str = "Patient") -> "Log":
        self.add("download_request", fileUrl=url, itemType=item_type, resourceType=resource_type)
        return self.add("download_complete", fileUrl=url, resourceCount=count, fileSize=count * 100)

    def export_complete(self, resources: int) -> "Log":
        return self.add("export_complete", files=1, resources=resources, bytes=resources * 100, duration=1)

    def write(self, tmp_path) -> str:
        path = tmp_path / "log.ndjson"
        path.write_text("".join(json.dumps(row) + "\n" for row in self.rows))
        return str(path)


def summarize(log: Log) -> list:
    runs = [cli.parse_log_row(row, None) for row in log.rows[:1]]
    for row in log.rows[1:]:
        cli.parse_log_row(row, runs[0])
    return runs


def collate(log: Log):
    (run,) = summarize(log)
    return cli.collate_run(run)


def minutes(stats) -> float:
    return stats.duration / 60_000


def test_example_log_still_parses():
    runs = cli.parse_log_files(EXAMPLE)
    assert not [run.parse_error for run in runs if run.parse_error]
    assert not set().union(*(run.unknown_events for run in runs))
    # The other 4 exports didn't finish, so they are skipped
    assert len([run for run in runs if cli.collate_run(run)]) == 12


def test_simple_export():
    log = Log().kickoff().add("status_complete").download("a", 10).export_complete(10)
    stats = collate(log)
    assert stats.count == 10
    assert stats.patient_count == 10
    assert minutes(stats) == 4


def test_export_resumed_during_downloads():
    log = (
        Log()
        .kickoff()
        .add("status_complete")
        .download("a", 10)
        .add("download_request", fileUrl="b", itemType="output", resourceType="Patient")
        .add("client_error", error="Received SIGHUP: ...")  # stopped while downloading b
        .add("status_complete")  # resumed with --status: downloads everything again
        .download("a", 10)
        .download("b", 5)
        .export_complete(15)
    )
    stats = collate(log)
    assert stats.count == 15
    assert stats.patient_count == 15
    assert minutes(stats) == 11  # from the kickoff to the end of the resumed run


def test_complete_export_resumed_again_keeps_first_completion():
    log = (
        Log()
        .kickoff()
        .add("status_complete")
        .download("a", 10)
        .export_complete(10)
        .add("client_error", error="Received SIGINT: ...")  # stopped at the "remove the export?" prompt
        .add("status_complete")
        .download("a", 10)
        .export_complete(10)
    )
    stats = collate(log)
    assert stats.count == 10
    assert stats.patient_count == 10
    assert minutes(stats) == 4  # the first export_complete


def test_interrupted_download_does_not_replace_finished_one():
    log = (
        Log()
        .kickoff()
        .add("status_complete")
        .download("a", 10)
        .download("errors", 2, item_type="error", resource_type="OperationOutcome")
        .export_complete(10)
        .add("status_complete")
        .add("download_request", fileUrl="a", itemType="output", resourceType="Patient")
        .add("download_request", fileUrl="errors", itemType="error", resourceType="OperationOutcome")
        .add("client_error", error="Received SIGTERM: ...")
    )
    stats = collate(log)
    assert stats.patient_count == 10
    assert stats.errors == 2


def test_duplicate_kickoff_is_still_an_error():
    log = Log().kickoff().kickoff().add("status_complete").download("a", 10).export_complete(10)
    (run,) = summarize(log)
    assert run.parse_error == "Two kickoff events"
    assert cli.collate_run(run) is None


def test_unknown_events_are_reported_but_not_fatal(tmp_path, capsys, monkeypatch):
    log = Log().kickoff().add("status_complete").add("from_the_future").download("a", 10).export_complete(10)
    monkeypatch.setattr("sys.argv", ["bulk-fhir-log-summary", log.write(tmp_path)])
    cli.main_cli()
    out, err = capsys.readouterr()
    assert "Ignored unknown log events: from_the_future" in err
    assert "Total Time" in out


@pytest.mark.parametrize("event_id", sorted(cli.IGNORED_EVENTS))
def test_known_events_are_ignored_silently(event_id):
    log = Log().kickoff().add("status_complete").add(event_id).download("a", 10).export_complete(10)
    (run,) = summarize(log)
    assert not run.unknown_events
    assert cli.collate_run(run) is not None
