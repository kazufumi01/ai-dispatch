#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dispatch.py — マルチAI指示ディスパッチャ（試作）

inbox/ に置いたタスクファイル（JSON）を読み、宛先AIの公式CLIを
サブプロセス実行し、報告を outbox/ に共通スキーマで集約する。

対応エージェント（コマンドは dispatch.config.json で変更可能）:
  claude      : claude -p "<prompt>" --output-format json   （Claude Pro枠）
  antigravity : agy -p "<prompt>" --output-format json      （Google AI Pro枠）
  copilot     : copilot -p "<prompt>"                       （無料枠）

使い方:
  python3 dispatch.py doctor            # CLIの有無と注意点を確認
  python3 dispatch.py run --dry-run     # 実行せずコマンドだけ表示
  python3 dispatch.py run               # inbox/ の未処理タスクを順に実行
  python3 dispatch.py run inbox/001.json
  python3 dispatch.py status            # outbox/ の報告一覧
  python3 dispatch.py requeue <id>      # 失敗報告を退避して再実行可能に戻す

inbox/ のファイル名が "_" で始まるタスクは保留（自動実行されない）。
有効化するときは先頭の "_" を外す。

タスクファイル形式（JSON）:
  {
    "id": "001-spec-params",
    "agent": "claude",
    "project": "/Users/kazufumi/Developer/ReverbAnatomyLab",
    "title": "SPEC.md パラメータ表の抽出",
    "prompt": "指示文（複数行可）",
    "timeout_sec": 1800,
    "worktree": false
  }

安全上の注意:
  - claude に --bare は付けない（APIキー必須＝従量課金になるため）。
  - 環境変数 ANTHROPIC_API_KEY が残っていると意図せずAPI課金になる。
    doctor が警告し、run 時は子プロセスから取り除く。
  - 既定は直列実行（クォータ保護）。--parallel N で並列可。
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
INBOX = BASE / "inbox"
OUTBOX = BASE / "outbox"
CONFIG_PATH = BASE / "dispatch.config.json"

DEFAULT_CONFIG = {
    "agents": {
        "claude": {
            "command": ["claude", "-p", "{prompt}", "--output-format", "json"],
            "strip_env": ["ANTHROPIC_API_KEY"],
            "note": "Claude Pro枠。--bare を付けないこと。",
        },
        "antigravity": {
            "command": ["agy", "-p", "{prompt}", "--output-format", "json"],
            "strip_env": [],
            "note": "Google AI Pro枠。フラグは agy --help で要確認。",
        },
        "copilot": {
            "command": ["copilot", "-p", "{prompt}"],
            "strip_env": [],
            "note": "無料枠。補完中心、重い仕事は割り当てない。",
        },
    },
    "default_timeout_sec": 1800,
}


def load_config() -> dict:
    if CONFIG_PATH.exists():
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg = json.load(f)
        # 既定値で不足を補う
        merged = json.loads(json.dumps(DEFAULT_CONFIG))
        merged.update({k: v for k, v in cfg.items() if k != "agents"})
        for name, agent_cfg in cfg.get("agents", {}).items():
            merged["agents"].setdefault(name, {}).update(agent_cfg)
        return merged
    return json.loads(json.dumps(DEFAULT_CONFIG))


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def cmd_doctor(cfg: dict) -> int:
    print("== dispatch doctor ==")
    ok = True
    for name, agent in cfg["agents"].items():
        exe = agent["command"][0]
        path = shutil.which(exe)
        if path:
            ver = ""
            try:
                r = subprocess.run([exe, "--version"], capture_output=True,
                                   text=True, timeout=15)
                ver = (r.stdout or r.stderr).strip().splitlines()[0] if (r.stdout or r.stderr) else ""
            except Exception:
                pass
            print(f"  [OK]  {name:<12} {exe} -> {path}  {ver}")
        else:
            ok = False
            print(f"  [--]  {name:<12} {exe} が見つかりません（未インストール or PATH外）")
        if agent.get("note"):
            print(f"        note: {agent['note']}")
        # 設定中の長いフラグが --help に実在するか照合（agy の未確認フラグ対策）
        flags=[a for a in agent["command"] if a.startswith("--")]
        if path and flags:
            try:
                h=subprocess.run([exe,"--help"],capture_output=True,text=True,timeout=15)
                help_text=(h.stdout or "")+(h.stderr or "")
                missing=[f for f in flags if f not in help_text]
                if missing:
                    print(f"        [警告] --help に見つからないフラグ: {', '.join(missing)}")
                    print("               dispatch.config.json の command を実機に合わせて直してください。")
                else:
                    print(f"        フラグ確認OK: {', '.join(flags)}")
            except Exception:
                print("        [警告] --help を確認できませんでした。手動で確認してください。")
    if os.environ.get("ANTHROPIC_API_KEY"):
        print("  [警告] ANTHROPIC_API_KEY が環境にあります。")
        print("         claude 実行時は子プロセスから取り除きますが、")
        print("         意図しないAPI課金を避けるためシェル設定の確認を推奨。")
    held=sorted(p.name for p in INBOX.glob("_*.json") if p.name!="_template.json")
    print(f"  inbox : {INBOX}（タスク {len(list(INBOX.glob('*.json')))} 件、うち保留 {len(held)} 件{': '+', '.join(held) if held else ''}）")
    print(f"  outbox: {OUTBOX}（報告 {len(list(OUTBOX.glob('*.json')))} 件）")
    return 0 if ok else 1


def load_task(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        task = json.load(f)
    task.setdefault("id", path.stem)
    task.setdefault("title", task["id"])
    task.setdefault("timeout_sec", None)
    task.setdefault("worktree", False)
    task["_file"] = str(path)
    return task


def build_command(cfg: dict, task: dict) -> list:
    agent = cfg["agents"].get(task["agent"])
    if agent is None:
        raise ValueError(f"未知のエージェント: {task['agent']}")
    return [part.replace("{prompt}", task["prompt"]) for part in agent["command"]]


def prepare_worktree(task: dict) -> str:
    """worktree:true のとき、プロジェクト内に ai/<agent>/<id> ブランチの
    worktree を作ってそのパスを返す。失敗したら元のプロジェクトパス。"""
    project = Path(task["project"]).expanduser()
    branch = f"ai/{task['agent']}/{task['id']}"
    wt = project.parent / f"{project.name}.wt-{task['id']}"
    if wt.exists():
        return str(wt)
    r = subprocess.run(
        ["git", "-C", str(project), "worktree", "add", "-b", branch, str(wt)],
        capture_output=True, text=True)
    if r.returncode != 0:
        print(f"  [警告] worktree作成失敗、通常ディレクトリで実行: {r.stderr.strip()}")
        return str(project)
    print(f"  worktree: {wt} (branch {branch})")
    return str(wt)


def extract_result_text(stdout: str) -> str:
    """CLIのJSON出力から本文らしき文字列を取り出す。取れなければ生出力。"""
    text = stdout.strip()
    if not text:
        return ""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return text
    if isinstance(data, dict):
        for key in ("result", "response", "output", "text", "message", "content"):
            val = data.get(key)
            if isinstance(val, str) and val.strip():
                return val
    return text


def run_task(cfg: dict, task: dict, dry_run: bool) -> dict:
    started = now_iso()
    t0 = time.time()
    report = {
        "id": task["id"],
        "title": task["title"],
        "agent": task["agent"],
        "project": task.get("project", ""),
        "status": "pending",
        "started_at": started,
        "finished_at": None,
        "duration_sec": None,
        "exit_code": None,
        "result_text": "",
        "stderr_tail": "",
        "command": [],
    }
    try:
        cmd = build_command(cfg, task)
    except ValueError as e:
        report["status"] = "error"
        report["result_text"] = str(e)
        return finish(report, t0)
    report["command"] = [c if len(c) < 120 else c[:117] + "..." for c in cmd]

    if dry_run:
        print(f"[dry-run] {task['id']} -> {task['agent']}")
        print(f"          cwd: {task.get('project', '(未指定)')}")
        print(f"          cmd: {' '.join(cmd[:2])} \"{task['prompt'][:60]}...\" {' '.join(cmd[3:])}")
        report["status"] = "dry-run"
        return finish(report, t0, write=False)

    cwd = task.get("project") or str(BASE)
    if task.get("worktree") and task.get("project"):
        cwd = prepare_worktree(task)
    cwd = str(Path(cwd).expanduser())
    if not Path(cwd).is_dir():
        report["status"] = "error"
        report["result_text"] = f"プロジェクトディレクトリがありません: {cwd}"
        return finish(report, t0)

    env = dict(os.environ)
    for key in cfg["agents"][task["agent"]].get("strip_env", []):
        env.pop(key, None)

    timeout = task.get("timeout_sec") or cfg.get("default_timeout_sec", 1800)
    print(f"[run] {task['id']} -> {task['agent']}  ({task['title']})")
    try:
        r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True,
                           text=True, timeout=timeout)
        report["exit_code"] = r.returncode
        report["result_text"] = extract_result_text(r.stdout)
        report["stderr_tail"] = (r.stderr or "")[-2000:]
        report["status"] = "done" if r.returncode == 0 else "failed"
    except subprocess.TimeoutExpired as e:
        report["status"] = "timeout"
        report["result_text"] = extract_result_text(e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or ""))
        report["stderr_tail"] = f"{timeout}秒でタイムアウト"
    except FileNotFoundError:
        report["status"] = "error"
        report["result_text"] = f"コマンドが見つかりません: {cmd[0]}（doctor で確認してください）"
    return finish(report, t0)


def finish(report: dict, t0: float, write: bool = True) -> dict:
    report["finished_at"] = now_iso()
    report["duration_sec"] = round(time.time() - t0, 1)
    if write:
        OUTBOX.mkdir(parents=True, exist_ok=True)
        with open(OUTBOX / f"{report['id']}.json", "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        md = [
            f"# 報告: {report['title']}",
            "",
            f"- ID: {report['id']}",
            f"- 宛先AI: {report['agent']}",
            f"- プロジェクト: {report['project']}",
            f"- 状態: {report['status']}（終了コード {report['exit_code']}）",
            f"- 開始: {report['started_at']} / 終了: {report['finished_at']}（{report['duration_sec']}秒）",
            "",
            "## 結果",
            "",
            report["result_text"] or "(出力なし)",
        ]
        if report["stderr_tail"]:
            md += ["", "## stderr（末尾）", "", "```", report["stderr_tail"], "```"]
        with open(OUTBOX / f"{report['id']}.md", "w", encoding="utf-8") as f:
            f.write("\n".join(md) + "\n")
    print(f"[{report['status']}] {report['id']}  {report['duration_sec']}s")
    return report


def cmd_run(cfg: dict, args) -> int:
    if args.files:
        paths = [Path(p) for p in args.files]
    else:
        done_ids = {p.stem for p in OUTBOX.glob("*.json")}
        paths = [p for p in sorted(INBOX.glob("*.json"))
                 if p.stem not in done_ids and not p.name.startswith("_")]
        if not paths:
            print("未処理のタスクはありません（inbox/ が空か、全て報告済み）。")
            return 0
    tasks = [load_task(p) for p in paths]
    if args.parallel > 1 and not args.dry_run:
        with ThreadPoolExecutor(max_workers=args.parallel) as pool:
            futures = [pool.submit(run_task, cfg, t, False) for t in tasks]
            reports = [f.result() for f in as_completed(futures)]
    else:
        reports = [run_task(cfg, t, args.dry_run) for t in tasks]
    bad = [r for r in reports if r["status"] in ("failed", "error", "timeout")]
    print(f"\n完了 {len(reports) - len(bad)}/{len(reports)} 件"
          + (f"、要確認 {len(bad)} 件: {', '.join(r['id'] for r in bad)}" if bad else ""))
    return 1 if bad else 0


def cmd_status(cfg: dict) -> int:
    files = sorted(OUTBOX.glob("*.json"))
    if not files:
        print("報告はまだありません。")
        return 0
    for p in files:
        with open(p, encoding="utf-8") as f:
            r = json.load(f)
        print(f"{r['finished_at']}  [{r['status']:<7}] {r['agent']:<12} {r['id']}  {r['title']}")
    return 0


def cmd_requeue(cfg: dict, args) -> int:
    """失敗・タイムアウト等の報告を outbox/archive/ へ退避し、再実行可能に戻す。
    報告は消さない（証拠を残す）。成功済みは誤操作防止のため拒否する。"""
    src=OUTBOX/f"{args.task_id}.json"
    if not src.exists():
        print(f"報告がありません: {args.task_id}（status で確認してください）")
        return 1
    with open(src,encoding="utf-8") as f:
        status=json.load(f).get("status")
    if status=="done" and not args.force:
        print(f"{args.task_id} は成功済みです。再実行するなら --force を付けてください。")
        return 1
    archive=OUTBOX/"archive"; archive.mkdir(parents=True,exist_ok=True)
    stamp=datetime.now().strftime("%Y%m%d-%H%M%S")
    for ext in (".json",".md"):
        f=OUTBOX/f"{args.task_id}{ext}"
        if f.exists():
            f.rename(archive/f"{args.task_id}-{stamp}{ext}")
    print(f"{args.task_id} を再実行可能に戻しました（旧報告は outbox/archive/ に退避）。")
    print("次回の run / ウォッチャーで実行されます。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="マルチAI指示ディスパッチャ（試作）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("doctor", help="CLIの有無と注意点を確認")
    p_run = sub.add_parser("run", help="タスクを実行")
    p_run.add_argument("files", nargs="*", help="タスクファイル（省略時はinboxの未処理分）")
    p_run.add_argument("--dry-run", action="store_true", help="実行せずコマンドだけ表示")
    p_run.add_argument("--parallel", type=int, default=1, help="並列数（既定1=直列）")
    sub.add_parser("status", help="報告一覧")
    p_requeue=sub.add_parser("requeue", help="失敗報告を退避して再実行可能に戻す")
    p_requeue.add_argument("task_id", help="タスクID（例: 002-gui-layout）")
    p_requeue.add_argument("--force", action="store_true", help="成功済みでも戻す")
    args = parser.parse_args()

    INBOX.mkdir(parents=True, exist_ok=True)
    OUTBOX.mkdir(parents=True, exist_ok=True)
    cfg = load_config()

    if args.cmd == "doctor":
        return cmd_doctor(cfg)
    if args.cmd == "run":
        return cmd_run(cfg, args)
    if args.cmd == "status":
        return cmd_status(cfg)
    if args.cmd == "requeue":
        return cmd_requeue(cfg, args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
