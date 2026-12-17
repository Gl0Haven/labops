import tempfile
import unittest
from pathlib import Path

from labops.mobile_api import ApiError
from labops.mobile_inbox import TrainingInbox
from labops.mobile_relay import Relay
from labops.mobile_training import TrainingCoordinator


class TrainingRouteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.relay = Relay(self.root)
        self.starts = []
        self.fallback = True
        self.sample = {"generatedAt":"2026-12-01T10:00:00Z","runs":[{"runId":"run1","status":"running",
                       "eta":{"experiment":{"etaSeconds":1200}}}],"cache":{"stale":False},
                       "evidence":[{"runId":"run1","kind":"throughput_decline","triggered":True}]}
        self.jobs = TrainingCoordinator(self.root,self.relay,self.experiments,lambda _:self.sample)
        self.launch = {"requestId":"phone-start-01","queueId":"queue1","allowFallback":True}

    def experiments(self,device,method,path,params,body):
        self.assertEqual(device,"phone")
        if path == "/start-context":
            return {"queueId":"queue1","repoId":"toy","templateId":"toy.train","status":"QUEUED","canFallback":self.fallback}
        self.assertEqual((method,path),("POST","/start"))
        self.assertIs(body["fallback"],True)
        self.starts.append(body["requestId"])
        return {"state":"LAUNCHING"}

    def register(self,kind,auto=False):
        tid = self.relay.register("phone",{"kind":kind,"threadId":kind+"_thread","alias":kind})["targetId"]
        return tid,self.relay.grant("phone",tid,allow_auto=auto)["peerToken"]

    def peer(self,kind,token,action,**payload):
        return self.relay.peer(token,action,{"threadId":kind+"_thread",**payload},lambda _:True)

    def test_model_launch_review_then_claim_cannot_fall_back_on_timeout(self):
        codex,token = self.register("codex")
        out = self.jobs.request("phone",self.launch,automatic=True)
        self.assertEqual((out["route"],out["state"]),("codex","review"))
        self.assertIsNone(self.peer("codex",token,"claim")["item"])
        self.relay.decide("phone",out["requestId"])
        self.peer("codex",token,"claim")
        again = self.jobs.request("phone",dict(self.launch,requestId="phone-start-02"))
        self.assertEqual((again["state"],again["requestId"]),("claimed",out["requestId"]))
        self.assertFalse(self.starts)

    def test_explicit_fallback_requires_grant_and_no_outstanding_launch(self):
        self.fallback = False
        with self.assertRaisesRegex(ApiError,"codex_target_required"):
            self.jobs.request("phone",self.launch)
        self.assertFalse(self.starts)
        self.fallback = True
        codex,_ = self.register("codex")
        first = self.jobs.request("phone",self.launch)
        self.relay.decide("phone",first["requestId"],cancel=True)
        result = self.jobs.request("phone",self.launch)
        self.assertEqual(result["route"],"background")
        self.fallback = False
        self.assertEqual(self.jobs.request("phone",self.launch),result)
        self.assertEqual(self.starts,[first["requestId"]])

    def test_plan_reply_forwarded_once_and_released_only_by_owner(self):
        codex,c = self.register("codex")
        claude,h = self.register("claude")
        body = {"runId":"run1","requestId":"diagnose01","planFirst":True}
        first = self.jobs.diagnose("phone",body)
        self.assertEqual(first["route"],"claude")
        item = self.peer("claude",h,"claim")["item"]
        self.assertIn("throughput_decline",item["text"])
        reply = {"requestId":item["requestId"],"text":"Compare loader wait across two equal windows."}
        out = self.peer("claude",h,"reply",**reply)
        self.assertEqual(self.peer("claude",h,"reply",**reply),out)
        self.assertEqual(out["forward"]["state"],"review")
        self.assertIsNone(self.peer("codex",c,"claim")["item"])
        self.relay.decide("phone",out["forward"]["requestId"])
        child = self.peer("codex",c,"claim")["item"]
        self.assertEqual(child["text"],reply["text"])
        self.assertEqual(self.relay.deliveries("phone")["items"][0]["parentRequestId"],"diagnose01")
        self.assertEqual(self.jobs.diagnose("phone",body)["state"],"replied")

    def test_legacy_run_prefix_cannot_dispatch_when_two_runs_match(self):
        self.register("codex")
        prefix = "exp-run-0001"
        self.sample["runs"] = [{"runId": prefix + ".1111111111111111"}, {"runId": prefix + ".2222222222222222"}]
        with self.assertRaisesRegex(ApiError, "ambiguous_run_id"):
            self.jobs.diagnose("phone", {"runId": prefix, "requestId": "ambiguous-diagnose"})
        self.assertEqual(self.relay.deliveries("phone")["items"], [])

    def test_bilateral_grant_and_bounded_roundtrip(self):
        codex,c = self.register("codex",True)
        claude,h = self.register("claude",True)
        rid = "source-0001"
        self.relay.send("phone",{"requestId":rid,"targetId":codex,"text":"Review"},automatic=True)
        for turn in range(5):
            kind,token,partner = ("codex",c,claude) if turn%2 == 0 else ("claude",h,codex)
            self.assertEqual(self.peer(kind,token,"claim")["item"]["requestId"],rid)
            self.peer(kind,token,"reply",requestId=rid,text="Result")
            if turn == 4:
                with self.assertRaisesRegex(ApiError,"forward_limit"):
                    self.peer(kind,token,"forward",requestId=rid,targetId=partner)
            else:
                out = self.peer(kind,token,"forward",requestId=rid,targetId=partner)
                self.assertEqual(out["state"],"pending")
                rid = out["requestId"]

    def test_reminders_use_distinct_observations_and_retire_recovered_forecasts(self):
        inbox = TrainingInbox(self.root)
        inbox.subscribe("phone",{"runId":"run1","minutesBefore":30,"deadline":"2026-12-01T10:10:00Z"})
        for _ in range(2):
            inbox.evaluate(self.sample,lambda _:True)
        self.assertEqual({i["kind"] for i in inbox.items("phone")["items"]},{"slow","near_end"})
        self.sample["generatedAt"] = "2026-12-01T10:01:00Z"
        inbox.evaluate(self.sample,lambda _:True)
        self.assertIn("over_deadline",{i["kind"] for i in inbox.items("phone")["items"]})
        inbox.mark_read("phone",{"runId":"run1","kind":"slow"})
        self.assertFalse(inbox.items("another")["items"])
        self.sample["generatedAt"] = "2026-12-01T10:03:00Z"
        self.sample["runs"][0]["status"]="completed"
        inbox.evaluate(self.sample,lambda _:True)
        self.assertEqual([i["kind"] for i in inbox.items("phone")["items"]],["completed"])

    def test_one_slowdown_episode_generates_one_codex_diagnosis(self):
        target,token = self.register("codex",True)
        inbox = TrainingInbox(self.root)
        inbox.subscribe("phone",{"runId":"run1","diagnoseSlowdown":True,"codexTargetId":target})
        for _ in range(2):
            inbox.evaluate(self.sample,lambda _:True)
            inbox.dispatch_slowdowns(lambda _:True,self.jobs.diagnose)
        self.assertEqual(len(inbox.items("phone")["diagnoses"]),1)
        self.assertEqual(len(self.relay.deliveries("phone")["items"]),1)
        self.assertIsNotNone(self.peer("codex",token,"claim")["item"])
