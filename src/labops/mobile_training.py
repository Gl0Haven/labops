"""Select a single launch owner per mobile queue entry and route measured slowdowns."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing

from .mobile_api import ApiError


def _identifier(value, *, request=False):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
        raise ApiError(400, "invalid_job_request")
    if request and not 8 <= len(value) <= 96:
        raise ApiError(400, "invalid_request_id")
    return value


class TrainingCoordinator:
    def __init__(self, root, relay, experiments, monitor):
        root.mkdir(parents=True, exist_ok=True)
        self.path = root / "training-routing.sqlite3"
        self.relay = relay
        self.experiments = experiments
        self.monitor = monitor
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS launch(
                device TEXT,queue TEXT,route TEXT NOT NULL,target TEXT,operation TEXT NOT NULL,
                automatic INTEGER NOT NULL,PRIMARY KEY(device,queue))""")
            db.execute("""CREATE TABLE IF NOT EXISTS direct_receipts(
                device TEXT,queue TEXT,state TEXT NOT NULL, PRIMARY KEY(device,queue))""")

    def _target(self, device, kind, choice):
        matches = [t["targetId"] for t in self.relay.targets(device)["items"] if t["kind"] == kind and t["granted"]]
        if choice is not None:
            if _identifier(choice) not in matches:
                raise ApiError(403, "target_not_granted")
            return choice
        if len(matches) > 1:
            raise ApiError(409, "choose_" + kind + "_target")
        return matches[0] if matches else None

    def request(self, device, body, *, automatic=False):
        if (set(body) - {"queueId","requestId","targetId","allowFallback"}
                or type(body.get("allowFallback",False)) is not bool):
            raise ApiError(400, "invalid_job_request")
        _identifier(body.get("requestId"), request=True)
        queue = _identifier(body.get("queueId"))
        context = self.experiments(device,"GET","/start-context",{"queueId":queue},{})
        fallback = body.get("allowFallback") is True and context.get("canFallback") is True
        operation = "train_" + hashlib.sha256((device + "/" + queue).encode()).hexdigest()[:48]
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("SELECT route,target,automatic FROM launch WHERE device=? AND queue=?",
                               (device,queue)).fetchone()
            if saved is None:
                if context["status"] not in ("QUEUED","WAIT_MANUAL","WAIT_AUTO","ASKED"):
                    raise ApiError(409,"queue_not_startable")
                target = self._target(device,"codex",body.get("targetId"))
                if not target and not fallback:
                    raise ApiError(409,"codex_target_required")
                route = "codex" if target else "background"
                db.execute("INSERT INTO launch VALUES(?,?,?,?,?,?)",(device,queue,route,target,operation,automatic))
            else:
                route,target,automatic = saved
                if route == "background":
                    receipt = db.execute("SELECT state FROM direct_receipts WHERE device=? AND queue=?",
                                         (device,queue)).fetchone()
                    if receipt:
                        return {"queueId":queue,"route":route,"requestId":operation,"state":receipt[0]}
                if body.get("targetId") and body["targetId"] != target:
                    raise ApiError(409,"launch_owner_already_selected")
                if route == "codex":
                    previous = self.relay.outcome(device,operation)
                    if previous is not None:
                        if previous["state"] != "cancelled" or not fallback:
                            return {"queueId":queue,"route":route,**previous}
                        # Cancellation is accepted only before the recipient has claimed the work.
                        route = "background"
                        db.execute("UPDATE launch SET route=? WHERE device=? AND queue=?",(route,device,queue))
        if route == "codex":
            prompt = (f"请在原会话核对并实施训练。LabOps 项目 {context['repoId']}，"
                      f"注册模板 {context['templateId']}，唯一队列项 {queue}。"
                      "读取该队列已冻结的配置与授权，经受管 background 启动，回报 run ID、启动时间和训练 ETA。"
                      "如已有进程，核对其身份并回报原运行。")
            result = self.relay.send(device, {"targetId":target,"text":prompt,"requestId":operation}, automatic=bool(automatic))
        else:
            if not fallback:
                raise ApiError(403,"fallback_not_granted")
            result = self.experiments(device,"POST","/start",{},
                                      {"queueId":queue,"requestId":operation,"fallback":True})
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("INSERT OR IGNORE INTO direct_receipts VALUES(?,?,?)",(device,queue,result["state"]))
        return {"queueId":queue,"route":route,"requestId":operation,"state":result["state"]}

    def diagnose(self, device, body, *, automatic=False):
        if set(body) - {"requestId","runId","targetId","planFirst","claudeTargetId"} or type(body.get("planFirst",False)) is not bool:
            raise ApiError(400,"invalid_job_request")
        request = _identifier(body.get("requestId"), request=True)
        run = _identifier(body.get("runId"))
        codex = self._target(device,"codex",body.get("targetId"))
        if not codex:
            raise ApiError(409,"codex_target_required")
        first = body.get("planFirst",False)
        target = self._target(device,"claude",body.get("claudeTargetId")) if first else codex
        if not target:
            raise ApiError(409,"claude_target_required")
        previous = self.relay.outcome(device,request)
        if previous is not None:
            saved = previous.get("state")
            if self.relay.job_matches(device, request, run, target, codex):
                return {"runId":run,"route":"claude" if first else "codex","requestId":request,"state":saved}
            raise ApiError(409,"idempotency_conflict")
        snapshot = self.monitor({"runId":run})
        from .mobile_monitor import matching_run_ids
        rows = {item["runId"]: item for item in snapshot.get("runs", [])}
        matching = matching_run_ids(rows, run)
        if len(matching) > 1:
            raise ApiError(409, "ambiguous_run_id")
        if not matching:
            raise ApiError(404,"run_not_found")
        row = rows[matching[0]]
        if snapshot.get("cache",{}).get("stale"):
            raise ApiError(409,"monitor_stale")
        evidence = [e for e in snapshot.get("evidence",[]) if e.get("runId") == row["runId"] and e.get("triggered")]
        sample = {"runId":run,"at":snapshot.get("generatedAt"),"progress":row.get("progress",{}),
                  "throughput":row.get("metrics",{}).get("throughput"),"eta":row.get("eta",{}),
                  "gpu":[{k:g[k] for k in ("utilizationPct","memoryUsedMiB","memoryTotalMiB","occupancy") if k in g}
                         for g in snapshot.get("host",{}).get("gpu",[])[:8]],"evidence":evidence[:5]}
        instructions = ("请先设计短对照，把原方案经 DeepSeek 中转给已指定的 Codex 实施。" if first else
                        "请诊断吞吐瓶颈，优先比较数据加载、CPU、I/O 与 GPU 等待，再设计短对照。")
        prompt = instructions + " 保留正式实验和质量标准，回报对照时的速度、显存、质量及 ETA。\n" + json.dumps(sample,ensure_ascii=False,separators=(",",":"))
        result = self.relay.send_diagnosis(device,request,run,target,codex,prompt,automatic=automatic)
        return {"runId":run,"route":"claude" if first else "codex",**result}
