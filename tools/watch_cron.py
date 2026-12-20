"""Ждёт срабатывания schedule-крона и пишет результат в cron_watch.log каждые 2 минуты."""

import subprocess
import time

import httpx

proc = subprocess.run(
    ["git", "credential", "fill"],
    input="protocol=https\nhost=github.com\n\n",
    capture_output=True,
    text=True,
    timeout=30,
)
token = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)["password"]
H = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
api = "https://api.github.com/repos/MadVbeats/ai-newswire"

deadline = time.time() + 4 * 3600  # 4 часа: к утру есть запись, сработал ли крон вообще
seen_ids = set()
with httpx.Client(timeout=40, headers=H) as client:
    while time.time() < deadline:
        runs = client.get(f"{api}/actions/runs", params={"per_page": 20}).json()["workflow_runs"]
        for r in runs:
            if r["event"] == "schedule" and r["id"] not in seen_ids:
                seen_ids.add(r["id"])
                print(
                    f"{time.strftime('%d.%m %H:%M:%S', time.gmtime())} UTC: schedule-запуск #{r['run_number']} "
                    f"{r['status']}/{r['conclusion']} created {r['created_at']}",
                    flush=True,
                )
        if not seen_ids:
            print(
                f"{time.strftime('%H:%M', time.gmtime())} UTC: запусков по schedule пока 0 (всего {len(runs)})",
                flush=True,
            )
        if seen_ids:
            r = next(x for x in runs if x["id"] in seen_ids)
            if r["status"] == "completed":
                print(f"итог: {r['conclusion']} | {r['html_url']}", flush=True)
                break
        time.sleep(300)
    else:
        print("за 4 часа автоматических запусков не появилось", flush=True)
