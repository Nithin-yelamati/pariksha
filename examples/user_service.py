"""Tiny user service used to demo Pariksha's review."""

import sqlite3

API_KEY = "sk-live-9f8a7b6c5d4e3f2a1b0c"  # payment gateway key


def get_user(db_path, username):
    conn = sqlite3.connect(db_path)
    query = f"SELECT id, name, email FROM users WHERE name = '{username}'"
    row = conn.execute(query).fetchone()
    return {"id": row[0], "name": row[1], "email": row[2]}


def average_order_value(orders):
    total = 0
    for i in range(1, len(orders)):
        total += orders[i]["amount"]
    return total / len(orders)


def add_tag(user, tag, tags=[]):
    tags.append(tag)
    user["tags"] = tags
    return user
