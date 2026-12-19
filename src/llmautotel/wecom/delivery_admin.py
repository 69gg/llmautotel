#!/usr/bin/env python3
"""Local operator actions only. No chat API, no message display, no resend."""

import argparse
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

DATABASE = Path("/var/lib/llmautotel/wecom-delivery.sqlite3")
OUTBOX = Path("/opt/wecomplease/data/instance.sqlite3")


def act(db: sqlite3.Connection, cmd: str, rid: str, last: int, outbox: Path = OUTBOX) -> str:
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT state,scope,peer,created FROM jobs WHERE rid=? AND last=?", (rid, last)
        ).fetchone()
        if not row:
            raise ValueError("任务不存在或已有新消息，请重新查看列表")
        state, scope, peer, created = row
        if cmd == "handoff":
            if state != "pending":
                raise ValueError("只允许接管尚未提交的任务")
            if db.execute(
                "SELECT 1 FROM jobs WHERE scope=? AND peer=? AND state IN ('review','inflight')",
                (scope, peer),
            ).fetchone():
                raise ValueError("该会话有发送中的任务或待核实的回执，请先核对")
            new_state, reason = "attention", "operator_handoff"
        elif cmd == "done":
            if state not in {"attention", "cancelled"}:
                raise ValueError("只能标记已经转人工或已取消的任务")
            new_state, reason = "handled", "operator_done"
        elif cmd == "verified-missing":
            if state != "review" or time.time() - created < 180:
                raise ValueError("仅可处理已超过 3 分钟且回执不明的任务")
            with closing(sqlite3.connect(outbox.as_uri() + "?mode=ro", uri=True)) as gateway:
                if gateway.execute("SELECT 1 FROM outbox WHERE request_id=?", (rid,)).fetchone():
                    raise ValueError("原任务仍在网关，请先在网关核对，不能跳过")
            new_state, reason = "attention", "operator_verified"
        else:
            raise ValueError("未知操作")
        db.execute(
            """UPDATE jobs SET state=?,reason=?,updated=?,items=NULL,reply=NULL
               WHERE rid=? AND last=? AND state=?""",
            (new_state, reason, time.time(), rid, last, state),
        )
    return new_state


def main() -> None:
    parser = argparse.ArgumentParser(description="企微自动回复本机管理，只修改本地任务")
    parser.add_argument("--database", type=Path, default=DATABASE)
    parser.add_argument("--outbox", type=Path, default=OUTBOX)
    commands = parser.add_subparsers(dest="cmd", required=True)
    show = commands.add_parser("list", help="查看未完成任务")
    show.add_argument("--show-peer", action="store_true", help="显示内部会话标识")
    for action, usage in [
        ("handoff", "接管一批待回复消息"),
        ("done", "确认已人工跟进"),
        ("verified-missing", "人工核实发送记录且网关无此任务后转人工"),
    ]:
        sub = commands.add_parser(action, help=usage)
        sub.add_argument("rid")
        sub.add_argument("last", type=int)
        if action == "verified-missing":
            sub.add_argument("--checked-chat", action="store_true", required=True)
    args = parser.parse_args()
    mode = "ro" if args.cmd == "list" else "rw"
    with closing(
        sqlite3.connect(args.database.resolve().as_uri() + "?mode=" + mode, uri=True)
    ) as db:
        if args.cmd == "list":
            rows = db.execute(
                """SELECT rid,last,state,reason,created,peer FROM jobs
                   WHERE state IN ('pending','inflight','review','attention','cancelled')
                   ORDER BY created"""
            )
            print("RID  LAST  STATE  REASON  CREATED" + ("  PEER" if args.show_peer else ""))
            for rid, last, state, reason, created, peer in rows:
                stamp = datetime.fromtimestamp(created).astimezone().isoformat(timespec="seconds")
                print(rid, last, state, reason or "-", stamp, ascii(peer) if args.show_peer else "")
            return
        try:
            print(act(db, args.cmd, args.rid, args.last, args.outbox.resolve()))
        except ValueError as exc:
            parser.error(str(exc))


if __name__ == "__main__":
    main()
