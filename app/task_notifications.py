"""Structured task-side inputs to the notification journal."""
import json
import time
import uuid

from . import notification_store as store

REQUEST_METHODS = {"item/tool/requestUserInput", "item/commandExecution/requestApproval",
                   "item/fileChange/requestApproval", "item/permissions/requestApproval"}
_PROCESS_FAULTS = {"process_exited", "process_lost", "app_server_exited", "app_server_timeout", "transient_io"}
_TOOL_ITEMS = {"commandExecution", "command_execution", "mcpToolCall", "mcp_tool_call", "webSearch", "web_search",
               "dynamicToolCall", "collabAgentToolCall", "collab_tool_call", "fileChange", "file_change"}


def file_scope(changes):
    entries = []
    for change in changes[:20]:
        if not isinstance(change, dict):
            continue
        path, kind = change.get("path"), change.get("kind")
        if (not isinstance(path, str) or not 0 < len(path) <= 500
                or not isinstance(kind, dict) or set(kind) - {"type", "move_path"}):
            continue
        action = kind.get("type")
        destination = kind.get("move_path")
        if action not in ("add", "delete", "update"):
            continue
        if destination is not None and (action != "update" or not isinstance(destination, str)
                                        or not 0 < len(destination) <= 500):
            continue
        entry = {"type": action, "path": path}
        if destination is not None:
            entry["move_path"] = destination
        entries.append(entry)
    return entries, len(entries) == len(changes)


def process_fault(failure):
    return int(bool(failure and failure.kind in _PROCESS_FAULTS))


def quota_until(snapshot):
    windows = (snapshot or {}).get("windows", [])
    return max((w["resets_at"] for w in windows if w.get("resets_at") and w.get("used_percent", 0) >= 100),
               default=None)


class TaskNotices:
    def __init__(self, db):
        self.db = db
        self.requests = {}
        self.activity = {}
        self.file_changes = {}

    def observe(self, task_id, phase):
        self.activity[task_id] = (phase, time.monotonic(), set())
        store.observe(self.db, task_id, phase, int(time.time()))

    def progress(self, task_id, method, params):
        phase, last, tools = self.activity.get(task_id, ("thinking", 0, set()))
        item = params.get("item")
        item_type = item.get("type") if isinstance(item, dict) else None
        item_id = item.get("id") if isinstance(item, dict) else None
        started = method in ("item/started", "item.started")
        ended = method in ("item/completed", "item.completed")
        if item_type == "fileChange" and isinstance(item_id, str):
            if started and isinstance(item.get("changes"), list):
                self._file_change(task_id, item_id, item["changes"])
            elif ended:
                self.file_changes.get(task_id, {}).pop(item_id, None)
        elif method == "item/fileChange/patchUpdated" and isinstance(params.get("itemId"), str):
            self._file_change(task_id, params["itemId"], params.get("changes"))
        if item_type in _TOOL_ITEMS and isinstance(item_id, str):
            if started:
                tools.add(item_id)
            elif ended:
                tools.discard(item_id)
        if phase == "checking" or any(r["task"] == task_id for r in self.requests.values()):
            return
        next_phase = "tool" if tools else "thinking"
        meaningful = started or ended or method in ("turn/started", "turn.started", "thread/tokenUsage/updated",
                                                   "item/agentMessage/delta", "item/reasoning/textDelta")
        now = time.monotonic()
        if next_phase != phase or meaningful and now - last >= 20:
            self.activity[task_id] = (next_phase, now, tools)
            store.observe(self.db, task_id, next_phase, int(time.time()))

    def _file_change(self, task_id, item_id, changes):
        summary = file_scope(changes) if isinstance(changes, list) else ([], False)
        self.file_changes.setdefault(task_id, {})[item_id] = summary
        for request in self.requests.values():
            if (request["task"] == task_id and request["method"] == "item/fileChange/requestApproval"
                    and request["raw"].get("itemId") == item_id):
                request["view"] = self._view(request["method"], request["raw"], *summary)

    def incoming(self, task_id, turn_id, attempt, client, params):
        mid, method, raw = params["id"], params["method"], params["params"]
        if (not turn_id or raw.get("turnId") != turn_id or len(self.requests) >= 100
                or type(mid) not in (str, int) or (isinstance(mid, str) and len(mid) > 256)):
            client.decline_request(mid, method)
            return
        for request in self.requests.values():
            if request["client"] is client and request["mid"] == mid:
                return
        kind = "question" if method == "item/tool/requestUserInput" else "approval"
        changes, complete = self.file_changes.get(task_id, {}).get(raw.get("itemId"), ([], False))
        view = self._view(method, raw, changes, complete)
        if view is None:
            client.decline_request(mid, method)
            return
        operation = uuid.uuid5(uuid.NAMESPACE_OID, json.dumps([task_id, attempt, turn_id, mid])).hex
        if not store.open_request(self.db, operation, task_id, kind, attempt, turn_id, int(time.time())):
            return
        self.requests[operation] = dict(task=task_id, client=client, mid=mid, method=method, raw=raw, view=view)
        store.observe(self.db, task_id, "user", int(time.time()))

    @staticmethod
    def _view(method, raw, changes, changes_complete):
        if method == "item/tool/requestUserInput":
            questions = raw.get("questions")
            if not isinstance(questions, list) or not 1 <= len(questions) <= 12:
                return None
            if any(not isinstance(q, dict) or not isinstance(q.get("id"), str) or len(q["id"]) > 150
                   or q.get("isSecret") for q in questions):
                return None
            return {"kind": "question", "questions": [
                {"id": q["id"], "title": str(q.get("header", ""))[:200],
                 "question": str(q.get("question", ""))[:2000],
                 "allow_other": bool(q.get("isOther")),
                 "options": [str(o["label"])[:500] for o in (q.get("options") or [])[:15]
                             if isinstance(o, dict) and "label" in o]} for q in questions]}
        kind = {"item/commandExecution/requestApproval": "コマンド",
                "item/fileChange/requestApproval": "ファイル変更",
                "item/permissions/requestApproval": "追加の権限"}[method]
        scope = "operation"
        if method == "item/commandExecution/requestApproval":
            details = {key: raw[key] for key in ("command", "cwd", "commandActions", "networkApprovalContext",
                                                "additionalPermissions") if raw.get(key)}
            can_approve = bool(details.get("command") or details.get("commandActions") or details.get("networkApprovalContext"))
        elif method == "item/fileChange/requestApproval":
            details = {"changes": changes, "grantRoot": raw.get("grantRoot")}
            can_approve = bool(changes) and changes_complete
        else:
            details = raw.get("permissions") or {}
            can_approve = bool(details) and isinstance(details, dict)
            scope = "turn"
        decisions = raw.get("availableDecisions")
        if isinstance(decisions, list):
            can_approve = can_approve and "accept" in decisions
        detail_text = json.dumps(details, ensure_ascii=True)
        return {"kind": "approval", "title": kind, "details": detail_text[:4000],
                "reason": str(raw.get("reason") or "")[:1000],
                "can_approve": can_approve and len(detail_text) <= 4000, "scope": scope,
                "revision": uuid.uuid4().hex if method == "item/fileChange/requestApproval" else None}

    def list(self, task_id):
        return [dict(r["view"], id=operation) for operation, r in self.requests.items() if r["task"] == task_id]

    def respond(self, task_id, operation, approve, answers, *, scope=None, revision=None):
        r = self.requests.get(operation)
        if not r or r["task"] != task_id:
            return False
        if r["view"]["kind"] == "question":
            keys = {q["id"] for q in r["view"]["questions"]}
            if not answers or set(answers) != keys or not all(v.strip() for v in answers.values()):
                raise ValueError("すべての質問に回答してください")
            if any(q["options"] and not q["allow_other"] and answers[q["id"]] not in q["options"]
                   for q in r["view"]["questions"]):
                raise ValueError("一覧から回答を選んでください")
            result = {"answers": {k: {"answers": [v]} for k, v in answers.items()}}
        elif approve is False:
            r["client"].decline_request(r["mid"], r["method"])
            self.close([operation], answered=True)
            return True
        elif approve is not True or not r["view"]["can_approve"]:
            raise ValueError("操作を確認してください")
        elif r["method"] == "item/fileChange/requestApproval":
            if revision != r["view"]["revision"]:
                raise ValueError("変更範囲を再度確認してください")
            result = {"decision": "accept"}
        elif r["method"] == "item/permissions/requestApproval":
            if scope != "turn":
                raise ValueError("このターン全体に適用する権限を確認してください")
            result = {"permissions": r["raw"]["permissions"], "scope": "turn"}
        else:
            result = {"decision": "accept"}
        r["client"].respond_request(r["mid"], result)
        self.close([operation], answered=True)
        return True

    def resolved(self, task_id, request_id):
        self.close([k for k, r in self.requests.items() if r["task"] == task_id and r["mid"] == request_id])

    def close(self, ids, *, answered=False):
        if not ids:
            return
        store.close_requests(self.db, ids, int(time.time()), answered=answered)
        tasks = {self.requests.pop(k)["task"] for k in ids if k in self.requests}
        for task_id in tasks:
            if not any(r["task"] == task_id for r in self.requests.values()):
                _, _, tools = self.activity.get(task_id, ("thinking", 0, set()))
                phase = "tool" if tools else "thinking"
                self.activity[task_id] = (phase, time.monotonic(), tools)
                store.observe(self.db, task_id, phase, int(time.time()))

    def finish(self, task_id, *, decline=False):
        matched = [k for k, r in self.requests.items() if r["task"] == task_id]
        if decline:
            for k in matched:
                r = self.requests[k]
                r["client"].decline_request(r["mid"], r["method"])
        self.close(matched)
        self.activity.pop(task_id, None)
        self.file_changes.pop(task_id, None)
