"""An in-memory stand-in for the Community database functions.

The real ones are checked by supabase/checks/20270101_community_checks.sql;
this copies their contract: an author is whoever the client belongs to, and
nothing returned says who that is.
"""

import uuid
from datetime import date
from types import SimpleNamespace


class DatabaseError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class CommunityStore:
    def __init__(self):
        self.posts, self.reports, self.calls, self.fail = [], [], [], None

    def client(self, user_id=None):
        return SimpleNamespace(rpc=lambda name, params: SimpleNamespace(
            execute=lambda: SimpleNamespace(data=self.run(user_id, name, params))))

    def run(self, user, name, p):
        self.calls.append((user, name, p))
        if self.fail:
            raise DatabaseError(self.fail)
        if user is None and name not in ("community_list", "community_thread"):
            raise DatabaseError("42501")
        return getattr(self, name)(user, p)

    def _post(self, post_id):
        return next((x for x in self.posts if x["id"] == post_id), None)

    def community_list(self, user, p):
        newest = self.posts[::-1][p["p_offset"]:p["p_offset"] + p["p_limit"]]
        return {"total": len(self.posts), "posts": [
            {k: x[k] for k in ("id", "question", "topic", "borough", "day")} | {"replies": len(x["replies"])} for x in newest]}

    def community_thread(self, user, p):
        x = self._post(p["p_post"])
        return x and {k: x[k] for k in ("id", "question", "details", "topic", "borough", "day")} | {
            "mine": x["author"] == user,
            "replies": [{k: r[k] for k in ("id", "tenant", "body", "borough", "day")} | {"mine": r["author"] == user}
                        for r in x["replies"]]}

    def community_ask(self, user, p):
        self.posts.append({"id": str(uuid.uuid4()), "author": user, "question": p["p_question"], "details": p["p_details"],
                           "topic": p["p_topic"], "borough": p["p_borough"], "day": str(date.today()), "replies": [], "last": 1})
        return self.posts[-1]["id"]

    def community_reply(self, user, p):
        x = self._post(p["p_post"])
        if x is None:
            raise DatabaseError("P0002")
        number = 1 if x["author"] == user else next((r["tenant"] for r in x["replies"] if r["author"] == user), None)
        if number is None:
            number = x["last"] = x["last"] + 1
        x["replies"].append({"id": str(uuid.uuid4()), "author": user, "tenant": number, "body": p["p_body"],
                             "borough": p["p_borough"], "day": str(date.today())})
        return x["replies"][-1]["id"]

    def community_delete(self, user, p):
        places = [self.posts] if p["p_kind"] == "post" else [x["replies"] for x in self.posts]
        for items in places:
            for item in items:
                if item["id"] == p["p_id"] and item["author"] == user:
                    items.remove(item)
                    return True
        return False

    def community_report(self, user, p):
        self.reports.append((p["p_kind"], p["p_id"], user))
