"""Refresh public sources and publish only a validated index revision."""

import argparse
import json
import os
import shutil
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from subprocess import CalledProcessError, run
from tempfile import TemporaryDirectory

from university import ROOT, Warehouse


def promote(store, staged, archive, expected, revision):
    source = staged.directory / "revisions" / revision
    destination = store.directory / "revisions" / revision
    if not destination.exists():
        with TemporaryDirectory(prefix=".install-", dir=destination.parent) as temporary:
            candidate = Path(temporary) / revision
            shutil.copytree(source, candidate)
            candidate.replace(destination)
    return store.publish(archive_path=archive, expected=expected, verified_revision=revision)


def stage(store, archive, directory, *, allow_pending=False):
    staged = Warehouse(directory)
    with store.connect() as source, closing(sqlite3.connect(staged.database)) as target:
        source.backup(target)
    state = staged.state()
    if not state["revision"] or (state["pending"] and not allow_pending):
        raise RuntimeError("기존 검색 버전과 운영자의 게시 대기 자료를 확인하세요.")
    with staged.connect() as db:
        expected = state["revision"], staged._meta(db, "draft", 0)
    latest = staged.directory / "revisions" / state["revision"]
    shutil.copytree(store.directory / "revisions" / state["revision"], latest)
    if archive is not None and archive.is_file():
        shutil.copyfile(archive, staged.directory / "archive.json")
    return staged, expected


def publish_checked(store, *, collect=False, archive=None, limit=1000, ocr_data=None, live_dialogue=False):
    from benchmarking import checkpoint
    from tools.check_coverage import evaluate
    from tools.ocr_review import assign_reviews

    work = store.directory / "refresh"
    work.mkdir(exist_ok=True)
    ocr_data = ocr_data or os.environ.get("SILLA_OCR_DATA")
    with store.writer("refresh.lock"), TemporaryDirectory(prefix="candidate-", dir=work) as temporary:
        live_approval = work / "live-dialogue-verified.json"
        live_required = live_dialogue or not live_approval.is_file()
        work_candidate = Path(temporary)
        chosen = archive or store.directory / "archive.json"
        if collect and archive is None:
            chosen = work_candidate / "archive.json"
            cmd = [sys.executable, str(ROOT / "university_archive.py"), "--queue", str(work / "queue.sqlite3"),
                   "--output", str(chosen), "--limit", str(limit), "--refresh-navigation", "--retry", "--balanced"]
            coverage_report = work / "last-evaluation.json"
            if coverage_report.is_file():
                cmd.extend(("--coverage-report", str(coverage_report)))
            if ocr_data:
                cmd.extend(("--ocr-data", str(ocr_data)))
            try:
                run(cmd, check=True, env=dict(os.environ, OMP_THREAD_LIMIT="1"))
            except OSError as error:
                raise RuntimeError("공식 자료 수집기를 시작하지 못했습니다.") from error
            except CalledProcessError as error:
                raise RuntimeError("공식 자료 수집이 실패했습니다.") from error
        if chosen.is_file():
            receipt_file = work / "ocr-receipts.json"
            receipts = json.loads(receipt_file.read_bytes()) if receipt_file.is_file() else {}
            reviewed = assign_reviews(json.loads(chosen.read_bytes()), receipts)
            chosen = work_candidate / "reviewed-archive.json"
            checkpoint(chosen, reviewed)
        staged, expected = stage(store, chosen, work_candidate / "warehouse", allow_pending=not collect)
        revision = staged.publish()["revision"]
        report = evaluate(staged, revision, live_dialogue=live_required)
        checkpoint(work / "last-evaluation.json", report)
        if not report["passed"]:
            failures = ", ".join(name for name, passed in report["checks"].items() if not passed)
            raise RuntimeError(f"후보 색인이 게시 기준을 통과하지 못했습니다. 실패 항목 {failures}")
        replacement = chosen if chosen.is_file() else None
        result = promote(store, staged, replacement, expected, revision)
        if live_required:
            checkpoint(live_approval, {"revision": revision, "fixture_sha256": report["dialogue"]["192"]["fixture_sha256"]})
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=1000)
    parser.add_argument("--ocr-data", type=Path, default=os.environ.get("SILLA_OCR_DATA"))
    parser.add_argument("--candidate", type=Path, help="Reuse an export from the collection worker.")
    parser.add_argument("--live-dialogue", action="store_true", help="Also verify representative Qwen responses.")
    args = parser.parse_args()
    store = Warehouse()
    print(json.dumps(publish_checked(store, collect=True, archive=args.candidate, limit=args.limit,
                                     ocr_data=args.ocr_data, live_dialogue=args.live_dialogue), ensure_ascii=False))


if __name__ == "__main__":
    main()
