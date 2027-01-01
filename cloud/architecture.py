#!/usr/bin/env python3
"""
TripMate architecture diagrams, as code (mingrammer `diagrams`).

Drawn from the code on branch feat/production-ready (31 Dec 2026), after the production fixes. Built
and tested: the tripmate/ package (async LangGraph graph, background runs, sign-in, quotas, MCP
sessions), the web UI, CI, and the Terraform for both deployments: Plan A (diagram 1, deploy/ecs: ECS
Fargate behind CloudFront and an internal ALB, SQS workers, RDS) and Plan B (diagram 1b,
deploy/agentcore: Amazon Bedrock AgentCore). In use in AWS today: Claude on Amazon Bedrock and the
least-privilege IAM identity. Neither plan is deployed yet; their boxes say "Terraform written".

Each diagram is also a FLOW: edges carry step numbers, and the steps (title and the edges they light
up) are written to flows.json. What each step SAYS is in steps.py, matched by step title, so a step
added or renamed here needs its text there too. build_cloud.py turns the SVGs + flows.json + steps.py
+ details.py into the interactive TRIPMATE-ARCHITECTURE.html. Node ids are stable (nodeid=...) so the
viewer can find them.

    python cloud/architecture.py        # needs `pip install -r requirements-docs.txt` and graphviz
"""
import json
import pathlib

from diagrams import Cluster, Diagram, Edge
from diagrams.aws.compute import ECR, Fargate, Lambda
from diagrams.aws.database import Dynamodb, RDSPostgresqlInstance
from diagrams.aws.general import Users as AwsUsers
from diagrams.aws.integration import SQS
from diagrams.aws.management import CloudwatchLogs
from diagrams.aws.ml import Bedrock
from diagrams.aws.network import ALB, APIGateway, CloudFront, CloudMap, Endpoint, NATGateway
from diagrams.aws.security import (
    IAM,
    WAF,
    Cognito,
    IAMRole,
    IdentityAndAccessManagementIamPermissions,
    SecretsManager,
)
from diagrams.aws.storage import S3
from diagrams.onprem.ci import GithubActions
from diagrams.onprem.client import User, Users
from diagrams.onprem.database import Postgresql
from diagrams.onprem.network import Internet
from diagrams.onprem.vcs import Github
from diagrams.programming.flowchart import (
    Action,
    Decision,
    Delay,
    Document,
    InputOutput,
    Inspection,
    ManualInput,
    MultipleDocuments,
    Preparation,
    StartEnd,
)
from diagrams.programming.framework import Fastapi
from diagrams.programming.language import Python

HERE = pathlib.Path(__file__).resolve().parent
OUT = HERE / "out"
OUT.mkdir(exist_ok=True)

BASE_ATTR = {"fontsize": "15", "bgcolor": "white", "pad": "0.5", "splines": "spline", "nodesep": "0.6",
             "ranksep": "1.2", "fontname": "Helvetica"}
NODE_ATTR = {"fontname": "Helvetica", "fontsize": "12"}
EDGE_ATTR = {"fontname": "Helvetica", "fontsize": "11"}

GREEN = "darkgreen"   # inside AWS on a private path, or the allowed path through a check
RED = "firebrick"     # leaves AWS for the internet, a blocked path, or a risk worth knowing
REGISTRY = []


class Flow:
    """One diagram's step-through: edges labelled with step numbers, steps written to flows.json (text: steps.py)."""

    def __init__(self, key, file, title):
        self.key, self.file, self.title, self.steps = key, file, title, []
        REGISTRY.append(self)

    def step(self, title, nodes=()):
        self.steps.append({"t": title, "e": [], "n": [n if isinstance(n, str) else n.nodeid for n in nodes]})
        return len(self.steps)

    def link(self, a, b, n, label="", **attrs):
        self.steps[n - 1]["e"].append([a.nodeid, b.nodeid])
        a >> Edge(label=f"{n}  {label}" if label else str(n), **attrs) >> b


def diagram(flow, **extra):
    return Diagram(flow.title, filename=str(OUT / flow.file), show=False, direction=extra.pop("direction", "LR"),
                   outformat=["png", "svg"], graph_attr=BASE_ATTR | extra, node_attr=NODE_ATTR, edge_attr=EDGE_ATTR)


# =========================================================================== #
# 1. PLAN A: TRIPMATE ON ECS FARGATE (Terraform: deploy/ecs), THE FULL ARCHITECTURE ON ONE PAGE.
#
# CloudFront (+ WAF) reaches an INTERNAL ALB through a VPC origin, so nothing but CloudFront is public.
# The API service records the run (owner, quota) in RDS and puts a job on SQS; the worker service runs
# the graph, with long-lived stdio MCP servers inside its task, Bedrock through a VPC endpoint and the
# tool APIs through the NAT. The browser polls the run; approval queues a resume job.
# =========================================================================== #
f = Flow("full", "tripmate-01-full", "Plan A (ECS Fargate): TripMate on one page (Terraform in deploy/ecs)")
a_ask = f.step("A traveller signs in and asks for a trip")
a_queue = f.step("The API records the run and queues a job")
a_take = f.step("A worker takes the job")
a_fast = f.step("Guardrail and routing run on the fast model")
a_tools = f.step("Flight, hotel and weather agents run in parallel")
a_draft = f.step("Sonnet drafts, and a critic checks the draft")
a_pause = f.step("The run pauses and its state is saved")
a_poll = f.step("The browser polls, and the traveller approves")
a_final = f.step("A worker resumes the run and writes the final plan")
a_keys = f.step("Keys and permissions")
a_logs = f.step("Logs and alarms")
a_ship = f.step("How new code gets there")
a_evals = f.step("How quality is measured")
with diagram(f, ranksep="1.1"):
    users = AwsUsers("Travellers\nbrowser", nodeid="travellers")
    dev = User("Developer\nbuilds · evals", nodeid="developer")
    with Cluster("AWS account  ·  us-east-1  ·  Terraform written, not deployed"):
        with Cluster("Edge"):
            cdn = CloudFront("CloudFront\nHTTPS · VPC origin", nodeid="a_cloudfront")
            waf = WAF("AWS WAF\nmanaged rules · rate limit", nodeid="a_waf")
        cog = Cognito("Cognito\nsign-in (PKCE)", nodeid="a_cognito")
        with Cluster("VPC  ·  two AZs"):
            with Cluster("Public subnets"):
                nat = NATGateway("NAT gateway\none, or one per AZ", nodeid="nat")
            with Cluster("Private subnets"):
                alb = ALB("Internal ALB\nno public address", nodeid="alb")
                with Cluster("ECS Fargate  ·  ARM64  ·  one image"):
                    api = Fargate("API service\nFastAPI /v1 · owner · quotas", nodeid="a_api")
                    worker = Fargate("Worker service\nthe LangGraph graph", nodeid="a_worker")
                    mcp_w = Python("Weather MCP server\nstdio, long-lived", nodeid="mcp_weather")
                    mcp_a = Python("AviationStack MCP 1.8.1\nstdio, long-lived", nodeid="mcp_aviation")
                rds = RDSPostgresqlInstance("RDS PostgreSQL 17\ncheckpoints + runs", nodeid="rds")
                vpce = Endpoint("VPC endpoint\nbedrock-runtime", nodeid="vpce")
        sqs = SQS("SQS jobs queue\n+ dead-letter queue", nodeid="a_sqs")
        with Cluster("Amazon Bedrock  (in use today)"):
            haiku = Bedrock("Claude Haiku 4.5\nfast tier", nodeid="haiku")
            sonnet = Bedrock("Claude Sonnet 4.6\nsmart tier", nodeid="sonnet")
            bguard = Bedrock("Bedrock Guardrails\npinned version", nodeid="bedrock_guardrails")
        secrets = SecretsManager("Secrets Manager\ntool keys · DB password", nodeid="secrets")
        role = IAMRole("Task roles\napi: SendMessage only\nworker: Bedrock + queue", nodeid="task_role")
        logs = CloudwatchLogs("CloudWatch\nJSON logs · 2 alarms", nodeid="cloudwatch")
        ecr = ECR("ECR\nimmutable image tags", nodeid="ecr")
    with Cluster("Third-party APIs  (internet)"):
        tavily = Internet("Tavily MCP\nremote, HTTPS", nodeid="tavily")
        av_api = Internet("AviationStack API", nodeid="aviationstack_api")
        owm = Internet("OpenWeatherMap API", nodeid="openweather")
    with Cluster("Delivery"):
        gh = Github("GitHub repo", nodeid="github")
        gha = GithubActions("GitHub Actions CI\nlint · types · audit · tests", nodeid="gha")

    f.link(users, cdn, a_ask, "HTTPS + access token", color=RED)
    f.link(waf, cdn, a_ask, "attached", style="dotted")
    f.link(cdn, alb, a_ask, "VPC origin", color=GREEN)
    f.link(alb, api, a_ask, "POST /v1/runs", color=GREEN)
    f.link(api, cog, a_ask, "verify token (JWKS)", style="dotted")
    f.link(api, rds, a_queue, "run + owner + quota", color=GREEN)
    f.link(api, sqs, a_queue, "job", color=GREEN)
    f.link(api, users, a_queue, "202 + run_id", style="dashed", constraint="false")
    f.link(sqs, worker, a_take, "long poll", color=GREEN)
    f.link(worker, vpce, a_fast, "InvokeModel", color=GREEN)
    f.link(vpce, haiku, a_fast, "guardrail · route_request tool", color=GREEN)
    f.link(vpce, bguard, a_fast, "ApplyGuardrail", color=GREEN, style="dashed")
    f.link(worker, mcp_w, a_tools, "stdio session")
    f.link(worker, mcp_a, a_tools, "stdio session")
    f.link(worker, nat, a_tools, "Tavily search")
    f.link(mcp_w, nat, a_tools, "OpenWeatherMap call")
    f.link(mcp_a, nat, a_tools, "AviationStack call")
    f.link(nat, tavily, a_tools, "HTTPS search", color=RED)
    f.link(nat, owm, a_tools, "HTTPS weather", color=RED)
    f.link(nat, av_api, a_tools, "HTTPS flights", color=RED)
    f.link(vpce, sonnet, a_draft, "draft (Haiku if throttled)", color=GREEN)
    f.steps[a_draft - 1]["n"] += ["a_worker", "haiku"]
    f.link(worker, rds, a_pause, "checkpoint + progress", color=GREEN)
    f.link(users, cdn, a_poll, "poll every 2 s · approve", color=RED)
    f.steps[a_poll - 1]["n"] += ["alb", "a_api", "rds", "a_sqs"]
    f.link(rds, worker, a_final, "resume from checkpoint", color=GREEN, style="dashed")
    f.steps[a_final - 1]["n"] += ["a_sqs", "sonnet"]
    f.link(secrets, worker, a_keys, "keys at task start", style="dotted")
    f.link(role, worker, a_keys, "temporary credentials", style="dotted")
    f.link(worker, logs, a_logs, "JSON logs, run_id", style="dotted")
    f.link(api, logs, a_logs, "JSON logs", style="dotted")
    f.link(gh, gha, a_ship, "push / PR")
    f.link(dev, ecr, a_ship, "build + push (runbook)")
    f.link(ecr, api, a_ship, "rolling deploy", style="dashed")
    f.link(dev, haiku, a_evals, "run_evals.py", style="dashed")
    f.link(dev, sonnet, a_evals, "e2e + judge", style="dashed")


# =========================================================================== #
# 1b. PLAN B: THE SAME APP ON AMAZON BEDROCK AGENTCORE (Terraform: deploy/agentcore).
#
# AgentCore Runtime runs the agent container (POST /invocations and GET /ping on port 8080), one microVM
# per session (session id = run id), recycled after 15 idle minutes, so checkpoints live in AgentCore
# Memory. The BFF (API Gateway + Lambda + DynamoDB) owns sign-in, ownership, quotas and run IDs. Tools
# sit behind AgentCore Gateway (signed with SigV4) with the keys in AgentCore Identity. diagrams 0.25.1
# has no AgentCore icon, so the AgentCore boxes use the Bedrock one.
# =========================================================================== #
f = Flow("agentcore", "tripmate-01b-agentcore", "Plan B (Bedrock AgentCore): the same app, serverless (Terraform in deploy/agentcore)")
b_open = f.step("A traveller opens TripMate")
b_auth = f.step("The thin API checks who is asking")
b_start = f.step("The API records the run and starts a session")
b_fast = f.step("Guardrail and routing run on the fast model")
b_tools = f.step("Tools go through AgentCore Gateway")
b_draft = f.step("Sonnet drafts the itinerary")
b_pause = f.step("The run pauses and the checkpoint goes to AgentCore Memory")
b_idle = f.step("Fifteen idle minutes: the microVM is recycled")
b_resume = f.step("The traveller approves and a new microVM resumes")
b_final = f.step("Sonnet writes the final plan")
b_obs = f.step("Traces and alarms")
b_ship = f.step("How new code gets there")
b_evals = f.step("How quality is measured")
with diagram(f, ranksep="1.0"):
    users = AwsUsers("Travellers\nbrowser", nodeid="travellers")
    dev = User("Developer\nbuilds · evals", nodeid="developer")
    with Cluster("AWS account  ·  us-east-1  ·  Terraform written, not deployed"):
        with Cluster("Edge"):
            cdn = CloudFront("CloudFront\nHTTPS: UI + /v1/*", nodeid="ac_cloudfront")
            waf = WAF("AWS WAF\nmanaged rules · rate limit", nodeid="ac_waf")
            ui = S3("S3 (private)\nstatic web UI", nodeid="ac_s3")
        cog = Cognito("Cognito\nsign-in (PKCE)", nodeid="ac_cognito")
        with Cluster("Thin API (BFF)"):
            apigw = APIGateway("API Gateway\nJWT check · throttling", nodeid="ac_apigw")
            bff = Lambda("BFF Lambda\nowner check · quota · run_id", nodeid="ac_bff")
            runs = Dynamodb("DynamoDB\nruns + daily quotas (TTL)", nodeid="ac_runs")
        with Cluster("Amazon Bedrock AgentCore"):
            with Cluster("AgentCore Runtime  ·  TripMate LangGraph container"):
                vm1 = Bedrock("Session microVM\nthe draft run", nodeid="ac_vm_draft")
                vm2 = Bedrock("New microVM, same session\nresume after approval", nodeid="ac_vm_resume")
                ver = Document("Versions + endpoints\nprod: pinned version\nDEFAULT: latest", nodeid="ac_versions")
            mem = Bedrock("AgentCore Memory\nLangGraph checkpoints", nodeid="ac_memory")
            gw = Bedrock("AgentCore Gateway\none MCP endpoint (AWS_IAM)", nodeid="ac_gateway")
            ident = Bedrock("AgentCore Identity\ntool API keys (write-only)", nodeid="ac_identity")
            obs = Bedrock("AgentCore Observability\nOpenTelemetry", nodeid="ac_observability")
        with Cluster("Amazon Bedrock  (in use today)"):
            haiku = Bedrock("Claude Haiku 4.5\nfast tier", nodeid="haiku")
            sonnet = Bedrock("Claude Sonnet 4.6\nsmart tier", nodeid="sonnet")
            bguard = Bedrock("Bedrock Guardrails\npinned version", nodeid="bedrock_guardrails")
        cw = CloudwatchLogs("CloudWatch\ntraces · logs · alarms", nodeid="cloudwatch")
        ecr = ECR("ECR\nimmutable image tags", nodeid="ac_ecr")
    with Cluster("Third-party APIs  (internet)"):
        tav = Internet("Tavily MCP\nremote MCP target", nodeid="tavily")
        av = Internet("AviationStack API\nOpenAPI target", nodeid="ac_aviationstack")
        owm = Internet("OpenWeatherMap API\nOpenAPI target", nodeid="ac_openweather")
    with Cluster("Delivery"):
        gh = Github("GitHub repo", nodeid="github")
        gha = GithubActions("GitHub Actions CI\ntests · eval dry run · tf validate", nodeid="gha")

    f.link(users, cdn, b_open, "HTTPS", color=RED)
    f.link(cdn, ui, b_open, "UI files (OAC)", color=GREEN)
    f.link(waf, cdn, b_open, "attached", style="dotted")
    f.link(cdn, apigw, b_auth, "/v1/* + origin secret", color=GREEN)
    f.link(apigw, cog, b_auth, "verify JWT", style="dotted")
    f.link(apigw, bff, b_start, "invoke BFF", color=GREEN)
    f.link(bff, runs, b_start, "run_id + owner + quota", color=GREEN)
    f.link(bff, vm1, b_start, "InvokeAgentRuntime\nsession id = run_id", color=GREEN)
    f.link(bff, users, b_start, "202 + run_id", style="dashed", constraint="false")
    f.link(vm1, haiku, b_fast, "guardrail · route_request tool", color=GREEN)
    f.link(vm1, bguard, b_fast, "ApplyGuardrail", color=GREEN, style="dashed")
    f.link(vm1, gw, b_tools, "MCP tool calls, SigV4", color=GREEN)
    f.link(gw, ident, b_tools, "API keys", style="dotted")
    f.link(gw, tav, b_tools, "HTTPS + API key", color=RED)
    f.link(gw, av, b_tools, "HTTPS + API key", color=RED)
    f.link(gw, owm, b_tools, "HTTPS + API key", color=RED)
    f.link(vm1, sonnet, b_draft, "draft (Haiku if throttled)", color=GREEN)
    f.link(vm1, mem, b_pause, "checkpoint at interrupt()", color=GREEN)
    f.link(vm1, runs, b_pause, "progress + status", style="dashed")
    f.link(vm1, vm2, b_idle, "15 min idle: microVM ends, memory wiped", color=RED, style="dotted")
    f.steps[b_resume - 1]["n"] += ["travellers", "ac_cloudfront", "ac_apigw"]
    f.link(bff, vm2, b_resume, "same session id", color=GREEN)
    # Drawn vm2 -> mem with dir="back" (the arrow still points at vm2): graphviz could not route mem -> vm2.
    f.link(vm2, mem, b_resume, "load checkpoint", color=GREEN, style="dashed", dir="back")
    f.link(vm2, sonnet, b_final, "final plan", color=GREEN)
    f.link(vm2, runs, b_final, "result", style="dashed")
    f.steps[b_final - 1]["n"] += ["travellers"]
    f.link(vm1, obs, b_obs, "OTel traces", style="dotted")
    f.link(obs, cw, b_obs, "traces · metrics · alarms", style="dotted")
    f.link(gh, gha, b_ship, "push / PR")
    f.link(dev, ecr, b_ship, "build + push (runbook)")
    f.link(ecr, ver, b_ship, "new immutable version")
    f.link(ver, vm1, b_ship, "prod endpoint serves sessions", style="dashed")
    f.link(dev, haiku, b_evals, "run_evals.py", style="dashed")
    f.link(dev, sonnet, b_evals, "e2e + judge", style="dashed")


# =========================================================================== #
# 2. THE AGENT WORKFLOW (the LangGraph graph in tripmate/graph.py).
#
# supervisor (guardrail, then routing through a forced tool call) -> flight, hotel and weather IN
# PARALLEL -> a deferred join -> budget (if selected) -> itinerary -> a bounded critic -> interrupt for
# a person -> final agent (+ sources) -> output check. Feedback goes back through the guardrail.
# =========================================================================== #
f = Flow("workflow", "tripmate-02-workflow", "Agent workflow: the LangGraph graph (tripmate/graph.py)")
w_in = f.step("A request enters the graph")
w_guard = f.step("The guardrail decides first")
w_block = f.step("Anything that isn't travel stops here")
w_route = f.step("The supervisor picks agents with a forced tool call")
w_par = f.step("Flight, hotel and weather run in parallel")
w_join = f.step("The join waits for every branch")
w_budget = f.step("The budget agent uses their results")
w_draft = f.step("The itinerary agent writes a draft")
w_critic = f.step("A critic checks it, with at most one revision")
w_pause = f.step("The graph pauses for a person")
w_review = f.step("Approve, or send feedback")
w_out = f.step("The final plan gets sources and an output check")
with diagram(f, direction="TB", ranksep="0.7", nodesep="0.8", pad="1.2"):
    start = StartEnd("Trip request\nPOST /v1/runs, a background job", nodeid="wf_start")
    guard = Decision("Input guardrail\nrules · Bedrock Guardrails · classifier", nodeid="wf_guard")
    blocked = Action("Blocked\nsafe message, no tools run", nodeid="wf_blocked")
    route = Decision("Supervisor routing\nforced route_request tool · Haiku", nodeid="wf_route")
    with Cluster("Run in parallel  ·  only the selected ones  ·  timeout · retry · degrade"):
        flight = Action("Flight agent\nAviationStack MCP + Haiku", nodeid="wf_flight")
        hotel = Action("Hotel agent\nTavily MCP + sources", nodeid="wf_hotel")
        weather = Action("Weather agent\nweather MCP", nodeid="wf_weather")
    gather = Preparation("Join\ndeferred node", nodeid="wf_gather")
    budget = Action("Budget agent\nHaiku, when selected", nodeid="wf_budget")
    itin = Action("Itinerary agent\nSonnet, Haiku if throttled", nodeid="wf_itinerary")
    critic = Decision("Critic\nHaiku checks budget · days · place", nodeid="wf_critic")
    human = ManualInput("Human approval\nLangGraph interrupt()", nodeid="wf_human")
    ckpt = Postgresql("Checkpointer\nPostgres or AgentCore Memory", nodeid="wf_checkpointer")
    fb = Decision("Feedback guardrail\nrevisions only", nodeid="wf_feedback")
    final = Action("Final agent\nSonnet + sources added by code", nodeid="wf_final")
    out = Inspection("Output check\nredact secrets · Bedrock Guardrails", nodeid="wf_output")
    end = StartEnd("Final plan", nodeid="wf_end")

    f.link(start, guard, w_in)
    f.link(guard, route, w_guard, "travel", color=GREEN)
    f.link(guard, blocked, w_block, "off-topic · harmful · injection · can't decide", color=RED)
    f.link(route, flight, w_route, "fan-out")
    f.link(route, hotel, w_route, "fan-out")
    f.link(route, weather, w_route, "fan-out")
    f.steps[w_par - 1]["n"] += ["wf_flight", "wf_hotel", "wf_weather"]
    f.link(flight, gather, w_join)
    f.link(hotel, gather, w_join)
    f.link(weather, gather, w_join)
    f.link(gather, budget, w_budget, "if selected")
    f.link(budget, itin, w_draft)
    f.link(gather, itin, w_draft, "no budget agent", style="dashed")
    f.link(itin, critic, w_critic, "draft")
    f.link(critic, itin, w_critic, "revise once", color=RED, style="dashed")
    f.link(critic, human, w_pause, "ok", color=GREEN)
    f.link(human, ckpt, w_pause, "state saved", style="dotted")
    f.link(human, final, w_review, "approve", color=GREEN)
    f.link(human, fb, w_review, "revise + feedback", style="dashed")
    f.link(fb, final, w_review, "passes", color=GREEN)
    f.link(fb, blocked, w_review, "blocked", color=RED, style="dashed")
    f.link(final, out, w_out)
    f.link(out, end, w_out, color=GREEN)


# =========================================================================== #
# 3. END TO END: ONE TRIP REQUEST, FROM THE BROWSER TO THE FINAL PLAN.
#
# Whatever the host (laptop, ECS Fargate or AgentCore): the API answers 202 at once and the run goes
# to a background job; the graph checks, routes, fans out to three specialists at once, joins, drafts,
# self-reviews and pauses; the browser polls; approval resumes the run from its checkpoint.
# =========================================================================== #
f = Flow("e2e", "tripmate-03-e2e", "End to end: one trip request, from the browser to the final plan")
e_req = f.step("The traveller sends a request")
e_queue = f.step("The API answers at once and queues the run")
e_guard = f.step("Guardrail check on Haiku")
e_route = f.step("The supervisor routes on Haiku")
e_par = f.step("Flight, hotel and weather agents run at the same time")
e_budget = f.step("The budget agent checks the cost")
e_itin = f.step("Sonnet writes the draft and Haiku reviews it")
e_pause = f.step("The run pauses; the browser has been polling")
e_resume = f.step("The traveller approves and the run resumes")
e_final = f.step("Sonnet writes the final plan, which is checked and returned")
with diagram(f, ranksep="0.9", nodesep="0.45"):
    trav = Users("Traveller\nweb UI", nodeid="e_traveller")
    with Cluster("TripMate  ·  laptop, ECS Fargate or AgentCore"):
        api = Fastapi("API\n/v1/runs", nodeid="e_api")
        job = Delay("Background job\ntask · SQS worker · AgentCore session", nodeid="e_executor")
        with Cluster("LangGraph graph  ·  tripmate/graph.py"):
            g_guard = Decision("Input guardrail", nodeid="e_guard")
            g_sup = Decision("Supervisor routing", nodeid="e_supervisor")
            g_flight = Action("Flight agent", nodeid="e_flight")
            g_hotel = Action("Hotel agent", nodeid="e_hotel")
            g_weather = Action("Weather agent", nodeid="e_weather")
            g_budget = Action("Budget agent", nodeid="e_budget")
            g_itin = Action("Itinerary agent", nodeid="e_itinerary")
            g_critic = Decision("Critic", nodeid="e_critic")
            g_human = ManualInput("Human approval\ninterrupt()", nodeid="e_human")
            g_final = Action("Final agent\n+ output check", nodeid="e_final")
        wserver = Python("Weather MCP server\nstdio · our own code", nodeid="e_weather_mcp")
        aserver = Python("AviationStack MCP 1.8.1\nstdio · pinned", nodeid="e_aviation_mcp")
    ck = Postgresql("Checkpoints + run register\nPostgres · AgentCore Memory + DynamoDB", nodeid="e_checkpointer")
    with Cluster("Amazon Bedrock  ·  us-east-1"):
        e_haiku = Bedrock("Claude Haiku 4.5\nfast tier", nodeid="haiku")
        e_sonnet = Bedrock("Claude Sonnet 4.6\nsmart tier", nodeid="sonnet")
    with Cluster("Third-party APIs  (internet)"):
        e_av = Internet("AviationStack API", nodeid="aviationstack_api")
        e_tavily = Internet("Tavily MCP server\nmcp.tavily.com", nodeid="tavily")
        e_owm = Internet("OpenWeatherMap API", nodeid="openweather")

    f.link(trav, api, e_req, "POST /v1/runs + token")
    f.link(api, trav, e_queue, "202 + run_id", style="dashed", constraint="false")
    f.link(api, job, e_queue, "job")
    f.link(job, g_guard, e_queue, "run")
    f.link(g_guard, e_haiku, e_guard, "classify")
    f.link(g_guard, g_sup, e_route, "travel", color=GREEN)
    f.link(g_sup, e_haiku, e_route, "route_request tool")
    f.link(g_sup, g_flight, e_par, "fan-out")
    f.link(g_sup, g_hotel, e_par, "fan-out")
    f.link(g_sup, g_weather, e_par, "fan-out")
    f.link(g_flight, aserver, e_par, "stdio")
    f.link(aserver, e_av, e_par, "HTTPS", color=RED)
    f.link(g_hotel, e_tavily, e_par, "tavily_search", color=RED)
    f.link(g_weather, wserver, e_par, "stdio")
    f.link(wserver, e_owm, e_par, "HTTPS", color=RED)
    f.link(g_flight, g_budget, e_budget, "join")
    f.link(g_hotel, g_budget, e_budget, "join")
    f.link(g_weather, g_budget, e_budget, "join")
    f.link(g_budget, e_haiku, e_budget, "estimate costs")
    f.link(g_budget, g_itin, e_itin)
    f.link(g_itin, e_sonnet, e_itin, "write draft")
    f.link(g_itin, g_critic, e_itin, "draft")
    f.link(g_critic, e_haiku, e_itin, "review_itinerary tool")
    f.link(g_critic, g_human, e_pause, "ok")
    f.link(g_human, ck, e_pause, "checkpoint + status")
    f.link(trav, api, e_pause, "GET /v1/runs/{id} every 2 s", style="dashed")
    f.link(trav, api, e_resume, "POST approval")
    f.link(api, job, e_resume, "resume job")
    f.link(ck, g_human, e_resume, "resume from checkpoint", style="dashed", constraint="false")
    f.link(g_human, g_final, e_resume, "approved", color=GREEN)
    f.link(g_final, e_sonnet, e_final, "write final plan")
    f.link(g_final, ck, e_final, "result", style="dashed")
    f.link(api, trav, e_final, "final plan (next poll)", style="dashed", constraint="false")


# =========================================================================== #
# 4. THE GUARDRAIL, LAYER BY LAYER (tripmate/guardrails.py).
#
# Input: rules -> Bedrock Guardrails (a pinned version; required in production) -> Haiku classifier with
# one retry; anything that can't decide fails closed. Tool output is wrapped as untrusted data. Output:
# redact, then Bedrock Guardrails on the answer; in the browser, DOMPurify and the CSP.
# =========================================================================== #
f = Flow("guardrail", "tripmate-04-guardrail", "The guardrail, layer by layer")
g_rules = f.step("Layer 1: cheap rules first")
g_managed = f.step("Layer 2: managed filters, at a pinned version")
g_clf = f.step("Layer 3: the classifier judges intent")
g_fail = f.step("If it can't decide, it blocks")
g_tools = f.step("Tool and web results are fenced off")
g_out = f.step("The answer is checked on the way out")
with diagram(f, ranksep="1.0"):
    text = InputOutput("User request\nor revision feedback", nodeid="g_text")
    rules = Decision("Layer 1 · rules\nempty · too long · injection phrases", nodeid="g_rules")
    g_bg = Bedrock("Layer 2 · Bedrock Guardrails\nApplyGuardrail, pinned version", nodeid="bedrock_guardrails")
    clf = Bedrock("Layer 3 · classifier\nClaude Haiku 4.5", nodeid="g_classifier")
    retry = Delay("One retry", nodeid="g_retry")
    failc = Action("Fail closed\nerror · bad JSON · unknown label · outage", nodeid="g_fail_closed")
    allow = Action("Allowed\non to the supervisor", nodeid="g_allowed")
    block = Action("Blocked\nsafe message per category", nodeid="g_blocked")
    tools = Internet("Tool and web results", nodeid="g_tool_results")
    wrap = Preparation("untrusted() wrapper\n<tool_data> + system note", nodeid="g_untrusted")
    prompts = Action("Agent prompts", nodeid="g_agent_prompts")
    finalt = Document("Final plan text", nodeid="g_final_text")
    redact = Inspection("Redact secrets\nAWS keys · API keys · private keys", nodeid="g_redact")
    bgo = Bedrock("Bedrock Guardrails\nOUTPUT, pinned version", nodeid="g_bedrock_output")
    shown = StartEnd("Shown to the traveller\nDOMPurify + CSP in the browser", nodeid="g_shown")
    withheld = Action("Withheld\nsafe message", nodeid="g_withheld")

    f.link(text, rules, g_rules)
    f.link(rules, block, g_rules, "injection phrase · too long", color=RED)
    f.link(rules, g_bg, g_managed, "passed")
    f.link(g_bg, block, g_managed, "intervened", color=RED)
    f.link(g_bg, clf, g_clf, "passed (off only in local runs)")
    f.link(clf, allow, g_clf, "travel", color=GREEN)
    f.link(clf, block, g_clf, "off_topic · harmful · prompt_injection", color=RED)
    f.link(clf, retry, g_fail, "unreadable reply", style="dashed")
    f.link(retry, failc, g_fail, "still no answer", color=RED)
    f.link(g_bg, failc, g_fail, "unreachable", color=RED, style="dashed")
    f.link(failc, block, g_fail, color=RED)
    f.link(tools, wrap, g_tools)
    f.link(wrap, prompts, g_tools, "as data, never as orders")
    f.link(finalt, redact, g_out)
    f.link(redact, bgo, g_out)
    f.link(bgo, shown, g_out, "passed", color=GREEN)
    f.link(bgo, withheld, g_out, "intervened or unreachable", color=RED)


# =========================================================================== #
# 5. IDENTITY, SECRETS AND TRUST BOUNDARIES.
#
# Travellers sign in with Cognito; every run has an owner and anyone else gets 404. Locally the app uses
# a dedicated IAM user; in AWS, roles with no keys. Tool keys: .env locally, write-only secrets in AWS;
# each MCP subprocess gets only its own key; keys never travel in URLs or logs.
# =========================================================================== #
f = Flow("identity", "tripmate-05-identity", "Identity, secrets and trust boundaries")
i_users = f.step("Travellers sign in; every run has an owner")
i_local = f.step("Locally: a dedicated IAM user")
i_aws = f.step("In AWS: roles, with no keys at all")
i_models = f.step("Two models only, and only through their profiles")
i_keys = f.step("Tool keys: .env locally, write-only secrets in AWS")
i_mcp = f.step("Each MCP server gets only its own key")
i_header = f.step("Keys never travel in URLs")
i_errors = f.step("Errors, logs and the image give nothing away")
with diagram(f, ranksep="1.1"):
    callers = Users("Travellers\nweb UI", nodeid="i_callers")
    i_cog = Cognito("Cognito\nsign-in, PKCE", nodeid="i_cognito")
    i_dev = User("Developer laptop", nodeid="i_developer")
    profile = IAM("AWS profile 'tripmate'\nIAM user tripmate-bedrock", nodeid="i_iam_user")
    policy = IdentityAndAccessManagementIamPermissions("Least-privilege policies\n2 inference profiles", nodeid="i_policy")
    i_role = IAMRole("Task / runtime roles\nTerraform, no keys", nodeid="task_role")
    exrole = IAMRole("Task execution role\npull image · read 2 secrets", nodeid="i_exec_role")
    with Cluster("Amazon Bedrock"):
        i_haiku = Bedrock("Claude Haiku 4.5", nodeid="haiku")
        i_sonnet = Bedrock("Claude Sonnet 4.6", nodeid="sonnet")
    envf = Document("Local .env\ngit- and docker-ignored", nodeid="i_envfile")
    i_secrets = SecretsManager("Secrets Manager\nor AgentCore Identity", nodeid="secrets")
    with Cluster("TripMate app"):
        i_app = Python("API + graph\nowner check · redacted logs", nodeid="i_app")
        i_mcpa = Python("AviationStack MCP\nsubprocess", nodeid="i_mcp_aviation")
        i_mcpw = Python("Weather MCP\nsubprocess", nodeid="i_mcp_weather")
    i_tav = Internet("Tavily", nodeid="tavily")

    f.link(callers, i_cog, i_users, "sign in")
    f.link(callers, i_app, i_users, "access token (verified)", color=GREEN)
    f.link(i_dev, profile, i_local, "aws configure --profile tripmate")
    f.link(profile, policy, i_local, "attached", style="dotted")
    f.link(i_role, policy, i_aws, "same shape, per role", style="dotted")
    f.link(policy, i_haiku, i_models, "InvokeModel", color=GREEN)
    f.link(policy, i_sonnet, i_models, "InvokeModel", color=GREEN)
    f.link(envf, i_app, i_keys, "local runs", style="dotted")
    f.link(exrole, i_secrets, i_keys, "GetSecretValue", style="dotted")
    f.link(i_secrets, i_app, i_keys, "env at task start", style="dotted")
    f.link(i_app, i_mcpa, i_mcp, "allowlisted env + its key")
    f.link(i_app, i_mcpw, i_mcp, "allowlisted env + its key")
    f.link(i_app, i_tav, i_header, "Authorization: Bearer", color=RED)
    f.link(i_app, callers, i_errors, "errors: reference ID only", style="dashed", constraint="false")


# =========================================================================== #
# 6. TESTS, EVALS AND DELIVERY.
#
# pytest runs offline (fake model, fake tools) plus opt-in tests against a real Postgres; run_evals.py
# runs live against Bedrock; CI runs lint, types, a dependency audit, the tests, the eval harness in dry
# run and terraform validate on every pull request. Images ship with the runbooks.
# =========================================================================== #
f = Flow("quality", "tripmate-06-quality", "Tests, evals and delivery")
q_tests = f.step("Offline tests on every change")
q_evals = f.step("Live evals against Bedrock")
q_reports = f.step("Reports with accuracy, latency and cost")
q_gate = f.step("The gate turns metrics into pass or fail")
q_ci = f.step("CI on every pull request")
q_ship = f.step("Build and ship with the runbooks")
with diagram(f, ranksep="1.1"):
    q_dev = User("Developer", nodeid="q_developer")
    pytest_n = Python("pytest · 191 tests\nfake model + tools · real Postgres", nodeid="q_pytest")
    evals = Python("run_evals.py\nguardrail 27 · routing 12 · e2e 4", nodeid="q_evals")
    with Cluster("Amazon Bedrock"):
        q_haiku = Bedrock("Claude Haiku 4.5\nthe app's calls", nodeid="haiku")
        q_sonnet = Bedrock("Claude Sonnet 4.6\napp + judge", nodeid="sonnet")
    reports = MultipleDocuments("Reports\nevals/results/*.json + .md", nodeid="q_reports")
    gate = Decision("--gate\nthresholds, exit 1 on a miss", nodeid="q_gate")
    q_gh = Github("GitHub  ·  main", nodeid="github")
    q_gha = GithubActions("GitHub Actions CI\nruff · mypy · pip-audit · pytest\neval dry run · terraform validate", nodeid="gha")
    q_ecr = ECR("ECR\nimmutable tags", nodeid="ecr")
    q_ecs = Fargate("ECS Fargate or\nAgentCore Runtime", nodeid="q_ecs")

    f.link(q_dev, pytest_n, q_tests, "pytest -q")
    f.link(q_dev, evals, q_evals, "--suite all")
    f.link(evals, q_haiku, q_evals, "guardrail · routing · e2e")
    f.link(evals, q_sonnet, q_evals, "e2e + judge")
    f.link(evals, reports, q_reports)
    f.link(evals, gate, q_gate, "--gate", style="dotted")
    f.link(q_dev, q_gh, q_ci, "push / PR")
    f.link(q_gh, q_gha, q_ci, "workflow")
    f.link(q_gha, pytest_n, q_ci, "every PR", style="dashed")
    f.link(q_gha, evals, q_ci, "--dry-run every PR", style="dashed")
    f.link(q_dev, q_ecr, q_ship, "docker buildx push")
    f.link(q_ecr, q_ecs, q_ship, "terraform apply -var image_tag")


# =========================================================================== #
# 7. PLAN A (ECS FARGATE): THE NETWORK, WITH THE PROPOSED LLM GATEWAY
#    (design: docs/design/2027-01-01-llm-gateway-design.md).
#
# Two ways into the private subnets, kept apart on purpose. User traffic (north-south) comes through
# CloudFront, the VPC origin and the internal ALB. Service-to-service traffic (east-west) goes from the
# worker straight to the LLM gateway, found by a private Cloud Map name. The gateway is NOT behind the ALB:
# the ALB is CloudFront's origin, the public door. Security groups are the dashed boxes. The gateway, Cloud
# Map, the eval job and the gateway's security group are proposed, not built; the rest is Plan A's Terraform.
# =========================================================================== #
SG = {"style": "dashed", "bgcolor": "white", "pencolor": "#6b7a90", "fontsize": "11"}
f = Flow("network", "tripmate-07-network",
         "Plan A (ECS Fargate) network: VPC, subnets, security groups and the proposed LLM gateway")
n_in = f.step("A request reaches CloudFront, the only public door")
n_origin = f.step("CloudFront enters the VPC through the VPC origin")
n_api = f.step("The ALB hands /v1 calls to the API tasks")
n_queue = f.step("The API queues a job and a worker takes it")
n_dns = f.step("The worker finds the gateway by a private DNS name")
n_call = f.step("The worker calls the gateway directly, not through the ALB")
n_model = f.step("Only the gateway may invoke the models")
n_spend = f.step("The gateway keeps keys, budgets and spend in Postgres")
n_guard = f.step("The guardrail check stays in the app")
n_evals = f.step("The eval job is a second consumer with its own key")
n_tools = f.step("Tool calls leave through the NAT gateway")
n_start = f.step("Keys and images at task start")
with diagram(f, ranksep="0.9", nodesep="0.5"):
    users = AwsUsers("Travellers\nbrowser", nodeid="travellers")
    with Cluster("AWS account  ·  us-east-1  ·  Terraform written, not deployed  ·  gateway parts proposed"):
        with Cluster("Edge (global)"):
            cdn = CloudFront("CloudFront\nthe only public door", nodeid="a_cloudfront")
            waf = WAF("AWS WAF\nmanaged rules · rate limit", nodeid="a_waf")
        cog = Cognito("Cognito\nsign-in (PKCE)", nodeid="a_cognito")
        cmap = CloudMap("Cloud Map  (proposed)\nprivate DNS\nlitellm.<namespace>", nodeid="cloudmap")
        with Cluster("VPC 10.20.0.0/16  ·  two AZs"):
            with Cluster("Public subnets"):
                nat = NATGateway("NAT gateway\n1 at test size · 2 with ha", nodeid="nat")
            with Cluster("Private subnets"):
                with Cluster("SG alb  ·  in: 80 from CloudFront's prefix list only", graph_attr=SG):
                    alb = ALB("Internal ALB\nCloudFront's origin\nno public address", nodeid="alb")
                with Cluster("SG app  ·  in: 8000 from alb", graph_attr=SG):
                    api = Fargate("API tasks\n/v1 · owner · quota", nodeid="a_api")
                    worker = Fargate("Worker tasks\nthe LangGraph graph", nodeid="a_worker")
                    evaljob = Fargate("Eval job  (proposed)\none-off task", nodeid="eval_job")
                with Cluster("SG gateway (proposed)  ·  in: 4000 from app only", graph_attr=SG):
                    gw = Fargate("LLM gateway  (proposed)\nLiteLLM · fast / smart\nkeys · budgets · fallback",
                                 nodeid="gw_litellm")
                with Cluster("SG db  ·  in: 5432 from app + gateway", graph_attr=SG):
                    rds = RDSPostgresqlInstance("RDS PostgreSQL 17\nruns · checkpoints\n+ schema litellm (proposed)",
                                                nodeid="rds")
                with Cluster("SG endpoints  ·  in: 443 from app + gateway", graph_attr=SG):
                    vpce = Endpoint("Interface endpoint\nbedrock-runtime", nodeid="vpce")
                s3e = Endpoint("S3 gateway endpoint\nfree · ECR image layers", nodeid="s3_endpoint")
        sqs = SQS("SQS jobs queue\n+ dead-letter queue", nodeid="a_sqs")
        secrets = SecretsManager("Secrets Manager\ntool keys · gateway keys\nDB password", nodeid="secrets")
        with Cluster("Amazon Bedrock  (in use today)"):
            haiku = Bedrock("Claude Haiku 4.5\nalias: fast", nodeid="haiku")
            sonnet = Bedrock("Claude Sonnet 4.6\nalias: smart", nodeid="sonnet")
            bguard = Bedrock("Bedrock Guardrails\npinned version", nodeid="bedrock_guardrails")
    with Cluster("Third-party APIs  (internet)"):
        tavily = Internet("Tavily MCP", nodeid="tavily")
        av_api = Internet("AviationStack API", nodeid="aviationstack_api")
        owm = Internet("OpenWeatherMap API", nodeid="openweather")

    # North-south: the user path.
    f.link(users, cog, n_in, "sign-in (PKCE)", style="dotted")
    f.link(users, cdn, n_in, "HTTPS + access token", color=RED)
    f.link(waf, cdn, n_in, "attached", style="dotted")
    f.link(cdn, alb, n_origin, "VPC origin · port 80", color=GREEN)
    f.link(alb, api, n_api, "/v1 · port 8000", color=GREEN)
    f.link(api, cog, n_api, "verify token (JWKS)", style="dotted", constraint="false")
    f.link(api, rds, n_queue, "run + owner + quota", color=GREEN)
    f.link(api, sqs, n_queue, "job", color=GREEN)
    f.link(sqs, worker, n_queue, "long poll", color=GREEN)
    # East-west: service to service, never through the ALB.
    f.link(worker, cmap, n_dns, "resolve litellm.<namespace>", style="dotted")
    f.link(gw, cmap, n_dns, "tasks registered by ECS", style="dotted", constraint="false")
    f.link(worker, gw, n_call, "port 4000 · worker key\n(not via the public door)", color=GREEN)
    f.link(gw, vpce, n_model, "443 · InvokeModel (SigV4)", color=GREEN)
    f.link(vpce, haiku, n_model, "fast", color=GREEN)
    f.link(vpce, sonnet, n_model, "smart (falls back to fast)", color=GREEN)
    f.link(gw, rds, n_spend, "5432 · keys · budgets · spend", color=GREEN)
    f.link(worker, vpce, n_guard, "443 · ApplyGuardrail", color=GREEN, style="dashed")
    f.link(vpce, bguard, n_guard, "input + output check", color=GREEN, style="dashed")
    f.link(evaljob, gw, n_evals, "port 4000 · evals key\n(its own budget)", color=GREEN)
    f.link(worker, nat, n_tools, "tool calls")
    f.link(nat, tavily, n_tools, "HTTPS search", color=RED)
    f.link(nat, av_api, n_tools, "HTTPS flights", color=RED)
    f.link(nat, owm, n_tools, "HTTPS weather", color=RED)
    secrets >> Edge(style="invis") >> cmap  # layout only: keeps Cloud Map in the top row, beside the gateway
    f.link(secrets, worker, n_start, "tool keys · worker key", style="dotted")
    f.link(secrets, gw, n_start, "master key · DB secret", style="dotted")
    f.link(s3e, worker, n_start, "image layers (free)", style="dotted")


(HERE / "flows.json").write_text(json.dumps(
    [{"key": fl.key, "file": fl.file, "title": fl.title, "steps": fl.steps} for fl in REGISTRY],
    indent=1), encoding="utf-8")
print("rendered", len(REGISTRY), "diagrams to", OUT)
