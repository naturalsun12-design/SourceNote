#!/usr/bin/env python3
"""Command-line user management for AI Workbench (forgot admin password / invites)."""
from __future__ import annotations

import argparse
import sys

import auth_db as auth


def main() -> int:
    ap = argparse.ArgumentParser(description="AI 能力工作台用户管理")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list-users", help="列出用户")
    p = sub.add_parser("reset-password", help="重置指定用户密码")
    p.add_argument("username")
    p.add_argument("password")
    p = sub.add_parser("create-admin", help="创建管理员（已存在则提升为管理员）")
    p.add_argument("username")
    p.add_argument("password")
    p = sub.add_parser("disable-user", help="停用用户")
    p.add_argument("username")
    p = sub.add_parser("enable-user", help="恢复用户")
    p.add_argument("username")
    p = sub.add_parser("create-invite", help="生成邀请码")
    p.add_argument("--max-uses", type=int, default=1)
    args = ap.parse_args()

    auth.init_db()
    if args.cmd == "list-users":
        for u in auth.list_users():
            print(f"#{u['id']} {u['username']} role={u['role']} status={u['status']} quota={u['quota_bytes']} max_tasks={u['max_tasks']} created={u['created_at']}")
        return 0
    if args.cmd == "create-invite":
        admins = [u for u in auth.list_users() if u.get("role") == "admin"]
        inv = auth.create_invite(admins[0]["id"] if admins else 0, args.max_uses)
        print(f"邀请码：{inv['code']}（可用 {inv['max_uses']} 次）")
        return 0
    if args.cmd == "reset-password":
        if len(args.password) < 8:
            print("密码至少 8 位", file=sys.stderr)
            return 1
        users = [u for u in auth.list_users() if u["username"] == args.username]
        if not users:
            print("用户不存在", file=sys.stderr)
            return 1
        auth.admin_reset_password(users[0]["id"], args.password)
        print("密码已重置，该用户所有登录会话已失效")
        return 0
    if args.cmd == "create-admin":
        if len(args.password) < 8:
            print("密码至少 8 位", file=sys.stderr)
            return 1
        users = [u for u in auth.list_users() if u["username"] == args.username]
        if users:
            with auth._db() as conn:
                conn.execute("UPDATE users SET role='admin', status='active', password_hash=? WHERE id=?", (auth.hash_password(args.password), users[0]["id"]))
            auth.revoke_user_sessions(users[0]["id"])
            print("已提升为管理员并重置密码")
        else:
            with auth._AUTH_LOCK, auth._db() as conn:
                count = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
                cur = conn.execute(
                    "INSERT INTO users(username,password_hash,role,status,quota_bytes,max_tasks,created_at) VALUES(?,?,?,?,?,?,?)",
                    (args.username, auth.hash_password(args.password), "admin", "active", auth.DEFAULT_QUOTA_BYTES, auth.DEFAULT_MAX_TASKS, auth.now_text()),
                )
                uid = int(cur.lastrowid)
                if count == 0:
                    conn.execute("UPDATE tasks SET user_id=? WHERE user_id IS NULL", (uid,))
            print("管理员已创建")
        return 0
    if args.cmd in ("disable-user", "enable-user"):
        users = [u for u in auth.list_users() if u["username"] == args.username]
        if not users:
            print("用户不存在", file=sys.stderr)
            return 1
        if args.cmd == "disable-user" and users[0].get("role") == "admin":
            active_admins = [u for u in auth.list_users() if u.get("role") == "admin" and u.get("status") == "active"]
            if len(active_admins) <= 1:
                print("至少需要保留一个可用管理员", file=sys.stderr)
                return 1
        auth.set_user_status(users[0]["id"], "disabled" if args.cmd == "disable-user" else "active")
        print("已更新用户状态")
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())