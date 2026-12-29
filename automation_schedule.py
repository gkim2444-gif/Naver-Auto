"""Run the workflow against the latest GUI schedule and record payment outcomes."""
import base64
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

SCHEDULE = "data/scheduled_properties.json"
LEDGER = "results/registration-state.json"
KST = timezone(timedelta(hours=9))
MISSED_RUN_CRON = "0 18 * * *"


def api(path, method="GET", body=None):
    url = f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}/{path}"
    request = Request(
        url, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
        },
    )
    with urlopen(request, timeout=30) as response:
        return json.load(response)


def read_file(path):
    try:
        result = api(f"contents/{path}?ref=main")
    except HTTPError as error:
        if error.code == 404:
            return None, None
        raise
    return json.loads(base64.b64decode(result["content"]).decode("utf-8-sig")), result["sha"]


def write_file(path, sha, message, value=None):
    body = {"branch": "main", "message": message}
    if sha:
        body["sha"] = sha
    if value is None:
        api(f"contents/{path}", "DELETE", body)
    else:
        content = json.dumps(value, ensure_ascii=False, indent=4) + "\n"
        body["content"] = base64.b64encode(content.encode()).decode()
        api(f"contents/{path}", "PUT", body)


def cycle_start(now):
    local = now.astimezone(KST)
    start = local.replace(hour=23, minute=59, second=0, microsecond=0)
    return start if local >= start else start - timedelta(days=1)


def read_ledger():
    state, sha = read_file(LEDGER)
    if sha is None:
        return {}, None
    if not isinstance(state, dict) or any(
        not isinstance(entry, dict)
        or entry.get("status") not in {"pending", "confirmed"}
        or not all(isinstance(entry.get(key), str) for key in ("cycle", "batch", "run"))
        for entry in state.values()
    ):
        raise ValueError("Invalid registration ledger")
    return state, sha


def confirmed(entry, context):
    return entry.get("status") == "confirmed" and (
        entry["cycle"] == context["cycle"]
        or (context["batch"] and entry["batch"] == context["batch"])
    )


def record_payment(context, number, status):
    state, sha = read_ledger()
    entry = state.get(number, {})
    run = os.environ["GITHUB_RUN_ID"] + ":" + os.environ["GITHUB_RUN_ATTEMPT"]
    if status == "pending":
        if entry.get("status") == "pending" or confirmed(entry, context):
            raise RuntimeError("Payment is already recorded or awaiting confirmation")
    elif entry.get("status") != "pending" or entry["run"] != run:
        raise RuntimeError("Payment confirmation has no matching claim")
    state[number] = {
        "status": status, "cycle": context["cycle"], "batch": context["batch"], "run": run,
    }
    write_file(LEDGER, sha, f"Record property payment {status}", state)


def property_numbers(values):
    if not isinstance(values, list):
        raise ValueError("Expected a list of property numbers")
    numbers = [str(value).strip() for value in values]
    if any(not re.fullmatch(r"[0-9]+", number) for number in numbers):
        raise ValueError("Property numbers must contain only digits")
    return list(dict.fromkeys(numbers))


def run():
    start = cycle_start(datetime.now(KST))
    if os.environ.get("SCHEDULE_CRON") == MISSED_RUN_CRON:
        current_run = os.environ["GITHUB_RUN_ID"]
        if any(
            str(run["id"]) != current_run
            and run["status"] in {"in_progress", "completed"}
            and run["conclusion"] not in {"cancelled", "skipped", "stale"}
            for run in scheduled_runs(start)
        ):
            print("이번 주기에 앞선 예약 실행이 시작되어 03:00 복구 실행을 건너뜁니다.")
            return 0

    manual = os.environ.get("MANUAL_PROPERTIES", "").strip()
    schedule, schedule_sha = read_file(SCHEDULE)
    if not manual and schedule_sha is None:
        print("예약 매물 없음")
        return 0

    batch = ""
    if schedule_sha:
        created = datetime.fromisoformat(schedule["created_at"])
        created = created.replace(tzinfo=KST) if created.tzinfo is None else created
        if not manual and os.environ["GITHUB_EVENT_NAME"] == "schedule" and created > start:
            print("다음 실행 주기의 예약입니다.")
            return 0
        batch = created.astimezone(KST).isoformat()
    requested = property_numbers(manual.split(",") if manual else schedule["properties"])

    if os.environ.get("TEST_MODE") == "true":
        print(f"테스트 모드: 매물 {len(requested)}개 입력 확인, 브라우저 실행 생략")
        return 0

    context = {"cycle": start.date().isoformat(), "batch": batch}
    state, _ = read_ledger()
    eligible = [
        number for number in requested
        if state.get(number, {}).get("status") != "pending"
        and not confirmed(state.get(number, {}), context)
    ]

    exit_code = 0
    if eligible:
        env = dict(os.environ, PROPERTY_NUMBERS=",".join(eligible),
                   REGISTRATION_CONTEXT=json.dumps(context))
        try:
            exit_code = subprocess.run(
                [sys.executable, "-u", "multi_property_automation.py"], env=env,
                timeout=40 * 60, check=False,
            ).returncode
        except subprocess.TimeoutExpired:
            print("자동화 실행 제한 시간을 초과했습니다.")
            exit_code = 1

    state, _ = read_ledger()
    successes = {number for number in requested if confirmed(state.get(number, {}), context)}
    remaining = [number for number in requested if number not in successes]
    held = [number for number in remaining if state.get(number, {}).get("status") == "pending"]
    report = {
        "executed_at": datetime.now(KST).isoformat(), "source": "manual" if manual else "scheduled",
        "successful": sorted(successes), "remaining": remaining, "needs_confirmation": held,
        "script_exit_code": exit_code,
    }
    Path("execution.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"성공 {len(successes)}/{len(requested)}, 남은 예약 {len(remaining)}, 확인 필요 {len(held)}")
    if not manual and schedule_sha and successes:
        if remaining:
            schedule.update(properties=remaining, total_count=len(remaining))
        write_file(SCHEDULE, schedule_sha, "Remove confirmed properties from schedule",
                   schedule if remaining else None)
    return int(bool(exit_code or remaining))


def scheduled_runs(start):
    since = start.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return api(
        "actions/workflows/property-automation.yml/runs"
        f"?branch=main&event=schedule&created=%3E%3D{since}&per_page=50"
    )["workflow_runs"]


def watch_runs(start):
    since = start.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    runs = api(
        "actions/workflows/property-automation.yml/runs"
        f"?branch=main&created=%3E%3D{since}&per_page=50"
    )["workflow_runs"]
    return [run for run in runs if run.get("event") in {"workflow_dispatch", "schedule"}]


def watch():
    start = cycle_start(datetime.now(KST))
    started = [run for run in watch_runs(start) if run["status"] in {"in_progress", "completed"}]
    if any(run["conclusion"] == "success" for run in started):
        return 0
    if any(run["status"] == "in_progress" for run in started):
        print("자동 실행 진행 중")
        return 0
    print("이번 주기에 정상 완료된 예약 실행이 없습니다." if started
          else "이번 주기에 시작된 예약 실행이 없습니다.")
    return 1


if __name__ == "__main__":
    sys.exit(watch() if sys.argv[1:] == ["watch"] else run())
