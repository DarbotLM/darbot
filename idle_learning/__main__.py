"""Run with python -m idle_learning --help from the repository root."""
import argparse
import json
import os
import shutil
from pathlib import Path

from . import engine, profiles
from .chart import svg
from .service import School, serve
from .store import Store


def main():
    parser = argparse.ArgumentParser(description="Darbot idle training and local routing")
    parser.add_argument("--home", type=Path, default=Path.home() / ".darbot" / "idle-learning")
    commands = parser.add_subparsers(required=True, dest="command")
    start = commands.add_parser("serve", help="watch for quiet and answer local jobs")
    start.add_argument("--quiet", type=int, default=300, help="seconds after last activity")
    backend = start.add_mutually_exclusive_group()
    backend.add_argument("--profiles", type=Path, help="compare the configured profiles for each agent/job")
    inspect = commands.add_parser("profiles", help="validate a profile catalog without contacting endpoints")
    inspect.add_argument("profiles", type=Path)
    inspect.add_argument("--agent", help="show the effective routes for a specific registered agent")
    backend.add_argument("--base", type=Path, help="local Qwen2.5-Instruct directory (default CPU classifier)")
    commands.add_parser("status", help="training and fresh exam counts per bucket")
    commands.add_parser("rounds", help="recent paired exams and promotion results")
    weekly = commands.add_parser("weekly", help="local share of eligible decisions and separately graded results")
    weekly.add_argument("--chart", action="store_true", help="also write weekly.svg to the private store")
    commands.add_parser("routes", help="last 50 decisions without prompt or answer content")
    grade = commands.add_parser("grade", help="record an independent check by route ID")
    grade.add_argument("route")
    grade.add_argument("verdict", choices=["right", "wrong"])
    for name in ("pause", "resume", "rollback", "forget"):
        commands.add_parser(name).add_argument("bucket")
    args = parser.parse_args()
    os.umask(0o077)
    root = args.home.expanduser().resolve()
    if root.is_relative_to(Path(__file__).resolve().parents[1]):
        parser.error("keep the training store outside the source checkout")
    base = args.base.resolve() if getattr(args, "base", None) else None
    token = os.environ.pop("DARBOT_LEARNING_TOKEN", None)
    if getattr(args, "profiles", None):
        try:
            base = profiles.read(args.profiles.resolve())
        except (OSError, ValueError, KeyError, TypeError) as error:
            parser.error(str(error))
        if args.command == "profiles":
            report = {"profiles": [p.summary() for p in base.profiles.values()], "default": base.default}
            if args.agent:
                from .jobs import JOBS
                report["effective"] = {j: [p.name for p in base.select(args.agent, j)] for j in JOBS}
            print(json.dumps(report, indent=2))
            return
    store = Store(root, engine.backend_id(base))
    if args.command == "serve":
        if args.quiet < 1:
            parser.error("quiet must be positive")
        serve(School(store, base, args.quiet), token)
        return
    if args.command == "status":
        report = store.status()
        for row in report:
            if row["active"]:
                try:
                    path = engine.artifact(store, row["active"])
                    info = json.loads((path / "manifest").read_text("utf8"))
                    row["active_profile"] = info.get("profile", row["engine"])
                    row["frozen"] = info.get("frozen", False)
                except (OSError, ValueError, AttributeError):
                    row["artifact_error"] = True
    elif args.command == "weekly":
        report = store.weekly()
        for row in report:
            row["local_percent"] = round(100 * row["local"] / row["tagged"], 1)
            row["verified_percent"] = (round(100 * row["correct_local"] / row["graded_local"], 1)
                                       if row["graded_local"] else None)
        if args.chart:
            (root / "weekly.svg").write_text(svg(report), encoding="utf8")
    elif args.command in ("rounds", "routes"):
        with store.connection() as db:
            query = ("""SELECT r.*, c.trials FROM rounds r LEFT JOIN comparisons c
                     ON c.candidate=r.candidate ORDER BY r.created DESC LIMIT 50""" if args.command == "rounds"
                     else "SELECT id,bucket,created,model,accepted,correct FROM routes ORDER BY created DESC LIMIT 50")
            report = [dict(row) for row in db.execute(query)]
            for row in report:
                if row.get("trials"):
                    row["trials"] = json.loads(row["trials"])
    elif args.command == "grade":
        store.grade(args.route, args.verdict == "right")
        return
    else:
        removed = store.control(args.bucket, args.command)
        for model in filter(None, removed):
            path = engine.artifact(store, model)
            if path.exists():
                shutil.rmtree(path)
        return
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
